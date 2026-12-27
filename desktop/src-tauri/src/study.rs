use crate::RecoverLock;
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
    helper: bool,
    serial: u64,
    deadline: std::sync::Arc<OnceLock<tokio::time::Instant>>,
}

impl Lease {
    fn new(generation: u32, req: &Value) -> Option<Self> {
        static NEXT: AtomicU64 = AtomicU64::new(1);
        Some(Self {
            generation,
            request: req["request_id"].as_str().filter(|s| id(s))?.to_owned(),
            helper: matches!(
                req["task"]["kind"].as_str(),
                Some("seed" | "load" | "preview")
            ),
            job: None,
            cancellable: matches!(
                req["task"]["kind"].as_str(),
                Some("quick" | "quick_verify" | "parametric" | "continuous" | "resume" | "fine")
            ) || (req["task"]["kind"] == "preview"
                && req["task"]["sample"]["route"] == "phase_v2"),
            serial: NEXT.fetch_add(1, Ordering::Relaxed),
            deadline: Default::default(),
        })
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
    static TYPES: OnceLock<Option<Value>> = OnceLock::new();
    let Some(schema) = TYPES.get_or_init(|| {
        serde_json::from_str(include_str!(
            "../../../src/tm1/applications/worker/study_v1.json"
        ))
        .ok()
    }) else {
        return false;
    };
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
                let Some(fields) = item.as_object() else {
                    return false;
                };
                for (key, sub) in fields {
                    if let Some(tag) = key.strip_prefix('@') {
                        let optional = tag.ends_with('?');
                        let tag = tag.trim_end_matches('?');
                        if optional && value.get(tag).is_none() {
                            rules.push(&sub[""]);
                            continue;
                        }
                        let Some(case) = value[tag]
                            .as_str()
                            .filter(|s| !s.is_empty())
                            .and_then(|s| sub.get(s))
                        else {
                            return false;
                        };
                        rules.push(case);
                    } else if let Some(field) = obj.get(key.trim_end_matches('?')) {
                        if !sub.as_str().is_some_and(|ty| valid(field, ty)) {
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
fn fits_json(value: &Value, limit: usize) -> bool {
    struct Budget(usize);
    impl std::io::Write for Budget {
        fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
            self.0 = self
                .0
                .checked_sub(bytes.len())
                .ok_or(std::io::ErrorKind::WriteZero)?;
            Ok(bytes.len())
        }
        fn flush(&mut self) -> std::io::Result<()> {
            Ok(())
        }
    }
    serde_json::to_writer(Budget(limit), value).is_ok()
}

fn count_product(counts: &[Value], minimum: u64) -> Result<u64, &'static str> {
    counts.iter().try_fold(1u64, |product, v| {
        let n = v.as_u64().ok_or("invalid")?;
        if n < minimum {
            return Err("capacity");
        }
        Ok(product.saturating_mul(n))
    })
}

pub fn validate(req: &Value, ty: &str) -> Result<(), &'static str> {
    if !fits_json(req, 256 * 1024) {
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
            if count_product(grid, 2)? > 10_000_000 {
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
        if task
            .get("smoothness")
            .is_some_and(|s| s.get("max_grad_L").is_none() && s.get("max_grad_t").is_none())
            || n("spline_order") > 3
            || (task["objective_mode"] == "min_mass") == task["mass_requirements"].is_null()
        {
            return Err("invalid");
        }
    }
    if kind == "parametric" {
        let space = &task["parametric_space"];
        let vars = space["variables"].as_array().ok_or("invalid")?;
        if !(2..=8).contains(&vars.len())
            || vars.len() != space["bounds"].as_array().ok_or("invalid")?.len()
            || vars.iter().enumerate().any(|(i, v)| vars[..i].contains(v))
        {
            return Err("invalid");
        }
    }
    if kind == "preview" {
        let c = task["sample"]["counts"].as_array().ok_or("invalid")?;
        let phase = task["sample"]["route"] == "phase_v2";
        if let Some(implicit) = task["sample"]["implicit_counts"].as_array() {
            count_product(implicit, 2)?;
        }
        if count_product(c, if phase { 2 } else { 1 })? > 1_000_000 {
            return Err("point_limit");
        }
        if task["sample"]["sampling"] == "boundaries" && c.iter().take(2).any(|x| x == 1) {
            return Err("invalid");
        }
    }
    if matches!(kind, "quick" | "parametric") {
        let parent = task.get("parametric_space").unwrap_or(task);
        let arr = parent["arrangement"].as_str().unwrap_or("");
        let tpl = &parent["port_template"];
        let tkind = tpl["kind"].as_str().unwrap_or("");
        if tkind == "shanghai_staggered" && arr != "cross" {
            return Err("invalid");
        }
        if tkind == "partial_template" {
            let da = tpl["side_A"]["dir"].as_u64().unwrap_or(0);
            let db = tpl["side_B"]["dir"]
                .as_u64()
                .unwrap_or(if arr == "cross" { 3 } else { 1 });
            let ok = match arr {
                "counter" => da / 2 == db / 2 && da != db,
                "cross" => da / 2 != db / 2,
                _ => false,
            };
            if !ok {
                return Err("invalid");
            }
        }
    }
    if kind == "quick" {
        if task["mode"] == "full_3d"
            && (task["refine"] != false
                || task["desktop_hx_v1"] != true
                || !task["envelopes_m"].as_array().is_some_and(|rows| {
                    rows.iter()
                        .all(|v| v.as_array().is_some_and(|a| a.len() == 3))
                }))
        {
            return Err("invalid");
        }
        if task["mode"] == "fixed" && task["refine"] == true {
            return Err("invalid");
        }
        if task["cases"]
            .as_array()
            .ok_or("invalid")?
            .iter()
            .any(|v| v["Q_W"].is_null() == v["dT_hot_K"].is_null())
        {
            return Err("invalid");
        }
        if let Some(nodes) = task["nodes"].as_object() {
            if nodes
                .values()
                .try_fold(1usize, |n, a| {
                    a.as_array().map(|v| n.saturating_mul(v.len()))
                })
                .ok_or("invalid")?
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
        let n = |key: &str| search.get(key).and_then(Value::as_u64).ok_or("invalid");
        if n("seed")? > 0x7fffffff
            || n("n_init")?.saturating_add(n("n_iter")?.saturating_mul(n("q_batch")?)) > 1024
            || n("q_batch")? > 1024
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
    if !fits_json(&value, 2 * 1024 * 1024) {
        return Ok(fail("capacity"));
    }
    Ok(ok(value))
}

pub fn generation_ok(session: &Session, generation: u32) -> bool {
    generation != 0 && session.active_generation.load(Ordering::Acquire) == generation
}

fn reserve(session: &Session, lease: &Lease) -> Result<(), &'static str> {
    let mut gate = session.sweep.recover_lock();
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
    let mut gate = session.sweep.recover_lock();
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
        let gate = session.sweep.recover_lock();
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
    if result["ok"] == true
        && result["data"]["settled"] == true
        && result["data"]["kind"] != "export"
    {
        let job = &result["data"]["job"];
        let mut gate = session.sweep.recover_lock();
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
        let active = session.sweep.recover_lock().study.clone();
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
    let Some(mut lease) = Lease::new(generation, &req) else {
        return Ok(fail("invalid"));
    };
    let (tx, rx) = oneshot::channel();
    tauri::async_runtime::spawn(async move {
        let session = app.state::<Session>();
        let result = admit(&session, &mut lease, &req).await;
        let mut first = match result {
            Ok(v) => v,
            Err(e) => {
                release(&session, &lease);
                let _ = tx.send(Err(e));
                return;
            }
        };
        let owned = session.sweep.recover_lock().study.as_ref() == Some(&lease);
        ntop_save::merge(&session, generation, &mut first);
        if !owned || first["ok"] != true || first["data"]["settled"] != false {
            if owned {
                release(&session, &lease);
            }
            let _ = tx.send(Ok(public(first)));
            return;
        }
        let job = first["data"]["job"].clone();
        let monitor = drive(&session, &lease, job, parent);
        tokio::pin!(monitor);
        // Coalesce a short projection into its submit reply. Never drop an in-flight RPC.
        if lease.helper {
            tokio::select! {
                done = &mut monitor => {
                    let reply = match done {
                        Ok(status) => {
                            release(&session, &lease);
                            Ok(public(status.unwrap_or(first)))
                        }
                        Err(error) => {
                            disconnect_for_recovery(&session, &lease).await;
                            Err(error)
                        }
                    };
                    let _ = tx.send(reply);
                    return;
                }
                _ = tokio::time::sleep(Duration::from_millis(300)) => {}
            }
        }
        let _ = tx.send(Ok(public(first)));
        if monitor.await.is_err() {
            disconnect_for_recovery(&session, &lease).await;
        } else {
            release(&session, &lease);
        }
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
        .recover_lock()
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
        let Some(rev) = base["revision"]
            .as_u64()
            .and_then(|n| u32::try_from(n).ok())
        else {
            return Ok(fail("invalid"));
        };
        if w.checked(rev, base["config"].clone()).await.is_err() {
            return if w.alive() {
                Ok(fail("stale_source"))
            } else {
                Err(OFFLINE.into())
            };
        }
    }
    if session.sweep.recover_lock().closing {
        return Ok(fail("closing"));
    }
    let result = rpc(&mut w, "study.submit", req).await?;
    if result["ok"] == true {
        let job = &result["data"]["job"];
        if job["request_id"] != lease.request || !job["job_id"].as_str().is_some_and(id) {
            return Err(OFFLINE.into());
        }
        let mut gate = session.sweep.recover_lock();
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
) -> Reply<Option<Value>> {
    let request = json!({"v":1,"op":"status","job":job});
    let mut errors = 0;
    let started = tokio::time::Instant::now();
    let mut delay = if lease.helper { 16 } else { 350 };
    loop {
        tokio::time::sleep(Duration::from_millis(delay)).await;
        let ceiling = if lease.helper && started.elapsed() < Duration::from_millis(300) {
            48
        } else {
            350
        };
        delay = (delay * 2).min(ceiling);
        let mut w = session.current(lease.generation).await?;
        if session.sweep.recover_lock().study.as_ref() != Some(lease) {
            return Ok(None);
        }
        let status = rpc(&mut w, "study.status", &request).await?;
        let snap = &status["data"];
        if status["ok"] != true || snap["job"] != job || !snap["settled"].is_boolean() {
            errors += 1;
            if errors >= 3 {
                return Err(OFFLINE.into());
            }
            continue;
        }
        errors = 0;
        if snap["settled"] == true {
            return Ok(Some(status));
        }
        if snap["state"] == "publishing" {
            let sid = w.study_session()?;
            let permit = session.publication.lock().await;
            {
                let gate = session.sweep.recover_lock();
                if gate.retiring_study || gate.study.as_ref() != Some(lease) {
                    return Ok(None);
                }
            }
            drop(w);
            return ntop_save::publish(session, lease, sid, snap.clone(), parent, permit)
                .await
                .map(|_| None);
        }
    }
}

// The monitor reports disconnection. Keep the exact lease until a new Worker reconciles it.
async fn disconnect_for_recovery(session: &Session, owner: &Lease) {
    let mut slot = session.worker.lock().await;
    if !session
        .sweep
        .recover_lock()
        .study
        .as_ref()
        .is_some_and(|active| owner.owns(active))
    {
        return;
    }
    if let Some(w) = slot.as_mut().filter(|w| w.generation == owner.generation) {
        let _ = w.confirm_exit().await;
    }
}

pub async fn recover(session: &Session, worker: &mut Worker) -> Reply<()> {
    let old = session.sweep.recover_lock().study.clone();
    let _permit = session.publication.lock().await;
    ntop_save::recover(session, worker).await?;
    if let Some(owner) = old {
        if owner.generation == worker.generation {
            return Err(OFFLINE.into());
        }
        release(session, &owner);
    }
    Ok(())
}

async fn retire(session: &Session, owner: &Lease) {
    {
        let mut gate = session.sweep.recover_lock();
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
    let mut gate = session.sweep.recover_lock();
    if gate
        .study
        .as_ref()
        .is_some_and(|current| owner.owns(current))
    {
        gate.study = None
    }
    gate.retiring_study = false;
}
fn may_exit(session: &Session, owner: &Lease) -> bool {
    let gate = session.sweep.recover_lock();
    let generation = session.active_generation.load(Ordering::Acquire);
    gate.closing
        && (generation == 0 || generation == owner.generation)
        && gate.study.as_ref().is_none_or(|a| owner.owns(a))
}
pub fn close(app: tauri::AppHandle, owner: Lease) {
    tauri::async_runtime::spawn(async move {
        let session = app.state::<Session>();
        let cancel = async {
            let mut sent = false;
            loop {
                let current = session.sweep.recover_lock().study.clone();
                let Some(active) = current.filter(|s| owner.owns(s)) else {
                    return;
                };
                if active.cancellable && !sent && active.job.is_some() {
                    let Ok(mut w) = session.current(active.generation).await else {
                        return;
                    };
                    if session.sweep.recover_lock().study.as_ref() != Some(&active) {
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
            if owner.cancellable {
                retire(&session, &owner).await;
            } else {
                disconnect_for_recovery(&session, &owner).await;
            }
        }
        // Do not exit while a blocking rename or target verification is in progress.
        let _permit = session.publication.lock().await;
        if may_exit(&session, &owner) {
            app.exit(0)
        }
    });
}

#[cfg(test)]
pub(crate) fn race_sweep(approved: &crate::harness::sweep::ApprovedSweep) {
    let session = Session::default();
    let request = json!({"request_id":crate::workspace::uuid().unwrap(),"task":{"kind":"quick"}});
    let lease = Lease::new(approved.generation, &request).unwrap();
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
    #[test]
    fn count_serialized_utf8_and_escape_bytes_exactly() {
        for value in [
            json!({"文本":"引号\"和换行\n"}),
            json!([1, null, true]),
            json!("a".repeat(2 * 1024 * 1024)),
        ] {
            let n = serde_json::to_vec(&value).unwrap().len();
            assert!(fits_json(&value, n));
            assert!(!fits_json(&value, n - 1));
        }
    }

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
        let mut lease = Lease::new(g, &q).unwrap();
        let start = std::time::Instant::now();
        let accepted = admit(s, &mut lease, &q).await.unwrap();
        assert_eq!(accepted["ok"], true, "{accepted}");
        let job = accepted["data"]["job"].clone();
        assert!(s.reserve_run(g, crate::engine::RUNNING_CLOSE).is_err());
        assert_eq!(
            admit(s, &mut Lease::new(g, &q).unwrap(), &q).await.unwrap()["data"]["job"],
            job
        );
        tokio::time::timeout(
            Duration::from_secs(60),
            drive(s, &lease, job.clone(), parent),
        )
        .await
        .unwrap()
        .unwrap();
        if lease.helper {
            eprintln!("Study {} elapsed {:?}", q["task"]["kind"], start.elapsed());
        }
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

    enum AckFault {
        TransientWrite,
        Restart,
        LostReply,
    }
    async fn interrupted_publication(s: &Session, pick: &Value, fault: AckFault) {
        use std::fs;
        let generation = s.active_generation.load(Ordering::Acquire);
        let transient = matches!(fault, AckFault::TransientWrite);
        let preview = run(
            s,
            generation,
            json!({"kind":"preview","source":{"kind":"candidate","pick":pick},
            "sample":{"counts":[3,3,3],"sampling":"cell_centres","extrusion_depth_mm":null}}),
            None,
        )
        .await;
        let plan = &preview["result"]["value"];
        let req = json!({"v":1,"op":"submit","request_id":crate::workspace::uuid().unwrap(),
            "task":{"kind":"export","plan_sha256":plan["plan_sha256"],"preview_token":plan["preview_token"]}});
        let mut lease = Lease::new(generation, &req).unwrap();
        let accepted = admit(s, &mut lease, &req).await.unwrap();
        let job = &accepted["data"]["job"];
        assert_eq!(accepted["ok"], true, "{accepted}");
        let status = json!({"v":1,"op":"status","job":job});
        let staged = tokio::time::timeout(Duration::from_secs(30), async {
            loop {
                let mut w = s.current(generation).await.unwrap();
                let snap = rpc(&mut w, "study.status", &status).await.unwrap();
                assert_eq!(snap["data"]["settled"], false, "{snap}");
                if snap["data"]["state"] == "publishing" {
                    break snap["data"].clone();
                }
                drop(w);
                tokio::time::sleep(Duration::from_millis(70)).await;
            }
        })
        .await
        .unwrap();
        let acknowledgement = json!({"v":1,"job":job,"plan_sha256":plan["plan_sha256"],
            "outcome":"published","provenance_sha256":staged["staged"]["files"].as_array().unwrap().last().unwrap()["sha256"]});
        let requests = crate::workspace::paths().v1.join("studies/_requests");
        let ledger = requests.join(format!("{}.json", lease.request));
        let original = fs::metadata(&ledger).unwrap().permissions();
        let mut readonly = original.clone();
        readonly.set_readonly(true);
        fs::set_permissions(&ledger, readonly).unwrap();
        let parent = std::env::temp_dir().join(crate::workspace::uuid().unwrap());
        fs::create_dir(&parent).unwrap();
        let destination = ntop_save::destination(parent.clone()).unwrap();
        let restore = async {
            if transient {
                let prefix = format!(".{}.json-", lease.request);
                let failed_write = tokio::time::timeout(Duration::from_secs(8), async {
                    while !fs::read_dir(&requests).unwrap().any(|f| {
                        f.unwrap()
                            .file_name()
                            .to_string_lossy()
                            .starts_with(&prefix)
                    }) {
                        tokio::time::sleep(Duration::from_millis(20)).await;
                    }
                    tokio::time::sleep(Duration::from_millis(50)).await;
                })
                .await;
                fs::set_permissions(&ledger, original.clone()).unwrap();
                failed_write.unwrap();
                assert!(s
                    .reserve_run(generation, crate::engine::RUNNING_CLOSE)
                    .is_err());
            }
        };
        let (result, ()) = tokio::join!(drive(s, &lease, job.clone(), Some(destination)), restore);
        let mut worker = if transient {
            result.unwrap();
            release(s, &lease);
            s.worker.lock().await.take().unwrap()
        } else {
            fs::set_permissions(&ledger, original).unwrap();
            assert!(result.is_err());
            if matches!(fault, AckFault::LostReply) {
                // Persist the ack but discard the reply before host recovery.
                let mut w = s.current(generation).await.unwrap();
                let _ = rpc(&mut w, "study.publish_ack", &acknowledgement)
                    .await
                    .unwrap();
                let saved: Value = serde_json::from_slice(&fs::read(&ledger).unwrap()).unwrap();
                assert_eq!(saved["ack"], acknowledgement);
                assert_eq!(saved["settled"], true);
            }
            disconnect_for_recovery(s, &lease).await;
            let mut old = s.worker.lock().await.take().unwrap();
            old.confirm_exit().await.unwrap();
            assert!(s
                .reserve_run(generation, crate::engine::RUNNING_CLOSE)
                .is_err());
            drop(old);
            let mut next = Worker::start(&s.watch).await.unwrap();
            recover(s, &mut next).await.unwrap();
            assert_ne!(next.generation, generation);
            s.active_generation
                .store(next.generation, Ordering::Release);
            next
        };
        assert!(s.sweep.lock().unwrap().study.is_none());
        let reply = rpc(&mut worker, "study.status", &status).await.unwrap();
        assert_eq!(reply["data"]["state"], "completed", "{reply}");
        assert_eq!(
            rpc(&mut worker, "study.publish_ack", &acknowledgement)
                .await
                .unwrap(),
            reply
        );
        assert_eq!(fs::read_dir(&parent).unwrap().count(), 1);
        let target = fs::read_dir(&parent)
            .unwrap()
            .next()
            .unwrap()
            .unwrap()
            .path();
        assert_eq!(fs::read_dir(target).unwrap().count(), 7);
        // A new worker must finish its archive audit before it can reuse this pick.
        if !transient {
            let detail = json!({"v":1,"op":"detail","key":pick["key"]});
            tokio::time::timeout(Duration::from_secs(15), async {
                loop {
                    let v = rpc(&mut worker, "study.detail", &detail).await.unwrap();
                    if v["ok"] == true {
                        assert_eq!(v["data"]["choices"][0]["pick"], *pick);
                        break;
                    }
                    assert_eq!(v["error"]["code"], "not_ready", "{v}");
                    assert_eq!(v["error"]["retryable"], true);
                    tokio::time::sleep(Duration::from_millis(40)).await;
                }
            })
            .await
            .unwrap();
        }
        *s.worker.lock().await = Some(worker);
    }

    #[tokio::test]
    #[ignore = "requires a configured Python interpreter and published native libraries"]
    async fn study_real_worker_phase_publication() {
        let s = Session::default();
        let mut worker = Worker::start(&s.watch).await.unwrap();
        let g = worker.generation;
        ntop_save::recover(&s, &mut worker).await.unwrap();
        s.active_generation.store(g, Ordering::Release);
        *s.worker.lock().await = Some(worker);
        let mut req: Value = serde_json::from_str(include_str!(
            "../../../tests/python/worker/fixtures/study_v1/continuous_hx_request.json"
        ))
        .unwrap();
        let base = req["request"]["task"]["base"].clone();
        s.current(g)
            .await
            .unwrap()
            .preview_revision(base["config"].clone(), false, 1, false)
            .await
            .unwrap();
        let snap = run(&s, g, req["request"]["task"].take(), None).await;
        let pick = {
            let mut w = s.current(g).await.unwrap();
            let view=rpc(&mut w,"study.open",&json!({"v":1,"op":"open","study_id":snap["study_id"],"revision":snap["revision"],"limit":2,"attempt_id":null,"cursor":null})).await.unwrap();
            let key = &view["data"]["rows"]["items"][0]["key"];
            let detail = rpc(
                &mut w,
                "study.detail",
                &json!({"v":1,"op":"detail","key":key}),
            )
            .await
            .unwrap();
            detail["data"]["choices"][0]["pick"].clone()
        };
        let load = run(&s, g, json!({"kind":"load","base":base,"pick":pick}), None).await;
        let locked = &load["result"]["value"];
        let mut w = s.current(g).await.unwrap();
        let params = json!({"source":"study","pick":pick,"config_sha256":locked["source"]["config_sha256"],"study_token":locked["study_token"]});
        let desc = w
            .describe_mesh(
                serde_json::from_value(params.clone()).unwrap(),
                "S".into(),
                "low".into(),
            )
            .await
            .unwrap();
        assert_eq!(desc["delta"], 0.01);
        assert_eq!(desc["study_result_id"], locked["result_id"]);
        assert!(desc["arrays"].get("scalars").is_none());
        let data = w
            .consume_mesh(desc["resource_id"].as_str().unwrap(), false)
            .await
            .unwrap();
        assert_eq!(desc["byte_length"], data.len());
        let check = json!({"phase":"S","detail":"low","pick":pick,"study_token":locked["study_token"],"config_sha256":locked["source"]["config_sha256"]});
        for (key, value) in [
            ("source", json!("config")),
            ("phase_plan_sha256", Value::Null),
            ("config_sha256", json!("9".repeat(64))),
            ("field", json!("Ta")),
            ("wall_rule", json!("old")),
            ("byte_length", json!(42)),
        ] {
            let mut damaged = desc.clone();
            damaged[key] = value;
            assert!(crate::mesh::MeshLayout::check(&damaged, &check).is_err());
        }
        drop(w);
        let parent = std::env::temp_dir().join(crate::workspace::uuid().unwrap());
        std::fs::create_dir(&parent).unwrap();
        for implicit in [false, true] {
            let mut sample = json!({"route":"phase_v2","counts":[2,2,2],"sampling":"boundaries"});
            if implicit {
                sample["implicit_counts"] = json!([97, 97, 97]);
            }
            let plan = run(
                &s,
                g,
                json!({"kind":"preview","source":{"kind":"candidate","pick":pick},"sample":sample}),
                None,
            )
            .await;
            let p = &plan["result"]["value"];
            assert_eq!(p["export_allowed"], true);
            assert_eq!(p["phase_plan_sha256"], desc["phase_plan_sha256"]);
            let receipt=run(&s,g,json!({"kind":"export","plan_sha256":p["plan_sha256"],"preview_token":p["preview_token"],"confirmed_warning_sha256":p["warning_sha256"]}),Some(ntop_save::destination(parent.clone()).unwrap())).await;
            let m = &receipt["result"]["value"];
            let files = m["files"].as_array().unwrap();
            assert_eq!(files.len(), if implicit { 15 } else { 14 });
            assert_eq!(files.last().unwrap()["sha256"], m["provenance_sha256"]);
            assert_eq!(m["warning_sha256"], p["warning_sha256"]);
            assert_eq!(m["warnings_zh"], p["warnings_zh"]);
            assert!(parent
                .join(m["folder_label"].as_str().unwrap())
                .join("ntop_mapping.json")
                .is_file());
        }
        s.stop(Duration::from_secs(6)).await;
    }

    #[tokio::test]
    #[ignore = "requires a configured Python interpreter and published native libraries"]
    async fn study_real_worker_publication() {
        let s = Session::default();
        let mut w = Worker::start(&s.watch).await.unwrap();
        let g = w.generation;
        ntop_save::recover(&s, &mut w).await.unwrap();
        s.active_generation.store(g, Ordering::Release);
        *s.worker.lock().await = Some(w);
        let mut q: Value = serde_json::from_str(include_str!(
            "../../../tests/python/worker/fixtures/study_v1/quick_request.json"
        ))
        .unwrap();
        let caps = rpc(
            &mut *s.current(g).await.unwrap(),
            "study.caps",
            &json!({"v":1,"op":"caps"}),
        )
        .await
        .unwrap();
        for k in ["desktop_hx_v1", "parameter_version", "resources_sha256"] {
            q["request"]["task"][k] = caps["data"]["defaults"][k].clone();
        }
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
        let draft = s
            .current(g)
            .await
            .unwrap()
            .preview_revision(crate::engine::fixture("air-3d"), false, 1, false)
            .await
            .unwrap();
        let base = json!({"config":draft["config"],"revision":1});
        for task in [
            json!({"kind":"seed","base":base}),
            json!({"kind":"load","base":base,"pick":pick}),
        ] {
            let result = run(&s, g, task.clone(), None).await;
            assert_eq!(result["result"]["type"], task["kind"]);
        }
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
        for fault in [
            AckFault::TransientWrite,
            AckFault::Restart,
            AckFault::LostReply,
        ] {
            interrupted_publication(&s, &pick, fault).await;
        }
        s.stop(Duration::from_secs(6)).await;
        let mut cold = ok(receipt.clone());
        ntop_save::merge(&Session::default(), g + 1, &mut cold);
        assert!(cold["data"]["result"]["value"]["reveal_token"].is_null());
        assert_eq!(cold["data"]["result"]["value"]["files"], fields["files"]);
    }

    #[tokio::test]
    #[ignore = "requires a configured Python interpreter and published native libraries"]
    async fn persistent_status_errors_retire_only_the_old_generation() {
        let s = Session::default();
        let worker = Worker::start(&s.watch).await.unwrap();
        let g = worker.generation;
        s.active_generation.store(g, Ordering::Release);
        *s.worker.lock().await = Some(worker);
        let req = json!({"request_id":crate::workspace::uuid().unwrap(),"task":{"kind":"export"}});
        let mut lease = Lease::new(g, &req).unwrap();
        lease.job = Some(crate::workspace::uuid().unwrap());
        let job = json!({"job_id":lease.job,"request_id":lease.request});
        reserve(&s, &lease).unwrap();
        let status = tokio::time::timeout(Duration::from_secs(5), drive(&s, &lease, job, None))
            .await
            .unwrap();
        assert!(status.is_err());
        disconnect_for_recovery(&s, &lease).await;
        assert!(s.current(g).await.is_err());
        assert!(s.sweep.lock().unwrap().study.is_some());
        s.worker
            .lock()
            .await
            .take()
            .unwrap()
            .confirm_exit()
            .await
            .unwrap();
        let mut next = Worker::start(&s.watch).await.unwrap();
        recover(&s, &mut next).await.unwrap();
        s.active_generation
            .store(next.generation, Ordering::Release);
        let other = Lease::new(next.generation, &req).unwrap();
        *s.worker.lock().await = Some(next);
        reserve(&s, &other).unwrap();
        s.sweep.lock().unwrap().freeze_for_close();
        assert!(may_exit(&s, &other));
        assert!(!may_exit(&s, &lease));
        retire(&s, &lease).await;
        disconnect_for_recovery(&s, &lease).await;
        assert!(s.current(other.generation).await.is_ok());
        assert_eq!(s.sweep.lock().unwrap().study.as_ref(), Some(&other));
        s.stop(Duration::from_secs(4)).await;
    }

    #[tokio::test]
    async fn expired_control_does_not_stop_a_replacement() {
        let session = Session::default();
        let request =
            json!({"request_id":crate::workspace::uuid().unwrap(),"task":{"kind":"continuous"}});
        let mut first = Lease::new(7, &request).unwrap();
        first.job = Some(crate::workspace::uuid().unwrap());
        reserve(&session, &first).unwrap();
        let deadline = first.stop_deadline();
        tokio::task::yield_now().await;
        assert_eq!(first.stop_deadline(), deadline);
        release(&session, &first);
        let next = Lease::new(7, &request).unwrap();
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
        let a = Lease::new(1, &q).unwrap();
        let b = Lease::new(1, &q).unwrap();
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
