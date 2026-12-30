# Stable public JSON API and integration contracts

`tm1.api` (`src/tm1/api.py`) provides a thin, stateless JSON facade for
inverse modeling pipelines, surrogate data generation, MCP servers, and AI
agents. Every response includes `api_version` (`"1.0"`) and serializes with
`allow_nan=False` (non-finite floats normalize to `null`).

## Desktop

The host starts the Worker with `--desktop-physics hx-v1`. Check `connect.hello` for
`desktop_physics="hx-v1"`, `phase_v2=true` and `resources_sha256`. Keep the complete
canonical case from the host, including `flags.desktop_hx_v1`, `df_mode="experimental"`,
`extrap.allow=true` and `sco2_nu`. Discard responses from a different generation or draft
revision. Use `preview.grid.actual_shape` for the cell counts.

`CalibrationEvidence/v1` identifies the stage as `prepared`, `screening` or `solved`.
Only a measured overall status with both measured matches, two nonempty campaign record
IDs and no reasons identifies a measured case. Keep window checks, convergence,
exploratory scoring and formal eligibility separate. Show the original policy and
verified fixed CO₂ factors for read-only archives. Use `history_copy` to create a draft,
show the changes and request a new preview. Keep sealed FactSets intact. A
`Comparison/v1` with `grouped_only=true` permits separate groups without a common
baseline, ranking, differences or PEC.

Use the [study schema](../src/tm1/applications/worker/study_v1.json) with
`study({generation, request})`. Quick requests copy `desktop_hx_v1`, `parameter_version`
and `resources_sha256` from the defaults. Full 3D requests carry the template and
envelopes. Omit `smoothness` when disabled. A continuous study can request
`spline_gradient_v1` with at least one positive finite `max_grad_L` or `max_grad_t`
in mm/mm. Check `proposal_policy` and the candidate's `smoothness_checks`.

Use `sample.route="phase_v2"` and `sampling="boundaries"`. Supply an extrusion depth
only for a 2D source without depth. Optional `implicit_counts` requests a fifteenth
file. A failed implicit check requires an explicit change and a new preview.
Cancel through `study` control only when the job lists `cancel`. Check `export_allowed`,
the preview token, expiry and file list. For warnings, show the ordered list and
require confirmation of the current `warning_sha256`. Send `ntop_save` the generation
and a v1 request with `request_id`, `preview_token`, `plan_sha256` and, only on
confirmation, `confirmed_warning_sha256`. A null response data value means the user
canceled folder selection. For `publish_unknown`, check the original request and
destination before another save. Verify the receipt and use its `reveal_token` with
`ntop_reveal` in the same generation.

For dual-mode one-click `.ntop` modeling (`tm1.ntop-build/1`), configure a local
`ntopcl.exe` + templates directory or a remote HTTPS (or explicit Tailscale HTTP)
workstation via `ntop_configure`, check policy/template/schema bindings with
`ntop_check`, build and atomically publish `model.ntop` + audited evidence via
`ntop_build`, reveal verified deliverables with `ntop_build_reveal`, and inspect,
fetch, cancel, or reconcile interrupted jobs with `ntop_recover`. See
[05-ntop-build.md](desktop-contracts/05-ntop-build.md) for the complete IPC,
audit, and recovery contract.

## Public Python functions

| Function | Input | Output | Purpose |
| --- | --- | --- | --- |
| `tm1.api.json_schemas()` | none | JSON Schema Draft 2020-12 bundle | Export tool schemas for MCP/agents and automated validators. |
| `tm1.api.validate_config(cfg)` | `ComputeConfig` or dict | `{api_version, valid, dimension, pipeline, grid, df_mode, fluids, errors}` | Fast schema and physical-bound validation without solving. |
| `tm1.api.simulate(cfg)` | `ComputeConfig` or dict | `{api_version, ok, dimension, converged, Q_W, Q_unit, dP_A_Pa, dP_B_Pa, T_out_A_K, T_out_B_K, qualification, residuals, timings_s, warnings, extrap_reasons, metadata}` | Run one coupled 2D or 3D solve on the canonical contract. |
| `tm1.api.design_multi_fidelity(req)` | dict (`cases`, `port_template`, ...) | `{api_version, format, port_template, l0_total_candidates, l0_feasible_shortlist, l1_candidates, verification_3d, timings_s}` | Run L0 1D screening -> L1 3D coarse custom-port re-sizing -> L2 optional 3D fine verification. |

## CLI JSON interface

`python -m tm1.api` writes pure JSON to `stdout` and redirects solver logs to
`stderr`:

```sh
python -m tm1.api schemas
python -m tm1.api validate < config.json
python -m tm1.api simulate --input config.json
python -m tm1.api multi-fidelity --input design_request.json
```

Exit codes: `0` when valid/converged/completed, `2` when validation fails or a
simulation does not satisfy convergence/qualification gates.

## Units and port conventions

- Lengths (`L_dom_m`, `H_dom_m`, `Lz_m`, port centers/widths): meters `[m]`.
- TPMS cell geometry (`L_cell_mm`, `t_wall_mm`): millimeters `[mm]`.
- Temperatures: Kelvin `[K]`; absolute pressures and pressure drops: Pascals `[Pa]`.
- Mass flows: `[kg/s]`; thermal duty `Q_W`: `[W]` in 3D, `[W/m]` in 2D (`Q_unit` records the active unit).
- Flow directions `dir`: `0=+x`, `1=-x`, `2=+y`, `3=-y`, `4=+z`, `5=-z`.
- Custom partial ports in `design_multi_fidelity` use `port_template={"kind": "partial_template", "side_A": {...}, "side_B": {...}}` with normalized `[0, 1]` fractions `in_ctr_frac`, `in_w_frac`, `out_ctr_frac`, `out_w_frac`.

## Error and qualification semantics

- Invalid inputs raise `ValueError` in `simulate` / `design_multi_fidelity` or return `valid=False` with structured `errors` in `validate_config`.
- Missing native binaries or ABI mismatches fail explicitly without silent Python fallback.
- Never assume `converged == True` implies `ok == True`: inspect `qualification` and `extrap_reasons` before using outputs for formal design or inverse-model training.
