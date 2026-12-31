"""Write the caption and chapter files from the recorded narration.

Usage: python captions.py <short, long or release> <voice folder> <output prefix>

Each phrase in script.py is one line on screen. A phrase starts at the pause that
precedes it in the recording, so the captions follow the voice.
"""

import itertools
import sys
from pathlib import Path

import numpy as np
import soundfile as sf
from script import timeline


def stamp(t: float) -> str:
    return f"{int(t // 3600):02d}:{int(t // 60) % 60:02d}:{t % 60:06.3f}"


def pauses(path: str) -> tuple[list[tuple[float, float]], float]:
    """Return the silences inside a recording as (middle, length), and its length."""
    audio, rate = sf.read(path)
    hop = rate // 100
    level = np.array(
        [np.abs(audio[i : i + hop]).max() for i in range(0, len(audio), hop)]
    )
    quiet, found, start = level < 0.02, [], None
    for i, silent in enumerate([*quiet, False]):
        if silent and start is None:
            start = i
        elif not silent and start is not None:
            if start > 0 and i < len(quiet):
                found.append(((start + i) / 200, (i - start) / 100))
            start = None
    return found, len(audio) / rate


def cues(sheet: dict, folder: str, language: str):
    out = []
    for start, line, name in sheet["lines"]:
        silences, length = pauses(f"{folder}/{name}")
        shown = getattr(line, language)
        marks = [0.0]
        for n in range(1, len(shown)):
            # The nearest real pause to where the text says the break should be.
            expected = length * sum(map(len, shown[:n])) / sum(map(len, shown))
            near = [
                s
                for s in silences
                if abs(s[0] - expected) < 0.7 and s[0] > marks[-1] + 0.5
            ]
            marks.append(max(near, key=lambda s: s[1])[0] if near else expected)
        marks.append(length + 0.35)
        out += [
            [start + a, start + b, text]
            for (a, b), text in zip(itertools.pairwise(marks), shown, strict=True)
        ]
    for a, b in itertools.pairwise(out):
        a[1] = min(a[1], b[0])
    if "auction" in sheet["at"] or "dispatch" in sheet["at"]:
        # Leave each single-line caption up through the pause, within its shot.
        for i, block in enumerate(out):
            end = min(
                t for t in [*sheet["at"].values(), sheet["duration"]] if t > block[0]
            )
            next_start = out[i + 1][0] if i + 1 < len(out) else end
            block[1] = min(
                end, next_start, max(block[1], block[0] + len(block[2]) / 16)
            )
    return out


if __name__ == "__main__":
    cut, folder, prefix = sys.argv[1:]
    sheet = timeline(cut)
    # Keep captions for the short films above the labels when native controls slide up.
    position = " line:0" if cut in ("release", "short") else ""
    for language, code in (("english", "en"), ("italian", "it")):
        blocks = [
            f"{stamp(a)} --> {stamp(b)}{position}\n{text}"
            for a, b, text in cues(sheet, folder, language)
        ]
        text = "\n\n".join([f"WEBVTT\nLanguage: {code}", *blocks])
        Path(f"{prefix}.{code}.vtt").write_text(text + "\n")
    ends = [start for _, start, _ in sheet["shots"][1:]] + [sheet["duration"]]
    blocks = [
        f"{stamp(start)} --> {stamp(end)}\n{title}"
        for (_, start, title), end in zip(sheet["shots"], ends, strict=True)
    ]
    Path(f"{prefix}.chapters.vtt").write_text("\n\n".join(["WEBVTT", *blocks]) + "\n")
