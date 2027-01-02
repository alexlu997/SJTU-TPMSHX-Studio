"""Dispatch closed study requests and run the private child adapter."""

from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import secrets
import traceback

from tm1.applications.protocol.framing import ProtocolError
from tm1.run_control.cancellation import CancelledError
from . import ntop_build as notebooks
from .case_config import decode_archived
from .history_store import (
    _pin_members,
    _resolve_root_final_path,
    _sha256_file_raw,
    open_verified_archive_outputs,
)
from .job_store import compact, failed, publish
from .study_protocol import ADJOINT_DEFAULTS, ADJOINT_REPORT_FORMAT, CONTRACT, LIMITS, NonsmoothError, reject
from .study_security import (
    check_hdf,
    desktop_copies,
    digest,
    pinned_tree,
    read,
    relative,
)
from .study_store import META, bo_enabled, checked_view, software


TOKEN_TTL = timedelta(minutes=10)


def design_read(studies, request, *, exchange, export=None):
    """Keep the verified archive pinned until the last array has been copied."""
    keys = ("study_token", "pick", "config_sha256", "expected_result_id")
    resolve = studies.with_resolved_design
    if request["op"] != "export_paraview" and request["study_token"] in studies.read_tickets:
        resolve = studies.resolve_read_ticket
    with resolve(**{k: request[k] for k in keys}) as design:
        op = request["op"]
        pick = design["pick"]
        common = dict(source="study", pick=pick, pick_sha256=digest(pick),
                      config_sha256=design["config_sha256"], result_id=design["study_result_id"])
        if op == "cached_quality":
            return dict(common, quality=studies.quality_for(design))
        if design["artifact"] is None:
            if op == "export_paraview":
                reject("unsupported")
            return dict(common, available=False, reason="screening", descriptor=None)
        job = design["producer_job_id"]
        run = design["artifact"][1]
        args = job, run / "results.h5", run / "metrics.json", common["result_id"]
        stamp = design["verified"]
        if op == "export_paraview":
            return export(*args, stamp=stamp, design=dict(design, quality=studies.quality_for(design)))
        if op == "export_field_group":
            desc = exchange.verified_group(*args, request["group"])
        else:
            desc = exchange.verified_block(*args)
        return dict(common, available=True, producer_job_id=job, result_sha256=stamp["result_sha256"],
                    metrics_sha256=stamp["metrics_sha256"], descriptor=desc)


def adjoint_caps(service):
    from tm1.cpp_interface import extensions

    native = {}
    phase = False
    if service.studies.hx and getattr(service, "host", None):
        try:
            native = extensions.adjoint_capabilities(service.host["native_library"])
        except (ImportError, RuntimeError, OSError):
            pass
        try:
            extensions.require_phase_capability()
            phase = True
        except (ImportError, RuntimeError, OSError):
            pass
    enabled = bool(native.get("supports_cancel") and 3 in native["dimensions"]
                   and "frozen" in native["preconditioners"])
    limits = dict(native.get("limits", {}))
    limits.update({k: v for k, v in LIMITS.items() if k.startswith("adjoint_") or k in ("control_axis", "decision_dim")})
    return dict(
        enabled=enabled, reason_zh=None if enabled else "当前求解器不支持三维伴随研究。",
        interface_version=native.get("interface_version"), fluids=list(native.get("fluids", ())),
        energy_models=list(native.get("energy_models", ())), preconditioners=list(native.get("preconditioners", ())),
        dimensions=[3] if enabled else [], topologies=["Gyroid", "Diamond"] if enabled else [],
        inlet_modes=["mass", "velocity"] if enabled else [], limits=limits, default_settings=ADJOINT_DEFAULTS,
        trace=service.studies.hx, readonly_design=service.studies.hx, certification=enabled,
        research_handoff=enabled and phase, phase_v2=phase,
    )


def caps(service):
    from tm1.applications.design import defaults as design
    from tm1.applications.optimization import parametric_objectives as space
    from tm1.applications.optimization.study_view import available

    store = service.studies
    features = {
        name: available()
        for name in (
            "quick",
            "quick_verify",
            "parametric",
            "continuous",
            "sobol",
            "fine",
            "continuous_fine",
            "ntop",
        )
    }
    features["bo"] = available(
        bo_enabled(store.software),
        "缺少离线 CPU 版 PyTorch 或 BoTorch 依赖，请安装完整版本或选择 Sobol 采样。",
    )
    field = dict(
        n_ctrl_x=3,
        n_ctrl_y=3,
        symmetric_y=False,
        spline_order=2,
        L_bounds=[4.0, 8.0],
        t_bounds=[0.3, 0.6],
    )
    nodes = design.NODES
    defaults = dict(
        nodes=dict(
            topologies=nodes["topo"], L_cell_mm=nodes["l"], t_wall_mm=nodes["t"]
        ),
        topologies=nodes["topo"],
        quick_fluids=list(design._QUICK_FLUIDS),
        prop_models=["const", "mean"],
        k_s_W_mK=design.K_STEEL,
        rho_s_kg_m3=design.RHO_S,
        prop_model=design.DEFAULT_PROP_MODEL,
        arrangement=design.DEFAULT_ARRANGEMENT,
        min_cells_per_axis=space.DEFAULT_MIN_CELLS_PER_AXIS,
        min_port_width_m=space.DEFAULT_MIN_PORT_WIDTH_M,
        solid_density_kg_m3=space.DEFAULT_SOLID_DENSITY_KG_M3,
        material_label=space.DEFAULT_SOLID_MATERIAL_LABEL,
        field_2d=field,
        field_3d=dict(field, n_ctrl_z=3),
        search=dict(method="qlognehvi", n_init=8, n_iter=4, q_batch=1, seed=42),
    )
    limits = dict(LIMITS)
    if service.history.hx:
        from tm1.postprocess.lattice_qc import MAX_VOXELS, MAX_BYTES
        from tm1.physical_models.nu_correlations import sco2_effective_nu_config
        from tm1.preprocess.desktop_hx import resources_sha256
        limits.update(max_phase_points=LIMITS["max_export_points"], max_implicit_points=LIMITS["max_export_points"],
                      max_package_bytes=MAX_BYTES, max_qc_voxels=MAX_VOXELS, token_ttl_s=int(TOKEN_TTL.total_seconds()))
        defaults.update(quick_fluids=["air", "water", "sco2", "co2"], desktop_hx_v1=True,
                        parameter_version=sco2_effective_nu_config().parameter_version, resources_sha256=resources_sha256())
        features.update(desktop_hx_v1=available(), phase_v2=available(), study_mesh=available(), study_fields=available(),
                        spline_gradient_v1=available(), full_3d=available(), phase_qc=available(), implicit=available())
    store.retry_deferred()
    if store.recovering:
        owner = "recovering"
    elif store.active:
        try:
            active_state = store.by_job(store.active)["state"]
            owner = "publishing" if active_state == "publishing" else "study"
        except Exception as exc:
            from .study_store import _is_transient_io

            if not _is_transient_io(exc):
                raise
            owner = "study" if store.is_in_flight_active() else "recovering"
    elif service.children:
        owner = "run"
    else:
        owner = "idle"
    return dict(
        contract=CONTRACT,
        owner=owner,
        active=store.active,
        features=features,
        limits=limits,
        defaults=defaults,
        adjoint=adjoint_caps(service),
        **({"ntop_build_v1": notebooks.capabilities(store)} if store.hx else {}),
    )


def ntop_bind(service, request):
    try:
        return notebooks.bind(service.studies, request)
    finally:
        request.clear()


def ntop_publish_ack(service, request):
    try:
        return notebooks.ack(service.studies, request)
    except ProtocolError as exc:
        if exc.data["code"].startswith("study."):
            raise
        from .study_store import _is_transient_io

        if _is_transient_io(exc):
            reject("io")
        raise
    except Exception as exc:
        from .study_store import _is_transient_io

        if _is_transient_io(exc):
            reject("io")
        raise


def ntop_recover(service, request):
    store = service.studies
    try:
        return notebooks.recover(store, request)
    except ProtocolError as exc:
        if exc.data["code"].startswith("study."):
            raise
        from .study_store import _is_transient_io

        if _is_transient_io(exc):
            reject("io")
        raise
    except Exception as exc:
        from .study_store import _is_transient_io

        if _is_transient_io(exc):
            reject("io")
        raise
    finally:
        rid = request.get("recovery_id")
        if rid and (store.active or {}).get("request_id") != rid:
            notebooks.release_binding(store, rid)


def dispatch(service, request):
    store = service.studies
    op = request.get("op")
    try:
        if op in ("report_facts", "report_basis"):
            from .study_report_facts import report_read

            result = report_read(store, request)
        elif op == "report_plan":
            result = store.report_plan(request["task"])
        elif op == "report_submit":
            result = store.submit(request)
        elif op == "report_lookup":
            result = store.report_lookup(request["request_id"])
        elif op == "caps":
            result = caps(service)
        elif op == "list":
            result = store.listing(request)
        elif op == "open":
            result = store.open(request)
        elif op == "detail":
            result = store.get_detail(request["key"])
        elif op == "trace":
            result = store.trace(request)
        elif op == "open_design":
            result = store.open_design(request["pick"])
        elif op == "lookup":
            result = store.snapshot(store.request(request["request_id"]))
        elif op == "submit":
            try:
                result = store.submit(request)
            finally:
                rid = request["request_id"]
                if request["task"]["kind"] in notebooks.KINDS and (store.active or {}).get("request_id") != rid:
                    notebooks.release_binding(store, rid)
        elif op is None and "outcome" in request:
            result = store.ack(request)
        else:
            r = store.by_job(request["job"])
            if op == "control":
                if request["action"] == "cancel" and r.get("adjoint_study") and r["settled"]:
                    return store.snapshot(r)
                if (
                    store.active != request["job"]
                    or request["action"] not in store.snapshot(r)["actions"]
                ):
                    reject("action_unsupported")
                if r["kind"] in notebooks.KINDS or (r.get("adjoint_study") and request["action"] == "cancel"):
                    r["cancel_requested"] = True
                    store.save(r)
                service.action(request["job"]["job_id"], request["action"])
            result = store.snapshot(r)
        if len(compact(result).encode()) > 2 * 1024**2:
            reject("capacity")
        return result
    except ProtocolError as exc:
        if exc.data["code"].startswith("study."):
            raise
        from .study_store import _is_transient_io

        if _is_transient_io(exc):
            reject("io")
        code = exc.data["code"]
        if code in ("history.cpu_unavailable", "history.capacity"):
            reject("capacity")
        if code.startswith(("history.", "result.")):
            reject("stale_source")
        reject("evidence_invalid")
    except Exception as exc:
        from .study_store import _is_transient_io

        if _is_transient_io(exc):
            reject("io")
        if request.get("task", {}).get("kind") not in notebooks.KINDS:
            traceback.print_exc()
        reject("evidence_invalid")


def optimize(task, source, out, context):
    from tm1.applications.optimization import optimization_job as opt

    kind = task["kind"]
    opts = dict(output_dir=str(out), workers=1)
    if kind == "resume":
        return opt.resume(
            dict(opts, checkpoint_file=str(source / "optimization.json")), context
        )
    if kind == "adjoint":
        args = {k: v for k, v in task.items() if k != "base"}
        return opt.study(dict(args, config=task["base"]["config"], **opts), context)
    if kind == "fine":
        return opt.fine_check(
            dict(
                opts,
                study_dir=str(source),
                design_index=task["key"]["index"],
                mode="single",
                expected_revision=task["recommendation_revision"],
                fine_grid=task["fine_grid"],
            ),
            context,
        )
    cfg = decode_archived(task["base"]["config"])[0]
    cfg = replace(cfg, geometry=replace(cfg.geometry, tpms=task["topology"]))
    if kind == "parametric":
        args = opt.parametric_study_arguments(
            cfg,
            task["conditions"],
            task["parametric_space"],
            task["parametric_requirements"],
            **task["search"],
        )
    else:
        args = opt.study_arguments(
            cfg,
            task["conditions"],
            task["field_spec"],
            mass_requirements=task["mass_requirements"],
            smoothness=task.get("smoothness"),
            **task["search"],
        )
    return opt.study(dict(args, **opts), context)


def resolve_design(folder, original, pick, current=None):
    if original["kind"] == "adjoint":
        from tm1.applications.optimization.adjoint_study import ROLES, checked_report

        index = pick["key"]["index"]
        if (type(index) is not int or index not in (0, 1)
                or (pick["condition_id"], pick["grid"], pick["variant"]) != ("base", "coarse", "field")):
            reject("stale_source")
        role = ROLES[index]
        row = checked_report(folder, original, "completed")["official"][role]
        if row is None or row["row_sha256"] != pick["key"]["row_sha256"]:
            reject("stale_source")
        path = folder / "official" / role
        return row["config"], (path, path, row["case_id"], row["result_id"]), None
    if original["kind"] == "quick":
        from tm1.applications.design.desktop_design import resolve

        if original.get("desktop_hx_v1") and pick["grid"] != "screening":
            from tm1.applications.design import record, verify_3d
            from tm1.file_io.case_io import load_case as load_quick
            from tm1.data_types.portable_data import mutable_data as thaw
            data = record.read(folder / record.FILE_NAME)
            i = pick["key"]["index"]
            raw = data["rows"][i]
            if digest(raw) != pick["key"]["row_sha256"] or data["partial"]:
                reject("stale_source")
            from tm1.applications.design.report import match_full_3d_candidates

            if original.get("evaluation") == "full_3d":
                designs = [record.design(row) for row in data["rows"]]
                matched = match_full_3d_candidates(designs, data["verification_3d"])
                if matched is None or i not in matched:
                    reject("stale_source")
                candidate = matched[i]
                identity = candidate["config_id"]
            else:
                d_obj = record.design(raw)
                identity = verify_3d.cid(d_obj)
                matches = [c for c in data["verification_3d"]["candidates"] if c["config_id"] == identity]
                if len(matches) != 1:
                    reject("stale_source")
                candidate = matches[0]
                if (candidate["Lx_m"], candidate["s_m"], candidate["height_m"]) != (
                    d_obj.Lx, d_obj.s, d_obj.height or d_obj.s
                ):
                    reject("stale_source")
            grid = pick["grid"]
            condition = next(r for r in candidate[grid + "_conditions"] if str(r["case"]) == pick["condition_id"])
            prefix = (f'cand_{candidate["screening_rank"] - 1:02d}' if grid == "coarse"
                      else f'rank_{candidate["rank_3d"]:02d}')
            directory = folder / "fields" / (prefix + "_" + identity) / grid / f'case_{condition["case"]}'
            saved = load_quick(directory / "case.yaml")
            if saved.case_id != condition["case_id"]:
                reject("stale_source")
            cfg = thaw(saved.config_snapshot)
            artifact = (directory, directory, saved.case_id, condition["result_id"])
        else:
            cfg, artifact = resolve(folder, original, pick)
        return cfg, artifact, None

    from tm1.applications.optimization import optimization_job as opt
    from tm1.applications.optimization.study_view import batch_conditions
    from tm1.applications.optimization.multi_condition import (
        _check_saved_condition,
        saved_condition_config,
    )
    from tm1.data_types.compute_config import ZoneInputConfig
    from tm1.data_types.portable_data import mutable_data
    from tm1.file_io.case_io import load_case

    report = read(folder / "optimization.json", 256 * 1024**2)
    i = pick["key"]["index"]
    cand = report["history"][i]
    if i != cand["index"] or digest(cand) != pick["key"]["row_sha256"]:
        reject("stale_source")
    cid = pick["condition_id"]
    grid = pick["grid"]
    rel = cand["directory"]
    current = current or original["base"]["config"]
    if original["kind"] == "parametric":
        doc = opt._load_parametric_design(
            folder,
            report,
            i,
            current,
            condition_id=cid,
            grid=grid,
            requested_variant=pick["variant"],
        )
        cfg = doc["config"]
        if pick["variant"] == "rounded":
            from tm1.applications.optimization.pareto_io import audited_parametric_data

            audit, _ = audited_parametric_data(report, folder)
            fc = audit["audited_fine_checks"][i]
            rel = (
                fc["directory"]
                if grid == "fine"
                else fc["rounding"]["coarse_rounded_directory"]
            )
    else:
        from tm1.applications.optimization.export_ntop_csv import (
            continuous_export_input,
        )

        continuous_export_input(report, i, [1] * report["dimension"])
        from tm1.applications.optimization.multi_condition_optimizer import validate_continuous_search
        validate_continuous_search(read(folder / "optimization-input.json"), report, original)
        basis = decode_archived(current)[0].to_dict()
        basis["geometry"]["tpms"] = original["topology"]
        cfg = opt.load_design(folder, i, basis)["config"]
        if grid == "fine":
            rel = report["continuous_checks"][str(i)]["directory"]
    row, artifact, _ = next(
        x for x in batch_conditions(folder, rel) if x[0]["condition_id"] == cid
    )
    if original["kind"] == "continuous":
        condition = next(c for c in report["conditions"] if c["condition_id"] == cid)
        expected = saved_condition_config(condition)
        if grid == "fine":
            counts = report["continuous_checks"][str(i)]["fine_grid"]
            expected = replace(
                expected,
                solver=replace(
                    expected.solver, Nx=counts[0], Ny=counts[1], Nz=counts[2]
                ),
            )
        expected = replace(
            expected,
            zones=ZoneInputConfig(
                enabled=True,
                axis="continuous",
                config=dict(report["field_spec"], x_decision=cand["x_decision"]),
            ),
        )
        case = load_case(artifact[0] / "case.yaml")
        _check_saved_condition(
            case,
            expected,
            condition["mass_flow_A_kg_s"],
            condition["mass_flow_B_kg_s"],
            row["case_id"],
        )
        cfg = mutable_data(case.config_snapshot)
    return cfg, artifact, folder / relative(rel) / "batch.json"


def helper(root, folder, a, source, stack, cancel=None, context=None):
    task = a["task"]
    kind = task["kind"]
    if kind == "seed":
        from tm1.applications.design.desktop_design import seed

        return seed(task["base"])
    from tm1.applications.optimization import ntop_mapping as nt

    effective = a["preview"] or task
    selected = effective.get("source", {})
    pick = selected.get("pick") or task.get("pick")
    archive = a["archive"]
    if archive:
        arc = dict(
            archive,
            root=root,
            root_final_path=_resolve_root_final_path(root),
            revoke=lambda: None,
        )
        snapshot = dict(_archive=arc, job_id=selected["job_id"])
        res, met = stack.enter_context(open_verified_archive_outputs(snapshot))
        check_hdf(res)
        artifact = (None, res.parent, archive["case_id"], archive["result_id"])
        cfg = archive["config"]
        batch = None
    else:
        cfg, artifact, batch = resolve_design(
            source, a["original"], pick, task.get("base", {}).get("config")
        )
    if kind == "load":
        summary = nt.load_summary(cfg)
        origin = dict(
            kind="study", label="研究构型", pick=pick, config_sha256=digest(cfg)
        )
        summary.update(base_revision=task["base"]["revision"], source=origin)
        try:
            if (
                cfg["zones"]["enabled"]
                or task["base"]["config"]["flags"].get("desktop_hx_v1") != cfg["flags"].get("desktop_hx_v1")
                or decode_archived(cfg)[0].to_dict() != cfg
            ):
                raise ValueError
        except (ValueError, ProtocolError):
            summary.update(mode="locked", study_token=secrets.token_hex(32),
                           expires_utc=(datetime.now(timezone.utc) + TOKEN_TTL).isoformat().replace("+00:00", "Z"),
                           result_id=artifact[3] if artifact else None, geometry_only=True)
            if artifact:
                stamp = nt.verify_result(cfg, nt.field(cfg), artifact)
                summary["thermal"] = dict(
                    inletsK=[cfg["fluid_" + side]["T_in_K"] for side in ("A", "B")],
                    converged=stamp["converged"], result_sha256=stamp["result_sha256"],
                    metrics_sha256=stamp["metrics_sha256"],
                )
            publish(
                folder / "locked.json", dict(config=cfg, token=summary["study_token"], source=origin, result_id=summary["result_id"])
            )
        else:
            summary.update(mode="editable", config=cfg)
        return summary
    # The Windows archive pins stay open through planning and publication.
    verified = archive["result_sha256"] if archive and os.name == "nt" else None
    adjoint = a["original"]["kind"] == "adjoint"
    if adjoint:
        from tm1.applications.optimization.adjoint_study import phase_plan
        from .study_protocol import validate_adjoint_export

        plan = phase_plan(cfg, effective, a, source, artifact, cancel)
        if kind in notebooks.KINDS and plan.preview["states"]["handoff"] != "ready":
            reject("handoff_disabled")
        if kind == "export":
            validate_adjoint_export(task, dict(plan.preview, preview_token=task["preview_token"]))
    else:
        if "research_handoff" in task:
            reject("handoff_disabled")
        plan = nt.plan(cfg, effective, a, source, artifact, batch, verified_result_sha256=verified, cancel=cancel)
    if cancel is not None and cancel.cancelled():
        raise CancelledError()
    if kind == "ntop_build":
        return plan
    if kind == "preview":
        if context is not None and plan.phase is not None:
            context.plan_k = plan.phase.iterations
        expires = datetime.now(timezone.utc) + TOKEN_TTL
        return dict(
            plan.preview,
            preview_token=secrets.token_hex(32) if plan.preview.get("export_allowed", True) else None,
            expires_utc=expires.isoformat().replace("+00:00", "Z"),
        )
    if (plan.preview["plan_sha256"] != task["plan_sha256"] or not plan.preview.get("export_allowed", True)
            or plan.preview.get("warning_sha256") != task.get("confirmed_warning_sha256")
            or datetime.now(timezone.utc) >= datetime.fromisoformat(a["preview_expires_utc"])):
        reject("stale_source")
    from tm1.applications.optimization.export_ntop_csv import export_ntop

    receipt = export_ntop(dict(desktop_plan=plan, output_dir=folder / "out",
                               confirmed_warning_sha256=task.get("confirmed_warning_sha256"),
                               research_handoff=task.get("research_handoff", False),
                               research_acknowledgment_sha256=task.get("research_acknowledgment_sha256")), None)
    if plan.phase is not None:
        receipt.update(format=plan.mapping["format"], include_implicit=plan.implicit_grid is not None,
                       warnings_zh=plan.preview["warnings_zh"], warning_sha256=plan.preview["warning_sha256"])
    if adjoint:
        receipt.update(states=plan.preview["states"], watermark=plan.preview["watermark"], design=plan.preview["design"])
    return receipt


def run_helper(directory, expected, build, host, cancel=None):
    """Run one accepted projection. Only the service thread may settle it."""
    from types import SimpleNamespace
    from tm1.file_io.output_lock import hold_lock
    from .compute_settings import require_capacity
    from .job_child import verified_job

    with hold_lock(directory / "child.lock"):
        job = verified_job(directory, expected, build, host)
        if job["route"] != "study.helper" or job["args"]["study_id"] is not None:
            reject("evidence_invalid")
        require_capacity(job["cpu_limit"])
        outcome = execute(job, SimpleNamespace(job_directory=directory, phase_cancel=cancel), build)
        if cancel is not None and cancel.cancelled():
            outcome = dict(state="cancelled", outputs={}, summary={}, error=None)
        publish(directory / "terminal.json", outcome)


def execute(job, context, build, private=None):
    try:
        with ExitStack() as stack:
            if job["args"].get("ntop_action"):
                try:
                    return _execute(job, context, build, stack, private)
                except Exception as exc:
                    return notebooks.failure(exc, context)
                finally:
                    if private:
                        private.clear()
            return _execute(job, context, build, stack)
    except ProtocolError as exc:
        return failed("failed", exc.data["code"], "研究任务未通过校验。")
    except CancelledError:
        return dict(state="cancelled", outputs={}, summary={}, error=None)
    except Exception as exc:
        cancel = getattr(context, "phase_cancel", None)
        if cancel is not None and cancel.cancelled():
            return dict(state="cancelled", outputs={}, summary={}, error=None)
        if isinstance(exc, NonsmoothError):
            return failed("failed", "study.nonsmooth", str(exc), **exc.details)
        traceback.print_exc()
        code = "study.invalid"
        if isinstance(exc, OSError) and exc.errno == 28:
            code = "study.disk_full"
        return failed("failed", code, "研究任务未通过校验。")


def _execute(job, context, build, stack, private=None):
    from tm1.applications.optimization.study_view import quick_view

    directory = context.job_directory
    root = directory.parents[4]
    sid = directory.parents[1].name
    args = job["args"]
    base = root / "v1" / "studies"
    persistent = args["study_id"] is not None
    folder = (
        base / args["study_id"] / "attempts" / args["attempt_id"]
        if persistent
        else root / "v1" / "tmp" / sid / args["request_id"]
    )
    final = _resolve_root_final_path(root)
    _pin_members(stack, root, final, folder, ("accepted.json",))
    if _sha256_file_raw(folder / "accepted.json") != args["accepted_sha256"]:
        reject("evidence_invalid")
    a = read(folder / "accepted.json")
    if a["job"]["job_id"] != job["job_id"] or a["software"] != software(build):
        reject("build_changed")
    task, original, ref = a["task"], a["original"], a["parent"]
    if args.get("ntop_action") or task["kind"] in notebooks.KINDS:
        notebooks.verify_private(job, a, private)
    if job["route"] == "study.helper" and task["kind"] not in ("seed", "load", "preview"):
        reject("evidence_invalid")
    source = None
    files = []
    if ref:
        parent = base / ref["study_id"] / "attempts" / ref["attempt_id"]
        commit, accepted, evidence, _ = checked_view(
            root, final, parent, ref["evidence_sha256"]
        )
        if accepted["original"] != original or commit["state"] != (
            "paused" if a["kind"] == "resume" else "completed"
        ):
            reject("stale_source")
        if original["kind"] == "adjoint":
            if (accepted["study_id"] != ref["study_id"] or accepted["attempt_id"] != ref["attempt_id"]
                    or accepted["revision"] >= ref["revision"] or evidence["format"] != ADJOINT_REPORT_FORMAT
                    or evidence["input_sha256"] != accepted["input_sha256"]
                    or evidence["parent"] != accepted["parent"] or evidence["software"] != accepted["software"]
                    or evidence["cpu_limit"] != accepted["cpu_limit"]):
                reject("evidence_invalid")
            if persistent and (a["kind"] != "resume" or a["software"] != accepted["software"]
                               or job["cpu_limit"] != accepted["cpu_limit"] or a["compute_meta"] != accepted["compute_meta"]
                               or a["revision"] != ref["revision"] + 1 or a["study_id"] != ref["study_id"]):
                reject("stale_source")
        source = parent / "out"
        files = stack.enter_context(pinned_tree(root, source, evidence["files"]))
    if not persistent:
        def replan():
            return helper(root, folder, a, source, stack, getattr(context, "phase_cancel", None), context)

        if task["kind"] in notebooks.KINDS:
            value = notebooks.execute(root, folder, a, private, context, replan, stack)
        else:
            value = replan()
        path = folder / "projection.json"
        publish(path, value)
        return dict(
            state="completed",
            outputs=dict(projection=str(path)),
            summary=dict(projection=digest(value), **{
                k: getattr(context, k) for k in ("plan_k", "export_sha256") if hasattr(context, k)
            }),
            error=None,
        )
    out = folder / "out"
    stack.enter_context(desktop_copies(root, source, files))
    context.desktop_study = True
    if original["kind"] == "quick":
        from tm1.applications.design.desktop_design import run

        if task.get("mode") == "full_3d":
            task = dict(task)
            v3d = {k: task.pop(k) for k in ("coarse_grid", "fine_grid") if k in task}
            if task.get("port_template") is not None:
                v3d["port_template"] = task["port_template"]
            task["verify_3d"] = v3d
        outcome = run(task, original, source, out, context)
    elif original["kind"] == "adjoint":
        context.adjoint_attempt = a
        outcome = optimize(task, source, out, context)
    else:
        if original["search"]["method"] != "sobol":
            import torch

            torch.set_num_threads(1)
            torch.set_num_interop_threads(1)
        outcome = optimize(task, source, out, context)
    if outcome["state"] not in ("completed", "paused"):
        if original["kind"] == "adjoint" and outcome["summary"].get("termination") == "official_recompute_failed":
            outcome = seal_attempt(root, folder, a, outcome, stack)
            outcome["summary"]["partial_view"] = True
            return outcome
        if task["kind"] == "quick" and "record" in outcome["outputs"]:
            with pinned_tree(root, out) as files:
                partial = quick_view(out, original, task)
            if any(d["choices"] or d["verify"]["enabled"] for d in partial["details"]):
                reject("evidence_invalid")
            publish(folder / "view.json", partial)
            publish(folder / "evidence.json", dict(files=files))
            outcome["summary"] = dict(
                partial_view=True,
                **{k + "_sha256": _sha256_file_raw(folder / (k + ".json")) for k in META},
            )
        return outcome
    if outcome["state"] == "paused" and a["kind"] not in (
        "resume",
        "parametric",
        "continuous",
        "adjoint",
    ):
        reject("evidence_invalid")
    return seal_attempt(root, folder, a, outcome, stack)


def seal_attempt(root, folder, a, outcome, stack):
    from tm1.applications.optimization.study_view import optimization_view, quick_view
    from .history_store import _ensure_local_subtree

    original, task, ref = a["original"], a["task"], a["parent"]
    out = folder / "out"
    _ensure_local_subtree(root, out)
    manifest = stack.enter_context(pinned_tree(root, out))
    if original["kind"] == "quick":
        view = quick_view(out, original, task)
        fmt = "quick_design_record_v1"
    else:
        view = optimization_view(out, original, outcome["state"])
        fmt = {"parametric": "optimization_parametric_v1", "continuous": "optimization_v1",
               "adjoint": ADJOINT_REPORT_FORMAT}[original["kind"]]
    for role, path in outcome["outputs"].items():
        if (
            role not in ("input", "record", "report", "fine_check")
            or not Path(path).is_relative_to(out)
            or not Path(path).is_file()
        ):
            reject("evidence_invalid")
    evidence = dict(
        format=fmt,
        files=manifest,
        software=a["software"],
        parent=ref,
        input_sha256=a["input_sha256"],
        conditions=view["conditions"],
        cpu_limit=a["cpu_limit"],
        checked=True,
        artifacts=[
            {
                k: e[k]
                for k in (
                    "condition_id",
                    "case_id",
                    "result_id",
                    "shape",
                    "grid",
                    "variant",
                )
            }
            for d in view["details"]
            for e in d["metrics"]
        ],
    )
    publish(folder / "evidence.json", evidence)
    publish(folder / "view.json", view)
    outcome["summary"] = {
        k + "_sha256": _sha256_file_raw(folder / (k + ".json")) for k in META
    }
    return outcome
