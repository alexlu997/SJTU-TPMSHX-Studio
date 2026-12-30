"""Pass a trusted profile once. The disposable process owns all engine and bridge calls."""

import asyncio
from contextlib import ExitStack, suppress
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from uuid import UUID

from .protocol import Rejected, encode

COMMAND = (sys.executable, "-B", "-X", "utf8", "-m", "tm1.mcp.ntop_runner")


class Host:
    def __init__(self, args, token, workspace):
        from tm1.applications.worker.study_security import digest
        from .workspace import local

        self.mode = args.ntop_mode
        self.approvals = None
        self.profile = {}
        self.identity = ""
        self.token = ""
        if self.mode == "none":
            return
        if args.ntop_approval_mode == "file":
            directory = local(args.ntop_approval_dir)
            if (
                not directory.is_dir()
                or directory.is_relative_to(workspace.root)
                or workspace.root.is_relative_to(directory)
                or any(
                    directory.is_relative_to(d) or d.is_relative_to(directory)
                    for d in (*workspace.reads.values(), *workspace.exports.values())
                )
            ):
                raise Rejected("path_denied")
            self.approvals = directory
        if self.mode == "remote":
            if not args.ntop_origin or args.ntop_exe or args.ntop_templates:
                raise Rejected("invalid")
            self.profile = dict(
                origin=args.ntop_origin.rstrip("/"), allow_tailscale_http=args.ntop_allow_tailscale_http
            )
            self.token = token
        else:
            if args.ntop_origin or args.ntop_allow_tailscale_http:
                raise Rejected("invalid")
            self.profile = dict(exe=str(local(args.ntop_exe)), templates_dir=str(local(args.ntop_templates)))
        self.identity = digest(list(self.profile.values()))
        self.profile_id = str(UUID(self.identity[:32], version=4))

    def approval(self, rid, action, fingerprint, deadline=None):
        from tm1.applications.worker.history_store import _pin_members, _resolve_root_final_path
        from tm1.applications.worker.study_security import read
        from .workspace import local

        if self.approvals is None:
            raise Rejected("approval_required")
        try:
            with ExitStack() as pins:
                directory = local(self.approvals)
                leaf = rid + ".json"
                _pin_members(pins, directory, _resolve_root_final_path(directory), directory, (leaf,))
                record = read(directory / leaf, 4096)
            now = datetime.now(timezone.utc)
            issued = datetime.fromisoformat(record["issued_utc"])
            end = datetime.fromisoformat(record["expires_utc"])
            if (
                record["request_id"] == rid
                and record["action"] == action
                and record["approval_sha256"] == fingerprint
                and issued <= now < end
                and (end - issued).total_seconds() <= 300
            ):
                if deadline:
                    end = min(end, datetime.fromisoformat(deadline))
                return end.astimezone(timezone.utc).isoformat()
        except (OSError, ValueError, KeyError, TypeError):
            pass
        raise Rejected("approval_required")

    async def execute(self, payload, env, outer):
        from tm1.applications.worker.control import WindowsJob, worker_env
        from .workspace import INSTALL

        group = WindowsJob(kill_on_close=True) if os.name == "nt" else None
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *COMMAND,
                cwd=INSTALL,
                env=worker_env(env),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                close_fds=True,
                start_new_session=os.name != "nt",
            )
            if group:
                # Keep this runner in the host job. The nested job permits a
                # local cancellation without closing the Worker transport.
                outer.assign(proc.pid)
                group.assign(proc.pid)
            request = dict(payload, profile=self.profile, token=self.token, mode=self.mode)
            raw, _ = await proc.communicate(encode(request))
            if proc.returncode or len(raw) > 128 << 10:
                raise Rejected("output_invalid")
            result = json.loads(raw)
            if "failure" in result:
                raise Rejected(result["failure"])
            return result
        finally:
            if group:
                group.close()
            if proc is not None and proc.returncode is None:
                with suppress(ProcessLookupError):
                    if os.name == "nt":
                        proc.kill()
                    else:
                        import signal

                        os.killpg(proc.pid, signal.SIGKILL)
                await proc.wait()


def _check(build, bridge, plan, profile, token, bundle, folder, provenance):
    policy = build.load_policy()
    entry = build._select(plan, policy)
    with build._checked(plan, profile, policy, token, folder, None) as (checked, schema, _):
        receipt = bridge.prepare_remote_job(
            bundle_dir=bundle,
            stage=plan.stage,
            run_dir=folder / "preparation",
            schema_doc=schema,
            t_shell_mm=plan.t_shell_mm,
            expected_template_sha256=entry["sha256"],
            expected_provenance_sha256=provenance,
            persist_receipt=False,
        )
        prepared = bridge.verify_preparation(
            receipt, expected_provenance_sha256=provenance, schema_doc=schema
        )
        build._validate_plan(prepared["mapping"], plan, entry)
        upload = bridge.request_digest(
            receipt["upload_manifest"], prepared["inputs"], plan.stage, entry["filename"], entry["sha256"]
        )
        return dict(checked=checked, upload_sha256=upload)


def _execute(data):
    from tm1.applications.ntop import bridge, build
    from tm1.applications.worker import ntop_build
    from tm1.applications.worker.study_security import private_folder, read
    from .workspace import atomic

    profile = data.pop("profile")
    remote = data["mode"] == "remote"
    token = data.pop("token")
    profile = build.Remote(**profile) if remote else build.Local(**{k: Path(v) for k, v in profile.items()})
    root = Path(data["root"])
    folder = root / data["job_id"]
    info = data["info"]
    plan = build.BuildPlan(**info["plan"])
    action = data["action"]
    end = datetime.fromisoformat(data["expires_utc"])

    def authorize():
        if datetime.now(timezone.utc) >= end:
            raise build.BuildError("stale_source")

    with ExitStack() as stack:
        private_folder(stack, root, folder)
        authorize()
        if action == "check":
            return _check(
                build, bridge, plan, profile, token, Path(data["bundle"]), folder, data["provenance"]
            )
        args = dict(
            job=dict(job_id=data["job_id"], request_id=data["request_id"]),
            task=dict(mode=data["mode"], execution_sha256=info["checked"]["execution_sha256"]),
            ntop=info,
            intent=dict(upload_sha256=info["upload_sha256"]),
        )
        if action in ("cancel", "fetch"):
            if not remote:
                raise build.BuildError("invalid")
            info.update(recovery_action=action, original_request_id=data["original_request_id"])
            private = root / "v1" / "studies" / "_ntop" / info["original_request_id"]
            intent = read(private / "run" / "remote_intent.json")
            if intent["manifest_digest"] != info["upload_sha256"]:
                raise build.BuildError("stale_source")
            try:
                result = ntop_build._recover_run(
                    root,
                    folder,
                    args,
                    profile,
                    token,
                    lambda: False,
                    lambda phase: None,
                    stack,
                    SimpleNamespace(),
                )
            except build.BuildError as exc:
                if action == "cancel" and exc.code == "cancelled":
                    return dict(delivery_state="cancelled")
                raise
        else:
            work = folder / "work"
            if remote:
                private = root / "v1" / "studies" / "_ntop" / data["request_id"]
                private_folder(stack, root, private)
                work = private / "run"

            def progress(phase):
                if phase == "uploading":
                    prep = work / "preparation"
                    checked = info["checked"]
                    actual = bridge.request_digest(
                        bridge.collect_manifest(prep / "upload"),
                        read(prep / "inputs.json", 1 << 20),
                        plan.stage,
                        checked["template"],
                        checked["template_sha256"],
                    )
                    if actual != info["upload_sha256"]:
                        raise build.BuildError("stale_source")
                    ntop_build._snapshot(root, work, args, data["provenance"], None)
                    authorize()
                elif phase in ("checking", "packing", "revalidating") or (phase == "modeling" and not remote):
                    authorize()

            result = build.run_ntop_build(
                plan,
                profile,
                bundle_dir=Path(data["bundle"]),
                staging_dir=folder / "out",
                work_dir=work,
                expected_provenance_sha256=data["provenance"],
                execution_sha256=args["task"]["execution_sha256"],
                confirmed_transfer_sha256=info["checked"].get("transfer_sha256"),
                **args["job"],
                token=token,
                progress=progress,
            )
        build.verify_tree(folder / "out", result)
        atomic(folder / "verified.json", result)
        return {k: result[k] for k in ntop_build.DIGESTS} | dict(delivery_state="verified")


def main():
    from .stdio_guard import private_pipes, write_all

    reader, writer = private_pipes()
    from tm1.applications.worker.ntop_build import ERRORS

    try:
        result = _execute(json.loads(reader.readall()))
    except Exception as exc:
        code = getattr(exc, "code", None)
        result = dict(failure=code if code in ERRORS else "output_invalid")
    write_all(writer, encode(result))


if __name__ == "__main__":
    main()
