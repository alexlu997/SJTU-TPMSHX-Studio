# SJTU-TPMSHX-Studio architecture

Version 0.6 uses C++ as the only numerical backend and Tauri (Rust + React/WebGL2) under `desktop/` as the desktop studio, alongside a pure-stdlib stdio MCP server (`src/tm1/mcp/`). Full 2D, full 3D, Quick Design, Bayesian optimization, four-fluid (`air`, `water`, `sCO₂`, `CO₂`) steady-state coupled discrete adjoint optimization, and the desktop studio target Windows x64; Linux x86_64 supports independent result evaluation; macOS arm64 remains an opt-in native build target.

## Layering and dependency rules

```text
desktop/ (Tauri Rust host + React/WebGL2 UI) <--> applications/worker (JSON-RPC + binary exchange)
tm1.api / applications (cli, design, optimization, worker)
        -> preprocess.api  (prepare_case) -> CaseData
        -> solvers.api     (run_case)     -> FieldResult
        -> postprocess.api (evaluate)     -> PerformanceResult
Shared support: data_types / physical_models / model_configs / file_io / run_control / cpp_interface
```

- All `src/tm1/physical_models/` calls into `src/tm1/cpp_interface/` funnel through the single internal gateway `src/tm1/physical_models/_native_gateway.py`.
- Legacy PySide6/Qt GUI code is retired; numerical and application layers carry no GUI toolkit dependencies.
- Missing native libraries or ABI mismatches fail explicitly with no numerical fallback.
- Physical constants live in `src/tm1/model_configs/` (`model_parameters_v1.json`, `preparation_df_v1.json`, `desktop_hx_v1.json`, `sco2_effective_nu.json`, `co2_segment2_v1.json`, `diagnostic_codes_v1.json`); `engineering/scripts/generate_native_model_coefficients.py` and `generate_diagnostic_codes.py` generate C++ headers from them so C++ and Python never duplicate constants.

## Four native images (`native/lib/<host>/`)

See [native stage interfaces](native-stages.md) for the authoritative active `INTERFACE_VERSION`, `PHASE_INTERFACE_VERSION`, `A1_INTERFACE_VERSION`, and `ADJOINT_INTERFACE_VERSION` numbers enforced by CI.

| Image | Core units | Role |
| --- | --- | --- |
| `_tm1_geometry` | `native/geometry/`, `native/bindings/` | TPMS cell geometry, `chi/Kss`, LUT material fields, grids, ports, splines, sigmoid fields, zones, Poisson 3D phase unwrapping, `normal_offset_v2` surface extraction, and C++17 `/fp:strict` full-box + 6-face continuous topological lattice certification (`lattice_cover.cpp`). |
| `_tm1_preparation` | `native/preprocess/` (`preparation_case_{common,zoned_2d,3d}.cpp`, `preparation_case.cpp`), `native/bindings/preparation_*.cpp` | Fluid properties, Nu, D-F, desktop `desktop_hx_v1` experimental calibration, unified 2D/3D (`prepare_2d`/`prepare_3d`) and Quick preparation, inlet queries, shared EOS/sigmoid caches. |
| `_tm1_solver` | `native/solver/{drivers,flow,thermal,adjoint,linalg,quick_design,stage}/`, `native/bindings/solver_*.cpp` | SIMPLE flow, unified coupled Newton-GMRES + Block-GMG thermal solver, true-enthalpy EOS with sCO₂ P-T acceleration tables, Quick Design, four-fluid (`air`, `water`, `sCO₂`, `CO₂`) steady-state coupled discrete adjoint (`ADJOINT_INTERFACE_VERSION = 2`, exact HEOS final-state polish, `eos_h_TP` enthalpy VJP, COLAMD SuperLU + `frozen`/`continuity_shift` Schur FGMRES), up to 64 CPU threads. |
| `_tm1_result` | `native/postprocess/` (`result_stage_metrics.cpp`, `result_stage.cpp`, `result_{core,arithmetic,metrics,balance,checks}.cpp`), `native/bindings/result_*.cpp` | Engineering metrics (`Q`, `dP`, `T_out`, H30 `h_A`/`h_v`/`Nu`/`Re`/`f_D`/`f_F`/`LMTD`/`UA`/`U`/`NTU`/`effectiveness`), physical balances, applicability checks, zone stats, qualification. |

## Repository layout

- `main.py` — unified CLI and worker entry point (`worker`, `prepare`/`solve`/`postprocess`/`run`/`resume`, `summary`, `design`, `optimize`).
- `desktop/` — Windows x64 Tauri desktop studio (`src-tauri/` Rust host & AI report harness, `frontend/` React + WebGL2 workbench/report/study views, `packaging/`, `tests/`).
- `src/tm1/` — standard `src/` Python package (`tm1`); includes `api.py` (stateless JSON API + JSON Schema export), `mcp/` (pure-stdlib stdio MCP server), `compute.py`, stage APIs (`preprocess/`, `solvers/`, `postprocess/`), `cpp_interface/` (with `.pyi` stubs), `file_io/` (HDF5/YAML/JSON + streaming VTK XML `.vtr`/`.vti`/`.vtu`), `applications/` (`design/`, `ntop/`, `optimization/`, `worker/`, `protocol/`, `cli/`, `recovery.py`), and `dev_tools/`.
- `native/` — C++ geometry, preprocess, solver, postprocess, numerics, headers, and nanobind bindings.
- `tests/` — Python regression suite (`tests/python/`, organized by subsystem + `support/`) and standalone C++ unit/smoke tests (`tests/cpp/`).
- `examples/` — sample JSON cases (`examples/cases/`) and runnable scripts (`examples/scripts/`).
- `engineering/` — locked dependency build scripts, CMake modules, CI path/hygiene verifier (`ci_classify.py`), and third-party notices.
