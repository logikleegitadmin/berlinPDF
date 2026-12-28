"""Send a JSON file to Azure Event Hubs.

Install:  pip install azure-eventhub websocket-client
Run:      python send_json_to_eventhub.py data.json

The script asks for the connection string (hidden as you paste it), or reads it
from the EVENTHUB_CONNECTION_STRING environment variable.

Options:
  --hub NAME     event hub name, if the connection string has no EntityPath
  --each         if the file is a JSON array, send one event per item
  --key KEY      partition key
  --websocket    connect over port 443 instead of 5671 (for strict firewalls)
  --ca-file PEM  company root certificate, if your network inspects HTTPS traffic
"""
import argparse
import getpass
import json
import os
import re
import sys

try:
    from azure.eventhub import EventData, EventHubProducerClient, TransportType
    from azure.eventhub.exceptions import AuthenticationError, ConnectError, EventHubError
except ImportError:
    sys.exit("Missing package. Run: pip install azure-eventhub websocket-client")


def reject_constant(name):
    raise ValueError(f"{name} is not valid JSON")


def read_json(path):
    """Return (text, data). The text is sent as is, so numbers and layout don't change."""
    try:
        with open(path, encoding="utf-8-sig", newline="") as f:
            text = f.read()
        return text, json.loads(text, parse_constant=reject_constant)
    except OSError as e:
        sys.exit(f"Can't open {path}: {e.strerror}")
    except UnicodeDecodeError:
        sys.exit(f"{path} is not UTF-8 text.")
    except ValueError as e:
        sys.exit(f"{path} is not valid JSON: {e}")


def split_array(text):
    """Return the original text of each item in a top-level JSON array."""
    decoder, skip = json.JSONDecoder(), re.compile(r"[\s,]*")
    items, pos = [], skip.match(text, text.index("[") + 1).end()
    while text[pos] != "]":
        _, end = decoder.raw_decode(text, pos)
        items.append(text[pos:end])
        pos = skip.match(text, end).end()
    return items


def parse_connection_string(value):
    pairs = (part.split("=", 1) for part in value.split(";") if "=" in part)
    return {k.strip().lower(): v.strip() for k, v in pairs}


def build_batches(producer, bodies, key):
    """Build every batch before sending, so an oversized item means nothing is sent."""
    options = {"partition_key": key} if key else {}
    batches = [producer.create_batch(**options)]
    for number, body in enumerate(bodies, 1):
        event = EventData(body.encode("utf-8"))
        event.content_type = "application/json"
        try:
            batches[-1].add(event)
        except ValueError:  # this batch is full
            if len(batches[-1]):
                batches.append(producer.create_batch(**options))
            try:
                batches[-1].add(event)
            except ValueError:
                sys.exit(
                    f"Event {number} is {len(body.encode('utf-8')):,} bytes, over this event hub's "
                    f"limit of {batches[-1].max_size_in_bytes:,} bytes. Nothing was sent."
                    + (" If the file is a JSON array, try --each." if len(bodies) == 1 else "")
                )
    return batches


def main():
    ap = argparse.ArgumentParser(description="Send a JSON file to Azure Event Hubs.")
    ap.add_argument("file", nargs="?", help="path of the JSON file")
    ap.add_argument("--hub", help="event hub name, if the connection string has no EntityPath")
    ap.add_argument("--each", action="store_true", help="send one event per item of a JSON array")
    ap.add_argument("--key", help="partition key")
    ap.add_argument("--websocket", action="store_true", help="connect over port 443 instead of 5671")
    ap.add_argument("--ca-file", help="PEM file with your company's root certificate")
    args = ap.parse_args()

    if args.ca_file and not os.path.isfile(args.ca_file):
        sys.exit(f"Can't find the certificate file {args.ca_file}.")
    path = args.file or input("JSON file path: ").strip().strip("\"'")
    text, data = read_json(path)
    if args.each and not isinstance(data, list):
        sys.exit("--each needs a file whose top level is a JSON array.")
    bodies = split_array(text) if args.each else [text]
    if not bodies:
        sys.exit("The array is empty, so there is nothing to send.")

    conn = os.environ.get("EVENTHUB_CONNECTION_STRING") or getpass.getpass("Connection string (hidden): ")
    conn = conn.strip().strip("\"'")
    parts = parse_connection_string(conn)
    if not parts.get("endpoint") or not (
        (parts.get("sharedaccesskeyname") and parts.get("sharedaccesskey")) or parts.get("sharedaccesssignature")
    ):
        sys.exit("The connection string needs Endpoint, SharedAccessKeyName and SharedAccessKey.")
    in_string = parts.get("entitypath")
    if in_string and args.hub and args.hub != in_string:
        sys.exit(f"--hub is '{args.hub}' but the connection string is for '{in_string}'.")
    hub = in_string or args.hub or input("Event hub name: ").strip()
    if not hub:
        sys.exit("An event hub name is needed.")

    sent = 0
    try:
        producer = EventHubProducerClient.from_connection_string(
            conn,
            eventhub_name=hub,
            transport_type=TransportType.AmqpOverWebsocket if args.websocket else TransportType.Amqp,
            retry_total=1,
            **({"connection_verify": args.ca_file} if args.ca_file else {}),
        )
        with producer:
            print(f"Connecting to {hub}...")
            for batch in build_batches(producer, bodies, args.key):
                producer.send_batch(batch)
                sent += len(batch)
    except (EventHubError, ValueError, OSError) as e:
        if "CERTIFICATE_VERIFY_FAILED" in str(e):
            hint = "Your network may inspect HTTPS traffic. Ask IT for the company root certificate and pass it with --ca-file."
        elif isinstance(e, AuthenticationError):
            hint = "Check the key, the event hub name, and that the policy has the Send permission."
        elif isinstance(e, ConnectError):
            hint = "Check the Endpoint, event hub name and namespace firewall."
            if not args.websocket:
                hint += " If port 5671 is blocked on your network, add --websocket."
        else:
            hint = ""
        already = f"\n{sent:,} of {len(bodies):,} events were already sent; rerunning will duplicate them." if sent else ""
        reason = str(e).split("\n")[0]
        sys.exit(f"Send failed: {reason}\n{hint}{already}")
    print(f"Sent {sent:,} event{'' if sent == 1 else 's'} from {os.path.basename(path)} to {hub}.")


if __name__ == "__main__":
    main()
