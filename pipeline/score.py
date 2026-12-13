"""A small scored soundtrack for long-form episodes (numpy only, royalty-free, deterministic).

Instead of one loop under the whole video, each scene can switch the music *style* (it stays until
the next switch), and `none` cuts the music for a dramatic beat. Styles:

  pulse    low heartbeat + sparse high piano notes        (cold open)
  curious  light piano arpeggio over a soft pad, A minor   (explaining, discovery)
  tension  low ostinato + dissonant pad + heartbeat, D min (pressure, crisis)
  resolve  warm block chords + slow arpeggio, C major      (comeback, ending)
  none     silence

    score([(0.0, "pulse"), (47.2, "curious"), (301.5, "none"), (303.0, "tension")], total)
"""

from __future__ import annotations

import numpy as np

from .audio_fx import SR, _t

hz = lambda m: 440.0 * 2 ** ((m - 69) / 12)


def _piano(m: int, dur: float, vel: float = 1.0) -> np.ndarray:
    t = _t(dur)
    f = hz(m)
    x = np.zeros_like(t)
    for k, a in enumerate((1.0, 0.45, 0.25, 0.12, 0.07, 0.04), 1):
        x += a * np.sin(2 * np.pi * f * k * (1 + 0.0003 * k * k) * t) * np.exp(-t * (0.9 + 0.8 * k))
    return vel * x * np.minimum(1.0, t / 0.005)


def _pad(notes, dur: float, bright: float = 0.15) -> np.ndarray:
    t = _t(dur)
    x = np.zeros_like(t)
    for m in notes:
        for det in (-0.0025, 0.0025):
            x += np.sin(2 * np.pi * hz(m) * (1 + det) * t) + bright * np.sin(4 * np.pi * hz(m) * (1 + det) * t)
    a, r = int(min(1.2, dur / 3) * SR), int(min(1.4, dur / 3) * SR)
    env = np.ones_like(t)
    env[:a] = np.linspace(0, 1, a)
    env[-r:] = np.linspace(1, 0, r)
    return x * env * (1 + 0.08 * np.sin(2 * np.pi * 0.25 * t))


def _thump(dur: float = 0.5) -> np.ndarray:
    t = _t(dur)
    f = 55 * np.exp(-t * 6) + 38
    return np.sin(2 * np.pi * np.cumsum(f) / SR) * np.exp(-t * 9)


def _add(buf: np.ndarray, x: np.ndarray, at: float, gain: float = 1.0) -> None:
    i = int(at * SR)
    if i >= len(buf):
        return
    n = min(len(x), len(buf) - i)
    buf[i:i + n] += gain * x[:n]


def _norm(x: np.ndarray, rms: float) -> np.ndarray:
    return x / (np.sqrt(np.mean(x ** 2)) + 1e-9) * rms if np.any(x) else x


def _style(name: str, dur: float) -> np.ndarray:
    n = int(dur * SR)
    if name == "pulse":
        beat = 60 / 76
        pad, hits, keys = np.zeros(n), np.zeros(n), np.zeros(n)
        k = 0
        while k * 8 * beat < dur:
            _add(pad, _pad((45, 52, 57, 60), 8 * beat + 1.5, 0.08), k * 8 * beat)
            k += 1
        b = 0
        while b * beat < dur:
            if b % 4 in (0, 2):
                _add(hits, _thump(), b * beat, 1.0 if b % 4 == 0 else 0.6)
            if b % 2 == 0:
                _add(keys, _piano([76, 72, 74, 71][(b // 2) % 4], 2.5), b * beat + 0.02, 0.5)
            b += 1
        return _norm(pad, 1) * 0.45 + _norm(hits, 1) * 0.35 + _norm(keys, 1) * 0.3
    if name == "curious":
        beat = 60 / 84
        chords = [(45, 57, 60, 64, 67), (41, 57, 60, 64, 65), (48, 55, 60, 64, 67), (43, 55, 59, 62, 67)]
        pad, arp = np.zeros(n), np.zeros(n)
        k = 0
        while k * 4 * beat < dur:
            ch = chords[k % 4]
            t0 = k * 4 * beat
            _add(pad, _pad(ch[1:4], 4 * beat + 1.2, 0.1), t0)
            _add(arp, _piano(ch[0] - 12 + 12, 3.0), t0, 0.9)
            for e, idx in enumerate((1, 2, 3, 4, 3, 2, 4, 3)):
                if (k % 8 == 7) and e > 3:  # a breath every 8 bars
                    break
                _add(arp, _piano(ch[idx] + 12, 1.6), t0 + e * beat / 2, 0.55 if e % 2 else 0.75)
            k += 1
        return _norm(pad, 1) * 0.4 + _norm(arp, 1) * 0.5
    if name == "tension":
        beat = 60 / 70
        pad, low, hits = np.zeros(n), np.zeros(n), np.zeros(n)
        k = 0
        while k * 8 * beat < dur:
            _add(pad, _pad((50, 53, 57, 64) if k % 2 == 0 else (46, 50, 53, 64), 8 * beat + 1.5, 0.2), k * 8 * beat)
            k += 1
        e = 0
        while e * beat / 2 < dur:
            _add(low, _piano([38, 38, 41, 38, 38, 38, 40, 36][e % 8], 0.6), e * beat / 2, 0.8 if e % 2 == 0 else 0.5)
            if e % 8 == 0:
                _add(hits, _thump(0.6), e * beat / 2)
            e += 1
        return _norm(pad, 1) * 0.4 + _norm(low, 1) * 0.45 + _norm(hits, 1) * 0.3
    if name == "resolve":
        beat = 60 / 80
        chords = [(48, 60, 64, 67), (43, 59, 62, 67), (45, 60, 64, 69), (41, 57, 60, 65)]
        pad, keys = np.zeros(n), np.zeros(n)
        k = 0
        while k * 4 * beat < dur:
            ch = chords[k % 4]
            t0 = k * 4 * beat
            _add(pad, _pad(ch[1:], 4 * beat + 1.2, 0.12), t0)
            for m in ch:
                _add(keys, _piano(m, 3.5), t0, 0.5)
            for e, idx in enumerate((1, 2, 3, 2)):
                _add(keys, _piano(ch[idx] + 12, 2.0), t0 + (e + 0.5) * beat, 0.35)
            k += 1
        return _norm(pad, 1) * 0.45 + _norm(keys, 1) * 0.45
    return np.zeros(n)


def score(cues: list[tuple[float, str]], total: float, rms: float = 0.035) -> np.ndarray:
    """Overlap-add one segment per cue; `none` cuts quickly, music returning from silence fades in."""
    cues = sorted([(max(0.0, t), s) for t, s in cues if t < total]) or [(0.0, "curious")]
    if cues[0][0] > 0:
        cues.insert(0, (0.0, "none"))
    out = np.zeros(int(total * SR) + SR * 3)
    for i, (t0, name) in enumerate(cues):
        t1 = cues[i + 1][0] if i + 1 < len(cues) else total
        if name == "none" or t1 - t0 < 0.3:
            continue
        nxt = cues[i + 1][1] if i + 1 < len(cues) else None
        prev = cues[i - 1][1] if i > 0 else None
        fade_out = 0.25 if nxt == "none" else (2.0 if nxt is None else 1.4)
        fade_in = 0.05 if prev is None else (1.6 if prev == "none" else 1.4)
        seg = _norm(_style(name, t1 - t0 + fade_out), 1.0)
        a, r = int(fade_in * SR), int(fade_out * SR)
        seg[:a] *= np.linspace(0, 1, a)
        seg[-r:] *= np.linspace(1, 0, r)
        _add(out, seg, t0)
    out = out[: int(total * SR)]
    return _norm(out, rms) if np.any(out) else out
