"""Check the React guards with a real Worker, test templates, and a loopback engine."""

import csv
import json
import math
from pathlib import Path
import subprocess
from types import SimpleNamespace
from uuid import uuid4

import pytest

from desktop.tests.ntop_package import verify
from tests.python.worker.test_ntop_build import SENTINEL, check_private, mock_service
from tests.python.worker.test_p2c_history_store import desktop_worker
from tests.python.worker.test_study import FIXTURES, call, submit, view, wait
from tm1.applications.ntop import build
from tm1.applications.worker import ntop_build as notebooks
from tm1.applications.worker.study_store import StudyStore


def _audit_failures(tmp_path, mapping, source_csv, valid_volumes):
    """Send four rejected phase outputs through the Worker snapshot and React guards."""
    with source_csv.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.reader(stream))
    truth = mapping["formula"]["probes"]
    assert len(rows) == len(truth) + 1
    # Repeat the small test engine's eight samples to exercise a two-digit row.
    if len(truth) < 14:
        rows.extend(rows[1:])
        mapping = dict(mapping, formula=dict(mapping["formula"], probes=truth * 2))
    px = rows[0].index("Px")
    box = math.prod(mapping["domain_mm"])
    store = SimpleNamespace(
        bindings={}, ntop_pending=set(), service=SimpleNamespace(store=SimpleNamespace(jobs={})),
        _result=lambda _: None,
    )
    frames = []
    for index, volumes in [(0, valid_volumes), (13, valid_volumes), (None, [1, 1, 1]), (None, [1, 2])]:
        copied = [row.copy() for row in rows]
        if index is not None:
            copied[index + 1][px] = mapping["formula"]["probes"][index]["P"][0] + 0.02
        probe = tmp_path / "invalid.csv"
        with probe.open("w", encoding="utf-8", newline="") as stream:
            csv.writer(stream).writerows(copied)
        values = [dict(isFinite=True, units={}, val=value) for value in volumes]
        output = tmp_path / "output.json"
        output.write_text(json.dumps([dict(
            name="Volumes_mm3", type="list<real>", components=[],
            value=dict(dim={}, version=[1, 0, 0], value=values),
        )]), encoding="utf-8")
        with pytest.raises(build.BuildError) as caught:
            build.audit_build(mapping, "phase_ntop", output, probe)
        rid = str(uuid4())
        record = dict(
            job=dict(job_id=str(uuid4()), request_id=rid), kind="ntop_build", mode="remote",
            original_request_id=rid, study_id=None, attempt_id=None, revision=None,
            seq=1, last_seq=0, pause_requested=False, cancel_requested=False, cpu_limit=1, progress=None,
        )
        notebooks.finish(store, record, notebooks.failure(caught.value, None), False)
        frame = StudyStore.snapshot(store, record)
        assert frame["state"] == "failed" and frame["settled"] and not frame["actions"]
        assert "staged" not in frame and not frame["result"] and not store.ntop_pending
        error = frame["error"]
        details = error["details"]
        if index is not None:
            assert details == dict(metric="phase", row_index=index, observed=pytest.approx(0.02), limit=0.01)
        elif len(volumes) == 2:
            assert details == dict(condition="count", actual_count=2, expected_count=3)
        else:
            assert details == dict(condition="closure", observed=pytest.approx(abs(3 - box) / box), limit=0.005)
        assert not notebooks.audit_details(error["code"], dict(details, path=str(probe)))
        assert not notebooks.audit_details(error["code"], dict(details, observed=math.inf))
        frames.append(frame)
    subprocess.run(
        ["node", "tests/fixtures/study_v1/server.mjs", "--verify-failures"],
        cwd=Path(__file__).resolve().parents[1],
        input=json.dumps(frames, allow_nan=False).encode("utf-8"), check=True, timeout=60,
    )


def public_receipt(staged):
    """Project the staged evidence as Rust does. Do not issue a reveal token."""
    fields = (
        "format", "request_id", "plan_sha256", "execution_sha256", "tree_sha256",
        "receipt_sha256", "provenance_sha256", "mode", "stage", "topology",
        "template_sha256", "engine_version", "volumes_mm3", "closure_rel", "probes",
        "warnings_zh",
    )
    result = {k: staged[k] for k in fields}
    if staged["stage"] == "shell_ntop":
        result["t_shell_mm"] = staged["t_shell_mm"]
    return dict(
        result,
        model_bytes=staged["tree"]["artifacts"][0]["bytes"],
        bundle_count=len(staged["tree"]["bundle"]["files"]),
        folder_label=f"nTop-建模结果-{uuid4()}",
        reveal_token=None,
    )


def test_worker_to_react(tmp_path):
    base, workspace = tmp_path / "mock", tmp_path / "workspace"
    sid = f"{uuid4()}-1"
    with (
        mock_service(base) as (origin, env),
        desktop_worker(workspace, sid, hx=True, env=env) as (client, _),
    ):
        caps = call(client, "caps")["ntop_build_v1"]
        task = json.loads((FIXTURES / "continuous_hx_request.json").read_bytes())["request"]["task"]
        opened = view(client, wait(client, submit(client, task)))
        key = opened["rows"]["items"][0]["key"]
        pick = call(client, "detail", key=key)["choices"][0]["pick"]
        for mode, target in [
            ("local", dict(stage="phase_ntop")),
            ("remote", dict(stage="shell_ntop", t_shell_mm=1.5)),
        ]:
            private = (
                dict(origin=origin, token=SENTINEL, allow_tailscale_http=False)
                if mode == "remote"
                else dict(exe=str(base / "ntopcl.exe"), templates_dir=str(base))
            )
            source = dict(kind="candidate", pick=pick)
            sample = dict(route="phase_v2", counts=[2] * 3, sampling="boundaries")
            preview = wait(client, submit(client, dict(kind="preview", source=source, sample=sample)))["result"]["value"]
            common = dict(
                plan_sha256=preview["plan_sha256"], preview_token=preview["preview_token"],
                mode=mode, profile_id=str(uuid4()), target=target,
            )

            def bound(kind, **params):
                rid = str(uuid4())
                binding = dict(
                    v=1, session_id=sid, generation=1, request_id=rid,
                    profile_id=common["profile_id"], profile_revision=1, mode=mode, **private,
                )
                assert client.call("study.ntop_bind", dict(request=binding))["bound"]
                return call(client, "submit", request_id=rid, task=dict(kind=kind, **common, **params))

            checked = wait(client, bound("ntop_check"))
            check = checked["result"]["value"]
            assert check["policy_sha256"] == caps["policy_sha256"]
            assert check["target"] == target and ("transfer_sha256" in check) == (mode == "remote")
            assert not call(client, "caps")["ntop_build_v1"]["pending"]
            confirm = dict(check_id=check["check_id"], execution_sha256=check["execution_sha256"])
            if preview["warning_sha256"]:
                confirm["confirmed_warning_sha256"] = preview["warning_sha256"]
            if mode == "remote":
                confirm["confirmed_transfer_sha256"] = check["transfer_sha256"]
            frame = wait(client, bound("ntop_build", **confirm), "publishing")
            rid = frame["original_request_id"]
            assert rid == frame["job"]["request_id"] and not frame["actions"] and not frame["settled"]
            out = workspace / "v1/tmp" / sid / rid / "out"
            staged = frame["staged"]
            files = verify(out / "bundle", preview)
            assert files == staged["tree"]["bundle"]["files"]
            mapping = json.loads((out / "bundle/ntop_mapping.json").read_bytes())
            if mode == "local":
                _audit_failures(tmp_path, mapping, out / "probe_values.csv", staged["volumes_mm3"])
            receipt = public_receipt(staged)
            assert receipt["request_id"] == rid
            assert receipt["probes"]["count"] == len(mapping["formula"]["probes"])
            assert len(receipt["volumes_mm3"]) == (3 if mode == "local" else 5)
            request = dict(common, request_id=checked["job"]["request_id"])
            data = dict(caps=caps, preview=preview, request=request, check=check, receipt=receipt)
            subprocess.run(
                ["node", "tests/fixtures/study_v1/server.mjs", "--verify-notebook"],
                cwd=Path(__file__).resolve().parents[1],
                input=json.dumps(data, allow_nan=False).encode("utf-8"), check=True, timeout=60,
            )
            # The test has no native destination. Keep the publication aborted.
            ack = dict(
                v=1, job=frame["job"], outcome="aborted", plan_sha256=preview["plan_sha256"],
                execution_sha256=check["execution_sha256"], provenance_sha256=None,
                receipt_sha256=None, tree_sha256=None,
            )
            assert client.call("study.ntop_publish_ack", dict(request=ack))["settled"]
            assert call(client, "caps")["owner"] == "idle"
            print(mode, target["stage"], "verified", receipt["probes"]["count"], "probes")
        client.call("sys.shutdown", {})
    check_private(workspace)
