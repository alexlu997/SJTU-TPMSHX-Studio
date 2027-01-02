"""Own the root lock, freeze output manifests, and account for local storage."""

from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
import shutil
import stat
from uuid import uuid4

from tm1.applications.worker.history_store import (
    _ensure_local_subtree,
    _pin_members,
    _resolve_root_final_path,
)
from tm1.applications.worker.study_protocol import is_id
from tm1.applications.worker.study_security import (
    _is_reserved_windows_name,
    digest,
    pinned_tree,
    read,
)
from tm1.file_io.output_lock import hold_lock

from .protocol import Rejected, encode
from .schemas import LIMITS

INSTALL = Path(__file__).resolve().parents[3]
DIRECTORIES = ("jobs", "runs", "studies", "bundles", "ntop", "tmp", "exports")
ACTIVE = {"accepted", "running", "pause_requested", "cancel_requested"}


def utc(seconds=0):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


def atomic(path, data):
    stage = path.with_name(f".{uuid4().hex}.tmp")
    try:
        with stage.open("xb") as stream:
            stream.write(encode(data))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(stage, path)
    finally:
        stage.unlink(missing_ok=True)


def local(raw):
    path = Path(raw)
    if (
        not path.is_absolute()
        or str(raw).startswith(("\\", "//"))
        or any(p in ("..", ".") or _is_reserved_windows_name(p) or ":" in p for p in path.parts[1:])
    ):
        raise Rejected("path_denied")
    if os.name == "nt":
        import ctypes

        if ctypes.windll.kernel32.GetDriveTypeW(path.anchor) not in (2, 3, 6):
            raise Rejected("path_denied")
    _ensure_local_subtree(Path(path.anchor), path, allow_missing_tail=True)
    return path


def _check_root(path):
    resolved = path.resolve()
    if resolved.is_relative_to(INSTALL) or INSTALL.is_relative_to(resolved):
        raise Rejected("path_denied")
    for parent in (resolved, *resolved.parents):
        if any((parent / tag).exists() for tag in ("worker.lock", "v1/runs", ".git", "src/tm1")):
            raise Rejected("path_denied")


def sizes(path, *, live=False):
    total = 0
    for child in path.iterdir():
        try:
            info = child.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 1024:
                raise Rejected("path_denied")
            if stat.S_ISDIR(info.st_mode):
                total += sizes(child, live=live)
            elif stat.S_ISREG(info.st_mode) and (
                info.st_nlink == 1 or live and child.suffix in (".h5", ".pyd", ".so", ".dylib")
            ):
                if child.suffix == ".log" and info.st_size > 8 << 20:
                    raise Rejected("capacity")
                total += info.st_size
            else:
                raise Rejected("path_denied")
        except FileNotFoundError:
            if not live:
                raise
    return total


def detach_snapshots(folder, parent_manifest=None):
    """Materialize the standalone optimizer's shared files before publication.

    A resumed study can link the same relative file in its pinned parent.
    Verify the link count and identity before detaching the new output.
    """
    groups = {}
    for parent, dirs, files in folder.walk():
        for name in dirs + files:
            path = parent / name
            _ensure_local_subtree(folder, path)
            info = path.lstat()
            if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
                groups.setdefault((info.st_dev, info.st_ino), []).append(path)
    for paths in groups.values():
        shared = False
        if parent_manifest and paths[0].stat().st_nlink == len(paths) + 1:
            original, members = parent_manifest
            for p in paths:
                relative = p.relative_to(folder)
                if relative.as_posix() in members and (original / relative).samefile(p):
                    shared = True
                    break
        if any(
            p.suffix not in (".h5", ".pyd", ".so", ".dylib") or p.stat().st_nlink != len(paths) + shared
            for p in paths
        ):
            raise Rejected("path_denied")
        for path in paths[0 if shared else 1 :]:
            stage = path.with_name(f".{uuid4().hex}.tmp")
            try:
                with path.open("rb") as src, stage.open("xb") as dst:
                    shutil.copyfileobj(src, dst)
                    dst.flush()
                    os.fsync(dst.fileno())
                os.replace(stage, path)
            finally:
                stage.unlink(missing_ok=True)


def _manifest(files):
    def role(name):
        return {
            "results.h5": "result",
            "metrics.json": "metrics",
            "checkpoint.h5": "checkpoint",
            "optimization.json": "study",
            "case.yaml": "case",
            "provenance.json": "provenance",
            "result.vtr": "paraview",
        }.get(name, "member")

    return sorted(
        [dict(role=role(f["name"]), **f) for f in files], key=lambda row: (row["role"], row["name"])
    )


class Workspace:
    def __init__(self, root, reads=(), exports=()):
        self.root = local(root)
        _check_root(self.root)
        self.reads, self.exports = {}, {}
        self.records, self.requests = {}, {}
        self.stack = ExitStack()
        self.worker = self.root / "jobs" / "worker"
        self.limits = LIMITS.copy()
        seen = set()
        for values, table in ((reads, self.reads), (exports, self.exports)):
            for pair in values:
                alias, _, raw = pair.partition("=")
                directory = local(raw)
                _check_root(directory)
                if (
                    not re.fullmatch("[A-Za-z][A-Za-z0-9_-]{0,31}", alias)
                    or alias.lower() in seen
                    or not directory.is_dir()
                    or directory.is_relative_to(self.root)
                    or self.root.is_relative_to(directory)
                ):
                    raise Rejected("path_denied")
                seen.add(alias.lower())
                table[alias] = directory

    def __enter__(self):
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            local(self.root)
            marker = self.root / "mcp.json"
            names = {p.name for p in self.root.iterdir()}
            if names - {*DIRECTORIES, "mcp.lock", "mcp.json"} or (names and not marker.exists()):
                raise Rejected("path_denied")
            sizes(self.root, live=True)
            self.stack.enter_context(hold_lock(self.root / "mcp.lock"))
            final = _resolve_root_final_path(self.root)
            for name in DIRECTORIES:
                path = self.root / name
                path.mkdir(exist_ok=True)
                _pin_members(self.stack, self.root, final, path, ())
            for directory in (*self.reads.values(), *self.exports.values()):
                _pin_members(self.stack, directory, _resolve_root_final_path(directory), directory, ())
            self.worker.mkdir(exist_ok=True)
            _pin_members(self.stack, self.root, final, self.worker, ())
            private = self.root / "ntop" / "v1" / "studies" / "_ntop"
            private.mkdir(parents=True, exist_ok=True)
            _pin_members(self.stack, self.root, final, private, ())
            if not marker.exists():
                atomic(marker, dict(format="tm1.mcp/1", workspace=str(uuid4())))
            meta = read(marker)
            if meta["format"] != "tm1.mcp/1" or not is_id(meta["workspace"]):
                raise Rejected("path_denied")
            self.identity = meta["workspace"]
            for path in (self.root / "jobs").glob("*.json"):
                item = read(path)
                if (
                    not is_id(item["job_id"])
                    or not is_id(item["request_id"])
                    or item["job_id"] != path.stem
                    or item["area"] not in DIRECTORIES[1:]
                    or item["request_id"] in self.requests
                ):
                    raise Rejected("evidence_invalid")
                self.register(item)
            for item in self.records.values():
                if item["state"] in ACTIVE:
                    self.detach(item)
                    self.finish_interrupted(item)
            for item in self.records.values():
                if item["state"] in ("completed", "publish_unknown") and "original_request_id" in item:
                    self.resolve_original(item)
            sizes(self.root)
            return self
        except BaseException:
            self.stack.close()
            raise

    def __exit__(self, *args):
        self.stack.close()

    def register(self, job):
        self.records[job["job_id"]] = job
        self.requests[job["request_id"]] = job

    def save(self, job):
        atomic(self.root / "jobs" / (job["job_id"] + ".json"), job)

    def folder(self, job):
        return self.root / job["area"] / job["job_id"]

    def detach(self, job):
        if job["area"] != "studies":
            return
        parent = self.records.get(job.get("parent", {}).get("job_id"))
        prior = (self.folder(parent), {f["name"] for f in parent["manifest"]}) if parent else None
        detach_snapshots(self.folder(job), prior)
        for staged in (self.root / "studies").glob(".staging_" + job["job_id"] + "_*"):
            detach_snapshots(staged, prior)

    def private(self, rid):
        if not is_id(rid):
            raise Rejected("not_found")
        return self.root / "ntop" / "v1" / "studies" / "_ntop" / rid

    def intent(self, job):
        return self.private(job["request_id"]) / "run" / "remote_intent.json"

    def change(self, job, state, **fields):
        job.update(state=state, **fields)
        if state not in ACTIVE:
            job.update(supported_actions=[], ended_utc=utc())
        self.event(job, "state", state=state)
        self.save(job)

    def finish_interrupted(self, job):
        if self.verified_delivery(job):
            return
        pending = job["kind"] == "tm1_ntop_build" and self.intent(job).is_file()
        state = "pending_remote" if pending else "interrupted"
        if job.get("frozen_sha256") and job["state"] != "cancel_requested":
            job["recover_prefix"] = True
        if pending:
            job["summary"] = dict(recovery_id=job["request_id"], delivery_state="unverified")
        self.change(job, state, error=dict(code=state))

    def recover_adjoint(self, job):
        """Seal only the last committed prefix after loss of the MCP host or child."""
        from tm1.applications.optimization import adjoint_study as study
        from tm1.applications.optimization.adjoint_design import _reclaim_abandoned_stages
        from tm1.applications.worker.study_security import publish_document
        from .routes import adjoint_task

        out = self.folder(job)
        with hold_lock(self.root / "tmp" / (job["job_id"] + ".lock")):
            _reclaim_abandoned_stages(out)
            with pinned_tree(self.root, out):
                frozen = read(out / study.INPUT)
                if (digest(frozen) != job["frozen_sha256"]
                        or frozen["original"] != adjoint_task(job["original"])):
                    raise Rejected("evidence_invalid")
                report = study._report(out, frozen, state="paused", termination="paused", reason="interrupted")
            seq = len(report["history"]) + 1
            for path in (out / "official", out / "trace" / f"step_{seq:04d}.json",
                         out / "trace" / f"checkpoint_{seq:04d}.json"):
                if path.exists():
                    path.rename(self.root / "tmp" / f"uncommitted-{uuid4()}")
            publish_document(out / study.REPORT, report, staging=out.parent)
            self.capacity(job=job)

    def delivery(self, job):
        from tm1.applications.ntop import build

        folder = self.folder(job)
        final = _resolve_root_final_path(self.root)
        with ExitStack() as stack:
            _pin_members(stack, self.root, final, folder, ("verified.json",))
            _pin_members(stack, self.root, final, folder / "out", ("build_receipt.json",))
            result = read(folder / "verified.json")
            receipt = read(folder / "out" / "build_receipt.json")
            if (
                result["request_id"] != job.get("original_request_id", job["request_id"])
                or result["job_id"] != job["job_id"]
                or result["execution_sha256"] != job["ntop"]["checked"]["execution_sha256"]
                or any(
                    receipt[k] != v
                    for k, v in result.items()
                    if k not in {"receipt_sha256", "tree", "tree_sha256"}
                )
            ):
                raise Rejected("evidence_invalid")
            build.verify_tree(folder / "out", result)
            return {k: result[k] for k in ("tree_sha256", "receipt_sha256", "provenance_sha256")}

    def verified_delivery(self, job):
        """Recover the gap between a durable proof and the private pipe reply."""
        if job.get("action") not in ("build", "fetch"):
            return False
        if not (self.folder(job) / "verified.json").is_file():
            return False
        try:
            summary = self.delivery(job)
        except Exception:
            self.change(
                job,
                "publish_unknown",
                summary=dict(delivery_state="delivery_unverified"),
                error=dict(code="evidence_invalid"),
            )
        else:
            self.change(job, "completed", summary=dict(summary, delivery_state="verified"))
        self.resolve_original(job)
        return True

    def resolve_original(self, job):
        if "original_request_id" not in job:
            return
        parent = self.requests[job["original_request_id"]]
        if parent["state"] != "pending_remote":
            return
        if (
            job["identity"] != parent["identity"]
            or job["ntop"] != parent["ntop"]
            or job["action"] not in ("fetch", "cancel")
        ):
            raise Rejected("evidence_invalid")
        parent["resolved_by"] = job["job_id"]
        parent.pop("error", None)
        self.change(
            parent, "cancelled" if job["action"] == "cancel" else job["state"], summary=job["summary"]
        )

    @staticmethod
    def event(job, kind, **data):
        job["last_seq"] += 1
        job["events"].append(dict(seq=job["last_seq"], type=kind, time_utc=utc(), **data))

    def capacity(self, estimate=0, *, job=None):
        limits = self.limits
        if job is None and len(self.records) >= limits["jobs"]:
            raise Rejected("capacity")
        used = sizes(self.root, live=True)
        if job is not None:
            estimate = max(0, used - job["initial_bytes"])
        if (
            estimate > limits["job_bytes"]
            or used + (estimate if job is None else 0) + limits["reserve_bytes"] > limits["root_bytes"]
        ):
            raise Rejected("capacity")
        if shutil.disk_usage(self.root).free < (
            limits["free_bytes"] + limits["reserve_bytes"] + (estimate if job is None else 0)
        ):
            raise Rejected("disk_full")
        return used

    def freeze(self, job):
        folder = self.folder(job)
        with pinned_tree(self.root, folder) as files:
            manifest = _manifest(files)
            if not manifest:
                raise Rejected("evidence_invalid")
            job["output_sha256"] = digest(manifest)
            job["manifest"] = manifest
            return dict(job_id=job["job_id"], output_sha256=job["output_sha256"])

    def freeze_vtr(self, job, summary):
        frozen = job.copy()
        self.freeze(frozen)
        if (
            frozen["manifest"] != [dict(role="paraview", name="result.vtr", bytes=summary["bytes"], sha256=summary["sha256"])]
            or summary["filename"] != "result.vtr"
            or summary["artifact_id"] != job["job_id"]
            or summary["result_id"] != job["result_id"]
        ):
            raise Rejected("evidence_invalid")
        job.update(manifest=frozen["manifest"], output_sha256=frozen["output_sha256"])

    @contextmanager
    def source(self, ref, area, states=("completed",)):
        job = self.records.get(ref["job_id"])
        if (
            not job
            or job["state"] not in states
            or job["area"] != area
            or ref["output_sha256"] != job.get("output_sha256")
            or digest(job["manifest"]) != ref["output_sha256"]
        ):
            raise Rejected("stale_source")
        folder = self.folder(job)
        with pinned_tree(self.root, folder) as files:
            if _manifest(files) != job["manifest"]:
                raise Rejected("stale_source")
            yield job, folder
