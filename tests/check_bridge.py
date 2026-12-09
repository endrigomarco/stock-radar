import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from contextlib import asynccontextmanager, contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from urllib.parse import urlsplit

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
USER_SENTINEL = "synthetic-user-sentinel"
PASSWORD_SENTINEL = "synthetic-password-sentinel"
QUERY_SENTINEL = "synthetic-query-sentinel"
FRAGMENT_SENTINEL = "synthetic-fragment-sentinel"
SECRET_SENTINELS = (USER_SENTINEL, PASSWORD_SENTINEL, QUERY_SENTINEL, FRAGMENT_SENTINEL)
CURSOR_SENTINEL = "synthetic-cursor-sentinel"
PAGED_TOOL_PREFIX = "synthetic_paged_tool"
CHECK_TIMEOUT_SECONDS = 60
LONGEST_HOST = ".".join(("a" * 63, "b" * 63, "c" * 63, "d" * 61))
OVERSIZED_PORT_DIGITS = 5000
ACCEPTED_ENDPOINTS = (
    "https://synthetic.example/mcp",
    "HTTPS://Synthetic.Example/mcp",
    "https://synthetic.example",
    "https://synthetic.example:1/mcp",
    "https://synthetic.example:65535/mcp",
    "https://synthetic.example:000443/mcp",
    f"https://synthetic.example:{'0' * OVERSIZED_PORT_DIGITS}443/mcp",
    "https://synthetic-host.example/mcp/a%2Fb%3Fc%23d%40e",
    "https://synthetic.example/caf\u00e9",
    "https://xn--bcher-kva.example/mcp",
    f"https://{'a' * 63}.example/mcp",
    f"https://{LONGEST_HOST}/mcp",
    "https://localhost:8444/mcp",
    "https://192.0.2.10:8444/mcp",
    "https://[2001:db8::1]/mcp",
    "https://[2001:db8::1]:8444/mcp",
)
PARSER_FAILURE_ENDPOINTS = (
    f"https://[2001:db8::1/mcp/{PASSWORD_SENTINEL}",
    f"https://synthetic.example]/mcp/{PASSWORD_SENTINEL}",
)
REJECTED_ENDPOINTS = PARSER_FAILURE_ENDPOINTS + (
    "",
    "synthetic.example/mcp",
    "http://synthetic.example/mcp",
    "ftp://synthetic.example/mcp",
    "https:///mcp",
    "https:synthetic.example/mcp",
    f"https://synthetic.example/mcp?token={QUERY_SENTINEL}",
    f"https://synthetic.example?token={QUERY_SENTINEL}",
    "https://synthetic.example/mcp?",
    f"https://synthetic.example/mcp#{FRAGMENT_SENTINEL}",
    "https://synthetic.example/mcp#",
    " https://synthetic.example/mcp",
    "https://synthetic.example/mcp ",
    "\thttps://synthetic.example/mcp",
    "https://synthetic.example/mcp\n",
    "https://synthetic.exa\tmple/mcp",
    "https://synthetic.example/m\rcp",
    "https://synthetic.example/m\x00cp",
    "https://synthetic.example/m\x7fcp",
    "https://synthetic.example/m\u00a0cp",
    f"https://{USER_SENTINEL}:{PASSWORD_SENTINEL}@synthetic.example/mcp",
    f"https://{USER_SENTINEL}@synthetic.example/mcp",
    f"https://:{PASSWORD_SENTINEL}@synthetic.example/mcp",
    "https://@synthetic.example/mcp",
    "https://:@synthetic.example/mcp",
    "https://synthetic.example:0/mcp",
    "https://synthetic.example:000000/mcp",
    "https://synthetic.example:65536/mcp",
    "https://synthetic.example:0065536/mcp",
    f"https://synthetic.example:{'1' * OVERSIZED_PORT_DIGITS}/mcp",
    f"https://synthetic.example:{'0' * OVERSIZED_PORT_DIGITS}/mcp",
    "https://synthetic.example:99999/mcp",
    "https://synthetic.example:/mcp",
    "https://synthetic.example:abc/mcp",
    "https://synthetic.example:+443/mcp",
    "https://synthetic.example:-1/mcp",
    "https://synthetic.example:443x/mcp",
    "https://synthetic.example:443:443/mcp",
    "https://synthetic.example:4\u0664\u0663/mcp",
    "https://[2001:db8::1]:/mcp",
    "https://[2001:db8::1]:0/mcp",
    "https://[2001:db8::1]x/mcp",
    "https://-synthetic.example/mcp",
    "https://synthetic-.example/mcp",
    "https://synthetic_host.example/mcp",
    "https://synthetic..example/mcp",
    "https://.synthetic.example/mcp",
    "https://synthetic.example./mcp",
    f"https://{'a' * 64}.example/mcp",
    f"https://{LONGEST_HOST}e/mcp",
    "https://synthetic%2Eexample/mcp",
    "https://b\u00fccher.example/mcp",
    "https://*.example/mcp",
    "https://synthetic\\example/mcp",
    "https://999.0.0.1/mcp",
    "https://192.0.2/mcp",
    "https://192.0.2.010/mcp",
    "https://::1/mcp",
    "https://[not-ipv6]/mcp",
    "https://[192.0.2.10]/mcp",
    "https://[fe80::1%25eth0]/mcp",
    "https://[]/mcp",
)

sys.path.insert(0, str(BRIDGE_DIRECTORY))

import bridge

SAFE_ENDPOINT_MESSAGES = frozenset(
    (bridge.ENDPOINT_FORMAT_MESSAGE, bridge.ENDPOINT_HOST_MESSAGE, bridge.ENDPOINT_PORT_MESSAGE)
)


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


def page_cursor(number: int) -> str:
    return f"{CURSOR_SENTINEL}-{number}"


def paginated_application(pages: dict[str | None, tuple[int, str | None]], requested: list[str | None]):
    async def list_tools(context, params: types.PaginatedRequestParams | None) -> types.ListToolsResult:
        cursor = None if params is None else params.cursor
        requested.append(cursor)
        if cursor not in pages:
            raise MCPError(types.INVALID_PARAMS, "synthetic unknown cursor")
        tool_count, next_cursor = pages[cursor]
        tools = [
            types.Tool(name=f"{PAGED_TOOL_PREFIX}_{len(requested)}_{index}", input_schema={"type": "object"})
            for index in range(tool_count)
        ]
        return types.ListToolsResult(tools=tools, next_cursor=next_cursor)

    server = Server("Synthetic paginated Stock Radar", version="9.9.9", on_list_tools=list_tools)
    return server.streamable_http_app(stateless_http=True, json_response=True)


def chained_pages(page_count: int, last_cursor: str | None) -> dict[str | None, tuple[int, str | None]]:
    cursors = [None] + [page_cursor(number) for number in range(1, page_count)]
    next_cursors = cursors[1:] + [last_cursor]
    return {cursor: (1, next_cursor) for cursor, next_cursor in zip(cursors, next_cursors)}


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


def run_check(endpoint: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-I", "-B", str(CHECKS_DIRECTORY / "bridge_harness.py"), "--check"],
        env={
            "BRIDGE_TEST_PLUGIN_DIRECTORY": str(BRIDGE_DIRECTORY),
            "BRIDGE_TEST_ENDPOINT": endpoint,
            "BRIDGE_TEST_TOKEN": SYNTHETIC_TOKEN,
        },
        capture_output=True, text=True, timeout=CHECK_TIMEOUT_SECONDS, check=False,
    )


def assert_check_outcome(completed: subprocess.CompletedProcess, expected_code: int, expected_message: str) -> None:
    assert completed.returncode == expected_code, (completed.returncode, completed.stderr)
    assert completed.stdout == ""
    assert completed.stderr.strip() == f"{bridge.BRIDGE_NAME}: {expected_message}", completed.stderr
    for rejected in (CURSOR_SENTINEL, SYNTHETIC_TOKEN, "Bearer", PAGED_TOOL_PREFIX):
        assert rejected not in completed.stderr, "check diagnostics exposed a cursor, credential or tool data"


def passed_message(tool_count: int) -> str:
    return f"check passed, {tool_count} tools discovered."


def failed_message(failure: str) -> str:
    return f"check failed ({failure})."


def check_paginated_case(
    pages: dict[str | None, tuple[int, str | None]],
    expected_requests: list[str | None],
    expected: tuple[int, str],
) -> None:
    requested: list[str | None] = []
    with running(paginated_application(pages, requested)) as port:
        completed = run_check(f"http://127.0.0.1:{port}/mcp")
    assert requested == expected_requests, f"unexpected tools/list requests: {len(requested)}"
    assert_check_outcome(completed, *expected)


def check_paginated_discovery(single_page_endpoint: str) -> None:
    assert_check_outcome(run_check(single_page_endpoint), 0, passed_message(3))
    first, second = page_cursor(1), page_cursor(2)
    check_paginated_case({None: (2, first), first: (3, None)}, [None, first], (0, passed_message(5)))
    check_paginated_case({None: (2, ""), "": (3, None)}, [None, ""], (0, passed_message(5)))
    check_paginated_case({None: (0, None)}, [None], (0, passed_message(0)))
    unavailable = bridge.EXIT_UNAVAILABLE
    repeated = failed_message(bridge.REPEATED_CURSOR_MESSAGE)
    exceeded = failed_message(bridge.PAGE_LIMIT_MESSAGE)
    check_paginated_case({None: (1, first), first: (1, first)}, [None, first], (unavailable, repeated))
    check_paginated_case(
        {None: (1, first), first: (1, second), second: (1, first)}, [None, first, second], (unavailable, repeated)
    )
    limit = bridge.MAX_CHECK_PAGES
    assert limit == 100
    limited_requests = [None] + [page_cursor(number) for number in range(1, limit)]
    check_paginated_case(chained_pages(limit, None), limited_requests, (0, passed_message(limit)))
    overflow = chained_pages(limit, page_cursor(limit))
    overflow[page_cursor(limit)] = (1, None)
    check_paginated_case(overflow, limited_requests, (unavailable, exceeded))


async def check_paginated_forwarding(error_log) -> None:
    first = page_cursor(1)
    requested: list[str | None] = []
    with running(paginated_application({None: (2, first), first: (3, None)}, requested)) as port:
        async with bridged(f"http://127.0.0.1:{port}/mcp", SYNTHETIC_TOKEN, error_log) as session:
            listed = await session.list_tools()
            assert len(listed.tools) == 2 and listed.next_cursor == first
            following = await session.list_tools(params=types.PaginatedRequestParams(cursor=first))
            assert len(following.tools) == 3 and following.next_cursor is None
    assert requested == [None, first], "forwarding changed the tools/list requests"


def check_configuration() -> None:
    assert bridge.validate_endpoint(bridge.ENDPOINT) == bridge.ENDPOINT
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
    mistyped = subprocess.run(
        [sys.executable, "-I", "-B", str(BRIDGE_DIRECTORY / "bridge.py"), "--chek", f"--token={SYNTHETIC_TOKEN}"],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert mistyped.returncode == bridge.EXIT_CONFIGURATION, mistyped
    assert mistyped.stdout == ""
    assert mistyped.stderr.strip() == f"{bridge.BRIDGE_NAME}: {bridge.USAGE_MESSAGE}", mistyped.stderr
    assert "Keychain" not in mistyped.stderr and SYNTHETIC_TOKEN not in mistyped.stderr


def assert_safe_text(text: str, rejected: str) -> None:
    assert not any(sentinel in text for sentinel in SECRET_SENTINELS), "rejected endpoint secret was echoed"
    if rejected:
        assert rejected not in text, "rejected endpoint was echoed"


def rejection_of(rejected: str) -> bridge.BridgeConfigurationError:
    try:
        bridge.validate_endpoint(rejected)
    except bridge.BridgeConfigurationError as error:
        return error
    raise AssertionError(f"accepted endpoint fixture {REJECTED_ENDPOINTS.index(rejected)}")


def check_endpoint_validation() -> None:
    for accepted in ACCEPTED_ENDPOINTS:
        assert bridge.validate_endpoint(accepted) == accepted, accepted
    for rejected in REJECTED_ENDPOINTS:
        error = rejection_of(rejected)
        assert str(error) in SAFE_ENDPOINT_MESSAGES
        assert error.__cause__ is None
        assert_safe_text(str(error), rejected)
    for rejected in PARSER_FAILURE_ENDPOINTS:
        try:
            urlsplit(rejected)
        except ValueError:
            pass
        else:
            raise AssertionError("parser failure fixture no longer fails in the parser")
        error = rejection_of(rejected)
        assert error.__suppress_context__
        formatted = "".join(traceback.format_exception(error))
        assert "ValueError" not in formatted and "During handling" not in formatted
        assert_safe_text(formatted, rejected)


@contextmanager
def recorded_main_dependencies(endpoint: str):
    calls: list[str] = []

    def record_token_read() -> str:
        calls.append("read_token")
        raise bridge.BridgeConfigurationError("Synthetic Keychain read intercepted.")

    def record_remote_session(*arguments, **keywords):
        calls.append("remote_session")
        raise AssertionError("remote session opened during endpoint checks")

    originals = (bridge.ENDPOINT, bridge.read_token, bridge.remote_session)
    bridge.ENDPOINT, bridge.read_token, bridge.remote_session = endpoint, record_token_read, record_remote_session
    try:
        yield calls
    finally:
        bridge.ENDPOINT, bridge.read_token, bridge.remote_session = originals


def run_main_with(endpoint: str) -> tuple[int, str, str, list[str]]:
    standard_output = io.StringIO()
    standard_error = io.StringIO()
    with recorded_main_dependencies(endpoint) as calls:
        with redirect_stdout(standard_output), redirect_stderr(standard_error):
            code = bridge.main(["--check"])
    return code, standard_output.getvalue(), standard_error.getvalue(), calls


def check_endpoint_rejection_in_main() -> None:
    originals = (bridge.ENDPOINT, bridge.read_token, bridge.remote_session)
    for rejected in REJECTED_ENDPOINTS:
        code, standard_output, standard_error, calls = run_main_with(rejected)
        assert code == bridge.EXIT_CONFIGURATION
        assert standard_output == ""
        assert calls == [], "Keychain or network reached before endpoint rejection"
        assert standard_error.strip() in {f"{bridge.BRIDGE_NAME}: {message}" for message in SAFE_ENDPOINT_MESSAGES}
        assert_safe_text(standard_error, rejected)
    code, standard_output, standard_error, calls = run_main_with(bridge.ENDPOINT)
    assert code == bridge.EXIT_CONFIGURATION and standard_output == ""
    assert calls == ["read_token"], "valid endpoint did not reach the Keychain read"
    assert "Synthetic Keychain read intercepted." in standard_error
    assert (bridge.ENDPOINT, bridge.read_token, bridge.remote_session) == originals


UNSUPPORTED_ARGUMENTS = (
    ["--chek"],
    ["check"],
    ["--CHECK"],
    ["--check="],
    [""],
    ["--check", "--check"],
    ["--check", "--verbose"],
    ["--verbose", "--check"],
    [f"--token={SYNTHETIC_TOKEN}"],
    ["--check", f"--password={PASSWORD_SENTINEL}"],
    [f"https://{USER_SENTINEL}:{PASSWORD_SENTINEL}@synthetic.example/mcp"],
)
SUPPORTED_MODES = (([], "serve"), (["--check"], "check"))
RECORDED_MAIN_NAMES = ("ENDPOINT", "validate_endpoint", "read_token", "remote_session", "check", "serve")


@contextmanager
def recorded_argument_dependencies(endpoint: str):
    calls: list[str] = []
    validate = bridge.validate_endpoint

    def record_validation(candidate: str) -> str:
        calls.append("validate_endpoint")
        return validate(candidate)

    def record_token_read() -> str:
        calls.append("read_token")
        return SYNTHETIC_TOKEN

    def record_remote_session(*arguments, **keywords):
        calls.append("remote_session")
        raise AssertionError("remote session opened during argument checks")

    async def record_check(*arguments) -> int:
        calls.append("check")
        return 0

    async def record_serve(*arguments) -> None:
        calls.append("serve")

    originals = tuple(getattr(bridge, name) for name in RECORDED_MAIN_NAMES)
    replacements = (endpoint, record_validation, record_token_read, record_remote_session, record_check, record_serve)
    for name, replacement in zip(RECORDED_MAIN_NAMES, replacements):
        setattr(bridge, name, replacement)
    try:
        yield calls
    finally:
        for name, original in zip(RECORDED_MAIN_NAMES, originals):
            setattr(bridge, name, original)


def run_main_with_arguments(arguments: list[str], endpoint: str) -> tuple[int, str, str, list[str]]:
    standard_output = io.StringIO()
    standard_error = io.StringIO()
    with recorded_argument_dependencies(endpoint) as calls:
        with redirect_stdout(standard_output), redirect_stderr(standard_error):
            code = bridge.main(list(arguments))
    return code, standard_output.getvalue(), standard_error.getvalue(), calls


def assert_usage_rejection(arguments: list[str], endpoint: str) -> None:
    code, standard_output, standard_error, calls = run_main_with_arguments(arguments, endpoint)
    case = UNSUPPORTED_ARGUMENTS.index(arguments)
    assert code == bridge.EXIT_CONFIGURATION, f"argument case {case} returned {code}"
    assert standard_output == "", f"argument case {case} wrote to standard output"
    assert calls == [], f"argument case {case} reached configuration, Keychain or network: {calls}"
    assert standard_error.strip() == f"{bridge.BRIDGE_NAME}: {bridge.USAGE_MESSAGE}", f"argument case {case}"
    assert_safe_text(standard_error, "")
    assert SYNTHETIC_TOKEN not in standard_error and "Bearer" not in standard_error, f"argument case {case}"
    for argument in arguments:
        if argument and argument not in bridge.USAGE_MESSAGE:
            assert argument not in standard_error, f"argument case {case} echoed an argument"


def check_argument_validation_in_main() -> None:
    originals = tuple(getattr(bridge, name) for name in RECORDED_MAIN_NAMES)
    invalid_endpoint = f"https://{USER_SENTINEL}:{PASSWORD_SENTINEL}@synthetic.example/mcp"
    for arguments in UNSUPPORTED_ARGUMENTS:
        assert_usage_rejection(arguments, bridge.ENDPOINT)
        assert_usage_rejection(arguments, invalid_endpoint)
    for arguments, mode in SUPPORTED_MODES:
        code, standard_output, standard_error, calls = run_main_with_arguments(arguments, bridge.ENDPOINT)
        assert code == 0 and standard_output == "" and standard_error == "", (mode, code, standard_error)
        assert calls == ["validate_endpoint", "read_token", mode], (mode, calls)
    assert tuple(getattr(bridge, name) for name in RECORDED_MAIN_NAMES) == originals


def main() -> None:
    check_configuration()
    check_endpoint_validation()
    check_endpoint_rejection_in_main()
    check_argument_validation_in_main()
    seen_authorization: list[str] = []
    foreign_authorization: list[str] = []
    with tempfile.TemporaryFile(mode="w+") as error_log:
        with running(synthetic_application(seen_authorization)) as port, running(synthetic_application(foreign_authorization)) as foreign_port:
            endpoint = f"http://127.0.0.1:{port}/mcp"
            with running(redirecting_application(f"http://127.0.0.1:{foreign_port}/mcp")) as redirect_port:
                anyio.run(check_forwarding, endpoint, error_log)
                anyio.run(check_failures, endpoint, f"http://127.0.0.1:{free_port()}/mcp", f"http://127.0.0.1:{redirect_port}/mcp", error_log)
                check_paginated_discovery(endpoint)
        anyio.run(check_paginated_forwarding, error_log)
        error_log.seek(0)
        diagnostics = error_log.read()
    assert f"Bearer {SYNTHETIC_TOKEN}" in seen_authorization
    assert foreign_authorization == [], "credentials followed a redirect to another origin"
    assert SYNTHETIC_TOKEN not in diagnostics and WRONG_TOKEN not in diagnostics and "Bearer" not in diagnostics
    assert "request failed" in diagnostics
    print(
        "Bridge checks passed: argument validation, discovery, paginated check counting, forwarding, tool errors, "
        "authentication, transport, redirects and diagnostics."
    )


if __name__ == "__main__":
    main()
