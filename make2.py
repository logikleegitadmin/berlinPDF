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

def touch_one_by_one(page, rects, text):
    """Apply REMOVE_IF_TOUCHED redactions ONE AT A TIME. Applied together, MuPDF removed shapes
    that none of the probes touched (8oz Boston Round: 3 probes beside the bottle deleted its
    whole body outline).
    A probe touching the part outline (a radius leader ending on the bottle wall, e.g. Vetri
    Speciali R450/R85/R106) deletes that whole wall too, so part-outline paths the probe touched
    and that disappeared are drawn back from their saved geometry."""
    for r in rects:
        before = [d for d in part_paths(page) if (d["rect"] + (-1, -1, 1, 1)).intersects(r)]
        page.add_redact_annot(r, fill=None)
        page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE, graphics=fitz.PDF_REDACT_LINE_ART_REMOVE_IF_TOUCHED,
                              text=fitz.PDF_REDACT_TEXT_REMOVE if text else fitz.PDF_REDACT_TEXT_NONE)
        if before:
            now = {_key(d) for d in page.get_drawings() if d.get("width")}
            gone = [d for d in before if _key(d) not in now]
            if gone: redraw(page, gone); report.setdefault("part_restored", 0); report["part_restored"] += len(gone)

def white_and_finish(img):  # img: PIL RGB of clip
    if a.white:
        from protect import part_edge
        arr = np.asarray(img).copy(); keep = part_edge(np.asarray(img.convert("L")))
        m = np.zeros(arr.shape[:2], bool)
        for b in a.white.split(";"):
            x0, y0, x1, y1 = map(float, b.split(","))
            m[max(0, int((y0-clip.y0)*S)):max(0, int((y1-clip.y0)*S)), max(0, int((x0-clip.x0)*S)):max(0, int((x1-clip.x0)*S))] = True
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
    if a.dropred:   # red centre/section lines and markers (VPET sheets)
        arr = np.asarray(img).astype(int); r_, g_, b_ = arr[..., 0], arr[..., 1], arr[..., 2]
        arr[((r_ > 140) & (r_ - g_ > 60) & (r_ - b_ > 60)) | ((r_ > 180) & (r_ - g_ > 18) & (r_ - b_ > 18))] = 255
        img = Image.fromarray(arr.astype("uint8"))
    if not a.noborder: img = drop_border_bits(img)
    g = np.asarray(img.convert("L")); ys, xs = np.where(g < 200)   # trim empty margins left by removed labels
    if len(ys):
        mg = 40; img = img.crop((max(0, xs.min()-mg), max(0, ys.min()-mg), min(g.shape[1], xs.max()+mg), min(g.shape[0], ys.max()+mg)))
    if a.rot: img = img.rotate(-a.rot, expand=True, fillcolor="white")
    if a.wfrac:   # white boxes in fractions of the finished image: fx0,fy0,fx1,fy1;...
        d = ImageDraw.Draw(img)
        for b in a.wfrac.split(";"):
            f0, f1, f2, f3 = map(float, b.split(","))
            d.rectangle([f0*img.width, f1*img.height, f2*img.width, f3*img.height], fill="white")
    return img

# ---------- Front View ----------
doc = fitz.open(a.pdf); p = doc[a.page - 1]; dm = p.derotation_matrix; cl = clip * dm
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
ALLOW = {"PLACES","PLACE","OVERALL","PERIMETER","LABEL","PANEL","HEIGHT","WIDTH","LENGTH","DEPTH","FILL","POINT","PUSH","CIRCUMFERENCE","DECO","AREA","APPROX","CAPACITY","SERRATION","SPOUT","BOTTOM","FLAT","CAP","FROM","TOP","MINIMUM","MAXIMUM","INSPECTION","BODY","AT","THREAD","CURL","PANEL","FEATURE","CLOSED","MAX","MIN","REF","TYP","DIA","THRU","LEVEL","INSIDE","OUTSIDE","WALL","TIP","SEAL","ORIFICE","NOMINAL","SQ","HT","ML","CC","OZ","GMS","GRAMS","TO","OF","AND","THE","WITH","PITCH","PL","LITER","LITRE","OAH","SEATED","INNER","OUTER","HSEATED","HINNER","DÉCENTRAGE","DECENTRAGE","DCENTRAGE","INTRIEUR","LVRE","MESURE","INTÉRIEUR","INTERIEUR","LÈVRE","LEVRE"}
MEAS = re.compile(r"^[\[\(\{\"']*[Øø⌀∅R]?\.?\d")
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
    if a.keepall or pun or allkeep: good = True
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
    p.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE, graphics=fitz.PDF_REDACT_LINE_ART_REMOVE_IF_COVERED, text=fitz.PDF_REDACT_TEXT_REMOVE)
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

def detail_callouts(page, cl):
    """Detail-view callout circles (the "A" circle around a neck finish): a closed chain of line /
    curve pieces whose points all lie at one distance from a centre, with a single capital letter
    just outside. Often drawn as ~200 short segments inside a bigger path, so circles are found by
    geometry, not per path. Returns (circle segments [(p0, p1)], letter rects)."""
    words = [fitz.Rect(w[:4]) for w in page.get_text("words") if re.fullmatch(r"[A-Z]", w[4])]
    segs, letters = [], []
    for d in page.get_drawings():
        if d.get("fill") is not None or not d.get("items") or (d.get("width") or 0) > 0.8: continue
        chain = []
        def close_chain(ch):
            if len(ch) < 8: return
            pts = np.array([(q.x, q.y) for it in ch for q in (it[1], it[-1])])
            c = pts.mean(0); rad = np.hypot(*(pts - c).T)
            R = rad.mean()
            if not 8 < R < 170 or rad.std() > 0.02 * R: return
            ang = np.degrees(np.arctan2(pts[:, 1] - c[1], pts[:, 0] - c[0]))
            if len(np.unique(np.round(ang / 15))) < 20: return        # must go (almost) all the way round
            cr = fitz.Rect(c[0] - R, c[1] - R, c[0] + R, c[1] + R)
            if not cr.intersects(cl): return
            lab = [w for w in words if (cr + (-40, -40, 40, 40)).contains(w) and not (cr + (5, 5, -5, -5)).contains(w)]
            if not lab: return
            segs.extend((it[1], it[-1]) if it[0] == "l" else (it[1], it[4]) for it in ch)
            for it in ch:
                if it[0] == "c": segs.extend([(it[1], it[2]), (it[2], it[3]), (it[3], it[4])])
            letters.append(lab[0])
        for it in d["items"]:
            if it[0] not in ("l", "c"): close_chain(chain); chain = []; continue
            if chain and abs(chain[-1][-1].x - it[1].x) + abs(chain[-1][-1].y - it[1].y) > 0.1:
                close_chain(chain); chain = []
            chain.append(it)
        close_chain(chain)
    return segs, letters

def whiten_segments(page, img, segs, width_px=7):
    """Whiten line pieces in the rendered image; every OTHER drawn piece and all text are drawn to a
    protection mask first, so lines crossing them stay whole."""
    key = lambda p0, p1: (round(p0.x, 2), round(p0.y, 2), round(p1.x, 2), round(p1.y, 2))
    kill_keys = {key(p0, p1) for p0, p1 in segs}
    mdoc = fitz.open(); mq = mdoc.new_page(width=page.mediabox.width, height=page.mediabox.height)
    sh = mq.new_shape()
    for d in page.get_drawings():
        if not (d["rect"] + (-2, -2, 2, 2)).intersects(clip * page.derotation_matrix): continue
        drew = False
        for it in d["items"]:
            if it[0] == "l":
                if key(it[1], it[2]) in kill_keys: continue
                sh.draw_line(it[1], it[2]); drew = True
            elif it[0] == "c":
                if key(it[1], it[4]) in kill_keys: continue
                sh.draw_bezier(it[1], it[2], it[3], it[4]); drew = True
            elif it[0] == "re": sh.draw_rect(it[1]); drew = True
            elif it[0] == "qu": sh.draw_quad(it[1]); drew = True
        if drew:
            sh.finish(width=max(d.get("width") or 0, 0.4) + 0.5, color=(0, 0, 0),
                      fill=(0, 0, 0) if d.get("fill") is not None else None, closePath=False)
    for w in page.get_text("words"): sh.draw_rect(fitz.Rect(w[:4]) + (-1, -1, 1, 1)); sh.finish(color=None, fill=(0, 0, 0))
    sh.commit(); mq.set_rotation(page.rotation)
    mp = mq.get_pixmap(dpi=DPI, clip=clip, colorspace=fitz.csGRAY)
    other = np.frombuffer(mp.samples, np.uint8).reshape(mp.height, mp.width) < 128
    gm = Image.new("L", img.size, 0); dg = ImageDraw.Draw(gm)
    for p0, p1 in segs:
        q0, q1 = p0 * RM, p1 * RM
        dg.line([((q0.x - clip.x0) * S, (q0.y - clip.y0) * S), ((q1.x - clip.x0) * S, (q1.y - clip.y0) * S)], fill=255, width=width_px)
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
# pictures cut by the crop edge (a supplier logo in the title block); a page scan contains the crop
for info in p.get_image_info():
    ir = fitz.Rect(info["bbox"]) * dm
    if ir.intersects(cl) and not ir.contains(cl) and not (cl + (-0.5, -0.5, 0.5, 0.5)).contains(ir):
        p.add_redact_annot(ir & cl, fill=None)
        p.apply_redactions(images=fitz.PDF_REDACT_IMAGE_REMOVE, graphics=fitz.PDF_REDACT_LINE_ART_NONE,
                           text=fitz.PDF_REDACT_TEXT_NONE)
        report["cut_images"] = report.get("cut_images", 0) + 1
if cut:
    for lr, _ in cut: p.add_redact_annot(lr, fill=None)
    p.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE, graphics=fitz.PDF_REDACT_LINE_ART_NONE, text=fitz.PDF_REDACT_TEXT_REMOVE)
    report["cut_text_lines"] = [t for _, t in cut][:20]

csegs, cletters = ([], []) if a.keepall else detail_callouts(p, cl)
if cletters:                                   # the letter next to the circle is real text: redact it
    for wr in cletters: p.add_redact_annot(wr + (-0.5, -0.5, 0.5, 0.5), fill=None)
    p.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE, graphics=fitz.PDF_REDACT_LINE_ART_NONE,
                       text=fitz.PDF_REDACT_TEXT_REMOVE)
report["detail_circles"] = len(cletters)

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
if csegs: img = whiten_segments(p, img, csegs)
if grid:
    # The grid often sits in a reusable PDF block that redaction can't reach, so it is whitened in
    # the image. Every OTHER path and all text are drawn onto a mask first; grid pixels under that
    # mask stay, so dimension lines and the part are never cut where the grid crossed them.
    gset = {(round(r.x0, 2), round(r.y0, 2), round(r.x1, 2), round(r.y1, 2)) for r in grid}
    mdoc = fitz.open(); mq = mdoc.new_page(width=p.mediabox.width, height=p.mediabox.height)
    sh = mq.new_shape()
    for d in p.get_drawings():
        r = d["rect"]
        if (round(r.x0, 2), round(r.y0, 2), round(r.x1, 2), round(r.y1, 2)) in gset: continue
        if not (r + (-2, -2, 2, 2)).intersects(cl): continue
        for it in d["items"]:
            if it[0] == "l": sh.draw_line(it[1], it[2])
            elif it[0] == "c": sh.draw_bezier(it[1], it[2], it[3], it[4])
            elif it[0] == "re": sh.draw_rect(it[1])
            elif it[0] == "qu": sh.draw_quad(it[1])
        sh.finish(width=max(d.get("width") or 0, 0.4) + 0.5, color=(0, 0, 0),
                  fill=(0, 0, 0) if d.get("fill") is not None else None, closePath=d.get("closePath", False))
    for w in p.get_text("words"): sh.draw_rect(fitz.Rect(w[:4]) + (-1, -1, 1, 1)); sh.finish(color=None, fill=(0, 0, 0))
    sh.commit(); mq.set_rotation(p.rotation)
    mp = mq.get_pixmap(dpi=DPI, clip=clip, colorspace=fitz.csGRAY)
    other = np.frombuffer(mp.samples, np.uint8).reshape(mp.height, mp.width) < 128
    gm = Image.new("L", img.size, 0); dg = ImageDraw.Draw(gm)
    for r in grid:
        rr = r * RM
        dg.line([((rr.x0 - clip.x0) * S, (rr.y0 - clip.y0) * S), ((rr.x1 - clip.x0) * S, (rr.y1 - clip.y0) * S)], fill=255, width=5)
    arr = np.asarray(img).copy()
    h_, w_ = min(arr.shape[0], other.shape[0]), min(arr.shape[1], other.shape[1])
    kill = np.zeros(arr.shape[:2], bool)
    kill[:h_, :w_] = (np.asarray(gm)[:h_, :w_] > 0) & ~other[:h_, :w_]
    arr[kill] = 255
    img = Image.fromarray(arr)

if rm:
    arr = np.asarray(img.convert("L")); d0 = ImageDraw.Draw(img); painted = 0
    for r in rm:
        x0, y0, x1, y1 = [int(v) for v in ((r.x0-clip.x0)*S, (r.y0-clip.y0)*S, (r.x1-clip.x0)*S, (r.y1-clip.y0)*S)]
        x0, y0 = max(0, x0), max(0, y0); x1, y1 = min(arr.shape[1], x1), min(arr.shape[0], y1)
        if x1 > x0 and y1 > y0 and (arr[y0:y1, x0:x1] < 128).mean() > 0.03:
            e = int((y1 - y0) * 0.3)
            d0.rectangle([x0-e, y0-e, x1+e, y1+e], fill="white"); painted += 1
    report["painted"] = painted
KEEPPIX[:] = [((r.x0-clip.x0)*S, (r.y0-clip.y0)*S, (r.x1-clip.x0)*S, (r.y1-clip.y0)*S) for r in keep if r.intersects(clip)]
img = white_and_finish(img)
fpath = os.path.join(a.fdir, base + " - Front View.jpg"); img.save(fpath, quality=92)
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
        sel = [d for d in paths if round(d["width"], 2) >= minw - 0.01 and not (arrow and th(d))]
        nd = fitz.open(); q = nd.new_page(width=p.mediabox.width, height=p.mediabox.height); sh = q.new_shape()
        for d in sel:
            for it in d["items"]:
                if it[0] == "l": sh.draw_line(it[1], it[2])
                elif it[0] == "c": sh.draw_bezier(it[1], it[2], it[3], it[4])
                elif it[0] == "re": sh.draw_rect(it[1])
                elif it[0] == "qu": sh.draw_quad(it[1])
            sh.finish(width=d["width"], color=(0,0,0), closePath=d.get("closePath", False))
        sh.commit(); q.set_rotation(p.rotation)
        pix = q.get_pixmap(dpi=DPI, clip=clip, colorspace=fitz.csGRAY, annots=False)
        g = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width).copy()
        if a.white:   # same white boxes apply to outline input
            for b in a.white.split(";"):
                x0, y0, x1, y1 = map(float, b.split(","))
                g[max(0,int((y0-clip.y0)*S)):max(0,int((y1-clip.y0)*S)), max(0,int((x0-clip.x0)*S)):max(0,int((x1-clip.x0)*S))] = 255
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
        if not ok:
            report["outline"] = "FAIL: no closed shape"
        else:
            big = max(cv2.contourArea(c) for c in cnts)
            cnts = [c for c in cnts if cv2.contourArea(c) > 0.02 * big]
            canvas = np.full_like(g, 255)
            cv2.drawContours(canvas, cnts, -1, 0, thickness=6, lineType=cv2.LINE_AA)
            ys, xs = np.where(canvas < 128); mg = 40
            canvas = canvas[max(0, ys.min()-mg):ys.max()+mg, max(0, xs.min()-mg):xs.max()+mg]
            out = Image.fromarray(canvas)
            if a.rot: out = out.rotate(-a.rot, expand=True, fillcolor=255)
            out.save(os.path.join(a.odir, base + " - Outline.jpg"), quality=92)
            report["outline"] = f"ok close={kc} arrow={arrow} width={minw} fill={big/ink.size:.2f}"
print(json.dumps(report, ensure_ascii=False))
