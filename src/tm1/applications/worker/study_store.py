"""Serialize study admission and reconcile durable attempts after a restart."""

from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
import copy
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from importlib.util import find_spec
import json
import os
import re
import secrets
import traceback
from uuid import uuid4

from tm1._version import __version__
from tm1.applications.protocol.framing import ProtocolError
from tm1.file_io.output_lock import hold_lock, LockBusy
from . import ntop_build as notebooks
from .compute_settings import available_threads, freeze_compute, require_capacity
from .history_store import (
    _ensure_local_subtree,
    _pin_members,
    _require_session_id,
    _sha256_file_raw,
)
from .job_store import compact, TERMINAL
from .study_protocol import CONTRACT, is_id, nonsmooth_problem, problem, reject, validate
from .study_security import digest, pinned_tree, read

ROUTES = dict(
    quick="quick_design.search",
    quick_verify="quick_design.search",
    parametric="optimization.study",
    continuous="optimization.study",
    adjoint="optimization.study",
    resume="optimization.resume",
    fine="optimization.fine_check",
    export="optimization.export_ntop",
    ntop_check="optimization.export_ntop",
    ntop_build="optimization.export_ntop",
)
LABELS = dict(quick="快速选型", parametric="参数化优化", continuous="连续场优化", adjoint="伴随优化")
META = ("accepted", "evidence", "view")
RESULT_CACHE_BYTES = 8 * 1024**2


def _is_transient_io(error):
    if isinstance(error, LockBusy):
        return True
    if getattr(error, "_tm1_persist", False):
        return True
    if isinstance(error, ProtocolError):
        return (
            error.data.get("code") == "history.path_invalid"
            and (error.data.get("details") or {}).get("transient") is True
        )
    if isinstance(error, notebooks.build.BuildError):
        return error.code in ("io", "disk_full")
    if isinstance(error, OSError):
        if isinstance(error, (FileNotFoundError, IsADirectoryError, NotADirectoryError)):
            return False
        return error.errno in (5, 11, 16, 28) or getattr(error, "winerror", None) in (21, 23, 32, 33, 1117)
    return False


def _transient_io_code(error):
    if isinstance(error, notebooks.build.BuildError) and error.code in ("io", "disk_full"):
        return error.code
    if isinstance(error, OSError) and error.errno == 28:
        return "disk_full"
    return "io"


class ProjectionCache:
    """Keep a byte limit on encoded, session-local projections."""

    def __init__(self, limit=RESULT_CACHE_BYTES):
        self.limit = limit
        self.size = 0
        self.entries = OrderedDict()

    def put(self, rid, value):
        data = compact(value).encode()
        self.size -= len(self.entries.pop(rid, b""))
        if len(data) <= self.limit:
            self.entries[rid] = data
            self.size += len(data)
            while self.size > self.limit:
                self.size -= len(self.entries.popitem(last=False)[1])

    def get(self, rid):
        if rid in self.entries:
            self.entries.move_to_end(rid)
            return json.loads(self.entries[rid])


def now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def utc(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:[.][0-9]{1,6})?Z",
        value,
    ):
        reject("evidence_invalid")
    return datetime.fromisoformat(value)


def objective_mode(original):
    if original["kind"] == "adjoint":
        return "adjoint_q_dp"
    return original.get("objective_mode") or original.get(
        "parametric_requirements", {}
    ).get("objective_mode")


def software(build):
    libs = {}
    for name in (
        "numpy",
        "scipy",
        "h5py",
        "PyYAML",
        "torch",
        "botorch",
        "gpytorch",
        "linear-operator",
    ):
        try:
            libs[name] = version(name)
        except PackageNotFoundError:
            pass
    return dict(
        engine_commit=build["engine_commit"] or "unverified",
        package_version=__version__,
        build_sha256=build["digest"],
        native={r["name"]: r["sha256"] for r in build["libraries"]},
        library_versions=libs,
    )


def bo_enabled(sw):
    libs = sw["library_versions"]
    required = ("torch", "botorch", "gpytorch", "linear-operator")
    return all(
        n in libs and find_spec(n.replace("-", "_")) is not None for n in required
    ) and libs["torch"].endswith("+cpu")


def bind(view, ref):
    for dot in view["points"]:
        dot["key"]["ref"] = ref
    for d in view["details"]:
        d["row"]["key"]["ref"] = ref
        for choice in d["choices"]:
            choice["pick"]["key"]["ref"] = ref


def checked_view(root, final, folder, expected=None):
    with ExitStack() as pins:
        _pin_members(
            pins, root, final, folder, [k + ".json" for k in (*META, "commit")]
        )
        commit = read(folder / "commit.json")
        if commit.get("format") != CONTRACT or commit["attempt_id"] != folder.name:
            reject("evidence_invalid")
        if expected is not None and commit["evidence_sha256"] != expected:
            reject("stale_source")
        for key in META:
            if _sha256_file_raw(folder / (key + ".json")) != commit[key + "_sha256"]:
                reject("evidence_invalid")
        return (
            commit,
            read(folder / "accepted.json"),
            read(folder / "evidence.json"),
            read(folder / "view.json", 128 * 1024**2),
        )


def progress(snap):
    latest = snap["latest"]
    event = latest.get("update") or latest.get("progress")
    if not event:
        return None
    data = (latest.get("update") or {}).get("data", {})
    if "last_committed_seq" in data:
        return dict(data, stage_zh=data["message_zh"], supported_actions=snap["supported_actions"])
    phase = event["data"].get("phase")
    if phase in notebooks.PHASES:
        return dict(phase=phase)
    pct = (latest.get("progress") or {}).get("data", {}).get("percent")
    done, budget = data.get("n_evaluated"), data.get("design_budget")
    if pct is None and done is not None and budget:
        pct = 100 * done / budget
    names = dict(
        screening="筛选候选",
        refine="局部细化",
        refined="细化完成",
        baseline="基准计算",
        initial="初始采样",
        proposal="生成提案",
        running="计算中",
        completed="已完成",
        failed="失败",
        paused="已暂停",
        computed="已计算",
        cancelled="已取消",
        not_run="待计算",
        solve="求解中",
        prepare="准备中",
    )
    return dict(
        stage_zh=names.get(data.get("stage"), "优化计算中"),
        percent=pct if pct is not None and 0 <= pct <= 100 else None,
        n_evaluated=done,
        design_budget=budget,
        n_usable=data.get("n_usable"),
        n_failed=data.get("n_failed"),
        n_pareto=data.get("n_pareto"),
        elapsed_s=data.get("elapsed_s"),
        eta_s=data.get("eta_s"),
        report_rev=data.get("report_rev"),
        last_sample_age_ms=max(
            0,
            int(
                (
                    datetime.now(timezone.utc)
                    - datetime.fromisoformat(event["time_utc"])
                ).total_seconds()
                * 1000
            ),
        ),
        conditions_total=data.get("conditions_total", 0),
        conditions_visible=[
            dict(
                condition_id=c["condition_id"],
                status_zh=names.get(c["status"], "计算中"),
                stage_zh=names.get(c["stage"], "计算中"),
            )
            for c in data.get("conditions_visible", [])[:4]
        ],
        axes=data.get("axes"),
        points=data.get("points", []),
    )


class StudyStore:
    def __init__(self, service):
        self.service = service
        history = service.history
        self.root = history.root
        self.final = history._root_final_path
        self.sid = history.session_id
        self.base = history.v1_dir / "studies"
        self.requests = self.base / "_requests"
        self.temp = history.v1_dir / "tmp" / self.sid
        for p in (self.requests, self.temp):
            _ensure_local_subtree(self.root, p, allow_missing_tail=True)
            p.mkdir(parents=True, exist_ok=True)
            _ensure_local_subtree(self.root, p)
        self.software = software(service.build_fingerprint)
        self.active = None
        self.jobs = {}
        self.cursors = {}
        self.previews = {}
        self.quality = ProjectionCache()
        self.bindings = {}
        self.checks = {}
        self.ntop_pending = set()
        self.ntop_index_pending = set()
        self.auditing = set()
        self.deferred_audits = {}
        self.deferred_settles = {}
        self._draining = False
        self.locked = None
        self.generation = secrets.token_hex(16)
        self.read_tickets = OrderedDict()
        self.hx = history.hx
        self.seeds = set()
        self.origins = set()
        self.results = ProjectionCache()
        self.pool = ThreadPoolExecutor(1, thread_name_prefix="study-audit")
        self.helpers = ThreadPoolExecutor(1, thread_name_prefix="study-helper")
        self.water_started = False
        self.audits = {}
        self.invalid_requests = set()
        self.pending = []
        self.reconcile()

    def close(self):
        self.read_tickets.clear()
        self.bindings.clear()
        self.checks.clear()
        self.locked = None
        self.helpers.shutdown(wait=True)
        self.pool.shutdown(wait=True)

    @property
    def recovering(self):
        if self.pending:
            self.reconcile()
        return bool(self.pending)

    def get(self, path):
        with ExitStack() as pins:
            _pin_members(pins, self.root, self.final, path.parent, (path.name,))
            return read(path)

    def has_deferred(self):
        return bool(self.deferred_audits or self.deferred_settles)

    def is_in_flight_active(self):
        if not self.active:
            return False
        jid = self.active["job_id"]
        return (
            jid in getattr(self.service, "children", ())
            or getattr(self.service, "helper", None) == jid
            or jid in self.auditing
            or jid in self.deferred_settles
            or jid in self.deferred_audits
        )

    def refresh_ntop_index(self):
        for rid in tuple(self.ntop_index_pending):
            if rid in self.invalid_requests or rid in self.pending:
                self.ntop_index_pending.discard(rid)
                continue
            try:
                r = self.request(rid)
                if r and r["kind"] == "ntop_build" and (r["settled"] or r["state"] == "publishing"):
                    notebooks.track(self, r)
            except Exception as error:
                if _is_transient_io(error):
                    continue
                self.invalid_requests.add(rid)
                self.ntop_index_pending.discard(rid)
                traceback.print_exc()
            else:
                self.ntop_index_pending.discard(rid)

    def retry_deferred(self):
        if self._draining:
            return
        self._draining = True
        try:
            for jid, job in list(self.deferred_settles.items()):
                if self.active and self.active["job_id"] != jid:
                    self.deferred_settles.pop(jid, None)
                    continue
                self.settle(job, defer_persist=True)
            for jid, item in list(self.deferred_audits.items()):
                job, snap, future = item
                if self.active != job:
                    self.deferred_audits.pop(jid, None)
                    continue
                self.ntop_audited(job, snap, future, defer_persist=True)
            self.refresh_ntop_index()
        finally:
            self._draining = False

    def put(self, path, data, *, exclusive=False):
        with ExitStack() as pins:
            _pin_members(pins, self.root, self.final, path.parent, ())
            temp = path.with_name(f".{path.name}-{uuid4()}.tmp")
            try:
                with temp.open("xb") as stream:
                    stream.write((compact(data) + "\n").encode())
                    stream.flush()
                    os.fsync(stream.fileno())
                if exclusive:
                    if os.name == "nt":
                        os.rename(temp, path)
                    else:
                        os.link(temp, path)
                        temp.unlink()
                else:
                    os.replace(temp, path)
            except OSError as exc:
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    pass
                exc._tm1_persist = True
                raise
            except BaseException:
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise

    def _save_retry(self, r):
        try:
            self.save(r)
        except OSError:
            self.save(r)

    def _not_handed_off_snapshot(self, jobdir):
        events = jobdir / "events.jsonl"
        if not (jobdir / "job.json").exists() or not events.exists():
            return None
        state = None
        child_pid = None
        summary = {}
        error = None
        with ExitStack() as pins:
            _pin_members(pins, self.root, self.final, jobdir, ("job.json", "events.jsonl"))
            with events.open("rb") as stream:
                for line in stream:
                    if not line.endswith(b"\n"):
                        break
                    ev = json.loads(line)
                    data = ev.get("data") or {}
                    if ev.get("type") == "state":
                        state = data.get("state", state)
                        if "summary" in data:
                            summary = data["summary"]
                        if "error" in data:
                            error = data["error"]
                    elif ev.get("type") == "control" and data.get("action") == "spawned":
                        child_pid = data.get("child_pid")
        if (
            state == "failed"
            and child_pid is None
            and isinstance(summary, dict)
            and summary.get("not_handed_off") is True
        ):
            return dict(state="failed", outputs={}, summary=summary, error=error)
        return None

    def request(self, rid):
        if rid in self.invalid_requests:
            reject("evidence_invalid")
        path = self.requests / (rid + ".json")
        if not path.exists():
            return None
        r = self.get(path)
        if r["format"] != CONTRACT or r["job"]["request_id"] != rid:
            reject("evidence_invalid")
        validate(r["job"], "Job", "job")
        _require_session_id(r["session_id"])
        if r["study_id"] is not None:
            validate(r["study_id"], "ID", "study_id")
            validate(r["attempt_id"], "ID", "attempt_id")
        return r

    def save(self, r, exclusive=False):
        self.put(
            self.requests / (r["job"]["request_id"] + ".json"), r, exclusive=exclusive
        )

    def folder(self, r):
        if r["study_id"]:
            return self.base / r["study_id"] / "attempts" / r["attempt_id"]
        return self.root / "v1" / "tmp" / r["session_id"] / r["job"]["request_id"]

    def manifest(self, sid, rev=None):
        path = self.base / sid / "manifest.json"
        if not path.exists():
            reject("not_found")
        m = self.get(path)
        if m["format"] != CONTRACT or m["study_id"] != sid or m["family"] not in LABELS:
            reject("evidence_invalid")
        utc(m["updated_utc"])
        validate(m["label_zh"], "S", "label_zh")
        family = m["family"]
        modes = {
            "quick": (None,),
            "parametric": ("pareto_q_dp", "min_mass", "min_volume"),
            "continuous": ("pareto_q_dp", "min_mass"),
            "adjoint": ("adjoint_q_dp",),
        }
        if (
            m["mode"] not in modes[family]
            or m["state"] not in TERMINAL | {"submitted"}
            or m["integrity"] not in ("unchecked", "valid", "invalid")
            or not isinstance(m["attempts"], list)
            or len(m["attempts"]) > 50
        ):
            reject("evidence_invalid")
        validate(m["last_attempt_id"], "ID", "last_attempt_id")
        allowed = (
            {family, "quick_verify"}
            if family == "quick"
            else {family, "resume"} if family == "adjoint" else {family, "fine", "resume"}
        )
        attempts = {}
        for row in m["attempts"]:
            validate(row["attempt_id"], "ID", "attempt_id")
            utc(row["updated_utc"])
            if (
                set(row) != {"attempt_id", "kind", "state", "updated_utc"}
                or row["attempt_id"] in attempts
                or row["kind"] not in allowed
                or row["state"] not in TERMINAL
                or (family == "quick" and row["state"] == "paused")
            ):
                reject("evidence_invalid")
            attempts[row["attempt_id"]] = row
        if m["state"] == "submitted":
            if m["last_attempt_id"] in attempts:
                reject("evidence_invalid")
            accepted = self.get(
                path.parent / "attempts" / m["last_attempt_id"] / "accepted.json"
            )
            if (
                accepted["study_id"] != sid
                or accepted["attempt_id"] != m["last_attempt_id"]
                or accepted["revision"] != m["revision"]
                or accepted["kind"] not in allowed
            ):
                reject("evidence_invalid")
        elif (
            not attempts
            or m["attempts"][0]["attempt_id"] != m["last_attempt_id"]
            or m["attempts"][0]["state"] != m["state"]
            or m["attempts"][0]["updated_utc"] != m["updated_utc"]
        ):
            reject("evidence_invalid")
        head = next(
            (a for a in attempts.values() if a["state"] in ("completed", "paused")),
            None,
        )
        if m["head_attempt_id"] != (head and head["attempt_id"]):
            reject("evidence_invalid")
        validate(m["revision"], "N", "revision")
        if m["head"] is not None:
            validate(m["head"], "Ref", "head")
            if (
                m["head"]["study_id"] != sid
                or m["head"]["attempt_id"] != m["head_attempt_id"]
                or m["head"]["revision"] != m["revision"]
            ):
                reject("evidence_invalid")
        elif m["head_attempt_id"] is not None:
            reject("evidence_invalid")
        if rev is not None and rev != m["revision"]:
            reject("stale_revision", "task.key.ref.revision", m["revision"])
        return m

    def tiny(self, m):
        return {
            k: m[k]
            for k in (
                "study_id",
                "family",
                "mode",
                "revision",
                "updated_utc",
                "state",
                "head",
                "last_attempt_id",
                "label_zh",
                "integrity",
            )
        }

    def audit(self, sid, aid):
        folder = self.base / sid / "attempts" / aid
        c, a, e, _ = checked_view(self.root, self.final, folder)
        if (
            a["study_id"] != sid
            or a["attempt_id"] != aid
            or a["format"] != CONTRACT
            or c["state"] not in TERMINAL
            or a["input_sha256"] != digest(a["task"])
            or a["task"]["kind"] != a["kind"]
        ):
            reject("evidence_invalid")
        validate(a["job"], "Job", "job")
        validate(a["revision"], "N", "revision")
        if e["files"]:
            with pinned_tree(self.root, folder / "out", e["files"]):
                pass
        elif c["state"] in ("completed", "paused"):
            reject("evidence_invalid")
        return digest(c)

    def _complete_audit(self, key, future):
        try:
            result = future.result()
        except Exception:
            result = False
        if self.audits.get(key) is future:
            self.audits[key] = result
        return result

    def _schedule_audit(self, key):
        future = self.pool.submit(self.audit, *key)
        self.audits[key] = future
        future.add_done_callback(lambda f: self.service.incoming.put(("audit_done", (key, f))))

    def schedule(self, m):
        for row in m["attempts"]:
            key = (m["study_id"], row["attempt_id"])
            if key not in self.audits:
                self._schedule_audit(key)

    def integrity(self, m, aid, *, item=None):
        sid = m["study_id"]
        audit = self.audits.get((sid, aid))
        if isinstance(audit, Future):
            if not audit.done():
                return "unchecked"
            audit = self._complete_audit((sid, aid), audit)
        if audit is None:
            return "unchecked"
        if not audit:
            return "invalid"
        try:
            folder = self.base / sid / "attempts" / aid
            with ExitStack() as pins:
                _pin_members(pins, self.root, self.final, folder, ("commit.json", "accepted.json"))
                c = read(folder / "commit.json")
                if digest(c) != audit or _sha256_file_raw(folder / "accepted.json") != c["accepted_sha256"]:
                    return "invalid"
                a = read(folder / "accepted.json")
            row = next(r for r in m["attempts"] if r["attempt_id"] == aid)
            ledger = self.request(a["job"]["request_id"])
            if (
                c["state"] != row["state"]
                or c["updated_utc"] != row["updated_utc"]
                or a["original"]["kind"] != m["family"]
                or objective_mode(a["original"]) != m["mode"]
                or a["kind"] != row["kind"]
                or a["revision"] >= m["revision"]
                or (aid == m["last_attempt_id"] and a["revision"] + 1 != m["revision"])
                or (
                    aid == m["head_attempt_id"]
                    and c["evidence_sha256"] != m["head"]["evidence_sha256"]
                )
                or not ledger
                or ledger["settled"] is not True
                or ledger["state"] != c["state"]
                or (m["family"] == "adjoint" and ledger.get("accepted_sha256") != digest(a))
                or ledger["revision"] != a["revision"] + 1
                or any(
                    ledger[k] != a[k]
                    for k in (
                        "job",
                        "study_id",
                        "attempt_id",
                        "kind",
                        "intent",
                        "session_id",
                    )
                )
            ):
                return "invalid"
            if self.hx and item is not None:
                current = self._desktop_task(a["original"])
                item.update(read_only=not current,
                            physics_label="实验标定 · desktop_hx_v1" if current else "历史原口径 · cfd_smooth")
        except Exception:
            return "invalid"
        return "valid"

    def item(self, m, aid=None):
        item = self.tiny(m)
        target = aid or m["head_attempt_id"] or m["last_attempt_id"]
        item["integrity"] = self.integrity(m, target, item=item)
        if item["integrity"] == "invalid":
            item["diagnostic_zh"] = "尝试记录、请求账本或原件核验失败，已隔离。"
        return item

    def _rebuild_ntop_pending(self):
        self.ntop_pending.clear()
        self.ntop_index_pending.clear()
        blocked = self.invalid_requests | set(self.pending)
        for rid in sorted(set(self.jobs.values())):
            if rid in blocked:
                continue
            try:
                r = self.request(rid)
            except Exception as error:
                if _is_transient_io(error):
                    if rid not in self.pending:
                        self.pending.append(rid)
                else:
                    self.invalid_requests.add(rid)
                    traceback.print_exc()
                continue
            if not (r and r["kind"] == "ntop_build" and (r["settled"] or r["state"] == "publishing")):
                continue
            try:
                notebooks.track(self, r)
            except Exception as error:
                if _is_transient_io(error):
                    if r["settled"] and r["state"] != "publishing":
                        self.ntop_index_pending.add(rid)
                    elif rid not in self.pending:
                        self.pending.append(rid)
                else:
                    self.invalid_requests.add(rid)
                    traceback.print_exc()

    def reconcile(self):
        self.pending = []
        for path in self.requests.glob("*.json"):
            if not is_id(path.stem):
                continue
            try:
                r = self.request(path.stem)
                jid = r["job"]["job_id"]
                self.jobs[jid] = path.stem
                if r["settled"]:
                    continue
                if r["state"] == "publishing":
                    self.active = r["job"]
                    continue
                folder = self.folder(r)
                if r["kind"] == "ntop_build" and not (folder / "accepted.json").exists():
                    updated = notebooks.prepare_interrupt(self, r)
                    self._persist_notebook(r, updated, "previous_request_id" in r)
                    continue
                if not (folder / "accepted.json").exists() or (
                    r["study_id"]
                    and not (self.base / r["study_id"] / "manifest.json").exists()
                ):
                    r.update(
                        state="interrupted",
                        settled=True,
                        error=problem("not_ready"),
                        seq=r["seq"] + 1,
                    )
                    self.save(r)
                    continue
                jobdir = self.service.history.job_dir(r["session_id"], jid)
                if jobdir.exists():
                    _ensure_local_subtree(self.root, jobdir)
                    with hold_lock(jobdir / "child.lock"):
                        terminal = jobdir / "terminal.json"
                        if terminal.exists():
                            data = self.get(terminal)
                        elif r["kind"] == "ntop_build":
                            data = self._not_handed_off_snapshot(jobdir) or dict(state="interrupted")
                        else:
                            data = dict(state="interrupted")
                else:
                    data = (
                        dict(state="interrupted", summary=dict(not_handed_off=True))
                        if r["kind"] == "ntop_build"
                        else dict(state="interrupted")
                    )
                self.finish(r, data, recovered=True)
            except LockBusy:
                self.pending.append(path.stem)
            except Exception as error:
                if _is_transient_io(error):
                    self.pending.append(path.stem)
                else:
                    # Keep the failed request intact and do not poll it as an active job.
                    self.invalid_requests.add(path.stem)
                    traceback.print_exc()
        self._rebuild_ntop_pending()
        # A damaged or missing request must not hide a committed attempt.
        for folder in self.base.iterdir():
            if is_id(folder.name):
                try:
                    self.schedule(self.manifest(folder.name))
                except Exception:
                    traceback.print_exc()

    def check_origin(self, source):
        if digest(dict(source, label="研究构型")) not in self.origins:
            reject("stale_source")
        self.get_detail(source["pick"]["key"])

    def page(self, items, token, limit, identity):
        offset = 0
        if token:
            found = self.cursors.get(token)
            if not found or found[0] != identity:
                reject("stale_revision")
            offset = found[1]
        end = offset + limit
        nxt = None
        if end < len(items):
            nxt = secrets.token_hex(32)
            self.cursors[nxt] = (identity, end)
            if len(self.cursors) > 2048:
                self.cursors.pop(next(iter(self.cursors)))
        return dict(items=items[offset:end], next_cursor=nxt)

    def listing(self, q):
        items = []
        for folder in self.base.iterdir():
            if not is_id(folder.name):
                continue
            try:
                m = self.manifest(folder.name)
                self.schedule(m)
                item = self.item(m)
                sort_time = utc(m["updated_utc"])
            except Exception:
                sort_time = datetime.min.replace(tzinfo=timezone.utc)
                item = dict(
                    diagnostic_zh="研究索引损坏，无法核对尝试记录。",
                    study_id=folder.name,
                    family="quick",
                    mode=None,
                    revision=1,
                    updated_utc="1970-01-01T00:00:00Z",
                    state="failed",
                    head=None,
                    last_attempt_id=folder.name,
                    label_zh="损坏的研究记录",
                    integrity="invalid",
                )
            items.append((sort_time, folder.name, item))
        items.sort(reverse=True)
        rows = [item for _, _, item in items]
        # An audit can finish between pages without changing the manifest order.
        identity = digest([(r["study_id"], r["revision"]) for r in rows])
        return self.page(rows, q["cursor"], q["limit"], identity)

    def view(self, sid, aid, rev, expected=None):
        m = self.manifest(sid, rev)
        aid = aid or m["head_attempt_id"] or m["last_attempt_id"]
        validate(aid, "ID", "attempt_id")
        folder = self.base / sid / "attempts" / aid
        if not any(row["attempt_id"] == aid for row in m["attempts"]):
            reject("not_ready")
        self.schedule(m)
        item = self.item(m, aid)
        if item["integrity"] != "valid":
            reject(
                "not_ready" if item["integrity"] == "unchecked" else "evidence_invalid"
            )
        commit, a, e, view = checked_view(self.root, self.final, folder)
        if digest(commit) != self.audits[(sid, aid)]:
            reject("evidence_invalid")
        state = commit["state"]
        usable = state in ("completed", "paused") and bool(e["files"])
        projection = dict(
            study_id=sid,
            attempt_id=aid,
            revision=rev,
            evidence_sha256=commit["evidence_sha256" if usable else "view_sha256"],
        )
        if expected is not None and expected != projection["evidence_sha256"]:
            reject("stale_source")
        bind(view, projection)
        ref = projection if usable else None
        if not usable:
            for detail in view["details"]:
                detail["choices"] = []
                detail["verify"] = dict(enabled=False, reason_zh="未完成记录仅供查看。")
        if self.hx:
            view.update(read_only=item["read_only"], physics_label=item["physics_label"])
            if item["read_only"]:
                for detail in view["details"]:
                    detail["verify"] = dict(enabled=False, reason_zh="历史原口径仅供查看。")
        view.update(
            item=item,
            ref=ref,
            projection_ref=projection,
            attempt_id=aid,
            attempt_state=state,
            can_resume=state == "paused"
            and m["head"] == ref
            and (m["family"] != "adjoint" or m["state"] != "cancelled")
            and self.hx == self._desktop_task(a["original"])
            and self.software == a["software"]
            and available_threads() >= a["cpu_limit"],
            partial=state != "completed",
            attempts=m["attempts"][:50],
        )
        return view, a

    def open(self, q):
        view, _ = self.view(q["study_id"], q["attempt_id"], q["revision"])
        rows = [d["row"] for d in view.pop("details")]
        identity = view["projection_ref"]
        limit = q["limit"]
        while True:
            view["rows"] = self.page(rows, q["cursor"], limit, identity)
            if len(compact(view).encode()) <= 2 * 1024**2 or limit == 1:
                return view
            limit = max(1, limit // 2)

    def trace(self, request):
        from tm1.applications.optimization.adjoint_study import trace_page

        ref = request.get("ref")
        after, limit = request["after_seq"], request["limit"]
        if ref is None:
            r = self.by_job(request["job"])
            if not r.get("adjoint_study") or r["session_id"] != self.sid:
                reject("unsupported")
            if not r["settled"]:
                if request["job"] != self.active:
                    reject("not_ready")
                return trace_page(self.root, self.folder(r) / "out", r["attempt_id"], after, limit, active=True)
            # A final live poll can cross the terminal commit. Keep the requested attempt.
            if r["state"] not in ("paused", "completed"):
                reject("not_ready")
            m = self.manifest(r["study_id"])
            ref = self.view(r["study_id"], r["attempt_id"], m["revision"])[0]["ref"]
        view, a = self.view(ref["study_id"], ref["attempt_id"], ref["revision"], ref["evidence_sha256"])
        if view["ref"] != ref or a["original"]["kind"] != "adjoint":
            reject("unsupported")
        folder = self.folder(a)
        _, _, evidence, _ = checked_view(self.root, self.final, folder, ref["evidence_sha256"])
        with pinned_tree(self.root, folder / "out", evidence["files"]):
            page = trace_page(self.root, folder / "out", ref["attempt_id"], after, limit, active=False)
            if page["watermark"] != view["last_committed_seq"]:
                reject("evidence_invalid")
            return page

    def get_detail(self, key):
        view, _ = self.view(
            key["ref"]["study_id"],
            key["ref"]["attempt_id"],
            key["ref"]["revision"],
            key["ref"]["evidence_sha256"],
        )
        d = self._detail(view, key)
        if self.hx:
            d.update(read_only=view["read_only"], physics_label=view["physics_label"])
        return d

    @staticmethod
    def _detail(view, key):
        if key["index"] >= len(view["details"]):
            reject("stale_source")
        d = view["details"][key["index"]]
        if d["row"]["key"] != key:
            reject("stale_source")
        return d

    @staticmethod
    def _desktop_task(task):
        if task["kind"] == "quick":
            return task.get("desktop_hx_v1") is True
        return task.get("base", {}).get("config", {}).get("flags", {}).get("desktop_hx_v1") is True

    @contextmanager
    def with_resolved_design(self, study_token, pick, config_sha256, *, expected_result_id=...):
        """Keep the verified design and all artifact handles live until the caller exits."""
        if not self.hx or not self.locked:
            reject("stale_source")
        token, expires, folder, origin, result_id = self.locked
        if expected_result_id is not ... and expected_result_id != result_id:
            reject("stale_source")
        if (study_token != token or pick != origin["pick"] or config_sha256 != origin["config_sha256"]
                or datetime.now(timezone.utc) >= expires):
            reject("stale_source")
        with ExitStack() as pins:
            _pin_members(pins, self.root, self.final, folder, ("locked.json",))
            doc = read(folder / "locked.json")
            with self._verified_design(pick) as design:
                if (design["config_sha256"] != config_sha256 or design["study_result_id"] != result_id
                        or doc != dict(config=design["config"], token=token, source=origin, result_id=result_id)):
                    reject("stale_source")
                yield design

    @contextmanager
    def _verified_design(self, pick, *, readonly=False):
        from .study_api import resolve_design
        from tm1.applications.optimization import ntop_mapping as nt

        key = pick["key"]
        ref = key["ref"]
        view, accepted = self.view(ref["study_id"], ref["attempt_id"], ref["revision"], ref["evidence_sha256"])
        detail = self._detail(view, key)
        if not any(c["pick"] == pick and c.get("read" if readonly else "load", c["load"])["enabled"]
                   for c in detail["choices"]):
            reject("stale_source")
        parent = self.base / ref["study_id"] / "attempts" / ref["attempt_id"]
        commit, a, evidence, _ = checked_view(self.root, self.final, parent, ref["evidence_sha256"])
        if a != accepted or commit["state"] != "completed":
            reject("stale_source")
        source = parent / "out"
        with pinned_tree(self.root, source, evidence["files"]):
            cfg, artifact, _ = resolve_design(source, a["original"], pick)
            if (artifact is None) != (pick["grid"] == "screening"):
                reject("evidence_invalid")
            if readonly and artifact is None:
                reject("unsupported")
            from tm1.applications.design.record import FILE_NAME

            record = FILE_NAME if a["original"]["kind"] == "quick" else "optimization.json"
            source_sha = next((f["sha256"] for f in evidence["files"] if f["name"] == record), None)
            if not source_sha:
                reject("evidence_invalid")
            verified = nt.verify_result(cfg, nt.field(cfg), artifact) if artifact else None
            yield dict(config=cfg, pick=pick, config_sha256=digest(cfg), study_result_id=artifact[3] if artifact else None,
                       role=detail["row"].get("role"), certification=detail.get("certification"), quality=detail.get("quality"),
                       producer_job_id=a["job"]["job_id"], source_sha256=source_sha, verified=verified, artifact=artifact)
            if readonly:
                current = checked_view(self.root, self.final, parent, ref["evidence_sha256"])[0]
                if current != commit:
                    reject("stale_source")
                if os.name != "nt":
                    with pinned_tree(self.root, source, evidence["files"]):
                        pass

    def open_design(self, pick):
        from .study_api import TOKEN_TTL

        if not self.hx or pick["grid"] == "screening":
            reject("unsupported")
        with self._verified_design(pick, readonly=True) as design:
            expires = datetime.now(timezone.utc) + TOKEN_TTL
            token = secrets.token_hex(32)
            result = dict(study_token=token, pick=pick, config_sha256=design["config_sha256"],
                          result_id=design["study_result_id"], expires_utc=expires.isoformat().replace("+00:00", "Z"),
                          read_capabilities=dict(export_field_block=True, export_field_group=True,
                                                 cached_quality=True, export_study_mesh=True))
            validate(result, "DesignTicket", "ticket")
        self._issue_read_ticket(token, dict(session=self.sid, generation=self.generation, role=design["role"],
                                            expires=expires, ticket=copy.deepcopy(result)))
        return result

    def _issue_read_ticket(self, token, entry):
        self.expire_previews()
        while len(self.read_tickets) >= 2:
            self.read_tickets.popitem(last=False)
        self.read_tickets[token] = entry

    def release_read_ticket(self, study_token):
        return self.read_tickets.pop(study_token, None) is not None

    def _read_ticket(self, token):
        entry = self.read_tickets.get(token)
        if (entry is None or entry["session"] != self.sid or entry["generation"] != self.generation
                or entry["expires"] <= datetime.now(timezone.utc)):
            reject("stale_source")
        return entry

    @contextmanager
    def resolve_read_ticket(self, study_token, pick, config_sha256, *, expected_result_id=...):
        """Pin a read-only selection through the last array copy. Never authorize a save."""
        entry = self._read_ticket(study_token)
        ticket = entry["ticket"]
        if (ticket["pick"] != pick or ticket["config_sha256"] != config_sha256
                or expected_result_id is not ... and ticket["result_id"] != expected_result_id):
            reject("stale_source")
        with self._verified_design(pick, readonly=True) as design:
            if (design["role"] != entry["role"] or design["config_sha256"] != config_sha256
                    or design["study_result_id"] != ticket["result_id"]):
                reject("stale_source")
            if isinstance(self, StudyRead):
                self.used_ticket = study_token
            yield design
        if self._read_ticket(study_token) is not entry:
            reject("stale_source")

    def study_mesh(self, study_token, pick, config_sha256, **_):
        resolve = self.resolve_read_ticket if study_token in self.read_tickets else self.with_resolved_design
        with resolve(study_token, pick, config_sha256) as snapshot:
            return dict(config=snapshot["config"], pick=pick, config_sha256=config_sha256,
                        study_result_id=snapshot["study_result_id"], quality=self.quality_for(snapshot))

    def quality_for(self, design):
        from tm1.applications.optimization.ntop_mapping import domain

        cached = self.quality.entries.get(digest(design["pick"]))
        if cached:
            item = json.loads(cached)
        elif design.get("quality"):
            item = dict(design["quality"], source_sha256=design["source_sha256"])
        else:
            return None
        dim, lengths, depth = domain(design["config"], None)
        stamp = design["verified"] or {}
        if (dim != 3 or item["source_sha256"] != design["source_sha256"]
                or item["config_sha256"] != design["config_sha256"]
                or item["result_sha256"] != stamp.get("result_sha256")
                or item["metrics_sha256"] != stamp.get("metrics_sha256")
                or item["domain_mm"] != list(lengths) or item["depth_source"] != depth
                or item["qc_sha256"] != digest(item["qc"])):
            return None
        return item

    def expire_previews(self):
        # The service thread also calls this on the next idle deadline.
        current = datetime.now(timezone.utc)
        tickets = getattr(self, "read_tickets", {})
        for token, entry in list(tickets.items()):
            if entry["expires"] <= current:
                self.release_read_ticket(token)
        if self.locked and self.locked[1] <= current:
            self.locked = None
        for token, (expires, *_) in list(self.previews.items()):
            if expires <= current:
                del self.previews[token]
        for key, binding in list(self.bindings.items()):
            if binding.expires <= current:
                del self.bindings[key]
        for key, ticket in list(self.checks.items()):
            if ticket["expires"] <= current or ticket["preview_token"] not in self.previews:
                del self.checks[key]
        deadlines = [p[0] for p in self.previews.values()]
        deadlines.extend(entry["expires"] for entry in tickets.values())
        deadlines.extend(b.expires for b in self.bindings.values())
        deadlines.extend(t["expires"] for t in self.checks.values())
        if self.locked:
            deadlines.append(self.locked[1])
        if deadlines:
            return (min(deadlines) - current).total_seconds()

    def _result(self, r):
        if (r.get("result") or r["session_id"] != self.sid or r["state"] != "completed"
                or r["kind"] not in ("seed", "load", "preview")):
            return r.get("result")
        rid = r["job"]["request_id"]
        cached = self.results.get(rid)
        if cached is not None:
            return cached
        job = self.service.store.get(r["job"]["job_id"])
        if job.record["route"] != "study.helper" or job.record["args"]["request_id"] != rid:
            reject("evidence_invalid")
        value = self.get(self.folder(r) / "projection.json")
        if digest(value) != job.values["summary"]["projection"]:
            reject("evidence_invalid")
        result = dict(type=r["kind"], value=value)
        self.results.put(rid, result)
        return result

    def report_plan(self, task):
        from tm1.preprocess.desktop_hx import resources_sha256
        from .study_report_facts import seal

        key = task.get("key") or task.get("source", {}).get("pick", {}).get("key")
        original = task
        if task["kind"] == "adjoint":
            self._check_adjoint(task)
        if key:
            ref = key["ref"]
            view, a = self.view(ref["study_id"], ref["attempt_id"], ref["revision"], ref["evidence_sha256"])
            if view["partial"] or view["ref"] != ref:
                reject("not_ready")
            detail = self._detail(view, key)
            original = a["original"]
            if original["kind"] == "adjoint" and task["kind"] in ("fine", "quick_verify"):
                reject("unsupported")
            if task["kind"] == "preview" and not any(c["pick"] == task["source"]["pick"]
                                                      and c["export"]["enabled"] for c in detail["choices"]):
                reject("stale_source")
        if "key" in task:
            if a["software"] != self.software or not self._desktop_task(original):
                reject("build_changed")
            if not detail["verify"]["enabled"] or (task["kind"] == "fine" and (
                    task["recommendation_revision"] != view["recommendation_revision"]
                    or original["kind"] == "continuous" and not task["fine_grid"])):
                reject("not_ready")
            limit, meta = a["cpu_limit"], a["compute_meta"]
            require_capacity(limit)
        else:
            cfg = original.get("base", {}).get("config") or dict(solver=dict(Nx=1, Ny=1, Nz=1))
            limit, meta = freeze_compute(self.service, cfg, None, None)
        if task.get("search", {}).get("method", "sobol") != "sobol" and not bo_enabled(self.software):
            reject("missing_dependency")
        return dict(compute_sha256=seal([limit, meta]), engine_sha256=seal(self.software),
                    resources_sha256=resources_sha256(), threads=limit, task_sha256=seal(task))

    def report_lookup(self, rid):
        from .study_report_facts import seal

        r = self.request(rid)
        if not r or not r.get("origin"):
            return dict(found=False)
        # Preview helpers use a temporary folder. Keep their admission with the durable request.
        a = r["report_admission"] if r["kind"] == "preview" else self.get(self.folder(r) / "accepted.json")
        validate(a["origin"], "HarnessOrigin", "origin")
        req = dict(v=1, op="report_submit", request_id=rid, origin=a["origin"], task=a["task"],
                   compute_sha256=seal([a["cpu_limit"], a["compute_meta"]]))
        if (a["intent"] != digest(dict(workspace=str(self.root), request=req))
                or ("report_quality" in r and seal(r["report_quality"]) != r["report_quality_sha256"])):
            reject("evidence_invalid")
        if (any(a[k] != r[k] for k in ("origin", "job", "kind", "study_id", "attempt_id", "intent"))
                or a["kind"] != a["task"]["kind"] or seal(a["task"]) != a["origin"]["task_sha256"]
                or a["input_sha256"] != digest(a["task"]) or digest(a) != r["accepted_sha256"]):
            reject("evidence_invalid")
        return dict(found=True, **{k: r[k] for k in ("origin", "job", "kind", "study_id", "attempt_id",
                                                     "state", "settled")}, quality=r.get("report_quality"))

    def _check_adjoint(self, original):
        from .study_api import adjoint_caps

        caps = adjoint_caps(self.service)
        config = original["base"]["config"]
        if (not caps["enabled"] or not self._desktop_task(original)
                or any(config["fluid_" + s]["type"] not in caps["fluids"] for s in "AB")
                or original["adjoint"]["qc"] == "after_solve" and not caps["phase_v2"]):
            reject("adjoint_unsupported")

    def submit(self, q, *, recovery=None):
        rid = q["request_id"]
        intent = digest(dict(workspace=str(self.root), request=q))
        if recovery:
            intent = digest([intent, recovery["request_id"], recovery["action"]])
        existing = self.request(rid)
        if existing:
            if existing["intent"] != intent:
                reject("request_conflict")
            return self.snapshot(existing)
        self.service.ensure_idle()
        task = q["task"]
        kind = task["kind"]
        ntop = kind in notebooks.KINDS
        uses_preview = (kind == "export" or ntop) and not recovery
        persistent = kind in ROUTES and not ntop and kind != "export"
        if kind == "adjoint":
            self._check_adjoint(task)
        if kind == "repeat":
            reject("unsupported")
        if kind in ("quick", "seed", "continuous", "parametric", "load") and self.hx != self._desktop_task(task):
            reject("invalid", "task.desktop_hx_v1")
        if kind == "quick":
            from tm1.applications.design.desktop_design import _conditions
            _conditions(task)
            if not self.hx and any(k in task for k in ("desktop_hx_v1", "resources_sha256", "parameter_version")):
                reject("invalid", "task.desktop_hx_v1")
        phase_preview = kind == "preview" and task["sample"].get("route") == "phase_v2"
        if phase_preview and not self.hx:
            reject("unsupported", "task.sample.route")
        if task.get("based_on_sha256") and task["based_on_sha256"] not in self.seeds:
            reject("stale_source", "task.based_on_sha256")
        self.expire_previews()
        effective = task
        preview = None
        if uses_preview:
            preview = self.previews.get(task["preview_token"])
            if not preview or preview[1] != task["plan_sha256"]:
                reject("stale_source")
            if preview[5]:
                from .study_protocol import validate_adjoint_export
                if ntop:
                    if preview[5]["states"]["handoff"] != "ready":
                        reject("handoff_disabled")
                else:
                    validate_adjoint_export(task, preview[5])
            elif "research_handoff" in task:
                reject("handoff_disabled")
            if kind != "ntop_check" and task.get("confirmed_warning_sha256") != preview[3]:
                reject("invalid", "task.confirmed_warning_sha256")
            effective = preview[2]
        if ntop:
            private_info = notebooks.admission(self, rid, task, preview, recovery)
        source = effective.get("source", {})
        pick = effective.get("pick") or source.get("pick")
        key = task.get("key") or (pick and pick["key"])
        ref = task.get("ref") or (key and key["ref"])
        parent = archive = None
        original = task
        if ref:
            view, parent = self.view(
                ref["study_id"],
                ref["attempt_id"],
                ref["revision"],
                ref["evidence_sha256"],
            )
            if view["ref"] != ref:
                reject("not_ready")
            original = parent["original"]
            if original["kind"] == "adjoint":
                if kind in ("fine", "quick_verify"):
                    reject("unsupported")
                if kind == "resume":
                    self._check_adjoint(original)
                if kind == "preview" and not phase_preview:
                    reject("unsupported")
            if persistent:
                if original["kind"] == "adjoint" and len(view["attempts"]) >= 50:
                    reject("capacity")
                if parent["software"] != self.software or self.hx != self._desktop_task(original):
                    reject("build_changed")
                if kind != "quick_verify" and view["item"]["head"] != ref:
                    reject("stale_source")
                if kind == "resume" and not view["can_resume"]:
                    reject("not_ready")
                if kind == "fine" and (
                    original["kind"] == "quick"
                    or task["recommendation_revision"]
                    != view["recommendation_revision"]
                ):
                    reject("stale_revision")
                if kind == "quick_verify" and parent["kind"] != "quick":
                    reject("unsupported")
                if (
                    kind == "fine"
                    and original["kind"] == "continuous"
                    and not task["fine_grid"]
                ):
                    reject(field="task.fine_grid")
            if key:
                d = self._detail(view, key)
                if view["partial"]:
                    reject("not_ready")
                if persistent and not d["verify"]["enabled"]:
                    reject("unsupported")
                if pick and not any(
                    c["pick"] == pick
                    and c["load" if kind == "load" else "export"]["enabled"]
                    for c in d["choices"]
                ):
                    reject("stale_source")
        elif source.get("kind") == "run":
            archive = self.service.history.open_result(
                job_id=source["job_id"],
                row_version=source["row_version"],
                study_result_id=source["result_id"],
            )
        if (
            original.get("search", {}).get("method", "sobol") != "sobol"
            and not bo_enabled(self.software)
            and persistent
        ):
            reject("missing_dependency", "task.search.method")
        if parent and persistent:
            limit, meta = parent["cpu_limit"], parent["compute_meta"]
            require_capacity(limit)
        else:
            cfg = original.get("base", {}).get("config") or dict(
                solver=dict(Nx=1, Ny=1, Nz=1)
            )
            limit, meta = freeze_compute(self.service, cfg, None, None)
        job = dict(job_id=str(uuid4()), request_id=rid)
        sid = (ref["study_id"] if ref else str(uuid4())) if persistent else None
        aid = str(uuid4()) if persistent else None
        revision = (ref["revision"] + 1 if ref else 1) if persistent else None
        r = dict(
            format=CONTRACT,
            job=job,
            session_id=self.sid,
            kind=kind,
            study_id=sid,
            attempt_id=aid,
            revision=revision,
            intent=intent,
            state="submitted",
            settled=False,
            seq=1,
            last_seq=1,
            cpu_limit=limit,
            actions=[],
            pause_requested=False,
            cancel_requested=False,
            error=None,
            progress=None,
        )
        if "origin" in q:
            from .study_report_facts import seal
            if (q["op"] != "report_submit" or seal(task) != q["origin"]["task_sha256"]
                    or q["compute_sha256"] != seal([limit, meta])):
                reject("request_conflict")
            r["origin"] = q["origin"]
        if persistent and original["kind"] == "adjoint":
            r["adjoint_study"] = True
        a = dict(
            r,
            task=task,
            original=original,
            parent=ref,
            archive=archive,
            preview=effective if uses_preview else None,
            **(dict(preview_expires_utc=preview[0].isoformat()) if uses_preview else {}),
            **(dict(ntop=private_info) if ntop else {}),
            software=self.software,
            compute_meta=meta,
            capacity=available_threads(),
            input_sha256=digest(task),
            created_utc=now(),
        )
        if r.get("adjoint_study") or "origin" in r:
            r["accepted_sha256"] = digest(a)
            if kind == "preview":
                r["report_admission"] = a
        if ntop:
            r.update(mode=task["mode"], profile_id=task["profile_id"], accepted_sha256=digest(a),
                     ticket_sha256=digest(dict(task=task, ntop=private_info)),
                     original_request_id=private_info.get("original_request_id", rid))
            if recovery:
                r["recovery_action"] = recovery["action"]
                r["previous_request_id"] = recovery["previous_request_id"]
                r["remote_job_id"] = recovery["remote_job_id"]
        folder = self.folder(r)
        if persistent:
            if ref:
                m = self.manifest(sid, revision - 1)
            else:
                mode = objective_mode(original)
                m = dict(
                    format=CONTRACT,
                    study_id=sid,
                    family=kind,
                    mode=mode,
                    head=None,
                    head_attempt_id=None,
                    attempts=[],
                    label_zh=LABELS[kind],
                    integrity="unchecked",
                )
            m.update(
                last_attempt_id=aid,
                revision=revision,
                updated_utc=now(),
                state="submitted",
                parent=ref,
            )
            if m["head"]:
                m["head"]["revision"] = revision
        if kind == "load":
            self.locked = None
        self.save(r, exclusive=True)
        self.active = job
        self.jobs[job["job_id"]] = rid
        try:
            _ensure_local_subtree(self.root, folder, allow_missing_tail=True)
            folder.mkdir(parents=True)
            self.put(folder / "accepted.json", a, exclusive=True)
            if persistent:
                self.put(self.base / sid / "manifest.json", m)
            if uses_preview and kind in ("export", "ntop_build"):
                del self.previews[task["preview_token"]]
                if ntop:
                    del self.checks[task["check_id"]]
            args = dict(
                desktop_study=True,
                **(dict(adjoint_study=True) if r.get("adjoint_study") else {}),
                **(dict(adjoint_qc=True) if r.get("adjoint_study") and original["adjoint"]["qc"] == "after_solve" else {}),
                **(dict(phase_preview=True) if phase_preview else {}),
                **(dict(ntop_action=kind[5:], profile_id=task["profile_id"],
                        profile_revision=private_info["profile_revision"]) if ntop else {}),
                accepted_sha256=_sha256_file_raw(folder / "accepted.json"),
                request_id=rid,
                study_id=sid,
                attempt_id=aid,
            )
            child, created = self.service.store.accept(
                "study-" + rid,
                ROUTES.get(kind, "study.helper"),
                args,
                limit,
                job_id=job["job_id"],
            )
            if ntop and not created:
                reject("request_conflict")
            if recovery:
                origin = self.request(recovery["request_id"])
                if origin.get("recovery_id", origin["job"]["request_id"]) != r["previous_request_id"]:
                    reject("stale_source")
                origin["recovery_id"] = rid
                self.save(origin)
            if created:
                if kind in ("seed", "load", "preview"):
                    self.service.start_helper(child)
                else:
                    self.service.spawn(child)
                    if kind == "quick" and not self.water_started and child.job_id in self.service.children:
                        self._warm_water(task)
        except Exception:
            if job["job_id"] not in self.service.children and self.service.helper != job["job_id"]:
                try:
                    if ntop:
                        notebooks.release_binding(self, rid)
                    existing = self.service.store.jobs.get(job["job_id"])
                    if ntop and existing is not None and existing.state in TERMINAL:
                        # A terminal pre-handoff record is already durable in job events; leave r for reconcile.
                        pass
                    else:
                        if recovery:
                            notebooks.withdraw(self, r)
                        r.update(state="interrupted", settled=True, error=problem("io"))
                        self.save(r)
                finally:
                    self.active = None
            raise
        return self.snapshot(self.request(rid))

    def _warm_water(self, task):
        # Prime the read-only property backend for the first candidate load.
        # The child still validates every case and owns the calculation.
        from tm1.physical_models.fluid_props import check_water_state

        for case in task["cases"]:
            for side in ("hot", "cold"):
                fluid = case[f"{side}_fluid"]
                if fluid == "water":
                    self.water_started = True
                    self.helpers.submit(check_water_state, fluid, case[f"T_in_{side}_K"], case[f"P_in_{side}_Pa"])
                    return

    def _read_request_retry(self, rid):
        try:
            return self.request(rid)
        except Exception as error:
            if _is_transient_io(error):
                return self.request(rid)
            raise

    def settle(self, job, *, defer_persist=False):
        rid = self.jobs[job.job_id]
        try:
            r = self._read_request_retry(rid)
        except Exception as error:
            if _is_transient_io(error):
                self.deferred_settles[job.job_id] = job
                return
            raise
        self.deferred_settles.pop(job.job_id, None)
        if r["settled"]:
            return
        snap = job.snapshot()
        r.update(
            last_seq=snap["last_seq"],
            pause_requested=snap["pause_requested"],
            cancel_requested=snap["cancel_requested"],
            progress=progress(snap),
        )
        if r["kind"] == "ntop_build" and snap["state"] == "completed" and not r["cancel_requested"]:
            settling = copy.deepcopy(r)
            settling.update(state="settling", actions=[], progress=dict(phase="auditing"), seq=r["seq"] + 1)
            try:
                self._save_retry(settling)
            except Exception as error:
                if defer_persist and _is_transient_io(error):
                    self.deferred_settles[job.job_id] = job
                    return
                raise
            r.clear()
            r.update(settling)
            self.auditing.add(job.job_id)
            future = self.helpers.submit(notebooks.verified_result, self, copy.deepcopy(r), snap)
            future.add_done_callback(lambda f: self.service.incoming.put(("ntop_audited", (r["job"], snap, f))))
            return
        try:
            self._finish_checked(r, snap)
        except Exception as error:
            if defer_persist and _is_transient_io(error):
                self.deferred_settles[job.job_id] = job
                return
            raise

    def ntop_audited(self, job, snap, future, *, defer_persist=False):
        # Only the service thread can close admission or enter publication.
        if self.active != job:
            self.auditing.discard(job["job_id"])
            self.deferred_audits.pop(job["job_id"], None)
            return
        try:
            r = self._read_request_retry(job["request_id"])
            if not r or r["job"] != job:
                reject("not_found")
        except Exception as error:
            if _is_transient_io(error):
                self.deferred_audits[job["job_id"]] = (job, snap, future)
                return
            self.auditing.discard(job["job_id"])
            raise
        self.deferred_audits.pop(job["job_id"], None)
        if self.active == job and r["state"] == "settling" and not r["settled"]:
            try:
                self._finish_checked(r, snap, future)
            except Exception as error:
                if defer_persist and _is_transient_io(error) and self.active == job:
                    self.deferred_audits[job["job_id"]] = (job, snap, future)
                    return
                self.auditing.discard(job["job_id"])
                raise
        self.auditing.discard(job["job_id"])

    def _persist_notebook(self, r, updated, should_withdraw):
        # Persist validated state before syncing in-memory indexes or lease.
        try:
            if should_withdraw:
                prior = notebooks.withdraw_record(self, updated, save=self._save_retry)
                if prior is not None:
                    try:
                        notebooks.track(self, prior)
                    except Exception as error:
                        if not _is_transient_io(error):
                            raise
                        self.ntop_index_pending.add(prior["job"]["request_id"])
            self._save_retry(updated)
        except BaseException:
            if updated["kind"] == "ntop_check" and isinstance(updated.get("result"), dict):
                check_id = (updated["result"].get("value") or {}).get("check_id")
                if check_id:
                    self.checks.pop(check_id, None)
            raise
        r.clear()
        r.update(updated)
        notebooks.release_binding(self, r["job"]["request_id"])
        if not r["settled"]:
            self.active = r["job"]
        elif self.active == r["job"]:
            self.active = None
        if r["kind"] == "ntop_build":
            try:
                notebooks.track(self, r)
            except Exception as error:
                if not _is_transient_io(error):
                    raise
                self.ntop_index_pending.add(r["job"]["request_id"])

    def _finish_checked(self, r, snap, verified=None):
        if r["kind"] in notebooks.KINDS:
            try:
                updated, should_withdraw = notebooks.prepare_finish(self, r, snap, False, verified)
            except Exception as error:
                if r["kind"] == "ntop_build" and verified is not None and _is_transient_io(error):
                    try:
                        updated, should_withdraw = notebooks.prepare_finish(self, r, snap, False, None)
                    except Exception as retry_error:
                        error = retry_error
                    else:
                        self._persist_notebook(r, updated, should_withdraw)
                        return
                if r["kind"] == "ntop_build" and isinstance(error, notebooks.build.BuildError):
                    updated, should_withdraw = notebooks.prepare_finish(
                        self, r, notebooks.failure(error, None), False
                    )
                elif r["kind"] == "ntop_build" and _is_transient_io(error):
                    updated, should_withdraw = notebooks.prepare_finish(
                        self,
                        r,
                        notebooks.failure(notebooks.build.BuildError(_transient_io_code(error)), None),
                        False,
                    )
                else:
                    updated = copy.deepcopy(r)
                    updated.update(
                        state="failed",
                        settled=True,
                        actions=[],
                        error=problem("evidence_invalid"),
                        seq=updated["seq"] + 1,
                    )
                    should_withdraw = False
            self._persist_notebook(r, updated, should_withdraw)
            return
        try:
            self.finish(r, snap, verified=verified)
        except LockBusy:
            raise
        except Exception:
            traceback.print_exc()
            r.update(
                state="failed",
                settled=True,
                error=problem("evidence_invalid"),
                seq=r["seq"] + 1,
            )
            self.save(r)
            self.active = None

    def finish(self, r, data, recovered=False, verified=None):
        folder = self.folder(r)
        rid = r["job"]["request_id"]
        state = data["state"]
        if state not in TERMINAL:
            state = "interrupted"
        if r["kind"] in notebooks.KINDS:
            updated, should_withdraw = notebooks.prepare_finish(self, r, data, recovered, verified)
            self._persist_notebook(r, updated, should_withdraw)
            return
        error = (data.get("error") or {}).get("code", "")
        if state in ("failed", "interrupted"):
            code = error.removeprefix("study.")
            r["error"] = nonsmooth_problem(data["error"]["details"]) if code == "nonsmooth" else problem(
                code
                if code
                in (
                    "invalid",
                    "unsupported",
                    "not_ready",
                    "evidence_invalid",
                    "capacity",
                    "path_denied",
                    "depth_required",
                    "disk_full",
                    "stale_source",
                    "build_changed",
                    "missing_dependency",
                )
                else "internal"
            )
        r = dict(r, state=state, settled=True, seq=r["seq"] + 1)
        if r["study_id"]:
            self.commit(r, folder, data, recovered)
        elif state == "completed" and (not recovered or r["kind"] == "export"):
            value = self.get(folder / "projection.json")
            if digest(value) != data["summary"]["projection"]:
                reject("evidence_invalid")
            if r["kind"] == "export":
                from tm1.applications.optimization.ntop_mapping import NAMES, V2_NAMES, V2_IMPLICIT_NAMES
                names = NAMES
                if value.get("format") == "tm1.ntop-reverse-mapping/2":
                    names = V2_IMPLICIT_NAMES if value["include_implicit"] else V2_NAMES
                accepted = self.get(folder / "accepted.json")
                if (tuple(f["name"] for f in value["files"]) != names
                        or (accepted["preview"]["sample"].get("route") == "phase_v2") != (names != NAMES)
                        or value.get("warning_sha256") != accepted["task"].get("confirmed_warning_sha256")
                        or any(type(f["bytes"]) is not int or f["bytes"] <= 0 for f in value["files"])
                        or sum(f["bytes"] for f in value["files"]) > 512 << 20
                        or value["plan_sha256"] != accepted["task"]["plan_sha256"]):
                    reject("evidence_invalid")
                r.update(state="publishing", settled=False, staged=value)
            else:
                self.results.put(rid, dict(type=r["kind"], value=value))
                if r["kind"] == "preview" and "qc" in value:
                    stamp = value["stamp"]
                    source = stamp["source"]
                    if source["kind"] == "candidate" and value["source_dimension"] == 3:
                        self.quality.put(digest(source["pick"]), dict(
                            source_sha256=stamp["source_sha256"], config_sha256=stamp["config_sha256"],
                            result_sha256=stamp["result_sha256"],
                            metrics_sha256=stamp["metrics_sha256"], domain_mm=value["domain_mm"],
                            depth_source=value["depth_source"], phase_plan_sha256=value["phase_plan_sha256"],
                            plan_sha256=value["plan_sha256"], sample=value["sample"],
                            counts=value["sample"]["counts"], qc_sha256=digest(value["qc"]), qc=value["qc"],
                            ports=value["ports"],
                        ))
                        if "origin" in r:
                            from .study_report_facts import qc_summary, seal
                            ref = dict(kind="study", pick=source["pick"], **{k: stamp[k] for k in (
                                "config_sha256", "result_id", "result_sha256", "metrics_sha256")})
                            r["report_quality"] = qc_summary(json.loads(self.quality.entries[digest(source["pick"])]), ref)
                            r["report_quality_sha256"] = seal(r["report_quality"])
                if r["kind"] == "preview" and value.get("export_allowed", True):
                    adjoint = None
                    if "states" in value:
                        adjoint = {k: value.get(k) for k in (
                            "preview_token", "plan_sha256", "route", "export_allowed", "states", "design",
                            "warning_sha256", "watermark", "research_acknowledgment_sha256",
                        )}
                    self.previews[value["preview_token"]] = (
                        utc(value["expires_utc"]), value["plan_sha256"],
                        self.get(folder / "accepted.json")["task"], value.get("warning_sha256"),
                        notebooks.preview_info(value, data["summary"].get("plan_k"))
                        if not adjoint or value["states"]["handoff"] == "ready" else None, adjoint,
                    )
                elif r["kind"] == "seed":
                    self.seeds.add(value["base_sha256"])
                elif r["kind"] == "load" and value["mode"] == "locked":
                    self.locked = (value["study_token"], utc(value["expires_utc"]), folder,
                                   value["source"], value["result_id"])
                elif r["kind"] == "load" and value["mode"] == "editable":
                    self.origins.add(digest(value["source"]))
        self.save(r)
        if r["study_id"]:
            key = (r["study_id"], r["attempt_id"])
            if recovered:
                self._schedule_audit(key)
            else:
                try:
                    self.audits[key] = self.audit(*key)
                except Exception:
                    self.audits[key] = False
                    traceback.print_exc()
        self.active = None if r["settled"] else r["job"]

    def commit(self, r, folder, data, recovered):
        sid, aid = r["study_id"], r["attempt_id"]
        m = self.manifest(sid)
        if (
            m["revision"] not in (r["revision"], r["revision"] + 1)
            or m["last_attempt_id"] != aid
        ):
            reject("stale_revision")
        if r.get("adjoint_study"):
            accepted = self.get(folder / "accepted.json")
            parent = accepted["parent"]
            if (digest(accepted) != r["accepted_sha256"] or accepted["job"] != r["job"]
                    or accepted["revision"] != r["revision"] or accepted["attempt_id"] != aid
                    or accepted["study_id"] != sid or accepted["intent"] != r["intent"]
                    or m["family"] != "adjoint" or parent != m["parent"]):
                reject("evidence_invalid")
            if (m["revision"] == r["revision"]
                    and m["head"] != (dict(parent, revision=r["revision"]) if parent else None)):
                reject("stale_revision")
        if (folder / "commit.json").exists():
            c, accepted, e, view = checked_view(self.root, self.final, folder)
            if (
                accepted["job"] != r["job"]
                or accepted["intent"] != r["intent"]
                or accepted["attempt_id"] != aid
                or accepted["study_id"] != sid
                or c["state"] not in TERMINAL
            ):
                reject("evidence_invalid")
            if c["state"] in ("completed", "paused"):
                with pinned_tree(self.root, folder / "out", e["files"]):
                    pass
                r["error"] = None
                if r.get("adjoint_study"):
                    r["reason"] = view["reason"]
        else:
            if r.get("adjoint_study") and r["state"] == "interrupted":
                from tm1.applications.optimization.adjoint_study import recover_interrupted

                jobdir = self.service.history.job_dir(r["session_id"], r["job"]["job_id"])
                if r["cancel_requested"]:
                    r.update(state="cancelled", error=None)
                elif jobdir.exists() and (folder / "out/trace/head.json").exists():
                    _ensure_local_subtree(self.root, jobdir / "child.lock", allow_missing_tail=True)
                    with hold_lock(jobdir / "child.lock"):
                        try:
                            data = recover_interrupted(self.root, folder, accepted)
                        except (ProtocolError, ValueError, KeyError, TypeError, IndexError, FileNotFoundError):
                            r["error"] = problem("evidence_invalid")
                        else:
                            r.update(state="paused", reason="interrupted", error=None)
            if r["state"] in ("completed", "paused") or (data.get("summary") or {}).get(
                "partial_view"
            ):
                for name in META:
                    if (
                        _sha256_file_raw(folder / (name + ".json"))
                        != data["summary"][name + "_sha256"]
                    ):
                        reject("evidence_invalid")
            else:
                from tm1.applications.optimization.study_view import empty_view

                for name, doc in (
                    ("view.json", empty_view(None)),
                    ("evidence.json", dict(files=[])),
                ):
                    path = folder / name
                    if not path.exists():
                        self.put(path, doc, exclusive=True)
                    elif self.get(path) != doc:
                        if not r.get("adjoint_study"):
                            reject("evidence_invalid")
                        # Cancellation can win after the projection but before the terminal commit.
                        self.put(path, doc)
            if recovered and r["state"] in ("completed", "paused"):
                e = self.get(folder / "evidence.json")
                with pinned_tree(self.root, folder / "out", e["files"]):
                    pass
            c = dict(
                format=CONTRACT,
                attempt_id=aid,
                state=r["state"],
                updated_utc=now(),
                **{
                    k + "_sha256": _sha256_file_raw(folder / (k + ".json"))
                    for k in META
                },
            )
            self.put(folder / "commit.json", c, exclusive=True)
        if m["revision"] == r["revision"]:
            rev = m["revision"] + 1
            m.update(
                state=c["state"],
                revision=rev,
                updated_utc=c["updated_utc"],
                integrity="valid",
            )
            previous_head = next(
                (
                    row
                    for row in m["attempts"]
                    if row["attempt_id"] == m["head_attempt_id"]
                ),
                None,
            )
            m["attempts"] = [
                dict(
                    attempt_id=aid,
                    kind=r["kind"],
                    state=c["state"],
                    updated_utc=c["updated_utc"],
                ),
                *m["attempts"][:49],
            ]
            if (
                c["state"] not in ("paused", "completed")
                and m["head"]
                and not any(
                    row["attempt_id"] == m["head_attempt_id"] for row in m["attempts"]
                )
            ):
                m["attempts"][-1] = previous_head
            if c["state"] in ("paused", "completed"):
                m.update(
                    head_attempt_id=aid,
                    head=dict(
                        study_id=sid,
                        attempt_id=aid,
                        revision=rev,
                        evidence_sha256=c["evidence_sha256"],
                    ),
                )
            if m["head"]:
                m["head"]["revision"] = rev
            self.put(self.base / sid / "manifest.json", m)
        r.update(
            state=c["state"],
            revision=m["revision"],
            result=dict(type="record", item=self.tiny(m)),
        )

    def ack(self, q):
        r = self.by_job(q["job"])
        if r["kind"] != "export":
            reject("invalid")
        if r.get("ack") == q:
            return self.snapshot(r)
        if (
            r["state"] != "publishing"
            or self.active != r["job"]
            or q["plan_sha256"] != r["staged"]["plan_sha256"]
            or (q["outcome"] != "published" and q["provenance_sha256"] is not None)
            or (
                q["outcome"] == "published"
                and q["provenance_sha256"] != r["staged"]["files"][-1]["sha256"]
            )
        ):
            reject("stale_source")
        ok = q["outcome"] == "published"
        r.update(
            state="completed" if ok else "failed",
            settled=True,
            seq=r["seq"] + 1,
            ack=q,
            error=None
            if ok
            else problem("publish_unknown" if q["outcome"] == "unknown" else "io"),
        )
        r.pop("staged")
        self.save(r)
        self.active = None
        return self.snapshot(r)

    def by_job(self, job):
        r = self.request(job["request_id"])
        if not r or r["job"] != job:
            reject("not_found")
        return r

    def snapshot(self, r):
        if not r:
            return None
        jid = r["job"]["job_id"]
        if (
            jid in getattr(self, "deferred_audits", ())
            or jid in getattr(self, "deferred_settles", ())
            or r["job"]["request_id"] in getattr(self, "ntop_index_pending", ())
            or r.get("original_request_id") in getattr(self, "ntop_index_pending", ())
        ):
            self.retry_deferred()
            try:
                r = self.request(r["job"]["request_id"]) or r
            except Exception as error:
                if not _is_transient_io(error):
                    raise
        job = self.service.store.jobs.get(jid)
        if job and not r["settled"] and r["state"] != "publishing":
            snap = job.snapshot()
            state = snap["state"]
            if state in TERMINAL:
                state = "settling"
            elif snap["cancel_requested"] or snap["pause_requested"]:
                state = "stopping"
            sample = digest([state, snap["last_seq"], snap["latest"]])
            if r.get("sample") != sample:
                r.update(
                    sample=sample,
                    seq=r["seq"] + 1,
                    state=state,
                    last_seq=snap["last_seq"],
                    cancel_requested=snap["cancel_requested"],
                    pause_requested=snap["pause_requested"],
                    actions=snap["supported_actions"]
                    if state in ("submitted", "running") or (r.get("adjoint_study") and state == "stopping")
                    else [],
                )
                self.save(r)
            if r["kind"] == "ntop_build" and state == "settling":
                r["progress"] = dict(phase="auditing")
            else:
                r["progress"] = progress(snap)
        dto = {
            k: r[k]
            for k in (
                "job",
                "kind",
                "study_id",
                "attempt_id",
                "revision",
                "state",
                "settled",
                "seq",
                "last_seq",
                "pause_requested",
                "cancel_requested",
                "cpu_limit",
                "progress",
                "error",
            )
        }
        if r["kind"] == "ntop_build":
            dto["original_request_id"] = r["original_request_id"]
            if r["settled"] and r.get("error") and r["original_request_id"] in self.ntop_pending:
                try:
                    resume = notebooks.resume_code(self, r)
                except Exception as error:
                    if not _is_transient_io(error):
                        raise
                    resume = None
                if resume:
                    dto["error"] = dict(r["error"], recovery_code=resume)
            if "ack" in r:
                dto["build_ack"] = r["ack"]
                dto["build_proof"] = r["build_proof"]
                if r.get("resolution"):
                    dto["resolved"] = True
        if "staged" in r:
            dto["staged"] = r["staged"]
        dto.update(
            actions=[] if r["settled"] or r["state"] == "publishing" else r["actions"],
            warnings_zh=[],
            effective_threads=r["cpu_limit"] if r["state"] != "submitted" else None,
            result=self._result(r),
        )
        if r.get("adjoint_study"):
            dto["reason"] = r.get("reason")
            if dto["progress"]:
                dto["progress"] = dict(dto["progress"], supported_actions=dto["actions"])
        if r["study_id"] and r["settled"] and dto["result"]:
            try:
                m = self.manifest(r["study_id"])
                dto["result"] = dict(type="record", item=self.item(m, r["attempt_id"]))
            except Exception:
                dto["result"] = None
        return dto

class StudyRead(StudyStore):
    """Copy authorization on the service thread. Return cursor changes to the same thread."""

    def __init__(self, store):
        self.root, self.final, self.base, self.requests = store.root, store.final, store.base, store.requests
        self.software, self.hx, self.locked = store.software, store.hx, store.locked
        self.sid, self.generation, self.active = store.sid, store.generation, store.active
        self.read_tickets = store.read_tickets.copy()
        self.used_ticket = None
        self.pending_ticket = None
        self.audits = {key: value for key, value in store.audits.items() if not isinstance(value, Future)}
        self.invalid_requests = frozenset(store.invalid_requests)
        self.quality = copy.copy(store.quality)
        self.quality.entries = store.quality.entries.copy()
        self.cursors = store.cursors.copy()
        self.original = set(self.cursors)
        self.audit_requests = set()
        self.revisions = {}

    def schedule(self, m):
        for row in m["attempts"]:
            self.audit_requests.add((m["study_id"], row["attempt_id"]))

    def _issue_read_ticket(self, token, entry):
        self.pending_ticket = token, entry

    def manifest(self, sid, rev=None):
        m = super().manifest(sid, rev)
        if rev is not None:
            self.revisions[sid] = m["revision"]
        return m

    def finish(self, store, *, mesh, success):
        for key in self.audit_requests:
            if key not in store.audits:
                store._schedule_audit(key)
        if not success:
            return
        if self.used_ticket:
            if store._read_ticket(self.used_ticket) is not self.read_tickets[self.used_ticket]:
                reject("stale_source")
        elif mesh and (self.locked is None or self.locked is not store.locked
                       or self.locked[1] <= datetime.now(timezone.utc)):
            reject("stale_source")
        for sid, revision in self.revisions.items():
            store.manifest(sid, revision)
        if self.pending_ticket:
            if self.sid != store.sid or self.generation != store.generation:
                reject("stale_source")
            store._issue_read_ticket(*self.pending_ticket)
        for token in self.cursors.keys() - self.original:
            store.cursors[token] = self.cursors[token]
            if len(store.cursors) > 2048:
                store.cursors.pop(next(iter(store.cursors)))
