"""Legal-language extraction from packaging spec PDFs (used by pipeline.py --legal / --legal-only).

Per PDF:
  1. Read the text layer of every page (PyMuPDF). Decide per page whether it is usable:
     no text, or "cipher" text from non-embedded fonts (mostly non-words) -> treat as a scan.
  2. Scans / cipher pages: OCR with tesseract (if installed) at 300 dpi in 4 orientations,
     keeping the orientation with the most real words.
  3. Claude gets the rules, the text (text layer or OCR) and a page image, and answers through
     a tool: supplier, the legal notices, language, how it was read. If the print is small or the
     page is a scan, Claude can ask for zoomed crops (up to 4); a second call reads them.
  4. Code checks every quoted notice against the text layer and replaces it with the exact
     printed span (line breaks joined), so text-layer quotes are verbatim. Quotes that cannot be
     matched are kept as Claude read them and marked in Notes.
  5. Supplier names are mapped to today's legal entity (ACQUIRED below).
Results go to legal.jsonl (one line per PDF) and are written to "Legal Language.xlsx".
"""
import io, json, os, re, shutil, subprocess, tempfile, time
from pathlib import Path

import pymupdf as fitz
from PIL import Image

LEGAL_RULES = """LEGAL LANGUAGE TASK (separate from the image rules above).
What counts as legal language: confidential, proprietary, privileged, intellectual property,
trade secret, "property of", copyright or all rights reserved (including a (c) mark with the
company's name), patent and registered-design markings, wording that forbids reproducing or
disclosing the drawing, and disclaimers of responsibility, liability or warranty. Italian,
French, Spanish, German, Turkish, Polish and Chinese equivalents are included.
NOT legal language: drawing-status notes ("preliminary", "subject to change", "specifications
subject to change without notice", "uncontrolled copy", "new drawing for approval", "suggested
design for approval"), regulatory/compliance statements (FDA, Prop 65, CONEG, EU regulations,
MSDS), trademark marks (TM, (R)), "do not scale drawing", tolerances, notes about the product.
Quoting: quote each notice exactly as printed (printed spelling and spacing kept, line breaks
joined with a space). Leave out numbers, dates, dimensions, item details and drawing labels
(e.g. "COPYRIGHT 2017" -> "COPYRIGHT"). Keep company names exactly as printed. When the same
notice appears on several pages, give it once. Text-layer pages: copy from the TEXT given.
Scans: read the image; OCR text is only a hint, your visual reading replaces it.
Supplier: the company named in the notice first, then a company that signs a disclaimer or
copyright line, then supplier names printed elsewhere (title block, logo, name box, even rotated).
Revision notes about an earlier customer, tooling makers ("Comet Tool"), customer names in the
file name and resin grades in the material call-out do not decide the supplier. No readable
maker's name -> "Unidentified". Too faint to read -> readable=false.
"""

ACQUIRED = {   # printed name (lower-case key, substring match) -> today's legal entity (user's list)
    "bruni glass": "Berlin Packaging",
    "alpha packaging": "Pretium Packaging", "pvc container": "Pretium Packaging",
    "tri-delta plastics": "Pretium Packaging", "tri delta plastics": "Pretium Packaging",
    "apex plastics": "Firmapak", "lighthouse packaging": "Firmapak",
    "canyon plastics": "VPET USA",
    "berry global": "Amcor", "berry plastics": "Amcor", "captive plastics": "Amcor",
    "m&h plastics": "Amcor", "m & h plastics": "Amcor", "rpc superfos": "Amcor",
    "rexam": "Ball Corporation",
    "weener plastik": "Silgan", "calmar": "Silgan",
    "mold-rite plastics": "MRP Solutions", "mold rite plastics": "MRP Solutions",
    "stull technologies": "MRP Solutions", "weatherchem": "MRP Solutions",
    "comar": "Precision Concepts International", "omega packaging": "Precision Concepts International",
    "bway": "Mauser Packaging Solutions",
    "tri-seal": "Tekni-Plex", "tri seal": "Tekni-Plex",
    "multimage": "Weber International Packaging",
}
CROWN = re.compile(r"\bcrown\b", re.I)   # "Crown" -> "Crown Holdings" (whole word only)

def map_supplier(name):
    if not name: return "Unidentified", ""
    low = name.lower()
    if CROWN.search(low) and "holdings" not in low: return "Crown Holdings", name
    for k, v in ACQUIRED.items():
        if k in low: return v, name
    return name, ""

LEGAL_TOOL = {"name": "legal", "description": "Legal language found on this spec.",
  "input_schema": {"type": "object", "required": ["supplier", "notices", "readable"], "properties": {
    "supplier": {"type": "string", "description": "company name as printed, chosen by the supplier rules; 'Unidentified' if none"},
    "supplier_source": {"type": "string", "description": "where the name came from: notice, disclaimer/copyright line, title block, logo, ..."},
    "notices": {"type": "array", "description": "empty if the spec has no legal language", "items": {
        "type": "object", "required": ["text", "type", "language"], "properties": {
            "text": {"type": "string", "description": "the notice quoted exactly as printed"},
            "type": {"type": "string", "enum": ["Confidential / proprietary", "Property of", "Copyright / all rights reserved",
                     "Patent / registered design", "Reproduction or disclosure forbidden",
                     "Disclaimer of responsibility", "Disclaimer of liability", "Disclaimer of warranty", "Other legal"]},
            "language": {"type": "string"},
            "page": {"type": "integer"}}}},
    "readable": {"type": "boolean", "description": "false only if the scan is too faint to read"},
    "zoom": {"type": "array", "description": "optional: up to 4 boxes [page, x0, y0, x1, y1] in % of the page image, around small notice boxes / name boxes to re-read zoomed in",
             "items": {"type": "array", "items": {"type": "number"}, "minItems": 5, "maxItems": 5}},
    "notes": {"type": "string", "description": "judgement calls: what was left out and why, duplicates, unclear words"}}}}


# ---------- reading the PDF ----------
WORD = re.compile(r"[A-Za-z\u00C0-\u024F]{3,}")
def looks_real(text):
    """False for empty pages and for cipher glyph text (non-embedded fonts)."""
    toks = WORD.findall(text)
    if len(re.sub(r"\s", "", text)) < 40 or len(toks) < 5:
        return bool(re.search(r"[\u4e00-\u9fff]{4,}", text))          # Chinese text layer
    real = sum(1 for t in toks if re.search(r"[aeiouyAEIOUY]", t) and not re.search(r"(.)\1\1", t))
    return real / len(toks) > 0.6

OCR_MAX_PX = int(os.environ.get("OCR_MAX_PX", "7000"))        # longest side of the OCR image
OCR_TIMEOUT = float(os.environ.get("OCR_TIMEOUT", "45"))       # seconds per rotation
OCR_BUDGET = float(os.environ.get("OCR_BUDGET", "120"))        # seconds for all rotations of a page

def ocr(page):
    """OCR hint for pages without a usable text layer. Only a hint (Claude reads the page image
    too), so it is capped: 300 dpi but at most OCR_MAX_PX pixels on the longest side, one CPU
    thread (tesseract's multi-threading is very slow on some VMs), OCR_TIMEOUT seconds per
    rotation and OCR_BUDGET seconds per page; whatever was read by then is used."""
    if not shutil.which("tesseract"): return ""
    dpi = min(300, OCR_MAX_PX / (max(page.rect.width, page.rect.height) / 72))
    pix = page.get_pixmap(dpi=max(72, int(dpi)), annots=False); best = ""
    env = dict(os.environ, OMP_THREAD_LIMIT=os.environ.get("OMP_THREAD_LIMIT", "1"))
    t0 = time.time()
    with tempfile.TemporaryDirectory() as d:
        im = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        for rot in (0, 90, 180, 270):
            left = OCR_BUDGET - (time.time() - t0)
            if left <= 5: break
            p = Path(d) / f"r{rot}.png"; im.rotate(rot, expand=True).save(p)
            try:
                r = subprocess.run(["tesseract", str(p), "stdout", "--psm", "11"], capture_output=True,
                                   text=True, env=env, timeout=min(OCR_TIMEOUT, left))
            except subprocess.TimeoutExpired:
                continue                                       # this rotation was too slow: skip it
            if len(WORD.findall(r.stdout)) > len(WORD.findall(best)): best = r.stdout
    return best

def page_image(page, max_side=1568):
    z = max_side / max(page.rect.width, page.rect.height)
    pix = page.get_pixmap(matrix=fitz.Matrix(z, z), annots=False)
    return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)

def crop(page, box, max_side=1568):
    x0, y0, x1, y1 = [v / 100 for v in box]; r = page.rect
    clip = fitz.Rect(r.x0 + x0 * r.width, r.y0 + y0 * r.height, r.x0 + x1 * r.width, r.y0 + y1 * r.height)
    z = min(8, max_side / max(clip.width, clip.height, 1))
    pix = page.get_pixmap(matrix=fitz.Matrix(z, z), clip=clip, annots=False)
    return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)


# ---------- verbatim check ----------
def exact_span(quote, source):
    """Find `quote` in the text layer allowing any whitespace/line-break differences; return the
    printed span with line breaks joined (other spacing kept), or None."""
    words = quote.split()
    if not words: return None
    pat = r"\s+".join(re.escape(w) for w in words)
    m = re.search(pat, source, re.I)
    if not m: return None
    return re.sub(r"[ \t]*\n[ \t]*", " ", m.group(0)).strip()


# ---------- main entry ----------
def extract(pdf, ask, b64, frac_grid):
    """ask/b64/frac_grid come from pipeline.py (one shared client, cost log and rules prompt)."""
    doc = fitz.open(pdf); pages = list(doc)[:5]
    parts, methods, layer = [], set(), ""
    for i, p in enumerate(pages, 1):
        t = p.get_text()
        if looks_real(t):
            parts.append(f"--- PAGE {i} (text layer) ---\n{t}"); layer += "\n" + t; methods.add("Text layer")
        else:
            print(f"      [{time.strftime('%H:%M:%S')}] legal text: page {i} has no text layer -> OCR hint (max {OCR_BUDGET:.0f}s)", flush=True)
            t_ocr = time.time(); o = ocr(p)
            print(f"      [{time.strftime('%H:%M:%S')}] legal text: OCR done in {time.time() - t_ocr:.0f}s, {len(WORD.findall(o))} words", flush=True)
            parts.append(f"--- PAGE {i} (scan or unreadable font; OCR hint) ---\n{o or '(no OCR text)'}")
            methods.add("Scan, read by eye" if len(re.sub(r"\s", "", t)) < 200 else "Cipher font, read by eye")
    content = []
    for i, p in enumerate(pages, 1):
        content += [{"type": "text", "text": f"Page {i} image (grid labels are % of the page):"}, b64(frac_grid(page_image(p)), "JPEG")]
    content.append({"type": "text", "text": LEGAL_RULES + "\n\nTEXT OF THE SPEC:\n" + "\n".join(parts)[:60000] +
                    "\n\nReturn the legal language of this spec. Ask for zoom boxes if any notice or name box is too small to read with certainty."})
    ans = ask(content, LEGAL_TOOL)

    if ans.get("zoom"):                                          # second look, zoomed in
        z = []
        for b in ans["zoom"][:4]:
            pg = int(b[0]) if 1 <= int(b[0]) <= len(pages) else 1
            z += [{"type": "text", "text": f"Zoom of page {pg}, box {b[1:]} %:"}, b64(crop(pages[pg - 1], b[1:]), "JPEG")]
        content2 = content[:-1] + z + [{"type": "text", "text": LEGAL_RULES + "\n\nTEXT OF THE SPEC:\n" + "\n".join(parts)[:60000] +
                   "\n\nYour first reading: " + json.dumps({k: ans.get(k) for k in ("supplier", "notices", "notes")}) +
                   "\nRe-read the zoomed crops and return the final answer (no more zoom boxes)."}]
        ans = ask(content2, LEGAL_TOOL); methods.add("zoomed re-read")

    notes = [ans.get("notes", "")] if ans.get("notes") else []
    out = []
    for n in ans.get("notices", []):
        span = exact_span(n["text"], layer) if layer else None
        if span: n["text"] = span
        elif "Text layer" in methods and len(methods) == 1:
            notes.append(f"Not found word-for-word in the text layer (check): \"{n['text'][:60]}...\"")
        if n["text"] not in [o["text"] for o in out]: out.append(n)
    sup, printed = map_supplier(ans.get("supplier", ""))
    if printed and printed != sup: notes.append(f"Supplier printed as \"{printed}\"; reported under today's entity.")
    if ans.get("supplier_source"): notes.append(f"Supplier from: {ans['supplier_source']}.")
    how = "Unreadable" if not ans.get("readable", True) else ", ".join(sorted(methods))
    return {"supplier": sup, "notices": out, "how": how, "notes": " ".join(notes).strip()}


# ---------- Excel ----------
def write_excel(jsonl, xlsx):
    from openpyxl import Workbook
    from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
    recs = {}
    for line in Path(jsonl).read_text().splitlines():
        r = json.loads(line); recs[(r["folder"], r["file"])] = r          # latest run per file wins
    wb = Workbook(); ws = wb.active; ws.title = "Legal Language"
    ws.append(["#", "Folder", "File name", "Supplier", "Legal language (quoted exactly as printed)",
               "Type of notice", "Language", "How it was read", "Notes"])
    for k, r in enumerate(recs.values(), 1):
        ns = r.get("notices", [])
        if r.get("error"):
            ws.append([k, r["folder"], r["file"], "", "", "", "", "Error", r["error"]]); continue
        ws.append([k, r["folder"], r["file"], r["supplier"],
                   "\n\n".join(n["text"] for n in ns) if ns else "(none)",
                   ", ".join(dict.fromkeys(n["type"] for n in ns)) if ns else "No legal language",
                   ", ".join(dict.fromkeys(n["language"] for n in ns)) if ns else "-",
                   r["how"], r["notes"]])
    F = Font(name="Arial", size=10); thin = Side(style="thin", color="BFBFBF")
    for c in ws[1]:
        c.font = Font(name="Arial", size=10, bold=True, color="FFFFFF"); c.fill = PatternFill("solid", fgColor="1F3864")
        c.alignment = Alignment(wrap_text=True, vertical="center")
    for row in ws.iter_rows(min_row=2):
        for c in row:
            c.font = F; c.alignment = Alignment(wrap_text=True, vertical="top"); c.border = Border(top=thin, bottom=thin, left=thin, right=thin)
    for col, w in zip("ABCDEFGHI", [5, 26, 42, 24, 90, 28, 12, 18, 50]): ws.column_dimensions[col].width = w
    ws.freeze_panes = "D2"; ws.auto_filter.ref = ws.dimensions
    m = wb.create_sheet("Method")
    for line in LEGAL_RULES.strip().split("\n\n") + [
        "Text-layer quotes are checked by code against the PDF text and replaced with the exact printed span.",
        "Scans: OCR (tesseract, 4 orientations) as a hint; Claude reads the page image, with zoomed crops of small notice boxes.",
        "Acquired suppliers are reported under today's legal entity: " + "; ".join(f"{k} -> {v}" for k, v in ACQUIRED.items()) + "; Crown -> Crown Holdings."]:
        m.append([line.replace("\n", " ")]); m.cell(m.max_row, 1).font = F; m.cell(m.max_row, 1).alignment = Alignment(wrap_text=True, vertical="top")
    m.column_dimensions["A"].width = 150
    wb.save(xlsx)
