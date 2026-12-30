"""Compose the score, place the sounds on the picture's cues, mix the voice.

Usage: python score.py <short, long or release> <voice folder> <output.wav>

Needs numpy, scipy, soundfile and pyloudnorm. Everything is synthesised here.
The tempo is 120 BPM, so every scene change lands on a bar line.
"""

import sys

import numpy as np
import pyloudnorm as pyln
import soundfile as sf
from scipy.signal import butter, fftconvolve, resample_poly, sosfilt
from script import spoken, timeline

SR = 48000
CUT, VOICES, OUT = sys.argv[1:]
SHEET = timeline(CUT)
CHORDS = SHEET["chords"]
LENGTH = SHEET["duration"]
N = LENGTH * SR
BEAT = 0.5
rng = np.random.default_rng(11)

LOGO = SHEET["at"].get(
    "reveal", SHEET["at"].get("auction")
)  # a clock ticks until the logo appears
CLAPS = SHEET["at"].get(
    "plugin", SHEET["at"].get("simulate", SHEET["at"].get("extensions"))
)


def hz(note: float) -> float:
    return 440 * 2 ** ((note - 69) / 12)


def band(x, low=None, high=None, order=2):
    if low:
        x = sosfilt(butter(order, low, "high", fs=SR, output="sos"), x, axis=0)
    if high:
        x = sosfilt(butter(order, high, fs=SR, output="sos"), x, axis=0)
    return x


def clock(seconds: float):
    return np.arange(int(seconds * SR)) / SR


def noise(seconds: float):
    return rng.standard_normal(int(seconds * SR))


def put(track, at: float, sound, gain=1.0, pan=0.0) -> None:
    """Add a mono sound at a time; pan runs from -1 to 1."""
    start = int(at * SR)
    if start < 0 or start >= N:
        return
    sound = sound[: N - start] * gain
    angle = (pan + 1) * np.pi / 4
    track[start : start + len(sound), 0] += sound * np.cos(angle) * 1.414
    track[start : start + len(sound), 1] += sound * np.sin(angle) * 1.414


def chord_at(t: float) -> list[int]:
    return [notes for start, notes in CHORDS if start <= t + 1e-6][-1]


def playing(t: float) -> bool:
    return any(a - 1e-6 <= t < b - 1e-6 for a, b in SHEET["beat"])


# ---------------------------------------------------------------- instruments
def pluck(note, seconds=0.9, bright=1.0):
    t = clock(seconds)
    f = hz(note)
    tone = np.sin(2 * np.pi * f * t)
    tone += 0.4 * bright * np.sin(4 * np.pi * f * t) * np.exp(-t * 14)
    tone += 0.18 * bright * np.sin(6 * np.pi * f * t) * np.exp(-t * 24)
    return tone * np.exp(-t * 6.5) * np.minimum(1, t / 0.003)


def kick(depth=1.0):
    t = clock(0.38)
    sweep = 2 * np.pi * (46 * t + 5.2 * depth * (1 - np.exp(-t * 34)))
    return np.sin(sweep) * np.exp(-t * 11) * np.minimum(1, t / 0.002)


def thud():
    t = clock(0.9)
    body = np.sin(2 * np.pi * (38 * t + 3.2 * (1 - np.exp(-t * 20)))) * np.exp(-t * 5.5)
    return body + 0.35 * band(noise(0.9), 90, 1200) * np.exp(-t * 26)


def shatter():
    t = clock(1.1)
    grit = band(noise(1.1), 700, 6500) * np.exp(-t * 13)
    drop = np.sin(2 * np.pi * (150 * t * np.exp(-t * 2.2))) * np.exp(-t * 4.5)
    return 0.55 * grit + 0.9 * drop + 0.6 * np.pad(thud(), (0, len(t) - int(0.9 * SR)))


def air(seconds, low, high, peak=0.6):
    u = np.linspace(0, 1, int(seconds * SR))
    shape = np.where(u < peak, (u / peak) ** 2.4, ((1 - u) / (1 - peak)) ** 1.6)
    return band(noise(seconds), low, high) * shape


def bell(notes, spread=0.045):
    out = np.zeros(int(2.2 * SR))
    for i, note in enumerate(notes):
        tone = pluck(note, 2.0, 0.5) + 0.5 * np.sin(
            2 * np.pi * hz(note) * clock(2.0)
        ) * np.exp(-clock(2.0) * 3)
        start = int(i * spread * SR)
        out[start : start + len(tone)] += tone[: len(out) - start]
    return out


def tap(tone=2600.0):
    t = clock(0.05)
    return (
        np.sin(2 * np.pi * tone * t) * 0.5 + 0.5 * band(noise(0.05), 1500, 7000)
    ) * np.exp(-t * 130)


# ---------------------------------------------------------------- music
pad, keys, low, drums, fx = (np.zeros((N, 2)) for _ in range(5))
for i, (start, notes) in enumerate(CHORDS):
    end = CHORDS[i + 1][0] if i + 1 < len(CHORDS) else LENGTH
    seconds = end - start + 0.5
    t = clock(seconds)
    shape = np.minimum(1, t / 0.35) * np.minimum(1, (seconds - t) / 0.5)
    for j, note in enumerate(notes[1:]):
        for side in (-1, 1):
            f = hz(note + 0.05 * side)
            phase = rng.uniform(0, 6.28)
            tone = np.sin(2 * np.pi * f * t + phase) + 0.3 * np.sin(
                4 * np.pi * f * t + phase
            )
            tone *= 1 + 0.18 * np.sin(2 * np.pi * (0.13 + 0.04 * j) * t + side)
            put(pad, start, tone * shape, 0.05, side * 0.75)
    hold = np.sin(2 * np.pi * hz(notes[0]) * t) + 0.25 * np.sin(
        4 * np.pi * hz(notes[0]) * t
    )
    put(low, start, hold * shape, 0.06 if playing(start) else 0.11)

for step in range(int(LENGTH / (BEAT / 2))):
    at = step * BEAT / 2
    notes = chord_at(at)
    if at < LOGO and at % BEAT == 0 and not 1.25 <= at < 2:  # a clock before the logo
        put(drums, at, tap(1700), 0.10, -0.2)
    if not playing(at):
        continue
    if at % 1 == 0:
        put(drums, at, kick(), 0.42)
    if at % 1 == 0.5 and at >= CLAPS:
        put(
            drums,
            at,
            band(noise(0.12), 1800, 7500) * np.exp(-clock(0.12) * 42),
            0.07,
            0.15,
        )
    put(
        drums,
        at,
        band(noise(0.05), 6000, 12000) * np.exp(-clock(0.05) * 90),
        0.028 if step % 2 else 0.045,
        0.3,
    )
    bass_t = clock(0.24)
    f = hz(notes[0] + (12 if step % 8 == 6 else 0))
    bass = (
        np.sin(2 * np.pi * f * bass_t) + 0.35 * np.sin(4 * np.pi * f * bass_t)
    ) * np.exp(-bass_t * 9)
    put(low, at, bass * np.minimum(1, bass_t / 0.004), 0.20)
    upper = notes[1:]
    note = upper[[0, 2, 1, 3, 2, 1, 3, 2][step % 8] % len(upper)] + 12
    put(keys, at, pluck(note), 0.055 if step % 4 else 0.085, 0.45 * np.sin(step * 1.7))

# ---------------------------------------------------------------- picture cues
coins, last_coin = 0, 0.0
for at, name in SHEET["cues"]:
    root = chord_at(at)
    if name == "step":
        put(fx, at, pluck(root[-1] + 12, 0.7), 0.16, 0.2)
    elif name == "pay":
        put(fx, at, bell([root[-1] + 12, root[-1] + 19], 0.07), 0.17)
    elif name == "pay2":
        put(fx, at, bell([68, 74, 75], 0.07), 0.2)
        put(fx, at, thud(), 0.35)
    elif name == "crash":
        put(fx, at, shatter(), 0.5)
    elif name == "hit":
        put(fx, at, thud(), 0.62)
        put(fx, at, pluck(38, 0.8, 1.6), 0.3)
    elif name == "slab":
        put(fx, at, air(0.3, 500, 3200, 0.75), 0.16)
        put(fx, at + 0.2, kick(0.6), 0.32)
    elif name == "land":
        put(fx, at, bell([root[1] + 12, root[2] + 12, root[-1] + 12]), 0.12)
    elif name == "key":
        put(fx, at, tap(2300), 0.10, -0.3)
    elif name == "type":
        for n in range(14):
            put(fx, at + n * 0.09, tap(2100 + 300 * (n % 3)), 0.07, -0.2)
    elif name == "dock":
        put(fx, at, thud(), 0.55)
        put(fx, at, bell([65, 72]), 0.13)
    elif name == "coin":
        coins = coins if at - last_coin < 1 else 0  # each scene counts from low
        last_coin = at
        put(fx, at, pluck(67 + coins, 0.6), 0.15, -0.5 + coins * 0.12)
        coins += 1
    elif name == "stop":
        put(fx, at, thud(), 0.8)
        put(fx, at, pluck(37, 1.2, 1.5), 0.3)
    elif name == "gate":
        put(fx, at, thud(), 0.34)
    elif name == "press":
        put(fx, at, tap(1500), 0.4)
    elif name == "open":
        put(fx, at, air(0.5, 700, 5000, 0.25), 0.15)
        put(fx, at, bell([65, 69, 72, 77]), 0.13)
    elif name == "deny":  # refused: a dull knock and a falling pair of notes
        put(fx, at, thud(), 0.5)
        put(fx, at, bell([63, 57], 0.09), 0.12)
    elif name == "rewind":
        put(fx, at, air(0.95, 500, 3800, 0.2)[::-1], 0.13)
        put(fx, at, bell([74, 70, 65, 62, 58], 0.14), 0.09)
    elif name == "wake":
        put(fx, at, bell([58, 62, 65, 70, 74], 0.06), 0.13)
    elif name == "burst":
        put(fx, at - 0.7, air(1.7, 400, 7000, 0.42), 0.22)
        put(fx, at, thud(), 0.5)
    elif name == "soft":
        put(fx, at, bell([root[2] + 12, root[-1] + 12]), 0.075)
for cut in SHEET["pans"]:  # the camera travelling
    put(fx, cut - 0.33, air(0.66, 350, 2600, 0.5), 0.085)
put(fx, SHEET["shots"][-1][1], air(0.8, 400, 6000, 0.85)[::-1], 0.10)

tail = clock(2.2)
room = band(
    rng.standard_normal((len(tail), 2)) * np.exp(-tail * 2.9)[:, None], 220, 5600
)
room /= np.sqrt((room**2).sum(0))


def reverb(x, amount):
    wet = np.stack([fftconvolve(x[:, k], room[:, k])[:N] for k in (0, 1)], 1)
    return x + amount * wet


# Pads and bass step back under each kick.
pump = np.ones(N)
for beat in range(LENGTH):
    if playing(beat):
        t = clock(0.3)
        start = beat * SR
        pump[start : start + len(t)] = 1 - 0.5 * np.exp(-t * 13)
bed = (band(reverb(pad, 0.35), None, 2600) + low) * pump[:, None]
bed += reverb(keys, 0.5) + reverb(drums, 0.06)
# On a crash the music is cut off, not faded.
for at, name in SHEET["cues"]:
    if name in ("crash", "stop"):
        a, b, c = int(at * SR), int((at + 0.08) * SR), int((at + 0.75) * SR)
        bed[a:b] *= np.linspace(1, 0.12, b - a)[:, None]
        bed[b:c] *= np.linspace(0.12, 1, c - b)[:, None]
effects = reverb(fx, 0.28)

# ---------------------------------------------------------------- voice and mix
speech = np.zeros(N)
speaking = np.zeros(N)
said = []
for start, line, name in SHEET["lines"]:
    audio, rate = sf.read(f"{VOICES}/{name}")
    audio = resample_poly(audio, SR // rate, 1)
    edge = int(0.012 * SR)
    audio[:edge] *= np.linspace(0, 1, edge)
    audio[-edge:] *= np.linspace(1, 0, edge)
    a = int(start * SR)
    speech[a : a + len(audio)] += audio
    speaking[max(0, a - int(0.12 * SR)) : a + len(audio) + int(0.15 * SR)] = 1
    said.append((start, round(start + len(audio) / SR, 2), spoken(line)))
speech = band(speech, 75)
speech += 0.12 * band(speech, 5000)
level = np.sqrt(band(speech**2, None, 12, 1).clip(0))
speech *= np.where(level > 0.06, (np.maximum(level, 1e-6) / 0.06) ** -0.35, 1)

meter = pyln.Meter(SR)
voice = np.stack([speech, speech], 1)
voice *= 10 ** ((-17 - meter.integrated_loudness(voice)) / 20)
voice += 0.05 * (reverb(voice, 1) - voice)
bed *= 10 ** ((-21.5 - meter.integrated_loudness(bed)) / 20)
effects *= 10 ** ((-23 - meter.integrated_loudness(effects)) / 20)
duck = band(speaking, None, 2.5, 1)
mix = (
    voice
    + bed * (10 ** (-7.5 * duck / 20))[:, None]
    + effects * (10 ** (-3.5 * duck / 20))[:, None]
)
fade = int(1.4 * SR)
mix[-fade:] *= (np.cos(np.linspace(0, np.pi / 2, fade)) ** 1.4)[:, None]
mix *= 10 ** ((-15.5 - meter.integrated_loudness(mix)) / 20)
hot = np.abs(mix) > 0.6
mix[hot] = np.sign(mix[hot]) * (0.6 + 0.17 * np.tanh((np.abs(mix[hot]) - 0.6) / 0.17))
sf.write(OUT, mix, SR, subtype="PCM_24")
print(
    f"{meter.integrated_loudness(mix):.1f} LUFS, peak {20 * np.log10(np.abs(mix).max()):.1f} dB"
)
for start, end, line in said:
    print(f"{start:6.2f} {end:6.2f}  {line}")
