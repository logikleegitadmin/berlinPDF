"""Automatic outline from a Front View image (no vectors needed: scans, shaded renders).

usage: rasteroutline.py front.jpg outline.jpg [--roi x0,y0,x1,y1] [--blank "x0,y0,x1,y1;..."]
                         [--thr 170] [--overlay ov.jpg]
--roi / --blank are FRACTIONS of the image. --roi keeps only the part (drops dimension text
around it); --blank whitens areas inside the ROI (e.g. a neighbouring 3D render).

Method: ink -> close gaps -> fill from outside -> opening (drops thin dimension/extension
lines) -> largest blob -> outer contour, 6 px line, 40 px margin.
Tries several thresholds; faint drawings often need --thr 230-250.
Exit code 1 = no closed shape found (fall back to the Claude-guided trace).
"""
import argparse, sys
import cv2
import numpy as np

ap = argparse.ArgumentParser()
ap.add_argument("src"); ap.add_argument("dst")
ap.add_argument("--roi", default=""); ap.add_argument("--blank", default="")
ap.add_argument("--thr", type=int, default=0); ap.add_argument("--overlay", default="")
a = ap.parse_args()

im = cv2.imread(a.src, cv2.IMREAD_GRAYSCALE); H, W = im.shape
frac = lambda s: [float(v) for v in s.split(",")]
x0, y0, x1, y1 = (0, 0, 1, 1) if not a.roi else frac(a.roi)
X0, Y0, X1, Y1 = int(x0 * W), int(y0 * H), int(x1 * W), int(y1 * H)
work = np.full_like(im, 255); work[Y0:Y1, X0:X1] = im[Y0:Y1, X0:X1]
for t in [t for t in a.blank.split(";") if t.strip()]:
    b = frac(t); work[int(b[1] * H):int(b[3] * H), int(b[0] * W):int(b[2] * W)] = 255
area = (X1 - X0) * (Y1 - Y0)

def find(solid):
    """line pass (solid=False): the white area enclosed by outline lines (line drawings, scans).
    solid pass: everything the outside cannot reach, ink included (a shaded 3D render is solid grey;
    lines drawn across the part, such as a level line over a scanned bottle, do not split it)."""
    # solid pass: pale levels first, so faint scan walls have no gaps the outside could leak through
    for thr in ([a.thr] if a.thr else ([240, 210, 170] if solid else [170, 210, 240])):
        ink = (work < thr).astype(np.uint8) * 255
        for kc in (5, 9, 15, 21):
            k = cv2.morphologyEx(ink, cv2.MORPH_CLOSE, np.ones((kc, kc), np.uint8))
            pad = cv2.copyMakeBorder(k, 2, 2, 2, 2, cv2.BORDER_CONSTANT, 0); ff = pad.copy()
            cv2.floodFill(ff, np.zeros((pad.shape[0] + 2, pad.shape[1] + 2), np.uint8), (0, 0), 128 if solid else 255)
            body = (((ff != 128) * 255).astype(np.uint8) if solid else cv2.bitwise_not(ff))[2:-2, 2:-2]
            o = max(9, int(min(Y1 - Y0, X1 - X0) * 0.03))
            body = cv2.morphologyEx(body, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (o, o)))
            n, lab, st, _ = cv2.connectedComponentsWithStats(body)
            if n > 1:
                j = 1 + int(np.argmax(st[1:, 4]))
                tall = st[j, 3] >= 0.6 * (Y1 - Y0) or st[j, 2] >= 0.6 * (X1 - X0)
                # a slim part (a brush on a cap, a dropper) fills little of its box but spans most of it
                if st[j, 4] > (0.25 if a.roi else 0.08) * area or (solid and a.roi and tall and st[j, 4] > 0.06 * area):
                    return (lab == j).astype(np.uint8) * 255
    return None

best = find(False)
if a.roi:
    sol = find(True)
    if sol is not None:
        sb = cv2.boundingRect(sol); frame = sb[2] >= 0.97 * (X1 - X0) and sb[3] >= 0.97 * (Y1 - Y0)
        # the line pass found only a piece of the part (a line splits it), or nothing: take the solid shape,
        # unless that just fills the whole region (a frame or dimension box around it)
        if not frame and (best is None or best.sum() < 0.75 * sol.sum()):
            best = sol; print("solid shape")
if best is None:
    print("FAIL"); sys.exit(1)

best = cv2.dilate(best, np.ones((3, 3), np.uint8))
cn, _ = cv2.findContours(best, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
c = cv2.approxPolyDP(max(cn, key=cv2.contourArea), 1.5, True)
if a.overlay:
    ov = cv2.cvtColor(im, cv2.COLOR_GRAY2BGR); ov = (255 - (255 - ov) * 0.35).astype(np.uint8)
    cv2.drawContours(ov, [c], -1, (0, 0, 255), max(4, max(H, W) // 300)); cv2.imwrite(a.overlay, ov)
cv = np.full((H, W), 255, np.uint8); cv2.drawContours(cv, [c], -1, 0, thickness=6, lineType=cv2.LINE_AA)
ys, xs = np.where(cv < 128); m = 40
cv = cv[max(0, ys.min() - m):ys.max() + m, max(0, xs.min() - m):xs.max() + m]
cv2.imwrite(a.dst, cv, [cv2.IMWRITE_JPEG_QUALITY, 92]); print("ok")
