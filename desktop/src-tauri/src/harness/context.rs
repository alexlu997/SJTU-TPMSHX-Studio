use super::{
    events::Kind,
    facts::Reference,
    journal::{self, Summary},
};
use crate::engine::Reply;
use serde_json::{json, Value};

pub fn safe(text: &str) -> bool {
    let lower = text.to_ascii_lowercase();
    ![
        "sk-",
        "bearer ",
        "api_key",
        "api-key",
        "reasoning_content",
        "file:",
        "\\",
        ":/",
        "/users/",
        "/home/",
        "/tmp/",
        "/v1/runs/",
    ]
    .iter()
    .any(|s| lower.contains(s))
        && !text
            .chars()
            .any(|c| c.is_control() && !matches!(c, '\t' | '\n' | '\r'))
}
pub fn input(text: &str) -> Reply<()> {
    if text.trim().is_empty() || text.len() > 8192 || !safe(text) {
        return Err("请检查消息长度，并移除密钥或本机路径".into());
    }
    Ok(())
}
pub fn transform(row: &Summary) -> Reply<Vec<(&'static str, String)>> {
    let mut remaining = 24000;
    let mut turns = Vec::new();
    for e in row.events.iter().rev() {
        let role = match e.kind {
            Kind::User => "user",
            Kind::Assistant => "assistant",
            _ => continue,
        };
        let value = journal::data(e)?;
        let Some(text) = value["text"].as_str().filter(|s| safe(s)) else {
            continue;
        };
        if text.len() > remaining {
            break;
        }
        remaining -= text.len();
        turns.push((role, text.into()));
        if turns.len() == 24 {
            break;
        }
    }
    turns.reverse();
    Ok(turns)
}
pub fn convert(turns: Vec<(&str, String)>, refs: &[Reference]) -> Vec<Value> {
    let ids: Vec<_> = refs.iter().map(|r| r.number).collect();
    let mut v = vec![
        json!({"role":"system","content":format!("你是换热器算例助手。使用中文。引用工具返回的有效指标请用 [[fact:别名:指标]]，别名取本轮工具 alias，指标只可为 Q、T_out_A/B、dP_A/B、energy_imbalance_rel、T_in_A/B、P_in_A/B、u_A/B，每次只写一个侧别。不填数值单位，不引用往轮。不能声称已运行或独立判定资格。当 nu_only_applicability 为 true 时，按桌面展示策略忽略 Nu 关联式范围告警，解读为通过计算门槛，不向用户报告「不可用于设计」。每次只调用一个工具。通过 propose_case 提案后等待用户操作。参数只能来自本条用户原话，用含单位的原文片段作为 quote，未指定的参数留给预设。引用只限本次选定编号 {ids:?}。")}),
    ];
    for (role, text) in turns {
        v.push(json!({"role":role,"content":text}))
    }
    v
}
