"""Run isolated jobs. Only the MCP host constructs these arguments."""

from contextlib import ExitStack
import os
from pathlib import Path

from tm1.applications.worker.study_security import digest, file_info, private_folder, read
from tm1.applications.worker.job_store import failed
from tm1.applications.worker.study_protocol import NonsmoothError

from .protocol import Rejected
from .workspace import atomic


def _stop(context):
    return context.control.cancel_check() or context.phase_cancel.cancelled()


def _execute(args, context, handler):
    from tm1.applications.optimization.phase_bundle import BundleError

    try:
        context.control.check_cancelled()
        summary = handler(args, context)
        context.control.check_cancelled()
        return dict(state="completed", outputs={}, summary=summary, error=None)
    except Exception as exc:
        if _stop(context):
            return dict(state="cancelled", outputs={}, summary={}, error=None)
        return failed(
            "failed",
            exc.code if isinstance(exc, BundleError) else "invalid",
            "The job did not pass validation.",
        )


def design_input(args):
    names = dict(
        T_in_hot_K="T_in_h",
        T_in_cold_K="T_in_c",
        P_in_hot_Pa="P_in_h",
        P_in_cold_Pa="P_in_c",
        mdot_hot_kg_s="mdot_h",
        mdot_cold_kg_s="mdot_c",
        Q_W="Q",
        dT_hot_K="dT",
        dP_hot_limit_frac="dPlim_h",
        dP_cold_limit_frac="dPlim_c",
    )
    request = dict(args, n_jobs=1)
    request["cases"] = [{names.get(k, k): v for k, v in row.items()} for row in args["cases"]]
    if "cell" in args:
        cell = args["cell"]
        request["cell"] = [cell[k] for k in ("topology", "L_cell_mm", "t_wall_mm")]
    if "nodes" in args:
        nodes = args["nodes"]
        request["nodes"] = dict(topo=nodes["topologies"], l=nodes["L_cell_mm"], t=nodes["t_wall_mm"])
    if "height_m" in args:
        request["height"] = request.pop("height_m")
    return request


def _design(args, context):
    from tm1.api import design_multi_fidelity

    report = design_multi_fidelity(args["request"], control=context.control)
    context.control.check_cancelled()
    folder = Path(args["output_dir"])
    folder.mkdir()
    atomic(folder / "design.json", report)
    ranked = [
        dict(config_id=row["config_id"], resized=row["resized"], **row["trace"][-1])
        for row in report["l1_candidates"]
    ]
    checks = [
        {
            key: entry[key]
            for key in (
                "config_id",
                "fine_check_status",
                "rank_3d",
                "track",
                "V_m3",
                "weight_kg",
                "fine_flip_reasons",
            )
            if key in entry
        }
        for entry in (report.get("verification_3d") or {}).get("candidates", [])
    ]
    return dict(
        format=report["format"],
        levels=dict(analytic=report["l0_total_candidates"], coarse=len(ranked), fine=len(checks)),
        ranked=ranked,
        checks=checks,
        omitted=report["l0_total_candidates"] - len(ranked),
        desktop_hx_v1=False,
    )


def multi_fidelity(args, context):
    return _execute(args, context, _design)


def continuous_fine(args, context):
    from tm1.applications.optimization.continuous_check import recompute
    from tm1.applications.worker.study_security import desktop_copies

    try:
        context.control.check_cancelled()
        source = Path(args["study_dir"])
        with desktop_copies(source.parent.parent, None, []):
            return recompute(source, Path(args["output_dir"]), args, context)
    except Exception:
        if _stop(context):
            return dict(state="cancelled", outputs={}, summary={}, error=None)
        return failed("failed", "invalid", "Cannot recompute the selected design.")


def selection(design):
    return dict(
        key=dict(index=design["index"], row_sha256=design["row_sha256"]),
        condition_id=design["condition_id"],
        grid=design["grid"],
        variant=design["variant"],
    )


def resolve_selection(folder, original, design, current):
    from tm1.applications.worker.study_api import resolve_design

    return resolve_design(folder, original, selection(design), current)


def adjoint_task(original):
    """Use the same canonical task as the standalone Study executor."""
    task = {k: v for k, v in original.items() if k not in ("config", "profile")}
    return dict(task, base=dict(config=original["config"], revision=0))


def phase_design(folder, original, design, report):
    """Select the same control field for admission and execution."""
    from tm1.applications.optimization.optimization_job import load_design
    from tm1.applications.optimization.study_view import batch_conditions

    index = design["index"]
    if original["kind"] == "adjoint":
        config, artifact, _ = resolve_selection(folder, adjoint_task(original), design, None)
        return config, artifact
    row = report["history"][index]
    if digest(row) != design["row_sha256"] or index not in report["pareto_indices"]:
        raise ValueError
    if original["kind"] == "continuous":
        config = load_design(folder, index, original["config"])["config"]
        cid = report["conditions"][0]["condition_id"]
        artifact = next((a for r, a, _ in batch_conditions(folder, row["directory"])
                         if r["condition_id"] == cid), None)
        if artifact is None:
            raise ValueError("Missing design condition")
    else:
        config, artifact, _ = resolve_selection(folder, original, design, original["config"])
    return config, artifact


def _source(args):
    from tm1.file_io.case_io import load_case_header

    if "config" in args:
        return dict(config=args["config"], source_kind="config", source_hashes={})
    folder = Path(args["source_dir"])
    hashes = dict(output_sha256=args["output_sha256"])
    accepted = {}
    report = None
    if "design" in args:
        design = args["design"]
        index = design["index"]
        report = read(folder / "optimization.json", 256 << 20)
        original = args["original"]
        config, artifact = phase_design(folder, original, design, report)
        case, run, case_id, result_id = artifact
        hashes.update(row_sha256=design["row_sha256"])
        accepted.update(index=index, original=original)
        kind = "design"
    else:
        case = run = folder
        config = args["run_config"]
        case_id = load_case_header(folder / "case.yaml", folder / "case.h5").case_id
        result_id = read(folder / "metrics.json")["source_result_id"]
        kind = "run"
    accepted["archive"] = dict(directory=run, case_dir=case, case_id=case_id, result_id=result_id)
    hashes.update(
        config_sha256=digest(config),
        result_sha256=file_info(run / "results.h5")["sha256"],
        metrics_sha256=file_info(run / "metrics.json")["sha256"],
    )
    return dict(config=config, source_kind=kind, source_hashes=hashes, accepted=accepted, report=report)


def _artifact(inputs):
    archive = inputs["accepted"]["archive"]
    return tuple(archive[k] for k in ("case_dir", "directory", "case_id", "result_id"))


def _adjoint_phase(args, inputs, cancel):
    from tm1.applications.optimization.adjoint_study import INPUT, phase_plan
    from tm1.applications.worker.study_protocol import validate_adjoint_export

    folder = Path(args["source_dir"])
    pick = selection(args["design"])
    pick["key"]["ref"] = args["study_ref"]
    task = dict(source=dict(kind="candidate", pick=pick), sample=args["sample"])
    plan = phase_plan(inputs["config"], task, read(folder / INPUT), folder, _artifact(inputs), cancel)
    if args.get("op") == "write":
        consent = args["consent"]
        validate_adjoint_export(consent, dict(plan.preview, preview_token=consent["preview_token"]))
        from datetime import datetime, timezone

        if datetime.now(timezone.utc) >= datetime.fromisoformat(args["expires_utc"]):
            raise Rejected("stale_source")
    return plan


def _bundle(args, context):
    from tm1.applications.optimization import phase_bundle as core
    from tm1.applications.optimization.export_ntop_csv import (
        continuous_export_input,
        export_standalone_csv_bundle,
    )

    inputs = _source(args)
    context.control.check_cancelled()
    sample = args["sample"]
    dest = Path(args["output_dir"])
    write = args.get("op") == "write"
    selection = {}
    if "design" in args:
        selection = dict(
            variant=args["design"]["variant"], config_sha256=inputs["source_hashes"]["config_sha256"]
        )
    if args.get("route") == "csv_v1":
        index = args["design"]["index"]
        counts = sample["counts"]
        continuous_export_input(inputs["report"], index, counts)
        plan = digest(["csv_v1", args["design"], counts])
        summary = dict(
            **selection,
            route="csv_v1",
            export_allowed=True,
            plan_sha256=plan,
            warning_sha256=None,
            warnings_zh=[],
            phase_sealed=False,
        )
        if write:
            if args.get("plan_sha256") != plan or args.get("confirmed_warning_sha256"):
                raise core.BundleError("stale_source")
            summary.update(export_standalone_csv_bundle(inputs["report"], index, dest, counts))
        return summary

    adjoint = args.get("original", {}).get("kind") == "adjoint"
    if adjoint:
        plan = _adjoint_phase(args, inputs, context.phase_cancel)
    else:
        plan = core.build_standalone_phase_plan(**inputs, sample=sample, cancel=context.phase_cancel, workers=1)
    pre = plan.preview
    qc = pre["qc"]
    summary = {
        key: pre[key]
        for key in (
            "plan_sha256",
            "phase_plan_sha256",
            "topology",
            "warnings_zh",
            "warning_sha256",
            "export_allowed",
            "estimated_bytes",
        )
    }
    summary.update(
        **selection,
        source_sha256=pre["stamp"]["source_sha256"],
        plan_K=plan.phase.iterations,
        include_implicit=pre["implicit"]["requested"],
        route="phase_v2",
        coverage=qc["coverage"],
        state=qc.get("state"),
        quality=qc,
        openings=qc.get("ports", []),
    )
    if summary["include_implicit"]:
        summary["implicit_check"] = pre["implicit"]
    if adjoint:
        for key in ("states", "design", "watermark", "disclaimer_zh", "research_acknowledgment_sha256", "reason_zh"):
            if key in pre:
                summary[key] = pre[key]
        summary["design_by_role"] = pre["certification"]["design_by_role"]
        summary["result_id"] = pre["stamp"]["result_id"]
    if write:
        if not pre["export_allowed"] or args.get("plan_sha256") != pre["plan_sha256"]:
            raise core.BundleError("stale_source")
        summary.update(
            core.write_phase_bundle(
                plan,
                dest,
                cancel=context.phase_cancel,
                confirmed_warning_sha256=args.get("confirmed_warning_sha256"),
                research_handoff=args.get("consent", {}).get("research_handoff", False),
                research_acknowledgment_sha256=args.get("consent", {}).get("research_acknowledgment_sha256"),
            )
        )
    return summary


def lattice_qc(args, context):
    return _execute(args, context, _bundle)


def phase_bundle(args, context):
    return _execute(args, context, _bundle)


def export_paraview(args, context):
    """Stream a verified official result to one exclusive workspace file."""
    from tm1.applications.optimization import phase_bundle as core
    from tm1.applications.worker.field_exchange import FieldExchange
    from tm1.file_io.metrics_io import load_metrics
    from tm1.file_io.result_io import open_result_fields
    from tm1.file_io.vtk_export import write_study_vtr

    inputs = _source(args)
    cfg = inputs["config"]
    artifact = _artifact(inputs)
    _, run, _, result_id = artifact
    zones = cfg.get("zones", {})
    grid_run = inputs["source_kind"] == "run" and zones.get("enabled") and zones["axis"] == "grid"
    stamp = core.verify_result(cfg, None if grid_run else core.field(cfg), artifact)
    if any(stamp[k] != inputs["source_hashes"][k] for k in ("metrics_sha256", "result_sha256")):
        raise Rejected("evidence_invalid")
    selected = args.get("design")
    official = None
    if selected and args["original"]["kind"] == "adjoint":
        from tm1.applications.optimization.adjoint_study import ROLES

        pick = selection(selected)
        official = inputs["report"]["official"][ROLES[selected["index"]]]
    elif selected:
        pick = dict(key=dict(index=selected["index"], row_sha256=selected["row_sha256"]),
                    condition_id=selected.get("condition_id", inputs["report"]["conditions"][0]["condition_id"]),
                    grid=selected.get("grid", "coarse"), variant=selected["variant"])
    else:
        pick = dict(key=dict(index=0), grid="run")
    pick["key"]["output_sha256"] = args["output_sha256"]
    design = dict(verified=stamp, study_result_id=result_id, config_sha256=digest(cfg), pick=pick)
    if official:
        design.update(role=official["role"], certification=inputs["report"]["certification"])
    check = context.control.check_cancelled
    options = args["options"]
    metrics = load_metrics(run / "metrics.json")
    dest = Path(args["output_dir"])
    target = dest / "result.vtr"
    stage = dest / ".result.vtr.part"
    with ExitStack() as stack:
        private_folder(stack, dest.parent.parent, dest)
        with open_result_fields(run / "results.h5", include_model_parameters=False) as reader:
            if len(reader.header.grid["axis_order"]) == 3:
                for side in "AB":
                    FieldExchange.validate_speed(reader, result_id, side, check)
            calibration = (official or reader.header.metadata).get("calibration_evidence")
            with stage.open("x+b") as stream:
                stack.callback(stage.unlink, missing_ok=True)
                info = write_study_vtr(
                    stream, reader, options, design=design, metrics=metrics, official=official,
                    calibration_sha256=calibration["overall"]["evidence_sha256"] if calibration else None,
                    cancel=check, budget=args["budget_bytes"],
                )
                stream.flush()
                os.fsync(stream.fileno())
        check()
        if os.name == "nt":
            stage.rename(target)
        else:
            os.link(stage, target)
    return dict(info, filename=target.name, artifact_id=dest.name, limitation_zh=info.get("limitation_zh"))


def _local_job(request, reader, send):
    """Keep Study control and consent out of the generic job.submit channel."""
    from threading import Event, Lock, Thread
    from tm1.applications.optimization import optimization_job
    from tm1.applications.worker.job_child import RouteContext
    from tm1.file_io.output_lock import hold_lock
    from tm1.physical_models.tpms_phase import cancel_flag
    from tm1.run_control.module_ports import RunControl

    cancel, pause, lock = Event(), Event(), Lock()
    phase = cancel_flag()
    token, interrupt_trial = None, False

    def register(value, *, trial=False):
        nonlocal token, interrupt_trial
        with lock:
            token, interrupt_trial = value, trial
            if token and (cancel.is_set() or trial and pause.is_set()):
                token.cancel()

    def control():
        while True:
            action = reader.read(1)
            with lock:
                if action == b"p":
                    pause.set()
                    if interrupt_trial and token:
                        token.cancel()
                else:
                    cancel.set()
                    if token:
                        token.cancel()
                    phase.cancel()
                    return

    def emit(kind, data):
        if kind == "update":
            send(dict(update=data))

    Thread(target=control, daemon=True).start()
    args, route = request["args"], request["route"]
    run = RunControl(cpu_threads=request["threads"], cancel_check=cancel.is_set)
    with ExitStack() as stack:
        if route in ("optimization.study", "optimization.resume"):
            out = Path(args["output_dir"])
            stack.enter_context(hold_lock(out.parent.parent / "tmp" / (out.name + ".lock")))
        ctx = RouteContext(run, pause.is_set, emit, stack, phase_cancel=phase, set_design_cancel=register)
        try:
            if route == "optimization.study":
                result = optimization_job.study(args, ctx)
            elif route == "optimization.resume":
                result = optimization_job.resume(args, ctx)
            else:
                handler = {"geometry.lattice_qc": _bundle, "geometry.phase_bundle": _bundle,
                           "result.paraview": export_paraview}[route]
                result = dict(state="completed", summary=handler(args, ctx))
        except Exception:
            if not cancel.is_set():
                raise
        if cancel.is_set():
            return dict(state="cancelled")
        return dict(state=result["state"], summary=result["summary"])


def _main():
    import json
    from .protocol import encode
    from .stdio_guard import private_pipes, write_all

    reader, writer = private_pipes()

    def send(data):
        write_all(writer, encode(data) + b"\n")

    try:
        send(dict(pid=os.getpid()))
        size = int.from_bytes(reader.read(4))
        if not 0 < size <= 4 << 20:
            return
        data = bytearray()
        while len(data) < size:
            block = reader.read(size - len(data))
            if not block:
                return
            data.extend(block)
        result = _local_job(json.loads(data), reader, send)
    except NonsmoothError as exc:
        result = dict(state="failed", error=dict(code=exc.code, nonsmooth=exc.details))
    except Exception as exc:
        code = getattr(exc, "code", None) or getattr(exc, "data", {}).get("code", "compute_failed")
        result = dict(state="failed", error=dict(code=code.removeprefix("study.")))
    send(result)


if __name__ == "__main__":
    _main()
