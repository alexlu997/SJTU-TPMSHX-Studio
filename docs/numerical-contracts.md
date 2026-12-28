# Numerical and runtime contracts

## Stage ownership and units

- Internal physics always runs in SI units (`m`, `K`, `Pa`, `kg/s`, `W`, `m/s`), with `float64` field arrays and `int32` zone masks.
- `CaseData`, `FieldResult`, and `PerformanceResult` are immutable stage DTOs transported in memory or via HDF5/JSON (`src/tm1/file_io/`).
- Numerical and application layers carry no GUI toolkit dependencies (legacy PySide6/Qt GUI is retired).

## Native stages and routes

- **Flow**: steady compressible/incompressible Darcy-Forchheimer SIMPLE (`F2`) with parallel structured geometric multigrid (`nx*ny*nz > 2000`), classical AMG/SuperLU CSR pressure solves (`<= 2000` cells), and staggered velocity faces.
- **Thermal**: LTNE solid-fluid coupled conservative energy (`T_a`, `T_b`, `T_s`) via unified coupled Newton-GMRES + 3D Block-GMG (`model-h`, `true-h` CoolProp tabular/HEOS, and constant-$c_p$ routes).
- **Quick Design & Multi-Fidelity 3D**: L0 coupled 1D/lumped screening (`run_design`) -> L1 coarse-grid 3D evaluation under exact custom `port_template` with damped `(Lx, s)` re-sizing (`multi_fidelity_design`) -> L2 optional fine-grid 3D verification (`verify_candidates_3d`).
- **Geometry & Route 2 nTop phase**: `_tm1_geometry` computes unwrapped 3D Poisson phases (`neumann_dct1_hermite_v2`), normal-offset dual-wall surfaces (`normal_offset_v2`), and chunked voxel connectivity/wall-thickness QC (`lattice_qc.py`) for uniform and graded `L(x,y,z)` + `t(x,y,z)` fields.
- **Continuation**: 2D and 3D runs support cooperative cancellation (`CancelToken`), checkpoint pause (`checkpoint.h5`), and exact resume via `run.resume`.

## Qualification, applicability, and physical balances

- Every evaluated result reports mass imbalances (`mass_imbalance_rel_A`, `mass_imbalance_rel_B`), energy imbalance (`energy_imbalance_rel`), convergence status, and H30 engineering metrics (`h_A`, `h_v`, `Nu`, `Re`, `f_D`, `f_F`, `LMTD`, `UA`, `U`, `NTU`, `effectiveness`; plus baseline-relative `PEC` in report comparisons).
- Desktop runs attach `CalibrationEvidence/v1` (`desktop_hx_v1`), explicitly disclosing extrapolation whenever no approved measurement campaign record covers the active case.
- Parameter applicability uses captured calibration envelopes (`[0.9 * L, 1.1 * U]` policy for surrogate interpolation bounds) and explicitly flags extrapolated or unconverged cases without silent clamping.
- Physical invariants verified by native C++ unit tests (`tests/cpp/simple_3d_unit.cpp`, `tests/cpp/coupled_thermal_3d_unit.cpp`, `tests/cpp/conservative_energy_smoke.cpp`): analytic Darcy-Brinkman pressure gradient, warm-start invariance, global mass conservation, geometric symmetry, isothermal zero-duty invariance, discrete global energy conservation ($< 10^{-9}$), and physical temperature ordering.

## Local data

- Raw experimental workbooks and CFD calibration tables stay in gitignored `data/raw_data/`.
- Local runs, checkpoints, and matplotlib/XDG caches stay in gitignored `.cache/`.
