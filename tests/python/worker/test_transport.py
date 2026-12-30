"""Exercise read isolation, slow-lane cancellation and standalone process ownership."""

import asyncio
from contextlib import ExitStack
import os
from pathlib import Path
from queue import Queue
import subprocess
import sys
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest

from tm1.applications.protocol.catalog import Catalog, MCP_ROUTES
from tm1.applications.protocol.framing import decode_json, ProtocolError
from tm1.applications.worker import control, history_store, surface_mesh
from tm1.applications.worker.client import WorkerClient
from tm1.applications.worker.field_exchange import FieldExchange
from tm1.applications.worker.job_store import supported_actions

from .client import HELLO, ROOT
from .test_p2c_history_store import _fast_2d_config, desktop_worker


def test_two_overlapping_opens_have_independent_pins_and_compare_identity(tmp_path):
    with desktop_worker(tmp_path, f"{uuid4()}-1") as (client, _):
        build = client.call("protocol.hello", HELLO)["build_fingerprint"]
        for _ in range(2):
            job = client.call("history.submit", dict(kind="full", config=_fast_2d_config(),
                              request_id=str(uuid4()), source=dict(kind="file", label="overlap")))["job"]
            assert client.wait_state(job["job_id"], {"completed", "failed"})["state"] == "completed"
        rows = client.call("history.list", dict(visibility="visible"))["items"]
    store = history_store.HistoryStore(tmp_path, f"{uuid4()}-2", build)
    a, b = [dict(job_id=row["job_id"], row_version=row["row_version"], pin_fields=True) for row in rows]
    jid = a["job_id"]
    try:
        store.open_result(**a)
        first = store.authorized_snapshot(jid)
        with history_store.open_verified_archive_outputs(first, field_read=True) as (file, _):
            store.open_result(**b)
            if os.name == "nt":
                assert first["_archive"]["reuse_fields"](first)
            failed = history_store.HistoryRead(store, "history.report_facts", a)
            store.open_result(**a)
            current = store.authorized_snapshot(jid)
            first["_archive"]["revoke"]()
            failed.finish(store, False)
            assert store.authorized_snapshot(jid) is current
            store.revoke_authorization(jid)
            if os.name == "nt":
                with pytest.raises(PermissionError), file.open("r+b"):
                    pytest.fail("A read lost its own file handle.")
        with file.open("r+b"):
            pass
        assert store.authorized_snapshot(b["job_id"]) is not None
    finally:
        store.close()


def test_archive_result_rechecks_version_and_discards_old_pins(tmp_path):
    from .test_p2c_history_store import _fake_fp
    store = history_store.HistoryStore(tmp_path, f"{uuid4()}-2", _fake_fp())
    jid = str(uuid4())
    read = history_store.HistoryRead(store, "history.open", dict(job_id=jid, row_version=1))
    closed = Event()
    read.pins = ExitStack()
    read.pins.callback(closed.set)
    try:
        with pytest.raises(ProtocolError, match="row changed"):
            read.finish(store, True)
        assert closed.is_set() and store.authorized_snapshot(jid) is None
    finally:
        store.close()


def test_mesh_preemption_is_scoped_and_releases_late_publication(tmp_path, monkeypatch):
    exchange = FieldExchange(tmp_path / "exchange")
    entered, unblock = Event(), Event()
    observed = {}
    replies = {}

    def slow(exchange, cache, *, cancel, config, **_):
        observed[config] = cancel
        if config == "first":
            entered.set()
            assert unblock.wait(10)
        rid = exchange.publish_binary(lambda f: f.write(b"mesh"), 4)
        return {"resource_id": rid}

    def client(frame):
        msg = decode_json(frame[4:])
        replies[msg["id"]] = msg

    monkeypatch.setattr(surface_mesh, "export_lattice_mesh", slow)
    service = SimpleNamespace(exchange=exchange, incoming=Queue(), mesh_cache=None, client=client)
    reads = control.Reads(service, SimpleNamespace(desktop_physics="hx-v1"))

    def submit(name, view, epoch):
        reads.admit(name, "geometry.export_lattice_mesh", dict(config=name, generation=7, view_id=view, epoch=epoch))

    try:
        submit("first", "a", 1)
        assert entered.wait(10)
        submit("other", "b", 1)
        assert not observed["first"].cancelled()
        submit("second", "a", 2)
        assert observed["first"].cancelled()
        submit("latest", "a", 3)
        assert replies["second"]["error"]["data"]["code"] == "mesh.cancelled"
        with pytest.raises(ProtocolError):
            submit("stale", "a", 2)
        unblock.set()
        for _ in range(3):
            kind, future = service.incoming.get(timeout=10)
            assert kind == "read_done"
            reads.finish(future)
        assert replies["first"]["error"]["data"]["code"] == "mesh.cancelled"
        assert exchange._reserved_bytes == 8
        for name in ("other", "latest"):
            assert exchange.release(replies[name]["result"]["resource_id"])["released"]
        assert exchange._reserved_bytes == 0
    finally:
        unblock.set()
        reads.close()
        exchange.close()


def test_release_retries_only_failed_files_and_keeps_quota(tmp_path, monkeypatch):
    exchange = FieldExchange(tmp_path / "exchange", cap_bytes=8)
    try:
        def put():
            return exchange.publish_binary(lambda f: f.write(b"live"), 4)

        live, other = put(), put()
        original = Path.unlink

        def blocked(path, *args, **kwargs):
            if path.stem == live:
                raise PermissionError
            return original(path, *args, **kwargs)

        with monkeypatch.context() as m:
            m.setattr(Path, "unlink", blocked)
            with pytest.raises(ProtocolError):
                exchange.release(live)
            with pytest.raises(ProtocolError):
                put()
            assert exchange.release(other)["released"]
            next_id = put()
            assert exchange._reserved_bytes == 8
        final = put()
        assert not exchange.release(live)["released"]
        assert exchange.release(next_id)["released"] and exchange.release(final)["released"]
        assert exchange._reserved_bytes == 0
    finally:
        exchange.close()


def test_mcp_routes_are_opt_in_and_do_not_bypass_the_private_barrier():
    enabled = Catalog(mcp_routes=True)
    for route in MCP_ROUTES:
        for off in (Catalog(), Catalog(desktop_history=True, desktop_hx=True, mcp_routes=True)):
            assert route not in off.routes
            with pytest.raises(ProtocolError):
                off.validate(route, "args", {})
        assert supported_actions(route, {}) == ["cancel"]
        enabled.validate(route, "args", {})
        with pytest.raises(ProtocolError):
            enabled.validate(route, "args", {"desktop_study": True})
    env = control.child_env(dict(Tm1_Ntop_Token="sentinel", SECRET="leak", TMP="safe"))
    assert env == {"TMP": "safe"}


def test_worker_client_standalone_mcp_hello(tmp_path):
    async def scenario():
        command = [sys.executable, "-B", str(ROOT / "main.py"), "worker", "--job-store", str(tmp_path / "jobs")]
        if library := os.getenv("TPMSHX_NATIVE_SOLVER_EXTENSION"):
            command.extend(["--native-library", library])
        env = dict(os.environ, TM1_NTOP_TOKEN="sentinel")
        client = await WorkerClient.start(command, cwd=ROOT, env=env, log=tmp_path / "worker.log", mcp_routes=True)
        try:
            assert set(MCP_ROUTES) <= set((await client.hello())["routes"])
            if os.name == "nt":
                assert client.group and not os.get_handle_inheritable(client.group.handle)
        finally:
            await client.close()

    asyncio.run(scenario())


@pytest.mark.windows_only
@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object")
def test_outer_job_close_kills_descendants():
    import _winapi

    group = control.WindowsJob(kill_on_close=True)
    program = """import subprocess, sys
sys.stdin.readline()
child = subprocess.Popen([sys.executable, '-B', '-c', 'import time; time.sleep(30)'])
print(child.pid, flush=True)
child.wait()
"""
    with subprocess.Popen([sys.executable, "-B", "-c", program], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        handle = None
        try:
            group.assign(proc.pid)
            proc.stdin.write(b"go\n")
            proc.stdin.flush()
            handle = _winapi.OpenProcess(0x00100000, False, int(proc.stdout.readline()))
            group.close()
            assert _winapi.WaitForSingleObject(handle, 5000) == _winapi.WAIT_OBJECT_0
            proc.wait(timeout=5)
        finally:
            if handle:
                _winapi.CloseHandle(handle)
            group.close()
            if proc.poll() is None:
                proc.kill()


@pytest.mark.windows_only
@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object")
def test_client_disconnect_closes_outer_job_and_scrubs_child_env(tmp_path):
    import _winapi

    program = """import os, pathlib, subprocess, sys
sys.stdin.buffer.read(1)
assert 'TM1_NTOP_TOKEN' not in os.environ
child = subprocess.Popen([sys.executable, '-B', '-c', 'import time; time.sleep(30)'])
pathlib.Path(sys.argv[1]).write_text(str(child.pid), encoding='utf-8')
child.wait()
"""

    async def scenario():
        marker = tmp_path / "pid"
        client = await WorkerClient.start(
            [sys.executable, "-B", "-c", program, str(marker)],
            cwd=ROOT, env=dict(os.environ, TM1_NTOP_TOKEN="sentinel"),
            log=tmp_path / "worker.log", kill_on_close=True,
        )
        handle = None
        try:
            client.process.stdin.write(b"+")
            await client.process.stdin.drain()
            async with asyncio.timeout(10):
                while not marker.exists() or not marker.stat().st_size:
                    await asyncio.sleep(0.01)
            handle = _winapi.OpenProcess(0x00100000, False, int(marker.read_text(encoding="utf-8")))
            client.disconnect(EOFError())
            assert client.group.handle is None
            assert await asyncio.to_thread(_winapi.WaitForSingleObject, handle, 5000) == _winapi.WAIT_OBJECT_0
        finally:
            if handle:
                _winapi.CloseHandle(handle)
            await client.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("disconnect", [False, True])
def test_mcp_child_latches_phase_cancel_before_handler(tmp_path, monkeypatch, disconnect):
    from io import BytesIO
    from tm1.applications.worker import job_child
    from tm1.applications.worker.job_store import publish

    monkeypatch.setenv("TM1_MCP_ROUTES", "1")
    monkeypatch.setenv("TM1_NTOP_TOKEN", "sentinel")
    publish(tmp_path / "job.json", dict(route="geometry.lattice_qc", args={}, cpu_limit=1))
    release = Event()
    checked = []

    def receive(*_):
        yield "child.start", dict(host=dict(native_library=None), pause_requested=False,
                                  cancel_requested=not disconnect)
        if not disconnect:
            release.wait(5)

    def execute(args, context):
        if disconnect:
            from time import monotonic, sleep
            deadline = monotonic() + 2
            while not context.phase_cancel.cancelled() and monotonic() < deadline:
                sleep(0.01)
        checked.append((context.phase_cancel.cancelled(), context.control.cancel_check(),
                        os.getenv("TM1_NTOP_TOKEN")))
        release.set()
        return dict(state="cancelled")

    monkeypatch.setattr(job_child, "private_notifications", receive)
    monkeypatch.setattr(Catalog, "handler", lambda self, name: execute)
    assert job_child.run(BytesIO(), BytesIO(), tmp_path) == 0
    assert checked == [(True, True, None)]


@pytest.mark.windows_only
@pytest.mark.skipif(os.name != "nt", reason="Windows file sharing")
def test_unlink_retry_with_real_reader(tmp_path):
    exchange = FieldExchange(tmp_path / "ex", cap_bytes=16)
    try:
        def put():
            return exchange.publish_binary(lambda f: f.write(b"x" * 8), 8)
        live, other = put(), put()
        with (exchange.session_dir / f"{live}.bin").open("rb"):
            with pytest.raises(ProtocolError) as exc:
                exchange.release(live)
            assert exc.value.data["code"] == "block.io"
            assert exchange.release(other)["released"]
            other = put()
            with pytest.raises(ProtocolError) as exc:
                put()
            assert exc.value.data["code"] == "block.busy"
        replacement = put()
        assert not exchange.release(live)["released"]
        assert exchange.release(other)["released"] and exchange.release(replacement)["released"]
        assert exchange._reserved_bytes == 0
    finally:
        exchange.close()


@pytest.mark.windows_only
@pytest.mark.skipif(os.name != "nt", reason="Windows file sharing")
def test_field_exchange_close_preserves_session_lock_while_payload_locked(tmp_path):
    exchange = FieldExchange(tmp_path / "ex", cap_bytes=64)
    session_dir = exchange.session_dir
    bid = exchange.publish_binary(lambda f: f.write(b"z" * 16), 16)
    payload = session_dir / f"{bid}.bin"
    with payload.open("rb"):
        exchange.close()
        assert payload.is_file()
        assert (session_dir / "session.lock").is_file()
    # After the reader drops its handle, session.lock remains verifiable and lockable for reclaim.
    from tm1.file_io.output_lock import hold_lock
    with hold_lock(session_dir / "session.lock"):
        payload.unlink()
    (session_dir / "session.lock").unlink()
    session_dir.rmdir()
    assert not session_dir.exists()

    clean = FieldExchange(tmp_path / "ex-clean", cap_bytes=64)
    clean_dir = clean.session_dir
    clean.publish_binary(lambda f: f.write(b"y" * 16), 16)
    clean.close()
    assert not clean_dir.exists()


def test_daily_windows_skipif_tests_are_marked_windows_only():
    import ast

    daily = [
        line.strip()
        for line in (ROOT / "tests/python/ci_daily.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    missing = []
    for entry in daily:
        file_part, _, func_part = entry.partition("::")
        target = ROOT / file_part
        files = sorted(target.rglob("test_*.py")) if target.is_dir() else [target]
        for path in files:
            source = path.read_text(encoding="utf-8")
            if "skipif" not in source:
                continue
            tree = ast.parse(source, filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if func_part and node.name != func_part:
                        continue
                    decs = [ast.unparse(d) for d in node.decorator_list]
                    if any("skipif" in d and ("nt" in d or "win32" in d) for d in decs):
                        if not any("windows_only" in d for d in decs):
                            missing.append(f"{path.relative_to(ROOT)}:{node.lineno}:{node.name}")
    assert missing == []
