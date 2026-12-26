"""Explicit live smoke test with synthetic text; never invoked by the test suite."""

import argparse
import asyncio
import os
import tempfile
from pathlib import Path

from realtime_tts import TTS_MODEL, run_speech_diagnostic


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="New MP3 path")
    args = parser.parse_args()
    if args.output.suffix.lower() != ".mp3" or args.output.exists():
        parser.error("Provide a new .mp3 path.")
    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        parser.error("OPENAI_API_KEY is required.")
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "synthetic.mp3"
        try:
            asyncio.run(run_speech_diagnostic(key, path))
            with args.output.open("xb") as audio:
                audio.write(path.read_bytes())
        except Exception as exc:
            parser.exit(1, f"Realtime smoke failed ({type(exc).__name__}).\n")
    print(f"{TTS_MODEL} generated {args.output.stat().st_size} bytes at {args.output}")


if __name__ == "__main__":
    main()
