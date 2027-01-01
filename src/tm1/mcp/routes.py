"""Run the four isolated Worker routes. Only the MCP host constructs these arguments."""

from pathlib import Path

from tm1.applications.worker.study_security import digest, file_info, read
from tm1.applications.worker.job_store import failed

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


def parametric_design(folder, original, design, current):
    from tm1.applications.worker.study_api import resolve_design

    pick = dict(
        key=dict(index=design["index"], row_sha256=design["row_sha256"]),
        condition_id=design["condition_id"],
        grid=design["grid"],
        variant=design["variant"],
    )
    return resolve_design(folder, original, pick, current)


def phase_design(folder, original, design, report):
    """Select the same control field for admission and execution."""
    from tm1.applications.optimization.optimization_job import load_design
    from tm1.applications.optimization.study_view import batch_conditions

    index = design["index"]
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
        config, artifact, _ = parametric_design(folder, original, design, original["config"])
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
    if write:
        if not pre["export_allowed"] or args.get("plan_sha256") != pre["plan_sha256"]:
            raise core.BundleError("stale_source")
        summary.update(
            core.write_phase_bundle(
                plan,
                dest,
                cancel=context.phase_cancel,
                confirmed_warning_sha256=args.get("confirmed_warning_sha256"),
            )
        )
    return summary


def lattice_qc(args, context):
    return _execute(args, context, _bundle)


def phase_bundle(args, context):
    return _execute(args, context, _bundle)
