# Local checks and CI

Run checks from the repository root with the interpreter on line 1 of `.venv-path`, setting worktree-local caches:

```bash
# Lint, generated header/bridge check, and CI test isolation checks
python -m ruff check .
python -m engineering.scripts.generate_diagnostic_codes --check
python engineering/scripts/generate_ntop_remote.py --check
python engineering/scripts/ci_classify.py check-hygiene
python engineering/scripts/ci_classify.py check-postprocess

# Daily fast core Python suite (zero skips when solver extension is bound)
MPLCONFIGDIR=.cache/mpl XDG_CACHE_HOME=.cache/xdg \
  TPMSHX_NATIVE_SOLVER_EXTENSION=native/lib/windows-x64/_tm1_solver.pyd \
  TPMSHX_REQUIRE_NATIVE_DEPS_TESTS=1 \
  python -m pytest -n 2 --dist loadscope --timeout=180 -m "not bo" @tests/python/ci_daily.txt

# Full non-slow base Python suite (BO-only tests run separately with -m bo)
MPLCONFIGDIR=.cache/mpl XDG_CACHE_HOME=.cache/xdg \
  python -m pytest -m "not slow and not heavy and not bo" tests/python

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
`desktop/tests/study_flow.py` in a fresh lab. Verify the installed libraries and
resource digest. Check the four fixed Shanghai one-thread digests separately from
automatic-thread runs. WebView2 must complete five cases, consume 27 meshes, discard
one late reply, release all handles and GPU objects, reload history, and reproduce
ray picks and local recoloring. Check native save, cancel, reveal and recovery with
the actual host. Record visible desktop and performance evidence separately.

## CI workflows

- `.github/workflows/ci.yml`: fast push/PR gate on `main` (runs `lint & route` on all commits, including docs-only edits). `lint & route` installs constrained `ruff` and `markdown-it-py` from `engineering/requirements/base.txt`, runs `ruff`, generated header check, `ci_classify.py check-hygiene` (BO marker and minimal-postprocess import guard, five-place version parity, native ABI parity across loader/bindings/stubs/`docs/native-stages.md`, tracked Markdown link validation, and `ci_daily.txt`/`notice-files.tsv` path checks), and path classification on Ubuntu, then dispatches only affected lanes in parallel (docs-only commits skip all heavy lanes). PR runs cancel superseded runs on the same PR; `main` pushes use independent concurrency groups so a docs push never cancels an in-progress code check:
  - `backend (windows, py3.13)`: single merged Windows job that restores/builds/verifies native libraries, saves verified native caches before pytest (so test failures never discard native builds), and runs `@tests/python/ci_daily.txt` with `-m "not bo"` and zero skips (plus 3 key worker restart tests when `worker/` changes).
  - `minimal-postprocess (ubuntu)`: builds Linux `_tm1_result` and runs `tests/python/postprocess` with zero skips.
  - `desktop`: reusable `.github/workflows/desktop.yml` — runs frontend build + Node tests only for UI-only edits, and adds cached Rust fmt/test/portable checks when Rust/protocol/fixture inputs change.
- `.github/workflows/desktop.yml`: reusable workflow called by `ci.yml` and `native.yml`, also manually runnable via `workflow_dispatch`.
- `.github/workflows/native.yml` (*Release & Full CI*): triggered automatically on `v*` release tags and manually via `workflow_dispatch`. Runs a fast Ubuntu `preflight` job first (`ruff`, generated header check, `ci_classify.py check-hygiene`, plus `--release-tag` matching against `src/tm1/_version.py` on `v*` tags) before dispatching cold/cached Windows native build (saving verified caches before pytest), full base Python suite (`-m "not slow and not heavy and not bo"`), Python 3.12 compatibility check, Linux postprocess build, full Desktop check, and optional BoTorch (`-m bo`) / macOS arm64 jobs. Confirm `main` `ci.yml` is green and all version manifests match before pushing a `v*` tag.
