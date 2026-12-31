"""Kokoro (MLX) engine. Loaded once; every call must come from the same thread.

MLX keeps GPU state per thread, so server.py runs load() and every synthesize()
on its single worker thread.
"""
import logging
import os
import time

from voice_text import GAP, MAX_WORDS, encode_mp3, same_loudness, speakable, split_pieces, trim, word_count

os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")

VOICE = "am_michael"
MODEL = "mlx-community/Kokoro-82M-bf16"
TAIL_SECONDS = 0.5   # quiet after every response, so pieces joined by the app don't run together
SEED = 1234


def looks_wrong(piece, seconds):
    """A piece far longer or shorter than its words need: droning on, or stopping early."""
    n = word_count(piece)
    return seconds > n * 0.75 + 2.5 or seconds < n * 0.17


class KokoroEngine:
    def __init__(self):
        self.model = None

    def load(self):
        from mlx_audio.tts.utils import load_model
        logging.getLogger("mlx_audio").setLevel(logging.ERROR)
        self.model = load_model(MODEL)
        self.rate = self.model.sample_rate

    def synthesize(self, text):
        """Returns (mp3 bytes, stats). Stats never contain any of the text."""
        import mlx.core as mx, numpy as np
        started = time.time()
        pieces = split_pieces(speakable(text), MAX_WORDS)
        parts, odd, rate = [], 0, self.rate
        for piece, after in pieces:
            mx.random.seed(SEED)
            got = [np.array(r.audio, dtype=np.float32).reshape(-1)
                   for r in self.model.generate(piece, voice=VOICE, lang_code=VOICE[0])]
            audio = np.concatenate(got) if got else np.zeros(0, np.float32)
            audio = trim(audio, rate) if np.isfinite(audio).all() else np.zeros(0, np.float32)
            if looks_wrong(piece, len(audio) / rate):
                odd += 1
            parts += [audio, np.zeros(int(rate * GAP[after]), np.float32)]
            mx.clear_cache()
        voiced = [p for p in parts[::2] if len(p)]
        if not voiced or not any(np.abs(p).max() > 1e-4 for p in voiced):
            raise RuntimeError("the voice made no sound")
        audio = same_loudness(np.concatenate(parts[:-1]), rate)
        audio = np.concatenate([audio, np.zeros(int(rate * TAIL_SECONDS), np.float32)])
        mp3 = encode_mp3(audio, rate)
        return mp3, {"pieces": len(pieces), "odd": odd, "audio_seconds": round(len(audio) / rate, 1),
                     "render_seconds": round(time.time() - started, 1), "bytes": len(mp3)}
