# Local checks and CI

Run checks from the repository root with the interpreter on line 1 of `.venv-path`, setting worktree-local caches:

```bash
# Lint & generated header check
python -m ruff check .
python -m engineering.scripts.generate_diagnostic_codes --check

# Daily fast core Python suite (zero skips when solver extension is bound)
MPLCONFIGDIR=.cache/mpl XDG_CACHE_HOME=.cache/xdg \
  TPMSHX_NATIVE_SOLVER_EXTENSION=native/lib/windows-x64/_tm1_solver.pyd \
  TPMSHX_REQUIRE_NATIVE_DEPS_TESTS=1 \
  python -m pytest -n 2 --dist loadscope --timeout=180 @tests/python/ci_daily.txt

# Full non-slow Python suite
MPLCONFIGDIR=.cache/mpl XDG_CACHE_HOME=.cache/xdg \
  python -m pytest -m "not slow and not heavy" tests/python

# Environment lock verification
PYTHONPATH=src python -m tm1.dev_tools.check_locked_environment engineering/requirements/base.txt
python -m pip check
```

In a linked worktree without local native builds, export `TPMSHX_GEOMETRY_EXTENSION`, `TPMSHX_PREPARATION_EXTENSION`, `TPMSHX_RESULT_EXTENSION`, and `TPMSHX_NATIVE_SOLVER_EXTENSION` pointing to the primary checkout's `native/lib/<host>/` directory.

## CI workflows

- `.github/workflows/ci.yml`: fast push/PR gate (skips docs-only edits completely). Runs `ruff`, generated header check, and path classification on Ubuntu, then dispatches only affected lanes in parallel:
  - `backend (windows, py3.13)`: single merged Windows job verifying cached/built native libraries and running `@tests/python/ci_daily.txt` with zero skips (plus 3 key worker restart tests when `worker/` changes).
  - `minimal-postprocess (ubuntu)`: builds Linux `_tm1_result` and runs `tests/python/postprocess`.
  - `desktop`: reusable `.github/workflows/desktop.yml` — runs frontend build + Node tests only for UI-only edits, and adds cached Rust fmt/test/portable checks when Rust/protocol/fixture inputs change.
- `.github/workflows/desktop.yml`: reusable workflow called by `ci.yml` and `native.yml`, also manually runnable via `workflow_dispatch`.
- `.github/workflows/native.yml` (*Release & Full CI*): triggered automatically on `v*` release tags and manually via `workflow_dispatch`. Runs cold/cached Windows native build, full base Python suite, Python 3.12 compatibility check, Linux postprocess build, full Desktop check, and optional BoTorch / macOS arm64 jobs.
