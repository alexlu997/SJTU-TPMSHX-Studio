# nTop notebook build contract

## Scope and owners

`tm1.ntop-build/1` adds one staged directory to the desktop Study workflow.
The existing 7, 14 and 15 file exports retain their formats. A notebook build
requires a sealed Route 2 package with 14 or 15 files. A 7 file export cannot
start a notebook build. A user can still preview and save an export without
nTop, templates or network access.

The Worker owns the preview and the trusted source. It rechecks the study,
revision, plan, evidence, warning confirmation, and export permission before it
calls the build core. It passes the provenance digest from the export result.
Never take the expected digest from the directory under test. The core checks
the complete package, phase plan, full voxel coverage, wall certificate,
refinement, distortion, ports, and optional implicit interpolation gate.
The product does not use screening. Both notebook stages use the phase maps
even when the user includes the implicit file.

Each witness in `continuous_topology.openings` has a zero-based `port_index`
into `ports`. Show all ports in their original order. Use one-based labels
for the table and warnings. Mark a missing witness at its original port.
Do not reuse the next witness. The cover and plan digests include the index.

The Worker passes a frozen `BuildPlan` and a private `Local(exe, templates_dir)`
or `Remote(origin, allow_tailscale_http=False)` to
`tm1.applications.ntop.build`. A local profile is the first choice. A remote
profile requires an explicit user selection. Do not switch profiles on failure.
Keep private paths, the origin, and the bearer value out of requests visible
to the WebView, progress, logs, diagnostics, persistent task records and
public receipts. Supply the session credential separately in memory.
Never start a network check on application startup.

1. Call `check_environment(plan, profile, work_dir=..., token=..., cancel=..., progress=...)`.
   It verifies one template and engine. It does not submit a build or consume a preview.
   Rejection raises `BuildError` with a stable `code`.
2. Bind the successful result to one short-lived check ID and the current preview.
   Limit the check to five minutes and to the remaining preview lifetime.
   Bind a remote transfer confirmation to the separate `transfer_sha256`.
3. Call `run_ntop_build` with the same plan and profile. Supply `bundle_dir`,
   `staging_dir`, a new private `work_dir`, `expected_provenance_sha256`,
   `execution_sha256`, UUIDv4 `request_id` and `job_id`, and the optional
   `confirmed_transfer_sha256`, `token`, `cancel`, and `progress`. The bundle can
   already be in `staging_dir/bundle`. The two private directories must be
   disjoint. The caller protects them and their parent paths. The core
   rechecks the environment before it stages inputs. Use a nonblocking
   `cancel()` predicate and a `progress(phase)` callback.
4. Bind the returned projection to the accepted job. Recheck its digests with
   `verify_tree`, the original source and both audits before publication.
   The projection by itself cannot authorize publication. Rust owns the
   destination, the publication permit, the recovery journal, and the final ack.

## Policy and identity

Use the installed `tm1/applications/ntop/policy.json` only. Never read a
policy from the template directory. Ship this resource and `worker/study_v1.json`
in the wheel and the desktop kit. Supply templates separately. The kit must
exclude notebooks, workstation addresses, credentials, and engineering scripts.
The standalone workstation file comes from
`python engineering/scripts/generate_ntop_remote.py`. CI runs the same command
with `--check`. Keep both files in UTF-8 with LF. Copy only the generated file
to a workstation with Python, an approved nTop installation and a license.

Each row binds the input order and output meaning to a specific snapshot.

| Stage | Topology | File | Bytes | SHA-256 |
| --- | --- | --- | ---: | --- |
| phase_ntop | Gyroid | tpms_phase_gyroid_ntop.ntop | 8871536 | da57a6655d98c8d53eb32de2bac718ba2cb086924daa9bd8f67b8ab56ce56a77 |
| phase_ntop | Diamond | tpms_phase_diamond_ntop.ntop | 8875172 | 21c22c95fc202cef4e32cc88081bba404eb0a05af6dbd871f9bc8f12be1f7d2d |
| shell_ntop | Gyroid | tpms_shelled_gyroid_ntop.ntop | 8924975 | 8f996b8f896d96a04ed7deea01cdf5a6c2dfd10806c528c3b98091a958556d83 |
| shell_ntop | Diamond | tpms_shelled_diamond_ntop.ntop | 8928615 | e821728039a5979a68731e8d18cbee6355ef8641d35ba1053a94dc796d947cfd |

All four templates use nTop 6.6.2, `neumann_dct1_hermite_v2`,
`normal_offset_v2`, and **template_K = 4**. The policy accepts **plan K = 4,
8 or 12**. There is no K input. Keep the original plan and its probe truth.
Reject the result if the measured errors exceed the thresholds below.

Use compact UTF-8 JSON with sorted object keys, finite numbers and no ASCII
escaping for each canonical SHA-256. The input schema digest covers
`[ordered_inputs,output_contract,engine_version]`. Each input row contains
`[name,type,units_or_null,required]`. An omitted required flag means true.
Use the exact name, type, version and semantic order in the output contract.
Discard descriptions, titles, logs and default paths from the engine.
The phase and shell schema digests are
`915b122e32b647a6d44ebf69ad07eacc29f5b26420c616352d0ed27e35336581`
and `6b245a0474bbbe658ef2c51ac31de56b415f6234e92b72110e3b1103d946c1c4`.

`execution_sha256` covers this ordered array.

```text
[format, source_sha256, revision, plan_sha256, warning_sha256_or_null,
 include_implicit, [stage, shell_hex_or_null], topology, plan_K, mode,
 profile_id, profile_revision, identity, engine_version, policy_sha256,
 template_sha256, input_schema_sha256, audit_version]
```

Use big-endian IEEE 754 binary64 hex for shell thickness. Identity is the
local executable SHA-256 or the canonical digest of the approved origin and
the explicit Tailscale flag. The transfer digest covers the execution digest,
profile ID, identity, original ordered bundle names, `job_probes.csv` and
`_bridge_inputs.json`. Credentials never contribute to a public digest.

## Execution

For local discovery use an explicit selection first, then the Windows Program
Files installation directories, then absolute local folders from the desktop
parent PATH. Ignore empty or relative entries. Do not search the current
directory or use PATHEXT. Check the case-insensitive basename `ntopcl.exe`,
fixed drive, final path, ACLs, owner, ordinary x64 PE image and link count.
Reject UNC, device names, alternate streams, reparse points and writable
installation paths. Hold read handles that exclude writes and deletion on
the path through execution.

Require an embedded Authenticode signature and a zero return from
[WinVerifyTrust](https://learn.microsoft.com/en-us/windows/win32/api/wintrust/nf-wintrust-winverifytrust).
Read the CN and organization of the verified signing leaf. Match each present
attribute exactly against the policy after case folding. Require at least one.
A nonempty `allowed_exe_sha256` adds an exact file hash check. Only then run
`--version` with a 10 s and 64 KiB limit. Require a successful exit and an
approved version. Reject local execution if Windows cannot verify trust.

Use a fresh template snapshot for `-v 2 -t` and allow 120 s. The schema must
match the name, digest, exit code, and all 16 or 25 ordered inputs. Bind the
phase and gradient files, thickness field, probe paths, domain lengths,
radius, level set, epsG and Gmax. Shell adds `t_shell_mm` and both corners
of Ai, Ao, Bi and Bo. Use mm, shell default 1.5, eta 0.1, and shell thickness
strictly above 0.2. Check each normal face coordinate within 1e-6 mm and
require a gap above 1e-6 mm between windows on the same face. Extrude the
normal range from 0.1 mm inside to 0.1 mm beyond the shell. Keep warnings
about exposed opposite channels. These checks do not certify manifold seals.

Use a second snapshot for `-v 2 -j input.json -o output.json -s copy.ntop`.
Render only the approved placeholder paths in private storage. Run one
license operation at a time. On Windows start the process suspended, restrict
inherited handles to the three standard streams, assign it to a private
[Job Object](https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects)
with kill-on-close, and resume it. Do not run a shell. Drain stdout and stderr
separately with bounded capture. Exclude `TM1_NTOP_TOKEN` from the child.
On cancellation or timeout terminate the job and wait for the process tree
and pipes. Require exit zero, fresh outputs, and a nonempty model whose hash
differs from the template.

### Remote transport and recovery

Use a single approved HTTPS origin with a trusted certificate, host check and
SNI. Reject user info, paths, query strings, fragments, wildcards, proxies and
redirects. Never downgrade a failed TLS connection. A Tailscale HTTP exception
requires explicit consent, a literal IPv4 peer in 100.64.0.0/10, the Windows
Tailscale interface on the selected route, a socket pinned to that interface,
and a matching connected peer and local tail address. Check each connection
before it sends authorization. A prefix alone is insufficient. Plain HTTP
loopback is available to the standalone CLI for local tests. The desktop
profile rejects it. The v1 service needs a trusted TLS front end for HTTPS.

1. Check `GET /health`, `GET /v1/templates` and the selected
   `GET /v1/templates/<name>/schema`. Reject case collisions and stale bytes.
   `GET /health` returns an in-memory snapshot warmed at startup without
   waiting on the nTop license lock or job persistence lock, and exposes
   optional `busy` and `queue_depth` fields alongside the existing keys.
   Anonymous `GET /health` never spawns engine subprocesses; if startup warmup
   failed transiently (generation 0), an authenticated `GET /health` may run a
   rate-limited, idle, cancellable recovery probe without blocking queued or
   running work.
   `GET /v1/templates/<name>/schema` serves content-verified cached schemas
   keyed by verified engine identity (ordinary single-link files pinned
   read-only during execution on Windows and launched via their handle-confirmed
   canonical paths), template identity and freshly hashed template bytes; on a
   cold miss while a build or recovery/schema probe holds the nTop license, it
   returns `503 Service Unavailable` with `Retry-After: 1` and
   `{"protocol":"tm1.ntop-remote/1","error":"busy"}` (mapped to
   `engine_unavailable` by `remote_json` and `check_environment`). Recovery
   backoff is shared across authenticated `GET /health` and schema probes.
   Unverified engines (missing, hardlinked, symlinked, or failed startup warmup)
   cannot cache schemas or accept new builds (`503 engine_unavailable`). If the
   pinned engine changes on disk after startup, the runtime invalidates cached
   versions and schemas and rejects new probes/builds until restarted. Both
   `/v1/jobs/<id>/files/<name>` and `/v1/jobs/<id>/artifact` serve only
   manifest-verified outputs of accepted runs (plus diagnostic `ntopcl.log` on
   non-request CLI exits) and reject failed-identity, cancelled, or unverified
   outputs.
2. Write a private intent before `POST /v1/jobs`. Send the exact verified
   upload files plus `_bridge_inputs.json` in a ZIP. Bind the template name,
   expected SHA-256, stage and request ID. Save the notebook and disable the
   complete artifact ZIP. Limit upload to 512 MiB and expansion to 1024 MiB.
   Reject duplicate names, links, streams, nested paths and extra members.
3. If the service advertises `request_lookup_v1`, use `X-TM1-Request-Id`.
   The service stores a record before enqueue. One service work directory
   belongs to one authorization principal. Use a new directory for a different
   principal. The canonical request digest binds the sorted raw member records,
   input document digest, stage, template name and SHA-256, save and artifact
   flags. ZIP timestamps do not affect it. The same ID and digest return the
   same job. A conflict returns 409. Use `GET /v1/requests/<request_id>` on
   reconnect. `POST /v1/requests/<request_id>/cancel` can register a tombstone
   before a late submission. A restart marks unfinished jobs interrupted.
   Never run them automatically. Older services can ignore the extension.
4. Record the accepted ID before polling `GET /v1/jobs/<id>`. Check the
   protocol, ID, snapshot and save flag on every response. Only completed jobs
   with integer exit code zero can supply evidence. Send
   `POST /v1/jobs/<id>/cancel` for a known job and confirm its terminal state.
5. Fetch only the saved template name, `probe_values.csv` and `output.json`
   through `GET /v1/jobs/<id>/files/<name>`. Check unique names, positive
   lengths and SHA-256 while streaming. Compare the downloaded volume JSON
   with the inline result. Never extract a full remote artifact in a desktop
   build. A workstation can retain or expire its own copy. Neither action
   proves publication.

If the first intent write fails, stop before submission. After that write,
keep the original request, any confirmed job ID and the last valid intent.
Report a local `disk_full` or `io` separately from `error.recovery_code`.
Look up the request if the job ID is missing. Otherwise check that job and
compare any saved manifest before download. Recovery never submits a build.
Keep the previous attempt ID until a recovery child takes over. If startup
fails before handoff, restore the previous pointer. If handoff is uncertain,
check the intent. Index only the current attempt on restart.

## Strict acceptance

Require one `Volumes_mm3` output of type `list<real>` in a top-level list
or its sole `outputs` wrapper. The list has empty dim and version [1,0,0].
Each element has isFinite true, empty units, and a finite positive numeric val.
If components are present and populated, each must agree with its element.
Reject duplicate keys, boolean numbers, zero, NaN, infinity, extra fields,
and missing or extra values. The low-level submit CLI retains its separate
generic output checks.

| Stage | Exact order in mm³ | Conditions on unrounded values |
| --- | --- | --- |
| phase_ntop | Core, CoreFluidA, CoreFluidB | V = product of the three domain lengths. Require abs(sum − V)/V ≤ 0.005. |
| shell_ntop | Core, Final, FluidA, FluidB, Outer | Require abs(Final + FluidA + FluidB − Outer)/Outer ≤ 0.005. With B = product of each domain length plus twice the shell thickness, require abs(Outer − B)/B ≤ 0.005, Core ≤ V and Final ≥ Core. |

The approved template fixes the order. A volume sum cannot detect permutations
that preserve all tested quantities. It cannot prove absence of leaks.

Use all `mapping.formula.probes` in their original order. Write xyz as
headerless ASCII with `.17g`, commas and LF. Require exact unique CSV names
`x_mm,y_mm,z_mm,Px,Py,Pz,Jxx,Jxy,Jxz,Jyx,Jyy,Jyz,Jzx,Jzy,Jzz,Fsolid`.
Reject wrong lengths, counts, shapes or nonfinite values. Check each row.

| Quantity | Gate |
| --- | --- |
| Maximum absolute coordinate error | ≤ 0.0001 mm |
| Maximum absolute unwrapped phase error | **< 0.01 rad** |
| Spectral norm of the Jacobian error times fields.L.min_mm / (2π) | ≤ 0.01 |
| Absolute Fsolid error divided by original row T | ≤ 0.02. Use formula.t_min only when the reference has no T. |

Each optional group must be complete. For `d_mm,T_foot_mm` require positive
T_foot and abs(Fsolid − (abs(d) − T_foot/2)) ≤ 1e-5 max(1,T_foot).
For `residual,tangent,regular` require regular = 1 and finite nonnegative
errors. If either F ≤ 0.05 T + 1e-9 or abs(d) ≤ 0.55 T_foot + 1e-9, require
residual ≤ 1e-4 formula.t_min and tangent ≤ 1e-3 formula.t_min. Report
presence flags and zero-based peak row indices. Missing diagnostics have no
measured value. Use `ntop_audit.py audit-build` to repeat the two numerical
audits. Keep the full STL and seal audits separate.

For a rejected audit, `error.details` can identify the first failing probe
by zero-based data `row_index` and `metric` (xyz, phase, gradient, surface,
foot_points, diagnostics or schema). A header error has no row. A volume
failure uses `condition` (count, shape, outer_box, closure, ordering or
non_positive). For count, supply `expected_count` and `actual_count`.
For a measured error, supply finite `observed` and `limit` values together.
Do not include source text, file names or exception messages.

## Directory and digests

The only allowed child directory is `bundle`. It contains the unchanged
14 or 15 original files in their sealed manifest order. The root has six
ordinary files. The complete directory has 20 or 21 files.

| Order | Root member | Content |
| ---: | --- | --- |
| 1 | model.ntop | Saved notebook |
| 2 | probe_values.csv | Raw probe output |
| 3 | output.json | Checked native volumes, original bytes |
| 4 | inputs.json | Inputs with `{{INPUT_DIR}}` and `{{OUTPUT_DIR}}` |
| 5 | job_probes.csv | Original probe coordinates |
| 6 | build_receipt.json | Public audit receipt, written last |

Limit the bundle to 512 MiB, the model to 64 MiB, the remaining root evidence
to 16 MiB including a 1 MiB volume document, and the whole tree to 592 MiB.
Never publish the low-level preparation receipt or rendered input file.

`Member` has name, bytes and lowercase sha256. The tree contains format,
bundle (format, include_implicit, files), artifacts (the first five members)
and receipt. Start with the ordered bundle and append the five artifacts.
For each member append `[role,name,bytes,sha256]` to a JSON array. Use role
`bundle` or `root`, ASCII names and positive integer byte counts.

- `content_sha256` hashes this compact array. Include it in the public receipt.
- `receipt_sha256` hashes the actual receipt bytes including the final LF.
- `tree_sha256` hashes the same array with the receipt row appended.

The receipt binds request, job, source, revision, plan and warning digests,
phase plan, mapping, provenance, engine and schema, template and policy,
execution mode, stage, topology, K values, geometry, port boxes, upload
manifest, file evidence and both audit summaries. It excludes credentials,
absolute paths, endpoints and raw logs. The opaque notebook may retain
external references. Verify movement, reopening and recalculation separately
before claiming portability.

## States and errors

Study moves from ready to submitted, running, settling, publishing and
completed. Cancellation moves through stopping. Only the parent can decide
whether cancellation or publication wins. The core reports checking,
revalidating, packing, uploading, queued, modeling, downloading and auditing.
The publisher adds publishing and reconciling. A staged result is private.

| Code | Meaning and next action |
| --- | --- |
| invalid, stale_source, build_changed | Reject bad input, changed source or stale confirmation. Recheck the trusted preview. |
| engine_untrusted, engine_unavailable | Reject the executable or version, or repair the installation. |
| template_missing, template_mismatch, schema_mismatch | Check the selected resource, snapshot and approved schema. |
| credential_required, untrusted_transport | Rebind credentials privately or correct the approved connection. |
| remote_unreachable | Reconnect to the same profile. If a job is known, inspect it first. |
| submit_unknown | The POST may have arrived. Use the request index or workstation records. Never resubmit automatically. |
| cancel_unknown | Termination is unconfirmed. Inspect the original job. A timeout or 404 cannot prove cancellation. |
| cancelled, save_cancelled | Execution stopped or no job started. The second code means the workstation completed and the local save stopped. |
| download_pending | The workstation completed. Verify the original intent and fetch only the original job and manifest. |
| build_timeout, output_invalid | Check the time budget or rejected engine output. Do not publish. |
| volume_failed, probe_failed | A strict audit failed. Keep the evidence private. |
| request_conflict | The ID already binds different input or a cancellation tombstone. |
| capacity, path_denied, disk_full, io | Stop staging. Resolve limits, ownership or storage before another attempt. |
| publish_unknown | Reopen the original pinned destination and verify every member and journal digest before reconciliation. Never publish a second copy. |

Rust must pin the source and destination chains, journal the intent before
rename, verify the complete target after a same-volume no-replace rename and
record the receipt before ack. Send published with matching provenance,
receipt and tree digests. Send aborted or unknown with null digests. For a
lost ack, inspect status before replaying that same ack. Keep unresolved
records across restarts.

Record the parent identity and staging name before directory creation.
Record the directory ID before the first child and mark the rename boundary.
After a confirmed abort, `staging` reports the verified `.tm1-<uuid>` name,
`none` or `unverified`. Never remove a directory by name alone. For a verified
abort and a completed remote manifest, allow a new destination for the same
job. Preserve the first ack. If identity or delivery is uncertain, or the
job was published, allow only local reconciliation.

Release a settled check or build lease only for the observed generation,
serial, request and job. Keep the lease during publication and retirement.
After settlement, if Study still owns the session without an active job,
retry the capabilities query at most four times. Allow a manual refresh.
