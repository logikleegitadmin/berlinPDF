"""Processing report: one HTML page built from processing_log.jsonl (one line per processed item,
written by worker.py).

    python report.py                      # rebuild processing_report.html next to this file
    python report.py --log x.jsonl --html y.html
    python report.py --serve 8080         # small web page on this machine, rebuilt on every visit

The page is self-contained (no internet needed): summary tiles, a search box, a status filter
and a sortable table with item id, time taken, cost per step, total cost and generated files.
"""
import argparse, html, json, os, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOG = Path(os.environ.get("PROCESSING_LOG", HERE / "processing_log.jsonl"))
HTML_OUT = Path(os.environ.get("REPORT_HTML", HERE / "processing_report.html"))
TITLE = os.environ.get("REPORT_TITLE", "Berlin tech-spec pipeline - processing log")


def read_log(path=LOG):
    rows = []
    p = Path(path)
    if not p.exists(): return rows
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line: continue
        try: rows.append(json.loads(line))
        except json.JSONDecodeError: continue           # a half-written last line is skipped
    return rows


PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
:root{--bg:#f6f7f9;--card:#fff;--ink:#1d2330;--mute:#667085;--line:#e4e7ec;--ok:#1a7f4b;--rev:#b25e09;--bad:#c4320a;--acc:#1f4e9c}
*{box-sizing:border-box}body{margin:0;font:14px/1.45 -apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;background:var(--bg);color:var(--ink)}
header{padding:20px 28px 8px}h1{font-size:20px;margin:0 0 4px}.sub{color:var(--mute);font-size:12.5px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;padding:12px 28px}
.tile{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px}
.tile .k{color:var(--mute);font-size:12px}.tile .v{font-size:22px;font-weight:600;margin-top:2px;font-variant-numeric:tabular-nums}
.bar{display:flex;gap:10px;flex-wrap:wrap;align-items:center;padding:6px 28px 10px}
.bar input,.bar select{font:inherit;padding:7px 10px;border:1px solid var(--line);border-radius:8px;background:#fff}
.bar input{min-width:260px}.count{color:var(--mute);font-size:12.5px;margin-left:auto}
.wrap{padding:0 28px 28px;overflow-x:auto}
table{border-collapse:collapse;width:100%;background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:hidden}
th,td{padding:8px 10px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top;white-space:nowrap}
th{background:#f0f2f5;font-size:12px;color:#344054;cursor:pointer;user-select:none;position:sticky;top:0}
th.num,td.num{text-align:right;font-variant-numeric:tabular-nums}th .ar{color:#98a2b3;font-size:10px}
tr:hover td{background:#fafbfc}td.files{white-space:normal}td.note{white-space:normal;min-width:200px;max-width:380px;word-break:break-word}
td.files div{white-space:nowrap;font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px}
.st{display:inline-block;padding:1px 8px;border-radius:999px;font-size:12px;font-weight:600}
.st.ok{background:#e7f6ee;color:var(--ok)}.st.needs_review{background:#fdf1e3;color:var(--rev)}.st.failed{background:#fdebe6;color:var(--bad)}
.note{color:var(--mute);font-size:12.5px}.empty{padding:40px;text-align:center;color:var(--mute)}
.id{font-weight:600}.type{color:var(--mute);font-size:12px}
</style></head><body>
<header><h1>__TITLE__</h1><div class="sub">Generated <span id="gen"></span> &middot; times shown in your local time zone</div></header>
<section class="tiles" id="tiles"></section>
<div class="bar">
  <input id="q" type="search" placeholder="Search item id, file name, error...">
  <select id="st"><option value="">All statuses</option><option value="ok">ok</option><option value="needs_review">needs review</option><option value="failed">failed</option></select>
  <select id="ty"><option value="">All types</option></select>
  <span class="count" id="count"></span>
</div>
<div class="wrap"><table><thead><tr id="hd"></tr></thead><tbody id="bd"></tbody></table></div>
<script>
const ROWS = __DATA__;
const GEN = __GEN__;
const money = v => (v == null || v === "") ? "" : "$" + Number(v).toFixed(3);
const secs = v => { if (v == null || v === "") return ""; v = Number(v); return v < 90 ? v.toFixed(0) + "s" : (v/60).toFixed(1) + " min"; };
const when = v => { if (!v) return ""; const d = new Date(v); return isNaN(d) ? v : d.toLocaleString(); };
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const COLS = [
  ["time", "Processed", r => when(r.time), "", r => r.time || ""],
  ["item", "Item ID", r => `<div class="id">${esc(r.item_id)}</div><div class="type">${esc(r.entity_type || "")}</div>`, "", r => r.item_id || ""],
  ["status", "Status", r => `<span class="st ${esc(r.status)}">${esc((r.status || "").replace("_", " "))}</span>`, "", r => r.status || ""],
  ["total_s", "Time taken", r => secs(r.seconds_total), "num", r => r.seconds_total ?? -1],
  ["front_s", "Front view time", r => secs(r.seconds_front_view), "num", r => r.seconds_front_view ?? -1],
  ["out_s", "Outline time", r => secs(r.seconds_outline), "num", r => r.seconds_outline ?? -1],
  ["legal_s", "Legal time", r => secs(r.seconds_legal), "num", r => r.seconds_legal ?? -1],
  ["front_c", "Front view cost", r => money(r.cost_front_view), "num", r => r.cost_front_view ?? -1],
  ["out_c", "Outline cost", r => money(r.cost_outline), "num", r => r.cost_outline ?? -1],
  ["legal_c", "Legal cost", r => money(r.cost_legal), "num", r => r.cost_legal ?? -1],
  ["total_c", "Total cost", r => `<b>${money(r.cost_total)}</b>`, "num", r => r.cost_total ?? -1],
  ["files", "Generated files", r => (r.files || []).map(f => `<div>${esc(f)}</div>`).join(""), "files", r => (r.files || []).join(" ")],
  ["note", "Note", r => esc(r.error || r.review_reason || ""), "note", r => r.error || r.review_reason || ""],
];
let sortKey = "time", sortDir = -1;
document.getElementById("gen").textContent = when(GEN);
const types = [...new Set(ROWS.map(r => r.entity_type).filter(Boolean))].sort();
const tySel = document.getElementById("ty");
types.forEach(t => tySel.insertAdjacentHTML("beforeend", `<option>${esc(t)}</option>`));
function tiles(rows) {
  const n = rows.length, cost = rows.reduce((a, r) => a + (Number(r.cost_total) || 0), 0);
  const t = rows.filter(r => r.seconds_total != null), avgT = t.length ? t.reduce((a, r) => a + Number(r.seconds_total), 0) / t.length : 0;
  const c = s => rows.filter(r => r.status === s).length;
  const items = [["Items processed", n], ["ok", c("ok")], ["Needs review", c("needs_review")], ["Failed", c("failed")],
                 ["Total cost", "$" + cost.toFixed(2)], ["Avg cost / item", n ? "$" + (cost / n).toFixed(3) : "-"], ["Avg time / item", n ? secs(avgT) : "-"]];
  document.getElementById("tiles").innerHTML = items.map(([k, v]) => `<div class="tile"><div class="k">${k}</div><div class="v">${v}</div></div>`).join("");
}
function render() {
  const q = document.getElementById("q").value.toLowerCase(), st = document.getElementById("st").value, ty = tySel.value;
  let rows = ROWS.filter(r => (!st || r.status === st) && (!ty || r.entity_type === ty) &&
    (!q || JSON.stringify([r.item_id, r.entity_id, r.files, r.error, r.review_reason, r.source, r.description]).toLowerCase().includes(q)));
  const col = COLS.find(c => c[0] === sortKey), key = col[4];
  rows.sort((a, b) => { const x = key(a), y = key(b); return (x < y ? -1 : x > y ? 1 : 0) * sortDir; });
  document.getElementById("hd").innerHTML = COLS.map(c => `<th class="${c[3] === "num" ? "num" : ""}" data-k="${c[0]}">${c[1]} <span class="ar">${c[0] === sortKey ? (sortDir < 0 ? "▼" : "▲") : ""}</span></th>`).join("");
  document.querySelectorAll("#hd th").forEach(th => th.onclick = () => { const k = th.dataset.k; sortDir = k === sortKey ? -sortDir : -1; sortKey = k; render(); });
  document.getElementById("bd").innerHTML = rows.length ? rows.map(r => "<tr>" + COLS.map(c => `<td class="${c[3]}">${c[2](r)}</td>`).join("") + "</tr>").join("")
    : `<tr><td class="empty" colspan="${COLS.length}">No items yet</td></tr>`;
  document.getElementById("count").textContent = `${rows.length} of ${ROWS.length} items`;
  tiles(rows);
}
["q", "st", "ty"].forEach(id => document.getElementById(id).addEventListener("input", render));
render();
</script></body></html>
"""


def build_html(rows):
    data = json.dumps(rows, ensure_ascii=False).replace("</", "<\\/")
    gen = json.dumps(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    return PAGE.replace("__TITLE__", html.escape(TITLE)).replace("__DATA__", data).replace("__GEN__", gen)


def write_report(log=LOG, out=HTML_OUT):
    text = build_html(read_log(log))
    out = Path(out); tmp = out.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8"); tmp.replace(out)     # never leave a half-written page
    return out


def serve(port, log=LOG):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path not in ("/", "/index.html", "/report"):
                self.send_error(404); return
            body = build_html(read_log(log)).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers(); self.wfile.write(body)
        def log_message(self, *a): pass

    print(f"report on http://0.0.0.0:{port}/  (Ctrl+C to stop)", flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), H).serve_forever()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--log", default=str(LOG)); ap.add_argument("--html", default=str(HTML_OUT))
    ap.add_argument("--serve", type=int, metavar="PORT", help="serve the page on this port instead of writing a file")
    a = ap.parse_args()
    if a.serve: serve(a.serve, a.log)
    else: print("written", write_report(a.log, a.html))
