# Contract 03 — TPMS surface meshes

- **Status**: `tm1.protocol/1` uses `tm1.surface-mesh/0` for cases and results and `tm1.surface-mesh/1` for locked study geometry.
- **Flow**: Engine Worker -> Desktop Shell (Tauri Rust) -> Frontend (React / Three.js)

## 1. Purpose

Transfer one extracted 3D TPMS phase surface (`A`, `B`, or `S`) as an immutable binary triangle mesh for a case, a completed result, or a locked study candidate. The native C++ `_tm1_geometry` kernel owns scalar-field evaluation, dual-isosurface extraction, boundary capping, and normal computation. The Worker owns result identity, geometry LRU caching, and non-uniform cell-center trilinear temperature sampling. Rust owns private binary transport, validation, and release. React/Three.js owns rendering, camera/port overlays, 3-axis slicing, and 3D probing against the authoritative `tm1.field-block/0` `float64` arrays.

Keep mesh buffers out of JSON, base64, and Worker stdout. Do not accept filesystem paths or arbitrary field arrays from React.

## 2. RPC Inputs and Outputs

Advertise the supported operations in `protocol.hello.operations` under `tm1.protocol/1`. Use the existing framed JSON-RPC control channel with string request IDs. Reject unknown parameters with `-32602 protocol.invalid_arguments`. Release non-empty mesh resources with the existing `result.release_block({resource_id})` operation.

- `geometry.export_lattice_mesh({config, phase, detail?})` -> descriptor (`source: "config"`).
  - `config`: standard TM1 case config object. Must describe a 3D geometry (`solver.Nz >= 2`, finite positive `geometry.L_dom_m`, `geometry.H_dom_m`, and `geometry.Lz_m`, matching `tm1.grid-preview/0`). Reject 2D (`Nz == 1`) with `geometry.not_3d`.
  - `phase`: required `"A" | "B" | "S"`.
  - `detail`: optional `"low" | "medium" | "high"`, default `"medium"`.
  - Binary payload contains `positions`, `normals`, and `indices` only (`scalars` is omitted).
- `result.export_surface_mesh({job_id, expected_result_id, phase, field, detail?})` -> descriptor (`source: "result"`).
  - `job_id`: required nonempty string naming a `completed` `run.full` or `run.resume` job.
  - `expected_result_id`: required nonempty string matching header, metrics, field, and design-field identities.
  - `phase`: required `"A" | "B" | "S"`.
  - `field`: required `"Ta" | "Tb" | "Ts"`.
  - `detail`: optional `"low" | "medium" | "high"`, default `"medium"`.
  - Reads saved HDF5 geometry (`L_field_m`, `t_field_m`, saved `topology`, saved `delta`, saved `dx/dy/dz` edges) and saved 3D field data; never uses editor form state.
  - Binary payload contains `positions`, `normals`, `indices`, and `scalars`.
- `geometry.export_study_mesh({study_token, pick, config_sha256, phase, detail})` returns a `tm1.surface-mesh/1` descriptor. Use the current generation, a locked 3D load and `features.study_mesh.enabled`. Send `describe_mesh({generation, viewId: "study", request: {source: "study", study_token, pick, config_sha256}, phase, detail})` through Tauri. Copy the pick and configuration digest from `load.source`. The pick binds the study attempt, revision, evidence, row, condition, grid and variant.
- Check `source == "study"`, `geometry_only == true`, `pick`, `config_sha256`, and `study_result_id == load.result_id`. The descriptor also carries `pick_sha256`. The job, result, field, unit, schema and backend fields are null. Only result meshes have a scalar tail. Study meshes always contain exactly `24 * V + 12 * T` bytes. Use an independent dynamic `Float32Array(V)` to display a verified study field from Contract 02 or 04. Keep the geometry, indices and mesh cache key when the field changes. Use the original Float64 nonuniform cell data to interpolate at vertices. Subtract the color minimum after interpolation and before conversion to Float32. Show the surface interpolation and the original cell value separately. Keep the porcelain material for geometry and screening. If the Worker returns `study.stale_source`, load the candidate again.
- Get each nonempty block once with `mesh_bytes({generation, id: resource_id, discard})`. Set `discard` to true for a superseded reply, including a reply after the user leaves the view.
- Use the Contract 02 registry. The view and transfer kind isolate pending blocks, groups and meshes. React applies single-flight coalescing, debounce, and generation checking; any late or superseded descriptor with a non-null `resource_id` must be discarded via Rust so the Worker releases its file and quota immediately.

## 3. Units, Coordinates, and Winding

- `length_unit: "m"` applies to `domain_m`, `bounds_m`, and all vertex `positions`. UI converts to `mm` only for display.
- Right-handed axes `(x, y, z)` with origin `(0, 0, 0)` at the domain minimum corner, matching `tm1.grid-preview/0` and `tm1.field-block/0`.
- `winding: "ccw-outward"`: every triangle `(i0, i1, i2)` has counter-clockwise vertex order when viewed from outside the phase volume, so `(p1 - p0) x (p2 - p0)` points outward.
- The desktop phase plan supports continuous period and thickness fields and a finite constant `delta_levelset`. Under `normal_offset_v2`, the two walls bound solid S at signed distances −T/2 and +T/2. A occupies d < −T/2 and B occupies d > +T/2. The descriptor includes `phase_plan_sha256`, `wall_rule`, `source_mode` and `warnings_zh`. Show sampling warnings with the mesh. A rendered surface cannot certify wall thickness or connectivity.
- Legacy threshold rules use `C > 0` and an optional offset δ.
  - `A`: `φ < -C` (or `φ < δ - C` when `δ != 0`)
  - `B`: `φ > +C` (or `φ > δ + C` when `δ != 0`)
  - `S`: `|φ| <= C` (or `|φ - δ| <= C` when `δ != 0`), extracted as two separate isosurfaces (`φ - lower = 0` and `φ - upper = 0`) plus boundary caps, never a single `|φ - δ| - C` field.
- Crease-preserving normals: curved TPMS wall vertices are welded within the wall surfaces and assigned smooth outward unit normals; the six planar domain-boundary caps keep separate vertices on the exact same boundary coordinates and exact outward unit face normals (`±x`, `±y`, `±z`). Degenerate zero-area triangles are removed.
- Temperature `scalars` use `"K"`. Color limits (`clim`) remain the global three-phase temperature range from `tm1.field-block/0`.

## 4. Sampling Detail, Pre-Allocation Limits, and Native Cancellation

Sampling counts along each axis `(L_dom_m, H_dom_m, Lz_m)` with uniform cell size `L_cell_m`:

```text
n_axis = max(2, round(span_m * samples_per_cell / L_cell_m) + 1)
```

where `samples_per_cell` is `4.5` (`low`), `8.0` (`medium`), or `12.0` (`high`), matching the existing TM1 3D visualization lattice density.

For a variable wave number, the Worker uses the smaller of the plan's minimum local period and minimum L. It rounds the interval count up and adds one boundary point. A lower display detail changes the surface sampling only.

The Worker checks four limits.

1. **Pre-extraction sample check (`mesh.too_large`)**:
   - `sample_shape[0] * sample_shape[1] * sample_shape[2] <= 4_000_000`
2. **Incremental raw Marching Cubes budgets (`mesh.too_large`)** (default, enforced before vertex/face vector growth and accumulated across both wall isosurfaces and all six boundary caps):
   - `max_raw_vertices`: `5_000_000` (defaults to `2 * max_vertices`)
   - `max_raw_triangles`: `8_000_000` (defaults to `2 * max_triangles`)
3. **Post-weld output limits (`mesh.too_large`)**:
   - `vertex_count <= 2_500_000`
   - `triangle_count <= 4_000_000`
4. **Exchange publication limits** (all byte quotas use binary `MiB`):
   - Single surface-mesh block `> 128 MiB (134,217,728 bytes)` -> `mesh.too_large`.
   - Total outstanding exchange bytes across `tm1.field-block/0` (64 MiB single-block cap) and both mesh formats (128 MiB single-block cap), including in-progress reservations, exceeding the **128 MiB (134,217,728 bytes)** per-Worker session cap -> `block.busy`.

**Native cooperative cancellation**: `marching_cubes::mesh_bounded` (`native/geometry/marching_cubes.cpp`) checks its atomic cancellation flag at the start of each internal `z`-layer loop (where internal `nz = Nx` of the C-order `(Nx, Ny, Nz)` volume). This enables cooperative interruption inside C++ callers, not arbitrary mid-slice physical-Z interruption and not frontend RPC cancellation of an already running Worker query.

## 5. Binary Encoding and Layout

No file header, padding, compression, stride gaps, or trailer. Every array is C-order, little-endian, tightly packed, and 4-byte aligned:

| Array | Present | Dtype | Shape | Offset (bytes) | Length (bytes) |
| --- | --- | --- | --- | --- | --- |
| `positions` | always | `float32-le` | `[V, 3]` | `0` | `12 * V` |
| `normals` | always | `float32-le` | `[V, 3]` | `12 * V` | `12 * V` |
| `indices` | always | `uint32-le` | `[T, 3]` | `24 * V` | `12 * T` |
| `scalars` | `source == "result"` only | `float32-le` | `[V]` | `24 * V + 12 * T` | `4 * V` |

Total `byte_length`:
- A case or study uses `24 * V + 12 * T` bytes.
- `source == "result"`: `28 * V + 12 * T`

Empty phase (`V == 0` and `T == 0`): valid. Set `bounds_m: null`, `byte_length: 0`, `resource_id: null`; do not create an exchange file and do not call `result.release_block`. On a generation-bound desktop request, return `mesh.empty_phase` so the binary transport does not expect a handle.

### Quality coordinates

Use the dedicated `study_cached_quality({generation, request})` command. The request uses the Contract 02 identity with `op:"cached_quality"`. The Worker returns the common study identity and `quality`, or null in this field if no check exists. This read never starts a check. Only use a cached preview for the same pick, source and field hashes, domain, depth and QC digest. The mesh must reproduce the same phase plan and sampling counts. Keep the original QC certification state.

Place wall witnesses, minimum clearance endpoints and their segment, distortion witnesses and validated opening points in the mesh's local coordinates. Convert millimeters to meters once. Apply the root translation once for world projection. Label a fragment by adjacency, phase and first voxel. Distinguish the first voxel from the bounding box center. Neither point is a centroid. Omit invalid points. Keep markers outside the picking layer. Use the same clip vector as the mesh, including equality on the plane. A location request carries a new ticket, axis, point in mm and source digest. Enter section mode and set the fraction to the local axial coordinate divided by the domain length, clamped to [0,1].

## 6. Result Identity, Caching, and Scalar Sampling

- For `source == "result"`, the Worker resolves the completed job's registered HDF5 result and metrics. It verifies `header.result_id == expected_result_id == metrics.source_result_id == field.source_result_id`, checks 3D shape consistency across header, grid edges, design fields (`L_field_m`, `t_field_m`), and requested temperature field, and uses saved fields at physical cell centers to reconstruct a variable phase plan.
- The Worker caches extracted geometry (`positions`, `normals`, `indices`, `bounds_m`) in a byte-bounded LRU cache (default `128 MiB`, independent of the `FieldExchange` transfer cap). The key binds topology, domain, sample shape, phase, field and center digests, wall rule and phase plan digest. Switching `field` (`Ta`/`Tb`/`Ts`) via RPC on the same cached geometry resamples `scalars` without re-running Marching Cubes.
- Scalar sampling evaluates non-uniform cell-center trilinear interpolation with boundary clamping to the outermost cell centers (`trilinear_sample_cell_field` in `tm1.postprocess.lattice_mesh`).
- **Client-side local recoloring**: When a display client holds both a validated `tm1.field-block/0` snapshot and a validated `tm1.surface-mesh/0` geometry with matching `(job_id, result_id)`, the client may locally recompute vertex `scalars` for another temperature field (`Ta`/`Tb`/`Ts`) from that same validated `02` snapshot using the identical `trilinear_sample_cell_field` formula, without re-transferring unchanged geometry. The original `03` descriptor remains immutable, and cell probes continue to read exact `float64` cell values from the `02` snapshot.

## 7. Validation and Security (Rust and Worker)

Reuse the `FieldExchange` session directory, `session.lock`, exclusive atomic temp-file publish, `Pinned` directory handle, symlink/junction/hard-link rejection, and single-consume release lifecycle from `02-field-block.md`. Before delivering bytes to WebView, Rust validates:

1. The format matches the source. Check known `source`/`phase`/`detail`/`topology`, checked integer arithmetic with zero overflow, `byte_length <= 134_217_728`, and exact match between descriptor offsets/lengths and opened file size.
2. All `positions`, `normals`, and `scalars` (when present) are finite (`!is_nan && !is_infinite`).
3. Every `normal` has positive finite length (`0.9 <= ||n|| <= 1.1`).
4. Every `index` is strictly `< vertex_count`.

## 8. Errors

On the Worker JSON-RPC boundary, return `error.data = {code, message, details}` with `-32602 protocol.invalid_arguments` for malformed arguments and `-32000` for the domain codes below. Never expose local filesystem paths. Local Desktop Shell (Rust) validation rejects malformed descriptors, invalid handles, length/offset mismatches, nonfinite buffers, bad normals, and out-of-range indices locally and surfaces localized user-facing error strings over Tauri IPC.

| Code (Worker RPC) | Condition |
| --- | --- |
| `geometry.not_3d` | Requested lattice preview or mesh on a 2D (`Nz == 1`) case/result, or setup config missing `geometry.Lz_m` |
| `geometry.unsupported_zone` | The case does not use a supported continuous field. |
| `study.stale_source` | The locked candidate has expired or changed. Load it again. |
| `geometry.invalid` | Invalid setup config (`tpms`, `L_cell_mm`, `t_wall_mm`, `2*t >= L`, `delta_levelset`, or domain dimensions) |
| `mesh.too_large` | Sample count, raw or post-weld vertex/triangle count, or single mesh block length exceeds hard caps |
| `job.not_found` / `result.not_ready` | Unknown job or non-completed/non-simulation job |
| `result.missing` / `result.field_missing` | Missing result/metrics/design field or temperature field |
| `result.identity_mismatch` | `expected_result_id`, header, metrics, or field identity mismatch |
| `result.invalid` | Corrupted grid, shape mismatch, nonfinite source values, invalid saved `tpms_type`, missing/invalid saved `delta_levelset`, or saved `L_field_m`/`t_field_m` violating `0 < 2*t < L` |
| `block.busy` / `block.io` / `block.unavailable` | Insufficient shared 128 MiB session capacity / exchange write or cleanup failure / Worker exchange session not enabled |

## 9. Minimal Reference Descriptor

```json
{
  "format": "tm1.surface-mesh/0",
  "resource_id": "fedcba9876543210fedcba9876543210",
  "source": "result",
  "job_id": "j1",
  "result_id": "r1",
  "schema_version": "three_module_v1",
  "backend_version": "example",
  "topology": "Gyroid",
  "phase": "S",
  "phase_rule": "|φ| ≤ C",
  "delta": 0.0,
  "detail": "medium",
  "sample_shape": [17, 13, 9],
  "length_unit": "m",
  "domain_m": [0.008, 0.006, 0.004],
  "bounds_m": [[0.0, 0.0, 0.0], [0.008, 0.006, 0.004]],
  "winding": "ccw-outward",
  "vertex_count": 4,
  "triangle_count": 2,
  "field": "Ts",
  "unit": "K",
  "order": "C",
  "byte_length": 136,
  "arrays": {
    "positions": {"dtype": "float32-le", "shape": [4, 3], "offset_bytes": 0, "byte_length": 48},
    "normals":   {"dtype": "float32-le", "shape": [4, 3], "offset_bytes": 48, "byte_length": 48},
    "indices":   {"dtype": "uint32-le",  "shape": [2, 3], "offset_bytes": 96, "byte_length": 24},
    "scalars":   {"dtype": "float32-le", "shape": [4],    "offset_bytes": 120, "byte_length": 16}
  }
}
```
