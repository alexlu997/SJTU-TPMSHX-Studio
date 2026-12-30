use super::{
    comparison,
    events::{sha256, Kind},
    facts::{self, Reference},
    journal::{self, Summary},
};
use crate::{engine::Reply, Session};
use serde_json::{json, Value};
use std::path::Path;

pub const INVALID: &str = "报告证据已变化，请重新核对原始结果";

pub(super) fn snapshot(mut run: Value) -> Value {
    let obj = run.as_object_mut().unwrap();
    for k in [
        "label",
        "diagnostics",
        "physics_label",
        "physics_note",
        "read_only",
    ] {
        obj.remove(k);
    }
    if obj.get("calibration_evidence").is_some_and(Value::is_null) {
        obj.remove("calibration_evidence");
    }
    for m in obj
        .get_mut("metrics")
        .unwrap()
        .as_object_mut()
        .unwrap()
        .values_mut()
    {
        m.as_object_mut().unwrap().remove("reason");
    }
    run
}
fn build(thread: &str, seq: u64, runs: &[Value], origin: &str) -> Reply<Value> {
    let comparison = if runs.len() == 1 {
        Value::Null
    } else {
        comparison::compare(runs)?
    };
    let mut set = json!({"format":"FactSet/v1","thread_id":thread,"seq":seq,"origin":origin,"runs":runs,"comparison":comparison});
    let bytes = serde_json::to_vec(&set).map_err(|_| INVALID)?;
    let id: String = sha256(&bytes)?.iter().map(|b| format!("{b:02x}")).collect();
    set["id"] = json!(id);
    Ok(set)
}
pub fn record(root: &Path, row: &mut Summary, runs: Vec<Value>, origin: &str) -> Reply<Value> {
    let runs: Vec<_> = runs.into_iter().map(snapshot).collect();
    for run in &runs {
        facts::check(run)?;
    }
    let set = build(&row.id, row.seq + 1, &runs, origin)?;
    journal::record(root, row, Kind::Evidence, set.clone())?;
    Ok(set)
}
pub fn validate(thread: &str, seq: u64, data: &Value) -> Reply<()> {
    let runs = data["runs"].as_array().ok_or(INVALID)?;
    let origin = data["origin"].as_str().ok_or(INVALID)?;
    if !match origin {
        "binding" | "get_run_result" | "explain_diagnostics" => runs.len() == 1,
        "local" | "compare_runs" => (2..=4).contains(&runs.len()),
        _ => false,
    } {
        return Err(INVALID.into());
    }
    for run in runs {
        facts::check(run)?;
    }
    if &build(thread, seq, runs, origin)? != data {
        return Err(INVALID.into());
    }
    Ok(())
}
pub fn lookup(row: &Summary, seq: u64) -> Reply<Value> {
    let event = row
        .events
        .iter()
        .find(|e| {
            e.seq == seq
                && matches!(
                    e.kind,
                    Kind::Evidence | Kind::StudyEvidence | Kind::QcEvidence
                )
        })
        .ok_or(INVALID)?;
    journal::data(event)
}
pub fn reference(r: &Value) -> Reply<Reference> {
    serde_json::from_value(
        json!({"job_id":r["job_id"],"number":r["number"],"row_version":r["row_version"],
 "expected_result_id":r["result_id"],"expected_sha256":r["result_sha256"]}),
    )
    .map_err(|_| INVALID.into())
}
pub fn check_refs(refs: &[Reference], min: usize) -> Reply<()> {
    if !(min..=4).contains(&refs.len())
        || refs.iter().enumerate().any(|(i, r)| {
            !r.valid()
                || refs[..i]
                    .iter()
                    .any(|p| p.job_id == r.job_id || p.number == r.number)
        })
    {
        return Err(facts::INVALID.into());
    }
    Ok(())
}
pub async fn read(session: &Session, generation: u32, refs: &[Reference]) -> Reply<Vec<Value>> {
    check_refs(refs, 1)?;
    let mut runs = Vec::new();
    for r in refs {
        let mut w = session.current(generation).await?;
        runs.push(
            r.read(&mut w)
                .await
                .map_err(|e| format!("#{} · {e}", r.number))?,
        );
    }
    Ok(runs)
}
pub async fn verify(session: &Session, generation: u32, set: &Value) -> Reply<()> {
    if set["format"] != "FactSet/v1" {
        return super::study_report::verify(session, generation, set).await;
    }
    let runs = set["runs"].as_array().ok_or(INVALID)?;
    let refs = runs.iter().map(reference).collect::<Reply<Vec<_>>>()?;
    let fresh = read(session, generation, &refs).await?;
    if fresh.into_iter().map(snapshot).ne(runs.iter().cloned()) {
        return Err(INVALID.into());
    }
    Ok(())
}
