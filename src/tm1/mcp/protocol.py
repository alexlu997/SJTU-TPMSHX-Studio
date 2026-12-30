"""Implement the bounded JSON-RPC subset for a single MCP connection."""

import asyncio
import json
import math
from time import monotonic
from uuid import uuid4

from tm1._version import __version__

VERSIONS = ("2025-11-25", "2025-06-18")
REQUEST = 1 << 20
RESPONSE = 512 << 10
PROJECTION = 128 << 10
MESSAGES = {
    -32700: "Parse error",
    -32600: "Invalid request",
    -32601: "Method not found",
    -32602: "Invalid params",
    -32603: "Internal error",
}


class Rejected(Exception):
    """Report only public codes and identifiers."""

    def __init__(self, code, **details):
        super().__init__(code)
        self.code = code
        self.details = details


class InvalidParams(ValueError):
    pass


def require(condition):
    if not condition:
        raise InvalidParams


def encode(value):
    return json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), allow_nan=False, sort_keys=True
    ).encode("utf-8")


def frames(reader):
    """Drain an invalid frame through its LF. Keep at most one frame in memory."""
    pending = bytearray()
    overflow = False
    while chunk := reader.read(65536):
        for line in chunk.splitlines(keepends=True):
            if len(pending) + len(line) > REQUEST:
                overflow = True
            if not overflow:
                pending.extend(line)
            if line.endswith(b"\n"):
                yield b"" if overflow else bytes(pending)
                pending.clear()
                overflow = False
    if pending or overflow:
        yield b""


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def parse(line):
    if len(line) > REQUEST or not line.endswith(b"\n") or b"\r" in line[:-2]:
        raise ValueError
    root = json.loads(line.decode("utf-8"), object_pairs_hook=_unique)
    stack = [(root, 1)]
    count = 0
    while stack:
        value, depth = stack.pop()
        count += 1
        if count > 65536 or depth > 32:
            raise ValueError
        if isinstance(value, dict):
            stack.extend((v, depth + 1) for v in value.values())
            stack.extend((k, depth + 1) for k in value)
        elif isinstance(value, list):
            if len(value) > 8192:
                raise ValueError
            stack.extend((v, depth + 1) for v in value)
        elif isinstance(value, str):
            if len(value.encode()) > 65536:
                raise ValueError
        elif type(value) in (float, int) and not math.isfinite(value):
            raise ValueError
    return root


def identifier(value):
    return (type(value) is int and abs(value) < 2**53) or (
        isinstance(value, str) and len(value.encode()) <= 128
    )


def error(key, code):
    body = dict(code=code, message=MESSAGES[code])
    if code == -32603:
        body["data"] = dict(diagnostic_id=uuid4().hex)
    return dict(jsonrpc="2.0", id=key, error=body)


def content(data=None, failure=None):
    value = {"schema": "tm1.mcp/1", "ok": failure is None}
    if failure is not None:
        value["error"] = dict(
            code=failure.code,
            diagnostic_id=uuid4().hex,
            retryable=failure.code in ("busy", "capacity", "not_ready", "approval_required", "disk_full"),
            **failure.details,
        )
    else:
        value.update(data=data, warnings=[])
    payload = encode(value)
    if len(payload) > PROJECTION:
        return content(failure=Rejected("payload_limit"))
    return dict(
        isError=failure is not None,
        structuredContent=value,
        content=[dict(type="text", text=payload.decode())],
    )


class Session:
    def __init__(self, tools, send):
        self.state = "new"
        self.tools = tools
        self.send = send
        self.seen = set()
        self.pending = {}
        self.version = VERSIONS[0]

    def respond(self, key, value):
        message = dict(jsonrpc="2.0", id=key, result=value)
        if len(encode(message)) + 1 > RESPONSE:
            self.send(error(key, -32603))
        else:
            self.send(message)

    def receive(self, line):
        try:
            request = parse(line)
        except (ValueError, RecursionError, OverflowError):
            return self.send(error(None, -32700))
        if (
            not isinstance(request, dict)
            or request.get("jsonrpc") != "2.0"
            or not isinstance(request.get("method"), str)
            or request.keys() - {"jsonrpc", "method", "params", "id"}
        ):
            return self.send(error(None, -32600))
        method = request["method"]
        params = request.get("params", {})
        if "id" not in request:
            if not isinstance(params, dict):
                return
            if method == "notifications/initialized" and self.state == "awaiting":
                self.state = "ready"
            elif method == "notifications/cancelled" and self.state == "ready":
                target = params.get("requestId")
                if identifier(target) and target in self.pending:
                    self.pending[target].cancel()
            return
        key = request["id"]
        if not identifier(key) or key in self.seen:
            return self.send(error(None, -32600))
        if len(self.seen) >= 65536:
            self.state = "draining"
            return self.send(error(key, -32600))
        self.seen.add(key)
        try:
            require(isinstance(params, dict))
            params = params.copy()
            meta = params.pop("_meta", {})
            require(isinstance(meta, dict))
            if "progressToken" in meta:
                require(identifier(meta["progressToken"]))
            if method == "ping":
                require(not params)
                return self.respond(key, {})
            if method == "initialize" and self.state == "new":
                client = params.get("clientInfo")
                version = params.get("protocolVersion")
                require(
                    isinstance(client, dict)
                    and isinstance(version, str)
                    and all(isinstance(client.get(k), str) for k in ("version", "name"))
                    and isinstance(params.get("capabilities"), dict)
                )
                if version in VERSIONS:
                    self.version = version
                self.state = "awaiting"
                return self.respond(
                    key,
                    dict(
                        protocolVersion=self.version,
                        serverInfo=dict(name="tm1", version=__version__),
                        capabilities=dict(
                            tools=dict(listChanged=False), resources=dict(listChanged=False, subscribe=False)
                        ),
                    ),
                )
            if self.state != "ready" or method == "initialize":
                return self.send(error(key, -32600))
            if method in ("tools/list", "resources/list", "resources/templates/list"):
                require(not params)
                if method == "tools/list":
                    return self.respond(key, dict(tools=list(self.tools.catalog.values())))
                if method == "resources/list":
                    return self.respond(key, dict(resources=self.tools.resources()))
                return self.respond(key, dict(resourceTemplates=[]))
            if method == "resources/read":
                uri = params.get("uri")
                require(set(params) == {"uri"} and isinstance(uri, str))
                value = encode(self.tools.read(uri))
                require(len(value) <= PROJECTION)
                return self.respond(
                    key, dict(contents=[dict(uri=uri, mimeType="application/json", text=value.decode())])
                )
            if method != "tools/call":
                return self.send(error(key, -32601))
            name = params.get("name")
            args = params.get("arguments", {})
            require(
                isinstance(name, str)
                and name in self.tools.catalog
                and not params.keys() - {"name", "arguments"}
            )
            from .schemas import validate

            validate(args, self.tools.catalog[name]["inputSchema"])
            if len(self.pending) >= 28 and name not in ("tm1_job_status", "tm1_job_control"):
                return self.respond(key, content(failure=Rejected("busy")))
            if len(self.pending) >= 32:
                return self.respond(key, content(failure=Rejected("busy")))
            task = asyncio.create_task(self.invoke(key, name, args, meta.get("progressToken")))
            self.pending[key] = task
            task.add_done_callback(lambda _: self.pending.pop(key, None))
        except InvalidParams:
            self.send(error(key, -32602))
        except Exception:
            self.send(error(key, -32603))

    async def invoke(self, key, name, args, token):
        from .schemas import validate

        last = -math.inf

        def progress(n):
            nonlocal last
            now = monotonic()
            if token is not None and now - last >= 0.25 and key in self.pending:
                last = now
                self.send(
                    dict(
                        jsonrpc="2.0",
                        method="notifications/progress",
                        params=dict(progressToken=token, progress=n),
                    )
                )

        try:
            result = await self.tools.call(name, args, progress, self.version)
            response = content(result)
            try:
                validate(response["structuredContent"], self.tools.catalog[name]["outputSchema"])
            except InvalidParams:
                return self.send(error(key, -32603))
            self.respond(key, response)
        except Rejected as failure:
            self.respond(key, content(failure=failure))
        except InvalidParams:
            self.send(error(key, -32602))
        except Exception:
            self.send(error(key, -32603))

    async def close(self):
        self.state = "draining"
        tasks = list(self.pending.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.tools.close()
