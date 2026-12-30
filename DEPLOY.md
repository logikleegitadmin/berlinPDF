# Deploying the pipeline as an Event Hub worker (Azure)

```
Event Hub  --entity event / {"url"}-->  worker container (worker.py)  --> Azure Blob
                                      download PDF -> pipeline.py ->   output/<name>/<name>.pdf
                                                                       output/<name>/<name> - Outline.svg
                                                                       output/<name>/result.json
                                                                       failed/<name>.json (errors)
```

## Message format
**Syndigo entity event (normal case).** The worker takes `data.relationships.hasdocuments`, picks
the entry whose `attributes.daattrassettypebareitem` is "Technical Specs", takes its `relTo.id`,
calls `rsAssetService/getasseturl` with it and downloads the PDF from the returned `downloadURL`
(a SAS link that expires, so it is requested right before downloading). Outputs are named by
`attrberlinbuyitemid` for `supplieritem` entities, else by the entity name.
Set `ALLOWED_HOSTS=berlinpackagingds2rssa.blob.core.windows.net` to accept only Syndigo's storage.

**Direct URL (testing):**
```json
{"url": "https://.../9-5586-PJ.pdf", "id": "optional id", "name": "optional output name"}
```
A body that is only the URL also works. The URL must be downloadable by the worker without a
login (e.g. a SAS link). Output names come from `name`, else the URL's file name.

## Azure resources
1. **Event Hubs namespace + event hub** (partitions = the most PDFs you want processed at once).
2. **Storage account** with two containers: `checkpoints` (Event Hub progress) and `spec-sheets`
   (results).
3. **Key Vault** with the Anthropic API key.
4. **Container registry** (ACR) for the image.
5. **Container Apps environment + container app** running `worker.py`, with a managed identity
   that has *Azure Event Hubs Data Receiver* on the hub and *Storage Blob Data Contributor* on the
   storage account (then no connection strings are needed).

## Build and push
```
az acr build -r <registry> -t front-view-worker:v1 .
```

## Container app settings
Environment variables (secrets from Key Vault):
| Variable | Value |
|---|---|
| `EVENTHUB_FULLY_QUALIFIED_NAMESPACE` | `<namespace>.servicebus.windows.net` |
| `EVENTHUB_NAME` | event hub name |
| `EVENTHUB_CONSUMER_GROUP` | a dedicated group, e.g. `pipeline` |
| `STORAGE_ACCOUNT_URL` | `https://<account>.blob.core.windows.net` |
| `CHECKPOINT_CONTAINER` | `checkpoints` |
| `OUTPUT_CONTAINER` | `spec-sheets` |
| `ANTHROPIC_API_KEY` | secret reference |
| `PRICE_INPUT`, `PRICE_OUTPUT` | your model's prices per million tokens |
| `SYNDIGO_USER_ID` | x-rdp-userId (secret reference) |
| `SYNDIGO_AUTH_CLIENT_ID` | auth-client-id (secret reference) |
| `SYNDIGO_AUTH_CLIENT_SECRET` | auth-client-secret (secret reference) |
| optional Syndigo | `SYNDIGO_BASE_URL` (default `https://berlinpackagingds2.syndigo.com`; both API addresses are built from it), `SYNDIGO_ENTITY_GET_API`, `TABLE_CONFIG_TTL` (seconds, 3600) |
| optional Syndigo | `SYNDIGO_ASSET_URL_API` (default `https://berlinpackagingds2.syndigo.com/api/rsAssetService/getasseturl`), `SYNDIGO_RDP_VERSION` (8.1), `SYNDIGO_RDP_CLIENT_ID` (rdpclient) |
| `ALLOWED_HOSTS` | hosts the URLs may come from, e.g. `*.blob.core.windows.net` |
| optional | `UPLOAD_JPG=1` (also upload JPGs for review), `MAX_PDF_MB`, `PIPELINE_ARGS`, `CLAUDE_MODEL` |
(Connection-string alternatives: `EVENTHUB_CONNECTION_STR`, `STORAGE_CONNECTION_STR`.)

Resources per replica: 2 vCPU, 4 GiB. Scale rule: KEDA `azure-eventhub` scaler on the same
consumer group and checkpoint container, min replicas 0 (or 1 to avoid start-up delay),
max replicas = number of partitions. Each replica handles its partitions one PDF at a time
(about 1 minute per PDF, more for hard ones).

## Behaviour
- After each message (success or recorded failure) the event is checkpointed, so a bad PDF does
  not block its partition. Failures are in `failed/<name>.json` with the reason.
- `result.json` has status `ok` or `needs_review` (the pipeline's checks did not all pass), the
  cost and time per stage, the legal notices found and the full report.
- Duplicate messages for the same file overwrite the same output names.

## Test without Event Hub
```
python worker.py --once https://<host>/file.pdf        # or a local file path
```
(uses `STORAGE_*` and `OUTPUT_CONTAINER` to upload).

## Open points to decide
- Should a "done" message be sent back (e.g. to another event hub or Service Bus) when a file is
  finished? `result.json` is written either way.
- Who reviews `needs_review` files, and where (they still get a sheet and SVG)?
- Anthropic API rate limits cap how many replicas can run at once.

## Running the full flow on your own computer
1. `pip install -r requirements.txt` (adds the Azure and requests packages).
2. Copy `.env.example` to `.env` in the same folder and fill it in (Event Hub and storage
   connection strings, Syndigo secrets, Anthropic key). `.env` is read automatically by
   `worker.py`; real environment variables override it. It is excluded from the Docker image.
3. Use your own consumer group (`local-test`) and checkpoint container (`checkpoints-local`)
   so the local run doesn't take messages meant for the server. Create both first (Event Hub >
   Consumer groups; Storage > Containers).
4. `python worker.py` and send an event to the hub. Stop with Ctrl+C.
   Note: a new consumer group starts from the oldest event still kept in the hub.

## Local run from a folder of entity JSON files (no Event Hub)
Put Syndigo entity-event `.json` files in a folder (e.g. `events_in/`) and run:
```
python worker.py --folder events_in --out local_out     # results on your computer
python worker.py --folder events_in                     # results uploaded to Blob
```
Each file goes through the real flow: "Technical Specs" document id -> Syndigo `getasseturl` ->
download -> pipeline (real Claude calls) -> outputs. Results use the Blob layout:
`local_out/output/<name>/<name>.pdf`, `<name> - Outline.svg`, `result.json`, and
`local_out/failed/...json` for errors. Processed files move to `events_in/done/` or
`events_in/failed/`, so a re-run only picks up new files.
Settings for this mode in `.env`: `ANTHROPIC_API_KEY` and the three `SYNDIGO_*` values;
Event Hub settings are not needed, storage settings only without `--out`.
Add `UPLOAD_JPG=1` to also get the front view, outline and compare JPGs for review.

## Blob access with a SAS key
Instead of a connection string or managed identity you can use a SAS:
| Setting | Value |
|---|---|
| `STORAGE_CONTAINER_SAS_URL` | the container's SAS URL, `https://<account>.blob.core.windows.net/<container>?sv=...&sig=...` |
| or `STORAGE_ACCOUNT_URL` + `STORAGE_SAS_TOKEN` + `OUTPUT_CONTAINER` | account URL, the token part (`sv=...&sig=...`), container name |
The container must already exist; the worker only puts files into it. The SAS must allow
creating/writing blobs (sp includes `c` and `w`) and must not be expired. Event Hub mode
also writes checkpoints to `CHECKPOINT_CONTAINER`, which needs the account form. Keep the SAS in Key
Vault / `.env` like any secret.

## Where files go in Blob
Delivered files are put in the container root: `<attrberlinbuyitemid>_berlintechspec.pdf` and `.jpg`
(supplieritem, solutionbuyitem) or `.svg` (bareitem). Result/failure JSON is only uploaded when
`RESULT_PREFIX` is set (e.g. `RESULT_PREFIX=_results` puts them in that one folder); otherwise check
the container logs. `OUTPUT_PREFIX` (default empty) can put the delivered files under a folder.

## Event Hub progress (checkpoints)
`CHECKPOINT_MODE=blob` (server; needs `CHECKPOINT_CONTAINER` + storage access) is the default when
`CHECKPOINT_CONTAINER` is set. For laptop tests without storage details, `CHECKPOINT_MODE=file`
(the default otherwise) keeps progress in `eventhub_checkpoints.json` next to worker.py; not for the
server (the container disk is wiped on restart and replicas cannot share a file). `none` keeps no
progress. `START_FROM=latest` reads only new events where no checkpoint exists yet (default
`earliest` = oldest event the hub still keeps).

## Blob inbox mode (used instead of Event Hub)
Entity JSON files are dropped into `PDFExport/` of a Blob container; the worker picks them up,
processes them and moves each to `PDFExport/Archive/` (or `PDFExport/Failed/`).
| Setting | Value |
|---|---|
| `INBOX_URL` | Blob service URL with SAS `https://<account>.blob.core.windows.net/?sv=...&sig=...`, or a container URL with SAS |
| `INBOX_CONTAINER` | container holding PDFExport (only with a service URL) |
| optional | `INBOX_PREFIX` (PDFExport/), `INBOX_ARCHIVE_PREFIX` (PDFExport/Archive/), `INBOX_FAILED_PREFIX` (PDFExport/Failed/), `INBOX_POLL_SECONDS` (30) |
The SAS needs read, list, write/create and delete permissions. Run one replica: files are not
locked while processed, so two replicas could process the same file.

## Processing report
Each processed item is appended to `processing_log.jsonl` in the pipeline folder and
`processing_report.html` is rebuilt there. To view it:
- set `REPORT_BLOB=reports/processing_report.html` in `.env`: the page is uploaded to the output
  container after every item; open it from the Azure portal (or with a read SAS link), or
- run `python report.py --serve 8080` (e.g. as a second systemd service) and open
  `http://<vm-ip>:8080/` from inside the company network (port 8080 must be allowed; no login,
  so keep it internal).
Add `processing_log.jsonl` and `processing_report.html` to `.gitignore`.

## Azure Linux VM install (no Docker) - as used for UAT
Ubuntu 24.04 (Python 3.12). One folder, `.env` and service per environment:
UAT `/opt/berlin-pipeline/uat` + `berlin-pipeline-uat`, PROD `/opt/berlin-pipeline/prod` + `berlin-pipeline-prod`.
Each environment must read its OWN inbox (`PDFExport`): two workers on one inbox grab the same files.

Do NOT install `tesseract-ocr` (decision 29 Dec 2026): it is optional (OCR hint for the legal step
on pages without a text layer), was never used on the tested Mac setup, and its multi-threaded mode
stalled for minutes per page on the VM. Without it the pipeline skips OCR and Claude reads the page image.

```bash
# network check: any HTTP line is fine
curl -sI https://api.anthropic.com | head -1
curl -sI https://berlinpackagingfs3.syndigo.com | head -1
# code (private GitHub repo; read-only token as the password)
sudo apt update && sudo apt install -y git python3-venv fonts-dejavu-core
sudo mkdir -p /opt/berlin-pipeline/prod && sudo chown $USER /opt/berlin-pipeline/prod
git clone https://github.com/logikleegitadmin/berlinPDF.git /opt/berlin-pipeline/prod
cd /opt/berlin-pipeline/prod
python3 -m venv venv && venv/bin/pip install -r requirements.txt
nano .env                                   # environment's own settings; never from Git
id berlin || sudo useradd -r -s /usr/sbin/nologin berlin
sudo chown -R berlin:berlin /opt/berlin-pipeline/prod && sudo chmod 600 .env
sudo -u berlin venv/bin/python worker.py --inbox --single-pass    # test with one file in PDFExport
```
Service `/etc/systemd/system/berlin-pipeline-prod.service`:
```ini
[Unit]
Description=Berlin tech-spec pipeline (PROD)
After=network-online.target
Wants=network-online.target

[Service]
User=berlin
WorkingDirectory=/opt/berlin-pipeline/prod
ExecStart=/opt/berlin-pipeline/prod/venv/bin/python worker.py
Restart=always
RestartSec=30
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
```
```bash
sudo systemctl daemon-reload && sudo systemctl enable --now berlin-pipeline-prod
sudo journalctl -u berlin-pipeline-prod -f
# update: cd /opt/berlin-pipeline/prod && sudo -u berlin git pull && sudo systemctl restart berlin-pipeline-prod
```

## Parallel processing
`INBOX_WORKERS` (default 5) inbox files are processed at once. One file peaks at ~0.7 GB of memory,
so 5 need ~3-4 GB free; check the VM with `nproc` and `free -h` and lower the number if needed.
