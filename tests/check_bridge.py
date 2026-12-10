import io
import json
import logging
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import asynccontextmanager, contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path

import anyio
import uvicorn
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from mcp.server.lowlevel import Server
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.shared.exceptions import MCPError
from pydantic import BaseModel
from starlette.responses import JSONResponse, Response

CHECKS_DIRECTORY = Path(__file__).resolve().parent
PLUGIN_DIRECTORY = Path(os.environ.get("BRIDGE_PLUGIN_DIRECTORY", "/plugin"))
BRIDGE_DIRECTORY = PLUGIN_DIRECTORY / "mcp"
SYNTHETIC_TOKEN = "synthetic-reader-token-for-bridge-checks-only"
WRONG_TOKEN = "synthetic-wrong-token-for-bridge-checks-only"
SECRET_MARKER = "synthetic-secret-marker"
ACCEPTED_ENDPOINTS = (
    "https://synthetic.example/mcp",
    "https://synthetic.example",
    "https://synthetic-host.example:1/mcp",
    "https://synthetic-host.example:443/nested/mcp/path",
    "https://synthetic-host.example:65535/mcp",
    "https://synthetic-host.example:08444/mcp",
    "https://a.b-c.d1.example:8444/mcp",
    "https://127.0.0.1:8444/mcp",
    "https://[::1]:8444/mcp",
    "https://[::1]/mcp",
    "https://[2001:db8::1]:443/mcp",
)
LONG_LABEL = "a" * 64
LONG_HOSTNAME = ".".join(["a" * 63] * 4)
REJECTED_ENDPOINTS = (
    "",
    "http://synthetic.example/mcp",
    "synthetic.example/mcp",
    "ftp://synthetic.example/mcp",
    "https:///mcp",
    f"https://synthetic.example/mcp?token={SECRET_MARKER}",
    "https://synthetic.example/mcp?",
    f"https://synthetic.example/mcp#{SECRET_MARKER}",
    "https://synthetic.example/mcp#",
    f"https://synthetic.example?{SECRET_MARKER}",
    " https://synthetic.example/mcp",
    "https://synthetic.example/mcp ",
    "\thttps://synthetic.example/mcp",
    "https://synthetic.example/mcp\n",
    "https://synthetic\t.example/mcp",
    "https://synthetic.example/m cp",
    "https://synthetic.example\x00/mcp",
    "https://synthetic.example/mcp\x7f",
    "https://@synthetic.example/mcp",
    "https://:@synthetic.example/mcp",
    f"https://{SECRET_MARKER}@synthetic.example/mcp",
    f"https://user:{SECRET_MARKER}@synthetic.example/mcp",
    "https://synthetic.example:/mcp",
    "https://synthetic.example:0/mcp",
    "https://synthetic.example:65536/mcp",
    "https://synthetic.example:99999/mcp",
    "https://synthetic.example:-1/mcp",
    "https://synthetic.example:+443/mcp",
    "https://synthetic.example:8_443/mcp",
    "https://synthetic.example:44a/mcp",
    "https://synthetic.example:443:443/mcp",
    "https://synthetic.example:\uff14\uff14\uff13/mcp",
    "https://synthetic_host.example/mcp",
    "https://-synthetic.example/mcp",
    "https://synthetic-.example/mcp",
    "https://synthetic..example/mcp",
    "https://.synthetic.example/mcp",
    "https://synthetic.example./mcp",
    f"https://{LONG_LABEL}.example/mcp",
    f"https://{LONG_HOSTNAME}/mcp",
    "https://256.1.1.1/mcp",
    "https://1.2.3/mcp",
    "https://01.2.3.4/mcp",
    "https://synthetic%2Eexample/mcp",
    "https://synth\u00e9tic.example/mcp",
    "https://synthetic\uff0eexample/mcp",
    "https://[::1/mcp",
    "https://::1]/mcp",
    "https://[::1]x/mcp",
    "https://[]/mcp",
    "https://[not-ipv6]/mcp",
    "https://[::1]:/mcp",
    "https://[::1]:65536/mcp",
    "https://[127.0.0.1]/mcp",
    "https://[fe80::1%25eth0]/mcp",
    "https://[::1]]/mcp",
    "https://[[::1]]/mcp",
)
FIRST_CURSOR = f"{SECRET_MARKER}-cursor-1"
SECOND_CURSOR = f"{SECRET_MARKER}-cursor-2"
PAGINATED_ENDPOINT = f"https://{SECRET_MARKER}.example/mcp"
UNSUPPORTED_ARGUMENTS = (
    ["--bogus"],
    ["--CHECK"],
    ["check"],
    ["--check="],
    [""],
    ["--check", "--check"],
    ["--check", "extra"],
    ["extra", "--check"],
    ["--check", "--bogus", "--check"],
    [f"--token={SYNTHETIC_TOKEN}"],
    ["--check", f"--credential={SECRET_MARKER}"],
)

sys.path.insert(0, str(BRIDGE_DIRECTORY))

import bridge


class SyntheticStatus(BaseModel):
    version: str
    capabilities: list[str]


def synthetic_application(seen_authorization: list[str]):
    server = MCPServer("Synthetic Stock Radar", version="9.9.9", log_level="ERROR")

    @server.tool(description="Synthetic status with structured output.")
    def service_status() -> SyntheticStatus:
        return SyntheticStatus(version="9.9.9", capabilities=["synthetic"])

    @server.tool(description="Synthetic echo with one argument.")
    def echo(text: str) -> str:
        return f"echo:{text}"

    @server.tool(description="Synthetic tool that always fails.")
    def always_fails() -> str:
        raise ToolError("synthetic failure; request_id=synthetic")

    application = server.streamable_http_app(stateless_http=True, json_response=True)

    async def guarded(scope, receive, send):
        if scope["type"] == "http":
            headers = dict(scope["headers"])
            authorization = headers.get(b"authorization", b"").decode("latin1")
            seen_authorization.append(authorization)
            if authorization != f"Bearer {SYNTHETIC_TOKEN}":
                await JSONResponse({"error": {"code": "unauthorized"}}, status_code=401)(scope, receive, send)
                return
        await application(scope, receive, send)

    return guarded


def redirecting_application(location: str):
    async def application(scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                    continue
                await send({"type": "lifespan.shutdown.complete"})
                return
        await Response(status_code=307, headers={"Location": location})(scope, receive, send)

    return application


def synthetic_tools(page: int, count: int) -> list[types.Tool]:
    return [
        types.Tool(name=f"{SECRET_MARKER}_page_{page}_tool_{index}", input_schema={"type": "object"})
        for index in range(count)
    ]


def paginated_application(pages: dict[str | None, tuple[int, str | None]], received_cursors: list[str | None]):
    async def list_tools(context, params: types.PaginatedRequestParams | None) -> types.ListToolsResult:
        cursor = None if params is None else params.cursor
        received_cursors.append(cursor)
        if cursor not in pages:
            raise MCPError(types.INVALID_PARAMS, "unknown synthetic cursor")
        count, next_cursor = pages[cursor]
        page = list(pages).index(cursor)
        return types.ListToolsResult(tools=synthetic_tools(page, count), next_cursor=next_cursor)

    server = Server("Synthetic paginated Stock Radar", version="9.9.9", on_list_tools=list_tools)
    return server.streamable_http_app(stateless_http=True, json_response=True)


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@contextmanager
def running(application):
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(application, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "synthetic server did not start"
        time.sleep(0.05)
    try:
        yield port
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@asynccontextmanager
async def bridged(endpoint: str, token: str, error_log):
    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-I", "-B", str(CHECKS_DIRECTORY / "bridge_harness.py")],
        env={
            "BRIDGE_TEST_PLUGIN_DIRECTORY": str(BRIDGE_DIRECTORY),
            "BRIDGE_TEST_ENDPOINT": endpoint,
            "BRIDGE_TEST_TOKEN": token,
        },
    )
    async with stdio_client(parameters, errlog=error_log) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream, read_timeout_seconds=30) as session:
            await session.initialize()
            yield session


async def expect_failure(session: ClientSession) -> None:
    for operation in (session.list_tools, lambda: session.call_tool("service_status", {})):
        try:
            result = await operation()
        except MCPError as error:
            assert error.code == bridge.UNAVAILABLE_CODE, error
            continue
        raise AssertionError(f"transport failure became a result: {result}")


async def check_forwarding(endpoint: str, error_log) -> None:
    async with bridge.remote_session(endpoint, SYNTHETIC_TOKEN) as direct:
        expected = await direct.list_tools()
    async with bridged(endpoint, SYNTHETIC_TOKEN, error_log) as session:
        listed = await session.list_tools()
        assert [tool.model_dump() for tool in listed.tools] == [tool.model_dump() for tool in expected.tools]
        assert {tool.name for tool in listed.tools} == {"service_status", "echo", "always_fails"}
        status_tool = next(tool for tool in listed.tools if tool.name == "service_status")
        assert status_tool.description == "Synthetic status with structured output."
        assert status_tool.output_schema is not None
        status = await session.call_tool("service_status", {})
        assert status.is_error is False
        assert status.structured_content == {"version": "9.9.9", "capabilities": ["synthetic"]}
        assert json.loads(status.content[0].text) == status.structured_content
        echoed = await session.call_tool("echo", {"text": "synthetic"})
        assert echoed.is_error is False and echoed.content[0].text == "echo:synthetic"
        failed = await session.call_tool("always_fails", {})
        assert failed.is_error is True
        assert "synthetic failure; request_id=synthetic" in failed.content[0].text, failed
        invalid = await session.call_tool("echo", {})
        assert invalid.is_error is True
        missing = await session.call_tool("not_a_tool", {})
        assert missing.is_error is True


async def check_failures(endpoint: str, closed_endpoint: str, redirect_endpoint: str, error_log) -> None:
    async with bridged(endpoint, WRONG_TOKEN, error_log) as session:
        await expect_failure(session)
    async with bridged(closed_endpoint, SYNTHETIC_TOKEN, error_log) as session:
        await expect_failure(session)
    async with bridged(redirect_endpoint, SYNTHETIC_TOKEN, error_log) as session:
        await expect_failure(session)


def assert_safe_message(message: str, endpoint: str) -> None:
    assert SECRET_MARKER not in message, "diagnostic disclosed a synthetic secret"
    assert "Traceback" not in message and "Bearer" not in message
    assert not endpoint.strip() or endpoint.strip() not in message, "diagnostic echoed a rejected endpoint"


def check_endpoint_validation() -> None:
    assert bridge.validate_endpoint(bridge.ENDPOINT) == bridge.ENDPOINT
    for accepted in ACCEPTED_ENDPOINTS:
        assert bridge.validate_endpoint(accepted) == accepted, accepted
    for index, rejected in enumerate(REJECTED_ENDPOINTS):
        try:
            bridge.validate_endpoint(rejected)
        except bridge.BridgeConfigurationError as error:
            assert error.__cause__ is None and (error.__context__ is None or error.__suppress_context__)
            assert_safe_message(str(error), rejected)
            continue
        raise AssertionError(f"accepted rejected endpoint fixture {index}")


@contextmanager
def startup_spies(calls: list[tuple]):
    originals = (bridge.ENDPOINT, bridge.read_token, bridge.check, bridge.serve)
    root = logging.getLogger()
    root_state = (list(root.handlers), root.level)

    def read_token() -> str:
        calls.append(("read_token",))
        return SYNTHETIC_TOKEN

    async def check(endpoint: str, token: str) -> int:
        calls.append(("check", endpoint, token))
        return 0

    async def serve(endpoint: str, token: str) -> None:
        calls.append(("serve", endpoint, token))

    bridge.read_token, bridge.check, bridge.serve = read_token, check, serve
    try:
        yield
    finally:
        bridge.ENDPOINT, bridge.read_token, bridge.check, bridge.serve = originals
        root.handlers[:] = root_state[0]
        root.setLevel(root_state[1])


def run_main(endpoint: str, arguments: list[str], calls: list[tuple]) -> tuple[int, str, str]:
    output, errors = io.StringIO(), io.StringIO()
    with startup_spies(calls), redirect_stdout(output), redirect_stderr(errors):
        bridge.ENDPOINT = endpoint
        result = bridge.main(arguments)
    return result, output.getvalue(), errors.getvalue()


def check_startup_validation() -> None:
    original_endpoint = bridge.ENDPOINT
    for index, rejected in enumerate(REJECTED_ENDPOINTS):
        for arguments in (["--check"], []):
            calls: list[tuple] = []
            result, output, errors = run_main(rejected, arguments, calls)
            assert result == bridge.EXIT_CONFIGURATION, f"fixture {index} returned {result}"
            assert calls == [], f"fixture {index} reached credential or network work"
            assert output == ""
            assert errors.startswith(f"{bridge.BRIDGE_NAME}: ")
            assert_safe_message(errors, rejected)
    for accepted in (bridge.ENDPOINT, "https://synthetic.example/mcp", "https://synthetic.example:8444/nested/mcp"):
        calls = []
        assert run_main(accepted, ["--check"], calls) == (0, "", "")
        assert calls == [("read_token",), ("check", accepted, SYNTHETIC_TOKEN)]
        calls = []
        assert run_main(accepted, [], calls) == (0, "", "")
        assert calls == [("read_token",), ("serve", accepted, SYNTHETIC_TOKEN)]
    assert bridge.ENDPOINT == original_endpoint
    assert bridge.read_token.__module__ == bridge.__name__


def assert_usage_error(result: int, output: str, errors: str, arguments: list[str]) -> None:
    assert result == bridge.EXIT_CONFIGURATION, f"{arguments!r} returned {result}"
    assert output == ""
    assert errors == f"{bridge.BRIDGE_NAME}: unknown arguments. Use no argument or --check.\n", errors
    assert SYNTHETIC_TOKEN not in errors and SECRET_MARKER not in errors and "Keychain" not in errors


def check_argument_validation() -> None:
    original_endpoint = bridge.ENDPOINT
    for arguments in UNSUPPORTED_ARGUMENTS:
        for endpoint in (bridge.ENDPOINT, "http://synthetic.example/mcp", f"https://{SECRET_MARKER}@synthetic.example/mcp"):
            calls: list[tuple] = []
            result, output, errors = run_main(endpoint, arguments, calls)
            assert_usage_error(result, output, errors, arguments)
            assert calls == [], f"{arguments!r} reached credential or network work"
    assert bridge.ENDPOINT == original_endpoint
    completed = subprocess.run(
        [sys.executable, "-I", "-B", str(BRIDGE_DIRECTORY / "bridge.py"), "--check", f"--token={SYNTHETIC_TOKEN}"],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert_usage_error(completed.returncode, completed.stdout, completed.stderr, ["--check", "--token"])


def check_configuration() -> None:
    check_endpoint_validation()
    check_startup_validation()
    check_argument_validation()
    original = bridge.SECURITY_COMMAND
    bridge.SECURITY_COMMAND = "/nonexistent/security"
    try:
        bridge.read_token()
    except bridge.BridgeConfigurationError:
        pass
    else:
        raise AssertionError("missing Keychain command was accepted")
    finally:
        bridge.SECURITY_COMMAND = original
    manifest = json.loads((PLUGIN_DIRECTORY / ".claude-plugin" / "plugin.json").read_text())
    assert manifest["version"] == bridge.BRIDGE_VERSION
    server = manifest["mcpServers"]["stock-radar"]
    assert server == {"command": "/bin/sh", "args": ["${CLAUDE_PLUGIN_ROOT}/mcp/start.sh"]}
    completed = subprocess.run(
        [sys.executable, "-I", "-B", str(BRIDGE_DIRECTORY / "bridge.py"), "--check"],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert completed.returncode == bridge.EXIT_CONFIGURATION, completed
    assert completed.stdout == ""
    assert "Keychain" in completed.stderr


class PagedSession:
    def __init__(self, pages: list[tuple[int, str | None]]):
        self.pages = pages
        self.requested_cursors: list[str | None] = []

    async def list_tools(self, *, params: types.PaginatedRequestParams | None = None) -> types.ListToolsResult:
        index = len(self.requested_cursors)
        assert index < len(self.pages), "check requested a page beyond the synthetic catalog"
        self.requested_cursors.append(None if params is None else params.cursor)
        count, next_cursor = self.pages[index]
        return types.ListToolsResult(tools=synthetic_tools(index, count), next_cursor=next_cursor)


def run_paged_check(pages: list[tuple[int, str | None]]) -> tuple[int, str, str, list[str | None]]:
    session = PagedSession(pages)
    original = bridge.remote_session

    @asynccontextmanager
    async def fake_remote_session(endpoint: str, token: str):
        assert (endpoint, token) == (PAGINATED_ENDPOINT, SYNTHETIC_TOKEN)
        yield session

    output, errors = io.StringIO(), io.StringIO()
    bridge.remote_session = fake_remote_session
    try:
        with redirect_stdout(output), redirect_stderr(errors):
            result = anyio.run(bridge.check, PAGINATED_ENDPOINT, SYNTHETIC_TOKEN)
    finally:
        bridge.remote_session = original
    return result, output.getvalue(), errors.getvalue(), session.requested_cursors


def assert_check_passed(pages: list[tuple[int, str | None]], total: int, cursors: list[str | None]) -> None:
    result, output, errors, requested = run_paged_check(pages)
    assert result == 0, errors
    assert output == ""
    assert errors == f"{bridge.BRIDGE_NAME}: check passed, {total} tools discovered.\n", errors
    assert requested == cursors, requested


def assert_pagination_failure(result: int, output: str, errors: str, message: str) -> None:
    assert result == bridge.EXIT_UNAVAILABLE, errors
    assert output == ""
    assert errors == f"{bridge.BRIDGE_NAME}: check failed ({message}).\n", errors
    assert "check passed" not in errors
    assert_safe_message(errors, PAGINATED_ENDPOINT)


def assert_check_failed(pages: list[tuple[int, str | None]], message: str, request_count: int) -> None:
    result, output, errors, requested = run_paged_check(pages)
    assert_pagination_failure(result, output, errors, message)
    assert len(requested) == request_count, requested


def check_pagination_bounds() -> None:
    assert_check_passed([(2, FIRST_CURSOR), (1, None)], 3, [None, FIRST_CURSOR])
    assert_check_passed([(3, None)], 3, [None])
    assert_check_passed([(0, None)], 0, [None])
    assert_check_passed([(0, FIRST_CURSOR), (0, SECOND_CURSOR), (2, None)], 2, [None, FIRST_CURSOR, SECOND_CURSOR])
    assert_check_passed([(1, ""), (1, None)], 2, [None, ""])
    repeated = bridge.CHECK_REPEATED_CURSOR_MESSAGE
    assert_check_failed([(1, FIRST_CURSOR), (1, FIRST_CURSOR), (1, None)], repeated, 2)
    assert_check_failed([(1, ""), (1, ""), (1, None)], repeated, 2)
    assert_check_failed([(1, FIRST_CURSOR), (1, SECOND_CURSOR), (1, FIRST_CURSOR), (1, None)], repeated, 3)
    limit = bridge.MAX_CHECK_PAGES
    cursors = [f"{SECRET_MARKER}-page-{page}" for page in range(1, limit + 1)]
    terminal = [(1, cursor) for cursor in cursors[: limit - 1]] + [(1, None)]
    assert_check_passed(terminal, limit, [None, *cursors[: limit - 1]])
    overflow = [(1, cursor) for cursor in cursors] + [(1, None)]
    assert_check_failed(overflow, bridge.CHECK_PAGE_LIMIT_MESSAGE, limit)


def run_harness_check(endpoint: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-I", "-B", str(CHECKS_DIRECTORY / "bridge_harness.py"), "--check"],
        env={
            "BRIDGE_TEST_PLUGIN_DIRECTORY": str(BRIDGE_DIRECTORY),
            "BRIDGE_TEST_ENDPOINT": endpoint,
            "BRIDGE_TEST_TOKEN": SYNTHETIC_TOKEN,
        },
        capture_output=True, text=True, timeout=30, check=False,
    )


async def check_direct_count(endpoint: str, expected: int) -> None:
    errors = io.StringIO()
    with redirect_stderr(errors):
        result = await bridge.check(endpoint, SYNTHETIC_TOKEN)
    assert result == 0, errors.getvalue()
    assert errors.getvalue() == f"{bridge.BRIDGE_NAME}: check passed, {expected} tools discovered.\n"


async def check_paged_forwarding(endpoint: str, received_cursors: list[str | None], error_log) -> None:
    async with bridged(endpoint, SYNTHETIC_TOKEN, error_log) as session:
        first = await session.list_tools()
        assert len(first.tools) == 2 and first.next_cursor == FIRST_CURSOR
        second = await session.list_tools(params=types.PaginatedRequestParams(cursor=FIRST_CURSOR))
        assert len(second.tools) == 1 and second.next_cursor is None
    assert received_cursors == [None, FIRST_CURSOR], received_cursors


def check_paginated_service(error_log) -> None:
    two_pages = {None: (2, FIRST_CURSOR), FIRST_CURSOR: (1, None)}
    repeating = {None: (1, FIRST_CURSOR), FIRST_CURSOR: (1, FIRST_CURSOR)}
    two_page_cursors: list[str | None] = []
    repeating_cursors: list[str | None] = []
    with running(paginated_application(two_pages, two_page_cursors)) as port, running(paginated_application(repeating, repeating_cursors)) as repeating_port:
        endpoint = f"http://127.0.0.1:{port}/mcp"
        repeating_endpoint = f"http://127.0.0.1:{repeating_port}/mcp"
        anyio.run(check_direct_count, endpoint, 3)
        assert two_page_cursors == [None, FIRST_CURSOR], two_page_cursors
        two_page_cursors.clear()
        passed = run_harness_check(endpoint)
        assert passed.returncode == 0, passed.stderr
        assert passed.stdout == ""
        assert passed.stderr == f"{bridge.BRIDGE_NAME}: check passed, 3 tools discovered.\n", passed.stderr
        assert two_page_cursors == [None, FIRST_CURSOR], two_page_cursors
        two_page_cursors.clear()
        anyio.run(check_paged_forwarding, endpoint, two_page_cursors, error_log)
        failed = run_harness_check(repeating_endpoint)
        assert_pagination_failure(failed.returncode, failed.stdout, failed.stderr, bridge.CHECK_REPEATED_CURSOR_MESSAGE)
        assert repeating_endpoint not in failed.stderr and SYNTHETIC_TOKEN not in failed.stderr
        assert repeating_cursors == [None, FIRST_CURSOR], repeating_cursors


def main() -> None:
    check_configuration()
    check_pagination_bounds()
    seen_authorization: list[str] = []
    foreign_authorization: list[str] = []
    with tempfile.TemporaryFile(mode="w+") as error_log:
        with running(synthetic_application(seen_authorization)) as port, running(synthetic_application(foreign_authorization)) as foreign_port:
            endpoint = f"http://127.0.0.1:{port}/mcp"
            with running(redirecting_application(f"http://127.0.0.1:{foreign_port}/mcp")) as redirect_port:
                anyio.run(check_forwarding, endpoint, error_log)
                anyio.run(check_direct_count, endpoint, 3)
                anyio.run(check_failures, endpoint, f"http://127.0.0.1:{free_port()}/mcp", f"http://127.0.0.1:{redirect_port}/mcp", error_log)
        check_paginated_service(error_log)
        error_log.seek(0)
        diagnostics = error_log.read()
    assert f"Bearer {SYNTHETIC_TOKEN}" in seen_authorization
    assert foreign_authorization == [], "credentials followed a redirect to another origin"
    assert SYNTHETIC_TOKEN not in diagnostics and WRONG_TOKEN not in diagnostics and "Bearer" not in diagnostics
    assert "request failed" in diagnostics
    print("Bridge checks passed: argument validation, endpoint validation, discovery, check pagination, forwarding, tool errors, authentication, transport, redirects and diagnostics.")


if __name__ == "__main__":
    main()
