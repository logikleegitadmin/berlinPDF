"""Berlin tech-spec sheet (one A4 landscape PDF page) and outline SVG.

usage (stand-alone):
  spec_sheet.py front.jpg outline.jpg out.pdf out.svg [--legal "extra notice text" ...] [--title "..."]

Layout follows the Berlin supplier-item tech spec template:
  top left   : Berlin logo + product description (static for now: "Product description")
  top right  : BERLINPACKAGING.COM / 1.800.2.BERLIN + QR code (links to berlinpackaging.com)
  middle     : the extracted front view, fitted into a framed area
  right      : attribute table (RETAIL PRODUCT ID header + rows; static placeholder values for now)
  bottom     : Berlin's standard confidentiality notice, then any legal text extracted from the
               supplier PDF
The placeholder texts are in TITLE / FIELDS below, so they can later be filled from other data
(make_sheet takes them as arguments).
"""
import argparse, io, os, re
from pathlib import Path

import cv2
import numpy as np
import pymupdf as fitz

HERE = Path(__file__).parent
LOGO = HERE / "assets" / "berlin_logo.png"

TITLE = "Product description"
BERLIN_NOTICE = ("This document contains confidential and proprietary information of Berlin Packaging L.L.C. and "
                 "its suppliers, is provided solely for evaluating and purchasing products from Berlin, and may not "
                 "be copied, used for any other purpose, or disclosed to any third party without Berlin's prior "
                 "written consent.")
HEADER_ROW = ("Retail Product ID", "-")
FIELDS = [("Style", "-"), ("Normalized Fill Volume", "-"), ("Neck Finish Style", "-"),
          ("Neck Finish Shorthand", "-"), ("Packing Schema", "-"), ("Material /Material 2", "-"),
          ("Primary Color", "-"), ("Tamper Evident Capable", "-"), ("CRSF Type", "-"),
          ("Ratchet Present", "-"), ("Handle Present", "-"), ("Graduations Present", "-"),
          ("Pinch Grip", "-"), ("Double Walled", "-"), ("UN Solid Base Rating", "-"),
          ("UN Liquid Base Rating", "-")]
QR_URL = "https://www.berlinpackaging.com"

RED = (0xE2 / 255, 0x1A / 255, 0x22 / 255)
DARK = (0x23 / 255, 0x1F / 255, 0x20 / 255)
GREY_LINE = (0.851, 0.851, 0.851)
ROW_FILL = (0.98, 0.98, 0.98)
HEAD_FILL = (0.961, 0.961, 0.961)


def qr_png(url):
    import qrcode
    q = qrcode.QRCode(border=0, box_size=10, error_correction=qrcode.constants.ERROR_CORRECT_M)
    q.add_data(url); q.make(fit=True)
    img = q.make_image(fill_color="#E21A22", back_color="white")
    buf = io.BytesIO(); img.save(buf, "PNG"); return buf.getvalue()


def fit_text(page, rect, text, font, size, color, align=0, min_size=4.0, lineheight=1.2):
    """Write text into rect, shrinking the font until it fits."""
    s = size
    while s >= min_size:
        # measure on a scratch page first so nothing is drawn twice
        scratch = fitz.open().new_page(width=page.rect.width, height=page.rect.height)
        if scratch.insert_textbox(rect, text, fontname=font, fontsize=s, align=align, lineheight=lineheight) >= 0:
            page.insert_textbox(rect, text, fontname=font, fontsize=s, color=color, align=align, lineheight=lineheight)
            return s
        s -= 0.25
    page.insert_textbox(rect, text, fontname=font, fontsize=min_size, color=color, align=align, lineheight=lineheight)
    return min_size


# company suffixes / codes: written this way, and their full stop never ends a sentence
FIXED = {"LLC": "LLC", "L.L.C": "L.L.C", "INC": "Inc", "LTD": "Ltd", "CORP": "Corp", "CO": "Co", "PLC": "PLC",
         "GMBH": "GmbH", "AG": "AG", "SA": "SA", "S.A": "S.A", "SAS": "SAS", "SPA": "SpA", "S.P.A": "S.p.A",
         "BV": "BV", "B.V": "B.V", "NV": "NV", "USA": "USA", "U.S.A": "U.S.A", "US": "US", "U.S": "U.S",
         "UK": "UK", "EU": "EU", "PRC": "PRC", "IP": "IP"}

CONTINUE = {"and", "or", "is", "are", "was", "were", "to", "of", "in", "for", "with", "has", "have", "may",
            "shall", "and/or", "its", "which", "that", "who", "nor", "but", "will", "be", "as", "by", "on", "at"}

def sentence_case(text, names=()):
    """ALL-CAPS legal text -> sentence case for the spec sheet. Text that is not mostly upper case
    is left as printed. Company suffixes and country codes (LLC, Inc, Corp, USA ...), words with
    digits, dotted initialisms (N.E.W.) and the supplier name keep their form."""
    letters = [c for c in text if c.isalpha()]
    if not letters or sum(c.isupper() for c in letters) / len(letters) < 0.8: return text
    out, start = [], True
    for tok in re.split(r"(\s+)", text):
        if not tok or tok.isspace(): out.append(tok); continue
        m = re.match(r"^([(\[\"']*)(.*?)([)\]\"',;:.!?]*)$", tok)
        pre, core, post = m.group(1), m.group(2), m.group(3)
        key = core.upper().rstrip(".")
        fixed = key in FIXED
        if fixed: w = FIXED[key] + core[len(key):]
        elif any(ch.isdigit() for ch in core) or re.fullmatch(r"(?:[A-Za-z]\.){2,}[A-Za-z]?", core): w = core
        else:
            w = core.lower()
            # after "LLC." / "Corp." a new sentence starts unless the sentence clearly goes on
            if start is True or (start == "suffix" and w not in CONTINUE): w = w[:1].upper() + w[1:]
        out.append(pre + w + post)
        start = "suffix" if fixed and "." in (post + core[-1:]) else bool(re.search(r"[.!?]", post))
    s = "".join(out)
    for n in names:                                   # supplier names as written in the mapping
        if n and len(n) > 2: s = re.sub(re.escape(n), n, s, flags=re.I)
    return s

# header positions from the customer's "Tech Spec Header Placement Guide" (pt, from the page's top-left)
HDR = {"logo": (30, 19, 71.35, 49),      # A: visible logo artwork (incl. the ®), 41.35 x 30
       "text_x": 88,                     # B: left edge of the product text
       "contact_right": 766,             # C: right edge of website / phone
       "qr": (782, 19, 812, 49),         # D: QR code, 30 x 30
       "base1": 31.2, "base2": 44.0,     # baselines of line 1 and line 2 (both text blocks)
       "text_size": 10, "contact_size": 7}
URL_Y = HDR["base1"]
BORDER_W = 0.75      # one line thickness for the drawing frame and every table border

def make_sheet(front_jpg, out_pdf, legal_texts=(), title=TITLE, header=HEADER_ROW, fields=FIELDS, qr_url=QR_URL,
               names=()):
    doc = fitz.open()
    W, H = fitz.paper_size("a4-l")                     # 842 x 595 pt
    p = doc.new_page(width=W, height=H)
    M = 30                                             # page margin
    TABLE_W = 190
    top, frame_bottom = 62, 532
    tx0 = W - M - TABLE_W                              # table left
    fx0, fx1 = M, tx0 - 10                             # drawing frame

    # --- header, laid out by the customer's placement guide (see HDR)
    if LOGO.exists():
        # place the visible artwork only: the logo file has empty space round it, which is ignored
        from PIL import Image
        im = Image.open(LOGO).convert("RGB")
        bb = Image.eval(im.convert("L"), lambda v: 255 if v < 235 else 0).getbbox() or (0, 0, *im.size)
        buf = io.BytesIO(); im.crop(bb).save(buf, "PNG")
        p.insert_image(fitz.Rect(HDR["logo"]), stream=buf.getvalue(), keep_proportion=True)
    # B: product description, Helvetica 10 pt, left edge at 88 pt, ending before the right edge of the
    # drawing box, at most two lines on the guide's
    # baselines (31.2 / 44). If it needs more than two lines it is set smaller (down to 7 pt, same
    # baselines); only then is the end of line 2 shortened with "...".
    room = fx1 - HDR["text_x"]                      # never past the right edge of the drawing box below
    L = lambda t, sz: fitz.get_text_length(t, fontname="helv", fontsize=sz)

    def wrap(words, sz):
        lines, cur = [], ""
        for w in words:
            t = (cur + " " + w).strip()
            if cur and L(t, sz) > room: lines.append(cur); cur = w
            else: cur = t
        return lines + ([cur] if cur else [])

    words = str(title or "").split()
    size = HDR["text_size"]
    while size > 7 and len(wrap(words, size)) > 2: size -= 0.25
    lines = wrap(words, size)
    if len(lines) > 2:
        last = " ".join(lines[1:])
        while len(last) > 1 and L(last + "...", size) > room: last = last[:-1].rstrip()
        lines = [lines[0], last + "..."]
    for text, base in zip(lines, (HDR["base1"], HDR["base2"])):
        p.insert_text((HDR["text_x"], base), text, fontname="helv", fontsize=size, color=DARK)

    # C + D: website / phone right-aligned at 766 pt (Helvetica Bold 7 pt, Berlin red) and the QR code
    p.insert_image(fitz.Rect(HDR["qr"]), stream=qr_png(qr_url))
    for txt, y in (("BERLINPACKAGING.COM", HDR["base1"]), ("1.800.2.BERLIN", HDR["base2"])):
        tl = fitz.get_text_length(txt, fontname="hebo", fontsize=HDR["contact_size"])
        p.insert_text((HDR["contact_right"] - tl, y), txt, fontname="hebo", fontsize=HDR["contact_size"], color=RED)

    # --- drawing frame + front view
    frame = fitz.Rect(fx0, top, fx1, frame_bottom)
    p.draw_rect(frame, color=GREY_LINE, width=BORDER_W)          # square corners, like the table
    if front_jpg and os.path.exists(front_jpg):
        im = cv2.imread(str(front_jpg)); h, w = im.shape[:2]
        box = frame + (18, 18, -18, -18)
        s = min(box.width / w, box.height / h)
        dw, dh = w * s, h * s
        r = fitz.Rect(box.x0 + (box.width - dw) / 2, box.y0 + (box.height - dh) / 2,
                      box.x0 + (box.width + dw) / 2, box.y0 + (box.height + dh) / 2)
        p.insert_image(r, filename=str(front_jpg))

    # --- attribute table
    rows = [header] + list(fields)
    # the RETAIL PRODUCT ID row is a normal-height row (same height and font size as the others);
    # it keeps its light grey fill and bold text
    row_h = (frame_bottom - top) / max(len(FIELDS) + 1, len(rows))   # short tables keep the design's row height
    head_h = row_h
    hr = fitz.Rect(tx0, top, W - M, top + head_h)
    p.draw_rect(hr, color=None, fill=HEAD_FILL)                       # header fill, border drawn below
    p.draw_rect(fitz.Rect(tx0, top, W - M, frame_bottom), color=GREY_LINE, width=BORDER_W)   # whole table outline
    p.draw_line(fitz.Point(tx0, top + head_h), fitz.Point(W - M, top + head_h), color=GREY_LINE, width=BORDER_W)
    lab_x, val_x = tx0 + 9, tx0 + 104

    def n_lines(text, font, size, width):
        """Lines the text wraps to in a box this wide (measured, not guessed from its length: 'Controlled
        Dosage Capable' is 25 characters but fits on one line and was lifted off centre)."""
        n, cur = 0, ""
        for para in str(text).split("\n"):
            n += 1; cur = ""
            for w in para.split():
                t = (cur + " " + w).strip()
                if cur and fitz.get_text_length(t, fontname=font, fontsize=size) > width: n += 1; cur = w
                else: cur = t
        return max(n, 1)

    def cell(y0, k, v, font):
        cell_y = y0 + (row_h - 9) / 2
        for txt, x0_, x1_ in ((k, lab_x, val_x - 4), (v, val_x, W - M - 6)):    # labels come from configuration
            sz = 7.0                                                             # largest size whose lines fit the row
            while sz > 5 and n_lines(txt, font, sz, x1_ - x0_ - 2) * sz * 1.2 > row_h + 2: sz -= 0.25
            lift = (n_lines(txt, font, sz, x1_ - x0_ - 2) - 1) * sz * 1.2 / 2    # centre wrapped text on the row
            fit_text(p, fitz.Rect(x0_, cell_y - lift, x1_, y0 + row_h), str(txt), font, sz, (0, 0, 0), min_size=5)

    cell(top, header[0], header[1], "hebo")
    for i, (k, v) in enumerate(fields):
        y0 = top + head_h + i * row_h
        if i % 2 == 1:
            p.draw_rect(fitz.Rect(tx0 + 0.4, y0, W - M - 0.4, y0 + row_h), color=None, fill=ROW_FILL)
        cell(y0, k, v, "helv")

    # --- legal text at the bottom
    extra = [sentence_case(t.strip(), names) for t in legal_texts if t and t.strip()]   # ALL CAPS -> sentence case
    text = " ".join([BERLIN_NOTICE] + extra)            # supplier notices continue on the same line
    fit_text(p, fitz.Rect(M, frame_bottom + 6, W - M, H - 10), text, "helv", 5, (0, 0, 0), min_size=3.5, lineheight=1.15)   # legal text 5 pt (user, 31 Dec)

    doc.set_metadata({"title": title, "creator": "front_view_pipeline"})
    doc.save(out_pdf, garbage=3, deflate=True)
    return out_pdf


SVG_SIZE = 1000      # longest side of every outline SVG, in SVG units
SVG_STROKE = 4.0     # line thickness, the same for every file (0.4% of the longest side)

SVG_PX_PER_MM = float(os.environ.get("SVG_PX_PER_MM", "100"))   # real-size SVG: pixels per millimetre
SVG_STROKE_MM = float(os.environ.get("SVG_STROKE_MM", "0.5"))   # line thickness on a real-size SVG

def outline_svg(outline_jpg, out_svg, stroke=SVG_STROKE, size=SVG_SIZE, size_mm=None, info=None):
    """Outline image -> vector SVG path (no fill, black stroke), standardised:
    - the path follows the CENTRE of the drawn outline line, scaled so the shape's longest side is
      `size` units, with the same `stroke` thickness in every file;
    - the canvas is cropped to the shape: only half a line width around it, no side margins.
    Separate parts drawn apart (e.g. a dip tube) are kept as extra paths.
    size_mm=(width_mm, height_mm): real-size canvas instead, SVG_PX_PER_MM pixels per mm
    (width = width_mm*100, height = height_mm*100 by default); the shape fills it exactly,
    line thickness SVG_STROKE_MM. `info` (dict) receives the mode and any shape/size mismatch."""
    g = cv2.imread(str(outline_jpg), cv2.IMREAD_GRAYSCALE)
    ink = (g < 128).astype(np.uint8) * 255
    pad = cv2.copyMakeBorder(ink, 2, 2, 2, 2, cv2.BORDER_CONSTANT, 0)
    cv2.floodFill(pad, np.zeros((pad.shape[0] + 2, pad.shape[1] + 2), np.uint8), (0, 0), 255)
    filled = cv2.bitwise_not(pad)[2:-2, 2:-2] | ink
    # half the drawn line width, so the path runs along the line's centre
    dist = cv2.distanceTransform((ink > 0).astype(np.uint8), cv2.DIST_L2, 3)
    lw = 2 * float(np.percentile(dist[dist > 0], 90)) if (dist > 0).any() else 0
    if lw >= 2:
        k = max(1, int(round(lw / 2)))
        er = cv2.erode(filled, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * k + 1, 2 * k + 1)))
        if er.any(): filled = er          # an open line would vanish: then keep its outer edge
    cnts, _ = cv2.findContours(filled, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    if not cnts: return None
    big = max(cv2.contourArea(c) for c in cnts)
    cnts = [cv2.approxPolyDP(c, 1.0, True).reshape(-1, 2).astype(float) for c in cnts if cv2.contourArea(c) >= 0.01 * big]
    allp = np.vstack(cnts)
    x0, y0 = allp.min(0); x1, y1 = allp.max(0)
    bw, bh = max(x1 - x0, 1), max(y1 - y0, 1)
    if size_mm and all(v and v > 0 for v in size_mm):
        stroke = SVG_STROKE_MM * SVG_PX_PER_MM
        W, H = size_mm[0] * SVG_PX_PER_MM, size_mm[1] * SVG_PX_PER_MM
        sx, sy = (W - stroke) / bw, (H - stroke) / bh       # outline edges land on the real width/height
        if info is not None:
            info["svg_size"] = f"{size_mm[0]:g} x {size_mm[1]:g} mm -> {W:.0f} x {H:.0f} px"
            diff = abs((bw / bh) / (size_mm[0] / size_mm[1]) - 1)
            if diff > 0.10: info["svg_shape_mismatch"] = f"drawing width/height differs {diff:.0%} from entity mm"
    else:
        sx = sy = size / max(bw, bh)
        W, H = bw * sx + stroke, bh * sy + stroke
        if info is not None: info["svg_size"] = f"generic ({W:.0f} x {H:.0f})"
    m = stroke / 2
    paths = []
    for c in cnts:
        q = (c - [x0, y0]) * [sx, sy] + m
        d = "M " + " L ".join(f"{x:.1f},{y:.1f}" for x, y in q) + " Z"
        paths.append(f'<path d="{d}" fill="none" stroke="#000" stroke-width="{stroke:g}" '
                     f'stroke-linejoin="round" stroke-linecap="round"/>')
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W:.1f} {H:.1f}" width="{W:.1f}" height="{H:.1f}">\n'
           + "\n".join(paths) + "\n</svg>\n")
    Path(out_svg).write_text(svg)
    return out_svg


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("front"); ap.add_argument("outline"); ap.add_argument("pdf"); ap.add_argument("svg")
    ap.add_argument("--legal", nargs="*", default=[]); ap.add_argument("--title", default=TITLE)
    a = ap.parse_args()
    make_sheet(a.front, a.pdf, a.legal, a.title)
    outline_svg(a.outline, a.svg)
    print("ok")
