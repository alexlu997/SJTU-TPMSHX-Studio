# Native stage interfaces

All four native extensions are built with CMake + nanobind 3.1.0 via `engineering/scripts/build_native_dependencies.py`.

## Active ABI versions

```toml
_tm1_geometry = { INTERFACE_VERSION = 5, PHASE_INTERFACE_VERSION = 3 }
_tm1_preparation = { INTERFACE_VERSION = 5, A1_INTERFACE_VERSION = 1 }
_tm1_solver = { INTERFACE_VERSION = 3, A1_INTERFACE_VERSION = 1, ADJOINT_INTERFACE_VERSION = 1 }
_tm1_result = { INTERFACE_VERSION = 3, A1_INTERFACE_VERSION = 1 }
```

Binding entry points:

- `_tm1_geometry`: [geometry_module.cpp](../native/bindings/geometry_module.cpp)
- `_tm1_preparation`: [preparation_module.cpp](../native/bindings/preparation_module.cpp)
- `_tm1_solver`: [solver_module.cpp](../native/bindings/solver_module.cpp) (`solver_plane*.cpp`, `solver_volume*.cpp`)
- `_tm1_result`: [result_module.cpp](../native/bindings/result_module.cpp)

## Geometry phase interface 3

The `lattice_cover` entry point takes the same read-only phase maps as
`phase_sample`. It also takes verified tangent-ball bounds, the
half-width slope bound, a time budget, phase and width uncertainty
bounds, resource limits, site queries and a `PhaseCancel` flag. It
returns owned numeric rows for the volume graph, strict site incidence,
the six physical face graphs and optional period seams. The Python QC
layer validates the plan, constructs the interval proof and seals the
result. The standalone C++ kernel requires those trusted bounds.

The kernel releases the GIL, uses the requested thread pool and assigns
component identifiers by spatial traversal. It polls cancellation and
the common deadline. Use IEEE binary64, round-to-nearest with gradual
underflow, strict MSVC floating point or disabled fast math and FMA
contraction on GCC and Clang. The point evaluator uses absolute-error
intervals for the Hermite basis and a quadrant-reduced Taylor expansion.
It includes phase reduction, trigonometric remainder and rounding error.
See [the numerical contract](numerical-contracts.md#route-2-continuous-core-certificate)
for the projection and incidence tests. A geometry build with an older
phase interface cannot issue these certificates.

## Steady discrete adjoint interface 1

Use `tm1.solvers.adjoint.prepare_adjoint(config)` for a dual water or air case.
The wrapper packs the full saved case and applies private primal tolerances.
Call `case.solve(objectives, options=..., cancel=...)` or use the native entry
`adjoint_v1(prepared, controls, objectives, options, cancel=None)`.
The native solver retains the staggered faces. It checks the final residual
before it solves the coupled transpose. Only `status == "ok"` permits use of
the gradients. The default budget permits 14,000 flow unknowns per side.
Controlled benchmarks can use 27,000 subject to the memory limit.

Select one to eight objectives. Use `Q_adv_A`, `Q_adv_B`, `dP_A`, `dP_B`,
`T_out_A`, `T_out_B`, or `exchange_A_to_solid`. For a weighted sum, give
`id`, `weights`, and `unit`. The signed duties use the main boundary powers
in W/m for the coarse plane and W for a volume. The exchange uses the
volume integral of A-side heat transfer to the solid. Pressure uses Pa.
Temperature uses K. The interface excludes Richardson extrapolation and
the true-enthalpy solver.

Each gradient is an owned C-order binary64 array in physical axis order.
The inputs are `K` (m²), `cF` (1/m), `eps_A/B` (1), `A0_A/B` (1/m),
`Dh_A/B` (m), `k_ss` (W/(m K)), and `L` (m). Apply the separate
`d_scale_F_A/B` and `d_scale_K_A/B` terms to changes in side factors.
Sum the cell terms for a scalar factor. At fixed mass flow the porosity
gradient includes the change in inlet speed. Use `partial_u_in` only for
independent speed changes. For legacy cases, keep the porosity split
fixed and combine the two area and diameter gradients for shared fields.
For a change in dispersion or legacy heat transfer geometry, apply
`partial_reference` to the independent reference dimensions and to
the side and reference area densities and hydraulic diameters.

Use `return_fields=True` in the options to inspect the prepared design.
Pass all ten fields through `surrogate_fields` for a research design.
The native result records its source. A research call cannot produce an
official forward result. Use the private perturbation method only for tests.
Check `diagnostics` for replay defects, true linear residuals, factor fill,
memory, and active branches. The raw fingerprint includes roundoff signs.
The active fingerprint ignores fluxes below the relative roundoff threshold
of 1e-13 and slopes with only roundoff variation. Both use the same Jacobian.

## Binding and loading rules

- `src/tm1/cpp_interface/extensions.py` loads at most one build of each stage per process (byte-identical copies share the loaded image; switching builds requires a new process).
- Bindings hold the GIL while unpacking/creating Python objects, copy/detach outputs into owned buffers, and release the GIL (`nb::gil_scoped_release`) around heavy native computation.
- `_tm1_preparation` and `_tm1_solver` link static CoolProp independently; `_tm1_geometry` and `_tm1_result` have no CoolProp dependency.
- All array inputs and outputs are contiguous `float64` (fields/coordinates) or `int32` (zone labels).

## Publication and strict verification

- Single-component publication supports `--component solver`, `--component geometry`, `--component preparation`, `--component result`, or `--component all` via `engineering/scripts/build_native_dependencies.py publish`.
- `verify-published --strict` requires valid, duplicate-free UTF-8 build records with matching `component`, `platform`, 40-character lowercase `source_commit`, empty `source_changes`, and exact image `sha256` alongside export and system-dependency checks.
- `--expect-commit <40-hex-sha>` implies `--strict` and requires every selected component record to match that commit.
- SuperLU source verification checks locked SHA-256 digests for both the SciPy correction patch and its README before checkout verification or patch application.
