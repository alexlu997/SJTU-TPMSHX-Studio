use crate::{
    engine::{Reply, Worker, OFFLINE},
    ntop_save, Session,
};
use serde_json::{json, Value};
use std::{
    sync::{
        atomic::{AtomicU64, Ordering},
        OnceLock,
    },
    time::Duration,
};
use tauri::Manager;
use tokio::sync::oneshot;

#[derive(Debug, Clone, PartialEq)]
pub struct Lease {
    pub generation: u32,
    pub request: String,
    pub job: Option<String>,
    pub cancellable: bool,
    serial: u64,
    deadline: std::sync::Arc<OnceLock<tokio::time::Instant>>,
}

impl Lease {
    fn new(generation: u32, req: &Value) -> Self {
        static NEXT: AtomicU64 = AtomicU64::new(1);
        Self {
            generation,
            request: req["request_id"].as_str().unwrap().to_owned(),
            job: None,
            cancellable: matches!(
                req["task"]["kind"].as_str(),
                Some("quick" | "quick_verify" | "parametric" | "continuous" | "resume" | "fine")
            ),
            serial: NEXT.fetch_add(1, Ordering::Relaxed),
            deadline: Default::default(),
        }
    }
    fn stop_deadline(&self) -> tokio::time::Instant {
        *self
            .deadline
            .get_or_init(|| tokio::time::Instant::now() + Duration::from_secs(10))
    }
    fn owns(&self, other: &Self) -> bool {
        self.serial == other.serial
            && self.generation == other.generation
            && self.request == other.request
            && (self.job.is_none() || self.job == other.job)
    }
}

pub fn error(code: &str) -> Value {
    let msg = match code {
        "busy" => "已有任务正在进行，请稍后再试。",
        "closing" => "工作台正在关闭。",
        "stale_generation" => "会话已更换，请重新选择。",
        "stale_source" => "来源已变化，请重新选择。",
        "request_conflict" => "请求编号已用于其他操作。",
        "unsupported" => "当前计算服务不支持此操作。",
        "path_denied" => "请选择本地普通文件夹，避开安装目录、工作区和链接。",
        "destination_exists" => "目标文件夹已存在，未覆盖。",
        "disk_full" => "磁盘空间不足。",
        "publish_unknown" => "发布结果待核对，请勿重复导出。",
        "io" => "无法写入或核对导出文件。",
        "capacity" => "请求超过桌面资源上限。",
        "point_limit" => "采样点数超过一百万。",
        _ => "请核对请求字段、类型和取值范围。",
    };
    json!({"code":code,"message_zh":msg,"field":null,"retryable":matches!(code,"busy"|"stale_source"|"disk_full"),"current_revision":null})
}
pub fn fail(code: &str) -> Value {
    json!({"v":1,"ok":false,"error":error(code)})
}
pub fn ok(data: Value) -> Value {
    json!({"v":1,"ok":true,"data":data})
}

pub fn id(s: &str) -> bool {
    s.len() == 36
        && s.as_bytes()[14] == b'4'
        && matches!(s.as_bytes()[19], b'8' | b'9' | b'a' | b'b')
        && s.bytes().enumerate().all(|(i, b)| {
            if matches!(i, 8 | 13 | 18 | 23) {
                b == b'-'
            } else {
                b.is_ascii_digit() || (b'a'..=b'f').contains(&b)
            }
        })
}
pub fn hash(s: &str) -> bool {
    s.len() == 64
        && s.bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

fn valid(value: &Value, ty: &str) -> bool {
    static TYPES: OnceLock<Value> = OnceLock::new();
    let schema = TYPES.get_or_init(|| {
        serde_json::from_str(include_str!(
            "../../../src/tm1/applications/worker/study_v1.json"
        ))
        .unwrap()
    });
    if let Some(t) = ty.strip_suffix('?') {
        return value.is_null() || valid(value, t);
    }
    if let Some(t) = ty.strip_suffix("[]") {
        return value
            .as_array()
            .is_some_and(|v| (1..=1024).contains(&v.len()) && v.iter().all(|x| valid(x, t)));
    }
    if let Some(t) = ty.strip_prefix("Map:") {
        return value.as_object().is_some_and(|v| {
            (1..=4).contains(&v.len())
                && v.iter()
                    .all(|(k, x)| valid(&json!(k), "Name") && valid(x, t))
        });
    }
    match ty {
        "Version" => value.as_u64() == Some(1),
        "I" | "N" => value
            .as_u64()
            .is_some_and(|n| n < 1 << 53 && (ty == "I" || n != 0)),
        "B" => value.is_boolean(),
        "P" | "F" => value
            .as_f64()
            .is_some_and(|v| v.is_finite() && (ty == "F" || v > 0.)),
        "H" => value.as_str().is_some_and(hash),
        "ID" => value.as_str().is_some_and(id),
        "Grid" | "Range" => value.as_array().is_some_and(|v| {
            v.len() == if ty == "Grid" { 3 } else { 2 }
                && v.iter()
                    .all(|x| valid(x, if ty == "Grid" { "N" } else { "F" }))
        }),
        "Case" => {
            value.is_object()
                && ["solver", "geometry", "bc_A", "bc_B", "fluid_A", "fluid_B"]
                    .iter()
                    .all(|k| value[k].is_object())
        }
        "Name" | "S" => value.as_str().is_some_and(|s| {
            !s.is_empty()
                && s.trim() == s
                && s.chars().count() <= if ty == "S" { 240 } else { 64 }
                && !s.contains(['\\', '/'])
                && !s.chars().any(char::is_control)
                && !matches!(s, "__proto__" | "prototype" | "constructor" | "." | "..")
        }),
        _ if ty.contains('|') || ty.starts_with('=') => value
            .as_str()
            .is_some_and(|s| ty.trim_start_matches('=').split('|').any(|a| a == s)),
        _ => {
            let Some(rule) = schema.get(ty) else {
                return false;
            };
            if let Some(t) = rule.as_str() {
                return valid(value, t);
            }
            let Some(obj) = value.as_object() else {
                return false;
            };
            let mut rules = vec![rule];
            let mut seen = 0;
            while let Some(item) = rules.pop() {
                for (key, sub) in item.as_object().unwrap() {
                    if let Some(tag) = key.strip_prefix('@') {
                        let Some(case) = value[tag].as_str().and_then(|s| sub.get(s)) else {
                            return false;
                        };
                        rules.push(case);
                    } else if let Some(field) = obj.get(key.trim_end_matches('?')) {
                        if !valid(field, sub.as_str().unwrap()) {
                            return false;
                        }
                    } else if key.ends_with('?') {
                        continue;
                    } else {
                        return false;
                    }
                    seen += 1;
                }
            }
            seen == obj.len()
        }
    }
}
pub fn validate(req: &Value, ty: &str) -> Result<(), &'static str> {
    if serde_json::to_vec(req).map_or(true, |b| b.len() > 256 * 1024) {
        return Err("capacity");
    }
    if !valid(req, ty) {
        return Err("invalid");
    }
    if ty != "Request" {
        return Ok(());
    }
    let task = &req["task"];
    let kind = task["kind"].as_str().unwrap_or("");
    if kind == "export"
        || req["limit"].as_u64().unwrap_or(1) > if req["op"] == "list" { 50 } else { 100 }
        || task["base"]["revision"].as_u64().unwrap_or(0) > u32::MAX as u64
    {
        return Err("invalid");
    }
    for name in ["cases", "conditions"] {
        if task[name].as_array().is_some_and(|a| a.len() > 4) {
            return Err("capacity");
        }
    }
    for key in ["fine_grid", "coarse_grid"] {
        if let Some(grid) = task[key].as_array() {
            if grid.iter().any(|v| v.as_u64().unwrap() < 2)
                || grid
                    .iter()
                    .fold(1u64, |n, v| n.saturating_mul(v.as_u64().unwrap()))
                    > 10_000_000
            {
                return Err("capacity");
            }
        }
    }
    if kind == "continuous" {
        let f = &task["field_spec"];
        let n = |k: &str| f[k].as_u64().unwrap_or(1);
        let (x, y, z) = (n("n_ctrl_x"), n("n_ctrl_y"), n("n_ctrl_z"));
        let independent = if f["symmetric_y"] == true {
            y.div_ceil(2)
        } else {
            y
        };
        if x.max(y).max(z) > 32 || 2 * x * independent * z > 1024 {
            return Err("capacity");
        }
        if n("spline_order") > 3
            || (task["objective_mode"] == "min_mass") == task["mass_requirements"].is_null()
        {
            return Err("invalid");
        }
    }
    if kind == "parametric" {
        let space = &task["parametric_space"];
        let vars = space["variables"].as_array().unwrap();
        if !(2..=8).contains(&vars.len())
            || vars.len() != space["bounds"].as_array().unwrap().len()
            || vars.iter().enumerate().any(|(i, v)| vars[..i].contains(v))
        {
            return Err("invalid");
        }
    }
    if kind == "preview" {
        let c = task["sample"]["counts"].as_array().unwrap();
        if c.iter()
            .fold(1u64, |p, x| p.saturating_mul(x.as_u64().unwrap()))
            > 1_000_000
        {
            return Err("point_limit");
        }
        if task["sample"]["sampling"] == "boundaries" && c[..2].iter().any(|x| x == 1) {
            return Err("invalid");
        }
    }
    if kind == "quick" {
        if task["mode"] == "fixed" && task["refine"] == true {
            return Err("invalid");
        }
        if task["cases"]
            .as_array()
            .unwrap()
            .iter()
            .any(|v| v["Q_W"].is_null() == v["dT_hot_K"].is_null())
        {
            return Err("invalid");
        }
        if let Some(nodes) = task["nodes"].as_object() {
            if nodes
                .values()
                .map(|a| a.as_array().unwrap().len())
                .product::<usize>()
                > 1024
            {
                return Err("capacity");
            }
        }
    }
    if let Some(search) = task["search"].as_object() {
        let mode = if kind == "parametric" {
            &task["parametric_requirements"]["objective_mode"]
        } else {
            &task["objective_mode"]
        };
        if search["method"] != "sobol"
            && (mode == "pareto_q_dp") != (search["method"] == "qlognehvi")
        {
            return Err("invalid");
        }
        let n = |key: &str| search[key].as_u64().unwrap();
        if n("seed") > 0x7fffffff
            || n("n_init").saturating_add(n("n_iter").saturating_mul(n("q_batch"))) > 1024
            || n("q_batch") > 1024
        {
            return Err("capacity");
        }
    }
    Ok(())
}

pub async fn rpc(w: &mut Worker, op: &str, request: &Value) -> Reply<Value> {
    if !w.study_ops.iter().any(|x| x == op) {
        return Ok(fail("unsupported"));
    }
    let value = w.rpc(op, json!({"request":request})).await?;
    if let Some(err) = value.get("study_error") {
        return Ok(json!({"v":1,"ok":false,"error":err}));
    }
    if serde_json::to_vec(&value).map_or(true, |v| v.len() > 2 * 1024 * 1024) {
        return Ok(fail("capacity"));
    }
    Ok(ok(value))
}

pub fn generation_ok(session: &Session, generation: u32) -> bool {
    generation != 0 && session.active_generation.load(Ordering::Acquire) == generation
}

fn reserve(session: &Session, lease: &Lease) -> Result<(), &'static str> {
    let mut gate = session.sweep.lock().unwrap();
    if gate.closing {
        return Err("closing");
    }
    if gate.occupied() {
        return Err("busy");
    }
    gate.study = Some(lease.clone());
    Ok(())
}
fn release(session: &Session, lease: &Lease) {
    let mut gate = session.sweep.lock().unwrap();
    if !gate.retiring_study && gate.study.as_ref().is_some_and(|s| lease.owns(s)) {
        gate.study = None
    }
}
fn public(mut value: Value) -> Value {
    if let Some(obj) = value["data"].as_object_mut() {
        obj.remove("staged");
    }
    value
}

#[tauri::command]
pub async fn study(app: tauri::AppHandle, generation: u32, request: Value) -> Reply<Value> {
    let session = app.state::<Session>();
    if !generation_ok(&session, generation) {
        return Ok(fail("stale_generation"));
    }
    if let Err(code) = validate(&request, "Request") {
        return Ok(fail(code));
    }
    let op = match request["op"].as_str() {
        Some("caps") => "study.caps",
        Some("open") => "study.open",
        Some("list") => "study.list",
        Some("status") => "study.status",
        Some("lookup") => "study.lookup",
        Some("detail") => "study.detail",
        Some("control") => "study.control",
        Some("submit") => return start(app.clone(), generation, request, None).await,
        _ => return Ok(fail("invalid")),
    };
    let mut w = session.current(generation).await?;
    let mut result = rpc(&mut w, op, &request).await?;
    if op == "study.caps" && result["ok"] == true {
        let gate = session.sweep.lock().unwrap();
        let owner = if gate.closing {
            "closing"
        } else if gate.is_active() {
            "sweep"
        } else if gate.study.is_some() && result["data"]["owner"] != "publishing" {
            "study"
        } else {
            w.study_owner()
        };
        if owner != "idle" {
            result["data"]["owner"] = json!(owner);
        }
    }
    if result["data"]["settled"] == true {
        let job = &result["data"]["job"];
        let mut gate = session.sweep.lock().unwrap();
        if !gate.retiring_study
            && gate.study.as_ref().is_some_and(|a| {
                a.generation == generation
                    && job["request_id"] == a.request
                    && a.job.as_deref().is_some_and(|id| job["job_id"] == id)
            })
        {
            gate.study = None;
        }
    }
    if op == "study.control"
        && request["action"] == "cancel"
        && result["data"]["cancel_requested"] == true
    {
        let active = session.sweep.lock().unwrap().study.clone();
        if let Some(owner) = active.filter(|a| {
            a.cancellable
                && a.generation == generation
                && request["job"]["request_id"] == a.request
                && a.job
                    .as_deref()
                    .is_some_and(|j| request["job"]["job_id"] == j)
        }) {
            let deadline = owner.stop_deadline();
            let host = app.clone();
            tauri::async_runtime::spawn(async move {
                tokio::time::sleep_until(deadline).await;
                retire(&host.state::<Session>(), &owner).await;
            });
        }
    }
    drop(w);
    ntop_save::merge(&session, generation, &mut result);
    Ok(public(result))
}

pub async fn start(
    app: tauri::AppHandle,
    generation: u32,
    req: Value,
    parent: Option<ntop_save::Destination>,
) -> Reply<Value> {
    let (tx, rx) = oneshot::channel();
    tauri::async_runtime::spawn(async move {
        let session = app.state::<Session>();
        let mut lease = Lease::new(generation, &req);
        let result = admit(&session, &mut lease, &req).await;
        let mut first = match result {
            Ok(v) => v,
            Err(e) => {
                release(&session, &lease);
                let _ = tx.send(Err(e));
                return;
            }
        };
        let owned = session.sweep.lock().unwrap().study.as_ref() == Some(&lease);
        ntop_save::merge(&session, generation, &mut first);
        let _ = tx.send(Ok(public(first.clone())));
        if !owned {
            return;
        }
        if first["ok"] == true && first["data"]["settled"] == false {
            let job = first["data"]["job"].clone();
            drive(&session, &lease, job, parent).await;
        }
        release(&session, &lease);
    });
    rx.await.map_err(|_| OFFLINE)?
}

async fn admit(session: &Session, lease: &mut Lease, req: &Value) -> Reply<Value> {
    let mut w = session.current(lease.generation).await?;
    let key = json!({"v":1,"op":"lookup","request_id":lease.request});
    let prior = rpc(&mut w, "study.lookup", &key).await?;
    if prior["ok"] != true {
        return Ok(prior);
    }
    if !prior["data"].is_null() {
        return rpc(&mut w, "study.submit", req).await;
    }
    if session
        .exports
        .lock()
        .unwrap()
        .cancelled
        .contains_key(&lease.request)
    {
        return Ok(fail("request_conflict"));
    }
    if w.close_prompt().is_some() {
        return Ok(fail("busy"));
    }
    if let Err(code) = reserve(session, lease) {
        return Ok(fail(code));
    }
    let base = &req["task"]["base"];
    if !base.is_null() {
        let rev = base["revision"].as_u64().unwrap() as u32;
        if w.checked(rev, base["config"].clone()).await.is_err() {
            return if w.alive() {
                Ok(fail("stale_source"))
            } else {
                Err(OFFLINE.into())
            };
        }
    }
    if session.sweep.lock().unwrap().closing {
        return Ok(fail("closing"));
    }
    let result = rpc(&mut w, "study.submit", req).await?;
    if result["ok"] == true {
        let job = &result["data"]["job"];
        if job["request_id"] != lease.request || !job["job_id"].as_str().is_some_and(id) {
            return Err(OFFLINE.into());
        }
        let mut gate = session.sweep.lock().unwrap();
        if gate.study.as_ref() != Some(lease) {
            return Err(OFFLINE.into());
        }
        lease.job = job["job_id"].as_str().map(str::to_owned);
        gate.study = Some(lease.clone());
    }
    Ok(result)
}

async fn drive(
    session: &Session,
    lease: &Lease,
    job: Value,
    parent: Option<ntop_save::Destination>,
) {
    let request = json!({"v":1,"op":"status","job":job});
    loop {
        tokio::time::sleep(Duration::from_millis(350)).await;
        let Ok(mut w) = session.current(lease.generation).await else {
            return;
        };
        if session.sweep.lock().unwrap().study.as_ref() != Some(lease) {
            return;
        }
        let Ok(status) = rpc(&mut w, "study.status", &request).await else {
            return;
        };
        let snap = &status["data"];
        if snap["job"] != job {
            continue;
        }
        if snap["settled"] == true {
            return;
        }
        if snap["state"] == "publishing" {
            let Ok(sid) = w.study_session() else { return };
            let permit = session.publication.lock().await;
            drop(w);
            ntop_save::publish(session, lease.generation, sid, snap.clone(), parent, permit).await;
            return;
        }
    }
}

async fn retire(session: &Session, owner: &Lease) {
    {
        let mut gate = session.sweep.lock().unwrap();
        if gate.retiring_study
            || !gate
                .study
                .as_ref()
                .is_some_and(|current| owner.owns(current))
        {
            return;
        }
        gate.retiring_study = true;
    }
    session.force_terminate_generation(owner.generation).await;
    let mut gate = session.sweep.lock().unwrap();
    if gate
        .study
        .as_ref()
        .is_some_and(|current| owner.owns(current))
    {
        gate.study = None
    }
    gate.retiring_study = false;
}
pub fn close(app: tauri::AppHandle, owner: Lease) {
    tauri::async_runtime::spawn(async move {
        let session = app.state::<Session>();
        let cancel = async {
            let mut sent = false;
            loop {
                let current = session.sweep.lock().unwrap().study.clone();
                let Some(active) = current.filter(|s| owner.owns(s)) else {
                    return;
                };
                if !sent && active.job.is_some() {
                    let Ok(mut w) = session.current(active.generation).await else {
                        return;
                    };
                    if session.sweep.lock().unwrap().study.as_ref() != Some(&active) {
                        return;
                    }
                    let req = json!({"v":1,"op":"control","job":{"job_id":active.job,"request_id":active.request},"action":"cancel"});
                    let _ = rpc(&mut w, "study.control", &req).await;
                    sent = true;
                }
                tokio::time::sleep(Duration::from_millis(100)).await;
            }
        };
        if tokio::time::timeout_at(owner.stop_deadline(), cancel)
            .await
            .is_err()
        {
            retire(&session, &owner).await;
        }
        if session.sweep.lock().unwrap().closing {
            app.exit(0)
        }
    });
}

#[cfg(test)]
pub(crate) fn race_sweep(approved: &crate::harness::sweep::ApprovedSweep) {
    let session = Session::default();
    let request = json!({"request_id":crate::workspace::uuid().unwrap(),"task":{"kind":"quick"}});
    let lease = Lease::new(approved.generation, &request);
    let barrier = std::sync::Barrier::new(2);
    std::thread::scope(|pool| {
        let sweep = pool.spawn(|| {
            barrier.wait();
            session.sweep.lock().unwrap().try_begin(approved).is_ok()
        });
        barrier.wait();
        let study = reserve(&session, &lease).is_ok();
        assert_ne!(sweep.join().unwrap(), study);
    });
    assert!(session
        .reserve_run(approved.generation, crate::engine::RUNNING_CLOSE)
        .is_err());
    let session = Session::default();
    reserve(&session, &lease).unwrap();
    assert!(session.sweep.lock().unwrap().try_begin(approved).is_err());
    release(&session, &lease);
    session.sweep.lock().unwrap().try_begin(approved).unwrap();
    assert_eq!(reserve(&session, &lease), Err("busy"));
}

#[cfg(test)]
mod tests {
    use super::*;
    async fn run(
        s: &Session,
        g: u32,
        task: Value,
        parent: Option<ntop_save::Destination>,
    ) -> Value {
        let q =
            json!({"v":1,"op":"submit","request_id":crate::workspace::uuid().unwrap(),"task":task});
        if parent.is_none() {
            validate(&q, "Request").unwrap()
        }
        let mut lease = Lease::new(g, &q);
        let accepted = admit(s, &mut lease, &q).await.unwrap();
        assert_eq!(accepted["ok"], true, "{accepted}");
        let job = accepted["data"]["job"].clone();
        assert!(s.reserve_run(g, crate::engine::RUNNING_CLOSE).is_err());
        assert_eq!(
            admit(s, &mut Lease::new(g, &q), &q).await.unwrap()["data"]["job"],
            job
        );
        tokio::time::timeout(
            Duration::from_secs(60),
            drive(s, &lease, job.clone(), parent),
        )
        .await
        .unwrap();
        release(s, &lease);
        let mut w = s.current(g).await.unwrap();
        let mut result = rpc(
            &mut w,
            "study.status",
            &json!({"v":1,"op":"status","job":job}),
        )
        .await
        .unwrap();
        ntop_save::merge(s, g, &mut result);
        assert_eq!(result["data"]["state"], "completed", "{result}");
        assert!(result["data"].get("staged").is_none());
        result["data"].take()
    }

    #[tokio::test]
    #[ignore = "requires a configured Python interpreter and published native libraries"]
    async fn study_real_worker_publication() {
        let s = Session::default();
        let mut w = Worker::start(&s.watch).await.unwrap();
        let g = w.generation;
        ntop_save::recover(&mut w).await.unwrap();
        s.active_generation.store(g, Ordering::Release);
        *s.worker.lock().await = Some(w);
        let mut q: Value = serde_json::from_str(include_str!(
            "../../../tests/python/worker/fixtures/study_v1/quick_request.json"
        ))
        .unwrap();
        let record = run(&s, g, q["request"]["task"].take(), None).await;
        let pick = {
            let mut w = s.current(g).await.unwrap();
            let view=rpc(&mut w,"study.open",&json!({"v":1,"op":"open","study_id":record["study_id"],"revision":record["revision"],"limit":2,"attempt_id":null,"cursor":null})).await.unwrap();
            let key = &view["data"]["rows"]["items"][1]["key"];
            let detail = rpc(
                &mut w,
                "study.detail",
                &json!({"v":1,"op":"detail","key":key}),
            )
            .await
            .unwrap();
            detail["data"]["choices"][0]["pick"].clone()
        };
        let preview=run(&s,g,json!({"kind":"preview","source":{"kind":"candidate","pick":pick},"sample":{"counts":[2,3,4],"sampling":"boundaries","extrusion_depth_mm":null}}),None).await;
        let value = &preview["result"]["value"];
        let parent = std::env::temp_dir().join(crate::workspace::uuid().unwrap());
        std::fs::create_dir(&parent).unwrap();
        let receipt=run(&s,g,json!({"kind":"export","plan_sha256":value["plan_sha256"],"preview_token":value["preview_token"]}),Some(ntop_save::destination(parent.clone()).unwrap())).await;
        let fields = &receipt["result"]["value"];
        assert_eq!(fields["files"].as_array().unwrap().len(), 7);
        assert!(fields["reveal_token"].as_str().is_some_and(hash));
        assert!(parent
            .join(fields["folder_label"].as_str().unwrap())
            .join("provenance.json")
            .is_file());
        s.stop(Duration::from_secs(6)).await;
        let mut cold = ok(receipt.clone());
        ntop_save::merge(&Session::default(), g + 1, &mut cold);
        assert!(cold["data"]["result"]["value"]["reveal_token"].is_null());
        assert_eq!(cold["data"]["result"]["value"]["files"], fields["files"]);
    }

    #[tokio::test]
    async fn expired_control_does_not_stop_a_replacement() {
        let session = Session::default();
        let request =
            json!({"request_id":crate::workspace::uuid().unwrap(),"task":{"kind":"continuous"}});
        let mut first = Lease::new(7, &request);
        first.job = Some(crate::workspace::uuid().unwrap());
        reserve(&session, &first).unwrap();
        let deadline = first.stop_deadline();
        tokio::task::yield_now().await;
        assert_eq!(first.stop_deadline(), deadline);
        release(&session, &first);
        let next = Lease::new(7, &request);
        reserve(&session, &next).unwrap();
        retire(&session, &first).await;
        assert_eq!(session.sweep.lock().unwrap().study.as_ref(), Some(&next));
    }

    #[test]
    fn accepts_optimization_contracts() {
        for fixture in [
            include_str!("../../../tests/python/worker/fixtures/study_v1/parametric_request.json"),
            include_str!("../../../tests/python/worker/fixtures/study_v1/continuous_request.json"),
        ] {
            let envelope: Value = serde_json::from_str(fixture).unwrap();
            assert_eq!(validate(&envelope["request"], "Request"), Ok(()));
        }
    }

    #[test]
    fn rejects_injection_and_duplicate_reservation() {
        let mut q: Value = serde_json::from_str::<Value>(include_str!(
            "../../../tests/python/worker/fixtures/study_v1/quick_request.json"
        ))
        .unwrap()["request"]
            .take();
        assert_eq!(validate(&q, "Request"), Ok(()));
        q["task"]["args_file"] = json!("bad");
        assert_eq!(validate(&q, "Request"), Err("invalid"));
        let session = Session::default();
        let a = Lease::new(1, &q);
        let b = Lease::new(1, &q);
        reserve(&session, &a).unwrap();
        assert_eq!(reserve(&session, &b), Err("busy"));
        release(&session, &a);
        reserve(&session, &b).unwrap();
        release(&session, &a);
        assert!(session.sweep.lock().unwrap().occupied());
        release(&session, &b);
        session.sweep.lock().unwrap().freeze_for_close();
        assert_eq!(reserve(&session, &a), Err("closing"));
    }
}
