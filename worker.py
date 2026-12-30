"""Event Hub worker: one message = one PDF to process.

Flow per message
  1. Read the message body (JSON). Expected:  {"url": "https://.../file.pdf", "id": "optional-id",
     "name": "optional file name"}   A plain-text body that is just the URL also works.
  2. Download the PDF (size and type checked; optional host allow-list).
  3. Run the pipeline on it (pipeline.py, same code as the local runs) in a temporary folder.
  4. Upload to Azure Blob Storage, in the container ROOT (no folders):
        <id>_berlintechspec.pdf / .jpg   supplieritem, solutionbuyitem (spec sheet + front view)
        <id>_berlintechspec.svg          bareitem (outline)
     Result / failure JSON is not uploaded unless RESULT_PREFIX is set (then <RESULT_PREFIX>/...);
     runs from this computer keep it in a local _results folder.
  5. Checkpoint the event (also after a recorded failure), so one bad PDF cannot block the partition.

Configuration (environment variables)
  EVENTHUB_CONNECTION_STR / EVENTHUB_NAME / EVENTHUB_CONSUMER_GROUP ($Default)
     or EVENTHUB_FULLY_QUALIFIED_NAMESPACE (+ managed identity, no secret)
  CHECKPOINT_CONTAINER          blob container for Event Hub checkpoints (e.g. "checkpoints")
  OUTPUT_CONTAINER              blob container for results (e.g. "spec-sheets")
  STORAGE_CONNECTION_STR        or STORAGE_ACCOUNT_URL (+ managed identity)
  OUTPUT_PREFIX (default "" = container root), RESULT_PREFIX (default "" = result JSON not uploaded)
  ALLOWED_HOSTS                 optional comma list, e.g. "files.berlin.com,*.blob.core.windows.net"
  MAX_PDF_MB (default 50), UPLOAD_JPG (default 0), PIPELINE_ARGS (extra args, e.g. "--no-sheet")
  ANTHROPIC_API_KEY, PRICE_INPUT, PRICE_OUTPUT, CLAUDE_MODEL   (as for pipeline.py)

Run:  python worker.py            (long-running; scale one replica per Event Hub partition)
      python worker.py --folder events_in [--out local_out]
                                  (entity-event .json files instead of Event Hub; real Syndigo +
                                   Claude calls; results to Blob, or to local_out if given)
      python worker.py --once FILE_OR_URL [--out local_out]   (one PDF, for testing)
      python worker.py --ids ids.txt [--out local_out] [--type supplieritem]
                                  (LOCAL TESTING: entity ids; each fetched from Syndigo and processed)
"""
import fnmatch, json, logging, os, re, shutil, subprocess, sys, tempfile, threading, time
from pathlib import Path
from urllib.parse import urlparse, unquote

import requests

HERE = Path(__file__).parent


def load_env_file(path=None):
    """Read KEY=VALUE lines from .env next to this file (local runs). Real environment variables
    win, so on Azure the container settings / Key Vault references are used instead."""
    p = Path(path or os.environ.get("ENV_FILE") or HERE / ".env")
    if not p.exists(): return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line: continue
        k, v = line.split("=", 1); k = k.strip().removeprefix("export ").strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"": v = v[1:-1]
        os.environ.setdefault(k, v)

load_env_file()
log = logging.getLogger("worker")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
# the Azure SDK logs every HTTP request/response (headers) at INFO: keep only its warnings/errors
for _n in ("azure", "azure.core.pipeline.policies.http_logging_policy", "azure.eventhub", "uamqp"):
    logging.getLogger(_n).setLevel(logging.WARNING)

MAX_MB = float(os.environ.get("MAX_PDF_MB", "50"))
OUT_PREFIX = os.environ.get("OUTPUT_PREFIX", "").strip("/")          # "" = container root (default)
RESULT_PREFIX = os.environ.get("RESULT_PREFIX", "").strip("/")       # result/failure JSON in Blob only if set

def out_blob(fname):
    return f"{OUT_PREFIX}/{fname}" if OUT_PREFIX else fname

def save_result(container, uploader, result, fname):
    """result.json / failure JSON: written for local runs (_results/ in the --out folder), uploaded to
    Blob only when RESULT_PREFIX is set, so the container root holds just the delivered files."""
    text = json.dumps(result, ensure_ascii=False, indent=1)
    if getattr(uploader, "local", False): uploader(container, text, f"_results/{fname}")
    elif RESULT_PREFIX: uploader(container, text, f"{RESULT_PREFIX}/{fname}")
    if RESULTS_DIR:                                            # Blob runs from this computer: keep a local copy
        Path(RESULTS_DIR).mkdir(parents=True, exist_ok=True); (Path(RESULTS_DIR) / fname).write_text(text, encoding="utf-8")

RESULTS_DIR = None
UPLOAD_JPG = os.environ.get("UPLOAD_JPG", "0") == "1"
ALLOWED = [h.strip().lower() for h in os.environ.get("ALLOWED_HOSTS", "").split(",") if h.strip()]


# ---------------- message + download ----------------
DOC_TYPE = os.environ.get("DOC_ASSET_TYPE", "Technical Specs")

def find_spec_doc_id(ev):
    """Syndigo entity event: data.relationships.hasdocuments[] -> the entry whose
    attributes.daattrassettypebareitem value is "Technical Specs" -> its relTo.id."""
    docs = (((ev.get("data") or {}).get("relationships") or {}).get("hasdocuments")) or []
    for d in docs:
        vals = (((d.get("attributes") or {}).get("daattrassettypebareitem") or {}).get("values")) or []
        if any(str(v.get("value", "")).strip().lower() == DOC_TYPE.lower() for v in vals):
            rel = d.get("relTo") or d.get("relto") or {}
            if rel.get("id"): return rel["id"]
    return None

DESC_ATTR = os.environ.get("DESCRIPTION_ATTR", "attrautopopulatedlongdescription")   # spec-sheet title
RPID_ATTR = os.environ.get("RETAIL_ID_ATTR", "attrberlinretailproductid")             # RETAIL PRODUCT ID row
NAME_ATTR = {"supplieritem": "attrberlinbuyitemid", "solutionbuyitem": "attrberlinbuyitemid",
             "bareitem": "attrbareitemididentifier"}      # entity type -> attribute that names the outputs

# what each entity type delivers: spec sheet + front view, or only the outline SVG; other types: all
DELIVER = {"supplieritem": {"pdf", "jpg"}, "solutionbuyitem": {"pdf", "jpg"}, "bareitem": {"svg"}}
ALL_FILES = {"pdf", "jpg", "svg"}

def deliverables(etype):
    return DELIVER.get(str(etype or "").lower(), ALL_FILES)

def pipeline_args(want):
    """Skip the work a type does not need: no outline step without an SVG, no spec sheet (and
    its legal step) without a PDF."""
    args = []
    if "svg" not in want: args.append("--no-outline")
    if "pdf" not in want: args.append("--no-sheet")
    return args

def attr_value(ev, attr):
    vals = ((((ev.get("data") or {}).get("attributes") or {}).get(attr) or {}).get("values")) or []
    for v in vals:
        if str(v.get("value", "")).strip(): return str(v["value"]).strip()
    return None

def output_name(ev):
    """supplieritem -> attrberlinbuyitemid (e.g. B10000872); other types -> entity name."""
    attr = NAME_ATTR.get(str(ev.get("type", "")).lower())
    if attr:
        v = attr_value(ev, attr)
        if v: return v
    return (ev.get("name") or "").strip() or None             # fallback: entity name

SYNDIGO_BASE = os.environ.get("SYNDIGO_BASE_URL", "https://berlinpackagingfs3.syndigo.com").rstrip("/")
SYNDIGO_URL = os.environ.get("SYNDIGO_ASSET_URL_API", f"{SYNDIGO_BASE}/api/rsAssetService/getasseturl")
SYNDIGO_ENTITY_URL = os.environ.get("SYNDIGO_ENTITY_GET_API", f"{SYNDIGO_BASE}/api/entityappservice/get")


def syndigo_post(url, body, session=None):
    """POST to a Syndigo RDP API with the shared headers; retries throttling/server errors.
    Returns the JSON "response" object (status must be success)."""
    missing = [k for k in ("SYNDIGO_USER_ID", "SYNDIGO_AUTH_CLIENT_ID", "SYNDIGO_AUTH_CLIENT_SECRET") if not os.environ.get(k)]
    if missing: raise RuntimeError(f"missing settings: {', '.join(missing)}")
    headers = {"Content-Type": "application/json",
               "x-rdp-version": os.environ.get("SYNDIGO_RDP_VERSION", "8.1"),
               "x-rdp-clientId": os.environ.get("SYNDIGO_RDP_CLIENT_ID", "rdpclient"),
               "x-rdp-userId": os.environ["SYNDIGO_USER_ID"],
               "auth-client-id": os.environ["SYNDIGO_AUTH_CLIENT_ID"],
               "auth-client-secret": os.environ["SYNDIGO_AUTH_CLIENT_SECRET"]}
    http = session or requests
    last = None
    for attempt in range(4):
        try:
            r = http.post(url, json=body, headers=headers, timeout=(10, 60))
            if r.status_code in (429, 500, 502, 503, 504):
                last = f"HTTP {r.status_code}"; progress(f"Syndigo busy ({last}), retry {attempt + 1}/3"); time.sleep(2 ** attempt * 2); continue
            r.raise_for_status()
            resp = (r.json() or {}).get("response") or {}
            if str(resp.get("status", "")).lower() != "success":
                raise RuntimeError(f"{url.rsplit('/', 2)[-2]} status {resp.get('status')!r}: {str(resp)[:300]}")
            return resp
        except requests.RequestException as e:
            last = f"{type(e).__name__}: {e}"; progress(f"Syndigo call failed ({type(e).__name__}), retry {attempt + 1}/3")
            time.sleep(2 ** attempt * 2)
    raise RuntimeError(f"{url} failed: {last}")


def resolve_doc_url(doc_id, session=None):
    """Document id -> downloadable URL via rsAssetService/getasseturl
    (response.entities[].data.attributes.downloadURL; a short-lived SAS link, fetched right before
    the download)."""
    resp = syndigo_post(SYNDIGO_URL, {"params": {"query": {"id": doc_id, "filters": {"typesCriterion": ["document"]}}}}, session)
    for ent in resp.get("entities") or []:
        if ent.get("id") not in (None, doc_id): continue
        for v in ((((ent.get("data") or {}).get("attributes") or {}).get("downloadURL") or {}).get("values")) or []:
            if v.get("value"): return v["value"]
    raise RuntimeError(f"no downloadURL for document {doc_id}")


# ---------------- spec-sheet table from refberlintechspecpdfconfiguration ----------------
HIER_ATTR = os.environ.get("HIERARCHY_ATTR", "attrbareitemlevelhierarchy")
CONFIG_TYPE = os.environ.get("TABLE_CONFIG_TYPE", "refberlintechspecpdfconfiguration")
_CONFIG_CACHE = {}                                  # hierarchy pattern -> (time, rows)
CONFIG_TTL = float(os.environ.get("TABLE_CONFIG_TTL", "3600"))

def _first(attrs, name):
    for v in ((attrs.get(name) or {}).get("values")) or []:
        if str(v.get("value", "")).strip(): return str(v["value"]).strip()
    return None

def table_config(hierarchy, session=None):
    """Rows for this classification: [{"label","seq","type","key","logic"}], sorted by sequence."""
    pat = (hierarchy or "").strip()                 # exact classification path, as stored on the entity
    hit = _CONFIG_CACHE.get(pat)
    if hit and time.time() - hit[0] < CONFIG_TTL: return hit[1]
    vc = [{"source": "internal", "locale": "en-US"}]
    body = {"params": {"query": {"filters": {"typesCriterion": [CONFIG_TYPE], "and": [{"attributesCriterion": [
                {"refattrtsclassificationpath": {"exact": pat, "type": "_STRING", "valueContexts": vc}}]}]},
                                 "valueContexts": vc},
                       "fields": {"attributes": ["_ALL"], "relationships": ["_ALL"], "relationshipAttributes": ["_ALL"]}}}
    resp = syndigo_post(SYNDIGO_ENTITY_URL, body, session)
    rows = []
    for ent in resp.get("entities") or []:
        a = (ent.get("data") or {}).get("attributes") or {}
        label = _first(a, "refattrtspropertydisplayname")
        if not label: continue
        try: seq = float(_first(a, "refattrtsdisplaysequence") or 1e9)
        except ValueError: seq = 1e9
        rows.append({"label": label, "seq": seq, "type": (_first(a, "refattrtsattributetype") or "Standard"),
                     "key": _first(a, "refattrtssyndioattributekey"), "logic": _first(a, "refattrtscombinationlogic")})
    rows.sort(key=lambda r: (r["seq"], r["label"]))
    _CONFIG_CACHE[pat] = (time.time(), rows)
    return rows

TABLE_DECIMALS = int(os.environ.get("TABLE_DECIMALS", "2"))
_DEC = re.compile(r"[+-]?\d+\.\d+")

def fmt_number(t):
    """Spec-sheet table numbers: a plain decimal value is rounded to TABLE_DECIMALS places
    (69.1896 -> 69.19, 2.724 -> 2.72, 146.9898 -> 146.99); trailing zeros are dropped
    (2.70 -> 2.7, 16.00 -> 16). Text, whole numbers and codes such as 3923.30.0090 are kept."""
    if TABLE_DECIMALS < 0 or not _DEC.fullmatch(t): return t
    r = f"{float(t):.{TABLE_DECIMALS}f}"
    return r.rstrip("0").rstrip(".") if "." in r else r

def _attr_values(ev, attr):
    vals = ((((ev.get("data") or {}).get("attributes") or {}).get(attr) or {}).get("values")) or []
    out = []
    for v in vals:
        t = fmt_number(str(v.get("value", "")).strip())
        if t and (t, str(v.get("uom") or "").strip()) not in out: out.append((t, str(v.get("uom") or "").strip()))
    return out

def entity_attr_text(ev, attr, unit=True):
    """Display text of an entity attribute: values joined with ', ', unit added when given
    (unit=False: number only, for combinations whose logic already writes the unit)."""
    out = []
    for t, u in _attr_values(ev, attr):
        t = f"{t} {u}" if unit and u and not t.endswith(u) else t
        if t not in out: out.append(t)
    return ", ".join(out) or None

SEP = re.compile(r"(\s*[/,;|]\s*)")

def combine(ev, logic):
    """'[attrA] ml / [attrB] oz' -> values put in place, text outside [] kept as is.
    The logic is split at separators (/ , ; |); a part whose attributes are all empty is dropped
    together with its static text (so '100% PET /%' becomes '100% PET'). A value's own unit is
    added only when the logic does not already write it right after the placeholder."""
    parts = SEP.split(logic or "")
    kept, any_val = [], False
    for k in range(0, len(parts), 2):
        part = parts[k]; names = re.findall(r"\[([^\]]+)\]", part)
        if not names:
            if part.strip(): kept.append((parts[k - 1] if k else "", part))
            continue
        filled = []
        static = re.sub(r"\[[^\]]+\]", " ", part).lower()      # the logic's own text in this part
        def sub(m):
            vals = _attr_values(ev, m.group(1).strip())
            # unit is skipped when the logic writes it itself anywhere in this part ("[a]x[b] mm")
            txt = ", ".join(f"{t} {u}" if u and not re.search(rf"(?<![a-z]){re.escape(u.lower())}(?![a-z])", static)
                            and not t.endswith(u) else t for t, u in vals)
            filled.append(bool(txt)); return txt or "\x00"
        t = re.sub(r"\[([^\]]+)\]", sub, part)
        # an empty value inside "[a]x[b]x[c]" is dropped with its "x" joiner (no "mmxx" gaps)
        t = re.sub(r"\s*[x×]\s*\x00|\x00\s*[x×]\s*", "", t).replace("\x00", "")
        if any(filled):
            any_val = True; kept.append((parts[k - 1] if k else "", t))
    if not any_val: return None
    out = "".join((sep if n else "") + t for n, (sep, t) in enumerate(kept))
    out = re.sub(r"\s+", " ", out).strip(" /,;|-:")
    return out or None

def table_rows(ev, session=None):
    """[(label, value)] for the spec-sheet table, from the configuration of the entity's hierarchy."""
    hier = attr_value(ev, HIER_ATTR)
    if not hier: raise RuntimeError(f"entity has no {HIER_ATTR}")
    cfg = table_config(hier, session)
    if not cfg: raise RuntimeError(f"no {CONFIG_TYPE} rows for '{hier}'")
    rows = []
    for c in cfg:
        if c["type"].strip().lower() == "combination": v = combine(ev, c["logic"])
        else: v = entity_attr_text(ev, c["key"]) if c["key"] else None
        rows.append((c["label"], v or "-"))
    return rows


PROGRESS_TAG = ""            # e.g. "p1 #0" while an Event Hub event is processed
_TL = threading.local()      # per-thread tag when inbox files are processed in parallel
LOCK = threading.Lock()      # shared files and totals (cost log, processing log, run totals)

def current_tag():
    return getattr(_TL, "tag", None) or PROGRESS_TAG

def progress(msg):
    """One short console line per step, so a long-running event is never silent."""
    t = current_tag()
    print(f"   [{time.strftime('%H:%M:%S')}]{' ' + t if t else ''} {msg}", flush=True)

def parse_message(body):
    body = body.strip()
    try:
        m = json.loads(body)
        if isinstance(m, str): m = {"url": m}
    except json.JSONDecodeError:
        m = {"url": body}
    if not m.get("url") and isinstance(m.get("data"), dict):          # Syndigo entity event
        progress(f"entity {m.get('type')} {m.get('id')} ({output_name(m) or (m.get('name') or '').strip()})")
        doc_id = find_spec_doc_id(m)
        if not doc_id: raise ValueError(f'no "{DOC_TYPE}" document in data.relationships.hasdocuments')
        progress(f"Technical Specs document {doc_id}: asking Syndigo for the download link")
        m = {"url": resolve_doc_url(doc_id), "doc_id": doc_id, "id": m.get("id"),
             "name": output_name(m) or doc_id, "entity_type": m.get("type"),
             "description": attr_value(m, DESC_ATTR), "retail_product_id": attr_value(m, RPID_ATTR),
             "_entity": m}
    if not m.get("url"):
        keys = ", ".join(list(m)[:8]) if isinstance(m, dict) else type(m).__name__
        raise ValueError(f"not an entity (no data.relationships) and no 'url'; top-level keys: {keys}")
    return m

def safe_name(msg):
    """File name for outputs: message 'name', else the URL's file name, else the message id."""
    n = msg.get("name") or Path(unquote(urlparse(msg["url"]).path)).name or str(msg.get("id") or "file")
    n = re.sub(r"\.pdf$", "", n, flags=re.I); n = re.sub(r"\.pdf$", "", n, flags=re.I)
    n = re.sub(r'[\\/:*?"<>|#&\x00-\x1f]', "_", n).strip(" .")
    return n[:150] or "file"

def download(url, dest):
    u = urlparse(url)
    if u.scheme not in ("https", "http"): raise ValueError(f"unsupported URL scheme: {u.scheme}")
    host = (u.hostname or "").lower()
    if ALLOWED and not any(fnmatch.fnmatch(host, p) for p in ALLOWED):
        raise ValueError(f"host not allowed: {host}")
    with requests.get(url, stream=True, timeout=(10, 120)) as r:
        r.raise_for_status()
        n = 0
        with open(dest, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                n += len(chunk)
                if n > MAX_MB * 1e6: raise ValueError(f"PDF larger than {MAX_MB} MB")
                f.write(chunk)
    with open(dest, "rb") as f:
        if not f.read(1024).lstrip().startswith(b"%PDF"): raise ValueError("downloaded file is not a PDF")


# ---------------- processing ----------------
def run_pipeline(pdf, work, extra=()):
    out = work / "out"
    cmd = [sys.executable, str(HERE / "pipeline.py"), str(pdf.parent), str(out)] + list(extra) + os.environ.get("PIPELINE_ARGS", "").split()
    t0 = time.time()
    # stream the pipeline's console output (per-file cost and time lines) and keep the tail for errors
    from collections import deque
    tail = deque(maxlen=40)
    env = dict(os.environ, PYTHONUNBUFFERED="1")
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env)
    deadline = t0 + int(os.environ.get("PIPELINE_TIMEOUT", "1800"))
    for line in p.stdout:
        tail.append(line)
        if line.strip() and not line.startswith("Legal language written to"):
            short = getattr(_TL, "short", "")                 # parallel runs: say which file a line is for
            print("   " + (f"{short} | " if short else "") + line.rstrip(), flush=True)
        if time.time() > deadline: p.kill(); raise RuntimeError("pipeline timed out")
    p.wait()
    if p.returncode: raise RuntimeError("pipeline failed: " + "".join(tail)[-1500:])
    keep_costs(out)
    rep = {}
    rp = out / "report.jsonl"
    if rp.exists():
        lines = [l for l in rp.read_text().splitlines() if l.strip()]
        if lines: rep = json.loads(lines[-1])
    legal = []
    lp = out / "legal.jsonl"
    if lp.exists():
        lines = [l for l in lp.read_text().splitlines() if l.strip()]
        if lines: legal = json.loads(lines[-1]).get("notices", [])
    rep["legal_notices"] = [n.get("text") for n in legal]
    rep["worker_seconds"] = round(time.time() - t0, 1)
    return out, rep

COST_LOG = None              # local runs: <out>/cost_log.csv collects every pipeline call
RUN = {"files": 0, "usd": 0.0, "sec": 0.0}

def keep_costs(out):
    """Append this file's per-call cost rows to COST_LOG (the pipeline's own log is in a temp folder)."""
    src = out / "cost_log.csv"
    if not COST_LOG or not src.exists(): return
    lines = src.read_text(encoding="utf-8").splitlines()
    if not lines: return
    with LOCK:
        dest = Path(COST_LOG); dest.parent.mkdir(parents=True, exist_ok=True)
        new = not dest.exists()
        with open(dest, "a", encoding="utf-8") as f:
            f.write("\n".join(lines if new else lines[1:]) + "\n")

def cost_line(rep):
    c = rep.get("cost_usd") or {}; s = rep.get("seconds") or {}
    usd = sum(v for k, v in c.items() if k != "calls" and isinstance(v, (int, float)))
    with LOCK: RUN["files"] += 1; RUN["usd"] += usd; RUN["sec"] += rep.get("worker_seconds", 0) or 0
    return (f"cost ${usd:.3f} (front ${c.get('front_view', 0):.3f}, outline ${c.get('outline', 0):.3f}, "
            f"legal ${c.get('legal', 0):.3f}, {c.get('calls', 0)} calls) | time {rep.get('worker_seconds', 0):.0f}s "
            f"(pipeline {s.get('total', 0):.0f}s)")

def run_totals():
    if RUN["files"]:
        print(f"\nRun total: {RUN['files']} file(s), ${RUN['usd']:.2f} (avg ${RUN['usd'] / RUN['files']:.3f}/file), "
              f"{RUN['sec'] / 60:.1f} min" + (f". Per-call costs: {COST_LOG}" if COST_LOG else ""))

OUT_SUFFIX = os.environ.get("OUTPUT_SUFFIX", "_berlintechspec")   # delivered names: <buy item id>_berlintechspec

def outputs(out, name, want=ALL_FILES):
    """Pipeline files -> delivered names: spec sheet <name>_berlintechspec.pdf, outline
    <name>_berlintechspec.svg, front view <name>_berlintechspec.jpg
    (name = attrberlinbuyitemid, or the entity name without it)."""
    base = f"{name}{OUT_SUFFIX}"
    files = {}
    if "pdf" in want: files[out / "Spec Sheets" / f"{name}.pdf"] = f"{base}.pdf"
    if "svg" in want: files[out / "Outline SVG" / f"{name} - Outline.svg"] = f"{base}.svg"
    if "jpg" in want: files[out / "Front Views" / f"{name} - Front View.jpg"] = f"{base}.jpg"   # front view
    if UPLOAD_JPG:                                       # extra review images
        for sub, suf in (("Outlines", " - Outline.jpg"),
                         ("Outline Review", " - Compare.jpg")):
            files[out / sub / f"{name}{suf}"] = f"{name}{suf}"
    return {p: b for p, b in files.items() if p.exists()}


# ---------------- blob storage ----------------
def blob_container():
    """Output container. Ways to connect, first one set wins:
    1. STORAGE_CONTAINER_SAS_URL  https://<account>.blob.core.windows.net/<container>?sv=...&sig=...
    2. STORAGE_ACCOUNT_URL + STORAGE_SAS_TOKEN (the sv=...&sig=... part) + OUTPUT_CONTAINER
    3. STORAGE_CONNECTION_STR + OUTPUT_CONTAINER
    4. STORAGE_ACCOUNT_URL + OUTPUT_CONTAINER with a managed identity / az login (Azure)"""
    from azure.storage.blob import BlobServiceClient, ContainerClient
    sas_url = os.environ.get("STORAGE_CONTAINER_SAS_URL")
    if sas_url:
        c = ContainerClient.from_container_url(sas_url.strip())
    else:
        if not os.environ.get("OUTPUT_CONTAINER"): raise RuntimeError("missing settings: OUTPUT_CONTAINER")
        tok, cs = os.environ.get("STORAGE_SAS_TOKEN"), os.environ.get("STORAGE_CONNECTION_STR")
        if tok:
            if not os.environ.get("STORAGE_ACCOUNT_URL"): raise RuntimeError("missing settings: STORAGE_ACCOUNT_URL (needed with STORAGE_SAS_TOKEN)")
            svc = BlobServiceClient(os.environ["STORAGE_ACCOUNT_URL"], credential=tok.strip().lstrip("?"))
        elif cs: svc = BlobServiceClient.from_connection_string(cs)
        elif os.environ.get("STORAGE_ACCOUNT_URL"):
            from azure.identity import DefaultAzureCredential
            svc = BlobServiceClient(os.environ["STORAGE_ACCOUNT_URL"], credential=DefaultAzureCredential())
        else:
            raise RuntimeError("no Blob settings: set STORAGE_CONTAINER_SAS_URL, or STORAGE_ACCOUNT_URL + STORAGE_SAS_TOKEN, "
                               "or STORAGE_CONNECTION_STR")
        c = svc.get_container_client(os.environ["OUTPUT_CONTAINER"])
    # the container always exists: files are only put into it (no check, no create)
    log.info("uploading to Azure Blob: %s%s", c.url.split("?")[0], f" / {OUT_PREFIX}" if OUT_PREFIX else " (container root)")
    return c

CT = {".pdf": "application/pdf", ".svg": "image/svg+xml", ".jpg": "image/jpeg", ".json": "application/json", ".html": "text/html; charset=utf-8"}

def upload(container, path_or_bytes, blob_name):
    from azure.storage.blob import ContentSettings
    if not blob_name.endswith("result.json"): progress(f"uploaded {container.container_name}/{blob_name}")
    ext = Path(blob_name).suffix.lower()
    data = path_or_bytes if isinstance(path_or_bytes, (bytes, str)) else open(path_or_bytes, "rb")
    try:
        container.upload_blob(blob_name, data, overwrite=True,
                              content_settings=ContentSettings(content_type=CT.get(ext, "application/octet-stream")))
    finally:
        if hasattr(data, "close"): data.close()


# ---------------- one message ----------------
# ---------------- processing log + HTML report ----------------
PROCESSING_LOG = os.environ.get("PROCESSING_LOG") or str(HERE / "processing_log.jsonl")
REPORT_BLOB = os.environ.get("REPORT_BLOB", "").strip("/")   # e.g. reports/processing_report.html

def record_processing(r, seconds, container, uploader):
    """One line per processed item in PROCESSING_LOG, then rebuild the HTML report next to it
    (and upload it to REPORT_BLOB in the output container when that is set)."""
    rep = r.get("report") or {}
    c = rep.get("cost_usd") or {}; s = rep.get("seconds") or {}
    steps = {k: c.get(k) for k in ("front_view", "outline", "legal")}
    row = {
        "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source": current_tag() or None,
        "entity_type": r.get("entity_type"), "entity_id": r.get("id"),
        "item_id": r.get("name") or r.get("id") or "(unreadable message)",
        "description": r.get("description"),
        "status": r.get("status"),
        "review_reason": rep.get("needs_human") or r.get("table_warning") if r.get("status") == "needs_review" else None,
        "error": r.get("error"),
        "seconds_total": round(seconds, 1),
        "seconds_pipeline": s.get("total"),
        "seconds_front_view": s.get("front_view"), "seconds_outline": s.get("outline"), "seconds_legal": s.get("legal"),
        "cost_front_view": steps["front_view"], "cost_outline": steps["outline"], "cost_legal": steps["legal"],
        "cost_total": round(sum(v for v in steps.values() if isinstance(v, (int, float))), 4) if c else None,
        "claude_calls": c.get("calls"),
        "files": r.get("files") or [],
    }
    import report
    with LOCK:                                   # one thread at a time writes the log and the page
        lp = Path(PROCESSING_LOG); lp.parent.mkdir(parents=True, exist_ok=True)
        with open(lp, "a", encoding="utf-8") as f: f.write(json.dumps(row, ensure_ascii=False) + "\n")
        page = report.write_report(lp, os.environ.get("REPORT_HTML") or lp.with_name("processing_report.html"))
        page_bytes = page.read_bytes()
    if REPORT_BLOB and container is not None and not getattr(uploader, "local", False):
        upload(container, page_bytes, REPORT_BLOB)

def handle(body, container, uploader=upload):
    t0 = time.time()
    r = _handle(body, container, uploader)
    try: record_processing(r, time.time() - t0, container, uploader)
    except Exception as e: log.warning("processing log not written: %s: %s", type(e).__name__, e)
    return r

def _handle(body, container, uploader=upload):
    try:
        msg = parse_message(body)
    except Exception as e:                                   # bad message or no spec document
        try: eid = json.loads(body).get("id")
        except Exception: eid = None
        result = {"id": eid, "status": "failed", "error": f"{type(e).__name__}: {str(e)[:2000]}"}
        save_result(container, uploader, result, f"failed_{eid or 'message'}-{int(time.time())}.json")
        log.error("message %s failed: %s", eid, result["error"]); return result
    name = safe_name(msg)
    result = {"name": name, "url": msg["url"], "id": msg.get("id"), "doc_id": msg.get("doc_id"),
              "description": msg.get("description"), "retail_product_id": msg.get("retail_product_id"), "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    with tempfile.TemporaryDirectory() as d:
        work = Path(d); (work / "in").mkdir()
        pdf = work / "in" / f"{name}.pdf"
        try:
            if os.path.exists(msg["url"]): shutil.copy(msg["url"], pdf)       # --once with a local file
            else:
                progress("downloading PDF"); download(msg["url"], pdf)
                progress(f"downloaded {pdf.stat().st_size // 1024} KB")
            want = deliverables(msg.get("entity_type"))
            result["entity_type"] = msg.get("entity_type"); result["deliver"] = sorted(want)
            meta = {k: msg[k] for k in ("description", "retail_product_id") if msg.get(k)}
            if msg.get("_entity") and "pdf" in want:    # table rows from the hierarchy's configuration
                progress("reading table configuration from Syndigo")
                try: meta["fields"] = table_rows(msg["_entity"])
                except Exception as e:                  # no hierarchy / no configuration: empty table area
                    meta["fields"] = []; result["table_warning"] = f"{type(e).__name__}: {str(e)[:500]}"
                result["table"] = meta.get("fields")
            if msg.get("_entity") and "svg" in want:    # real-size SVG: attrmaxwidthmm x attrmaxheightmm
                try:
                    wmm = float(attr_value(msg["_entity"], "attrmaxwidthmm") or 0)
                    hmm = float(attr_value(msg["_entity"], "attrmaxheightmm") or 0)
                except ValueError: wmm = hmm = 0
                if wmm > 0 and hmm > 0: meta["size_mm"] = [wmm, hmm]
                else: result["svg_size_warning"] = "attrmaxwidthmm/attrmaxheightmm missing: generic SVG size"
            if meta:                                    # sidecar read by pipeline.py (sheet + SVG)
                (work / "in" / f"{name}.meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
            progress(f"running pipeline ({', '.join(sorted(want))}); steps below")
            out, rep = run_pipeline(pdf, work, pipeline_args(want))
            files = outputs(out, name, want)
            missing = sorted(want - {Path(b).suffix[1:] for b in files.values()})
            if not files:
                raise RuntimeError(f"no {', '.join(sorted(want))} produced: {rep.get('needs_human') or rep.get('sheet') or rep.get('svg') or 'unknown'}")
            if missing: rep["missing_outputs"] = missing; rep["needs_human"] = rep.get("needs_human") or f"missing {', '.join(missing)}"
            if files: progress(f"delivering {len(files)} file(s)")
            for p, b in files.items(): uploader(container, p, out_blob(b))
            result.update(status="needs_review" if rep.get("needs_human") or result.get("table_warning") else "ok", report=rep,
                          files=[out_blob(b) for b in files.values()])
            save_result(container, uploader, result, f"{name}.json")
            log.info("%s -> %s (%s files)", name, result["status"], len(files))
        except Exception as e:
            result.update(status="failed", error=f"{type(e).__name__}: {str(e)[:2000]}")
            save_result(container, uploader, result, f"failed_{name}.json")
            log.error("%s failed: %s", name, result["error"])
    return result


# ---------------- Event Hub loop ----------------
class FileCheckpointStore:
    """LOCAL TESTING ONLY: Event Hub progress kept in a JSON file (CHECKPOINT_FILE, default
    eventhub_checkpoints.json next to worker.py). One worker on one computer; on the server use
    Blob checkpoints (a container's disk is wiped on restart and replicas can't share a file)."""
    def __init__(self, path):
        self.path = Path(path); self.data = {"checkpoints": {}, "ownership": {}}
        if self.path.exists():
            try: self.data = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception: log.warning("checkpoint file %s unreadable; starting fresh", self.path)
    def _save(self):
        tmp = self.path.with_suffix(".tmp"); tmp.write_text(json.dumps(self.data, indent=1), encoding="utf-8")
        tmp.replace(self.path)
    @staticmethod
    def _k(ns, hub, group, pid=""):
        return f"{ns}|{hub}|{group}|{pid}"
    def list_ownership(self, fully_qualified_namespace, eventhub_name, consumer_group, **kw):
        pre = self._k(fully_qualified_namespace, eventhub_name, consumer_group)
        return [dict(v) for k, v in self.data["ownership"].items() if k.startswith(pre)]
    def claim_ownership(self, ownership_list, **kw):
        import uuid
        out = []
        for o in ownership_list:
            o = dict(o); o["etag"] = uuid.uuid4().hex; o["last_modified_time"] = time.time()
            self.data["ownership"][self._k(o["fully_qualified_namespace"], o["eventhub_name"], o["consumer_group"], o["partition_id"])] = o
            out.append(o)
        self._save(); return out
    def update_checkpoint(self, checkpoint, **kw):
        c = dict(checkpoint)
        self.data["checkpoints"][self._k(c["fully_qualified_namespace"], c["eventhub_name"], c["consumer_group"], c["partition_id"])] = c
        self._save()
    def list_checkpoints(self, fully_qualified_namespace, eventhub_name, consumer_group, **kw):
        pre = self._k(fully_qualified_namespace, eventhub_name, consumer_group)
        return [dict(v) for k, v in self.data["checkpoints"].items() if k.startswith(pre)]


def checkpoint_store():
    """CHECKPOINT_MODE: blob (default when CHECKPOINT_CONTAINER is set), file (local testing,
    default otherwise) or none (no progress kept: START_FROM decides where each run begins)."""
    blob_ready = bool(os.environ.get("CHECKPOINT_CONTAINER")) and bool(
        os.environ.get("STORAGE_CONNECTION_STR") or os.environ.get("STORAGE_ACCOUNT_URL"))
    mode = (os.environ.get("CHECKPOINT_MODE") or ("blob" if blob_ready else "file")).lower()
    if mode == "blob" and not blob_ready:
        raise RuntimeError("CHECKPOINT_MODE=blob needs CHECKPOINT_CONTAINER plus STORAGE_ACCOUNT_URL + STORAGE_SAS_TOKEN "
                           "(or STORAGE_CONNECTION_STR). For local testing use CHECKPOINT_MODE=file.")
    if mode == "file" and os.environ.get("CHECKPOINT_CONTAINER") and not blob_ready:
        log.info("CHECKPOINT_CONTAINER is set but no storage account details: using the local checkpoint file")
    if mode == "none": return None, mode
    if mode == "file":
        p = os.environ.get("CHECKPOINT_FILE") or str(HERE / "eventhub_checkpoints.json")
        return FileCheckpointStore(p), f"file {p}"
    from azure.eventhub.extensions.checkpointstoreblob import BlobCheckpointStore
    if not os.environ.get("CHECKPOINT_CONTAINER"): raise RuntimeError("missing settings: CHECKPOINT_CONTAINER (CHECKPOINT_MODE=blob)")
    scs, tok = os.environ.get("STORAGE_CONNECTION_STR"), os.environ.get("STORAGE_SAS_TOKEN")
    if tok and os.environ.get("STORAGE_ACCOUNT_URL"):           # SAS token (needs rights on the checkpoint container)
        st = BlobCheckpointStore(os.environ["STORAGE_ACCOUNT_URL"], os.environ["CHECKPOINT_CONTAINER"],
                                 credential=tok.strip().lstrip("?"))
    elif scs: st = BlobCheckpointStore.from_connection_string(scs, os.environ["CHECKPOINT_CONTAINER"])
    else:
        from azure.identity import DefaultAzureCredential
        st = BlobCheckpointStore(os.environ["STORAGE_ACCOUNT_URL"], os.environ["CHECKPOINT_CONTAINER"], credential=DefaultAzureCredential())
    return st, f"blob {os.environ['CHECKPOINT_CONTAINER']}"


def main(out_dir=None):
    from azure.eventhub import EventHubConsumerClient
    if out_dir: container, uploader = None, local_uploader(out_dir)
    else: container, uploader = blob_container(), upload
    store, how = checkpoint_store()
    # START_FROM applies where there is no checkpoint yet: earliest = oldest event the hub keeps,
    # latest = only events sent from now on
    start = "@latest" if os.environ.get("START_FROM", "earliest").lower() == "latest" else "-1"
    group = os.environ.get("EVENTHUB_CONSUMER_GROUP", "$Default")
    kw = {"consumer_group": group}
    if store is not None: kw["checkpoint_store"] = store
    if os.environ.get("EVENTHUB_CONNECTION_STR"):
        if os.environ.get("EVENTHUB_NAME"): kw["eventhub_name"] = os.environ["EVENTHUB_NAME"]
        client = EventHubConsumerClient.from_connection_string(os.environ["EVENTHUB_CONNECTION_STR"], **kw)
    else:
        from azure.identity import DefaultAzureCredential
        client = EventHubConsumerClient(os.environ["EVENTHUB_FULLY_QUALIFIED_NAMESPACE"], os.environ["EVENTHUB_NAME"],
                                        credential=DefaultAzureCredential(), **kw)

    def on_event(ctx, event):
        global PROGRESS_TAG
        if event is None: return
        PROGRESS_TAG = f"p{ctx.partition_id} #{event.sequence_number}"
        progress(f"event received (enqueued {event.enqueued_time:%Y-%m-%d %H:%M} UTC, {len(event.body_as_str(encoding='UTF-8'))} chars)")
        r = handle(event.body_as_str(encoding="UTF-8"), container, uploader)
        rep = r.get("report") or {}
        print(f"partition {ctx.partition_id} #{event.sequence_number}: {r.get('status')}  {r.get('name', '')}  "
              f"{cost_line(rep) if rep else ''}  {r.get('error', '')}", flush=True)
        if store is not None: ctx.update_checkpoint(event)   # after success or a recorded failure

    def on_error(ctx, err):
        log.error("partition %s: %s", getattr(ctx, "partition_id", "?"), err)

    log.info("listening on %s, consumer group %s, checkpoints: %s, start (no checkpoint yet): %s",
             client.eventhub_name, group, how, "latest" if start == "@latest" else "earliest")
    try:
        with client:
            client.receive(on_event=on_event, on_error=on_error, starting_position=start)
    except KeyboardInterrupt:
        pass
    finally:
        run_totals()


# ---------------- local folder mode (no Event Hub) ----------------
def local_uploader(root):
    """Same layout as Blob, written under a local folder."""
    root = Path(root)
    def up(_container, path_or_bytes, blob_name):
        dest = root / blob_name; dest.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(path_or_bytes, str): dest.write_text(path_or_bytes, encoding="utf-8")
        elif isinstance(path_or_bytes, bytes): dest.write_bytes(path_or_bytes)
        else: shutil.copyfile(path_or_bytes, dest)
    up.local = True
    return up

def run_folder(in_dir, out_dir=None):
    """Process every entity-event .json in in_dir exactly as an Event Hub message (real Syndigo and
    Claude calls). Results go to Blob, or to out_dir when given. Each processed .json is moved to
    in_dir/done or in_dir/failed, so a re-run only picks up new files."""
    in_dir = Path(in_dir)
    files = sorted(p for p in in_dir.glob("*.json") if p.is_file())
    if not files: log.info("no .json files in %s", in_dir); return
    if out_dir: container, uploader = None, local_uploader(out_dir)
    else: container, uploader = blob_container(), upload
    for p in files:
        log.info("event file %s", p.name)
        msgs = split_entities(p.read_text(encoding="utf-8-sig"))      # {"entities": [...]} -> each entity
        failed = not msgs
        for k, body in enumerate(msgs, 1):
            r = handle(body, container, uploader)
            failed |= r.get("status") == "failed"
            rep = r.get("report") or {}
            tag = p.name + (f" [{k}/{len(msgs)}]" if len(msgs) > 1 else "")
            print(f"{tag}: {r.get('status')}  {r.get('name', '')}  {cost_line(rep) if rep else ''}  {r.get('error', '')}")
        sub = in_dir / ("failed" if failed else "done"); sub.mkdir(exist_ok=True)
        dest = sub / p.name
        if dest.exists(): dest = sub / f"{p.stem}_{int(time.time())}{p.suffix}"
        p.rename(dest)
    run_totals()


def fetch_entity(entity_id, etype="supplieritem", session=None):
    """Full entity JSON from entityappservice/get (same shape as the Event Hub message)."""
    body = {"params": {"query": {"id": entity_id, "filters": {"typesCriterion": [etype]}},
                       "fields": {"attributes": ["_ALL"], "relationships": ["_ALL"], "relationshipAttributes": ["_ALL"]},
                       "options": {"maxRecords": 10}}}
    resp = syndigo_post(SYNDIGO_ENTITY_URL, body, session)
    for ent in resp.get("entities") or []:
        if ent.get("id") == entity_id: return ent
    raise RuntimeError(f"{etype} {entity_id} not found")

def run_ids(ids_file, out_dir=None, etype="supplieritem"):
    """LOCAL TESTING ONLY. Entity ids, one per line (blank lines and # comments ignored; a line may
    be "id type" to override the type). Each entity is fetched from Syndigo and processed exactly as
    an Event Hub message. The fetched JSON is saved under <out>/entities/ (or next to the ids file)
    and a summary is written to <out>/ids_summary.csv."""
    import csv
    ids_file = Path(ids_file)
    lines = [l.split("#", 1)[0].split() for l in ids_file.read_text(encoding="utf-8-sig").splitlines()]
    items = [(x[0], x[1] if len(x) > 1 else etype) for x in lines if x]
    if not items: log.info("no ids in %s", ids_file); return
    if out_dir: container, uploader = None, local_uploader(out_dir)
    else: container, uploader = blob_container(), upload
    base = Path(out_dir) if out_dir else ids_file.parent
    edir = base / "entities"; edir.mkdir(parents=True, exist_ok=True)
    rows = []
    for n, (eid, t) in enumerate(items, 1):
        log.info("[%d/%d] %s %s", n, len(items), t, eid)
        try:
            ent = fetch_entity(eid, t)
            (edir / f"{re.sub(r'[^A-Za-z0-9._-]', '_', eid)}.json").write_text(json.dumps(ent, ensure_ascii=False, indent=1), encoding="utf-8")
            r = handle(json.dumps(ent), container, uploader)
        except Exception as e:
            r = {"status": "failed", "error": f"fetch: {type(e).__name__}: {str(e)[:500]}"}
        rep = r.get("report") or {}
        cl = cost_line(rep) if rep else ""
        c = rep.get("cost_usd") or {}
        rows.append({"entity_id": eid, "type": t, "status": r.get("status"), "name": r.get("name", ""),
                     "cost_usd": round(sum(v for k, v in c.items() if k != "calls"), 4) if c else "",
                     "seconds": rep.get("worker_seconds", ""),
                     "error": r.get("error", "") or r.get("table_warning", "")})
        print(f"{eid}: {r.get('status')}  {r.get('name', '')}  {cl}  {r.get('error', '')}")
    with open(base / "ids_summary.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0])); w.writeheader(); w.writerows(rows)
    log.info("summary: %s", base / "ids_summary.csv")
    run_totals()


# ---------------- Blob inbox mode (instead of Event Hub) ----------------
INBOX_PREFIX = os.environ.get("INBOX_PREFIX", "PDFExport/").strip("/") + "/"
ARCHIVE_PREFIX = os.environ.get("INBOX_ARCHIVE_PREFIX", INBOX_PREFIX + "Archive/").strip("/") + "/"
FAILED_PREFIX_IN = os.environ.get("INBOX_FAILED_PREFIX", INBOX_PREFIX + "Failed/").strip("/") + "/"
POLL_SECONDS = float(os.environ.get("INBOX_POLL_SECONDS", "30"))

def inbox_container():
    """Container that holds the PDFExport folder.
    INBOX_URL: the Blob service URL with its SAS (https://<account>.blob.core.windows.net/?sv=...&sig=...)
    plus INBOX_CONTAINER, or a container URL with SAS (https://<account>.blob.core.windows.net/<container>?sv=...).
    The SAS needs read, list, write/create and delete (to move files to Archive)."""
    from azure.storage.blob import BlobServiceClient, ContainerClient
    url = (os.environ.get("INBOX_URL") or "").strip()
    if not url: raise RuntimeError("missing settings: INBOX_URL (Blob service or container URL with SAS)")
    base, _, sas = url.partition("?")
    parts = [p for p in urlparse(base).path.split("/") if p]
    if parts:                                            # container URL (maybe with a folder after it)
        c = ContainerClient.from_container_url(url if not sas else f"{base.split('/' + parts[0])[0]}/{parts[0]}?{sas}")
    else:
        name = os.environ.get("INBOX_CONTAINER")
        if not name: raise RuntimeError("missing settings: INBOX_CONTAINER (INBOX_URL is a service URL)")
        c = BlobServiceClient(account_url=url).get_container_client(name)
    return c

def split_entities(body):
    """One message body -> list of entity messages. Syndigo export files wrap entities as
    {"entities": [ {...}, {...} ]}; a top-level list works too; anything else stays one message."""
    try: obj = json.loads(body)
    except (json.JSONDecodeError, TypeError): return [body]
    if isinstance(obj, dict) and isinstance(obj.get("entities"), list):
        return [json.dumps(e, ensure_ascii=False) for e in obj["entities"] if isinstance(e, dict)]
    if isinstance(obj, list):
        return [json.dumps(e, ensure_ascii=False) for e in obj if isinstance(e, dict)]
    return [body]

def inbox_messages(name, data):
    """A file from PDFExport -> list of message bodies. .json: one entity. .avro (Event Hub Capture):
    the Body of every record."""
    if name.lower().endswith(".avro"):
        try: import fastavro
        except ImportError: raise RuntimeError("an .avro file needs the fastavro package: pip install fastavro")
        import io
        out = []
        for rec in fastavro.reader(io.BytesIO(data)):
            body = rec.get("Body")
            if body: out.extend(split_entities(body.decode("utf-8-sig") if isinstance(body, (bytes, bytearray)) else str(body)))
        return out
    return split_entities(data.decode("utf-8-sig"))

def move_blob(c, src, dest_prefix, data):
    """Move = upload a copy under dest_prefix, then delete the original (works with a SAS)."""
    from azure.storage.blob import ContentSettings
    dest = dest_prefix + src[len(INBOX_PREFIX):] if src.startswith(INBOX_PREFIX) else dest_prefix + src.split("/")[-1]
    if c.get_blob_client(dest).exists():
        stem, dot, ext = dest.rpartition(".")
        dest = f"{stem}_{time.strftime('%Y%m%d%H%M%S')}.{ext}" if dot else f"{dest}_{time.strftime('%Y%m%d%H%M%S')}"
    c.upload_blob(dest, data, overwrite=True,
                  content_settings=ContentSettings(content_type=CT.get(Path(dest).suffix.lower(), "application/octet-stream")))
    c.delete_blob(src)
    return dest

INBOX_WORKERS = max(1, int(os.environ.get("INBOX_WORKERS", "5")))   # inbox files processed at the same time

def run_inbox(out_dir=None, single_pass=False):
    """Watch <INBOX_PREFIX> (default PDFExport/) in the inbox container: process each file like an
    Event Hub message, then move it to Archive/ (all ok) or Failed/ (any message failed).
    Files already under Archive/ or Failed/ are ignored. Up to INBOX_WORKERS files (default 5) are
    processed in parallel; a file being processed is never picked up a second time."""
    from concurrent.futures import ThreadPoolExecutor
    inbox = inbox_container()
    if out_dir: container, uploader = None, local_uploader(out_dir)
    else: container, uploader = blob_container(), upload
    log.info("watching inbox %s/%s every %ss with %d parallel worker(s); done -> %s, failed -> %s",
             inbox.url.split("?")[0], INBOX_PREFIX, POLL_SECONDS, INBOX_WORKERS, ARCHIVE_PREFIX, FAILED_PREFIX_IN)
    busy = set(); busy_lock = threading.Lock()

    def one_file(name):
        fname = name.split("/")[-1]
        _TL.tag = fname
        _TL.short = (fname[:8] if INBOX_WORKERS > 1 else "")
        data = None
        try:
            data = inbox.download_blob(name).readall()
            msgs = inbox_messages(name, data)
            progress(f"inbox file {name}: {len(msgs)} message(s)")
            statuses = []
            for k, body in enumerate(msgs, 1):
                if len(msgs) > 1: _TL.tag = f"{fname} [{k}/{len(msgs)}]"
                r = handle(body, container, uploader)
                rep = r.get("report") or {}
                statuses.append(r.get("status"))
                print(f"{current_tag()}: {r.get('status')}  {r.get('name', '')}  {cost_line(rep) if rep else ''}  "
                      f"{r.get('error', '')}", flush=True)
            _TL.tag = fname
            ok = msgs and all(s != "failed" for s in statuses)
            dest = move_blob(inbox, name, ARCHIVE_PREFIX if ok else FAILED_PREFIX_IN, data)
            progress(f"moved to {dest}")
        except Exception as e:
            log.error("inbox file %s: %s: %s", name, type(e).__name__, str(e)[:500])
            if data is not None:                      # read but unusable: park it in Failed/
                try:
                    dest = move_blob(inbox, name, FAILED_PREFIX_IN, data); progress(f"moved to {dest}")
                except Exception as e2:
                    log.error("could not move %s: %s", name, e2)   # left in place; next pass retries
        finally:
            _TL.tag = None; _TL.short = ""
            with busy_lock: busy.discard(name)

    pool = ThreadPoolExecutor(max_workers=INBOX_WORKERS, thread_name_prefix="inbox")
    try:
        while True:
            try:
                names = sorted(b.name for b in inbox.list_blobs(name_starts_with=INBOX_PREFIX)
                               if not b.name.endswith("/") and not b.name.startswith((ARCHIVE_PREFIX, FAILED_PREFIX_IN))
                               and (b.size or 0) > 0)
            except Exception as e:
                log.error("could not list the inbox: %s: %s", type(e).__name__, str(e)[:300]); names = []
            futures = []
            for name in names:
                with busy_lock:
                    if name in busy or (len(busy) >= INBOX_WORKERS and not single_pass): continue   # running / all busy
                    busy.add(name)
                futures.append(pool.submit(one_file, name))
            if single_pass:
                for f in futures: f.result()
                break
            time.sleep(POLL_SECONDS if not futures else min(POLL_SECONDS, 10))
    except KeyboardInterrupt:
        pass
    finally:
        pool.shutdown(wait=True)
        run_totals()


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Event Hub worker; --folder / --once for local runs")
    ap.add_argument("--folder", help="folder of entity-event .json files to process instead of Event Hub")
    ap.add_argument("--out", help="write results to this local folder instead of Blob (also in Event Hub mode)")
    ap.add_argument("--once", help="process one PDF URL or local PDF path")
    ap.add_argument("--ids", help="LOCAL TESTING: text file of entity ids; each is fetched from Syndigo and processed")
    ap.add_argument("--inbox", action="store_true", help="watch the Blob inbox folder (INBOX_URL, PDFExport/) instead of Event Hub")
    ap.add_argument("--single-pass", action="store_true", help="with --inbox: process the files there now, then stop")
    ap.add_argument("--type", default="supplieritem", help="with --ids: entity type (default supplieritem)")
    a = ap.parse_args()
    # cost log on this computer: in --out, else next to the ids file / events folder (Blob mode)
    if a.out: COST_LOG = str(Path(a.out) / "cost_log.csv"); PROCESSING_LOG = os.environ.get("PROCESSING_LOG") or str(Path(a.out) / "processing_log.jsonl")
    elif a.ids: COST_LOG = str(Path(a.ids).resolve().parent / "cost_log.csv")
    elif a.folder: COST_LOG = str(Path(a.folder) / "cost_log.csv")
    if not a.out and (a.ids or a.folder or a.once):          # Blob mode from this computer
        RESULTS_DIR = str((Path(a.ids).resolve().parent if a.ids else Path(a.folder) if a.folder else Path(".")) / "_results")
    use_inbox = a.inbox or (os.environ.get("INBOX_URL") and not (a.ids or a.folder or a.once))
    if use_inbox and not a.out:
        COST_LOG = COST_LOG or str(HERE / "cost_log.csv"); RESULTS_DIR = str(HERE / "_results")
    if a.ids: run_ids(a.ids, a.out, a.type)
    elif use_inbox: run_inbox(a.out, a.single_pass)
    elif a.folder: run_folder(a.folder, a.out)
    elif a.once:
        c, up = (None, local_uploader(a.out)) if a.out else (blob_container(), upload)
        print(json.dumps(handle(json.dumps({"url": a.once}), c, up), indent=1))
    else:
        main(a.out)                               # Event Hub; --out writes files locally instead of Blob
