"""Fallback for sheets with NO dimensioned drawing of the part (product data / marketing sheets).

Used only after pick_crop found no front view on pages 1-3. The front view becomes an embedded
product photo of the part, the outline is traced from the photo's own transparency mask.

  candidates(pdf)          embedded images on pages 1-3 that have a clean background: a
                           transparency mask (smask), or a plain white border
  contact_sheet(cands)     numbered thumbnails, shown to Claude once to pick the photo
  build(cand, front, outline, mirror)
                           front view = photo on white, 40 px margin
                           outline    = outer edge of the mask, 6 px line; mirror "left"/"right"
                           traces that half and mirrors it (drops a wire handle or other
                           one-sided bulge on a symmetric part)

The result has no dimensions, so the pipeline always marks it for review.
First case: M&M Industries 5.0-M2 pail data sheet (photos only; the only dimensioned drawings
are pallets).
"""
import io
import cv2
import pymupdf as fitz
import numpy as np
from PIL import Image, ImageDraw, ImageFont

MIN_SIDE = 250          # px of the embedded image
PAD = 40


def _decode(doc, xref):
    info = doc.extract_image(xref)
    im = cv2.imdecode(np.frombuffer(info["image"], np.uint8), cv2.IMREAD_COLOR)
    if im is None:                                   # unusual colourspace: let PyMuPDF convert
        pix = fitz.Pixmap(doc, xref)
        if pix.n - pix.alpha >= 4: pix = fitz.Pixmap(fitz.csRGB, pix)
        im = cv2.cvtColor(np.frombuffer(pix.samples, np.uint8).reshape(pix.h, pix.w, pix.n)[..., :3].copy(), cv2.COLOR_RGB2BGR)
    mask = None
    if info.get("smask"):
        m = doc.extract_image(info["smask"])
        mask = cv2.imdecode(np.frombuffer(m["image"], np.uint8), cv2.IMREAD_GRAYSCALE)
        if mask is not None: mask = cv2.resize(mask, (im.shape[1], im.shape[0]))
    return im, mask


def _plain_bg_mask(im):
    """Mask for a photo on a plain single-colour background (white, or a solid colour such as the
    navy behind the 3W Plastics cover photo), when the image has no smask."""
    border = np.concatenate([im[0], im[-1], im[:, 0], im[:, -1]]).astype(int)
    bg = np.median(border, 0)
    if np.abs(border - bg).max(1).mean() > 12: return None         # border is not one plain colour
    dist = np.abs(im.astype(int) - bg).max(2).astype(np.uint8)
    dist = cv2.GaussianBlur(dist, (5, 5), 0)                         # smooth JPEG-jagged edges
    ink = (dist > 25).astype(np.uint8) * 255
    ink = cv2.morphologyEx(ink, cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8))
    pad = cv2.copyMakeBorder(ink, 1, 1, 1, 1, cv2.BORDER_CONSTANT, 0)
    cv2.floodFill(pad, np.zeros((pad.shape[0] + 2, pad.shape[1] + 2), np.uint8), (0, 0), 255)
    m = cv2.bitwise_not(pad)[1:-1, 1:-1] | ink
    m = cv2.morphologyEx(m, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5)))
    return cv2.erode(m, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5)))   # drop the background fringe


def candidates(pdf):
    doc = fitz.open(pdf); out, seen = [], set()
    for pno in range(min(3, len(doc))):
        for info in doc[pno].get_image_info(xrefs=True):
            x = info.get("xref")
            if not x or x in seen or min(info["width"], info["height"]) < MIN_SIDE: continue
            seen.add(x)
            try: im, mask = _decode(doc, x)
            except Exception: continue
            src = "mask"
            if mask is None: mask, src = _plain_bg_mask(im), "plain colour"
            if mask is None: continue
            fg = (mask > 128).mean()
            if not 0.05 < fg < 0.95: continue               # empty, or no real background
            out.append({"page": pno + 1, "xref": x, "img": im, "mask": mask, "bg": src})
    return out


def contact_sheet(cands, cell=320):
    f = None
    for p in ("DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
        try: f = ImageFont.truetype(p, 28); break
        except OSError: pass
    cols = min(4, len(cands)); rows = (len(cands) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * cell, rows * cell), "white"); d = ImageDraw.Draw(sheet)
    for i, c in enumerate(cands):
        a = (c["mask"].astype(np.float32) / 255)[..., None]
        comp = (c["img"] * a + 255 * (1 - a)).astype(np.uint8)
        t = Image.fromarray(cv2.cvtColor(comp, cv2.COLOR_BGR2RGB)); t.thumbnail((cell - 20, cell - 50))
        x, y = (i % cols) * cell, (i // cols) * cell
        sheet.paste(t, (x + 10, y + 40)); d.text((x + 10, y + 5), str(i + 1), fill=(200, 0, 0), font=f)
        d.rectangle([x, y, x + cell - 1, y + cell - 1], outline=(180, 180, 180))
    return sheet


def build(cand, front_path, outline_path, mirror="none", scale=2.0):
    im, mask = cand["img"], cand["mask"]
    ys, xs = np.where(mask > 128)
    x0, x1, y0, y1 = xs.min(), xs.max() + 1, ys.min(), ys.max() + 1
    a = (mask.astype(np.float32) / 255)[..., None]
    comp = (im * a + 255 * (1 - a)).astype(np.uint8)[y0:y1, x0:x1]
    m = mask[y0:y1, x0:x1]
    if scale != 1:
        comp = cv2.resize(comp, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
        m = cv2.resize(m, (comp.shape[1], comp.shape[0]), interpolation=cv2.INTER_CUBIC)
    front = cv2.copyMakeBorder(comp, PAD, PAD, PAD, PAD, cv2.BORDER_CONSTANT, value=(255, 255, 255))
    cv2.imwrite(str(front_path), front, [cv2.IMWRITE_JPEG_QUALITY, 92])

    b = np.zeros(front.shape[:2], np.uint8); b[PAD:-PAD, PAD:-PAD] = (m > 128) * 255
    if mirror in ("left", "right"):
        # axis: middle of the widest rows in the top fifth (rim/lid), robust to a side handle below
        H = b.shape[0]; ys_, = np.where(b.any(1)); top = ys_.min(); h = ys_.max() - top
        mids = []
        for y in range(top, top + max(5, h // 5)):
            r = np.where(b[y] > 0)[0]
            if len(r): mids.append((r[0] + r[-1]) / 2)
        cx = int(round(np.median(mids)))
        half = b[:, :cx] if mirror == "left" else b[:, cx:][:, ::-1]
        full = np.hstack([half, half[:, ::-1]])
        nb = np.zeros_like(b); w = min(full.shape[1], b.shape[1] - (cx - half.shape[1]))
        start = cx - half.shape[1]; nb[:, start:start + w] = full[:, :w]; b = nb
    b = cv2.morphologyEx(b, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
    cs, _ = cv2.findContours(b, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    c = cv2.approxPolyDP(max(cs, key=cv2.contourArea), 1.5, True)
    ol = np.full_like(front, 255); cv2.drawContours(ol, [c], -1, (0, 0, 0), 6, cv2.LINE_AA)
    cv2.imwrite(str(outline_path), ol, [cv2.IMWRITE_JPEG_QUALITY, 92])
    ov = front.copy(); cv2.drawContours(ov, [c], -1, (0, 0, 255), 4, cv2.LINE_AA)
    return Image.fromarray(cv2.cvtColor(ov, cv2.COLOR_BGR2RGB))
