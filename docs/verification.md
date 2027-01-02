# Local checks and CI

Run checks from the repository root with the interpreter on line 1 of `.venv-path`, setting worktree-local caches:

```bash
# Lint, type-check, generated header/bridge/template checks, and CI test isolation checks
python -m ruff check .
python -m mypy
python -m engineering.scripts.generate_diagnostic_codes --check
python -X utf8 -B -S engineering/scripts/generate_ntop_remote.py --check
python -X utf8 -B desktop/scripts/templates.py --check
python engineering/scripts/ci_classify.py check-hygiene
python engineering/scripts/ci_classify.py check-postprocess

# Daily fast core Python suite (zero skips when solver extension is bound)
MPLCONFIGDIR=.cache/mpl XDG_CACHE_HOME=.cache/xdg \
  TPMSHX_NATIVE_SOLVER_EXTENSION=native/lib/windows-x64/_tm1_solver.pyd \
  TPMSHX_REQUIRE_NATIVE_DEPS_TESTS=1 \
  python -m pytest -n 2 --dist loadscope --timeout=180 -m "not slow and not bo" @tests/python/ci_daily.txt

# Full non-slow base Python suite (slow and BO-only tests run separately)
MPLCONFIGDIR=.cache/mpl XDG_CACHE_HOME=.cache/xdg \
  python -m pytest -m "not slow and not bo" tests/python

# Slow integration and geometry audit suite (excluding 500k HEOS cases)
MPLCONFIGDIR=.cache/mpl XDG_CACHE_HOME=.cache/xdg \
  python -m pytest --timeout=1200 -m "slow and not bo" --ignore=tests/python/worker/test_3d_exact_heos_resume.py tests/python

# Isolated Rust real-worker integration suite (11 ignored tests in fresh processes)
python -X utf8 -B desktop/scripts/run_worker_integration.py

# Environment lock verification
PYTHONPATH=src python -m tm1.dev_tools.check_locked_environment engineering/requirements/base.txt
python -m pip check
```

In a linked worktree without local native builds, export `TPMSHX_GEOMETRY_EXTENSION`, `TPMSHX_PREPARATION_EXTENSION`, `TPMSHX_RESULT_EXTENSION`, and `TPMSHX_NATIVE_SOLVER_EXTENSION` pointing to the primary checkout's `native/lib/<host>/` directory.

## Desktop

From the repository root, use the interpreter in `.venv-path` and the matching published
solver, preparation, result and geometry libraries. Install the locked desktop dependencies.
Run these checks on Windows.

```powershell
pnpm --dir desktop run build
node --experimental-strip-types --test desktop/tests/*.test.mjs
node desktop/tests/fixtures/study_v1/browser.mjs
$python = Get-Content .venv-path -TotalCount 1
& $python -X utf8 -B -m pytest -q desktop/tests/test_engine.py desktop/tests/study_flow.py desktop/tests/ntop_build.py
& $python -X utf8 -B -m ruff check .
git diff --check
```

The browser fixture uses simulated IPC. It checks both layout sizes, cancellation,
warning confirmation, implicit rejection, mesh discard and draft isolation. The Python
checks use real Worker pipes. Compare all seven one-thread legacy digests and all seven
[desktop digests](../desktop/tests/fixtures/goldens/desktop_hx_v1.json) independently.
Verify the archived design fields, grid, metrics and solved evidence. The study test
checks the seven-file archive and both phase packages before publication. It acknowledges
the staged test packages as aborted.

For each staged base and CPU BO kit, run `desktop/tests/verify_kit.py` and
`desktop/tests/study_flow.py` in a fresh lab. Verify the installed libraries,
adjoint capability (`ADJOINT_INTERFACE_VERSION = 2`), embedded stdio MCP handshake, and
resource digest. Check the four fixed Shanghai one-thread digests separately from
automatic-thread runs. WebView2 must complete five cases, consume 27 meshes, discard
one late reply, release all handles and GPU objects, reload history, and reproduce
ray picks and local recoloring. Check native save, cancel, reveal and recovery with
the actual host. Record visible desktop and performance evidence separately.

## Adjoint branch and handoff checks

Run `tests/python/models/test_adjoint_layer_a.py` with the current solver.
Check the active margin and the absence of gradients at a rejected tie.
Run `tests/python/optimization/test_adjoint_layer_b.py` including slow cases.
Compare both step sizes on each side of the DF knot on all three grids.
Check the isolated 14-file research package against both remote clients.
Use `tests/python/worker/test_adjoint_study.py` to check the default
12 × 8 × 8 dual-sCO₂ job. Expect the strict B-side enthalpy tie on this
case. With explicit one-sided derivatives, require three accepted steps
and two successful official solves. Run `tests/python/mcp/test_adjoint_mcp.py`
to check both failure summaries and VTK readback of a legacy grid run.

## CI workflows

- `.github/workflows/ci.yml`: fast push/PR gate on `main` (runs `lint & route` on all commits, including docs-only edits). `lint & route` installs constrained `ruff` and `markdown-it-py` from `engineering/requirements/base.txt`, runs `ruff`, generated header and standalone bridge checks, `ci_classify.py check-hygiene` (BO marker and minimal-postprocess import guard, five-place version parity, native ABI parity across loader/bindings/stubs/`docs/native-stages.md`, tracked Markdown link validation, `ci_daily.txt`/`notice-files.tsv`/`MANIFEST.in` path checks, and desktop packaging pin/lock/license checks), and path classification on Ubuntu, then dispatches only affected lanes in parallel (docs-only commits skip all heavy lanes). PR runs cancel superseded runs on the same PR; `main` pushes use independent concurrency groups so a docs push never cancels an in-progress code check:
  - `backend (windows, py3.13)`: uses `.github/actions/setup-msvc`, runs `mypy` and `desktop/scripts/templates.py --check`, restores/builds/strictly verifies native libraries (`verify-published --strict`), saves verified native caches before pytest, uploads `ci-native-lib-windows` when `integration=true`, and runs `@tests/python/ci_daily.txt` with `-m "not slow and not bo"` and zero skips (plus 3 key worker restart tests when `worker/` changes).
  - `minimal-postprocess (ubuntu)`: builds Linux `_tm1_result`, runs `verify-published --component result --strict`, and runs `tests/python/postprocess` with zero skips.
  - `desktop` / `desktop-integration`: mutually exclusive reusable `.github/workflows/desktop.yml` calls — UI-only edits run frontend build + Node tests, Rust-only edits add cached Rust checks, and `integration=true` edits wait for `backend-windows` to run all 11 isolated Rust real-worker integration tests (`desktop/scripts/run_worker_integration.py`) plus the 24 desktop Python integration tests (`test_engine.py`, `study_flow.py`, `ntop_build.py`).
- `.github/workflows/desktop.yml`: reusable workflow called by `ci.yml` and `native.yml`, also manually runnable via `workflow_dispatch`.
- `.github/workflows/native.yml` (*Release & Full CI*): triggered automatically on `v*` release tags and manually via `workflow_dispatch`. Runs Ubuntu `preflight` (`ruff`, generated header and bridge checks, `ci_classify.py check-hygiene`, plus `--release-tag` matching against `src/tm1/_version.py` on `v*` tags) before dispatching cold/cached Windows native build (`mypy`, `templates.py --check`, `verify-published --strict`, full base Python suite `-m "not slow and not bo"`), `windows-slow` (slow integration, geometry audit, and `m3` dual-sCO₂ adjoint benchmark tests excluding the 5 heavy HEOS cases), Python 3.12 compatibility (`-m "not slow and not bo"`), automatic `windows-bo` (`-m bo` on `v*` tags), Linux postprocess build, full Desktop integration (`run_integration: true`), and optional macOS arm64 (`-m "not slow and not bo and not windows_only"`). Confirm `main` `ci.yml` is green and all version manifests match before pushing a `v*` tag.
