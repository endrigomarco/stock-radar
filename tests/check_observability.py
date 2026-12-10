from concurrent.futures import ThreadPoolExecutor
import json
import logging
import math
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

from stock_radar.app import create_app
from stock_radar.observability.logging import JsonFormatter, SharedRotatingHandler, configure_logging, emit
from stock_radar.observability.middleware import TelemetryBoundary
from stock_radar.observability.telemetry import Telemetry
from stock_radar.services.sources import SourceService
from stock_radar.services.webhooks import WebhookService, process_receipt
from stock_radar.settings import Settings


REJECTED_MARKER = "REJECTED_RECORD_MARKER_SHOULD_NOT_APPEAR"
REJECTED_SECRET = "SYNTHETIC_SECRET_IN_REJECTED_LINE"
NONFINITE_MARKER = "NONFINITE_RECORD_MARKER_SHOULD_NOT_APPEAR_IN_JSONL"
NO_MATCH_OUTPUT = "No matching events in retained logs.\n"
QUERY_COMMAND = [sys.executable, "-m", "stock_radar.observability.query"]


def event_line(sequence: int, level: str, **fields: object) -> bytes:
    return json.dumps({"sequence": sequence, "level": level, **fields}).encode()


def rejected_lines(secret: str) -> list[bytes]:
    marker = f"{REJECTED_MARKER} {REJECTED_SECRET} {secret}".encode()
    plausible = b'{"level": "ERROR", "request_id": "lookup-a", "sequence": 99, "note": "' + marker + b' \xff\xfe"}'
    return [
        b'{"level": "ERROR", "request_id": "lookup-a", "note": "' + marker + b'"',
        b'[1, "' + marker + b'"]',
        b"42",
        b"null",
        b'"' + marker + b'"',
        plausible,
        json.dumps({"level": ["ERROR"], "request_id": ["lookup-a"], "error_id": {"lookup-a": 1}, "note": marker.decode()}).encode(),
        b'{"level": "ERROR", "request_id": "lookup-a", "note": "' + marker + b'", "count": ' + b"9" * 5000 + b"}",
        b'{"level": "ERROR", "request_id": "lookup-a", "note": "' + marker + b'", "nested": ' + b"[" * 100000 + b"]" * 100000 + b"}",
    ]


def write_corrupt_logs(directory: Path, secret: str) -> None:
    rejected = rejected_lines(secret)
    directory.mkdir()
    (directory / "events.jsonl.3").write_bytes(b"\n".join([*rejected, event_line(1, "ERROR"), event_line(2, "INFO", request_id="lookup-a")]) + b"\n")
    (directory / "events.jsonl.2").write_bytes(b"")
    (directory / "events.jsonl.1").write_bytes(b"\n".join([event_line(3, "WARNING", fingerprint="lookup-a"), rejected[5], rejected[1], event_line(4, "INFO", receipt_id="lookup-a")]) + b"\n")
    (directory / "events.jsonl").write_bytes(b"\n".join([event_line(5, "ERROR"), rejected[0], rejected[6], event_line(6, "INFO", error_id="lookup-a")]))


def invoke_lookup(directory: Path, secret: str, *arguments: str, environment_id: str = "") -> str:
    environment = {key: value for key, value in os.environ.items() if key != "ERROR_LOOKUP_ID"}
    result = subprocess.run([*QUERY_COMMAND, *arguments], env={**environment, "LOG_DIRECTORY": str(directory), "ERROR_LOOKUP_ID": environment_id}, capture_output=True, text=True)
    assert result.returncode == 0 and result.stderr == "", result.stderr
    for private in [REJECTED_MARKER, REJECTED_SECRET, secret, "Traceback"]:
        assert private not in result.stdout and private not in result.stderr
    return result.stdout


def run_lookup(directory: Path, secret: str, *arguments: str, environment_id: str = "") -> list[int]:
    stdout = invoke_lookup(directory, secret, *arguments, environment_id=environment_id)
    if stdout == NO_MATCH_OUTPUT:
        return []
    decoder = json.JSONDecoder()
    sequences = []
    position = 0
    while position < len(stdout.rstrip()):
        event, position = decoder.raw_decode(stdout, position)
        sequences.append(event["sequence"])
        position += len(stdout[position:]) - len(stdout[position:].lstrip())
    return sequences


def reject_constant(token: str) -> None:
    raise ValueError(f"non-standard JSON constant {token}")


def finite_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError(f"non-finite JSON number {token}")
    return value


def run_jsonl_events(directory: Path, secret: str, *arguments: str) -> list[dict]:
    stdout = invoke_lookup(directory, secret, "--format", "jsonl", *arguments)
    assert stdout == "" or stdout.endswith("\n"), stdout
    assert "No matching events" not in stdout and "\r" not in stdout and NONFINITE_MARKER not in stdout
    events = []
    for line in stdout[:-1].split("\n") if stdout else []:
        assert line and line == line.strip() and ": " not in line and ", " not in line, line
        event = json.loads(line, parse_constant=reject_constant, parse_float=finite_float)
        assert isinstance(event, dict), line
        events.append(event)
    return events


def run_jsonl_lookup(directory: Path, secret: str, *arguments: str) -> list[int]:
    return [event["sequence"] for event in run_jsonl_events(directory, secret, *arguments)]


def assert_usage_error(directory: Path, *arguments: str) -> None:
    rejected = subprocess.run([*QUERY_COMMAND, *arguments], env={**os.environ, "LOG_DIRECTORY": str(directory)}, capture_output=True, text=True)
    assert rejected.returncode == 2 and "invalid choice" in rejected.stderr and rejected.stdout == "", rejected.stderr


def check_corrupt_lookup(directory: Path, secret: str) -> None:
    write_corrupt_logs(directory, secret)
    assert all(secret.encode() in line for line in rejected_lines(secret) if line not in (b"42", b"null"))
    assert run_lookup(directory, secret) == [1, 3, 5]
    assert run_lookup(directory, secret, "--id", "lookup-a") == [2, 3, 4, 6]
    assert run_lookup(directory, secret, "--limit", "2") == [3, 5]
    assert run_lookup(directory, secret, "--id", "lookup-a", "--limit", "3") == [3, 4, 6]
    assert run_lookup(directory / "missing", secret) == []
    assert run_lookup(directory, secret, "--level", "ERROR") == [1, 5]
    assert run_lookup(directory, secret, "--level", "WARNING") == [3]
    assert run_lookup(directory, secret, "--id", "lookup-a", "--level", "WARNING") == [3]
    assert run_lookup(directory, secret, "--id", "lookup-a", "--level", "ERROR") == []


def write_level_logs(directory: Path) -> None:
    directory.mkdir()
    (directory / "events.jsonl.2").write_bytes(b"\n".join([event_line(1, "ERROR", request_id="lookup-a"), event_line(2, "WARNING", request_id="lookup-a")]) + b"\n")
    (directory / "events.jsonl.1").write_bytes(b"\n".join([event_line(3, "ERROR", request_id="lookup-b"), event_line(4, "WARNING", error_id="lookup-a"), event_line(5, "INFO", receipt_id="lookup-a"), event_line(6, "ERROR", fingerprint="lookup-a")]) + b"\n")
    (directory / "events.jsonl").write_bytes(b"\n".join([event_line(7, "WARNING"), event_line(8, "ERROR", receipt_id="lookup-a")]) + b"\n")


def check_level_lookup(directory: Path, secret: str) -> None:
    write_level_logs(directory)
    assert run_lookup(directory, secret, "--level", "ERROR") == [1, 3, 6, 8]
    assert run_lookup(directory, secret, "--level", "WARNING") == [2, 4, 7]
    assert run_lookup(directory, secret, "--id", "lookup-a", "--level", "ERROR") == [1, 6, 8]
    assert run_lookup(directory, secret, "--id", "lookup-a", "--level", "WARNING") == [2, 4]
    assert run_lookup(directory, secret, "--id", "lookup-a", "--level", "ERROR", "--limit", "2") == [6, 8]
    assert run_lookup(directory, secret, "--id", "lookup-a", "--level", "WARNING", "--limit", "1") == [4]
    assert run_lookup(directory, secret, "--id", "lookup-b", "--level", "WARNING") == []
    assert run_lookup(directory, secret, "--id", "missing", "--level", "ERROR") == []
    assert run_lookup(directory, secret, "--id", "lookup-a") == [1, 2, 4, 5, 6, 8]
    assert run_lookup(directory, secret) == [1, 2, 3, 4, 6, 7, 8]
    assert run_lookup(directory, secret, "--level", "WARNING", environment_id="lookup-a") == [2, 4]
    for invalid in ["INFO", "error"]:
        assert_usage_error(directory, "--level", invalid)


def check_jsonl_lookup(corrupt: Path, levels: Path, secret: str) -> None:
    assert run_jsonl_lookup(corrupt, secret) == [1, 3, 5]
    assert run_jsonl_lookup(corrupt, secret, "--id", "lookup-a") == [2, 3, 4, 6]
    assert run_jsonl_lookup(corrupt, secret, "--id", "lookup-a", "--level", "WARNING") == [3]
    assert run_jsonl_lookup(corrupt, secret, "--id", "lookup-a", "--limit", "3") == [3, 4, 6]
    assert run_jsonl_lookup(corrupt, secret, "--limit", "2") == [3, 5]
    assert run_jsonl_lookup(levels, secret, "--id", "lookup-a", "--level", "ERROR", "--limit", "2") == [6, 8]
    assert invoke_lookup(corrupt, secret, "--format", "jsonl", "--id", "lookup-a", "--level", "ERROR") == ""
    assert invoke_lookup(corrupt / "missing", secret, "--format", "jsonl") == ""
    for arguments in [("--id", "lookup-a"), ("--level", "ERROR", "--limit", "1"), ()]:
        assert invoke_lookup(corrupt, secret, "--format", "pretty", *arguments) == invoke_lookup(corrupt, secret, *arguments)
    for directory, arguments in [(corrupt, ("--id", "lookup-a", "--level", "ERROR")), (corrupt / "missing", ())]:
        assert invoke_lookup(directory, secret, *arguments) == NO_MATCH_OUTPUT
        assert invoke_lookup(directory, secret, "--format", "pretty", *arguments) == NO_MATCH_OUTPUT
    for invalid in ["json", "JSONL", "Pretty", ""]:
        assert_usage_error(corrupt, "--format", invalid)


def write_nonfinite_logs(directory: Path) -> None:
    def nonfinite(sequence: int, level: str, value: bytes) -> bytes:
        return b'{"sequence": %d, "level": "%s", "request_id": "lookup-a", "note": "%s", "value": [%s]}' % (sequence, level.encode(), NONFINITE_MARKER.encode(), value)

    directory.mkdir()
    (directory / "events.jsonl.1").write_bytes(b"\n".join([event_line(1, "ERROR", request_id="lookup-a", note="line one\nline two"), nonfinite(2, "ERROR", b"NaN"), nonfinite(3, "WARNING", b"1e999")]) + b"\n")
    (directory / "events.jsonl").write_bytes(b"\n".join([nonfinite(4, "ERROR", b"Infinity"), b'{"level": "ERROR", "request_id": "lookup-a"', event_line(5, "INFO", request_id="lookup-a"), nonfinite(6, "ERROR", b"-Infinity"), event_line(7, "WARNING", request_id="lookup-a")]) + b"\n")


def check_nonfinite_jsonl(directory: Path, secret: str) -> None:
    write_nonfinite_logs(directory)
    events = run_jsonl_events(directory, secret, "--id", "lookup-a")
    assert [event["sequence"] for event in events] == [1, 5, 7]
    assert events[0]["note"] == "line one\nline two"
    assert run_jsonl_lookup(directory, secret, "--id", "lookup-a", "--limit", "2") == [5, 7]
    assert run_jsonl_lookup(directory, secret, "--level", "ERROR", "--limit", "1") == [1]
    assert run_jsonl_lookup(directory, secret, "--level", "WARNING") == [7]
    assert run_lookup(directory, secret, "--id", "lookup-a") == [1, 2, 3, 4, 5, 6, 7]
    assert run_lookup(directory, secret, "--id", "lookup-a", "--limit", "2") == [6, 7]


def main() -> None:
    secret = "SENSITIVE_TEST_MARKER_DO_NOT_LOG"
    settings = Settings.from_environment()
    reader = {"Authorization": "Bearer " + settings.reader_token.get_secret_value()}
    with TemporaryDirectory() as directory:
        configured = settings.model_copy(update={"log_directory": directory})
        app = create_app(configured)
        with TestClient(app, base_url="http://localhost:8000") as client:
            response = client.get("/v1/sources", headers=reader)
            UUID(response.headers["x-request-id"])
            assert client.get("/metrics").status_code == 401
            with patch.object(SourceService, "list_sources", side_effect=RuntimeError(secret)):
                response = client.get("/v1/sources?code=" + secret, headers={**reader, "X-Request-ID": secret, "X-Stock-Radar-Request-ID": secret})
                assert response.status_code == 500 and response.json() == {"error": {"code": "internal_error"}}
                error_id = response.headers["x-error-id"]
                failed_request = response.headers["x-request-id"]
                UUID(error_id)
                assert secret not in response.text and failed_request != secret
                mcp = client.post("/mcp", headers={**reader, "Accept": "application/json, text/event-stream", "X-Stock-Radar-Request-ID": secret}, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_sources", "arguments": {"query": {}}}})
                result = mcp.json()["result"]
                assert result["isError"] and "internal_error" in str(result)
                assert mcp.headers["x-request-id"] in str(result), result
                assert secret not in mcp.text
            with patch.object(SourceService, "list_sources", side_effect=SQLAlchemyError(secret)):
                response = client.get("/v1/sources", headers=reader)
                assert response.status_code == 503 and response.headers["x-error-id"]
            with ThreadPoolExecutor(max_workers=4) as executor:
                responses = list(executor.map(lambda _: client.get("/v1/sources", headers=reader), range(8)))
            assert len({item.headers["x-request-id"] for item in responses}) == 8
            for _ in range(3):
                client.get("/v1/collections/" + str(uuid4()), headers=reader)
            receipt_id = uuid4()
            with patch.object(WebhookService, "process", side_effect=RuntimeError(secret)):
                assert not process_receipt(None, receipt_id, app.state.telemetry)
            metrics = client.get("/metrics", headers=reader)
            assert metrics.status_code == 200
            assert 'stock_radar_mcp_calls_total{outcome="error",tool="list_sources"} 1.0' in metrics.text
            assert 'stock_radar_errors_total{component="webhook"} 1.0' in metrics.text
            assert 'route="/v1/collections/{collection_id}"' in metrics.text
            assert secret not in metrics.text and failed_request not in metrics.text
            with patch("stock_radar.observability.logging.SharedRotatingHandler._open", side_effect=OSError(secret)):
                assert client.get("/v1/sources", headers=reader).status_code == 200
        telemetry = Telemetry()

        async def interrupted(scope, receive, send):
            await send({"type": "http.response.start", "status": 202, "headers": []})
            await send({"type": "http.response.body", "body": b"accepted"})
            raise RuntimeError(secret)

        boundary_client = TestClient(TelemetryBoundary(interrupted, telemetry))
        response = boundary_client.get("/" + secret)
        assert response.status_code == 202 and response.text == "accepted"
        boundary_client.close()
        configure_logging(directory)
        emit("test_logger_reopened")
        records = [json.loads(line) for line in (Path(directory) / "events.jsonl").read_text().splitlines()]
        error = next(item for item in records if item.get("error_id") == error_id)
        assert error["request_id"] == failed_request and error["frames"]
        assert "fingerprint" in error and "message" not in error
        assert any(item.get("request_id") == mcp.headers["x-request-id"] and item.get("component") == "mcp" for item in records)
        assert any(item.get("receipt_id") == str(receipt_id) and item.get("component") == "webhook" for item in records)
        assert any(item.get("phase") == "after_response" for item in records)
        retained = (Path(directory) / "events.jsonl").read_text()
        for private in [secret, settings.reader_token.get_secret_value(), settings.database_password.get_secret_value()]:
            assert private not in retained
        result = subprocess.run([sys.executable, "-m", "stock_radar.observability.query", "--id", error_id], env={**os.environ, "LOG_DIRECTORY": directory}, capture_output=True, text=True, check=True)
        assert error_id in result.stdout and secret not in result.stdout
        check_corrupt_lookup(Path(directory) / "corrupt", secret)
        check_level_lookup(Path(directory) / "levels", secret)
        check_jsonl_lookup(Path(directory) / "corrupt", Path(directory) / "levels", secret)
        check_nonfinite_jsonl(Path(directory) / "nonfinite", secret)
        rotation = Path(directory) / "rotation"
        rotation.mkdir()
        handlers = [SharedRotatingHandler(rotation / "events.jsonl", maxBytes=600, backupCount=2, delay=True) for _ in range(2)]
        for handler in handlers:
            handler.setFormatter(JsonFormatter())

        def write(index):
            record = logging.LogRecord("rotation", logging.ERROR, __file__, 1, "ignored", (), None)
            record.event_data = {"event": "rotation_check", "index": index}
            handlers[index % 2].handle(record)

        with ThreadPoolExecutor(max_workers=4) as executor:
            list(executor.map(write, range(30)))
        for handler in handlers:
            handler.close()
        assert (rotation / "events.jsonl.2").exists()
        assert not (rotation / "events.jsonl.3").exists()
        for path in [rotation / "events.jsonl", rotation / "events.jsonl.1", rotation / "events.jsonl.2"]:
            assert all(json.loads(line)["event"] == "rotation_check" for line in path.read_text().splitlines())
        configure_logging(None)
    print("Observability checks passed: safe HTTP/MCP boundaries, correlation, concurrent isolation, metrics, webhook errors, durable lookup, corrupt-record tolerance, severity filter, strict JSON Lines output and log-storage failure isolation.")


if __name__ == "__main__":
    main()
