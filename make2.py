"""Make both images for one PDF.
usage: make2.py pdf outdir_front outdir_outline x0 y0 x1 y1 [--rot DEG] [--clean TH] [--white "x0,y0,x1,y1;..."] [--keepall] [--nooutline] [--name BASE]
Coordinates are page points as displayed (rotation applied). --rot rotates the finished images clockwise to make the part upright.
Front View: non-dimension words (no digit, not a dimension label) are redacted from the text layer, plus leader lines that start at them.
Outline: thick part strokes only (or arrow-mode fallback) -> filled silhouette -> outer contour.
"""
import sys, os, re, argparse, collections, json
import numpy as np, cv2
import pymupdf as fitz
fitz.TOOLS.mupdf_display_errors(False)
from PIL import Image, ImageDraw

ap = argparse.ArgumentParser()
ap.add_argument("pdf"); ap.add_argument("fdir"); ap.add_argument("odir")
ap.add_argument("box", nargs=4, type=float)
ap.add_argument("--rot", type=int, default=0); ap.add_argument("--clean", default="0")
ap.add_argument("--white", default=""); ap.add_argument("--keepall", action="store_true")
ap.add_argument("--nooutline", action="store_true"); ap.add_argument("--page", type=int, default=1); ap.add_argument("--strip", default=""); ap.add_argument("--noborder", action="store_true"); ap.add_argument("--wfrac", default=""); ap.add_argument("--dropred", action="store_true"); ap.add_argument("--name", default="")
a = ap.parse_args()
base = a.name or os.path.splitext(os.path.basename(a.pdf))[0]
clip = fitz.Rect(*a.box)
DPI = 300; S = DPI / 72
KEEP = {"T","E","H","S","I","H1","H2","H4","REF","REF.","MIN","MIN.","MAX","MAX.","TS","T/S","DIA","DIA.","Ø","ø","R","C","D","L","W","A","B","F","G","OD","ID","I.D.","O.D.","OH","SQ","SQ.","X","TYP","TYP.","THRU","APPROX","APPROX."}
report = {"name": base}
KEEPPIX = []   # kept dimension text, in crop pixels; edge cleanup never removes blobs touching these

def boxy_neighbour(mask, ink):
    """True when the blob encloses at least two clear areas (table cells, the rings of a bottom view):
    dimension / extension lines with their arrowheads never enclose anything that big."""
    m8 = (mask & (ink > 0)).astype(np.uint8)
    # close it along the crop edge it is cut by, so cut-open table cells count as enclosed areas
    ys, xs = np.where(m8 > 0)
    if len(xs):
        H_, W_ = m8.shape; y0, y1, x0, x1 = ys.min(), ys.max(), xs.min(), xs.max()
        if x1 >= W_ - 5: m8[y0:y1 + 1, W_ - 2:] = 1
        if x0 <= 4: m8[y0:y1 + 1, :2] = 1
        if y1 >= H_ - 5: m8[H_ - 2:, x0:x1 + 1] = 1
        if y0 <= 4: m8[:2, x0:x1 + 1] = 1
    cnts, hier = cv2.findContours(m8, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    if hier is None: return False
    holes = 0
    for c, hh in zip(cnts, hier[0]):
        if hh[3] >= 0:                                    # an inner contour = an enclosed area
            x_, y_, w_, h_ = cv2.boundingRect(c)
            if w_ >= 40 and h_ >= 25 and cv2.contourArea(c) >= 1500: holes += 1
    return holes >= 2

def drop_border_bits(img):
    """remove ink blobs that touch the crop edge (pieces of other views, tables, notes) unless they are the main drawing"""
    g = np.asarray(img.convert("L")); ink = (g < 235).astype(np.uint8)
    dil = cv2.dilate(ink, np.ones((9, 9), np.uint8))
    n, lab, st, _ = cv2.connectedComponentsWithStats(dil, 8)
    if n <= 2: return img
    H, W = g.shape; m = 4
    main = 1 + int(np.argmax(st[1:, 2] * st[1:, 3]))
    mx, my, mw, mh = st[main, :4]
    arr = np.asarray(img).copy(); removed = 0
    for k in range(1, n):
        if k == main: continue
        x, y, w, h, _ = st[k]
        at_edge = x <= m or y <= m or x + w >= W - m or y + h >= H - m
        if at_edge and boxy_neighbour(lab == k, ink):
            # a table or another view cut by the crop edge: it encloses several areas (cells, rings),
            # which dimension lines never do. Remove it and everything inside its box, kept text too.
            arr[(lab == k) & (ink > 0)] = 255
            sub = (slice(y, y + h), slice(x, x + w)); arr[sub][ink[sub] > 0] = 255
            removed += 1; report["edge_tables_views"] = report.get("edge_tables_views", 0) + 1; continue
        if any(x < kx1 + 6 and x + w > kx0 - 6 and y < ky1 + 6 and y + h > ky0 - 6 for kx0, ky0, kx1, ky1 in KEEPPIX): continue
        small = w < 0.6 * mw and h < 0.6 * mh
        thin = min(w, h) < 20 and max(w, h) > 0.5 * max(W, H)      # frame / border rules
        # a frame rule runs ALONG the edge it touches; a long line that only meets an edge end-on
        # (a dimension line running down to the crop bottom) is kept
        along = (h >= w and (x <= m or x + w >= W - m)) or (w > h and (y <= m or y + h >= H - m))
        if thin and not small and not along: continue
        if (x <= m or y <= m or x + w >= W - m or y + h >= H - m) and (small or thin):
            arr[(lab == k) & (ink > 0)] = 255; removed += 1
    report["border_removed"] = removed
    return Image.fromarray(arr)

def safe_probes(page, probes):
    """A probe inside a large FILLED shape (e.g. a bottle drawn with white fill) would make
    REMOVE_IF_TOUCHED delete that whole shape - the part itself. Drop such probes.
    (Learned on 8oz Boston Round: 9 grid-line 'leaders' deleted the bottle body.)"""
    big = [d["rect"] for d in page.get_drawings() if d.get("fill") is not None
           and d["rect"].width > 20 and d["rect"].height > 20]
    # MuPDF's touch test is looser than the drawn shape (curve control points), so keep 10 pt away
    return [r for r in probes if not any((b + (-10, -10, 10, 10)).intersects(r) for b in big)]

def part_paths(page):
    """The part's own outline paths: drawn with the thick line width (any piece over 8 pt; neck
    walls are often short segments)."""
    D = [d for d in page.get_drawings() if d.get("width") and d.get("items")]
    longp = [d for d in D if max(d["rect"].width, d["rect"].height) > 60]
    if not longp: return []
    ws = sorted(d["width"] for d in longp)
    wpart = ws[int(0.9 * (len(ws) - 1))]
    return [d for d in D if d["width"] >= 0.75 * wpart and d.get("fill") is None
            and max(d["rect"].width, d["rect"].height) > 8]

def _key(d):
    return (round(d["rect"].x0, 2), round(d["rect"].y0, 2), round(d["rect"].x1, 2), round(d["rect"].y1, 2), round(d["width"], 2))

def redraw(page, paths):
    sh = page.new_shape()
    for d in paths:
        for it in d["items"]:
            if it[0] == "l": sh.draw_line(it[1], it[2])
            elif it[0] == "c": sh.draw_bezier(it[1], it[2], it[3], it[4])
            elif it[0] == "re": sh.draw_rect(it[1])
            elif it[0] == "qu": sh.draw_quad(it[1])
        sh.finish(width=d["width"], color=d.get("color") or (0, 0, 0), closePath=d.get("closePath", False),
                  lineCap=1, lineJoin=1)
    sh.commit()

def chained_part_pieces(page, zones, touched=False, exclude=()):
    """Part-weight line pieces inside the redaction zones that belong to a chain of joined pieces running
    on outside every zone: a part outline stored as tiny pieces (31005870: the neck curve in 2 pt bits
    under the "2°" label), not letter strokes, which stay inside the word box."""
    D = [d for d in page.get_drawings() if d.get("width") and d.get("items") and d.get("fill") is None]
    pp = part_paths(page)
    if not pp: return []
    wmin = min(d["width"] for d in pp) - 0.01
    H = [d for d in D if d["width"] >= wmin and all(it[0] in ("l", "c") for it in d["items"])]
    near = [d for d in H if any(d["rect"].intersects(z + (-30, -30, 30, 30)) for z in zones)]
    ends = lambda d: (d["items"][0][1], d["items"][-1][-1])
    par = list(range(len(near)))
    def f(i):
        while par[i] != i: par[i] = par[par[i]]; i = par[i]
        return i
    pts = {}
    for i, d in enumerate(near):
        for q in ends(d):
            k = (round(q.x * 2) / 2, round(q.y * 2) / 2)
            for kk in [(k[0] + dx, k[1] + dy) for dx in (-0.5, 0, 0.5) for dy in (-0.5, 0, 0.5)]:
                if kk in pts: par[f(i)] = f(pts[kk])
            pts.setdefault(k, i)
    # only SHORT pieces (<=10 pt) are restored: outlines stored as tiny bits; a leader or callout line that
    # merely ends on the wall is longer and must still go
    short = lambda d: max(d["rect"].width, d["rect"].height) <= 10 and _key(d) not in exclude
    if touched:     # strip probes: pieces the probe touches, whose chain runs on beyond the probe
        hit = lambda d: any((d["rect"] + (-0.5, -0.5, 0.5, 0.5)).intersects(z) for z in zones)
        outside = {f(i) for i, d in enumerate(near) if not hit(d)}
        return [d for i, d in enumerate(near) if hit(d) and short(d) and f(i) in outside]
    outside = {f(i) for i, d in enumerate(near) if not any(z.contains(d["rect"]) for z in zones)}
    return [d for i, d in enumerate(near) if any(z.contains(d["rect"]) for z in zones) and short(d) and f(i) in outside]

def restore_gone(page, cand):
    if not cand: return
    now = {_key(d) for d in page.get_drawings() if d.get("width")}
    gone = [d for d in cand if _key(d) not in now]
    if gone: redraw(page, gone); report["part_restored"] = report.get("part_restored", 0) + len(gone)

_OM = []
def outline_mask():
    """The part's outline from the page's original vector lines: line ink with the open sheet on one side
    and an enclosed area (the part's inside) on the other. Cached."""
    if _OM: return _OM[0]
    hd = fitz.open(); hq = hd.new_page(width=p.mediabox.width, height=p.mediabox.height); hs = hq.new_shape()
    # one line weight for everything (296893): the part's outline is the line ink that has the open
    # sheet on one side and an enclosed area (the part's inside) on the other. Extension lines and
    # leaders have the open sheet on both sides; letters only enclose tiny holes. Drawn from the page
    # as it was before any removal (probes broke the finish apart). Joining pieces end to end failed
    # here: the finish corners, walls and body sides are separate pieces with gaps.
    if not DRAW0: DRAW0.extend(p.get_drawings())
    _z = cl + (-20, -20, 20, 20)
    # leader / dimension lines: a straight line with one end in a small filled arrowhead, running along
    # the arrow's axis. Left out: a leader ending on the part closes a small area against it, which then
    # looked like the part's inside and moved the "outline" onto the leader (296893 R18.31 leader)
    heads_ = []
    for d in DRAW0:
        r_ = d["rect"]
        if d.get("fill") is None or not d.get("items") or max(r_.width, r_.height) > 14 or r_.x1 < _z.x0 or r_.x0 > _z.x1 or r_.y1 < _z.y0 or r_.y0 > _z.y1: continue
        vs_ = [it[1] for it in d["items"]] + [d["items"][-1][-1]]
        cen_ = fitz.Point(sum(v.x for v in vs_) / len(vs_), sum(v.y for v in vs_) / len(vs_))
        tip_ = max(vs_, key=lambda v: abs(v - cen_)); ax_ = cen_ - tip_
        if abs(ax_) > 0.3: heads_.append((r_ + (-1, -1, 1, 1), ax_ / abs(ax_)))
    def _arrowed(a_, b_):
        v = b_ - a_; L = abs(v)
        if L < 6: return False
        for hr, ax in heads_:
            for e, o in ((a_, b_), (b_, a_)):
                if hr.contains(e) and not hr.contains(o) and abs(((o - e).x * ax.x + (o - e).y * ax.y) / L) > 0.9: return True
        return False
    for d in DRAW0:          # (straight walls have an empty rect, which Rect.intersects never matches)
        r_ = d["rect"]
        if d.get("fill") is not None or not d.get("width") or r_.x1 < _z.x0 or r_.x0 > _z.x1 or r_.y1 < _z.y0 or r_.y0 > _z.y1: continue
        if (d.get("dashes") or "[] 0").replace(" ", "")[:2] != "[]": continue          # centre lines
        for it in d["items"]:
            if it[0] == "l" and _arrowed(it[1], it[2]): continue
            if it[0] == "l": hs.draw_line(it[1], it[2])
            elif it[0] == "c": hs.draw_bezier(it[1], it[2], it[3], it[4])
            elif it[0] == "re": hs.draw_rect(it[1])
        hs.finish(width=max(d["width"], 0.5), color=(0, 0, 0), closePath=False)
    hs.commit(); hq.set_rotation(p.rotation)
    hp = hq.get_pixmap(dpi=DPI, clip=clip, colorspace=fitz.csGRAY)
    # filled shapes on their own layer: only for bridging gaps (the wall line stops under filled marks)
    fq = hd.new_page(width=p.mediabox.width, height=p.mediabox.height); fs = fq.new_shape()
    for d in DRAW0:
        r_ = d["rect"]
        if d.get("fill") is None or r_.x1 < _z.x0 or r_.x0 > _z.x1 or r_.y1 < _z.y0 or r_.y0 > _z.y1: continue
        for it in d["items"]:
            if it[0] == "l": fs.draw_line(it[1], it[2])
            elif it[0] == "c": fs.draw_bezier(it[1], it[2], it[3], it[4])
            elif it[0] == "re": fs.draw_rect(it[1])
            elif it[0] == "qu": fs.draw_quad(it[1])
        fs.finish(fill=(0, 0, 0), color=None, even_odd=bool(d.get("even_odd")), closePath=True)
    fs.commit(); fq.set_rotation(p.rotation)
    fp_ = fq.get_pixmap(dpi=DPI, clip=clip, colorspace=fitz.csGRAY)
    import cv2 as _cv
    fill_ink = np.frombuffer(fp_.samples, np.uint8).reshape(fp_.height, fp_.width) < 160
    ink = (np.frombuffer(hp.samples, np.uint8).reshape(hp.height, hp.width) < 160).astype(np.uint8)
    ink = _cv.dilate(ink, np.ones((3, 3), np.uint8))                 # seal hairline gaps between pieces
    H_, W_ = ink.shape
    n_, lab_, st_, _ = _cv.connectedComponentsWithStats((ink == 0).astype(np.uint8), connectivity=4)
    border = set(np.unique(np.concatenate([lab_[0], lab_[-1], lab_[:, 0], lab_[:, -1]]))) - {0}
    outside = np.isin(lab_, list(border))
    s2 = (DPI / 72.0) ** 2
    big_ = [k for k in range(1, n_) if k not in border and st_[k, 4] >= 60 * s2]   # >= ~8x8 pt enclosed
    inside = np.isin(lab_, big_) if big_ else np.zeros_like(outside)
    # reach across the widest line: an edge pixel sees the open sheet on one side and the inside on the other
    _mw = max([d.get("width") or 0 for d in DRAW0 if d.get("fill") is None] + [0.5])
    _rc = int(min(_mw, 3) * S / 2) + 4; k5 = np.ones((2 * _rc + 1, 2 * _rc + 1), np.uint8)
    edge = (ink > 0) & (_cv.dilate(outside.astype(np.uint8), k5) > 0) & (_cv.dilate(inside.astype(np.uint8), k5) > 0)
    # where marks sit against the wall (BOT1032 embossed letters on the shoulder taper) the wall has no open
    # inside next to it: bridge such gaps along the outline, on the line ink under the bridge (the letters can stick out past the wall)
    # (a round brush never bridges a gap in a thin straight line: line brushes at 12 angles, 15 pt long,
    # run at a third of the size)
    _sc = 3; e_s = _cv.resize(_cv.dilate(edge.astype(np.uint8), np.ones((3, 3), np.uint8)), (W_ // _sc, H_ // _sc), interpolation=_cv.INTER_AREA) > 0
    L_ = int(15 * S / _sc) | 1; acc = np.zeros(e_s.shape, bool)
    for ang in range(0, 180, 15):
        kk = np.zeros((L_, L_), np.uint8); c_ = L_ // 2; t_ = np.radians(ang)
        _cv.line(kk, (int(c_ - c_ * np.cos(t_)), int(c_ - c_ * np.sin(t_))), (int(c_ + c_ * np.cos(t_)), int(c_ + c_ * np.sin(t_))), 1, 1)
        acc |= _cv.morphologyEx(e_s.astype(np.uint8), _cv.MORPH_CLOSE, kk) > 0
    bridged = _cv.resize((acc & ~e_s).astype(np.uint8), (W_, H_), interpolation=_cv.INTER_NEAREST) > 0   # the gaps only
    edge = edge | (bridged & ((ink > 0) | fill_ink))
    _OM.append(_cv.dilate(edge.astype(np.uint8), np.ones((3, 3), np.uint8)) > 0)
    return _OM[0]

_HM = []; _HM_SINGLE = []; TRIMBOX = []
def heavy_mask():
    """Pixels of the part's lines at the sheet's heavy weight (minus removed rings / arrows), so blank
    boxes and word paint-overs never cut them. Cached; empty when no heavy weight is known."""
    if _HM: return _HM[0]
    hd = fitz.open(); hq = hd.new_page(width=p.mediabox.width, height=p.mediabox.height); hs = hq.new_shape()
    if HEAVY_W:
        for d in p.get_drawings():
            if d.get("fill") is not None or abs((d.get("width") or 0) - HEAVY_W) > 0.02 or not d["rect"].intersects(cl + (-2, -2, 2, 2)): continue
            for it in d["items"]:
                if it[0] == "l" and _hk(it[1], it[2]) in GONE: continue
                if it[0] == "c" and _hk(it[1], it[4]) in GONE: continue
                if it[0] == "l": hs.draw_line(it[1], it[2])
                elif it[0] == "c": hs.draw_bezier(it[1], it[2], it[3], it[4])
            hs.finish(width=HEAVY_W + 1.0, color=(0, 0, 0), closePath=False)
    else:
        # one line weight for everything (296893): the outline found from the vector lines (outline_mask)
        _HM_SINGLE[:] = [True]; _HM.append(outline_mask()); return _HM[0]
    hs.commit(); hq.set_rotation(p.rotation)
    hp = hq.get_pixmap(dpi=DPI, clip=clip, colorspace=fitz.csGRAY)
    _HM.append(np.frombuffer(hp.samples, np.uint8).reshape(hp.height, hp.width) < 128)
    return _HM[0]

def on_outline(d, need=0.7):
    """Most of this stroke path lies on the part-outline mask (heavy_mask, one-weight sheets)."""
    hv = heavy_mask()
    if not hv.any(): return False
    rm_ = p.rotation_matrix; pts = []
    for it in d["items"]:
        if it[0] == "l": pts += [it[1] + (it[2] - it[1]) * (t / 8) for t in range(9)]
        elif it[0] == "c":
            for t in range(9):
                t_ = t / 8; u = 1 - t_
                pts.append(it[1] * (u ** 3) + it[2] * (3 * u * u * t_) + it[3] * (3 * u * t_ * t_) + it[4] * (t_ ** 3))
    if not pts: return False
    hit = 0
    for q in pts:
        q = q * rm_; x, y = int((q.x - clip.x0) * S), int((q.y - clip.y0) * S)
        if 0 <= y < hv.shape[0] and 0 <= x < hv.shape[1] and hv[max(0, y - 2):y + 3, max(0, x - 2):x + 3].any(): hit += 1
    return hit >= need * len(pts)

def aimed_at(d, r, tol=0.5):
    """A straight path running through the probe's centre is the leader the probe was put on, even when
    it closes a small area against the part (296893: the R18.31 leader, shoulder and a dimension line)."""
    if any(it[0] != "l" for it in d["items"]): return False
    c = (r.tl + r.br) / 2
    for it in d["items"]:
        a_, b_ = it[1], it[2]; v = b_ - a_; L = v.x * v.x + v.y * v.y
        t = 0 if L == 0 else max(0, min(1, ((c.x - a_.x) * v.x + (c.y - a_.y) * v.y) / L))
        if abs(c - (a_ + v * t)) <= tol: return True
    return False

def touch_one_by_one(page, rects, text):
    """Apply REMOVE_IF_TOUCHED redactions ONE AT A TIME. Applied together, MuPDF removed shapes
    that none of the probes touched (8oz Boston Round: 3 probes beside the bottle deleted its
    whole body outline).
    A probe touching the part outline (a radius leader ending on the bottle wall, e.g. Vetri
    Speciali R450/R85/R106) deletes that whole wall too, so part-outline paths the probe touched
    and that disappeared are drawn back from their saved geometry."""
    for r in rects:
        before = [d for d in part_paths(page) if (d["rect"] + (-1, -1, 1, 1)).intersects(r)]
        _bk = {_key(d) for d in before}
        before += [d for d in chained_part_pieces(page, [r], touched=True) if _key(d) not in _bk]   # short corner arcs too
        if HEAVY_W is None:      # one line weight: pieces lying on the part's outline (296893: the R1 leader
            _bk = {_key(d) for d in before}          # probe took the finish's top-left corner arc)
            before += [d for d in page.get_drawings() if d.get("fill") is None and d.get("width") and _key(d) not in _bk
                       and (d["rect"] + (-1, -1, 1, 1)).intersects(r) and on_outline(d) and not aimed_at(d, r)]
        page.add_redact_annot(r, fill=None)
        page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE, graphics=fitz.PDF_REDACT_LINE_ART_REMOVE_IF_TOUCHED,
                              text=fitz.PDF_REDACT_TEXT_REMOVE if text else fitz.PDF_REDACT_TEXT_NONE)
        if before:
            now = {_key(d) for d in page.get_drawings() if d.get("width")}
            gone = [d for d in before if _key(d) not in now]
            if gone: redraw(page, gone); report.setdefault("part_restored", 0); report["part_restored"] += len(gone)

def raster_detail_circle(gray, debug=None):
    """A detail circle on a scan: a thin ring drawn (almost) all the way round, with empty paper just
    inside and outside it. Returns (mask of ring pixels to whiten, info) or (None, None)."""
    H, W = gray.shape; m = min(H, W)
    ink = gray < 170
    blur = cv2.GaussianBlur(gray, (5, 5), 1.5)
    cs = cv2.HoughCircles(blur, cv2.HOUGH_GRADIENT, dp=1.5, minDist=m * 0.05, param1=120, param2=40,
                          minRadius=int(m * 0.05), maxRadius=int(m * 0.35))
    if cs is None: return None, None
    th = np.radians(np.arange(0, 360, 1.0))
    best = None
    for cx, cy, r in cs[0][:40]:
        # refine: per angle, look for ink within +-4 px of r
        hits, rr = [], []
        for t in th:
            ds = np.arange(-4, 5)
            xs = np.clip((cx + (r + ds) * np.cos(t)).astype(int), 0, W - 1); ys = np.clip((cy + (r + ds) * np.sin(t)).astype(int), 0, H - 1)
            v = ink[ys, xs]; inside = (0 <= cx + r * np.cos(t) < W) and (0 <= cy + r * np.sin(t) < H)
            hits.append(v.any() and inside); rr.append(ds[v].mean() if v.any() else 0)
        hits = np.array(hits); cov = hits.mean()
        # paper just inside / outside the ring (ring is thin, not a part edge or filled disk)
        def band(off):
            xs = np.clip((cx + (r + off) * np.cos(th)).astype(int), 0, W - 1); ys = np.clip((cy + (r + off) * np.sin(th)).astype(int), 0, H - 1)
            return ink[ys, xs].mean()
        clear = max(band(-9), band(9))
        if cov >= 0.72 and clear < 0.3:
            if best is None or cov > best[3]: best = (cx, cy, r, cov, clear)
    if best is None: return None, None
    cx, cy, r, cov, clear = best
    # a ring holding most of the drawing is the part itself (can end top view: concentric rings round the
    # tab), not a detail callout on it
    # a second full ring round the same centre (can end top view: concentric rings round the tab) means
    # the circle is the part itself, not a detail callout on it
    for rr_ in np.arange(r + 6, r + 0.25 * m, 2):
        xs_ = np.round(cx + rr_ * np.cos(th)).astype(int); ys_ = np.round(cy + rr_ * np.sin(th)).astype(int)
        ok_ = (xs_ >= 1) & (xs_ < W - 1) & (ys_ >= 1) & (ys_ < H - 1)
        if ok_.mean() < 0.9: break
        hit = ink[ys_[ok_], xs_[ok_]] | ink[ys_[ok_] - 1, xs_[ok_]] | ink[ys_[ok_] + 1, xs_[ok_]] | ink[ys_[ok_], xs_[ok_] - 1] | ink[ys_[ok_], xs_[ok_] + 1]
        if hit.mean() >= 0.9: return None, {"skipped": "concentric ring", "r": float(r), "r_outer": float(rr_)}
    yy, xx = np.mgrid[0:H, 0:W]
    d = np.hypot(xx - cx, yy - cy) - r
    light = gray < 248                                  # scan anti-aliasing: the ring's grey edge too
    ring = (np.abs(d) <= 5) & light
    # keep crossings: a line crossing the ring has ink on BOTH sides of it along the same direction out
    # from the centre (dotted shading beside the ring only on one side does not count)
    ta = np.radians(np.arange(0, 360, 0.25)); prot = np.zeros(len(ta), bool)
    for i, t in enumerate(ta):
        def side(o0, o1):
            os_ = np.arange(o0, o1 + 1)
            xs = np.clip((cx + (r + os_) * np.cos(t)).astype(int), 0, W - 1); ys = np.clip((cy + (r + os_) * np.sin(t)).astype(int), 0, H - 1)
            return ink[ys, xs].any()
        prot[i] = side(-11, -7) and side(7, 11)
    ang = (np.degrees(np.arctan2(yy - cy, xx - cx)) % 360 / 0.25).astype(int) % len(ta)
    pw = np.convolve(np.r_[prot[-6:], prot, prot[:6]].astype(int), np.ones(13), "same")[6:-6] > 0   # +-1.5 deg
    if (np.diff(np.r_[prot, prot[:1]].astype(int)) == 1).sum() < 2: return None, None   # a detail ring is crossed by the part
    kill = ring & ~pw[ang]
    # the callout's arrow / leader: small separate marks touching the ring from outside
    rest = (ink & ~kill).astype(np.uint8)
    n, lab, st, _ = cv2.connectedComponentsWithStats(rest, connectivity=8)
    touch = (d > 3) & (d < 10)
    for j in range(1, n):
        x, y, w, h, a_ = st[j]
        if max(w, h) > 0.22 * m: continue                # long lines and the part stay
        comp = lab == j
        if (comp & touch).any() and (d[comp] > -2).all():  # wholly outside the ring, touching it
            kill |= cv2.dilate(comp.astype(np.uint8), np.ones((5, 5), np.uint8)) > 0
    kill &= light
    return kill, dict(cx=float(cx), cy=float(cy), r=float(r), cov=float(cov), clear=float(clear))

def white_and_finish(img):  # img: PIL RGB of clip
    if a.white:
        from protect import part_edge
        arr = np.asarray(img).copy(); keep = part_edge(np.asarray(img.convert("L")))
        m = np.zeros(arr.shape[:2], bool)
        ky, kx = np.where(keep)
        for b in a.white.split(";"):
            x0, y0, x1, y1 = map(float, b.split(","))
            Y0, Y1 = max(0, int((y0-clip.y0)*S)), max(0, int((y1-clip.y0)*S)); X0, X1 = max(0, int((x0-clip.x0)*S)), max(0, int((x1-clip.x0)*S))
            m[Y0:Y1, X0:X1] = True
            # the "part" found is wholly inside this blank box: it is artwork drawn on a faint part
            # (Holiday cube jar: a black turkey on a pale jar), not the part's outline - protect nothing
            if len(kx) and kx.min() >= X0 and kx.max() < X1 and ky.min() >= Y0 and ky.max() < Y1:
                keep = np.zeros_like(keep); report["white_box_artwork"] = True
        # nor the part's own inner lines (threads, neck ring): lines at the sheet's heavy outline weight
        # (6oz OCS cylinder: a box meant for the detail ring blanked the threads inside the silhouette)
        if True:
            hv = heavy_mask()
            h_, w_ = min(hv.shape[0], keep.shape[0]), min(hv.shape[1], keep.shape[1])
            keep = keep.copy(); keep[:h_, :w_] |= hv[:h_, :w_]
        arr[m & ~keep] = 255                      # never white out the part's own outline
        img = Image.fromarray(arr)
    if a.clean and a.clean != "0":
        arr = np.asarray(img).astype(int); mx, mn = arr.max(2), arr.min(2)
        if a.clean == "auto":
            # chat runs chose 170/200/225/230 per scan by eye: grey paper needs a low value, faint
            # pencil-grey lines a high one. Paper level = most common grey; whiten just below it.
            hist = np.bincount(mn.ravel().clip(0, 255), minlength=256)
            paper = int(np.argmax(hist[100:])) + 100
            thr = max(150, min(235, paper - 18))
        else: thr = int(a.clean)
        arr[(mn > thr) & ((mx - mn) < 60)] = 255
        img = Image.fromarray(arr.astype("uint8"))
    # light-grey watermark behind a scanned drawing (e.g. a big faded logo): the scan's pixels show a
    # second large tone just below the paper white. Whiten that tone (and anything lighter) when the
    # crop is mostly a raster image; vector drawings are left alone (their grey lines can be real).
    cover = 0.0
    try:
        cover = sum(((fitz.Rect(i["bbox"]) & cl).get_area() for i in p.get_image_info()), 0.0)   # unrotated
        if cover >= 0.5 * cl.get_area():
            arr = np.asarray(img).astype(int); mx, mn = arr.max(2), arr.min(2)
            hist = np.bincount(mn.ravel().clip(0, 255), minlength=256)
            paper = int(np.argmax(hist[150:])) + 150
            band = hist[185:max(186, paper - 5)]
            if band.size and band.max() >= 0.04 * mn.size:          # a big flat tone = watermark
                tone = int(np.argmax(band)) + 185
                thr = max(170, tone - 14)
                arr[(mn > thr) & ((mx - mn) < 60)] = 255
                img = Image.fromarray(arr.astype("uint8"))
                report["watermark_removed"] = {"tone": tone, "paper": paper, "threshold": thr}
    except Exception as e:
        report["watermark_error"] = str(e)
    # blue graph-paper grid on a scanned sheet: long, thin, light-blue straight lines. Found in the
    # image (bluish light pixels opened with long thin kernels; big bluish areas such as a lavender
    # bottle render are excluded because they survive a thick kernel too) and whitened.
    try:
        if cover >= 0.5 * cl.get_area():
            import cv2
            arr = np.asarray(img).astype(np.int16); r_, g_, b_ = arr[..., 0], arr[..., 1], arr[..., 2]
            m = (((b_ - np.maximum(r_, g_)) >= 12) & (arr.min(2) >= 150)).astype(np.uint8)
            Hh, Ww = m.shape; L = max(60, int(0.12 * min(Hh, Ww)))
            op = lambda k: cv2.morphologyEx(m, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, k))
            hl = cv2.morphologyEx(m, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (15, 1)))
            vl = cv2.morphologyEx(m, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (1, 15)))
            hl = cv2.morphologyEx(hl, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (L, 1)))
            vl = cv2.morphologyEx(vl, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (1, L)))
            th, tv = op((L, 9)), op((9, L))
            paper = (arr.min(2) >= 215).astype(np.float32)   # near-white paper (thin grid lines barely count)
            frac = cv2.blur(paper, (41, 41))            # how much open paper is round each pixel
            lines = ((hl & (1 - th)) | (vl & (1 - tv))).astype(np.uint8) & (frac > 0.45)
            # the same grid line continues past text it runs behind: take every bluish pixel in the
            # rows / columns where a long line was found (short stubs at the edges, gaps near text)
            rows = np.where((hl & (1 - th)).sum(1) >= L)[0]; cols = np.where((vl & (1 - tv)).sum(0) >= L)[0]
            band = np.zeros_like(m)
            for y in rows: band[max(0, y - 2):y + 3, :] = 1
            for x in cols: band[:, max(0, x - 2):x + 3] = 1
            # ...but only on open paper, never inside a shaded part (its highlights can be bluish too)
            lines |= (band & m & (1 - th) & (1 - tv) & (frac > 0.75)).astype(np.uint8)
            if lines.sum() > 0.002 * m.size:
                lines = cv2.dilate(lines, np.ones((3, 3), np.uint8))
                light = arr.min(2) >= 120                       # never touch dark ink (text, arrows)
                out = np.asarray(img).copy(); out[(lines > 0) & light] = 255
                img = Image.fromarray(out)
                report["raster_grid_px"] = int(((lines > 0) & light).sum())
                if os.environ.get("GRID_DEBUG"): Image.fromarray(((lines > 0) * 255).astype(np.uint8)).save(os.environ["GRID_DEBUG"])
    except Exception as e:
        report["raster_grid_error"] = str(e)
    # red rubber stamp on a scan ("CONFIDENTIAL", "APPROVED"): clear red pixels, then the pale pink
    # fringe round them; dark lines (black part outline, blue dimensions) under the stamp stay
    try:
        if cover >= 0.5 * cl.get_area():
            import cv2
            arr = np.asarray(img).copy(); ai = arr.astype(np.int16); r_, g_, b_ = ai[..., 0], ai[..., 1], ai[..., 2]
            red = ((r_ > 140) & (r_ - g_ > 60) & (r_ - b_ > 60)).astype(np.uint8)
            if red.sum() > 0.0005 * red.size:
                zone = cv2.dilate(red, np.ones((13, 13), np.uint8)) > 0
                pinkish = (r_ - g_ > 12) & (r_ - b_ > 12) & (r_ >= 150)     # stamp ink is bright red; red over a black line is dark and stays
                kill = zone & (pinkish | (ai.min(2) >= 150))
                arr[kill] = 255
                img = Image.fromarray(arr)
                report["red_stamp_px"] = int(kill.sum())
    except Exception as e:
        report["red_stamp_error"] = str(e)
    if a.clean and a.clean != "0":     # scans: a detail circle drawn round the neck (22oz sprayer 169-00-001-5)
        try:
            import cv2 as _cv
            arr = np.asarray(img).copy(); k_, info_ = raster_detail_circle(_cv.cvtColor(arr, _cv.COLOR_RGB2GRAY))
            if k_ is not None:
                arr[k_] = 255; img = Image.fromarray(arr); report["raster_detail_circle"] = {**info_, "px": int(k_.sum())}
        except Exception as e:
            report["raster_detail_circle_error"] = str(e)
    if a.dropred and RED_DIM_HEADS >= 6:   # red here is the dimensions (Dingxin sheets): keep them
        report["dropred_skipped_red_dimensions"] = RED_DIM_HEADS
    elif a.dropred:   # red centre/section lines and markers (VPET sheets)
        arr = np.asarray(img).astype(int); r_, g_, b_ = arr[..., 0], arr[..., 1], arr[..., 2]
        arr[((r_ > 140) & (r_ - g_ > 60) & (r_ - b_ > 60)) | ((r_ > 180) & (r_ - g_ > 18) & (r_ - b_ > 18))] = 255
        img = Image.fromarray(arr.astype("uint8"))
    if not a.noborder: img = drop_border_bits(img)
    g = np.asarray(img.convert("L")); ys, xs = np.where(g < 200)   # trim empty margins left by removed labels
    if len(ys):
        mg = 40; _tb = (max(0, xs.min()-mg), max(0, ys.min()-mg), min(g.shape[1], xs.max()+mg), min(g.shape[0], ys.max()+mg))
        img = img.crop(_tb); TRIMBOX[:] = [_tb]
    if a.rot: img = img.rotate(-a.rot, expand=True, fillcolor="white")
    if a.wfrac:   # white boxes in fractions of the finished image: fx0,fy0,fx1,fy1;...
        d = ImageDraw.Draw(img)
        for b in a.wfrac.split(";"):
            f0, f1, f2, f3 = map(float, b.split(","))
            d.rectangle([f0*img.width, f1*img.height, f2*img.width, f3*img.height], fill="white")
    return img

# ---------- Front View ----------
doc = fitz.open(a.pdf); p = doc[a.page - 1]
# a crop widened past the page edge (review "cut off" adds 25 pt a side): the render is clipped to the page,
# so every other step must use the clipped box too, or erasing lands beside its target (8MR24410: x0 -10 pt
# put the detail-ring erase 43 px to the side of the ring)
if not p.rect.contains(clip):
    report["crop_clamped_to_page"] = [round(v, 1) for v in clip]; clip = clip & p.rect
dm = p.derotation_matrix; cl = clip * dm
# red filled arrowheads in the crop: when a sheet draws its dimensions in red, --dropred would erase them all
# (G2623 Pacho Supreme: every review said "no dimensions"); markers have at most a few arrows
_red = lambda c: c is not None and len(c) == 3 and c[0] > 0.55 and c[0] - c[1] > 0.25 and c[0] - c[2] > 0.25
RED_DIM_HEADS = sum(1 for d in p.get_drawings() if _red(d.get("fill")) and d["rect"].intersects(cl)
                    and d["rect"].width < 15 and d["rect"].height < 15 and len(d.get("items") or []) <= 4)
# the part's heavy line weight: the widest stroke width carrying >=15% of the line pieces in the crop, when
# the sheet uses more than one weight (one weight for everything means lines tell nothing)
_wc = {}
for _d in p.get_drawings():
    if _d.get("width") and _d.get("fill") is None and _d["rect"].intersects(cl):
        _wc[round(_d["width"], 2)] = _wc.get(round(_d["width"], 2), 0) + len(_d["items"])
_tot = sum(_wc.values()) or 1
_big = [w_ for w_, n_ in _wc.items() if n_ >= 0.15 * _tot]
HEAVY_W = max(_big) if len(_big) >= 2 or (len(_big) == 1 and sum(n_ for w_, n_ in _wc.items() if w_ < max(_big)) >= 0.05 * _tot) else None
report["heavy_width"] = HEAVY_W
_hk = lambda p0, p1: (round(p0.x, 2), round(p0.y, 2), round(p1.x, 2), round(p1.y, 2))
GONE = set()          # line pieces removed as detail rings / arrows / sheet lines (filled in later)
# Acrobat "Add Watermark" text/logos are a form object tagged /PieceInfo .. /Private /Watermark (Dingxin
# Glass sheets: big grey "DINGXIN GLASS" lettering across the bottle). Blank them in this working copy.
for _x in p.get_xobjects():
    try:
        if "/Private/Watermark" in doc.xref_object(_x[0], compressed=True).replace(" ", ""):
            doc.update_stream(_x[0], b" "); report["acrobat_watermark"] = report.get("acrobat_watermark", 0) + 1
    except Exception as e:
        report["acrobat_watermark_error"] = str(e)
# single capital letters as on the original page: a detail letter cut by the crop edge is removed by the
# cut-text step before the detail-circle step looks for it (16oz Additive Oblong: "A" 2.6 pt above the crop)
LETTERS0 = [fitz.Rect(w[:4]) for w in p.get_text("words") if re.fullmatch(r"[A-Z]", w[4])]
DRAW0 = p.get_drawings()        # the page's drawings before any removal: part-line chains (heavy_mask) are joined on these
# never cut the part: when the crop box slices through the part's own outline near an edge (e.g. the
# bottom stopped just above the base to avoid a section-line arrow), grow that side to take in the
# whole outline. Only small growth (GROW_MAX of the box size) so a neighbouring view is never pulled in.
GROW_MAX = 0.12
try:
    g = fitz.Rect(cl)
    for d in part_paths(p):
        r = d["rect"]
        if not r.intersects(cl) or r.width * r.height < 0.05 * cl.width * cl.height: continue
        inside = fitz.Rect(r) & cl                       # mostly inside the box = this view's outline
        if inside.width * inside.height < 0.6 * r.width * r.height: continue   # (not the sheet frame or a neighbour)
        g |= r + (-2, -2, 2, 2)
    lim_x, lim_y = GROW_MAX * cl.width, GROW_MAX * cl.height
    new = fitz.Rect(cl.x0 - min(max(cl.x0 - g.x0, 0), lim_x) if cl.x0 - g.x0 <= lim_x else cl.x0,
                    cl.y0 - min(max(cl.y0 - g.y0, 0), lim_y) if cl.y0 - g.y0 <= lim_y else cl.y0,
                    cl.x1 + min(max(g.x1 - cl.x1, 0), lim_x) if g.x1 - cl.x1 <= lim_x else cl.x1,
                    cl.y1 + min(max(g.y1 - cl.y1, 0), lim_y) if g.y1 - cl.y1 <= lim_y else cl.y1)
    if new != cl:
        report["crop_grown"] = [round(v, 1) for v in (cl.x0 - new.x0, cl.y0 - new.y0, new.x1 - cl.x1, new.y1 - cl.y1)]
        cl = new; clip = cl * p.rotation_matrix; clip.normalize()
except Exception as e:
    report["crop_grow_error"] = str(e)
RM = p.rotation_matrix
nvec = sum(len(d["items"]) for d in p.get_drawings() if (d["rect"] + (-1,-1,1,1)).intersects(cl))
if nvec < 30: a.keepall = True   # scanned/raster sheet: text layer is OCR over the image, leave it alone
report["vector_paths"] = nvec
words = [w for w in p.get_text("words") if (fitz.Rect(w[:4]) * RM).intersects(clip)]   # words are unrotated; compare in displayed coords
UNITS = {"MM","IN","IN.","INCH","MM)","(MM","CM"}
def tok_ok(t):
    t2 = t.strip("\"'“”‘’()[]{}:,;=")
    return bool(re.search(r"\d", t2)) and not re.search(r"[A-Za-z]{3,}", t2) or t2.upper() in KEEP or t2.upper() in UNITS or len(t2) <= 1 or t2 in ("±","+/-","-","–","°")
lines = collections.defaultdict(list)
for w in words: lines[(w[5], w[6])].append(w)
BLACK = re.compile(r"\b(VIEW|VIEWS|SECTION|COUPE|SCALE|ECHELLE|DETAIL|DETALLE|SEE|VOIR|NOTE|NOTES|UNCONTROLLED|COPY|FINISH|FINISHES|CAVITY|CHAINSTIPPLE|STIPPLE|PUNTMARK|LOGO|GATE|TITLE|DRAWN|APPROVED|MATERIAL|REV\.?|SHEET|DWG|PROPRIETARY|CONFIDENTIAL|TOLERANCE[S]?|UNLESS|PRODUCTION|YEAR|PARTING|ORIENTATION)\b", re.I)
ALLOW = {"PLACES","PLACE","OVERALL","PERIMETER","LABEL","PANEL","HEIGHT","WIDTH","LENGTH","DEPTH","FILL","POINT","PUSH","CIRCUMFERENCE","DECO","AREA","APPROX","CAPACITY","SERRATION","SPOUT","BOTTOM","FLAT","CAP","FROM","TOP","MINIMUM","MAXIMUM","INSPECTION","BODY","AT","THREAD","CURL","PANEL","FEATURE","CLOSED","MAX","MIN","REF","TYP","DIA","THRU","LEVEL","INSIDE","OUTSIDE","WALL","TIP","SEAL","ORIFICE","NOMINAL","SQ","HT","ML","CC","OZ","GMS","GRAMS","TO","OF","AND","THE","WITH","PITCH","PL","LITER","LITRE","OAH","SEATED","INNER","OUTER","HSEATED","HINNER","DÉCENTRAGE","DECENTRAGE","DCENTRAGE","INTRIEUR","LVRE","MESURE","INTÉRIEUR","INTERIEUR","LÈVRE","LEVRE",
         "OAL","OAW","OAH","TRIM","LONG","WIDE","HIGH","DEEP","LG",
         "SCREENING","PACK"}   # 90 [3,543] SCREENING, 181,96 [7,164] O/A PACK (5096/24/F)   # 4" OAL, 3/4" TRIM (858 brush)
MEAS = re.compile(r"^[\[\(\{\"']*[Øø⌀∅R]?\.?\d")
# a detail / section callout label on its own line: never a dimension (8MR24410 "SEE DETAIL A")
DETAIL_RE = re.compile(r"^((SEE\s+)?(DETAIL|DET\.|SECTION|SECT?\.)\s+[A-Z](\s*-\s*[A-Z])?"
                       r"|(FRONT|SIDE|TOP|BOTTOM|REAR|BACK|END|SECTION(AL)?|ISOMETRIC|ISO)\s+VIEW(\s+[A-Z](\s*-\s*[A-Z])?)?"
                       r"|(FRONT\s+|SIDE\s+)?ELEVATION)(\s*\(?\s*SCALE\b.*)?$", re.I)   # + view titles (322994 "FRONT VIEW")
def info(ws):
    txt = " ".join(w[4] for w in ws)
    r = fitz.Rect(ws[0][:4]) * RM
    for w in ws[1:]: r |= fitz.Rect(w[:4]) * RM
    numeric = any(MEAS.match(w[4]) or re.match(r"^[Øø⌀∅]", w[4]) for w in ws)
    note = bool(re.match(r"^\d+[\.\)]\s+[A-Za-z]{3,}", txt))            # "1. DIMENSIONS ARE ..."
    punct = all(not re.search(r"[A-Za-z0-9]", w[4]) for w in ws)
    return txt, r, numeric, note, punct
L = [info(ws) + (ws,) for ws in lines.values()]
def callout_ok(ws):
    alpha = [re.sub(r"[^A-Za-z]", "", w[4]).upper() for w in ws]
    return all(len(x) < 3 or x in ALLOW or x in KEEP for x in alpha)
numrects = [r for txt, r, num, note, pun, ws in L if num and not note and not BLACK.search(txt) and callout_ok(ws)]
rm, rmu, keep, report["removed_words"] = [], [], [], []
for txt, r, num, note, pun, ws in L:
    allkeep = all(w[4].strip("\"'“”()[]{}:,;=").upper() in KEEP | UNITS for w in ws)
    if DETAIL_RE.match(txt.strip()): good = False                  # "SEE DETAIL A" even with --keepall
    elif a.keepall or pun or allkeep: good = True
    elif BLACK.search(txt) or note: good = False
    elif num:   # numbers stay unless the line is a callout (has words that are not dimension words, e.g. "38MM DBJ REF. PORTOLA")
        good = callout_ok(ws)
    else:   # descriptor: keep only if it sits right next to a measurement (e.g. "CURL O.D." above "2.883 MIN")
        lh = max(r.height, 4)
        good = len(txt) <= 40 and any((r + (-lh*0.5, -lh*1.6, lh*0.5, lh*1.6)).intersects(n) and min(r.x1, n.x1) - max(r.x0, n.x0) > -lh for n in numrects)
    if good: keep += [fitz.Rect(w[:4]) * RM for w in ws]
    else:
        big = [w for w in ws if min(fitz.Rect(w[:4]).width, fitz.Rect(w[:4]).height) >= 45]   # watermark-size words: leave (clean pass fades them)
        ws = [w for w in ws if w not in big]
        if not ws: continue
        rm += [fitz.Rect(w[:4]) * RM for w in ws]; rmu += [fitz.Rect(w[:4]) for w in ws]; report["removed_words"].append(txt)
leaders = []; probes = []; tips = []
if rm:
    for d in p.get_drawings():
        r = d["rect"]
        if d["type"] != "s" or not (r + (-1,-1,1,1)).intersects(cl) or len(d["items"]) > 3: continue
        if any(it[0] != "l" for it in d["items"]): continue
        # leaders are solid and short: a dashed background grid line or a line running most of the crop
        # that merely starts beside removed text is not one (322994: the probe on a grid line beside
        # "FRONT VIEW" also took the grey B dimension line lying on it)
        if (d.get("dashes") or "[] 0").replace(" ", "")[:2] != "[]" or max(r.width, r.height) > 0.7 * max(cl.width, cl.height): continue
        pts = [it[1] for it in d["items"]] + [it[2] for it in d["items"]]
        pts_disp = [pt * p.rotation_matrix for pt in pts]
        near_rm = any(any((x + (-4,-4,4,4)).contains(pt) for x in rm) for pt in pts_disp)
        near_keep = any(any((x + (-4,-4,4,4)).contains(pt) for x in keep) for pt in pts_disp)
        inside = all(any((x + (-2,-2,2,2)).contains(pt) for x in rm) for pt in pts_disp)   # letter strokes of stroked text
        if near_rm and not near_keep and not inside and max(r.width, r.height) > 8:
            it = d["items"][0]; a0, a1 = it[1], it[2]
            a0d = a0 * p.rotation_matrix
            if not any((x + (-4,-4,4,4)).contains(a0d) for x in rm): a0, a1 = a1, a0
            pr = a0 + (a1 - a0) * 0.25
            probes.append(fitz.Rect(pr.x - 0.6, pr.y - 0.6, pr.x + 0.6, pr.y + 0.6))
            tips.append(a1)
    # bubbles: small closed outlines drawn around removed text
    for d in p.get_drawings():
        r = d["rect"]; rd = r * p.rotation_matrix
        if d["type"] in ("s", "fs") and any(rd.contains(x) and rd.get_area() < 6 * max(x.get_area(), 1) for x in rm):
            leaders.append(r)
    # 1) text only for every removed word (large watermark words must not take line art with them)
    for r in rmu: p.add_redact_annot(r, fill=None)
    p.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE, graphics=fitz.PDF_REDACT_LINE_ART_NONE, text=fitz.PDF_REDACT_TEXT_REMOVE)
    # 2) line art fully inside small word boxes (stroked fonts), leaders and bubbles
    for r in rmu: p.add_redact_annot(r, fill=None)
    for r in leaders: p.add_redact_annot(r + (-0.5,-0.5,0.5,0.5), fill=None)
    _zones = list(rmu) + [r + (-0.5, -0.5, 0.5, 0.5) for r in leaders]
    _lk = {(round(r.x0, 2), round(r.y0, 2), round(r.x1, 2), round(r.y1, 2)) for r in leaders}
    _cand = [d for d in chained_part_pieces(p, _zones) if (round(d["rect"].x0, 2), round(d["rect"].y0, 2), round(d["rect"].x1, 2), round(d["rect"].y1, 2)) not in _lk]
    p.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE, graphics=fitz.PDF_REDACT_LINE_ART_REMOVE_IF_COVERED, text=fitz.PDF_REDACT_TEXT_REMOVE)
    restore_gone(p, _cand)
    for d in p.get_drawings():   # arrowheads at the far end of removed leaders
        if d["type"] in ("f", "fs") and d["rect"].width < 10 and d["rect"].height < 10 and any((d["rect"] + (-1.5,-1.5,1.5,1.5)).contains(t) for t in tips):
            leaders.append(d["rect"])
    probes = safe_probes(p, probes)
    if probes:   # 3) leader lines: remove whatever the tiny probe touches (only the leader itself)
        touch_one_by_one(p, probes, text=False)
    heads2 = [d["rect"] for d in p.get_drawings() if d["type"] in ("f", "fs") and d["rect"].width < 10 and d["rect"].height < 10 and any((d["rect"] + (-1.5,-1.5,1.5,1.5)).contains(t) for t in tips)]
    if heads2:
        for r in heads2: p.add_redact_annot(r + (-0.3,-0.3,0.3,0.3), fill=None)
        p.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE, graphics=fitz.PDF_REDACT_LINE_ART_REMOVE_IF_COVERED, text=fitz.PDF_REDACT_TEXT_NONE)
report["leaders"] = len(probes); report["bubbles"] = len(leaders)

def curve_pieces(it, n=16):
    """A path item as line pieces that follow it (a bezier's control polygon is far off a circle),
    plus the item's key entry so the protection mask leaves it out."""
    if it[0] == "l": return [(it[1], it[2])]
    p0, p1, p2, p3 = it[1], it[2], it[3], it[4]
    pts = [p0 * (1 - t) ** 3 + p1 * 3 * (1 - t) ** 2 * t + p2 * 3 * (1 - t) * t * t + p3 * t ** 3
           for t in (i / n for i in range(n + 1))]
    return [(pts[i], pts[i + 1]) for i in range(n)] + [(p0, p3, "key")]

def phantom_ellipses(page, cl):
    """A detail circle / oval drawn in a dash-dot (phantom) line style around the neck (8COS24410,
    8MR24410, 16MR28400, 500S45): one closed path, or several arcs whose ends meet (200S38PET: the oval
    in three arcs). No letter is needed, since centre lines are straight and hidden lines use a plain
    dash. Returns line pieces."""
    cand = []
    for d in page.get_drawings():
        dash = (d.get("dashes") or "").strip()
        nums = re.findall(r"[\d.]+", dash.split("]")[0]) if dash.startswith("[") else []
        if len(nums) < 4 or d.get("fill") is not None or not d.get("items"): continue
        if any(it[0] not in ("l", "c") for it in d["items"]): continue
        r = d["rect"]
        if max(r.width, r.height) < 8 or not (r + (-40, -40, 40, 40)).intersects(cl): continue
        pts = [q for it in d["items"] for pc in curve_pieces(it, 8) if len(pc) == 2 for q in pc]
        P = np.array([(q.x, q.y) for q in pts])
        # not a straight line (centre lines): points spread away from their best-fit line
        c0 = P - P.mean(0); sv = np.linalg.svd(c0, compute_uv=False)
        if len(sv) < 2 or sv[1] < 0.05 * sv[0]: continue
        cand.append((d, P))
    # join arcs whose end points meet (within 3 pt)
    n = len(cand); par = list(range(n))
    def f(i):
        while par[i] != i: par[i] = par[par[i]]; i = par[i]
        return i
    ends = [(c[0]["items"][0][1], c[0]["items"][-1][-1]) for c in cand]
    for i in range(n):
        for k in range(i + 1, n):
            if any(abs(a.x - b.x) <= 3 and abs(a.y - b.y) <= 3 for a in ends[i] for b in ends[k]): par[f(i)] = f(k)
    groups = {}
    for i in range(n): groups.setdefault(f(i), []).append(i)
    segs = []
    for g in groups.values():
        P = np.vstack([cand[i][1] for i in g])
        x0, y0 = P.min(0); x1, y1 = P.max(0)
        w, h = x1 - x0, y1 - y0
        if w < 20 or h < 12 or not fitz.Rect(x0, y0, x1, y1).intersects(cl): continue
        c = np.array([(x0 + x1) / 2, (y0 + y1) / 2])
        e = np.hypot((P[:, 0] - c[0]) / (w / 2), (P[:, 1] - c[1]) / (h / 2))
        ang = np.degrees(np.arctan2((P[:, 1] - c[1]) / h, (P[:, 0] - c[0]) / w))
        if e.std() < 0.03 and abs(e.mean() - 1) < 0.05 and len(np.unique(np.round(ang / 10))) >= 30:
            for i in g:
                for it in cand[i][0]["items"]: segs += curve_pieces(it)
    return segs

def orphan_arrows(page, cl, blanks, extra=()):
    """Arrowheads whose leader runs into a blank box (its callout text is being blanked) or out of the
    crop, or that touch a removed detail ring (`extra` pieces): the arrowhead and its leader go.
    Followed along thin straight line pieces, up to 4 joined pieces. Dimension lines end at another
    arrowhead inside the crop, so they stay. Returns line pieces."""
    lines = []
    for d in page.get_drawings():
        if d.get("fill") is not None or (d.get("width") or 0) > 0.8: continue
        for it in d["items"]:
            if it[0] == "l" and abs(it[1] - it[2]) > 0.3: lines.append((it[1], it[2]))
    ring = [q for pc in extra for q in pc[:2]]
    near = lambda u, v, t: abs(u.x - v.x) <= t and abs(u.y - v.y) <= t
    segs = []
    # each closed piece of a filled path is a candidate: some sheets put all arrowheads in one path (71-0027F)
    heads = []
    for d in page.get_drawings():
        if d.get("fill") is None or not d.get("items"): continue
        piece, last = [], None
        for it in d["items"] + [None]:
            if it is None or it[0] not in ("l", "c") or (last is not None and abs(it[1].x - last.x) + abs(it[1].y - last.y) > 0.05):
                if piece: heads.append(piece)
                piece, last = [], None
                if it is None or it[0] not in ("l", "c"): continue
            piece.append(it); last = it[-1]
    for items in heads:
        r = fitz.Rect(items[0][1], items[0][1])
        for it in items: r |= it[-1]; r |= it[1]
        if len(items) > 4 or r.width > 14 or r.height > 14 or max(r.width, r.height) < 1 or not (cl + (-2, -2, 2, 2)).intersects(r): continue
        d = {"items": items, "rect": r}
        vs = [it[1] for it in d["items"]] + [d["items"][-1][-1]]
        hit_ring = any(any(near(v, q, 2.5) for q in ring) for v in vs)
        # the arrow's axis: from its tip (the vertex farthest from the others) back through the base
        uv = []
        for v in vs:
            if not any(near(v, u, 0.05) for u in uv): uv.append(v)
        cen = fitz.Point(sum(v.x for v in uv) / len(uv), sum(v.y for v in uv) / len(uv))
        tip = max(uv, key=lambda v: abs(v - cen)); axis = cen - tip
        axis = axis / max(abs(axis), 1e-6)
        chain, ends, dirn = [], list(vs), axis
        for _ in range(4):
            nxt = [ln for ln in lines if ln not in chain and any(near(e, q, 1.2) for e in ends for q in ln)]
            if not nxt: break
            def score(l_):          # follow the piece that continues the arrow / previous piece
                far_ = l_[1] if any(near(e, l_[0], 1.2) for e in ends) else l_[0]
                near_ = l_[0] if far_ is l_[1] else l_[1]
                v = far_ - near_; return (v.x * dirn.x + v.y * dirn.y) / max(abs(v), 1e-6)
            ln = max(nxt, key=score)
            if score(ln) < 0.2: break                  # nothing continues it (a corner of the part)
            chain.append(ln)
            far = ln[1] if any(near(e, ln[0], 1.2) for e in ends) else ln[0]
            nr = ln[0] if far is ln[1] else ln[1]
            dirn = (far - nr) / max(abs(far - nr), 1e-6); ends = [far]
        if not chain: continue
        end = ends[0]
        into_blank = any((b_ + (-16, -16, 16, 16)).contains(end) for b_ in blanks)
        if into_blank or not cl.contains(end) or hit_ring:
            cx = sum(v.x for v in vs) / len(vs); cy = sum(v.y for v in vs) / len(vs)
            segs += [(vs[i], vs[i + 1]) for i in range(len(vs) - 1)] + [(v, fitz.Point(cx, cy)) for v in vs] + chain
    return segs

def axis_quad(q, tol=0.5):
    """An axis-aligned rectangle drawn as a quad, whatever order its corners come in (the CM-02LB1 frame
    lists them transposed, so Quad.is_rectangular says no)."""
    r = q.rect; cs = [r.tl, r.tr, r.bl, r.br]
    return all(min(abs(c - v) for c in cs) <= tol for v in (q.ul, q.ur, q.ll, q.lr))

def sheet_lines(page, cl):
    """Straight solid lines that run right through the crop from edge to edge (both ends beyond it on
    the long axis): the drawing sheet's border or zone lines (8MR24410: x=18 from y 27 to 774). The part's
    own walls end inside the crop, dimension / extension lines stop at the part, centre lines are dashed."""
    segs = []
    for d in page.get_drawings():
        if d.get("fill") is not None or (d.get("dashes") or "[] 0").replace(" ", "")[:2] != "[]": continue
        pieces = []
        for it in d["items"]:
            if it[0] == "l": pieces.append((it[1], it[2]))
            elif it[0] in ("re", "qu"):   # a frame drawn as one rectangle (296893: top edge 2.4 pt inside the
                # crop) or one quad (CM-02LB1 pump sheet: bottom edge under the pump)
                r_ = it[1] if it[0] == "re" else it[1].rect
                if it[0] == "qu" and not axis_quad(it[1]): continue
                pieces += [(r_.tl, r_.tr), (r_.tr, r_.br), (r_.br, r_.bl), (r_.bl, r_.tl)]
        for p0, p1 in pieces:
            if abs(p0.x - p1.x) < 0.3 and cl.x0 < p0.x < cl.x1 and min(p0.y, p1.y) < cl.y0 - 1 and max(p0.y, p1.y) > cl.y1 + 1:
                segs.append((p0, p1))
            elif abs(p0.y - p1.y) < 0.3 and cl.y0 < p0.y < cl.y1 and min(p0.x, p1.x) < cl.x0 - 1 and max(p0.x, p1.x) > cl.x1 + 1:
                segs.append((p0, p1))
    return segs

def detail_callouts(page, cl, strict_letter=False):
    """Detail-view callout circles (the "A" circle around a neck finish): a closed chain of line /
    curve pieces whose points all lie at one distance from a centre, with a single capital letter
    just outside. Often drawn as ~200 short segments inside a bigger path, so circles are found by
    geometry, not per path. Returns (circle segments [(p0, p1)], letter rects)."""
    words = list(LETTERS0)
    segs, letters = [], []
    for d in page.get_drawings():
        if d.get("fill") is not None or not d.get("items") or (d.get("width") or 0) > 0.8: continue
        chain = []
        def close_chain(ch):
            if len(ch) < 8: return
            pts = np.array([(q.x, q.y) for it in ch for q in (it[1], it[-1])])
            # least-squares circle fit: the mean of the points is off-centre when the ring has a gap
            # (the letter and arrows sit in it: 8oz Boston round 8BR28N400)
            A_ = np.c_[2 * pts, np.ones(len(pts))]
            sol = np.linalg.lstsq(A_, (pts ** 2).sum(1), rcond=None)[0]
            c = sol[:2]; rad = np.hypot(*(pts - c).T)
            R = rad.mean()
            if not 8 < R < 170 or rad.std() > 0.02 * R: return
            ang = np.degrees(np.arctan2(pts[:, 1] - c[1], pts[:, 0] - c[0]))
            if len(np.unique(np.round(ang / 15))) < 20: return        # must go (almost) all the way round
            cr = fitz.Rect(c[0] - R, c[1] - R, c[0] + R, c[1] + R)
            if not cr.intersects(cl): return
            lab = [w for w in words if (cr + (-40, -40, 40, 40)).contains(w) and not (cr + (5, 5, -5, -5)).contains(w)]
            if strict_letter:      # keep-all-text runs: only a letter sitting ON the ring (labels stay)
                lab = [w for w in lab if abs(np.hypot((w.x0 + w.x1) / 2 - c[0], (w.y0 + w.y1) / 2 - c[1]) - R) < 0.2 * R]
            if not lab: return
            for it in ch: segs.extend(curve_pieces(it))
            letters.append(lab[0]); found.append(lab[0])
        found = []
        for it in d["items"]:
            if it[0] not in ("l", "c"): close_chain(chain); chain = []; continue
            if chain and abs(chain[-1][-1].x - it[1].x) + abs(chain[-1][-1].y - it[1].y) > 0.1:
                close_chain(chain); chain = []
            chain.append(it)
        close_chain(chain)
        # the callout's arrowheads: short pieces of the same path right next to the letter
        if found:
            for it in d["items"]:
                if it[0] != "l": continue
                if any(all((lr + (-14, -14, 14, 14)).contains(q) for q in (it[1], it[2])) for lr in found):
                    segs.append((it[1], it[2]))
    # filled arrowheads drawn as their own small triangles beside the letter (8BR28N400)
    if letters:
        for d in page.get_drawings():
            r = d["rect"]
            if d.get("fill") is None or r.width > 9 or r.height > 9 or not d.get("items") or len(d["items"]) > 4: continue
            if not any((lr + (-14, -14, 14, 14)).intersects(r) for lr in letters): continue
            pts = [it[1] for it in d["items"]] + [d["items"][-1][-1]]
            cx = sum(q.x for q in pts) / len(pts); cy = sum(q.y for q in pts) / len(pts)
            for i in range(len(pts) - 1):
                segs.append((pts[i], pts[i + 1])); segs.append((pts[i], fitz.Point(cx, cy)))
    return segs, letters

def detail_boxes(page, cl, strict_letter=False):
    """Dashed detail box (the square "A" frame round a neck finish): four rows of short, evenly
    spaced, axis-aligned dashes forming a rectangle, with a single capital letter next to it.
    The dashes are often pieces inside the part's own path, so they are found by geometry.
    Returns (dash segments [(p0, p1)], letter rects)."""
    words = list(LETTERS0)
    hs, vs = collections.defaultdict(list), collections.defaultdict(list)
    H, V = [], []                       # finished runs: (fixed coord, start, end, segments)
    for d in page.get_drawings():
        if d.get("fill") is not None or (d.get("width") or 0) > 1.2: continue
        dash = (d.get("dashes") or "").strip()
        if dash and not dash.startswith("[]"):          # drawn with a dash pattern: each line is a side
            for it in d["items"]:
                if it[0] != "l": continue
                p0, p1 = it[1], it[2]
                if abs(p0.y - p1.y) < 0.2 and abs(p0.x - p1.x) >= 15:
                    H.append((round(p0.y), min(p0.x, p1.x), max(p0.x, p1.x), [(0, 0, p0, p1)]))
                elif abs(p0.x - p1.x) < 0.2 and abs(p0.y - p1.y) >= 15:
                    V.append((round(p0.x), min(p0.y, p1.y), max(p0.y, p1.y), [(0, 0, p0, p1)]))
            continue
        for it in d["items"]:
            if it[0] != "l": continue
            p0, p1 = it[1], it[2]; dx, dy = abs(p1.x - p0.x), abs(p1.y - p0.y)
            if dy < 0.2 and 1.5 <= dx <= 16: hs[round((p0.y + p1.y) / 2)].append((min(p0.x, p1.x), max(p0.x, p1.x), p0, p1))
            elif dx < 0.2 and 1.5 <= dy <= 16: vs[round((p0.x + p1.x) / 2)].append((min(p0.y, p1.y), max(p0.y, p1.y), p0, p1))

    def dashed_runs(groups):
        runs = []                       # (fixed coord, start, end, segments)
        for k, segs in groups.items():
            segs.sort(key=lambda t: t[0]); cur = [segs[0]]
            for sg in segs[1:]:
                if 0.8 <= sg[0] - cur[-1][1] <= 12: cur.append(sg)          # real gaps between dashes
                else:
                    if len(cur) >= 4: runs.append((k, cur[0][0], cur[-1][1], cur))
                    cur = [sg]
            if len(cur) >= 4: runs.append((k, cur[0][0], cur[-1][1], cur))
        return runs
    H += dashed_runs(hs); V += dashed_runs(vs)
    near = lambda a_, b_: abs(a_ - b_) <= 8
    out_segs, letters = [], []
    for top in H:
        for bot in H:
            if bot[0] - top[0] < 15 or not (near(top[1], bot[1]) and near(top[2], bot[2])): continue
            for lf in V:
                if not (near(lf[0], top[1]) and near(lf[1], top[0]) and near(lf[2], bot[0])): continue
                for rt in V:
                    if not (near(rt[0], top[2]) and near(rt[1], top[0]) and near(rt[2], bot[0])): continue
                    box = fitz.Rect(top[1], top[0], top[2], bot[0])
                    if not box.intersects(cl): continue
                    lab = [w for w in words if (box + (-30, -30, 30, 30)).contains(w) and not (box + (3, 3, -3, -3)).contains(w)]
                    if strict_letter:   # keep-all-text runs: only a letter touching the frame's edge
                        lab = [w for w in lab if min(abs(w.x0 - box.x1), abs(w.x1 - box.x0), abs(w.y1 - box.y0), abs(w.y0 - box.y1)) < 12]
                    if not lab: continue
                    for run in (top, bot, lf, rt): out_segs += [(sg[2], sg[3]) for sg in run[3]]
                    letters.append(lab[0])
    return out_segs, letters

def _ell_dist(P, e):
    (cx, cy), (w, h), ang = e; a_, b_ = w / 2, h / 2; t = np.radians(ang)
    x, y = P[:, 0] - cx, P[:, 1] - cy
    xr, yr = x * np.cos(t) + y * np.sin(t), -x * np.sin(t) + y * np.cos(t)
    return np.abs(np.sqrt((xr / a_) ** 2 + (yr / b_) ** 2) - 1) * min(a_, b_), np.arctan2(yr / b_, xr / a_)

def detail_ellipses(page, cl, tries=2500):
    """Dashed (dash-dot) oval drawn round a neck finish as a "see detail" callout: many short thin
    pieces lying on one ellipse all the way round, with gaps between them (a solid outline has none).
    Found by fitting ellipses to the pieces (RANSAC). Returns segments to whiten, incl. the arrowhead
    and leader that point at the oval."""
    P = []                     # (piece {"items": [...], "rect": Rect}, points): one dash / dot each
    for d in page.get_drawings():
        r = d["rect"] + (-0.5, -0.5, 0.5, 0.5)        # a dot / straight dash has an empty rect
        if not r.intersects(cl + (-80, -80, 80, 80)): continue
        if d.get("fill") is not None or (d.get("width") or 0) > 0.7: continue
        chains, ch = [], []    # a path can hold many dashes / dots: split it into connected chains
        for it in d["items"]:
            if it[0] not in ("l", "c"):
                if ch: chains.append(ch)
                ch = []; continue
            if ch and abs(ch[-1][-1].x - it[1].x) + abs(ch[-1][-1].y - it[1].y) > 0.1: chains.append(ch); ch = []
            ch.append(it)
        if ch: chains.append(ch)
        for ch in chains:
            pts = [q for it in ch for q in it[1:] if isinstance(q, fitz.Point)]
            pr = fitz.Rect(pts[0], pts[0])
            for q in pts[1:]: pr |= q
            if max(pr.width, pr.height) <= 25:
                P.append(({"items": ch, "rect": pr}, np.array([(q.x, q.y) for q in pts])))
    if len(P) < 12: return []
    mids = np.array([pp.mean(0) for _, pp in P]).astype(np.float32)
    rng = np.random.default_rng(0); best = None
    # sample pools: all pieces, and each group of same-length pieces (a dash-dot oval's long dashes
    # share one length; among ~600 small pieces random picks almost never take 5 of its ~40: 188FRN70)
    lens = np.array([np.hypot(*np.diff(pp, axis=0).T).sum() for _, pp in P])
    pools = [np.arange(len(P))]
    for L in np.unique(np.round(lens[lens > 3] / 0.5)):
        g = np.where(np.abs(lens - L * 0.5) <= 0.35)[0]
        if len(g) >= 8: pools.append(g)
    draws = [pools[0]] * tries + [g for g in pools[1:] for _ in range(400)]
    for pool in draws:
        try: e = cv2.fitEllipse(mids[rng.choice(pool, 5, replace=False)])
        except Exception: continue
        (cx, cy), (w, h), _ = e
        if not (np.isfinite([cx, cy, w, h]).all() and 20 < min(w, h) and max(w, h) < 600): continue
        if max(w, h) > 4.5 * min(w, h): continue     # a long thin "ellipse" through thread lines (8J89, 188FRN)
        dd, aa = _ell_dist(mids, e); ok = dd < 1.5
        cov = len(np.unique(np.round(np.degrees(aa[ok]) / 10)))   # how far round, not how many pieces
        n = int(ok.sum())
        if best is None or (cov, n) > best[2]: best = (e, n, (cov, n))
    if best is None or best[1] < 12: return []
    e = best[0]
    inl = [i for i, (_, pp) in enumerate(P) if _ell_dist(pp, e)[0].max() < 1.5]
    try: e = cv2.fitEllipse(np.vstack([P[i][1] for i in inl]).astype(np.float32))
    except Exception: return []
    inl = [i for i, (_, pp) in enumerate(P) if _ell_dist(pp, e)[0].max() < 1.5]
    if len(inl) < 12: return []
    angs = _ell_dist(np.vstack([P[i][1] for i in inl]), e)[1]
    if len(np.unique(np.round(np.degrees(angs) / 10))) < 30: return []        # must go (almost) all round
    (cx, cy), (w, h), _ = e
    perim = np.pi * (3 * (w + h) / 2 - np.sqrt((3 * w / 2 + h / 2) * (w / 2 + 3 * h / 2)))
    drawn = sum(np.hypot(*np.diff(P[i][1], axis=0).T).sum() for i in inl)
    if not 0.25 < drawn / perim < 0.95: return []                               # dashed, not a solid outline
    if not fitz.Rect(cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2).intersects(cl): return []
    # the dash-dot "dots" are tiny; take any tiny piece close to the oval (the fit can drift ~2 pt)
    small = [i for i, (d, pp) in enumerate(P) if i not in inl and max(d["rect"].width, d["rect"].height) <= 2
             and _ell_dist(pp, e)[0].max() < 3.5]
    segs = []
    for i in inl + small:
        for it in P[i][0]["items"]:
            if it[0] == "l": segs.append((it[1], it[2]))
            elif it[0] == "c": segs += [(it[1], it[4]), (it[1], it[2]), (it[2], it[3]), (it[3], it[4])]
    # arrowhead touching the oval, and the leader line leaving it
    for d in page.get_drawings():
        r = d["rect"]
        if d.get("fill") is None or max(r.width, r.height) > 12: continue
        pts = np.array([(q.x, q.y) for it in d["items"] for q in it[1:] if isinstance(q, fitz.Point)])
        if len(pts) and _ell_dist(pts, e)[0].min() < 3:
            segs += [(it[1], it[2]) for it in d["items"] if it[0] == "l"]
            tip = fitz.Rect(r) + (-3, -3, 3, 3)
            for d2 in page.get_drawings():
                for it in d2["items"]:
                    if it[0] == "l" and (tip.contains(it[1]) or tip.contains(it[2])) and abs(it[2] - it[1]) > 4:
                        segs.append((it[1], it[2]))
    return segs

def largest_piece_area(d):
    """Area of the biggest closed piece of a filled path (shoelace per sub-path). A path holding many
    small arrowheads spread over the sheet has a huge bounding box but only tiny pieces (71-0027F)."""
    best, poly, last = 0.0, [], None
    def close(poly):
        if len(poly) < 3: return 0.0
        return abs(sum(poly[i][0] * poly[(i + 1) % len(poly)][1] - poly[(i + 1) % len(poly)][0] * poly[i][1] for i in range(len(poly)))) / 2
    for it in d["items"]:
        if it[0] == "re": best = max(best, close(poly), abs(it[1].get_area())); poly, last = [], None; continue
        if it[0] == "qu": best = max(best, close(poly), abs(fitz.Rect(it[1].rect).get_area())); poly, last = [], None; continue
        p0, pe = it[1], it[-1]
        if last is None or abs(p0.x - last.x) + abs(p0.y - last.y) > 0.05:
            best = max(best, close(poly)); poly = [(p0.x, p0.y)]
        if it[0] == "c": poly += [(it[2].x, it[2].y), (it[3].x, it[3].y)]
        poly.append((pe.x, pe.y)); last = pe
    return max(best, close(poly))

def brand_callout_paths(page, cl):
    """Coloured "zoom" callout over the part (Classic Containers: a navy disk behind the neck, a dashed
    navy circle and leader lines to the detail view): a big filled shape in a strong colour that
    overlaps the crop, plus every path in the same colour near the crop (not the sheet frame)."""
    sat = lambda c: c is not None and len(c) == 3 and max(c) - min(c) > 0.25
    D = page.get_drawings(); colours = []
    for d in D:
        f, r = d.get("fill"), d["rect"]
        if sat(f) and r.intersects(cl) and r.get_area() >= 400 and r.width < 0.9 * cl.width + 200 and largest_piece_area(d) >= 400:
            inside = (fitz.Rect(r) & cl).get_area()
            if inside >= 0.1 * r.get_area(): colours.append(f)
    if not colours: return []
    same = lambda c: c is not None and len(c) == 3 and any(max(abs(a_ - b_) for a_, b_ in zip(c, k)) < 0.03 for k in colours)
    big = cl + (-40, -40, 40, 40)
    return [d for d in D if (same(d.get("fill")) or same(d.get("color"))) and (d["rect"] + (-1, -1, 1, 1)).intersects(cl)
            and not (d["rect"].width > 1.5 * big.width and d["rect"].height > 1.5 * big.height)]

def remove_brand_callout(page, img, paths):
    """Whiten the callout's coloured pixels: its paths are drawn onto a mask and only coloured
    (saturated) pixels inside it go, so the part's black lines and white fill drawn on top stay."""
    mdoc = fitz.open(); mq = mdoc.new_page(width=page.mediabox.width, height=page.mediabox.height)
    sh = mq.new_shape()
    for d in paths:
        for it in d["items"]:
            if it[0] == "l": sh.draw_line(it[1], it[2])
            elif it[0] == "c": sh.draw_bezier(it[1], it[2], it[3], it[4])
            elif it[0] == "re": sh.draw_rect(it[1])
            elif it[0] == "qu": sh.draw_quad(it[1])
        sh.finish(width=(d.get("width") or 1) + 2, color=(0, 0, 0),
                  fill=(0, 0, 0) if d.get("fill") is not None else None, closePath=d.get("closePath", False))
    sh.commit(); mq.set_rotation(page.rotation)
    mp = mq.get_pixmap(dpi=DPI, clip=clip, colorspace=fitz.csGRAY)
    m = np.frombuffer(mp.samples, np.uint8).reshape(mp.height, mp.width) < 128
    # the part's own black lines (drawn by us in black) are kept / mended where the callout crossed them
    ids = {id(d) for d in paths}
    pdoc = fitz.open(); pq = pdoc.new_page(width=page.mediabox.width, height=page.mediabox.height)
    ps = pq.new_shape()
    for d in page.get_drawings():
        c = d.get("color")
        if not c or len(c) != 3 or max(c) > 0.3 or not (d["rect"] + (-2, -2, 2, 2)).intersects(cl): continue
        if any(max(abs(a_ - b_) for a_, b_ in zip(c, (q.get("fill") or q.get("color") or (9, 9, 9)))) < 0.03 for q in paths[:1]): continue
        drew = False
        for it in d["items"]:
            if it[0] == "l": ps.draw_line(it[1], it[2]); drew = True
            elif it[0] == "c": ps.draw_bezier(it[1], it[2], it[3], it[4]); drew = True
        if drew: ps.finish(width=d.get("width") or 0.5, color=(0, 0, 0), closePath=False)
    ps.commit(); pq.set_rotation(page.rotation)
    pp = pq.get_pixmap(dpi=DPI, clip=clip, colorspace=fitz.csGRAY)
    line = np.frombuffer(pp.samples, np.uint8).reshape(pp.height, pp.width)
    arr = np.asarray(img).copy(); ai = arr.astype(np.int16)
    h_, w_ = min(arr.shape[0], m.shape[0], line.shape[0]), min(arr.shape[1], m.shape[1], line.shape[1])
    coloured = (ai.max(2) - ai.min(2)) > 25
    light = ai.min(2) >= 150                               # faint fringe of the coloured shapes
    kill = np.zeros(arr.shape[:2], bool); mend = np.zeros(arr.shape[:2], bool)
    mm = m[:h_, :w_]; ln = line[:h_, :w_]
    kill[:h_, :w_] = mm & (coloured[:h_, :w_] | light[:h_, :w_]) & (ln >= 250)
    mend[:h_, :w_] = mm & coloured[:h_, :w_] & (ln < 250)
    arr[kill] = 255
    arr[mend] = np.repeat(ln[mend[:h_, :w_]][:, None], 3, axis=1)   # the black line as it would print
    return Image.fromarray(arr), int(kill.sum())

def whiten_segments(page, img, segs, width_px=7):
    """Whiten line pieces in the rendered image; every OTHER drawn piece and all text are drawn to a
    protection mask first, so lines crossing them stay whole."""
    key = lambda p0, p1: (round(p0.x, 2), round(p0.y, 2), round(p1.x, 2), round(p1.y, 2))
    kill_keys = {key(s_[0], s_[1]) for s_ in segs}
    mdoc = fitz.open(); mq = mdoc.new_page(width=page.mediabox.width, height=page.mediabox.height)
    sh = mq.new_shape()
    for d in page.get_drawings():
        if not (d["rect"] + (-2, -2, 2, 2)).intersects(clip * page.derotation_matrix): continue
        c_ = d.get("color")
        if c_ and len(c_) == 3 and max(c_) - min(c_) > 0.3 and d.get("fill") is None: continue
        # coloured strokes (green dimension / red centre lines) are not the part and go later anyway;
        # protecting them left bits of a detail ring where they cross it (16oz Additive Oblong)
        drew = False
        for it in d["items"]:
            if it[0] == "l":
                if key(it[1], it[2]) in kill_keys: continue
                sh.draw_line(it[1], it[2]); drew = True
            elif it[0] == "c":
                if key(it[1], it[4]) in kill_keys: continue
                sh.draw_bezier(it[1], it[2], it[3], it[4]); drew = True
            elif it[0] == "re" or (it[0] == "qu" and axis_quad(it[1])):
                r_ = it[1] if it[0] == "re" else it[1].rect; ed = [(r_.tl, r_.tr), (r_.tr, r_.br), (r_.br, r_.bl), (r_.bl, r_.tl)]
                if any(key(e0, e1) in kill_keys for e0, e1 in ed):     # a frame edge going (sheet_lines)
                    for e0, e1 in ed:
                        if key(e0, e1) not in kill_keys: sh.draw_line(e0, e1)
                else: sh.draw_rect(r_)
                drew = True
            elif it[0] == "qu": sh.draw_quad(it[1]); drew = True
        if drew:
            sh.finish(width=max(d.get("width") or 0, 0.4) + 0.5, color=(0, 0, 0),
                      fill=(0, 0, 0) if d.get("fill") is not None and min(d["fill"]) < 0.8 else None, closePath=False)
    for w in page.get_text("words"): sh.draw_rect(fitz.Rect(w[:4]) + (-1, -1, 1, 1)); sh.finish(color=None, fill=(0, 0, 0))
    sh.commit(); mq.set_rotation(page.rotation)
    mp = mq.get_pixmap(dpi=DPI, clip=clip, colorspace=fitz.csGRAY)
    other = np.frombuffer(mp.samples, np.uint8).reshape(mp.height, mp.width) < 128
    gm = Image.new("L", img.size, 0); dg = ImageDraw.Draw(gm)
    for s_ in segs:
        if len(s_) > 2: continue                           # key only: a curve's chord (its pieces follow)
        p0, p1 = s_[0], s_[1]
        q0, q1 = p0 * RM, p1 * RM
        a0, a1 = ((q0.x - clip.x0) * S, (q0.y - clip.y0) * S), ((q1.x - clip.x0) * S, (q1.y - clip.y0) * S)
        dg.line([a0, a1], fill=255, width=width_px)
        rr = width_px / 2                                  # round ends: also covers dash-dot "dots"
        for c_ in (a0, a1): dg.ellipse([c_[0] - rr, c_[1] - rr, c_[0] + rr, c_[1] + rr], fill=255)
    arr = np.asarray(img).copy()
    h_, w_ = min(arr.shape[0], other.shape[0]), min(arr.shape[1], other.shape[1])
    kill = np.zeros(arr.shape[:2], bool)
    kill[:h_, :w_] = (np.asarray(gm)[:h_, :w_] > 0) & ~other[:h_, :w_]
    arr[kill] = 255
    return Image.fromarray(arr)

def sheet_frame(page):
    """The drawing border: one unfilled rectangle (re / qu / 4 lines) around almost the whole page."""
    pr = page.rect * page.derotation_matrix
    for d in page.get_drawings():
        r = d["rect"]
        if d.get("fill") is not None or not d.get("items"): continue
        if r.width > 0.8 * pr.width and r.height > 0.8 * pr.height and len(d["items"]) <= 4 \
                and all(it[0] in ("re", "qu", "l") for it in d["items"]):
            return r
    return None

frame = sheet_frame(p)
if frame and not (frame + (-1, -1, 1, 1)).contains(cl):          # the crop reaches the border
    pr = p.rect * dm
    touch_one_by_one(p, [fitz.Rect(frame.x0 - 0.6, frame.y0 - 0.6, frame.x0 + 0.6, frame.y0 + 0.6)], text=False)
    # margin outside the frame: zone letters/numbers and centring arrows
    for m in (fitz.Rect(pr.x0, pr.y0, frame.x0 - 0.5, pr.y1), fitz.Rect(frame.x1 + 0.5, pr.y0, pr.x1, pr.y1),
              fitz.Rect(pr.x0, pr.y0, pr.x1, frame.y0 - 0.5), fitz.Rect(pr.x0, frame.y1 + 0.5, pr.x1, pr.y1)):
        if m.is_empty: continue
        p.add_redact_annot(m, fill=None)
        p.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE, graphics=fitz.PDF_REDACT_LINE_ART_REMOVE_IF_TOUCHED,
                           text=fitz.PDF_REDACT_TEXT_REMOVE)
    report["frame_removed"] = True

# text lines cut by the crop edge belong to something outside the view (notes, title block); a cut
# line holding a number is left, so the review still sees a cut dimension and widens the crop
cut, numl = [], []
for b_ in p.get_text("dict")["blocks"]:
    for ln in b_.get("lines", []):
        lr = fitz.Rect(ln["bbox"]); txt = "".join(sp["text"] for sp in ln["spans"])
        if re.search(r"\d", txt):
            if len(txt.strip()) <= 24 and lr.intersects(cl): numl.append(lr)   # a dimension value, not a note
            elif lr.intersects(cl) and not (cl + (-0.5, -0.5, 0.5, 0.5)).contains(lr):
                cut.append((lr, txt.strip()))                # cut note sentence ("5. THE MEASUREMENT ...")
        elif lr.intersects(cl) and not (cl + (-0.5, -0.5, 0.5, 0.5)).contains(lr) and len(txt.strip()) > 3:
            cut.append((lr, txt.strip()))            # 1-3 characters: dimension labels (A, B, H, "T") stay
# a label next to a dimension value ("CAP HEIGHT" under ".530 - .555") belongs to that dimension
cut = [(lr, t) for lr, t in cut if not any((lr + (-6, -25, 6, 25)).intersects(n) for n in numl)]
# pictures cut by the crop edge (a supplier logo in the title block); a page scan contains the crop.
# A scan stored as many tiles (14-0942: 40 strips) is the drawing itself: then nothing is removed.
# Image boxes are in unrotated page space, like `cl`.
_imgs = p.get_image_info()
_img_area = sum(fitz.Rect(i["bbox"]).get_area() for i in _imgs)
for info in (_imgs if _img_area < 0.5 * p.mediabox.get_area() else []):
    ir = fitz.Rect(info["bbox"])
    ov = (fitz.Rect(ir) & cl).get_area()
    if ov >= 0.25 * cl.get_area() or ov >= 0.5 * ir.get_area():
        continue          # mostly inside the crop / a big part of it: the part's own picture (a photo sheet)
    if ir.intersects(cl) and not ir.contains(cl) and not (cl + (-0.5, -0.5, 0.5, 0.5)).contains(ir):
        p.add_redact_annot(ir & cl, fill=None)
        p.apply_redactions(images=fitz.PDF_REDACT_IMAGE_REMOVE, graphics=fitz.PDF_REDACT_LINE_ART_NONE,
                           text=fitz.PDF_REDACT_TEXT_NONE)
        report["cut_images"] = report.get("cut_images", 0) + 1
if cut:
    for lr, _ in cut: p.add_redact_annot(lr, fill=None)
    p.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE, graphics=fitz.PDF_REDACT_LINE_ART_NONE, text=fitz.PDF_REDACT_TEXT_REMOVE)
    report["cut_text_lines"] = [t for _, t in cut][:20]

# detail circles go also when all text is kept (e.g. after a "lost values" review round); then only a
# letter sitting on the ring is removed, so dimension labels such as "E (@ midpoint)" stay
csegs, cletters = detail_callouts(p, cl, strict_letter=a.keepall)
bsegs, bletters = detail_boxes(p, cl, strict_letter=a.keepall)       # dashed square "A" frames
report["detail_boxes"] = len(bletters)
esegs = detail_ellipses(p, cl)                                         # dashed "see detail" ovals
psegs = phantom_ellipses(p, cl)                                        # one dash-dot closed circle/oval
report["detail_phantom"] = int(bool(psegs)); esegs = esegs + psegs
report["detail_ovals"] = int(bool(esegs)); bsegs = bsegs + esegs
csegs, cletters = csegs + bsegs, cletters + bletters
if cletters:                                   # the letter next to the circle is real text: redact it
    for wr in cletters: p.add_redact_annot(wr + (-0.5, -0.5, 0.5, 0.5), fill=None)
    p.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE, graphics=fitz.PDF_REDACT_LINE_ART_NONE,
                       text=fitz.PDF_REDACT_TEXT_REMOVE)
report["detail_circles"] = len(cletters) - len(bletters)
_bl = [fitz.Rect(*map(float, b_.split(","))) * dm for b_ in a.white.split(";")] if a.white else []
osegs = orphan_arrows(p, cl, _bl, extra=esegs + [s_ for s_ in csegs if len(s_) == 2])
report["orphan_arrows"] = len(osegs); csegs = csegs + osegs
_sl = sheet_lines(p, cl); report["sheet_lines"] = len(_sl); csegs = csegs + _sl
GONE |= {_hk(s_[0], s_[1]) for s_ in csegs + esegs}

if a.strip:
    touch_one_by_one(p, safe_probes(p, [fitz.Rect(*map(float, b.split(","))) * dm for b in a.strip.split(";")]), text=True)
def background_grid(page, cl):
    """Graph-paper background (e.g. Classic Containers sheets): many thin, light-grey, straight
    horizontal/vertical stroke paths. Returns their rects (unrotated page coords) or []."""
    rects = []
    for d in page.get_drawings():
        c = d.get("color")
        if d.get("fill") is not None or not c or len(c) != 3: continue
        if min(c) < 0.62 or max(c) - min(c) > 0.08 or (d.get("width") or 0) > 0.35: continue
        r = d["rect"]
        if not (r + (-0.5, -0.5, 0.5, 0.5)).intersects(cl): continue   # grid lines have zero width
        items = d["items"]
        if not items or any(it[0] != "l" for it in items): continue
        if all(abs(it[1].x - it[2].x) < 0.3 or abs(it[1].y - it[2].y) < 0.3 for it in items): rects.append(r)
    return rects if len(rects) >= 30 else []

grid = background_grid(p, cl)
report["grid_lines"] = len(grid)
pix = p.get_pixmap(dpi=DPI, clip=clip, annots=False)   # stamps, sticky notes, ink marks are not the drawing
img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
# Vector watermark (C-4505 AMCOR: huge "AMC" letters filled in 0.94 grey under the drawing): large pale
# neutral fills. Their pale pixels go white; the drawing's dark lines on top stay.
try:
    # grouped by tone: the logo's rings come as many thin slices, so the test is how much one tone covers
    _tones = collections.defaultdict(list)
    for d in p.get_drawings():
        f_ = d.get("fill")
        if d["type"] != "f" or not f_ or len(f_) != 3 or min(f_) < 0.8 or max(f_) > 0.985 or max(f_) - min(f_) > 0.05: continue
        _tones[tuple(round(x, 2) for x in f_)].append(d)
    _wm = []
    for tone_, ds_ in _tones.items():
        u_ = fitz.Rect(ds_[0]["rect"])
        for d in ds_: u_ |= d["rect"]
        if len(ds_) >= 3 and min(u_.width, u_.height) >= 100:
            _wm += [d for d in ds_ if d["rect"].intersects(cl)]
    if _wm:
        wq = fitz.open().new_page(width=p.mediabox.width, height=p.mediabox.height); ws_ = wq.new_shape()
        for d in _wm:
            for it in d["items"]:
                if it[0] == "l": ws_.draw_line(it[1], it[2])
                elif it[0] == "c": ws_.draw_bezier(it[1], it[2], it[3], it[4])
                elif it[0] == "re": ws_.draw_rect(it[1])
                elif it[0] == "qu": ws_.draw_quad(it[1])
            ws_.finish(fill=(0, 0, 0), color=None, even_odd=bool(d.get("even_odd")), closePath=True)
        ws_.commit(); wq.set_rotation(p.rotation)
        wp_ = wq.get_pixmap(dpi=DPI, clip=clip, colorspace=fitz.csGRAY)
        wmask = np.frombuffer(wp_.samples, np.uint8).reshape(wp_.height, wp_.width) < 128
        wmask = cv2.dilate(wmask.astype(np.uint8), np.ones((3, 3), np.uint8)) > 0
        arr_ = np.asarray(img).copy(); h_, w_ = min(arr_.shape[0], wmask.shape[0]), min(arr_.shape[1], wmask.shape[1])
        g_ = arr_[:h_, :w_].min(2); sel = wmask[:h_, :w_] & (g_ >= 200)
        arr_[:h_, :w_][sel] = 255; img = Image.fromarray(arr_)
        report["vector_watermark"] = {"paths": len(_wm), "px": int(sel.sum())}
except Exception as e_:
    report["vector_watermark_error"] = str(e_)[:200]
if csegs: img = whiten_segments(p, img, csegs)
_bc = brand_callout_paths(p, cl)
if _bc:
    img, _n = remove_brand_callout(p, img, _bc); report["brand_callout_px"] = _n
if grid:
    # The grid often sits in a reusable PDF block that redaction can't reach, so it is whitened in
    # the image. Every OTHER path and all text are drawn onto a mask first; grid pixels under that
    # mask stay, so dimension lines and the part are never cut where the grid crossed them.
    # White / very light fills (background panels, a white-filled part silhouette) protect nothing.
    gset = {(round(r.x0, 2), round(r.y0, 2), round(r.x1, 2), round(r.y1, 2)) for r in grid}
    mdoc = fitz.open(); mq = mdoc.new_page(width=p.mediabox.width, height=p.mediabox.height)
    sh = mq.new_shape()
    darkdoc = fitz.open(); dq = darkdoc.new_page(width=p.mediabox.width, height=p.mediabox.height)
    dsh = dq.new_shape()                       # protectors drawn in near-black only (see below)
    for d in p.get_drawings():
        r = d["rect"]
        if (round(r.x0, 2), round(r.y0, 2), round(r.x1, 2), round(r.y1, 2)) in gset: continue
        if not (r + (-2, -2, 2, 2)).intersects(cl): continue
        if d.get("color") and max(d["color"]) < 0.3 and d.get("fill") is None:
            for it in d["items"]:
                if it[0] == "l": dsh.draw_line(it[1], it[2])
                elif it[0] == "c": dsh.draw_bezier(it[1], it[2], it[3], it[4])
            dsh.finish(width=max(d.get("width") or 0, 0.4) + 0.5, color=(0, 0, 0), closePath=False)
        for it in d["items"]:
            if it[0] == "l": sh.draw_line(it[1], it[2])
            elif it[0] == "c": sh.draw_bezier(it[1], it[2], it[3], it[4])
            elif it[0] == "re": sh.draw_rect(it[1])
            elif it[0] == "qu": sh.draw_quad(it[1])
        sh.finish(width=max(d.get("width") or 0, 0.4) + 0.5, color=(0, 0, 0),
                  fill=(0, 0, 0) if d.get("fill") is not None and min(d["fill"]) < 0.8 else None, closePath=d.get("closePath", False))
    for w in p.get_text("words"): sh.draw_rect(fitz.Rect(w[:4]) + (-1, -1, 1, 1)); sh.finish(color=None, fill=(0, 0, 0))
    sh.commit(); mq.set_rotation(p.rotation)
    mp = mq.get_pixmap(dpi=DPI, clip=clip, colorspace=fitz.csGRAY)
    other = np.frombuffer(mp.samples, np.uint8).reshape(mp.height, mp.width) < 128
    dsh.commit(); dq.set_rotation(p.rotation)
    dmp = dq.get_pixmap(dpi=DPI, clip=clip, colorspace=fitz.csGRAY)
    dark_other = np.frombuffer(dmp.samples, np.uint8).reshape(dmp.height, dmp.width) < 128
    gm = Image.new("L", img.size, 0); dg = ImageDraw.Draw(gm)
    for r in grid:
        rr = r * RM
        dg.line([((rr.x0 - clip.x0) * S, (rr.y0 - clip.y0) * S), ((rr.x1 - clip.x0) * S, (rr.y1 - clip.y0) * S)], fill=255, width=5)
    arr = np.asarray(img).copy()
    h_, w_ = min(arr.shape[0], other.shape[0]), min(arr.shape[1], other.shape[1])
    kill = np.zeros(arr.shape[:2], bool)
    kill[:h_, :w_] = (np.asarray(gm)[:h_, :w_] > 0) & ~other[:h_, :w_]
    # light-grey grid pixels beside a BLACK protecting line (a neighbouring view's line that edge
    # cleanup removes later) go too; the black line's own pixels are dark and stay. Grey lines
    # (e.g. grey dimension lines running along a grid line) keep their full protection.
    ai = arr.astype(np.int16); lightgrey = (ai.min(2) >= 150) & ((ai.max(2) - ai.min(2)) < 30)
    kill[:h_, :w_] |= (np.asarray(gm)[:h_, :w_] > 0) & lightgrey[:h_, :w_] & dark_other[:h_, :w_] & ~(other & ~dark_other)[:h_, :w_]
    arr[kill] = 255
    img = Image.fromarray(arr)

if rm:
    arr = np.asarray(img.convert("L")); d0 = ImageDraw.Draw(img); painted = 0
    for r in rm:
        x0, y0, x1, y1 = [int(v) for v in ((r.x0-clip.x0)*S, (r.y0-clip.y0)*S, (r.x1-clip.x0)*S, (r.y1-clip.y0)*S)]
        x0, y0 = max(0, x0), max(0, y0); x1, y1 = min(arr.shape[1], x1), min(arr.shape[0], y1)
        if x1 > x0 and y1 > y0 and (arr[y0:y1, x0:x1] < 128).mean() > 0.03:
            e = int((y1 - y0) * 0.3)
            # white box over the word, but the part's heavy lines through it stay (31005870: the
            # "2°" label sat on the neck curve, which the paint-over erased)
            hv = heavy_mask(); Y0_, Y1_, X0_, X1_ = max(0, y0-e), y1+e, max(0, x0-e), x1+e
            ia = np.asarray(img).copy(); sub = ia[Y0_:Y1_, X0_:X1_]
            hsub = hv[Y0_:Y1_, X0_:X1_] if hv.size else np.zeros(sub.shape[:2], bool)
            hh, ww = min(sub.shape[0], hsub.shape[0]), min(sub.shape[1], hsub.shape[1])
            prot = np.zeros(sub.shape[:2], bool); prot[:hh, :ww] = hsub[:hh, :ww]
            sub[~prot] = 255; img = Image.fromarray(ia); d0 = ImageDraw.Draw(img); painted += 1
    report["painted"] = painted
KEEPPIX[:] = [((r.x0-clip.x0)*S, (r.y0-clip.y0)*S, (r.x1-clip.x0)*S, (r.y1-clip.y0)*S) for r in keep if r.intersects(clip)]
img = white_and_finish(img)
fpath = os.path.join(a.fdir, base + " - Front View.jpg"); img.save(fpath, quality=92)
# hand the part-outline mask (outline_mask) to postfix.py, whose review white-outs
# ("stray fragment near the finish") otherwise erased the finish corners and the shoulder
import tempfile, hashlib
_kp = os.path.join(tempfile.gettempdir(), "fvkeep_" + hashlib.md5(os.path.abspath(fpath).encode()).hexdigest() + ".png")
try:
    if os.path.exists(_kp): os.remove(_kp)
    _hv = outline_mask()        # every vector sheet (BOT1032: postfix's own part edge ran along the 9.790
    if _hv.any():               # dimension line, so an artwork box erased the left shoulder taper)
        _mi = Image.fromarray((_hv * 255).astype(np.uint8))          # same trim and turn as the image
        if TRIMBOX: _mi = _mi.crop(TRIMBOX[0])
        if a.rot: _mi = _mi.rotate(-a.rot, expand=True, fillcolor=0)
        if _mi.size == img.size: _mi.save(_kp); report["part_mask"] = True
        else: report["part_mask_size"] = [list(_mi.size), list(img.size)]
except Exception as e_:
    report["part_mask_error"] = str(e_)[:200]
report["front"] = img.size

# ---------- Outline ----------
if not a.nooutline:
    src = fitz.open(a.pdf); p = src[a.page - 1]; cl = clip * p.derotation_matrix
    paths = [d for d in p.get_drawings() if (d["rect"] + (-1,-1,1,1)).intersects(cl) and d["type"] in ("s","fs") and d.get("width")]
    # coloured overlays (highlight circles, blue leader lines) are not the part: when the part is
    # drawn in black/grey, leave coloured paths out of the outline (8oz Boston Round: navy circle)
    def colourful(d):
        for c in (d.get("color"), d.get("fill")):
            if c and len(c) == 3 and max(c) - min(c) > 0.25: return True
        return False
    neutral = [d for d in paths if not colourful(d)]
    if sum(len(d["items"]) for d in neutral) >= 20: paths = neutral
    w = collections.Counter()
    for d in paths: w[round(d["width"], 2)] += len(d["items"])
    common = [x for x, n in w.items() if n >= 20]
    if not common:
        report["outline"] = "FAIL: no vector geometry (scan/raster)"
    else:
        minw = max(common); total = sum(w.values()); kept = sum(n for x, n in w.items() if x >= minw - 0.01)
        arrow = kept > 0.9 * total
        heads = [d["rect"] + (-2,-2,2,2) for d in p.get_drawings() if d["type"] == "f" and (d["rect"] + (-1,-1,1,1)).intersects(cl) and d["rect"].width < 15 and d["rect"].height < 15]
        def th(d):
            for it in d["items"]:
                if it[0] != "l": return False
                if any(h.contains(it[1]) or h.contains(it[2]) for h in heads): return True
            return False
        def shapes_for(wmin):
          sel = [d for d in paths if round(d["width"], 2) >= wmin - 0.01 and not (arrow and th(d))]
          nd = fitz.open(); q = nd.new_page(width=p.mediabox.width, height=p.mediabox.height); sh = q.new_shape()
          _k = lambda p0, p1: (round(p0.x, 2), round(p0.y, 2), round(p1.x, 2), round(p1.y, 2))
          gone_ = {_k(s_[0], s_[1]) for s_ in csegs}           # detail rings / arrows removed above
          for d in sel:
              for it in d["items"]:
                  if it[0] == "l" and _k(it[1], it[2]) in gone_: continue
                  if it[0] == "c" and _k(it[1], it[4]) in gone_: continue
                  if it[0] == "l": sh.draw_line(it[1], it[2])
                  elif it[0] == "c": sh.draw_bezier(it[1], it[2], it[3], it[4])
                  elif it[0] == "re": sh.draw_rect(it[1])
                  elif it[0] == "qu": sh.draw_quad(it[1])
              sh.finish(width=d["width"], color=(0,0,0), closePath=d.get("closePath", False))
          sh.commit(); q.set_rotation(p.rotation)
          pix = q.get_pixmap(dpi=DPI, clip=clip, colorspace=fitz.csGRAY, annots=False)
          g = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width).copy()
          if a.white:   # same white boxes apply to outline input - but, as for the front view, never
              # on the part's own edge (6oz OCS cylinder: narrow boxes over the detail-ring arcs also
              # covered the sloped sides of the shoulder flare, so the finish came out cut off the body)
              from protect import part_edge
              keep_ = part_edge(g); wm_ = np.zeros(g.shape, bool)
              for b in a.white.split(";"):
                  x0, y0, x1, y1 = map(float, b.split(","))
                  wm_[max(0,int((y0-clip.y0)*S)):max(0,int((y1-clip.y0)*S)), max(0,int((x0-clip.x0)*S)):max(0,int((x1-clip.x0)*S))] = True
              g[wm_ & ~keep_] = 255
          ink0 = (g < 128).astype(np.uint8) * 255
          ok = False
          for kc in (5, 11, 21, 31):
              ink = cv2.morphologyEx(ink0, cv2.MORPH_CLOSE, np.ones((kc, kc), np.uint8))
              pad = cv2.copyMakeBorder(ink, 2,2,2,2, cv2.BORDER_CONSTANT, 0); ff = pad.copy()
              cv2.floodFill(ff, np.zeros((pad.shape[0]+2, pad.shape[1]+2), np.uint8), (0, 0), 255)
              body = cv2.bitwise_not(ff)[2:-2, 2:-2] | ink
              body = cv2.morphologyEx(body, cv2.MORPH_OPEN, np.ones((9, 9), np.uint8))
              cnts, _ = cv2.findContours(body, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
              if cnts and max(cv2.contourArea(c) for c in cnts) > 0.05 * ink.size: ok = True; break
          return ok, cnts if ok else [], g, kc, (ink.size if ok else 1)
        ok, cnts, g, kc, isz = shapes_for(minw)
        ink = np.zeros((1, max(1, isz)), np.uint8)
        if not ok:
            report["outline"] = "FAIL: no closed shape"
        else:
            big = max(cv2.contourArea(c) for c in cnts)
            cnts = [c for c in cnts if cv2.contourArea(c) > 0.02 * big]
            # a shape cut by the crop edge is a piece of a neighbouring view (the bottom of a top view
            # circle above the jar), not part of this one: only the biggest shape may touch an edge
            Hh, Ww = g.shape; mx = max(cnts, key=cv2.contourArea)
            def at_edge(c):
                x_, y_, w_, h_ = cv2.boundingRect(c)
                return x_ <= 3 or y_ <= 3 or x_ + w_ >= Ww - 3 or y_ + h_ >= Hh - 3
            dropped = [c for c in cnts if c is not mx and at_edge(c)]
            if dropped:
                cnts = [c for c in cnts if c is mx or not at_edge(c)]; report["outline_dropped_edge_shapes"] = len(dropped)
            # straight walls stay straight: marks drawn against a wall in the outline weight (BOT1032 embossed
            # graduation scale and logo) left small jogs. A point moves onto the line only when the contour on
            # both sides of it (16-60 px away) lies within 1.5 px of one straight line (80% of it: other bumps) and the point is 1.5-10 px
            # off it: a bump on a truly straight wall. Curves, corners and threads fail the flank test.
            def straighten(c, W_=60, C_=15):
                pts = c[:, 0, :].astype(float); n = len(pts)
                if n < 4 * W_: return c
                out_ = pts.copy(); idx = np.arange(-W_, W_ + 1); fl = np.abs(idx) > C_
                for i in range(n):
                    nb = pts[(i + idx) % n]; f_ = nb[fl]; m_ = np.median(f_, 0)
                    u, sv, vt = np.linalg.svd(f_ - m_, full_matrices=False); nrm = vt[1]
                    inl = np.abs((f_ - m_) @ nrm) < 1.5
                    if inl.sum() < 0.5 * len(f_): continue
                    f2 = f_[inl]; m_ = f2.mean(0)                  # refit on the points on the line
                    u, sv, vt = np.linalg.svd(f2 - m_, full_matrices=False); nrm = vt[1]
                    if (np.abs((f_ - m_) @ nrm) < 1.5).mean() < 0.8: continue   # other bumps may sit in the flanks
                    r_ = (pts[i] - m_) @ nrm
                    if 1.5 <= abs(r_) < 10: out_[i] = pts[i] - r_ * nrm
                return np.round(out_).astype(np.int32).reshape(-1, 1, 2)
            cnts = [straighten(c_) for c_ in cnts]
            canvas = np.full_like(g, 255)
            cv2.drawContours(canvas, cnts, -1, 0, thickness=6, lineType=cv2.LINE_AA)
            ys, xs = np.where(canvas < 128); mg = 40
            canvas = canvas[max(0, ys.min()-mg):ys.max()+mg, max(0, xs.min()-mg):xs.max()+mg]
            out = Image.fromarray(canvas)
            if a.rot: out = out.rotate(-a.rot, expand=True, fillcolor=255)
            out.save(os.path.join(a.odir, base + " - Outline.jpg"), quality=92)
            report["outline"] = f"ok close={kc} arrow={arrow} width={minw} fill={big/ink.size:.2f}"
print(json.dumps(report, ensure_ascii=False))
