use super::transport::Abort;
use super::{
    events::Kind,
    journal::{self, Summary},
    policy::ApprovedIntent,
};
use crate::{
    engine::{Reply, Worker, RUNNING_CLOSE},
    Session,
};
use serde_json::{json, Value};
use std::path::Path;

fn prepare(root: &Path, row: &mut Summary, intent: &ApprovedIntent) -> Reply<()> {
    journal::record(
        root,
        row,
        Kind::Approved,
        json!({"proposal_hash":intent.card.proposal_hash,"request_id":intent.request,"automatic":intent.automatic}),
    )
}
fn receipt(root: &Path, row: &mut Summary, key: &str, id: &Value, number: &Value) -> Reply<()> {
    if !id.as_str().is_some_and(super::valid_id) || number.as_u64().unwrap_or(0) == 0 {
        return Err("任务回执异常".into());
    }
    journal::record(
        root,
        row,
        Kind::Binding,
        json!({"request_id":key,"job_id":id,"number":number}),
    )
}
pub async fn submit(
    session: &Session,
    generation: u32,
    root: &Path,
    row: &mut Summary,
    intent: ApprovedIntent,
    abort: Option<&Abort>,
) -> Reply<Value> {
    let mut w = session.current(generation).await?;
    if !crate::study::try_complete_deferred_recovery(session, &mut w).await? {
        return Err("工作区正在恢复记录，请稍后刷新状态。".into());
    }
    if w.close_prompt().is_some() {
        return Err("请先处理当前计算任务".into());
    }
    if let Some(cancel) = abort {
        cancel.check()?
    }
    session.reserve_run(generation, RUNNING_CLOSE)?;
    if let Err(e) = prepare(root, row, &intent) {
        session.set_prompt(generation, w.close_prompt());
        return Err(e);
    }
    let result = w
        .report_submit(
            &intent.request,
            &intent.thread,
            &intent.card.proposal_hash,
            &intent.card.snapshot,
            abort,
        )
        .await;
    session.set_prompt(generation, w.close_prompt());
    let job = result?;
    receipt(root, row, &intent.request, &job["id"], &job["number"])?;
    Ok(
        json!({"job":job,"request_id":intent.request,"hash":row.hash,"proposal_hash":intent.card.proposal_hash}),
    )
}
fn unbound(row: &Summary, after: u64) -> Reply<Vec<(u64, String)>> {
    let mut ids = std::collections::HashMap::new();
    for event in row.events.iter().filter(|e| e.seq > after) {
        if matches!(event.kind, Kind::Approved | Kind::Binding) {
            let payload = journal::data(event)?;
            let id = payload["request_id"]
                .as_str()
                .filter(|id| super::valid_id(id))
                .ok_or(super::IO)?;
            if event.kind == Kind::Approved {
                ids.insert(id.to_string(), event.seq);
            } else {
                ids.remove(id);
            }
        }
    }
    let mut pending: Vec<_> = ids.into_iter().map(|(id, seq)| (seq, id)).collect();
    pending.sort_unstable();
    Ok(pending)
}
pub(crate) fn source_matches(
    hit: &Value,
    thread_id: &str,
    expected_proposal: Option<&str>,
    expected_sweep: Option<(&str, &str, usize)>,
) -> bool {
    let src = &hit["source"];
    if let Some((sid, shash, pidx)) = expected_sweep {
        return hit["attempt_route"] == "run.full"
            && src["kind"] == "report"
            && src["id"] == thread_id
            && src["sweep_id"] == sid
            && src["sweep_hash"] == shash
            && src["point_index"].as_u64() == Some(pidx as u64)
            && expected_proposal.is_some_and(|ph| src["proposal_hash"] == ph);
    }
    if hit["attempt_route"] == "run.resume" {
        return src.get("sweep_id").is_none();
    }
    if src["kind"] != "report" || src["id"] != thread_id || src.get("sweep_id").is_some() {
        return false;
    }
    match expected_proposal {
        Some(ph) if ph.len() == 64 => src["proposal_hash"] == ph,
        _ => true,
    }
}

fn provenance_map(
    row: &Summary,
) -> std::collections::HashMap<String, (Option<String>, Option<(String, String, usize)>)> {
    let mut plans: std::collections::HashMap<String, (String, Vec<String>)> =
        std::collections::HashMap::new();
    let mut out: std::collections::HashMap<
        String,
        (Option<String>, Option<(String, String, usize)>),
    > = std::collections::HashMap::new();
    for event in &row.events {
        let Ok(d) = journal::data(event) else {
            continue;
        };
        if event.kind == Kind::Sweep {
            let Some(sid) = d["sweep_id"].as_str() else {
                continue;
            };
            let Some(shash) = d["sweep_hash"].as_str() else {
                continue;
            };
            if d["phase"] == "proposed" {
                let hashes = d["points"]
                    .as_array()
                    .map(|pts| {
                        pts.iter()
                            .filter_map(|p| p["proposal_hash"].as_str().map(str::to_owned))
                            .collect::<Vec<_>>()
                    })
                    .unwrap_or_default();
                plans.insert(sid.to_owned(), (shash.to_owned(), hashes));
            } else if d["phase"] == "approved" {
                if let (Some((expected_shash, hashes)), Some(indices), Some(reqs)) = (
                    plans.get(sid),
                    d["selected_indices"].as_array(),
                    d["point_requests"].as_array(),
                ) {
                    if expected_shash == shash && indices.len() == reqs.len() {
                        for (idx_v, req_v) in indices.iter().zip(reqs) {
                            if let (Some(idx), Some(req)) =
                                (idx_v.as_u64().map(|n| n as usize), req_v.as_str())
                            {
                                let ph = hashes.get(idx).cloned();
                                out.insert(
                                    req.to_owned(),
                                    (ph, Some((sid.to_owned(), shash.to_owned(), idx))),
                                );
                            }
                        }
                    }
                }
            }
        } else if event.kind == Kind::Approved {
            if let Some(req) = d["request_id"].as_str() {
                let ph = d["proposal_hash"].as_str().map(str::to_owned);
                out.entry(req.to_owned()).or_insert((ph, None));
            }
        }
    }
    out
}

// The worker's durable attempts table is authoritative. Recovery never submits.
pub async fn reconcile(w: &mut Worker, root: &Path, row: &mut Summary, after: u64) -> Reply<Value> {
    let mut status = vec![];
    let pending = unbound(row, after)?;
    let provenance = provenance_map(row);
    // Use an event sequence cursor. Missing requests must not starve later receipts.
    let next_seq = (pending.len() > 32).then(|| pending[31].0);
    for (_, id) in pending.into_iter().take(32) {
        let already_bound = row.events.iter().any(|e| {
            e.kind == Kind::Binding && journal::data(e).ok().is_some_and(|b| b["request_id"] == id)
        });
        if already_bound {
            continue;
        }
        let mut hit = w.report_lookup(&id).await?;
        let expected = provenance.get(&id);
        let exp_prop = expected.and_then(|(p, _)| p.as_deref());
        let exp_sweep = expected.and_then(|(_, s)| {
            s.as_ref()
                .map(|(sid, sh, idx)| (sid.as_str(), sh.as_str(), *idx))
        });
        if hit["found"] == true {
            if source_matches(&hit, &row.id, exp_prop, exp_sweep) {
                receipt(root, row, &id, &hit["job_id"], &hit["number"])?;
            } else {
                hit = json!({"found": false, "mismatch": true});
            }
        }
        status.push(json!({"request_id":id,"result":hit}));
    }
    // Also seal completed bindings that still lack a sealed FactSet/v1 (e.g., interrupted sweep).
    // Filter for actually completed runs before applying the per-call cap so cancelled/failed points
    // never starve later completed runs, and paginate if more than 8 completed bindings remain.
    let mut final_next_seq = next_seq;
    if final_next_seq.is_none() {
        let mut sealed_jobs = std::collections::HashSet::new();
        let mut bound = Vec::new();
        for event in &row.events {
            if event.kind == Kind::Evidence {
                if let Ok(set) = journal::data(event) {
                    if set["origin"] == "binding" {
                        if let Some(jid) = set["runs"][0]["job_id"].as_str() {
                            sealed_jobs.insert(jid.to_owned());
                        }
                    }
                }
            } else if event.kind == Kind::Binding {
                if let Ok(b) = journal::data(event) {
                    if let (Some(req), Some(jid), Some(num)) = (
                        b["request_id"].as_str(),
                        b["job_id"].as_str(),
                        b["number"].as_u64(),
                    ) {
                        bound.push((req.to_owned(), jid.to_owned(), num));
                    }
                }
            }
        }
        let mut sealed_count = 0usize;
        for (req_id, jid, num) in bound {
            if sealed_jobs.contains(&jid) {
                continue;
            }
            if sealed_count >= 8 {
                final_next_seq = Some(row.seq);
                break;
            }
            let expected = provenance.get(&req_id);
            let exp_prop = expected.and_then(|(p, _)| p.as_deref());
            let exp_sweep = expected.and_then(|(_, s)| {
                s.as_ref()
                    .map(|(sid, sh, idx)| (sid.as_str(), sh.as_str(), *idx))
            });
            if let Ok(hit) = w.report_lookup(&req_id).await {
                if hit["found"] == true
                    && hit["job_id"] == jid
                    && hit["state"] == "completed"
                    && source_matches(&hit, &row.id, exp_prop, exp_sweep)
                {
                    if let Some(ver) = hit["row_version"].as_u64() {
                        let r = super::facts::Reference {
                            number: num,
                            job_id: jid.clone(),
                            row_version: ver,
                            expected_result_id: None,
                            expected_sha256: None,
                        };
                        if let Ok(facts) = r.read(w).await {
                            if super::document::record(root, row, vec![facts], "binding").is_ok() {
                                sealed_jobs.insert(jid);
                                sealed_count += 1;
                            }
                        }
                    }
                }
            }
        }
    }
    Ok(json!({"hash":row.hash,"attempts":status,"next_seq":final_next_seq}))
}

#[cfg(test)]
pub async fn faults(w: &mut Worker, root: &Path, card: &super::proposal::Proposal) {
    use super::policy::Gate;
    let mut gate = Gate::default();
    let mut row = journal::create(root).unwrap();
    let offer = |gate: &mut Gate, row: &Summary| {
        let v = gate.offer(row, w.generation, card.clone()).unwrap();
        gate.consume(
            row,
            w.generation,
            &card.proposal_hash,
            v["token"].as_str().unwrap(),
            false,
        )
        .unwrap()
    };
    let one = offer(&mut gate, &row);
    let hash = row.hash.clone();
    row.hash.clear();
    assert!(prepare(root, &mut row, &one).is_err());
    row.hash = hash;
    assert!(unbound(&row, 0).unwrap().is_empty());
    let two = offer(&mut gate, &row);
    prepare(root, &mut row, &two).unwrap();
    let three = offer(&mut gate, &row);
    prepare(root, &mut row, &three).unwrap();
    for intent in [&one, &two, &three] {
        assert_eq!(
            w.report_lookup(&intent.request).await.unwrap()["found"],
            false
        )
    }
    // Drop the RPC receipt. Inject a stale journal write, then restart the Worker.
    let job = w
        .report_submit(
            &three.request,
            &row.id,
            &card.proposal_hash,
            &card.snapshot,
            None,
        )
        .await
        .unwrap();
    let hash = row.hash.clone();
    row.hash.clear();
    assert!(receipt(root, &mut row, &three.request, &job["id"], &job["number"]).is_err());
    let mut row = journal::access(root, &row.id, &hash, None).unwrap();
    assert_eq!(unbound(&row, 0).unwrap().len(), 2);
    let mut state = Value::Null;
    for _ in 0..300 {
        state = w.control("status", None).await.unwrap();
        if state["state"] == "completed" {
            break;
        }
        tokio::time::sleep(std::time::Duration::from_millis(100)).await;
    }
    assert_eq!(state["state"], "completed");
    w.shutdown().await;
    let mut next = Worker::start(&crate::tree::Watch::default()).await.unwrap();
    let count = next
        .history_list("visible".into(), None, None)
        .await
        .unwrap()["total"]
        .clone();
    let report = reconcile(&mut next, root, &mut row, 0).await.unwrap();
    assert_eq!(report["attempts"][0]["result"]["found"], false);
    assert_eq!(report["attempts"][1]["result"]["job_id"], job["id"]);
    assert_eq!(unbound(&row, 0).unwrap(), vec![(2, two.request)]);
    // Replay the original request with the original key. The Worker must not spawn.
    assert!(next
        .report_submit(
            &three.request,
            &row.id,
            &card.proposal_hash,
            &card.snapshot,
            None,
        )
        .await
        .is_err());
    assert_eq!(
        next.report_lookup(&three.request).await.unwrap()["job_id"],
        job["id"]
    );
    assert_eq!(
        next.history_list("visible".into(), None, None)
            .await
            .unwrap()["total"],
        count
    );
    println!("submission faults: before intent 0, after intent 0, lost response + failed receipt + restart 1, duplicate 0");
    next.shutdown().await;
}

#[cfg(test)]
#[test]
fn five_fault_boundaries() {
    use super::{policy::Gate, proposal::Proposal};
    let root = crate::workspace::paths().v1.join("fault-ledger");
    for step in 0..5 {
        let mut row = journal::create(&root).unwrap();
        let mut gate = Gate::default();
        let card = Proposal {
            preset: "air-2d".into(),
            proposal_hash: "b".repeat(64),
            snapshot: json!({}),
            sources: Default::default(),
        };
        let offer = gate.offer(&row, 1, card.clone()).unwrap();
        let token = offer["token"].as_str().unwrap();
        let intent = gate
            .consume(&row, 1, &card.proposal_hash, token, false)
            .unwrap();
        let mut attempts = std::collections::HashMap::new();
        if step > 0 {
            prepare(&root, &mut row, &intent).unwrap()
        }
        if step > 1 {
            let job = crate::workspace::uuid().unwrap();
            attempts.insert(intent.request.clone(), job.clone());
            if step == 3 {
                let hash = std::mem::take(&mut row.hash);
                assert!(receipt(&root, &mut row, &intent.request, &json!(job), &json!(1)).is_err());
                row.hash = hash;
            } else if step == 4 {
                receipt(&root, &mut row, &intent.request, &json!(job), &json!(1)).unwrap()
            }
        }
        // A fresh actor must never reconstruct a token from a journal.
        let mut gate = Gate::default();
        let mut row = journal::access(&root, &row.id, &row.hash, None).unwrap();
        assert!(gate
            .consume(&row, 1, &card.proposal_hash, token, false)
            .is_err());
        for (_, id) in unbound(&row, 0).unwrap() {
            if let Some(job) = attempts.get(&id) {
                receipt(&root, &mut row, &id, &json!(job), &json!(1)).unwrap()
            }
        }
        assert_eq!(attempts.len(), usize::from(step > 1));
        assert_eq!(
            row.events
                .iter()
                .filter(|e| e.kind == Kind::Binding)
                .count(),
            attempts.len()
        )
    }
}

pub fn study_origin(thread: &str, a: &Value) -> Value {
    json!({"thread_id":thread,"proposal_seq":a["proposal_seq"],"study_proposal_hash":a["study_proposal_hash"],"task_sha256":a["task_sha256"]})
}
pub(super) async fn study_lookup(w: &mut Worker, request: &Value) -> Reply<Value> {
    super::study_report::rpc(w, json!({"v":1,"op":"report_lookup","request_id":request})).await
}
fn study_matches(row: &Summary, a: &Value, p: &Value, hit: &Value) -> bool {
    let temp = p["kind"] == "preview";
    hit["found"] == true
        && a["automatic"] == false
        && (p["kind"] != "adjoint" || hit["study_id"] != p["source_refs"][0]["study_id"])
        && hit["origin"] == study_origin(&row.id, a)
        && hit["kind"] == p["kind"]
        && hit["job"]["request_id"] == a["request_id"]
        && super::study_report::valid(&hit["job"], "Job")
        && ["study_id", "attempt_id"].iter().all(|k| {
            if temp {
                hit[*k].is_null()
            } else {
                super::study_report::valid(&hit[*k], "ID")
            }
        })
        && hit["settled"].is_boolean()
        && (hit["quality"].is_null()
            || temp
                && hit["quality"]["reference"] == p["source_refs"][0]
                && hit["quality"]["sample"] == p["task"]["sample"])
}
pub fn study_receipt(root: &Path, row: &mut Summary, seq: u64, hit: &Value) -> Reply<()> {
    use super::study_report::{previous, require};
    let a = previous(row, &json!(seq), Kind::StudyApproved)?;
    let p = previous(row, &a["proposal_seq"], Kind::StudyProposal)?;
    require(study_matches(row, &a, &p, hit))?;
    let b = json!({"format":"StudyBinding/v1","approval_seq":seq,"request_id":a["request_id"],"kind":p["kind"],
        "job_id":hit["job"]["job_id"],"study_id":hit["study_id"],"attempt_id":hit["attempt_id"],
        "study_proposal_hash":a["study_proposal_hash"],"task_sha256":a["task_sha256"]});
    if let Some(e) = row.events.iter().find(|e| {
        e.kind == Kind::StudyBinding && journal::data(e).is_ok_and(|d| d["approval_seq"] == seq)
    }) {
        require(journal::data(e)? == b)?;
    } else {
        journal::record(root, row, Kind::StudyBinding, b)?;
    }
    if p["kind"] == "preview"
        && hit["settled"] == true
        && hit["state"] == "completed"
        && hit["quality"].is_object()
    {
        let q = &hit["quality"];
        require(q["reference"] == p["source_refs"][0] && q["sample"] == p["task"]["sample"])?;
        if !row.events.iter().any(|e| {
            e.kind == Kind::QcEvidence
                && journal::data(e).is_ok_and(|d| {
                    d["qc_sha256"] == q["qc_sha256"]
                        && d["plan_sha256"] == q["plan_sha256"]
                        && d["reference"] == q["reference"]
                })
        }) {
            super::study_report::record(root, row, "binding", vec![], Some(q.clone()))?;
        }
    }
    Ok(())
}
pub async fn study_reconcile(
    w: &mut Worker,
    root: &Path,
    row: &mut Summary,
    after: u64,
    out: &mut Value,
) -> Reply<()> {
    let pending = row
        .events
        .iter()
        .filter(|e| e.kind == Kind::StudyApproved && e.seq > after)
        .map(|e| Ok((e.seq, journal::data(e)?)))
        .take(33)
        .collect::<Reply<Vec<_>>>()?;
    if pending.len() > 32 {
        out["next_seq"] = json!(pending[31]
            .0
            .min(out["next_seq"].as_u64().unwrap_or(u64::MAX)));
    }
    let mut studies = vec![];
    for (seq, a) in pending.into_iter().take(32) {
        let hit = study_lookup(w, &a["request_id"])
            .await
            .unwrap_or(Value::Null);
        let p = super::study_report::previous(row, &a["proposal_seq"], Kind::StudyProposal)?;
        let state = if study_matches(row, &a, &p, &hit) {
            study_receipt(root, row, seq, &hit)?;
            hit["state"].as_str().unwrap_or("unconfirmed")
        } else {
            "unconfirmed"
        };
        studies.push(json!({"approval_seq":seq,"state":state,"settled":hit["settled"]}));
    }
    out["studies"] = json!(studies);
    out["hash"] = json!(row.hash);
    Ok(())
}
