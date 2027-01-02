# TM1 Next desktop for Windows x64

Use this kit for local verification only. Do not redistribute it or use its results for design decisions. It requires WebView2 and a writable local user workspace. Use WebGL 2 for 3D views. The solver works offline.

## Reports, workbench, and study

Start in `报告`. Switch to `工作台` for single-case simulation or `研究` for Quick Design, Bayesian optimization, free-form discrete adjoint optimization, and nTop reverse modeling. Workbench and Study runs use no model tokens.

- Desktop runs use the `desktop_hx_v1` experimental resistance policy and attach `CalibrationEvidence/v1` provenance. Without an approved campaign index, runs disclose extrapolation honestly instead of claiming measured calibration. Legacy `cfd_smooth` archives remain read-only on reload.
- In `报告`, select `连接模型` to configure OpenAI, DeepSeek, or a trusted HTTPS endpoint (keys are encrypted per account/endpoint with Windows DPAPI; deletion moves ciphertext to the Windows Recycle Bin and does not revoke the key at the provider). Compare completed runs with H30 engineering metrics (`h_A`, `h_v`, `Nu`, `Re`, `f_D`, `f_F`, `LMTD`, `UA`, `U`, `NTU`, `effectiveness`), baseline-relative `PEC`, and verified parameter sweeps.
- Open unified settings (`Ctrl+,`) to configure model providers, report preferences, and compute resources (up to 64 CPU threads; resumed runs inherit their original thread setting).
- Check proposed inputs before clicking `开始计算`. `自动求解` applies only to small air or water cases with no preflight warnings. `停止生成` ends a model request; `停止计算` cancels the solver.
- Reports store plain UTF-8 hash-chained logs under `v1/threads/<uuid>/thread.jsonl` indexed by `v1/threads.sqlite3`. Hiding or clearing a report (to the Windows Recycle Bin) never modifies solver results.
- Run offline checks from `desktop/`: `"$PY" -B -m pytest ../tests/python/worker/test_thread_index.py` and `"$PY" -B tests/report_flow.py` after staging. Use fake credentials in an isolated lab only.

## Offline report export

Select 导出报告 in the active report. No model key is necessary. Select the last record and check the evidence status. By default, the file excludes questions, unverified AI notes and incomplete records. Review any text before you share the file. A missing original permits a labeled snapshot only. A conflicting digest blocks export. Missing figures retain their captions and digests.

- HTML includes verified PNG images. Use the browser print command to save an A4 PDF.
- Markdown includes text and tables. Select 嵌入 PNG to include images. Some readers block these images.
- Use a new local file name outside the application and workspace folders. The limit is 4 MiB for plain Markdown and 32 MiB for HTML or Markdown with images.

## Workbench and Study

- **Workbench (`工作台`)**: edits uniform single cases, imports/exports SI JSON, runs 2D/3D simulations for air, water, sCO₂, and CO₂, and visualizes temperature, pressure, and speed in 2D slices or 3D exterior / `normal_offset_v2` lattice / clipped views with probes and optional velocity arrows. Run history persists locally, supports read-only reload, hide/restore, pause/resume, and copy-to-draft.
- **Study (`研究`)**: supports Quick Design screening and `full_3d` verification, Parametric BO and Continuous graded-field BO (`spline_gradient_v1` smoothness constraint, offline CPU BoTorch or explicit Sobol), four-fluid (`air`, `water`, `sCO₂`, `CO₂`) free-form discrete adjoint optimization (`kind="adjoint"`, up to `24×12×12` / 1,024 decision dimensions without PyTorch, lock-free read-only `study.open_design` dual-role thermal/lattice inspection and `study.trace` paging, dual official full-solver recompute, and independent 4-layer certification), layered Pareto plots, locked 3D study lattice previews (`geometry.export_study_mesh`), streaming ParaView `.vtr` export (including diagnostic-only exports when design qualification fails), and atomic nTop reverse-modeling package exports (7-file v1, 14/15-file Route 2 `phase_v2` with chunked QC v2 and explicit `warning_sha256` confirmation, plus explicit offline `ResearchSave` with independent `research_acknowledgment_sha256` for unqualified research candidates).

## Architecture layout

Legacy PySide6/Qt GUI code is retired; `desktop/` is the sole desktop studio.

- `frontend/` contains the React, Three.js/WebGL2, report, workbench, and study views. `src-tauri/` contains the Windows Rust host and AI harness. The host embeds `fixtures/templates.json` (four Air/Shanghai 2D and 3D presets).
- `scripts/` sets up the local environment, generates icons, and refreshes embedded templates (`scripts/templates.py`). `packaging/` stages the base or CPU-BO engine (`TM1_BO_SITE_PACKAGES`) and builds portable/NSIS kits.
- `tests/` contains the Node unit suite (`tests/*.test.mjs`), simulated-IPC Chrome layout check (`tests/fixtures/study_v1/browser.mjs`), Python engine/study tests (`test_engine.py`, `study_flow.py`), and portable/installed WebView2 verifiers (`verify_kit.py`, etc.).
- [Third-party notices](THIRD_PARTY_NOTICES.md) distinguish build tools from runtime components and system prerequisites.

## Build and test

Use Git Bash or PowerShell in `desktop/`. Install Node 22, pnpm 10.34.10, Python 3.13, stable Rust with rustfmt, MSVC, and the Windows SDK. For offline use, set `TM1_DESKTOP_TOOLS_DIR` to an existing absolute Windows path before you source `scripts/env.sh`. Its default is `desktop/tools`. The script uses `rust/bin`, `node_modules/.bin`, `cargo`, and `pnpm-store` there. Set `CARGO_HOME` separately to use another Cargo cache. Do not copy a toolchain into the source tree.

Development mode uses the parent checkout (`TM1_ROOT`). The shell script finds the primary checkout through Git. It reads line 1 of `.venv-path` there and selects `native/lib/windows-x64` there. Set `TM1_PYTHON` and `TM1_NATIVE_DIR` to override those paths. Use absolute Windows paths. Install the project test dependencies in that environment. Without the script, the development host looks for `.venv-path` and published libraries in `TM1_ROOT`.

```sh
set -eo pipefail
source scripts/env.sh
"$PY" scripts/make_icons.py
pnpm install --offline --frozen-lockfile
pnpm run build
node --experimental-strip-types --test tests/*.test.mjs
node tests/fixtures/study_v1/browser.mjs
(
  cd src-tauri
  cargo fmt --check
  cargo test --locked --offline
  cargo check --locked --offline --features portable
  cargo test --locked --offline real_engine -- --ignored --test-threads=1
  cargo build --locked --offline --release --features portable
)
(cd .. && "$PY" -m ruff check . && "$PY" -m pytest -q desktop/tests/test_engine.py desktop/tests/study_flow.py)
```

Omit `--offline` for an empty dependency cache. The Desktop CI job builds the frontend, runs all Node unit tests (`tests/*.test.mjs`), checks Rust formatting, runs Rust unit tests, and checks the `portable` feature. It does not need a Python engine environment, published libraries, or packaging tools. The ignored Rust integration tests (`--ignored`) and Python engine/study tests require all four published native libraries. Use the portable checks below for a full WebView2 launch.

## Build and verify a local kit

Build the portable release first (`cargo build --release --features portable`). It uses only the adjacent `engine/` directory for its Worker, interpreter, and libraries. Supply the Windows x64 CPython 3.13.12 embedded archive as `python.zip` in the tools directory. The script verifies its SHA-256. The host environment supplies NumPy, SciPy, h5py, PyYAML, and their distribution metadata; set `TM1_BO_SITE_PACKAGES` to stage a CPU-BO kit with locked PyTorch/BoTorch wheels. The script finds the x64 CRT in Visual Studio and NSIS in `tools/nsis/`, on PATH, or in Program Files. Set `TM1_VC_CRT_DIR` to the directory that contains the runtime DLLs and `TM1_MAKENSIS` to the compiler executable to override discovery.

```sh
export TM1_SOURCE_REVISION=$(git -C "$TM1_ROOT" rev-parse HEAD)
export TM1_DESKTOP_TAG=local-1
"$PY" packaging/stage.py
"$PY" tests/verify_kit.py
```

The packer requires `TM1_SOURCE_REVISION` to match the full commit ID of HEAD. It checks the tracked Worker sources against that commit. `engine-commit.txt` records this checkout, not the native builds. `native-hashes.json` records the verified native commits, interfaces, and SHA-256 values. Each published manifest must match its component, platform, digest, and pinned commit in `packaging/native-pins.json` and have no source changes. Staged kits write sanitized five-field build sidecars (`component`, `platform`, `source_commit`, `source_changes`, `sha256`). The packer requires geometry interface 5 with `PHASE_INTERFACE_VERSION = 3` and `lattice_cover`, preparation interface 5, solver interface 3 with `ADJOINT_INTERFACE_VERSION = 2` and `adjoint_v2`, and result interface 3; preparation, solver and result each require `A1_INTERFACE_VERSION = 1`. The embedded interpreter loads all four modules and verifies the geometry, calibration, adjoint, and stdio MCP interfaces.

The output directory is `TM1_DESKTOP_OUT/TM1_DESKTOP_TAG` (default `desktop/tmp/kits/local`). Choose a new tag or output root for each build. Keep the same settings for verification. The packer refuses to overwrite a prior build. It creates `stage/` and `TM1-Next-<tag>-x64.exe`. The verifier installs into `sandbox/` under a name with spaces and Chinese characters. It compares every installed file with the stage before launch, restricts PATH to System32, runs a hidden WebView2 self-check and probes the embedded interpreter. Read `reports/verification.md`, `reports/inventory.json` and `reports/embedded.json` under the output directory.

The checks compare five real solves with independent calls to the same engine API. They compare fields, design arrays, metrics, qualification, transport digests, picks and interpolation. They do not establish independent physical accuracy, clean-machine compatibility or release readiness.

For a portable check, use these commands in the same environment from `desktop/`. Each check copies the stage to a new local folder. Keep the window visible during the dialog and rendering tests.

```bash
"$PY" -B packaging/stage.py --stage-only
"$PY" -B tests/verify_kit.py --stage-only
"$PY" -B tests/workspace_checks.py
"$PY" -B tests/reliability.py --stage-only
"$PY" -B tests/case_roundtrip.py
"$PY" -B tests/case_editor.py
"$PY" -B tests/installed_checks.py --stage-only --recolor
```

## Case documents

Open the case menu to select a template or import a local JSON file. The Worker normalizes a complete `ComputeConfig`. The document keeps SI values and the two geometry lengths in mm (`L_cell_mm` and `t_wall_mm`). Both fluid inlets use K and Pa. The app supports air, water, sCO₂ and CO₂. The native solver uses HEOS for real gases. The sCO₂ inlet limits are 280–700 K and 7.9–16 MPa, inclusive. The solver also checks the local states. CO₂ requires stable single-phase conditions. If either fluid is CO₂, both sides use the CO₂ geometry model. Other pairs use the TPMS geometry model.

The import limit is 1 MiB of UTF-8 and 32 nested objects or arrays. The reader rejects duplicate keys and integer literals outside ±9007199254740991. An import keeps its explicit grid. Use `重算推荐` to apply a new recommendation or `还原文件` to restore the imported document and its grid lock. Use `另存 JSON…` to create a new file. If the name exists, choose another name. The app retains the current draft if you cancel or if validation fails.

To update the four embedded templates, run `"$PY" -B scripts/templates.py` from this directory. The desktop tests compare the output with the two Air examples, the Shanghai fixture, and the fixed Shanghai grids. The round-trip test opens the native dialogs and compares seven pairs of real runs with the fixed field digests.

## Edit a uniform case

Open `外域与导热`, a fluid heading, `端口设置` or `求解设置` in the inspector. All four pages share one temporary copy. Switch pages to correct related values. The plan shows the preview. Select `应用` to accept all changes or `取消` to return to the applied case. You can run and save only the applied case.

Enter domain lengths and port dimensions in mm and absolute pressure in kPa. The Worker converts between inlet speed and total mass flow. A 2D case needs a positive physical depth for that conversion. It still reports heat per unit depth. To remove depth, convert active targets back to speed in the confirmation view.

A port direction sets both faces. The transverse axes are Y/Z for X flow, X/Z for Y flow and X/Y for Z flow. Each local window keeps its center and width if you change the domain. Check both ends before you change to 2D. Set each Z direction explicitly. In a locked grid, enter Nz when you change to 3D. Clear an optional solver value to use the engine default.

## Local workspace

A normal release uses %LOCALAPPDATA%\TM1-Next for the current user. Only one instance can open this workspace. Windows releases the lock when the process exits. Keep the lock file. Close TM1 before you back up the entire workspace. The v1 directory contains history.sqlite3, runs, webview, exchange and tmp. Each connection has its own session directory. Each submission has a new request UUID. A resume adds an attempt to the original entry.

The workspace stores submitted runs and checkpoints on this PC. The history panel lists 30 entries per page. Select a completed run to verify and open its results. Use 载入参数到算例 to copy the original inputs with an explicit grid. Hide an entry to remove it from the list without deleting files. Use 显示已隐藏 to restore it. If the index is corrupt, use 重建历史索引 to rebuild it from the saved records. TM1 keeps the old index as a backup.

历史保存在本机。恢复暂停任务需要相同构建。Select 暂停 and wait until the app confirms the checkpoint. Use 返回草稿 to leave the pause in history. After restart, select the paused row and choose 继续计算. TM1 keeps the draft and the original run number. Each attempt uses a new directory. A new pause supersedes the previous checkpoint. A completed attempt ends the chain. TM1 never resumes a job automatically.

Keep checkpoint.h5, case.h5, run.json and the job records in the workspace. A different install path is OK. The engine commit, the four native library names, ABIs and SHA-256 digests, and the solver build ID must match. TM1 verifies the saved identities, state and files again at submission. It uses the libraries in the current kit. If a file is missing, restore it and select 重试检查. If the build differs, use 载入参数到算例 to start a new run. Save unsubmitted edits to a case file. The app does not import runs from older installations.

The test launchers create a separate sandbox/<lab>/app and sandbox/<lab>/data. They pass --test-workspace and a matching TM1_DESKTOP_TEST_NONCE from the lab marker. Check the workspace ID on connection. An unattended second instance exits with code 3. The workspace check also exercises the native warning with --test-dialog.

## Run a case

1. Start TM1.exe. Keep the engine directory and the build records beside it. The installation folder can be read-only.
2. Choose an Air or Shanghai preset. The engine recommends grid counts for the topology, cell size and wall thickness. If you change any count, the grid stays fixed. Select `重算推荐` to update only the grid. Select `还原预设` to restore the original preset and automatic grid. In 2D, Nz stays at 1.
3. Focus a compact numeric input to see its full precision. The display does not round solver inputs. Below 1120 CSS pixels, open the history or inspector drawer from the header. Press Escape to close it. Compare the physical ports with the solver grid. A dashed outline marks a hidden port. The openings do not snap to grid nodes. In 3D, inspect the lattice and select phase S, A or B and the sampling detail. The lattice is not the solver grid. The port layout tiles two wall contours per period at z = 0, y = H and x = L (only z = 0 in 2D). Each exterior arrow shows only the flow direction at one physical opening. It points toward the inlet center or away from the outlet center. No arrow implies a path inside the exchanger. The setup lattice uses port tints, not a temperature scale. The port switch controls both annotations and tints.
4. Run the case. Check convergence, physical checks, applicability and design qualification separately. Both Shanghai examples can converge but fail applicability. Inspect the diagnostics.
5. Select temperature for A, B or S. Select absolute pressure or speed for A or B. The view shows pressure in kPa and keeps the original value in Pa. Open display settings to change the palette, shared range and port labels. Use the arrow keys, Home or End in the palette list. Escape returns focus to the settings button.
6. In 2D or an XY slice, compare original cells with bilinear interpolation between cell centers. In the speed view, use `速度方向箭头` to show direction arrows. The switch defaults to off. Arrows show the direction of the in-plane velocity at selected cell centers. The XY color map includes the out-of-plane component.
7. In 3D, select the exterior, lattice or clipped lattice. Rotate with the pointer, zoom with the wheel or use a camera preset. Select a mesh detail in display settings. The default geometry option (`跟随`) shows the channel of the selected fluid or the solid wall for S. To keep a fixed geometry, select A, B or S under `晶格几何相`. The legend identifies projections between phases. A fluid pressure or speed on S still describes the fluid.
8. In the clipped view, select X, Y (default) or Z and move the slider. The view keeps x ≤ d, y ≥ d or z ≤ d, respectively, in local coordinates. It exposes the original surface without a cap. A clipped pick skips discarded intersections. Changing the geometry clears the triangle pick.
9. Click to inspect cell values. Indices start at zero. The view shows coordinates in millimeters. The legend pointer tracks the displayed value. A lattice pick uses triangle vertex interpolation. Expand `全部物理量` to see the original cell values and signed velocity components. Lighting and the contact shadow affect only the display. Open the header status to inspect convergence, physical checks and design qualification separately.

## Data flow and reliability

The desktop `describe` response includes `inletsK` as a top-level pair in A/B order. Rust binds the submitted temperatures to each completed job, including checkpoint resumes. Benchmark replay reads them from the original job configuration before grid preview. This metadata does not change the metrics, descriptors or binary field block.

Rust starts one local Worker on private pipes. The Worker supplies the physical grid and ports, runs the solver and publishes `tm1.field-block/0` and `tm1.surface-mesh/0` blocks. It reads saved design fields for result meshes. The native geometry library extracts closed phase surfaces. The Worker samples the temperature at vertices by trilinear interpolation and clamps at the outermost cell centers. Rust pins the session directory, checks each descriptor, validates binary data and releases each handle. The WebView uses Float64 cell values for probes and Float32 buffers for rendering. It discards late replies without interrupting native extraction.

The WebView loads pressure, speed and velocity components on demand through `tm1.field-block/1`. It keeps both velocity blocks for the active 2D run. In 3D, if a block exceeds 16 MiB, the view releases it before loading the other side. Arrows keep only the visible XY plane for each side. Resizing a plot does not request a velocity block. Opening a history entry requests a new temperature handle.

The result view caches up to three CPU meshes for one run and one detail level. A change of run or detail, or exit from the lattice and clip views, clears this cache. The renderer keeps one active surface. It samples each selected field on the current geometry and updates the scalar buffer in place.

The desktop checks idle Workers every 250 ms and detects EOF during RPCs. Reconnect keeps inputs and starts a new session. It does not resubmit a solve. If an attempt fails, stops or is interrupted, the previous confirmed pause remains available for an explicit retry. Normal exit allows 9 s for the session lock and shutdown, then up to 2 s for forced cleanup. Each Worker has a separate kill-on-close Windows job. After an abnormal exit, the next connection reclaims abandoned exchange files. It skips locked sessions and keeps saved runs.

## Optional installed tests

Run these scripts separately after packaging. Give `tests/installed_checks.py --job <air72-job.json> <air156-job.json>` two paths to completed `run.full` job files. Keep `events.jsonl` and `terminal.json` beside each `job.json` and keep the original absolute output paths valid. Run `tests/reliability.py` only on a disposable installation. It uses Node 22, a temporary loopback debugger in the isolated WebView2 profile and process-specific Windows messages. Its scale tests use device emulation, not system settings.

Use tests/installed_checks.py in a marked lab. The modes below require the launcher arguments and environment. Use a visible, unobstructed window for benchmarks. Do not combine `--benchmark` and `--self-check`. Benchmark mode requests a topmost window and writes `benchmark-<pid>.json`. It does not hash payloads or read back pixels. WebView focus does not prove keyboard foreground ownership. Record OS cache conditions separately.

- `TM1.exe --benchmark`: measure startup through grid preview and focus, including the Worker handshake. Use a new profile for a cold run and the same profile for warm runs.
- `TM1.exe --benchmark --job <job.json>`: select a completed 3D full job in the same test workspace. Check the terminal event, copy the fixed result files and measure result export and transport. Do not count this as a solve.
- `TM1.exe --benchmark --diamond`: solve Shanghai Diamond 3D and measure three levels of lattice detail.
- `TM1.exe --benchmark --scene`: solve Shanghai 3D and alternate fields, phases, cuts and views for 30 rounds. Do not sum per-process working sets. They include shared memory and do not measure GPU memory.

In the scene and Diamond reports, `physical` measures changes of quantity on channel A. The warm P95 must stay below 100 ms with no new mesh requests or builds. The `domains` rows separate first loads from cached phase changes. The `recolor` rows hold geometry A fixed while the temperature field changes.

`fieldExportRpc` includes HDF5 access. `tests/profile_io.py` times those reads in a separate export. Do not add the nested times to the RPC. `throughSubmitMs` ends at the first populated render submission. `throughRafMs` includes the next frame callback. Callback cadence does not measure physical presentation. Check focus, renderer, monitor, drawing buffer and triangle counts. Test real Windows DPI changes separately.

Use a new portable tag for each acceptance run. Run `tests/gas_matrix.py` and `tests/gas_boundaries.py` with the reference interpreter. The scripts start a separate portable copy with only System32 on PATH. Only the reference interpreter uses Python CoolProp to generate phase test inputs. The matrix compares arrays, field transfers, probe values and checkpoint results with a single-thread reference run.
