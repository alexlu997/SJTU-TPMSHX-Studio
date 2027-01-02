"""Check storage, cancellation, admission and Windows process lifetimes."""

import asyncio
import ctypes
import json
import os
from time import monotonic, sleep

import pytest

from tm1.file_io.output_lock import LockBusy
from tm1.mcp.protocol import Rejected
from tm1.mcp.workspace import INSTALL, Workspace, local
from tests.python.worker.test_study import base
from .client import Client, uid
from .test_jobs import study


@pytest.mark.parametrize("path", ["relative", "//wrong/share", r"\\?\C:\Windows", r"C:\Windows:stream"])
def test_unsafe_workspace(path):
    with pytest.raises((ValueError, Rejected)):
        local(path)


def test_root_permissions_and_limits(tmp_path):
    with pytest.raises(Rejected):
        Workspace(INSTALL)
    with pytest.raises(Rejected):
        Workspace(INSTALL / "test")
    root = tmp_path / "root"
    with pytest.raises((ValueError, Rejected)):
        Workspace(root / ".." / "other")
    (tmp_path / "worker.lock").touch()
    with pytest.raises(Rejected):
        Workspace(root)
    (tmp_path / "worker.lock").unlink()
    read, export = tmp_path / "input", tmp_path / "output"
    read.mkdir()
    export.mkdir()
    with Workspace(root, [f"in={read}"], [f"out={export}"]) as store:
        assert store.reads == {"in": read} and store.exports == {"out": export}
        assert all((root / path).is_dir() for path in ("jobs", "runs", "studies", "ntop", "tmp", "bundles", "exports"))
        with pytest.raises(LockBusy), Workspace(root):
            pass
        for name, limit in (("root_bytes", 1), ("job_bytes", 1), ("jobs", 0), ("free_bytes", 2**62)):
            previous = store.limits[name]
            store.limits[name] = limit
            with pytest.raises(Rejected):
                store.capacity(128)
            store.limits[name] = previous
        with pytest.raises(Rejected):
            Workspace(root, [f"same={read}"], [f"SAME={export}"])
        with pytest.raises(Rejected):
            Workspace(root, [f"in={root}/runs"])
    (root / "tmp" / "danger").hardlink_to(tmp_path / "root" / "mcp.json")
    with pytest.raises(Rejected), Workspace(root):
        pass


def test_workspace_link(tmp_path):
    try:
        (tmp_path / "link").symlink_to(tmp_path, target_is_directory=True)
    except OSError:
        pytest.skip("Links are unavailable.")
    with pytest.raises((ValueError, Rejected)):
        Workspace(tmp_path / "link" / "child")


def test_export_receipt_must_match_the_only_workspace_member(tmp_path):
    from tm1.applications.worker.study_security import file_info

    with Workspace(tmp_path / "root") as store:
        job = dict(area="exports", job_id=uid(), result_id=uid())
        folder = store.folder(job)
        folder.mkdir()
        path = folder / "result.vtr"
        path.write_bytes(b"verified bytes")
        expected = file_info(path)
        info = dict(artifact_id=job["job_id"], result_id=job["result_id"], filename=expected.pop("name"), **expected)
        for patch in (dict(bytes=0), dict(sha256="0"*64), dict(result_id=uid()), dict(filename="../other.vtr")):
            with pytest.raises(Rejected, match="evidence_invalid"):
                store.freeze_vtr(job, dict(info, **patch))
        store.freeze_vtr(job, info)
        (folder / ".result.vtr.part").write_bytes(b"partial")
        with pytest.raises(Rejected, match="evidence_invalid"):
            store.freeze_vtr(job, info)


def test_cross_process_lock(tmp_path):
    root = tmp_path / "workspace"
    with Workspace(root):
        other = Client(root)
        try:
            assert other.proc.wait(timeout=20) != 0
            assert not other.proc.stdout.read() and not other.proc.stderr.read()
        finally:
            if other.proc.poll() is None:
                other.close()


def test_query_limit():
    from tm1.mcp.tools import Tools

    class BlockingQueries(Tools):
        def __init__(self):
            self.ready = asyncio.Event()
            self.queries = 0
            self.active = None

        async def _fast(self, *args):
            await self.ready.wait()

    async def test():
        service = BlockingQueries()
        request = ("tm1_capabilities", {}, None, "2025-11-25")
        queries = [asyncio.create_task(service.call(*request)) for _ in range(4)]
        await asyncio.sleep(0)
        assert service.queries == 4
        with pytest.raises(Rejected, match="busy"):
            await service.call(*request)
        service.ready.set()
        await asyncio.gather(*queries)
        assert service.queries == 0

    asyncio.run(test())


def test_admission_pagination_cancel_restart(tmp_path):
    root = tmp_path / "session"
    request = dict(request_id=uid(), profile="legacy", config=base()["config"])
    with Client(root) as c:
        job = c.call("simulate", request)
        jid = job["job_id"]
        assert job["supported_actions"] == ["cancel"]
        assert c.call("simulate", dict(request, request_id=uid()), rejected="busy")["job_id"] == jid
        c.call("job_control", dict(job_id=jid, action="pause"), rejected="action_unsupported")
        assert c.call("job_control", dict(job_id=jid, action="cancel"))["accepted"]
        status = c.wait(job, state="cancelled")
        assert not status["supported_actions"]
        assert not c.call("job_control", dict(job_id=jid, action="cancel"))["accepted"]
        page = c.call("job_status", dict(job_id=jid, limit=1))
        assert c.call("job_status", dict(job_id=jid, cursor=page["next"]))["events"][0]["seq"] == 2
        assert c.call("job_status", dict(job_id=jid, after_seq=1))["events"][0]["seq"] == 2
        end = c.call("job_status", dict(job_id=jid, section="events", after_seq=status["last_seq"]))
        assert end["events"] == [] and "next" not in end
    with Client(root) as c:
        assert c.call("simulate", request)["job_id"] == jid
        c.call("simulate", dict(request, timeout_s=5), rejected="conflict")
        c.call("job_status", dict(job_id=jid, cursor=page["next"]), rejected="stale_cursor")


@pytest.mark.parametrize("kind", ["run", "study"])
def test_pause_resume(tmp_path, kind):
    with Client(tmp_path / "root") as c:
        if kind == "run":
            job = c.call(
                "simulate",
                dict(request_id=uid(), config=base()["config"], profile="legacy", checkpoint_interval_s=30),
            )
        else:
            job = c.call("optimize_start", dict(request_id=uid(), **study("continuous")))
        assert "pause" in job["supported_actions"]
        assert c.call("job_control", dict(job_id=job["job_id"], action="pause"))["accepted"]
        paused = c.wait(job, state="paused")["summary"]
        if kind == "run":
            complete = c.run("simulate", resume=paused["checkpoint"])
            assert complete["result_id"]
        else:
            complete = c.run("optimize_resume", study=paused["study"])
            assert complete["completed"] == 4


def test_limits_before_launch(tmp_path):
    with Client(tmp_path / "root") as c:
        for dim, shape in ((3, [101, 101, 51]), (3, [2049, 2, 2]), (2, [2049, 2, 1])):
            cfg = base(dim)["config"]
            cfg["solver"].update(dict(zip(("Nx", "Ny", "Nz"), shape)))
            c.call("simulate", dict(request_id=uid(), config=cfg, profile="legacy"), rejected="capacity")
        params = study("continuous")
        params["search"]["n_init"] = 129
        c.call("optimize_start", dict(request_id=uid(), **params), rejected="capacity")
        params["search"]["n_init"] = 128
        params["config"]["solver"].update(Nx=100, Ny=100, Nz=45)
        c.call("optimize_start", dict(request_id=uid(), **params), rejected="capacity")
        params["field_spec"].update(n_ctrl_x=9, n_ctrl_y=8, n_ctrl_z=8)
        c.call("optimize_start", dict(request_id=uid(), **params), rejected="capacity")
        for counts in ([2049, 2, 2], [101, 101, 101]):
            sample = dict(route="phase_v2", counts=counts, sampling="boundaries")
            c.call(
                "lattice_qc",
                dict(request_id=uid(), source=dict(config=base()["config"]), sample=sample),
                rejected="point_limit",
            )
        assert not list((c.root / "jobs").glob("*.json"))


def test_wait_cancellation_keeps_durable_job(tmp_path):
    with Client(tmp_path / "root") as c:
        args = dict(config=base()["config"], profile="legacy", request_id=uid(), wait_s=5)
        c.index += 1
        c.send(
            dict(
                jsonrpc="2.0",
                method="tools/call",
                id=c.index,
                params=dict(name="tm1_simulate", arguments=args, _meta=dict(progressToken="watch")),
            )
        )
        progress = json.loads(c.lines.get(timeout=10))
        assert progress["method"] == "notifications/progress"
        c.notify("notifications/cancelled", requestId=c.index)
        job = c.call("job_status", dict(request_id=args["request_id"]))
        c.wait(job)
        assert not c.progress


@pytest.mark.windows_only
@pytest.mark.skipif(os.name != "nt", reason="Windows process handles")
@pytest.mark.parametrize("abrupt", [False, True])
def test_no_surviving_worker_grandchild(tmp_path, abrupt):
    from ctypes import wintypes

    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.OpenProcess.restype = wintypes.HANDLE
    api.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    api.CloseHandle.argtypes = (wintypes.HANDLE,)
    c = Client(tmp_path / "root")
    handle = None
    try:
        c.init()
        cfg = base()["config"]
        cfg["solver"].update(Nx=60, Ny=30, Nz=20)
        job = c.call("simulate", dict(config=cfg, profile="legacy", request_id=uid()))
        end = monotonic() + 15
        while not handle:
            assert monotonic() < end
            for path in (c.root / "jobs" / "worker").glob("*/events.jsonl"):
                for line in path.read_bytes().splitlines(keepends=True):
                    if not line.endswith(b"\n"):
                        continue
                    event = json.loads(line)
                    if event["data"].get("action") == "spawned":
                        handle = api.OpenProcess(0x100000, False, event["data"]["child_pid"])
            sleep(0.02)
        assert api.WaitForSingleObject(handle, 0) == 258
        if abrupt:
            c.proc.kill()
            c.proc.wait(timeout=10)
        else:
            c.close()
        assert api.WaitForSingleObject(handle, 10000) == 0
        with Client(c.root) as restarted:
            status = restarted.call("job_status", dict(job_id=job["job_id"]))
            assert status["state"] in ("interrupted", "cancelled")
    finally:
        if handle:
            api.CloseHandle(handle)
        if c.proc.poll() is None:
            c.close()
