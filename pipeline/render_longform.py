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

def _cue_time(words: list[dict[str, Any]], cue: str, lex: dict[str, str] | None = None) -> float | None:
    """Time of the first narration word(s) matching `cue` (several words allowed: "그 두")."""
    want = [t for t in (_norm(x) for x in (speak(cue, lex) if lex else cue).split()) if t]
    if not want:
        return None
    toks = [_norm(w["text"]) for w in words]
    head, rest = want[:-1], want[-1]
    for test in (lambda w, x: w == x, lambda w, x: w.startswith(x), lambda w, x: x in w):
        for i in range(len(toks) - len(head)):
            if all(toks[i + k] == h for k, h in enumerate(head)) and test(toks[i + len(head)], rest) \
                    if head else test(toks[i], rest):
                return words[i]["t"]
    return None


def resolve_cues(visual: Any, words: list[dict[str, Any]], start: float, where: str,
                 lex: dict[str, str] | None = None) -> Any:
    """Replace every `cue`/`<name>_cue` key with `at_s`/`<name>_at_s` (seconds from the scene start)."""
    if isinstance(visual, list):
        return [resolve_cues(x, words, start, where, lex) for x in visual]
    if not isinstance(visual, dict):
        return visual
    out: dict[str, Any] = {}
    for k, v in visual.items():
        if k == "cue" or k.endswith("_cue"):
            t = _cue_time(words, str(v))  # caption words are in written form (GPT-1이)
            if t is None and lex:
                t = _cue_time(words, str(v), lex)
            if t is None:
                print(f"[warn] {where}: cue '{v}' 를 내레이션에서 못 찾음 — 기본 타이밍 사용", file=sys.stderr)
                continue
            out[k[:-3] + "at_s"] = round(max(0.0, t - start - 0.08), 3)
        else:
            out[k] = resolve_cues(v, words, start, where, lex)
    return out


# ── narration helpers ────────────────────────────────────────

BEAT, BEAT_LONG = 0.38, 0.85


def _jit(text: str, salt: str) -> float:
    """Deterministic pseudo-random number in [0, 1) for a piece of text (same script → same read)."""
    import hashlib
    return int(hashlib.md5((salt + text).encode()).hexdigest()[:8], 16) / 0x100000000


def narration_plan(scenes: list[dict[str, Any]], lex: dict[str, str], vcfg: dict[str, Any], work: Path) -> list:
    """Per scene: TTS units [{text, path, cfg, after}] — one per sentence, with small pace/pitch changes."""
    base = float(str(vcfg.get("rate", "+0%")).rstrip("%"))
    plan = []
    for i, s in enumerate(scenes):
        narr = (s.get("narration") or "").strip()
        if not narr:
            plan.append(None)
            continue
        units = []
        parts = re.split(r"\s*(//?)\s*", narr)
        for j in range(0, len(parts), 2):
            seg = parts[j].strip()
            if not seg:
                continue
            sents = [x for x in re.split(r"(?<=[.?!])\s+(?=[^\s\"”’)])", seg) if x.strip()]
            for k, sent in enumerate(sents):
                r = base + round(_jit(sent, "rate") * 7 - 3)          # -3 … +3 % around the base pace
                if len(sent) < 14:
                    r -= 3                                            # short punch lines land slower
                pitch = round(_jit(sent, "pitch") * 5 - 3) + (2 if sent.rstrip().endswith("?") else 0)
                if k + 1 < len(sents):
                    after = 0.16 + _jit(sent, "gap") * 0.22               # breath between sentences
                elif j + 1 < len(parts):
                    beat = BEAT_LONG if parts[j + 1] == "//" else BEAT
                    after = beat * (0.85 + _jit(sent, "beat") * 0.3)
                else:
                    after = 0.0
                cfg = {**vcfg, "rate": f"{int(r):+d}%", "pitch": f"{int(pitch):+d}Hz"}
                units.append({"text": speak(sent, lex), "path": work / "audio" / f"{i:02d}-{j // 2}-{k}.mp3",
                              "cfg": cfg, "after": round(after, 3)})
        plan.append(units)
    return plan


def voice_chain(src: Path, out: Path, total: float) -> Path:
    """Make the synthetic read sit in a room: gentle EQ/compression, a faint early reflection,
    and pink-noise room tone underneath so pauses aren't digital silence."""
    fx = ("highpass=f=75,equalizer=f=170:t=q:w=1.1:g=1.2,equalizer=f=3300:t=q:w=1.3:g=1.6,"
          "equalizer=f=8000:t=q:w=1.8:g=-1.8,acompressor=threshold=-21dB:ratio=2.2:attack=9:release=140:makeup=1.4,"
          "aecho=0.92:0.7:13|27:0.06|0.035")
    room = f"anoisesrc=color=pink:amplitude=0.0011:sample_rate={SAMPLE_RATE}:seed=7,lowpass=f=5200,highpass=f=90,atrim=0:{total:.3f}"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-filter_complex",
                    f"[0:a]{fx}[v];{room}[n];[v][n]amix=inputs=2:normalize=0:duration=first[o]", "-map", "[o]",
                    "-ar", str(SAMPLE_RATE), "-ac", "1", str(out)], check=True)
    return out


def caption_text(narr: str) -> str:
    """Narration as shown in subtitles: beat marks become clause breaks (so a subtitle ends there)."""
    return re.sub(r"([.?!,…])?\s*//?\s*", lambda m: (m.group(1) or ",") + " ", narr).strip()


def trim_silence(pcm: bytes, thresh: int = 300, keep: float = 0.06) -> bytes:
    """Cut the TTS engine's own leading/trailing silence so beat pauses are exactly what the script says."""
    import numpy as np
    x = np.frombuffer(pcm, dtype="<i2")
    loud = np.nonzero(np.abs(x) > thresh)[0]
    if not len(loud):
        return pcm
    k = int(keep * SAMPLE_RATE)
    return x[max(0, loud[0] - k): min(len(x), loud[-1] + k)].tobytes()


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

    # 1) narration per scene; " / " and " // " in the text are beats (short / long pauses).
    #    Each sentence is its own TTS call with a slightly different pace/pitch and an uneven breath after it,
    #    so the read doesn't come out as one flat, perfectly even take.
    print(f"[longform] TTS ({vcfg['tts']}, {vcfg['voice']} {vcfg['rate']}) for {len(scenes)} scenes...", file=sys.stderr)
    lex = load_lexicon(spec)
    plan = narration_plan(scenes, lex, vcfg, work)
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(4) as ex:   # fill the TTS cache in parallel; the loop below then reads it in order
        list(ex.map(lambda u: tts_cached(u["text"], u["path"], u["cfg"]), [u for sc in plan if sc for u in sc]))
    raw, pcm = [], []
    for i, s in enumerate(scenes):
        if not plan[i]:  # silent card (chapter title)
            raw.append((None, None))
            pcm.append(silence(float((s.get("visual") or {}).get("hold", 2.8))))
            continue
        buf, words, t0 = bytearray(), [], 0.0
        for u in plan[i]:
            p, w = tts_cached(u["text"], u["path"], u["cfg"])
            b_ = trim_silence(decode_pcm(p))
            words += [(a + t0, e + t0, x) for a, e, x in (w or [])]
            buf += b_
            t0 += len(b_) / 2 / SAMPLE_RATE
            if u["after"]:
                buf += silence(u["after"])
                t0 += u["after"]
        raw.append((None, words or None))
        pcm.append(bytes(buf))

    # 2) timeline (per-scene pause_after overrides the default gap)
    audio = bytearray(silence(LEAD))
    timeline, t = [], LEAD
    for i, b in enumerate(pcm):
        d = len(b) / 2 / SAMPLE_RATE
        timeline.append((t, t + d))
        audio += b
        pad = float(scenes[i].get("pause_after", gap)) if i < len(pcm) - 1 else TAIL
        audio += silence(pad)
        t += d + pad
    total = t
    voice_wav = work / "voice.wav"
    with wave.open(str(voice_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(bytes(audio))
    voice_wav = voice_chain(voice_wav, work / "voice-room.wav", total)
    starts = [0.0] + [max(0.0, a - 0.25) for a, _ in timeline[1:]]
    ends = starts[1:] + [total]
    cap_scenes = [{"narration": caption_text(s.get("narration") or "")} for s in scenes]
    captions = build_captions(cap_scenes, raw, timeline, ends, 1.0, lex, max_chars=int(vcfg.get("caption_chars", 26)))

    stage_scenes, music_cues = [], []
    for i, s in enumerate(scenes):
        words = [w for c in captions if starts[i] <= c["start"] < ends[i] for w in c["words"]]
        sc = resolve_cues({k: v for k, v in s.items() if k in ("visual", "music_cue")}, words, starts[i], f"scene {i}", lex)
        stage_scenes.append({"start": starts[i], "end": ends[i], "headline": s.get("headline", ""), "act": s.get("act", ""),
                             "source": s.get("source", ""), "visual": sc.get("visual") or {}})
        if s.get("music"):
            music_cues.append((starts[i] + float(sc.get("music_at_s", 0.0)), str(s["music"])))
    # real source footage (web pages, PDF pages, images, GIFs) — resolved in one batch, cached in build/assets/
    from .sources import resolve_all
    thumb_spec = dict(spec.get("thumbnail") or {})
    resolved = resolve_all([sc["visual"] for sc in stage_scenes] + [thumb_spec])
    for sc, v in zip(stage_scenes, resolved):
        sc["visual"] = v
    thumb_spec = resolved[-1]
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
            if music_cues and spec.get("music_tracks"):
                from .music_bed import build_bed
                mvcfg["music"] = str(build_bed(music_cues, total, spec["music_tracks"], work / "music-bed.wav").relative_to(ROOT))
                mvcfg["music_db"] = spec.get("music_db", mvcfg.get("music_db", 0))
            elif music_cues:
                from .audio_fx import write_wav
                from .score import score
                mvcfg["music"] = str(write_wav(work / "score.wav", score(music_cues, total)).relative_to(ROOT))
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
        if thumb_spec:
            page.evaluate("th => window.thumb(th)", thumb_spec)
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


# YouTube's "altered or synthetic content" label targets realistic fakes, not a synthetic narrator;
# a one-line note is still the honest default. Set `disclosure: ""` in the spec to drop it.
DISCLOSURE = "※ 내레이션은 AI 합성 음성입니다."


def music_credits(spec: dict[str, Any]) -> list[str]:
    if not spec.get("music_tracks"):
        return []
    from .music_bed import credits
    return credits(spec["music_tracks"], {str(s["music"]) for s in spec["scenes"] if s.get("music")})


def youtube_text(spec: dict[str, Any], starts: list[float]) -> str:
    desc = [ln for ln in spec["description"].strip().splitlines() if not re.match(r"^\d\d:\d\d ", ln.strip())]
    while desc and not desc[-1].strip():
        desc.pop()
    chap = [f"{t} {label}" for t, label in chapters(spec, starts)]
    tags = " ".join("#" + t.replace(" ", "") for t in spec.get("tags", [])[:6])
    return "\n".join([f"[제목] {spec['title']}", "", "[설명]"] + desc + ["", "⏱ 챕터"] + chap
                     + ["", "📚 참고 자료"] + [f"- {x}" for x in spec.get("sources", [])]
                     + (["", "🎵 음악"] + music_credits(spec) if music_credits(spec) else [])
                     + ([ "", str(spec.get("disclosure", DISCLOSURE)).strip()] if spec.get("disclosure", DISCLOSURE) else [])
                     + ["", tags,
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
