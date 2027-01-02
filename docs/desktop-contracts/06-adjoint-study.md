# Adjoint Study contract

## Availability and scope

Use `tm1.desktop-study/1` and the existing `v=1` envelope. The schema in
`src/tm1/applications/worker/study_v1.json` defines the closed objects.
The Worker also checks types, ranges, field combinations and evidence.
Reject unknown keys, duplicate keys, nonfinite numbers and booleans in
numeric fields. Use exact integers up to `2^53 - 1`. Use lowercase UUIDv4
identifiers and 64 lowercase hexadecimal digits for each SHA-256 digest.

Check `study.caps.adjoint` before use. An absent capability disables creation.
Check `enabled`, `reason_zh`, `interface_version`, supported physics, `limits`
and `default_settings`. Check `trace`, `readonly_design`, `certification` and
`phase_v2` separately. Operation names alone grant no access. This contract
reserves the operations in desktop HX mode. Until the handlers are ready,
the Worker returns `study.adjoint_unsupported` or `study.handoff_disabled`
before job admission. Keep verified history readable without a new solver.
Show only an unsupported summary for an unknown report format.

## Submit and admit

Send `study.submit` with `{v, op:"submit", request_id, task}`. For
`kind="adjoint"`, require exactly `kind`, `base:Base`, `topology:Topo`,
`field_spec:FieldSpec`, `smoothness:Smoothness` and `adjoint:AdjointConfig`.
Freeze one condition in `base={revision, config}`. Match `topology` to
`config.geometry.tpms`. Set `delta_levelset` to zero. Keep the inlet mode
and set points fixed. Use fixed mass flow on both sides by default.
Check the actual domain, full ports, phases, inlet temperatures and pressures
before the solve. Require positive baseline heat release and pressure drops.

Use L-BFGS-B and mode `adjoint_q_dp`. Increase A-side heat release and limit
both pressure drops. Reject `search`, `conditions`, `objective_mode`,
`mass_requirements`, `parametric_space`, `parametric_requirements` and all
other branch fields. Dispatch before any BO import or search calculation.
The base kit needs no PyTorch. Keep the existing quick, parametric, continuous,
fine, repeat and resume formats, defaults and digests. Reject fine checks,
repeat, Pareto selection and CSV v1 for an adjoint report.

Use three integer control counts from 2 through 32. Set `symmetric_y=false`
and `spline_order=1`. Use `spline_gradient_v1` with at least one positive
limit from `max_grad_L` and `max_grad_t`. Supply both limits by default.
Each pair below contains exactly two finite numbers. All fields are required.

| AdjointConfig field | Rule |
| --- | --- |
| `initial_mm` | Positive uniform L and t in mm, strictly inside their effective bounds |
| `min_wall_mm` | Positive. Use the greater of this value and the positive t lower bound. Keep both effective intervals inside the DF training domain. |
| `filter_radius_m` | Positive L and t radii in m |
| `smooth_weight`, `penalty` | Nonnegative weight and positive penalty |
| `pressure_factor` | A and B multipliers, each at least 1 |
| `steps` | Integer from 1 through 20 |
| `max_evaluations` | Integer from `steps + 1` through 128 |
| `branch_policy` | `reject` or `one_sided`. Show and record any one-sided choice. |
| `qc` | `on_demand` or `after_solve` |

Start with 12 × 8 × 8 cells, 4 × 4 × 4 controls per field, 128 variables,
three steps and 32 evaluations. Check the requested grid and the prepared
grid. Each control count must fit its axis. Require
`2 * n_ctrl_x * n_ctrl_y * n_ctrl_z <= 1024` and at most 3,456 cells
(24 × 12 × 12). Before factorization, check the actual flow counts against
14,000 DOF per side and the total against 38,000 DOF. Also enforce the
native memory limit and 16 million entries per SuperLU factor block.
Reject excess work with `study.capacity`. Never clip an input or enable
offline benchmark limits in a product client.

Use `optimization.study` with `args.kind="adjoint"`, `config` from the
frozen base, `topology`, `field_spec`, `smoothness`, `adjoint`, `workers=1`
and a new `output_dir`. Keep workspace paths private to the adapter.
Reuse `optimization.resume` for a verified parent. Match the format before
reading search fields. One request UUID and normalized intent identify one
job. On a lost response, call `study.lookup` with the same UUID.
Reject a changed intent as `study.request_conflict`.

Use `reject` by default. Ignore inactive flux ties at the roundoff limit.
Stop differentiation at a zero active margin or a material jump in a DF
partial derivative at a knot, snap band or air clamp. Never switch policy
after a failure. For a DF boundary trial, halve the step up to eight times.
Accept only feasible improvements on the same DF patches with unchanged
snap flags. Stop with `no_feasible_ascent` if none pass within budget.
With explicit `one_sided`, use the right DF derivative at interior knots
and the inward derivative at endpoints. Reset the optimizer curvature
after a patch or snap change.

## Status and trace

Use `Job={request_id, job_id}` for `study.status` and `study.control`.
The public heartbeat carries `job, attempt_id, seq, stage, stage_zh,
accepted_steps, max_steps, evaluations, max_evaluations, last_committed_seq,
restart_count, curvature_reset, supported_actions, percent, elapsed_ms,
message_zh`. Use the stages in `AdjointStage`. The Worker sets `stage_zh`
from `message_zh`. Allow a null `percent` when the stage has no estimate.
`restart_count` counts resumed attempts. A resume sets `curvature_reset`
to true. A line search can also reset curvature within an attempt.
Clients can coalesce heartbeats. A trial does not advance the trace.

For a terminal branch failure, return `state="failed"` and
`error.code="nonsmooth"`. Show `error.message_zh` with the stage, branch,
available physical evidence and the explicit policy choice. Preserve
`error.nonsmooth={stage, branch, branch_policy, ...}` in the job status.
For a native branch, use `flow`, `thermal`, `enthalpy` or `replay` as the
stage. Include `side` and `active_margin` for an active tie. Thermal and
enthalpy limiters (`thermal_minmod`, `enthalpy_minmod`) also report
`flux_kg_s` and `roundoff_kg_s`; `momentum_minmod` reports `side` and
`active_margin=0`. For `geometry`, require `df_knot`
or `df_snap` as the branch and include `axis`, `coefficient`,
`node_distance_mm`, `affected_cells`, `left_derivative`, `right_derivative`
and `jump`. Use the first coefficient with a jump as the witness and count
each affected cell once. A failed point has no gradient or trace row.

Send `study.trace` with `{v:1, op:"trace", after_seq, limit}` and exactly
one of `job:Job` for a live job or `ref:Ref` for a sealed attempt.
Omit the other key. Start at integer `after_seq=0`. Use a nonnegative
cursor and an integer limit from 1 through 64. Return
`{attempt_id, last_committed_seq, watermark, rows, has_more}` from one
committed head. Require `watermark == last_committed_seq`. Return only consecutive rows above the cursor up to that
watermark and page limit. Return an empty array at the watermark.
Set `has_more` if the page ends before the watermark. Reject an invalid
source or a cursor beyond its prefix. Advance to the last row, merge by
`(attempt_id, seq)`, fill gaps and verify the final trace against its Ref.

The initial row has `seq=1, step=0`. Increment both once per accepted step.
Each row carries `seq, step, evaluation, source="geometry_surrogate_v1",
control_sha256, sampled_sha256, Q_adv_A_W, Q_adv_B_W, dP_A_Pa, dP_B_Pa,
T_out_A_K, T_out_B_K, metrics, merit, heat_objective, penalties{smooth,pressure},
pressure_residuals[2], feasible, max_grad_L, max_grad_t, replay_defect,
linear_residual, iterations_by_rhs, df_side, df_patches, node_distance_mm,
df_crossings, snap_changes, active_fingerprint, branch_fingerprint,
backtracks, elapsed_ms`. Send both fingerprints as strings. Use
`metrics={Q_adv_A, Q_adv_B, dP_A, dP_B, T_out_A, T_out_B}` with the same
values and units as the six flat fields. Use `Q_adv_A, dP_A, dP_B` as
the keys in `iterations_by_rhs`. Each DF patch holds `L_mm[2], t_mm[2],
cells`. Give the two minimum node distances in L, t order. Use
`df_side=null` for strict steps and require `df_crossings == snap_changes == 0`.
For explicit one-sided steps, record `df_side="right"`.
Keep control vectors in the local archive.
Label thumbnails as proxy geometry. Never issue an official ID, Pick,
export source or official fact link for a proxy step.

## Report and qualification

Freeze the input, actual grid, inlet settings, units, CPU, solver, model
and proxy digests in `optimization-input.json`. In `optimization.json`,
use `format="optimization_adjoint_v1"` and include `input_sha256, state,
stage, termination, budget, history, trace_sha256, checkpoint, official,
selected_index, certification`. Use a null selection if no official row
is available. Omit `pareto_indices`.

Prepare and solve the baseline (index 0) and candidate (index 1) again
from the frozen case and their filtered controls. Check each official
archive, configuration, case ID, result ID, control and sample digests,
grid, convergence, six metrics, two mass flows, calibration, constraints,
source step and file hashes. Bind the canonical row body to `row_sha256`.
Exclude the derived key and the row digest itself. Issue a Key only for
a verified official row. A step number cannot select a design.

Keep the following four decisions separate. Store the six fields in
`certification.states` as `AdjointStates`. Attach reasons and evidence
digests to each decision. Keep each role's original physical evidence,
`design.status`, `design.eligible`, `design.reasons` and calibration.
Use the most restrictive supported decision across the two roles.

| Decision | States and gate |
| --- | --- |
| Official recomputation and comparison | `recompute` is `pending`, `running`, `passed` or `failed`. Set `comparison` to `unavailable` without both verified endpoints. Report `constraint_failed` if either official pressure drop exceeds its official baseline times its factor. Otherwise require `Q_A(1) > Q_A(0)` for `improved`. Use `no_gain` for all other comparisons. |
| Qualification | `physical` is `passed`, `failed` or `unverified`. `design` is `eligible`, `rejected` or `unverified`. Preserve all rejection reasons. Never label an ineligible result as certified. |
| Geometry | `qc` is `not_run`, `pass`, `warn`, `fail` or `unresolved`. An on-demand study starts with `not_run`. Require full voxel coverage, wall, refinement, topology, manifold and port evidence for the selected candidate. Require separate human confirmation for warnings. |
| Handoff | `disabled`, `ready`, `research_only`, `pending`, `published` or `unknown`. Require both official solves, improvement, physical acceptance and permitted QC for either export path. Require full design eligibility for `ready`. Reconcile `unknown` against the original identity before any retry. |

### Research Handoff

Only an explicit design rejection with `eligible=false` and complete reasons
can yield `research_only`. Missing evidence, failed physics, a failed
comparison or unresolved QC blocks export. Show the limitations and the
`research_unqualified` watermark in the UI. Include them in the manifest
and provenance. Bind both roles, all reasons, the disclaimer, the
watermark, source digests, QC, sample and policy to the sealed plan.

Use a separate human confirmation for the offline `phase_v2` package.
Validate the dedicated `ResearchSave` object. Forward all fields except
`v` and `request_id` into the `kind="export"` task. Keep the original
`Save` closed so an old host cannot discard consent fields. Require
`route="phase_v2"`, `research_handoff=true` and
`research_acknowledgment_sha256`. Compute the latter as SHA-256 of the
compact UTF-8 JSON array `["research_unqualified","phase_v2",plan_sha256]`
with the plan digest as a string. Omit all three fields for normal export.
Never use this path for a check, build, transfer or remote submission.

Resolve the original unexpired preview token. Recheck the plan digest,
`route`, `export_allowed`, `states`, `design`, `watermark` and both
confirmation digests before admission and publication. Match
`confirmed_warning_sha256` to the independent `warning_sha256` when
warnings exist. Omit it otherwise. Never substitute either digest for
the other. Return `study.research_ack_required` for missing or mismatched
research consent. Invalidate the preview on any evidence or policy change.
Require both research fields again at the package writer, even with an
empty warning list. Reject research fields on an ordinary export.
Both `ntop_mapping.json` and `provenance.json` carry
`source_format="optimization_adjoint_v1"`, `certification`, `states`,
`design`, `design_by_role` and `watermark`. A rejected design retains
the reasons and `disclaimer_zh` in each file. Permit offline integrity
checks. Before any schema request or job submission, require the same
positive qualification in both documents, verified calibration, eligible
roles with empty reasons, a null watermark and `handoff="ready"`.

## Read tickets and ownership

Send `study.open_design` with only `{v:1, op:"open_design", pick}`.
Use `Pick={key, condition_id, grid, variant}`, `Key={ref, index, row_sha256}`
and `Ref={study_id, attempt_id, revision, evidence_sha256}`. Use
`base/coarse/field` for the original-grid adjoint result. Reject screening
and incomplete results. Check commit, evidence, row and result identity.
Return a short-lived `DesignTicket` with `study_token, pick, config_sha256,
result_id, expires_utc, read_capabilities`. Bind it to the session,
generation, immutable Ref, role, Pick, config and result. Expire it on
release, timeout or generation change.

Allow concurrent history, trace, field, cached quality and mesh reads.
Pin files through the copy and recheck identity before and after it.
Use the ticket, Pick, configuration digest and expected result ID for
field reads. Discard stale replies and release their descriptors.
Never follow a newer head automatically. Do not write `locked.json`,
change the editor, grant save approval or take a writer lease for a
preview. Keep `load`, submit, resume, heavy QC and publication under
one generation-bound writer. Require an explicit save action for
ParaView. Mark an ineligible official result as diagnostic in its VTR
metadata and summary.

## Stop, resume and recover

Charge each evaluation before it starts, including trials, values-only
calls and restart checks. Write the row, vectors and checkpoint, flush
them, verify digests and atomically replace the head before notification.
Keep the previous valid prefix. Store the parent hash, step, sequence,
controls, best step, fixed objective scales, pressure limits, multipliers,
penalty, diagnostics, branch hash, spent budget, trace digest, solver
policy, phase and restart count.

Use `study.control` with `action="pause"` or `"cancel"` for the active Job.
Offer pause only at recoverable stages. Seal the last complete accepted
prefix as `paused`. A cancellation wins over a pending pause. Stop the
matching native generation and wait for child exit and lock release.
A terminal commit wins over a late cancellation. Never resume a cancelled
job. After a disconnect, reconcile locks and commits first. Seal a verified
prefix as paused with reason `interrupted` only after the writer has gone.

Submit `{kind:"resume", ref}` with a new UUID for the current paused head.
Check frozen inputs, software, model, CPU and prefix. Copy and verify the
checkpoint in a new attempt. Leave the parent unchanged. Replay the last
point and check metrics and branches. Preserve scales, counters and spent
budget. Reset L-BFGS-B curvature and report the restart. Restart incomplete
official solves or QC at a safe boundary. Never publish a partial archive.

## MCP and Harness v2

Dispatch the adjoint branch of `tm1_optimize_start` before search options.
Use the existing MCP job reference and a bound cursor for
`tm1_job_status(section="trace")`. Keep desktop tokens private. Charge
`4 * max_evaluations + 2` solves and the corresponding cell solves.
The 512-solve MCP quota permits at most 127 evaluations. Keep all other
workspace and QC limits. Map only official rows to a DESIGN.

Use `report_basis` and `report_facts` for the selected immutable attempt.
Project official metrics, units, differences, control digests, qualification,
calibration, warnings, QC, proxy sources and unverified items into
`StudyFactSet/v1`. Exclude paths, tickets and arrays. Keep
`StudyProposal/v1`, `StudyApproved` and `StudyBinding/v1` bound to the
approved source, thread, generation, request, task, engine and resource
digests. Require `automatic=false`. Take the lease before consuming approval.
Reconcile a lost reply with `report_lookup`. Approval grants no export,
warning acceptance, research consent, transfer or second run.

## Shared test vectors

Read `tests/python/worker/fixtures/study_v1/continuous_hx_request.json`.
Copy only `request.task.base`. Apply `base_patch` by section to its
`config`. Add this base to `task_fields` and use the request ID in
`trace.job` for submit. For a sealed trace, replace `job` with
`open_design.pick.key.ref` under `ref`. The digests below use test data.

```json
{
  "base_patch": {
    "solver": {"Nx": 12, "Ny": 8, "Nz": 8},
    "geometry": {"delta_levelset": 0.0},
    "fluid_A": {"mass_flow_kg_s": 0.0004},
    "fluid_B": {"mass_flow_kg_s": 0.001}
  },
  "task_fields": {
    "kind": "adjoint", "topology": "Gyroid",
    "field_spec": {
      "n_ctrl_x": 4, "n_ctrl_y": 4, "n_ctrl_z": 4,
      "symmetric_y": false, "spline_order": 1,
      "L_bounds": [7.02, 7.6], "t_bounds": [0.405, 0.499]
    },
    "smoothness": {"kind": "spline_gradient_v1", "max_grad_L": 0.035, "max_grad_t": 0.005},
    "adjoint": {
      "initial_mm": [7.251, 0.48], "min_wall_mm": 0.405,
      "filter_radius_m": [0.008, 0.006], "smooth_weight": 0.002, "penalty": 2,
      "pressure_factor": [1, 1], "steps": 3, "max_evaluations": 32,
      "branch_policy": "reject", "qc": "on_demand"
    }
  },
  "trace": {
    "v": 1, "op": "trace", "after_seq": 0, "limit": 64,
    "job": {
      "request_id": "88888881-2222-4222-8222-222222222222",
      "job_id": "11111111-2222-4333-8444-555555555555"
    }
  },
  "open_design": {
    "v": 1, "op": "open_design",
    "pick": {
      "key": {
        "ref": {
          "study_id": "22222222-2222-4333-8444-555555555555",
          "attempt_id": "33333333-2222-4333-8444-555555555555",
          "revision": 2,
          "evidence_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        },
        "index": 1,
        "row_sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
      },
      "condition_id": "base", "grid": "coarse", "variant": "field"
    }
  },
  "states": {
    "recompute": "passed", "comparison": "improved", "physical": "passed",
    "design": "rejected", "qc": "warn", "handoff": "research_only"
  },
  "research_save": {
    "v": 1, "request_id": "44444444-2222-4333-8444-555555555555",
    "preview_token": "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
    "plan_sha256": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
    "route": "phase_v2", "research_handoff": true,
    "research_acknowledgment_sha256": "d4242e3ad9a4b553e941ab76167f66b4e8ef5df29062c57ba4d8233782211e47",
    "confirmed_warning_sha256": "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"
  }
}
```
