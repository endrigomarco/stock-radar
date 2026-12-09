from concurrent.futures import ThreadPoolExecutor
import json
import logging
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


REJECTED_MARKER = "REJECTED_RECORD_MARKER"
LOOKUP_ID = "lookup-resilience-id"
SEVERITY_ID = "lookup-severity-id"
NO_MATCH = "No matching events in retained logs."


def execute_lookup(directory, arguments, lookup_id=""):
    environment = {**os.environ, "LOG_DIRECTORY": str(directory), "ERROR_LOOKUP_ID": lookup_id}
    result = subprocess.run([sys.executable, "-m", "stock_radar.observability.query", *arguments], env=environment, capture_output=True, check=False)
    return result.returncode, result.stdout.decode("utf-8"), result.stderr.decode("utf-8", errors="replace")


def run_lookup(directory, *arguments, lookup_id=""):
    returncode, stdout, stderr = execute_lookup(directory, arguments, lookup_id)
    assert returncode == 0, stderr
    assert stderr == "" and "Traceback" not in stdout, stderr
    return stdout


def reject_lookup(directory, *arguments):
    returncode, stdout, stderr = execute_lookup(directory, arguments)
    assert returncode == 2, (returncode, stdout, stderr)
    assert stdout == "" and "invalid choice" in stderr and "Traceback" not in stderr, stderr


def assert_no_rejected_content(output, secret):
    assert REJECTED_MARKER not in output and secret not in output, output


def write_lookup_fixture(lookup, secret):
    def record(**fields):
        return json.dumps(fields).encode("utf-8") + b"\n"

    lookup.mkdir()
    (lookup / "events.jsonl.5").write_bytes(record(level="ERROR", event="oldest_valid"))
    (lookup / "events.jsonl.1").write_bytes(b"".join([
        b'{"level": "ERROR", "event": "' + REJECTED_MARKER.encode() + b'", "secret": "' + secret.encode() + b'"\n',
        b"[1, 2]\n",
        b"42\n",
        b"null\n",
        b'"' + REJECTED_MARKER.encode() + b'"\n',
        b"\xff\xfe" + record(level="ERROR", event=REJECTED_MARKER, secret=secret),
        record(level=["ERROR"], event=REJECTED_MARKER, secret=secret),
        record(level={"name": "WARNING"}, event=REJECTED_MARKER, secret=secret),
        record(level="INFO", request_id=[LOOKUP_ID], error_id={"id": LOOKUP_ID}, event=REJECTED_MARKER, secret=secret),
        record(level="ERROR", event="middle_valid")
    ]))
    (lookup / "events.jsonl").write_bytes(b"".join([
        record(level="INFO", request_id=LOOKUP_ID, event="informational_match"),
        b"\x80not utf-8 " + secret.encode() + b"\n",
        record(level="WARNING", event="newest_valid"),
        record(level="INFO", event="unselected_info")
    ]))


def check_lookup_resilience(directory, secret):
    lookup = Path(directory) / "lookup"
    write_lookup_fixture(lookup, secret)
    default = run_lookup(lookup)
    positions = [default.find(name) for name in ("oldest_valid", "middle_valid", "newest_valid")]
    assert -1 not in positions and positions == sorted(positions), default
    assert "informational_match" not in default and "unselected_info" not in default
    assert default.count('"event"') == 3
    limited = run_lookup(lookup, "--limit", "2")
    assert "oldest_valid" not in limited and "middle_valid" in limited and "newest_valid" in limited
    by_id = run_lookup(lookup, "--id", LOOKUP_ID)
    assert "informational_match" in by_id and by_id.count('"event"') == 1, by_id
    assert run_lookup(lookup, "--id", "absent-lookup-id").strip() == NO_MATCH
    assert run_lookup(lookup / "missing").strip() == NO_MATCH
    for output in [default, limited, by_id]:
        assert_no_rejected_content(output, secret)


def event_names(output):
    decoder = json.JSONDecoder()
    names, position = [], 0
    text = output.strip()
    while position < len(text):
        event, position = decoder.raw_decode(text, position)
        names.append(event["event"])
        position = len(text) - len(text[position:].lstrip())
    return names


def write_severity_fixture(severity):
    def record(**fields):
        return json.dumps(fields).encode("utf-8") + b"\n"

    severity.mkdir()
    (severity / "events.jsonl.2").write_bytes(b"".join([
        record(level="ERROR", event="error_old", request_id=SEVERITY_ID),
        record(level="WARNING", event="warning_old")
    ]))
    (severity / "events.jsonl.1").write_bytes(b"".join([
        record(level="ERROR", event="error_mid"),
        record(level="WARNING", event="warning_id_mid", receipt_id=SEVERITY_ID)
    ]))
    (severity / "events.jsonl").write_bytes(b"".join([
        record(level="INFO", event="info_id", request_id=SEVERITY_ID),
        record(level="ERROR", event="error_id_new", error_id=SEVERITY_ID),
        record(level="WARNING", event="warning_new")
    ]))


def check_lookup_severity(directory):
    severity = Path(directory) / "severity"
    write_severity_fixture(severity)
    assert event_names(run_lookup(severity, "--level", "ERROR")) == ["error_old", "error_mid", "error_id_new"]
    assert event_names(run_lookup(severity, "--level", "WARNING")) == ["warning_old", "warning_id_mid", "warning_new"]
    assert event_names(run_lookup(severity, "--level", "ERROR", "--limit", "1")) == ["error_id_new"]
    assert event_names(run_lookup(severity, "--level", "WARNING", "--limit", "2")) == ["warning_id_mid", "warning_new"]
    assert event_names(run_lookup(severity, "--id", SEVERITY_ID, "--level", "ERROR")) == ["error_old", "error_id_new"]
    assert event_names(run_lookup(severity, "--id", SEVERITY_ID, "--level", "ERROR", "--limit", "1")) == ["error_id_new"]
    assert event_names(run_lookup(severity, "--id", SEVERITY_ID, "--level", "WARNING")) == ["warning_id_mid"]
    assert event_names(run_lookup(severity)) == ["error_old", "warning_old", "error_mid", "warning_id_mid", "error_id_new", "warning_new"]
    assert event_names(run_lookup(severity, "--id", SEVERITY_ID)) == ["error_old", "warning_id_mid", "info_id", "error_id_new"]
    assert event_names(run_lookup(severity, lookup_id=SEVERITY_ID)) == ["error_old", "warning_id_mid", "info_id", "error_id_new"]
    assert event_names(run_lookup(severity, "--level", "WARNING", lookup_id=SEVERITY_ID)) == ["warning_id_mid"]
    assert run_lookup(severity, "--id", "absent-severity-id", "--level", "ERROR").strip() == NO_MATCH
    assert run_lookup(Path(directory) / "lookup", "--id", LOOKUP_ID, "--level", "WARNING").strip() == NO_MATCH
    for invalid in ["INFO", "error", "Warning", ""]:
        reject_lookup(severity, "--level", invalid)


def reject_constant(name):
    raise ValueError("nonstandard JSON constant " + name)


def jsonl_names(output):
    if output == "":
        return []
    assert output.endswith("\n"), output
    names = []
    for line in output[:-1].split("\n"):
        event = json.loads(line, parse_constant=reject_constant)
        assert isinstance(event, dict) and line == json.dumps(event, separators=(",", ":")), line
        names.append(event["event"])
    return names


def write_non_finite_fixture(non_finite):
    non_finite.mkdir()
    (non_finite / "events.jsonl.1").write_bytes(b"".join([
        b'{"level": "ERROR", "event": "finite_old", "ratio": 1.5}\n',
        b'{"level": "ERROR", "event": "' + REJECTED_MARKER.encode() + b'", "ratio": NaN}\n'
    ]))
    (non_finite / "events.jsonl").write_bytes(b"".join([
        b'{"level": "ERROR", "event": "' + REJECTED_MARKER.encode() + b'", "ratio": Infinity}\n',
        b'{"level": "ERROR", "event": "finite_new", "detail": "line one\\nline two"}\n',
        b'{"level": "ERROR", "event": "' + REJECTED_MARKER.encode() + b'", "nested": {"values": [-Infinity]}}\n'
    ]))


def check_lookup_jsonl(directory, secret):
    lookup = Path(directory) / "lookup"
    severity = Path(directory) / "severity"
    resilient = run_lookup(lookup, "--format", "jsonl")
    assert jsonl_names(resilient) == ["oldest_valid", "middle_valid", "newest_valid"], resilient
    assert_no_rejected_content(resilient, secret)
    assert jsonl_names(run_lookup(lookup, "--format", "jsonl", "--limit", "2")) == ["middle_valid", "newest_valid"]
    assert jsonl_names(run_lookup(lookup, "--id", LOOKUP_ID, "--format", "jsonl")) == ["informational_match"]
    assert jsonl_names(run_lookup(severity, "--id", SEVERITY_ID, "--level", "ERROR", "--format", "jsonl")) == ["error_old", "error_id_new"]
    assert jsonl_names(run_lookup(severity, "--id", SEVERITY_ID, "--level", "ERROR", "--limit", "1", "--format", "jsonl")) == ["error_id_new"]
    assert jsonl_names(run_lookup(severity, "--level", "WARNING", "--format", "jsonl", lookup_id=SEVERITY_ID)) == ["warning_id_mid"]
    assert run_lookup(severity, "--id", "absent-severity-id", "--level", "ERROR", "--format", "jsonl") == ""
    assert run_lookup(lookup, "--id", LOOKUP_ID, "--level", "WARNING", "--format", "jsonl") == ""
    assert run_lookup(lookup / "missing", "--format", "jsonl") == ""
    assert run_lookup(severity) == run_lookup(severity, "--format", "pretty")
    assert run_lookup(lookup / "missing", "--format", "pretty").strip() == NO_MATCH
    non_finite = Path(directory) / "non-finite"
    write_non_finite_fixture(non_finite)
    strict = run_lookup(non_finite, "--format", "jsonl", "--limit", "2")
    assert jsonl_names(strict) == ["finite_old", "finite_new"], strict
    assert "line one\\nline two" in strict and REJECTED_MARKER not in strict
    for invalid in ["JSONL", "json", ""]:
        reject_lookup(severity, "--format", invalid)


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
        check_lookup_resilience(directory, secret)
        check_lookup_severity(directory)
        check_lookup_jsonl(directory, secret)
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
    print("Observability checks passed: safe HTTP/MCP boundaries, correlation, concurrent isolation, metrics, webhook errors, durable lookup, malformed-record lookup, severity-filtered lookup, JSON Lines lookup and log-storage failure isolation.")


if __name__ == "__main__":
    main()
