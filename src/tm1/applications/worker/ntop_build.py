"""Bind a private nTop run to a desktop request. Keep credentials off disk."""

from contextlib import ExitStack
import copy
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import math
import os
from pathlib import Path
import shutil
import stat
from uuid import uuid4

from tm1.applications.ntop import bridge, build
from tm1.applications.protocol.framing import ProtocolError
from .history_store import _pin_members, _resolve_root_final_path
from .job_store import failed
from .study_protocol import SCHEMA, is_id, problem, reject, validate
from .study_security import (
    digest,
    file_info,
    pinned_tree,
    private_folder,
    read,
    write_once,
)

KINDS = ("ntop_check", "ntop_build")
PHASES = set(SCHEMA["NtopPhase"].split("|"))
ERRORS = set(SCHEMA["NtopError"].split("|"))
PENDING = {
    "submit_unknown",
    "cancel_unknown",
    "download_pending",
    "publish_unknown",
    "save_cancelled",
    "remote_unreachable",
    "credential_required",
}
DIGESTS = ("provenance_sha256", "receipt_sha256", "tree_sha256")


def capabilities(store):
    store.retry_deferred()
    policy = build.load_policy()
    return dict(
        modes=["local", "remote"],
        stages=list(bridge.VOLUME_ORDER),
        policy_sha256=bridge._canonical_json_sha256(policy),
        limits=policy["limits"],
        check_ttl_s=300,
        pending=bool(store.ntop_pending),
        pending_request_ids=sorted(store.ntop_pending)[:100],
    )


@dataclass(repr=False)
class Binding:
    expires: datetime
    private: dict


def validate_binding(q):
    common = dict(
        v="Version",
        session_id="S",
        generation="N",
        request_id="ID",
        profile_id="ID",
        profile_revision="I",
        mode="local|remote",
    )
    local = q.get("mode") == "local"
    fields = (
        {"exe", "templates_dir"}
        if local
        else {"origin", "token", "allow_tailscale_http"}
    )
    if set(q) != set(common) | fields:
        reject()
    validate({k: q[k] for k in common}, common, "request")
    if local:
        for field in fields:
            path = q[field]
            if (
                not isinstance(path, str)
                or not 1 <= len(path) <= 32767
                or not path.isprintable()
                or not Path(path).is_absolute()
                or ".." in Path(path).parts
                or path.startswith(("//", "\\\\"))
                or ":" in path[2:]
            ):
                reject("path_denied")
        if Path(q["exe"]).name.casefold() != "ntopcl.exe":
            reject("engine_untrusted")
    else:
        if (
            not isinstance(q["origin"], str)
            or len(q["origin"]) > 512
            or type(q["allow_tailscale_http"]) is not bool
        ):
            reject("untrusted_transport")
        try:
            bridge._check_token(q["token"])
        except ValueError:
            reject("credential_required")
        try:
            bridge.validate_origin(
                q["origin"], allow_tailscale_http=q["allow_tailscale_http"]
            )
        except (ValueError, OSError):
            reject("untrusted_transport")


def key(q):
    return tuple(
        q[k] for k in ("session_id", "request_id", "profile_id", "profile_revision")
    )


def identity(q):
    if q["mode"] == "remote":
        return bridge._canonical_json_sha256(
            [q["origin"].rstrip("/"), q["allow_tailscale_http"]]
        )
    return digest([q["exe"], q["templates_dir"]])


def release_binding(store, rid):
    for k in tuple(store.bindings):
        if k[1] == rid:
            store.bindings.pop(k).private.clear()


def bind(store, q):
    if not store.hx or q["session_id"] != store.sid:
        reject("unsupported")
    if store.request(q["request_id"]):
        reject("request_conflict")
    store.service.ensure_idle()
    store.expire_previews()
    if any(k[1] == q["request_id"] for k in store.bindings):
        reject("request_conflict")
    if len(store.bindings) >= 16:
        reject("capacity")
    store.bindings[key(q)] = Binding(
        datetime.now(timezone.utc) + timedelta(seconds=45), q.copy()
    )
    return dict(bound=True)


def take_binding(store, job):
    args = job.record["args"]
    binding = store.bindings.pop(
        (store.sid, args["request_id"], args["profile_id"], args["profile_revision"]),
        None,
    )
    if binding and binding.expires > datetime.now(timezone.utc):
        return binding.private


def preview_info(value, plan_k):
    if (
        value.get("sample", {}).get("route") != "phase_v2"
        or not value["export_allowed"]
        or value["qc"].get("coverage") != "full_voxel"
        or value["qc"]["wall"].get("certified") is not True
        or value["stamp"]["source"].get("pick", {}).get("grid") == "screening"
    ):
        return None
    source = value["stamp"]["source"]
    return dict(
        source_sha256=value["stamp"]["source_sha256"],
        topology=value["topology"],
        revision=source["row_version"]
        if source["kind"] == "run"
        else source["pick"]["key"]["ref"]["revision"],
        plan_K=plan_k,
        include_implicit=value["implicit"]["requested"],
        plan_sha256=value["plan_sha256"],
        warning_sha256=value["warning_sha256"],
    )


def admission(store, rid, task, preview, recovery):
    if not store.hx:
        reject("unsupported")
    binding = next(
        (
            b
            for k, b in store.bindings.items()
            if k[:3] == (store.sid, rid, task["profile_id"])
        ),
        None,
    )
    if not binding or binding.private["mode"] != task["mode"]:
        reject("credential_required")
    q = binding.private
    info = dict(
        profile_revision=q["profile_revision"],
        identity=identity(q),
        generation=q["generation"],
    )
    if recovery:
        previous = recovery["accepted"]["ntop"]
        if previous["identity"] != info["identity"] or task["mode"] != "remote":
            reject("build_changed")
        return dict(
            info,
            plan=previous["plan"],
            checked=previous["checked"],
            original_request_id=recovery["request_id"],
            recovery_action=recovery["action"],
            remote_job_id=recovery["remote_job_id"],
        )
    if not preview[4]:
        reject("unsupported")
    info["plan"] = asdict(
        build.BuildPlan(
            **preview[4],
            **task["target"],
            profile_id=task["profile_id"],
            profile_revision=q["profile_revision"],
        )
    )
    if task["kind"] == "ntop_build":
        ticket = store.checks.get(task["check_id"])
        if (
            not ticket
            or ticket["preview_token"] != task["preview_token"]
            or ticket["binding"] != info
            or ticket["checked"]["mode"] != task["mode"]
            or ticket["checked"]["execution_sha256"] != task["execution_sha256"]
            or ticket["checked"].get("transfer_sha256")
            != task.get("confirmed_transfer_sha256")
        ):
            reject("build_changed")
        info.update(
            checked=ticket["checked"], expires_utc=ticket["expires"].isoformat()
        )
    return info


def verify_private(job, accepted, private):
    args, task = job["args"], accepted["task"]
    if not private or task["kind"] not in KINDS:
        reject("invalid")
    validate_binding(private)
    info = accepted["ntop"]
    if (
        job["route"] != "optimization.export_ntop"
        or args["desktop_study"] is not True
        or args["study_id"] is not None
        or args["ntop_action"] != task["kind"][5:]
        or accepted["job"]["request_id"] != args["request_id"]
        or task["profile_id"] != args["profile_id"]
        or private["mode"] != task["mode"]
        or key(private)
        != (
            accepted["session_id"],
            args["request_id"],
            task["profile_id"],
            info["profile_revision"],
        )
        or private["generation"] != info["generation"]
        or identity(private) != info["identity"]
    ):
        reject("build_changed")


def _export(plan, folder, cancel):
    """Stream the sealed Route 2 blocks with cancellation at each block."""
    from tm1.applications.optimization import ntop_mapping as nt

    nt._validate_seal(plan)
    folder.mkdir()
    names = nt._members(plan)
    records = []
    for name in names[:-2]:
        with (folder / name).open("xb") as out:
            for block in nt._blocks(plan, name):
                bridge.checkpoint(cancel)
                out.write(block)
        records.append(file_info(folder / name))
    if digest(records) != plan.mapping["content_sha256"]:
        reject("stale_source")
    created = (
        datetime.now(timezone.utc)
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )
    for name, data in zip(
        names[-2:], nt._documents(plan, records, created), strict=True
    ):
        bridge.checkpoint(cancel)
        with (folder / name).open("xb") as out:
            out.write(data)
    return hashlib.sha256(data).hexdigest()


def _snapshot(root, work, a, provenance, cancel):
    """Freeze the verified upload in place before the first POST."""
    prep = work / "preparation"
    with ExitStack() as stack:
        _pin_members(stack, root, _resolve_root_final_path(root), prep, ())
        files = [prep / "inputs.json", *(prep / "upload").iterdir()]
        for path in files:
            bridge.checkpoint(cancel)
            if not bridge._ordinary(path):
                reject("path_denied")
            with path.open("r+b") as stream:
                os.fsync(stream.fileno())
            path.chmod(stat.S_IREAD)
        members = stack.enter_context(pinned_tree(root, prep))
        if not any(
            m["name"] == "upload/provenance.json" and m["sha256"] == provenance
            for m in members
        ):
            reject("stale_source")
        write_once(
            work.parent / "snapshot.json",
            dict(
                job=a["job"],
                intent=a["intent"],
                files=members,
                accepted=dict(task=a["task"], ntop=a["ntop"]),
                provenance_sha256=provenance,
            ),
        )


def execute(root, folder, a, private, context, replan, stack):
    info, task = a["ntop"], a["task"]
    cancel = context.control.cancel_check
    plan = build.BuildPlan(**info["plan"])
    remote = task["mode"] == "remote"
    profile = (
        build.Remote(private["origin"], private["allow_tailscale_http"])
        if remote
        else build.Local(Path(private["exe"]), Path(private["templates_dir"]))
    )
    token = private.pop("token", "")
    rid = a["job"]["request_id"]

    def progress(phase):
        if phase not in PHASES:
            reject("invalid")
        if phase == "uploading":
            _snapshot(root, work, a, provenance, cancel)
        context.emit("progress", {"phase": phase})

    bridge.checkpoint(cancel)
    if "recovery_action" in info:
        return _recover_run(
            root, folder, a, profile, token, cancel, progress, stack, context
        )
    now = datetime.now(timezone.utc)
    if now >= datetime.fromisoformat(a["preview_expires_utc"]):
        reject("stale_source")
    if task["kind"] == "ntop_check":
        if a["archive"]:
            from .history_store import open_verified_archive_outputs
            from .study_security import check_hdf

            archive = dict(
                a["archive"],
                root=root,
                root_final_path=_resolve_root_final_path(root),
                revoke=lambda: None,
            )
            snapshot = dict(_archive=archive, job_id=a["preview"]["source"]["job_id"])
            result, _ = stack.enter_context(open_verified_archive_outputs(snapshot))
            check_hdf(result)
        return build.check_environment(
            plan,
            profile,
            work_dir=folder / "check",
            token=token,
            cancel=cancel,
            progress=progress,
        )
    if now >= datetime.fromisoformat(info["expires_utc"]):
        reject("build_changed")
    progress("revalidating")
    obj = replan()
    if obj.phase is None or preview_info(obj.preview, obj.phase.iterations) != {
        k: info["plan"][k]
        for k in (
            "source_sha256",
            "topology",
            "revision",
            "plan_K",
            "include_implicit",
            "plan_sha256",
            "warning_sha256",
        )
    }:
        reject("stale_source")
    out = folder / "out"
    out.mkdir()
    work = folder / "work"
    if remote:
        recovery = root / "v1" / "studies" / "_ntop" / rid
        private_folder(stack, root, recovery)
        work = recovery / "run"
    if shutil.disk_usage(folder).free < 3 * obj.preview["estimated_bytes"] + (
        160 << 20
    ):
        reject("disk_full")
    provenance = _export(obj, out / "bundle", cancel)
    context.export_sha256 = provenance
    return build.run_ntop_build(
        plan,
        profile,
        bundle_dir=out / "bundle",
        staging_dir=out,
        work_dir=work,
        expected_provenance_sha256=provenance,
        execution_sha256=task["execution_sha256"],
        request_id=rid,
        job_id=a["job"]["job_id"],
        confirmed_transfer_sha256=task.get("confirmed_transfer_sha256"),
        token=token,
        cancel=cancel,
        progress=progress,
    )


def audit_details(code, data):
    """Accept only a closed set of scalar audit facts at both process boundaries."""
    if not isinstance(data, dict):
        return {}
    if code == "probe_failed" and data.get("metric") in SCHEMA["NtopProbeMetric"].split("|"):
        if data == {"metric": "schema"}:
            return data
        keys = {"metric", "row_index"}
        counts = ["row_index"]
    elif code == "volume_failed" and data.get("condition") in SCHEMA["NtopVolumeCondition"].split("|"):
        counts = ["expected_count", "actual_count"] if data["condition"] == "count" else []
        keys = {"condition", *counts}
    else:
        return {}
    if any(type(data.get(k)) is not int or not 0 <= data[k] <= 2**53 - 1 for k in counts):
        return {}
    if set(data) == keys:
        return data
    values = {"observed", "limit"}
    if set(data) == keys | values and (not counts or code == "probe_failed") and all(
        (type(data[k]) is float and math.isfinite(data[k]))
        or (type(data[k]) is int and abs(data[k]) < 2**53)
        for k in values
    ):
        return data
    return {}


def failure(error, context):
    code = error.code if isinstance(error, build.BuildError) else "invalid"
    if isinstance(error, OSError):
        code = "disk_full" if error.errno == 28 else "io"
    if isinstance(error, ProtocolError):
        code = error.data["code"].removeprefix("study.")
    if isinstance(error, bridge.Cancelled) or (
        code == "invalid" and context is not None and context.control.cancel_check()
    ):
        code = "cancelled"
    if code == "cancelled":
        return dict(state="cancelled", outputs={}, summary={}, error=None)
    code = code if code in ERRORS else "output_invalid"
    details = audit_details(code, error.details) if isinstance(error, build.BuildError) else {}
    result = failed("failed", "study." + code, problem(code)["message_zh"], **details)
    if isinstance(error, build.BuildError) and error.remote_job_id:
        result["summary"]["remote_job_id"] = error.remote_job_id
    return result


def _checked(info, mode, value):
    plan = build.BuildPlan(**info["plan"])
    policy = build.load_policy()
    entry = build._select(plan, policy)
    if value["engine_version"] not in policy["ntop_versions"]:
        reject("engine_untrusted")
    expected = build._environment_result(
        plan, policy, entry, mode, value["engine_version"], info["identity"]
    )
    if mode == "local":
        # Only the trusted child has the pinned executable digest.
        validate(value["execution_sha256"], "H", "execution_sha256")
        expected["execution_sha256"] = value["execution_sha256"]
    if digest(expected) != digest(value):
        reject("build_changed")
    return plan, policy, entry


def _check_ticket(store, a, value):
    info, task = a["ntop"], a["task"]
    _checked(info, task["mode"], value)
    now = datetime.now(timezone.utc)
    expires = min(
        now + timedelta(minutes=5), datetime.fromisoformat(a["preview_expires_utc"])
    )
    if expires <= now or task["preview_token"] not in store.previews:
        reject("stale_source")
    check = str(uuid4())
    store.checks[check] = dict(
        expires=expires,
        binding=info,
        preview_token=task["preview_token"],
        checked=value,
    )
    return dict(
        type="ntop_check",
        value=dict(
            value,
            check_id=check,
            target=task["target"],
            expires_utc=expires.isoformat().replace("+00:00", "Z"),
        ),
    )


def audit_staged(store, r, a, value, provenance):
    """Verify the pinned bytes and repeat both numerical audits in the parent."""
    info, task = a["ntop"], a["task"]
    checked = info["checked"]
    plan, policy, entry = _checked(info, task["mode"], checked)
    out = store.folder(r) / "out"
    with pinned_tree(store.root, out):
        build.verify_tree(out, value)
        if (
            provenance != value["provenance_sha256"]
            or checked["execution_sha256"] != task["execution_sha256"]
        ):
            reject("stale_source")
        verified = bridge.verify_sealed_v2_bundle(
            out / "bundle", expected_provenance_sha256=provenance
        )
        mapping = verified["mapping"]
        build._validate_plan(mapping, plan, entry)
        audit = build.audit_build(
            mapping,
            plan.stage,
            out / "output.json",
            out / "probe_values.csv",
            t_shell_mm=plan.t_shell_mm,
        )
        receipt = read(out / "build_receipt.json", 1 << 20)
        tree = value["tree"]
        files = tree["bundle"]["files"]
        artifacts = tree["artifacts"]
        inputs = read(out / "inputs.json", 1 << 20)
        schema = dict(
            exit_code=0,
            template=entry["filename"],
            template_sha256=entry["sha256"],
            input_template=inputs,
        )
        expected, eta, boxes = bridge.derive_inputs(
            mapping,
            plan.stage,
            schema,
            entry["filename"],
            entry["sha256"],
            plan.t_shell_mm,
            0.05,
        )
        if digest(inputs) != digest(expected) or (
            out / "job_probes.csv"
        ).read_bytes() != bridge.probe_bytes_for(mapping):
            reject("evidence_invalid")
        upload = sorted([*files, artifacts[4]], key=lambda m: m["name"])
        limits = policy["limits"]
        if (
            sum(m["bytes"] for m in files) > limits["bundle_bytes"]
            or artifacts[0]["bytes"] > limits["model_bytes"]
            or artifacts[0]["sha256"] == entry["sha256"]
            or artifacts[2]["bytes"] > limits["output_json_bytes"]
            or sum(m["bytes"] for m in artifacts[1:]) + tree["receipt"]["bytes"]
            > limits["evidence_bytes"]
        ):
            reject("capacity")
        remote_id = None
        if task["mode"] == "remote":
            remote_id = value["remote_job_id"]
            bridge._job_path(remote_id)
            intent = store.get(
                store.base
                / "_ntop"
                / r["original_request_id"]
                / "run"
                / "remote_intent.json"
            )
            if (
                intent["job_id"] != remote_id
                or intent["state"] != "completed"
                or intent["request_id"] != r["original_request_id"]
                or intent["provenance_sha256"] != provenance
                or intent["inputs_sha256"] != artifacts[3]["sha256"]
                or intent["execution_sha256"] != checked["execution_sha256"]
                or intent["manifest_digest"]
                != bridge.request_digest(
                    upload, inputs, plan.stage, entry["filename"], entry["sha256"]
                )
                or intent["output_files"]
                != [dict(artifacts[0], name=entry["filename"]), *artifacts[1:3]]
            ):
                reject("evidence_invalid")
        summary = dict(
            format=build.FORMAT,
            request_id=r["original_request_id"],
            job_id=r["job"]["job_id"],
            remote_job_id=remote_id,
            plan_sha256=plan.plan_sha256,
            warning_sha256=plan.warning_sha256,
            provenance_sha256=provenance,
            content_sha256=value["content_sha256"],
            **checked,
            **audit,
        )
        if (
            set(tree) != {"format", "bundle", "artifacts", "receipt"}
            or tree["bundle"]
            != dict(
                format=mapping["format"],
                include_implicit=plan.include_implicit,
                files=files,
            )
            or digest(value)
            != digest(
                dict(
                    summary,
                    tree=tree,
                    receipt_sha256=value["receipt_sha256"],
                    tree_sha256=value["tree_sha256"],
                )
            )
        ):
            reject("evidence_invalid")
        from tm1.applications.ntop import probes

        expected_receipt = dict(
            summary,
            source_sha256=plan.source_sha256,
            revision=plan.revision,
            mapping_sha256=verified["mapping_sha256"],
            phase_plan_sha256=mapping["phase"]["phase_plan_sha256"],
            domain_mm=mapping["domain_mm"],
            t_shell_mm=plan.t_shell_mm,
            eta_mm=eta,
            port_boxes_mm=boxes,
            audit_version=policy["audit_version"],
            thresholds=dict(
                closure=bridge.MAX_CLOSURE,
                xyz_mm=probes.MAX_XYZ,
                phase_rad_exclusive=probes.MAX_PHASE,
                grad_rel=probes.MAX_GRAD,
                surface_frac=probes.MAX_SURFACE,
            ),
            volume_order=list(bridge.VOLUME_ORDER[plan.stage]),
            inputs_sha256=artifacts[3]["sha256"],
            upload_manifest=upload,
            bundle=tree["bundle"],
            artifacts=artifacts,
        )
        if digest(receipt) != digest(expected_receipt):
            reject("evidence_invalid")
        return dict(
            value, t_shell_mm=plan.t_shell_mm, warnings_zh=mapping["warnings_zh"]
        )


def _remote_intent(store, r):
    path = (
        store.base / "_ntop" / r["original_request_id"] / "run" / "remote_intent.json"
    )
    return store.get(path) if path.exists() else None


def resume_code(store, r):
    """Keep the local failure separate from the last confirmed remote state."""
    code = (r.get("error") or {}).get("code")
    ack = r.get("ack") or {}
    if r.get("resolution") or ack.get("outcome") == "published":
        return None
    if r["state"] == "publishing" or ack.get("outcome") == "unknown":
        return "publish_unknown"
    if r["mode"] != "remote" or code not in PENDING | {"disk_full", "io"}:
        return None
    intent = _remote_intent(store, r)
    if not intent or intent["state"] in ("cancelled", "failed"):
        return None
    if ack:
        return "download_pending" if (
            ack["outcome"] == "aborted" and intent["state"] == "completed"
            and intent["job_id"] and intent.get("output_files")
        ) else None
    if code in PENDING:
        return code
    if intent.get("output_files"):
        return "download_pending"
    if r.get("recovery_action") == "cancel" or r.get("cancel_requested"):
        return "cancel_unknown"
    return "remote_unreachable" if intent["job_id"] or r.get("remote_job_id") else "submit_unknown"


def track(store, r):
    origin = r["original_request_id"]
    if not is_id(origin):
        reject("evidence_invalid")
    if r.get("recovery_id"):
        return
    if (
        origin != r["job"]["request_id"]
        and store.request(origin).get("recovery_id") != r["job"]["request_id"]
    ):
        return
    if resume_code(store, r):
        store.ntop_pending.add(origin)
    else:
        store.ntop_pending.discard(origin)


def withdraw_record(store, r, *, save=None):
    """Restore the last attempt only if this reservation still owns the pointer."""
    rid = r["job"]["request_id"]
    original = r["original_request_id"]
    origin = store.request(original)
    if not origin or origin.get("recovery_id") != rid:
        return None
    prior_id = r["previous_request_id"]
    validate(prior_id, "ID", "previous_request_id")
    prior = origin if prior_id == original else store.request(prior_id)
    if (
        not prior
        or prior["original_request_id"] != original
        or not prior["settled"]
        or prior["kind"] != "ntop_build"
        or prior["profile_id"] != origin["profile_id"]
        or prior.get("resolution")
        or (prior.get("ack") or {}).get("outcome") in ("published", "unknown")
    ):
        reject("evidence_invalid")
    updated_origin = copy.deepcopy(origin)
    if prior_id == original:
        updated_origin.pop("recovery_id")
    else:
        updated_origin["recovery_id"] = prior_id
    (save or store.save)(updated_origin)
    return updated_origin if prior_id == original else prior


def withdraw(store, r, *, save=None):
    prior = withdraw_record(store, r, save=save)
    if prior is not None:
        track(store, prior)
    return prior


def prepare_interrupt(store, r):
    updated = copy.deepcopy(r)
    code = "not_ready"
    if updated["kind"] == "ntop_build" and updated["mode"] == "remote":
        intent = _remote_intent(store, updated)
        if intent:
            code = (
                "download_pending"
                if intent.get("output_files")
                else "cancel_unknown"
                if updated["cancel_requested"] or updated.get("recovery_action") == "cancel"
                else "remote_unreachable"
                if intent["job_id"] or updated.get("remote_job_id")
                else "submit_unknown"
            )
    updated.update(
        state="interrupted",
        settled=True,
        error=problem(code),
        seq=updated["seq"] + 1,
        actions=[],
    )
    return updated


def interrupt(store, r):
    updated = prepare_interrupt(store, r)
    r.clear()
    r.update(updated)
    if r["kind"] == "ntop_build":
        track(store, r)


def verified_result(store, r, data):
    folder = store.folder(r)
    a = store.get(folder / "accepted.json")
    value = store.get(folder / "projection.json")
    if (
        digest(a) != r["accepted_sha256"]
        or a["job"] != r["job"]
        or a["software"] != store.software
        or digest(value) != data["summary"]["projection"]
    ):
        reject("evidence_invalid")
    if r["kind"] == "ntop_check":
        return _check_ticket(store, a, value)
    return audit_staged(store, r, a, value, data["summary"]["export_sha256"])


def prepare_finish(store, r, data, recovered, verified=None):
    """Validate and prepare the next notebook record without mutating disk or indexes."""
    updated = copy.deepcopy(r)
    rid = updated["job"]["request_id"]
    state = data["state"]
    raw_code = (data.get("error") or {}).get("code", "")
    code = (
        "capacity"
        if raw_code in ("history.cpu_unavailable", "history.capacity")
        else raw_code.removeprefix("study.")
    )
    not_handed_off = (data.get("summary") or {}).get("not_handed_off") is True
    should_withdraw = "previous_request_id" in updated and (
        not_handed_off or code == "worker.child_start_failed"
    )
    if state == "interrupted" or code.startswith("worker."):
        return prepare_interrupt(store, updated), should_withdraw
    updated.update(state=state, settled=True, actions=[], seq=updated["seq"] + 1)
    if updated["cancel_requested"] and state == "completed":
        if updated["kind"] == "ntop_build" and updated["mode"] == "remote":
            state, code = "failed", "save_cancelled"
        else:
            state = "cancelled"
        updated["state"] = state
    if state == "cancelled" and updated["kind"] == "ntop_build" and updated["mode"] == "remote":
        intent = _remote_intent(store, updated)
        if intent and intent.get("output_files"):
            state, code = "failed", "save_cancelled"
            updated["state"] = state
        elif updated["original_request_id"] != rid and (
            not intent or intent["state"] != "cancelled"
        ):
            # Stopping a lookup does not prove that the original job stopped.
            state, code = "failed", "cancel_unknown"
            updated["state"] = state
    if state == "failed":
        remote_id = (data.get("summary") or {}).get("remote_job_id")
        if remote_id and code in ("disk_full", "io") and updated["mode"] == "remote":
            bridge._job_path(remote_id)
            updated["remote_job_id"] = remote_id
        updated["error"] = problem(
            code if code in ERRORS or code == "evidence_invalid" else "internal"
        )
        details = audit_details(code, (data.get("error") or {}).get("details"))
        if details:
            updated["error"]["details"] = details
    elif state == "completed":
        if updated["kind"] == "ntop_check":
            if recovered or updated["session_id"] != store.sid:
                return prepare_interrupt(store, updated), should_withdraw
            updated["result"] = verified_result(store, updated, data)
        else:
            staged = verified.result() if verified else verified_result(store, updated, data)
            updated.update(
                state="publishing",
                settled=False,
                staged=staged,
                progress=dict(phase="publishing"),
            )
    elif state != "cancelled":
        reject("evidence_invalid")
    return updated, should_withdraw


def finish(store, r, data, recovered, verified=None):
    updated, should_withdraw = prepare_finish(store, r, data, recovered, verified)
    if should_withdraw:
        withdraw(store, updated)
    r.clear()
    r.update(updated)
    release_binding(store, r["job"]["request_id"])
    if r["kind"] == "ntop_build":
        track(store, r)


def ack(store, q):
    r = store.by_job(q["job"])
    if r["kind"] != "ntop_build":
        reject("invalid")
    if r.get("ack") == q:
        return store.snapshot(r)
    staged = r.get("staged")
    success = q["outcome"] == "published"
    if (
        not staged
        or r["state"] != "publishing"
        or r["job"] != store.active
        or any(q[k] != staged[k] for k in ("plan_sha256", "execution_sha256"))
        or any(q[k] != (staged[k] if success else None) for k in DIGESTS)
    ):
        reject("stale_source")
    r["build_proof"] = {k: staged[k] for k in DIGESTS}
    r.update(
        ack=q,
        state="completed" if success else "failed",
        settled=True,
        seq=r["seq"] + 1,
        error=None
        if success
        else problem("publish_unknown" if q["outcome"] == "unknown" else "io"),
    )
    r.pop("staged")
    store.save(r)
    store.active = None
    try:
        track(store, r)
    except Exception as error:
        from .study_store import _is_transient_io

        if not _is_transient_io(error):
            raise
        store.ntop_index_pending.add(r["job"]["request_id"])
    return store.snapshot(r)


def recover(store, request):
    from .study_store import _is_transient_io

    store.retry_deferred()
    if store.pending:
        store.reconcile()
    rid = request["request_id"]
    if rid in store.pending or rid in store.ntop_index_pending:
        reject("io")
    try:
        origin = store.request(rid)
    except Exception as error:
        if _is_transient_io(error):
            reject("io")
        raise
    if (
        not origin
        or origin["kind"] != "ntop_build"
        or origin["original_request_id"] != rid
    ):
        reject("not_found")
    current = origin
    if "recovery_id" in origin:
        validate(origin["recovery_id"], "ID", "recovery_id")
        if origin["recovery_id"] in store.pending or origin["recovery_id"] in store.ntop_index_pending:
            reject("io")
        try:
            current = store.request(origin["recovery_id"])
        except Exception as error:
            if _is_transient_io(error):
                reject("io")
            raise
        if not current or current["original_request_id"] != rid:
            reject("evidence_invalid")
    if current["job"]["request_id"] in store.ntop_index_pending:
        reject("io")
    try:
        resume = resume_code(store, current)
    except Exception as error:
        if _is_transient_io(error):
            reject("io")
        raise
    code = resume or (current.get("error") or {}).get("code")
    action = request["action"]
    if (
        action == "reconcile"
        and code == "publish_unknown"
        and not current.get("resolution")
    ):
        try:
            resolution = store.get(
                store.base / "_exports" / current["job"]["request_id"] / "resolution.json"
            )
        except Exception as error:
            if _is_transient_io(error):
                reject("io")
            raise
        if resolution != dict(
            ack_sha256=digest(current["ack"]),
            job=current["job"],
            tree_sha256=current["build_proof"]["tree_sha256"],
        ):
            reject("evidence_invalid")
        current["resolution"] = resolution
        try:
            store.save(current)
        except Exception as error:
            if _is_transient_io(error):
                reject("io")
            raise
        store.ntop_pending.discard(rid)
    if action in ("inspect", "reconcile"):
        return dict(
            request_id=rid,
            profile_id=origin["profile_id"],
            mode=origin["mode"],
            state="completed" if current.get("resolution") else current["state"],
            code=None if current.get("resolution") else code,
            job=current["job"],
            pending=rid in store.ntop_pending,
            ack=current.get("ack"),
        )
    if (
        not current["settled"]
        or (current.get("ack") and (
            current["ack"]["outcome"] != "aborted" or action != "fetch"
        ))
        or origin["mode"] != "remote"
        or rid not in store.ntop_pending
        or resume not in PENDING - {"publish_unknown"}
    ):
        reject("action_unsupported")
    try:
        snapshot = store.get(store.base / "_ntop" / rid / "snapshot.json")
    except Exception as error:
        if _is_transient_io(error):
            reject("io")
        raise
    if (
        snapshot["job"] != origin["job"]
        or snapshot["intent"] != origin["intent"]
        or digest(snapshot["accepted"]) != origin["ticket_sha256"]
    ):
        reject("evidence_invalid")
    recovery_id = request.get("recovery_id", rid)
    if recovery_id == rid:
        reject("invalid")
    return store.submit(
        dict(
            v=1, op="submit", request_id=recovery_id, task=snapshot["accepted"]["task"]
        ),
        recovery=dict(request, accepted=snapshot["accepted"],
                      previous_request_id=current["job"]["request_id"],
                      remote_job_id=current.get("remote_job_id")),
    )


def _recover_run(root, folder, a, profile, token, cancel, progress, stack, context):
    """Query or fetch the original job. This path cannot submit a job."""
    progress("reconciling")
    info = a["ntop"]
    rid = info["original_request_id"]
    checked = info["checked"]
    plan, policy, entry = _checked(info, "remote", checked)
    private = root / "v1" / "studies" / "_ntop" / rid
    run = private / "run"
    final = _resolve_root_final_path(root)
    _pin_members(stack, root, final, private, ("snapshot.json",))
    snapshot = read(private / "snapshot.json")
    _pin_members(stack, root, final, run, ())
    with ExitStack() as pins:
        _pin_members(pins, root, final, run, ("remote_intent.json",))
        intent = read(run / "remote_intent.json")
    prep = run / "preparation"
    stack.enter_context(pinned_tree(root, prep, snapshot["files"]))
    inputs = read(prep / "inputs.json", 1 << 20)
    manifest = bridge.collect_manifest(prep / "upload")
    expected = bridge.request_digest(
        manifest, inputs, plan.stage, entry["filename"], entry["sha256"]
    )
    if (
        snapshot["job"]["request_id"] != rid
        or snapshot["accepted"]["task"] != a["task"]
        or snapshot["accepted"]["ntop"]["plan"] != info["plan"]
        or intent["manifest_digest"] != expected
        or intent["request_id"] != rid
        or intent["execution_sha256"] != checked["execution_sha256"]
        or intent["provenance_sha256"] != snapshot["provenance_sha256"]
        or intent["inputs_sha256"] != bridge._sha256_file(prep / "inputs.json")
        or intent["template_sha256"] != entry["sha256"]
    ):
        reject("stale_source")
    revoke = info["recovery_action"] == "cancel"
    job_id = intent["job_id"] or info.get("remote_job_id")
    opts = build._remote_options(profile, token)
    unknown = (
        "cancel_unknown"
        if revoke
        else "download_pending"
        if intent.get("output_files")
        else "remote_unreachable"
        if job_id
        else "submit_unknown"
    )
    with build._errors(unknown):
        if not job_id:
            job = bridge.remote_lookup(
                profile.origin, rid, revoke=revoke, cancel=cancel, timeout_s=5, **opts
            )
            if (
                job.get("request_id") != rid
                or job.get("protocol") != bridge.PROTOCOL_VERSION
            ):
                raise build.BuildError(unknown)
            if (
                revoke
                and job.get("state") == "cancelled"
                and job.get("job_id") == ""
                and not job.get("manifest_digest")
            ):
                build.persist_intent(run, dict(intent, state="cancelled"))
                raise build.BuildError("cancelled")
            if job.get("manifest_digest") != expected:
                raise build.BuildError(unknown)
        else:
            job = bridge.remote_status(
                profile.origin, job_id, cancel=cancel, timeout_s=5, **opts
            )
        job_id = build._bind_job(job, checked, rid, expected, job_id)
        if intent.get("output_files") and job["state"] != "completed":
            raise build.BuildError("download_pending")
        intent.update(job_id=job_id, state=job["state"])
        build.persist_intent(run, intent)
        if job["state"] == "cancelled":
            raise build.BuildError("cancelled")
        if job["state"] in ("queued", "running"):
            if revoke:

                def bind_job(row, known):
                    return build._bind_job(row, checked, rid, expected, known)

                try:
                    build._stop_remote(profile, opts, job_id, bind_job, "cancelled")
                except build.BuildError as exc:
                    if exc.code == "cancelled":
                        build.persist_intent(run, dict(intent, state="cancelled"))
                    raise
            raise build.BuildError("remote_unreachable")
        if job["state"] == "interrupted":
            raise build.BuildError("cancel_unknown" if revoke else "remote_unreachable")
        members = build._validate_files(job, checked, policy["limits"])
        if intent.get("output_files", members) != members:
            raise build.BuildError("download_pending")
        intent.update(output_files=members)
        build.persist_intent(run, intent)
    if revoke:
        raise build.BuildError("save_cancelled")
    out = folder / "out"
    bundle = out / "bundle"
    bundle.mkdir(parents=True)
    work = folder / "recovery"
    outputs = work / "outputs"
    outputs.mkdir(parents=True)
    with build._errors("stale_source"):
        for member in manifest:
            name = member["name"]
            if name not in bridge._V2_IMPLICIT_NAMES and name != "job_probes.csv":
                reject("path_denied")
            if name != "job_probes.csv":
                build._copy(prep / "upload" / name, bundle / name, member, cancel)
        mapping = read(bundle / "ntop_mapping.json")
        schema = dict(
            exit_code=0,
            template=entry["filename"],
            template_sha256=entry["sha256"],
            input_template=inputs,
        )
        _, eta, boxes = bridge.derive_inputs(
            mapping,
            plan.stage,
            schema,
            entry["filename"],
            entry["sha256"],
            plan.t_shell_mm,
            0.05,
        )
        receipt = dict(
            protocol=bridge.PROTOCOL_VERSION,
            template=entry["filename"],
            template_sha256=entry["sha256"],
            required_outputs=bridge._required_outputs_for_stage(
                plan.stage, entry["filename"]
            ),
            stage=plan.stage,
            save_notebook=True,
            topology=plan.topology,
            t_shell_mm=plan.t_shell_mm,
            mapping_sha256=bridge._sha256_file(bundle / "ntop_mapping.json"),
            domain_mm=mapping["domain_mm"],
            probe_count=len(mapping["formula"]["probes"]),
            phase_plan_sha256=mapping["phase"]["phase_plan_sha256"],
            provenance_sha256=intent["provenance_sha256"],
            inputs_sha256=intent["inputs_sha256"],
            inputs_json=str(prep / "inputs.json"),
            upload_dir=str(prep / "upload"),
            upload_manifest=manifest,
            bundle_dir=str(bundle),
            eta_mm=eta,
            port_boxes_mm=boxes,
        )
        prepared = bridge.verify_preparation(
            receipt,
            expected_provenance_sha256=intent["provenance_sha256"],
            cancel=cancel,
        )
        build._validate_plan(prepared["mapping"], plan, entry)
    context.export_sha256 = intent["provenance_sha256"]
    progress("downloading")
    try:
        with build._errors("download_pending"):
            for member in members:
                bridge.fetch_verified_file(
                    profile.origin,
                    job_id,
                    member,
                    outputs / member["name"],
                    max_bytes=member["bytes"],
                    cancel=cancel,
                    **opts,
                )
    except build.BuildError as exc:
        if exc.code == "cancelled":
            raise build.BuildError("save_cancelled") from None
        raise
    if digest(read(outputs / "output.json", 1 << 20)) != digest(job["output_json"]):
        reject("output_invalid")
    return build._seal(
        plan,
        checked,
        receipt,
        prepared,
        policy,
        rid,
        a["job"]["job_id"],
        job_id,
        members,
        work,
        out,
        cancel,
        progress,
    )
