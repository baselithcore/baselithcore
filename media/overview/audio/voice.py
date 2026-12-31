"""Speak the narration, one file per line, with the local Kokoro voice.

Usage: python voice.py <folder with kokoro.onnx and voices.bin> <output folder> [scene ...]

Needs kokoro-onnx, soundfile and numpy. A line that would run past its window
is spoken a little faster until it fits.
"""

import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import soundfile as sf
from script import SCENES, recording, spoken

VOICE = "af_heart"
SPEEDS = (0.96, 1.0, 1.05, 1.1, 1.15, 1.2, 1.26)


def speak(job: tuple[str, int, str, str]) -> str:
    scene, index, models, out = job
    from kokoro_onnx import Kokoro

    voice = Kokoro(f"{models}/kokoro.onnx", f"{models}/voices.bin")
    line = SCENES[scene].lines[index]
    room = line.end - line.start
    # The name is said BASE-lith; the phonemizer guesses otherwise.
    sounds = voice.tokenizer.phonemize(spoken(line), "en-us").replace(
        "bˌæsəlˈɪθ", "bˈeɪslɪθ"
    )
    for speed in SPEEDS:
        audio, rate = voice.create(sounds, voice=VOICE, speed=speed, is_phonemes=True)
        loud = np.flatnonzero(np.abs(audio) > 0.006)
        audio = audio[max(0, loud[0] - 240) : loud[-1] + 1400]
        if len(audio) / rate <= room:
            break
    name = recording(scene, index)
    sf.write(f"{out}/{name}", audio, rate)
    fits = "ok" if len(audio) / rate <= room else "TOO LONG"
    return (
        f"{name:<18} {speed:.2f} {len(audio) / rate:5.2f}/{room:.2f} {fits}  {sounds}"
    )


if __name__ == "__main__":
    models, out = sys.argv[1], sys.argv[2]
    Path(out).mkdir(parents=True, exist_ok=True)
    chosen = sys.argv[3:] or list(SCENES)
    jobs = [(s, i, models, out) for s in chosen for i in range(len(SCENES[s].lines))]
    with ProcessPoolExecutor(4) as pool:
        for report in pool.map(speak, jobs):
            print(report)
