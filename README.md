# SJTU-TPMSHX-Studio

SJTU-TPMSHX-Studio combines the TM1 C++17/Python TPMS heat exchanger solver with a Windows x64 Tauri desktop studio (Rust + React/WebGL2), a multi-objective study/optimization suite (Quick Design, Bayesian optimization, and free-form adjoint optimization), an official pure-stdlib stdio MCP server (`python -m tm1.mcp`), and a deterministic AI report Agent harness (`desktop/src-tauri/src/harness/`). C++17 runs the numerical core (coupled 2D/3D flow-thermal solver with AVX2 SIMD and Block-GMG multigrid, four-fluid `air`/`water`/`sCO₂`/`CO₂` coupled discrete adjoint sensitivities `ADJOINT_INTERFACE_VERSION = 2` with exact HEOS `eos_h_TP` enthalpy VJP and `continuity_shift` Schur FGMRES, experimental resistance calibration `desktop_hx_v1`, H30 engineering metrics, and Route 2 3D graded `L`/`t` Poisson phase with continuous full-box/6-face topological certification); Python runs the worker, CLI, stateless JSON API (`tm1.api`), stdio MCP server (`tm1.mcp`), Bayesian and free-form adjoint optimization, streaming ParaView export (`.vtr`/`.vti`/`.vtu`), and dual-mode nTop reverse-modeling workflows (`tm1.ntop-build/1`); Rust and React run the multiplexed desktop workbench, lock-free read-only Study viewer, and AI report harness.

## Deterministic AI report harness

The desktop studio embeds a Rust Agent harness (`desktop/src-tauri/src/harness/`, ~15k LOC implementation + ~4.7k LOC unit tests) designed to prevent parameter hallucination and numerical drift across long engineering sessions:

| Subsystem | Source | Mechanism |
| --- | --- | --- |
| Prompt cache context | [context.rs](desktop/src-tauri/src/harness/context.rs) | Four-layer prompt assembly (byte-identical L0 static prefix, L1 epoch-anchored memory/compaction slot, L2 append-only history, L3 transient `<turn_context>`) for OpenAI Responses/Chat Completions and DeepSeek Reasoner. |
| Dual-track compaction & memory | [compaction.rs](desktop/src-tauri/src/harness/compaction.rs), [ledger.rs](desktop/src-tauri/src/harness/ledger.rs), [memory.rs](desktop/src-tauri/src/harness/memory.rs) | Auto-compacts at 32k tokens (`llm_summary` or `deterministic_only`) while anchoring sealed `FactSet/v1` values in a deterministic Run Ledger; supports user-editable `memory.md` with privacy and verbatim-echo guards. |
| Grounded tool calling & approval | [tools.rs](desktop/src-tauri/src/harness/tools.rs), [study_tools.rs](desktop/src-tauri/src/harness/study_tools.rs), [proposal.rs](desktop/src-tauri/src/harness/proposal.rs), [sweep.rs](desktop/src-tauri/src/harness/sweep.rs), [policy.rs](desktop/src-tauri/src/harness/policy.rs) | Exposes closed-schema tools (`additionalProperties: false`) for single-case proposals, 2–8 point 1D sweeps, read-only Study/QC evidence, and manual-only Study/nTop-preview proposals; enforces literal user-turn `quote` grounding, SHA-256 proposal hashes, and strict human-only isolation for native nTop delivery. |
| Fact verification & audit logs | [claims.rs](desktop/src-tauri/src/harness/claims.rs), [journal.rs](desktop/src-tauri/src/harness/journal.rs), [trace.rs](desktop/src-tauri/src/harness/trace.rs) | Verifies inline numerical citations (`[[fact:r{seq}c{col}:metric]]`, `[[fact:s{seq}c{col}:metric]]`, `[[fact:q{seq}:metric]]`) against sealed `FactSet/v1`, `StudyFactSet/v1`, and `QcFactSet/v1` records, persists hash-chained UTF-8 `thread.jsonl` logs (schema v1–v5) indexed in SQLite, and emits ephemeral `ToolStep/v1` execution traces. |

## Computation layout

| Stage | C++17 source | Python entry |
| --- | --- | --- |
| Prepare | `native/preprocess/`, `native/geometry/` | `src/tm1/preprocess/api.py` (`prepare_case`) |
| Solve | `native/solver/` | `src/tm1/solvers/api.py` (`run_case`) |
| Evaluate | `native/postprocess/result_stage.cpp` | `src/tm1/postprocess/api.py` (`evaluate`) |

Start with `src/tm1/compute.py` to trace the three-stage call order, or `src/tm1/api.py` for the stateless JSON API (`tm1.api`, with JSON Schema Draft 2020-12 export for agents and MCP tools). Shared fluid properties and numerical kernels live in `native/numerics/`.

## Repository map

```text
├── main.py                      # Unified CLI & worker entry point
├── desktop/                     # Tauri + React studio workbench, AI report harness & packaging
│   ├── src-tauri/src/harness/   # Deterministic Rust AI Agent harness (context, compaction, tools, logs)
│   ├── frontend/                # React + WebGL2 report, workbench, and study UI
│   └── tests/                   # Node unit tests, simulated-IPC Chrome checks, and kit verifiers
├── src/tm1/                     # Python package (`tm1`)
│   ├── api.py, compute.py       # Stateless JSON API & three-stage runner
│   ├── mcp/                     # Pure-stdlib stdio MCP server (`python -m tm1.mcp`)
│   ├── preprocess/              # 2D/3D/Quick preparation & preflight
│   ├── solvers/                 # Solver stage wrappers, adjoint API & physical ledger
│   ├── postprocess/             # Metrics evaluation, claims & export
│   ├── cpp_interface/           # Native extension loaders & .pyi stubs
│   ├── physical_models/         # Fluid/TPMS/Nu/D-F models & surrogates
│   ├── model_configs/           # Single-source JSON parameters & units
│   ├── data_types/, file_io/, run_control/
│   ├── applications/            # cli/, design/, ntop/, optimization/, worker/, protocol/
│   └── dev_tools/               # Environment lock checker
├── native/                      # C++17 computational core & nanobind bindings
│   ├── geometry/, preprocess/, postprocess/, numerics/
│   ├── solver/                  # drivers/, flow/, thermal/, adjoint/, linalg/, quick_design/, stage/
│   ├── include/tpmshx/          # Public C++ headers
│   └── bindings/                # nanobind modules (_tm1_geometry/preparation/solver/result)
├── tests/                       # Python regression suite (tests/python/) & C++ unit tests (tests/cpp/)
├── examples/                    # Sample JSON cases (cases/) & runnable scripts (scripts/)
├── engineering/                 # Locked native build scripts, CMake modules & requirements
└── docs/                        # Architecture, API contracts, build & solver guides
```

## Running TM1

Full computation targets Windows x64 (Python 3.13 primary; Python 3.12 verified in release CI); the Tauri desktop studio (`desktop/` / `TM1.exe`) runs on Windows x64. Linux x86_64 supports independent result evaluation; macOS arm64 builds remain available as an opt-in manual CI target. Path-routed CI (`.github/workflows/ci.yml`) enforces Ruff/ABI/Markdown/packaging hygiene gates, `mypy` static type checks, 2,000+ daily Windows pytest cases (zero skips), Linux minimal-postprocess tests, Rust unit and isolated real-worker integration tests, and Node frontend tests.

```bash
python main.py                  # Show CLI / worker usage (launch TM1.exe for desktop studio)
python main.py run case.json    # Full 2D/3D CLI solve
python main.py design ...       # Quick Design sizing
python main.py optimize ...     # Multi-condition / parametric BO
python -m tm1.mcp --workspace E:\TM1-MCP  # Official stdio MCP server (2025-11-25 / 2025-06-18)
```

## Documentation

- [Desktop studio & harness](desktop/README.md) · [Desktop contracts](docs/desktop-contracts/)
- [First run & build](docs/first-run.md)
- [Architecture](docs/architecture.md) · [Native stages](docs/native-stages.md) · [Unified solver](docs/unified-solver.md)
- [API contracts](docs/api-contracts.md) · [Numerical contracts](docs/numerical-contracts.md)
- [Capabilities](docs/capabilities.md) · [Model resources](docs/model-resources.md) · [Data catalog](docs/data-catalog.md)
- [Extending TM1](docs/extending.md) · [Verification](docs/verification.md) · [Python source map](src/tm1/README.md) · [Solver guide](native/solver/README.md)
