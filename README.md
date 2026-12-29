# SJTU-TPMSHX-Studio

SJTU-TPMSHX-Studio combines the TM1 C++/Python TPMS heat exchanger solver with the Tauri desktop workbench, study/optimization suite, and deterministic AI report harness (`desktop/`). C++ performs the numerical calculations (including experimental resistance calibration `desktop_hx_v1`, H30 engineering metrics, and Route 2 3D graded `L`/`t` Poisson phase with continuous full-box/6-face topological certification); Python provides the worker, CLI, Bayesian optimization, and dual-mode nTop reverse-modeling APIs (`tm1.ntop-build/1`); Rust and React provide the Windows x64 desktop studio.

## Computation layout

| Stage | C++ source | Python entry |
| --- | --- | --- |
| Prepare | `native/preprocess/`, `native/geometry/` | `src/tm1/preprocess/api.py` (`prepare_case`) |
| Solve | `native/solver/` | `src/tm1/solvers/api.py` (`run_case`) |
| Evaluate | `native/postprocess/result_stage.cpp` | `src/tm1/postprocess/api.py` (`evaluate`) |

Start with `src/tm1/compute.py` to trace the three-stage call order, or `src/tm1/api.py` for the stateless JSON API (`tm1.api`). Shared fluid properties and numerical kernels live in `native/numerics/`.

## Repository map

```text
├── main.py                      # Unified CLI & worker entry point
├── desktop/                     # Tauri + React studio workbench, AI report harness & packaging
├── src/tm1/                     # Python package (`tm1`)
│   ├── api.py, compute.py       # Stateless JSON API & three-stage runner
│   ├── preprocess/              # 2D/3D/Quick preparation & preflight
│   ├── solvers/                 # Solver stage wrappers & physical ledger
│   ├── postprocess/             # Metrics evaluation, claims & export
│   ├── cpp_interface/           # Native extension loaders & .pyi stubs
│   ├── physical_models/         # Fluid/TPMS/Nu/D-F models & surrogates
│   ├── model_configs/           # Single-source JSON parameters & units
│   ├── data_types/, file_io/, run_control/
│   ├── applications/            # cli/, design/, ntop/, optimization/, worker/, protocol/
│   └── dev_tools/               # Environment lock checker
├── native/                      # C++20 computational core & nanobind bindings
│   ├── geometry/, preprocess/, postprocess/, numerics/
│   ├── solver/                  # drivers/, flow/, thermal/, linalg/, quick_design/, stage/
│   ├── include/tpmshx/          # Public C++ headers
│   └── bindings/                # nanobind modules (_tm1_geometry/preparation/solver/result)
├── tests/                       # Python regression suite (tests/python/) & C++ unit tests (tests/cpp/)
├── examples/                    # Sample JSON cases (cases/) & runnable scripts (scripts/)
├── engineering/                 # Locked native build scripts, CMake modules & requirements
└── docs/                        # Architecture, API contracts, build & solver guides
```

## Running TM1

Full computation targets Windows x64 (Python 3.13 primary; Python 3.12 verified in release CI); the Tauri desktop studio (`desktop/` / `TM1.exe`) runs on Windows x64. Linux x86_64 supports independent result evaluation; macOS arm64 builds remain available as an opt-in manual CI target.

```bash
python main.py                  # Show CLI / worker usage (launch TM1.exe for desktop studio)
python main.py run case.json    # Full 2D/3D CLI solve
python main.py design ...       # Quick Design sizing
python main.py optimize ...     # Multi-condition / parametric BO
```

## Documentation

- [Desktop studio & harness](desktop/README.md) · [Desktop contracts](docs/desktop-contracts/)
- [First run & build](docs/first-run.md)
- [Architecture](docs/architecture.md) · [Native stages](docs/native-stages.md) · [Unified solver](docs/unified-solver.md)
- [API contracts](docs/api-contracts.md) · [Numerical contracts](docs/numerical-contracts.md)
- [Capabilities](docs/capabilities.md) · [Model resources](docs/model-resources.md) · [Data catalog](docs/data-catalog.md)
- [Extending TM1](docs/extending.md) · [Verification](docs/verification.md) · [Python source map](src/tm1/README.md) · [Solver guide](native/solver/README.md)
