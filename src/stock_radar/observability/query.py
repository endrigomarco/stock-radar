import argparse
from collections import deque
import json
import os
from pathlib import Path

LOOKUP_KEYS = ("request_id", "error_id", "fingerprint", "receipt_id")
DEFAULT_LEVELS = ("ERROR", "WARNING")
ROTATED_FILE_COUNT = 5


def parse_event(raw_line: bytes) -> dict | None:
    try:
        event = json.loads(raw_line.decode("utf-8"))
    except ValueError:
        return None
    if not isinstance(event, dict):
        return None
    return event


def matches_lookup(event: dict, lookup_id: str, severity: str | None = None) -> bool:
    if severity is not None and event.get("level") != severity:
        return False
    if lookup_id:
        return any(event.get(key) == lookup_id for key in LOOKUP_KEYS)
    level = event.get("level")
    return any(level == selected for selected in DEFAULT_LEVELS)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--id", default=os.environ.get("ERROR_LOOKUP_ID", ""))
    parser.add_argument("--limit", type=int, default=30)
    parser.add_argument("--level", choices=DEFAULT_LEVELS, default=None)
    args = parser.parse_args()
    if not 1 <= args.limit <= 1000:
        parser.error("limit must be between 1 and 1000")
    directory = Path(os.environ.get("LOG_DIRECTORY", "/var/log/stock-radar"))
    files = [directory / f"events.jsonl.{index}" for index in range(ROTATED_FILE_COUNT, 0, -1)] + [directory / "events.jsonl"]
    events = deque(maxlen=args.limit)
    for path in files:
        try:
            with path.open("rb") as stream:
                for raw_line in stream:
                    event = parse_event(raw_line)
                    if event is not None and matches_lookup(event, args.id, args.level):
                        events.append(event)
        except FileNotFoundError:
            continue
    for event in events:
        print(json.dumps(event, indent=2))
    if not events:
        print("No matching events in retained logs.")


if __name__ == "__main__":
    main()
