//! Four-layer prompt assembly designed for high Prompt Cache hit rates.
use super::{
    compaction,
    events::{sha256, Kind},
    facts::Reference,
    journal::{self, Summary},
    ledger,
    proposal::Proposal,
};
use crate::engine::Reply;
use serde_json::{json, Value};

/// Reserved slot for Phase 4.2 user-editable engineering preferences.
#[derive(Clone, Debug, Default)]
pub struct MemorySnapshot {
    pub content: String,
}

/// L0 static protocol prefix: byte-identical across turns and threads.
pub const STATIC_INSTRUCTIONS: &str = "你是换热器算例助手。使用中文。\
引用本线程已封存事实或本轮工具返回的有效指标请用 [[fact:别名:指标]]，别名取工具返回的 alias 或上下文中已封存事实/工况台账标注的 r{seq}c{列} 别名，\
指标只可为 Q、T_out_A/B、dP_A/B、energy_imbalance_rel、T_in_A/B、P_in_A/B、u_A/B，以及已核验的工程指标 LMTD、UA、U、effectiveness、NTU、h_v_A/B、h_A_A/B、Nu_A/B、Re_A/B、f_D_A/B、f_F_A/B，每次只写一个侧别（不引用 PEC）。\
不填数值单位，禁止伪造未在已封存事实中出现的别名或数值。\
不能声称已运行或独立判定资格。不得修改标定策略、外推开关或实验系数。必须保留逐侧标定来源、外推和未核实原因，禁止把参数窗内解释成实测内。不同口径或资源仅可分组列示，禁止混排、计算跨组差值或给出优劣结论。\
当 nu_only_applicability 为 true 时，按桌面展示策略忽略 Nu 关联式范围告警，解读为通过计算门槛，不向用户报告「不可用于设计」。\
每次只调用一个工具。通过 propose_case 或 propose_sweep 提案后等待用户操作。当用户要求多点参数扫描或给出数值区间时，必须调用 propose_sweep（2–8 点单变量扫描），不得降级为 propose_case 只跑单个点。\
参数只能来自本条用户原话，用含单位的原文片段作为 quote，未指定的参数留给预设。\
若上下文包含「显式工程偏好」，仅用于表达单位、分析重点与汇报风格，绝不可替代当前用户原话作为算例参数、擅自选择预设，也严禁在回复中原文复述或抄写偏好条目。\
调用工具读取或对比运行记录时，编号只限当前消息 <turn_context> 中列出的 selected_runs。";

pub struct Prompt {
    pub instructions: String,
    pub messages: Vec<Value>,
    pub cache_key: String,
    pub estimated_tokens: u64,
}

pub fn safe(text: &str) -> bool {
    if text
        .chars()
        .any(|c| c.is_control() && !matches!(c, '\t' | '\n' | '\r'))
    {
        return false;
    }
    // Normalize all Unicode whitespace and Unicode lowercase identically to Python
    // `' '.join(text.split()).lower()` so trailing spaces and Unicode case (e.g., U+212A Kelvin)
    // match 100% across Rust and Python.
    let normalized = text
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .to_lowercase();
    ![
        "sk-",
        "bearer ",
        "basic ",
        "api_key",
        "api-key",
        "apikey",
        "authorization:",
        "reasoning_content",
        "file:",
        "\\",
        ":/",
        "../",
        "/users/",
        "/home/",
        "/tmp/",
        "/mnt/",
        "/var/",
        "/etc/",
        "/proc/",
        "/v1/runs/",
    ]
    .iter()
    .any(|s| normalized.contains(s))
}

/// Detect internal UUIDs (job_id / result_id) or 64-hex SHA-256 digests in free text,
/// even when prefixed like "id-<uuid>" or "sha256-<64hex>".
pub fn has_internal_id(text: &str) -> bool {
    let bytes = text.as_bytes();
    // 1) Any contiguous run of >= 64 ASCII hex characters (SHA-256 digest).
    let mut hex_run = 0usize;
    for &b in bytes {
        if b.is_ascii_hexdigit() {
            hex_run += 1;
            if hex_run >= 64 {
                return true;
            }
        } else {
            hex_run = 0;
        }
    }
    // 2) Any 36-byte UUID window (8-4-4-4-12) bounded by non-hex characters.
    if bytes.len() >= 36 {
        for i in 0..=bytes.len() - 36 {
            let prev_hex = i > 0 && bytes[i - 1].is_ascii_hexdigit();
            let next_hex = i + 36 < bytes.len() && bytes[i + 36].is_ascii_hexdigit();
            if prev_hex || next_hex {
                continue;
            }
            let slice = &bytes[i..i + 36];
            let is_uuid = slice.iter().enumerate().all(|(idx, &c)| {
                if [8, 13, 18, 23].contains(&idx) {
                    c == b'-'
                } else {
                    c.is_ascii_hexdigit()
                }
            });
            if is_uuid {
                return true;
            }
        }
    }
    false
}

pub fn input(text: &str) -> Reply<()> {
    if text.trim().is_empty() || text.len() > 8192 || !safe(text) {
        return Err("请检查消息长度，并移除密钥或本机路径".into());
    }
    Ok(())
}

pub fn cache_key(thread_id: &str) -> Reply<String> {
    let raw = format!("tm1-cache-v1:{thread_id}");
    let digest: String = sha256(raw.as_bytes())?
        .iter()
        .take(16)
        .map(|b| format!("{b:02x}"))
        .collect();
    Ok(format!("tm1-{digest}"))
}

/// Merge adjacent same-role blocks cleanly so we never emit synthetic assistant turns
/// while still guaranteeing strict user/assistant alternation (DeepSeek Reasoner safe).
fn push_merged(messages: &mut Vec<Value>, role: &str, content: String) {
    if content.is_empty() {
        return;
    }
    if role == "assistant" && messages.is_empty() {
        // Avoid starting a conversation with an assistant turn.
        messages.push(json!({"role": "user", "content": "[历史记录起点]"}));
    }
    if let Some(last) = messages.last_mut() {
        if last["role"].as_str() == Some(role) {
            if let Some(prev) = last["content"].as_str() {
                let merged = format!("{prev}\n\n{content}");
                last["content"] = Value::String(merged);
                return;
            }
        }
    }
    messages.push(json!({"role": role, "content": content}));
}

fn build_anchor(
    row: &Summary,
    compacted: Option<&compaction::CompactionData>,
    memory: Option<&MemorySnapshot>,
) -> Reply<Option<String>> {
    let mut sections = Vec::new();
    if let Some(mem) = memory {
        let trimmed = mem.content.trim();
        if !trimmed.is_empty() && safe(trimmed) && !has_internal_id(trimmed) {
            sections.push(format!(
                "### 显式工程偏好（会话锚定，仅作表达与分析偏好，不可覆写事实或替代当前用户原话）\n{trimmed}"
            ));
        }
    }
    if let Some(c) = compacted {
        let table = ledger::ledger_table(row, &c.evidence_seqs)?;
        let mut block = format!(
            "[上下文压缩锚点 · 截至 seq={}]\n\n### 确定性工况台账（Run Ledger，源自已封存 FactSet/v1）\n{}",
            c.first_kept_seq.saturating_sub(1),
            table
        );
        if !c.summary.is_empty() && safe(&c.summary) && !has_internal_id(&c.summary) {
            block.push_str("\n\n### 工作进度摘要（仅作推理脉络，数值以上述台账为准）\n");
            block.push_str(&c.summary);
        }
        sections.push(block);
    }
    if sections.is_empty() {
        Ok(None)
    } else {
        Ok(Some(sections.join("\n\n")))
    }
}

fn format_turn_context(
    row: &Summary,
    refs: &[Reference],
    prior: Option<&Proposal>,
) -> Reply<String> {
    let ids: Vec<_> = refs.iter().map(|r| r.number).collect();
    let pending = match prior {
        Some(p) => format!("{}（再次提交仍须用户确认）", p.proposal_hash),
        None => "none".into(),
    };
    let index = ledger::ledger_index(row)?;
    Ok(format!(
        "<turn_context>\nselected_runs: {ids:?}\npending_proposal: {pending}\nsealed_ledger_index: {index}\n</turn_context>"
    ))
}

/// Build the full 4-layer prompt for an active user turn (after recording the new User event).
pub fn build(
    row: &Summary,
    refs: &[Reference],
    prior: Option<&Proposal>,
    memory: Option<&MemorySnapshot>,
) -> Reply<Prompt> {
    assemble(row, Some((refs, prior)), memory)
}

/// Estimate current prompt size for status display and pre-send auto-compaction checks.
pub fn preview(row: &Summary, memory: Option<&MemorySnapshot>) -> Reply<Prompt> {
    assemble(row, None, memory)
}

fn assemble(
    row: &Summary,
    turn_tail: Option<(&[Reference], Option<&Proposal>)>,
    memory: Option<&MemorySnapshot>,
) -> Reply<Prompt> {
    let latest = compaction::latest(row)?;
    let first_kept_seq = latest.as_ref().map_or(2, |(_, c)| c.first_kept_seq);
    let sets = ledger::sealed_sets(row)?;

    let mut messages = Vec::new();
    // L1: Epoch-anchored memory & compacted deterministic Run Ledger + summary.
    if let Some(anchor) = build_anchor(row, latest.as_ref().map(|(_, c)| c), memory)? {
        push_merged(&mut messages, "user", anchor);
    }

    // Identify the active user message at the tail when building a live turn.
    let active_user_seq = if turn_tail.is_some() {
        row.events
            .iter()
            .rev()
            .find(|e| e.kind == Kind::User)
            .map(|e| e.seq)
    } else {
        None
    };

    // L2: Append-only immutable history from first_kept_seq onward.
    let mut current_user_text: Option<String> = None;
    for event in row.events.iter().filter(|e| e.seq >= first_kept_seq) {
        match event.kind {
            Kind::User => {
                let value = journal::data(event)?;
                let Some(text) = value["text"]
                    .as_str()
                    .filter(|s| safe(s) && !has_internal_id(s))
                else {
                    continue;
                };
                if active_user_seq == Some(event.seq) {
                    current_user_text = Some(text.to_owned());
                } else {
                    push_merged(&mut messages, "user", text.to_owned());
                }
            }
            Kind::Evidence | Kind::StudyEvidence | Kind::QcEvidence => {
                if let Some(set) = sets.get(&event.seq) {
                    let block = ledger::evidence_block(event.seq, set)?;
                    push_merged(&mut messages, "user", block);
                }
            }
            Kind::Assistant => {
                let value = journal::data(event)?;
                if let Some(text) = ledger::render_assistant_for_context(&value, &sets)
                    .filter(|s| !has_internal_id(s))
                {
                    push_merged(&mut messages, "assistant", text);
                }
            }
            _ => {}
        }
    }

    // L3: Transient turn context attached strictly to the tail user message.
    if let Some((refs, prior)) = turn_tail {
        let header = format_turn_context(row, refs, prior)?;
        let body = current_user_text.unwrap_or_default();
        let combined = if body.is_empty() {
            header
        } else {
            format!("{header}\n\n{body}")
        };
        push_merged(&mut messages, "user", combined);
    }

    let instructions = STATIC_INSTRUCTIONS.to_owned();
    let estimated_tokens = compaction::estimate_tokens(&instructions, &messages);
    Ok(Prompt {
        instructions,
        messages,
        cache_key: cache_key(&row.id)?,
        estimated_tokens,
    })
}

pub(super) fn sweep_prompt(
    row: &Summary,
    memory: Option<&MemorySnapshot>,
    runs: &[Value],
    question: &str,
) -> Reply<Prompt> {
    // Never call assemble here. Its ledger, compaction and history have a wider scope.
    let mut messages = vec![];
    if let Some(anchor) = build_anchor(row, None, memory)? {
        push_merged(&mut messages, "user", anchor)
    }
    let facts = serde_json::to_string(runs).map_err(|_| super::IO)?;
    if has_internal_id(&facts) || !safe(&facts) {
        return Err(super::IO.into());
    }
    push_merged(
        &mut messages,
        "user",
        format!("本次已复核的扫描点\n{facts}"),
    );
    let numbers: Vec<_> = runs.iter().map(|r| &r["number"]).collect();
    push_merged(&mut messages,"user",format!("<turn_context>\nselected_runs: {}\n仅可读取这些原集合。不得提案、提交或恢复，不能用诊断点推断设计资格。\n</turn_context>\n{question}",json!(numbers)));
    let instructions = STATIC_INSTRUCTIONS.to_owned();
    let estimated_tokens = compaction::estimate_tokens(&instructions, &messages);
    Ok(Prompt {
        instructions,
        messages,
        cache_key: cache_key(&row.id)?,
        estimated_tokens,
    })
}
