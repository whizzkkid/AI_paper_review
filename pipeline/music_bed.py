"""Music bed from real (CC BY) tracks: one track per stretch of the video, crossfaded where the mood changes.

The spec maps mood names to files (`music_tracks: {curious: "Investigations.mp3", ...}`, looked up in
build/assets/music/) and scenes switch mood with `music: <name>` (`none` = silence). Each stretch starts its
track from `start` seconds (per-track offset, so a track can begin on a quieter bar), loops if it runs out,
and is levelled to the same RMS so the ducking in mix_plan behaves the same for every track.
"""

from __future__ import annotations

import subprocess
import wave
from pathlib import Path
from typing import Any

import numpy as np

from .common import BUILD_DIR

SR = 48000
MUSIC_DIR = BUILD_DIR / "assets" / "music"
TARGET_RMS = 10 ** (-23 / 20)   # music bed level before the mixer's own gain/ducking
FADE_IN, XFADE = 1.6, 2.4


def _decode(path: Path) -> np.ndarray:
    raw = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", str(path), "-ar", str(SR), "-ac", "2", "-f", "f32le", "-"],
                         check=True, capture_output=True).stdout
    return np.frombuffer(raw, dtype=np.float32).reshape(-1, 2).copy()


def _level(x: np.ndarray) -> np.ndarray:
    # RMS of the louder half of the track (quiet intros shouldn't make the whole track loud)
    blk = SR // 2
    n = len(x) // blk
    if n < 2:
        return x
    r = np.sqrt((x[: n * blk].reshape(n, blk, 2) ** 2).mean(axis=(1, 2)))
    ref = float(np.median(np.sort(r)[n // 2:])) or 1e-6
    return x * (TARGET_RMS / ref)


def build_bed(cues: list[tuple[float, str]], total: float, tracks: dict[str, Any], out: Path) -> Path:
    """cues: [(time_s, mood)] in any order; tracks: mood → file name or {file, start}."""
    n = int(total * SR) + SR
    bed = np.zeros((n, 2), dtype=np.float32)
    cues = sorted(cues)
    cache: dict[str, np.ndarray] = {}
    for k, (t0, mood) in enumerate(cues):
        t1 = cues[k + 1][0] if k + 1 < len(cues) else total
        spec = tracks.get(mood)
        if mood == "none" or not spec or t1 <= t0:
            continue
        spec = spec if isinstance(spec, dict) else {"file": spec}
        f = MUSIC_DIR / spec["file"]
        if f.name not in cache:
            cache[f.name] = _level(_decode(f))
        src = cache[f.name][int(float(spec.get("start", 0)) * SR):]
        a, b = int(t0 * SR), min(n, int((t1 + (XFADE if k + 1 < len(cues) else 0)) * SR))
        length = b - a
        reps = int(np.ceil(length / len(src)))
        seg = np.tile(src, (reps, 1))[:length].copy()
        fi = min(length, int(FADE_IN * SR))
        seg[:fi] *= np.linspace(0, 1, fi, dtype=np.float32)[:, None]
        if k + 1 < len(cues):
            fo = min(length, int(XFADE * SR))
            seg[-fo:] *= np.linspace(1, 0, fo, dtype=np.float32)[:, None]
        bed[a:b] += seg
    end = int(total * SR)
    tail = min(end, int(2.5 * SR))
    bed[end - tail:end] *= np.linspace(1, 0, tail, dtype=np.float32)[:, None]
    bed[end:] = 0
    pcm = (np.clip(bed[:end], -1, 1) * 32767).astype(np.int16)
    with wave.open(str(out), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(SR)
        wf.writeframes(pcm.tobytes())
    return out


def credits(tracks: dict[str, Any], used: set[str]) -> list[str]:
    """YouTube description lines for the CC BY tracks actually used."""
    out = []
    for mood, spec in tracks.items():
        if mood not in used:
            continue
        name = Path((spec if isinstance(spec, dict) else {"file": spec})["file"]).stem
        line = f'"{name}" Kevin MacLeod (incompetech.com) · Licensed under Creative Commons: By Attribution 4.0 · http://creativecommons.org/licenses/by/4.0/'
        if line not in out:
            out.append(line)
    return out
