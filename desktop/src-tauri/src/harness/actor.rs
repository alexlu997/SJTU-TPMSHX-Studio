use super::{
    journal,
    profile::{Config, Profiles},
    transport, vault,
};
use crate::{engine::Reply, workspace::paths, Session};
use serde::Deserialize;
use serde_json::{json, Value};
use tauri::State;
use tokio::sync::Mutex;

#[derive(Default)]
pub struct HarnessActor {
    threads: Mutex<()>,
    profiles: Mutex<()>,
}
#[derive(Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub enum ThreadAction {
    List,
    Create,
    Open {
        id: String,
        hash: String,
    },
    Visibility {
        id: String,
        hash: String,
        hidden: bool,
    },
    Clear {
        id: String,
        hash: String,
    },
}
#[tauri::command]
pub async fn report_threads(
    action: ThreadAction,
    generation: u32,
    session: State<'_, Session>,
    actor: State<'_, HarnessActor>,
) -> Reply<Value> {
    let _guard = actor.threads.lock().await;
    let root = paths().v1.join("threads");
    let mut worker = session.current(generation).await?;
    let row = match action {
        ThreadAction::List => return worker.thread_list().await,
        ThreadAction::Create => journal::create(&root)?,
        ThreadAction::Open { id, hash } => journal::access(&root, &id, &hash, None)?,
        ThreadAction::Visibility { id, hash, hidden } => {
            journal::access(&root, &id, &hash, Some(hidden))?
        }
        ThreadAction::Clear { id, hash } => {
            drop(worker);
            tauri::async_runtime::spawn_blocking(move || journal::clear(&root, &id, &hash))
                .await
                .map_err(|_| super::IO)??;
            return Ok(Value::Null);
        }
    };
    Ok(json!(row))
}

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Setting {
    Read,
    Save,
    Record,
    Remove,
}
#[tauri::command]
pub async fn report_profiles(
    window: tauri::WebviewWindow,
    action: Setting,
    config: Option<Config>,
    session: State<'_, Session>,
    actor: State<'_, HarnessActor>,
) -> Reply<Value> {
    let _guard = actor
        .profiles
        .try_lock()
        .map_err(|_| "模型设置正在使用中")?;
    let _dialog = session
        .dialog
        .try_lock()
        .map_err(|_| "请先关闭当前对话框")?;
    let root = &paths().v1;
    let mut profiles = Profiles::load(root)?;
    if !matches!(action, Setting::Read) {
        let config = config.ok_or("缺少模型设置")?.normalize()?;
        let key = if matches!(action, Setting::Record) {
            let owner = window.hwnd().map_err(|_| "无法取得窗口")?.0 as isize;
            let target = config.base.clone();
            let Some(key) =
                tauri::async_runtime::spawn_blocking(move || vault::prompt(owner, &target))
                    .await
                    .map_err(|_| super::IO)??
            else {
                return Ok(Value::Null);
            };
            Some(key)
        } else {
            None
        };
        tauri::async_runtime::spawn_blocking(move || {
            profiles.update(root, config, key, matches!(action, Setting::Remove))
        })
        .await
        .map_err(|_| super::IO)??;
    }
    Ok(json!({"profiles":Profiles::load(root)?.view(root)?,"transport":transport::counts()}))
}
