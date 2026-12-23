# Contract 04: Physical Field Groups (`tm1.field-block/1`)

- **Status**: Frozen specification (`tm1.protocol/1`, wire format `tm1.field-block/1`)
- **Flow**: Engine Worker -> Desktop Shell (Tauri Rust) -> Frontend

## 1. Purpose

Transfer one completed run's primary grid and one selected physical field group (absolute report pressure, speed magnitude, or single-side velocity components) in one immutable binary block. Contract 02 (`tm1.field-block/0`, `result.export_field_block`) remains frozen for the temperature triplet (`Ta`, `Tb`, `Ts`). Do not modify `/0` bytes, descriptors, or error semantics.

## 2. RPC Inputs and Outputs

Advertise `result.export_field_group` in `protocol.hello.operations` under `tm1.protocol/1`. Use the existing framed JSON-RPC control channel with string request IDs. Reject unknown or missing parameters with `-32602 protocol.invalid_arguments`.

- `result.export_field_group({job_id, expected_result_id, group})` -> descriptor.
  - `job_id`: required nonempty string.
  - `expected_result_id`: required nonempty string matching the active temperature result identity.
  - `group`: required enum value, one of `"pressure"`, `"speed"`, `"velocity_A"`, `"velocity_B"`.
- `result.release_block({resource_id})` -> `{released: boolean}` releases the resource through the same session-scoped exchange pool as Contract 02 and Contract 03.

## 3. Groups, Units, Components, and Provenance

Every field uses `association: "cell-centered"` (`location == "cell"` in HDF5) and exact saved `cell_shape`. There is no solid pressure or solid velocity, and no `w` component in 2D.

| `group` | `side` | 2D records (`name`, `component`, `unit`, `provenance`) | 3D records (`name`, `component`, `unit`, `provenance`) |
| --- | --- | --- | --- |
| `pressure` | `null` | `P_report_A` (`null`, `Pa`, `stored`), `P_report_B` (`null`, `Pa`, `stored`) | `P_report_A` (`null`, `Pa`, `stored`), `P_report_B` (`null`, `Pa`, `stored`) |
| `speed` | `null` | `vmag_A` (`null`, `m/s`, `derived_2d_hypot`), `vmag_B` (`null`, `m/s`, `derived_2d_hypot`) | `vmag_A` (`null`, `m/s`, `stored_3d`), `vmag_B` (`null`, `m/s`, `stored_3d`) |
| `velocity_A` | `"A"` | `ucA` (`"x"`, `m/s`, `stored`), `vcA` (`"y"`, `m/s`, `stored`) | `ucA` (`"x"`, `m/s`, `stored`), `vcA` (`"y"`, `m/s`, `stored`), `wcA` (`"z"`, `m/s`, `stored`) |
| `velocity_B` | `"B"` | `ucB` (`"x"`, `m/s`, `stored`), `vcB` (`"y"`, `m/s`, `stored`) | `ucB` (`"x"`, `m/s`, `stored`), `vcB` (`"y"`, `m/s`, `stored`), `wcB` (`"z"`, `m/s`, `stored`) |

- **Absolute report pressure**: Always read `P_report_A` and `P_report_B` in `Pa`. Do not substitute `P_gauge_*`, `P_thermal_*`, `*_display`, or scalar pressure drops.
- **Speed magnitude**:
  - In 2D, read `ucA`, `vcA`, `ucB`, `vcB` (`m/s`), validate every component, and compute `vmag_A = hypot(ucA, vcA)` and `vmag_B = hypot(ucB, vcB)` in `float64`. Mark `provenance: "derived_2d_hypot"`.
  - In 3D, read stored `vmag_A` and `vmag_B` (`m/s`), verify every value is finite and nonnegative, and mark `provenance: "stored_3d"`.
- **3D velocity-magnitude consistency**: When exporting 3D `velocity_A` or `velocity_B`, if the matching `vmag_A` or `vmag_B` field exists in the result header, load and validate it and verify `max(|sqrt(u^2 + v^2 + w^2) - vmag|) <= 1e-12 * max(1.0, max(|vmag|))`. Reject material disagreement with `result.invalid`; never replace stored magnitudes silently.

## 4. Coordinates, Binary Layout, and Quota

- Reuse all Contract 02 rules for `axis_order`, `dimension`, `cell_shape`, `length_unit: "m"`, `dtype: "float64-le"`, `order: "C"`, zero-based packed `offset_bytes`, exact `byte_length`, and identity checks (`result_id`, `metrics.source_result_id`, `expected_result_id`, per-field `source_result_id`, edges, and finite values).
- Enforce the **64 MiB (67,108,864 bytes)** single-block cap for each `tm1.field-block/0` and `tm1.field-block/1` block (leaving the Contract 03 `tm1.surface-mesh/0` single-mesh cap at **128 MiB**), and share the same **128 MiB (134,217,728 bytes)** per-Worker session cap across all outstanding `/0`, `/1`, and mesh reservations.
- Compute `8 * (sum(n + 1 for n in cell_shape) + k * product(cell_shape))` (`k = 2` for `pressure`, `speed`, and 2D velocity; `k = 3` for 3D velocity) and reserve session capacity **before** reading any HDF5 field arrays. At 2,000,000 cells, two scalars use at most 48,000,040 bytes and three components use at most 64,000,040 bytes. Never export both 3D fluid velocity vectors in one block.
- On failure, publish no usable handle, remove owned temporary files, and release reserved bytes only after all owned files unlink cleanly.

## 5. Errors

Use the same domain error codes as Contract 02 (`job.not_found`, `result.not_ready`, `result.missing`, `result.field_missing`, `result.identity_mismatch`, `result.invalid`, `block.too_large`, `block.busy`, `block.io`, `block.unavailable`), plus `-32602 protocol.invalid_arguments` for invalid `job_id`, `expected_result_id`, or `group`. Never publish partial groups, zero-fill missing components, or return arrays in JSON.

## 6. Reference Descriptor Example

```json
{
  "format": "tm1.field-block/1",
  "resource_id": "0123456789abcdef0123456789abcdef",
  "job_id": "j1",
  "result_id": "r1",
  "schema_version": "three_module_v1",
  "backend_version": "example",
  "group": "velocity_A",
  "side": "A",
  "dimension": 2,
  "axis_order": ["x", "y"],
  "cell_shape": [2, 1],
  "length_unit": "m",
  "dtype": "float64-le",
  "order": "C",
  "byte_length": 72,
  "edges": [
    {"axis": "x", "shape": [3], "offset_bytes": 0},
    {"axis": "y", "shape": [2], "offset_bytes": 24}
  ],
  "fields": [
    {"name": "ucA", "unit": "m/s", "association": "cell-centered", "component": "x", "provenance": "stored", "shape": [2, 1], "offset_bytes": 40},
    {"name": "vcA", "unit": "m/s", "association": "cell-centered", "component": "y", "provenance": "stored", "shape": [2, 1], "offset_bytes": 56}
  ]
}
```
