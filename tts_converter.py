import os
import asyncio
import time
import logging
import tempfile
import traceback
from datetime import datetime
from threading import Thread

# Import the OpenAI client - using the latest SDK
from openai import AsyncOpenAI
from app import app, db
from models import Conversion, ConversionMetrics, APILog
from realtime_tts import (
    TTS_MODEL, RealtimeSpeechError, encode_mp3, resolve_tts_voice,
    split_narration, stream_pcm_chunk,
)

# Uses the root logging config from app.py (LOG_LEVEL env var)
logger = logging.getLogger(__name__)

# Global dictionary to keep track of cancellation requests
cancellation_requests = {}

def cancel_conversion(conversion_id):
    """Mark a conversion for cancellation"""
    cancellation_requests[conversion_id] = True
    
    # Update the conversion status in the database
    with app.app_context():
        conversion = db.session.get(Conversion, conversion_id)
        if conversion and conversion.status in ['pending', 'processing']:
            conversion.status = 'cancelled'
            conversion.updated_at = datetime.utcnow()
            db.session.commit()
            return True
    return False

def should_cancel(conversion_id):
    """Check if a conversion has been marked for cancellation"""
    return cancellation_requests.get(conversion_id, False)


def process_conversion(conversion_id):
    """Start the conversion process in a background thread"""
    logger.info(f"Creating background thread for conversion_id: {conversion_id}")
    
    # Make sure the conversion is not marked for cancellation
    if conversion_id in cancellation_requests:
        logger.info(f"Removing conversion {conversion_id} from cancellation_requests before starting")
        del cancellation_requests[conversion_id]
    
    # Create and start the thread
    thread = Thread(target=_process_conversion_thread, args=(conversion_id,))
    thread.daemon = True
    thread.start()
    
    logger.info(f"Background thread started for conversion_id: {conversion_id}")
    return thread

def _process_conversion_thread(conversion_id):
    """Thread function to process a conversion"""
    logger.info(f"Starting conversion thread for conversion_id: {conversion_id}")
    try:
        # Create a new event loop for this thread
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        
        # Log that we're about to start the conversion process
        logger.debug(f"About to start conversion process for conversion_id: {conversion_id}")
        
        # Run the conversion process
        loop.run_until_complete(_process_conversion(conversion_id))
        
        logger.info(f"Conversion process completed for conversion_id: {conversion_id}")
    except Exception as e:
        import traceback
        logger.error(f"Error in conversion thread: {str(e)}")
        logger.error(f"Traceback: {traceback.format_exc()}")
        
        with app.app_context():
            logger.debug(f"Updating database with error for conversion_id: {conversion_id}")
            conversion = db.session.get(Conversion, conversion_id)
            if conversion:
                conversion.status = 'failed'
                db.session.add(APILog(
                    conversion_id=conversion_id,
                    type='error',
                    message=f"Thread error: {str(e)}"
                ))
                db.session.commit()
                logger.debug(f"Database updated with error for conversion_id: {conversion_id}")
    finally:
        # Clean up
        if conversion_id in cancellation_requests:
            del cancellation_requests[conversion_id]
        logger.info(f"Conversion thread for conversion_id: {conversion_id} completed")

async def _process_conversion(conversion_id):
    """Complete every audio chunk before publishing a playable MP3."""
    start_time = time.monotonic()
    with app.app_context():
        conversion = db.session.get(Conversion, conversion_id)
        if not conversion:
            logger.error("Conversion %s was not found", conversion_id)
            return

        # Restarted jobs may already have metrics from an interrupted run.
        metrics = conversion.get_latest_metrics()
        if metrics is None:
            metrics = ConversionMetrics(conversion_id=conversion_id)
            db.session.add(metrics)
        conversion.status = "processing"
        conversion.progress = 0.0
        conversion.updated_at = datetime.utcnow()
        db.session.commit()

        chunks = split_narration(conversion.text or "")
        metrics.chunk_count = len(chunks)
        metrics.total_tokens = sum(len(chunk.split()) for chunk in chunks)
        metrics.chunking_time = time.monotonic() - start_time
        db.session.commit()

        try:
            if not chunks:
                raise RealtimeSpeechError("No text content provided for conversion.", retryable=False)
            api_key = app.config.get("OPENAI_API_KEY") or os.environ.get("OPENAI_API_KEY")
            if not api_key:
                raise RealtimeSpeechError("OpenAI API key is missing.", retryable=False)
            voice = resolve_tts_voice(conversion.voice)
            if should_cancel(conversion_id):
                return

            audio_dir = app.config["AUDIO_STORAGE_PATH"]
            api_start = time.monotonic()
            with tempfile.TemporaryDirectory(dir=audio_dir) as work_dir:
                async with AsyncOpenAI(api_key=api_key) as client:
                    semaphore = asyncio.Semaphore(app.config.get("TTS_MAX_PARALLEL_CHUNKS", 3))
                    completed = 0

                    async def make_chunk(index, text):
                        nonlocal completed
                        async with semaphore:
                            if should_cancel(conversion_id):
                                return None
                            path = os.path.join(work_dir, f"{index}.pcm")
                            await _generate_chunk(client, voice, text, path)
                            completed += 1
                            if (completed == 1 or completed % 5 == 0
                                    or completed == len(chunks)):
                                conversion.progress = completed / len(chunks) * 95.0
                                conversion.updated_at = datetime.utcnow()
                                db.session.add(APILog(
                                    conversion_id=conversion_id, type="info",
                                    message=f"Rendered {completed}/{len(chunks)} audio chunks.",
                                    chunk_index=index, status=200,
                                ))
                                db.session.commit()
                            return path

                    tasks = [asyncio.create_task(make_chunk(i, chunk))
                             for i, chunk in enumerate(chunks)]
                    try:
                        paths = await asyncio.gather(*tasks)
                    except BaseException:
                        for task in tasks:
                            task.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
                        raise

                metrics.api_time = time.monotonic() - api_start
                db.session.refresh(conversion)
                if should_cancel(conversion_id) or conversion.status == "cancelled":
                    return
                if len(paths) != len(chunks) or any(path is None for path in paths):
                    raise RealtimeSpeechError("Not all audio chunks finished.", retryable=False)

                export_start = time.monotonic()
                temporary_mp3 = os.path.join(work_dir, "final.mp3")
                encode_mp3(paths, temporary_mp3)
                final_path = os.path.join(audio_dir, f"{conversion.uuid}.mp3")
                os.replace(temporary_mp3, final_path)
                conversion.status = "completed"
                conversion.progress = 100.0
                conversion.file_path = final_path
                conversion.updated_at = datetime.utcnow()
                # Reflect the actual generation settings on recovered pre-migration jobs.
                conversion.voice = voice
                conversion.tts_model = TTS_MODEL
                metrics.combining_time = time.monotonic() - export_start
                metrics.total_time = time.monotonic() - start_time
                try:
                    db.session.commit()
                except Exception:
                    os.remove(final_path)
                    raise
                logger.info("Conversion %s completed with %s chunks", conversion_id, len(chunks))
        except Exception as exc:
            db.session.rollback()
            db.session.refresh(conversion)
            if should_cancel(conversion_id) or conversion.status == "cancelled":
                return
            # Avoid persisting provider error bodies or the source text.
            message = str(exc) if isinstance(exc, RealtimeSpeechError) else "Speech conversion failed."
            logger.error("Conversion %s failed (%s): %s", conversion_id, type(exc).__name__, message)
            conversion.status = "failed"
            db.session.add(APILog(conversion_id=conversion_id, type="error", message=message))
            db.session.commit()


async def _generate_chunk(client, voice, text, path):
    """Retry a bounded transient failure, without reusing the partial file."""
    for attempt in range(3):
        try:
            await stream_pcm_chunk(client, voice=voice, text=text, output_path=path)
            return
        except RealtimeSpeechError as exc:
            if not exc.retryable or attempt == 2:
                raise
        except (OSError, TimeoutError) as exc:
            if attempt == 2:
                raise RealtimeSpeechError("OpenAI speech connection failed.") from exc
        await asyncio.sleep(2 ** attempt)
