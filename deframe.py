"""Remove sheet frame lines: long straight H and V lines in the outer band that meet at a corner (L or box shapes)."""
import sys, os, numpy as np, cv2
from PIL import Image
def segs(mask, horiz):
    n, lab, st, _ = cv2.connectedComponentsWithStats(mask, 8); out = []
    for k in range(1, n):
        x, y, w, h, _ = st[k]; out.append((k, x, y, x+w, y+h))
    return lab, out
def deframe(img, band=0.08, frac=0.6, tol=18, full=0.88, edge=70):
    a = np.asarray(img.convert('RGB')).copy(); g = cv2.cvtColor(a, cv2.COLOR_RGB2GRAY)
    H, W = g.shape; ink = (g < 160).astype(np.uint8)
    hl = cv2.morphologyEx(ink, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (int(W*frac), 1)))
    vl = cv2.morphologyEx(ink, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (1, int(H*frac))))
    bh, bw = int(H*band), int(W*band)
    hm = np.zeros_like(ink); hm[:bh] = hl[:bh]; hm[H-bh:] = hl[H-bh:]
    vm = np.zeros_like(ink); vm[:, :bw] = vl[:, :bw]; vm[:, W-bw:] = vl[:, W-bw:]
    hlab, H_ = segs(cv2.dilate(hm, np.ones((3,3),np.uint8)), True); vlab, V_ = segs(cv2.dilate(vm, np.ones((3,3),np.uint8)), False)
    H_ = [h for h in H_ if (h[3]-h[1]) >= full*W and (h[2] <= edge or h[4] >= H-edge)]
    V_ = [v for v in V_ if (v[4]-v[2]) >= full*H and (v[1] <= edge or v[3] >= W-edge)]
    keepH, keepV = set(), set()
    for hk, hx0, hy0, hx1, hy1 in H_:
        for vk, vx0, vy0, vx1, vy1 in V_:
            xs_ok = abs(vx0 - hx0) < tol or abs(vx1 - hx1) < tol   # vertical line sits at an end of the horizontal
            ys_ok = abs(hy0 - vy0) < tol or abs(hy1 - vy1) < tol   # horizontal sits at an end of the vertical
            if xs_ok and ys_ok: keepH.add(hk); keepV.add(vk)
    if not keepH: return img, 0
    m = (np.isin(hlab, list(keepH)) | np.isin(vlab, list(keepV))).astype(np.uint8)
    m = cv2.dilate(m, np.ones((5, 5), np.uint8)); a[m > 0] = 255
    g = cv2.cvtColor(a, cv2.COLOR_RGB2GRAY); ys, xs = np.where(g < 200); mg = 40
    a = a[max(0, ys.min()-mg):ys.max()+mg, max(0, xs.min()-mg):xs.max()+mg]
    return Image.fromarray(a), int(m.sum())
if __name__ == '__main__':
    src, dst = sys.argv[1], sys.argv[2]; ch = []
    for f in sorted(os.listdir(src)):
        im = Image.open(os.path.join(src, f)); out, n = deframe(im)
        if n: out.save(os.path.join(dst, f), quality=92); ch.append(f)
    open('changed.txt', 'w').write('\n'.join(ch)); print(len(ch))
