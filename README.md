# Front View + Outline pipeline (Claude API), version 2, 18 Dec 2026

Turns packaging spec PDFs (bottles, jars, jugs, tubes, caps, closures, pumps, sprayers, pails)
into three JPGs each:
- `Front Views/<name> - Front View.jpg`: the front view with its dimensions only
- `Outlines/<name> - Outline.jpg`: the outer edge of the same view
- `Outline Review/<name> - Compare.jpg`: both side by side, for review

## Setup and run
```
pip install anthropic pymupdf opencv-python-headless pillow numpy openpyxl "qrcode[pil]"
export ANTHROPIC_API_KEY=sk-ant-...
python pipeline.py input_pdfs/ output/                       # whole folder
python pipeline.py input_pdfs/ output/ --limit 10            # trial run on 10 files
python pipeline.py input_pdfs/ output/ --reuse old_out1/ old_out2/   # reuse earlier results
```
`output/report.jsonl` logs every decision (page, crop box, box checks, reviews, outline method,
trace points). Files marked `needs_human` failed their checks and should be looked at.
`output/_check/` holds the red outline overlays Claude checked.

## How the work is split
| Step | Done by | File |
|---|---|---|
| 0. Duplicate / earlier result? (same drawing, other timestamp or supplier prefix) | code | `pipeline.py: base_name, find_previous` |
| 1. Page (1, else 2, else 3), view, crop box, rotation, options | Claude, on a page image with a grid in PDF points | `pick_crop` |
| 2. Second look at the drawn box (catches grid misreads) | Claude | `check_box` |
| 3. Crop, remove titles/callouts/leaders/red markers, edge cleanup, vector outline | code | `make2.py` |
| 4. Remove sheet-border lines | code | `deframe.py`, `deframe_one.py` |
| 5. Review the Front View: cut off? lost values? orientation? leftovers? | Claude, on a grid in % of the image | `review_front` |
| 6. Apply fixes: widen box, keep all text, rotate, white-outs, leader lines, colour removal, darken | code | `make2.py`, `postfix.py` |
| 7. Outline: vector, else automatic from pixels with a Claude ROI, else Claude trace (half + mirror for symmetric parts) | code + Claude | `rasteroutline.py`, `trace.py`, `plan_outline` |
| 8. Check the outline overlay, retry with feedback | Claude | `check_trace` |
| 9. Compare image | code | `compare.py` |

## What is new in version 2 (learned on the New set batches)
- **Closures:** the front view is the upright cross-section. Phoenix sheets: drawing on page 2,
  bottom-right section; Aptar tube tops: Section A-A on page 1. Closures always keep all text
  (`--keepall`), otherwise labels like "E (@ midpoint)" disappear.
- **Box check:** the crop box is drawn on the page and checked again before cropping. Grid labels
  sit just right of their line; misreading them made boxes 10-20% off.
- **Lost values:** arrows with no value now trigger a rebuild that keeps all text, instead of
  deleting the arrow.
- **Image-space fixes** (`postfix.py`): white-out rectangles and thick lines in image fractions
  (leader lines that end at nothing, "Seal Surface" callouts, pieces of 3D renders), coloured
  watermark removal, darkening faint scans, re-trim.
- **Automatic raster outline** with a Claude-chosen ROI before falling back to tracing.
- **Mirrored tracing** for symmetric parts: Claude gives the right half and the centre line.
- **Duplicates and reuse:** same drawing with another timestamp, " (1)" or a supplier prefix
  (e.g. `Containers_Cans_Beverage Cans_4767-0103C`) is copied instead of processed again.
- **Compare image** for every file, including vector outlines; very wide caps are scaled to
  8000 px so they can be viewed.

## Known limits
- Watermarks that cross the part's own lines (e.g. "CONFIDENTIAL") are lightened, not removed.
- Values that are cut off in the PDF itself stay cut off.
- The raster outline can miss thin necks; the overlay check sends those to tracing.
- Tested: all code steps, and the full flow with mocked Claude answers. The real Claude calls
  have not been run here (no API key in this workspace). Test on 10-20 PDFs (`--limit`) against
  the approved folders before a full run.

## Cost
About 6-10 Claude calls per PDF (more for hard files). Images dominate the input. The rules are
a cached system prompt. For hundreds of files the first step (crop boxes) can go through the
Message Batches API at about half price. Check current models and prices at
https://docs.claude.com.

## Cost log (v2.2)
Every Claude call is logged with its file name:
- `output/cost_log.csv`: one row per call: time, file, stage (`front_view` or `outline`),
  step (crop, box_check, review, outline, check), model, input / cache-write / cache-read /
  output tokens, cost in US$. Appended across runs.
- `output/cost_summary.csv`: per file for this run: front view $, outline $, total $, calls,
  plus TOTAL and AVERAGE per file rows.
- `report.jsonl` also carries `cost_usd` per file, and the console prints it per file.

Prices are set with environment variables in US$ per million tokens (check the current price
list for your model on https://docs.claude.com first):
```
export PRICE_INPUT=5
export PRICE_OUTPUT=25
```
Cache writes are charged at 1.25x the input price and cache reads at 0.1x. Files that were
copied as duplicates or reused cost $0. Compare the totals with the Usage page in the Claude
Console after a run.

## Legal language extraction (v2.5)
```
python pipeline.py input_pdfs/ output/ --legal-only      # only legal language, no images
python pipeline.py input_pdfs/ output/ --legal           # images and legal language
```
Writes `output/Legal Language.xlsx` (one row per PDF: folder, file, supplier, legal language
quoted as printed, type of notice, language, how it was read, notes; plus a Method tab) and
`output/legal.jsonl`. Re-running adds to legal.jsonl; the Excel file always shows the latest
result per file.

How it works (`legal.py`):
- Text layer read per page. Pages with no text or with cipher glyphs (non-embedded fonts) are
  treated as scans: OCR with tesseract in 4 orientations as a hint (install tesseract for this;
  without it Claude reads the image only).
- One Claude call per PDF with the rules, the text and the page images (first 5 pages). Claude
  can ask for up to 4 zoomed crops of small notice or name boxes; a second call re-reads them.
- Code checks every quote against the text layer and replaces it with the exact printed span.
  A quote that is not found word-for-word is kept and flagged in Notes.
- Supplier names are mapped to today's legal entity with the list in `legal.py` (ACQUIRED).
- Duplicates in the same run reuse the first file's result.
- Cost and time are logged as stage `legal` in cost_log.csv / cost_summary.csv.

## One-view guards (v2.6)
Learned on 9-5586-PJ (Benefiber), where the crop took in the side view, bottom view and lip
detail, and the words were drawn as line strokes:
1. **Size check (code):** a box over 60% of the page, or one holding more than one part-sized
   drawing, is sent back to Claude with that finding.
2. **Crop preview:** the box check shows the page with the box AND the crop on its own, and
   asks for exactly one view of one part (`one_view`).
3. **Re-crop from review:** the review can report `extra_views`; the crop is redone instead of
   blanking areas.
4. **Stroke-text sheets** (few real words, many line paths): Claude marks callout text boxes and
   one point on each leader line on a zoomed crop (grid in page points); they are removed from
   the PDF itself (`--white`, `--strip`). Later review leftovers go through the same step.
`report.jsonl` records `size_checks`, `box_checks`, `recrop`, `stroke_text` and `strip0`.

## Fixes from 8oz Boston Round (v2.7)
- `make2.py`: leader-removal probes that fall within 10 pt of a large filled shape are skipped,
  and probes are applied one at a time. Applied together, the PDF library deleted the whole
  bottle body (it was drawn as a white-filled shape) although no probe touched it.
- `postfix.py --decolor`: coloured overlays (highlight circles, blue leader lines) are removed,
  then the part's own lines are re-joined where a coloured line crossed them (bridges follow the
  line direction; thick fills are rejected so corners don't turn into black wedges).
- `postfix.py --darken`: faint background grids (grey above 200) are whitened before darkening;
  CAD sheets flagged too faint now get gamma 2.5 instead of 1.6.
- `make2.py` vector outline: coloured paths (highlight circles, blue leader lines) are left out
  when the part itself is drawn in black/grey.
- `pipeline.py`: the vector outline is no longer trusted blindly; Claude compares it with the
  front view (`check_vector`), and a rejected one goes to the automatic/traced outline steps.

## Fixes from the 29-file comparison (v2.9)
- **All coordinates Claude gives are now % of the image it sees** (crop box, white boxes, box
  corrections, strip points). In points, Claude often answered in image pixels: 13 of 29 boxes
  were 1.3-2x the page and landed on the wrong area. Code converts % to points.
- Size check also rejects a box that is only a sliver of the page.
- Review field `wrong_crop`: the crop is picked again from the whole page, with the reason.
- Review field `artwork_boxes` + `postfix.py --art`: clears decoration artwork inside the part
  (holiday jars), keeping thin straight lines (outline, label panel).
- `lost_values` now also drops the first crop's blanking boxes (they had hidden values).

## Berlin spec sheet + outline SVG (v3.0)
For every PDF the pipeline now also writes (turn off with `--no-sheet`):
- `Spec Sheets/<name>.pdf`: one A4 landscape page in the Berlin tech-spec layout: logo and
  description (top left), BERLINPACKAGING.COM / 1.800.2.BERLIN and a QR code (top right), the
  front view in the framed middle area, the attribute table (right), and at the bottom Berlin's
  confidentiality notice followed by any legal text found in the supplier PDF.
- `Outline SVG/<name> - Outline.svg`: the outline as a vector path.
Description, table values and QR link are placeholders in `spec_sheet.py` (TITLE, HEADER_ROW,
FIELDS, QR_URL); `make_sheet()` takes them as arguments so they can be filled later.
The legal step runs automatically when sheets are made. Needs `pip install "qrcode[pil]"`.
The JPGs are still written: the review steps and the Compare image use them.
Stand-alone: `python spec_sheet.py front.jpg outline.jpg out.pdf out.svg --legal "notice text"`

## Fixes from Review 1.0 (v3.1)
- `protect.py` (new): finds the part's silhouette edge. `make2.py --white` and `postfix.py`
  (`--rects`, `--lines`, `--art`) never erase those pixels any more. Erase boxes chosen by eye
  had cut walls, corners, necks and the sprayer nozzle (16oz gasket, AD10817A, TR343,
  center-fill 85oz, top-handle 128oz).
- `postfix.py --autodecolor` (always on in the pipeline): coloured marks are removed whenever the
  part is drawn in black/grey, even if the review did not flag them (blue highlight circle on
  16oz_br, green APPROVED stamp on 125OB2SS38L400, magenta centre line on SR-013947). Sheets
  where the part itself is coloured are left alone.

## v3.2
- PDF annotations are no longer rendered (`annots=False` in make2.py, pipeline.py, legal.py):
  review stamps ("APPROVED By shane..."), sticky notes and ink circles added in a PDF viewer are
  not part of the drawing. On 125OB2SS38L400 the APPROVED stamp sat across the jar; blanking it
  cut the jar in two.

## v3.3: chat-only steps added to the code
- Scans: `--clean auto` picks the whitening threshold from the paper colour (chat used
  170/200/225/230 by eye; a fixed 170 erased faint pencil-grey lines).
- White lines drawn on a dark coloured fill (navy neck-detail disks) are turned black before
  the fill is removed, so the neck finish is kept; the fill's anti-aliased rim is cleared.
- Output names drop a doubled ".pdf" ("x.pdf.pdf" -> "x - Front View.jpg"), as in chat.
- Radius callouts: removed on CAD drawings, KEPT on scanned drawings (with arrows and centre
  marks), per the user's decision of 21 Dec 2026. The review is told which kind the sheet is.

## Event Hub worker (v3.4)
`worker.py` receives Event Hub messages with a PDF URL, runs the pipeline on that one file and
uploads the spec-sheet PDF, the outline SVG and `result.json` to Azure Blob. See `DEPLOY.md`
(Azure Container Apps), `Dockerfile` and `requirements.txt`.

## v3.5: product-photo fallback (sheets with no drawing)
- Rules: pallet / case / packout drawings are never the part's front view.
- When no dimensioned view is found on pages 1-3, `photo_fallback.py` lists the embedded photos
  with a clean background (transparency mask, or plain white border). Claude picks the photo of
  the single closed product from a numbered contact sheet (1 call, logged as front_view), and
  says whether to mirror one half (wire handle or other one-sided bulge).
- Front view = that photo on white. Outline = the photo mask's outer edge; checked by Claude
  (`check_trace`); if it fails, retried mirrored from the left, then the right.
- Always marked `needs_human` ("photo used ... front view has no dimensions"); the spec sheet
  and SVG are still made, and the worker reports `needs_review`.
- `--no-photo` turns the fallback off (file is then only marked for review, as before).
- Cost: 1 call to pick the photo + 1-3 outline checks, about the same as one normal crop step.
- Photo fallback also accepts photos on any plain single-colour background (e.g. the navy behind
  the 3W Plastics cover), with the background fringe removed; a top-view photo is used when it
  is the only photo of the part (lids, covers).
- Worker: Syndigo entity events are resolved to the PDF via `rsAssetService/getasseturl`
  (settings `SYNDIGO_USER_ID`, `SYNDIGO_AUTH_CLIENT_ID`, `SYNDIGO_AUTH_CLIENT_SECRET`); see DEPLOY.md.
- Local full-flow runs: settings go in `.env` (copy `.env.example`); see DEPLOY.md.
- `python worker.py --folder events_in --out local_out`: entity JSON files instead of Event Hub,
  real Syndigo and Claude calls, results in a local folder (or Blob without `--out`).
- Spec-sheet title: the worker takes `attrautopopulatedlongdescription` from the entity and passes
  it to the pipeline in a sidecar `<name>.meta.json` next to the PDF (`{"description": "..."}`).
  Without it the title stays "Product description". For local runs you can put the same sidecar
  next to a PDF in `input_pdfs/`. Attribute name can be changed with `DESCRIPTION_ATTR`.
- RETAIL PRODUCT ID row: from `attrberlinretailproductid` (sidecar key `retail_product_id`;
  attribute name can be changed with `RETAIL_ID_ATTR`). Missing value -> "-".
- Spec-sheet table rows (below RETAIL PRODUCT ID) are dynamic (worker):
  1. entity `attrbareitemlevelhierarchy`, e.g. "Level Hierarchy>>Primary Packaging>>...>>All Other Bottles",
     is used as is in an `exact` filter on `refattrtsclassificationpath`;
  2. `api/entityappservice/get` for `refberlintechspecpdfconfiguration` entities whose
     `refattrtsclassificationpath` matches (same headers/auth as getasseturl; cached 1 h per hierarchy);
  3. one row per configuration entity, sorted by `refattrtsdisplaysequence`, label
     `refattrtspropertydisplayname`; value: Standard -> entity attribute named in
     `refattrtssyndioattributekey`; Combination -> `refattrtscombinationlogic` with every `[attr]`
     replaced by that attribute's value (text outside [] kept). Multi-values joined with ", ",
     unit added when the value has one, missing -> "-".
  If the hierarchy or configuration is missing, no rows are drawn (only RETAIL PRODUCT ID; the
  table area stays empty) and the result is `needs_review` with `table_warning` in result.json. Rows passed via the sidecar key `fields`.
- Colour removal (`--decolor`/`--autodecolor`) keeps the sheet's DIMENSION colour: a hue whose
  pixels form 6+ glyph-sized blobs (digits) is text, so blue dimensions on VPET scans stay, while
  highlight circles, centre lines and dot patterns of other colours are still removed.
- Combination rows: a value's unit is added only when the logic doesn't already write it right
  after the placeholder (fixes "251.3748 mlml"); a part between separators (/ , ; |) whose
  attributes are all empty is dropped with its static text (fixes "Terephthalate /%").
- LOCAL TESTING: `python worker.py --ids ids.txt --out local_out` — a text file of entity ids
  (one per line; `#` comments; optional "id type" per line, default `--type supplieritem`). Each
  entity is fetched with `entityappservice/get` and processed like an Event Hub message. Fetched
  JSON goes to `local_out/entities/`, a summary to `local_out/ids_summary.csv`.
- Worker console: the pipeline's per-file cost/time line is shown, then one summary line per
  entity and a run total. With `--out`, every Claude call is appended to `<out>/cost_log.csv`
  and `ids_summary.csv` has cost_usd and seconds per entity. On Azure the cost is in result.json.
- Spec sheet: supplier legal text printed in ALL CAPS is shown in sentence case (only when 80%+
  of its letters are capitals). Company suffixes/codes (LLC, Inc, Corp, USA ...), dotted
  initialisms (N.E.W.), words with digits and the supplier name keep their form. The Excel file
  and legal.jsonl keep the text exactly as printed.
- Graph-paper backgrounds (Classic Containers sheets): make2.py finds 30+ thin light-grey straight
  stroke lines in the crop and whitens them in the image. All other paths and text are drawn to a
  protection mask first, so dimension lines and the part are never cut where the grid crossed them.
  (The grid sits in a reusable PDF block, so removing it from the PDF itself does not work.)
  `grid_lines` in make2's report = how many were found.
- Navy highlight disk around the neck (Classic Containers): an artwork box that is mostly one
  solid colour fill is handed to colour removal instead of artwork clearing, so the neck finish
  drawn inside the disk is kept; the review is told such a disk is a coloured mark, not artwork.
  Dimension-colour detection now ignores dashed lines (slanted or same-size dashes), so a navy
  dashed detail circle no longer makes navy count as a dimension colour.
- Eraser boxes (`--strip`, automatic leader probes) that touch the part outline: a radius leader
  ending on the bottle wall made MuPDF delete the whole wall (Vetri Speciali DOPPIO LITRO: left
  neck-to-body wall lost via the R450/R85/R106 leaders). Part-outline paths (thick line width)
  a probe touched and that disappeared are now drawn back from their saved geometry
  (`part_restored` in make2's report).
- Detail callout circles (the "A" circle around a neck finish, user decision 24 Dec 2026): found by
  geometry (a closed chain of segments at one radius, 8-170 pt, with a single capital letter just
  outside), whitened in the image with all other lines and text protected; the letter is removed.
  Skipped with `--keepall`. `detail_circles` in make2's report.
- Tilted scans: `postfix.py --deskew` (always on in the pipeline) measures the angle of long
  near-horizontal/vertical lines; when they agree on a tilt of 0.25-8 deg, the image is rotated
  straight with white corners (e.g. DWG00813 50ML cap, 1.44 deg). CAD drawings measure 0 and are
  unchanged. Applied before trimming, so the raster outline made from the front view is straight too.
- Crop reaching the sheet edge (Tecnocap 1-CT-89-003): the drawing border (one rectangle around
  almost the whole page) is removed, with everything in the margin outside it (zone letters and
  numbers, centring arrows). Text lines cut by the crop edge are removed (notes, title block),
  except dimension values (short lines with a number inside the crop), labels next to them
  ("CAP HEIGHT") and 1-3 character labels (A, B, H). Pictures cut by the crop edge (supplier logo)
  are removed; a page scan contains the crop and is kept. Report keys: `frame_removed`,
  `cut_text_lines`, `cut_images`.
- Outline SVG standardised: the path follows the centre of the drawn outline, the shape is scaled
  so its longest side is 1000 units, the stroke is 4 units in every file (`SVG_SIZE`, `SVG_STROKE`
  in spec_sheet.py), and the canvas is cropped to the shape (half a stroke around it, no margins).
- Delivered names (worker): `<attrberlinbuyitemid>_berlintechspec.pdf` (spec sheet) and
  `<attrberlinbuyitemid>_berlintechspec.svg` (outline), in `output/<attrberlinbuyitemid>/`;
  entity name instead of the id when the id is missing. Suffix setting: `OUTPUT_SUFFIX`.
  The optional review JPGs (`UPLOAD_JPG=1`) keep their " - Front View.jpg" style names.
- Worker also delivers the front view image: `<attrberlinbuyitemid>_berlintechspec.jpg`, next to
  the `.pdf` and `.svg` of the same name.
- Deliverables by entity type (worker; names unchanged, `<attrberlinbuyitemid>_berlintechspec`):
  `supplieritem`, `solutionbuyitem` -> spec sheet `.pdf` + front view `.jpg` (pipeline run with
  `--no-outline`: no outline Claude calls); `bareitem` -> outline `.svg` only (run with
  `--no-sheet`: no spec sheet, no legal step, no table lookup). Other types get all three.
  Edit `DELIVER` in worker.py to change this. New pipeline option `--no-outline`; `--no-sheet` now
  still makes the SVG.
- Azure Blob delivery: leave out `--out` (`python worker.py --ids ids.txt`, `--folder`, `--once`,
  or Event Hub mode). Needs `STORAGE_CONNECTION_STR` (or `STORAGE_ACCOUNT_URL` + login) and
  `OUTPUT_CONTAINER` in `.env`; the container must already exist (files are only put into it);
  each upload is printed.
  Files go to `<container>/output/<id>/`, errors to `<container>/failed/`. The cost log and
  ids_summary.csv are still written locally, next to the ids file / in the events folder.
- Blob access with a SAS key: either `STORAGE_CONTAINER_SAS_URL=https://<account>.blob.core.windows.net/<container>?sv=...&sig=...`
  (container from the URL), or `STORAGE_ACCOUNT_URL` + `STORAGE_SAS_TOKEN` (the sv=...&sig=... part)
  + `OUTPUT_CONTAINER`. The SAS needs write rights on blobs (sp includes `c`/`w`); Event Hub mode
  also needs rights on the checkpoint container (use the account form).
- Blob layout: delivered files go to the container ROOT (`<id>_berlintechspec.pdf/.jpg/.svg`).
  result.json / failure JSON is not uploaded unless `RESULT_PREFIX` is set (e.g. `_results`);
  runs from this computer keep it locally in `_results/` (next to the ids file, in the events
  folder, or in the `--out` folder). `OUTPUT_PREFIX` can still put the files under a folder.
- Event Hub checkpoints (`python worker.py`): `CHECKPOINT_MODE=file` (default when
  CHECKPOINT_CONTAINER is not set) keeps progress in `eventhub_checkpoints.json` next to worker.py
  — LOCAL TESTING ONLY; `blob` (default when CHECKPOINT_CONTAINER is set) for the server; `none`
  keeps nothing. `START_FROM=earliest|latest` (default earliest) applies where no checkpoint exists
  yet. `python worker.py --out local_out` reads Event Hub but writes the files locally.
- Worker progress lines: every step prints a timestamped line (event received, entity, Syndigo
  download link, download size, table configuration, pipeline start, delivery, Syndigo retries),
  tagged with partition and event number in Event Hub mode (`p1 #0`).
- Blob inbox mode (instead of Event Hub): `python worker.py --inbox` (or just `python worker.py`
  when `INBOX_URL` is set). Watches `PDFExport/` (INBOX_PREFIX) every 30 s (INBOX_POLL_SECONDS);
  each `.json` file = one entity, each `.avro` (Event Hub Capture) = its records' Body. After
  processing, the file moves to `PDFExport/Archive/` (INBOX_ARCHIVE_PREFIX), or to
  `PDFExport/Failed/` (INBOX_FAILED_PREFIX) if a message failed. `--single-pass` processes what is
  there and stops. Settings: `INBOX_URL` = Blob service URL with SAS (+ `INBOX_CONTAINER`) or a
  container URL with SAS; the SAS needs read, list, write/create and delete. Output files still go
  to the output container (STORAGE_* settings) or `--out`.
- Export file shape `{"entities": [ {...}, ... ]}` (also a plain list): every entity in the file is
  processed (inbox .json, .avro bodies, and `--folder`); the file is archived when all succeed,
  else moved to Failed/. Unknown shapes now report their top-level keys.
- Naming: `bareitem` outputs use `attrbareitemididentifier` (e.g. `BA10016060_berlintechspec.svg`);
  supplieritem / solutionbuyitem keep `attrberlinbuyitemid`; entity name when the attribute is missing.
- Real-size SVG: when the entity has `attrmaxwidthmm` and `attrmaxheightmm`, the outline SVG is
  width_mm*100 x height_mm*100 px (`SVG_PX_PER_MM`, default 100) and the outline touches all four
  edges; line thickness `SVG_STROKE_MM` (default 0.5 mm = 50 px). Missing attributes -> the old
  generic size (longest side 1000). The report shows `svg_size`, and `svg_shape_mismatch` when the
  drawing's width/height ratio differs >10% from the entity's mm values.
- Processing log + HTML report: every processed item adds one line to `processing_log.jsonl`
  (item id, type, status, time per step, cost per step, total cost, generated files, error) and
  rebuilds `processing_report.html` next to it (search, status/type filters, sortable columns).
  Settings: `PROCESSING_LOG` (path), `REPORT_HTML` (path), `REPORT_BLOB` (e.g.
  `reports/processing_report.html`: also upload the page to the output container).
  `python report.py` rebuilds the page; `python report.py --serve 8080` serves it live.
- Spec sheet borders: drawing frame, table outline and the line under the first (RETAIL PRODUCT ID)
  row all use one thickness, `BORDER_W` = 0.75 pt in spec_sheet.py (frame and header were 1.5 pt).
- Claude calls time out after `CLAUDE_TIMEOUT` seconds (default 120) and are retried up to
  `CLAUDE_RETRIES` times (default 4); the library default was 10 minutes per attempt, so one call
  that never answered could hold a file for up to ~30 minutes.
- OCR hint (legal step, pages with no text layer) is now capped: tesseract runs on one CPU thread
  (`OMP_THREAD_LIMIT=1`; its multi-threading ran for 6+ minutes per rotation on the Azure VM),
  `OCR_TIMEOUT` 45 s per rotation, `OCR_BUDGET` 120 s per page, image at most `OCR_MAX_PX` 7000 px.
  A rotation that runs out of time is skipped; Claude still reads the page image.
- Progress lines: while a file is processed the log shows each step with its time, e.g.
  `Claude: reviewing the finished front view ...` / `answered in 38s ($0.019)`,
  `front view: building the image (round 2 of 4)`, `front view: review found problems, fixing: ...`,
  `legal text: page 1 has no text layer -> OCR hint`, `OCR done in 7s`, `spec sheet: drawing the PDF`.
- Deployment: tesseract-ocr removed from the install steps and the Dockerfile (optional OCR hint;
  stalled on the VM). DEPLOY.md now has the Azure VM (no Docker) install steps for UAT/PROD.
- Combination logic: a value's unit is not added when the logic writes that unit anywhere in the
  same part (`[l]x[w]x[h] mm (...in)` -> `69.1896x69.1896x146.9898 mm (2.724x2.724x5.787 in)`),
  and an empty value inside `[a]x[b]x[c]` is dropped together with its `x` (no `xx` gaps).
- Spec-sheet table numbers are rounded to `TABLE_DECIMALS` places (default 2) for every row,
  standard and combination (69.1896 -> 69.19, 2.724 -> 2.72); trailing zeros dropped (16.00 -> 16).
  Text, whole numbers and codes like 3923.30.0090 are unchanged. `TABLE_DECIMALS=-1` turns it off.
- Spec sheet header: the logo is drawn without the white margin inside its image file (same size and
  place), and the product description starts `LOGO_GAP` = 8 pt after the logo (gap was ~25 pt).
- Spec sheet header: the product description is top-aligned with the logo (top of its capital
  letters level with the top of the visible logo; `TITLE_LIFT` fine-tunes it).
- Spec sheet table: the RETAIL PRODUCT ID row now has the same height and font size (7 pt) as the
  other rows (was 32 pt high, 8 pt); it keeps its grey fill and bold text.
- Spec sheet: the drawing frame has square corners (was slightly rounded), matching the table.
- Spec sheet table: first row label is "Retail Product ID" (was "RETAIL PRODUCT ID"); set in
  `HEADER_ROW` in spec_sheet.py.
- Front view crop guard (make2.py): if the crop box slices through the part's own outline near an
  edge, that side grows to take in the whole outline (at most 12% of the box; only outlines that are
  mostly inside the box, so the sheet frame and neighbouring views never count). Report key
  `crop_grown`. Fixes bases cut off when the crop stopped above a section-line arrow (B10440600).
- Edge cleanup keeps long lines that meet a crop edge end-on (dimension lines running to the crop
  bottom); only lines running along an edge are treated as frame/border rules.
- Inbox mode processes up to `INBOX_WORKERS` files at the same time (default 5). A file being
  processed is never picked up twice; the cost log, processing log and HTML report are written by
  one thread at a time; pipeline log lines carry the first 8 characters of their inbox file name
  (`ba254655 | ...`) so parallel runs can be told apart. `INBOX_WORKERS=1` = one at a time as before.
- `pipeline.py --workers N` processes N PDFs at the same time (default 1 = one after another).
  Each PDF (with any duplicates of it) runs as its own pipeline in a temporary folder and is merged
  into the output folder when it finishes: same Front Views / Spec Sheets / SVG folders, one
  report.jsonl, cost_log.csv, legal.jsonl, Legal Language.xlsx and cost_summary.csv. Console lines
  are prefixed with the PDF name. Works with --limit, --legal, --legal-only, --no-sheet,
  --no-outline, --no-photo and --reuse.
- Table numbers now rounded to 1 decimal place by default (`TABLE_DECIMALS=1`):
  `69.2x69.2x147 mm (2.7x2.7x5.8 in)`.
- Rounded table numbers always show their decimal place (146.9898 -> 147.0, 16.00 -> 16.0);
  values stored as whole numbers (16, 290) stay whole.
- Spec sheet header: the description's first line now sits on the same baseline as
  "BERLINPACKAGING.COM" (`URL_Y` in spec_sheet.py), replacing the logo-top alignment (`TITLE_LIFT`).
- Spec sheet header follows the customer's "Tech Spec Header Placement Guide" (A4 landscape, pt from
  top-left; `HDR` in spec_sheet.py): logo artwork at 30,19 - 71.35,49 (41.35 x 30, empty space in the
  file ignored); product description Helvetica 10 pt #231F20 at x 88 on up to two lines (baselines
  31.2 and 44); website/phone Helvetica Bold 7 pt #E21A22 right edge 766, same baselines; QR
  782,19 - 812,49; content from 62 pt. A description needing more than two lines is set smaller
  (min 7 pt), then the end of line 2 is shortened with "...".
- Watermark removal (make2.py): when the crop is mostly a raster (scanned) image and the scan has a
  second large flat tone just below paper white (>= 4% of the pixels, grey 185..paper-5), that tone
  and anything lighter is whitened (threshold = tone - 14). Report key `watermark_removed`. Vector
  drawings are not touched. Fixes the faded logo behind 0C23-104 DECANTER ODETTE BRUNI.
- Spec sheet header: the product description never runs past the right edge of the drawing box
  (612 pt); it wraps there, onto the guide's second line.
- Detail callout circles are now also removed when the run keeps all text (`--keepall`, set after a
  "lost values" review round or for Phoenix-type labels); that skip is why circles came back on some
  files (1 oz Bullet 1940). With keep-all, only a letter sitting on the ring is removed. The callout's
  arrowheads (short pieces of the same path within 14 pt of the letter) are removed too.
- Blue graph-paper grid on scanned sheets is removed (make2.py): light-blue pixels forming long thin
  horizontal / vertical lines, plus the rest of each found grid row/column on open paper; never
  inside a shaded part (only where most of the surrounding 41 px is near-white paper) and never
  dark ink. Report key `raster_grid_px`. Fixes 2oz Cyl Rd (PC). (`GRID_DEBUG=<png>` saves the mask.)
- Dashed detail boxes (the square "A" frame round a neck) are removed like detail circles
  (make2.py `detail_boxes`): four dashed sides forming a rectangle - drawn either with a dash
  pattern or as rows of short evenly spaced dashes - plus a single capital letter next to it.
  Works in keep-all-text runs too (then only a letter touching the frame goes). Report key
  `detail_boxes`. Fixes 8 oz Pete Imperial 29-M102-02D.
- Dashed "see detail" ovals round a neck are removed too (make2.py `detail_ellipses`): short thin
  pieces (dashes and dash-dot dots, also when many sit inside one path) lying on one ellipse all
  the way round, with gaps (25-95% of the outline drawn, so solid round outlines are never taken);
  found by an ellipse fit. The arrowhead touching the oval and its leader line go with it. Report
  key `detail_ovals`. Fixes 8J89PET. Line removal now also covers dot-sized pieces (round ends).
- Vector grid (Classic Containers sheets): white-filled shapes (the part silhouette, detail panels)
  no longer protect grid lines from being whitened - the grid inside them survived before
  (9 oz Ribbed Shoulder Round). Light-grey grid pixels right beside a black line are also whitened
  (they were left behind when edge cleanup later removed a neighbouring view's line); grey lines
  such as grey dimension lines keep full protection. Same white-fill rule in the detail-circle mask.
- Part-outline protection (protect.py `part_edge`) now also works on scans whose outline is broken /
  dotted: if no clear part shows up, it retries with bigger gap-closing (x1.6, x2.4). Before, such
  scans got no protection at all, so a white box over a callout could cut the part (12oz SS
  cylinder: the "28-410 Neck Finish" box took the right side of the finish). Unchanged for
  drawings where the first try already finds the part.
- Scans stored as many image tiles (14-0942 Comar cap: 40 strips) no longer come out blank: the
  "pictures cut by the crop edge" removal skips pages whose images cover most of the page, and
  image boxes are compared in unrotated page space (rotated pages were compared wrongly; same fix
  in the watermark / raster-grid checks). A front view that is still empty after cleanup is marked
  NEEDS REVIEW and gets no outline (before, Claude invented a bottle outline for it).
- Coloured zoom callouts over the part are removed in code (make2.py `brand_callout_paths` /
  `remove_brand_callout`): a big filled shape in a strong colour overlapping the crop (Classic
  Containers' navy disk behind the neck) plus every path in that colour near the crop (dashed circle,
  leader lines; not the sheet frame). Only its coloured pixels and faint fringe are whitened, and
  where it crossed the part's black lines those are redrawn black. Report key `brand_callout_px`.
  Fixes 16 oz Imperial Round 28/400 (and the 16 oz Boston Round neck disk without relying on review).
- Red rubber stamps on scans ("CONFIDENTIAL") are removed automatically (make2.py): when the crop is
  mostly a raster image and has clearly red pixels (> 0.05%), those and the pale pink fringe within
  ~6 px of them are whitened. Dark lines under the stamp (black outline, blue dimensions) stay. Report
  key `red_stamp_px`. Vector drawings still use the review's `dropred` choice. Fixes 4oz PET Cosmo Rd.
- "Pictures cut by the crop edge" removal no longer deletes the part's own photo: an image that
  covers >= 25% of the crop, or lies mostly (>= 50%) inside it, is kept even if the crop edge cuts
  it (28oz Bullet Round DS1.5 photo sheet: the bottle photo was removed, leaving only dimensions).
- Vector outline: a shape touching the crop edge that isn't the main part is left out - it is a
  piece of a neighbouring view (71-1720B 2oz jar: the bottom of the top-view circle above the jar
  showed in the outline). Report key `outline_dropped_edge_shapes`.

### Tables and other views cut by the crop edge (300ml Malibu)
- `drop_border_bits` now removes a separate shape touching the crop edge when it encloses two or more clear areas
  (table cells, the rings of a bottom view), after closing it along the edge it is cut by. The text inside its box goes too.
  Dimension lines never enclose areas that big, so the part's own dimensions stay. Counted as `edge_tables_views` in the report.

### Brush on a cap (858 National Novelty Brush): shaded 3D render as the front view
- The empty front view came from a run this morning, before the cut-picture rule was changed: the picture
  reached 0.5 pt below the crop, so it was treated as "cut" and removed, with the text over it. The current
  rule keeps a picture that is mostly inside the crop.
- make2: "OAL", "OAW", "TRIM", "LONG", "WIDE", "HIGH", "DEEP", "LG" count as dimension words, so `4" OAL` and
  `3/4" TRIM` stay when not all text is kept.
- rasteroutline: when no area enclosed by lines is found, a second pass takes the ink itself as the part
  (shaded renders are solid grey). In that pass a slim part spanning ≥60% of the region's height or width
  is accepted from 6% of the region (a brush fills little of its box). Line drawings take the first pass, unchanged.

### Faint scan with a handle (3782 Galloncino 50)
- The empty front view came from a run this morning (11:21), before the cut-picture rule changed: the scan is
  page-sized, so it was treated as "cut by the crop" and removed. Today's code keeps it (pictures covering ≥50%
  of the page are the drawing itself). The scan is faint; the review's too_faint answer already applies `--darken 3`.
- rasteroutline: the line pass found only the lower body (a line drawn across the shoulder splits it). With a
  roi it now also runs the solid pass (ink + enclosed areas, pale levels 240/210/170 first) and takes that shape
  when the line pass found under 75% of it, unless it just fills the whole roi (a frame).
- The outline plan can now give `blank` boxes (dimension/extension lines that would close a shape with the part,
  e.g. 15.8 / 15.4 beside the finish); they are passed to rasteroutline as `--blank`.

### White spots on a shaded render (B2581F 500ml powder jar)
- The review's erase boxes (radius callouts R35.0 / R60.0 / R4.1, embossed "500ml" artwork) were painted white,
  which leaves holes on a grey 3D render. postfix now finds whitened spots whose surroundings are mostly shaded,
  refills them from the part's own pixels (inpaint inside the part's silhouette; paper is not a source) and
  redraws the part's edge where a box crossed it. Erases on white paper are unchanged.

### Blank front view (Holiday cube jar, Thanksgiving)
- The blank image came from a run this morning (11:40), before the cut-picture rule changed: the jar is one
  picture reaching to the page's right edge (with the "Replaceable inserts" note), so the old rule removed it.
  Today's code keeps it.
- make2 blank boxes: the part-edge protection found the black turkey (the jar lines are pale), so the turkey's
  contour survived the blank box. When the protected shape lies wholly inside a blank box it is artwork, not the
  part: nothing in that box is protected (`white_box_artwork`).

### Detail circle with a gap (8oz Boston round 8BR28N400)
- The "A" detail circle was missed: its ring has a gap where the letter and arrows sit, so the centre taken as
  the mean of its points was off and the radius looked uneven (spread 0.83 pt vs limit 0.61). The centre now
  comes from a least-squares circle fit.
- The callout's arrowheads drawn as separate small filled triangles within 14 pt of the letter are removed too.
- Full-page check on 22 earlier test drawings: only this one changed.

### Detail circles: nine more misses (8COS24410/24415, 8J89, 8MR24410, 16MR28400, 22oz sprayer, 188FRN70, 500S45, 45862-8)
- `phantom_ellipses`: one closed circle/oval drawn in a dash-dot (phantom) line style crossing the crop is a
  detail callout without needing a letter (centre lines are straight; hidden lines use a plain dash).
- `curve_pieces`: removed curves are erased along the curve (sampled), not along chords / control polygon.
- `orphan_arrows`: an arrowhead (filled, ≤14 pt) is followed along its leader (the piece continuing the arrow's
  direction, up to 4 pieces); if the leader ends within 16 pt of a blank box, leaves the crop, or the arrowhead
  touches a removed ring, the arrowhead and leader go. Dimension lines end at another arrowhead and stay.
- `detail_ellipses` (dashes as separate pieces): candidates longer than 4.5:1 are rejected (they ran through
  thread lines), the best is chosen by how far round it is covered, and 5-piece samples are also drawn from
  groups of same-length pieces (a dash-dot oval's dashes share one length; among ~600 pieces random picks
  never hit it: 188FRN70).
- Detail letters are taken from the page before any removal (`LETTERS0`): a letter cut by the crop edge was
  deleted by the cut-text step first (45862-8).
- `whiten_segments`: coloured strokes (green dimension, red centre lines) no longer protect pixels; they left
  bits of the ring where they crossed it.
- Scans (`--clean`): `raster_detail_circle` finds a thin ring (Hough) drawn ≥72% round with clear paper
  beside it and crossed by ≥2 lines, erases it (also its grey edge) except where a line crosses it (ink on
  both sides along the radius), and removes small separate marks touching it from outside (its arrow).
- Regression: 12 earlier test crops pixel-identical; scan detector fired on none of 4 scan crops.

### Outline: blank boxes no longer cut the part (6oz OCS cylinder 5906-6oz)
- The bad result came from a run last night (before today's detail-circle changes): the ring was only partly
  removed and the finish looked erased. Today's code removes the ring and keeps the finish.
- The outline still floated the finish above the body: narrow blank boxes placed over the ring's arcs also
  covered the sloped sides of the shoulder flare. The front view protects the part's edge from blank boxes;
  the outline input now does too (`part_edge` on the outline render).
- The outline input also leaves out detail rings / arrows removed above.
- Outline regression on earlier test crops: identical except one (89 px, a smoother shoulder).

### Acrobat watermark and red dimensions (Dingxin Glass: G2154-1 Nocturne 375, G2623 Pacho Supreme 750)
- The grey "DINGXIN GLASS" lettering is an Acrobat "Add Watermark" form object (tagged /PieceInfo ..
  /Private /Watermark). make2 blanks such forms in its working copy (`acrobat_watermark`).
- These sheets draw all dimensions in red (stroked text + red filled arrowheads). With `red_markers` set,
  `--dropred` erased every dimension (G2623: each review said "no dimensions"). When the crop holds ≥6 small
  red filled arrowheads, `--dropred` is skipped (`dropred_skipped_red_dimensions`).
- Regression: 12 earlier test crops pixel-identical.

### Coloured 3D render kept (5096/24/F, M&H tall round 400ml)
- postfix `--autodecolor` erased the green glass of a coloured render: the grey label band and cap passed the
  "part is still there without colour" test. Colour is now kept when it is SOLID: it survives a 15 px erosion
  over >1.5% of the image (rings, centre lines and stamp lettering do not). Checked: four earlier images with
  coloured marks decolour exactly as before.
- make2: "SCREENING" and "PACK" are dimension words (90 [3,543] SCREENING, 181,96 [7,164] O/A PACK were removed).

### Crop widened past the page edge (8MR24410PET, latest run)
- After "cut off" reviews the pipeline widens the box by 25 pt a side; here x0 became -10 pt. The page render
  is clipped to the page, but erasing still used the unclipped box, so the detail-ring erase landed 43 px
  beside the ring. make2 now clamps the box to the page first (`crop_clamped_to_page`).
- The scan detail-circle step ran on every crop ("--clean" defaults to "0", which is truthy) and failed on a
  local `cv2` name; it now runs only on scans and works. Note: the report's `crop.box` is the box before
  any widening.
- Regression: 12 earlier test crops pixel-identical; sprayer scan circle still removed.

### Sheet border line and "SEE DETAIL A" (8MR24410PET)
- `sheet_lines`: solid straight lines running right through the crop, with both ends beyond it on the long
  axis, are the sheet border / zone lines and are erased (8MR24410: x=18 from y 27 to 774, inside the crop
  once it was widened). Part walls end inside the crop, dimension lines stop at the part, centre lines are dashed.
- `DETAIL_RE`: a text line that is only a detail / section label ("SEE DETAIL A", "DETAIL B", "SECTION A-A",
  optional scale) is removed even with --keepall.
- Regression: 21 earlier test crops pixel-identical.

### Grid left behind, view title, leader probe on grid lines (322994)
- The grid stayed in this morning's run (09:11) because the reviews widened the crop 75 pt above the page:
  the same page-edge bug as 8MR24410, fixed at ~09:20 (`crop_clamped_to_page`). Grid is now removed.
- `DETAIL_RE` also removes view titles on their own line ("FRONT VIEW", "SIDE VIEW", "SECTION VIEW",
  "ELEVATION", optional scale).
- Leader removal no longer takes dashed lines or lines running most of the crop as leaders: two dashed grid
  lines starting beside "FRONT VIEW" were, and the probe on one also removed the grey B dimension line lying
  on it.
- Regression: 21 test crops identical except 16oz IR (two tiny specks gone).

### Broken part edges (BOT1032 32oz, 6oz OCS CYL, 31005870, 296893)
- All four ran 09:11-09:15, before the page-edge, sheet-line and leader fixes.
- postfix `--art` (BOT1032): embossed graduation numbers touching the left wall made the wall "solid", so it was
  cleared with them. Lines running >=60% of the art box are now kept as the wall; where marks merge with the
  wall into a wide band, a 3 px line through the band's middle is kept. The shaded-refill (B2581F) now needs
  mid-grey surroundings, not black ink.
- make2 `HEAVY_W` / `heavy_mask()`: the widest stroke width with >=15% of the line pieces (when the sheet uses more
  than one weight) is the part's weight. Blank boxes and the paint-over of removed words no longer erase lines
  at that weight (6oz OCS: a box for the detail ring wiped the threads; 31005870: the "2°" paint-over erased the
  neck curve).
- `chained_part_pieces` / `restore_gone`: part-weight pieces up to 10 pt long that a word / leader / strip-probe
  redaction deletes are drawn back when they join a chain running on outside the redaction (outlines stored as
  tiny bits: neck curves, finish corner arcs). Longer pieces (leaders ending on the wall) still go.
- Regression: 21 test crops identical except two (8 and 7 px); postfix art on B2581F 4 px, holiday jar identical.

### Legal text 5 pt
- The legal text at the bottom of the spec sheet now starts at 5 pt Helvetica (was 6 pt). It still shrinks to fit
  the band when the notices are long, down to 3.5 pt.

### Artwork kept after the review rounds (Holiday cube jar, Christmas tree)
- pipeline: when a round changes the crop (re-crop, wider box, rotation) the earlier erase / artwork boxes
  are cleared - they are % of the old image (a round-2 box applied after round 3 widened the crop missed the
  tree). After the 4th review, if it asked only for fixes (no new crop), they are applied in one final build
  (not reviewed again; the file stays NEEDS REVIEW) - before, the last review's answers were never used.
- postfix `--art`: the "part edge" restored at the end is not restored when it lies wholly inside an artwork box
  (a bold black tree on a pale jar was taken for the part). Straight lines kept inside an artwork box must reach
  the box edge (the part's walls pass through; the artwork's own trunk / centre lines end inside).
- Checks: BOT1032 wall and taper intact (graduation ticks fewer); B2581F and Thanksgiving jar identical.

### Coloured render kept under forced colour removal (PF-0011 preform)
- A review answered "coloured marks", which turns on `--decolor`; the solid-colour check only guarded
  `--autodecolor`, so the blue shaded preform was broken into white patches. With `--decolor` too, solid colour
  areas (surviving a ~15 px opening, >1.5% of the image) are restored after colour removal; thin coloured marks
  still go. Line drawings with coloured marks: identical.

### Coloured dimension lines removed as a "brand callout" (71-0027F PZ-300)
- `brand_callout_paths` took a filled path as a big coloured callout fill by its bounding box; on this sheet
  one path holds ~50 blue arrowheads spread over the page (bbox 735,000 pt2, filled 336 pt2), so every blue
  stroke near the crop - all dimension lines and arrows - was whitened, leaving floating values. A callout fill
  now needs one closed piece of >=400 pt2 (`largest_piece_area`). Also restores the blue / green dimension
  lines on two earlier test drawings (t1 10.256 bottle, 45862-8 16oz Additive).
- `orphan_arrows` now checks each closed piece of a filled path, so arrowheads grouped in one path are found
  (the R.540 / R.250 radius leaders here).
- Regression: 19 other test crops identical.

### Review rounds spent widening the crop (Holiday cube jars: cross, Thanksgiving)
- Every review said "cut off right" (the inserts callout runs off the sheet); each round widened the box,
  cleared the % boxes, and the artwork was never cleared (nor in the final build, as that review also said
  cut off). Now: when the review also gives artwork / erase boxes, a side is widened only the first time
  it is reported; after that its clean-up is applied. Without clean-up a side can be widened up to 3 times.
  The final build is skipped only if the last review itself changed the crop.
- Simulated with the reports' answers: both jars come out clean.

### Dash-dot oval in several arcs (200S38PET)
- The neck oval was drawn dash-dot but as three separate arcs; `phantom_ellipses` only took one closed path.
  Dash-dot paths that are not straight are now joined when their ends meet (within 3 pt) and the group is
  tested as one ellipse (>=30 of 36 angle bins). Regression: 21 test crops identical.

### 296893: finish corners and shoulder cut on sheets drawn in one line weight
- Every line on this sheet has the same weight, so there was no "heavy" outline weight to protect. The R1 leader probe deleted the finish's top-left corner arc, and the review's white-out boxes ("stray fragment near the finish") then cut the finish and the shoulder. The image-based part edge in postfix.py also missed the narrow finish.
- make2.py `heavy_mask()` for one-weight sheets: draws the page's original lines (before any removal; centre lines and arrowed leader/dimension lines left out) and keeps the line pixels with the open sheet on one side and an enclosed area of at least ~8x8 pt on the other, which is the part outline. White boxes and word paint-overs never erase those pixels.
- The mask is saved to the temp folder (`fvkeep_<hash>.png`, matched to the image path, same trim and rotation). postfix.py adds it to the pixels it never erases, so review erase boxes and lines can't cut the outline either.
- Strip probes: a removed piece that lies on that outline is drawn back (`on_outline`), except a straight line running through the probe's centre (`aimed_at`), since that is the leader the probe was put on.
- Fixed along the way: straight lines have an empty rect, and `Rect.intersects` never matched them.
- The 21 regression crops are unchanged. Builds on one-weight sheets take about 3 s longer.

### BOT1032: leftover wall ticks, cut shoulder taper, wobbly outline
- The 15:41 run used pipeline.py from before the "apply the 4th review's fixes" update, so review 3's erase lines were never applied. Even with them applied, the stubs stayed (below).
- postfix.py `--art`: horizontal and vertical lines must each reach the box edge on their own. Graduation ticks joined to the wall had passed through the wall.
- postfix.py `--art`: where a straight wall runs through an art box (fitted line), strokes hugging it (within 12 px) are removed. The part-edge restore is kept off that zone too (`ART_DROP`). Wall width is measured from the kept line, not the raw band.
- make2.py `outline_mask()` (from 296893) is now used for every vector sheet and saved for postfix:
  - Arrowed dimension lines are left out. On BOT1032 the 9.790 dimension line had closed an area against the bottle, so postfix's own part edge ran along the dimension line and an art box cut the left shoulder taper.
  - The reach across lines scales with the widest line.
  - Gaps where marks sit on the wall are bridged with line-shaped closings at 12 angles (15 pt long, at 1/3 scale), on stroke or fill ink.
  - Straight lines with an empty rect are no longer skipped.
- make2.py vector outline `straighten()`: on a truly straight wall (80% of the contour 16-60 px on either side within 1.5 px of one line), points off it by 1.5-10 px go onto the line. This removes the jogs left by marks drawn against the wall. Curves, corners and threads are untouched.
- Checks: the 21 regression front views are identical. The 6 art cases (holiday jars, PF-0011, sprayer) are identical or within a few pixels. The outline regression shows changes of at most 128 px with no visible change. Builds take about 1-3 s longer.

### Sheet frame drawn as one rectangle (296893 top line, G2154 right line)
- `sheet_lines()` now also tests the four edges of rectangle (`re`) items. 296893's frame is a single rectangle whose top edge sits 2.4 pt inside the widened crop; G2154's inner frame edge runs down the right side.
- `whiten_segments()` draws a rectangle with a removed edge as its remaining edges only (before, the whole rectangle went into the protection mask and kept its own edge).
- The 21 regression crops are identical; BOT1032 is identical.

### Beverage can ends: top view instead of the curl cross-section (Crown CPS-202-A1 / B11904600)
- pipeline.py RULES: for beverage can ends / can lids (round end with a pull tab), the front view is the top view (circle with the tab), not the curl / countersink section (EB, ED, EL, HK, FV), even though the section carries the dimensions (user decision, 31 Dec 2026). The outline is the outer circle of the top view.
- make2.py `raster_detail_circle`: a circle with a second full ring around the same centre is the part itself (the can end's concentric rings), so it is not removed as a detail callout. Before, it erased part of the can end's inner rings.
- Checked by simulation on the Crown sheet (both views are one raster image): the front view is intact and the raster outline is a clean circle. The 21 regression crops, including the scanned detail-circle cases, are identical.
- Can end rule extended: keep the whole outer circle with margin; on Crown sheets the circle's bottom sits just above the section's "ED" label, so the crop must include it and the "ED" / "EB" labels and the ED dimension line are removed. (My first simulation cut the bottom of the circle because its box ended at 208 pt; the circle ends at 210.3 pt.)

### CM-02LB1 pump (B11834900): frame line under the pump, table row off centre
- make2.py `sheet_lines()` / `whiten_segments()`: sheet frames drawn as a quad (`qu`) are handled like rectangles. `axis_quad()` accepts an axis-aligned quad in any corner order: this frame lists its corners transposed, so `Quad.is_rectangular` is False.
- spec_sheet.py table: wrapped cells are centred by the lines they really take (`n_lines`, measured at the size used), not by a character count. "Controlled Dosage Capable" (25 characters, one line) was lifted 4 pt above its value. Multi-line values are sized first, then centred (Material(s) 3 lines: centre within 0.2 pt of its label).
- The 21 regression crops are identical; 296893 and G2154 are unchanged.

### C-4505 (AMCOR): vector watermark not removed
- The huge "AMCOR" watermark is filled vector shapes in 0.94 grey painted under the drawing (the "C" and ring are many thin slices). None of the existing watermark steps (scan tone, Acrobat /Watermark form objects) covers that.
- make2.py: pale neutral fills (grey 0.80-0.985) are grouped by tone. A tone with 3+ shapes covering at least 100 x 100 pt is a watermark. Its pale pixels (>= 200) go white in the render; the drawing's dark lines on top stay whole. Reported as `vector_watermark`.
- The 21 regression crops and the 6 art cases (holiday jars, PF-0011, sprayer, BOT1032) are identical.
