"""Recompute a continuous design on a finer grid without changing recommendations."""

from dataclasses import replace
from tm1.data_types.compute_config import ZoneInputConfig
from tm1.file_io.file_snapshot import copy_tree, copy_saved_file
from tm1.file_io.text_file import read_json, write_json
from .multi_condition import evaluate_compact_condition_batch
from .multi_condition_optimizer import _saved_conditions, validate_continuous_search
from .mass_design import mass_observation, validate_mass_requirements


def recompute(source, out, args, context):
    record = read_json(source / "optimization.json")
    i = args["design_index"]
    grid = args["fine_grid"]
    if (
        record["status"] != "completed"
        or record["dimension"] != 3
        or i not in record["pareto_indices"]
        or str(i) in record.get("continuous_checks", {})
        or not grid
        or len(grid) != 3
    ):
        raise ValueError("Select a completed 3D Pareto design and a new fine grid.")
    row = record["history"][i]
    frozen = read_json(source / "optimization-input.json")
    validate_continuous_search(frozen, record)
    inputs = _saved_conditions(frozen)
    mass = frozen.get("mass_requirements")
    if mass is not None:
        mass = validate_mass_requirements(mass, [cid for cid, *_ in inputs])
    if mass != record.get("mass_requirements"):
        raise ValueError("Saved mass requirements differ from the frozen input.")
    coarse = inputs[0][1].solver
    if any(
        type(n) is not int or n <= getattr(coarse, "N" + a) for a, n in zip("xyz", grid)
    ):
        raise ValueError("Refine all three axes.")
    context.control.check_cancelled()
    copy_tree(source, out, copy_function=copy_saved_file)
    base = [
        (
            cid,
            replace(
                cfg, solver=replace(cfg.solver, Nx=grid[0], Ny=grid[1], Nz=grid[2])
            ),
            a,
            b,
        )
        for cid, cfg, a, b in inputs
    ]
    zones = ZoneInputConfig(
        enabled=True,
        axis="continuous",
        config=dict(frozen["field_spec"], x_decision=row["x_decision"]),
    )
    design = [(cid, replace(cfg, zones=zones), a, b) for cid, cfg, a, b in base]
    rel = f"continuous_{i:04d}"
    root = out / rel
    root.mkdir()
    kwargs = dict(control=context.control, workers=1, mid_solve_checkpoint=False,
                  allow_nu_re_extrapolation=(mass or {}).get("allow_nu_re_extrapolation", False))
    baseline = None
    if not mass:
        ref = evaluate_compact_condition_batch(
            [(cid, replace(cfg, zones=ZoneInputConfig()), a, b) for cid, cfg, a, b in base],
            output_dir=root / "baseline", **kwargs
        )
        if ref["status"] != "completed":
            raise ValueError("Fine baseline failed.")
        baseline = ref["summaries"]
    batch = evaluate_compact_condition_batch(
        design, output_dir=root / "design", baseline=baseline, **kwargs
    )
    if batch["status"] != "completed":
        raise ValueError("Fine design failed.")
    obj, checks = (
        mass_observation(batch["summaries"], mass)
        if mass
        else (batch["objectives"], {})
    )
    entry = dict(
        format="tm1.continuous-recheck/1",
        design_index=i,
        fine_grid=grid,
        directory=rel + "/design",
        x_decision=row["x_decision"],
        coarse_objectives=row["objectives"],
        fine_objectives=obj,
        delta={k: v - row["objectives"][k] for k, v in obj.items()},
        fine_constraint_checks=checks,
        eligibility={
            c["condition_id"]: c.get("eligibility")
            for c in read_json(root / "design" / "batch.json")["conditions"]
        },
    )
    record.setdefault("continuous_checks", {})[str(i)] = entry
    write_json(root / "check.json", entry)
    write_json(out / "optimization.json", record)
    return dict(
        state="completed",
        outputs=dict(
            report=str(out / "optimization.json"), fine_check=str(root / "check.json")
        ),
        summary={},
        error=None,
    )
