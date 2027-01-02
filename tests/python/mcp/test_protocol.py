"""Check strict NDJSON, session semantics, OS handles and in-flight cancellation."""

import asyncio
import io
import json
import os
import subprocess
import sys

import pytest

from tm1.mcp.protocol import PROJECTION, REQUEST, RESPONSE, Session, VERSIONS, content, encode, frames, parse
from tm1.mcp.schemas import catalog
from .client import Client, uid


@pytest.mark.parametrize("version", [*VERSIONS, "2025-03-26"])
def test_handshake_versions_and_resources(tmp_path, version):
    c = Client(tmp_path / "session")
    try:
        assert c.request("ping") == {}
        c.request("tools/list", error=-32600)
        init = c.request(
            "initialize",
            dict(protocolVersion=version, clientInfo=dict(name="client", version="1"), capabilities={}),
        )
        assert init["protocolVersion"] == (version if version in VERSIONS else VERSIONS[0])
        assert set(init["capabilities"]) == {"tools", "resources"}
        assert c.request("ping") == {}
        c.request("resources/list", error=-32600)
        c.notify("notifications/initialized")
        c.request("bad", error=-32601)
        c.request("initialize", error=-32600)
        listing = c.request("tools/list")["tools"]
        assert len(listing) == 15 and not any(t["name"].startswith("tm1_ntop_") for t in listing)
        assert "tm1_export_paraview" in {t["name"] for t in listing}
        status = next(t for t in listing if t["name"] == "tm1_job_status")
        usage = status["inputSchema"]["properties"]["after_seq"]["description"]
        assert "events" in usage and "cursor" in usage
        assert c.call("capabilities")["protocol"] == init["protocolVersion"]
        assert c.request("resources/templates/list") == dict(resourceTemplates=[])
        resources = c.request("resources/list")["resources"]
        assert {r["uri"] for r in resources} == {
            "tm1://schema/compute/v1",
            "tm1://schema/study/v1",
            "tm1://schema/tools/v1",
            "tm1://limits/v1",
        }
        for r in resources:
            row = c.request("resources/read", dict(uri=r["uri"]))["contents"][0]
            assert json.loads(row["text"])
        for uri in ("file:///secret", "tm1://result/unavailable", "tm1://jobs"):
            c.request("resources/read", dict(uri=uri), error=-32602)
        for name, args in (
            ("unknown", {}),
            ("tm1_ntop_check", {}),
            ("tm1_capabilities", {"extra": 1}),
            ("tm1_job_status", dict(job_id=uid(), limit=True)),
            ("tm1_job_status", dict(job_id=uid(), after_seq=True)),
            ("tm1_job_status", dict(job_id=uid(), after_seq=0, cursor="cursor")),
            ("tm1_validate_config", dict(profile="legacy", config=dict(solver=dict(Nx=True)))),
            ("tm1_simulate", dict(config={}, profile="legacy", request_id=uid(), output_dir="E:/")),
            ("tm1_simulate", dict(config={}, profile="legacy", request_id=uid(), wait_s=6)),
        ):
            c.request("tools/call", dict(name=name, arguments=args), error=-32602)
    finally:
        c.close()


def test_recover_from_invalid_frames(tmp_path):
    with Client(tmp_path / "root") as c:
        for line in (
            b"{}",
            b"[]",
            b'{"jsonrpc":"2.0","method":"ping","id":true}',
            b'{"jsonrpc":"2.0","method":"ping","id":1}',
        ):
            c.send(line + b"\n")
            assert c.read()["error"]["code"] == -32600
        for line in (
            b'{"key":1,"key":2}',
            b"\xef\xbb\xbf{}",
            b"\xff",
            b'{"n":NaN}',
            b'{"n":1e1000}',
            b'{"n":Infinity}',
            b" " * REQUEST,
        ):
            c.send(line + b"\n")
            assert c.read()["error"]["code"] == -32700
        assert c.request("ping") == {}


@pytest.mark.parametrize(
    "raw",
    [
        b'"' + b"x" * 65537 + b'"\n',
        b"[" * 33 + b"]" * 33 + b"\n",
        b"[0" + b",0" * 8192 + b"]\n",
        encode([[1] * 8192 for _ in range(8)]) + b"\n",
        b'"\\ud800"\n',
        b"{}\r \n",
        b"{}",
    ],
    ids=["string", "depth", "array", "nodes", "surrogate", "cr", "lf"],
)
def test_parse_limits(raw):
    with pytest.raises(ValueError):
        parse(raw)


def test_delimiters_and_bounded_drain():
    assert list(frames(io.BytesIO(b"x" * REQUEST + b"\n{}\r\n{}\n"))) == [b"", b"{}\r\n", b"{}\n"]
    assert parse(b'{"x":1}\r\n') == {"x": 1}


def test_oversize_projections_do_not_truncate():
    reply = content(dict(field="x" * PROJECTION))
    assert reply["isError"] and reply["structuredContent"]["error"]["code"] == "payload_limit"
    messages = []
    Session(None, messages.append).respond(2, {"field": "x" * RESPONSE})
    assert messages[0]["error"]["code"] == -32603
    assert set(messages[0]["error"]["data"]) == {"diagnostic_id"}


def test_private_real_os_handles():
    code = r"""
import os, sys
from tm1.mcp.stdio_guard import private_pipes, write_all
assert not any(k in sys.modules for k in ("numpy", "scipy", "tm1.cpp_interface"))
r, w = private_pipes()
assert not any(os.get_inheritable(s.fileno()) for s in (r, w))
assert not os.read(0, 1) and not sys.stdin.read(1)
os.write(1,b"noise")
os.write(2,b"noise")
print("noise",flush=True)
if os.name == "nt":
    import ctypes, msvcrt
    from ctypes import wintypes
    get=ctypes.WinDLL("kernel32").GetStdHandle
    get.restype=wintypes.HANDLE
    for fd, h in enumerate((-10,-11,-12)):
        assert get(h)==msvcrt.get_osfhandle(fd)
assert r.read(2)==b"in"
write_all(w,b'{"ok":true}\n')
"""
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        input=b"in",
        timeout=20,
        env=dict(os.environ, PYTHONPATH=os.path.abspath("src")),
        capture_output=True,
    )
    assert (proc.returncode, proc.stdout, proc.stderr) == (0, b'{"ok":true}\n', b"")


def test_progress_and_cancellation():
    class Handler:
        catalog = catalog("none")

        async def call(self, name, args, progress, version):
            progress(1)
            progress(2)
            await asyncio.sleep(0.28)
            progress(3)
            if name == "tm1_capabilities":
                await asyncio.Event().wait()

        async def close(self):
            pass

    async def run():
        responses = []
        s = Session(Handler(), responses.append)
        s.state = "ready"
        params = dict(name="tm1_capabilities", _meta=dict(progressToken=0))
        s.receive(encode(dict(jsonrpc="2.0", method="tools/call", id=11, params=params)) + b"\n")
        await asyncio.sleep(0.35)
        s.receive(
            encode(dict(jsonrpc="2.0", method="notifications/cancelled", params=dict(requestId=11))) + b"\n"
        )
        await asyncio.sleep(0.01)
        assert [x["params"]["progress"] for x in responses] == [1, 3]
        assert all(x["params"]["progressToken"] == 0 for x in responses)
        assert not s.pending
        await s.close()

    asyncio.run(run())


def test_internal_failure_has_only_diagnostic():
    class Handler:
        catalog = catalog("remote")

        async def call(self, *args):
            raise RuntimeError("sensitive-text")

    async def test():
        responses = []
        s = Session(Handler(), responses.append)
        s.state = "ready"
        s.receive(
            encode(dict(jsonrpc="2.0", method="tools/call", id="x", params=dict(name="tm1_capabilities")))
            + b"\n"
        )
        await asyncio.gather(*s.pending.values())
        err = responses[0]["error"]
        assert err["code"] == -32603 and set(err["data"]) == {"diagnostic_id"}
        assert "sensitive-text" not in str(err)

    asyncio.run(test())


def test_all_input_objects_are_closed():
    def check(schema):
        if isinstance(schema, list):
            for v in schema:
                check(v)
        elif isinstance(schema, dict):
            if schema.get("type") == "object":
                assert schema["additionalProperties"] is False
            for v in schema.values():
                check(v)

    definitions = catalog("local")
    assert len(definitions) == 18
    check(list(definitions.values()))
    assert "token" not in str(definitions).lower()


def test_first_run_doc_mcp_example_handshakes_cleanly(tmp_path):
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    doc = (root / "docs/first-run.md").read_text(encoding="utf-8")
    assert ".cache/mcp-workspace" not in doc
    assert "PYTHONPATH" in doc and "-m tm1.mcp --workspace" in doc
    ws = tmp_path / "mcp-doc-smoke"
    env = dict(os.environ, PYTHONPATH=str(root / "src"))
    req = (
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "clientInfo": {"name": "doc-check", "version": "1"},
                    "capabilities": {},
                },
            }
        )
        + "\n"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-m", "tm1.mcp", "--workspace", str(ws)],
        input=req,
        text=True,
        encoding="utf-8",
        capture_output=True,
        cwd=root,
        env=env,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stderr == ""
    reply = json.loads(proc.stdout.strip())
    assert reply["id"] == 1 and reply["result"]["protocolVersion"] == "2025-11-25"
