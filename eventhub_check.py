"""Read-only Event Hub check: does the hub have events, and in which partitions?

Uses the same .env as worker.py. Reads partition properties only (nothing is consumed, no
checkpoint is changed), so it is safe while worker.py is running.

    python eventhub_check.py                 # partition overview (read-only)
    python eventhub_check.py --read          # also try to READ for 30 s with the worker's consumer group
    python eventhub_check.py --read '$Default'   # ... or with another consumer group
The read test keeps no checkpoints, so it does not change what worker.py will process.
"""
import json
import os
from pathlib import Path

HERE = Path(__file__).parent


def load_env(p=HERE / ".env"):
    if not p.exists(): return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line: continue
        k, v = line.split("=", 1); k = k.strip().removeprefix("export ").strip(); v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"": v = v[1:-1]
        os.environ.setdefault(k, v)


load_env()
from azure.eventhub import EventHubConsumerClient

cs = os.environ.get("EVENTHUB_CONNECTION_STR")
if not cs: raise SystemExit("EVENTHUB_CONNECTION_STR is not set in .env")
group = os.environ.get("EVENTHUB_CONSUMER_GROUP", "$Default")
kw = {"consumer_group": group}
if os.environ.get("EVENTHUB_NAME"): kw["eventhub_name"] = os.environ["EVENTHUB_NAME"]
client = EventHubConsumerClient.from_connection_string(cs, **kw)

ns = cs.split("Endpoint=sb://", 1)[-1].split("/", 1)[0]
with client:
    props = client.get_eventhub_properties()
    print(f"namespace : {ns}")
    print(f"event hub : {props['eventhub_name']}  (consumer group used by worker: {group})")
    print(f"partitions: {props['partition_ids']}")
    for pid in props["partition_ids"]:
        p = client.get_partition_properties(pid)
        if p["is_empty"]:
            print(f"  partition {pid}: EMPTY (no events kept)")
        else:
            print(f"  partition {pid}: events #{p['beginning_sequence_number']}..#{p['last_enqueued_sequence_number']}, "
                  f"last event at {p['last_enqueued_time_utc']} UTC")

ck = HERE / "eventhub_checkpoints.json"
if ck.exists():
    d = json.loads(ck.read_text(encoding="utf-8"))
    cps = {v["partition_id"]: v.get("sequence_number") for v in d.get("checkpoints", {}).values()
           if v.get("consumer_group") == group}
    own = sorted(v["partition_id"] for v in d.get("ownership", {}).values() if v.get("consumer_group") == group)
    print(f"worker checkpoints (file): processed up to {cps or 'nothing yet'}; partitions claimed: {own}")


# ---------- optional read test: shows the real error if reading fails (e.g. unknown consumer group)
import sys, threading, time, logging
if "--read" in sys.argv:
    i = sys.argv.index("--read")
    g = sys.argv[i + 1] if len(sys.argv) > i + 1 else group
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    for n in ("azure.eventhub", "azure.eventhub._pyamqp"):
        logging.getLogger(n).setLevel(logging.INFO)     # show link errors the worker hides
    kw2 = {"consumer_group": g}
    if os.environ.get("EVENTHUB_NAME"): kw2["eventhub_name"] = os.environ["EVENTHUB_NAME"]
    rc = EventHubConsumerClient.from_connection_string(cs, **kw2)
    got = []
    def on_event(ctx, ev):
        if ev is None: return
        got.append(ev)
        print(f"READ OK  partition {ctx.partition_id} event #{ev.sequence_number} enqueued {ev.enqueued_time} UTC, "
              f"{len(ev.body_as_str(encoding='UTF-8'))} chars, starts: {ev.body_as_str(encoding='UTF-8')[:80]!r}")
    def on_error(ctx, err):
        print(f"READ ERROR partition {getattr(ctx, 'partition_id', '?')}: {type(err).__name__}: {err}")
    print(f"\nread test: consumer group {g!r}, from the oldest event, 30 seconds ...")
    t = threading.Thread(target=lambda: rc.receive(on_event=on_event, on_error=on_error, starting_position="-1"), daemon=True)
    t.start(); time.sleep(30)
    print(f"read test done: {len(got)} event(s) read with consumer group {g!r}")
    rc.close()
