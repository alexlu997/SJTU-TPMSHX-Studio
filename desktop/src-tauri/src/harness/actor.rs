use super::{
    compaction, journal, ledger, memory,
    openai::Usage,
    profile::{Config, Settings},
    transport, vault,
};
use crate::{engine::Reply, workspace::paths, Session};
use serde::Deserialize;
use serde_json::{json, Value};
use std::collections::HashMap;
use tauri::State;
use tokio::sync::{Mutex, MutexGuard};

#[derive(Clone, Debug)]
struct ThreadUsage {
    seq: u64,
    provider_id: String,
    model: String,
    memory_fp: String,
    usage: Usage,
}

#[derive(Default)]
pub struct HarnessActor {
    foreground: Mutex<()>,
    threads: Mutex<Gate>,
    asset_reads: tokio::sync::RwLock<()>,
    pending_figure: Mutex<Option<PendingFigure>>,
    current: std::sync::Mutex<Option<(String, Abort)>>,
    profiles: Mutex<()>,
    memory: Mutex<()>,
    picked: Mutex<Option<(String, String, u32, Vec<Reference>)>>,
    usage: std::sync::Mutex<HashMap<String, ThreadUsage>>,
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
            if hidden {
                actor.usage.lock().unwrap().remove(&id);
            }
            journal::access(&root, &id, &hash, Some(hidden))?
        }
        ThreadAction::Clear { id, hash } => {
            actor.pending_figure.lock().await.take();
            gate.forget(&id);
            actor.usage.lock().unwrap().remove(&id);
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
    #[cfg(test)]
    async fn run(&self, row: &mut Summary, gate: &mut Gate, msg: &Message) -> Reply<Value> {
        let empty_mem = memory::LoadedMemory {
            snapshot: None,
            fingerprint: "disabled".into(),
            enabled: false,
            bytes: 0,
            warning: None,
        };
        self.run_tracked(row, gate, msg, None, None, &empty_mem)
            .await
    }
    async fn run_tracked(
        &self,
        row: &mut Summary,
        gate: &mut Gate,
        msg: &Message,
        prior_prompt_tokens: Option<u64>,
        usage_out: Option<&std::sync::Mutex<HashMap<String, ThreadUsage>>>,
        loaded_memory: &memory::LoadedMemory,
    ) -> Reply<Value> {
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

        // Auto-compact before recording the new turn if active context hits threshold.
        let before = context::preview(row, loaded_memory.snapshot.as_ref())?;
        let effective_tokens = prior_prompt_tokens
            .unwrap_or(before.estimated_tokens)
            .max(before.estimated_tokens);
        if effective_tokens >= compaction::AUTO_COMPACT_TOKENS {
            if let Some(plan) = compaction::plan(
                row,
                effective_tokens,
                compaction::KEEP_RECENT_TOKENS,
                compaction::MIN_KEPT_USER_TURNS,
                false,
            )? {
                self.abort.check()?;
                let table = ledger::ledger_table(row, &plan.evidence_seqs)?;
                let (net, key, abort, service, plan_clone) = (
                    self.net.clone(),
                    self.key.clone(),
                    self.abort.clone(),
                    self.entry.service.clone(),
                    plan.clone(),
                );
                let summary_abort = abort.bounded(compaction::AUTO_SUMMARY_TIMEOUT);
                let (summary, mode) = tauri::async_runtime::spawn_blocking(move || {
                    compaction::summarize_only(
                        &table,
                        &plan_clone,
                        Some((&*net, &service, &key, &summary_abort)),
                        &abort,
                    )
                })
                .await
                .map_err(|_| super::IO)??;
                self.abort.check()?;
                if compaction::commit(self.root, row, &plan, "auto", summary, mode)?.is_some() {
                    if let Some(store) = usage_out {
                        store.lock().unwrap().remove(&row.id);
                    }
                }
            }
        }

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
        let prompt = context::build(
            row,
            &msg.references,
            prior.as_ref(),
            loaded_memory.snapshot.as_ref(),
        )?;
        let instructions = prompt.instructions;
        let cache_key = prompt.cache_key;
        let mut input = prompt.messages;
        let mut claims = Claims::from_thread(row)?;
        let mut latest_usage: Option<Usage> = None;
        for _ in 0..policy::MAX_ROUNDS {
            self.abort.check()?;
            let (net, key, abort, service, emit, inst, ckey) = (
                self.net.clone(),
                self.key.clone(),
                self.abort.clone(),
                self.entry.service.clone(),
                self.emit.clone(),
                instructions.clone(),
                cache_key.clone(),
            );
            let (reply, returned) = tauri::async_runtime::spawn_blocking(move || {
                let req = provider::TurnRequest {
                    instructions: &inst,
                    messages: &input,
                    tools_enabled: true,
                    cache_key: Some(&ckey),
                };
                let result = provider::turn(&*net, &service, &key, &abort, &req, &mut |s| emit(s));
                (result, input)
            })
            .await
            .map_err(|_| super::IO)?;
            input = returned;
            let answer = reply?;
            if let Some(u) = answer.usage.clone() {
                latest_usage = Some(u);
            }
            self.abort.check()?;
            let mut w = self.session.current(self.generation).await?;
            let safe_text = memory::scrub_echo(&answer.text, loaded_memory.snapshot.as_ref());
            if !safe_text.is_empty() {
                journal::record(self.root, row, Kind::Assistant, claims.parse(&safe_text))?;
            }
            if let Some(store) = usage_out {
                let mut map = store.lock().unwrap();
                if let Some(u) = latest_usage.as_ref() {
                    map.insert(
                        row.id.clone(),
                        ThreadUsage {
                            seq: row.seq,
                            provider_id: self.entry.service.provider_id.clone(),
                            model: self.entry.service.model.clone(),
                            memory_fp: loaded_memory.fingerprint.clone(),
                            usage: u.clone(),
                        },
                    );
                } else {
                    // Clear stale usage from an earlier provider/model when this response had none.
                    map.remove(&row.id);
                }
            }
            let Some(call) = &answer.call else {
                let mut out = json!({"hash": row.hash, "text": safe_text});
                if let Some(w) = &loaded_memory.warning {
                    out["memory_warning"] = json!(w);
                }
                return Ok(out);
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
            let auto = msg.direct
                && prior.is_none()
                && policy::automatic_with_memory(
                    &proposal,
                    &msg.text,
                    loaded_memory.snapshot.is_some(),
                );
            let mut view = offer(self.root, row, gate, self.generation, proposal)?;
            if !auto {
                if let Some(w) = &loaded_memory.warning {
                    view["memory_warning"] = json!(w);
                }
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
    let loaded_memory = {
        let _guard = actor.memory.lock().await;
        let v1 = paths().v1.clone();
        tauri::async_runtime::spawn_blocking(move || memory::load_active(&v1))
            .await
            .map_err(|_| super::IO)??
    };
    let prior_prompt = actor
        .usage
        .lock()
        .unwrap()
        .get(&row.id)
        .filter(|u| {
            u.seq <= row.seq
                && u.provider_id == turn.entry.service.provider_id
                && u.model == turn.entry.service.model
                && u.memory_fp == loaded_memory.fingerprint
        })
        .map(|u| u.usage.prompt_tokens);
    let reply = turn
        .run_tracked(
            &mut row,
            &mut gate,
            &message,
            prior_prompt,
            Some(&actor.usage),
            &loaded_memory,
        )
        .await;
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

fn context_stats_value(
    row: &Summary,
    last: Option<&ThreadUsage>,
    active: Option<(&str, &str)>,
    loaded_memory: &memory::LoadedMemory,
) -> Reply<Value> {
    let preview = context::preview(row, loaded_memory.snapshot.as_ref())?;
    let latest_comp = compaction::latest(row)?;
    let compacted_through_seq = latest_comp
        .as_ref()
        .map(|(_, c)| c.first_kept_seq.saturating_sub(1));
    let sealed_runs = ledger::sealed_run_count(row)?;
    let usage = last.filter(|u| {
        u.seq <= row.seq
            && u.memory_fp == loaded_memory.fingerprint
            && latest_comp.as_ref().is_none_or(|(cseq, _)| u.seq > *cseq)
            && active.is_none_or(|(pid, m)| u.provider_id == pid && u.model == m)
    });
    let tokens_for_plan = usage
        .map_or(preview.estimated_tokens, |u| u.usage.prompt_tokens)
        .max(preview.estimated_tokens);
    let plan = compaction::plan(
        row,
        tokens_for_plan,
        compaction::KEEP_RECENT_TOKENS,
        compaction::MIN_KEPT_USER_TURNS,
        true,
    )?;
    let can_compact_local = plan
        .as_ref()
        .is_some_and(|p| !p.evidence_seqs.is_empty() || !p.previous_summary.is_empty());
    let can_compact_llm = plan.is_some();
    Ok(json!({
        "estimated_tokens": preview.estimated_tokens,
        "prompt_tokens": usage.map(|u| u.usage.prompt_tokens),
        "cached_tokens": usage.map(|u| u.usage.cached_tokens),
        "threshold": compaction::AUTO_COMPACT_TOKENS,
        "sealed_runs": sealed_runs,
        "compacted_through_seq": compacted_through_seq,
        "can_compact": can_compact_llm,
        "can_compact_local": can_compact_local,
        "memory_enabled": loaded_memory.enabled,
        "memory_bytes": loaded_memory.bytes,
        "memory_warning": loaded_memory.warning
    }))
}

#[tauri::command]
pub async fn report_context_stats(
    actor: State<'_, HarnessActor>,
    id: String,
    hash: String,
    provider_id: Option<String>,
    model: Option<String>,
) -> Reply<Value> {
    let _gate = actor.threads.lock().await;
    let loaded_memory = {
        let _guard = actor.memory.lock().await;
        let v1 = paths().v1.clone();
        tauri::async_runtime::spawn_blocking(move || memory::load_active(&v1))
            .await
            .map_err(|_| super::IO)??
    };
    let root = paths().v1.join("threads");
    let row = journal::access(&root, &id, &hash, None)?;
    let last = actor.usage.lock().unwrap().get(&id).cloned();
    let active = provider_id.as_deref().zip(model.as_deref());
    context_stats_value(&row, last.as_ref(), active, &loaded_memory)
}

#[tauri::command]
pub async fn report_compact(
    session: State<'_, Session>,
    actor: State<'_, HarnessActor>,
    generation: u32,
    id: String,
    hash: String,
    request_id: String,
    provider_id: Option<String>,
    use_llm: Option<bool>,
) -> Reply<Value> {
    let (_slot, gate) = actor.command().await?;
    let slot = actor.begin(request_id)?;
    drop(session.current(generation).await?);
    let root = paths().v1.join("threads");
    let mut row = current(&root, &id, &hash)?;
    if gate.peek(&row, generation).is_some() {
        return Err("请先处理当前提案后再整理上下文".into());
    }
    let loaded_memory = {
        let _guard = actor.memory.lock().await;
        let v1 = paths().v1.clone();
        tauri::async_runtime::spawn_blocking(move || memory::load_active(&v1))
            .await
            .map_err(|_| super::IO)??
    };
    let want_llm = use_llm.unwrap_or(false);
    let llm = if want_llm {
        let pid = provider_id
            .as_deref()
            .filter(|s| !s.is_empty())
            .ok_or("请先在模型设置中选择服务与模型")?;
        let (entry, key) = actor.credentials(pid).await?;
        if entry.service.model.is_empty() {
            return Err("请先选择模型".into());
        }
        Some((transport::select()?, entry.service, key))
    } else {
        None
    };
    let last = actor.usage.lock().unwrap().get(&id).cloned();
    let preview = context::preview(&row, loaded_memory.snapshot.as_ref())?;
    let tokens_before = last
        .as_ref()
        .filter(|u| {
            u.memory_fp == loaded_memory.fingerprint
                && llm
                    .as_ref()
                    .is_none_or(|(_, s, _)| u.provider_id == s.provider_id && u.model == s.model)
        })
        .map_or(preview.estimated_tokens, |u| u.usage.prompt_tokens)
        .max(preview.estimated_tokens);
    let Some(plan) = compaction::plan(
        &row,
        tokens_before,
        compaction::KEEP_RECENT_TOKENS,
        compaction::MIN_KEPT_USER_TURNS,
        true,
    )?
    else {
        return Err("当前上下文已很紧凑，无需整理".into());
    };
    let abort = slot.1.clone();
    abort.check()?;
    let table = ledger::ledger_table(&row, &plan.evidence_seqs)?;
    let plan_clone = plan.clone();
    let (summary, mode) = tauri::async_runtime::spawn_blocking(move || match &llm {
        Some((net, service, key)) => compaction::summarize_only(
            &table,
            &plan_clone,
            Some((&**net, service, key, &abort)),
            &abort,
        ),
        None => compaction::summarize_only(&table, &plan_clone, None, &abort),
    })
    .await
    .map_err(|_| super::IO)??;
    slot.1.check()?;
    drop(session.current(generation).await?);
    let Some(data) = compaction::commit(&root, &mut row, &plan, "manual", summary, mode)? else {
        return Err("当前无可归档的工况台账或模型摘要，已保留完整原文".into());
    };
    actor.usage.lock().unwrap().remove(&row.id);
    let stats = context_stats_value(&row, None, None, &loaded_memory)?;
    Ok(json!({
        "hash": row.hash,
        "compaction": data,
        "stats": stats
    }))
}

#[tauri::command]
pub async fn report_memory_read(actor: State<'_, HarnessActor>) -> Reply<Value> {
    let _guard = actor.memory.lock().await;
    let v1 = paths().v1.clone();
    let view = tauri::async_runtime::spawn_blocking(move || memory::load_view(&v1))
        .await
        .map_err(|_| super::IO)??;
    Ok(json!(view))
}

#[tauri::command]
pub async fn report_memory_save(
    actor: State<'_, HarnessActor>,
    enabled: bool,
    content: String,
    expected_digest: String,
) -> Reply<Value> {
    let _guard = actor.memory.lock().await;
    if actor.current.lock().unwrap().is_some() {
        return Err(BUSY.into());
    }
    let v1 = paths().v1.clone();
    let view = tauri::async_runtime::spawn_blocking(move || {
        memory::save(&v1, enabled, content, expected_digest)
    })
    .await
    .map_err(|_| super::IO)??;
    actor.usage.lock().unwrap().clear();
    Ok(json!(view))
}

#[tauri::command]
pub async fn report_memory_reveal(actor: State<'_, HarnessActor>) -> Reply<()> {
    let _guard = actor.memory.lock().await;
    let v1 = paths().v1.clone();
    tauri::async_runtime::spawn_blocking(move || memory::reveal(&v1))
        .await
        .map_err(|_| super::IO)??;
    Ok(())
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
