use super::{
    journal,
    profile::{Config, Settings},
    transport, vault,
};
use crate::{engine::Reply, workspace::paths, Session};
use serde::Deserialize;
use serde_json::{json, Value};
use tauri::State;
use tokio::sync::{Mutex, MutexGuard};

#[derive(Default)]
pub struct HarnessActor {
    foreground: Mutex<()>,
    threads: Mutex<Gate>,
    asset_reads: tokio::sync::RwLock<()>,
    pending_figure: Mutex<Option<PendingFigure>>,
    current: std::sync::Mutex<Option<(String, Abort)>>,
    profiles: Mutex<()>,
    picked: Mutex<Option<(String, String, u32, Vec<Reference>)>>,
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
    let (_slot, mut gate) = actor.command().await?;
    let root = paths().v1.join("threads");
    let mut worker = session.current(generation).await?;
    let row = match action {
        ThreadAction::List => return worker.thread_list().await,
        ThreadAction::Create => journal::create(&root)?,
        ThreadAction::Open { id, hash } => journal::access(&root, &id, &hash, None)?,
        ThreadAction::Visibility { id, hash, hidden } => {
            actor.pending_figure.lock().await.take();
            gate.forget(&id);
            journal::access(&root, &id, &hash, Some(hidden))?
        }
        ThreadAction::Clear { id, hash } => {
            actor.pending_figure.lock().await.take();
            gate.forget(&id);
            drop(worker);
            let _readers = actor.asset_reads.write().await;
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
    if !matches!(action, Setting::Read) && actor.current.lock().unwrap().is_some() {
        return Err(BUSY.into());
    }
    let mut profiles = Settings::load(root)?;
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
            profiles.legacy_update(root, config, key, matches!(action, Setting::Remove))
        })
        .await
        .map_err(|_| super::IO)??;
    }
    Ok(json!({"profiles":Settings::load(root)?.legacy_view(root)?,"transport":transport::counts()}))
}

use super::{
    claims::Claims,
    context, document,
    events::Kind,
    facts,
    facts::Reference,
    journal::Summary,
    policy::{self, Gate},
    profile::{Entry, Service},
    proposal::Change,
    provider, submission,
    tools::{self, Outcome},
    transport::{Abort, Transport},
};
use std::{path::Path, sync::Arc};
use tauri::Emitter;

#[cfg(test)]
#[path = "tests.rs"]
pub(crate) mod tests;
const BUSY: &str = "另一项报告操作尚未结束";
#[derive(Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub enum SettingsAction {
    Read,
    NewId,
    Save { service: Service, delete_key: bool },
    Remove { provider_id: String },
}
#[tauri::command]
pub async fn report_settings(
    actor: State<'_, HarnessActor>,
    action: SettingsAction,
    key: Option<vault::Secret>,
) -> Reply<Value> {
    let _guard = actor.profiles.try_lock().map_err(|_| BUSY)?;
    if !matches!(action, SettingsAction::Read | SettingsAction::NewId)
        && actor.current.lock().unwrap().is_some()
    {
        return Err(BUSY.into());
    }
    let root = &paths().v1;
    tauri::async_runtime::spawn_blocking(move || {
        let mut state = Settings::load(root)?;
        match action {
            SettingsAction::Read => {}
            SettingsAction::NewId => return Ok(json!(crate::workspace::uuid()?)),
            SettingsAction::Remove { provider_id } => state.remove(root, &provider_id)?,
            SettingsAction::Save {
                service,
                delete_key,
            } => state.update(root, service, key, delete_key)?,
        }
        state.view(root)
    })
    .await
    .map_err(|_| super::IO)?
}
struct Slot<'a>(&'a HarnessActor, Abort);
impl Drop for Slot<'_> {
    fn drop(&mut self) {
        self.1.cancel();
        self.0.current.lock().unwrap().take();
    }
}
impl HarnessActor {
    // Wait for a snapshot read. Reject a second user command before it can queue.
    async fn command(&self) -> Reply<(MutexGuard<'_, ()>, MutexGuard<'_, Gate>)> {
        let slot = self.foreground.try_lock().map_err(|_| BUSY)?;
        Ok((slot, self.threads.lock().await))
    }

    fn begin(&self, id: String) -> Reply<Slot<'_>> {
        if !super::valid_id(&id) {
            return Err("请求编号无效".into());
        }
        let mut current = self.current.lock().unwrap();
        if current.is_some() {
            return Err(BUSY.into());
        }
        let abort = Abort::new();
        *current = Some((id, abort.clone()));
        Ok(Slot(self, abort))
    }
    async fn credentials(&self, id: &str) -> Reply<(Entry, vault::Secret)> {
        let _guard = self.profiles.try_lock().map_err(|_| BUSY)?;
        let root = &paths().v1;
        let state = Settings::load(root)?;
        let entry = state.find(id)?.clone();
        let key = entry.unlock(root)?;
        Ok((entry, key))
    }
}
#[tauri::command]
pub fn report_abort(request_id: String, actor: State<'_, HarnessActor>) -> bool {
    if let Some((id, abort)) = &*actor.current.lock().unwrap() {
        if *id == request_id {
            abort.cancel();
            return true;
        }
    }
    false
}
#[tauri::command]
pub async fn fetch_models(
    provider_id: String,
    request_id: String,
    actor: State<'_, HarnessActor>,
) -> Reply<Vec<String>> {
    let slot = actor.begin(request_id)?;
    let (entry, key) = actor.credentials(&provider_id).await?;
    let abort = slot.1.clone();
    tauri::async_runtime::spawn_blocking(move || {
        provider::models(&*transport::select()?, &entry.service, &key, &abort)
    })
    .await
    .map_err(|_| super::IO)?
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Message {
    id: String,
    hash: String,
    request_id: String,
    provider_id: String,
    text: String,
    #[serde(default)]
    references: Vec<Reference>,
    #[serde(default)]
    direct: bool,
}
fn current(root: &Path, id: &str, hash: &str) -> Reply<Summary> {
    let row = journal::access(root, id, hash, None)?;
    if row.hidden {
        return Err("请先恢复报告".into());
    }
    Ok(row)
}
type Delta = Arc<dyn Fn(&str) + Send + Sync>;
struct Turn<'a> {
    session: &'a Session,
    generation: u32,
    root: &'a Path,
    entry: Entry,
    key: Arc<vault::Secret>,
    abort: Abort,
    net: Arc<dyn Transport>,
    emit: Delta,
}
impl Turn<'_> {
    async fn run(&self, row: &mut Summary, gate: &mut Gate, msg: &Message) -> Reply<Value> {
        if self.entry.service.model.is_empty() {
            return Err("请先选择模型".into());
        }
        context::input(&msg.text)?;
        if msg.references.len() > 8
            || msg.references.iter().enumerate().any(|(i, r)| {
                !r.valid() || msg.references[..i].iter().any(|p| p.number == r.number)
            })
            || self.key.contains_in(msg.text.as_bytes())
        {
            return Err("消息或引用无效".into());
        }
        let prior = gate.peek(row, self.generation).cloned();
        gate.forget(&row.id);
        if !row.events.iter().any(|e| e.kind == Kind::Title) {
            let title: String = msg
                .text
                .split_whitespace()
                .collect::<Vec<_>>()
                .join(" ")
                .chars()
                .take(36)
                .collect();
            journal::record(self.root, row, Kind::Title, json!({"text":title}))?;
        }
        journal::record(
            self.root,
            row,
            Kind::User,
            json!({"text":msg.text,"references":msg.references}),
        )?;
        let mut input = context::convert(context::transform(row)?, &msg.references);
        if let Some(p) = &prior {
            input.insert(1,json!({"role":"system","content":format!("上次提案哈希 {}。再次提交仍须用户确认。",p.proposal_hash)}));
        }
        let mut claims = Claims::default();
        for _ in 0..policy::MAX_ROUNDS {
            self.abort.check()?;
            let (net, key, abort, service, emit) = (
                self.net.clone(),
                self.key.clone(),
                self.abort.clone(),
                self.entry.service.clone(),
                self.emit.clone(),
            );
            let (reply, returned) = tauri::async_runtime::spawn_blocking(move || {
                let result =
                    provider::turn(&*net, &service, &key, &abort, &input, &mut |s| emit(s));
                (result, input)
            })
            .await
            .map_err(|_| super::IO)?;
            input = returned;
            let answer = reply?;
            self.abort.check()?;
            let mut w = self.session.current(self.generation).await?;
            if !answer.text.is_empty() {
                journal::record(self.root, row, Kind::Assistant, claims.parse(&answer.text))?;
            }
            let Some(call) = &answer.call else {
                return Ok(json!({"hash":row.hash,"text":answer.text}));
            };
            let outcome =
                tools::execute(&mut w, call, &msg.text, &msg.references, prior.as_ref()).await?;
            drop(w);
            self.abort.check()?;
            journal::record(self.root, row, Kind::Tool, json!({"name":call.name}))?;
            let proposal = match outcome {
                Outcome::Evidence(refs) => {
                    let runs = document::read(self.session, self.generation, &refs).await?;
                    self.abort.check()?;
                    let mut out: Vec<_> = runs.iter().map(facts::projection).collect();
                    if call.name == "explain_diagnostics" {
                        out[0]["diagnostic_count"] =
                            json!(runs[0]["diagnostics"].as_array().map(Vec::len));
                    }
                    let set = document::record(self.root, row, runs, &call.name)?;
                    for (i, r) in out.iter_mut().enumerate() {
                        r["alias"] = json!(claims.grant(&set, i));
                    }
                    let result = if out.len() == 1 {
                        out.remove(0)
                    } else {
                        let mut diff = set["comparison"].clone();
                        diff["runs"] = json!(out);
                        diff
                    };
                    answer.follow(&mut input, &self.entry.service, &result)?;
                    continue;
                }
                Outcome::Read(result) => {
                    answer.follow(&mut input, &self.entry.service, &result)?;
                    continue;
                }
                Outcome::Card(p) => p,
                Outcome::Submit => prior.clone().ok_or(policy::DENIED)?,
            };
            // Do not carry private model state across a human decision or a solve.
            drop(input);
            drop(answer);
            let auto = msg.direct && prior.is_none() && policy::automatic(&proposal);
            let view = offer(self.root, row, gate, self.generation, proposal)?;
            if !auto {
                return Ok(view);
            }
            self.abort.check()?;
            let intent = gate.consume(
                row,
                self.generation,
                view["proposal"]["proposal_hash"]
                    .as_str()
                    .ok_or(super::IO)?,
                view["token"].as_str().ok_or(super::IO)?,
                true,
            )?;
            return submission::submit(
                self.session,
                self.generation,
                self.root,
                row,
                intent,
                Some(&self.abort),
            )
            .await;
        }
        Err("本轮工具调用已达上限".into())
    }
}
fn offer(
    root: &Path,
    row: &mut Summary,
    gate: &mut Gate,
    generation: u32,
    card: super::proposal::Proposal,
) -> Reply<Value> {
    journal::record(root, row, Kind::Proposal, json!(card))?;
    gate.offer(row, generation, card)
}

#[tauri::command]
pub async fn report_send(
    window: tauri::WebviewWindow,
    session: State<'_, Session>,
    actor: State<'_, HarnessActor>,
    generation: u32,
    message: Message,
) -> Reply<Value> {
    let (_slot, mut gate) = actor.command().await?;
    let slot = actor.begin(message.request_id.clone())?;
    drop(session.current(generation).await?);
    let (entry, key) = actor.credentials(&message.provider_id).await?;
    let root = paths().v1.join("threads");
    let mut row = current(&root, &message.id, &message.hash)?;
    let id = message.request_id.clone();
    let turn = Turn {
        session: &session,
        generation,
        root: &root,
        entry,
        key: Arc::new(key),
        abort: slot.1.clone(),
        net: transport::select()?,
        emit: Arc::new(move |text| {
            let _ = window.emit(
                "report-delta",
                json!({"request_id":id,"text":text,"verified":false}),
            );
        }),
    };
    let reply = turn.run(&mut row, &mut gate, &message).await;
    if let Err(e) = &reply {
        let kind = if e == transport::CANCEL {
            Kind::Cancelled
        } else {
            Kind::Error
        };
        if row.hash != message.hash {
            let _ = journal::record(
                &root,
                &mut row,
                kind,
                json!({"message":if kind==Kind::Cancelled{"生成已停止"}else{"本次操作未完成，请核对记录"}}),
            );
        }
    }
    reply
}
#[tauri::command]
pub async fn report_edit(
    session: State<'_, Session>,
    actor: State<'_, HarnessActor>,
    generation: u32,
    id: String,
    hash: String,
    proposal_hash: String,
    changes: Vec<Change>,
) -> Reply<Value> {
    let (_slot, mut gate) = actor.command().await?;
    let root = paths().v1.join("threads");
    let mut row = current(&root, &id, &hash)?;
    let prior = gate
        .peek(&row, generation)
        .filter(|p| p.proposal_hash == proposal_hash)
        .cloned()
        .ok_or(policy::DENIED)?;
    gate.invalidate(&id);
    let mut w = session.current(generation).await?;
    let card = prior.edit(&mut w, &changes).await?;
    offer(&root, &mut row, &mut gate, generation, card)
}
#[tauri::command]
pub async fn report_approve(
    session: State<'_, Session>,
    actor: State<'_, HarnessActor>,
    generation: u32,
    id: String,
    hash: String,
    proposal_hash: String,
    token: String,
) -> Reply<Value> {
    let (_slot, mut gate) = actor.command().await?;
    let root = paths().v1.join("threads");
    let mut row = current(&root, &id, &hash)?;
    let intent = gate.consume(&row, generation, &proposal_hash, &token, false)?;
    submission::submit(&session, generation, &root, &mut row, intent, None).await
}
#[tauri::command]
pub async fn report_reconcile(
    session: State<'_, Session>,
    actor: State<'_, HarnessActor>,
    generation: u32,
    id: String,
    hash: String,
    after_seq: Option<u64>,
) -> Reply<Value> {
    let (_slot, _gate) = actor.command().await?;
    let root = paths().v1.join("threads");
    let mut row = current(&root, &id, &hash)?;
    let mut w = session.current(generation).await?;
    submission::reconcile(&mut w, &root, &mut row, after_seq.unwrap_or_default()).await
}
#[tauri::command]
pub async fn report_facts(
    session: State<'_, Session>,
    generation: u32,
    reference: Reference,
) -> Reply<Value> {
    let mut w = session.current(generation).await?;
    reference.read(&mut w).await
}

#[tauri::command]
pub async fn report_pick(
    session: State<'_, Session>,
    actor: State<'_, HarnessActor>,
    generation: u32,
    id: String,
    hash: String,
    references: Vec<Reference>,
) -> Reply<()> {
    let (_slot, gate) = actor.command().await?;
    let row = current(&paths().v1.join("threads"), &id, &hash)?;
    if gate.peek(&row, generation).is_some() {
        return Err("请先处理当前提案".into());
    }
    document::check_refs(&references, 2)?;
    drop(session.current(generation).await?);
    *actor.picked.lock().await = Some((id, hash, generation, references));
    Ok(())
}
#[tauri::command]
pub async fn report_compare(
    session: State<'_, Session>,
    actor: State<'_, HarnessActor>,
    generation: u32,
    id: String,
    hash: String,
    references: Vec<Reference>,
) -> Reply<Value> {
    let (_slot, gate) = actor.command().await?;
    let root = paths().v1.join("threads");
    let mut row = current(&root, &id, &hash)?;
    if gate.peek(&row, generation).is_some() {
        return Err("请先处理当前提案".into());
    }
    document::check_refs(&references, 2)?;
    let selection = actor.picked.lock().await.take();
    if selection != Some((id, hash, generation, references.clone())) {
        return Err(facts::INVALID.into());
    }
    let runs = document::read(&session, generation, &references).await?;
    document::record(&root, &mut row, runs, "local")?;
    Ok(json!({"hash":row.hash,"text":""}))
}

#[tauri::command]
pub async fn report_seal(
    session: State<'_, Session>,
    actor: State<'_, HarnessActor>,
    generation: u32,
    id: String,
    hash: String,
    reference: Reference,
) -> Reply<Value> {
    let (_slot, gate) = actor.command().await?;
    let root = paths().v1.join("threads");
    let mut row = current(&root, &id, &hash)?;
    if gate.peek(&row, generation).is_some() {
        return Err(BUSY.into());
    }
    let mut found = false;
    for e in &row.events {
        if e.kind == Kind::Binding {
            let b = journal::data(e)?;
            found |= b["job_id"] == reference.job_id && b["number"] == reference.number;
        } else if e.kind == Kind::Evidence {
            let set = journal::data(e)?;
            if set["origin"] == "binding" && set["runs"][0]["job_id"] == reference.job_id {
                return Ok(json!({"hash":row.hash}));
            }
        }
    }
    if !found {
        return Err(facts::INVALID.into());
    }
    let runs = document::read(&session, generation, &[reference]).await?;
    document::record(&root, &mut row, runs, "binding")?;
    Ok(json!({"hash":row.hash}))
}

#[tauri::command]
pub async fn report_verify(
    session: State<'_, Session>,
    actor: State<'_, HarnessActor>,
    generation: u32,
    id: String,
    hash: String,
    seq: u64,
    column: Option<usize>,
) -> Reply<Value> {
    let set = {
        let _gate = actor.threads.lock().await;
        let row = journal::access(&paths().v1.join("threads"), &id, &hash, None)?;
        document::lookup(&row, seq)?
    };
    document::verify(&session, generation, &set).await?;
    if let Some(i) = column {
        let run = set["runs"].get(i).ok_or(document::INVALID)?;
        let r = document::reference(run)?;
        let mut w = session.current(generation).await?;
        return w.open_bound(r.job_id, r.row_version, Some(run)).await;
    }
    Ok(set)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct FigureRequest {
    generation: u32,
    id: String,
    hash: String,
    seq: u64,
    column: usize,
    view: Value,
}
struct PendingFigure {
    ticket: String,
    request: FigureRequest,
    event: Value,
}

#[tauri::command]
pub async fn report_prepare_figure(
    session: State<'_, Session>,
    actor: State<'_, HarnessActor>,
    request: tauri::ipc::Request<'_>,
) -> Reply<String> {
    let meta = request
        .headers()
        .get("x-tm1-figure")
        .and_then(|h| h.to_str().ok())
        .filter(|s| s.len() < 4096)
        .ok_or(super::assets::BAD)?;
    let req: FigureRequest = serde_json::from_str(meta).map_err(|_| super::assets::BAD)?;
    let tauri::ipc::InvokeBody::Raw(bytes) = request.body() else {
        return Err(super::assets::BAD.into());
    };
    if bytes.len() > 16 << 20 {
        return Err(super::assets::BAD.into());
    }
    let root = paths().v1.join("threads");
    let set = {
        let gate = actor.threads.lock().await;
        let row = current(&root, &req.id, &req.hash)?;
        if gate.peek(&row, req.generation).is_some() {
            return Err(BUSY.into());
        }
        document::lookup(&row, req.seq)?
    };
    document::verify(&session, req.generation, &set).await?;
    let raw = bytes.clone();
    let view = req.view.clone();
    let event = tauri::async_runtime::spawn_blocking(move || {
        super::assets::prepare(&set, req.column, view, &raw)
    })
    .await
    .map_err(|_| super::IO)??;
    let gate = actor.threads.lock().await;
    let row = current(&root, &req.id, &req.hash)?;
    if gate.peek(&row, req.generation).is_some() {
        return Err(BUSY.into());
    }
    let _worker = session.current(req.generation).await?;
    let f = super::assets::parse(&row, &event)?;
    super::assets::install(&root, &req.id, &f, bytes)?;
    let ticket = crate::workspace::uuid()?;
    *actor.pending_figure.lock().await = Some(PendingFigure {
        ticket: ticket.clone(),
        request: req,
        event,
    });
    Ok(ticket)
}

#[tauri::command]
pub async fn report_publish_figure(
    generation: u32,
    ticket: String,
    session: State<'_, Session>,
    actor: State<'_, HarnessActor>,
) -> Reply<Value> {
    let (_slot, gate) = actor.command().await?;
    let mut pending = actor.pending_figure.lock().await;
    let entry = pending
        .take_if(|p| p.ticket == ticket && p.request.generation == generation)
        .ok_or(journal::STALE)?;
    let root = paths().v1.join("threads");
    let mut row = current(&root, &entry.request.id, &entry.request.hash)?;
    if gate.peek(&row, generation).is_some() {
        return Err(BUSY.into());
    }
    let _worker = session.current(generation).await?;
    let f = super::assets::parse(&row, &entry.event)?;
    super::assets::read(&root, &row.id, &f)?;
    journal::record(&root, &mut row, Kind::Figure, entry.event)?;
    Ok(json!({"seq":row.seq,"hash":row.hash}))
}

#[tauri::command]
pub async fn report_read_figure(
    session: State<'_, Session>,
    actor: State<'_, HarnessActor>,
    generation: u32,
    id: String,
    hash: String,
    seq: u64,
) -> Reply<tauri::ipc::Response> {
    drop(session.current(generation).await?);
    let root = paths().v1.join("threads");
    let guard = actor.threads.lock().await;
    let _readers = actor.asset_reads.read().await;
    let f = {
        let row = current(&root, &id, &hash)?;
        let event = row
            .events
            .iter()
            .find(|e| e.seq == seq && e.kind == Kind::Figure)
            .ok_or(super::assets::BAD)?;
        super::assets::parse(&row, &journal::data(event)?)?
    };
    drop(guard);
    let bytes = tauri::async_runtime::spawn_blocking(move || super::assets::read(&root, &id, &f))
        .await
        .map_err(|_| super::IO)??;
    drop(_readers);
    drop(session.current(generation).await?);
    Ok(tauri::ipc::Response::new(bytes))
}

async fn export_snapshot(
    actor: &HarnessActor,
    session: &Session,
    generation: u32,
    request: super::export::Options,
) -> Reply<super::export::Output> {
    drop(session.current(generation).await?);
    let _gate = actor.threads.lock().await;
    let root = paths().v1.join("threads");
    let row = current(&root, &request.id, &request.hash)?;
    let out = super::export::freeze(&root, row, request, session, generation).await?;
    drop(session.current(generation).await?);
    Ok(out)
}
#[tauri::command]
pub async fn report_export_preview(
    session: State<'_, Session>,
    actor: State<'_, HarnessActor>,
    generation: u32,
    request: super::export::Options,
) -> Reply<Value> {
    Ok(export_snapshot(&actor, &session, generation, request)
        .await?
        .meta)
}
#[tauri::command]
pub async fn report_export(
    window: tauri::WebviewWindow,
    session: State<'_, Session>,
    actor: State<'_, HarnessActor>,
    generation: u32,
    request: super::export::Options,
) -> Reply<Value> {
    let _dialog = session
        .dialog
        .try_lock()
        .map_err(|_| "请先关闭文件对话框")?;
    drop(session.current(generation).await?);
    let kind = request.kind();
    let Some(path) = crate::save::choose(&window, true, kind).await? else {
        return Ok(Value::Null);
    };
    let mut out = export_snapshot(&actor, &session, generation, request).await?;
    out.ready()?;
    crate::save::write(&path, kind, &out.bytes)?;
    out.meta["label"] = json!(path
        .file_name()
        .and_then(|n| n.to_str())
        .ok_or("文件名无效")?);
    Ok(out.meta)
}

#[tokio::test]
async fn foreground_waits_for_a_snapshot_but_rejects_duplicate_commands() {
    let actor = HarnessActor::default();
    let read = actor.threads.lock().await;
    let pending = actor.command();
    tokio::pin!(pending);
    tokio::select! {
        biased;
        _ = &mut pending => panic!("snapshot still owns the journal"),
        _ = tokio::task::yield_now() => {},
    }
    assert!(matches!(actor.command().await,Err(e) if e==BUSY));
    drop(read);
    let command = pending.await.unwrap();
    assert!(matches!(actor.command().await,Err(e) if e==BUSY));
    drop(command);
    assert!(actor.command().await.is_ok());
}
