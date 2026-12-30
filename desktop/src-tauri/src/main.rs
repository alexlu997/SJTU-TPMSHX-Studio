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
use serde_json::{json, Value};
use tauri::{ipc::Response, Manager, State, WebviewUrl, WebviewWindowBuilder};
use tokio::sync::Mutex;
use workspace::paths;

use std::time::Duration;
use tokio::{
    sync::{MappedMutexGuard, MutexGuard},
    time::timeout,
};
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
    dialog: Mutex<()>,
    publication: Mutex<()>,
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
impl Session {
    fn reserve_run(&self, generation: u32, prompt: &'static str) -> Reply<()> {
        let gate = self.sweep.recover_lock();
        if gate.occupied() {
            return Err("已有计算、研究或导出正在进行，或工作台正在关闭".into());
        }
        self.set_prompt(generation, Some(prompt));
        Ok(())
    }
    fn set_prompt(&self, generation: u32, text: Option<&'static str>) {
        let mut guard = self.prompt.recover_lock();
        let active = self
            .active_generation
            .load(std::sync::atomic::Ordering::Acquire);
        if generation == 0 || active == 0 || active == generation {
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
    async fn current(&self, generation: u32) -> Reply<MappedMutexGuard<'_, Worker>> {
        let guard = self.worker.lock().await;
        MutexGuard::try_map(guard, |slot| {
            slot.as_mut()
                .and_then(|w| (w.generation == generation && w.alive()).then_some(w))
        })
        .map_err(|_| engine::OFFLINE.into())
    }
    async fn stop(&self, grace: Duration) {
        let result = timeout(grace, async {
            let mut guard = self.worker.lock().await;
            if let Some(mut worker) = guard.take() {
                worker.shutdown().await;
            } else if let Ok(pin) = block::Pinned::new(paths().v1.join("exchange")) {
                pin.reclaim()
            }
        })
        .await;
        if result.is_err() {
            self.watch.stop();
            let _ = timeout(Duration::from_secs(2), async {
                let mut guard = self.worker.lock().await;
                drop(guard.take());
                if let Ok(pin) = block::Pinned::new(paths().v1.join("exchange")) {
                    pin.reclaim()
                }
            })
            .await;
        }
        self.set_prompt(0, None);
    }
    async fn force_terminate_generation(&self, generation: u32) {
        use std::sync::atomic::Ordering;
        let done = timeout(Duration::from_secs(1), async {
            let mut slot = self.worker.lock().await;
            if slot.as_ref().is_some_and(|w| w.generation == generation) {
                if let Some(mut worker) = slot.take() {
                    worker.shutdown().await;
                }
                let _ = self.active_generation.compare_exchange(
                    generation,
                    0,
                    Ordering::AcqRel,
                    Ordering::Acquire,
                );
                self.clear_prompt_generation(generation);
            }
        })
        .await;
        if done.is_err() {
            // Atomically check generation AND take the pinned Tree inside the single Watch lock,
            // so even if a newer generation rebinds concurrently we never terminate its tree.
            let _ = self.watch.stop_generation(generation);
            let _ = timeout(Duration::from_secs(2), async {
                let mut slot = self.worker.lock().await;
                if slot.as_ref().is_some_and(|w| w.generation == generation) {
                    drop(slot.take());
                }
            })
            .await;
            // Always clean up generation-matched metadata even if the worker's last Arc<Tree>
            // was already dropped when shutdown() timed out.
            let _ = self.active_generation.compare_exchange(
                generation,
                0,
                Ordering::AcqRel,
                Ordering::Acquire,
            );
            self.clear_prompt_generation(generation);
        }
    }
}
// Check idle Workers even if WebView2 throttles background timers. An in-flight RPC handles EOF itself.
async fn monitor(app: tauri::AppHandle, generation: u32) {
    loop {
        tokio::time::sleep(Duration::from_millis(250)).await;
        let session = app.state::<Session>();
        let Ok(mut slot) = session.worker.try_lock() else {
            continue;
        };
        let Some(w) = slot.as_mut() else { return };
        if w.generation != generation {
            return;
        }
        if !w.alive() {
            if !session
                .sweep
                .recover_lock()
                .study
                .as_ref()
                .is_some_and(|s| s.generation == generation)
            {
                slot.take();
            }
            let _ = session.active_generation.compare_exchange(
                generation,
                0,
                std::sync::atomic::Ordering::AcqRel,
                std::sync::atomic::Ordering::Acquire,
            );
            drop(slot);
            if let Some(window) = app.get_webview_window("main") {
                let _ = window.eval(format!(
                    "window.dispatchEvent(new CustomEvent('tm1-exited',{{detail:{generation}}}))"
                ));
            }
            return;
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
    let mut service = session.worker.lock().await;
    if !service.as_mut().is_some_and(Worker::alive) {
        if session.sweep.recover_lock().closing {
            return Err("工作台正在关闭。".into());
        }
        if let Some(old) = service.as_mut() {
            old.confirm_exit().await?;
        }
        service.take();
        session
            .active_generation
            .store(0, std::sync::atomic::Ordering::Release);
        session.set_prompt(0, None);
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
            session
                .active_generation
                .store(worker.generation, std::sync::atomic::Ordering::Release);
        }
        tauri::async_runtime::spawn(monitor(app, worker.generation));
        *service = Some(worker);
    }
    let worker = service.as_ref().ok_or(engine::OFFLINE)?;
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
    session.reserve_run(generation, engine::RUNNING_CLOSE)?;
    let result = worker.start_run_from(revision, config, source).await;
    session.set_prompt(generation, worker.close_prompt());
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
    if action == "resume" {
        if !study::try_complete_deferred_recovery(&session, &mut worker).await? {
            return Err("工作区正在恢复记录，请稍后刷新状态。".into());
        }
        session.reserve_run(generation, engine::RUNNING_CLOSE)?;
    }
    let result = worker.control(&action, expected_job_id).await;
    session.set_prompt(generation, worker.close_prompt());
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
    if session.sweep.recover_lock().occupied() {
        return Err("请等待当前任务完成".into());
    }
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
async fn describe(id: String, generation: u32, session: State<'_, Session>) -> Reply<Value> {
    session.current(generation).await?.describe(&id).await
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
    id: String,
    result_id: String,
    group: block::Group,
    generation: u32,
    session: State<'_, Session>,
) -> Reply<Value> {
    session
        .current(generation)
        .await?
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
    request: engine::MeshRequest,
    phase: String,
    detail: String,
    generation: u32,
    session: State<'_, Session>,
) -> Reply<Value> {
    session
        .current(generation)
        .await?
        .describe_mesh(request, phase, detail)
        .await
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
    if request["action"] == "save" && session.sweep.recover_lock().occupied() {
        return Err("任务期间不能更改计算设置".into());
    }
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
    session.reserve_run(generation, engine::RUNNING_CLOSE)?;
    let result = worker.history_resume(job_id, row_version).await;
    session.set_prompt(generation, worker.close_prompt());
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
    session
        .current(generation)
        .await?
        .history_set_hidden(job_id, row_version, hidden)
        .await
}
#[tauri::command]
async fn history_rebuild(generation: u32, session: State<'_, Session>) -> Reply<Value> {
    session.current(generation).await?.history_rebuild().await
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
            ntop_config::ntop_configure,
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
                let (sweep_prompt, study) = {
                    let mut gate = session.sweep.recover_lock();
                    if gate.closing && gate.study.is_some() {
                        api.prevent_close();
                        return;
                    }
                    (gate.freeze_for_close(), gate.study.clone())
                };
                let prompt = study
                    .as_ref()
                    .map(|lease| if lease.can_cancel() { engine::RUNNING_CLOSE } else {
                        "研究任务正在收尾。关闭后请重新核对任务和导出结果，避免重复发布。确定关闭？"
                    })
                    .or(sweep_prompt)
                    .or_else(|| {
                        session.worker.try_lock().map_or_else(
                            |_| session.prompt_text(),
                            |slot| slot.as_ref().and_then(Worker::close_prompt),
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
                        api.prevent_close()
                    } else if let Some(lease) = study {
                        api.prevent_close();
                        study::close(app.clone(), lease);
                    } else if sweep_prompt.is_some() {
                        session.sweep.recover_lock().request_stop(None);
                    }
                } else if sweep_prompt.is_some() {
                    session.sweep.recover_lock().request_stop(None);
                }
            }
            tauri::RunEvent::Exit => {
                tauri::async_runtime::block_on(session.stop(Duration::from_secs(9)))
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
        worker.validated = Some((1, snapshot));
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
            assert_eq!(worker.job_id(), Some(parent.as_str()));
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
        let mut service = Worker::start(&tree::Watch::default()).await.unwrap();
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
        run_case(&mut service, engine::fixture("air-2d"))
            .await
            .unwrap();
        assert!(service
            .start_run(1, engine::fixture("air-3d"))
            .await
            .is_err());
        service.control("cancel", None).await.unwrap();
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
        let validated = service.validated.clone();
        let trial = service.trial.clone();
        let candidate = service.history_copy(id.clone(), version).await.unwrap();
        assert_eq!(candidate["gridChanged"], false);
        assert_eq!(candidate["flowChanged"], false);
        let opened = service.history_open(id.clone(), version).await.unwrap();
        assert_eq!(opened["config"], candidate["config"]);
        assert_eq!(opened["inlets_k"], first["inletsK"]);
        assert!(opened.get("session_id").is_none() && opened.get("output_dir").is_none());
        assert_eq!(service.validated, validated);
        assert_eq!(service.trial, trial);
        let restored = service.describe(id).await.unwrap();
        assert_eq!(restored["metrics"], first["metrics"]);
        let resource = restored["descriptor"]["resource_id"].as_str().unwrap();
        assert_eq!(&service.consume(resource, false).await.unwrap(), bytes);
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
    }
}
