"""Admit one mutation, bind its sources, and publish only bounded public evidence."""

import asyncio
from contextlib import ExitStack, suppress
from importlib.util import find_spec
import json
import math
from pathlib import Path
import secrets
import sys
from time import monotonic
from types import SimpleNamespace
from uuid import UUID, uuid4

from tm1._version import __version__
from tm1.applications.protocol.framing import ProtocolError
from tm1.applications.worker import query
from tm1.applications.worker.client import WorkerClient, WorkerError
from tm1.applications.worker.compute_settings import available_threads
from tm1.applications.worker.job_store import TERMINAL, supported_actions
from tm1.applications.worker.study_protocol import (
    ADJOINT_REPORT_FORMAT, SCHEMA, _task, nonsmooth_problem, validate as study_validate, validate_adjoint_export,
)
from tm1.applications.worker.study_security import digest, read
from tm1.data_types.compute_config import ComputeConfig

from .protocol import InvalidParams, PROJECTION, Rejected, encode, require
from .schemas import AFTER_SEQ_USAGE, CONFIG, LIMITS, TIMEOUTS, catalog
from .workspace import ACTIVE, INSTALL, utc

FAST = {
    "tm1_capabilities",
    "tm1_validate_config",
    "tm1_preview_grid",
    "tm1_tpms_point",
    "tm1_job_status",
    "tm1_job_control",
}
COMMON = {"dry_run", "timeout_s", "wait_s", "request_id"}
TICKET_KEYS = ("execution_sha256", "transfer_sha256", "mode", "template_sha256", "schema_sha256", "plan_K")


def pick(data, *keys):
    return {k: data[k] for k in keys if k in data}


def grid_cells(shape):
    count = math.prod(shape)
    if min(shape) < 1 or max(shape) > LIMITS["axis"] or count > LIMITS["cells"]:
        raise Rejected("capacity")
    return count


def _field(spec):
    x, y, z = (spec.get("n_ctrl_" + a, 1) for a in "xyz")
    if max(x, y, z) > 32 or 2 * x * z * ((y + 1) // 2 if spec["symmetric_y"] else y) > 1024:
        raise Rejected("capacity")


def _config(raw, profile=None):
    from tm1.applications.worker.case_config import require_executable

    hx = raw.get("flags", {}).get("desktop_hx_v1", False)
    if profile and hx != (profile == "desktop_hx_v1"):
        raise Rejected("invalid_profile")
    cfg = require_executable(raw)[0] if hx else ComputeConfig.from_dict(raw)
    if cfg.zones.enabled and cfg.zones.axis == "continuous":
        _field(cfg.zones.config)
    grid_cells((cfg.solver.Nx, cfg.solver.Ny, cfg.solver.Nz))
    if cfg.flags.fixed_port_x_cells:
        grid_cells([sum(cfg.flags.fixed_port_x_cells), cfg.solver.Ny, cfg.solver.Nz])
    return cfg


def _counts(cfg):
    grid = query.preview_grid(cfg.to_dict(), hx=cfg.flags.desktop_hx_v1)
    if grid["errors"]:
        raise Rejected("invalid")
    return grid["actual_shape"] + ([1] if grid["dimension"] == 2 else [])


def _executable(cfg):
    from tm1.preprocess.api import resolve_inlet_flow_config

    return resolve_inlet_flow_config(cfg) if cfg.flags.desktop_hx_v1 else cfg


def _adjoint_caps(native):
    from tm1.applications.worker.study_api import adjoint_caps

    caps = adjoint_caps(SimpleNamespace(studies=SimpleNamespace(hx=True), host=dict(native_library=native)))
    caps["enabled"] = caps["enabled"] and caps["interface_version"] == 2
    if not caps["enabled"]:
        caps.update(reason_zh="当前求解器不支持 ABI 2 伴随优化。", certification=False, research_handoff=False)
    caps["limits"]["adjoint_max_evaluations"] = min(
        caps["limits"]["adjoint_max_evaluations"], (LIMITS["solves"] - 2) // 4
    )
    return dict(caps, requires_torch=False, paraview_export=True)


def _adjoint_study(a, caps, threads, job):
    from tm1.applications.optimization.adjoint_study import _freeze
    from .routes import adjoint_task

    if not caps["enabled"]:
        raise Rejected("adjoint_unsupported")
    if a["profile"] != "desktop_hx_v1":
        raise Rejected("invalid_profile")
    solves = 4 * a["adjoint"]["max_evaluations"] + 2
    if solves > LIMITS["solves"]:
        raise Rejected("capacity")
    cfg = _config(a["config"], a["profile"])
    if not cfg.is_3d or any(f.type not in caps["fluids"] for f in (cfg.fluid_A, cfg.fluid_B)):
        raise Rejected("adjoint_unsupported")
    task = adjoint_task(a)
    study_validate(task, "Task", "task")
    _task(task)
    # Preparation checks the actual MAC, thermal and control counts before the first solve.
    frozen, _, _ = _freeze(task, threads, None)
    grid = frozen["actual_grid"]
    frozen_sha = digest(frozen)
    if job.get("frozen_sha256", frozen_sha) != frozen_sha:
        raise Rejected("build_changed")
    job.update(frozen_sha256=frozen_sha, isolated=True)
    return dict({k: v for k, v in a.items() if k != "profile"}, workers=1), grid, solves


def _study(a, bo):
    from tm1.applications.optimization import optimization_job as opt

    search = a["search"]
    if search["method"] != "sobol" and not bo:
        raise Rejected("missing_dependency")
    designs = search["n_init"] + search["n_iter"] * search["q_batch"]
    if designs > 128 or search["q_batch"] > 8 or search["seed"] >= 2**31:
        raise Rejected("capacity")
    raw = dict(a["config"], geometry=dict(a["config"].get("geometry", {}), tpms=a["topology"]))
    cfg = _config(raw, a["profile"])
    rows = a["conditions"]
    study_validate(rows, "Cond[]?", "conditions")
    if a["kind"] == "continuous":
        require("field_spec" in a and not a.keys() & {"parametric_space", "parametric_requirements"})
        _field(a["field_spec"])
        mass = a.get("mass_requirements")
        require((a["objective_mode"] == "min_mass") == bool(mass))
        args = opt.study_arguments(
            cfg, rows, a["field_spec"], **search, mass_requirements=mass, smoothness=a.get("smoothness")
        )
    else:
        require(
            "parametric_space" in a
            and not a.keys() & {"field_spec", "objective_mode", "mass_requirements", "smoothness"}
        )
        space = a["parametric_space"]
        study_validate(space, "Space", "parametric_space")
        study_validate(a["parametric_requirements"], "Requirements", "parametric_requirements")
        args = opt.parametric_study_arguments(cfg, rows, space, a["parametric_requirements"], **search)
    _task(dict(a, base=dict(config=cfg.to_dict(), revision=1)))
    conditions = len(rows or [None])
    # The continuous optimizer always evaluates the reference batch.
    baseline = int(a["kind"] == "continuous")
    return dict(args, workers=1), _counts(cfg), (designs + baseline) * conditions


def _multi(a):
    from tm1.api import _parse_design_cases
    from tm1.applications.design.cases import validate_design_cases
    from tm1.applications.design.verify_3d import (
        _validate_df_mode_and_ports,
        normalize_port_template,
        validate_port_arrangement,
    )
    from .routes import design_input

    require(("nodes" in a) == (a["mode"] == "auto"))
    _task(dict(a, kind="quick", refine=False))
    if "nodes" in a and math.prod(map(len, a["nodes"].values())) > 1024:
        raise Rejected("capacity")
    for row in a["cases"]:
        require((row["Q_W"] is None) != (row["dT_hot_K"] is None))
    request = design_input(a)
    cases = _parse_design_cases(request["cases"])
    validate_design_cases(cases)
    template = normalize_port_template(a["port_template"])
    validate_port_arrangement(a["arrangement"], template)
    _validate_df_mode_and_ports(a["df_mode"], template, cases)
    k = a["top_k"] if a["mode"] == "auto" else 1
    coarse = grid_cells(a["coarse_grid"])
    solves = len(cases) * k * (1 + a["resize_iterations"] + int(a["fine_check"]))
    batches = [(coarse, solves)]
    if a["fine_check"]:
        fine = request.setdefault("fine_grid", [2 * x for x in a["coarse_grid"]])
        require(all(f > c for f, c in zip(fine, a["coarse_grid"])))
        cap = request.setdefault("max_fine_checks", min(k, 4))
        batches.append((grid_cells(fine), len(cases) * min(k, cap)))
    elif "fine_grid" in a:
        grid_cells(a["fine_grid"])
    return request, batches


def _row(folder, report, design):
    from tm1.applications.optimization.study_view import batch_conditions
    from tm1.applications.worker.study_security import relative

    index = design["index"]
    if report["format"] == ADJOINT_REPORT_FORMAT:
        from tm1.applications.optimization.adjoint_study import ROLES

        if index not in (0, 1) or (
            design.get("condition_id"), design.get("grid"), design.get("variant")
        ) != ("base", "coarse", "field"):
            raise Rejected("stale_source")
        row = report["official"][ROLES[index]]
        if not row or row["row_sha256"] != design["row_sha256"]:
            raise Rejected("stale_source")
        return design
    if (
        index not in report["pareto_indices"]
        or report["history"][index]["status"] != "completed"
        or digest(report["history"][index]) != design["row_sha256"]
    ):
        raise Rejected("stale_source")
    if report["format"] == "optimization_v1":
        require(not design.keys() & {"condition_id", "grid"} and design.get("variant", "field") == "field")
        return dict(design, variant="field")
    require(
        "condition_id" in design and "grid" in design and design.get("variant", "raw") in ("rounded", "raw")
    )
    check = report.get("fine_checks", {}).get(str(index), {})
    rounding = check.get("rounding") or {}
    coarse = design["grid"] == "coarse"
    variants = {}
    if rounding.get("analytic_feasible") and rounding.get("rounded_x_decision") is not None:
        variants["rounded"] = rounding.get("coarse_rounded_directory") if coarse else check.get("directory")
    if coarse:
        variants["raw"] = report["history"][index]["directory"]
    requested = design.get("variant")
    for variant, directory in variants.items():
        if not directory or (requested is not None and requested != variant):
            continue
        if (folder / relative(directory) / "batch.json").is_file() and any(
            row["condition_id"] == design["condition_id"] for row, _, _ in batch_conditions(folder, directory)
        ):
            return dict(design, variant=variant)
    raise Rejected("stale_source")


def _fine(a, source, report, parent):
    from tm1.applications.optimization.fine_check_policy import resolve_parametric_fine_grid
    from tm1.applications.optimization.parametric_fine_check import _reconstruct_space_and_policy

    continuous = report["format"] == "optimization_v1"
    if a["expected_revision"] != parent["summary"]["revision"]:
        raise Rejected("stale_revision")
    opts = pick(a, "mode", "design_index", "fine_grid", "k_fine", "max_extra_after_flips")
    if a["mode"] == "single":
        require(
            {"design_index", "row_sha256"} <= a.keys() and not a.keys() & {"k_fine", "max_extra_after_flips"}
        )
        index = a["design_index"]
        if index not in report["pareto_indices"] or digest(report["history"][index]) != a["row_sha256"]:
            raise Rejected("stale_source")
        checks = 1
    else:
        require(not continuous and not a.keys() & {"design_index", "row_sha256"})
        checks = opts.setdefault("k_fine", 1) + opts.setdefault("max_extra_after_flips", 0)
        if checks > 4:
            raise Rejected("capacity")
    original = parent["original"]
    coarse = parent["grid"]
    if continuous:
        require(
            report["dimension"] == 3
            and "fine_grid" in a
            and all(f > c for f, c in zip(a["fine_grid"], coarse))
        )
        fine = a["fine_grid"]
    else:
        space, *_ = _reconstruct_space_and_policy(read(source / "optimization-input.json"))
        fine, _ = resolve_parametric_fine_grid(space, fine_grid=a.get("fine_grid"))
        opts["expected_revision"] = report.get("recommendation_revision", 0)
    n = checks * len(original["conditions"] or [None])
    return opts, [
        (grid_cells(fine), n * (2 if continuous else 1)),
        (grid_cells(coarse), 0 if continuous else n),
    ]


def _budget(batches, estimate):
    solves = sum(n for _, n in batches)
    work = sum(c * n for c, n in batches)
    if solves > LIMITS["solves"] or work > LIMITS["cell_solves"]:
        raise Rejected("capacity")
    cells = max((c for c, _ in batches), default=0)
    return dict(
        cells=cells,
        solves=solves,
        cell_solves=work,
        estimated_peak_bytes=estimate + (16 << 20) + 4096 * cells + 128 * work,
    )


def _simulation(job, folder, snapshot):
    data = read(folder / "metrics.json")
    metrics = []
    for name in ("Q", "dP_A", "dP_B", "T_out_A", "T_out_B", "effectiveness"):
        metric = data["metrics"][name]
        metrics.append(
            dict(name=name, unit=metric["spec"]["unit"], **pick(metric, "value", "status", "reason"))
        )
    job["metrics"] = metrics
    result = dict(
        result_id=data["source_result_id"],
        config_sha256=digest(job["config"]),
        converged=snapshot["summary"]["converged"],
        qualification=data["qualification"],
        metrics=metrics,
    )
    if job["config"]["flags"].get("desktop_hx_v1"):
        from tm1.applications.worker.history_store import solved_evidence
        from tm1.file_io.result_io import load_result_header

        header = load_result_header(folder / "results.h5", include_model_parameters=False)
        result["calibration_evidence"] = solved_evidence(
            header, job["config"], job["physics"], result["result_id"]
        )
    return result


def _continuous_check(index, entry, report):
    from tm1.applications.optimization.mass_design import CONSTRAINT_KEYS

    checks = entry["fine_constraint_checks"]
    if not checks and not report.get("mass_requirements"):
        return dict(index=index, state="recomputed", feasible=None, reason="no_engineering_constraints")
    if not checks or checks.keys() != {c["condition_id"] for c in report["conditions"]}:
        raise Rejected("evidence_invalid")
    if any(type(c["feasible"]) is not bool for c in checks.values()):
        raise Rejected("evidence_invalid")
    feasible = all(c["feasible"] for c in checks.values())
    conditions = {}
    for cid, check in checks.items():
        keys = check.get("constraint_keys", CONSTRAINT_KEYS)
        conditions[cid] = dict(
            feasible=check["feasible"],
            exceeded=[key for key, value in zip(keys, check["residuals"], strict=True) if value > 0],
        )
    return dict(
        index=index,
        state="passed" if feasible else "flipped",
        feasible=feasible,
        reason=None if feasible else "fine_constraints_exceeded",
        fine_constraint_checks=conditions,
    )


def _adjoint_result(job, folder, ref, state):
    from tm1.applications.optimization.adjoint_study import checked_report
    from .routes import adjoint_task

    report = checked_report(folder, adjoint_task(job["original"]), state)
    if report["input_sha256"] != job["frozen_sha256"]:
        raise Rejected("evidence_invalid")
    job["trace"] = rows = report["history"]
    job["progress"] = dict(
        stage=report["stage"], last_committed_seq=len(rows), **report["budget"],
        **pick(rows[-1], "linear_residual", "replay_defect"),
    )
    official = {}
    for role, row in report["official"].items():
        if row:
            design = dict(study=ref, **pick(row, "index", "row_sha256", "condition_id", "grid", "variant"))
            official[role] = dict(
                design=design,
                **pick(row, "role", "source", "source_step", "result_id", "config_sha256", "metrics",
                       "units", "inlet_mass_kg_s", "actual_grid", "effectiveness"),
            )
    if report["quality"]:
        job["quality"] = [dict(section=k, value=v) for k, v in report["quality"]["qc"].items()]
    cert = report["certification"]
    return dict(
        study=ref, revision=job.get("revision", 1), condition_ids=["base"], official=official,
        states=cert["states"], can_resume=state == "paused", **pick(job, "parent"),
        **pick(report, "format", "termination", "reason", "trace_sha256", "budget", "restart_count",
               "curvature_reset", "certification", "selected_index"),
    )


def _study_result(job, folder, ref):
    report = read(folder / "optimization.json", 256 << 20)
    rows = report["history"]
    pareto = [
        dict(
            index=i,
            row_sha256=digest(rows[i]),
            **pick(rows[i], "objectives", "status", "constraints", "constraint_checks", "x_decision"),
        )
        for i in report.get("pareto_indices", [])
    ]
    job["pareto"] = pareto
    summary = dict(
        study=ref,
        format=report["format"],
        revision=report.get("recommendation_revision", job.get("revision", 1)),
        completed=sum(row["status"] == "completed" for row in rows),
        pareto=[pick(row, "index", "row_sha256", "objectives") for row in pareto[:20]],
        pareto_count=len(pareto),
        condition_ids=[r["condition_id"] for r in report["conditions"]],
    )
    if job.get("parent"):
        summary["parent"] = job["parent"]
    if job["kind"] == "tm1_fine_check":
        if report["format"] == "optimization_v1":
            checks = [
                _continuous_check(int(i), row, report) for i, row in report["continuous_checks"].items()
            ]
            passed = {"passed"}
        else:
            checks = [
                dict(index=int(i), state=row["point_verification_status"])
                for i, row in report.get("fine_checks", {}).items()
            ]
            passed = {"passed_formal", "passed_exploration"}
        states = {c["index"]: c["state"] for c in checks}
        summary.update(
            verified=[i for i, state in states.items() if state in passed],
            flipped=[i for i, state in states.items() if state == "flipped"],
            pending=[row["index"] for row in pareto if row["index"] not in states],
            checks=checks,
        )
    return summary


class Tools:
    def __init__(self, workspace, host, env, command, threads=1):
        self.ws = workspace
        self.host = host
        self.env = env
        self.command = command
        self.threads = threads
        self.catalog = catalog(host.mode)
        self.static = {
            "tm1://schema/compute/v1": CONFIG,
            "tm1://schema/study/v1": SCHEMA,
            "tm1://schema/tools/v1": [t for t in self.catalog.values()],
            "tm1://limits/v1": workspace.limits,
        }
        self.resources_by_uri = {}
        self.summary_uris = {}
        self.cursors = {}
        self.checks = {}
        self.worker = self.active = self.task = self.admitting = None
        self.child = None
        self.queries = 0
        self.bo = all(find_spec(dep) is not None for dep in ("torch", "botorch", "gpytorch"))

    async def start(self):
        from tm1.run_control.module_ports import RunControl, resolve_control

        native = (
            self.command[self.command.index("--native-library") + 1]
            if "--native-library" in self.command
            else None
        )
        library = resolve_control(RunControl(native_library=native)).native_library
        self.runtime_bytes = Path(library).stat().st_size
        self.adjoint = await asyncio.to_thread(_adjoint_caps, library)
        self.worker = await WorkerClient.start(
            self.command,
            cwd=INSTALL,
            env=self.env,
            log=Path(self.env["TEMP"]) / "engine.log",
            kill_on_close=True,
            mcp_routes=True,
            on_event=self._event,
        )
        self.hello = await self.worker.hello()
        self.engine = digest([self.hello["package_version"], self.hello["native_libraries"]])
        for job in self.ws.records.values():
            if job.get("recover_prefix") and job["state"] == "interrupted":
                await asyncio.to_thread(self._recover, job)

    def _recover(self, job):
        try:
            self.ws.recover_adjoint(job)
            summary = self._summarize(job, dict(state="paused"))
        except (ValueError, RuntimeError, KeyError, IndexError, TypeError, OSError, Rejected):
            # Keep a damaged or incomplete prefix inaccessible.
            return
        job.pop("recover_prefix", None)
        job.pop("error", None)
        self.ws.change(job, "paused", summary=summary)

    def _event(self, method, data):
        job = self.active
        if not job or data.get("job_id") != job.get("worker_job_id"):
            return
        kind = data["type"]
        if kind in ("progress", "iteration", "outer_iteration", "update"):
            update = data["data"]
            if job.get("frozen_sha256") and "last_committed_seq" in update:
                job["progress"] = pick(
                    update, "percent", "stage", "message_zh", "seq", "evaluations", "max_evaluations",
                    "accepted_steps", "max_steps", "last_committed_seq", "restart_count",
                    "curvature_reset", "elapsed_ms",
                )
                if job["state"] == "running":
                    job["supported_actions"] = update["supported_actions"]
                committed = update["last_committed_seq"]
                if committed > len(job.get("trace", [])):
                    from tm1.applications.optimization.adjoint_study import trace_page

                    page = trace_page(self.ws.root, self.ws.folder(job), job["job_id"], 0, committed, active=True)
                    if len(page["rows"]) != committed:
                        raise Rejected("evidence_invalid")
                    job["trace"] = page["rows"]
                if committed:
                    job["progress"].update(pick(job["trace"][-1], "replay_defect", "linear_residual"))
            else:
                job["progress"] = pick(update, "percent", "index", "total")
        elif kind in ("state", "warning", "control", "checkpoint") and len(job["events"]) < 4096:
            self.ws.event(job, kind, **pick(data["data"], "state", "action"))

    def resources(self):
        return [dict(uri=k, name=k.split("/")[-2], mimeType="application/json") for k in self.static]

    def read(self, uri):
        if uri in self.static:
            return self.static[uri]
        require(uri in self.resources_by_uri)
        return self.resources_by_uri[uri]

    def _status(self, a):
        section = a.get("section", "events")
        if "after_seq" in a and section != "events":
            raise Rejected("invalid", field="after_seq", message_zh=AFTER_SEQ_USAGE)
        require(not ("cursor" in a and "after_seq" in a))
        job = self.ws.records.get(a.get("job_id")) or self.ws.requests.get(a.get("request_id"))
        if not job:
            raise Rejected("not_found")
        start = a.get("after_seq", 0)
        cursor = self.cursors.get(a.get("cursor"))
        if "cursor" in a:
            if not cursor or cursor["expires"] < monotonic() or cursor["job"] != job["job_id"]:
                raise Rejected("stale_cursor")
            section = a.get("section", cursor["section"])
            if section != cursor["section"] or cursor["digest"] != job.get("output_sha256"):
                raise Rejected("stale_cursor")
            start = cursor["start"]
        rows = job.get(section, [])
        if section == "trace":
            if not job.get("frozen_sha256"):
                raise Rejected("unsupported")
            if cursor:
                rows = rows[:cursor["watermark"]]
                if digest(rows) != cursor["trace_sha256"]:
                    raise Rejected("stale_cursor")
        elif section == "pareto" and job.get("frozen_sha256"):
            raise Rejected("unsupported")
        data = pick(
            job,
            "job_id",
            "request_id",
            "kind",
            "state",
            "last_seq",
            "progress",
            "supported_actions",
            "summary",
            "error",
            "deadline_utc",
            "output_sha256",
        )
        data["timings"] = pick(job, "created_utc", "ended_utc")
        data.update(events=[], artifacts=[])
        if section == "trace":
            data.update(watermark=len(rows), last_committed_seq=len(rows))
        if "summary" in job:
            uri = self.summary_uris.setdefault(
                (job["job_id"], digest(job["summary"])), "tm1://result/" + secrets.token_hex(32)
            )
            self.resources_by_uri[uri] = job["summary"]
            body = encode(job["summary"])
            data["artifacts"] = [
                dict(
                    artifact_id=job["job_id"],
                    role="summary",
                    bytes=len(body),
                    sha256=digest(job["summary"]),
                    uri=uri,
                )
            ]
            if job["area"] == "exports":
                data["artifacts"][0]["artifact_id"] = str(UUID(digest(["summary", job["job_id"]])[:32], version=4))
                data["artifacts"].append(dict(
                    role="paraview", **pick(job["summary"], "artifact_id", "filename", "bytes", "sha256")
                ))
        stop = min(start + a.get("limit", 20), len(rows))
        data[section] = rows[start:stop]
        while len(encode(data)) > PROJECTION - 1024 and stop > start:
            stop -= 1
            data[section] = rows[start:stop]
        if stop < len(rows):
            if stop == start:
                raise Rejected("payload_limit")
            if len(self.cursors) >= 1024:
                self.cursors.pop(next(iter(self.cursors)))
            data["next"] = key = secrets.token_hex(24)
            self.cursors[key] = dict(
                section=section,
                start=stop,
                digest=job.get("output_sha256"),
                expires=monotonic() + 300,
                job=job["job_id"],
            )
            if section == "trace":
                self.cursors[key].update(watermark=len(rows), trace_sha256=digest(rows))
        return data

    async def _fast(self, name, a, version):
        if name == "tm1_capabilities":
            return dict(
                server_version=__version__,
                protocol=version,
                engine_version=self.hello["package_version"],
                native=[
                    dict(name=r["name"], abi=r["abi_version"], capabilities=[r["name"]])
                    for r in self.hello["native_libraries"]
                ],
                profiles=["legacy", "desktop_hx_v1"],
                bo=self.bo,
                adjoint=self.adjoint,
                paraview_export=True,
                ntop_mode=self.host.mode,
                schemas=list(self.static),
                tools=list(self.catalog),
                limits=self.ws.limits,
            )
        if name == "tm1_job_status":
            return self._status(a)
        if name == "tm1_job_control":
            return await self._control(a)
        if name == "tm1_ntop_recover":
            require(a.keys() == {"original_request_id", "action"})
            return await asyncio.to_thread(self._inspect, a["original_request_id"])
        hx = a.get("profile") == "desktop_hx_v1"
        if name == "tm1_tpms_point":
            if "geometry_model" in a:
                require(len(a) == 5)
                return await self.worker.call("model.tpms_geometry", a)
            params = {k: v for k, v in a.items() if k != "profile"}
            if hx:
                return await asyncio.to_thread(query.tpms_point, **params, hx=True)
            return await self.worker.call("model.tpms_point", params)
        from tm1.api import validate_config

        raw = a["config"]
        validation = validate_config(raw)
        if not validation["valid"] and name == "tm1_validate_config":
            return dict(valid=False, config_sha256=digest(raw), errors=[dict(code="invalid")], warnings=[])
        cfg = _config(raw, a["profile"])
        if hx and name == "tm1_validate_config":
            cfg = await asyncio.to_thread(_executable, cfg)
        raw = cfg.to_dict()

        async def ask(operation):
            if hx:
                return await asyncio.to_thread(getattr(query, operation), raw, hx=True)
            return await self.worker.call("case." + operation, dict(config=raw))

        if name == "tm1_validate_config":
            check = await ask("preflight")
            result = dict(
                valid=not check["errors"],
                dimension=validation["dimension"],
                grid=validation["grid"],
                config_sha256=digest(raw),
                errors=[dict(code="preflight") for _ in check["errors"]],
                warnings=[dict(code="preflight") for _ in check["warnings"]],
            )
            if hx:
                result["evidence"] = check["calibration_evidence"]
            return result
        grid = await ask("preview_grid")
        result = dict(
            counts=grid["actual_shape"],
            nonuniform=any(
                not math.isclose(axis["min_width"], axis["max_width"], rel_tol=1e-12)
                for axis in (grid["axes"] or {}).values()
            ),
            issues=[item["code"] for item in grid["errors"] + grid["warnings"]],
            **pick(grid, "grid_kind", "dimension", "domain_m", "ports", "mesh_risk"),
        )
        if a.get("suggest"):
            draft = (await ask("suggest_grid_from_config"))["config"]["solver"]
            result["suggested_grid"] = [draft[k] for k in ("Nx", "Ny", "Nz")]
        return result

    def _inspect(self, rid):
        original = self.ws.requests.get(rid)
        if not original or original["kind"] != "tm1_ntop_build" or original["identity"] != self.host.identity:
            raise Rejected("not_found")
        item = original
        if original.get("resolved_by"):
            item = self.ws.records[original["resolved_by"]]
        delivery = item.get("summary", {}).get("delivery_state", "unverified")
        if delivery == "verified":
            try:
                projection = self.ws.delivery(item)
                if any(v != item["summary"][k] for k, v in projection.items()):
                    raise ValueError
            except Exception:
                delivery = "delivery_unverified"
        pending = original["state"] == "pending_remote" and delivery == "unverified"
        return dict(
            state=item["state"],
            code=item.get("error", {}).get("code"),
            pending=pending,
            allowed_actions=["fetch", "cancel"] if pending else [],
            delivery_state=delivery,
        )

    def _ntop(self, pins, job, a):
        action = a.get("action", job["kind"].removeprefix("tm1_ntop_"))
        job.update(identity=self.host.identity, action=action)
        info = {}
        payload = dict(
            root=str(self.ws.root / "ntop"),
            job_id=job["job_id"],
            request_id=job["request_id"],
            info=info,
            action=action,
        )
        if action in ("fetch", "cancel"):
            rid = a["original_request_id"]
            if not self._inspect(rid)["pending"] or self.host.mode != "remote":
                raise Rejected("not_ready")
            original = self.ws.requests[rid]
            info.update(original["ntop"])
            intent = read(self.ws.intent(original))
            if intent["request_id"] != rid or intent["manifest_digest"] != info["upload_sha256"]:
                raise Rejected("stale_source")
            job["original_request_id"] = payload["original_request_id"] = rid
        else:
            source, folder = pins.enter_context(self.ws.source(a["bundle"], "bundles"))
            pre = source["summary"]
            if pre.get("watermark") == "research_unqualified" or (
                "states" in pre and pre["states"]["handoff"] != "ready"
            ):
                raise Rejected("handoff_disabled")
            if pre["route"] != "phase_v2" or not pre.get("export_allowed") or not pre.get("bundle"):
                raise Rejected("unsupported")
            proof = read(folder / "provenance.json")
            if proof.get("source_format") == ADJOINT_REPORT_FORMAT and (
                proof.get("watermark") or proof.get("states", {}).get("handoff") != "ready"
                or proof.get("design", {}).get("eligible") is not True
            ):
                raise Rejected("handoff_disabled")
            payload.update(bundle=str(folder), provenance=pre["provenance_sha256"])
            if action == "check":
                from tm1.applications.ntop import build

                require((a["stage"] == "shell_ntop") == ("t_shell_mm" in a))
                if a["include_implicit"] != pre["include_implicit"]:
                    raise Rejected("invalid")
                info.update(
                    identity=self.host.identity,
                    plan=dict(
                        **pick(
                            pre,
                            "plan_sha256",
                            "source_sha256",
                            "warning_sha256",
                            "topology",
                            "plan_K",
                            "include_implicit",
                        ),
                        stage=a["stage"],
                        revision=source.get("revision", 1),
                        t_shell_mm=a.get("t_shell_mm"),
                        profile_id=self.host.profile_id,
                        profile_revision=1,
                    ),
                )
                try:
                    build._select(build.BuildPlan(**info["plan"]), build.load_policy())
                except build.BuildError as exc:
                    raise Rejected(exc.code) from None
            else:
                check = self.checks.get(a["check_id"])
                if not check or check["expires_utc"] <= utc() or check["bundle"] != a["bundle"]:
                    raise Rejected("stale_check")
                info.update(check["info"])
                job["check_expires"] = check["expires_utc"]
                checked = info["checked"]
                if (
                    a["execution_sha256"] != checked["execution_sha256"]
                    or a.get("confirmed_transfer_sha256") != checked.get("transfer_sha256")
                    or a.get("confirmed_warning_sha256") != pre["warning_sha256"]
                ):
                    raise Rejected("confirmation_required")
            job["bundle"] = a["bundle"]
        if self.host.mode == "remote" and not self.host.token:
            raise Rejected("credential_required")
        job["ntop"] = info
        job["approval_sha256"] = digest(
            [
                job["normalized_sha256"],
                action,
                info,
                payload.get("provenance"),
                job["job_id"],
                job["request_id"],
            ]
        )
        return payload

    def _archive(self, pins, job, source, *, csv=False, vtr=False):
        """Pin the source until the export has finished. Never accept archive paths."""
        if "run" in source:
            if csv:
                raise Rejected("unsupported")
            parent, folder = pins.enter_context(self.ws.source(source["run"], "runs"))
            args = dict(run_config=parent["config"])
            if vtr:
                job["result_id"] = parent["summary"]["result_id"]
        else:
            from .routes import phase_design

            design = source["design"]
            parent, folder = pins.enter_context(self.ws.source(design["study"], "studies"))
            original = parent["original"]
            if csv and original["kind"] != "continuous":
                raise Rejected("unsupported")
            report = read(folder / "optimization.json", 256 << 20)
            design = _row(folder, report, design)
            args = dict(design=design, original=original)
            job["revision"] = parent["summary"]["revision"]
            if vtr or original["kind"] == "adjoint":
                cfg, artifact = phase_design(folder, original, design, report)
                if vtr:
                    job["result_id"] = artifact[3]
                    job["grid"] = [cfg["solver"]["N" + axis] for axis in "xyz"]
                else:
                    if design["index"] != 1:
                        raise Rejected("unsupported")
                    if report["certification"]["handoff_if_qc_passes"] == "disabled":
                        raise Rejected("handoff_disabled")
                    job["isolated"] = True
                    args["study_ref"] = dict(
                        study_id=parent.get("study_id", parent["job_id"]), attempt_id=parent["job_id"],
                        revision=job["revision"], evidence_sha256=parent["output_sha256"],
                    )
        if vtr:
            job.setdefault("grid", parent["grid"])
        return dict(args, source_dir=str(folder), output_sha256=parent["output_sha256"])

    def _handoff(self, job, a, arguments):
        """Bind the request to a recent preview, then require independent host consent."""
        binding = digest([a["source"], a["sample"]])
        if a.get("op") != "write":
            job["preview_binding"] = binding
            return
        preview = next((
            item for item in reversed(self.ws.records.values())
            if item.get("preview_binding") == binding and item["state"] == "completed"
            and item["summary"]["plan_sha256"] == a["plan_sha256"]
            and item["preview_expires_utc"] > utc()
        ), None)
        if preview is None:
            raise Rejected("stale_source")
        pre = preview["summary"]
        if not pre["export_allowed"]:
            raise Rejected("handoff_disabled")
        if a.get("confirmed_warning_sha256") != pre["warning_sha256"]:
            raise Rejected("confirmation_required")
        consent = dict(kind="export", preview_token=binding, **pick(a, "plan_sha256", "confirmed_warning_sha256"))
        if pre["states"]["handoff"] == "research_only":
            if a.get("research_handoff") is not True or (
                not a.get("research_acknowledgment_sha256")
                or a["research_acknowledgment_sha256"] != pre.get("research_acknowledgment_sha256")
            ):
                raise Rejected("research_ack_required")
            consent.update(route="phase_v2", research_handoff=True,
                           research_acknowledgment_sha256=a["research_acknowledgment_sha256"])
        elif a.keys() & {"research_handoff", "research_acknowledgment_sha256"}:
            raise Rejected("handoff_disabled")
        validate_adjoint_export(consent, dict(pre, preview_token=binding))
        arguments.update(consent=consent, expires_utc=preview["preview_expires_utc"])
        if pre["warning_sha256"] or consent.get("research_handoff"):
            action = "research_handoff" if consent.get("research_handoff") else "phase_warning"
            job.update(action=action, approval_sha256=digest([job["normalized_sha256"], action, consent]))

    def _plan(self, pins, job, a):
        name = job["kind"][4:]
        batches = []
        arguments = {}
        estimate = 0
        area = "tmp"
        if name == "simulate":
            area = "runs"
            if "resume" in a:
                require(set(a) == {"resume"})
                parent, source = pins.enter_context(self.ws.source(a["resume"], area, ("paused",)))
                self._latest(parent)
                cfg = _config(parent["config"])
                route = "run.resume"
                arguments = dict(checkpoint_file=str(source / "checkpoint.h5"))
                job["parent"] = a["resume"]
            else:
                cfg = _executable(_config(a["config"], a["profile"]))
                route = "run.full"
                arguments = dict(config=cfg.to_dict(), **pick(a, "checkpoint_interval_s"))
            job.update(config=cfg.to_dict(), grid=_counts(cfg))
            batches = [(grid_cells(job["grid"]), 1)]
            flight = query.preflight(job["config"], hx=cfg.flags.desktop_hx_v1)
            if flight["errors"]:
                raise Rejected("invalid")
            if cfg.flags.desktop_hx_v1:
                evidence = flight["calibration_evidence"]
                job["physics"] = dict(
                    resources_sha256=evidence["resources_sha256"],
                    evidence_sha256=evidence["overall"]["evidence_sha256"],
                )
        elif name == "design_multi_fidelity":
            route = "design.multi_fidelity"
            request, batches = _multi(a)
            arguments = dict(request=request)
        elif name == "optimize_start":
            area, route = "studies", "optimization.study"
            if a["kind"] == "adjoint":
                arguments, grid, solves = _adjoint_study(a, self.adjoint, self.threads, job)
            else:
                arguments, grid, solves = _study(a, self.bo)
            job.update(original=dict(a, config=arguments["config"]), grid=grid)
            batches = [(grid_cells(grid), solves)]
        elif name in ("optimize_resume", "fine_check", "study_load_design"):
            load = name == "study_load_design"
            resume = name == "optimize_resume"
            ref = a["design"]["study"] if load else a["study"]
            parent, source = pins.enter_context(
                self.ws.source(ref, "studies", ("paused",) if resume else ("completed",))
            )
            report = read(source / "optimization.json", 256 << 20)
            adjoint = parent["original"]["kind"] == "adjoint"
            if adjoint and not (load or resume):
                raise Rejected("unsupported")
            if not (source / "optimization-input.json").is_file() or report["state" if adjoint else "status"] != parent["state"]:
                raise Rejected("evidence_invalid")
            if load:
                route = "optimization.load_design"
                design = _row(source, report, a["design"])
                current = _config(a["current_config"], parent["original"]["profile"]).to_dict()
                if adjoint:
                    from tm1.applications.optimization.adjoint_study import ROLES
                    from .routes import phase_design

                    config, artifact = phase_design(source, parent["original"], design, report)
                    arguments = dict(config=config, result_id=artifact[3],
                                     role=ROLES[design["index"]],
                                     certification=report["certification"])
                elif design["variant"] == "field":
                    arguments = dict(
                        study_dir=str(source), current_config=current, design_index=design["index"]
                    )
                else:
                    from .routes import resolve_selection

                    config, _, _ = resolve_selection(source, parent["original"], design, current)
                    arguments = dict(config=config)
                job["design"] = design
            else:
                self._latest(parent)
                area = "studies"
                estimate = sum(f["bytes"] for f in parent["manifest"])
                job.update(
                    original=parent["original"],
                    grid=parent["grid"],
                    parent=ref,
                    revision=parent["summary"]["revision"] + 1,
                )
                if resume:
                    route = "optimization.resume"
                    if adjoint:
                        from tm1.applications.optimization.adjoint_study import checked_report
                        from .routes import adjoint_task

                        checked = checked_report(source, adjoint_task(job["original"]), "paused")
                        job.update(study_id=parent.get("study_id", parent["job_id"]), frozen_sha256=checked["input_sha256"])
                        _, grid, solves = _adjoint_study(job["original"], self.adjoint, self.threads, job)
                    else:
                        _, grid, solves = _study(job["original"], self.bo)
                    batches = [(grid_cells(grid), solves)]
                    arguments = dict(checkpoint_file=str(source / "optimization.json"), workers=1)
                else:
                    opts, batches = _fine(a, source, report, parent)
                    route = (
                        "optimization.continuous_fine"
                        if report["format"] == "optimization_v1"
                        else "optimization.fine_check"
                    )
                    arguments = dict(study_dir=str(source), workers=1, **opts)
        elif name == "export_paraview":
            area, route = "exports", "result.paraview"
            options = dict(a.get("options", {}), format="vtr")
            fields = options.get("fields", [])
            require(len(set(fields)) == len(fields))
            arguments = self._archive(pins, job, a["source"], vtr=True)
            estimate = (2 << 20) + 256 * grid_cells(job["grid"])
            arguments.update(options=options, budget_bytes=estimate)
            job.update(isolated=True, source=a["source"])
        elif name in ("lattice_qc", "export_ntop_bundle"):
            route = "geometry.lattice_qc" if name == "lattice_qc" else "geometry.phase_bundle"
            sample, source = a["sample"], a["source"]
            csv = a.get("route") == "csv_v1"
            require(csv == ("route" not in sample))
            for counts in (sample["counts"], sample.get("implicit_counts") or [2]):
                if (
                    min(counts) < 2
                    or max(counts) > LIMITS["axis"]
                    or math.prod(counts) > LIMITS["sample_points"]
                ):
                    raise Rejected("point_limit")
            write = a.get("op") == "write"
            require(not write or "plan_sha256" in a)
            research = {"research_handoff", "research_acknowledgment_sha256"}
            if research & a.keys() and not (write and not csv and "design" in source):
                raise Rejected("handoff_disabled")
            area = "bundles" if write else "tmp"
            arguments = {k: v for k, v in a.items() if k != "source" and k not in research}
            estimate = (512 << 20) if not csv else (128 << 20)
            if "config" in source:
                if write or csv:
                    raise Rejected("unsupported")
                arguments.update(config=_config(source["config"]).to_dict())
            else:
                arguments.update(self._archive(pins, job, source, csv=csv))
                if "study_ref" in arguments:
                    if not write and a.keys() & {"confirmed_warning_sha256", "plan_sha256"}:
                        raise Rejected("invalid")
                    if sample.get("min_wall_mm", math.inf) < arguments["original"]["adjoint"]["min_wall_mm"]:
                        raise Rejected("invalid")
                    self._handoff(job, a, arguments)
                elif research & a.keys():
                    raise Rejected("handoff_disabled")
            two_points = min(sample["counts"]) < 3
            if not csv and ("design" not in source or two_points):
                from tm1.applications.optimization import phase_bundle
                from tm1.physical_models.tpms_phase import _varying
                from .routes import phase_design

                try:
                    if "design" in source:
                        directory = Path(arguments["source_dir"])
                        config, _ = phase_design(directory, arguments["original"], arguments["design"],
                                                 read(directory / "optimization.json", 256 << 20))
                    else:
                        config = arguments.get("config") or arguments["run_config"]
                    phase_bundle.domain(config, sample.get("extrusion_depth_mm"))
                    if two_points and _varying(phase_bundle.field(config).L_ctrl):
                        raise Rejected("invalid")
                except phase_bundle.BundleError as exc:
                    raise Rejected(exc.code) from None
        else:
            area, route = "ntop", "private"
            estimate = 2 << 30
            arguments = self._ntop(pins, job, a)
        job.update(area=area, route=route, supported_actions=supported_actions(route, arguments))
        if route not in ("private", "optimization.load_design"):
            arguments.update(output_dir=str(self.ws.folder(job)))
        if job.get("frozen_sha256"):
            # Only the two official solves retain snapshots. Reserve space for the full journal too.
            estimate += 4 * self.runtime_bytes + (128 << 20)
        elif area == "studies":
            # Each batch and condition can retain a separate solver snapshot.
            estimate += 2 * self.runtime_bytes * sum(n for _, n in batches)
        budget = _budget(batches, estimate)
        if job.get("frozen_sha256"):
            budget.update(solves_bound=budget["solves"], cell_solves_bound=budget["cell_solves"], grid=job["grid"])
        job["initial_bytes"] = self.ws.capacity(budget["estimated_peak_bytes"])
        return arguments, budget

    def _latest(self, parent):
        if parent.get("engine") != self.engine:
            raise Rejected("build_changed")
        if any(
            r.get("parent", {}).get("job_id") == parent["job_id"] and r["state"] in ("completed", "paused")
            for r in self.ws.records.values()
        ):
            raise Rejected("stale_revision")

    def _busy(self):
        return Rejected("busy", **(dict(job_id=self.active["job_id"]) if self.active else {}))

    async def call(self, name, a, progress, version):
        try:
            if name in FAST or a.get("action") == "inspect":
                if self.queries >= 4:
                    raise self._busy()
                self.queries += 1
                try:
                    async with asyncio.timeout(5):
                        return await self._fast(name, a, version)
                finally:
                    self.queries -= 1
            return await self._admit(name, a, progress)
        except TimeoutError:
            raise Rejected("timeout") from None
        except (InvalidParams, Rejected):
            raise
        except ProtocolError as exc:
            code = exc.data["code"].removeprefix("study.")
            raise Rejected(code if code in {"capacity", "evidence_invalid", "stale_source", "handoff_disabled",
                                            "research_ack_required", "adjoint_unsupported"} else "invalid") from None
        except (ValueError, TypeError, KeyError, IndexError, OverflowError, WorkerError):
            raise Rejected("invalid") from None
        except OSError:
            raise Rejected("io") from None

    async def _admit(self, name, a, progress):
        rid = a["request_id"]
        args = {k: v for k, v in a.items() if k not in COMMON}
        limit = 120 if args.get("action") == "cancel" else TIMEOUTS.get(name[4:], 1800)
        timeout = a.get("timeout_s", min(limit, 600))
        require(timeout <= limit)
        policy = [
            self.ws.identity,
            self.engine,
            self.threads,
            self.ws.limits,
            self.host.identity if name.startswith("tm1_ntop_") else None,
        ]
        key = str(UUID(digest([self.ws.identity, rid])[:32], version=4))
        fingerprint = digest([name, args, timeout, policy, key])
        old = self.ws.requests.get(rid)
        if old and not a.get("dry_run"):
            if old["normalized_sha256"] != fingerprint:
                raise Rejected("conflict")
            return self._receipt(old)
        if self.active or self.admitting:
            raise self._busy()
        if not 1 <= self.threads <= min(4, available_threads()):
            raise Rejected("capacity")
        job = dict(
            job_id=key,
            request_id=rid,
            kind=name,
            state="accepted",
            engine=self.engine,
            normalized_sha256=fingerprint,
            created_utc=utc(),
            deadline_utc=utc(timeout),
            last_seq=0,
            events=[],
            progress={},
        )
        start = monotonic()
        self.admitting = key
        with ExitStack() as pins:
            try:
                plan = asyncio.create_task(asyncio.to_thread(self._plan, pins, job, args))
                try:
                    arguments, budget = await asyncio.shield(plan)
                except asyncio.CancelledError:
                    with suppress(Exception):
                        await plan
                    raise
                private = job["route"] == "private"
                approval = (private and (job["action"] != "check" or self.host.mode == "remote")) or (
                    job.get("action") in ("research_handoff", "phase_warning")
                )
                if a.get("dry_run"):
                    return dict(
                        admissible=True,
                        normalized_sha256=fingerprint,
                        limits=self.ws.limits,
                        requires=["host_approval"] if approval else [],
                        **budget,
                        **pick(job, "approval_sha256"),
                    )
                if approval and not private:
                    arguments["expires_utc"] = self.host.approval(
                        rid, job["action"], job["approval_sha256"], arguments["expires_utc"]
                    )
                if private:
                    arguments["expires_utc"] = (
                        self.host.approval(
                            rid, job["action"], job["approval_sha256"], job.get("check_expires")
                        )
                        if approval
                        else job["deadline_utc"]
                    )
                if monotonic() - start >= timeout:
                    raise Rejected("timeout")
                self.ws.event(job, "state", state="accepted")
                self.ws.save(job)
                self.ws.register(job)
                if "check_id" in args:
                    self.checks.pop(args["check_id"], None)
                self.active = job
                self.task = asyncio.create_task(self._run(job, arguments, pins.pop_all(), start + timeout))
            finally:
                self.admitting = None
        wait = a.get("wait_s", 0)
        if wait:
            end = monotonic() + wait
            n = 0
            task = self.task
            while not task.done() and end > monotonic():
                progress(n)
                n += 1
                await asyncio.wait({task}, timeout=min(0.26, max(0, end - monotonic())))
        return self._receipt(job)

    @staticmethod
    def _receipt(job):
        return pick(job, "job_id", "request_id", "state", "last_seq", "supported_actions", "deadline_utc")

    async def _control(self, a):
        job = self.ws.records.get(a["job_id"])
        if not job:
            raise Rejected("not_found")
        action = a["action"]
        if job["state"] not in ACTIVE:
            return dict(self._receipt(job), accepted=False)
        if job["state"] == action + "_requested":
            return dict(self._receipt(job), accepted=True)
        if action not in job["supported_actions"]:
            raise Rejected("action_unsupported")
        if job["state"] == "cancel_requested" and action == "pause":
            raise Rejected("action_unsupported")
        if job.get("isolated"):
            job["supported_actions"] = ["cancel"]
        self.ws.change(job, action + "_requested")
        job["stop_at"] = monotonic() + (30 if action == "pause" else 10)
        if self.child and job.get("isolated"):
            with suppress(BrokenPipeError, ConnectionResetError):
                self.child.stdin.write(b"p" if action == "pause" else b"c")
        return dict(self._receipt(job), accepted=True)

    async def _local_job(self, job, args):
        """Send one private request after the job joins the host process group."""
        from tm1.applications.worker.control import WindowsJob

        if self.threads > min(4, available_threads()):
            raise Rejected("capacity")
        group = None
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-B", "-X", "utf8", "-m", "tm1.mcp.routes",
            cwd=INSTALL, env=self.env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=4 << 20,
        )
        try:
            # The Windows venv launcher and its Python interpreter can have different PIDs.
            pid = json.loads(await proc.stdout.readline())["pid"]
            if self.worker.group:
                group = WindowsJob(kill_on_close=True)
                group.assign(pid)
            self.child = proc
            job["child_pid"] = pid
            self.ws.save(job)
            body = encode(dict(route=job["route"], args=args, threads=self.threads))
            proc.stdin.write(len(body).to_bytes(4) + body)
            if job["state"].endswith("_requested"):
                proc.stdin.write(b"p" if job["state"] == "pause_requested" else b"c")
            await proc.stdin.drain()
            while line := await proc.stdout.readline():
                message = json.loads(line)
                if "update" in message:
                    self._event("job.event", dict(type="update", data=message["update"]))
                else:
                    if await proc.wait() != 0:
                        break
                    return message
            raise Rejected("interrupted")
        finally:
            self.child = None
            proc.stdin.close()
            if group:
                group.close()
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()

    async def _worker_job(self, job, args):
        if self.threads > min(4, available_threads()):
            raise Rejected("capacity")
        status = await self.worker.call(
            "job.submit",
            dict(route=job["route"], args=args, cpu_limit=self.threads, idempotency_key=job["request_id"]),
        )
        job["worker_job_id"] = wid = status["job_id"]
        self.ws.save(job)
        sent = None
        while status["state"] not in TERMINAL:
            if job["state"].endswith("_requested") and job["state"] != sent:
                sent = job["state"]
                with suppress(WorkerError):
                    await self.worker.call("job." + sent.split("_")[0], dict(job_id=wid), timeout=5)
            await asyncio.sleep(0.12)
            status = await self.worker.call("job.status", dict(job_id=wid), timeout=5)
        return status

    async def _operation(self, job, args):
        if self.worker.failure is not None:
            await self.worker.close()
            await self.start()
        if job.get("isolated"):
            return await self._local_job(job, args)
        if job["route"] == "private":
            result = await self.host.execute(args, self.env, self.worker.group)
            if job["action"] == "check":
                key = str(uuid4())
                expires = utc(300)
                info = job["ntop"]
                info.update(result)
                self.checks[key] = dict(bundle=job["bundle"], info=info, expires_utc=expires)
                result = dict(check_id=key, expires_utc=expires, **pick(result["checked"], *TICKET_KEYS))
            return dict(state="completed", summary=result)
        if job["route"] == "optimization.load_design":
            design = job["design"]
            if design["variant"] == "field" and "config" not in args:
                args = await self.worker.call("optimization.load_design", args, timeout=1800)
            cfg = args["config"]
            check = await asyncio.to_thread(query.preflight, cfg, hx=cfg["flags"].get("desktop_hx_v1", False))
            return dict(
                state="completed",
                summary=dict(
                    config=cfg,
                    config_sha256=digest(cfg),
                    variant=design["variant"],
                    source=design,
                    check=dict(valid=not check["errors"]),
                    **pick(args, "result_id", "role", "certification"),
                    **pick(check, "calibration_evidence"),
                ),
            )
        try:
            return await self._worker_job(job, args)
        except Exception as exc:
            # A lost submit reply can leave a job in the Worker. End its lease
            # before the host admits another heavy job.
            self.worker.disconnect(exc)
            await self.worker.close()
            raise

    def _summarize(self, job, status):
        folder = self.ws.folder(job)
        area = job["area"]
        if area == "runs":
            ref = self.ws.freeze(job)
            if status["state"] == "paused":
                return dict(checkpoint=ref)
            return dict(run=ref, **_simulation(job, folder, status))
        if area == "studies":
            if job.get("frozen_sha256"):
                return _adjoint_result(job, folder, self.ws.freeze(job), status["state"])
            return _study_result(job, folder, self.ws.freeze(job))
        summary = status["summary"]
        if area == "exports":
            self.ws.freeze_vtr(job, summary)
            summary.update(source=job["source"])
        if area == "bundles":
            summary["bundle"] = self.ws.freeze(job)
        if job.get("preview_binding"):
            job["preview_expires_utc"] = utc(600)
        if "quality" in summary:
            quality = summary.pop("quality")
            job["quality"] = [dict(section=k, value=v) for k, v in quality.items()]
            summary.update(
                pick(
                    quality,
                    "continuous_topology",
                    "wall",
                    "distortion",
                    "openings",
                    "ports",
                    "failures",
                    "unresolved",
                    "state",
                )
            )
            if len(encode(summary)) > 64 << 10:
                for k in quality.keys() - {"coverage", "state", "export_allowed"}:
                    summary.pop(k, None)
                summary["quality_sections"] = list(quality)
        return summary

    async def _stop_operation(self, task, job):
        if not task.done():
            if job["route"] != "private" and not job.get("isolated"):
                if self.worker.group:
                    self.worker.group.close()
                elif self.worker.process.returncode is None:
                    self.worker.process.kill()
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    def _failed(self, job, code):
        if self.ws.verified_delivery(job):
            return
        if job["kind"] == "tm1_ntop_build" and self.ws.intent(job).is_file():
            state = "pending_remote"
            job["summary"] = dict(recovery_id=job["request_id"], delivery_state="unverified")
        else:
            state = "cancelled" if code == "cancelled" else "failed"
        self.ws.change(job, state, error=dict(code=code))

    async def _run(self, job, args, pins, deadline):
        task = None
        try:
            if job["state"] == "accepted":
                self.ws.change(job, "running")
            elif job["state"] == "cancel_requested":
                raise Rejected("cancelled")
            task = asyncio.create_task(self._operation(job, args))
            next_check = monotonic() + 1
            stopping = None
            while not task.done():
                now = monotonic()
                if now >= deadline and not stopping:
                    stopping = "timeout"
                    await self._control(dict(job_id=job["job_id"], action="cancel"))
                if (
                    now >= job.get("stop_at", math.inf)
                    or job["route"] in ("private", "optimization.load_design")
                    and job["state"] == "cancel_requested"
                ):
                    await self._stop_operation(task, job)
                    raise Rejected(stopping or "cancelled")
                if now >= next_check:
                    await asyncio.to_thread(self.ws.capacity, job=job)
                    next_check = now + 1
                await asyncio.wait({task}, timeout=0.1)
            status = task.result()
            state = status["state"]
            if job["area"] == "studies":
                pins.close()
                await asyncio.to_thread(self.ws.detach, job)
            failed_official = (state == "failed" and job.get("frozen_sha256")
                               and status.get("summary", {}).get("termination") == "official_recompute_failed")
            if state in ("completed", "paused") or failed_official:
                await asyncio.to_thread(self.ws.capacity, job=job)
                # Keep the output digest private until the last read and the terminal transition.
                published = job.copy()
                summary = await asyncio.to_thread(self._summarize, published, status)
                if job.get("frozen_sha256") and job["state"] == "cancel_requested":
                    raise Rejected(stopping or "cancelled")
                job.update(pick(published, "manifest", "output_sha256", "metrics", "pareto", "quality",
                                "trace", "progress", "preview_expires_utc"))
                if failed_official:
                    job["error"] = dict(code="official_recompute_failed")
                self.ws.change(job, state, summary=summary)
                self.ws.resolve_original(job)
            elif state == "cancelled":
                self._failed(job, stopping or "cancelled")
            else:
                code = (status.get("error") or {}).get("code")
                if code == "nonsmooth":
                    issue = nonsmooth_problem(status["error"]["nonsmooth"])
                    self.ws.change(job, "failed", error=pick(issue, "code", "message_zh", "nonsmooth"))
                    return
                self._failed(
                    job,
                    code
                    if code
                    in {
                        "stale_source",
                        "invalid",
                        "evidence_invalid",
                        "point_limit",
                        "depth_required",
                        "capacity",
                        "research_ack_required",
                        "handoff_disabled",
                        "build_changed",
                    }
                    else "compute_failed",
                )
        except asyncio.CancelledError:
            if task:
                await self._stop_operation(task, job)
            self.ws.finish_interrupted(job)
        except Exception as exc:
            if task and not task.done():
                await self._stop_operation(task, job)
            if job.get("frozen_sha256") and isinstance(exc, Rejected) and exc.code == "interrupted":
                self.ws.finish_interrupted(job)
                if job.get("recover_prefix"):
                    await asyncio.to_thread(self._recover, job)
            else:
                self._failed(job, exc.code if isinstance(exc, Rejected) else "output_invalid")
        finally:
            pins.close()
            self.active = None

    async def close(self):
        if self.active:
            job = self.active
            pause = job["state"] == "pause_requested" or (
                "pause" in job["supported_actions"] and job["state"] != "cancel_requested"
            )
            await self._control(dict(job_id=job["job_id"], action="pause" if pause else "cancel"))
            done, _ = await asyncio.wait({self.task}, timeout=30 if pause else 10)
            if not done:
                self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)
        if self.worker:
            await self.worker.close()
