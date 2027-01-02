"""Run the adjoint Study and bind each accepted step to a durable prefix."""

from contextlib import ExitStack, contextmanager
from dataclasses import asdict
import os
from pathlib import Path
from time import monotonic
from uuid import uuid4

from tm1.applications.worker.case_config import require_executable
from tm1.applications.worker.study_protocol import (
    ADJOINT_REPORT_FORMAT as FORMAT,
    LIMITS,
    reject,
    validate_adjoint_job,
)
from tm1.applications.worker.study_security import digest, file_info, pinned_tree, publish_document, read, write_once
from tm1.file_io.file_snapshot import copy_verified_tree, snapshot_manifest
from tm1.file_io.output_lock import hold_lock
from tm1.run_control.cancellation import CancelledError

INPUT = "optimization-input.json"
REPORT = "optimization.json"
ROLES = ("baseline", "candidate")
MESSAGES = dict(
    preparing="准备伴随研究", primal="求解正向场", replay="检查接受点回放", adjoint="计算伴随梯度",
    line_search="搜索可行步长", checkpoint="已保存接受点", official_baseline="官方复算基线",
    official_candidate="官方复算候选", qc="检查候选的全体素几何", sealing="封存研究证据",
)


def _settings(task):
    from .adjoint_design import Settings

    opts, limits = task["adjoint"], task["smoothness"]
    return Settings(
        initial_mm=tuple(opts["initial_mm"]), t_min=opts["min_wall_mm"],
        r_L=opts["filter_radius_m"][0], r_t=opts["filter_radius_m"][1],
        pressure_factor=tuple(opts["pressure_factor"]), smooth_weight=opts["smooth_weight"],
        penalty=opts["penalty"], max_grad_L=limits.get("max_grad_L"), max_grad_t=limits.get("max_grad_t"),
        L_bounds=tuple(task["field_spec"]["L_bounds"]), t_bounds=tuple(task["field_spec"]["t_bounds"]),
    )


def _freeze(task, cpu, software):
    from . import adjoint_design as design

    cfg = require_executable(task["base"]["config"])[0]
    opts = task["adjoint"]
    problem = design.DesignProblem(_settings(task), base_config=cfg, field_spec=task["field_spec"],
                                   branch_policy=opts["branch_policy"], cpu_threads=cpu)
    solver = design.extensions.load("solver", os.environ.get("TPMSHX_NATIVE_SOLVER_EXTENSION"))
    policy = dict(problem.policy, coarea=design.coarea_identity(task["topology"]),
                  resources_sha256=design.resources_sha256(), solver_sha256=solver.sha256)
    if software is None:
        software = design._software(design._resolve_extensions())
    inputs = ["L-BFGS-B", asdict(problem.settings), problem.config.to_dict(), problem.actual_grid,
              policy, opts["steps"], opts["max_evaluations"]]
    frozen = dict(
        format=FORMAT, original=task, task_sha256=digest(task), actual_grid=list(problem.actual_grid),
        domain_m=list(problem.domain_m), cpu_limit=cpu, software=software, solver_policy=policy,
        model_sha256=digest(policy), design_input_sha256=digest(inputs), method="L-BFGS-B",
        objective_mode="adjoint_q_dp", units=design._UNITS,
        inlet_modes={side: "mass" if task["base"]["config"]["fluid_" + side]["mass_flow_kg_s"] is not None
                     else "velocity" for side in "AB"},
    )
    return frozen, problem, cfg


def _head(out):
    body = read(out / "trace/head.json")
    sha = body.pop("sha256")
    if (sha != digest(body) or not isinstance(body["entries"], list)
            or len(body["entries"]) > LIMITS["adjoint_max_steps"] + 1
            or type(body["used_budget"]) is not int or type(body["restart_count"]) is not int
            or not 0 <= body["restart_count"] <= body["used_budget"] <= LIMITS["adjoint_max_evaluations"]):
        reject("evidence_invalid")
    return body


def _step(trace, seq, entry):
    row = read(trace / f"step_{seq:04d}.json")
    if (digest(row) != entry["row_sha256"] or row["seq"] != seq or row["step"] != seq - 1
            or row["source"] != "geometry_surrogate_v1"
            or row.keys() & {"x", "controls_mm", "diagnostics", "key", "pick", "result_id"}):
        reject("evidence_invalid")
    return row


def trace_page(root, out, attempt_id, after_seq, limit, *, active):
    """Read one head. A concurrent commit cannot extend this page."""
    from tm1.applications.worker.history_store import _ensure_local_subtree, _require_local_regular_file

    trace = out / "trace"
    _ensure_local_subtree(root, trace, allow_missing_tail=active)
    entries = []
    if not active or (trace / "head.json").exists():
        _require_local_regular_file(root, trace / "head.json")
        entries = _head(out)["entries"]
    watermark = len(entries)
    if after_seq > watermark:
        reject("invalid", "request.after_seq")
    rows = []
    for seq in range(after_seq + 1, min(watermark, after_seq + limit) + 1):
        _require_local_regular_file(root, trace / f"step_{seq:04d}.json")
        rows.append(_step(trace, seq, entries[seq - 1]))
    return dict(attempt_id=attempt_id, watermark=watermark, last_committed_seq=watermark,
                rows=rows, has_more=after_seq + len(rows) < watermark)


def _prefix(out, frozen):
    """Check every immutable row and checkpoint, including all earlier vectors."""
    from . import adjoint_design as design

    head = _head(out)
    opts = frozen["original"]["adjoint"]
    if (not head["entries"] or head["input_sha256"] != digest(frozen)
            or len(head["entries"]) > opts["steps"] + 1 or head["used_budget"] > opts["max_evaluations"]):
        reject("evidence_invalid")
    rows, history = [], []
    previous = None
    for seq, entry in enumerate(head["entries"], 1):
        rows.append(_step(out / "trace", seq, entry))
        cp = design._read_checkpoint(read(out / "trace" / f"checkpoint_{seq:04d}.json"))
        last = cp["history"][-1]
        history.append(last)
        if (cp["checkpoint_sha256"] != entry["checkpoint_sha256"] or cp["history"] != history
                or design._summary(last) != rows[-1] or cp["trace_prefix_sha256"] != digest(rows)
                or cp["input_sha256"] != frozen["design_input_sha256"] or cp["solver_policy"] != frozen["solver_policy"]
                or cp["max_steps"] != opts["steps"] or cp["max_evaluations"] != opts["max_evaluations"]
                or cp["seq"] != seq or cp["step"] != seq - 1 or cp["best_step"] != seq - 1
                or cp["phase"] != "checkpoint" or cp["diagnostics"] != last["diagnostics"]
                or cp["curvature_reset"] is not (cp["restart_count"] > 0)
                or cp["controls_mm"] != last["controls_mm"] or cp["x"] != last["x"]
                or digest(cp["controls_mm"]) != last["control_sha256"] or cp["sampled_sha256"] != last["sampled_sha256"]
                or cp["evaluations"] != cp["used_budget"] or cp["used_budget"] != last["evaluation"]
                or not 0 < cp["used_budget"] <= head["used_budget"] or not 0 <= cp["restart_count"] <= head["restart_count"]
                or seq == 1 and (cp["parent_hash"] is not None or cp["restart_count"] != 0 or cp["used_budget"] != 1)
                or cp["objective"] != last["merit"] or last["feasible"] is not True
                or previous and (cp["used_budget"] <= previous["used_budget"]
                                 or cp["restart_count"] < previous["restart_count"]
                                 or cp["restart_count"] == previous["restart_count"]
                                 and cp["parent_hash"] != previous["checkpoint_sha256"])):
            reject("evidence_invalid")
        previous = cp
    if head["used_budget"] < opts["max_evaluations"]:
        design._restore(_charged_checkpoint(head, cp), frozen["design_input_sha256"], opts["steps"],
                        opts["max_evaluations"], _settings(frozen["original"]))
    return head, rows, cp


def _charged_checkpoint(head, cp):
    """Include trials and restart checks that did not add an accepted row."""
    count = head["restart_count"]
    if (head["used_budget"], count) == (cp["used_budget"], cp["restart_count"]):
        return cp
    body = dict(cp, evaluations=head["used_budget"], used_budget=head["used_budget"],
                restart_count=count, curvature_reset=count > 0,
                parent_hash=head["restart_from"] if count > cp["restart_count"] else cp["checkpoint_sha256"])
    body.pop("checkpoint_sha256")
    return dict(body, checkpoint_sha256=digest(body))


class Journal:
    def __init__(self, out, frozen, context, *, parent=None):
        self.out, self.context = out, context
        self.started = monotonic()
        self.opts = frozen["original"]["adjoint"]
        self.seq = 0
        self.replaying = parent is not None
        self.trial = False
        self.finished = False
        self.prior_ms = parent["history"][-1]["elapsed_ms"] if parent else 0
        if parent:
            self.head = _head(out)
            self.head.update(restart_count=parent["restart_count"] + 1, restart_from=parent["checkpoint_sha256"])
        else:
            (out / "trace").mkdir()
            self.head = dict(input_sha256=digest(frozen), entries=[], used_budget=0, restart_count=0,
                             restart_from=None, search_termination=None)
            self.save()

    def save(self):
        publish_document(self.out / "trace/head.json", dict(self.head, sha256=digest(self.head)),
                         staging=self.out.parent)

    def charge(self, count):
        if count != self.head["used_budget"] + 1 or count > self.opts["max_evaluations"]:
            reject("evidence_invalid")
        self.head["used_budget"] = count
        self.save()

    def accept(self, summary, controls_mm, checkpoint):
        seq = len(self.head["entries"]) + 1
        if (summary["seq"] != seq or summary["evaluation"] != self.head["used_budget"]
                or digest(controls_mm) != summary["control_sha256"] or controls_mm != checkpoint["controls_mm"]):
            reject("evidence_invalid")
        for name, doc in (("step", summary), ("checkpoint", checkpoint)):
            publish_document(self.out / "trace" / f"{name}_{seq:04d}.json", doc,
                             exclusive=True, staging=self.out.parent)
        self.head["entries"].append(dict(row_sha256=digest(summary), checkpoint_sha256=checkpoint["checkpoint_sha256"]))
        self.save()

    def stage(self, event):
        name = event["stage"]
        self.seq += 1
        n = len(self.head["entries"])
        count = self.head["used_budget"]
        can_pause = not self.finished and count < self.opts["max_evaluations"]
        if name == "checkpoint":
            self.replaying = False
        self.trial = bool(can_pause and n and not self.replaying and name == "primal")
        if self.context.set_design_cancel:
            self.context.set_design_cancel(self.token, trial=self.trial)
        a = self.context.adjoint_attempt or {}
        if self.context.emit:
            self.context.emit("update", dict(
                job=a.get("job"), attempt_id=a.get("attempt_id"), stage=name, seq=self.seq, message_zh=MESSAGES[name],
                evaluations=count, max_evaluations=self.opts["max_evaluations"], accepted_steps=max(0, n - 1),
                max_steps=self.opts["steps"], last_committed_seq=n, restart_count=self.head["restart_count"],
                curvature_reset=self.head["restart_count"] > 0, elapsed_ms=self.prior_ms + int((monotonic()-self.started)*1000),
                supported_actions=["cancel", "pause"] if can_pause else ["cancel"], percent=event.get("percent"),
            ))

    def pause(self):
        self.context.control.check_cancelled()
        return (self.head["used_budget"] < self.opts["max_evaluations"]
                and self.context.pause_check and self.context.pause_check())


def _qc_state(qc):
    from .phase_bundle import _certified
    if qc is None:
        return "not_run"
    if qc["failures"]:
        return "fail"
    if not _certified(qc):
        return "unresolved"
    return "warn" if qc["warnings"] else "pass"


def _quality(config, sample, cancel):
    from tm1.physical_models.tpms_phase import check_refinement, from_control_field
    from tm1.postprocess.lattice_qc import quality_check
    from . import phase_bundle as phase

    field = phase.field(config)
    plan = from_control_field(field, sample["counts"], delta=config["geometry"]["delta_levelset"],
                              workers=1, cancel=cancel)
    _, domain, depth = phase.domain(config, None)
    ports = phase.ports(config, domain)
    qc = quality_check(plan, ports=ports, min_wall_mm=sample["min_wall_mm"],
                       refinement=check_refinement(plan, field, cancel=cancel), cancel=cancel,
                       calibrated=phase.tpms(config, field)["geometry_model"] != "co2")
    return dict(sample=sample, counts=sample["counts"], domain_mm=domain, depth_source=depth, ports=ports,
                qc=qc, qc_sha256=digest(qc), phase_plan_sha256=plan.phase_plan_sha256, plan_sha256=None)


def phase_plan(cfg, task, accepted, source, artifact, cancel):
    """Bind candidate QC and the original qualification of both roles to the offline plan."""
    from tm1.applications.worker.study_protocol import research_acknowledgment_sha256
    from . import phase_bundle as phase
    from .adjoint_design import adjoint_certification

    original = accepted["original"]
    sample = dict(task["sample"])
    pick = task["source"]["pick"]
    if pick["key"]["index"] != 1 or sample.get("route") != "phase_v2":
        reject("unsupported")
    minimum = original["adjoint"]["min_wall_mm"]
    if sample.get("min_wall_mm") is None:
        sample["min_wall_mm"] = minimum
    if sample["min_wall_mm"] < minimum:
        reject("invalid", "task.sample.min_wall_mm")
    phase._validate_sample(sample)
    report = read(source / REPORT)
    roles = report["official"]
    row = roles["candidate"]
    field = phase.field(cfg)
    stamp = phase.verify_result(cfg, field, artifact)
    if (row["row_sha256"] != pick["key"]["row_sha256"] or row["config_sha256"] != digest(cfg)
            or stamp["result_id"] != row["result_id"] or not stamp["converged"]
            or report["certification"]["handoff_if_qc_passes"] == "disabled"):
        reject("handoff_disabled")
    stamp.update(source=task["source"], config_sha256=digest(cfg), source_sha256=file_info(source / REPORT)["sha256"],
                 role="candidate", source_step=row["source_step"], check=None, track=None, warnings_zh=[])
    # The official audit verified smoothness against the effective wall bound.
    # The phase builder's search-specific smoothness hook only accepts BO reports.
    spec = {k: v for k, v in cfg["zones"]["config"].items() if k != "x_decision"}
    hashes = dict(row["source_hashes"], row_sha256=row["row_sha256"], frozen_sha256=file_info(source / INPUT)["sha256"],
                  sampled_sha256=row["sampled_sha256"], control_sha256=row["control_sha256"],
                  parent_sha256=pick["key"]["ref"]["evidence_sha256"], smoothness=original["smoothness"],
                  smoothness_check=row["smoothness"], solver_policy=report["checkpoint"]["solver_policy"])
    plan = phase.build_phase_plan(
        cfg, field, *phase.domain(cfg, sample.get("extrusion_depth_mm")), sample, stamp, FORMAT,
        dict(original=dict(kind="adjoint", field_spec=spec), software=accepted["software"]), hashes, cancel=cancel,
    )
    preview = plan.preview
    cert = adjoint_certification(**roles, pressure_factor=original["adjoint"]["pressure_factor"],
                                 qc=_qc_state(preview["qc"]))
    terms = dict(states=cert["states"], design=cert["design"], watermark=cert["watermark"], certification=cert)
    if cert["watermark"]:
        terms["disclaimer_zh"] = "研究级实验交接。设计资格未通过。仅限离线研究，禁止直接用于制造或远端建模。"
    preview.update(terms, route="phase_v2")
    if not preview["export_allowed"] or cert["states"]["handoff"] not in ("ready", "research_only"):
        preview.update(export_allowed=False, preview_token=None)
        return plan
    for doc in (plan.mapping, plan.provenance):
        doc.pop("plan_sha256")
        doc.update(terms)
    phase._seal(plan, cancel)
    if preview["export_allowed"] and cert["states"]["handoff"] == "research_only":
        preview["research_acknowledgment_sha256"] = research_acknowledgment_sha256(preview["plan_sha256"])
    return plan


def _report(out, frozen, *, state, termination, checkpoint=None, official=None, quality=None, reason=None):
    from .adjoint_design import adjoint_certification

    head, rows, saved = _prefix(out, frozen)
    if ((state == "paused" and termination != "paused")
            or (state == "completed" and termination != head["search_termination"])
            or (state == "failed" and termination != "official_recompute_failed")):
        reject("evidence_invalid")
    charged = _charged_checkpoint(head, saved)
    if checkpoint is not None and digest(checkpoint) != digest(charged):
        reject("evidence_invalid")
    cp = checkpoint or charged
    roles = official or dict.fromkeys(ROLES)
    opts = frozen["original"]["adjoint"]
    if (quality is not None) != (roles["candidate"] is not None and opts["qc"] == "after_solve"):
        reject("evidence_invalid")
    if quality and (quality["row_sha256"] != roles["candidate"]["row_sha256"]
                    or quality["qc_sha256"] != digest(quality["qc"])
                    or quality["sample"]["min_wall_mm"] != opts["min_wall_mm"]):
        reject("evidence_invalid")
    cert = adjoint_certification(**roles, pressure_factor=frozen["original"]["adjoint"]["pressure_factor"],
                                 qc=_qc_state(quality and quality["qc"]))
    if state == "paused":
        cert["states"]["recompute"] = "pending"
    if quality:
        cert["qc_sha256"] = digest(quality)
    return dict(
        format=FORMAT, input_sha256=digest(frozen), state=state, stage="checkpoint" if state == "paused" else "sealing",
        termination=termination, reason=reason, history=rows, trace_sha256=digest(rows), checkpoint=cp,
        budget=dict(used_budget=cp["used_budget"], evaluations=cp["evaluations"], max_evaluations=cp["max_evaluations"],
                    accepted_steps=cp["step"], max_steps=cp["max_steps"]),
        restart_count=cp["restart_count"], curvature_reset=cp["curvature_reset"],
        official=roles, selected_index=1 if roles["candidate"] else None, certification=cert, quality=quality,
    )


def checked_report(out, original, state):
    """Rebuild the projection from the prefix and the two independent official archives."""
    from tm1.file_io.metrics_io import load_metrics
    from . import adjoint_design as design

    report, frozen = read(out / REPORT), read(out / INPUT)
    if (state not in ("completed", "paused", "failed") or frozen["format"] != FORMAT
            or frozen["original"] != original or frozen["task_sha256"] != digest(original)
            or frozen["model_sha256"] != digest(frozen["solver_policy"])
            or set(report["official"]) != set(ROLES)):
        reject("evidence_invalid")
    cp = report["checkpoint"]
    complete = state == "completed" and cp["step"] > 0 and report["termination"] != "no_feasible_ascent"
    if complete:
        base = require_executable(original["base"]["config"])[0]
        settings = design._settings(_settings(original), base, original["field_spec"])
        for index, role in enumerate(ROLES):
            row = report["official"][role]
            point = cp["history"][-1 if index else 0]
            cfg = design.compute_config(settings, point["controls_mm"], base_config=base)
            directory = out / "official" / role
            metrics = load_metrics(directory / "metrics.json")
            verified = design._read_official(directory, cfg, row["case_id"], row["result_id"], metrics.result_id, None)
            verified.update(
                role=role, index=index, source_step=point["step"], source="official", condition_id="base",
                grid="coarse", variant="field", solver_sha256=frozen["solver_policy"]["solver_sha256"],
                smoothness=design.field_smoothness.validate_decision(point["controls_mm"], settings.spec,
                                                                    design._domain(cfg), settings.limits),
            )
            if (digest(verified) != row["row_sha256"] or digest(dict(verified, row_sha256=row["row_sha256"])) != digest(row)
                    or row["actual_grid"] != frozen["actual_grid"] or row["control_sha256"] != point["control_sha256"]
                    or row["sampled_sha256"] != point["sampled_sha256"]):
                reject("evidence_invalid")
    elif any(v is not None for v in report["official"].values()):
        reject("evidence_invalid")
    expected = _report(out, frozen, state=state, termination=report["termination"], reason=report["reason"],
                       official=report["official"], quality=report["quality"], checkpoint=cp)
    if digest(report) != digest(expected):
        reject("evidence_invalid")
    return report


@contextmanager
def _private_stage(out):
    from . import adjoint_design as design

    stage, marker, lock = design._stage_paths(out, uuid4().hex)
    try:
        with hold_lock(lock):
            stage.mkdir(mode=0o700)
            info = stage.lstat()
            write_once(marker, dict(format=design._STAGE_FORMAT, target_name=out.name, stage_name=stage.name,
                                    stage_dev=info.st_dev, stage_ino=info.st_ino, pid=os.getpid()))
            yield stage
    finally:
        design._reclaim_abandoned_stages(out)


def recover_interrupted(root, folder, accepted):
    """Recover only the durable head. The caller owns child.lock."""
    from tm1.applications.worker.study_api import seal_attempt
    from .adjoint_design import _reclaim_abandoned_stages

    out = folder / "out"
    _reclaim_abandoned_stages(out)
    with pinned_tree(root, out):
        frozen = read(out / INPUT)
        if (frozen["original"] != accepted["original"] or frozen["cpu_limit"] != accepted["cpu_limit"]
                or frozen["software"] != accepted["software"] or frozen["format"] != FORMAT
                or frozen["task_sha256"] != digest(accepted["original"])
                or frozen["model_sha256"] != digest(frozen["solver_policy"])):
            reject("evidence_invalid")
        report = _report(out, frozen, state="paused", termination="paused", reason="interrupted")
    # Keep an unpublished pair or official directory private. Do not copy it on restart.
    next_seq = len(report["history"]) + 1
    for path in (out / "official", out / "trace" / f"step_{next_seq:04d}.json",
                 out / "trace" / f"checkpoint_{next_seq:04d}.json"):
        if path.exists():
            path.rename(folder / f".uncommitted-{uuid4()}")
    publish_document(out / REPORT, report, staging=folder)
    with ExitStack() as stack:
        return seal_attempt(root, folder, accepted, dict(state="paused", outputs={}), stack)


def _restore(source, out, frozen):
    manifest = snapshot_manifest(source, independent=True)
    if digest(read(source / INPUT)) != digest(frozen):
        reject("build_changed")
    parent = checked_report(source, frozen["original"], "paused")
    with _private_stage(out) as tmp:
        target = tmp / "copy"
        copy_verified_tree(source, target, manifest, exclude=REPORT)
        head, _, cp = _prefix(target, frozen)
        if _charged_checkpoint(head, cp) != parent["checkpoint"] or digest(read(target / INPUT)) != digest(frozen):
            reject("evidence_invalid")
        target.rename(out)
    return parent["checkpoint"]


def _run(journal, frozen, problem, cfg, parent):
    from . import adjoint_design as design

    opts, out, context = journal.opts, journal.out, journal.context
    cp = parent
    termination = journal.head["search_termination"]
    if termination is None and journal.head["used_budget"] >= opts["max_evaluations"]:
        termination = "evaluation_budget"
    if termination is None:
        try:
            run = design.optimize_design(
                problem.settings, base_config=cfg, field_spec=frozen["original"]["field_spec"],
                branch_policy=opts["branch_policy"], cpu_threads=frozen["cpu_limit"], steps=opts["steps"],
                max_evaluations=opts["max_evaluations"], resume_state=parent, cancel_token=journal.token,
                on_stage=journal.stage, on_evaluation=journal.charge, on_accepted=journal.accept,
                pause_check=journal.pause,
            )
        except CancelledError:
            if not journal.token.is_set() or not journal.head["entries"] or not journal.pause():
                raise
            journal.stage(dict(stage="checkpoint"))
            return _report(out, frozen, state="paused", termination="paused")
        context.control.check_cancelled()
        cp, termination = run.checkpoint, run.termination
        if termination == "paused":
            if not journal.pause() or journal.token.is_set():
                raise CancelledError()
            return _report(out, frozen, state="paused", termination=termination, checkpoint=cp)
        baseline, candidate = run.baseline_config, run.candidate_config
        points = run.first, run.best
    else:
        # A crash after the final trial only requires a fresh official stage.
        journal.head = _head(out)
        points = tuple(design._baseline(problem, row) for row in (cp["history"][0], cp["history"][-1]))
        baseline = design._with_controls(problem.config, points[0].controls)
        candidate = design._with_controls(problem.config, points[1].controls) if cp["step"] else None
    journal.finished = True
    journal.head.update(search_termination=termination)
    journal.save()
    if termination == "no_feasible_ascent":
        candidate = None
    quality = None
    with _private_stage(out) as tmp:
        stage = tmp / "official"
        try:
            records = design.official_recompute(
                baseline, candidate, stage, cancel=journal.token, progress_cb=journal.stage, points=points,
                pressure_factor=problem.settings.pressure_factor, source_step=cp["step"],
                smoothness=problem.settings.limits, cpu_threads=frozen["cpu_limit"],
            )
        except (ValueError, RuntimeError) as error:
            context.control.check_cancelled()
            context.cause = error
            journal.stage(dict(stage="sealing"))
            return _report(out, frozen, state="failed", termination="official_recompute_failed",
                           checkpoint=cp, reason="official_recompute_failed")
        official = {role: records[role] for role in ROLES}
        if candidate is not None and opts["qc"] == "after_solve":
            journal.stage(dict(stage="qc"))
            sample = dict(route="phase_v2", sampling="boundaries", counts=[33, 17, 17],
                          min_wall_mm=opts["min_wall_mm"])
            quality = _quality(official["candidate"]["config"], sample, context.phase_cancel)
            quality.update(row_sha256=official["candidate"]["row_sha256"],
                           **official["candidate"]["source_hashes"])
        context.control.check_cancelled()
        if candidate is not None:
            stage.rename(out / "official")
    journal.stage(dict(stage="sealing"))
    return _report(out, frozen, state="completed", termination=termination, checkpoint=cp,
                   official=official, quality=quality)


def execute(args, context):
    """Dispatch before search setup. Each resume owns a new output tree."""
    from .adjoint_design import DesignCancel

    out = Path(args["output_dir"]).resolve()
    if out.exists():
        reject("stale_source")
    attempt = context.adjoint_attempt or {}
    source = None
    if "checkpoint_file" in args:
        path = Path(args["checkpoint_file"])
        if path.name != REPORT or set(args) - {"output_dir", "checkpoint_file", "workers"} or args.get("workers", 1) != 1:
            reject()
        source = path.parent
        task = read(source / INPUT)["original"]
        if attempt and (task != attempt["original"] or attempt["parent"] != attempt["task"]["ref"]):
            reject("stale_source")
    else:
        validate_adjoint_job(args)
        task = {k: v for k, v in args.items() if k not in ("workers", "output_dir", "config")}
        task["base"] = dict(config=args["config"], revision=attempt.get("original", {}).get("base", {}).get("revision", 0))
        if attempt and task != attempt["original"]:
            reject("stale_source")
    context.control.check_cancelled()
    token = DesignCancel()
    with ExitStack() as stack:
        if context.set_design_cancel:
            context.set_design_cancel(token)
            stack.callback(context.set_design_cancel, None)
            context.control.check_cancelled()
        frozen, problem, cfg = _freeze(task, context.control.native_cpu_threads(), attempt.get("software"))
        context.control.check_cancelled()
        if source is None:
            out.mkdir(parents=True)
            publish_document(out / INPUT, frozen, staging=out.parent, exclusive=True)
            parent = None
        else:
            parent = _restore(source, out, frozen)
        context.output_directory = out
        journal = Journal(out, frozen, context, parent=parent)
        journal.token = token
        report = _run(journal, frozen, problem, cfg, parent)
        context.control.check_cancelled()
        publish_document(out / REPORT, report, staging=out.parent, exclusive=True)
        error = None
        if report["state"] == "failed":
            error = dict(code="study.evidence_invalid", message="官方复算或结果回读失败。", details={})
        return dict(state=report["state"], outputs=dict(input=str(out / INPUT), report=str(out / REPORT)),
                    summary=dict(termination=report["termination"], budget=report["budget"]), error=error)
