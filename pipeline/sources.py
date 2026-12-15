"""Real source footage for long-form scenes: web pages, PDF pages and images, with text located for on-screen marks.

A visual's `image` names the source:

    arxiv:1706.03762#3            page 3 of an arXiv paper
    pdf:https://…/paper.pdf#1     page 1 of any PDF
    web:https://…/post/           a region of a web page (visual.clip picks it, see below)
    img:https://…/photo.jpg       an image file (GIFs: visual.frame = seconds into the animation)

`frames: {url: "https://…/anim.gif", fps: 12, max: 120}` plays an animated GIF/video as a looping frame sequence
(frames.srcs is filled in; `image` defaults to its first frame).

Anything in the visual that says `text: "…"` (marks, camera keyframes) is looked up in that source and gets its
position filled in as page fractions, so a spec never needs hand-measured coordinates:

    marks:  [{type: box|hl|underline|circle, text: "biggest leap forward", cue: "도약"}]  →  rects: [[x,y,w,h], …]
    camera: [{text: "one in 10 searches", w: 0.6, cue: "10건"}]                          →  center: [cx, cy]

`clip` for web pages: {from: "text", to: "text"} (the region from the first text's block to the second's),
or {selector: "css", index: 0}; `pad` adds page pixels around it. Results are cached in build/assets/.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from pathlib import Path
from typing import Any

from PIL import Image

from .common import BUILD_DIR, http_get

ASSETS = BUILD_DIR / "assets"
WEB_WIDTH = 1200          # CSS px the page is laid out at
WEB_SCALE = 2             # device pixel ratio of the capture


def _key(*parts: Any) -> str:
    return hashlib.sha1(json.dumps(parts, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]


def _texts(visual: dict[str, Any]) -> list[str]:
    out = []
    for group in ("marks", "camera"):
        for m in visual.get(group) or []:
            if isinstance(m, dict) and m.get("text"):
                out.append(str(m["text"]))
    return sorted(set(out))


# ── PDF pages ────────────────────────────────────────────────

def _pdf_file(url: str) -> Path:
    d = ASSETS / f"pdf-{_key(url)}"
    d.mkdir(parents=True, exist_ok=True)
    path = d / "doc.pdf"
    if not path.exists() or path.stat().st_size < 10_000:
        data = http_get(url, timeout=180)
        if not data.startswith(b"%PDF"):
            raise ValueError(f"{url} 가 PDF가 아닙니다.")
        path.write_bytes(data)
    return path


def _norm_word(w: str) -> str:
    return re.sub(r"[^\w]", "", w.lower())


def _pdf_words(pdf: Path, page: int) -> tuple[float, float, list[tuple[str, float, float, float, float]]]:
    html = subprocess.run(["pdftotext", "-bbox", "-f", str(page), "-l", str(page), str(pdf), "-"],
                          check=True, capture_output=True, text=True).stdout
    m = re.search(r'<page width="([\d.]+)" height="([\d.]+)"', html)
    pw, ph = float(m.group(1)), float(m.group(2))
    words = [(w, float(a), float(b), float(c), float(d)) for a, b, c, d, w in
             re.findall(r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)">(.*?)</word>', html)]
    return pw, ph, words


def _line_rects(boxes: list[tuple[float, float, float, float]]) -> list[list[float]]:
    """Merge word boxes (x0,y0,x1,y1) into one rect per text line."""
    lines: list[list[float]] = []
    for x0, y0, x1, y1 in boxes:
        for ln in lines:
            if abs(ln[1] - y0) < (y1 - y0) * 0.5:
                ln[0], ln[1], ln[2], ln[3] = min(ln[0], x0), min(ln[1], y0), max(ln[2], x1), max(ln[3], y1)
                break
        else:
            lines.append([x0, y0, x1, y1])
    return [[a, b, c - a, d - b] for a, b, c, d in lines]


def _find_pdf_text(words, phrase: str) -> list[list[float]]:
    want = [t for t in (_norm_word(x) for x in phrase.split()) if t]
    toks = [_norm_word(w[0]) for w in words]
    for i in range(len(toks)):
        if toks[i].endswith(want[0]) or (len(want) == 1 and want[0] in toks[i]):
            ok = all(i + k < len(toks) and (toks[i + k] == t or (k == len(want) - 1 and toks[i + k].startswith(t)))
                     for k, t in enumerate(want[1:], 1))
            if ok:
                return _line_rects([w[1:] for w in words[i:i + len(want)]])
    return []


def _pdf_source(pdf: Path, page: int, texts: list[str]) -> dict[str, Any]:
    png = pdf.parent / f"page{page}@300.png"
    if not png.exists():
        subprocess.run(["pdftoppm", "-png", "-r", "300", "-f", str(page), "-l", str(page), "-singlefile", str(pdf),
                        str(png.with_suffix(""))], check=True, capture_output=True)
    w, h = Image.open(png).size
    pw, ph, words = _pdf_words(pdf, page)
    found = {t: [[x / pw, y / ph, ww / pw, hh / ph] for x, y, ww, hh in _find_pdf_text(words, t)] for t in texts}
    return {"src": png.resolve().as_uri(), "w": w, "h": h, "texts": found}


# ── web pages ────────────────────────────────────────────────

_FIND_JS = r"""
([texts, clip]) => {
  // drop cookie bars / sticky headers so the capture looks like a reader's screen
  document.querySelectorAll('[class*="cookie" i],[id*="cookie" i],[class*="consent" i],[class*="banner" i][role="dialog"]').forEach(e => e.remove());
  document.querySelectorAll('*').forEach(e => { const s = getComputedStyle(e);
    if (s.position === 'fixed') e.style.setProperty('visibility', 'hidden', 'important');
    else if (s.position === 'sticky') e.style.setProperty('position', 'static', 'important'); });
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  const nodes = []; let all = '';
  while (walker.nextNode()) { const n = walker.currentNode; const st = n.parentElement && getComputedStyle(n.parentElement);
    if (!st || st.visibility === 'hidden' || !n.parentElement.checkVisibility() || !n.textContent) continue;
    nodes.push([n, all.length]); all += n.textContent; }
  const esc = s => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&').replace(/\s+/g, '\\s*').replace(/['’]/g, "['’]").replace(/["“”]/g, '["“”]');
  const locate = (pos) => { let lo = 0, hi = nodes.length - 1;
    while (lo < hi) { const mid = (lo + hi + 1) >> 1; if (nodes[mid][1] <= pos) lo = mid; else hi = mid - 1; }
    return [nodes[lo][0], pos - nodes[lo][1]]; };
  const rangeOf = (t) => { const m = new RegExp(esc(t)).exec(all); if (!m) return null;
    const r = document.createRange(); const [a, ao] = locate(m.index), [b, bo] = locate(m.index + m[0].length - 1);
    r.setStart(a, ao); r.setEnd(b, bo + 1); return r; };
  const rectsOf = (t) => { const r = rangeOf(t); if (!r) return [];
    const lines = [];
    for (const q of r.getClientRects()) { if (q.width < 1 || q.height < 1) continue;
      const y = q.top + scrollY, x = q.left + scrollX, L = lines.find(l => Math.abs(l[1] - y) < q.height * .5);
      if (L) { const x1 = Math.max(L[0] + L[2], x + q.width); L[0] = Math.min(L[0], x); L[2] = x1 - L[0]; L[3] = Math.max(L[3], q.height); }
      else lines.push([x, y, q.width, q.height]); }
    return lines; };
  const block = (t) => { const r = rangeOf(t); if (!r) return null;
    const el = r.startContainer.parentElement; const blk = el.closest('p,h1,h2,h3,figure,li') || el;
    const q = blk.getBoundingClientRect(); return [q.left + scrollX, q.top + scrollY, q.width, q.height]; };
  let region = null;
  if (clip.selector) { const el = document.querySelectorAll(clip.selector)[clip.index || 0];
    if (el) { const r = el.getBoundingClientRect(); region = [r.left + scrollX, r.top + scrollY, r.width, r.height]; } }
  else if (clip.from) { const a = block(clip.from), b = block(clip.to || clip.from);
    if (a && b) { const x0 = Math.min(a[0], b[0]), y0 = a[1], x1 = Math.max(a[0] + a[2], b[0] + b[2]), y1 = b[1] + b[3];
      region = [x0, y0, x1 - x0, y1 - y0]; } }
  const found = {}; for (const t of texts) found[t] = rectsOf(t);
  return { region, found, height: document.documentElement.scrollHeight };
}
"""


VIEW_H = 1000


def _stitch(page, out: Path, x: float, y: float, w: float, h: float) -> None:
    """Screenshot a page region by scrolling through it a viewport at a time.
    (Full-page capture resizes the viewport, which makes many sites re-lay out mid-capture.)"""
    canvas = Image.new("RGB", (round(w * WEB_SCALE), round(h * WEB_SCALE)), "white")
    top = y
    while top < y + h - 0.5:
        page.evaluate(f"window.scrollTo(0, {top})")
        page.wait_for_timeout(250)
        sy = page.evaluate("window.scrollY")
        off = top - sy                      # region top inside the viewport (page end can stop the scroll)
        ch = min(VIEW_H - off, y + h - top)
        if ch <= 0.5:
            break
        tile = out.with_suffix(".tile.png")
        page.screenshot(path=str(tile), clip={"x": x, "y": off, "width": w, "height": ch})
        canvas.paste(Image.open(tile).convert("RGB"), (0, round((top - y) * WEB_SCALE)))
        tile.unlink()
        top += ch
    canvas.save(out)


def _web_capture(jobs: list[dict[str, Any]]) -> None:
    """Capture every pending web shot in one browser session (before the render's own browser starts)."""
    import os

    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.environ.get("SHORTS_CHROMIUM") or None)
        page = browser.new_page(viewport={"width": WEB_WIDTH, "height": VIEW_H}, device_scale_factor=WEB_SCALE)
        for job in jobs:
            page.goto(job["url"], wait_until="networkidle", timeout=90_000)
            # scroll through once so lazy images and embeds load, then back to the top
            h = page.evaluate("document.documentElement.scrollHeight")
            for y in range(0, h, 700):
                page.evaluate(f"window.scrollTo(0,{y})")
                page.wait_for_timeout(120)
            page.evaluate("window.scrollTo(0,0)")
            page.wait_for_timeout(1500)
            res = page.evaluate(_FIND_JS, [job["texts"], job["clip"] or {}])
            pad = float((job["clip"] or {}).get("pad", 40))
            if res["region"]:
                x, y, w, hh = res["region"]
                x, y, w, hh = max(0, x - pad), max(0, y - pad), w + 2 * pad, hh + 2 * pad
            else:
                x, y, w, hh = 0, 0, WEB_WIDTH, min(res["height"], 1600)
            w = min(w, WEB_WIDTH - x)
            _stitch(page, job["png"], x, y, w, hh)
            found = {t: [[(a - x) / w, (b - y) / hh, c / w, d / hh] for a, b, c, d in rs] for t, rs in res["found"].items()}
            missing = [t for t, rs in found.items() if not rs]
            if missing:
                print(f"[sources] {job['url']}: 못 찾은 문구 {missing}")
            job["meta"].write_text(json.dumps({"texts": found, "clip": [x, y, w, hh]}, ensure_ascii=False), encoding="utf-8")
        browser.close()


# ── images ───────────────────────────────────────────────────

def _img_source(url: str, frame: float | None) -> Path:
    d = ASSETS / f"img-{_key(url)}"
    d.mkdir(parents=True, exist_ok=True)
    ext = Path(url.split("?")[0]).suffix.lower() or ".bin"
    raw = d / f"orig{ext}"
    if not raw.exists():
        raw.write_bytes(http_get(url, timeout=120))
    out = d / (f"frame-{frame:.2f}.png" if frame is not None else "image.png")
    if not out.exists():
        args = ["ffmpeg", "-y", "-loglevel", "error"] + (["-ss", f"{frame:.2f}"] if frame is not None else []) \
            + ["-i", str(raw), "-frames:v", "1", str(out)]
        subprocess.run(args, check=True)
    return out


def _frames(url: str, fps: float, maxn: int) -> list[Path]:
    """Animated GIF/video → PNG frames at `fps` (at most `maxn`)."""
    d = ASSETS / f"anim-{_key(url, fps, maxn)}"
    d.mkdir(parents=True, exist_ok=True)
    got = sorted(d.glob("f*.png"))
    if got:
        return got
    ext = Path(url.split("?")[0]).suffix.lower() or ".bin"
    raw = d / f"orig{ext}"
    if not raw.exists():
        raw.write_bytes(http_get(url, timeout=120))
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(raw), "-vf", f"fps={fps}",
                    "-frames:v", str(maxn), str(d / "f%03d.png")], check=True)
    return sorted(d.glob("f*.png"))


# ── public API ───────────────────────────────────────────────

def _fill(visual: dict[str, Any], src: dict[str, Any]) -> dict[str, Any]:
    """Turn `text:` references into rects/centers from the source's text map."""
    texts = src.get("texts", {})

    def union(rs):
        x0 = min(r[0] for r in rs); y0 = min(r[1] for r in rs)
        x1 = max(r[0] + r[2] for r in rs); y1 = max(r[1] + r[3] for r in rs)
        return [x0, y0, x1 - x0, y1 - y0]

    out = dict(visual)
    marks = []
    for m in visual.get("marks") or []:
        m = dict(m)
        if m.get("text") and not m.get("rects"):
            rs = texts.get(m["text"]) or []
            if not rs:
                continue
            m["rects"] = rs if m.get("type", "hl") in ("hl", "underline") else [union(rs)]
        marks.append(m)
    out["marks"] = marks
    cams = []
    for c in visual.get("camera") or []:
        c = dict(c)
        if c.get("text"):
            rs = texts.get(c["text"]) or []
            if rs:
                u = union(rs)
                c["center"] = [u[0] + u[2] / 2, u[1] + u[3] / 2]
        cams.append(c)
    if cams:
        out["camera"] = cams
    out["image"] = {k: src[k] for k in ("src", "w", "h")}
    return out


def resolve_all(scenes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Resolve every scene visual's `image` source (web captures are batched into one browser run)."""
    ASSETS.mkdir(parents=True, exist_ok=True)
    pending, plan = [], []
    for v in scenes:
        img = v.get("image") if isinstance(v, dict) else None
        if not isinstance(img, str):
            plan.append(None)
            continue
        texts = _texts(v)
        if img.startswith("web:"):
            url = img[4:]
            k = _key(url, v.get("clip"), texts)
            png, meta = ASSETS / f"web-{k}.png", ASSETS / f"web-{k}.json"
            if not (png.exists() and meta.exists()):
                pending.append({"url": url, "clip": v.get("clip"), "texts": texts, "png": png, "meta": meta})
            plan.append(("web", png, meta))
        elif img.startswith("arxiv:") or img.startswith("pdf:"):
            if img.startswith("arxiv:"):
                aid, _, pg = img[6:].partition("#")
                url = f"https://arxiv.org/pdf/{aid}"
            else:
                url, _, pg = img[4:].rpartition("#") if "#" in img[4:] else (img[4:], "", "1")
            plan.append(("pdf", _pdf_file(url), int(pg or 1), texts))
        elif img.startswith("img:"):
            plan.append(("img", _img_source(img[4:], v.get("frame"))))
        else:
            plan.append(None)
    if pending:
        _web_capture(pending)
    out = []
    for v, p in zip(scenes, plan):
        if isinstance(v, dict) and isinstance(v.get("frames"), dict) and v["frames"].get("url"):
            fr = v["frames"]
            fs = _frames(fr["url"], float(fr.get("fps", 12)), int(fr.get("max", 120)))
            v = {**v, "frames": {**fr, "srcs": [f.resolve().as_uri() for f in fs]}}
            if p is None:
                p = ("img", fs[0])
        if p is None:
            out.append(v)
        elif p[0] == "web":
            w, h = Image.open(p[1]).size
            meta = json.loads(p[2].read_text(encoding="utf-8"))
            out.append(_fill(v, {"src": p[1].resolve().as_uri(), "w": w, "h": h, "texts": meta["texts"]}))
        elif p[0] == "pdf":
            out.append(_fill(v, _pdf_source(p[1], p[2], p[3])))
        else:
            w, h = Image.open(p[1]).size
            out.append(_fill(v, {"src": p[1].resolve().as_uri(), "w": w, "h": h, "texts": {}}))
    return out
