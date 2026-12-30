# Numerical and runtime contracts

## Stage ownership and units

- Internal physics always runs in SI units (`m`, `K`, `Pa`, `kg/s`, `W`, `m/s`), with `float64` field arrays and `int32` zone masks.
- `CaseData`, `FieldResult`, and `PerformanceResult` are immutable stage DTOs transported in memory or via HDF5/JSON (`src/tm1/file_io/`).
- Numerical and application layers carry no GUI toolkit dependencies (legacy PySide6/Qt GUI is retired).

## Native stages and routes

- **Flow**: steady compressible/incompressible Darcy-Forchheimer SIMPLE (`F2`) with parallel structured geometric multigrid (`nx*ny*nz > 2000`), classical AMG/SuperLU CSR pressure solves (`<= 2000` cells), and staggered velocity faces. All momentum axes (`u`, `v`, `w`) in 2D, 3D scalar, and 3D AVX2 paths interpolate cell-calibrated permeability $K$ and Forchheimer coefficient $c_F$ to each staggered face by equal-weight arithmetic mean `0.5 * (value_minus + value_plus)` across the adjacent cell pair along the solver axis, matching the existing face-mean density and viscosity rules. Drag evaluates `D = V * (mu_f / K_f)` when `speed < 1e-10` and `D = V * (mu_f / K_f + rho_f * cF_f * speed)` when `speed >= 1e-10` (with 2D anisotropy scaling applied to averaged `cF_f` when `speed > 1e-10`). On 3D closed no-slip walls (`x` and `z`), second-order upwind (`SOU`) enforces symmetric high-wall limiter cutoffs (`i > 1 && i + 1 < nx` and `k > 1 && k + 1 < nz`), while the open `+y` inlet/outlet axis retains its boundary-face rule. Face-mean $K$/$c_F$ leaves uniform-material fields invariant while eliminating directional face bias on graded fields (which may shift predicted $\Delta P$ relative to pre-v0.4.1 builds); the 3D `SOU` high-wall alignment applies to `SOU` flows with nonzero high-wall $w$ gradients regardless of material uniformity, while all 14 frozen desktop reference baselines remain invariant.
- **Thermal**: LTNE solid-fluid coupled conservative energy (`T_a`, `T_b`, `T_s`) via unified coupled Newton-GMRES + 3D Block-GMG (`model-h`, `true-h` CoolProp tabular/HEOS, and constant-$c_p$ routes).
- **Quick Design & Multi-Fidelity 3D**: L0 coupled 1D/lumped screening (`run_design`) -> L1 coarse-grid 3D evaluation under exact custom `port_template` with damped `(Lx, s)` re-sizing (`multi_fidelity_design`) -> L2 optional fine-grid 3D verification (`verify_candidates_3d`).
- **Geometry & Route 2 nTop phase**: `_tm1_geometry` computes unwrapped 3D Poisson phases (`neumann_dct1_hermite_v2`), normal-offset dual-wall surfaces (`normal_offset_v2`), and chunked voxel connectivity/wall-thickness QC (`lattice_qc.py`) for uniform and graded `L(x,y,z)` + `t(x,y,z)` fields.
- **Continuation**: 2D and 3D runs support cooperative cancellation (`CancelToken`), checkpoint pause (`checkpoint.h5`), and exact resume via `run.resume`.

## Qualification, applicability, and physical balances

- Every evaluated result reports mass imbalances (`mass_imbalance_rel_A`, `mass_imbalance_rel_B`), energy imbalance (`energy_imbalance_rel`), convergence status, and H30 engineering metrics (`h_A`, `h_v`, `Nu`, `Re`, `f_D`, `f_F`, `LMTD`, `UA`, `U`, `NTU`, `effectiveness`; plus baseline-relative `PEC` in report comparisons).
- Desktop runs attach `CalibrationEvidence/v1` (`desktop_hx_v1`), explicitly disclosing extrapolation whenever no approved measurement campaign record covers the active case.
- Parameter applicability uses captured calibration envelopes (`[0.9 * L, 1.1 * U]` policy for surrogate interpolation bounds) and explicitly flags extrapolated or unconverged cases without silent clamping.
- Physical invariants verified by native C++ unit tests registered in CTest (`tests/cpp/simple_2d_smoke.cpp`, `tests/cpp/simple_3d_unit.cpp`, `tests/cpp/simple_3d_axis_parity.cpp`, `tests/cpp/coupled_thermal_3d_unit.cpp`, `tests/cpp/conservative_energy_smoke.cpp`): analytic Darcy-Brinkman pressure gradient, heterogeneous face-mean $K$/$c_F$ drag, bit-exact AVX2-vs-`TPMSHX_FORCE_SCALAR` parity on momentum predictor/residual and `d_u/d_v/d_w` coefficients paired with finite tolerance checks (`<= 1e-11`) on full coupled pressure-correction steps `(u, v, w, p)`, 3D `SOU` x/z wall symmetry, warm-start invariance, global mass conservation, geometric symmetry, isothermal zero-duty invariance, discrete global energy conservation ($< 10^{-9}$), and physical temperature ordering.

## Route 2 continuous core certificate

The certificate applies to the ideal `normal_offset_v2` core in mm. Let
`B = product [0,D_i]`, `R = max(t_nodes)`, `E = B + [-R,R]^3` and
`q = phi(P) - delta`. The middle surface is the zero set of q in E.
The full wall width t uses trilinear interpolation with clamped coordinates.
A and B denote the strict negative and positive fluid phases. The solid S
contains the middle surface and both offset boundaries. All connectivity
paths stay inside B. Only foot searches use the extension E.

### Tangent balls

Each inner cell uses a cubic Hermite tensor with zero mixed nodal slopes.
The extension is `P(z)+J(z)(x-z)` at the clamped point z. Adjacent pieces
have equal first traces. The zero mixed data give equal first traces at
exterior edges too. The code adds a span of width R at each end of each
axis. The Bernstein control at index r uses the corresponding corner
value plus each nodal slope times its axis weight. The inner weights are
`[0,h/3,-h/3,0]`. Low and high exterior spans use `(r-3)R/3` and `rR/3`.
All partial bounds include the exterior faces, edges and corners.

The carrier Hessian has spectral norm at most 2. For Gyroid, each
`sin(a) cos(b)` term has a two-coordinate Hessian with eigenvalues of
absolute value at most 1. Each coordinate occurs twice. For Diamond, use
half the sum of `sin(w.P)` for the four sign vectors with at most one
minus sign. Their outer products sum to 4I. On the zero set the carrier
gradient has lower bound `p0 = sqrt(max(0,2-c*delta^2))`. The pair
`(c,p1)` is `(1,sqrt(3))` for Gyroid and `(3,sqrt(6))` for Diamond,
where p1 bounds the gradient on the whole phase space.

Differentiate the Bernstein nets by scaled differences. Bound the
singular values of J by a scalar center plus or minus the Frobenius norm
of its interval deviation. Each cell C then has bounds
`G_C = p0*sigma_min`, `H_C = 2*sigma_max^2 + p1*norm_F(D2P)`, and
`a_C = max(t)/2` over its projected corners. The global test uses
`min(G)/max(H) > R/2`. If it fails, take the neighborhood maximum H*
with radii `m_i = max(1,ceil_up(1.25 R/h_i))`. Set
`r_C = min(min_i(m_i h_i)/2, G_C/H*)`. Every cell must have a strictly
positive margin `r_C - a_C`. Use each stored binary64 value as an exact
input. Round each interval operation outwards, including differences,
products, square roots and extrema derived from the derivative bounds.

For a zero y in C and any other zero z, Taylor integration on the chord
gives `|n_y.(z-y)| <= |z-y|^2/(2r_C)` with unit normal n. The distance
cutoff covers chords that leave the neighborhood. Thus each admitted
normal offset has one nearest foot, even if another piece is thicker.
Opposite walls in B have separation at least `plan.t_min`. The field
`wall.reach_lower_mm` reports the minimum radius. It can be smaller than
R/2 for `wall.tube.method=local_h2`. Use `wall.certified` to check the
proof. The process limit, normal rays, curvature and distortion still
have independent vetoes. The optional implicit CSV needs a separate
uniform radius and strict `distance + correction < reach` on every active
corner. A failure leaves the 15-file request blocked.

### Continuous cover and incidence

The native kernel covers closed Cartesian roots with adaptive octrees.
It repeats the construction with four children per patch on each of the
six physical faces. The numerical predictor supplies a direction only.
For a trial point y, a lower gradient bound g and an upper residual Q,
the tests `e = 2Q/g` and `H e < g` bracket a zero within e on the
gradient line. The interval must stay inside E. At this certified zero
use open tangent balls of radius r in the positive and negative normal
directions. A query box strictly inside one ball by more than half the
largest candidate width lies in that fluid. If both balls intersect each
query-centered open ball of radius less than the least half-width, the
intermediate value theorem puts the query in S. A far-field Taylor test
can also exclude the entire set of candidate feet.

Let y be the reference zero and z any candidate foot for a point x in
the query. Add the two tangent inequalities to obtain

```text
|z-y| (1 - (|u|+R/2)/(2r_min)) <= |x-y-u n_y|.
```

Use a positive denominator or use the triangle bound. This encloses
all candidate feet, including pieces across seams. The half-width
Lipschitz bound uses the outward upper bounds on the three nodal slopes.
For a strict one-sided box the signed distance u has gradient n near
each possible wall crossing. On each smooth piece use

```text
Dy = (I + u Dn)^(-1) (I - n n^T)
grad f_side = side n - Dy^T grad(t)/2
|Dy^T grad(t)/2| <= Lip(t/2) / (1 - max(t/2)/r_min).
```

Enclose the normal by the gradient change on the foot ball divided by
the reference gradient lower bound. This bounds the sine of its angular
change when the bound is below one. The coordinate must exceed the sum
of this bound, the angular input error and the thickness correction.
The sign then holds for every one-sided trace. Strict orientation at
every possible crossing precludes two crossings on any axis segment.
Projection along that axis takes every phase point to the selected
end face without leaving its phase. Repeat on free coordinates until
a strict witness or an exclusion is available. On an artificial cut a
projection may continue through a larger certified box inside B. Such
a site represents the actual witness at the end of the extension.
It contributes no new volume. At a physical cut only free coordinates
remain. Ambiguity causes subdivision or `continuous_topology_unresolved`.

A leaf has at most one global owner per phase. Join sites through strict
common witnesses. For unmatched roots test the actual closed subface
recursively at the finer resolution. Faces never share an exterior
node. Relative open neighborhoods of strict points also resolve
incidence at a shared edge or corner. Any continuous path crosses a
chain of such incident sets in this finite cover. Each face component
must reach its volume owner. Each component needs a positive-radius
physical witness. A closed component fails with `A_island`, `B_island`
or `S_island`. A port needs a strict disk inside its window on the
main root of that phase. A fluid path from A to B would have to cross
q=0, which lies strictly inside S. This separation argument requires
positive thickness everywhere. The sampled void checks stay independent.

For constant fields on exact whole periods, enclose the phase shift
error for every translation in one interval. Reuse only proofs that
hold for the full interval. Join copies across adjacent internal faces
and join face patches across actual edges. Keep the two outer planes
separate. `leaf_counts` counts evaluated leaves. `represented_leaves`
also counts their translated copies.

### Voxel evidence and budgets

Keep the original six- and 26-neighbor statistics, port areas and
resolution. Union hard failures across scales. Recover each component
from its C-order first index and exact integer support. Use halos
2, 4, 8, 12 and 16 with aligned 2x and 4x centers. Track overlapping
parent and child cells, recheck unassigned branches and distinguish
physical faces from window cuts. A rejoined branch needs the same
continuous root as an exact global main seed. The proof encloses a
constant perturbation of either sign in the half-width. The reported
path margin is in the signed offset function, in mm. A clipped branch
needs a positive-area face witness and a continuous enclosure strictly
clear of the artificial cuts. Only clipped measurements populate
`refinements`. `fragment_audit` keeps the attempts and ownership.

The desktop budget is 60 s and 512 MiB. Charge the full scan and the
cover to the 64 million global budget. Count each volume box, each
physical face patch, each recursive incidence test and each strict site.
The distinct eight million refinement budget includes full rescans,
local grids and parent queries. The offline ceilings are 1,800 s,
512 million global voxels and 64 million refinement queries. The native
cover has a separate ceiling of 64 million visits. The frontier limit
remains 64 MiB. Screening, exhaustion and unproved coverage block export.
Cancellation stops the operation. Successful evidence contains no wall
clock time, paths or scheduling order.

The seal binds the graph, audit, wall proof and warnings. These
certificates apply before shell attachment. They do not certify the
K-step evaluator, a sampled CSV, nTop interpolation, an external defect,
a manifold seal or a manufactured part. Opposite-channel exposure still
requires selective closure and a separate shell audit.

## Local data

- Raw experimental workbooks and CFD calibration tables stay in gitignored `data/raw_data/`.
- Local runs, checkpoints, and matplotlib/XDG caches stay in gitignored `.cache/`.
