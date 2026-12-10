import ipaddress
import logging
import re
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from urllib.parse import SplitResult, urlsplit

import anyio
import httpx2
from mcp import ClientSession, types
from mcp.client.streamable_http import streamable_http_client
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.shared.exceptions import MCPError

BRIDGE_NAME = "stock-radar-bridge"
BRIDGE_VERSION = "0.10.0"
ENDPOINT = "https://private-server.tail72966f.ts.net:8444/mcp"
KEYCHAIN_SERVICE = "stock-radar-mcp"
KEYCHAIN_ACCOUNT = "reader"
SECURITY_COMMAND = "/usr/bin/security"
KEYCHAIN_TIMEOUT_SECONDS = 10
CONNECT_TIMEOUT_SECONDS = 10.0
READ_TIMEOUT_SECONDS = 60.0
MAX_TOKEN_LENGTH = 512
UNAVAILABLE_CODE = -32001
EXIT_CONFIGURATION = 1
EXIT_UNAVAILABLE = 2
MIN_PORT = 1
MAX_PORT = 65535
MAX_PORT_DIGITS = 5
MAX_HOSTNAME_LENGTH = 253
HOST_LABEL_PATTERN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
PORT_PATTERN = re.compile(r"[0-9]+")
ENDPOINT_SCHEME_MESSAGE = "The Stock Radar endpoint must be an https URL without credentials."
ENDPOINT_CHARACTERS_MESSAGE = "The Stock Radar endpoint contains characters that are not allowed."
ENDPOINT_COMPONENTS_MESSAGE = "The Stock Radar endpoint must not include a query or fragment."
ENDPOINT_PARSE_MESSAGE = "The Stock Radar endpoint could not be parsed."
ENDPOINT_HOST_MESSAGE = "The Stock Radar endpoint host is not valid."
ENDPOINT_PORT_MESSAGE = "The Stock Radar endpoint port is not valid."
MAX_CHECK_PAGES = 100
CHECK_REPEATED_CURSOR_MESSAGE = "the tool catalog repeated a page cursor"
CHECK_PAGE_LIMIT_MESSAGE = f"the tool catalog continued beyond {MAX_CHECK_PAGES} pages"

logger = logging.getLogger(BRIDGE_NAME)


class BridgeConfigurationError(Exception):
    pass


class CatalogPaginationError(Exception):
    pass


def validate_endpoint_characters(endpoint: str) -> None:
    if not endpoint or not endpoint.isascii() or not endpoint.isprintable() or any(c.isspace() for c in endpoint):
        raise BridgeConfigurationError(ENDPOINT_CHARACTERS_MESSAGE)
    if "?" in endpoint or "#" in endpoint:
        raise BridgeConfigurationError(ENDPOINT_COMPONENTS_MESSAGE)


def parse_endpoint(endpoint: str) -> SplitResult:
    try:
        return urlsplit(endpoint)
    except ValueError:
        raise BridgeConfigurationError(ENDPOINT_PARSE_MESSAGE) from None


def validate_ipv6_host(host: str) -> None:
    if "%" in host:
        raise BridgeConfigurationError(ENDPOINT_HOST_MESSAGE)
    try:
        ipaddress.IPv6Address(host)
    except ValueError:
        raise BridgeConfigurationError(ENDPOINT_HOST_MESSAGE) from None


def validate_hostname(host: str) -> None:
    labels = host.split(".")
    if len(host) > MAX_HOSTNAME_LENGTH or not all(HOST_LABEL_PATTERN.fullmatch(label) for label in labels):
        raise BridgeConfigurationError(ENDPOINT_HOST_MESSAGE)
    if not labels[-1].isdigit():
        return
    try:
        ipaddress.IPv4Address(host)
    except ValueError:
        raise BridgeConfigurationError(ENDPOINT_HOST_MESSAGE) from None


def validate_port(port: str) -> None:
    significant = port.lstrip("0")
    if not PORT_PATTERN.fullmatch(port) or len(significant) > MAX_PORT_DIGITS:
        raise BridgeConfigurationError(ENDPOINT_PORT_MESSAGE)
    if not MIN_PORT <= int(significant or "0") <= MAX_PORT:
        raise BridgeConfigurationError(ENDPOINT_PORT_MESSAGE)


def split_bracketed_authority(netloc: str) -> str:
    host, closing, remainder = netloc[1:].partition("]")
    if not closing or (remainder and not remainder.startswith(":")):
        raise BridgeConfigurationError(ENDPOINT_HOST_MESSAGE)
    validate_ipv6_host(host)
    return remainder


def split_plain_authority(netloc: str) -> str:
    host, separator, port = netloc.partition(":")
    validate_hostname(host)
    return separator + port


def validate_authority(netloc: str) -> None:
    if "@" in netloc:
        raise BridgeConfigurationError(ENDPOINT_SCHEME_MESSAGE)
    if netloc.startswith("["):
        remainder = split_bracketed_authority(netloc)
    else:
        remainder = split_plain_authority(netloc)
    if remainder:
        validate_port(remainder[1:])


def validate_endpoint(endpoint: str) -> str:
    validate_endpoint_characters(endpoint)
    parts = parse_endpoint(endpoint)
    if parts.scheme != "https":
        raise BridgeConfigurationError(ENDPOINT_SCHEME_MESSAGE)
    validate_authority(parts.netloc)
    return endpoint


def read_token() -> str:
    try:
        completed = subprocess.run(
            [SECURITY_COMMAND, "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", KEYCHAIN_ACCOUNT, "-w"],
            capture_output=True,
            text=True,
            timeout=KEYCHAIN_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise BridgeConfigurationError(f"The macOS Keychain could not be read ({type(error).__name__}).") from None
    token = completed.stdout.strip()
    if completed.returncode != 0 or not token:
        raise BridgeConfigurationError(
            f"Keychain item '{KEYCHAIN_SERVICE}' with account '{KEYCHAIN_ACCOUNT}' was not found or is empty."
        )
    if len(token) > MAX_TOKEN_LENGTH or not token.isascii() or not token.isprintable() or " " in token:
        raise BridgeConfigurationError(f"Keychain item '{KEYCHAIN_SERVICE}' does not hold a usable token.")
    return token


def describe_failure(error: BaseException) -> str:
    leaves: list[BaseException] = []
    pending = [error]
    while pending:
        current = pending.pop()
        nested = getattr(current, "exceptions", None)
        if nested:
            pending.extend(nested)
            continue
        leaves.append(current)
    names = sorted({type(leaf).__name__ for leaf in leaves})
    statuses = sorted({str(leaf.response.status_code) for leaf in leaves if isinstance(leaf, httpx2.HTTPStatusError)})
    detail = ", ".join(names)
    if statuses:
        detail = f"{detail}; HTTP {', '.join(statuses)}"
    return detail


def unavailable(error: BaseException) -> MCPError:
    detail = describe_failure(error)
    logger.warning("Stock Radar service request failed: %s", detail)
    return MCPError(UNAVAILABLE_CODE, f"Stock Radar service is unavailable through the bridge ({detail}).")


@asynccontextmanager
async def remote_session(endpoint: str, token: str) -> AsyncIterator[ClientSession]:
    timeout = httpx2.Timeout(CONNECT_TIMEOUT_SECONDS, read=READ_TIMEOUT_SECONDS)
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=timeout, verify=True) as http_client:
        async with streamable_http_client(endpoint, http_client=http_client, terminate_on_close=False) as streams:
            async with ClientSession(
                streams[0],
                streams[1],
                read_timeout_seconds=READ_TIMEOUT_SECONDS,
                client_info=types.Implementation(name=BRIDGE_NAME, version=BRIDGE_VERSION),
            ) as session:
                await session.initialize()
                yield session


def create_bridge(endpoint: str, token: str) -> Server:
    async def list_tools(context, params: types.PaginatedRequestParams | None) -> types.ListToolsResult:
        try:
            async with remote_session(endpoint, token) as session:
                return await session.list_tools(params=params)
        except MCPError:
            raise
        except Exception as error:
            raise unavailable(error) from None

    async def call_tool(context, params: types.CallToolRequestParams) -> types.CallToolResult:
        try:
            async with remote_session(endpoint, token) as session:
                result = await session.call_tool(params.name, params.arguments)
        except MCPError:
            raise
        except Exception as error:
            raise unavailable(error) from None
        if not isinstance(result, types.CallToolResult):
            raise MCPError(types.INTERNAL_ERROR, "The Stock Radar service returned an unsupported tool result.")
        return result

    return Server(BRIDGE_NAME, version=BRIDGE_VERSION, on_list_tools=list_tools, on_call_tool=call_tool)


async def serve(endpoint: str, token: str) -> None:
    bridge = create_bridge(endpoint, token)
    async with stdio_server() as (read_stream, write_stream):
        await bridge.run(read_stream, write_stream, bridge.create_initialization_options())


async def count_catalog_tools(session: ClientSession) -> int:
    total = 0
    cursor: str | None = None
    seen_cursors: set[str] = set()
    for _ in range(MAX_CHECK_PAGES):
        params = None if cursor is None else types.PaginatedRequestParams(cursor=cursor)
        listed = await session.list_tools(params=params)
        total += len(listed.tools)
        cursor = listed.next_cursor
        if cursor is None:
            return total
        if cursor in seen_cursors:
            raise CatalogPaginationError(CHECK_REPEATED_CURSOR_MESSAGE)
        seen_cursors.add(cursor)
    raise CatalogPaginationError(CHECK_PAGE_LIMIT_MESSAGE)


async def check(endpoint: str, token: str) -> int:
    total = 0
    pagination_failure: CatalogPaginationError | None = None
    try:
        async with remote_session(endpoint, token) as session:
            try:
                total = await count_catalog_tools(session)
            except CatalogPaginationError as error:
                pagination_failure = error
    except Exception as error:
        print(f"{BRIDGE_NAME}: check failed ({describe_failure(error)}).", file=sys.stderr)
        return EXIT_UNAVAILABLE
    if pagination_failure is not None:
        print(f"{BRIDGE_NAME}: check failed ({pagination_failure}).", file=sys.stderr)
        return EXIT_UNAVAILABLE
    print(f"{BRIDGE_NAME}: check passed, {total} tools discovered.", file=sys.stderr)
    return 0


def main(arguments: list[str]) -> int:
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING, format="%(name)s: %(message)s")
    if arguments not in ([], ["--check"]):
        print(f"{BRIDGE_NAME}: unknown arguments. Use no argument or --check.", file=sys.stderr)
        return EXIT_CONFIGURATION
    try:
        endpoint = validate_endpoint(ENDPOINT)
        token = read_token()
    except BridgeConfigurationError as error:
        print(f"{BRIDGE_NAME}: {error}", file=sys.stderr)
        return EXIT_CONFIGURATION
    if arguments == ["--check"]:
        return anyio.run(check, endpoint, token)
    anyio.run(serve, endpoint, token)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
