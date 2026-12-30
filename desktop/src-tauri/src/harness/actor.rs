use super::{
    compaction, export, journal, ledger, memory,
    openai::Usage,
    profile::{Config, Settings},
    sweep::{self, ApprovedSweep, SweepGate},
    transport, vault,
};
use crate::RecoverLock;
use crate::{engine::Reply, workspace::paths, Session};
use serde::Deserialize;
use serde_json::{json, Value};
use std::collections::HashMap;
use tauri::{Manager, State};
use tokio::sync::{Mutex, MutexGuard};

const PENDING_SWEEP: &str = "请先批准或明确放弃当前扫描计划";
const SWEEP_BUSY: &str = "当前报告正在执行参数扫描，请等待完成或先停止扫描";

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
    previews: ExportPreviews,
    threads: Mutex<Gate>,
    sweeps: Mutex<SweepGate>,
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
        #[serde(alias = "hash")]
        expected_hash: Option<String>,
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
        ThreadAction::Open { id, expected_hash } => {
            let hash = worker.thread_hash(&id, expected_hash.as_deref()).await?;
            drop(worker);
            let row = tauri::async_runtime::spawn_blocking(move || {
                journal::access(&root, &id, &hash, None)
            })
            .await
            .map_err(|_| super::IO)??;
            drop(session.current(generation).await?);
            row
        }
        ThreadAction::Visibility { id, hash, hidden } => {
            if session.sweep.recover_lock().active_thread() == Some(id.as_str()) {
                return Err(SWEEP_BUSY.into());
            }
            actor.pending_figure.lock().await.take();
            gate.forget(&id);
            actor.sweeps.lock().await.forget(&id);
            if hidden {
                actor.usage.recover_lock().remove(&id);
            }
            journal::access(&root, &id, &hash, Some(hidden))?
        }
        ThreadAction::Clear { id, hash } => {
            if session.sweep.recover_lock().active_thread() == Some(id.as_str()) {
                return Err(SWEEP_BUSY.into());
            }
            actor.pending_figure.lock().await.take();
            gate.forget(&id);
            actor.sweeps.lock().await.forget(&id);
            actor.usage.recover_lock().remove(&id);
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
    if !matches!(action, Setting::Read) && actor.current.recover_lock().is_some() {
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
    provider, submission, sweep_chart, sweep_data,
    tools::{self, Outcome},
    transport::{Abort, Transport},
};
use std::{
    path::Path,
    sync::{Arc, Weak},
};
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
        && actor.current.recover_lock().is_some()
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
        self.0.current.recover_lock().take();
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
        let mut current = self.current.recover_lock();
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
    if let Some((id, abort)) = &*actor.current.recover_lock() {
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
    trace: super::trace::Sink,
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
        self.run_tracked(row, gate, None, msg, None, None, &empty_mem)
            .await
    }
    async fn run_tracked(
        &self,
        row: &mut Summary,
        gate: &mut Gate,
        sweeps: Option<&Mutex<SweepGate>>,
        msg: &Message,
        prior_prompt_tokens: Option<u64>,
        usage_out: Option<&std::sync::Mutex<HashMap<String, ThreadUsage>>>,
        loaded_memory: &memory::LoadedMemory,
    ) -> Reply<Value> {
        self.entry.service.check_turn_protocol()?;
        context::input(&msg.text)?;
        if msg.references.len() > 8
            || msg.references.iter().enumerate().any(|(i, r)| {
                !r.valid() || msg.references[..i].iter().any(|p| p.number == r.number)
            })
            || self.key.contains_in(msg.text.as_bytes())
        {
            return Err("消息或引用无效".into());
        }
        if let Some(sg) = sweeps {
            if sg.lock().await.peek(row, self.generation).is_some() {
                return Err(PENDING_SWEEP.into());
            }
        }
        let prior = gate.peek(row, self.generation).cloned();
        gate.forget(&row.id);

        self.abort.check()?;
        // Only a manual summary can use a transport.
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
                let (summary, mode) = compaction::summarize_only(&table, &plan, None, &self.abort)?;
                let summary = memory::scrub_echo(&summary, loaded_memory.snapshot.as_ref());
                self.abort.check()?;
                if compaction::commit(self.root, row, &plan, "auto", summary, mode)?.is_some() {
                    if let Some(store) = usage_out {
                        store.recover_lock().remove(&row.id);
                    }
                }
            }
        }

        self.abort.check()?;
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
        if prompt.estimated_tokens >= compaction::AUTO_COMPACT_TOKENS {
            return Err("上下文仍过长，请先手动整理或新建会话".into());
        }
        let claims = Claims::from_thread(row)?;
        self.respond(
            row,
            gate,
            sweeps,
            msg,
            prior,
            prompt,
            claims,
            usage_out,
            loaded_memory,
            None,
        )
        .await
    }

    async fn respond(
        &self,
        row: &mut Summary,
        gate: &mut Gate,
        sweeps: Option<&Mutex<SweepGate>>,
        msg: &Message,
        prior: Option<super::proposal::Proposal>,
        prompt: context::Prompt,
        mut claims: Claims,
        usage_out: Option<&std::sync::Mutex<HashMap<String, ThreadUsage>>>,
        loaded_memory: &memory::LoadedMemory,
        scope: Option<&sweep_data::Projected>,
    ) -> Reply<Value> {
        let instructions = prompt.instructions;
        let cache_key = prompt.cache_key;
        let mut input = prompt.messages;
        let mut latest_usage: Option<Usage> = None;
        for round in 1..=policy::MAX_ROUNDS {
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
            let memory = loaded_memory.snapshot.clone();
            let (reply, returned) = tauri::async_runtime::spawn_blocking(move || {
                let req = provider::TurnRequest {
                    instructions: &inst,
                    messages: &input,
                    tools_enabled: true,
                    cache_key: Some(&ckey),
                };
                let result = provider::turn_with_memory(
                    &*net,
                    &service,
                    &key,
                    &abort,
                    &req,
                    memory.as_ref(),
                    &mut |s| emit(s),
                );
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
            if self
                .session
                .active_generation
                .load(std::sync::atomic::Ordering::Acquire)
                != self.generation
            {
                return Err(crate::engine::OFFLINE.into());
            }
            let safe_text = &answer.text;
            if !safe_text.is_empty() {
                journal::record(self.root, row, Kind::Assistant, claims.parse(safe_text))?;
            }
            if let Some(store) = usage_out {
                let mut map = store.recover_lock();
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
                let text = if scope.is_some() {
                    claims.parse(safe_text)["text"].clone()
                } else {
                    json!(safe_text)
                };
                let mut out = json!({"hash": row.hash, "text": text});
                if let Some(w) = &loaded_memory.warning {
                    out["memory_warning"] = json!(w);
                }
                return Ok(out);
            };
            let mut step = super::trace::Step::start(
                &self.trace,
                &self.abort,
                self.generation,
                &row.id,
                &msg.request_id,
                round,
                &call.name,
            )?;
            if let Some(scope) = scope {
                let (result, numbers) = scope.read(call).inspect_err(|_| step.denied())?;
                self.abort.check()?;
                step.runs(&numbers);
                journal::record(self.root, row, Kind::Tool, json!({"name":call.name}))?;
                answer.follow(&mut input, &self.entry.service, &result)?;
                step.ok();
                continue;
            }
            let mut w = self.session.current(self.generation).await?;
            self.abort.check()?;
            let outcome = tools::execute(&mut w, call, &msg.text, &msg.references, prior.as_ref())
                .await
                .inspect_err(|_| step.denied())?;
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
                    step.runs(&refs.iter().map(|r| r.number).collect::<Vec<_>>());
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
                    step.ok();
                    continue;
                }
                Outcome::Read(result) => {
                    answer.follow(&mut input, &self.entry.service, &result)?;
                    step.ok();
                    continue;
                }
                Outcome::SweepCard(plan) => {
                    // Sweeps ALWAYS require explicit human approval; never auto-submit.
                    drop(input);
                    drop(answer);
                    let sg = sweeps.ok_or(super::IO)?;
                    step.plan(&plan);
                    journal::record(self.root, row, Kind::Sweep, plan.event_payload())?;
                    let mut view = sg.lock().await.offer(row, self.generation, plan)?;
                    if let Some(w) = &loaded_memory.warning {
                        view["memory_warning"] = json!(w);
                    }
                    step.pending();
                    return Ok(view);
                }
                Outcome::Card(p) => p,
                Outcome::Submit => prior.clone().ok_or(policy::DENIED)?,
            };
            // Do not carry private model state across a human decision or a solve.
            drop(input);
            drop(answer);
            let auto = msg.direct
                && prior.is_none()
                && !self.session.sweep.recover_lock().occupied()
                && !self.session.exports.recover_lock().deferred_recovery
                && sweep::allow_single_auto(&proposal, &msg.text, loaded_memory.snapshot.is_some());
            step.case(&proposal);
            let mut view = offer(self.root, row, gate, self.generation, proposal)?;
            if !auto {
                if let Some(w) = &loaded_memory.warning {
                    view["memory_warning"] = json!(w);
                }
                step.pending();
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
            let receipt = submission::submit(
                self.session,
                self.generation,
                self.root,
                row,
                intent,
                Some(&self.abort),
            )
            .await?;
            step.ok();
            return Ok(receipt);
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

fn window_turn<'a>(
    session: &'a Session,
    generation: u32,
    root: &'a Path,
    entry: Entry,
    key: vault::Secret,
    abort: Abort,
    window: tauri::WebviewWindow,
    id: &str,
) -> Reply<Turn<'a>> {
    let id = id.to_owned();
    Ok(Turn {
        session,
        generation,
        root,
        entry,
        key: Arc::new(key),
        abort,
        net: transport::select()?,
        trace: {
            let window = window.clone();
            Arc::new(move |event| {
                let _ = window.emit("report-tool-step", event);
            })
        },
        emit: Arc::new(move |text| {
            let _ = window.emit(
                "report-delta",
                json!({"request_id":id,"text":text,"verified":false}),
            );
        }),
    })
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
    if session.sweep.recover_lock().active_thread() == Some(message.id.as_str()) {
        return Err(SWEEP_BUSY.into());
    }
    let slot = actor.begin(message.request_id.clone())?;
    drop(session.current(generation).await?);
    let (entry, key) = actor.credentials(&message.provider_id).await?;
    let root = paths().v1.join("threads");
    let mut row = current(&root, &message.id, &message.hash)?;
    let turn = window_turn(
        &session,
        generation,
        &root,
        entry,
        key,
        slot.1.clone(),
        window,
        &message.request_id,
    )?;
    let loaded_memory = {
        let _guard = actor.memory.lock().await;
        let v1 = paths().v1.clone();
        tauri::async_runtime::spawn_blocking(move || memory::load_active(&v1))
            .await
            .map_err(|_| super::IO)??
    };
    let prior_prompt = actor
        .usage
        .recover_lock()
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
            Some(&actor.sweeps),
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
    if session.sweep.recover_lock().active_thread() == Some(id.as_str()) {
        return Err(SWEEP_BUSY.into());
    }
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
pub(crate) async fn approve_single(
    session: &Session,
    gate: &mut policy::Gate,
    generation: u32,
    root: &Path,
    id: &str,
    hash: &str,
    proposal_hash: &str,
    token: &str,
) -> Reply<Value> {
    {
        let mut w = session.current(generation).await?;
        if !crate::study::try_complete_deferred_recovery(session, &mut w).await? {
            return Err("工作区正在恢复记录，请稍后刷新状态。".into());
        }
    }
    if session.sweep.recover_lock().occupied() {
        return Err("当前正在执行参数扫描，请先等待完成或停止扫描".into());
    }
    let mut row = current(root, id, hash)?;
    let intent = gate.consume(&row, generation, proposal_hash, token, false)?;
    submission::submit(session, generation, root, &mut row, intent, None).await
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
    approve_single(
        &session,
        &mut gate,
        generation,
        &root,
        &id,
        &hash,
        &proposal_hash,
        &token,
    )
    .await
}

#[cfg(test)]
pub(crate) async fn verify_deferred_approval_preserves_proposal(
    session: &Session,
    generation: u32,
    threads_root: &Path,
    held_ledger: std::fs::File,
    old_lease: Option<&crate::study::Lease>,
) {
    let card = {
        let mut w = session.current(generation).await.unwrap();
        super::proposal::Proposal::create(
            &mut w,
            super::proposal::Proposed {
                preset: "air-2d".into(),
                changes: vec![],
            },
            "空气 2D",
        )
        .await
        .unwrap()
    };
    let row = journal::create(threads_root).unwrap();
    let mut gate = policy::Gate::default();
    let offer = gate.offer(&row, generation, card.clone()).unwrap();
    let token = offer["token"].as_str().unwrap().to_string();

    // While locked: approve_single rejects BEFORE consuming proposal and BEFORE occupied().
    let err = approve_single(
        session,
        &mut gate,
        generation,
        threads_root,
        &row.id,
        &row.hash,
        &card.proposal_hash,
        &token,
    )
    .await
    .unwrap_err();
    assert!(err.contains("工作区正在恢复记录"), "{err}");
    assert!(gate.peek(&row, generation).is_some());
    assert_eq!(
        journal::access(threads_root, &row.id, &row.hash, None)
            .unwrap()
            .hash,
        row.hash
    );
    if let Some(l) = old_lease {
        assert_eq!(session.sweep.recover_lock().study.as_ref(), Some(l));
    }

    // Unlock: SAME generation completes recovery, clears old lease, consumes once, submits.
    drop(held_ledger);
    let ok_submit = approve_single(
        session,
        &mut gate,
        generation,
        threads_root,
        &row.id,
        &row.hash,
        &card.proposal_hash,
        &token,
    )
    .await
    .unwrap();
    assert!(!session.exports.recover_lock().deferred_recovery);
    assert!(session.sweep.recover_lock().study.is_none());
    assert!(gate.peek(&row, generation).is_none());
    assert!(ok_submit["job"]["id"].as_str().is_some(), "{ok_submit}");
    // One-shot consumption: replaying the same token must fail.
    assert!(approve_single(
        session,
        &mut gate,
        generation,
        threads_root,
        &row.id,
        &row.hash,
        &card.proposal_hash,
        &token,
    )
    .await
    .is_err());
}

fn emit_sweep_progress(app: &tauri::AppHandle, snap: &sweep::SweepRuntimeSnapshot) {
    let _ = app.emit("sweep-progress", json!(snap));
}

async fn wait_if_frozen(session: &Session) -> bool {
    loop {
        let (frozen, stop) = {
            let lease = session.sweep.recover_lock();
            (lease.frozen_for_close, lease.stop_requested)
        };
        if stop {
            return true;
        }
        if !frozen {
            return false;
        }
        tokio::time::sleep(std::time::Duration::from_millis(100)).await;
    }
}

struct SubmittingGuard<'a>(&'a std::sync::Mutex<sweep::SweepLease>);
impl Drop for SubmittingGuard<'_> {
    fn drop(&mut self) {
        self.0.recover_lock().submitting = false;
    }
}

#[test]
fn submitting_guard_clears_a_poisoned_lease() {
    let gate = std::sync::Mutex::new(sweep::SweepLease::default());
    let _ = std::panic::catch_unwind(|| {
        let _submitting = SubmittingGuard(&gate);
        let mut lease = gate.recover_lock();
        lease.submitting = true;
        panic!("interrupted submission");
    });
    assert!(gate.is_poisoned());
    assert!(!gate.recover_lock().submitting);
}

/// Cancel a worker job under an absolute tokio Instant deadline covering lock acquisition,
/// cancel/status RPCs, and backoff sleep; on expiry, terminate the worker process and clear prompt.
async fn settle_cancelled_worker(
    session: &Session,
    generation: u32,
    expected_job_id: Option<&str>,
    deadline: tokio::time::Instant,
) -> bool {
    loop {
        let step = tokio::time::timeout_at(deadline, async {
            match session.current(generation).await {
                Ok(mut w) => {
                    if w.close_prompt().is_none() {
                        session.clear_prompt_generation(generation);
                        return true;
                    }
                    let cancel_res = match expected_job_id {
                        Some(jid) => w.cancel_job(jid).await,
                        None => w.control("cancel", None).await.map(Some),
                    };
                    session.set_prompt(generation, w.close_prompt());
                    if let Ok(Some(st)) = cancel_res {
                        let st_name = st["state"].as_str().unwrap_or("");
                        if !matches!(st_name, "submitted" | "running") {
                            return true;
                        }
                    }
                    if !w.alive() || w.close_prompt().is_none() {
                        session.set_prompt(generation, w.close_prompt());
                        return true;
                    }
                    false
                }
                Err(_) => {
                    session.clear_prompt_generation(generation);
                    true
                }
            }
        })
        .await;
        match step {
            Ok(true) => return true,
            Ok(false) => {
                if tokio::time::timeout_at(
                    deadline,
                    tokio::time::sleep(std::time::Duration::from_millis(250)),
                )
                .await
                .is_err()
                {
                    session.force_terminate_generation(generation).await;
                    return false;
                }
            }
            Err(_) => {
                session.force_terminate_generation(generation).await;
                return false;
            }
        }
    }
}

async fn run_sweep_background(
    app: tauri::AppHandle,
    approved: ApprovedSweep,
    frozen_compute: Value,
) {
    let session = app.state::<Session>();
    let actor = app.state::<HarnessActor>();
    let root = paths().v1.join("threads");
    let thread_id = approved.thread_id.clone();
    let generation = approved.generation;
    let auto_grid = approved.plan.auto_grid;
    let continue_on_err = approved.failure_policy == "continue_on_error";
    let stop_notify = session.sweep.recover_lock().stop_notify.clone();

    let mut final_state = "completed";
    let mut final_msg: Option<String> = None;

    enum SubmitStep {
        Submitted(
            String,
            u64,
            bool,
            Option<tokio::time::Instant>,
            Option<String>,
        ),
        Stopped,
        Failed(String),
    }

    for (pos, (&pt_idx, req_id)) in approved
        .selected_indices
        .iter()
        .zip(approved.point_requests.iter())
        .enumerate()
    {
        if wait_if_frozen(&session).await {
            final_state = "stopped";
            break;
        }

        let finish_point = |state: &str, error: Option<&String>| {
            let snap = {
                let mut lease = session.sweep.recover_lock();
                if let Some(a) = lease.active.as_mut() {
                    a.active_job_id = None;
                    a.points[pos].state = state.into();
                    if let Some(error) = error {
                        a.points[pos].error = Some(error.clone());
                    }
                }
                lease.bump()
            };
            if let Some(s) = snap {
                emit_sweep_progress(&app, &s);
            }
        };
        let point = &approved.plan.points[pt_idx];
        {
            let snap = {
                let mut lease = session.sweep.recover_lock();
                if let Some(a) = lease.active.as_mut() {
                    a.current_pos = pos;
                    a.active_job_id = None;
                    a.points[pos].state = "running".into();
                }
                lease.bump()
            };
            if let Some(s) = snap {
                emit_sweep_progress(&app, &s);
            }
        }

        // Step 1-3 combined in one short critical section (canonical lock order:
        // actor.threads -> session.worker -> session.sweep, NEVER held while polling/sleeping):
        //   1) prepare_sweep_point (re-preview + discard stale draft)
        //   2) read-only journal::open_latest + verify_approved_point
        //   3) atomically check stop/freeze AFTER all read checks and enter explicit `submitting` state
        //      so stop/freeze during preview or journal reads NEVER writes Approved or submits
        //   4) write per-point Kind::Approved (validated strictly per slot) -> submit_sweep_prepared
        //   5) clear `submitting`, publish active_job_id, cancel immediately if stopped (with latched deadline),
        //      drop w, write Binding.
        let submit_step = loop {
            if wait_if_frozen(&session).await {
                break SubmitStep::Stopped;
            }
            let _gate = actor.threads.lock().await;
            let mut w = match session.current(generation).await {
                Ok(w) => w,
                Err(e) => break SubmitStep::Failed(e),
            };
            if let Err(e) = w.prepare_sweep_point(&point.snapshot, auto_grid).await {
                drop(w);
                break SubmitStep::Failed(e);
            }
            let mut row = match journal::open_latest(&root, &thread_id) {
                Ok(r) => r,
                Err(e) => {
                    drop(w);
                    break SubmitStep::Failed(e);
                }
            };
            if let Err(e) = sweep::verify_approved_point(
                &row,
                &approved.plan.sweep_id,
                &approved.plan.sweep_hash,
                pos,
                pt_idx,
                &point.view.proposal_hash,
                req_id,
            ) {
                drop(w);
                break SubmitStep::Failed(e);
            }
            // Mutual exclusion gate AFTER preview and journal verification, BEFORE writing Approved or submitting.
            let (stop_now, frozen_now) = {
                let mut lease = session.sweep.recover_lock();
                if lease.stop_requested {
                    (true, false)
                } else if lease.frozen_for_close {
                    (false, true)
                } else {
                    lease.submitting = true;
                    (false, false)
                }
            };
            if stop_now {
                drop(w);
                break SubmitStep::Stopped;
            }
            if frozen_now {
                drop(w);
                drop(_gate);
                tokio::time::sleep(std::time::Duration::from_millis(100)).await;
                continue;
            }
            let submitting_guard = SubmittingGuard(&session.sweep);
            if let Err(e) = journal::record(
                &root,
                &mut row,
                Kind::Approved,
                json!({
                    "proposal_hash": point.view.proposal_hash,
                    "request_id": req_id,
                    "automatic": false
                }),
            ) {
                drop(submitting_guard);
                drop(w);
                break SubmitStep::Failed(e);
            }
            session.set_prompt(generation, Some(crate::engine::RUNNING_CLOSE));
            // Bound submit_sweep_prepared by the stop_deadline latched in request_stop so a slow
            // submit RPC cannot overshoot the cancel deadline, and keep the pinned future in an
            // inner scope so it drops (releasing `w` cleanly) before any force_terminate_generation.
            let submit_outcome = {
                let stop_sub = stop_notify.notified();
                tokio::pin!(stop_sub);
                stop_sub.as_mut().enable();
                let pre_dl = session.sweep.recover_lock().stop_deadline;
                let sub_fut = w.submit_sweep_prepared_with_compute(
                    req_id.to_owned(),
                    thread_id.clone(),
                    approved.plan.sweep_id.clone(),
                    approved.plan.sweep_hash.clone(),
                    pt_idx,
                    point.view.proposal_hash.clone(),
                    point.snapshot.clone(),
                    Some(frozen_compute.clone()),
                );
                tokio::pin!(sub_fut);
                if let Some(dl) = pre_dl {
                    tokio::time::timeout_at(dl, &mut sub_fut).await
                } else {
                    tokio::select! {
                        r = &mut sub_fut => Ok(r),
                        _ = &mut stop_sub => {
                            let dl = session
                                .sweep
                                .recover_lock()
                                .stop_deadline
                                .unwrap_or_else(|| {
                                    tokio::time::Instant::now() + std::time::Duration::from_secs(10)
                                });
                            tokio::time::timeout_at(dl, &mut sub_fut).await
                        }
                    }
                }
            };
            let res = match submit_outcome {
                Ok(r) => {
                    session.set_prompt(generation, w.close_prompt());
                    r
                }
                Err(_) => {
                    let msg = "取消任务超时，已终止后台求解进程".to_string();
                    session.sweep.recover_lock().stop_error = Some(msg.clone());
                    drop(submitting_guard);
                    drop(w);
                    drop(_gate);
                    session.force_terminate_generation(generation).await;
                    break SubmitStep::Failed(msg);
                }
            };
            match res {
                Ok(job) => {
                    let job_id = job["id"].as_str().unwrap_or("").to_owned();
                    let number = job["number"].as_u64().unwrap_or(0);
                    if !super::valid_id(&job_id) || number == 0 {
                        let dl = session
                            .sweep
                            .recover_lock()
                            .stop_deadline
                            .unwrap_or_else(|| {
                                tokio::time::Instant::now() + std::time::Duration::from_secs(10)
                            });
                        drop(submitting_guard);
                        drop(w);
                        drop(_gate);
                        // Enforce strict 10s absolute deadline covering lock + cancel RPCs + sleep.
                        if !settle_cancelled_worker(&session, generation, None, dl).await {
                            session.sweep.recover_lock().stop_error =
                                Some("取消任务超时，已终止后台求解进程".into());
                        }
                        break SubmitStep::Failed("任务回执异常".into());
                    }
                    let (snap, need_cancel, existing_dl) = {
                        let mut lease = session.sweep.recover_lock();
                        lease.submitting = false;
                        let need_cancel = lease.stop_requested;
                        let existing_dl = lease.stop_deadline;
                        if let Some(a) = lease.active.as_mut() {
                            a.active_job_id = Some(job_id.clone());
                            a.points[pos].job_id = Some(job_id.clone());
                            a.points[pos].number = Some(number);
                        }
                        (lease.bump(), need_cancel, existing_dl)
                    };
                    drop(submitting_guard);
                    if let Some(s) = snap {
                        emit_sweep_progress(&app, &s);
                    }
                    let mut cancelled_now = false;
                    let mut latched_deadline: Option<tokio::time::Instant> = existing_dl;
                    if need_cancel {
                        cancelled_now = true;
                        let dl = *latched_deadline.get_or_insert_with(|| {
                            tokio::time::Instant::now() + std::time::Duration::from_secs(10)
                        });
                        match tokio::time::timeout_at(dl, w.cancel_job(&job_id)).await {
                            Ok(_) => {
                                session.set_prompt(generation, w.close_prompt());
                            }
                            Err(_) => {
                                let msg = "取消任务超时，已终止后台求解进程".to_string();
                                session.sweep.recover_lock().stop_error = Some(msg.clone());
                                drop(w);
                                drop(_gate);
                                session.force_terminate_generation(generation).await;
                                break SubmitStep::Failed(msg);
                            }
                        }
                    }
                    // Release worker BEFORE writing Binding so report_sweep_stop can cancel immediately.
                    drop(w);
                    let binding_err = {
                        let already_bound = row.events.iter().any(|e| {
                            e.kind == Kind::Binding
                                && journal::data(e)
                                    .ok()
                                    .is_some_and(|b| b["request_id"] == *req_id)
                        });
                        if already_bound {
                            None
                        } else {
                            journal::record(
                                &root,
                                &mut row,
                                Kind::Binding,
                                json!({"request_id": req_id, "job_id": job_id, "number": number}),
                            )
                            .err()
                        }
                    };
                    break SubmitStep::Submitted(
                        job_id,
                        number,
                        cancelled_now,
                        latched_deadline,
                        binding_err,
                    );
                }
                Err(e) => {
                    drop(submitting_guard);
                    drop(w);
                    break SubmitStep::Failed(e);
                }
            }
        };

        let (job_id, number, mut cancel_sent, mut cancel_deadline, binding_failed) =
            match submit_step {
                SubmitStep::Submitted(jid, num, c, dl, berr) => (jid, num, c, dl, berr),
                SubmitStep::Stopped => {
                    final_state = "stopped";
                    break;
                }
                SubmitStep::Failed(err) => {
                    finish_point("failed", Some(&err));
                    final_state = "failed";
                    final_msg = Some(err);
                    break;
                }
            };

        // Step 4: Poll until confirmed terminal state or worker disconnect. Once cancellation starts
        // (user stop, binding write error, or poll error), latch ONE absolute 10s deadline and wrap
        // lock acquisition, sleep, cancel, and status RPCs in `tokio::time::timeout_at(dl, ...)` so
        // even a slow 60s RPC can never exceed the cancel deadline.
        let mut poll_err: Option<String> = None;
        let terminal_state: Result<String, String> = loop {
            let (stop_now, lease_dl) = {
                let lease = session.sweep.recover_lock();
                (lease.stop_requested, lease.stop_deadline)
            };
            if let Some(dl) = lease_dl {
                cancel_deadline.get_or_insert(dl);
            }
            if binding_failed.is_some() || poll_err.is_some() || stop_now {
                let dl = *cancel_deadline.get_or_insert_with(|| {
                    tokio::time::Instant::now() + std::time::Duration::from_secs(10)
                });
                if !cancel_sent {
                    cancel_sent = true;
                    let cancel_step = tokio::time::timeout_at(dl, async {
                        match session.current(generation).await {
                            Ok(mut w) => {
                                let res = w.cancel_job(&job_id).await;
                                session.set_prompt(generation, w.close_prompt());
                                Ok(res)
                            }
                            Err(e) => Err(e),
                        }
                    })
                    .await;
                    match cancel_step {
                        Ok(Ok(Ok(Some(st)))) => {
                            let st_name = st["state"].as_str().unwrap_or("");
                            if !matches!(st_name, "submitted" | "running") {
                                break match poll_err {
                                    Some(e) => Err(e),
                                    None => Ok(st_name.to_owned()),
                                };
                            }
                        }
                        Ok(Err(e)) => {
                            session.clear_prompt_generation(generation);
                            break Err(poll_err.unwrap_or(e));
                        }
                        Err(_) => {
                            let msg = poll_err
                                .unwrap_or_else(|| "取消任务超时，已终止后台求解进程".into());
                            session.sweep.recover_lock().stop_error = Some(msg.clone());
                            session.force_terminate_generation(generation).await;
                            break Err(msg);
                        }
                        _ => {}
                    }
                }
            }

            // Backoff sleep bounded by cancel_deadline (or woken immediately by stop_notify).
            if let Some(dl) = cancel_deadline {
                if tokio::time::timeout_at(
                    dl,
                    tokio::time::sleep(std::time::Duration::from_millis(250)),
                )
                .await
                .is_err()
                {
                    let msg = poll_err.unwrap_or_else(|| "取消任务超时，已终止后台求解进程".into());
                    session.sweep.recover_lock().stop_error = Some(msg.clone());
                    session.force_terminate_generation(generation).await;
                    break Err(msg);
                }
            } else {
                let sleep_wake = stop_notify.notified();
                tokio::pin!(sleep_wake);
                sleep_wake.as_mut().enable();
                if session.sweep.recover_lock().stop_requested {
                    continue;
                }
                tokio::select! {
                    _ = tokio::time::sleep(std::time::Duration::from_millis(250)) => {}
                    _ = &mut sleep_wake => { continue; }
                }
            }

            // Construct, pin, and await `status_fut` INSIDE an inner block so that on timeout
            // `status_fut` (and its `session.worker` MutexGuard!) is guaranteed dropped BEFORE
            // `force_terminate_generation` runs.
            let status_outcome = {
                let stop_mid = stop_notify.notified();
                tokio::pin!(stop_mid);
                stop_mid.as_mut().enable();
                if cancel_deadline.is_none() {
                    let lease = session.sweep.recover_lock();
                    if lease.stop_requested {
                        cancel_deadline = Some(lease.stop_deadline.unwrap_or_else(|| {
                            tokio::time::Instant::now() + std::time::Duration::from_secs(10)
                        }));
                    }
                }
                let status_fut = async {
                    match session.current(generation).await {
                        Ok(mut w) => {
                            if w.job_id().as_deref() != Some(job_id.as_str())
                                && w.close_prompt().is_none()
                            {
                                session.clear_prompt_generation(generation);
                                return (false, Err("任务状态异常中断".to_string()));
                            }
                            let res = w.control("status", None).await;
                            let busy = w.close_prompt().is_some();
                            session.set_prompt(generation, w.close_prompt());
                            (busy, res)
                        }
                        Err(e) => {
                            session.clear_prompt_generation(generation);
                            (false, Err(e))
                        }
                    }
                };
                tokio::pin!(status_fut);
                if let Some(dl) = cancel_deadline {
                    tokio::time::timeout_at(dl, &mut status_fut).await
                } else {
                    tokio::select! {
                        out = &mut status_fut => Ok(out),
                        _ = &mut stop_mid => {
                            let lease_dl = session.sweep.recover_lock().stop_deadline;
                            let dl = *cancel_deadline.get_or_insert_with(|| {
                                lease_dl.unwrap_or_else(|| {
                                    tokio::time::Instant::now() + std::time::Duration::from_secs(10)
                                })
                            });
                            tokio::time::timeout_at(dl, &mut status_fut).await
                        }
                    }
                }
            };

            match status_outcome {
                Err(_) => {
                    let msg = poll_err.unwrap_or_else(|| "取消任务超时，已终止后台求解进程".into());
                    session.sweep.recover_lock().stop_error = Some(msg.clone());
                    session.force_terminate_generation(generation).await;
                    break Err(msg);
                }
                Ok((_, Ok(st))) => {
                    let st_name = st["state"].as_str().unwrap_or("");
                    if !matches!(st_name, "submitted" | "running") {
                        break match poll_err {
                            Some(e) => Err(e),
                            None => Ok(st_name.to_owned()),
                        };
                    }
                    if let Some(dl) = cancel_deadline {
                        if tokio::time::Instant::now() >= dl {
                            let msg = poll_err
                                .unwrap_or_else(|| "取消任务超时，已终止后台求解进程".into());
                            session.sweep.recover_lock().stop_error = Some(msg.clone());
                            session.force_terminate_generation(generation).await;
                            break Err(msg);
                        }
                    }
                }
                Ok((still_busy, Err(e))) => {
                    if poll_err.is_none() {
                        poll_err = Some(e.clone());
                    }
                    if !still_busy {
                        session.clear_prompt_generation(generation);
                        break Err(poll_err.unwrap_or(e));
                    }
                    let dl = *cancel_deadline.get_or_insert_with(|| {
                        tokio::time::Instant::now() + std::time::Duration::from_secs(10)
                    });
                    if !settle_cancelled_worker(&session, generation, Some(&job_id), dl).await {
                        session.sweep.recover_lock().stop_error =
                            Some("取消任务超时，已终止后台求解进程".into());
                    }
                    break Err(poll_err.unwrap_or(e));
                }
            }
        };

        if let Some(bind_err) = binding_failed {
            finish_point("failed", Some(&bind_err));
            final_state = "failed";
            final_msg = Some(bind_err);
            break;
        }

        let term = match terminal_state {
            Ok(s) => s,
            Err(err) => {
                finish_point("failed", Some(&err));
                final_state = "failed";
                final_msg = Some(err);
                break;
            }
        };

        match term.as_str() {
            "completed" => {
                // Seal FactSet/v1 (origin="binding") and verify write succeeds before marking completed.
                let facts_res = match session.current(generation).await {
                    Ok(mut w) => match w.report_lookup(req_id).await {
                        Ok(hit) if hit["found"] == true => {
                            let ver = hit["row_version"].as_u64().unwrap_or(0);
                            let r = Reference {
                                number,
                                job_id: job_id.clone(),
                                row_version: ver,
                                expected_result_id: None,
                                expected_sha256: None,
                            };
                            r.read(&mut w).await
                        }
                        Ok(_) => Err("未查到已完成任务记录".into()),
                        Err(e) => Err(e),
                    },
                    Err(e) => Err(e),
                };
                let seal_res = match facts_res {
                    Ok(facts_val) => {
                        let _gate = actor.threads.lock().await;
                        match journal::open_latest(&root, &thread_id) {
                            Ok(mut row) => {
                                if let Err(e) = sweep::verify_approved_point(
                                    &row,
                                    &approved.plan.sweep_id,
                                    &approved.plan.sweep_hash,
                                    pos,
                                    pt_idx,
                                    &point.view.proposal_hash,
                                    req_id,
                                ) {
                                    Err(e)
                                } else {
                                    let already_sealed = row.events.iter().any(|e| {
                                        e.kind == Kind::Evidence
                                            && journal::data(e).ok().is_some_and(|set| {
                                                set["origin"] == "binding"
                                                    && set["runs"][0]["job_id"] == job_id
                                            })
                                    });
                                    if already_sealed {
                                        Ok(())
                                    } else {
                                        document::record(
                                            &root,
                                            &mut row,
                                            vec![facts_val],
                                            "binding",
                                        )
                                        .map(|_| ())
                                    }
                                }
                            }
                            Err(e) => Err(e),
                        }
                    }
                    Err(e) => Err(e),
                };
                match seal_res {
                    Ok(()) => {
                        finish_point("completed", None);
                    }
                    Err(err) => {
                        finish_point("failed", Some(&err));
                        if !continue_on_err {
                            final_state = "failed";
                            final_msg = Some(err);
                            break;
                        }
                    }
                }
            }
            "paused" => {
                // Preserve checkpoint and terminate the remaining sweep queue cleanly.
                finish_point("paused", None);
                final_state = "stopped";
                final_msg = Some("当前算例已暂停，已保留检查点并结束后续扫描点".into());
                break;
            }
            "cancelled" => {
                finish_point("cancelled", None);
                final_state = "stopped";
                break;
            }
            _ => {
                let msg = format!("第 {} 点求解未完成（状态：{term}）", pos + 1);
                finish_point("failed", Some(&msg));
                if !continue_on_err {
                    final_state = "failed";
                    final_msg = Some(msg);
                    break;
                }
            }
        }
    }

    // Mark remaining queued points as cancelled and publish final sweep state with bumped seq.
    let final_snap = {
        let mut lease = session.sweep.recover_lock();
        lease.frozen_for_close = false;
        lease.stop_requested = false;
        lease.submitting = false;
        lease.stop_deadline = None;
        if let Some(a) = lease.active.as_mut() {
            a.active_job_id = None;
            for pt in &mut a.points {
                if pt.state == "queued" || pt.state == "running" {
                    pt.state = "cancelled".into();
                }
            }
            let any_failed = a.points.iter().any(|p| p.state == "failed");
            let any_completed = a.points.iter().any(|p| p.state == "completed");
            a.state = if final_state == "completed" && any_failed && !any_completed {
                "failed".into()
            } else {
                final_state.into()
            };
            a.message = final_msg.or_else(|| {
                (final_state == "completed" && any_failed)
                    .then(|| "扫描结束，存在未成功点位，请核对表格状态".into())
            });
        }
        lease.bump()
    };
    if let Some(snap) = final_snap {
        emit_sweep_progress(&app, &snap);
    }
}

#[tauri::command]
pub async fn report_sweep_approve(
    app: tauri::AppHandle,
    session: State<'_, Session>,
    actor: State<'_, HarnessActor>,
    generation: u32,
    id: String,
    hash: String,
    sweep_id: String,
    sweep_hash: String,
    token: String,
    selected_indices: Vec<usize>,
    failure_policy: String,
) -> Reply<Value> {
    let (_slot, _gate) = actor.command().await?;
    let root = paths().v1.join("threads");
    let mut row = current(&root, &id, &hash)?;
    // Atomically verify idle worker and claim Session SweepLease under the worker lock so no
    // concurrent simulate / history_resume / single-case auto-solve can enter the gap.
    let (approved, snap, frozen_compute) = {
        let mut w = session.current(generation).await?;
        if !crate::study::try_complete_deferred_recovery(&session, &mut w).await? {
            return Err("工作区正在恢复记录，请稍后刷新状态。".into());
        }
        if w.close_prompt().is_some() {
            return Err("请先处理当前计算任务".into());
        }
        if session.sweep.recover_lock().occupied() {
            return Err("当前已有正在进行的参数扫描，请先等待完成或停止扫描".into());
        }
        let parent = actor
            .sweeps
            .lock()
            .await
            .peek(&row, generation)
            .filter(|p| p.sweep_id == sweep_id && p.sweep_hash == sweep_hash)
            .and_then(|p| p.base_run.clone());
        if let Some(parent) = parent {
            sweep::history_base(&mut w, &parent).await?;
        }
        let frozen_compute = w.freeze_compute().await?;
        let approved = actor.sweeps.lock().await.consume(
            &row,
            generation,
            &sweep_id,
            &sweep_hash,
            &token,
            selected_indices,
            failure_policy,
        )?;
        let snap = session.sweep.recover_lock().try_begin(&approved)?;
        (approved, snap, frozen_compute)
    };
    let write_res = journal::record(
        &root,
        &mut row,
        Kind::Sweep,
        json!({
            "format": "Sweep/v1",
            "phase": "approved",
            "sweep_id": approved.plan.sweep_id,
            "sweep_hash": approved.plan.sweep_hash,
            "selected_indices": approved.selected_indices,
            "failure_policy": approved.failure_policy,
            "point_requests": approved.point_requests,
        }),
    );
    if let Err(err) = write_res {
        session
            .sweep
            .recover_lock()
            .abort_sweep(generation, &sweep_id);
        return Err(err);
    }
    emit_sweep_progress(&app, &snap);
    let app_bg = app.clone();
    tauri::async_runtime::spawn(async move {
        run_sweep_background(app_bg, approved, frozen_compute).await;
    });
    Ok(json!({"hash": row.hash, "runtime": snap}))
}

#[tauri::command]
pub async fn report_sweep_stop(
    app: tauri::AppHandle,
    session: State<'_, Session>,
    generation: u32,
    sweep_id: String,
) -> Reply<bool> {
    // Bypass actor.foreground so stop always reaches the active sweep immediately,
    // using the single absolute deadline latched in request_stop.
    let requested = session
        .sweep
        .recover_lock()
        .request_stop(Some((&sweep_id, generation)));
    let Some((snap, active_job, was_submitting, dl)) = requested else {
        return Ok(false);
    };
    emit_sweep_progress(&app, &snap);
    let stop_res: Result<Reply<()>, tokio::time::error::Elapsed> =
        if let Some(target_job_id) = active_job {
            tokio::time::timeout_at(dl, async {
                let mut w = session.current(generation).await?;
                // Verify target job_id inside worker lock so a late stop from Sweep A never cancels Sweep B.
                let res = w.cancel_job(&target_job_id).await;
                session.set_prompt(generation, w.close_prompt());
                res.map(|_| ())
            })
            .await
        } else if was_submitting {
            // Synchronize with the in-flight submit holding the worker lock under the shared deadline.
            tokio::time::timeout_at(dl, async {
                let mut w = session.current(generation).await?;
                let latest_job = {
                    let lease = session.sweep.recover_lock();
                    lease
                        .active
                        .as_ref()
                        .filter(|a| a.sweep_id == sweep_id && a.generation == generation)
                        .and_then(|a| a.active_job_id.clone())
                };
                if let Some(jid) = latest_job {
                    let res = w.cancel_job(&jid).await;
                    session.set_prompt(generation, w.close_prompt());
                    res.map(|_| ())
                } else {
                    Ok(())
                }
            })
            .await
        } else {
            Ok(Ok(()))
        };

    // Inspect and record stop_error atomically in a single SweepLease lock scoped to (sweep_id, generation).
    // Worker force-termination belongs exclusively to `run_sweep_background` while it still owns the
    // SweepLease, so a late stop call from Sweep A can never terminate a same-generation successor Sweep B.
    let mut lease = session.sweep.recover_lock();
    let is_target = lease
        .active
        .as_ref()
        .is_some_and(|a| a.sweep_id == sweep_id && a.generation == generation);
    let still_active = is_target
        && lease
            .active
            .as_ref()
            .is_some_and(|a| matches!(a.state.as_str(), "running" | "stopping"));
    let shared_err = if is_target {
        lease.stop_error.clone()
    } else {
        None
    };
    match stop_res {
        Err(_) => {
            let msg = shared_err.unwrap_or_else(|| "停止扫描超时，请核对运行状态".into());
            if still_active {
                lease.stop_error.get_or_insert_with(|| msg.clone());
            }
            Err(msg)
        }
        Ok(Err(e)) => Err(shared_err.unwrap_or(e)),
        Ok(Ok(())) => {
            if let Some(err) = shared_err {
                Err(err)
            } else if still_active && tokio::time::Instant::now() >= dl {
                let msg = "停止扫描超时，请核对运行状态".to_string();
                lease.stop_error.get_or_insert_with(|| msg.clone());
                Err(msg)
            } else {
                Ok(true)
            }
        }
    }
}

#[tauri::command]
pub async fn report_sweep_status(session: State<'_, Session>) -> Reply<Value> {
    let snap = session.sweep.recover_lock().active.clone();
    Ok(json!(snap))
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
    if session.sweep.recover_lock().active_thread() == Some(id.as_str()) {
        let latest = journal::open_latest(&root, &id)?;
        return Ok(json!({"hash": latest.hash, "attempts": [], "next_seq": null}));
    }
    let mut row = current(&root, &id, &hash)?;
    let mut w = session.current(generation).await?;
    actor.pending_sweep(&row, generation).await?;
    submission::reconcile(&mut w, &root, &mut row, after_seq.unwrap_or_default()).await
}
pub(super) fn decorate_report_facts(mut run: Value) -> Value {
    let legacy = !run
        .get("calibration_evidence")
        .is_some_and(|v| !v.is_null());
    run["physics_label"] = json!(facts::physics_label(&run));
    if let Some(note) = facts::legacy_co2_note(&run) {
        run["physics_note"] = json!(note);
    }
    if legacy {
        run["read_only"] = json!(true);
        run["calibration_evidence"] = Value::Null;
    }
    run
}

#[tauri::command]
pub async fn report_facts(
    session: State<'_, Session>,
    generation: u32,
    reference: Reference,
) -> Reply<Value> {
    let mut w = session.current(generation).await?;
    let run = reference.read(&mut w).await?;
    Ok(decorate_report_facts(run))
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
    actor.pending_sweep(&row, generation).await?;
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
    if session.sweep.recover_lock().active_thread() == Some(id.as_str()) {
        return Err(SWEEP_BUSY.into());
    }
    let root = paths().v1.join("threads");
    let mut row = current(&root, &id, &hash)?;
    actor.pending_sweep(&row, generation).await?;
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
    if session.sweep.recover_lock().active_thread() == Some(id.as_str()) {
        return Err(SWEEP_BUSY.into());
    }
    let root = paths().v1.join("threads");
    let mut row = current(&root, &id, &hash)?;
    actor.pending_sweep(&row, generation).await?;
    if gate.peek(&row, generation).is_some() {
        return Err(BUSY.into());
    }
    let index = sweep_data::Index::read(&row, row.seq)?;
    if index.owns_job(&reference.job_id) {
        return Err("扫描点仅由宿主执行或对账封存".into());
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
    let row = {
        let _gate = actor.threads.lock().await;
        journal::access(&paths().v1.join("threads"), &id, &hash, None)?
    };
    let set = actor.checked_set(&session, generation, &row, seq).await?;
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
    let row = {
        let gate = actor.threads.lock().await;
        let row = current(&root, &req.id, &req.hash)?;
        actor.pending_sweep(&row, req.generation).await?;
        if gate.peek(&row, req.generation).is_some() {
            return Err(BUSY.into());
        }
        row
    };
    let set = actor
        .checked_set(&session, req.generation, &row, req.seq)
        .await?;
    let raw = bytes.clone();
    let view = req.view.clone();
    let event = tauri::async_runtime::spawn_blocking(move || {
        super::assets::prepare(&set, req.column, view, &raw)
    })
    .await
    .map_err(|_| super::IO)??;
    let gate = actor.threads.lock().await;
    let row = current(&root, &req.id, &req.hash)?;
    actor.pending_sweep(&row, req.generation).await?;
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
    if session.sweep.recover_lock().active_thread() == Some(entry.request.id.as_str()) {
        return Err(SWEEP_BUSY.into());
    }
    let root = paths().v1.join("threads");
    let mut row = current(&root, &entry.request.id, &entry.request.hash)?;
    actor.pending_sweep(&row, generation).await?;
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

impl HarnessActor {
    async fn checked_set(
        &self,
        session: &Session,
        generation: u32,
        row: &Summary,
        seq: u64,
    ) -> Reply<Value> {
        let set = document::lookup(row, seq)?;
        if set["origin"] == "binding" && row.events.iter().any(|e| e.kind == Kind::Sweep) {
            let index = sweep_data::Index::read(row, row.seq)?;
            if let Some(key) = index.source_key(row, &set) {
                let p = index.project(session, generation, &key).await?;
                if !p.verified.iter().any(|s| s.set == set) {
                    return Err("扫描点原件尚未复核".into());
                }
                self.snapshot(session, generation, &key).await?;
                return Ok(set);
            }
        }
        document::verify(session, generation, &set).await?;
        Ok(set)
    }

    async fn pending_sweep(&self, row: &Summary, generation: u32) -> Reply<()> {
        if self.sweeps.lock().await.peek(row, generation).is_some() {
            return Err(PENDING_SWEEP.into());
        }
        Ok(())
    }
    async fn snapshot(
        &self,
        session: &Session,
        generation: u32,
        key: &sweep_data::Key,
    ) -> Reply<Summary> {
        drop(session.current(generation).await?);
        let _guard = self.threads.lock().await;
        let row = current(&paths().v1.join("threads"), &key.id, &key.hash)?;
        if key.through_seq == 0 || key.through_seq > row.seq {
            return Err(sweep_data::STALE.into());
        }
        Ok(row)
    }
    async fn project(
        &self,
        session: &Session,
        generation: u32,
        key: &sweep_data::Key,
    ) -> Reply<sweep_data::Projected> {
        let row = self.snapshot(session, generation, key).await?;
        let index = sweep_data::Index::read(&row, key.through_seq)?;
        drop(row);
        let projected = index.project(session, generation, key).await?;
        self.snapshot(session, generation, key).await?;
        Ok(projected)
    }
}
fn stable(session: &Session) -> Reply<()> {
    if session.sweep.recover_lock().occupied() {
        return Err(SWEEP_BUSY.into());
    }
    Ok(())
}

#[tauri::command]
pub async fn report_sweep_data(
    actor: State<'_, HarnessActor>,
    session: State<'_, Session>,
    generation: u32,
    request: sweep_data::Data,
) -> Reply<Value> {
    Ok(actor
        .project(&session, generation, &request.key)
        .await?
        .view)
}

#[tauri::command]
pub async fn report_sweep_discard(
    actor: State<'_, HarnessActor>,
    session: State<'_, Session>,
    generation: u32,
    request: sweep_data::Data,
) -> Reply<()> {
    let (_slot, _gate) = actor.command().await?;
    drop(session.current(generation).await?);
    let key = request.key;
    let row = current(&paths().v1.join("threads"), &key.id, &key.hash)?;
    let mut sweeps = actor.sweeps.lock().await;
    if key.through_seq != row.seq {
        return Err(sweep_data::STALE.into());
    }
    sweeps.discard(&row, generation, &key.sweep_id, &key.sweep_hash)?;
    Ok(())
}

#[tauri::command]
pub async fn report_sweep_inspect(
    actor: State<'_, HarnessActor>,
    session: State<'_, Session>,
    generation: u32,
    request: sweep_data::Inspect,
) -> Reply<Value> {
    let _slot = actor.foreground.try_lock().map_err(|_| BUSY)?;
    stable(&session)?;
    let p = actor.project(&session, generation, &request.key).await?;
    p.fresh(&request.view_digest)?;
    let run = p.sample(request.index)?;
    let r = document::reference(run)?;
    let opened = session
        .current(generation)
        .await?
        .open_bound(r.job_id, r.row_version, Some(run))
        .await?;
    actor.snapshot(&session, generation, &request.key).await?;
    Ok(opened)
}

#[tauri::command]
pub async fn report_sweep_save(
    window: tauri::WebviewWindow,
    actor: State<'_, HarnessActor>,
    session: State<'_, Session>,
    generation: u32,
    request: sweep_chart::Save,
) -> Reply<Value> {
    let _dialog = session
        .dialog
        .try_lock()
        .map_err(|_| "请先关闭文件对话框")?;
    stable(&session)?;
    let first = actor.project(&session, generation, &request.key).await?;
    first.fresh(&request.view_digest)?;
    sweep_chart::selected(&first.view, &request.choice)?;
    let kind = request.format.kind();
    let Some(path) = crate::save::choose(&window, true, kind).await? else {
        return Ok(Value::Null);
    };
    let _slot = actor.foreground.try_lock().map_err(|_| BUSY)?;
    stable(&session)?;
    let p = actor.project(&session, generation, &request.key).await?;
    p.fresh(&request.view_digest)?;
    let (bytes, digest) = tauri::async_runtime::spawn_blocking(move || {
        sweep_chart::render(&p.view, &request.choice, request.format)
    })
    .await
    .map_err(|_| super::IO)??;
    actor.snapshot(&session, generation, &request.key).await?;
    let label = path
        .file_name()
        .and_then(|n| n.to_str())
        .ok_or("文件名无效")?;
    crate::save::write(&path, kind, &bytes)?;
    Ok(json!({"label":label,"bytes":bytes.len(),"sha256":digest}))
}

#[tauri::command]
pub async fn report_sweep_analyze(
    window: tauri::WebviewWindow,
    actor: State<'_, HarnessActor>,
    session: State<'_, Session>,
    generation: u32,
    request: sweep_data::Analyze,
) -> Reply<Value> {
    let _slot = actor.foreground.try_lock().map_err(|_| BUSY)?;
    stable(&session)?;
    let slot = actor.begin(request.request_id.clone())?;
    let root = paths().v1.join("threads");
    let (entry, key) = actor.credentials(&request.provider_id).await?;
    entry.service.check_turn_protocol()?;
    if entry.service.model.is_empty() {
        return Err("请先选择模型".into());
    }
    let loaded = {
        let _guard = actor.memory.lock().await;
        memory::load_active(&paths().v1)?
    };
    let p = actor.project(&session, generation, &request.key).await?;
    p.fresh(&request.view_digest)?;
    slot.1.check()?;
    let mut row = actor.snapshot(&session, generation, &request.key).await?;
    let mut gate = actor.threads.lock().await;
    if gate.peek(&row, generation).is_some() {
        return Err("请先处理当前提案".into());
    }
    actor.pending_sweep(&row, generation).await?;
    let (prompt, claims, text) = p.analysis(&row, loaded.snapshot.as_ref())?;
    let turn = window_turn(
        &session,
        generation,
        &root,
        entry,
        key,
        slot.1.clone(),
        window,
        &request.request_id,
    )?;
    let msg = Message {
        id: row.id.clone(),
        hash: row.hash.clone(),
        request_id: request.request_id,
        provider_id: request.provider_id,
        text,
        references: vec![],
        direct: false,
    };
    slot.1.check()?;
    journal::record(
        &root,
        &mut row,
        Kind::User,
        json!({"text":msg.text,"references":[]}),
    )?;
    let result = turn
        .respond(
            &mut row,
            &mut gate,
            None,
            &msg,
            None,
            prompt,
            claims,
            None,
            &loaded,
            Some(&p),
        )
        .await;
    if let Err(e) = &result {
        let kind = if e == transport::CANCEL {
            Kind::Cancelled
        } else {
            Kind::Error
        };
        let _ = journal::record(
            &root,
            &mut row,
            kind,
            json!({"message":"本次扫描解读未完成"}),
        );
    }
    result
}

struct Preview {
    generation: u32,
    options: export::Options,
    stop: tokio::sync::watch::Sender<bool>,
    result: tokio::sync::OnceCell<Reply<Value>>,
}

#[derive(Default)]
struct ExportPreviews {
    latest: std::sync::Mutex<Weak<Preview>>,
    running: Mutex<()>,
}

impl ExportPreviews {
    fn request(&self, generation: u32, options: export::Options) -> Arc<Preview> {
        let mut latest = self.latest.recover_lock();
        if let Some(previous) = latest.upgrade() {
            if generation == previous.generation && options == previous.options {
                return previous;
            }
            previous.stop.send_replace(true);
        }
        let next = Arc::new(Preview {
            generation,
            options,
            stop: tokio::sync::watch::channel(false).0,
            result: tokio::sync::OnceCell::new(),
        });
        *latest = Arc::downgrade(&next);
        next
    }

    async fn run<F: std::future::Future<Output = Reply<Value>>>(
        &self,
        preview: &Preview,
        work: impl FnOnce(export::Options, export::PreviewStop) -> F,
    ) -> Reply<Value> {
        preview
            .result
            .get_or_init(|| async {
                let mut signal = preview.stop.subscribe();
                // Only cancel the wait for the slot. Drain each Worker RPC before stopping.
                let _slot = tokio::select! {
                    biased;
                    _ = signal.wait_for(|stop| *stop) => return Err(export::SUPERSEDED.into()),
                    guard = self.running.lock() => guard,
                };
                let stop = export::PreviewStop(Some(signal));
                stop.check()?;
                let result = work(preview.options.clone(), stop.clone()).await;
                let mut latest = self.latest.recover_lock();
                stop.check()?;
                // Detach the result before another request can join it.
                *latest = Weak::new();
                result
            })
            .await
            .clone()
    }
}

async fn export_snapshot(
    actor: &HarnessActor,
    session: &Session,
    generation: u32,
    request: export::Options,
    stop: export::PreviewStop,
) -> Reply<export::Output> {
    drop(session.current(generation).await?);
    stable(session)?;
    let root = paths().v1.join("threads");
    let row = {
        let _gate = actor.threads.lock().await;
        stop.check()?;
        current(&root, &request.id, &request.hash)?
    };
    let (id, hash) = (row.id.clone(), row.hash.clone());
    let out = export::freeze(&root, row, request, session, generation, stop.clone()).await?;
    stop.check()?;
    stable(session)?;
    drop(session.current(generation).await?);
    let _gate = actor.threads.lock().await;
    stop.check()?;
    current(&root, &id, &hash)?;
    Ok(out)
}
async fn preview_export(
    session: &Session,
    actor: &HarnessActor,
    generation: u32,
    request: export::Options,
) -> Reply<Value> {
    let preview = {
        // A delayed request from an old generation must not stop the new preview.
        let _worker = session.current(generation).await?;
        actor.previews.request(generation, request)
    };
    actor
        .previews
        .run(&preview, |options, stop| async {
            Ok(export_snapshot(actor, session, generation, options, stop)
                .await?
                .meta)
        })
        .await
}
#[tauri::command]
pub async fn report_export_preview(
    session: State<'_, Session>,
    actor: State<'_, HarnessActor>,
    generation: u32,
    request: export::Options,
) -> Reply<Value> {
    preview_export(&session, &actor, generation, request).await
}
#[tauri::command]
pub async fn report_export(
    window: tauri::WebviewWindow,
    session: State<'_, Session>,
    actor: State<'_, HarnessActor>,
    generation: u32,
    request: export::Options,
) -> Reply<Value> {
    let _dialog = session
        .dialog
        .try_lock()
        .map_err(|_| "请先关闭文件对话框")?;
    drop(session.current(generation).await?);
    stable(&session)?;
    let kind = request.kind();
    let Some(path) = crate::save::choose(&window, true, kind).await? else {
        return Ok(Value::Null);
    };
    let _slot = actor.foreground.try_lock().map_err(|_| BUSY)?;
    let mut out =
        export_snapshot(&actor, &session, generation, request, Default::default()).await?;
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
    let last = actor.usage.recover_lock().get(&id).cloned();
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
    if session.sweep.recover_lock().active_thread() == Some(id.as_str()) {
        return Err(SWEEP_BUSY.into());
    }
    let slot = actor.begin(request_id)?;
    drop(session.current(generation).await?);
    let root = paths().v1.join("threads");
    let mut row = current(&root, &id, &hash)?;
    actor.pending_sweep(&row, generation).await?;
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
    let last = actor.usage.recover_lock().get(&id).cloned();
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
    let summary = memory::scrub_echo(&summary, loaded_memory.snapshot.as_ref());
    let Some(data) = compaction::commit(&root, &mut row, &plan, "manual", summary, mode)? else {
        return Err("当前无可归档的工况台账或模型摘要，已保留完整原文".into());
    };
    actor.usage.recover_lock().remove(&row.id);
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
    if actor.current.recover_lock().is_some() {
        return Err(BUSY.into());
    }
    let v1 = paths().v1.clone();
    let view = tauri::async_runtime::spawn_blocking(move || {
        memory::save(&v1, enabled, content, expected_digest)
    })
    .await
    .map_err(|_| super::IO)??;
    actor.usage.recover_lock().clear();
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
