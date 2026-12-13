#!/usr/bin/env python3
"""Render a 16:9 long-form episode (e.g. 기술 전쟁사) from an episode spec (techwar/<stem>.yml).

Same engine as the Shorts renderer: edge-tts narration with word timings → karaoke captions,
an HTML/SVG motion-graphics stage (pipeline/video/longform.html) captured frame by frame with
Playwright, a ducked music bed + synced SFX, loudness-normalised to -14 LUFS.

Scene visuals may carry `cue: "<word>"` (or `<name>_cue`): the renderer finds that word in the
scene's narration and passes its time as `at_s` (`<name>_at_s`), so motion lands on the spoken word.

    SHORTS_CHROMIUM=/opt/pw-browsers/chromium python -m pipeline.render_longform techwar/ep01-transformer.yml [--fast] [--sheet-only]

Outputs (build/<stem>/ is not committed; previews are)
  build/<stem>/<stem>.mp4            the video
  build/<stem>/script.md             timeline with real timings + sources (review)
  build/<stem>/youtube.txt           title / description with real chapter times / tags
  techwar/previews/<stem>-thumb.jpg  1280x720 thumbnail
  techwar/previews/<stem>-sheet.jpg  contact sheet of every scene
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
import wave
from pathlib import Path
from typing import Any

from PIL import Image

from .common import BUILD_DIR, ROOT, load_config, load_spec
from .pronounce import load_lexicon, speak
from .render_video import (SAMPLE_RATE, _norm, build_captions, decode_pcm, ensure_fonts, mix_plan, silence,
                           tts_cached)

STAGE = ROOT / "pipeline" / "video" / "longform.html"
PREVIEWS = ROOT / "techwar" / "previews"
LEAD, TAIL = 0.6, 2.2


# ── cues: visual timing anchored to narration words ──────────

def _cue_time(words: list[dict[str, Any]], cue: str) -> float | None:
    want = _norm(cue)
    for test in (lambda w: w == want, lambda w: w.startswith(want), lambda w: want in w):
        for w in words:
            if test(_norm(w["text"])):
                return w["t"]
    return None


def resolve_cues(visual: Any, words: list[dict[str, Any]], start: float, where: str) -> Any:
    """Replace every `cue`/`<name>_cue` key with `at_s`/`<name>_at_s` (seconds from the scene start)."""
    if isinstance(visual, list):
        return [resolve_cues(x, words, start, where) for x in visual]
    if not isinstance(visual, dict):
        return visual
    out: dict[str, Any] = {}
    for k, v in visual.items():
        if k == "cue" or k.endswith("_cue"):
            t = _cue_time(words, str(v))
            if t is None:
                print(f"[warn] {where}: cue '{v}' 를 내레이션에서 못 찾음 — 기본 타이밍 사용", file=sys.stderr)
                continue
            out[k[:-3] + "at_s"] = round(max(0.0, t - start - 0.08), 3)
        else:
            out[k] = resolve_cues(v, words, start, where)
    return out


# ── music: a slower minor bed for documentaries ──────────────

def documentary_bed(total: float):
    """Dm – B♭ – F – C pad with a sparse quarter-note pluck; darker and calmer than the Shorts bed."""
    import numpy as np
    from .audio_fx import SR, _env, _t

    bpm = 70
    beat = 60 / bpm
    chord_len = 4 * beat
    chords = [(50, 53, 57, 62), (46, 50, 53, 58), (53, 57, 60, 65), (48, 52, 55, 60)]
    hz = lambda m: 440 * 2 ** ((m - 69) / 12)
    n = int(total * SR)
    pad, arp = np.zeros(n + SR * 2), np.zeros(n + SR * 2)
    t_chord = _t(chord_len + 0.8)
    k = 0
    while k * chord_len < total:
        notes = chords[k % len(chords)]
        seg = np.zeros(len(t_chord))
        for m in notes:
            f = hz(m - 12)
            for det in (-0.002, 0.002):
                seg += np.sin(2 * np.pi * f * (1 + det) * t_chord) + 0.18 * np.sin(4 * np.pi * f * (1 + det) * t_chord)
        seg += 0.6 * np.sin(2 * np.pi * hz(notes[0] - 24) * t_chord)  # low root
        seg *= _env(len(seg), 0.9, 0.9)
        i = int(k * chord_len * SR)
        pad[i:i + len(seg)] += seg[: len(pad) - i]
        for e in range(4):
            m = notes[[0, 2, 3, 1][e]] + 12
            tp = _t(beat * 1.4)
            pluck = (np.sin(2 * np.pi * hz(m) * tp) + 0.15 * np.sin(4 * np.pi * hz(m) * tp)) * np.exp(-tp * 4)
            j = i + int(e * beat * SR)
            arp[j:j + len(pluck)] += (0.8 if e == 0 else 0.5) * pluck[: max(0, len(arp) - j)]
        k += 1
    x = pad[:n] / (np.abs(pad).max() + 1e-9) * 0.6 + arp[:n] / (np.abs(arp).max() + 1e-9) * 0.2
    fade = np.ones(n)
    fi, fo = int(2.0 * SR), int(2.5 * SR)
    fade[:fi] = np.linspace(0, 1, fi)
    fade[-fo:] = np.linspace(1, 0, fo)
    x *= fade
    return x / (np.sqrt(np.mean(x ** 2)) + 1e-9) * 0.035


# ── main render ──────────────────────────────────────────────

def _ts(sec: float) -> str:
    return f"{int(sec // 60):02d}:{int(sec % 60):02d}"


def render(spec_path: Path, fast: bool = False, sheet_only: bool = False) -> dict[str, Any]:
    from playwright.sync_api import sync_playwright

    cfg = load_config()
    vcfg = dict(cfg["longform"])
    W, H, FPS = vcfg["width"], vcfg["height"], vcfg["fps"]
    gap = float(vcfg.get("gap", 0.55))
    spec = load_spec(spec_path)
    stem = spec["stem"]
    scenes = spec["scenes"]
    work = BUILD_DIR / stem
    (work / "audio").mkdir(parents=True, exist_ok=True)
    ensure_fonts()

    # 1) narration per scene
    print(f"[longform] TTS ({vcfg['tts']}, {vcfg['voice']} {vcfg['rate']}) for {len(scenes)} scenes...", file=sys.stderr)
    lex = load_lexicon(spec)
    raw = [tts_cached(speak(s["narration"], lex), work / "audio" / f"{i:02d}.mp3", vcfg) for i, s in enumerate(scenes)]
    pcm = [decode_pcm(p) for p, _ in raw]

    # 2) timeline
    audio = bytearray(silence(LEAD))
    timeline, t = [], LEAD
    for i, b in enumerate(pcm):
        d = len(b) / 2 / SAMPLE_RATE
        timeline.append((t, t + d))
        audio += b
        pad = gap if i < len(pcm) - 1 else TAIL
        audio += silence(pad)
        t += d + pad
    total = t
    voice_wav = work / "voice.wav"
    with wave.open(str(voice_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(bytes(audio))
    starts = [0.0] + [max(0.0, a - 0.25) for a, _ in timeline[1:]]
    ends = starts[1:] + [total]
    captions = build_captions(scenes, raw, timeline, ends, 1.0, lex, max_chars=int(vcfg.get("caption_chars", 30)))

    stage_scenes = []
    for i, s in enumerate(scenes):
        words = [w for c in captions if starts[i] <= c["start"] < ends[i] for w in c["words"]]
        stage_scenes.append({"start": starts[i], "end": ends[i], "headline": s.get("headline", ""), "act": s.get("act", ""),
                             "source": s.get("source", ""),
                             "visual": resolve_cues(s.get("visual") or {}, words, starts[i], f"scene {i}")})
    data = {"total": total, "series": spec.get("series", ""), "episode": spec.get("episode", 1),
            "scenes": stage_scenes, "captions": captions}
    (work / "stage-data.json").write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")

    # 3) frames → ffmpeg
    out_mp4 = work / f"{stem}.mp4"
    n_frames = int(math.ceil(total * FPS))
    print(f"[longform] {n_frames} frames ({total:.1f}s = {_ts(total)})...", file=sys.stderr)
    PREVIEWS.mkdir(parents=True, exist_ok=True)
    thumb = PREVIEWS / f"{stem}-thumb.jpg"
    sheet_path = PREVIEWS / f"{stem}-sheet.jpg"
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("SHORTS_CHROMIUM") or None)
        page = browser.new_page(viewport={"width": W, "height": H})
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(STAGE.as_uri())
        page.evaluate("d => window.setup(d)", data)
        events = page.evaluate("() => window.collectEvents()")
        (work / "sfx-events.json").write_text(json.dumps(events, ensure_ascii=False, indent=1), encoding="utf-8")
        if not sheet_only:
            mvcfg = dict(vcfg)
            if vcfg.get("music") == "synth" and vcfg.get("music_style") == "documentary":
                from .audio_fx import write_wav
                mvcfg["music"] = str(write_wav(work / "music-doc.wav", documentary_bed(total)).relative_to(ROOT))
            audio_inputs, fc = mix_plan(work, voice_wav, total, events, mvcfg)
            cmd = (["ffmpeg", "-y", "-loglevel", "error",
                    "-f", "image2pipe", "-framerate", str(FPS), "-c:v", "mjpeg", "-i", "-"] + audio_inputs
                   + ["-filter_complex", fc, "-map", "0:v", "-map", "[a]",
                      "-c:v", "libx264", "-preset", "veryfast" if fast else "medium", "-crf", "20", "-pix_fmt", "yuv420p",
                      "-r", str(FPS), "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", "-t", f"{total:.3f}",
                      str(out_mp4)])
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
            try:
                for fi in range(n_frames):
                    page.evaluate("t => window.renderAt(t)", fi / FPS)
                    proc.stdin.write(page.screenshot(type="jpeg", quality=90))
                    if fi % (FPS * 30) == 0:
                        print(f"[longform]   {_ts(fi / FPS)} / {_ts(total)}", file=sys.stderr, flush=True)
            finally:
                proc.stdin.close()
            if proc.wait() != 0:
                raise RuntimeError("ffmpeg 인코딩 실패")
        if errors:
            raise RuntimeError("스테이지 JS 오류: " + " | ".join(errors[:3]))

        # 4) previews: contact sheet, then thumbnail (thumb() repaints the page)
        tiles = []
        for i in range(len(scenes)):
            tt = min(ends[i] - 0.1, starts[i] + max(3.0, (ends[i] - starts[i]) * 0.8))
            page.evaluate("t => window.renderAt(t)", tt)
            tile = work / f"tile{i:02d}.jpg"
            page.screenshot(path=str(tile), type="jpeg", quality=88)
            tiles.append(Image.open(tile).resize((480, 270), Image.LANCZOS))
        if errors:
            raise RuntimeError("스테이지 JS 오류: " + " | ".join(errors[:3]))
        if spec.get("thumbnail"):
            page.evaluate("th => window.thumb(th)", spec["thumbnail"])
            big = work / "thumb-1920.png"
            page.screenshot(path=str(big))
            Image.open(big).convert("RGB").resize((1280, 720), Image.LANCZOS).save(thumb, quality=90)
        browser.close()

    cols = 4
    rows = math.ceil(len(tiles) / cols)
    sheet = Image.new("RGB", (cols * 480 + (cols + 1) * 12, rows * 270 + (rows + 1) * 12), (30, 34, 40))
    for i, tile in enumerate(tiles):
        sheet.paste(tile, (12 + (i % cols) * 492, 12 + (i // cols) * 282))
    sheet.save(sheet_path, quality=80)

    (work / "script.md").write_text(script_markdown(spec, list(zip(starts, ends)), total), encoding="utf-8")
    (work / "youtube.txt").write_text(youtube_text(spec, starts), encoding="utf-8")
    result = {"video": None if sheet_only else str(out_mp4), "thumb": str(thumb), "sheet": str(sheet_path),
              "script": str(work / "script.md"), "youtube": str(work / "youtube.txt"), "duration": round(total, 2)}
    print(json.dumps(result, ensure_ascii=False), file=sys.stderr)
    return result


def chapters(spec: dict[str, Any], starts: list[float]) -> list[tuple[str, str]]:
    out, last = [], None
    for s, t in zip(spec["scenes"], starts):
        act = s.get("act", "")
        if act != last:
            out.append((_ts(t), act))
            last = act
    return out


def script_markdown(spec: dict[str, Any], timings, total: float) -> str:
    out = [f"# 🎬 {spec['series']} EP.{spec['episode']:02d} — {spec['title']}", "",
           f"- **러닝타임**: {_ts(total)} ({total:.1f}초) · 16:9 롱폼", "",
           "| 시간 | 막 | 시각화 | 화면 제목 | 내레이션 | 출처 표기 |", "|---|---|---|---|---|---|"]
    for (a, b), s in zip(timings, spec["scenes"]):
        cell = lambda x: str(x or "").replace("\n", " ").replace("|", "\\|").replace("**", "")
        out.append(f"| {_ts(a)}~{_ts(b)} | {cell(s.get('act'))} | `{(s.get('visual') or {}).get('type', '-')}` | {cell(s.get('headline'))} "
                   f"| {cell(s['narration'])} | {cell(s.get('source'))} |")
    out += ["", "## 참고 자료", ""] + [f"- {x}" for x in spec.get("sources", [])]
    return "\n".join(out) + "\n"


def youtube_text(spec: dict[str, Any], starts: list[float]) -> str:
    desc = [ln for ln in spec["description"].strip().splitlines() if not re.match(r"^\d\d:\d\d ", ln.strip())]
    while desc and not desc[-1].strip():
        desc.pop()
    chap = [f"{t} {label}" for t, label in chapters(spec, starts)]
    tags = " ".join("#" + t.replace(" ", "") for t in spec.get("tags", [])[:6])
    return "\n".join([f"[제목] {spec['title']}", "", "[설명]"] + desc + ["", "⏱ 챕터"] + chap
                     + ["", "📚 참고 자료"] + [f"- {x}" for x in spec.get("sources", [])]
                     + ["", "※ 대본은 공개 자료를 바탕으로 AI(Claude)의 도움을 받아 작성했고, 내레이션은 AI 음성입니다.", "", tags,
                        "", "[태그] " + ", ".join(spec.get("tags", []))]) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser(description="Render a 16:9 long-form episode")
    ap.add_argument("spec", type=Path)
    ap.add_argument("--fast", action="store_true", help="faster, slightly larger encode")
    ap.add_argument("--sheet-only", action="store_true", help="only the contact sheet + thumbnail (no video)")
    args = ap.parse_args()
    render(args.spec, fast=args.fast, sheet_only=args.sheet_only)


if __name__ == "__main__":
    main()
