import os
import asyncio
import time
import logging
import uuid
import traceback
from datetime import datetime
from threading import Thread

# Import the OpenAI client - using the latest SDK
from openai import AsyncOpenAI
from app import app, db
from models import Conversion, ConversionMetrics, APILog, User, normalize_tts_model
import mac_voice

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


async def stream_tts_chunk_to_file(client, *, tts_model, voice, text, output_path):
    """Stream one OpenAI TTS response directly to disk."""
    async with client.audio.speech.with_streaming_response.create(
        model=tts_model,
        voice=voice,
        input=text,
    ) as response:
        await response.stream_to_file(output_path)
        return getattr(response, "status_code", None)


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
    """Process the text-to-speech conversion using OpenAI API"""
    logger.info(f"Starting _process_conversion for conversion_id: {conversion_id}")
    start_time = time.time()
    chunking_start = time.time()
    
    with app.app_context():
        logger.debug(f"Entering app context for conversion_id: {conversion_id}")
        # Get the conversion from the database
        conversion = db.session.get(Conversion, conversion_id)
        if not conversion:
            logger.error(f"Conversion with ID {conversion_id} not found")
            return
        
        logger.debug(f"Found conversion in database: {conversion.id}, title: {conversion.title}")
        
        # Initialize metrics
        metrics = ConversionMetrics(conversion_id=conversion_id)
        db.session.add(metrics)
        
        # Update conversion status
        conversion.status = 'processing'
        conversion.progress = 0.0
        conversion.updated_at = datetime.utcnow()
        db.session.commit()
        
        # Split text into chunks of 4000 characters or less
        text = conversion.text or ""  # Ensure text is not None
        logger.info(f"Starting text chunking for conversion {conversion_id}, text length: {len(text)} characters")
        
        # Validate that we have text to process
        if not text.strip():
            error_message = "No text content provided for conversion"
            logger.error(error_message)
            conversion.status = 'failed'
            db.session.add(APILog(
                conversion_id=conversion_id,
                type='error',
                message=error_message
            ))
            db.session.commit()
            return
            
        chunks = []
        max_chunk_size = 4000
        
        # More robust chunking algorithm that handles various text formats
        # First, normalize line endings and replace multiple spaces with single spaces
        logger.debug("Normalizing text format")
        normalized_text = text.replace('\r\n', '\n').replace('\r', '\n')
        
        # Try to split at sentence boundaries (looking for various sentence-ending punctuation)
        logger.debug("Splitting text at sentence boundaries")
        
        # Use a regex to split on common sentence boundaries
        import re
        # Match periods, question marks, exclamation points followed by space or newline
        sentence_pattern = r'(?<=[.!?])\s+'
        sentences = re.split(sentence_pattern, normalized_text)
        
        # If we didn't get any meaningful split, just split by newlines
        if len(sentences) <= 1:
            logger.info("No sentence boundaries found, splitting by paragraphs")
            sentences = normalized_text.split('\n')
            
            # If still no meaningful split, do a basic character split
            if len(sentences) <= 1:
                logger.info("No paragraph breaks found, doing basic character chunking")
                # Just divide the text into chunks of 3500 characters to be safe
                chunk_size = 3500
                sentences = [normalized_text[i:i+chunk_size] for i in range(0, len(normalized_text), chunk_size)]
        
        logger.info(f"Split text into {len(sentences)} sentence/paragraph fragments")
        
        current_chunk = ""
        
        for i, sentence in enumerate(sentences):
            # Ensure the sentence is not empty
            if not sentence.strip():
                continue
                
            # Log every 50 sentences to avoid excessive logging
            if i % 50 == 0:
                logger.debug(f"Processing sentence {i+1}/{len(sentences)}, length: {len(sentence)} characters")
            
            # Make sure we don't exceed the maximum chunk size
            if len(sentence) > max_chunk_size:
                logger.warning(f"Sentence {i+1} exceeds max chunk size ({len(sentence)} chars), splitting")
                # Split the sentence into smaller parts
                for j in range(0, len(sentence), max_chunk_size - 100):  # -100 for safety margin
                    sub_sentence = sentence[j:j+max_chunk_size-100]
                    if sub_sentence.strip():
                        chunks.append(sub_sentence.strip())
                        logger.debug(f"Added long sentence chunk with {len(sub_sentence.strip())} characters")
            else:
                # Normal case: add sentence to current chunk if it fits, otherwise start a new chunk
                if len(current_chunk) + len(sentence) > max_chunk_size:
                    if current_chunk.strip():
                        chunks.append(current_chunk.strip())
                        logger.debug(f"Added chunk {len(chunks)} with {len(current_chunk.strip())} characters")
                    current_chunk = sentence + " "
                else:
                    current_chunk += sentence + " "
        
        # Add the last chunk if not empty
        if current_chunk.strip():
            chunks.append(current_chunk.strip())
            logger.debug(f"Added final chunk {len(chunks)} with {len(current_chunk.strip())} characters")
        
        # Last sanity check - if we still have no chunks but have text, create at least one chunk
        if not chunks and text.strip():
            logger.warning("Chunking algorithms produced no chunks, creating a single fallback chunk")
            # Take the first 4000 chars at most to ensure we have something to process
            chunks.append(text.strip()[:max_chunk_size])
        
        chunking_end = time.time()
        metrics.chunking_time = chunking_end - chunking_start
        metrics.chunk_count = len(chunks)
        
        # Log chunking details
        logger.info(f"Text chunking complete. Created {len(chunks)} chunks")
        if chunks:
            logger.info(f"Chunks range in size from {min(len(chunk) for chunk in chunks)} " +
                      f"to {max(len(chunk) for chunk in chunks)} characters")
        else:
            logger.error("No chunks were created from the input text!")
            
        # Count tokens (words) for metrics
        word_count = sum(len(chunk.split()) for chunk in chunks)
        metrics.total_tokens = word_count
        logger.info(f"Total words: {word_count}, chunking time: {metrics.chunking_time:.2f} seconds")
        
        # Verify that we have chunks to process
        if not chunks:
            error_message = "No chunks were created from the input text"
            logger.error(error_message)
            conversion.status = 'failed'
            db.session.add(APILog(
                conversion_id=conversion_id,
                type='error',
                message=error_message
            ))
            db.session.commit()
            return
            
        db.session.commit()
        
        # Check if the user has cancelled the conversion
        if should_cancel(conversion_id):
            logger.info(f"Conversion {conversion_id} was cancelled")
            return
        
        # Process each chunk in parallel
        api_start = time.time()
        
        # Create audio directory if it doesn't exist
        audio_dir = os.path.join(app.config["AUDIO_STORAGE_PATH"], str(uuid.uuid4()))
        os.makedirs(audio_dir, exist_ok=True)
        
        # Set up OpenAI client with timeout
        try:
            # Try to get API key from Flask config first, then fall back to environment
            uses_mac_voice = conversion.voice == mac_voice.MICHAEL
            if uses_mac_voice:
                # Michael is made on the Mac mini: no OpenAI key needed, but the account
                # is checked here too, not only on the form.
                owner = db.session.get(User, conversion.user_id)
                if not mac_voice.allowed_for(owner):
                    error_message = mac_voice.NOT_AVAILABLE_MESSAGE
                    logger.error(f"Michael refused for conversion {conversion_id}")
                    conversion.status = 'failed'
                    db.session.add(APILog(conversion_id=conversion_id, type='error', message=error_message))
                    db.session.commit()
                    return
                api_key = None
            else:
                api_key = app.config.get("OPENAI_API_KEY") or os.environ.get("OPENAI_API_KEY")
            if not uses_mac_voice and not api_key:
                error_message = "OpenAI API key is missing from both Flask config and environment"
                logger.error(error_message)
                conversion.status = 'failed'
                db.session.add(APILog(
                    conversion_id=conversion_id,
                    type='error',
                    message=error_message
                ))
                db.session.commit()
                return
                
            logger.debug("Initializing AsyncOpenAI client")
            if uses_mac_voice:
                client = mac_voice.make_client()
            else:
                client = AsyncOpenAI(
                    api_key=api_key,
                    timeout=60.0  # 60 second timeout for API calls
                )
            logger.debug("AsyncOpenAI client created with timeout settings")
        except Exception as e:
            error_message = f"Failed to initialize AsyncOpenAI client: {str(e)}"
            logger.error(error_message)
            logger.error(f"Traceback: {traceback.format_exc()}")
            conversion.status = 'failed'
            db.session.add(APILog(
                conversion_id=conversion_id,
                type='error',
                message=error_message
            ))
            db.session.commit()
            return
        
        # Create a list to store the paths of the temporary audio files
        temp_audio_files = []
        
        # Process chunks in parallel with a limit on concurrent API calls
        try:
            # Limit concurrent API calls to avoid rate limiting and improve reliability
            max_parallel_calls = app.config.get("TTS_MAX_PARALLEL_CHUNKS", 3)
            
            # Use a semaphore to limit concurrent API calls
            semaphore = asyncio.Semaphore(max_parallel_calls)
            
            async def process_with_semaphore(i, chunk):
                async with semaphore:
                    return await process_chunk(client, conversion_id, i, chunk, audio_dir, temp_audio_files)
            
            # Create tasks with semaphore protection
            tasks = []
            total_chunks = len(chunks)
            logger.info(
                "Starting parallel processing of %s chunks with max %s concurrent calls",
                total_chunks,
                max_parallel_calls,
            )
            if not uses_mac_voice:
                for i, chunk in enumerate(chunks):
                    tasks.append(process_with_semaphore(i, chunk))
            
            # Wait for all tasks to complete
            if uses_mac_voice:
                # One piece at a time, stopping at the first failure. (Pieces are also
                # serialized across conversions inside mac_voice.)
                for i, chunk in enumerate(chunks):
                    await process_chunk(client, conversion_id, i, chunk, audio_dir, temp_audio_files)
            else:
                await asyncio.gather(*tasks)
            
            # Update API time in metrics
            api_end = time.time()
            metrics.api_time = api_end - api_start
            db.session.commit()
            
            # Check if the user has cancelled the conversion
            if should_cancel(conversion_id):
                logger.info(f"Conversion {conversion_id} was cancelled during API calls")
                # Clean up temporary files
                for file_path in temp_audio_files:
                    if os.path.exists(file_path):
                        os.remove(file_path)
                os.rmdir(audio_dir)
                return
            
            # Combine audio chunks into a single file
            combining_start = time.time()
            
            # Sort the temporary files by their chunk index
            temp_audio_files.sort(key=lambda x: int(os.path.basename(x).split('_')[0]))
            
            # Check if we have any audio files to combine
            if not temp_audio_files:
                conversion.status = 'failed'
                db.session.add(APILog(
                    conversion_id=conversion_id,
                    type='error',
                    message="No audio files were generated"
                ))
                db.session.commit()
                return
            
            # Combine audio files using FFmpeg concat demuxer (fast, memory-efficient)
            logger.info(f"Combining {len(temp_audio_files)} files using FFmpeg concat demuxer")
            output_filename = f"{conversion.uuid}.mp3"
            output_path = os.path.join(app.config["AUDIO_STORAGE_PATH"], output_filename)
            
            # Create a text file listing all chunks for FFmpeg
            list_file_path = os.path.join(audio_dir, "files.txt")
            with open(list_file_path, 'w') as f:
                for path in temp_audio_files:
                    # Get absolute path and escape for FFmpeg concat demuxer
                    safe_path = os.path.abspath(path)
                    # Escape backslashes for Windows paths, then escape single quotes
                    safe_path = safe_path.replace("\\", "/").replace("'", "'\\''")
                    f.write(f"file '{safe_path}'\n")
            
            export_start = time.time()
            
            try:
                import subprocess
                
                # Run FFmpeg to concatenate without re-encoding (-c copy)
                # This is extremely fast and uses minimal memory
                ffmpeg_cmd = [
                    'ffmpeg', '-y', '-f', 'concat', '-safe', '0',
                    '-i', list_file_path,
                    '-c', 'copy',
                    output_path
                ]
                
                logger.info(f"Running FFmpeg: {' '.join(ffmpeg_cmd)}")
                result = subprocess.run(
                    ffmpeg_cmd, 
                    check=True, 
                    stdout=subprocess.PIPE, 
                    stderr=subprocess.PIPE,
                    timeout=300  # 5-minute timeout for concatenation
                )
                
                export_time = time.time() - export_start
                
                # Verify output
                if os.path.exists(output_path) and os.path.getsize(output_path) > 0:
                    logger.info(f"Successfully created {output_path} in {export_time:.2f} seconds")
                else:
                    raise Exception("FFmpeg command finished but output file is missing or empty")
                
            except subprocess.CalledProcessError as e:
                error_output = e.stderr.decode('utf-8', errors='replace') if e.stderr else str(e)
                logger.error(f"FFmpeg concatenation failed: {error_output}")
                logger.error(f"Traceback: {traceback.format_exc()}")
                
                # Update conversion status to failed
                conversion.status = 'failed'
                db.session.add(APILog(
                    conversion_id=conversion_id,
                    type='error',
                    message=f"FFmpeg concatenation failed: {error_output[:500]}"
                ))
                db.session.commit()
                raise Exception(f"FFmpeg concatenation failed with code {e.returncode}")
                
            except Exception as e:
                logger.error(f"Export failed: {str(e)}")
                logger.error(f"Traceback: {traceback.format_exc()}")
                
                # Update conversion status to failed
                conversion.status = 'failed'
                db.session.add(APILog(
                    conversion_id=conversion_id,
                    type='error',
                    message=f"Failed to combine audio: {str(e)}"
                ))
                db.session.commit()
                raise
            
            # Clean up the list file
            if os.path.exists(list_file_path):
                os.remove(list_file_path)
            
            # Clean up temporary files
            for file_path in temp_audio_files:
                if os.path.exists(file_path):
                    os.remove(file_path)
            os.rmdir(audio_dir)
            
            combining_end = time.time()
            metrics.combining_time = combining_end - combining_start
            
            # Update conversion status and file path
            conversion.status = 'completed'
            conversion.progress = 100.0
            conversion.file_path = output_path
            conversion.updated_at = datetime.utcnow()
            
            # Update total time in metrics
            metrics.total_time = time.time() - start_time
            
            db.session.commit()
            logger.info(f"Conversion {conversion_id} completed successfully")
            
        except Exception as e:
            logger.error(f"Error during conversion: {str(e)}")
            conversion.status = 'failed'
            db.session.add(APILog(
                conversion_id=conversion_id,
                type='error',
                message=mac_voice.failure_text("Error during conversion: ", e)
            ))
            db.session.commit()
            
            # Clean up temporary files
            for file_path in temp_audio_files:
                if os.path.exists(file_path):
                    try:
                        os.remove(file_path)
                    except Exception:
                        pass
            try:
                os.rmdir(audio_dir)
            except Exception:
                pass

async def process_chunk(client, conversion_id, chunk_index, text, audio_dir, temp_audio_files):
    """Process a single text chunk with the OpenAI TTS API"""
    logger.debug(f"Processing chunk {chunk_index} for conversion_id: {conversion_id}")
    try:
        with app.app_context():
            logger.debug(f"Entering app context for chunk {chunk_index}, conversion_id: {conversion_id}")
            conversion = db.session.get(Conversion, conversion_id)
            if should_cancel(conversion_id):
                logger.info(f"Chunk {chunk_index} cancelled for conversion_id: {conversion_id}")
                return
            
            # Get the voice from the conversion record
            voice = conversion.voice if conversion.voice else "onyx"
            tts_model = normalize_tts_model(conversion.tts_model)
            logger.debug(f"Using voice '{voice}' and model '{tts_model}' for chunk {chunk_index}")
            
            uses_mac_voice = voice == mac_voice.MICHAEL
            api_key = app.config.get("OPENAI_API_KEY")
            if not uses_mac_voice and not api_key:
                error_msg = "OpenAI API key is missing"
                logger.error(error_msg)
                raise ValueError(error_msg)
            
            # Create the temporary file path
            temp_file_path = os.path.join(audio_dir, f"{chunk_index}_chunk.mp3")
            
            logger.debug(f"Calling OpenAI API for chunk {chunk_index}, conversion_id: {conversion_id}")
            # Call the OpenAI API to generate speech with retries and exponential backoff
            max_retries = 3
            retry_delay = 1.0  # initial delay in seconds
            success = False
            
            for retry in range(max_retries + 1):  # +1 for the initial attempt
                try:
                    if retry > 0:
                        logger.warning(f"Retry {retry}/{max_retries} for chunk {chunk_index} after {retry_delay:.1f}s delay")
                        # Wait with exponential backoff
                        await asyncio.sleep(retry_delay)
                        # Double the delay for the next retry (exponential backoff)
                        retry_delay *= 2
                    
                    logger.debug(f"Streaming TTS audio directly to file for chunk {chunk_index}")
                    logger.debug(f"Making OpenAI TTS API call for chunk {chunk_index} with voice: {voice}, model: {tts_model}")
                    logger.debug(f"Text length for chunk {chunk_index}: {len(text)} characters")
                    
                    api_start_time = time.time()
                    try:
                        # Make the API call with enhanced debugging
                        logger.debug(f"About to make API call with model={tts_model}, voice={voice}, text length={len(text)}")
                        
                        # Make the actual API call and stream audio directly to disk.
                        try:
                            if os.path.exists(temp_file_path):
                                os.remove(temp_file_path)

                            if uses_mac_voice:
                                status_code = await mac_voice.stream_chunk_to_file(
                                    client,
                                    text=text,
                                    output_path=temp_file_path,
                                    should_cancel=lambda: should_cancel(conversion_id),
                                )
                            else:
                                status_code = await stream_tts_chunk_to_file(
                                    client,
                                    tts_model=tts_model,
                                    voice=voice,
                                    text=text,
                                    output_path=temp_file_path,
                                )
                            logger.debug(
                                "Streaming TTS API call succeeded for chunk %s with status %s",
                                chunk_index,
                                status_code,
                            )
                        except Exception as api_e:
                            logger.error(f"API call failed with exception: {str(api_e)}")
                            logger.error(f"Exception type: {type(api_e).__name__}")
                            logger.error(f"Exception traceback: {traceback.format_exc()}")
                            raise
                        api_time = time.time() - api_start_time
                        logger.debug(f"OpenAI TTS API call successful for chunk {chunk_index} in {api_time:.2f} seconds")
                    except Exception as api_error:
                        error_msg = str(api_error)
                        logger.error(f"OpenAI TTS API call failed for chunk {chunk_index}: {error_msg}")
                        
                        # Check if the error is a quota issue. If so, do NOT retry.
                        if "insufficient_quota" in error_msg or (hasattr(api_error, 'code') and api_error.code == 'insufficient_quota'):
                            logger.critical("OpenAI Quota Exceeded. Stopping retries immediately.")
                            
                            # Log critical error to database
                            db.session.add(APILog(
                                conversion_id=conversion_id,
                                type='error',
                                message="CRITICAL: OpenAI API Quota Exceeded. Please check billing.",
                                chunk_index=chunk_index,
                                status=429
                            ))
                            db.session.commit()
                            
                            # Raise immediately without retrying
                            raise ValueError("OpenAI Quota Exceeded - Check Billing")
                        
                        logger.error(f"Traceback: {traceback.format_exc()}")
                        
                        # Log API error to database
                        db.session.add(APILog(
                            conversion_id=conversion_id,
                            type='error',
                            message=f"API call failed: {error_msg}",
                            chunk_index=chunk_index,
                            status=500
                        ))
                        db.session.commit()
                        
                        # We're raising to trigger retry logic
                        raise

                    # Verify the file was created successfully
                    if os.path.exists(temp_file_path) and os.path.getsize(temp_file_path) > 0:
                        success = True
                        logger.debug(f"Verified streamed file exists: {temp_file_path} ({os.path.getsize(temp_file_path)} bytes)")
                        break  # Success! Break out of retry loop
                    else:
                        raise Exception(f"Failed to create file or file is empty: {temp_file_path}")
                    
                except Exception as e:
                    logger.error(f"OpenAI API call failed on attempt {retry+1}/{max_retries+1}: {str(e)}")
                    logger.error(f"Traceback: {traceback.format_exc()}")
                    
                    # Log to the database
                    with app.app_context():
                        db.session.add(APILog(
                            conversion_id=conversion_id,
                            type='warning',
                            message=f"API call failed for chunk {chunk_index}: {str(e)}",
                            chunk_index=chunk_index,
                            status=500
                        ))
                        db.session.commit()
                    
                    # If this was our last retry attempt, log and raise
                    if retry == max_retries:
                        logger.error(f"All retries failed for chunk {chunk_index}. Giving up.")
                        raise
            
            # Check if the conversion was cancelled during the API call
            if should_cancel(conversion_id):
                logger.info(f"Conversion cancelled during API call for chunk {chunk_index}")
                return
            
            # Check if we successfully created the file
            if not success or not os.path.exists(temp_file_path) or os.path.getsize(temp_file_path) == 0:
                raise Exception(f"Failed to create audio file for chunk {chunk_index}")
            
            # Add the file path to the list
            temp_audio_files.append(temp_file_path)
            logger.debug(f"Added chunk {chunk_index} to temp_audio_files, current count: {len(temp_audio_files)}")
            
            # Update progress - only commit to DB every 5 chunks or on last chunk to reduce locking
            metrics = conversion.get_latest_metrics()
            total_chunks = metrics.chunk_count if metrics else 0
            
            # Only update DB on milestone chunks to prevent database locking
            is_milestone = (chunk_index % 5 == 0) or (chunk_index == total_chunks - 1)
            
            if is_milestone:
                conversion.progress = min(95.0, (chunk_index + 1) / total_chunks * 95.0)
                conversion.updated_at = datetime.utcnow()
                
                db.session.add(APILog(
                    conversion_id=conversion_id,
                    type='info',
                    message=f"Processed chunk {chunk_index + 1}/{total_chunks}",
                    chunk_index=chunk_index,
                    status=200
                ))
                db.session.commit()
            
    except Exception as e:
        with app.app_context():
            logger.error(f"Error processing chunk {chunk_index}: {str(e)}")
            db.session.add(APILog(
                conversion_id=conversion_id,
                type='error',
                message=mac_voice.failure_text(f"Error processing chunk {chunk_index}: ", e),
                chunk_index=chunk_index
            ))
            db.session.commit()
            raise
