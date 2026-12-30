//! Deterministic Run Ledger built strictly from sealed FactSet/v1 records.
use super::{
    claims::{self, alias_for},
    comparison::{self, METRICS},
    context,
    events::Kind,
    facts,
    journal::{self, Summary},
};
use crate::engine::Reply;
use serde_json::{json, Value};
use std::collections::{BTreeMap, HashMap};

pub fn sealed_sets(row: &Summary) -> Reply<HashMap<u64, Value>> {
    let mut sets = HashMap::new();
    for event in &row.events {
        if matches!(
            event.kind,
            Kind::Evidence | Kind::StudyEvidence | Kind::QcEvidence
        ) {
            sets.insert(event.seq, journal::data(event)?);
        }
    }
    Ok(sets)
}

fn fluid_label(kind: &str) -> &'static str {
    match kind {
        "air" => "空气",
        "water" => "水",
        "sco2" => "sCO2",
        "co2" => "CO2",
        _ => "未知",
    }
}

fn shape_text(run: &Value) -> String {
    run["actual_shape"]
        .as_array()
        .map(|arr| {
            arr.iter()
                .map(Value::to_string)
                .collect::<Vec<_>>()
                .join("x")
        })
        .unwrap_or_default()
}

fn topology_label(run: &Value) -> &'static str {
    match run["topology"].as_str() {
        Some("Gyroid") => "Gyroid",
        Some("Diamond") => "Diamond",
        _ => "未知",
    }
}

fn gate_label(run: &Value) -> &'static str {
    if comparison::eligible(run) {
        if run["nu_only_applicability"] == true {
            "通过(桌面忽略Nu超限)"
        } else {
            "通过"
        }
    } else if run["eligibility"] == "rejected" {
        "未通过"
    } else {
        "未核实"
    }
}

fn gate_short(run: &Value) -> &'static str {
    if comparison::eligible(run) {
        if run["nu_only_applicability"] == true {
            "通过(忽略Nu)"
        } else {
            "通过"
        }
    } else if run["eligibility"] == "rejected" {
        "未通过"
    } else {
        "未核实"
    }
}

fn metric_pair(run: &Value, key: &str) -> String {
    let m = &run["metrics"][key];
    let Some(v) = comparison::value(m) else {
        return "不可用".into();
    };
    let unit = m["unit"].as_str().unwrap_or("");
    if key == "energy_imbalance_rel" {
        format!("{:.4}%", v * 100.)
    } else if unit.is_empty() {
        format!("{v}")
    } else {
        format!("{v} {unit}")
    }
}

fn inlet_summary(run: &Value, side: &str) -> String {
    let inlet = &run["inlets"][side];
    let fluid = fluid_label(inlet["type"].as_str().unwrap_or(""));
    let t = &inlet["T_in_K"];
    let p = &inlet["P_in_Pa"];
    let u = &inlet["u_mps"];
    if inlet["control"].as_str() == Some("mass") {
        if let Some(m) = inlet["mass_flow_kg_s"].as_f64().filter(|v| v.is_finite()) {
            return format!("{fluid} T={t}K P={p}Pa m={m}kg/s(u={u}m/s)");
        }
    }
    format!("{fluid} T={t}K P={p}Pa u={u}m/s")
}

fn geom_summary(raw_run: &Value) -> String {
    let cell = raw_run["geometry"]["L_cell_mm"]
        .as_f64()
        .filter(|v| v.is_finite());
    let wall = raw_run["geometry"]["t_wall_mm"]
        .as_f64()
        .filter(|v| v.is_finite());
    match (cell, wall) {
        (Some(c), Some(w)) => format!(" cell={c}mm wall={w}mm"),
        (Some(c), None) => format!(" cell={c}mm"),
        (None, Some(w)) => format!(" wall={w}mm"),
        (None, None) => String::new(),
    }
}

fn physics(run: &Value) -> String {
    let Some(label) = run["physics_label"].as_str() else {
        return "口径未核实".into();
    };
    let mut text = label.to_owned();
    if let Some(c) = run.get("calibration") {
        for side in ["A", "B"] {
            let s = &c["sides"][side];
            let reasons = s["reasons"]
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(|r| r["code"].as_str())
                .collect::<Vec<_>>()
                .join("、");
            text.push_str(&format!(
                " {side}侧 阻力源 {} 换热 {} {}",
                s["source_fluid"], s["thermal_mode"], reasons
            ));
        }
    }
    text
}

fn run_line(seq: u64, col: usize, raw_run: &Value) -> String {
    // Strip all local identities, labels, and raw warnings before building text.
    let run = facts::projection(raw_run);
    let num = run["number"].as_u64().unwrap_or(0);
    let dim = run["dimension"].as_u64().unwrap_or(0);
    let topo = topology_label(&run);
    let alias = alias_for(seq, col);
    format!(
        "- #{num} (alias={alias}) | {dim}D {topo} {}{} | A:{} | B:{} | Q={}, T_out_A={}, T_out_B={}, dP_A={}, dP_B={}, imbal={} | 门槛:{}",
        shape_text(&run),
        geom_summary(raw_run),
        inlet_summary(&run, "A"),
        inlet_summary(&run, "B"),
        metric_pair(&run, "Q"),
        metric_pair(&run, "T_out_A"),
        metric_pair(&run, "T_out_B"),
        metric_pair(&run, "dP_A"),
        metric_pair(&run, "dP_B"),
        metric_pair(&run, "energy_imbalance_rel"),
        format!("{} · {}",gate_label(&run), physics(&run)),
    )
}

pub fn study_block(set: &Value) -> Reply<String> {
    let mut lines = Vec::new();
    let qc = set["format"] == "QcFactSet/v1";
    lines.push(
        if qc {
            "几何核查 · 封存记录，不授予建模许可"
        } else {
            "研究候选 · 各工况独立"
        }
        .to_owned(),
    );
    for i in 0..set["columns"].as_array().map_or(1, Vec::len) {
        let (c, alias) = claims::study_column(set, i).ok_or(super::IO)?;
        let p = &c["reference"]["pick"];
        let cond = p["condition_id"]
            .as_str()
            .filter(|s| context::safe(s) && !context::has_internal_id(s))
            .unwrap_or("已隐藏");
        let mut s = format!(
            "{alias} · 版本 {} · 行 {} · 工况 {cond} · {} / {}",
            p["key"]["ref"]["revision"],
            p["key"]["index"].as_u64().ok_or(super::IO)?,
            p["grid"].as_str().unwrap_or(""),
            p["variant"].as_str().unwrap_or("")
        );
        if qc {
            s.push_str(&format!(
                " · 状态 {} · 覆盖 {} · 失败 {} · 未决 {}",
                c["state"], c["coverage"], c["failures"], c["unresolved"]
            ));
        } else {
            s.push_str(&format!(
                " · {}D · {} · {} · 标定 {} · 设计资格 {} · 警告 {} 项",
                c["dimension"],
                c["topology"],
                c["policy"],
                c["calibration_evidence"]["status"]
                    .as_str()
                    .unwrap_or("未核验"),
                c["eligibility"],
                c["reasons"].as_array().map_or(0, Vec::len)
            ));
        }
        for key in c["metrics"].as_object().ok_or(super::IO)?.keys() {
            if let Some(m) = claims::study_metric(set, i, key) {
                s.push_str(&format!(
                    " · {key}={} {}",
                    m["value"],
                    m["unit"].as_str().unwrap_or("")
                ));
            } else {
                s.push_str(&format!(" · {key}=不可用"));
            }
        }
        lines.push(s);
    }
    if set["comparison"].is_object() {
        lines.push(if set["comparison"]["grouped_only"] == true {
            format!(
                "仅分组展示，差异因素 {}",
                set["comparison"]["changed_factors"]
            )
        } else {
            format!(
                "同组比较，首列为基准，差值及分侧 PEC {}",
                set["comparison"]["rows"]
            )
        });
    }
    Ok(lines.join("\n"))
}
fn study_tables(row: &Summary, seqs: Option<&[u64]>) -> Reply<Vec<String>> {
    let mut tables = Vec::new();
    let mut seen = std::collections::HashSet::new();
    for event in &row.events {
        if !matches!(event.kind, Kind::StudyEvidence | Kind::QcEvidence)
            || seqs.is_some_and(|s| !s.contains(&event.seq))
        {
            continue;
        }
        let v = journal::data(event)?;
        let identity = if event.kind == Kind::QcEvidence {
            json!([v["reference"], v["qc_sha256"]])
        } else {
            json!(v["columns"]
                .as_array()
                .ok_or(super::IO)?
                .iter()
                .map(|c| &c["reference"])
                .collect::<Vec<_>>())
        };
        if seen.insert(identity.to_string()) {
            tables.push(study_block(&v)?);
        }
    }
    Ok(tables)
}
pub fn evidence_block(seq: u64, set: &Value) -> Reply<String> {
    if matches!(
        set["format"].as_str(),
        Some("StudyFactSet/v1" | "QcFactSet/v1")
    ) {
        return study_block(set);
    }
    let origin = set["origin"].as_str().unwrap_or("evidence");
    let runs = set["runs"].as_array().ok_or(super::document::INVALID)?;
    let mut lines = Vec::with_capacity(runs.len() + 3);
    lines.push(format!("[已封存事实 FactSet/v1 seq={seq} origin={origin}]"));
    for (col, run) in runs.iter().enumerate() {
        lines.push(run_line(seq, col, run));
    }
    if let Some(diff) = set["comparison"].as_object() {
        if set["comparison"]["grouped_only"] == true {
            lines.push("标定口径或资源不同，仅可分组列示，禁止计算跨组差值或排名。".into());
            return Ok(lines.join("\n"));
        }
        let base = diff.get("baseline").and_then(Value::as_u64).unwrap_or(0);
        let mut diffs = Vec::new();
        if let Some(cols) = diff.get("columns").and_then(Value::as_array) {
            for col in cols.iter().skip(1) {
                let n = col["number"].as_u64().unwrap_or(0);
                let factors: Vec<_> = col["changed_factors"]
                    .as_array()
                    .map(|arr| arr.iter().filter_map(Value::as_str).collect())
                    .unwrap_or_default();
                let factors_text = if factors.is_empty() {
                    "无差异".into()
                } else {
                    factors.join("、")
                };
                diffs.push(format!("#{n} 变化[{factors_text}]"));
            }
        }
        let mut metric_deltas = Vec::new();
        if let Some(rows) = diff.get("rows").and_then(Value::as_array) {
            for row in rows {
                let key = row["metric"].as_str().unwrap_or("");
                if !METRICS.contains(&key) {
                    continue;
                }
                if let Some(cells) = row["cells"].as_array() {
                    for (i, cell) in cells.iter().enumerate().skip(1) {
                        if let Some(delta) = cell["delta"].as_f64() {
                            let num = runs.get(i).and_then(|r| r["number"].as_u64()).unwrap_or(0);
                            let rel = cell["relative_pct"]
                                .as_f64()
                                .map(|p| format!(" ({p:+.2}%)"))
                                .unwrap_or_default();
                            let suffix = if key == "energy_imbalance_rel" {
                                " 百分点"
                            } else {
                                ""
                            };
                            metric_deltas.push(format!("#{num} Δ{key}={delta:+.4}{suffix}{rel}"));
                        }
                    }
                }
            }
        }
        lines.push(format!("- 对比基准 #{base}: {}", diffs.join("；")));
        if !metric_deltas.is_empty() {
            lines.push(format!("- 对比差值: {}", metric_deltas.join("，")));
        }
    }
    Ok(lines.join("\n"))
}

fn latest_runs_by_number(
    row: &Summary,
    only_seqs: Option<&[u64]>,
) -> Reply<BTreeMap<u64, (u64, usize, Value)>> {
    let mut by_num = BTreeMap::new();
    for event in &row.events {
        if event.kind != Kind::Evidence {
            continue;
        }
        if let Some(allowed) = only_seqs {
            if allowed.binary_search(&event.seq).is_err() {
                continue;
            }
        }
        let set = journal::data(event)?;
        let runs = set["runs"].as_array().ok_or(super::document::INVALID)?;
        for (col, run) in runs.iter().enumerate() {
            let mut safe_run = facts::projection(run);
            if let (Some(c), Some(w)) = (
                run["geometry"]["L_cell_mm"]
                    .as_f64()
                    .filter(|v| v.is_finite()),
                run["geometry"]["t_wall_mm"]
                    .as_f64()
                    .filter(|v| v.is_finite()),
            ) {
                safe_run["geometry"] = serde_json::json!({"L_cell_mm": c, "t_wall_mm": w});
            }
            if let Some(num) = safe_run["number"].as_u64() {
                by_num.insert(num, (event.seq, col, safe_run));
            }
        }
    }
    Ok(by_num)
}

pub fn ledger_table(row: &Summary, evidence_seqs: &[u64]) -> Reply<String> {
    let extra = study_tables(row, Some(evidence_seqs))?;
    let by_num = latest_runs_by_number(row, Some(evidence_seqs))?;
    if by_num.is_empty() && !extra.is_empty() {
        return Ok(extra.join("\n"));
    }
    if by_num.is_empty() {
        return Ok("（尚无已封存工况事实）".into());
    }
    let mut lines = Vec::with_capacity(by_num.len() + 2);
    if let Some((_, _, run)) = by_num.values().next() {
        if let Some(e) = row
            .events
            .iter()
            .find(|e| e.kind == Kind::StudyEvidence && evidence_seqs.contains(&e.seq))
        {
            let set = journal::data(e)?;
            let diff = comparison::typed(&[
                comparison::Source::Workbench(run),
                comparison::Source::Candidate(&set["columns"][0]),
            ])?;
            lines.push(format!(
                "工作台与研究分组展示，不作联合排名。首组差异因素 {}",
                diff["changed_factors"]
            ));
        }
    }
    lines.push("| 工况 | 别名 | 构型/网格 | A 入口 | B 入口 | Q | T_out_A / T_out_B | dP_A / dP_B | 能量不平衡 | 桌面门槛 |".into());
    lines.push("|---|---|---|---|---|---|---|---|---|---|".into());
    for (num, (seq, col, run)) in by_num {
        let alias = alias_for(seq, col);
        let dim = run["dimension"].as_u64().unwrap_or(0);
        let topo = topology_label(&run);
        lines.push(format!(
            "| #{num} | {alias} | {dim}D {topo} {}{} | {} | {} | {} | {} / {} | {} / {} | {} | {} |",
            shape_text(&run),
            geom_summary(&run),
            inlet_summary(&run, "A"),
            inlet_summary(&run, "B"),
            metric_pair(&run, "Q"),
            metric_pair(&run, "T_out_A"),
            metric_pair(&run, "T_out_B"),
            metric_pair(&run, "dP_A"),
            metric_pair(&run, "dP_B"),
            metric_pair(&run, "energy_imbalance_rel"),
            format!("{} · {}",gate_label(&run), physics(&run)),
        ));
    }
    lines.extend(extra);
    Ok(lines.join("\n"))
}

pub fn ledger_index(row: &Summary) -> Reply<String> {
    let by_num = latest_runs_by_number(row, None)?;
    if by_num.is_empty() {
        return Ok("none".into());
    }
    let items: Vec<_> = by_num
        .into_iter()
        .map(|(num, (seq, col, run))| {
            let alias = alias_for(seq, col);
            let dim = run["dimension"].as_u64().unwrap_or(0);
            let topo = topology_label(&run);
            let gate = gate_short(&run);
            format!(
                "#{num}({alias},{dim}D {topo},{gate},{})",
                run["physics_label"].as_str().unwrap_or("口径未核实")
            )
        })
        .collect();
    Ok(items.join(", "))
}

pub fn sealed_run_count(row: &Summary) -> Reply<usize> {
    Ok(latest_runs_by_number(row, None)?.len() + study_tables(row, None)?.len())
}

pub fn render_assistant_for_context(msg: &Value, sets: &HashMap<u64, Value>) -> Option<String> {
    let text = if let Some(parts) = msg["segments"].as_array() {
        let mut out = String::new();
        for part in parts {
            if let Some(s) = part["text"].as_str() {
                out.push_str(s);
                continue;
            }
            let r = &part["reference"];
            let resolved = (|| -> Option<String> {
                let seq = r["seq"].as_u64()?;
                let col = r["column"].as_u64()? as usize;
                let key = r["metric"].as_str()?;
                let set = sets.get(&seq)?;
                if r["fact_set_id"] != set["id"] {
                    return None;
                }
                if let Some((_, alias)) = claims::study_column(set, col) {
                    let m = claims::study_metric(set, col, key)?;
                    return Some(format!(
                        "{} {} [{alias}:{key}]",
                        m["value"],
                        m["unit"].as_str()?
                    ));
                }
                let run = set["runs"].get(col)?;
                let m = claims::metric(run, key)?;
                let val = m["value"].as_f64()?;
                let unit = m["unit"].as_str()?;
                let alias = alias_for(seq, col);
                if key == "energy_imbalance_rel" {
                    Some(format!("{:.4}% [{alias}:{key}]", val * 100.))
                } else {
                    Some(format!("{val} {unit} [{alias}:{key}]"))
                }
            })();
            out.push_str(resolved.as_deref().unwrap_or("〔核验指标〕"));
        }
        out
    } else {
        msg["text"].as_str()?.to_owned()
    };
    context::safe(&text).then_some(text)
}
