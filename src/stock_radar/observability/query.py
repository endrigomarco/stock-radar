import argparse
from collections import deque
from collections.abc import Iterator
import json
import os
from pathlib import Path

LOOKUP_KEYS = ("request_id", "error_id", "fingerprint", "receipt_id")
DEFAULT_LEVELS = ("ERROR", "WARNING")


def parse_event(raw_line: bytes) -> dict | None:
    try:
        event = json.loads(raw_line.decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    return event if isinstance(event, dict) else None


def read_events(path: Path) -> Iterator[dict]:
    try:
        with path.open("rb") as stream:
            for raw_line in stream:
                event = parse_event(raw_line)
                if event is not None:
                    yield event
    except FileNotFoundError:
        return


def event_matches(event: dict, lookup_id: str, level: str | None) -> bool:
    if level and event.get("level") != level:
        return False
    if lookup_id:
        return any(event.get(key) == lookup_id for key in LOOKUP_KEYS)
    return event.get("level") in DEFAULT_LEVELS


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--id", default=os.environ.get("ERROR_LOOKUP_ID", ""))
    parser.add_argument("--limit", type=int, default=30)
    parser.add_argument("--level", choices=DEFAULT_LEVELS)
    args = parser.parse_args()
    if not 1 <= args.limit <= 1000:
        parser.error("limit must be between 1 and 1000")
    directory = Path(os.environ.get("LOG_DIRECTORY", "/var/log/stock-radar"))
    files = [directory / f"events.jsonl.{index}" for index in range(5, 0, -1)] + [directory / "events.jsonl"]
    events = deque(maxlen=args.limit)
    for path in files:
        for event in read_events(path):
            if event_matches(event, args.id, args.level):
                events.append(event)
    for event in events:
        print(json.dumps(event, indent=2))
    if not events:
        print("No matching events in retained logs.")


if __name__ == "__main__":
    main()
