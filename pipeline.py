"""
Front View + Outline extraction pipeline, driven by the Claude API.  Version 2 (18 Dec 2026)

For each packaging spec PDF it writes:
  Front Views/<name> - Front View.jpg     the front view with only its dimensions
  Outlines/<name> - Outline.jpg           the outer edge of the same view
  Outline Review/<name> - Compare.jpg     both side by side, for human review
  report.jsonl                            every decision, and `needs_human` when checks failed

What runs where
---------------
Code (no AI):  make2.py (crop, text/leader/red-marker cleanup, edge cleanup, vector outline),
               deframe.py (sheet border lines), postfix.py (image-space white-outs, colour
               removal, darkening faint scans), rasteroutline.py (automatic outline from pixels),
               trace.py (outline from points, with mirroring), compare.py (review image)
Claude:        1 pick_crop    which page and view, crop box, rotation, options
               2 check_box    the box drawn on the page: is the whole view inside, nothing else?
               3 review_front the finished Front View against the rules -> fixes to apply
               4 outline      ROI for the automatic outline, or traced points
               5 check_trace  red overlay of the outline -> accept or feedback

Usage
-----
  pip install anthropic pymupdf opencv-python-headless pillow numpy openpyxl "qrcode[pil]"
  export ANTHROPIC_API_KEY=...
  python pipeline.py input_pdfs/ output/ [--reuse earlier_output/ ...] [--limit N]
"""
import argparse, base64, io, json, os, re, shutil, subprocess, sys, time
from pathlib import Path

import anthropic
import pymupdf as fitz
from PIL import Image, ImageDraw, ImageFont

MODEL = os.environ.get("CLAUDE_MODEL", "claude-opus-5-5")   # check current model ids in the docs
HERE = Path(__file__).parent
# a call that gets no answer is dropped after CLAUDE_TIMEOUT seconds and retried (CLAUDE_RETRIES times),
# instead of the library default of 10 minutes per attempt
client = anthropic.Anthropic(timeout=float(os.environ.get("CLAUDE_TIMEOUT", "120")),
                             max_retries=int(os.environ.get("CLAUDE_RETRIES", "4")))

RULES = """You prepare images from packaging technical-spec PDFs (bottles, jars, jugs, tubes,
caps, closures, pumps, sprayers, pails).

FRONT VIEW image
- Exactly ONE view of ONE part. Never two containers, never pieces of a neighbouring view.
- Containers: the outside front view. If there are several outside views, take the one that
  carries the OVERALL HEIGHT dimension. Supplier sheets that repeat the same container 2-3 times
  (e.g. VPET J0xx/J1xx): take one.
- Caps / closures: the UPRIGHT CROSS-SECTION (Section A-A) is the front view, even when the only
  overall-height view is a side elevation drawn lying on its side. Phoenix closure sheets: page 1
  is marketing, the drawing is on page 2, use the section at the bottom right (H, S/S-1, E, T,
  seal ID); not the sideways side view (only OAD/OAH) and not the top view. Aptar tube tops:
  Section A-A on page 1 (with H2); remove the small orifice-plug view and its dimension, the
  orifice circles, the title and the revision table.
- Beverage can ends / can lids (round end with a pull tab, e.g. Crown SuperEnd, "Beverage Can
  Ends"): the TOP VIEW of the end (the circle with the tab) is the front view, NOT the curl /
  countersink cross-section (EB, ED, EL, HK, FV), even though the section carries the dimensions
  (user decision, 31 Dec 2026). Keep the WHOLE outer circle with margin on every side (on Crown
  sheets the circle's bottom sits just above the section's "ED" label: include the bottom of the
  circle, remove the "ED" / "EB" labels and the ED dimension line).
- Pumps and sprayers: the assembled side view including the dip tube.
- Orientation of caps/closures: as the part sits on the bottle: top panel / dispensing tip /
  nozzle at the TOP, open threaded skirt at the BOTTOM. Containers: opening at the top.
- Pallet, case, carton or packout drawings (stacked parts on a pallet, pallet L x W x H) are
  NEVER the part's front view, even when they are the only dimensioned drawing on the sheet.
- Page choice: page 1 first; if it has no dimensioned 2D view (only a 3D picture, photo, tables
  or notes) use page 2, then page 3.
- Only the front view: never include a second view of the same part (side view, bottom view,
  lip/neck detail, sections) or the title block, revision table or notes block.
- Never cut the part or any dimension value: everything must be inside the crop with margin.
- REMOVE everything that is not a dimension: view titles (FRONT VIEW, SECTION A-A, SCALE,
  DETAIL), finish/material callouts and their arrows, neck-finish callouts ("20-410 Neck",
  "63mm Squeeze Lock"), "Seal Surface"-type callouts, on CAD (vector) drawings RADIUS callouts ("R.047 [R1.19]",
  "R1.187", "R.187 SPHERICAL") with their leader lines, section-cut lines and A-A markers, red
  centre lines and E/D markers, logos, parts tables, notes, revision tables, cross marks, leader
  lines that do not end at a dimension, sheet border lines, shaded 3D renders next to the view,
  decoration artwork drawn inside the part (logos, flags, skeletons), watermarks when they can be
  removed without touching the part.
- KEEP dimension values, tolerances, units, brackets, dimension labels (H, S, E, T, I, OAH, OAD,
  REF, MIN, MAX, "E (@ midpoint)", "T (@ skirt)") and descriptors attached to a dimension
  ("Label", "Label Ht", "Approx. Fill Line", "Seal ID").
- SCANNED drawings: KEEP radius callouts ("R .187", "R .250"), their leader arrows and the "+"
  centre marks of those radii (user decision, 21 Dec 2026).
- An arrow with no value at its end usually means the value was LOST (crop too tight or a label
  removed by the text filter): widen the box or keep all text. Remove the arrow only when it
  really points at a removed callout.
- Upright (see orientation above). Faint scans are darkened so the lines read clearly.
- Accepted leftovers: the circled detail "A" markers; a watermark that crosses the part's lines.

OUTLINE image
- Only the outer edge (silhouette) of the same view; no dimensions, no text, no inner lines.
- Threads may be a straight wall; small details simplified. Handles are part of the outer edge.
- Pumps and sprayers include the dip tube. Closures: outer silhouette of the cross-section.
  Can ends: the outer circle of the top view.
- Symmetric parts may be traced on one half and mirrored.
"""
SYSTEM = [{"type": "text", "text": RULES, "cache_control": {"type": "ephemeral"}}]   # cached


# ---------------- helpers ----------------
def b64(img, fmt="PNG"):
    buf = io.BytesIO(); img.convert("RGB").save(buf, fmt)
    return {"type": "image", "source": {"type": "base64", "media_type": f"image/{fmt.lower()}",
                                        "data": base64.b64encode(buf.getvalue()).decode()}}

# ---------------- cost logging ----------------
# Prices in US$ per million tokens. CHECK the current price list for your model at
# https://docs.claude.com (pricing) and set them with environment variables, e.g.
#   export PRICE_INPUT=5  PRICE_OUTPUT=25
# Prompt-cache writes cost 1.25x the input price (5-minute cache), cache reads 0.1x.
PRICE_IN = float(os.environ.get("PRICE_INPUT", "5"))
PRICE_OUT = float(os.environ.get("PRICE_OUTPUT", "25"))
STAGE = {"legal": "legal", "photo": "front_view", "crop": "front_view", "box_check": "front_view", "review": "front_view", "strip": "front_view",
         "outline": "outline", "check": "outline"}
COST = {"file": "", "log": None, "per_file": {}}            # filled in by main

# ---- progress lines (the worker shows them in its log while a file is processed)
STEP_LABEL = {"crop": "finding the front view on the page", "box_check": "checking the crop box",
              "strip": "planning what to remove from the drawing", "review": "reviewing the finished front view",
              "outline": "planning the outline", "check": "checking the outline", "photo": "picking a product photo",
              "legal": "reading the legal text"}
CALL = {"t0": 0.0}

def step(msg):
    print(f"      [{time.strftime('%H:%M:%S')}] {msg}", flush=True)

def log_cost(r, tool_name):
    u = r.usage
    cw = getattr(u, "cache_creation_input_tokens", 0) or 0
    cr = getattr(u, "cache_read_input_tokens", 0) or 0
    usd = (u.input_tokens * PRICE_IN + cw * PRICE_IN * 1.25 + cr * PRICE_IN * 0.1
           + u.output_tokens * PRICE_OUT) / 1e6
    stage = STAGE.get(tool_name, "other")
    f = COST["per_file"].setdefault(COST["file"], {"front_view": 0.0, "outline": 0.0, "legal": 0.0, "other": 0.0, "calls": 0})
    f[stage] += usd; f["calls"] += 1
    step(f"   answered in {time.time() - CALL['t0']:.0f}s (${usd:.3f})")
    if COST["log"]:
        COST["log"].write(",".join(map(str, [
            time.strftime("%Y-%m-%d %H:%M:%S"), json.dumps(COST["file"]), stage, tool_name, MODEL,
            u.input_tokens, cw, cr, u.output_tokens, f"{usd:.5f}"])) + "\n")
        COST["log"].flush()


FORCE_TOOL = os.environ.get("FORCE_TOOL", "auto")   # "auto": try forced tool_choice, fall back if the model refuses it

def ask(content, tool):
    """One Claude call that answers through `tool`, so the reply is always JSON.
    Some models do not accept a forced tool_choice ("tool"/"any"). Then the call is made with
    tool_choice "auto" plus an instruction to answer only through the tool, and retried up to
    2 times if the model replies in text instead."""
    global FORCE_TOOL
    step(f"Claude: {STEP_LABEL.get(tool['name'], tool['name'])} ...")
    CALL["t0"] = time.time()
    msgs = [{"role": "user", "content": content}]
    if FORCE_TOOL != "off":
        try:
            r = client.messages.create(model=MODEL, max_tokens=4000, system=SYSTEM, tools=[tool],
                                       tool_choice={"type": "tool", "name": tool["name"]}, messages=msgs)
            log_cost(r, tool["name"])
            return next(b.input for b in r.content if b.type == "tool_use")
        except anthropic.BadRequestError as e:
            if "tool_choice" not in str(e): raise
            FORCE_TOOL = "off"                                   # remember for the rest of the run
    note = {"type": "text", "text": f"Answer ONLY by calling the `{tool['name']}` tool, with no other text."}
    msgs = [{"role": "user", "content": content + [note]}]
    for _ in range(3):
        r = client.messages.create(model=MODEL, max_tokens=8000, system=SYSTEM, tools=[tool],
                                   tool_choice={"type": "auto"}, messages=msgs)
        log_cost(r, tool["name"])
        for b in r.content:
            if b.type == "tool_use": return b.input
        msgs += [{"role": "assistant", "content": r.content},
                 {"role": "user", "content": f"Please call the `{tool['name']}` tool now with your answer."}]
    raise RuntimeError(f"model did not call the {tool['name']} tool")

def font(size):
    for f in ("DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
        try: return ImageFont.truetype(f, size)
        except OSError: pass
    return ImageFont.load_default()

def grid(img, step, label_every, scale=1.0):
    """Labelled grid in the coordinate system Claude must answer in. Labels sit just right of /
    below their line; Claude must read the LINE position. Reading labels instead of guessing
    pixels was the key accuracy lesson; a second check (check_box) catches misreads."""
    img = img.convert("RGB"); d = ImageDraw.Draw(img); W, H = img.size; f = font(14)
    for v in range(0, int(W / scale) + 1, step):
        x = v * scale; major = v % label_every == 0
        d.line([(x, 0), (x, H)], fill=(255, 0, 0) if major else (240, 205, 205))
        if major: d.text((x + 2, 2), str(v), fill=(200, 0, 0), font=f)
    for v in range(0, int(H / scale) + 1, step):
        y = v * scale; major = v % label_every == 0
        d.line([(0, y), (W, y)], fill=(0, 0, 220) if major else (205, 205, 240))
        if major: d.text((2, y + 2), str(v), fill=(0, 0, 200), font=f)
    return img

def frac_grid(img, minor=5):
    """Grid labelled 0-100 (% of width/height). Lesson: answers in PDF points were often given in
    image PIXELS instead (boxes up to 2x the page), so every coordinate Claude gives is now a
    percentage of the image it sees; code converts to points."""
    img = img.convert("RGB"); s = 1400 / max(img.size)
    if s < 1: img = img.resize((int(img.width * s), int(img.height * s)))
    d = ImageDraw.Draw(img); W, H = img.size; f = font(14)
    for p in range(0, 101, minor):
        x, y = W * p / 100, H * p / 100; major = p % 10 == 0
        d.line([(x, 0), (x, H)], fill=(255, 0, 0) if major else (240, 205, 205))
        d.line([(0, y), (W, y)], fill=(0, 0, 220) if major else (205, 205, 240))
        if major: d.text((x + 2, 2), str(p), fill=(200, 0, 0), font=f); d.text((2, y + 2), str(p), fill=(0, 0, 200), font=f)
    return img

def pct_to_pts(b, r):
    """% box of a region (fitz.Rect, displayed page coordinates) -> points."""
    return [r.x0 + b[0] / 100 * r.width, r.y0 + b[1] / 100 * r.height, r.x0 + b[2] / 100 * r.width, r.y0 + b[3] / 100 * r.height]

def page_rect(pdf, page):
    return fitz.open(pdf)[page - 1].rect

def run(*args):
    return subprocess.run([sys.executable, *map(str, args)], capture_output=True, text=True)

def page_img(pdf, page, dpi=144):
    pix = fitz.open(pdf)[page - 1].get_pixmap(dpi=dpi, annots=False)
    return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)

FR = lambda boxes: ";".join(",".join(f"{v / 100:.4f}" for v in b) for b in boxes)   # % -> fractions
BOXES = {"type": "array", "items": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4}}


# ---------------- Claude steps ----------------
CROP_TOOL = {"name": "crop", "description": "Front view crop for this page. All coordinates in % of the page (grid labels 0-100).",
  "input_schema": {"type": "object", "required": ["found", "box", "rotate", "is_scan", "kind"], "properties": {
    "found": {"type": "boolean", "description": "false if this page has no dimensioned 2D view of the part (only 3D picture, photo, tables, notes, marketing text)"},
    "kind": {"type": "string", "enum": ["container", "closure", "pump_sprayer", "pail_lid", "other"]},
    "box": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4,
            "description": "x0,y0,x1,y1 in PERCENT of the page width/height (0-100, read the grid labels); ~2% margin around the outermost dimension value"},
    "rotate": {"type": "integer", "enum": [0, 90, 180, 270], "description": "clockwise turn so the opening is at the top"},
    "white": {**BOXES, "description": "boxes in PERCENT of the page inside the crop to blank: titles, callouts, small neighbouring views, 3D renders, revision tables. Never over the part or a dimension value."},
    "keep_all_text": {"type": "boolean", "description": "true when dimension labels are words the text filter may drop (Phoenix closures: 'E (@ midpoint)', 'T (@ skirt)', 'Seal ID')"},
    "red_markers": {"type": "boolean", "description": "red centre lines / E-D markers present"},
    "is_scan": {"type": "boolean"},
    "symmetric": {"type": "boolean", "description": "part is left-right symmetric"},
    "note": {"type": "string"}}}}

def pick_crop(pdf, feedback=""):
    doc = fitz.open(pdf)
    for p in range(1, min(3, len(doc)) + 1):
        img = frac_grid(page_img(pdf, p), minor=2)
        txt = (f"Page {p}. Grid labels are PERCENT of the page width (red, top) and height (blue, left). If this page "
               "holds the front view defined in the rules (containers: outside view with overall height; closures: "
               "upright cross-section), return its crop box in percent with found=true.")
        if feedback: txt += f"\nAn earlier attempt was wrong: {feedback}"
        c = ask([b64(img, "JPEG"), {"type": "text", "text": txt}], CROP_TOOL)
        if c["found"]:
            r = page_rect(pdf, p); c["page"] = p; c["box_pct"] = c["box"]
            c["box"] = pct_to_pts(c["box"], r); c["white"] = [pct_to_pts(w, r) for w in c.get("white", [])]
            return c
    return None

def clip_img(pdf, page, box, max_side=1400):
    """Render only the crop box (displayed page coordinates), longest side ~max_side px."""
    p = fitz.open(pdf)[page - 1]; r = fitz.Rect(box) & p.rect
    z = max_side / max(r.width, r.height, 1)
    pix = p.get_pixmap(matrix=fitz.Matrix(z, z), clip=r, annots=False)
    return Image.frombytes("RGB", (pix.width, pix.height), pix.samples), r, z

def point_grid(img, r, z, step=10, label_every=50):
    """Grid on a crop render, labelled in PAGE points (same system as the crop box)."""
    img = img.convert("RGB"); d = ImageDraw.Draw(img); f = font(13); W, H = img.size
    for v in range(int(r.x0 // step * step), int(r.x1) + 1, step):
        x = (v - r.x0) * z; major = v % label_every == 0
        if 0 <= x < W:
            d.line([(x, 0), (x, H)], fill=(255, 0, 0) if major else (240, 205, 205))
            if major: d.text((x + 2, 2), str(v), fill=(200, 0, 0), font=f)
    for v in range(int(r.y0 // step * step), int(r.y1) + 1, step):
        y = (v - r.y0) * z; major = v % label_every == 0
        if 0 <= y < H:
            d.line([(0, y), (W, y)], fill=(0, 0, 220) if major else (205, 205, 240))
            if major: d.text((2, y + 2), str(v), fill=(0, 0, 200), font=f)
    return img

def size_check(pdf, c):
    """Fix 1: code guard against a box that takes in several views.
    Returns a problem string, or '' when the box looks like a single view."""
    p = fitz.open(pdf)[c["page"] - 1]; r = fitz.Rect(c["box"])
    if r.is_empty or r.width < 0.05 * p.rect.width or r.height < 0.05 * p.rect.height:
        return "the box is only a thin sliver of the page; it must hold the whole front view with its dimensions"
    frac = r.get_area() / p.rect.get_area()
    if frac > 0.6:
        return f"the box covers {frac:.0%} of the page; a single front view is rarely more than ~50%"
    import numpy as np, cv2
    img, _, _ = clip_img(pdf, c["page"], c["box"], 900)
    g = np.array(img.convert("L"))
    for w in c.get("white", []):                                  # ignore blanked areas
        a = [int((w[0] - r.x0) * img.width / r.width), int((w[1] - r.y0) * img.height / r.height),
             int((w[2] - r.x0) * img.width / r.width), int((w[3] - r.y0) * img.height / r.height)]
        g[max(0, a[1]):max(0, a[3]), max(0, a[0]):max(0, a[2])] = 255
    ink = cv2.morphologyEx((g < 160).astype(np.uint8) * 255, cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8))
    pad = cv2.copyMakeBorder(ink, 2, 2, 2, 2, cv2.BORDER_CONSTANT, 0)
    cv2.floodFill(pad, np.zeros((pad.shape[0] + 2, pad.shape[1] + 2), np.uint8), (0, 0), 255)
    solid = cv2.bitwise_not(pad)[2:-2, 2:-2] | ink                  # closed outlines become filled shapes
    H, W = g.shape; k = max(9, int(min(H, W) * 0.04))
    solid = cv2.morphologyEx(solid, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)))
    n, _, st, _ = cv2.connectedComponentsWithStats(solid)        # thin dimension lines are gone now
    parts = [j for j in range(1, n) if st[j, 3] > 0.3 * H and st[j, 2] > 0.1 * W]   # part-sized bodies
    if len(parts) > 1:
        return f"the box seems to contain {len(parts)} separate part drawings side by side"
    return ""

def stroke_text(pdf, page):
    """Fix 4: True when the sheet's words are drawn as line strokes (few real words, many paths).
    Then the text filter cannot remove callouts, so leaders/callouts are removed from the PDF."""
    p = fitz.open(pdf)[page - 1]
    return len(p.get_text("words")) < 40 and len(p.get_drawings()) > 400

BOX_TOOL = {"name": "box_check", "description": "Verdict on the crop box drawn in green.",
  "input_schema": {"type": "object", "required": ["ok"], "properties": {
    "ok": {"type": "boolean"},
    "one_view": {"type": "boolean", "description": "the CROP PREVIEW shows exactly one view of one part (plus its dimensions)"},
    "box": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4,
            "description": "corrected x0,y0,x1,y1 in PERCENT of the page when not ok"},
    "problem": {"type": "string"}}}}

def check_box(pdf, c, feedback=""):
    """Claude sees the box on the page (grid in % of page) AND the crop on its own (fix 2)."""
    img = page_img(pdf, c["page"]); d = ImageDraw.Draw(img)
    x0, y0, x1, y1 = [v * 2 for v in c["box"]]
    d.rectangle([x0, y0, x1, y1], outline=(0, 170, 0), width=5)
    for w in c.get("white", []): d.rectangle([v * 2 for v in w], outline=(220, 0, 220), width=3)
    prev, r, z = clip_img(pdf, c["page"], c["box"])
    txt = ("Image 1: whole page, green = crop box, magenta = areas to blank; grid labels are PERCENT of the page. "
           "Image 2: the CROP PREVIEW on its own. Check: (a) the crop holds exactly ONE view of ONE part with its "
           "dimensions - no second view (side view, bottom/top view, lip/neck detail, section, 3D picture) and no title "
           "block; (b) the whole view, every dimension value and arrow is inside; (c) magenta does not cover the part "
           "or a dimension value. If not ok, return a corrected box in PERCENT of the page (image 1 grid).")
    if feedback: txt += f"\nProblem found: {feedback}. Return a box around the single front view."
    v = ask([b64(frac_grid(img, minor=2), "JPEG"), b64(prev, "JPEG"), {"type": "text", "text": txt}], BOX_TOOL)
    if v.get("one_view") is False: v["ok"] = False
    if not v["ok"] and v.get("box"):
        v["box_pct"] = v["box"]; c["box"] = pct_to_pts(v["box"], page_rect(pdf, c["page"]))
        c["white"] = [w for w in c.get("white", []) if fitz.Rect(w).intersects(fitz.Rect(c["box"]))]
    return v

STRIP_TOOL = {"name": "strip", "description": "Things to remove from the PDF inside the crop, in % of the crop image (grid labels).",
  "input_schema": {"type": "object", "required": ["leader_points", "text_boxes"], "properties": {
    "leader_points": {"type": "array", "items": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2},
        "description": "in PERCENT of the crop image: one x,y point ON each leader/callout line to remove (radius callouts, thread/finish callouts, note arrows, section-cut lines). Pick a point in the middle of the line, at least 3 pt away from the part outline and from dimension lines"},
    "text_boxes": {**BOXES, "description": "x0,y0,x1,y1 in PERCENT of the crop image around callout/title/note TEXT to blank (not over the part or a dimension value)"}}}}

def plan_strip(pdf, c, opts, feedback=""):
    """Fix 4: for stroke-text sheets, Claude points at leaders and callout text on a zoomed crop."""
    prev, r, z = clip_img(pdf, c["page"], opts["box"])
    txt = ("The words on this sheet are drawn as lines, so they must be removed by position. On this crop "
           "(grid labels are PERCENT of the crop), list what is NOT a dimension: callout text (radius R..., thread/finish "
           "notes, 'turns of thread', 'start of thread', view titles, notes, revision balloons) as text_boxes, and "
           "one point on each of their leader lines as leader_points. Keep dimension values, labels (T, E, I, S, H, "
           "F/L, REF, MIN) and the part outline.")
    if feedback: txt += f"\nThe last review still found: {feedback}"
    v = ask([b64(frac_grid(prev, minor=2), "JPEG"), {"type": "text", "text": txt}], STRIP_TOOL)
    v["leader_points"] = [[r.x0 + x / 100 * r.width, r.y0 + y / 100 * r.height] for x, y in v.get("leader_points", [])]
    v["text_boxes"] = [pct_to_pts(b, r) for b in v.get("text_boxes", [])]
    return v

REVIEW_TOOL = {"name": "review", "description": "Verdict on a finished Front View. Coordinates in % of image (grid labels).",
  "input_schema": {"type": "object", "required": ["ok"], "properties": {
    "ok": {"type": "boolean"},
    "cut_off": {"type": "array", "items": {"type": "string", "enum": ["left", "top", "right", "bottom"]},
                "description": "sides where the part or a dimension touches/leaves the image edge"},
    "wrong_crop": {"type": "boolean", "description": "the image does not show the front view at all, or only a strip/fragment of it, or the part is cut off on several sides - the crop must be redone from the page"},
    "artwork_boxes": {**BOXES, "description": "x0,y0,x1,y1 % boxes around decoration artwork drawn INSIDE the part (logos, pictures, holiday art, label text). Only the inside of the part in these boxes is cleared; the part outline stays. NOT for a coloured highlight disk/circle behind part of the drawing (e.g. a navy circle around the neck finish): report that as colored_marks, so the neck lines inside it are kept."},
    "extra_views": {"type": "boolean", "description": "the image holds more than one view (a second container view, bottom view, lip/neck detail, section, title block or notes block) - the crop must be redone"},
    "lost_values": {"type": "boolean", "description": "dimension arrows/lines with no value or label at the end (values were dropped)"},
    "wrong_orientation": {"type": "integer", "enum": [0, 90, 180, 270], "description": "extra clockwise turn needed"},
    "erase_rects": {**BOXES, "description": "x0,y0,x1,y1 % boxes to white out (leftover titles, callouts, logos, 3D render pieces); never over the part or a dimension"},
    "erase_lines": {**BOXES, "description": "x0,y0,x1,y1 % thick white lines over leader lines that end at no value"},
    "colored_marks": {"type": "boolean", "description": "coloured watermark/highlight that is not part of the drawing"},
    "too_faint": {"type": "boolean"},
    "problems": {"type": "string"}}}}

def review_front(path, is_scan=False):
    kind = ("This is a SCANNED drawing: radius callouts, their arrows and centre marks stay." if is_scan
            else "This is a CAD (vector) drawing: radius callouts and their arrows are removed.")
    return ask([b64(frac_grid(Image.open(path)), "JPEG"), {"type": "text", "text":
        f"Check this Front View against the rules. {kind} Report what must change."}], REVIEW_TOOL)

OUTLINE_TOOL = {"name": "outline", "description": "How to make the outline. Points in pixels of the gridded image.",
  "input_schema": {"type": "object", "required": ["method"], "properties": {
    "method": {"type": "string", "enum": ["auto", "trace"],
               "description": "auto: the part is drawn with closed solid lines or is shaded; trace: gaps, dimensions as thick as the part, pumps with dip tube, overlapping text"},
    "roi": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4,
            "description": "auto: x0,y0,x1,y1 tight box around the part only, in PIXELS of this image"},
    "blank": {"type": "array", "items": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4},
              "description": "auto: boxes (x0,y0,x1,y1 pixels) inside the roi that are NOT part but would close a shape "
                             "with it, e.g. extension and dimension lines beside the finish, a leader with text touching the wall"},
    "points": {"type": "string", "description": "trace: 'x,y' pixels, 'c:x,y' = curve control point, '|' starts a second polygon"},
    "axis": {"type": "number", "description": "trace of a symmetric part: x of the centre line; then give only the RIGHT half, from top centre clockwise to bottom centre"}}}}

def scaled(path):
    im = Image.open(path).convert("RGB"); s = 1400 / max(im.size)
    return im.resize((int(im.width * s), int(im.height * s))) if s < 1 else im

def plan_outline(front, feedback=""):
    txt = ("Plan the OUTLINE of the part in this Front View (outer edge only; ignore dimension lines, extension "
           "lines and text). Grid labels are pixels.") + (f"\nPrevious attempt failed: {feedback}" if feedback else "")
    return ask([b64(grid(scaled(front), 25, 100), "JPEG"), {"type": "text", "text": txt}], OUTLINE_TOOL)

CHECK_TOOL = {"name": "check", "description": "Verdict on a red outline overlay.",
  "input_schema": {"type": "object", "required": ["ok"], "properties": {
    "ok": {"type": "boolean"}, "feedback": {"type": "string", "description": "where the red line leaves the part edge and by how much"}}}}

def check_vector_outline(front, outline):
    """The vector outline was trusted blindly before; on the 8oz Boston Round it traced a highlight
    circle as part of the bottle. Show both side by side and ask."""
    a_ = Image.open(front).convert("RGB"); b_ = Image.open(outline).convert("RGB"); H = 900
    a_ = a_.resize((max(1, int(a_.width * H / a_.height)), H)); b_ = b_.resize((max(1, int(b_.width * H / b_.height)), H))
    c = Image.new("RGB", (a_.width + b_.width + 40, H), "white"); c.paste(a_, (0, 0)); c.paste(b_, (a_.width + 40, 0))
    return ask([b64(c, "JPEG"), {"type": "text", "text":
        "Left: a front view. Right: the outline made for it. Is the right image ONLY the outer edge of the part "
        "on the left, with the same shape (neck, shoulder, body, base, handle, dip tube), with no extra shapes "
        "(circles, callout bubbles, dimension or leader lines, other views) and nothing missing or cut?"}], CHECK_TOOL)

def check_trace(overlay):
    return ask([b64(Image.open(overlay), "JPEG"), {"type": "text", "text":
        "The red line is an outline over the drawing. Does it follow the part's outer edge everywhere (within "
        "~1% of the image), include the dip tube for pumps, include no dimension lines and cut nothing off?"}], CHECK_TOOL)


# ---------------- fallback: product photo when there is no drawing ----------------
import photo_fallback as PF
NO_PHOTO = False
NO_OUTLINE = False

PHOTO_TOOL = {"name": "photo", "description": "Pick the product photo to use as the front view.",
  "input_schema": {"type": "object", "required": ["pick"], "properties": {
    "pick": {"type": "integer", "description": "number of the photo to use, 0 if none shows the part alone"},
    "mirror": {"type": "string", "enum": ["none", "left", "right"],
               "description": "for a left-right symmetric part with a one-sided bulge (wire handle, side "
                              "spout, label tab): the clean half to trace and mirror; otherwise none"},
    "note": {"type": "string"}}}}

def photo_front(pdf, front, outline, chk, rep):
    """No dimensioned drawing on pages 1-3: use an embedded product photo with a clean background.
    Returns True when front + outline were written."""
    cands = PF.candidates(pdf)
    rep["photo_candidates"] = len(cands)
    if not cands: return False
    v = ask([b64(PF.contact_sheet(cands), "JPEG"), {"type": "text", "text":
        "This spec sheet has no dimensioned drawing of the part. These are the product photos embedded in it. "
        "Pick the one that shows the single product as sold (assembled, closed: lid on, cap on), seen from the "
        "front or side, the whole part visible. If the only photo of the part is a top view (e.g. a lid or "
        "cover photographed from above), pick it. Never a pallet, case, stack, group of parts, open/part-removed "
        "variant if a closed one exists, logo or decoration. 0 if none fits."}], PHOTO_TOOL)
    rep["photo"] = v
    k = int(v.get("pick") or 0)
    if not 1 <= k <= len(cands): return False
    c = cands[k - 1]
    ov = PF.build(c, front, outline, v.get("mirror", "none"))
    ov.save(chk, quality=90)
    t = check_trace(chk); rep["photo_check"] = t
    if not t.get("ok") and v.get("mirror", "none") == "none":       # handle bulge etc.: retry mirrored
        for side in ("left", "right"):
            ov = PF.build(c, front, outline, side); ov.save(chk, quality=90)
            t = check_trace(chk); rep.setdefault("photo_retries", []).append({"mirror": side, **t})
            if t.get("ok"): break
    rep["photo_source"] = {"page": c["page"], "xref": c["xref"], "background": c["bg"]}
    rep["needs_human"] = ("photo used: no dimensioned drawing on pages 1-3 (front view has no dimensions)"
                          + ("" if t.get("ok") else "; outline check failed"))
    return True


# ---------------- per-file flow ----------------

def pdf_side(img_side, rot):
    """The review names sides of the finished (rotated) image; the box is in page coordinates.
    make2 turns the crop clockwise by `rot`, so e.g. with rot=90 the image top is the page's left.
    (v2.2 widened the wrong side on rotated drawings and looped until needs_human.)"""
    order = ["top", "right", "bottom", "left"]
    return order[(order.index(img_side) - rot // 90) % 4]

def base_name(stem):
    """Same drawing re-exported: drop the 17-digit timestamp, ' (1)' and supplier prefixes."""
    s = re.sub(r" \(\d+\)$", "", stem); s = re.sub(r"_\d{17}$", "", s)
    last = s.split("_")[-1]
    return last if len(last) > 5 else s

def find_previous(name, reuse_dirs):
    key = base_name(name)
    for d in reuse_dirs:
        for f in (d / "Front Views").glob("* - Front View.jpg"):
            n = f.name[:-len(" - Front View.jpg")]
            if n == name or (base_name(n) == key and len(key) > 6):
                o = d / "Outlines" / f"{n} - Outline.jpg"
                if o.exists(): return f, o
    return None

def process(pdf, out, reuse_dirs):
    name = re.sub(r"\.pdf$", "", pdf.stem, flags=re.I)          # "x.pdf.pdf" -> "x"
    fdir, odir, cdir, tdir = out / "Front Views", out / "Outlines", out / "Outline Review", out / "_check"
    for d in (fdir, odir, cdir, tdir): d.mkdir(parents=True, exist_ok=True)
    front, outline = fdir / f"{name} - Front View.jpg", odir / f"{name} - Outline.jpg"
    rep = {"name": name}

    # 0. already processed in an earlier batch (same drawing, other timestamp/prefix)? reuse it
    prev = find_previous(name, reuse_dirs)
    if prev:
        shutil.copy(prev[0], front); shutil.copy(prev[1], outline)
        run(HERE / "compare.py", front, outline, cdir / f"{name} - Compare.jpg", name)
        rep["reused"] = str(prev[0]); return rep

    # 1. page, view and crop box, then a second look at the drawn box
    c = pick_crop(pdf)
    if not c:
        if NO_PHOTO or not photo_front(pdf, front, outline, tdir / f"{name} - photo check.jpg", rep):
            rep["needs_human"] = "no dimensioned view on pages 1-3" + ("" if NO_PHOTO else ", no usable product photo")
            return rep
        run(HERE / "compare.py", front, outline, cdir / f"{name} - Compare.jpg", name)
        return rep
    for _ in range(3):
        problem = size_check(pdf, c)                             # fix 1: code guard
        if problem: rep.setdefault("size_checks", []).append(problem)
        v = check_box(pdf, c, problem); rep.setdefault("box_checks", []).append(v)
        if v["ok"] and not problem: break
        if v["ok"] and problem and not v.get("box"): break       # Claude insists it is one view
    rep["crop"] = c

    opts = {"keepall": bool(c.get("keep_all_text")),            # e.g. Phoenix closure labels
            "dropred": bool(c.get("red_markers")), "box": list(c["box"]), "rot": c["rotate"]}
    fixes = {"rects": [], "lines": [], "decolor": False, "darken": 0}
    strip = {"probes": [], "white": []}
    strokes = stroke_text(pdf, c["page"]) and not c["is_scan"]
    rep["stroke_text"] = strokes
    def add_strip(plan):
        strip["probes"] += [[x - 1.0, y - 1.0, x + 1.0, y + 1.0] for x, y in plan.get("leader_points", [])]   # points
        strip["white"] += plan.get("text_boxes", [])
    if strokes:
        p = plan_strip(pdf, c, opts); rep["strip0"] = p; add_strip(p)

    def build():
        args = [HERE / "make2.py", pdf, fdir, odir, *opts["box"], "--rot", opts["rot"], "--page", c["page"],
                "--name", name, "--white", ";".join(",".join(map(str, w)) for w in c.get("white", []) + strip["white"])]
        if strip["probes"]: args += ["--strip", ";".join(",".join(f"{v:.2f}" for v in b) for b in strip["probes"])]
        if c["is_scan"]: args += ["--clean", "auto", "--noborder"]   # threshold from the paper colour
        if opts["keepall"]: args.append("--keepall")
        if opts["dropred"]: args.append("--dropred")
        if outline.exists(): outline.unlink()
        r = run(*args)
        if r.returncode: raise RuntimeError(r.stderr[-500:])
        run(HERE / "deframe_one.py", front)
        pf = ["--trim", "--autodecolor", "--deskew"]
        if fixes["rects"]: pf += ["--rects", FR(fixes["rects"])]
        if fixes["lines"]: pf += ["--lines", FR(fixes["lines"])]
        if fixes["decolor"]: pf.append("--decolor")
        if fixes.get("art"): pf += ["--art", FR(fixes["art"])]
        if fixes["darken"]: pf += ["--darken", fixes["darken"]]
        run(HERE / "postfix.py", front, *pf)

    widened = {}; widened_now = False                    # page side -> times the box was widened there
    def stale_boxes():
        # the crop changed: boxes given as % of the old image would land elsewhere (Holiday cube jar:
        # a round-2 artwork box, applied after round 3 widened the crop, missed the tree)
        fixes["rects"] = []; fixes["lines"] = []; fixes["art"] = []

    def take_fixes(v):
        """Apply one review's erase / artwork / colour / darkness answers. False if nothing to apply."""
        if strokes and (v.get("erase_rects") or v.get("erase_lines")):   # remove from the PDF instead
            add_strip(plan_strip(pdf, c, opts, v.get("problems", ""))); return True
        got = bool(v.get("erase_rects") or v.get("erase_lines") or v.get("artwork_boxes") or v.get("colored_marks") or v.get("too_faint"))
        fixes["rects"] += v.get("erase_rects", []); fixes["lines"] += v.get("erase_lines", [])
        fixes["decolor"] |= bool(v.get("colored_marks"))
        fixes.setdefault("art", []).extend(v.get("artwork_boxes", []))
        if v.get("too_faint"): fixes["darken"] = 3 if c["is_scan"] else 2.5
        return got

    # 2. front view: build, review, apply fixes; up to 4 rounds
    try:
        for attempt in range(4):
            step(f"front view: building the image (round {attempt + 1} of 4)")
            build()
            v = review_front(front, c["is_scan"]); rep[f"review{attempt}"] = v
            step("front view: review passed" if v["ok"] else
                 f"front view: review found problems{'' if attempt == 3 else ', fixing'}: {str(v.get('problems', ''))[:150]}")
            if v["ok"]: break
            rebuild = False
            if v.get("wrong_crop") and not rep.get("recropped_from_page"):   # start again from the page
                rep["recropped_from_page"] = True
                nc = pick_crop(pdf, v.get("problems", ""))
                if nc:
                    c.update(nc); opts.update(box=list(c["box"]), rot=c["rotate"]); strip.update(probes=[], white=[]); stale_boxes()
                    bv = check_box(pdf, c); rep.setdefault("recrop", []).append(bv); opts["box"] = list(c["box"])
                    if strokes: add_strip(plan_strip(pdf, c, opts))
                    continue
            if v.get("extra_views") or v.get("wrong_crop"):       # fix 3: redo the crop, don't blank
                c["box"] = opts["box"]
                for _ in range(2):
                    bv = check_box(pdf, c, "the finished image contains more than one view: " + v.get("problems", ""))
                    rep.setdefault("recrop", []).append(bv)
                    if bv.get("box"): break
                opts["box"] = list(c["box"]); strip.update(probes=[], white=[]); stale_boxes()
                if strokes: add_strip(plan_strip(pdf, c, opts))
                continue
            widened_now = False
            if v.get("cut_off"):                                 # widen the box instead of blanking
                x0, y0, x1, y1 = opts["box"]; g = 25
                sides = {pdf_side(s, opts["rot"]) for s in v["cut_off"]}   # image side -> page side
                # a review that keeps saying "cut off right" because of a callout running off the sheet
                # (Holiday cube jars) used every round widening, and its artwork boxes were never applied:
                # with clean-up asked too, a side is widened once; otherwise up to 3 times
                has_fix = bool(v.get("artwork_boxes") or v.get("erase_rects") or v.get("erase_lines"))
                cap = 1 if has_fix else 3       # a review that also asks for clean-up gets its clean-up
                sides = {s_ for s_ in sides if widened.get(s_, 0) < cap}
                for s_ in sides: widened[s_] = widened.get(s_, 0) + 1
                if sides:
                    opts["box"] = [x0 - g * ("left" in sides), y0 - g * ("top" in sides),
                                   x1 + g * ("right" in sides), y1 + g * ("bottom" in sides)]
                    rebuild = True; widened_now = True
                else:
                    step("front view: that side was already widened - applying the review's other fixes instead")
            if v.get("lost_values") and (not opts["keepall"] or c.get("white")):
                opts["keepall"] = True; rebuild = True           # 0/1/17-type cases: values filtered out
                c["white"] = []                                  # ...or hidden under a blanking box
            if v.get("wrong_orientation"):
                opts["rot"] = (opts["rot"] + v["wrong_orientation"]) % 360; rebuild = True
            if rebuild:                                          # geometry changed: old % boxes are stale
                if widened_now or v.get("wrong_orientation"): stale_boxes()
                continue
            take_fixes(v)
        else:
            rep["needs_human"] = "front view"; step("front view: still not clean after 4 rounds -> marked NEEDS REVIEW")
            # the 4th review's answers were never used: apply them in one last build (not reviewed again).
            # Only when that review did not ask for a new crop, a wider box or another orientation.
            cut_left = {pdf_side(s_, opts["rot"]) for s_ in (v.get("cut_off") or [])} - {k_ for k_, n_ in widened.items() if n_ >= 1}
            geo = v.get("wrong_crop") or v.get("extra_views") or cut_left or v.get("wrong_orientation") or widened_now
            if not geo and take_fixes(v):
                step("front view: applying the last review's fixes in a final build"); build()
                rep["final_fixes_applied"] = True
    except RuntimeError as e:
        rep["error"] = str(e); return rep

    rep["_t_outline_start"] = time.time()
    # a blank front view (everything erased) must never get an invented outline
    try:
        import numpy as _np
        from PIL import Image as _Im
        _g = _np.asarray(_Im.open(front).convert("L"))
        if (_g < 128).mean() < 0.002:
            rep["needs_human"] = "front view is empty (nothing left after cleanup)"
            rep["outline"] = "skipped: empty front view"; step("front view: EMPTY -> no outline, marked NEEDS REVIEW")
            return rep
    except Exception:
        pass
    if NO_OUTLINE:                                               # --no-outline: front view only
        rep["outline"] = "skipped"; return rep
    # 3. outline: vector (made by make2) -> automatic raster -> Claude trace; always checked
    ov = tdir / f"ov_{name[:80]}.jpg"; fb = ""; ok = False
    if outline.exists():                                         # vector outline from make2: still checked
        rep["outline"] = "vector"
        v = check_vector_outline(front, outline); rep["check_vector"] = v
        ok = v["ok"]; fb = "" if ok else "vector outline rejected: " + v.get("feedback", "")
        if not ok: outline.unlink()
    for attempt in range(4):
        if ok: break
        plan = plan_outline(front, fb); rep[f"outline{attempt}"] = plan
        s = scaled(front).size; W, H = Image.open(front).size
        if plan["method"] == "auto" and plan.get("roi"):
            r = plan["roi"]; roi = f"{r[0]/s[0]:.4f},{r[1]/s[1]:.4f},{r[2]/s[0]:.4f},{r[3]/s[1]:.4f}"
            bl = ";".join(f"{q[0]/s[0]:.4f},{q[1]/s[1]:.4f},{q[2]/s[0]:.4f},{q[3]/s[1]:.4f}" for q in plan.get("blank") or [] if len(q) == 4)
            res = run(HERE / "rasteroutline.py", front, outline, "--roi", roi, "--overlay", ov, *(["--blank", bl] if bl else []))
            if res.returncode: fb = "automatic outline found no closed shape; trace it"; continue
        else:
            args = [HERE / "trace.py", front, outline, ov, plan.get("points", "")]
            if plan.get("axis") is not None: args += ["--axis", plan["axis"]]
            if run(*args).returncode: fb = "points could not be drawn"; continue
        v = check_trace(ov); rep[f"check{attempt}"] = v
        ok = v["ok"]; fb = v.get("feedback", "")
    if not ok: rep["needs_human"] = rep.get("needs_human", "") + " outline"

    run(HERE / "compare.py", front, outline, cdir / f"{name} - Compare.jpg", name)
    return rep


if __name__ == "__main__":
    import legal as LG
    ap = argparse.ArgumentParser()
    ap.add_argument("src"); ap.add_argument("out")
    ap.add_argument("--reuse", nargs="*", default=[], help="earlier output folders to reuse duplicates from")
    ap.add_argument("--limit", type=int, default=0, help="process only the first N PDFs (trial runs)")
    ap.add_argument("--legal", action="store_true", help="also extract legal language into 'Legal Language.xlsx'")
    ap.add_argument("--legal-only", action="store_true", help="only extract legal language (no images)")
    ap.add_argument("--no-sheet", action="store_true", help="skip the Berlin spec-sheet PDF (and the legal step it needs)")
    ap.add_argument("--no-outline", action="store_true", help="skip the outline (no outline JPG, compare image or SVG)")
    ap.add_argument("--no-photo", action="store_true", help="no product-photo fallback when a sheet has no drawing")
    ap.add_argument("--workers", type=int, default=1,
                    help="process this many PDFs at the same time (default 1 = one after another)")
    a = ap.parse_args()
    do_images = not a.legal_only
    NO_PHOTO = a.no_photo
    NO_OUTLINE = a.no_outline
    do_svg = do_images and not a.no_outline
    do_sheet = do_images and not a.no_sheet                      # spec sheet needs the legal text too
    do_legal = a.legal or a.legal_only or do_sheet
    import spec_sheet as SS
    src, out = Path(a.src), Path(a.out); out.mkdir(parents=True, exist_ok=True)
    pdfs = sorted(src.glob("*.pdf")); pdfs = pdfs[:a.limit] if a.limit else pdfs
    seen = {}; TIMES = {}; LEGAL = {}
    ZERO = lambda: {"front_view": 0.0, "outline": 0.0, "legal": 0.0, "other": 0.0, "calls": 0}
    new = not (out / "cost_log.csv").exists()
    COST["log"] = open(out / "cost_log.csv", "a")
    if new: COST["log"].write("time,file,stage,step,model,input_tokens,cache_write_tokens,cache_read_tokens,output_tokens,cost_usd\n")
    if a.workers > 1 and len(pdfs) > 1:
        # ---- parallel: each group of PDFs runs as its own pipeline.py in a temporary folder; its
        # results are merged into `out` as soon as it finishes, so the output folder, report.jsonl,
        # cost_log.csv, legal.jsonl, Legal Language.xlsx and cost_summary.csv look like a normal run.
        import subprocess, tempfile, threading
        from concurrent.futures import ThreadPoolExecutor
        groups = {}
        for pdf in pdfs: groups.setdefault(base_name(pdf.stem), []).append(pdf)   # duplicates stay together
        fwd = [x for x, on in (("--legal", a.legal), ("--legal-only", a.legal_only), ("--no-sheet", a.no_sheet),
                                ("--no-outline", a.no_outline), ("--no-photo", a.no_photo)) if on]
        if a.reuse: fwd += ["--reuse"] + [str(Path(x).resolve()) for x in a.reuse]
        merge_lock = threading.Lock()
        SKIP = {"report.jsonl", "cost_log.csv", "legal.jsonl", "cost_summary.csv", "Legal Language.xlsx"}
        print(f"Processing {len(pdfs)} PDF(s) with {min(a.workers, len(groups))} at a time", flush=True)

        def run_group(group):
            tag = group[0].stem[:12]
            with tempfile.TemporaryDirectory(prefix="pipe_") as d:
                tin, tout = Path(d) / "in", Path(d) / "out"; tin.mkdir()
                for pdf in group:
                    shutil.copy(pdf, tin / pdf.name)
                    mp = pdf.with_name(pdf.stem + ".meta.json")
                    if mp.exists(): shutil.copy(mp, tin / mp.name)
                cmd = [sys.executable, os.environ.get("PIPELINE_CHILD") or str(Path(__file__).resolve()), str(tin), str(tout)] + fwd
                p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                     env=dict(os.environ, PYTHONUNBUFFERED="1"))
                for line in p.stdout:
                    if line.strip() and not line.startswith(("Legal language written to", "Cost this run:")):
                        print(f"{tag:<12} | {line.rstrip()}", flush=True)
                p.wait()
                with merge_lock:
                    for f in tout.rglob("*"):                      # images, sheets, SVGs, review files
                        if f.is_file() and f.name not in SKIP:
                            dest = out / f.relative_to(tout); dest.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(f, dest)
                    lines = (tout / "cost_log.csv").read_text().splitlines()[1:] if (tout / "cost_log.csv").exists() else []
                    if lines: COST["log"].write("\n".join(lines) + "\n"); COST["log"].flush()
                    if (tout / "legal.jsonl").exists():
                        with open(out / "legal.jsonl", "a") as llog:
                            for l in (tout / "legal.jsonl").read_text(encoding="utf-8").splitlines():
                                if l.strip():
                                    lr = json.loads(l); lr["folder"] = src.name      # real input folder name
                                    llog.write(json.dumps(lr, ensure_ascii=False) + "\n")
                    if (tout / "report.jsonl").exists():
                        with open(out / "report.jsonl", "a") as log:
                            for l in (tout / "report.jsonl").read_text().splitlines():
                                if not l.strip(): continue
                                rep = json.loads(l); log.write(l + "\n")
                                COST["per_file"][rep["name"]] = {**ZERO(), **rep.get("cost_usd", {})}
                                TIMES[rep["name"]] = rep.get("seconds") or {"front_view": 0, "outline": 0, "legal": 0, "total": 0}
                    elif p.returncode:
                        for pdf in group:
                            print(f"{pdf.name} -> NEEDS REVIEW:error: pipeline stopped (exit code {p.returncode})", flush=True)

        with ThreadPoolExecutor(max_workers=a.workers) as pool:
            for fut in [pool.submit(run_group, g) for g in groups.values()]: fut.result()
    else:
      with open(out / "report.jsonl", "a") as log, open(out / "legal.jsonl", "a") as llog:
        for pdf in pdfs:
            key = base_name(pdf.stem); COST["file"] = pdf.stem; t0 = time.time()
            dup = key in seen and len(key) > 6
            rep = {"name": pdf.stem}
            # --- images ---
            if do_images:
                if dup:                                              # duplicate inside this batch
                    rep["duplicate_of"] = seen[key]
                    for sub, suf in (("Front Views", " - Front View.jpg"), ("Outlines", " - Outline.jpg"), ("Outline Review", " - Compare.jpg")):
                        s_ = out / sub / f"{seen[key]}{suf}"
                        if s_.exists(): shutil.copy(s_, out / sub / f"{pdf.stem}{suf}")
                else:
                    try:
                        rep = process(pdf, out, [Path(r) for r in a.reuse])
                    except Exception as e:                           # one bad file must not stop the run
                        rep = {"name": pdf.stem, "needs_human": f"error: {type(e).__name__}: {str(e)[:300]}"}
            t1 = time.time(); to = rep.pop("_t_outline_start", None)
            # --- legal language ---
            if do_legal:
                if dup and seen[key] in LEGAL:
                    lr = {**LEGAL[seen[key]], "notes": (LEGAL[seen[key]].get("notes", "") + f" Same drawing as {seen[key]}.").strip()}
                else:
                    step("legal text: starting")
                    try: lr = LG.extract(pdf, ask, b64, frac_grid)
                    except Exception as e: lr = {"error": f"{type(e).__name__}: {str(e)[:300]}"}
                lr = {"folder": src.name, "file": pdf.name, **lr}; LEGAL[pdf.stem] = lr
                llog.write(json.dumps(lr, ensure_ascii=False) + "\n"); llog.flush()
                rep["legal"] = {k: lr.get(k) for k in ("supplier", "how", "error") if lr.get(k)}
                rep["legal"]["notices"] = len(lr.get("notices", []))
            # --- Berlin spec sheet (A4 PDF) + outline SVG
            if do_sheet or do_svg:
                fj = out / "Front Views" / f"{re.sub(r"\.pdf$", "", pdf.stem, flags=re.I)} - Front View.jpg"
                oj = out / "Outlines" / f"{re.sub(r"\.pdf$", "", pdf.stem, flags=re.I)} - Outline.jpg"
                (out / "Spec Sheets").mkdir(exist_ok=True); (out / "Outline SVG").mkdir(exist_ok=True)
                # optional sidecar "<pdf name>.meta.json" next to the PDF (the worker writes it from the entity)
                meta = {}
                mp = pdf.with_name(pdf.stem + ".meta.json")
                if mp.exists():
                    try: meta = json.loads(mp.read_text(encoding="utf-8"))
                    except Exception: meta = {}
                try:
                    if do_sheet and fj.exists():
                        step("spec sheet: drawing the PDF")
                        notices = [n["text"] for n in LEGAL.get(pdf.stem, {}).get("notices", [])]
                        supplier = LEGAL.get(pdf.stem, {}).get("supplier") or ""
                        # meta {"description": "..."} replaces "Product description",
                        # {"retail_product_id": "..."} fills the RETAIL PRODUCT ID row
                        title = (meta.get("description") or "").strip() or SS.TITLE
                        rpid = str(meta.get("retail_product_id") or "").strip()
                        header = (SS.HEADER_ROW[0], rpid or SS.HEADER_ROW[1])
                        # {"fields": [[label, value], ...]}; an empty list leaves the table area empty,
                        # no "fields" key at all (plain local run) keeps the static placeholder rows
                        fields = [tuple(x) for x in meta["fields"]] if "fields" in meta else SS.FIELDS
                        SS.make_sheet(str(fj), str(out / "Spec Sheets" / f"{fj.name[:-len(' - Front View.jpg')]}.pdf"), notices,
                                      title=title, header=header, fields=fields, names=[supplier])
                        rep["sheet_title"] = "entity description" if title != SS.TITLE else "default"
                        rep["sheet"] = "ok"
                    if do_svg and oj.exists():
                        step("outline: writing the SVG")
                        # meta {"size_mm": [width, height]} -> real-size SVG (100 px per mm); else generic size
                        smm = meta.get("size_mm")
                        try: smm = (float(smm[0]), float(smm[1])) if smm else None
                        except (TypeError, ValueError, IndexError): smm = None
                        ok = SS.outline_svg(str(oj), str(out / "Outline SVG" / f"{oj.name[:-len(' - Outline.jpg')]} - Outline.svg"),
                                            size_mm=smm, info=rep)
                        rep["svg"] = "ok" if ok else "failed: no outline shape found"
                except Exception as e:
                    rep["sheet"] = f"error: {type(e).__name__}: {str(e)[:200]}"
            t2 = time.time()
            if not dup: seen[key] = pdf.stem
            c = COST["per_file"].get(pdf.stem, ZERO())
            rep["cost_usd"] = {k: round(v, 4) for k, v in c.items()}
            secs = {"front_view": round((to or t1) - t0, 1), "outline": round(t1 - to, 1) if to else 0.0,
                    "legal": round(t2 - t1, 1), "total": round(t2 - t0, 1)}
            rep["seconds"] = secs; TIMES[pdf.stem] = secs
            log.write(json.dumps(rep) + "\n"); log.flush()
            status = "-> NEEDS REVIEW:" + rep["needs_human"] if "needs_human" in rep else "-> ok"
            extra = f" | legal: {rep['legal'].get('supplier','?')}, {rep['legal']['notices']} notice(s)" if do_legal else ""
            print(pdf.name, status, extra,
                  f"| front ${c['front_view']:.3f}  outline ${c['outline']:.3f}  legal ${c['legal']:.3f}  calls {c['calls']}"
                  f" | time {secs['total']:.0f}s (front {secs['front_view']:.0f}s, outline {secs['outline']:.0f}s, legal {secs['legal']:.0f}s)")

    if do_legal:
        LG.write_excel(out / "legal.jsonl", out / "Legal Language.xlsx")
        print(f"\nLegal language written to {out / 'Legal Language.xlsx'}")

    # per-file summary (this run) and totals
    K = ["front_view", "outline", "legal", "other"]
    with open(out / "cost_summary.csv", "w") as f:
        f.write("file,front_view_usd,outline_usd,legal_usd,other_usd,total_usd,calls,front_view_sec,outline_sec,legal_sec,total_sec\n")
        T = ZERO(); ST = {"front_view": 0.0, "outline": 0.0, "legal": 0.0, "total": 0.0}
        for name in TIMES:
            c = COST["per_file"].get(name, ZERO())
            for k in ST: ST[k] += TIMES[name][k]
            for k in T: T[k] += c[k]
            f.write(json.dumps(name) + "," + ",".join(f"{c[k]:.4f}" for k in K) + f",{sum(c[k] for k in K):.4f},{c['calls']},"
                    + ",".join(str(TIMES[name][k]) for k in ST) + "\n")
        m = max(1, len(TIMES)); tot = sum(T[k] for k in K)
        f.write(f'"TOTAL ({len(TIMES)} files)",' + ",".join(f"{T[k]:.4f}" for k in K) + f",{tot:.4f},{T['calls']}," + ",".join(f"{ST[k]:.1f}" for k in ST) + "\n")
        f.write('"AVERAGE per file",' + ",".join(f"{T[k]/m:.4f}" for k in K) + f",{tot/m:.4f},{T['calls']/m:.1f}," + ",".join(f"{ST[k]/m:.1f}" for k in ST) + "\n")
    print(f"\nCost this run: front views ${T['front_view']:.2f}, outlines ${T['outline']:.2f}, legal ${T['legal']:.2f}, "
          f"total ${tot:.2f} for {len(TIMES)} files (avg ${tot/m:.3f}/file). See cost_log.csv and cost_summary.csv")
