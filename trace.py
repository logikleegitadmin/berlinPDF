"""Hand-guided (Claude-guided) outline from a list of points.

usage: trace.py front.jpg outline.jpg overlay.jpg "pts" [--axis X]
  pts  : 'x,y x,y c:x,y x,y ...' in pixels of the Front View scaled so its longest side is
         1400 px (the gridded image Claude was shown). 'c:' = quadratic curve control point
         between its neighbours. '|' starts a second polygon (e.g. a dip tube drawn apart).
  --axis X : the points are the RIGHT HALF only, from the top centre clockwise to the
         bottom centre; they are mirrored about x = X. Symmetric bottles and caps are traced
         this way: half the points, and both sides come out identical.
Writes the outline (6 px line, 40 px margin, original resolution) and a red overlay for checking.
"""
import argparse
import cv2
import numpy as np

ap = argparse.ArgumentParser()
ap.add_argument("front"); ap.add_argument("outline"); ap.add_argument("overlay"); ap.add_argument("pts")
ap.add_argument("--axis", type=float, default=None)
a = ap.parse_args()

im = cv2.imread(a.front); H, W = im.shape[:2]
f = 1.0 / (min(1400, max(H, W)) / max(H, W))         # trace pixels -> original pixels

def parse(tokens):
    seq = []
    for t in tokens:
        c = t.startswith("c:"); x, y = map(float, t[2:].split(",") if c else t.split(","))
        seq.append(("c" if c else "p", (x, y)))
    return seq

def mirror(seq, ax):
    return seq + [(k, (2 * ax - x, y)) for k, (x, y) in reversed(seq)]

def expand(seq):
    out = []
    for i, (k, p) in enumerate(seq):
        if k == "p": out.append(p); continue
        p0 = np.array(out[-1]); p1 = np.array(seq[(i + 1) % len(seq)][1]); pc = np.array(p)
        for t in np.linspace(0, 1, 16)[1:-1]:
            out.append(tuple((1 - t) ** 2 * p0 + 2 * (1 - t) * t * pc + t ** 2 * p1))
    return np.array(out) * f

polys = []
for part in a.pts.split("|"):
    seq = parse(part.split())
    if a.axis is not None: seq = mirror(seq, a.axis)
    polys.append(expand(seq).astype(np.int32))

cv = np.full((H, W), 255, np.uint8)
cv2.polylines(cv, polys, True, 0, 6, cv2.LINE_AA)
ys, xs = np.where(cv < 128); m = 40
cv2.imwrite(a.outline, cv[max(0, ys.min() - m):ys.max() + m, max(0, xs.min() - m):xs.max() + m],
            [cv2.IMWRITE_JPEG_QUALITY, 92])
ov = (255 - (255 - im) * 0.35).astype(np.uint8)
cv2.polylines(ov, polys, True, (0, 0, 255), max(3, max(H, W) // 400), cv2.LINE_AA)
s = 1400 / max(H, W)
cv2.imwrite(a.overlay, cv2.resize(ov, None, fx=s, fy=s) if s < 1 else ov, [cv2.IMWRITE_JPEG_QUALITY, 85])
print("ok", sum(len(p) for p in polys))
