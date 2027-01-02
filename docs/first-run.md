# Run TM1 from source

Full computation targets Windows x64 (Python 3.13 primary; Python 3.12 verified in release CI, Visual Studio 2026 / toolset `v145`); the Tauri desktop studio (`desktop/` / `TM1.exe`) runs on Windows x64. Linux x86_64 supports independent result evaluation (`_tm1_result`), and macOS arm64 remains available as an opt-in manual CI target.

## 1. Create the Python environment

Keep shared environments outside task worktrees and point `.venv-path` (gitignored, line 1) to the Python executable:

```bash
python -m pip install -r engineering/requirements/base.txt
PYTHONPATH=src python -m tm1.dev_tools.check_locked_environment engineering/requirements/base.txt
python -m pip check
```

For Bayesian optimization, install the platform BO lock (`engineering/requirements/bo-windows.txt` or `bo-macos.txt`).

## 2. Build and publish native libraries

```bash
python engineering/scripts/build_native_dependencies.py fetch
python engineering/scripts/build_native_dependencies.py publish --component all
python engineering/scripts/build_native_dependencies.py verify-published
```

Published extensions live in gitignored `native/lib/<host>/` (`_tm1_geometry`, `_tm1_preparation`, `_tm1_solver`, `_tm1_result`).

In a linked worktree without local builds, point to the primary checkout's libraries:
- `TPMSHX_GEOMETRY_EXTENSION`, `TPMSHX_PREPARATION_EXTENSION`, `TPMSHX_RESULT_EXTENSION`
- `--native-library` and `--native-table-directory` (or `RunControl.native_library`) for solver runs

## 3. CLI and Python stage API

```bash
python main.py                                    # Show CLI / worker usage (launch TM1.exe for desktop studio)
python main.py summary examples/cases/air_2d.json --dry-run
python main.py run examples/cases/air_2d.json -o .cache/air_2d
python main.py design examples/cases/design_case.json -o .cache/design
python main.py optimize INPUT.json .cache/opt
```

Start the MCP server from the repository root with `PYTHONPATH=src` and an absolute local workspace path outside the repository, installation, and desktop workspace trees (supports four-fluid simulation, free-form discrete adjoint optimization, and ParaView `.vtr` export without PyTorch; see [docs/api-contracts.md](api-contracts.md)):

```powershell
$env:PYTHONPATH = (Resolve-Path .\src).Path
& (Get-Content .venv-path -TotalCount 1) -B -X utf8 -m tm1.mcp --workspace E:\TM1-MCP
```

The default adjoint Study uses strict branch checks. A fixed-flow
dual-sCO₂ case can stop on an active enthalpy limiter at the first point.
Read the branch and margin in the job error. Select `one_sided` explicitly
only if the study permits directional derivatives and DF patch changes.

The offline `python -m tm1.applications.optimization.adjoint_design` command
keeps the official archives and report for a rejected design. Use
`--research-handoff` and enter the displayed plan-specific consent digest
for a marked offline package. If geometry warnings apply, review them and
supply `--accept-research-warnings` separately. Do not send that package
to a modeling workstation.

Three-stage Python entry (`src/tm1/compute.py`):

```python
from tm1.data_types.compute_config import ComputeConfig
from tm1.preprocess.api import prepare_case
from tm1.solvers.api import run_case
from tm1.postprocess.api import evaluate

case = prepare_case(ComputeConfig())
field = run_case(case)
perf = evaluate(case, field)
```

See [examples/](../examples/) (`cases/` and `scripts/`) for runnable 2D, 3D, parameter-scan, and design-field scripts.
