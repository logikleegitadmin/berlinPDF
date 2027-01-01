"""Image-space fixes on a finished Front View JPG (in place).

usage: postfix.py front.jpg [--rects "x0,y0,x1,y1;..."] [--lines "x0,y0,x1,y1;..."]
                            [--decolor] [--darken GAMMA] [--trim]
All coordinates are FRACTIONS (0-1) of the image width/height, so they do not depend on image size.

  --rects    white-out rectangles (leftover titles, callouts, logos, pieces of 3D renders)
  --lines    white-out thick lines (diagonal leader lines without a value; a rectangle would
             cut the part)
  --decolor  remove strongly coloured pixels (coloured watermarks, highlight fills, red markers)
  --darken   gamma > 1 darkens faint scans (3-4 for very light scans, 1.6 for slightly grey CAD)
  --trim     re-crop to the ink with a 40 px margin
"""
import argparse
import cv2
import numpy as np

ap = argparse.ArgumentParser()
ap.add_argument("img"); ap.add_argument("--rects", default=""); ap.add_argument("--lines", default="")
ap.add_argument("--decolor", action="store_true"); ap.add_argument("--autodecolor", action="store_true"); ap.add_argument("--art", default=""); ap.add_argument("--darken", type=float, default=0)
ap.add_argument("--trim", action="store_true"); ap.add_argument("--deskew", action="store_true")
a = ap.parse_args()

im = cv2.imread(a.img); H, W = im.shape[:2]
import os, sys; sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from protect import part_edge
KEEP = part_edge(cv2.cvtColor(im, cv2.COLOR_BGR2GRAY))   # the part's outline is never erased
before = im.copy()
boxes = lambda s: [list(map(float, t.split(","))) for t in s.split(";") if t.strip()]

for x0, y0, x1, y1 in boxes(a.rects):
    im[max(0, int(y0 * H)):int(y1 * H), max(0, int(x0 * W)):int(x1 * W)] = 255

lw = max(6, int(max(H, W) / 250))
for x0, y0, x1, y1 in boxes(a.lines):
    cv2.line(im, (int(x0 * W), int(y0 * H)), (int(x1 * W), int(y1 * H)), (255, 255, 255), lw)

ART_DROP = np.zeros((H, W), bool)
if a.art:
    # decoration artwork drawn inside the part (holiday jars): clear each box, but keep long straight
    # horizontal/vertical lines running through it (the part outline or label panel, if the box
    # touches them). Pictures and lettering are made of short strokes and go.
    g = cv2.cvtColor(im, cv2.COLOR_BGR2GRAY); ink = (g < 200).astype(np.uint8)
    sat_all = im.max(2).astype(int) - im.min(2).astype(int)
    for x0, y0, x1, y1 in boxes(a.art):
        X0, Y0, X1, Y1 = int(x0 * W), int(y0 * H), int(x1 * W), int(y1 * H)
        sub = ink[Y0:Y1, X0:X1]
        if sub.size == 0: continue
        # a solid coloured fill (navy highlight disk around the neck on Classic Containers sheets) is
        # not artwork: colour removal clears it and keeps the part's lines drawn inside it
        fill = ((sat_all[Y0:Y1, X0:X1] > 40) & (im[Y0:Y1, X0:X1].min(2) < 140)).astype(np.uint8)
        fill = cv2.morphologyEx(fill, cv2.MORPH_OPEN, np.ones((9, 9), np.uint8))
        if fill.mean() > 0.2:
            a.decolor = True; continue
        lh = max(15, int(0.3 * (X1 - X0))); lv = max(15, int(0.3 * (Y1 - Y0)))
        keep = cv2.morphologyEx(sub, cv2.MORPH_OPEN, np.ones((1, lh), np.uint8)) | \
               cv2.morphologyEx(sub, cv2.MORPH_OPEN, np.ones((lv, 1), np.uint8))
        solid = cv2.dilate(cv2.erode(sub, np.ones((7, 7), np.uint8)), np.ones((11, 11), np.uint8))
        keep = (cv2.dilate(keep & (1 - solid), np.ones((3, 3), np.uint8)) > 0)   # thin lines only, not filled shapes
        # ...but a very long thin line is the part's wall even where solid marks touch it (BOT1032: embossed
        # graduation numbers along the left wall took the wall with them). Thin = not wider than 9 px.
        # Where the marks merge with the wall into a wide band, keep a 3 px line through the band's middle.
        def _centre(m, axis):
            out = np.zeros_like(m)
            if axis == 0:                       # vertical runs: per row, the middle of each run
                for y in range(m.shape[0]):
                    xs = np.flatnonzero(m[y])
                    if xs.size:
                        for run in np.split(xs, np.flatnonzero(np.diff(xs) > 1) + 1):
                            c = int(run.mean()); out[y, max(0, c - 1):c + 2] = 1
            else:
                out = _centre(m.T, 0).T
            return out
        vl = cv2.morphologyEx(sub, cv2.MORPH_OPEN, np.ones((max(40, int(0.6 * (Y1 - Y0))), 1), np.uint8))
        hl = cv2.morphologyEx(sub, cv2.MORPH_OPEN, np.ones((1, max(40, int(0.6 * (X1 - X0)))), np.uint8))
        wide_v = cv2.morphologyEx(vl, cv2.MORPH_OPEN, np.ones((1, 11), np.uint8))
        wide_h = cv2.morphologyEx(hl, cv2.MORPH_OPEN, np.ones((11, 1), np.uint8))
        keep |= cv2.dilate((vl & (1 - wide_v)) | (hl & (1 - wide_h)), np.ones((3, 3), np.uint8)) > 0
        if wide_v.any(): keep |= _centre(cv2.dilate(wide_v, np.ones((1, 11), np.uint8)) & vl, 0) > 0
        if wide_h.any(): keep |= _centre(cv2.dilate(wide_h, np.ones((11, 1), np.uint8)) & hl, 1) > 0
        # a kept line must run on to the box edge: the part's wall / panel line passes through the box,
        # the artwork's own straight lines (the tree's trunk and centre line) end inside it
        # Horizontal and vertical lines are tested on their own: a tick or embossed mark joined to the wall
        # touched the box edge only through the wall (BOT1032: graduation ticks along the walls stayed)
        _hm = cv2.dilate(cv2.morphologyEx(sub, cv2.MORPH_OPEN, np.ones((1, lh), np.uint8)) | hl, np.ones((3, 3), np.uint8)) > 0
        _vm = cv2.dilate(cv2.morphologyEx(sub, cv2.MORPH_OPEN, np.ones((lv, 1), np.uint8)) | vl, np.ones((3, 3), np.uint8)) > 0
        _kh = keep & _hm & ~_vm
        bh, bw = keep.shape; m_ = 4
        out_k = np.zeros_like(keep)
        for part_ in (_kh, keep & ~_kh):
            n_k, lab_k, st_k, _ = cv2.connectedComponentsWithStats(part_.astype(np.uint8), connectivity=8)
            for j in range(1, n_k):
                x_, y_, w_, h_, _ = st_k[j]
                if x_ <= m_ or y_ <= m_ or x_ + w_ >= bw - m_ or y_ + h_ >= bh - m_: out_k |= lab_k == j
        keep = out_k
        # a straight wall running through the box: strokes hugging it (a logo drawn against the wall, BOT1032
        # right side) are not the wall - keep only the wall's own width along a fitted straight line
        n_v, lab_v, st_v, _ = cv2.connectedComponentsWithStats(vl.astype(np.uint8), connectivity=8)
        for j in range(1, n_v):
            if st_v[j, 3] < 0.6 * bh: continue
            ys_, xs_ = np.nonzero(lab_v == j)
            A_ = np.polyfit(ys_, xs_, 1)
            res = xs_ - np.polyval(A_, ys_)
            if np.abs(res).max() > 6: A_ = np.polyfit(ys_[np.abs(res) < 4], xs_[np.abs(res) < 4], 1) if (np.abs(res) < 4).sum() > 10 else A_
            rows = np.arange(bh); cx = np.polyval(A_, rows)
            yy, xx = np.nonzero(keep & ~_kh)
            # the wall's width as kept (the raw band also holds the marks merged with it)
            near_ = np.abs(xx - cx[yy]) <= 15
            wid = np.median(np.bincount(yy[near_], minlength=bh)[np.unique(yy[near_])]) if near_.any() else 3
            hw = max(2.0, wid / 2 + 1.5)
            d_ = np.abs(xx - cx[yy])
            drop = (d_ > hw) & (d_ <= hw + 12)
            keep[yy[drop], xx[drop]] = False
            # ...and the part-edge restore below must not bring that zone back either
            gx = np.arange(bw)[None, :]; dz = np.abs(gx - cx[:, None])
            ART_DROP[Y0:Y0 + bh, X0:X0 + bw] |= (dz > hw) & (dz <= hw + 12)
        region = im[Y0:Y1, X0:X1]; region[~keep] = 255

# an erase on a shaded render (B2581F: grey glass jar) left white holes: where the area around a
# whitened spot is mostly shaded, not paper, refill the spot from its surroundings instead
_er = ((im.min(2) == 255) & (before.min(2) < 250)).astype(np.uint8)
if _er.any():
    _er = cv2.morphologyEx(_er, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    _g = cv2.cvtColor(before, cv2.COLOR_BGR2GRAY); _fill = np.zeros_like(_er)
    _n, _lab, _st, _ = cv2.connectedComponentsWithStats(_er)
    for _k in range(1, _n):
        x_, y_, w_, h_, _ = _st[_k]; m_ = 12
        sl = (slice(max(0, y_ - m_), y_ + h_ + m_), slice(max(0, x_ - m_), x_ + w_ + m_))
        comp = (_lab[sl] == _k).astype(np.uint8)
        ring = (cv2.dilate(comp, np.ones((15, 15), np.uint8)) > 0) & (_er[sl] == 0)
        if ring.sum() and ((_g[sl][ring] < 235) & (_g[sl][ring] > 60)).mean() > 0.5:   # shaded (mid-grey) surroundings, not black ink
            _fill[sl][comp > 0] = 1
    if _fill.any():
        # the shaded part's silhouette (before erasing): refill only inside it, from its own pixels, so
        # paper white does not bleed in; then redraw its edge where an erase box crossed it
        sh = cv2.morphologyEx((_g < 235).astype(np.uint8), cv2.MORPH_OPEN, np.ones((9, 9), np.uint8))
        sh = cv2.morphologyEx(sh, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
        _n2, _l2, _s2, _ = cv2.connectedComponentsWithStats(sh)
        part = np.zeros_like(sh)
        for _k in range(1, _n2):
            if (_fill & (_l2 == _k)).any(): part |= (_l2 == _k).astype(np.uint8)
        hole = (_fill & part).astype(np.uint8)
        src_mask = (hole | (1 - part)).astype(np.uint8) * 255        # paper is not a source
        filled = cv2.inpaint(im, src_mask, 7, cv2.INPAINT_TELEA)
        im[hole > 0] = filled[hole > 0]
        edge = (part - cv2.erode(part, np.ones((5, 5), np.uint8))) & cv2.dilate(_fill, np.ones((9, 9), np.uint8))
        im[edge > 0] = 40
        print(f"refilled {int(hole.sum())} px on a shaded part")
# the "part" found lies wholly inside an artwork box: it is the artwork (a bold black tree on a pale jar,
# Holiday cube jar), not the part's outline - do not restore it
if a.art and KEEP.any():
    ky_, kx_ = np.nonzero(KEEP)
    for x0, y0, x1, y1 in boxes(a.art):
        x0, y0, x1, y1 = max(0, x0 - 0.02), max(0, y0 - 0.02), min(1, x1 + 0.02), min(1, y1 + 0.02)
        if kx_.min() >= x0 * W and kx_.max() <= x1 * W and ky_.min() >= y0 * H and ky_.max() <= y1 * H:
            KEEP = np.zeros_like(KEEP); print("part edge found was the artwork: not restored"); break
# part-line mask from make2.py (sheets drawn in one line weight, 296893): the joined chains of the part
import tempfile, hashlib
_kp = os.path.join(tempfile.gettempdir(), "fvkeep_" + hashlib.md5(os.path.abspath(a.img).encode()).hexdigest() + ".png")
if os.path.exists(_kp):
    _vm = cv2.imread(_kp, cv2.IMREAD_GRAYSCALE)
    if _vm is not None and _vm.shape == KEEP.shape:
        KEEP = KEEP | ((_vm > 127) & (cv2.cvtColor(before, cv2.COLOR_BGR2GRAY) < 200))
KEEP = KEEP & ~ART_DROP
im[KEEP] = before[KEEP]                              # undo any erase on the part outline

if a.autodecolor and not a.decolor:
    # Review 1.0: highlight circles, APPROVED stamps and magenta centre lines stayed because the
    # review did not always flag them. Remove colour whenever the part itself is drawn in
    # black/grey and coloured pixels are present (coloured CAD sheets, where the part is coloured,
    # are left alone).
    sat = im.max(2).astype(int) - im.min(2).astype(int)
    col = sat > 40
    g2 = cv2.cvtColor(im, cv2.COLOR_BGR2GRAY); g2[col] = 255
    a.decolor = col.mean() > 0.0005 and part_edge(g2).sum() > 0.002 * H * W   # part still there without colour
    if a.decolor:
        # a coloured 3D render of the part (5096/24/F: green glass with a grey label band, so the band and
        # cap still look like a grey part): a big SOLID coloured area, unlike rings, centre lines and stamps
        # thick colour survives an erosion; rings, centre lines and stamp lettering do not
        k_ = max(15, int(min(H, W) * 0.012)) | 1
        solid_ = cv2.erode(col.astype(np.uint8), np.ones((k_, k_), np.uint8)).mean()
        if solid_ > 0.015:
            a.decolor = False; print(f"coloured render ({solid_:.1%} solid colour): colour kept")

def dimension_colour_mask(img):
    """Coloured ink that is the sheet's DIMENSION colour (e.g. blue dims on VPET scans): a hue whose
    pixels form many glyph-like blobs (digits, ±) is text, not a highlight circle or centre line.
    Returns the pixels of those hues (with their lines), which colour removal must keep."""
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    sat = img.max(2).astype(int) - img.min(2).astype(int)
    col = (sat > 40) & (img.min(2) < 230)
    if col.mean() < 0.0002: return np.zeros(col.shape, bool)
    Hh = img.shape[0]; keep = np.zeros(col.shape, bool)
    hue = hsv[..., 0].astype(int)                                    # 0..179
    for h0 in range(0, 180, 15):
        hm = col & (((hue - h0) % 180) < 15)
        if hm.sum() < 200: continue
        n, lab, st, _ = cv2.connectedComponentsWithStats(hm.astype(np.uint8), connectivity=8)
        areas = []
        for j in range(1, n):
            x, y, w, h, ar = st[j]
            # digits are thin strokes (fill 15-65% of their box); dashes and dots are solid blocks
            if not (0.006 * Hh <= h <= 0.05 * Hh and 0.15 <= w / max(h, 1) <= 1.5 and 0.15 * w * h <= ar <= 0.65 * w * h):
                continue
            ys, xs = np.nonzero(lab[y:y + h, x:x + w] == j)
            (_, _), (rw, rh), _ = cv2.minAreaRect(np.column_stack([xs, ys]).astype(np.float32))
            if max(rw, rh) / max(1.0, min(rw, rh)) > 2.8: continue      # slanted dash of a dashed line
            areas.append(ar)
        # digits differ in size; the dashes/dots of one dashed line are all alike
        if len(areas) >= 6 and np.std(areas) / max(1.0, np.mean(areas)) > 0.12: keep |= hm
    return cv2.dilate(keep.astype(np.uint8), np.ones((3, 3), np.uint8)) > 0

if a.decolor:
    DIMCOL = dimension_colour_mask(im); before_dc = im.copy()   # restored after colour removal
    # a coloured render (solid colour areas) stays even when colour removal was asked for: only its
    # solid areas are restored, thin coloured marks (rings, stamps, centre lines) still go
    # (PF-0011: a review's "coloured marks" whitened patches of the blue preform)
    _sat = im.max(2).astype(int) - im.min(2).astype(int); _col = (_sat > 25).astype(np.uint8)
    _k = max(15, int(min(H, W) * 0.012)) | 1
    _solid = cv2.morphologyEx(_col, cv2.MORPH_OPEN, np.ones((_k, _k), np.uint8))
    if _solid.mean() > 0.015:
        _sm = cv2.dilate(_solid, np.ones((7, 7), np.uint8)) > 0
        DIMCOL = (DIMCOL | _sm) if DIMCOL is not None else _sm
        print(f"coloured render ({_solid.mean():.1%} solid colour): its colour is kept")
    # white lines drawn on a dark coloured fill (navy neck-detail disks): turn them black first,
    # otherwise they vanish when the fill is whitened
    sat0 = im.max(2).astype(int) - im.min(2).astype(int)
    darkfill = ((sat0 > 40) & (im.min(2) < 140)).astype(np.uint8)
    darkfill = cv2.morphologyEx(darkfill, cv2.MORPH_OPEN, np.ones((9, 9), np.uint8))
    dfc = cv2.morphologyEx(darkfill, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8)) * 255
    pad = cv2.copyMakeBorder(dfc, 1, 1, 1, 1, cv2.BORDER_CONSTANT, 0)
    cv2.floodFill(pad, np.zeros((pad.shape[0] + 2, pad.shape[1] + 2), np.uint8), (0, 0), 255)
    enclosed = (cv2.bitwise_not(pad)[1:-1, 1:-1] > 0)          # white areas fully inside the fill
    holes = enclosed & (darkfill == 0) & (im.min(2) > 150) & (sat0 < 40)
    if darkfill.sum() > 0.001 * H * W:
        im[holes] = 0
        ring = (cv2.dilate(darkfill, np.ones((7, 7), np.uint8)) > 0) & (darkfill == 0) & ~holes & ~enclosed
        im[ring & (im.min(2) > 60)] = 255                    # anti-aliased rim of the fill
    # coloured overlays (highlight circles, blue leader lines, watermarks) -> white; then repair
    # the part's own lines where a coloured line was drawn across them (closing restricted to
    # the removed pixels, so nothing else is thickened)
    sat = im.max(2).astype(int) - im.min(2).astype(int)
    removed = sat > 40
    im[removed] = 255
    dark = (im.min(2) < 128).astype(np.uint8)
    k = max(15, int(max(H, W) / 60)) | 1                 # gap length a crossing line can leave
    fill = np.zeros_like(dark, bool)
    for ang in range(0, 180, 15):                       # bridge along the line's own direction only
        ker = np.zeros((k, k), np.uint8); c = k // 2; t = np.deg2rad(ang)
        dx, dy = int(round(c * np.cos(t))), int(round(c * np.sin(t)))
        cv2.line(ker, (c - dx, c - dy), (c + dx, c + dy), 1, 1)
        closed = cv2.morphologyEx(dark, cv2.MORPH_CLOSE, ker)
        fill |= (closed > 0) & removed & (dark == 0)
    fill = fill.astype(np.uint8)                        # keep only thin bridges, not filled corners
    n, lab = cv2.connectedComponents(fill)
    thick = cv2.erode(fill, np.ones((7, 7), np.uint8)) > 0
    bad = np.unique(lab[thick]); fill[np.isin(lab, bad[bad > 0])] = 0
    im[fill > 0] = 40
    im[DIMCOL] = before_dc[DIMCOL]                     # coloured DIMENSIONS stay

if a.darken:
    g = cv2.cvtColor(im, cv2.COLOR_BGR2GRAY)
    g[g > 200] = 255                                   # faint background grids go first
    lut = np.array([min(255, int(255 * (v / 255) ** a.darken)) for v in range(256)], np.uint8)
    g = cv2.LUT(g, lut); g[g > 235] = 255
    im = cv2.cvtColor(g, cv2.COLOR_GRAY2BGR)

def skew_angle(img):
    """Tilt of a scanned drawing in degrees: weighted median angle of long straight lines that are
    within 8 deg of horizontal or vertical. 0 when there is no clear evidence."""
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    ink = (g < 160).astype(np.uint8) * 255
    L = int(0.12 * max(g.shape))
    segs = cv2.HoughLinesP(ink, 1, np.pi / 1440, threshold=max(60, L // 2), minLineLength=L, maxLineGap=6)
    if segs is None: return 0.0
    angs, wts = [], []
    for x0, y0, x1, y1 in np.asarray(segs).reshape(-1, 4):
        ang = np.degrees(np.arctan2(y1 - y0, x1 - x0))
        ang = (ang + 45) % 90 - 45                      # deviation from the nearest axis
        if abs(ang) <= 8: angs.append(ang); wts.append(np.hypot(x1 - x0, y1 - y0))
    if len(angs) < 3: return 0.0
    o = np.argsort(angs); c = np.cumsum(np.array(wts)[o])
    med = float(np.array(angs)[o][np.searchsorted(c, c[-1] / 2)])
    near = np.abs(np.array(angs) - med) < 0.6
    if np.array(wts)[near].sum() < 0.6 * sum(wts): return 0.0   # lines disagree: not a tilt
    return med

if a.deskew:
    ang = skew_angle(im)
    if 0.25 <= abs(ang) <= 8:                            # tilted scan: rotate straight, white corners
        Hh, Ww = im.shape[:2]
        M = cv2.getRotationMatrix2D((Ww / 2, Hh / 2), ang, 1.0)
        cos, sin = abs(M[0, 0]), abs(M[0, 1])
        nW, nH = int(Hh * sin + Ww * cos), int(Hh * cos + Ww * sin)
        M[0, 2] += nW / 2 - Ww / 2; M[1, 2] += nH / 2 - Hh / 2
        im = cv2.warpAffine(im, M, (nW, nH), flags=cv2.INTER_CUBIC, borderValue=(255, 255, 255))
        H, W = im.shape[:2]
        print(f"deskew {ang:.2f} deg")

if a.trim:
    ys, xs = np.where(im.min(2) < 200)
    if len(xs):
        m = 40; im = im[max(0, ys.min() - m):ys.max() + m, max(0, xs.min() - m):xs.max() + m]

cv2.imwrite(a.img, im, [cv2.IMWRITE_JPEG_QUALITY, 92])
print("ok")
