//! Project only the approved slots and evidence in the selected journal prefix.
use super::{
    comparison, document,
    events::Kind,
    journal::{self, Summary},
    proposal, sweep_chart,
};
use crate::{engine::Reply, Session};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};

pub const CONFLICT: &str = "证据冲突，请核对原件";
pub const STALE: &str = "扫描视图已变化，请刷新后重试";
pub const METRICS: [&str; 5] = ["Q", "dP_A", "dP_B", "T_out_A", "T_out_B"];

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Key {
    pub id: String,
    pub hash: String,
    pub through_seq: u64,
    pub sweep_id: String,
    pub sweep_hash: String,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Data {
    pub key: Key,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Inspect {
    pub key: Key,
    pub view_digest: String,
    pub index: usize,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Analyze {
    pub key: Key,
    pub view_digest: String,
    pub request_id: String,
    pub provider_id: String,
}

struct Slot {
    index: usize,
    request: String,
    hash: String,
    planned_x: Value,
    calibration: Option<Value>,
    approval: Option<u64>,
    binding: Option<(u64, Value)>,
    set: Option<Value>,
}
struct Batch {
    hash: String,
    parameter: String,
    mode: String,
    slots: Vec<Slot>,
}
#[derive(Default)]
pub struct Index {
    batches: HashMap<String, Batch>,
    requests: HashMap<String, (String, usize)>,
    jobs: HashMap<String, String>,
}
impl Index {
    // Read in journal order. A later event cannot repair an earlier invalid edge.
    pub fn read(row: &Summary, through: u64) -> Reply<Self> {
        if through == 0 || through > row.seq || row.hidden {
            return Err(STALE.into());
        }
        let mut index = Self::default();
        let mut plans = HashMap::new();
        let mut approvals = HashSet::new();
        let mut bound = HashSet::new();
        let mut jobs = HashSet::new();
        let mut sealed = HashSet::new();
        for e in row.events.iter().take(through as usize) {
            if !matches!(
                e.kind,
                Kind::Sweep | Kind::Approved | Kind::Binding | Kind::Evidence
            ) {
                continue;
            }
            let d = journal::data(e)?;
            match e.kind {
                Kind::Sweep => {
                    let id = d["sweep_id"].as_str().ok_or(CONFLICT)?.to_owned();
                    let hash = d["sweep_hash"].as_str().ok_or(CONFLICT)?.to_owned();
                    if d["phase"] == "proposed" {
                        if plans.insert(id, d).is_some() {
                            return Err(CONFLICT.into());
                        }
                        continue;
                    }
                    let plan = plans.get(&id).ok_or(CONFLICT)?;
                    let points = plan["points"].as_array().ok_or(CONFLICT)?;
                    let hashes = if points
                        .first()
                        .is_some_and(|p| p.get("calibration_evidence").is_some())
                    {
                        json!(points)
                    } else {
                        Value::Array(points.iter().map(|p| p["proposal_hash"].clone()).collect())
                    };
                    let actual = proposal::digest(
                        &json!({"format":"Sweep/v1","sweep_id":id,"base_kind":plan["base_kind"],"auto_grid":plan["auto_grid"],"parameter":plan["parameter"],"points":hashes}),
                    )?;
                    if d["phase"] != "approved"
                        || hash != actual
                        || plan["sweep_hash"] != hash
                        || index.batches.contains_key(&id)
                    {
                        return Err(CONFLICT.into());
                    }
                    let indices = d["selected_indices"].as_array().ok_or(CONFLICT)?;
                    let requests = d["point_requests"].as_array().ok_or(CONFLICT)?;
                    if indices.len() != requests.len() || !(2..=8).contains(&indices.len()) {
                        return Err(CONFLICT.into());
                    }
                    let param = plan["parameter"].as_str().ok_or(CONFLICT)?.to_owned();
                    let mut slots: Vec<Slot> = vec![];
                    for (i, r) in indices.iter().zip(requests) {
                        let idx = i.as_u64().ok_or(CONFLICT)? as usize;
                        let request = r
                            .as_str()
                            .filter(|v| super::valid_id(v))
                            .ok_or(CONFLICT)?
                            .to_owned();
                        if slots.last().is_some_and(|s| s.index >= idx)
                            || approvals.contains(&request)
                            || bound.contains(&request)
                            || index
                                .requests
                                .insert(request.clone(), (id.clone(), slots.len()))
                                .is_some()
                        {
                            return Err(CONFLICT.into());
                        }
                        let hash = points
                            .get(idx)
                            .and_then(|v| v["proposal_hash"].as_str())
                            .ok_or(CONFLICT)?
                            .to_owned();
                        let label = points
                            .get(idx)
                            .and_then(|p| p["label"].as_str())
                            .ok_or(CONFLICT)?;
                        let planned_x = planned_x_value(&param, label)?;
                        slots.push(Slot {
                            index: idx,
                            request,
                            hash,
                            planned_x,
                            calibration: points[idx].get("calibration_evidence").cloned(),
                            approval: None,
                            binding: None,
                            set: None,
                        });
                    }
                    index.batches.insert(
                        id,
                        Batch {
                            hash,
                            parameter: param,
                            mode: plan["mode"].as_str().ok_or(CONFLICT)?.to_owned(),
                            slots,
                        },
                    );
                }
                Kind::Approved => {
                    let Some(req) = d["request_id"].as_str() else {
                        continue;
                    };
                    approvals.insert(req.to_owned());
                    if let Some(slot) = index.slot_mut(req) {
                        if slot.approval.replace(e.seq).is_some()
                            || d["automatic"] != false
                            || d["proposal_hash"] != slot.hash
                            || d.as_object().map(|o| o.len()) != Some(3)
                        {
                            return Err(CONFLICT.into());
                        }
                    }
                }
                Kind::Binding => {
                    let req = d["request_id"].as_str().ok_or(CONFLICT)?.to_owned();
                    let job = d["job_id"]
                        .as_str()
                        .filter(|s| super::valid_id(s))
                        .ok_or(CONFLICT)?
                        .to_owned();
                    let fresh = jobs.insert(job.clone());
                    bound.insert(req.clone());
                    if !fresh && index.jobs.contains_key(&job) {
                        return Err(CONFLICT.into());
                    }
                    if let Some(slot) = index.slot_mut(&req) {
                        if !fresh
                            || sealed.contains(&job)
                            || slot.approval.is_none()
                            || slot.binding.is_some()
                            || !d["number"].as_u64().is_some_and(|n| n > 0)
                            || d.as_object().map(|o| o.len()) != Some(3)
                        {
                            return Err(CONFLICT.into());
                        }
                        slot.binding = Some((e.seq, d));
                        index.jobs.insert(job, req);
                    }
                }
                Kind::Evidence if d["origin"] == "binding" => {
                    let job = d["runs"][0]["job_id"].as_str().ok_or(CONFLICT)?;
                    sealed.insert(job.to_owned());
                    if let Some(req) = index.jobs.get(job).cloned() {
                        document::validate(&row.id, e.seq, &d).map_err(|_| CONFLICT)?;
                        let slot = index.slot_mut(&req).ok_or(CONFLICT)?;
                        if slot.set.is_some()
                            || d["runs"][0]["number"]
                                != slot.binding.as_ref().ok_or(CONFLICT)?.1["number"]
                        {
                            return Err(CONFLICT.into());
                        }
                        slot.set = Some(d);
                    }
                }
                _ => {}
            }
        }
        Ok(index)
    }
    fn slot_mut(&mut self, req: &str) -> Option<&mut Slot> {
        let (id, pos) = self.requests.get(req)?;
        self.batches.get_mut(id)?.slots.get_mut(*pos)
    }
    pub fn request_source(&self, req: &str) -> Option<String> {
        let (id, pos) = self.requests.get(req)?;
        let b = &self.batches[id];
        Some(format!(
            "参数扫描 · {} · 第 {} 点",
            super::sweep::parameter_label(&b.parameter),
            b.slots[*pos].index + 1
        ))
    }
    pub fn owns_job(&self, job: &str) -> bool {
        self.jobs.contains_key(job)
    }
    pub fn source_key(&self, row: &Summary, set: &Value) -> Option<Key> {
        if set["origin"] != "binding" {
            return None;
        }
        let req = self.jobs.get(set["runs"][0]["job_id"].as_str()?)?;
        let (id, _) = self.requests.get(req)?;
        Some(Key {
            id: row.id.clone(),
            hash: row.hash.clone(),
            through_seq: row.seq,
            sweep_id: id.clone(),
            sweep_hash: self.batches[id].hash.clone(),
        })
    }
    pub fn keys(&self, row: &Summary, through_seq: u64) -> Vec<Key> {
        self.batches
            .iter()
            .map(|(id, b)| Key {
                id: row.id.clone(),
                hash: row.hash.clone(),
                through_seq,
                sweep_id: id.clone(),
                sweep_hash: b.hash.clone(),
            })
            .collect()
    }

    pub async fn project(&self, session: &Session, generation: u32, key: &Key) -> Reply<Projected> {
        self.project_checked(session, generation, key, || Ok(()))
            .await
    }
    pub async fn project_checked(
        &self,
        session: &Session,
        generation: u32,
        key: &Key,
        check: impl Fn() -> Reply<()>,
    ) -> Reply<Projected> {
        let batch = self
            .batches
            .get(&key.sweep_id)
            .filter(|b| b.hash == key.sweep_hash)
            .ok_or(CONFLICT)?;
        let mut states = Vec::new();
        for slot in &batch.slots {
            check()?;
            states.push(verify(key, batch, slot, session, generation, &check).await?);
        }
        check()?;
        assemble(generation, key, batch, states)
    }
}

pub struct Verified {
    pub index: usize,
    pub set: Value,
}
pub struct Projected {
    pub view: Value,
    pub verified: Vec<Verified>,
}
impl Projected {
    pub fn fresh(&self, digest: &str) -> Reply<()> {
        if self.view["view_digest"] != digest {
            return Err(STALE.into());
        }
        Ok(())
    }
    pub fn sample(&self, index: usize) -> Reply<&Value> {
        self.verified
            .iter()
            .find(|s| s.index == index)
            .map(|s| &s.set["runs"][0])
            .ok_or_else(|| "该点原件尚未复核".into())
    }
}
#[derive(Debug, PartialEq)]
enum State {
    Verified,
    Gap(&'static str, &'static str),
}
fn error(e: &str) -> Reply<State> {
    if e.ends_with("history.missing）") || e.ends_with("history.not_found）") {
        Ok(State::Gap("unavailable", "missing_archive"))
    } else if e.starts_with(crate::engine::OFFLINE)
        || [
            "超时",
            "忙",
            "断开",
            "连接",
            "服务暂不可用",
            "history.busy",
            "暂时无法",
        ]
        .iter()
        .any(|s| e.contains(s))
    {
        Ok(State::Gap("retryable", "unavailable"))
    } else {
        Err(CONFLICT.into())
    }
}
fn planned_x_value(parameter: &str, label: &str) -> Reply<Value> {
    let q = label.trim();
    match parameter {
        "topology" => {
            let t = super::instruction::topology(q).ok_or(CONFLICT)?;
            Ok(json!({"kind":"categorical","key":t}))
        }
        "a_fluid" | "b_fluid" => {
            let f = super::instruction::fluid(q).ok_or(CONFLICT)?;
            Ok(json!({"kind":"categorical","key":f}))
        }
        _ => {
            let (n, u) = proposal::units(q).map_err(|_| CONFLICT)?;
            let (si, unit) = match (parameter, u) {
                ("a_temperature" | "b_temperature", "℃" | "°C") => (n + 273.15, "K"),
                ("a_temperature" | "b_temperature", "K") => (n, "K"),
                ("a_velocity" | "b_velocity", "m/s") => (n, "m/s"),
                ("a_mass" | "b_mass", "kg/s") => (n, "kg/s"),
                ("a_pressure" | "b_pressure", "Pa") => (n, "Pa"),
                ("a_pressure" | "b_pressure", "kPa") => (n * 1e3, "Pa"),
                ("a_pressure" | "b_pressure", "MPa") => (n * 1e6, "Pa"),
                ("cell" | "wall", "mm") => (n, "mm"),
                _ => return Err(CONFLICT.into()),
            };
            if !si.is_finite() || si <= 0. {
                return Err(CONFLICT.into());
            }
            Ok(json!({"kind":"numeric","value":si,"unit":unit}))
        }
    }
}

fn x_matches_plan(planned: &Value, actual: &Value) -> bool {
    if planned["kind"] != actual["kind"] {
        return false;
    }
    if planned["kind"] == "categorical" {
        return planned["key"] == actual["key"];
    }
    if planned["unit"] != actual["unit"] {
        return false;
    }
    let (Some(p), Some(a)) = (planned["value"].as_f64(), actual["value"].as_f64()) else {
        return false;
    };
    p.is_finite() && a.is_finite() && (p - a).abs() <= 1e-9 * p.abs().max(a.abs()).max(1.0)
}

fn receipt(key: &Key, batch: &Batch, slot: &Slot, hit: &Value) -> Reply<State> {
    let (_, b) = slot.binding.as_ref().ok_or(CONFLICT)?;
    if hit["found"] != true
        || hit["job_id"] != b["job_id"]
        || hit["number"] != b["number"]
        || !super::submission::source_matches(
            hit,
            &key.id,
            Some(&slot.hash),
            Some((&key.sweep_id, &batch.hash, slot.index)),
        )
    {
        return Err(CONFLICT.into());
    }
    if let Some(set) = &slot.set {
        let run = &set["runs"][0];
        let solved = run.get("calibration_evidence");
        if solved.is_some() != slot.calibration.is_some()
            || slot.calibration.as_ref().zip(solved).is_some_and(|(p, s)| {
                [
                    "policy_id",
                    "config_sha256",
                    "control_sha256",
                    "resources_sha256",
                    "formula_version",
                    "grid_sha256",
                ]
                .iter()
                .any(|&k| p[k] != s[k])
                    || ["A", "B"].iter().any(|&side| {
                        ["fluid", "resolved_u_mps", "source_fluid", "drag"]
                            .iter()
                            .any(|&key| p["sides"][side][key] != s["sides"][side][key])
                    })
            })
        {
            return Err(CONFLICT.into());
        }
        if hit["state"] != "completed"
            || ["row_version", "root_job_id", "attempt_no"]
                .iter()
                .any(|k| hit[*k] != run[*k])
        {
            return Err(CONFLICT.into());
        }
        let actual_x = x_value(&batch.parameter, run)?;
        if !x_matches_plan(&slot.planned_x, &actual_x) {
            return Err(CONFLICT.into());
        }
        return Ok(State::Verified);
    }
    Ok(match hit["state"].as_str() {
        Some("failed") => State::Gap("failed", "job_failed"),
        Some("cancelled") => State::Gap("cancelled", "job_cancelled"),
        Some("paused") => State::Gap("paused", "job_paused"),
        Some("completed") => State::Gap("pending", "awaiting_seal"),
        Some("lost") => State::Gap("retryable", "awaiting_reconcile"),
        Some(
            "submitted" | "running" | "queued" | "accepted" | "cancelling" | "pausing" | "pending"
            | "starting",
        ) => State::Gap("pending", "awaiting_result"),
        _ => return Err(CONFLICT.into()),
    })
}
async fn verify(
    key: &Key,
    batch: &Batch,
    slot: &Slot,
    session: &Session,
    generation: u32,
    check: &impl Fn() -> Reply<()>,
) -> Reply<State> {
    if slot.approval.is_none() {
        return Ok(State::Gap("pending", "awaiting_submit"));
    }
    if slot.binding.is_none() {
        return Ok(State::Gap("pending", "awaiting_reconcile"));
    }
    let hit = {
        let mut worker = session.current(generation).await?;
        check()?;
        match worker.report_lookup(&slot.request).await {
            Ok(v) => v,
            Err(e) => return error(&e),
        }
    };
    let state = receipt(key, batch, slot, &hit)?;
    if let Some(set) = &slot.set {
        check()?;
        if let Err(e) = document::verify(session, generation, set).await {
            return error(&e);
        }
    }
    Ok(state)
}
fn x_value(parameter: &str, run: &Value) -> Reply<Value> {
    let numeric = |v: &Value, unit: &str| -> Reply<Value> {
        let x = v.as_f64().filter(|x| x.is_finite()).ok_or(CONFLICT)?;
        Ok(json!({"kind":"numeric","value":x,"unit":unit}))
    };
    let categorical =
        |v: &Value| Ok(json!({"kind":"categorical","key":v.as_str().ok_or(CONFLICT)?}));
    let inlet = &run["inlets"][if parameter.starts_with("a_") {
        "A"
    } else {
        "B"
    }];
    match parameter {
        "cell" => numeric(&run["geometry"]["L_cell_mm"], "mm"),
        "wall" => numeric(&run["geometry"]["t_wall_mm"], "mm"),
        "topology" => categorical(&run["topology"]),
        "a_fluid" | "b_fluid" => categorical(&inlet["type"]),
        "a_temperature" | "b_temperature" => numeric(&inlet["T_in_K"], "K"),
        "a_pressure" | "b_pressure" => numeric(&inlet["P_in_Pa"], "Pa"),
        "a_mass" | "b_mass" if inlet["control"] == "mass" => {
            numeric(&inlet["mass_flow_kg_s"], "kg/s")
        }
        "a_velocity" | "b_velocity" if inlet["control"] == "velocity" => {
            numeric(&inlet["u_mps"], "m/s")
        }
        _ => Err(CONFLICT.into()),
    }
}

// Compare the effective controls. Velocity under mass control is a derived value.
fn changes(a: &Value, b: &Value, parameter: &str) -> Vec<&'static str> {
    let mut other = b.clone();
    match parameter {
        "cell" | "wall" | "topology" => {
            let k = match parameter {
                "cell" => "L_cell_mm",
                "wall" => "t_wall_mm",
                _ => "tpms",
            };
            other["geometry"][k] = a["geometry"][k].clone();
            if k == "tpms" {
                other["topology"] = a["topology"].clone()
            }
        }
        _ => {
            let side = if parameter.starts_with("a_") {
                "A"
            } else {
                "B"
            };
            let k = match &parameter[2..] {
                "mass" => "mass_flow_kg_s",
                "temperature" => "T_in_K",
                "velocity" => "u_mps",
                "pressure" => "P_in_Pa",
                _ => "type",
            };
            other["inlets"][side][k] = a["inlets"][side][k].clone();
        }
    }
    for side in ["A", "B"] {
        if a["inlets"][side]["control"] == "mass" && b["inlets"][side]["control"] == "mass" {
            other["inlets"][side]["u_mps"] = a["inlets"][side]["u_mps"].clone();
        }
    }
    if other != *b {
        other["config_sha256"] = a["config_sha256"].clone()
    }
    let mut factors = comparison::factors(a, &other);
    if a["actual_shape"] != b["actual_shape"] && !factors.contains(&"实际网格") {
        factors.push("实际网格");
    }
    factors
}
fn direction(r: &Value) -> Option<bool> {
    let a = r["inlets"]["A"]["T_in_K"].as_f64()?;
    let b = r["inlets"]["B"]["T_in_K"].as_f64()?;
    (a != b).then_some(a > b)
}
fn assemble(generation: u32, key: &Key, batch: &Batch, states: Vec<State>) -> Reply<Projected> {
    let mut points = Vec::new();
    let mut verified: Vec<Verified> = vec![];
    let mut numbers = HashSet::new();
    let mut results = HashSet::new();
    for (position, (slot, state)) in batch.slots.iter().zip(states).enumerate() {
        let index = slot.index;
        let mut point = json!({"index":index,"position":position});
        match state {
            State::Gap(status, reason) => {
                point["status"] = json!(status);
                point["reason_code"] = json!(reason);
            }
            State::Verified => {
                let set = slot.set.as_ref().ok_or(CONFLICT)?;
                let r = &set["runs"][0];
                if !numbers.insert(r["number"].as_u64().ok_or(CONFLICT)?)
                    || !results.insert(r["result_id"].as_str().ok_or(CONFLICT)?)
                {
                    return Err(CONFLICT.into());
                }
                let first = verified.first().map_or(r, |s| &s.set["runs"][0]);
                let mut factors = changes(first, r, &batch.parameter);
                if direction(r).is_none() || direction(first) != direction(r) {
                    factors.push("热流方向变化或未确定")
                }
                let mut metrics = json!({});
                for k in METRICS {
                    let m = &r["metrics"][k];
                    metrics[k] =
                        json!({"unit":m["unit"],"status":m["status"],"value":comparison::value(m)});
                }
                let mut engineering_metrics = json!({});
                if let Some(obj) = r["metrics"].as_object() {
                    for &k in &comparison::H30_METRICS {
                        if let Some(m) = obj.get(k) {
                            engineering_metrics[k] = json!({
                                "unit":m["unit"],"status":m["status"],"value":comparison::value(m)
                            });
                        }
                    }
                }
                let mut qualification = json!({});
                for k in [
                    "converged",
                    "physics_ok",
                    "applicability_ok",
                    "eligibility",
                    "nu_only_applicability",
                ] {
                    qualification[k] = r[k].clone()
                }
                point["status"] = json!("verified");
                point["sample"] = json!({
                    "number":r["number"],"job_id":r["job_id"],"result_id":r["result_id"],"row_version":r["row_version"],"expected_sha256":r["result_sha256"],
                    "source":{"seq":set["seq"],"fact_set_id":set["id"],"column":0},
                    "x":x_value(&batch.parameter,r)?,"metrics":metrics,"engineering_metrics":engineering_metrics,"qualification":qualification,"changed_factors":factors
                });
                if let Some(e) = r.get("calibration_evidence") {
                    point["sample"]["calibration_evidence"] = e.clone();
                }
                verified.push(Verified {
                    index,
                    set: set.clone(),
                });
            }
        }
        points.push(point);
    }
    let kind = if matches!(batch.parameter.as_str(), "a_fluid" | "b_fluid" | "topology") {
        "categorical"
    } else {
        "numeric"
    };
    let mut view = json!({"format":"SweepView/v1","key":key,"parameter":batch.parameter,"mode":batch.mode,"axis_kind":kind,"points":points});
    view["view_digest"] = json!(proposal::digest(&view)?);
    view["generation"] = json!(generation);
    if verified
        .windows(2)
        .any(|a| !super::facts::same_policy(&a[0].set["runs"][0], &a[1].set["runs"][0]))
    {
        view["plots"] = json!([]);
        view["grouped_only"] = json!(true);
    } else {
        view["plots"] = sweep_chart::plots(&view)?;
    }
    Ok(Projected { view, verified })
}

impl Projected {
    fn projected_run(&self, s: &Verified) -> Reply<Value> {
        let mut value = super::facts::projection(&s.set["runs"][0]);
        let point = self.view["points"]
            .as_array()
            .and_then(|pts| pts.iter().find(|p| p["index"] == s.index))
            .ok_or(CONFLICT)?;
        value.as_object_mut().ok_or(CONFLICT)?.remove("reasons");
        value["alias"] = json!(super::claims::alias_for(
            s.set["seq"].as_u64().ok_or(CONFLICT)?,
            0
        ));
        value["parameter"] = self.view["parameter"].clone();
        value["x"] = point["sample"]["x"].clone();
        Ok(value)
    }
    pub fn analysis(
        &self,
        row: &Summary,
        memory: Option<&super::context::MemorySnapshot>,
    ) -> Reply<(super::context::Prompt, super::claims::Claims, String)> {
        let points = self.view["points"].as_array().ok_or(CONFLICT)?;
        if self.verified.len() < 2
            || !self.view["plots"]
                .as_array()
                .is_some_and(|p| p.iter().any(|v| v["available"] == true))
        {
            return Err("至少需要两个具有可比指标的已复核点".into());
        }
        let mut claims = super::claims::Claims::default();
        let mut runs = vec![];
        for s in &self.verified {
            claims.grant(&s.set, 0);
            runs.push(self.projected_run(s)?);
        }
        let missing: Vec<_> = points
            .iter()
            .filter(|p| p["status"] != "verified")
            .map(|p| format!("第 {} 点", p["index"].as_u64().unwrap() + 1))
            .collect();
        let gaps = if missing.is_empty() {
            "无缺点".to_owned()
        } else {
            format!("{} 未复核，不能补值", missing.join("、"))
        };
        let question=format!("请仅分析本次{}扫描的已复核点（{}/{}）。{}。说明趋势、两侧压降及适用性限制，不作全局最优判断。",super::sweep::parameter_label(self.view["parameter"].as_str().ok_or(CONFLICT)?),runs.len(),points.len(),gaps);
        Ok((
            super::context::sweep_prompt(row, memory, &runs, &question)?,
            claims,
            question,
        ))
    }

    pub fn read(&self, call: &super::openai::Call) -> Reply<(Value, Vec<u64>)> {
        let denied = "仅允许读取本次扫描的已复核点";
        let args = call
            .args
            .as_object()
            .filter(|o| o.len() == 1)
            .ok_or(denied)?;
        let numbers = match call.name.as_str() {
            "get_run_result" | "explain_diagnostics" => {
                vec![args.get("number").and_then(Value::as_u64).ok_or(denied)?]
            }
            "compare_runs" => args
                .get("numbers")
                .and_then(Value::as_array)
                .filter(|a| (2..=4).contains(&a.len()))
                .ok_or(denied)?
                .iter()
                .map(|n| n.as_u64().ok_or(denied))
                .collect::<Result<Vec<_>, _>>()?,
            _ => return Err(denied.into()),
        };
        let mut runs = vec![];
        let mut raw = vec![];
        for n in &numbers {
            let s = self
                .verified
                .iter()
                .find(|s| s.set["runs"][0]["number"] == *n)
                .ok_or(denied)?;
            runs.push(self.projected_run(s)?);
            raw.push(s.set["runs"][0].clone());
        }
        let result = if runs.len() == 1 {
            runs.remove(0)
        } else {
            let mut diff = comparison::compare(&raw)?;
            for (i, r) in raw.iter().enumerate() {
                diff["columns"][i]["display_passed"] = json!(sweep_chart::eligible(r))
            }
            diff["design_eligible"] =
                json!(diff["grouped_only"] != true && raw.iter().all(sweep_chart::eligible));
            diff["runs"] = json!(runs);
            diff
        };
        Ok((result, numbers))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn persistent_status_and_request_identity() {
        let key = Key {
            id: "11111111-1111-4111-8111-111111111111".into(),
            hash: "h".repeat(64),
            through_seq: 9,
            sweep_id: "22222222-2222-4222-8222-222222222222".into(),
            sweep_hash: "s".repeat(64),
        };
        let phash = "p".repeat(64);
        let mut slot = Slot {
            index: 1,
            request: "request".into(),
            hash: phash.clone(),
            planned_x: planned_x_value("a_velocity", "10 m/s").unwrap(),
            calibration: None,
            approval: Some(3),
            binding: Some((4, json!({"number":2,"job_id":"job"}))),
            set: None,
        };
        let batch = Batch {
            hash: key.sweep_hash.clone(),
            parameter: "a_velocity".into(),
            mode: "values".into(),
            slots: vec![],
        };
        let source = json!({
            "kind":"report","id":key.id,"label":"报告算例",
            "proposal_hash":phash,"sweep_id":key.sweep_id,"sweep_hash":key.sweep_hash,"point_index":1
        });
        for state in [
            "submitted",
            "running",
            "completed",
            "failed",
            "paused",
            "cancelled",
            "lost",
        ] {
            let hit = json!({"found":true,"attempt_route":"run.full","number":2,"job_id":"job","state":state,"source":source});
            let State::Gap(status, _) = receipt(&key, &batch, &slot, &hit).unwrap() else {
                panic!()
            };
            assert_eq!(
                status,
                match state {
                    "submitted" | "running" | "completed" => "pending",
                    "lost" => "retryable",
                    other => other,
                }
            );
        }
        assert_eq!(
            error(crate::engine::OFFLINE).unwrap(),
            State::Gap("retryable", "unavailable")
        );
        assert!(error("原件冲突（history.conflict）").is_err());
        let mut hit = json!({
            "found":true,"attempt_route":"run.full","number":2,"job_id":"job",
            "root_job_id":"job","attempt_no":1,"row_version":3,"state":"completed","source":source
        });
        let run = json!({
            "number":2,"job_id":"job","root_job_id":"job","attempt_no":1,"row_version":3,
            "inlets":{"A":{"control":"velocity","u_mps":10.0},"B":{"control":"velocity","u_mps":1.0}}
        });
        slot.set = Some(json!({"runs":[run]}));
        assert_eq!(receipt(&key, &batch, &slot, &hit).unwrap(), State::Verified);
        // Cross-report or wrong-x samples must fail closed (P1-3).
        let mut wrong_thread = hit.clone();
        wrong_thread["source"]["id"] = json!("33333333-3333-4333-8333-333333333333");
        assert!(receipt(&key, &batch, &slot, &wrong_thread).is_err());
        let mut wrong_x_slot = Slot {
            index: 1,
            request: "request".into(),
            hash: phash,
            planned_x: planned_x_value("a_velocity", "10 m/s").unwrap(),
            calibration: None,
            approval: Some(3),
            binding: Some((4, json!({"number":2,"job_id":"job"}))),
            set: Some(json!({"runs":[{
                "number":2,"job_id":"job","root_job_id":"job","attempt_no":1,"row_version":3,
                "inlets":{"A":{"control":"velocity","u_mps":20.0},"B":{"control":"velocity","u_mps":1.0}}
            }]})),
        };
        assert!(receipt(&key, &batch, &wrong_x_slot, &hit).is_err());
        wrong_x_slot.planned_x = planned_x_value("a_velocity", "20 m/s").unwrap();
        assert_eq!(
            receipt(&key, &batch, &wrong_x_slot, &hit).unwrap(),
            State::Verified
        );
        for field in [
            "number",
            "job_id",
            "state",
            "attempt_no",
            "root_job_id",
            "found",
            "row_version",
            "source",
            "attempt_route",
        ] {
            let old = hit[field].take();
            assert!(receipt(&key, &batch, &slot, &hit).is_err());
            hit[field] = old;
        }
    }
    #[test]
    fn analysis_accepts_selectors_only() {
        let key = json!({"id":"t","hash":"h","sweep_id":"s","sweep_hash":"p","through_seq":9});
        let req = json!({"key":key,"view_digest":"d","request_id":"r","provider_id":"server"});
        for field in ["prompt", "references", "direct", "chart", "token", "label"] {
            let mut tampered = req.clone();
            tampered[field] = json!("untrusted");
            assert!(serde_json::from_value::<Analyze>(tampered).is_err());
        }
        let mut nested = req;
        nested["key"]["job_id"] = json!("other");
        assert!(serde_json::from_value::<Analyze>(nested).is_err());
    }
}
