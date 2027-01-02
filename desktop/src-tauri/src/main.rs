#![cfg_attr(not(test), windows_subsystem = "windows")]
mod bench;
mod block;
mod case_file;
mod engine;
mod harness;
mod mesh;
mod ntop_build;
mod ntop_config;
mod ntop_save;
mod result_export;
mod save;
mod study;
mod tree;
mod workspace;
use engine::{Reply, Worker};
use harness::sweep::{Mutation, Owner};
use serde_json::{json, Value};
use tauri::{ipc::Response, Manager, State, WebviewUrl, WebviewWindowBuilder};
use tokio::sync::Mutex;
use workspace::paths;

use std::time::Duration;
use tokio::time::timeout;
use windows_sys::Win32::UI::WindowsAndMessaging::{
    MessageBoxW, IDYES, MB_DEFBUTTON2, MB_ICONWARNING, MB_YESNO,
};
trait RecoverLock<T> {
    fn recover_lock(&self) -> std::sync::MutexGuard<'_, T>;
}

impl<T> RecoverLock<T> for std::sync::Mutex<T> {
    fn recover_lock(&self) -> std::sync::MutexGuard<'_, T> {
        self.lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
    }
}

#[derive(Default)]
struct Session {
    worker: Mutex<Option<Worker>>,
    supervisor: Mutex<()>,
    recovery: Mutex<()>,
    dialog: Mutex<()>,
    publication: Mutex<()>,
    paraview: std::sync::Mutex<Option<result_export::ExportTicket>>,
    paraview_pending_release: std::sync::Mutex<Option<(u32, String)>>,
    exports: std::sync::Mutex<ntop_save::Publications>,
    builds: std::sync::Mutex<ntop_build::Publications>,
    watch: tree::Watch,
    // Keep (generation, prompt) under one mutex so stale-generation cleanup never clears a newer prompt.
    prompt: std::sync::Mutex<(u32, Option<&'static str>)>,
    // Track the live worker generation so stale-generation cleanup never touches a newer worker.
    active_generation: std::sync::atomic::AtomicU32,
    // Session-level active parameter sweep lease (forbids concurrent solves & freezes close gaps).
    sweep: std::sync::Arc<std::sync::Mutex<harness::sweep::SweepLease>>,
}
struct Permit {
    gate: std::sync::Arc<std::sync::Mutex<harness::sweep::SweepLease>>,
    ticket: Owner,
}
impl Drop for Permit {
    fn drop(&mut self) {
        let mut gate = self.gate.recover_lock();
        if gate
            .owner
            .as_ref()
            .is_some_and(|o| o.phase == self.ticket.phase)
        {
            gate.release(&self.ticket);
        }
    }
}
impl Session {
    fn begin(&self, worker: &mut Worker, kind: Mutation) -> Reply<Permit> {
        let key = workspace::uuid()?;
        if !worker.alive() {
            return Err(engine::OFFLINE.into());
        }
        if self.exports.recover_lock().deferred_recovery {
            return Err("工作区正在恢复记录".into());
        }
        let mut gate = self.sweep.recover_lock();
        if !study::generation_ok(self, worker.generation) {
            return Err(engine::OFFLINE.into());
        }
        let ticket = gate.reserve(worker.generation, kind, key, None)?;
        worker.ticket = Some(ticket.clone());
        Ok(Permit {
            gate: self.sweep.clone(),
            ticket,
        })
    }
    fn reserve_run(&self, generation: u32, prompt: &'static str) -> Reply<()> {
        let key = workspace::uuid()?;
        {
            let mut gate = self.sweep.recover_lock();
            if !study::generation_ok(self, generation) {
                return Err(engine::OFFLINE.into());
            }
            gate.reserve(generation, Mutation::Approve, key, None)?;
        }
        self.set_prompt(generation, Some(prompt));
        Ok(())
    }
    fn set_prompt(&self, generation: u32, text: Option<&'static str>) {
        // The approval journal can fail before report_submit binds the request.
        if text.is_none() {
            let mut gate = self.sweep.recover_lock();
            if let Some(ticket) = gate.pending_approval(generation) {
                gate.release(&ticket);
            }
        }
        self.update_prompt(generation, text)
    }
    fn update_prompt(&self, generation: u32, text: Option<&'static str>) {
        let mut guard = self.prompt.recover_lock();
        let active = self
            .active_generation
            .load(std::sync::atomic::Ordering::Acquire);
        if generation == 0 || active == generation {
            *guard = (generation, text);
        }
    }
    fn clear_prompt_generation(&self, generation: u32) {
        let mut guard = self.prompt.recover_lock();
        if guard.0 == generation {
            *guard = (0, None);
        }
    }
    fn prompt_text(&self) -> Option<&'static str> {
        self.prompt.recover_lock().1
    }
    async fn current(&self, generation: u32) -> Reply<Worker> {
        let mut worker = self
            .worker
            .lock()
            .await
            .as_ref()
            .filter(|w| w.generation == generation)
            .cloned()
            .ok_or(engine::OFFLINE)?;
        if !worker.alive() {
            return Err(engine::OFFLINE.into());
        }
        worker.gate = Some(self.sweep.clone());
        Ok(worker)
    }
    fn retired(&self, generation: u32) {
        use std::sync::atomic::Ordering;
        let _ = self.active_generation.compare_exchange(
            generation,
            0,
            Ordering::AcqRel,
            Ordering::Acquire,
        );
        self.clear_prompt_generation(generation);
        {
            let mut pending = self.paraview_pending_release.recover_lock();
            if pending.as_ref().is_some_and(|(g, _)| *g == generation) {
                *pending = None;
            }
        }
        self.exports.recover_lock().revoke_generation(generation);
        self.builds.recover_lock().revoke_generation(generation);
        let mut gate = self.sweep.recover_lock();
        if gate.owner.as_ref().is_some_and(|o| {
            o.generation == generation && !matches!(o.kind, Mutation::Sweep | Mutation::Study)
        }) {
            gate.owner = None;
        }
    }
    async fn close_owner(&self, ticket: Owner) {
        let deadline = {
            let mut gate = self.sweep.recover_lock();
            if !gate.closing {
                return;
            }
            if ticket.kind == Mutation::Sweep {
                gate.request_stop(Some((&ticket.request_id, ticket.generation)));
            }
            let Some(owner) = gate.owner.as_mut().filter(|o| o.matches(&ticket)) else {
                return;
            };
            *owner
                .stop_deadline
                .get_or_insert_with(|| tokio::time::Instant::now() + Duration::from_secs(10))
        };
        let drain = async {
            let mut sent = false;
            loop {
                let current = self.sweep.recover_lock().owner.clone();
                let Some(owner) = current.filter(|o| o.matches(&ticket)) else {
                    return;
                };
                if owner.kind != Mutation::Sweep {
                    if let Some(job) = owner.job_id {
                        let Ok(mut worker) = self.current(owner.generation).await else {
                            return;
                        };
                        let action = if sent { "status" } else { "cancel" };
                        let _ = worker.control(action, Some(job)).await;
                        sent = true;
                    }
                }
                tokio::time::sleep(Duration::from_millis(50)).await;
            }
        };
        if tokio::time::timeout_at(deadline, drain).await.is_err()
            && self
                .sweep
                .recover_lock()
                .owner
                .as_ref()
                .is_some_and(|o| o.matches(&ticket))
        {
            self.force_terminate_generation(ticket.generation).await;
        }
    }
    async fn stop(&self, grace: Duration) {
        let result = timeout(grace, async {
            let _serial = self.supervisor.lock().await;
            let slot = self.worker.lock().await.take();
            if let Some(worker) = slot {
                worker.shutdown().await;
                self.retired(worker.generation);
            } else if let Ok(pin) = block::Pinned::new(paths().v1.join("exchange")) {
                pin.reclaim();
            }
        })
        .await;
        if result.is_err() {
            self.watch.stop();
        }
        self.update_prompt(0, None);
    }
    async fn force_terminate_generation(&self, generation: u32) {
        let _serial = self.supervisor.lock().await;
        let worker = {
            let mut slot = self.worker.lock().await;
            if slot.as_ref().is_some_and(|w| w.generation == generation) {
                slot.take()
            } else {
                None
            }
        };
        if let Some(w) = worker {
            if w.confirm_exit().await.is_err() {
                self.watch.stop_generation(generation);
            }
        }
        self.retired(generation);
    }
}

async fn monitor(app: tauri::AppHandle, generation: u32) {
    loop {
        tokio::time::sleep(Duration::from_millis(250)).await;
        let session = app.state::<Session>();
        let current = session
            .worker
            .lock()
            .await
            .as_ref()
            .filter(|w| w.generation == generation)
            .cloned();
        let Some(mut w) = current else {
            return;
        };
        if !w.alive() {
            session.force_terminate_generation(generation).await;
            if let Some(window) = app.get_webview_window("main") {
                let _ = window.eval(format!(
                    "window.dispatchEvent(new CustomEvent('tm1-exited',{{detail:{generation}}}))"
                ));
            }
            return;
        }
        let deferred = session.exports.recover_lock().deferred_recovery;
        if deferred && !session.sweep.recover_lock().closing {
            let _ = study::try_complete_deferred_recovery(&session, &mut w).await;
        }
    }
}
#[tauri::command]
async fn bench_sample(generation: u32, session: State<'_, Session>) -> Reply<Value> {
    session.current(generation).await?.sample()
}
#[tauri::command]
async fn bench_replay(generation: u32, session: State<'_, Session>) -> Reply<Value> {
    session.current(generation).await?.replay().await
}

#[tauri::command]
async fn connect(app: tauri::AppHandle, session: State<'_, Session>) -> Reply<Value> {
    let _serial = session.supervisor.lock().await;
    if session.sweep.recover_lock().closing {
        return Err("工作台正在关闭。".into());
    }
    let old = session.worker.lock().await.clone();
    let worker = if let Some(worker) = old.as_ref().filter(|w| w.alive()) {
        worker.clone()
    } else {
        if let Some(old) = old {
            session.retired(old.generation);
            old.confirm_exit().await?;
            session.worker.lock().await.take();
        }
        let mut worker = Worker::start(&session.watch).await?;
        if let Err(error) = study::recover(&session, &mut worker).await {
            worker.confirm_exit().await?;
            return Err(error);
        }
        {
            let gate = session.sweep.recover_lock();
            if gate.closing {
                return Err("工作台正在关闭。".into());
            }
            worker.online();
            session
                .active_generation
                .store(worker.generation, std::sync::atomic::Ordering::Release);
        }
        *session.worker.lock().await = Some(worker.clone());
        tauri::async_runtime::spawn(monitor(app, worker.generation));
        worker
    };
    Ok(
        json!({"workspace_mode":paths().mode,"workspace_id":paths().id,"generation":worker.generation,"hello":worker.hello,"cases":worker.cases}),
    )
}
#[tauri::command]
async fn simulate(
    source: Value,
    config: Value,
    revision: u32,
    generation: u32,
    session: State<'_, Session>,
) -> Reply<Value> {
    let mut worker = session.current(generation).await?;
    if !study::try_complete_deferred_recovery(&session, &mut worker).await? {
        return Err("工作区正在恢复记录，请稍后刷新状态。".into());
    }
    let _permit = session.begin(&mut worker, Mutation::Run)?;
    session.update_prompt(generation, Some(engine::RUNNING_CLOSE));
    let result = worker.start_run_from(revision, config, source).await;
    if result.is_err() {
        worker.abandon();
    }
    session.update_prompt(generation, worker.close_prompt());
    result
}
#[tauri::command]
async fn job(
    action: String,
    generation: u32,
    expected_job_id: Option<String>,
    session: State<'_, Session>,
) -> Reply<Value> {
    if matches!(action.as_str(), "resume" | "detach") && expected_job_id.is_none() {
        return Err("请选择当前暂停任务。".into());
    }
    let mut worker = session.current(generation).await?;
    let mut _permit = None;
    if matches!(action.as_str(), "resume" | "detach") {
        if !study::try_complete_deferred_recovery(&session, &mut worker).await? {
            return Err("工作区正在恢复记录，请稍后刷新状态。".into());
        }
        _permit = Some(session.begin(&mut worker, Mutation::Resume)?);
        session.update_prompt(generation, Some(engine::RUNNING_CLOSE));
    }
    let result = worker.control(&action, expected_job_id).await;
    if result.is_err() {
        worker.abandon();
    }
    session.update_prompt(generation, worker.close_prompt());
    result
}
#[tauri::command]
async fn resolve_flow(
    config: Value,
    generation: u32,
    revision: u32,
    include_mass_flows: bool,
    session: State<'_, Session>,
) -> Reply<Value> {
    session
        .current(generation)
        .await?
        .resolve_flow(config, revision, include_mass_flows)
        .await
}
#[tauri::command]
async fn apply_preview(generation: u32, revision: u32, session: State<'_, Session>) -> Reply<()> {
    let mut worker = session.current(generation).await?;
    let _permit = session.begin(&mut worker, Mutation::Apply)?;
    worker.apply_preview(revision)
}
#[tauri::command]
async fn preview(
    temporary: Option<bool>,
    config: Value,
    revision: u32,
    auto_grid: bool,
    generation: u32,
    session: State<'_, Session>,
) -> Reply<Value> {
    session
        .current(generation)
        .await?
        .preview_revision(config, auto_grid, revision, temporary.unwrap_or(false))
        .await
}
#[tauri::command]
async fn import_case(
    window: tauri::WebviewWindow,
    generation: u32,
    session: State<'_, Session>,
) -> Reply<Value> {
    let _dialog = session
        .dialog
        .try_lock()
        .map_err(|_| "请先关闭文件对话框")?;
    let Some(path) = save::choose(&window, false, save::SaveKind::CaseJson).await? else {
        return Ok(Value::Null);
    };
    let (config, file_sha256) = case_file::read(&path)?;
    let mut worker = session.current(generation).await?;
    let mut doc = worker.config_document(config, false).await?;
    worker.preview(doc["config"].clone(), false).await?;
    doc["label"] = json!(path.file_name().ok_or("文件名无效")?.to_string_lossy());
    doc["file_sha256"] = json!(file_sha256);
    Ok(doc)
}
#[tauri::command]
async fn export_case(
    window: tauri::WebviewWindow,
    generation: u32,
    revision: u32,
    config: Value,
    session: State<'_, Session>,
) -> Reply<Value> {
    let _dialog = session
        .dialog
        .try_lock()
        .map_err(|_| "请先关闭文件对话框")?;
    let Some(path) = save::choose(&window, true, save::SaveKind::CaseJson).await? else {
        return Ok(Value::Null);
    };
    let snapshot = session
        .current(generation)
        .await?
        .checked(revision, config)
        .await?;
    case_file::write(&path, &snapshot["config"])?;
    Ok(json!({"label":path.file_name().ok_or("文件名无效")?.to_string_lossy(),"revision":revision}))
}
#[tauri::command]
async fn describe(
    id: String,
    view_id: Option<String>,
    generation: u32,
    session: State<'_, Session>,
) -> Reply<Value> {
    session
        .current(generation)
        .await?
        .viewport(Some(view_id.unwrap_or_else(|| "workbench".into())))?
        .describe(&id)
        .await
}
#[tauri::command]
async fn describe_study_field(
    session: State<'_, Session>,
    generation: u32,
    view_id: String,
    request: Value,
) -> Reply<Value> {
    let w = session.current(generation).await?.viewport(Some(view_id))?;
    let reply = w.design_read("export_field_block", request).await?;
    w.finish_read(&session, reply)
}
#[tauri::command]
async fn describe_study_group(
    session: State<'_, Session>,
    generation: u32,
    view_id: String,
    request: Value,
) -> Reply<Value> {
    let w = session.current(generation).await?.viewport(Some(view_id))?;
    let reply = w.design_read("export_field_group", request).await?;
    w.finish_read(&session, reply)
}
#[tauri::command]
async fn study_cached_quality(
    session: State<'_, Session>,
    generation: u32,
    request: Value,
) -> Reply<Value> {
    let w = session.current(generation).await?;
    let reply = w.design_read("cached_quality", request).await?;
    w.finish_read(&session, reply)
}
async fn block_response(
    app: tauri::AppHandle,
    generation: u32,
    id: String,
    discard: bool,
    kind: engine::BlockKind,
) -> Reply<Response> {
    engine::consume_block(app, generation.into(), id, discard, kind)
        .await
        .map(Response::new)
}
#[tauri::command]
async fn fields(
    id: String,
    discard: bool,
    generation: u32,
    app: tauri::AppHandle,
) -> Reply<Response> {
    block_response(app, generation, id, discard, engine::BlockKind::Field).await
}
#[tauri::command]
async fn describe_group(
    view_id: Option<String>,
    id: String,
    result_id: String,
    group: block::Group,
    generation: u32,
    session: State<'_, Session>,
) -> Reply<Value> {
    session
        .current(generation)
        .await?
        .viewport(Some(view_id.unwrap_or_else(|| "workbench".into())))?
        .describe_group(&id, &result_id, group)
        .await
}
#[tauri::command]
async fn field_group(
    id: String,
    discard: bool,
    generation: u32,
    app: tauri::AppHandle,
) -> Reply<Response> {
    block_response(app, generation, id, discard, engine::BlockKind::Group).await
}
#[tauri::command]
async fn describe_mesh(
    view_id: Option<String>,
    request: engine::MeshRequest,
    phase: String,
    detail: String,
    generation: u32,
    session: State<'_, Session>,
) -> Reply<Value> {
    let mut w = session.current(generation).await?.viewport(view_id)?;
    let reply = w.describe_mesh(request, phase, detail).await?;
    w.finish_read(&session, reply)
}
#[tauri::command]
async fn mesh_bytes(
    id: String,
    discard: bool,
    generation: u32,
    app: tauri::AppHandle,
) -> Reply<Response> {
    block_response(app, generation, id, discard, engine::BlockKind::Mesh).await
}
#[tauri::command]
async fn compute_settings(
    generation: u32,
    request: Value,
    session: State<'_, Session>,
) -> Reply<Value> {
    let mut worker = session.current(generation).await?;
    let _permit = if request["action"] == "save" {
        Some(session.begin(&mut worker, Mutation::Settings)?)
    } else {
        None
    };
    worker.compute_settings(request).await
}
#[tauri::command]
async fn history_find(
    generation: u64,
    job_id: String,
    session: State<'_, Session>,
) -> Reply<Value> {
    let mut rows = history_batch(generation, vec![job_id.clone()], session).await?;
    Ok(rows.get_mut(job_id).map(Value::take).unwrap_or(Value::Null))
}
#[tauri::command]
async fn history_batch(
    generation: u64,
    job_ids: Vec<String>,
    session: State<'_, Session>,
) -> Reply<Value> {
    session
        .current(generation.try_into().map_err(|_| engine::OFFLINE)?)
        .await?
        .history_batch(job_ids)
        .await
}
#[tauri::command]
async fn history_list(
    generation: u32,
    session: State<'_, Session>,
    visibility: String,
    limit: Option<u32>,
    cursor: Option<String>,
) -> Reply<Value> {
    session
        .current(generation)
        .await?
        .history_list(visibility, limit, cursor)
        .await
}
#[tauri::command]
async fn history_open(
    generation: u32,
    session: State<'_, Session>,
    job_id: String,
    row_version: u64,
) -> Reply<Value> {
    session
        .current(generation)
        .await?
        .history_open(job_id, row_version)
        .await
}
#[tauri::command]
async fn history_resume_check(
    generation: u32,
    session: State<'_, Session>,
    job_id: String,
    row_version: u64,
) -> Reply<Value> {
    session
        .current(generation)
        .await?
        .history_resume_check(job_id, row_version)
        .await
}
#[tauri::command]
async fn history_resume(
    generation: u32,
    session: State<'_, Session>,
    job_id: String,
    row_version: u64,
) -> Reply<Value> {
    let mut worker = session.current(generation).await?;
    if !study::try_complete_deferred_recovery(&session, &mut worker).await? {
        return Err("工作区正在恢复记录，请稍后刷新状态。".into());
    }
    let _permit = session.begin(&mut worker, Mutation::Resume)?;
    session.update_prompt(generation, Some(engine::RUNNING_CLOSE));
    let result = worker.history_resume(job_id, row_version).await;
    if result.is_err() {
        worker.abandon();
    }
    session.update_prompt(generation, worker.close_prompt());
    result
}
#[tauri::command]
async fn history_parameters(
    generation: u32,
    session: State<'_, Session>,
    job_id: String,
    row_version: u64,
) -> Reply<Value> {
    session
        .current(generation)
        .await?
        .history_parameters(job_id, row_version)
        .await
}
#[tauri::command]
async fn history_copy(
    generation: u32,
    session: State<'_, Session>,
    job_id: String,
    row_version: u64,
) -> Reply<Value> {
    session
        .current(generation)
        .await?
        .history_copy(job_id, row_version)
        .await
}
#[tauri::command]
async fn history_set_hidden(
    generation: u32,
    session: State<'_, Session>,
    job_id: String,
    row_version: u64,
    hidden: bool,
) -> Reply<Value> {
    let mut worker = session.current(generation).await?;
    let _permit = session.begin(&mut worker, Mutation::History)?;
    worker.history_set_hidden(job_id, row_version, hidden).await
}
#[tauri::command]
async fn history_rebuild(generation: u32, session: State<'_, Session>) -> Reply<Value> {
    let mut worker = session.current(generation).await?;
    let _permit = session.begin(&mut worker, Mutation::History)?;
    worker.history_rebuild().await
}
#[tauri::command]
async fn show_files(
    job_id: Option<String>,
    generation: u32,
    session: State<'_, Session>,
) -> Reply<()> {
    session
        .current(generation)
        .await?
        .show_files(job_id.as_deref())
}
#[tauri::command(rename = "ntop_configure")]
async fn configure_notebook(
    app: tauri::AppHandle,
    window: tauri::WebviewWindow,
    generation: u32,
    request: Value,
) -> Reply<Value> {
    let session = app.state::<Session>();
    let mut worker = session.current(generation).await?;
    let Ok(_owner) = session.begin(&mut worker, Mutation::Notebook) else {
        return Ok(study::fail("busy"));
    };
    ntop_config::ntop_configure(app.clone(), window, generation, request).await
}
fn self_check() -> bool {
    paths().check
}
#[tauri::command]
async fn probe_transport() -> Reply<Response> {
    if !self_check() {
        return Err("仅用于传输测试".into());
    }
    let mut raw = Vec::with_capacity(24_000_000);
    for i in 0..3_000_000 {
        raw.extend_from_slice(&(i as f64).to_le_bytes());
    }
    Ok(Response::new(raw))
}
#[tauri::command]
fn record_check(app: tauri::AppHandle, report: Value) -> Reply<()> {
    if !self_check() {
        return Err("仅用于界面测试".into());
    }
    let mut report = report;
    report["workspace_id"] = json!(paths().id);
    report["workspace_mode"] = json!(paths().mode);
    std::fs::File::create_new(paths().v1.join("self-check.json"))
        .and_then(|mut f| std::io::Write::write_all(&mut f, report.to_string().as_bytes()))
        .map_err(|e| e.to_string())?;
    app.exit(if report["passed"] == true { 0 } else { 1 });
    Ok(())
}
fn main() {
    if let Err(e) = workspace::init() {
        workspace::fail(&e)
    }
    // The workspace lock protects recovery for both ordinary and streamed saves.
    save::reclaim_stream_intents();
    // Give the WebView its own profile even if the parent set a global override.
    std::env::remove_var("WEBVIEW2_USER_DATA_FOLDER");
    for (name, _) in std::env::vars_os() {
        let key = name.to_string_lossy().to_ascii_uppercase();
        if key.ends_with("_API_KEY")
            || key.starts_with("TM1_") && key.contains("KEY")
            || matches!(
                key.as_str(),
                "ALL_PROXY" | "HTTP_PROXY" | "HTTPS_PROXY" | "OPENAI_API_KEY" | "DEEPSEEK_API_KEY"
            )
            || (paths().mode != "test" && key == "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS")
        {
            std::env::remove_var(name)
        }
    }
    bench::init();
    let app = tauri::Builder::default()
        .manage(Session::default())
        .manage(harness::actor::HarnessActor::default())
        .invoke_handler(tauri::generate_handler![
            study::study,
            ntop_save::ntop_save,
            ntop_save::ntop_reveal,
            configure_notebook,
            ntop_build::ntop_check,
            ntop_build::ntop_build,
            ntop_build::ntop_recover,
            connect,
            harness::actor::report_threads,
            harness::actor::report_profiles,
            harness::actor::report_settings,
            harness::actor::fetch_models,
            harness::actor::report_send,
            harness::actor::report_compact,
            harness::actor::report_context_stats,
            harness::actor::report_memory_read,
            harness::actor::report_memory_save,
            harness::actor::report_memory_reveal,
            harness::actor::report_abort,
            harness::actor::report_approve,
            harness::actor::report_study_resolve,
            harness::actor::report_study_discard,
            harness::actor::report_study_approve,
            harness::actor::report_sweep_approve,
            harness::actor::report_sweep_stop,
            compute_settings,
            harness::actor::report_sweep_status,
            harness::actor::report_sweep_data,
            harness::actor::report_sweep_inspect,
            harness::actor::report_sweep_analyze,
            harness::actor::report_sweep_save,
            harness::actor::report_sweep_discard,
            harness::actor::report_edit,
            harness::actor::report_reconcile,
            harness::actor::report_facts,
            harness::actor::report_pick,
            harness::actor::report_compare,
            harness::actor::report_export_preview,
            harness::actor::report_export,
            harness::actor::report_verify,
            harness::actor::report_prepare_figure,
            harness::actor::report_publish_figure,
            harness::actor::report_read_figure,
            harness::actor::report_seal,
            bench_sample,
            bench_replay,
            bench::bench_monitor,
            bench::record_bench,
            simulate,
            import_case,
            export_case,
            result_export::export_metrics,
            result_export::export_png,
            preview,
            apply_preview,
            resolve_flow,
            describe,
            job,
            fields,
            describe_group,
            describe_study_field,
            describe_study_group,
            study_cached_quality,
            result_export::export_paraview,
            result_export::cancel_paraview,
            field_group,
            describe_mesh,
            mesh_bytes,
            history_list,
            history_find,
            history_batch,
            history_open,
            history_parameters,
            history_copy,
            history_resume_check,
            history_resume,
            history_set_hidden,
            history_rebuild,
            show_files,
            probe_transport,
            record_check
        ])
        .setup(|app| {
            let data = paths().v1.join("webview");

            let builder =
                WebviewWindowBuilder::new(app, "main", WebviewUrl::App("index.html".into()))
                    .initialization_script(format!("window.__TM1_WORKSPACE__='{}';", paths().id));
            let builder = if self_check() {
                builder
                    .visible(false)
                    .initialization_script("window.__TM1_SELF_CHECK__=true;")
            } else if bench::enabled() {
                builder.initialization_script("window.__TM1_BENCH__=true;")
            } else {
                builder
            };
            builder
                .title("TM1 Next  ·  桌面验证版")
                .inner_size(1300., 760.)
                .min_inner_size(940., 610.)
                .prevent_overflow()
                .center()
                .data_directory(data)
                .always_on_top(bench::enabled())
                .focused(bench::enabled())
                .build()?;
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("TM1 startup failed");
    app.run(|app, event| {
        let session = app.state::<Session>();
        match event {
            tauri::RunEvent::WindowEvent {
                event: tauri::WindowEvent::CloseRequested { api, .. },
                ..
            } => {
                // Freeze sweep point dispatch BEFORE prompting so no next point can fire in the gap.
                let (sweep_prompt, study, ticket) = {
                    let mut gate = session.sweep.recover_lock();
                    if gate.closing {
                        api.prevent_close();
                        return;
                    }
                    (gate.freeze_for_close(), gate.study.clone(), gate.owner.clone())
                };
                let prompt = study
                    .as_ref()
                    .map(|lease| if lease.can_cancel() { engine::RUNNING_CLOSE } else {
                        "研究任务正在收尾。关闭后请重新核对任务和导出结果，避免重复发布。确定关闭？"
                    })
                    .or(sweep_prompt)
                    .or_else(||ticket.as_ref().map(|_|engine::RUNNING_CLOSE))
                    .or_else(|| {
                        session.worker.try_lock().map_or_else(
                            |_| session.prompt_text(),
                            |slot| slot.as_ref().and_then(Worker::close_prompt).or_else(||session.prompt_text()),
                        )
                    });
                if let Some(text) = prompt.filter(|_| !self_check()) {
                    let message = format!("{text}\0").encode_utf16().collect::<Vec<_>>();
                    let owner = app
                        .get_webview_window("main")
                        .and_then(|w| w.hwnd().ok())
                        .map_or(std::ptr::null_mut(), |h| h.0);
                    if unsafe {
                        MessageBoxW(
                            owner,
                            message.as_ptr(),
                            windows_sys::w!("关闭工作台"),
                            MB_YESNO | MB_ICONWARNING | MB_DEFBUTTON2,
                        )
                    } != IDYES
                    {
                        session.sweep.recover_lock().unfreeze_after_cancel_close();
                        api.prevent_close();
                        return;
                    }
                }
                if let Some(lease) = study {
                    api.prevent_close();
                    study::close(app.clone(), lease);
                } else if let Some(ticket) = ticket {
                    api.prevent_close();
                    let app = app.clone();
                    tauri::async_runtime::spawn(async move {
                        let session = app.state::<Session>();
                        session.close_owner(ticket).await;
                        drop(session.publication.lock().await);
                        app.exit(0);
                    });
                }
            }
            tauri::RunEvent::Exit => {
                tauri::async_runtime::block_on(async {
                    drop(session.publication.lock().await);
                    session.stop(Duration::from_secs(12)).await;
                })
            }
            _ => {}
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;
    #[test]
    fn poisoned_gate_keeps_its_owner() {
        let gate = std::sync::Mutex::new(String::from("active"));
        let _ = std::panic::catch_unwind(|| {
            let _guard = gate.recover_lock();
            panic!("interrupted owner")
        });
        assert!(gate.is_poisoned());
        assert_eq!(*gate.recover_lock(), "active");
    }

    #[tokio::test]
    async fn busy_session_has_a_shutdown_deadline() {
        let session = Session::default();
        let lock = session.worker.lock().await;
        timeout(
            Duration::from_secs(4),
            session.stop(Duration::from_millis(10)),
        )
        .await
        .unwrap();
        drop(lock);
        assert!(session.current(1).await.is_err());
    }
    pub(crate) async fn terminal(worker: &mut Worker) -> Value {
        for _ in 0..450 {
            tokio::time::sleep(Duration::from_millis(200)).await;
            let s = worker.control("status", None).await.unwrap();
            if !matches!(s["state"].as_str(), Some("submitted" | "running")) {
                return s;
            }
        }
        panic!("worker did not finish")
    }
    async fn run_case(worker: &mut Worker, config: Value) -> Reply<Value> {
        let snapshot = worker.preview(config.clone(), false).await?;
        worker.set_validated(1, snapshot);
        worker.start_run(1, config).await
    }
    fn exchange_file(id: &str) -> std::path::PathBuf {
        assert!(block::token(id));
        std::fs::read_dir(paths().v1.join("exchange"))
            .unwrap()
            .map(|entry| entry.unwrap().path().join(format!("{id}.bin")))
            .find(|p| p.is_file())
            .unwrap()
    }
    async fn check_groups(service: &mut Worker, descriptor: &Value, temperature: &[u8]) {
        use block::Group::*;
        let job = descriptor["job_id"].as_str().unwrap();
        let result = descriptor["result_id"].as_str().unwrap();
        let end = descriptor["fields"][0]["offset_bytes"].as_u64().unwrap() as usize;
        assert!(service
            .describe_group("other", result, Speed)
            .await
            .is_err());
        let old = service.describe_group(job, result, Pressure).await.unwrap();
        let stale = old["resource_id"].as_str().unwrap();
        let previous = exchange_file(stale);
        assert!(service.describe_group(job, "wrong", Speed).await.is_err());
        assert!(previous.is_file());
        for group in [Pressure, Speed, VelocityA, VelocityB] {
            let d = service.describe_group(job, result, group).await.unwrap();
            let id = d["resource_id"].as_str().unwrap();
            let file = exchange_file(id);
            assert!(!previous.exists());
            assert!(service.consume_group(stale, false).await.is_err());
            assert!(service.consume(id, true).await.is_err());
            assert!(service.consume_mesh(id, true).await.is_err());
            assert_eq!(d["group"], json!(group));
            assert_eq!(d["edges"], descriptor["edges"]);
            assert_eq!(d["cell_shape"], descriptor["cell_shape"]);
            let raw = service.consume_group(id, false).await.unwrap();
            assert_eq!(d["byte_length"], raw.len());
            assert_eq!(&raw[..end], &temperature[..end]);
            assert!(!file.exists());
            assert!(service.consume_group(id, false).await.is_err());
        }
        for fault in ["discard", "truncated", "invalid"] {
            let d = service.describe_group(job, result, Speed).await.unwrap();
            let id = d["resource_id"].as_str().unwrap();
            let file = exchange_file(id);
            if fault == "discard" {
                assert!(service.consume_group(id, true).await.unwrap().is_empty());
            } else {
                let mut raw = std::fs::read(&file).unwrap();
                if fault == "truncated" {
                    raw.pop();
                } else {
                    raw[end..end + 8].copy_from_slice(&(-1f64).to_le_bytes());
                }
                std::fs::write(&file, raw).unwrap();
                assert!(service.consume_group(id, false).await.is_err());
            }
            assert!(!file.exists());
            assert!(service.consume_group(id, true).await.is_err());
        }
    }
    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    #[ignore = "requires a configured Python interpreter and published native libraries"]
    async fn cancelled_child_returns_to_the_same_draft() {
        let mut worker = Worker::start(&tree::Watch::default()).await.unwrap();
        let first = run_case(&mut worker, engine::fixture("air-2d"))
            .await
            .unwrap();
        let parent = first["id"].as_str().unwrap().to_owned();
        worker.control("pause", Some(parent.clone())).await.unwrap();
        assert_eq!(terminal(&mut worker).await["state"], "paused");
        for _ in 0..2 {
            let next = worker
                .control("resume", Some(parent.clone()))
                .await
                .unwrap();
            let child = next["id"].as_str().unwrap().to_owned();
            worker.control("cancel", Some(child.clone())).await.unwrap();
            for index in 0..200 {
                let status = worker.control("status", Some(child.clone())).await.unwrap();
                assert_eq!(status["id"], child);
                if status["state"] == "cancelled" {
                    assert_eq!(status["recovery"]["parent"]["id"], parent);
                    break;
                }
                assert!(index < 199, "{status}");
                tokio::time::sleep(Duration::from_millis(100)).await;
            }
            assert_eq!(worker.job_id().as_deref(), Some(parent.as_str()));
        }
        worker.control("detach", Some(parent)).await.unwrap();
        run_case(&mut worker, engine::fixture("air-2d"))
            .await
            .unwrap();
        assert_eq!(terminal(&mut worker).await["state"], "completed");
    }
    #[tokio::test]
    #[ignore = "requires a configured Python interpreter and published native libraries"]
    async fn real_engine() {
        let (mut service, probe) = Worker::start_probe(&tree::Watch::default()).await.unwrap();
        let settings = service
            .compute_settings(json!({"action":"read"}))
            .await
            .unwrap();
        let threads = service
            .compute_settings(json!({"action":"preview","cell_count":500000,"dimension":3}))
            .await
            .unwrap();
        assert_eq!(threads["mode"], settings["choice"]["mode"]);
        assert_eq!(threads["max_threads"], settings["max_threads"]);
        assert_eq!(threads["effective_threads"], settings["cpu_limit"]);
        for (i, [nx, ny, nz]) in [[121, 28, 1], [17, 17, 17], [132, 31, 1], [53, 24, 24]]
            .into_iter()
            .enumerate()
        {
            let id = service.cases[i]["id"].as_str().unwrap().to_owned();
            let fixed = engine::fixture(&id);
            let manual = service.preview(fixed.clone(), false).await.unwrap();
            assert_eq!(manual["grid"]["ports"].as_array().unwrap().len(), 4);
            assert_eq!(manual["config"], fixed);
            let auto = service.preview(fixed, true).await.unwrap();
            assert_eq!(auto["config"], service.cases[i]["config"]);
            assert_eq!(
                auto["grid"]["actual_shape"],
                if nz == 1 {
                    json!([nx, ny])
                } else {
                    json!([nx, ny, nz])
                }
            );
        }
        for auto in [false, true] {
            let mut invalid = engine::fixture("shanghai-2d");
            invalid["geometry"]["t_wall_mm"] = json!(3.5);
            assert!(service.preview(invalid, auto).await.is_err());
        }
        let air = engine::fixture("air-2d");
        assert!(service
            .resolve_flow(air.clone(), 1, true)
            .await
            .unwrap_err()
            .contains("物理深度"));
        assert!(service
            .resolve_flow(air, 2, false)
            .await
            .unwrap()
            .get("mass_flow_A_kg_s")
            .is_none());
        for dim in ["shanghai-2d", "shanghai-3d"] {
            let mut c = service.cases.iter().find(|t| t["id"] == dim).unwrap()["config"].clone();
            let flows = service.resolve_flow(c.clone(), 3, true).await.unwrap();
            assert_eq!(flows["revision"], 3);
            for (side, key, expected) in [
                ("fluid_A", "mass_flow_A_kg_s", 0.02276073333333331),
                ("fluid_B", "mass_flow_B_kg_s", 0.08647227809999918),
            ] {
                assert!((flows[key].as_f64().unwrap() - expected).abs() < 1e-14);
                c[side]["mass_flow_kg_s"] = flows[key].clone();
            }
            let back = service.resolve_flow(c, 4, false).await.unwrap();
            assert!((back["u_A_mps"].as_f64().unwrap() - 22.058558981502337).abs() < 1e-12);
        }
        for (id, topology, cell, wall, counts, diameters) in [
            (
                "air-2d",
                "Gyroid",
                6.,
                0.4,
                [[146, 34, 1], [145, 33, 1]],
                [0.0031264405388665224, 0.0031382250686184817],
            ),
            (
                "air-2d",
                "Diamond",
                6.,
                0.6,
                [[218, 50, 1], [219, 51, 1]],
                [0.002089541357861302, 0.0020748000000000003],
            ),
            (
                "air-3d",
                "Gyroid",
                7.,
                0.6,
                [[17, 17, 17], [17, 17, 17]],
                [0.0034387086805555554, 0.0034381638898333894],
            ),
        ] {
            let mut gas = engine::fixture(id);
            gas["geometry"]["tpms"] = json!(topology);
            gas["geometry"]["L_cell_mm"] = json!(cell);
            gas["geometry"]["t_wall_mm"] = json!(wall);
            gas["geometry"]["Lz_m"] = json!(0.03);
            gas["extrap"]["allow"] = json!(true);
            for (i, side) in ["fluid_A", "fluid_B"].into_iter().enumerate() {
                gas[side] = json!({"type":"sco2","T_in_K":([350.,320.][i]),"P_in_Pa":12e6,"u_mps":0.3,"mass_flow_kg_s":null});
            }
            for (a, b, index) in [("sco2", "sco2", 0), ("co2", "sco2", 1), ("sco2", "co2", 1)] {
                gas["fluid_A"]["type"] = json!(a);
                gas["fluid_B"]["type"] = json!(b);
                let doc = service.config_document(gas.clone(), true).await.unwrap();
                assert_eq!(doc["geometry_model"], ["tpms", "co2"][index]);
                assert_eq!(doc["D_h_m"], diameters[index]);
                let grid = &doc["config"]["solver"];
                assert_eq!(
                    json!([grid["Nx"], grid["Ny"], grid["Nz"]]),
                    json!(counts[index])
                );
                let snapshot = service.preview(gas.clone(), false).await.unwrap();
                let edit = service
                    .preview_revision(gas.clone(), false, 5, true)
                    .await
                    .unwrap();
                let flows = service
                    .resolve_flow(snapshot["config"].clone(), 5, true)
                    .await
                    .unwrap();
                assert!(flows["mass_flow_A_kg_s"].as_f64().unwrap() > 0.);
                assert_eq!(edit["flows"], flows);
                if id == "air-3d" && a == "sco2" {
                    run_case(&mut service, snapshot["config"].clone())
                        .await
                        .unwrap();
                    let done = terminal(&mut service).await;
                    assert_eq!(done["state"], "completed", "{done}");
                }
            }
        }
        let mut mass = engine::fixture("shanghai-2d");
        mass["fluid_B"]["mass_flow_kg_s"] = json!(0.025);
        mass["fluid_B"]["u_mps"] = json!(0.);
        let preview = service
            .preview_revision(mass.clone(), false, 7, true)
            .await
            .unwrap();
        assert_eq!(preview["config"], mass);
        assert!(preview["resolved"]["fluid_B"]["u_mps"].as_f64().unwrap() > 0.);
        assert_eq!(
            preview["flows"],
            service.resolve_flow(mass.clone(), 7, true).await.unwrap()
        );
        assert!(service.apply_preview(6).is_err());
        service.apply_preview(7).unwrap();
        assert!(service.checked(7, mass.clone()).await.is_ok());
        assert!(service.start_run(6, mass.clone()).await.is_err());
        mass["fluid_A"]["T_in_K"] = json!(411.);
        assert!(service.start_run(7, mass.clone()).await.is_err());
        mass["fluid_B"]["type"] = json!("sco2");
        assert!(service
            .start_run(7, mass)
            .await
            .unwrap_err()
            .contains("fluid_B.P_in_Pa"));
        // Shanghai Diamond high exceeds the former three-million-triangle cap.
        let mut config = engine::fixture("shanghai-3d");
        config["geometry"]["tpms"] = "Diamond".into();
        let high = service
            .describe_mesh(
                engine::MeshRequest::Config { config },
                "S".into(),
                "high".into(),
            )
            .await
            .unwrap();
        let high_id = high["resource_id"].as_str().unwrap();
        assert!((3_000_001..=4_000_000).contains(&high["triangle_count"].as_u64().unwrap()));
        let payload = service.consume_mesh(high_id, false).await.unwrap();
        assert_eq!(high["byte_length"], payload.len());
        drop(payload);
        let mut invalid = engine::fixture("air-2d");
        invalid["geometry"]["t_wall_mm"] = json!(7);
        assert!(service.start_run(1, invalid).await.is_err());
        let hold = probe.join("hold.mesh");
        std::fs::write(&hold, []).unwrap();
        let mut slow = service.clone();
        let mesh = tokio::spawn(async move {
            slow.describe_mesh(
                engine::MeshRequest::Config {
                    config: engine::fixture("air-3d"),
                },
                "S".into(),
                "low".into(),
            )
            .await
            .unwrap()
        });
        timeout(Duration::from_secs(15), async {
            while !probe.join("entered.mesh").exists() {
                assert!(!mesh.is_finished());
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
        })
        .await
        .unwrap();
        run_case(&mut service, engine::fixture("air-2d"))
            .await
            .unwrap();
        assert!(service
            .start_run(1, engine::fixture("air-3d"))
            .await
            .is_err());
        let mut a = service.clone();
        let mut b = service.clone();
        let mut c = service.clone();
        let mut d = service.clone();
        let mut status = service.clone();
        let job = service.job_id().unwrap();
        let (page, choice, grid, budget, snapshot, stop) =
            timeout(Duration::from_secs(20), async {
                tokio::join!(
                    a.history_list("visible".into(), Some(5), None),
                    b.compute_settings(json!({"action":"read"})),
                    c.preview(engine::fixture("air-2d"), false),
                    d.compute_settings(
                        json!({"action":"preview","cell_count":500000,"dimension":3})
                    ),
                    status.control("status", Some(job.clone())),
                    service.control("cancel", Some(job.clone()))
                )
            })
            .await
            .unwrap();
        assert!(page.unwrap()["items"].is_array());
        assert_eq!(choice.unwrap()["choice"], settings["choice"]);
        assert!(grid.unwrap()["grid"].is_object());
        assert_eq!(budget.unwrap()["mode"], threads["mode"]);
        assert_eq!(snapshot.unwrap()["id"], job);
        assert_eq!(stop.unwrap()["id"], job);
        assert!(!mesh.is_finished());
        std::fs::remove_file(hold).unwrap();
        let rid = mesh.await.unwrap();
        service
            .consume_mesh(rid["resource_id"].as_str().unwrap(), true)
            .await
            .unwrap();
        assert_eq!(terminal(&mut service).await["state"], "cancelled");
        for dir in [4, 5] {
            let mut z = engine::fixture("air-3d");
            z["bc_A"]["dir"] = json!(dir);
            let g = service.preview(z.clone(), false).await.unwrap();
            assert_eq!(
                g["grid"]["ports"][0]["face"],
                if dir == 4 { "z_min" } else { "z_max" }
            );
            run_case(&mut service, z).await.unwrap();
            let done = terminal(&mut service).await;
            assert_eq!(done["state"], "completed", "{done}");
        }
        let mut history = vec![];
        for dim in [3, 2] {
            run_case(
                &mut service,
                engine::fixture(if dim == 3 { "air-3d" } else { "air-2d" }),
            )
            .await
            .unwrap();
            if dim == 2 {
                service.control("pause", None).await.unwrap();
                let paused = terminal(&mut service).await;
                assert_eq!(paused["state"], "paused", "{paused}");
                service.control("resume", None).await.unwrap();
            }
            let s = terminal(&mut service).await;
            assert_eq!(s["state"], "completed", "{s}");
            assert!(service.describe("other").await.is_err());
            let id = s["id"].as_str().unwrap();
            let drop_me = service.describe(id).await.unwrap();
            service
                .consume(drop_me["descriptor"]["resource_id"].as_str().unwrap(), true)
                .await
                .unwrap();
            let meta = service.describe(id).await.unwrap();
            let descriptor = &meta["descriptor"];
            let rid = descriptor["resource_id"].as_str().unwrap();
            if dim == 3 {
                let preview = service
                    .describe_mesh(
                        engine::MeshRequest::Config {
                            config: engine::fixture("air-3d"),
                        },
                        "A".into(),
                        "low".into(),
                    )
                    .await
                    .unwrap();
                let previous = preview["resource_id"].as_str().unwrap();
                let mesh = service
                    .describe_mesh(
                        engine::MeshRequest::Result {
                            job_id: id.into(),
                            result_id: descriptor["result_id"].as_str().unwrap().into(),
                            field: "Ts".into(),
                        },
                        "S".into(),
                        "low".into(),
                    )
                    .await
                    .unwrap();
                let mesh_id = mesh["resource_id"].as_str().unwrap();
                assert!(service.consume_mesh(previous, false).await.is_err());
                assert!(service.consume_mesh(rid, true).await.is_err());
                assert!(service.consume(mesh_id, true).await.is_err());
                let payload = service.consume_mesh(mesh_id, false).await.unwrap();
                assert_eq!(mesh["byte_length"], payload.len());
                assert!(service.consume_mesh(mesh_id, false).await.is_err());
            }
            assert!(service.consume("../x", false).await.is_err());
            let bytes = service.consume(rid, false).await.unwrap();
            assert_eq!(descriptor["byte_length"], bytes.len());
            assert!(service.consume(rid, false).await.is_err());
            assert_eq!(descriptor["dimension"], dim);
            check_groups(&mut service, descriptor, &bytes).await;
            let mut bad = descriptor.clone();
            bad["fields"][1]["offset_bytes"] = json!(0);
            assert!(
                block::Layout::check(&bad, id, descriptor["result_id"].as_str().unwrap()).is_err()
            );
            assert_eq!(
                meta["metrics"]["Q"]["unit"],
                if dim == 2 { "W/m" } else { "W" }
            );
            history.push((id.to_owned(), meta.clone(), bytes));
            println!(
                "{dim}D {} {} {}",
                meta["metrics"]["Q"], meta["status"], descriptor["result_id"]
            );
        }
        let (id, first, bytes) = &history[0];
        let page = service
            .history_list("visible".into(), Some(100), None)
            .await
            .unwrap();
        let row = page["items"]
            .as_array()
            .unwrap()
            .iter()
            .find(|r| r["job_id"] == *id)
            .unwrap();
        let version = row["row_version"].as_u64().unwrap();
        let batch = service
            .history_batch(vec![id.clone(), id.clone(), workspace::uuid().unwrap()])
            .await
            .unwrap();
        assert_eq!(batch.as_object().unwrap().len(), 1);
        assert_eq!(&batch[id], row);
        let validated = service.preview_slot(false);
        let trial = service.preview_slot(true);
        let candidate = service.history_copy(id.clone(), version).await.unwrap();
        assert_eq!(candidate["gridChanged"], false);
        assert_eq!(candidate["flowChanged"], false);
        let opened = service.history_open(id.clone(), version).await.unwrap();
        assert_eq!(opened["config"], candidate["config"]);
        assert_eq!(opened["inlets_k"], first["inletsK"]);
        assert!(opened.get("session_id").is_none() && opened.get("output_dir").is_none());
        assert_eq!(service.preview_slot(false), validated);
        assert_eq!(service.preview_slot(true), trial);
        let restored = service.describe(id).await.unwrap();
        assert_eq!(restored["metrics"], first["metrics"]);
        let resource = restored["descriptor"]["resource_id"].as_str().unwrap();
        assert_eq!(&service.consume(resource, false).await.unwrap(), bytes);
        let export = service
            .paraview_history(
                id,
                version,
                first["descriptor"]["result_id"].as_str().unwrap(),
            )
            .await
            .unwrap();
        result_export::verify_staged_volume(&service, export).await;
        let mesh = service
            .describe_mesh(
                engine::MeshRequest::Result {
                    job_id: id.clone(),
                    result_id: first["descriptor"]["result_id"].as_str().unwrap().into(),
                    field: "Ts".into(),
                },
                "S".into(),
                "low".into(),
            )
            .await
            .unwrap();
        service
            .consume_mesh(mesh["resource_id"].as_str().unwrap(), false)
            .await
            .unwrap();
        let hidden = service
            .history_set_hidden(id.clone(), version, true)
            .await
            .unwrap();
        let batch = service.history_batch(vec![id.clone()]).await.unwrap();
        assert_eq!(batch[id]["hidden"], true);
        assert_eq!(batch[id]["row_version"], hidden["row_version"]);
        assert!(service.describe(id).await.is_err());
        assert!(service.history_open(id.clone(), version).await.is_err());
        assert!(service
            .history_parameters(id.clone(), version)
            .await
            .is_err());
        service
            .history_set_hidden(id.clone(), hidden["row_version"].as_u64().unwrap(), false)
            .await
            .unwrap();
        harness::actor::tests::real_report(service).await;

        // V5-D1-01 real-worker check: holding a block read handle across shutdown preserves
        // session.lock so the next generation reclaims both the payload and session dir cleanly.
        let watch = tree::Watch::default();
        let mut w1 = Worker::start(&watch).await.unwrap();
        let mesh = w1
            .describe_mesh(
                engine::MeshRequest::Config {
                    config: engine::fixture("air-3d"),
                },
                "S".into(),
                "low".into(),
            )
            .await
            .unwrap();
        let rid = mesh["resource_id"].as_str().unwrap();
        let bin_path = exchange_file(rid);
        let session_dir = bin_path.parent().unwrap().to_path_buf();
        {
            use std::os::windows::fs::OpenOptionsExt;
            use windows_sys::Win32::Storage::FileSystem::FILE_SHARE_READ;
            let _held = std::fs::OpenOptions::new()
                .read(true)
                .share_mode(FILE_SHARE_READ)
                .open(&bin_path)
                .unwrap();
            w1.shutdown().await;
            assert!(bin_path.is_file());
            assert!(session_dir.join("session.lock").is_file());
        }
        let mut w2 = Worker::start(&watch).await.unwrap();
        assert!(
            !session_dir.exists(),
            "next worker launch must reclaim held session dir"
        );
        let mesh2 = w2
            .describe_mesh(
                engine::MeshRequest::Config {
                    config: engine::fixture("air-3d"),
                },
                "S".into(),
                "low".into(),
            )
            .await
            .unwrap();
        let raw2 = w2
            .consume_mesh(mesh2["resource_id"].as_str().unwrap(), false)
            .await
            .unwrap();
        assert_eq!(raw2.len() as u64, mesh2["byte_length"].as_u64().unwrap());
        w2.shutdown().await;
        assert!(!std::fs::read_dir(paths().v1.join("exchange"))
            .unwrap()
            .any(|_| true));
    }
}
