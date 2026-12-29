"""Check the React guards with a real Worker, test templates, and a loopback engine."""

import json
from pathlib import Path
import subprocess
from uuid import uuid4

from desktop.tests.ntop_package import verify
from tests.python.worker.test_ntop_build import SENTINEL, check_private, mock_service
from tests.python.worker.test_p2c_history_store import desktop_worker
from tests.python.worker.test_study import FIXTURES, call, submit, view, wait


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
