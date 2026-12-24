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
    if w.close_prompt().is_some() {
        return Err("请先处理当前计算任务".into());
    }
    if let Some(cancel) = abort {
        cancel.check()?
    }
    prepare(root, row, &intent)?;
    *session.prompt.lock().unwrap() = Some(RUNNING_CLOSE);
    let result = w
        .report_submit(
            &intent.request,
            &intent.thread,
            &intent.card.snapshot,
            abort,
        )
        .await;
    *session.prompt.lock().unwrap() = w.close_prompt();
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
// The worker's durable attempts table is authoritative. Recovery never submits.
pub async fn reconcile(w: &mut Worker, root: &Path, row: &mut Summary, after: u64) -> Reply<Value> {
    let mut status = vec![];
    let pending = unbound(row, after)?;
    // Use an event sequence cursor. Missing requests must not starve later receipts.
    let next_seq = (pending.len() > 32).then(|| pending[31].0);
    for (_, id) in pending.into_iter().take(32) {
        let hit = w.report_lookup(&id).await?;
        if hit["found"] == true {
            receipt(root, row, &id, &hit["job_id"], &hit["number"])?;
        }
        status.push(json!({"request_id":id,"result":hit}));
    }
    Ok(json!({"hash":row.hash,"attempts":status,"next_seq":next_seq}))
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
        .report_submit(&three.request, &row.id, &card.snapshot, None)
        .await
        .unwrap();
    let hash = row.hash.clone();
    row.hash.clear();
    assert!(receipt(root, &mut row, &three.request, &job["id"], &job["number"]).is_err());
    let mut row = journal::access(root, &row.id, &hash, None).unwrap();
    assert_eq!(unbound(&row, 0).unwrap().len(), 2);
    let mut state = Value::Null;
    for _ in 0..300 {
        state = w.control("status").await.unwrap();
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
        .report_submit(&three.request, &row.id, &card.snapshot, None)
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
