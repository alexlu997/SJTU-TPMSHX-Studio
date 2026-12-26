"""Check the desktop Worker resource limits and its fast read paths."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from queue import Queue
from statistics import median
import subprocess
import sys
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import numpy as np
import pytest

from tm1.applications.protocol.catalog import Catalog
from tm1.applications.protocol.framing import ProtocolError
from tm1.applications.worker import history_store, study_api
from tm1.applications.worker.control import Service, desktop_child_env
from tm1.applications.worker.field_exchange import FieldExchange
from tm1.applications.worker.job_store import JobStore, compact, failed
from tm1.applications.worker.study_store import ProjectionCache, StudyStore
from tm1.applications.worker.surface_mesh import GeometryCache, export_lattice_mesh

from .client import HELLO
from .test_p2_field_group import _save_multifield_pair, _snapshot
from .test_p2c_history_store import _fast_2d_config, desktop_worker
from .test_study import base, call, quick, submit, view, wait

LIMITS = dict(OPENBLAS_NUM_THREADS="1", MKL_NUM_THREADS="1", OMP_NUM_THREADS="1")


def test_desktop_child_threads_do_not_inherit_parent_limits(tmp_path):
    parent = dict(os.environ, **LIMITS, TM1_JOB_OBJECT="1234")
    job = SimpleNamespace(directory=tmp_path, record={"cpu_limit": 8})
    for study in (False, True):
        env = desktop_child_env(parent, job, study=study)
        assert env["TM1_JOB_OBJECT"] == "1234"
        probe = f"import os, json; print(json.dumps([os.getenv(k) for k in {list(LIMITS)!r}]))"
        limits = json.loads(subprocess.check_output([sys.executable, "-B", "-c", probe], env=env))
        assert limits == (["1", "1", "8"] if study else [None] * 3)
        assert all(parent[k] == "1" for k in LIMITS)


def test_caps_in_fresh_interpreter_has_no_compute_stack(tmp_path):
    probe = """
import json, os, sys
from pathlib import Path
from types import SimpleNamespace
from tm1.applications.protocol.catalog import Catalog
from tm1.applications.worker.control import Service, hello
from tm1.applications.worker.query import warm_geometry
from tm1.applications.worker.study_api import caps
root = Path(sys.argv[1])
args = SimpleNamespace(job_store=root / 'jobs', desktop_workspace=root, desktop_session=sys.argv[2],
                       native_library=os.getenv('TPMSHX_NATIVE_SOLVER_EXTENSION'), native_table_directory=None)
catalog = Catalog(desktop_history=True)
service = Service(args, catalog, None, None)
try:
    hello(catalog, args, 'test', [], exchange=service.exchange, build_fingerprint=service.build_fingerprint)
    warm_geometry()
    def heavy():
        return [m for m in sys.modules if m.split('.')[0] in ('scipy', 'torch', 'botorch')]
    assert not heavy(), heavy()
    reply = caps(service)
    assert not heavy(), heavy()
    assert 'tm1.applications.design.sizing' not in sys.modules
    assert 'tm1.applications.optimization.parametric_space' not in sys.modules
    print(json.dumps(reply['defaults']))
finally:
    service.studies.close()
    service.history.close()
    service.exchange.close()
    service.store.close()
"""
    output = subprocess.check_output(
        [sys.executable, "-B", "-X", "utf8", "-c", probe, str(tmp_path), f"{uuid4()}-1"],
        env=dict(os.environ, **LIMITS),
    )
    from tm1.applications.design import select, sizing, workflow
    from tm1.applications.optimization import parametric_space as space

    defaults = json.loads(output)
    assert defaults["topologies"] == select.NODES["topo"]
    assert defaults["k_s_W_mK"] == sizing.K_STEEL
    assert defaults["prop_model"] == workflow.DEFAULT_PROP_MODEL
    assert defaults["min_port_width_m"] == space.DEFAULT_MIN_PORT_WIDTH_M


def test_pinned_open_hashes_once_and_rejects_same_stat_change(tmp_path, monkeypatch):
    with desktop_worker(tmp_path, f"{uuid4()}-1") as (client, _):
        build = client.call("protocol.hello", HELLO)["build_fingerprint"]
        job = client.call("history.submit", dict(kind="full", config=_fast_2d_config(),
                          request_id=str(uuid4()), source=dict(kind="file", label="probe")))["job"]
        jid = job["job_id"]
        assert client.wait_state(jid, {"completed", "failed"})["state"] == "completed"
        item = client.call("history.list", dict(visibility="visible"))["items"][0]
        opened = client.call("history.open", dict(job_id=jid, row_version=item["row_version"]))
        failed_open = client.send("history.open", dict(job_id=jid, row_version=item["row_version"] + 1))
        assert client.response(failed_open)["error"]["data"]["code"] == "history.conflict"
        request = client.send("result.export_field_block", dict(job_id=jid, expected_result_id=opened["result_id"]))
        assert client.response(request)["error"]["data"]["code"] == "job.not_found"
    store = history_store.HistoryStore(tmp_path, f"{uuid4()}-2", build)
    exchange = FieldExchange(tmp_path / "exchange")
    clock = monotonic()
    monkeypatch.setattr(history_store, "monotonic", lambda: clock)
    key = dict(job_id=jid, row_version=item["row_version"])
    try:
        with patch.object(history_store, "_sha256_file_raw", wraps=history_store._sha256_file_raw) as sha:
            result = store.open_result(**key, pin_fields=True)
            snapshot = store.authorized_snapshot(jid)
            path = Path(snapshot["outputs"]["result"])
            expected = dict(expected_result_id=result["result_id"])
            for desc in (exchange.export_job(snapshot, **expected),
                         exchange.export_group(snapshot, group="pressure", **expected)):
                assert exchange.release(desc["resource_id"])["released"]
            assert sum(c.args[0] == path for c in sha.call_args_list) == (1 if os.name == "nt" else 3)
            if os.name == "nt":
                with pytest.raises(PermissionError), path.open("r+b"):
                    pytest.fail("The protected archive opened for writing.")
            clock += history_store.FIELD_PIN_SECONDS + 1
            assert store.field_pin_timeout() is None
            st = path.stat()
            with path.open("r+b") as stream:
                stream.seek(-1, 2)
                byte = stream.read(1)
                stream.seek(-1, 2)
                stream.write(bytes([byte[0] ^ 1]))
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
            assert (path.stat().st_size, path.stat().st_mtime_ns) == (st.st_size, st.st_mtime_ns)
            with pytest.raises(ProtocolError) as exc:
                exchange.export_job(snapshot, **expected)
            assert exc.value.data["code"] == "result.invalid"
            assert store.authorized_snapshot(jid) is None
            with pytest.raises(ProtocolError) as exc:
                store.open_result(**key, pin_fields=True)
            assert exc.value.data["code"] == "result.invalid"
    finally:
        exchange.close()
        store.close()


def test_terminal_cache_retains_active_and_recovers_keys_and_runtime(tmp_path):
    store = JobStore(tmp_path, terminal_limit=2)
    try:
        active, _ = store.accept("active", "run.full", {}, 1)
        for i in range(8):
            job, _ = store.accept(str(i), "run.full", {"n": i}, 1)
            job.event("progress", {"n": i})
            job.event("state", failed("cancelled", "test", "done"))
            if not i:
                first = job.snapshot()
            store.trim()
        assert len(store.jobs) == len(store.keys) == 3
        assert store.get(active.job_id) is active
        assert first["job_id"] not in store.jobs
        replay, created = store.accept("0", "run.full", {"n": 0}, 1)
        assert not created and replay.snapshot() == first
        assert len(store.jobs) == 3 and len(replay.log) == first["last_seq"]
        with pytest.raises(ProtocolError) as exc:
            store.accept("1", "run.full", {"n": 99}, 1)
        assert exc.value.data["code"] == "job.idempotency_conflict"
    finally:
        store.close()
    restarted = JobStore(tmp_path, terminal_limit=1)
    try:
        assert active.job_id in restarted.recovering
        assert restarted.get(first["job_id"]).state == "cancelled"
        assert not restarted.accept("2", "run.full", {"n": 2}, 1)[1]
    finally:
        restarted.close()


def test_projection_bytes_audit_and_token_lifetimes():
    value = dict(label="样本")
    size = len(compact(value).encode())
    cache = ProjectionCache(limit=2 * size)
    cache.put("a", value)
    cache.put("b", value)
    assert cache.get("a") == value
    cache.put("c", value)
    assert cache.size == 2 * size and cache.get("b") is None
    cache.put("d", {"label": "large" * 100})
    assert cache.get("d") is None
    store = StudyStore.__new__(StudyStore)
    stamp = datetime.now(timezone.utc)
    store.previews = {"old": (stamp, "a", {}), "ok": (stamp + timedelta(minutes=5), "b", {})}
    assert 0 < store.expire_previews() <= 300
    assert list(store.previews) == ["ok"]
    store.audits = {}
    with ThreadPoolExecutor(1) as store.pool:
        store.audit = lambda sid, aid: "version"
        store._schedule_audit(("s", "a"))
    assert store.audits == {("s", "a"): "version"}


def test_exchange_streams_without_sync_and_rolls_back_late_failure(tmp_path, monkeypatch):
    from tm1.applications.worker import field_exchange as fields

    res, met, _ = _save_multifield_pair(tmp_path, dim=3)
    exchange = FieldExchange(tmp_path / "exchange")
    load, write = exchange._load_validated_field, fields.write_array
    order = []

    def loaded(*args, **kwargs):
        order.append(kwargs["name"])
        return load(*args, **kwargs)

    def written(stream, array):
        if array.ndim == 3:
            order.append("write")
        return write(stream, array)

    try:
        monkeypatch.setattr(exchange, "_load_validated_field", loaded)
        monkeypatch.setattr(fields, "write_array", written)
        with patch.object(os, "fsync", side_effect=AssertionError("transient block sync")):
            desc = exchange.export_group(_snapshot(res, met), expected_result_id="r1", group="velocity_A")
        assert order == ["ucA", "write", "vcA", "write", "wcA", "write", "vmag_A"]
        assert exchange.release(desc["resource_id"])["released"]

        def broken():
            yield np.ones(1)
            raise ValueError("late error")

        with pytest.raises(ValueError, match="late error"):
            exchange.publish_arrays(broken(), 16)
        assert exchange._reserved_bytes == 0 and not list(exchange.session_dir.glob("*.bin"))
    finally:
        exchange.close()


def test_mesh_downgrade_on_hit_keeps_other_phases(tmp_path):
    exchange = FieldExchange(tmp_path / "exchange")
    cache = GeometryCache()
    config = base()["config"]

    def show(phase, detail):
        desc = export_lattice_mesh(exchange, cache, config=config, phase=phase, detail=detail)
        assert exchange.release(desc["resource_id"])["released"]

    try:
        show("A", "low")
        show("S", "low")
        low = cache.size_bytes
        show("S", "high")
        assert cache.size_bytes > low
        with patch.object(exchange, "publish_arrays", side_effect=OSError):
            with pytest.raises(OSError):
                show("S", "low")
        assert cache.size_bytes > low
        show("S", "low")
        assert cache.size_bytes == low and cache.hits == 2
        show("S", "low")
        show("A", "low")
        assert cache.hits == 4
    finally:
        exchange.close()


def test_helper_owns_slot_and_revalidates_evicted_projection(tmp_path, monkeypatch):
    sid = f"{uuid4()}-1"
    root = tmp_path / "v1" / "runs" / sid / "jobs"
    root.mkdir(parents=True)
    args = SimpleNamespace(job_store=root, desktop_workspace=tmp_path, desktop_session=sid,
                           native_library=os.getenv("TPMSHX_NATIVE_SOLVER_EXTENSION"), native_table_directory=None)
    queue = Queue()
    service = Service(args, Catalog(desktop_history=True), queue, None)
    store = service.studies
    original = study_api.run_helper
    started, finish = Event(), Event()

    def delayed(*args):
        started.set()
        assert finish.wait(10)
        return original(*args)

    monkeypatch.setattr(study_api, "run_helper", delayed)
    request = dict(v=1, op="submit", request_id=str(uuid4()), task=dict(kind="seed", base=base()))
    try:
        snap = store.submit(request)
        job = snap["job"]
        assert started.wait(5) and store.active == job and service.helper == job["job_id"]
        assert not service.children and not snap["actions"] and not snap["settled"]
        assert store.submit(request)["job"] == job
        with pytest.raises(ProtocolError) as exc:
            store.submit(dict(request, request_id=str(uuid4())))
        assert exc.value.data["code"] == "study.busy"
        with pytest.raises(ProtocolError) as exc:
            study_api.dispatch(service, dict(op="control", job=job, action="cancel"))
        assert exc.value.data["code"] == "study.action_unsupported"
        finish.set()
        event, value = queue.get(timeout=15)
        assert event == "helper_done"
        service.finish_helper(*value)
        assert store.active is service.helper is None
        result = store.submit(request)["result"]
        assert result["type"] == "seed"
        store.results = ProjectionCache(limit=0)
        assert store.submit(request)["result"] == result
        folder = store.folder(store.by_job(job))
        (folder / "projection.json").write_text("{}", encoding="utf-8")
        with pytest.raises(ProtocolError) as exc:
            store.submit(request)
        assert exc.value.data["code"] == "study.evidence_invalid"
    finally:
        finish.set()
        store.close()
        service.history.close()
        service.exchange.close()
        service.store.close()


def test_read_only_study_latency_and_no_subprocess(tmp_path):
    sid = f"{uuid4()}-1"
    with desktop_worker(tmp_path, sid, env=LIMITS) as (client, _):
        client.call("protocol.hello", HELLO)
        call(client, "caps")
        study = wait(client, submit(client, quick()))
        key = view(client, study)["rows"]["items"][1]["key"]
        pick = call(client, "detail", key=key)["choices"][0]["pick"]
        sample = dict(counts=[2, 3, 4], sampling="boundaries", extrusion_depth_mm=None)
        inputs = base()
        for task in (dict(kind="seed", base=inputs), dict(kind="load", base=inputs, pick=pick),
                     dict(kind="preview", source=dict(kind="candidate", pick=pick), sample=sample)):
            times = []
            for _ in range(3):
                start = monotonic()
                snap = submit(client, task)
                while not snap["settled"]:
                    assert monotonic() - start < 15, snap
                    sleep(.01)
                    snap = call(client, "status", job=snap["job"])
                times.append(monotonic() - start)
                assert snap["state"] == "completed" and snap["result"]["type"] == task["kind"]
                job = tmp_path / "v1" / "runs" / sid / "jobs" / snap["job"]["job_id"]
                assert '"spawned"' not in (job / "events.jsonl").read_text(encoding="utf-8")
            assert median(times) < .4, (task["kind"], times)


def test_mass_design_import_does_not_require_qt():
    probe = """
import sys
from tests.python.design import test_mass_design
assert not any(m.split('.')[0] in ('PySide6', 'PyQt6') for m in sys.modules)
"""
    subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", probe], check=True)
