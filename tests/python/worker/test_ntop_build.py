"""Run the real desktop pipes with a test-only engine and loopback bridge."""

import base64
from contextlib import contextmanager
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import threading
from urllib.parse import quote
from uuid import uuid4

import pytest

from tm1.applications.ntop import bridge, build, exe_trust

SENTINEL = "Mock+Ntop/Session!94"
ROOT = Path(__file__).resolve().parents[3]
ENGINE = r"""
import json, math, os, sys, time
from pathlib import Path
assert "TM1_NTOP_TOKEN" not in os.environ
args = sys.argv[1:]
if "--version" in args:
    print("nTop 6.6.2")
    raise SystemExit
model = Path(args[-1])
schema = json.loads(model.read_bytes())
if "-t" in args:
    for key in ("input_template", "output_template"):
        Path(key + ".json").write_text(json.dumps(schema[key]), encoding="utf-8")
    raise SystemExit
assert args[:3] == ["-v","2","-j"] and args[4] == "-o" and args[6] == "-s"
values = {t["name"]:t["value"] for t in json.loads(Path(args[3]).read_bytes())["inputs"]}
mapping = json.loads(Path(values["probe_in_csv"]).with_name("ntop_mapping.json").read_bytes())
if Path(__file__).with_name("slow").exists():
    time.sleep(20)
rows = ["x_mm,y_mm,z_mm,Px,Py,Pz,Jxx,Jxy,Jxz,Jyx,Jyy,Jyz,Jzx,Jzy,Jzz,Fsolid"]
for item in mapping["formula"]["probes"]:
    row = [*item["xyz_mm"],*item["P"],*sum(item["J"],[]),item["F"]]
    rows.append(",".join(map(str,row)))
Path(values["probe_out_csv"]).write_bytes(("\n".join(rows)+"\n").encode())
v=math.prod(mapping["domain_mm"])
vols=[v/4, v/4, v/2]
if "t_shell_mm" in values:
    b=math.prod(x+2*values["t_shell_mm"] for x in mapping["domain_mm"])
    vols=[v/4,b-3*v/4,v/4,v/2,b]
output=schema["output_template"]
for x,t in zip(vols,output[0]["value"]["value"],strict=True):
    t["val"]=x
Path(args[5]).write_bytes(json.dumps(output).encode())
model.write_bytes(b"test notebook")
"""


def install_mock(base):
    """Install mocks in the isolated interpreter that imports sitecustomize."""
    policy = build.load_policy()
    for entry in policy["templates"]:
        p = base / entry["filename"]
        entry.update(bytes=p.stat().st_size, sha256=bridge._sha256_file(p))
    build.load_policy = lambda: policy
    if (base / "alter-audit").exists():
        # The child seals a self-consistent but false report. The parent must recompute it.
        audit = build.audit_build

        def altered(*args, **kwargs):
            result = audit(*args, **kwargs)
            result["probes"]["count"] += 1
            return result

        build.audit_build = altered
    from tm1.applications.worker import ntop_build as worker_ntop

    real_verified = worker_ntop.verified_result

    def hooked_verified(store, r, snap, *args, **kwargs):
        if r.get("kind") == "ntop_build":
            if (base / "pause-audit").exists():
                import time

                (base / "audit-ready").touch()
                deadline = time.monotonic() + 20
                while not (base / "audit-release").exists():
                    if time.monotonic() >= deadline:
                        raise TimeoutError("pause-audit timed out")
                    time.sleep(0.02)
            if (base / "fail-audit-io").exists():
                raise OSError(5, "injected transient audit read fault")
        return real_verified(store, r, snap, *args, **kwargs)

    worker_ntop.verified_result = hooked_verified
    run = bridge._run_process
    bridge._run_process = lambda argv, *a, **kw: run(
        [sys.executable, "-I", "-S", "-B", base / "engine.py", *argv[1:]], *a, **kw
    )

    @contextmanager
    def pin(path):
        assert Path(path) == base / "ntopcl.exe"
        yield path, None

    exe_trust._pin = pin
    exe_trust._authenticode = lambda *a: ("nTopology, Inc.",)
    validate = bridge.validate_origin

    def loopback(origin, **kw):
        assert origin == (base / "origin").read_text(encoding="utf-8")
        return validate(origin, loopback=True)

    bridge.validate_origin = loopback
    post = bridge.remote_submit
    fetch = bridge.fetch_verified_file

    def submit(*args, **kwargs):
        job = post(*args, **kwargs)
        if (base / "drop").exists():
            raise OSError("lost POST")
        return job

    def download(*args, **kwargs):
        if (base / "partial").exists():
            raise OSError("lost response")
        return fetch(*args, **kwargs)

    status = bridge.remote_status

    def lose_cancel(*args, **kwargs):
        raise OSError("lost cancel")

    def poll(*args, **kwargs):
        if (base / "hold-status").exists():
            (base / "hold-entered").touch()
            build._wait(10, kwargs.get("cancel"))
        if kwargs.get("timeout_s") == 2:
            raise OSError("lost confirmation")
        return status(*args, **kwargs)

    if (base / "hold-status").exists():
        bridge.remote_status = poll
    if (base / "lose_cancel").exists():
        bridge.remote_cancel = lose_cancel
        bridge.remote_status = poll
    bridge.remote_submit = submit
    bridge.fetch_verified_file = download


def serve(base):
    sys.path.insert(0, str(ROOT / "tests/python/core"))
    schema = runpy.run_path(str(ROOT / "tests/python/core/test_ntop_build.py"))[
        "_schema"
    ]
    for entry in build.load_policy()["templates"]:
        (base / entry["filename"]).write_bytes(json.dumps(schema(entry)).encode())
    (base / "engine.py").write_text(ENGINE, encoding="utf-8")
    (base / "ntopcl.exe").write_bytes(b"fixture only")
    (base / "sitecustomize.py").write_text(
        f"import runpy,pathlib\nrunpy.run_path({str(Path(__file__).resolve())!r})['install_mock'](pathlib.Path({str(base)!r}))\n",
        encoding="utf-8",
    )
    install_mock(base)
    runtime = bridge.BridgeRuntime(
        ntopcl_exe=sys.executable,
        templates_dir=base,
        work_dir=base / "bridge",
        token=SENTINEL,
    )
    server = bridge._BridgeHTTPServer(("127.0.0.1", 0), runtime)

    class CountingHandler(bridge._BridgeHandler):
        def do_POST(self):
            if self.path == "/v1/jobs":
                with (base / "post-count").open("ab") as stream:
                    stream.write(b"+")
            super().do_POST()

    server.RequestHandlerClass = CountingHandler
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = f"http://127.0.0.1:{server.server_port}"
    (base / "origin").write_text(origin, encoding="utf-8")
    print(origin, flush=True)
    try:
        sys.stdin.readline()
    finally:
        server.shutdown()
        server.server_close()
        runtime.close()
        thread.join(5)


@contextmanager
def mock_service(base):
    base.mkdir()
    proc = subprocess.Popen(
        [sys.executable, "-B", str(Path(__file__).resolve()), str(base)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    try:
        origin = proc.stdout.readline().decode().strip()
        assert origin.startswith("http://127.0.0.1:")
        yield (
            origin,
            {"PYTHONPATH": os.pathsep.join(map(str, (base, ROOT, ROOT / "src")))},
        )
    finally:
        proc.stdin.close()
        assert proc.wait(timeout=15) == 0


def check_private(root):
    for path in root.rglob("*"):
        if path.is_file() and path.stat().st_size >= len(SENTINEL):
            data = path.read_bytes()
            for pattern in (
                SENTINEL.encode(),
                SENTINEL.encode("utf-16-le"),
                quote(SENTINEL, safe="").encode(),
                base64.b64encode(SENTINEL.encode()),
                base64.urlsafe_b64encode(SENTINEL.encode()),
                b"http://127.0.0.1:",
                b"ntopcl.exe",
            ):
                assert pattern not in data, path


def test_one_shot_binding_and_check_expiration():
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from tm1.applications.worker import ntop_build as notebooks
    from tm1.applications.worker.study_store import StudyStore

    now = datetime.now(timezone.utc)
    past = now - timedelta(seconds=1)
    future = now + timedelta(seconds=60)
    args = dict(request_id=str(uuid4()), profile_id=str(uuid4()), profile_revision=3)
    job = SimpleNamespace(record={"args": args})
    q = dict(session_id="A", token=SENTINEL, **args)
    key = notebooks.key(q)
    bound = notebooks.Binding(future, q)
    assert SENTINEL not in repr(bound)
    store = SimpleNamespace(
        sid="B",
        bindings={key: bound},
        locked=None,
        previews={"preview": (future,)},
        checks={
            "expired": dict(preview_token="preview", expires=past),
            "missing": dict(preview_token="consumed", expires=future),
            "valid": dict(preview_token="preview", expires=future),
        },
    )
    assert notebooks.take_binding(store, job) is None
    store.sid = "A"
    args["profile_revision"] = 4
    assert notebooks.take_binding(store, job) is None
    args["profile_revision"] = 3
    assert notebooks.take_binding(store, job) == q
    assert notebooks.take_binding(store, job) is None
    store.bindings[key] = notebooks.Binding(past, q)
    StudyStore.expire_previews(store)
    assert not store.bindings and set(store.checks) == {"valid"}
    store.previews.clear()
    assert StudyStore.expire_previews(store) is None and not store.checks
    for certified in (False, None, "true", 1):
        value = dict(
            sample=dict(route="phase_v2"),
            export_allowed=True,
            qc=dict(coverage="full_voxel", wall=dict(certified=certified)),
        )
        assert notebooks.preview_info(value, 1) is None


def test_worker_build(tmp_path):
    from .test_study import FIXTURES, call, view, wait, submit, rejected
    from .test_p2c_history_store import desktop_worker

    base, workspace = tmp_path / "mock", tmp_path / "workspace"
    sid = f"{uuid4()}-1"
    profile = str(uuid4())

    def bind(client, rid, remote=True):
        data = (
            dict(
                mode="remote", origin=origin, token=SENTINEL, allow_tailscale_http=False
            )
            if remote
            else dict(
                mode="local", exe=str(base / "ntopcl.exe"), templates_dir=str(base)
            )
        )
        params = dict(
            v=1,
            session_id=sid,
            generation=1,
            request_id=rid,
            profile_id=profile,
            profile_revision=1,
            **data,
        )
        assert client.call("study.ntop_bind", dict(request=params)) == {"bound": True}
        duplicate = client.send("study.ntop_bind", dict(request=params))
        assert (
            client.response(duplicate)["error"]["data"]["code"]
            == "study.request_conflict"
        )

    with (
        mock_service(base) as (origin, env),
        desktop_worker(workspace, sid, hx=True, env=env) as (client, _),
    ):
        caps = call(client, "caps")
        assert not caps["ntop_build_v1"]["pending"]
        task = json.loads((FIXTURES / "continuous_hx_request.json").read_bytes())[
            "request"
        ]["task"]
        opened = view(client, wait(client, submit(client, task)))
        pick = call(client, "detail", key=opened["rows"]["items"][0]["key"])["choices"][
            0
        ]["pick"]
        for mode in ("local", "remote", "local", "remote", "local"):
            preview = wait(
                client,
                submit(
                    client,
                    dict(
                        kind="preview",
                        source=dict(kind="candidate", pick=pick),
                        sample=dict(
                            route="phase_v2", counts=[2] * 3, sampling="boundaries"
                        ),
                    ),
                ),
            )["result"]["value"]
            common = dict(
                preview_token=preview["preview_token"],
                plan_sha256=preview["plan_sha256"],
                profile_id=profile,
                mode=mode,
                target=dict(stage="phase_ntop"),
            )
            check = dict(kind="ntop_check", **common)
            assert (
                rejected(client, "submit", request_id=str(uuid4()), task=check)
                == "credential_required"
            )
            if mode == "local" and not (base / "cancelled-checks").exists():
                for _ in range(6):
                    rid = str(uuid4())
                    bind(client, rid, False)
                    checking = call(client, "submit", request_id=rid, task=check)
                    stopping = call(
                        client, "control", job=checking["job"], action="cancel"
                    )
                    assert stopping["actions"] == [] and stopping["cancel_requested"]
                    wait(client, stopping, "cancelled")
                (base / "cancelled-checks").touch()
            rid = str(uuid4())
            bind(client, rid, mode == "remote")
            snap = wait(client, call(client, "submit", request_id=rid, task=check))
            ticket = snap["result"]["value"]
            item = dict(
                kind="ntop_build",
                check_id=ticket["check_id"],
                execution_sha256=ticket["execution_sha256"],
                confirmed_warning_sha256=preview["warning_sha256"],
                **common,
            )
            if mode == "remote":
                item.update(confirmed_transfer_sha256=ticket["transfer_sha256"])
            wrong = str(uuid4())
            bind(client, wrong, mode == "remote")
            changed = dict(item, execution_sha256="0" * 64)
            assert (
                rejected(client, "submit", request_id=wrong, task=changed)
                == "build_changed"
            )
            assert call(client, "lookup", request_id=wrong) is None
            rid = wrong  # The rejected attempt must release its binding.
            bind(client, rid, mode == "remote")
            if mode == "local" and (base / "cancelled-local").exists():
                (base / "alter-audit").touch()
                forged = call(client, "submit", request_id=rid, task=item)
                failed = wait(client, forged, "failed")
                assert (
                    "staged" not in failed
                    and failed["error"]["code"] == "evidence_invalid"
                )
                assert (
                    workspace / "v1/tmp" / sid / rid / "out/build_receipt.json"
                ).is_file()
                continue
            slow = (base / ("done-" + mode)).exists()
            if slow:
                (base / "slow").touch()
                if mode == "remote":
                    (base / "lose_cancel").touch()
            pending = call(client, "submit", request_id=rid, task=item)
            assert pending["actions"] == ["cancel"]
            assert (
                call(client, "submit", request_id=rid, task=item)["job"]
                == pending["job"]
            )
            assert (
                rejected(client, "control", job=pending["job"], action="pause")
                == "action_unsupported"
            )
            if slow:
                import time

                deadline = time.monotonic() + 35
                while True:
                    snap = call(client, "status", job=pending["job"])
                    if (snap["progress"] or {}).get("phase") == "modeling":
                        break
                    assert not snap["settled"] and time.monotonic() < deadline, snap
                    time.sleep(0.1)
                stopping = call(client, "control", job=pending["job"], action="cancel")
                assert stopping["cancel_requested"]
                if mode == "local":
                    wait(client, stopping, "cancelled")
                else:
                    lost = wait(client, stopping, "failed")
                    assert lost["error"]["code"] == "cancel_unknown"
                    assert (
                        rid
                        in call(client, "caps")["ntop_build_v1"]["pending_request_ids"]
                    )
                    (base / "lose_cancel").rename(base / "requested")
                    (base / "hold-status").touch()
                    lookup = str(uuid4())
                    bind(client, lookup, True)
                    querying = client.call(
                        "study.ntop_recover",
                        dict(
                            request=dict(
                                v=1, action="fetch", request_id=rid, recovery_id=lookup
                            )
                        ),
                    )
                    deadline = time.monotonic() + 10
                    while not (base / "hold-entered").exists():
                        assert time.monotonic() < deadline
                        time.sleep(0.05)
                    cancelled = call(
                        client, "control", job=querying["job"], action="cancel"
                    )
                    assert (
                        wait(client, cancelled, "failed")["error"]["code"]
                        == "cancel_unknown"
                    )
                    assert (
                        rid
                        in call(client, "caps")["ntop_build_v1"]["pending_request_ids"]
                    )
                    (base / "hold-status").rename(base / "status-done")
                    recovery = str(uuid4())
                    bind(client, recovery, True)
                    revoke = client.call(
                        "study.ntop_recover",
                        dict(
                            request=dict(
                                v=1,
                                action="cancel",
                                request_id=rid,
                                recovery_id=recovery,
                            )
                        ),
                    )
                    assert revoke["job"]["request_id"] == recovery
                    wait(client, revoke, "cancelled")
                    assert not call(client, "caps")["ntop_build_v1"]["pending"]
                (base / "slow").rename(base / ("cancelled-" + mode))
                continue
            (base / ("done-" + mode)).touch()
            snap = wait(client, pending, "publishing")
            assert (
                rejected(client, "control", job=pending["job"], action="cancel")
                == "action_unsupported"
            )
            assert not snap["actions"] and not snap["settled"]
            staged = snap["staged"]
            assert staged["mode"] == mode and staged["probes"]["passed"]
            ack = dict(
                v=1,
                job=snap["job"],
                outcome="published",
                **{
                    k: staged[k]
                    for k in (
                        "provenance_sha256",
                        "receipt_sha256",
                        "tree_sha256",
                        "plan_sha256",
                        "execution_sha256",
                    )
                },
            )
            for k in (
                "provenance_sha256",
                "receipt_sha256",
                "tree_sha256",
                "execution_sha256",
                "plan_sha256",
            ):
                bad = client.send(
                    "study.ntop_publish_ack", dict(request=dict(ack, **{k: "1" * 64}))
                )
                assert "error" in client.response(bad)
            for _ in range(2):
                assert (
                    client.call("study.ntop_publish_ack", dict(request=ack))["state"]
                    == "completed"
                )
            assert call(client, "caps")["owner"] == "idle"
            assert (
                rejected(client, "submit", request_id=str(uuid4()), task=item)
                == "stale_source"
            )
            assert (
                call(client, "submit", request_id=rid, task=item)["state"]
                == "completed"
            )
            if mode == "remote":
                snap_dir = workspace / "v1/studies/_ntop" / rid
                assert (snap_dir / "run/preparation/inputs.json").is_file()
                assert len(list((snap_dir / "run/preparation/upload").iterdir())) == 15
        assert not client.events
    check_private(workspace)


@pytest.mark.windows_only
def test_v4_01_r4_stdio_worker_survives_exclusive_locks(tmp_path):
    import ctypes
    from ctypes import wintypes
    import time
    import pytest
    from .test_study import FIXTURES, call, view, wait, submit
    from .test_p2c_history_store import desktop_worker

    if os.name != "nt":
        pytest.skip("Windows exclusive lock stdio worker test requires Windows")

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]

    def lock_exclusive(path: Path):
        h = k32.CreateFileW(str(path), 0x80000000, 0, None, 3, 0x80, None)
        assert h not in (0, -1, ctypes.c_void_p(-1).value), ctypes.get_last_error()
        return h

    base, workspace = tmp_path / "mock", tmp_path / "workspace"
    sid = f"{uuid4()}-1"
    profile = str(uuid4())

    def bind(client, rid):
        params = dict(
            v=1,
            session_id=sid,
            generation=1,
            request_id=rid,
            profile_id=profile,
            profile_revision=1,
            mode="remote",
            origin=origin,
            token=SENTINEL,
            allow_tailscale_http=False,
        )
        assert client.call("study.ntop_bind", dict(request=params)) == {"bound": True}

    with (
        mock_service(base) as (origin, env),
        desktop_worker(workspace, sid, hx=True, env=env) as (client, _),
    ):
        task = json.loads((FIXTURES / "continuous_hx_request.json").read_bytes())[
            "request"
        ]["task"]
        opened = view(client, wait(client, submit(client, task)))
        pick = call(client, "detail", key=opened["rows"]["items"][0]["key"])["choices"][
            0
        ]["pick"]

        def prepare_build_task():
            preview = wait(
                client,
                submit(
                    client,
                    dict(
                        kind="preview",
                        source=dict(kind="candidate", pick=pick),
                        sample=dict(
                            route="phase_v2", counts=[2] * 3, sampling="boundaries"
                        ),
                    ),
                ),
            )["result"]["value"]
            common = dict(
                preview_token=preview["preview_token"],
                plan_sha256=preview["plan_sha256"],
                profile_id=profile,
                mode="remote",
                target=dict(stage="phase_ntop"),
            )
            check_rid = str(uuid4())
            bind(client, check_rid)
            ticket = wait(
                client, call(client, "submit", request_id=check_rid, task=dict(kind="ntop_check", **common))
            )["result"]["value"]
            return dict(
                kind="ntop_build",
                check_id=ticket["check_id"],
                execution_sha256=ticket["execution_sha256"],
                confirmed_warning_sha256=preview["warning_sha256"],
                confirmed_transfer_sha256=ticket["transfer_sha256"],
                **common,
            )

        # Repro A: exclusive lock on remote_intent.json when failed audit persists and calls track().
        item_a = prepare_build_task()
        (base / "pause-audit").touch()
        (base / "fail-audit-io").touch()
        rid_a = str(uuid4())
        bind(client, rid_a)
        sub_a = call(client, "submit", request_id=rid_a, task=item_a)
        deadline = time.monotonic() + 30
        while not (base / "audit-ready").exists():
            assert time.monotonic() < deadline
            time.sleep(0.05)
        intent_a = workspace / "v1/studies/_ntop" / rid_a / "run/remote_intent.json"
        assert intent_a.is_file()
        handle_a = lock_exclusive(intent_a)
        try:
            (base / "audit-release").touch()
            failed_a = wait(client, sub_a, "failed")
            assert failed_a["error"]["code"] == "io"
            assert "staged" not in failed_a
            # Worker MUST remain alive and idle; inspect reports study.io while intent is locked.
            caps_a = call(client, "caps")
            assert caps_a["owner"] == "idle"
            mid = client.send(
                "study.ntop_recover",
                dict(request=dict(v=1, action="inspect", request_id=rid_a)),
            )
            assert client.response(mid)["error"]["data"]["code"] == "study.io"
        finally:
            k32.CloseHandle(handle_a)
        # Same live Worker immediately indexes pending recovery once unlocked.
        caps_a2 = call(client, "caps")
        assert caps_a2["owner"] == "idle"
        assert rid_a in caps_a2["ntop_build_v1"]["pending_request_ids"]
        inspected_a = client.call(
            "study.ntop_recover",
            dict(request=dict(v=1, action="inspect", request_id=rid_a)),
        )
        assert inspected_a["pending"] is True and inspected_a["code"] == "download_pending"
        for marker in ("pause-audit", "fail-audit-io", "audit-ready", "audit-release"):
            (base / marker).unlink(missing_ok=True)
        # Fetch on the SAME live Worker without creating a second remote job.
        rec_a = str(uuid4())
        bind(client, rec_a)
        fetched_a = client.call(
            "study.ntop_recover",
            dict(request=dict(v=1, action="fetch", request_id=rid_a, recovery_id=rec_a)),
        )
        pub_a = wait(client, fetched_a, "publishing")
        ack_a = dict(
            v=1,
            job=pub_a["job"],
            outcome="published",
            **{
                k: pub_a["staged"][k]
                for k in (
                    "provenance_sha256",
                    "receipt_sha256",
                    "tree_sha256",
                    "plan_sha256",
                    "execution_sha256",
                )
            },
        )
        assert client.call("study.ntop_publish_ack", dict(request=ack_a))["state"] == "completed"
        assert len([d for d in (base / "bridge").iterdir() if (d / "input.json").is_file()]) == 1

        # Repro B: exclusive lock on requests/<rid>.json when ntop_audited callback fires on the service thread.
        item_b = prepare_build_task()
        (base / "pause-audit").touch()
        rid_b = str(uuid4())
        bind(client, rid_b)
        sub_b = call(client, "submit", request_id=rid_b, task=item_b)
        job_b = sub_b["job"]
        deadline = time.monotonic() + 30
        while not (base / "audit-ready").exists():
            assert time.monotonic() < deadline
            time.sleep(0.05)
        ledger_b = workspace / "v1/studies/_requests" / f"{rid_b}.json"
        assert ledger_b.is_file()
        handle_b = lock_exclusive(ledger_b)
        try:
            (base / "audit-release").touch()
            time.sleep(0.45)
            # Worker MUST stay alive and keep active study lease while ledger is locked.
            caps_b = call(client, "caps")
            assert caps_b["owner"] == "study" and caps_b["active"] == job_b
            st_mid = client.send("study.status", dict(request=dict(v=1, op="status", job=job_b)))
            assert client.response(st_mid)["error"]["data"]["code"] == "study.io"
        finally:
            k32.CloseHandle(handle_b)
        # Once unlocked, deferred audit finishes cleanly into publishing on the SAME live Worker.
        pub_b = wait(client, sub_b, "publishing")
        assert pub_b["staged"]["probes"]["passed"] is True
        ack_b = dict(
            v=1,
            job=pub_b["job"],
            outcome="published",
            **{
                k: pub_b["staged"][k]
                for k in (
                    "provenance_sha256",
                    "receipt_sha256",
                    "tree_sha256",
                    "plan_sha256",
                    "execution_sha256",
                )
            },
        )
        assert client.call("study.ntop_publish_ack", dict(request=ack_b))["state"] == "completed"
        assert call(client, "caps")["owner"] == "idle"
        assert len([d for d in (base / "bridge").iterdir() if (d / "input.json").is_file()]) == 2
        assert not client.events
    check_private(workspace)


@pytest.mark.windows_only
def test_v4_10_stdio_dedicated_ntop_ipc_transient_io_codes(tmp_path):
    import ctypes
    from ctypes import wintypes
    import pytest
    from .test_study import FIXTURES, call, view, wait, submit
    from .test_p2c_history_store import desktop_worker

    if os.name != "nt":
        pytest.skip("Windows handle lock test requires Windows")

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]

    def lock_exclusive(path: Path):
        h = k32.CreateFileW(str(path), 0x80000000, 0, None, 3, 0x80, None)
        assert h not in (0, -1, ctypes.c_void_p(-1).value), ctypes.get_last_error()
        return h

    base, workspace = tmp_path / "mock", tmp_path / "workspace"
    sid = f"{uuid4()}-1"
    profile = str(uuid4())

    def bind(client, rid):
        params = dict(
            v=1,
            session_id=sid,
            generation=1,
            request_id=rid,
            profile_id=profile,
            profile_revision=1,
            mode="remote",
            origin=origin,
            token=SENTINEL,
            allow_tailscale_http=False,
        )
        assert client.call("study.ntop_bind", dict(request=params)) == {"bound": True}

    with (
        mock_service(base) as (origin, env),
        desktop_worker(workspace, sid, hx=True, env=env) as (client, _),
    ):
        task = json.loads((FIXTURES / "continuous_hx_request.json").read_bytes())[
            "request"
        ]["task"]
        opened = view(client, wait(client, submit(client, task)))
        pick = call(client, "detail", key=opened["rows"]["items"][0]["key"])["choices"][
            0
        ]["pick"]
        preview = wait(
            client,
            submit(
                client,
                dict(
                    kind="preview",
                    source=dict(kind="candidate", pick=pick),
                    sample=dict(
                        route="phase_v2", counts=[2] * 3, sampling="boundaries"
                    ),
                ),
            ),
        )["result"]["value"]
        common = dict(
            preview_token=preview["preview_token"],
            plan_sha256=preview["plan_sha256"],
            profile_id=profile,
            mode="remote",
            target=dict(stage="phase_ntop"),
        )
        check_rid = str(uuid4())
        bind(client, check_rid)
        ticket = wait(
            client,
            call(client, "submit", request_id=check_rid, task=dict(kind="ntop_check", **common)),
        )["result"]["value"]
        item = dict(
            kind="ntop_build",
            check_id=ticket["check_id"],
            execution_sha256=ticket["execution_sha256"],
            confirmed_warning_sha256=preview["warning_sha256"],
            confirmed_transfer_sha256=ticket["transfer_sha256"],
            **common,
        )
        rid = str(uuid4())
        bind(client, rid)
        pub = wait(client, call(client, "submit", request_id=rid, task=item), "publishing")
        staged = pub["staged"]
        ledger = workspace / "v1/studies/_requests" / f"{rid}.json"
        aborted_ack = dict(
            v=1,
            job=pub["job"],
            outcome="aborted",
            plan_sha256=staged["plan_sha256"],
            execution_sha256=staged["execution_sha256"],
            provenance_sha256=None,
            receipt_sha256=None,
            tree_sha256=None,
        )

        # Case 1: open('rb') readable-but-unreplaceable ledger on study.ntop_publish_ack -> standard study.io.
        with ledger.open("rb"):
            mid = client.send("study.ntop_publish_ack", dict(request=aborted_ack))
            err = client.response(mid)["error"]["data"]
            assert err["code"] == "study.io", err
            assert err["details"]["study"]["code"] == "io", err
        assert call(client, "status", job=pub["job"])["state"] == "publishing"

        # Case 2: exclusive Windows lock on ledger at ack entry -> standard study.io (not history.path_invalid).
        h = lock_exclusive(ledger)
        try:
            mid = client.send("study.ntop_publish_ack", dict(request=aborted_ack))
            err = client.response(mid)["error"]["data"]
            assert err["code"] == "study.io", err
            assert err["details"]["study"]["code"] == "io", err
        finally:
            k32.CloseHandle(h)

        # Hard-rejection control: tampered digest stays study.stale_source (not study.io).
        bad_ack = dict(aborted_ack, execution_sha256="0" * 64)
        mid = client.send("study.ntop_publish_ack", dict(request=bad_ack))
        err = client.response(mid)["error"]["data"]
        assert err["code"] == "study.stale_source", err

        # Valid aborted ack now succeeds cleanly.
        acked = client.call("study.ntop_publish_ack", dict(request=aborted_ack))
        assert acked["state"] == "failed" and acked["settled"] is True
        assert call(client, "caps")["owner"] == "idle"

        # Case 3: open('rb') on aborted origin ledger during study.ntop_recover(fetch) -> standard study.io.
        rec1 = str(uuid4())
        bind(client, rec1)
        with ledger.open("rb"):
            mid = client.send(
                "study.ntop_recover",
                dict(request=dict(v=1, action="fetch", request_id=rid, recovery_id=rec1)),
            )
            err = client.response(mid)["error"]["data"]
            assert err["code"] == "study.io", err
            assert err["details"]["study"]["code"] == "io", err
        assert call(client, "caps")["owner"] == "idle"
        inspected = client.call(
            "study.ntop_recover",
            dict(request=dict(v=1, action="inspect", request_id=rid)),
        )
        assert inspected["pending"] is True and inspected["code"] == "download_pending"

        # After unlock, recovery fetch succeeds cleanly with POST == 1.
        rec2 = str(uuid4())
        bind(client, rec2)
        fetched = client.call(
            "study.ntop_recover",
            dict(request=dict(v=1, action="fetch", request_id=rid, recovery_id=rec2)),
        )
        pub2 = wait(client, fetched, "publishing")
        pub_ack = dict(
            v=1,
            job=pub2["job"],
            outcome="published",
            **{
                k: pub2["staged"][k]
                for k in (
                    "provenance_sha256",
                    "receipt_sha256",
                    "tree_sha256",
                    "plan_sha256",
                    "execution_sha256",
                )
            },
        )
        assert client.call("study.ntop_publish_ack", dict(request=pub_ack))["state"] == "completed"
        assert len([d for d in (base / "bridge").iterdir() if (d / "input.json").is_file()]) == 1
        assert not client.events
    check_private(workspace)


if __name__ == "__main__":
    serve(Path(sys.argv[1]))
