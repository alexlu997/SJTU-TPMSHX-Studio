# Stable public JSON API and integration contracts

`tm1.api` (`src/tm1/api.py`) provides a thin, stateless JSON facade for
inverse modeling pipelines, surrogate data generation, MCP servers, and AI
agents. Every response includes `api_version` (`"1.0"`) and serializes with
`allow_nan=False` (non-finite floats normalize to `null`).

## MCP over standard input and output

Start one server per client. Use an absolute path to an empty local directory or
to a workspace that this server created. Keep it outside the source, installation
and desktop workspace trees. From the repository root, run

```powershell
$env:PYTHONPATH = (Resolve-Path .\src).Path
& (Get-Content .venv-path -TotalCount 1) -B -X utf8 -m tm1.mcp --workspace E:\TM1-MCP
```

In a linked worktree, set the native extension variables to the published
libraries. The host can also set `--native-library` and `--native-table-directory`.
From the root of a desktop kit that includes this module, run

```powershell
.\engine\python\python.exe -B -X utf8 -m tm1.mcp --workspace E:\TM1-MCP
```

Use one UTF-8 JSON-RPC object per line (LF or CRLF). Do not send batches.
Send `initialize`, then `notifications/initialized`. Only `ping` can bypass the
handshake. The server accepts `2025-11-25` and `2025-06-18` and proposes the
first version for other clients. Use a new request ID for each RPC. Read
`tools/list` for the active schemas. A tool returns the same JSON in
`structuredContent` and text. Check `isError` before you use `data`.
Read `tm1://schema/compute/v1`, `tm1://schema/study/v1`, `tm1://schema/tools/v1`
and `tm1://limits/v1` for the contracts. Use only the summary URIs that the
server returns in this session.

| Scope | Tools |
|---|---|
| Queries and control | `tm1_capabilities`, `tm1_validate_config`, `tm1_tpms_point`, `tm1_preview_grid`, `tm1_job_status`, `tm1_job_control` |
| Simulation and design | `tm1_simulate`, `tm1_design_multi_fidelity`, `tm1_optimize_start`, `tm1_optimize_resume`, `tm1_fine_check`, `tm1_study_load_design` |
| Geometry and export | `tm1_lattice_qc`, `tm1_export_ntop_bundle`, `tm1_export_paraview` |
| Optional modeling | `tm1_ntop_check`, `tm1_ntop_build`, `tm1_ntop_recover` |

Supply a UUIDv4 `request_id` for each job. Retry with the same key and inputs
to get the same job. Use `dry_run` to check the budget without submission.
Set `timeout_s` for execution and `wait_s` (0 to 5) for the initial wait.
Cancel the wait with `notifications/cancelled`. Use `tm1_job_control` for a
persisted job. Supply both `job_id` and `output_sha256` to reuse a result.
Use a new key for a resume or a new revision.

Poll `tm1_job_status` by `job_id` or `request_id`. For any section, pass
`next` as `cursor` in the same session to read the next page. Use `after_seq`
only with `section="events"` or omit `section` to get events after that
sequence number. Do not combine `after_seq` with `cursor`. The `metrics`,
`pareto`, `quality`, and `trace` sections reject `after_seq` with `invalid`.
For an adjoint study (`kind="adjoint"`), use `section="trace"` (`limit` 1–20) to
read committed accepted surrogate steps sequentially; active cursors pin job,
section, watermark, and prefix hash, and sealed cursors pin `output_sha256`.

`tm1_optimize_start` separates `parametric`, `continuous`, and `adjoint` into
closed schema branches. The `adjoint` branch requires `ADJOINT_INTERFACE_VERSION = 2`
(`air`, `water`, `sco2`, `co2`; no PyTorch dependency), uses `desktop_hx_v1` 3D
configs with explicit `field_spec` / `smoothness` / `adjoint` bounds, and enforces
foreground limits (`3,456` cells, `14,000` flow DOF per side, `38,000` total DOF,
`1,024` decision dimensions, `solves_bound = 4e + 2`, `max_evals <= 127`).
Pause/cancel via `tm1_job_control` and resume only a verified `paused` parent
revision via `tm1_optimize_resume`. Official recompute roles map index `0` to
`baseline` and index `1` to `candidate` (`base / coarse / field`) for
`tm1_study_load_design`, `tm1_lattice_qc`, `tm1_export_paraview`, and
`tm1_export_ntop_bundle` (`phase_v2` only; `fine_check`, `csv_v1`, and baseline
modeling handoff are rejected).

For `branch_policy="reject"`, accept only steps on the same DF patches.
A genuine active tie or an initial DF derivative jump can stop the job.
Read `error.code="nonsmooth"`, `error.message_zh`, and `error.nonsmooth`
in `tm1_job_status`. The [Study contract](desktop-contracts/06-adjoint-study.md)
defines the physical evidence and the explicit `one_sided` policy.

For `profile="legacy"` with `zones.enabled=true` and `zones.axis="grid"`,
supply `L_cell_mm` and `t_wall_mm` per cell. The aliases `L` and `t` also
use mm. Duplicate values for the same dimension must agree. Use the archived
grid case and its verified design fields for a run export.

`tm1_export_paraview` streams a single verified RectilinearGrid (`vtr`,
compression `none` or `zlib`, up to 11 unique fields: `Ta`, `Tb`, `Ts`,
`P_report_A`, `P_report_B`, `vmag_A`, `vmag_B`, `velocity_A`, `velocity_B`,
`L_field_m`, `t_field_m`) from an archived `source.design` or `source.run` into
`exports/<job_id>/result.vtr` and reports `diagnostic_only` and `limitation_zh`
when design qualification failed.

`tm1_preview_grid` returns the grid construction method in `grid_kind`.
`nonuniform` is true if cell widths vary along at least one axis.
A port can align with an equally spaced grid.

Select `legacy` or `desktop_hx_v1` to match the input configuration.
Preview a bundle before you write it. Only a sealed `phase_v2` bundle can
start a build. The bridge checks both metadata files before the remote
schema request and again before upload. A watermarked research package
can pass offline verification only. Use `csv_v1` for a continuous study archive.
For `phase_v2`, set each value in `sample.counts` to at least 3 if the cell
size varies. A constant cell size permits 2 points per axis. Both `dry_run`
and submission check the selected field for QC and bundle export.

Use the same `design` for `tm1_study_load_design` and the `source.design` of
`tm1_lattice_qc` and `tm1_export_ntop_bundle`. Supply `study`, `index` and
`row_sha256` from one study revision. For a parametric design, also supply
`condition_id` and `grid`. On the coarse grid, omit `variant` to use the
completed rounded batch for that condition when available, or the raw batch
otherwise. Set `variant` to `raw` or `rounded` to require that exact batch.
The fine grid requires rounded evidence and defaults to `rounded`. Both
`dry_run` and submission reject a missing selection with `stale_source`.
For a continuous design, omit the condition and grid. Its only variant is
`field`. Compare `variant` and `config_sha256` in the completed summaries
before you use a preview. The load summary also records the variant in `source`.

Read the original `constraint_checks` on the `pareto` page of
`tm1_job_status` for the coarse grid. For a continuous study,
`tm1_fine_check` reports each recomputation in
`checks`. Read `fine_constraint_checks[condition_id].feasible` for each
constrained condition. Its `exceeded` list names positive residuals, for
example `pressure_excess_B`. Only a design that passes all fine-grid constraints
has `state="passed"`, `feasible=true` and an index in `verified`. Any failed
condition gives `state="flipped"`, `feasible=false`,
`reason="fine_constraints_exceeded"` and an index in `flipped`. Without
engineering constraints, the check reports `state="recomputed"`,
`feasible=null` and `reason="no_engineering_constraints"`. Neither list
includes that index. `pending` contains Pareto indices without a check.
Parametric checks retain their recorded point status. Only `passed_formal`
and `passed_exploration` enter `verified` for those studies.

The server locks the workspace and allows four queries and one heavy job
without a queue. Set `--threads` from 1 (default) to the smaller of 4 and the
available CPU count. The server reserves space and checks usage during jobs.
Use a host quota for a hard disk limit. The host can register local directories
separately with `--allow-read-dir alias=path` and `--allow-export-dir alias=path`.
Both lists start empty. Tools use managed IDs and never accept host paths.

`--ntop-mode none` hides the modeling tools (15 tools visible; 18 with `local`
or `remote`). For `local`, set `--ntop-exe` and `--ntop-templates`. For
`remote`, set `--ntop-origin` and supply the credential in `TM1_NTOP_TOKEN` or
the variable named by `--ntop-token-env`. Only the host can enable
`--ntop-allow-tailscale-http`. The default approval mode is `deny`. To authorize
a remote check, build, fetch, cancellation, or an offline `phase_v2`
`research_handoff` / `phase_warning` export, set
`--ntop-approval-mode file --ntop-approval-dir DIR` to a private existing
directory outside the workspace and registered directories (valid even with
`--ntop-mode none` for offline research handoff). After previewing the bundle
and reviewing all rejection reasons and geometry warnings, submit the write
parameters with `dry_run=true` (including `research_handoff=true` and
independent `research_acknowledgment_sha256`, plus `confirmed_warning_sha256`
when warnings exist) to obtain `approval_sha256`. After human review, the host
writes `<request_id>.json` with `request_id`, `action` (`check`, `build`,
`fetch`, `cancel`, `research_handoff`, or `phase_warning`), the dry run's
`approval_sha256`, and timezone-aware UTC ISO 8601 timestamps `issued_utc` and
`expires_utc` (at most 300 seconds apart). Resubmit the exact inputs without
`dry_run`. Watermarked `research_unqualified` bundles remain strictly offline:
`tm1_ntop_check` and `tm1_ntop_build` always reject them with `handoff_disabled`.
The single-use `check_id` expires after 300 seconds. If submission loses its
reply, use `tm1_ntop_recover` with `action=inspect` and the original request ID.
Inspection reads only local evidence. A fetch or cancellation needs fresh
approval and preserves the original remote ID.

## Desktop

The host starts the Worker with `--desktop-physics hx-v1`. Check `connect.hello` for
`desktop_physics="hx-v1"`, `phase_v2=true` and `resources_sha256`. Keep the complete
canonical case from the host, including `flags.desktop_hx_v1`, `df_mode="experimental"`,
`extrap.allow=true` and `sco2_nu`. Discard responses from a different generation or draft
revision. Use `preview.grid.actual_shape` for the cell counts.

While `check_status="verifying"`, `history.list` returns null for convergence
and each field in `Q` and `eligibility`. For `check_reason="seal_pending"`,
retry `history.open` or `history.report_facts` when the files become available.
These calls and `history.rebuild` can verify and seal records from an earlier Worker.
For `check_reason="terminal_unreadable"`, the active Worker retries after the child
exits. If a lock blocked recovery of an earlier session, restart after it clears.
For saved runs, a completed `run.json` commits the result. Later cancellation
requests do not change its state.
A conflict between the saved results, metrics, summary or index stops
`history.rebuild` and preserves the existing index.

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

For integrated four-fluid free-form discrete adjoint studies (`kind="adjoint"`,
`ADJOINT_INTERFACE_VERSION = 2`), read-only `study.open_design` tickets,
`study.trace` incremental paging, independent 4-layer certification
(`recompute / comparison / physical / design / qc / handoff`), diagnostic
ParaView `.vtr` export, and explicit offline `ResearchSave` (`research_handoff=true`
with independent `research_acknowledgment_sha256`), see
[06-adjoint-study.md](desktop-contracts/06-adjoint-study.md).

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
