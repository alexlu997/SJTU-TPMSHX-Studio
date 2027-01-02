# Capabilities and open work

The desktop studio, CLI, and multi-condition optimizer share `prepare_case → run_case → evaluate`. [Numerical contracts](numerical-contracts.md) define convergence, metric availability, and optimization eligibility by route. [Model resources](model-resources.md) define experimental applicability. The [data catalog](data-catalog.md) records reference versions. Native desktop operation, headless CI, numerical conservation, and experimental accuracy require separate acceptance evidence.

The three-module Python mainline, M-A, is complete. The extension scope, M-B, stays incomplete. The original task graph contained 45 nodes: 37 complete, 7 planned, and 1 blocked by dependencies. These counts are a historical snapshot. The table includes later additions.

A local kernel integration does not complete a full extension node or change its acceptance conditions. See [architecture](architecture.md) for current responsibilities and [API contracts](api-contracts.md) for public interfaces.

| V0.1 requirement | Currently inspectable scope | Undelivered or awaiting acceptance |
| --- | --- | --- |
| Independent preprocessing, solving, and postprocessing | Three public APIs and CaseData/FieldResult. Real process separation and M-A acceptance after merge are complete. | No open M-A item in this row. External backends are listed separately. |
| Shared workflow and external callers | GUI/CLI, design, optimization, parameter/effective-field examples, and handoff acceptance after merge are complete. | External backends and property extensions still require their listed acceptance checks. |
| Python/Numba route | Version 0.1 preserves both backends; 0.2 retires Python numerical and research-only entries. | Legacy PySide6/Qt GUI is retired; Tauri desktop (`desktop/`), CLI, preparation, postprocessing, optimization, and read-only historical result reading remain supported. |
| Native C/C++ backend | The only numerical backend, for rectangular dual-fluid full 2D/3D and Quick Design. It defaults to the matching local library. See [native stages](native-stages.md). | Record platform CI, visible desktop acceptance, complete performance and experimental accuracy for each release. A local pass does not close X10/X11. |
| OpenFOAM adapter | Public physical data is isolated from backends. | X20/X21/X22 lack real solving, conversion, and cross-validation. |
| Other external backends | Public execution accepts C++ only. Other backends fail explicitly. | No other external implementation is delivered. |
| Macroscopic and optional microscopic geometry | Fixed/zoned TPMS preparation and shared unit-cell geometry. | The macroscopic solver does not resolve real microscopic surfaces. An optional explicit microscopic mesh workflow is undelivered. |
| Mesh generation/import, boundaries, and materials | Orthogonal grids, Case file loading, actual openings, sides, directions, and design fields. | Arbitrary unstructured meshes and new formats are not directly solvable. |
| Experiment/CFD/DNS cleaning and fitting | Explicit offline entries, existing experiment/CFD reduction, and Nu/DF fitting. | The current water CFD workbook is missing. No independent DNS evidence exists. |
| Homogenized parameter calculation, reading, and interpolation | Case design fields, fixed geometry, versioned CFD tables, and independent model support. | Arbitrary directional homogenization models are not implemented. |
| Backend-independent homogenized intermediate layer | Public SI grid, physical fields, boundaries, and resource descriptions. C++ prepared inputs and FieldResult mappings keep the same contract. | OpenFOAM and general extension mappings require backend-specific acceptance. |
| Tensor representation preferred for directional parameters | Existing scalar/directional fields with explicit axis meaning. | General tensor contracts and anisotropic discretization stay under X30. |
| Properties separated from governing equations | Shared air, water, and sCO2 properties and correlations in `src/tm1/physical_models/`. | New providers need real integration. Persistent Cases cannot contain arbitrary callables. |
| Constant-property provider | Quick Design fixes evaluated properties within each thermal iteration pass. | This is not a general configurable constant-property provider. |
| Tabulated-property provider | Existing closure tables are not fluid-property tables. | No general fluid-property table adapter. |
| Fitted properties | A shared model supplies existing air/water formulas. | No general user-fit resource registration or cross-backend execution. |
| CoolProp / strongly variable sCO2 T-P properties | Actual state evaluation, enthalpy/property paths, and state checks. | Applicability, correlation evidence, and experimental Q acceptance keep separate limits. |
| REFPROP / user models | No runnable matching adapter. | X30 stays incomplete. License and runtime availability are not verified here. |
| Internal FVM responsibilities | C++ retains SIMPLE/LTNE, boundaries, discretization and convergence kernels. | Each route requires independent physical checks. Code does not establish experimental accuracy. |
| Darcy→DF→anisotropy, LTE→LTNE | Existing DF/LTNE capabilities stay. | Each staged capability needs separate acceptance. Existing physics is not rewritten to fill a checklist. |
| Q/ΔP/Tout | Computed from native evidence, with units and support status defined by mode. | Undefined or unsupported evidence returns a reason, without invented metrics. |
| h/Re/Nu/f/PEC | Implemented in v0.2.0 (`_tm1_result` and report comparisons): `h_A`, `h_v`, `Nu`, `Re`, Darcy & Fanning friction factors (`f_D`, `f_F`), `LMTD`, `UA`, `U`, `NTU`, `effectiveness`, and baseline-relative `PEC`. | Experimental accuracy acceptance and cross-policy comparisons remain explicitly guarded. |
| Field loading, visualization, and reports | HDF5 loading, real per-field 2D/3D WebGL2 & streaming ParaView XML (`.vtr`/`.vti`/`.vtu`), offline metrics, AI report harness v2 (schema v1–v5), and HTML/Markdown export. | Extended external format adapters and target ParaView client visual checks need separate acceptance. |
| YAML/HDF5/VTK/JSON | Formal implementations, layered IO, independent-process checks, and minimal-environment consumer verification are complete. | Skips and test scopes stay recorded. External format extensions need backend-specific acceptance. |
| Internal SI / schema_version | New persistent contracts use SI and schema versions. Previous leaf kernels have explicit mm adapters. | Full internal SI migration stays incomplete. X30 must migrate and verify each item. |
| pybind11, or C API where needed | Full 2D, full 3D, and Quick Design use the four nanobind extensions (`_tm1_geometry`, `_tm1_preparation`, `_tm1_solver`, `_tm1_result`); see [native stage interfaces](native-stages.md) for active ABI and capability versions. | Libraries, headers, and adapters must match. No pybind11 or unlisted capability is claimed. |
| Optimization changes only public design/homogenized fields | Supported Case design fields are inputs. Private matrices are not modified. | Broader tensors or arbitrary 3D fields need actual model support first. |
| First-stage gradient/adjoint reservation only | Four-fluid (`air`, `water`, `sCO₂`, `CO₂`) coupled discrete adjoint (`ADJOINT_INTERFACE_VERSION = 2`, exact HEOS `eos_h_TP` VJP + `continuity_shift` Schur FGMRES), 1,024-variable Layer B optimization, desktop Study `kind="adjoint"` UI, MCP adjoint closed-loop, and Harness v2 official adjoint facts/approval delivered in v0.6.0. | 2D Richardson derivatives, non-zero $\delta$ adjoint surrogates, 3D local-pressure CO₂ transport adjoint, and formal design certification for extrapolated geometries remain open. |
| Extensible DOE/GA/PSO/NSGA-II/Bayesian/gradient/surrogate methods | Existing optimization applications use public APIs. | Unimplemented algorithms stay unsupported. Extensibility is a scope statement. |
| Tests, examples, and documentation | Layered tests, public-call examples, and this tracking table. | Directory or test counts cannot replace acceptance evidence. |

H30 core engineering metrics shipped in v0.2.0 (`_tm1_result` and report comparisons); undefined quantities return explicit status reasons without invented values. X10/X11, X20/X21/X22, X30, and Z10 track remaining extension work. Completion of M-A architecture does not show full V0.1 acceptance.

## Desktop

| Area | Supported scope | Limit |
| --- | --- | --- |
| Workbench and history | Each side can use air, water, sCO₂ or CO₂. Gyroid and Diamond support a constant level-set offset and uniform or continuous fields. Full-duplex multiplexed RPC allows read-only history, field, mesh, report, and ParaView export operations during active solves and studies. | The desktop uses `desktop_hx_v1`. A legacy run stays read-only. Copy it to recheck the current policy. |
| Report and comparison | Proposals, sweep points, and Study candidates (`StudyReference`, `StudyFactSet/v1`, `QcFactSet/v1`, including `kind="adjoint"` official baseline/candidate roles) show sealed preparation, calibration, and 4-layer qualification evidence. AI Harness v2 adds per-thread turns, read-only Study/QC tools, and manual-only same-kind Study/nTop-preview proposals while keeping v1–v4 journals unchanged. | Different policies, formulas, fidelity tiers, or resources require separate groups. Native nTop delivery and offline `ResearchSave` commands stay strictly outside LLM tools. |
| Quick Design and optimization | Quick screening, selected verification, full 3D templates, parametric search, continuous spline gradient limits, and integrated four-fluid (`air`, `water`, `sCO₂`, `CO₂`) free-form discrete adjoint optimization (`kind="adjoint"`, up to `24×12×12` / 1,024 decision dimensions without PyTorch, lock-free `study.open_design` tickets and `study.trace` paging, dual official recompute, and independent 4-layer certification). | Verification needs one drag basis per screening study. If CPU BO is unavailable, select Sobol or Adjoint explicitly. An official recompute gain or exploration recommendation never overrides a rejected design qualification. |
| Geometry and nTop | [Locked 3D geometry](desktop-contracts/03-surface-mesh.md) with solved Study thermal field coloring (`study.export_field_block`/`group`), 3D QC defect markers, streaming ParaView export (`.vtr`/`.vti`/`.vtu`, including MCP `tm1_export_paraview` and diagnostic-only adjoint exports), C++17 `/fp:strict` continuous full-box/6-face topological and local tangent-ball certification, a 14-file phase package (`phase_bundle.py`, + optional 15th sampled implicit file, including watermarked offline `research_handoff`), [dual-mode one-click `.ntop` modeling (`tm1.ntop-build/1`)](desktop-contracts/05-ntop-build.md), and pure-stdlib stdio MCP server (`python -m tm1.mcp`). | Screening rows have no 3D solved field. Unqualified `research_only` adjoint candidates allow offline watermarked `phase_v2` export only via explicit independent acknowledgment and forbid remote `ntop_check`/`ntop_build` dispatch. Local `ntopcl.exe` signing requires Windows `WinVerifyTrust` and an approved template set. Geometry certification does not replace physical additive-manufacturing or leak-test acceptance. |

See the [desktop protocol](api-contracts.md#desktop) and [verification procedure](verification.md#desktop).

## Open nodes

| Node | State | Delivery and acceptance conditions |
| --- | --- | --- |
| H30 | implemented (v0.2.0) | Core H30 metrics (`h_A`, `h_v`, `Nu`, `Re`, `f_D`, `f_F`, `LMTD`, `UA`, `U`, `NTU`, `effectiveness`) and baseline-relative `PEC` are computed with explicit units and availability statuses; experimental accuracy remains a separate acceptance step. |
| X10 | implemented. Platform delivery awaits acceptance | C++ full 2D/3D and Quick Design independently consume public contracts. Version 0.2 completed C++ default selection and Python numerical consumer retirement. Visible desktop delivery still needs evidence for the delivered version. |
| X11 | macOS/Windows native numerical CI comparison passed. Overall acceptance open | Keep complete field/state/physical comparisons at unchanged thresholds. Add visible desktop and required performance evidence before closure. |
| X20 | planned | Select an OpenFOAM distribution and define model/data mappings. |
| X21 | planned | Implement a real OpenFOAM solver adapter. |
| X22 | planned | Complete OpenFOAM cross-backend acceptance. |
| X30 | planned | Deliver remaining property providers, general tensors/models, and internal SI migration. Keep original optional, staged, and reserved scope. |
| Z10 | blocked | Requires implementation and acceptance for H30, X11, X22, X30, and their prerequisites X10, X20, X21. Z00 is complete. |

The C++ row records migration progress. Other extensions keep their planned states. History keeps the complete V0.1 requirements and detailed node acceptance rules. This summary cannot show delivery of all features. Historical B40 evidence keeps 4/4 failed locked tests, NaN, nonconvergence, and exit states.

Later authorized independent references do not convert those records into passes. Software and architecture tests do not replace experimental accuracy acceptance.
