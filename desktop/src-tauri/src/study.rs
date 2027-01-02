use crate::harness::sweep::{Mutation, OwnerPhase};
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
    pub(crate) research_plan: Option<String>,
    helper: bool,
    serial: u64,
    deadline: std::sync::Arc<OnceLock<tokio::time::Instant>>,
    watchdog: std::sync::Arc<OnceLock<()>>,
    publishing: std::sync::Arc<OnceLock<()>>,
}

impl Lease {
    fn new(generation: u32, req: &Value) -> Option<Self> {
        static NEXT: AtomicU64 = AtomicU64::new(1);
        Some(Self {
            generation,
            request: req["request_id"].as_str().filter(|s| id(s))?.to_owned(),
            research_plan: if req["task"]["research_handoff"] == true {
                Some(req["task"]["plan_sha256"].as_str()?.to_owned())
            } else {
                None
            },
            helper: matches!(
                req["task"]["kind"].as_str(),
                Some("seed" | "load" | "preview")
            ),
            job: None,
            cancellable: matches!(
                req["task"]["kind"].as_str(),
                Some(
                    "quick"
                        | "quick_verify"
                        | "parametric"
                        | "continuous"
                        | "adjoint"
                        | "resume"
                        | "fine"
                        | "ntop_check"
                        | "ntop_build"
                )
            ) || (req["task"]["kind"] == "preview"
                && req["task"]["sample"]["route"] == "phase_v2"),
            serial: NEXT.fetch_add(1, Ordering::Relaxed),
            deadline: Default::default(),
            watchdog: Default::default(),
            publishing: Default::default(),
        })
    }
    pub fn can_cancel(&self) -> bool {
        self.cancellable && self.publishing.get().is_none()
    }
    fn controls(&self, generation: u32, job: &Value) -> bool {
        self.generation == generation
            && self.can_cancel()
            && job["request_id"] == self.request
            && self.job.as_deref().is_some_and(|id| job["job_id"] == id)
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
        "nonsmooth" => "伴随求导遇到非光滑分支，请核对分支策略。",
        "research_ack_required" => "请单独确认设计资格拒绝原因及研究级实验交接限制。",
        "handoff_disabled" => "此方案不允许直接建模或交接。",
        "path_denied" => "请选择本地普通文件夹，避开安装目录、工作区和链接。",
        "destination_exists" => "目标文件夹已存在，未覆盖。",
        "disk_full" => "磁盘空间不足。",
        "publish_unknown" => "发布结果待核对，请勿重复导出。",
        "engine_untrusted" => "无法验证程序，请选择受信的 ntopcl.exe。",
        "engine_unavailable" => "请先选择本机 nTop 程序。",
        "template_missing" => "请先选择模板目录。",
        "credential_required" => "请在原生凭据窗口输入工位凭据。",
        "untrusted_transport" => "请输入 HTTPS 地址，或明确选择受信的尾网直连。",
        "build_changed" => "建模环境已变化，请重新检查。",
        "delivery_unverified" => "曾确认交付，当前副本未通过复核。请核对原保存位置。",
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
        "Nil" => value.is_null(),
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
pub(crate) fn same_design(req: &Value, reply: &Value) -> bool {
    use sha2::{Digest, Sha256};
    let mut pick = req["pick"].clone();
    pick.sort_all_objects();
    validate(&pick, "Pick").is_ok()
        && req["config_sha256"].as_str().is_some_and(hash)
        && reply["config_sha256"] == req["config_sha256"]
        && reply["pick"] == pick
        && serde_json::to_vec(&pick)
            .is_ok_and(|data| reply["pick_sha256"] == crate::ntop_save::hex(&Sha256::digest(data)))
}

pub(crate) fn fits_json(value: &Value, limit: usize) -> bool {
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

// The Worker checks the training domain and the actual grid and solver limits.
fn adjoint(task: &Value) -> Result<(), &'static str> {
    let config = &task["base"]["config"];
    let geometry = &config["geometry"];
    let field = &task["field_spec"];
    let settings = &task["adjoint"];
    if geometry["tpms"] != task["topology"]
        || geometry
            .get("delta_levelset")
            .is_some_and(|v| v.as_f64() != Some(0.0))
        || field["symmetric_y"] != false
        || field["spline_order"] != 1
        || task["smoothness"]["max_grad_L"].is_null() && task["smoothness"]["max_grad_t"].is_null()
    {
        return Err("invalid");
    }
    let mut cells = 1u64;
    let mut controls = 2;
    for (axis, count) in [("Nx", "n_ctrl_x"), ("Ny", "n_ctrl_y"), ("Nz", "n_ctrl_z")] {
        let n = config["solver"][axis].as_u64().ok_or("invalid")?;
        let c = field[count].as_u64().filter(|&x| x >= 2).ok_or("invalid")?;
        if c > 32 || c > n {
            return Err("capacity");
        }
        cells = cells.saturating_mul(n);
        controls *= c;
    }
    let steps = settings["steps"].as_u64().ok_or("invalid")?;
    let evaluations = settings["max_evaluations"].as_u64().ok_or("invalid")?;
    if cells > 3456 || controls > 1024 || steps > 20 || evaluations <= steps || evaluations > 128 {
        return Err("capacity");
    }
    for (i, name) in ["L_bounds", "t_bounds"].into_iter().enumerate() {
        let lo = field[name][0].as_f64().ok_or("invalid")?;
        let hi = field[name][1].as_f64().ok_or("invalid")?;
        let initial = settings["initial_mm"][i].as_f64().ok_or("invalid")?;
        if lo <= 0.0
            || initial <= lo
            || initial >= hi
            || (i == 1 && initial <= settings["min_wall_mm"].as_f64().ok_or("invalid")?)
            || settings["filter_radius_m"][i].as_f64().ok_or("invalid")? <= 0.0
            || settings["pressure_factor"][i].as_f64().ok_or("invalid")? < 1.0
        {
            return Err("invalid");
        }
    }
    if settings["smooth_weight"].as_f64().ok_or("invalid")? < 0.0 {
        return Err("invalid");
    }
    Ok(())
}

pub fn validate(req: &Value, ty: &str) -> Result<(), &'static str> {
    if !fits_json(req, 256 * 1024) {
        return Err("capacity");
    }
    if !valid(req, ty) {
        return Err("invalid");
    }
    if ty == "ResearchSave" {
        return ntop_save::validate_research(req);
    }
    if matches!(ty, "NtopCheck" | "NtopBuild")
        && (req["target"]["t_shell_mm"]
            .as_f64()
            .is_some_and(|s| s <= 0.2)
            || ty == "NtopBuild"
                && (req["mode"] == "remote") != req.get("confirmed_transfer_sha256").is_some())
    {
        return Err("invalid");
    }
    if ty == "BuildAck"
        && ["provenance_sha256", "receipt_sha256", "tree_sha256"]
            .iter()
            .any(|k| (req["outcome"] == "published") == req[*k].is_null())
    {
        return Err("invalid");
    }
    if ty != "Request" {
        return Ok(());
    }
    if req["op"] == "trace"
        && (req.get("job").is_some() == req.get("ref").is_some()
            || req["limit"].as_u64().is_none_or(|n| n > 64))
    {
        return Err("invalid");
    }
    if req["op"] == "open_design"
        && (req["pick"]["grid"] == "screening" || req["pick"]["variant"] == "screening")
    {
        return Err("unsupported");
    }
    let task = &req["task"];
    let kind = task["kind"].as_str().unwrap_or("");
    if matches!(kind, "export" | "ntop_check" | "ntop_build")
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
    if kind == "adjoint" {
        return adjoint(task);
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

#[cfg(test)]
static BUILD_ACK_CALLS: std::sync::atomic::AtomicUsize = std::sync::atomic::AtomicUsize::new(0);
#[cfg(test)]
static EXPORT_ACK_CALLS: std::sync::atomic::AtomicUsize = std::sync::atomic::AtomicUsize::new(0);

#[cfg(test)]
pub(crate) static REPORT_SUBMITS: std::sync::atomic::AtomicUsize =
    std::sync::atomic::AtomicUsize::new(0);

#[cfg(test)]
pub(crate) async fn test_admit_report(s: &Session, mut lease: Lease, req: &Value) {
    let snap = admit(s, &mut lease, req).await.unwrap();
    assert_eq!(snap["ok"], true, "{snap}");
    drive(s, &lease, snap["data"]["job"].clone(), None)
        .await
        .unwrap();
    release(s, &lease);
}

pub async fn rpc(w: &mut Worker, op: &str, request: &Value) -> Reply<Value> {
    if !w.study_ops.iter().any(|x| x == op) {
        return Ok(fail("unsupported"));
    }
    #[cfg(test)]
    match op {
        "study.report_submit" => {
            REPORT_SUBMITS.fetch_add(1, Ordering::SeqCst);
        }
        "study.ntop_publish_ack" => {
            BUILD_ACK_CALLS.fetch_add(1, Ordering::SeqCst);
        }
        "study.publish_ack" => {
            EXPORT_ACK_CALLS.fetch_add(1, Ordering::SeqCst);
        }
        _ => {}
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
    gate.reserve(
        lease.generation,
        Mutation::Study,
        lease.request.clone(),
        None,
    )
    .map_err(|_| "busy")?;
    gate.owner.as_mut().unwrap().job_id = lease.job.clone();
    gate.study = Some(lease.clone());
    Ok(())
}
fn release(session: &Session, lease: &Lease) {
    let mut gate = session.sweep.recover_lock();
    if !gate.retiring_study && gate.study.as_ref().is_some_and(|s| lease.owns(s)) {
        if gate.owner.as_ref().is_some_and(|o| {
            o.kind == Mutation::Study
                && o.generation == lease.generation
                && o.request_id == lease.request
        }) {
            gate.owner = None;
        }
        gate.study = None
    }
}
fn release_settled(session: &Session, generation: u32, observed: Option<&Lease>, snap: &Value) {
    let Some(owner) = observed else { return };
    if owner.generation == generation
        && owner.publishing.get().is_none()
        && snap["settled"] == true
        && snap["kind"] != "export"
        && snap["state"] != "publishing"
        && snap["build_ack"].is_null()
        && snap["job"]["request_id"] == owner.request
        && owner
            .job
            .as_deref()
            .is_some_and(|id| snap["job"]["job_id"] == id)
    {
        // release checks the serial and retirement under the same lock.
        release(session, owner);
    }
}
pub(crate) fn public(mut value: Value) -> Value {
    if let Some(obj) = value["data"].as_object_mut() {
        obj.remove("staged");
        obj.remove("build_ack");
        obj.remove("build_proof");
        obj.remove("resolved");
    }
    value
}

fn trace_matches(request: &Value, attempt: Option<&str>, page: &Value) -> bool {
    let (Some(after), Some(limit), Some(watermark), Some(rows)) = (
        request["after_seq"].as_u64(),
        request["limit"].as_u64(),
        page["watermark"].as_u64(),
        page["rows"].as_array(),
    ) else {
        return false;
    };
    page["attempt_id"].as_str().is_some_and(id)
        && attempt.is_none_or(|a| page["attempt_id"] == a)
        && page["last_committed_seq"] == watermark
        && watermark >= after
        && rows.len() as u64 == limit.min(watermark - after)
        && page["has_more"] == (watermark - after > limit)
        && rows.iter().enumerate().all(|(offset, row)| {
            let step = after + offset as u64;
            row["seq"] == step + 1
                && row["step"] == step
                && row["source"] == "geometry_surrogate_v1"
                && [
                    "key",
                    "pick",
                    "result_id",
                    "controls_mm",
                    "x",
                    "diagnostics",
                ]
                .iter()
                .all(|k| row.get(k).is_none())
        })
}

// The transport reserves control slots. Do not enter write admission or publication here.
async fn read(session: &Session, generation: u32, request: &Value) -> Reply<Value> {
    let Some(op) = crate::engine::study_read_method(&request["op"]) else {
        return Ok(fail("invalid"));
    };
    let mut w = session.current(generation).await?;
    let attempt = if op == "study.trace" {
        request["ref"]["attempt_id"]
            .as_str()
            .map(str::to_owned)
            .or_else(|| w.study_attempt(&request["job"]))
    } else {
        None
    };
    let reply = rpc(&mut w, op, request).await;
    if !generation_ok(session, generation) {
        return Ok(fail("stale_generation"));
    }
    let mut result = reply?;
    if result["ok"] != true {
        return Ok(result);
    }
    let data = &result["data"];
    if op == "study.trace" && !trace_matches(request, attempt.as_deref(), data)
        || op == "study.open_design"
            && (validate(data, "DesignTicket").is_err() || data["pick"] != request["pick"])
    {
        return Ok(fail("stale_source"));
    }
    if op == "study.caps" {
        if !w.supports_ntop() {
            if let Some(caps) = result["data"].as_object_mut() {
                caps.remove("ntop_build_v1");
            }
        }
        let deferred = session.exports.recover_lock().deferred_recovery;
        let gate = session.sweep.recover_lock();
        let owner = if gate.closing {
            "closing"
        } else if deferred || result["data"]["owner"] == "recovering" {
            "recovering"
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
    Ok(public(result))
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
        Some("status") => "study.status",
        Some("lookup") => "study.lookup",
        Some("control") => "study.control",
        Some("submit") => return start(app.clone(), generation, request, None).await,
        _ => return read(&session, generation, &request).await,
    };
    let mut w = session.current(generation).await?;
    if op == "study.control" {
        let gate = session.sweep.recover_lock();
        if !gate
            .study
            .as_ref()
            .is_some_and(|lease| lease.controls(generation, &request["job"]))
        {
            return Ok(fail("busy"));
        }
    }
    let mut result = rpc(&mut w, op, &request).await?;
    if !generation_ok(&session, generation) {
        return Ok(fail("stale_generation"));
    }
    if op == "study.control"
        && request["action"] == "cancel"
        && result["data"]["cancel_requested"] == true
    {
        let active = session.sweep.recover_lock().study.clone();
        if let Some(owner) = active.filter(|a| a.controls(generation, &request["job"])) {
            let deadline = owner.stop_deadline();
            if owner.watchdog.set(()).is_err() {
                return Ok(public(result));
            }
            let host = app.clone();
            tauri::async_runtime::spawn(async move {
                tokio::time::sleep_until(deadline).await;
                retire(&host.state::<Session>(), &owner).await;
            });
        }
    }
    drop(w);
    ntop_save::merge(&session, generation, &mut result);
    crate::ntop_build::merge(&session, generation, &mut result, false).await;
    Ok(public(result))
}

pub async fn start(
    app: tauri::AppHandle,
    generation: u32,
    req: Value,
    parent: Option<ntop_save::Destination>,
) -> Reply<Value> {
    let Some(lease) = Lease::new(generation, &req) else {
        return Ok(fail("invalid"));
    };
    start_owned(app, generation, req, parent, lease).await
}

pub(crate) fn reserve_report(
    session: &Session,
    generation: u32,
    req: &Value,
    thread_id: &str,
) -> Reply<Lease> {
    if !generation_ok(session, generation)
        || req["op"] != "report_submit"
        || validate(req, "HarnessRequest").is_err()
        || req["origin"]["thread_id"] != thread_id
        || !crate::harness::study_tools::allowed(&req["task"])
    {
        return Err(OFFLINE.into());
    }
    let lease = Lease::new(generation, req).ok_or(OFFLINE)?;
    let mut gate = session.sweep.recover_lock();
    gate.reserve(
        generation,
        Mutation::Study,
        lease.request.clone(),
        Some(thread_id.into()),
    )?;
    gate.study = Some(lease.clone());
    Ok(lease)
}
pub(crate) fn release_report(session: &Session, lease: &Lease) {
    release(session, lease)
}
pub(crate) async fn start_owned(
    app: tauri::AppHandle,
    generation: u32,
    req: Value,
    parent: Option<ntop_save::Destination>,
    mut lease: Lease,
) -> Reply<Value> {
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
        crate::ntop_build::merge(&session, generation, &mut first, false).await;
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
    if let Err(code) = w.check_study_write(&req["task"]) {
        return Ok(fail(code));
    }
    if !try_complete_deferred_recovery(session, &mut w).await? {
        return Ok(fail("busy"));
    }
    let key = json!({"v":1,"op":"lookup","request_id":lease.request});
    let prior = rpc(&mut w, "study.lookup", &key).await?;
    if prior["ok"] != true {
        return Ok(prior);
    }
    let report = req["op"] == "report_submit";
    if report && !prior["data"].is_null() {
        return Ok(fail("request_conflict"));
    }
    if !prior["data"].is_null() {
        if req.get("recovery").is_some() {
            return Ok(fail("request_conflict"));
        }
        // A replay with the exact live request shares the owner's original admission.
        let live = {
            let gate = session.sweep.recover_lock();
            !gate.closing
                && gate.study.as_ref().is_some_and(|o| {
                    o.generation == lease.generation
                        && o.request == lease.request
                        && o.job.is_some()
                        && o.job.as_deref() == prior["data"]["job"]["job_id"].as_str()
                })
        };
        if live {
            return rpc(&mut w, "study.submit", req).await;
        }
        // An archived request can replay only under a fresh reservation.
        if let Err(code) = reserve(session, lease) {
            return Ok(fail(code));
        }
        let reply = rpc(&mut w, "study.submit", req).await;
        release(session, lease);
        return reply;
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
    if report {
        let gate = session.sweep.recover_lock();
        if gate.closing
            || gate.study.as_ref() != Some(lease)
            || !gate.owner.as_ref().is_some_and(|o| {
                o.kind == Mutation::Study
                    && o.request_id == lease.request
                    && o.generation == lease.generation
                    && o.thread_id.as_deref() == req["origin"]["thread_id"].as_str()
            })
        {
            return Ok(fail("busy"));
        }
    } else if let Err(code) = reserve(session, lease) {
        return Ok(fail(code));
    }
    let base = &req["task"]["base"];
    if !report && !base.is_null() {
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
    {
        let mut gate = session.sweep.recover_lock();
        if gate.closing || gate.study.as_ref() != Some(lease) {
            return Ok(fail("closing"));
        }
        gate.owner.as_mut().ok_or(OFFLINE)?.phase = OwnerPhase::Submitting;
    }
    let result = if report {
        rpc(&mut w, "study.report_submit", req).await?
    } else if matches!(
        req["task"]["kind"].as_str(),
        Some("ntop_check" | "ntop_build")
    ) {
        if !w.supports_ntop() {
            return Ok(fail("unsupported"));
        }
        let binding = match w.binding(req) {
            Ok(b) => b,
            Err(code) => return Ok(fail(code)),
        };
        let bound = rpc(&mut w, "study.ntop_bind", &binding).await?;
        if bound["ok"] != true || bound["data"]["bound"] != true {
            return Ok(bound);
        }
        {
            let gate = session.sweep.recover_lock();
            if gate.closing || gate.study.as_ref() != Some(lease) {
                return Ok(fail("closing"));
            }
        }
        if let Some(recovery) = req.get("recovery") {
            rpc(&mut w, "study.ntop_recover", recovery).await?
        } else {
            rpc(&mut w, "study.submit", req).await?
        }
    } else {
        rpc(&mut w, "study.submit", req).await?
    };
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
        let owner = gate.owner.as_mut().ok_or(OFFLINE)?;
        owner.phase = OwnerPhase::Running;
        owner.job_id = lease.job.clone();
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
    let mut io_started: Option<tokio::time::Instant> = None;
    let started = tokio::time::Instant::now();
    let mut delay = if lease.helper { 16 } else { 350 };
    loop {
        tokio::time::sleep(Duration::from_millis(delay)).await;
        let ceiling = if io_started.is_some() {
            500
        } else if lease.helper && started.elapsed() < Duration::from_millis(300) {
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
        if status["ok"] == false && status["error"]["code"] == "io" && w.alive() {
            let first = *io_started.get_or_insert_with(tokio::time::Instant::now);
            if first.elapsed() >= Duration::from_secs(60) {
                return Err(OFFLINE.into());
            }
            continue;
        }
        if io_started.take().is_some() {
            delay = if lease.helper { 48 } else { 350 };
        }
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
            release_settled(session, lease.generation, Some(lease), snap);
            return Ok(Some(status));
        }
        if snap["state"] == "publishing" {
            let sid = w.study_session()?;
            let _recovery = session.recovery.lock().await;
            let permit = session.publication.lock().await;
            {
                let mut gate = session.sweep.recover_lock();
                if gate.retiring_study || gate.study.as_ref() != Some(lease) {
                    return Ok(None);
                }
                let _ = lease.publishing.set(());
                if let Some(owner) = gate.owner.as_mut() {
                    owner.phase = OwnerPhase::Publishing;
                }
            }
            drop(w);
            if snap["kind"] == "ntop_build" {
                return crate::ntop_build::publish(
                    session,
                    lease,
                    sid,
                    snap.clone(),
                    parent,
                    permit,
                )
                .await
                .map(|_| None);
            }
            return ntop_save::publish(session, lease, sid, snap.clone(), parent, permit)
                .await
                .map(|_| None);
        }
    }
}

// The monitor reports disconnection. Keep the exact lease until a new Worker reconciles it.
async fn disconnect_for_recovery(session: &Session, owner: &Lease) {
    let slot = session.worker.lock().await.clone();
    if !session
        .sweep
        .recover_lock()
        .study
        .as_ref()
        .is_some_and(|active| owner.owns(active))
    {
        return;
    }
    if let Some(w) = slot.as_ref().filter(|w| w.generation == owner.generation) {
        let _ = w.confirm_exit().await;
    }
}

pub async fn recover(session: &Session, worker: &mut Worker) -> Reply<()> {
    let _serial = session.recovery.lock().await;
    let old = session.sweep.recover_lock().study.clone();
    drop(session.publication.lock().await);
    ntop_save::recover(session, worker).await?;
    if session.exports.recover_lock().deferred_recovery {
        return Ok(());
    }
    if let Err(err) = crate::ntop_build::recover_pending(session, worker).await {
        session.exports.recover_lock().deferred_recovery = true;
        return Err(err);
    }
    if session.exports.recover_lock().deferred_recovery {
        return Ok(());
    }
    if let Some(owner) = old {
        if owner.generation == worker.generation {
            return Err(OFFLINE.into());
        }
        release(session, &owner);
    }
    Ok(())
}

pub async fn try_complete_deferred_recovery(session: &Session, worker: &mut Worker) -> Reply<bool> {
    if !session.exports.recover_lock().deferred_recovery {
        return Ok(true);
    }
    let _serial = session.recovery.lock().await;
    if !session.exports.recover_lock().deferred_recovery {
        return Ok(true);
    }
    if !worker.alive() {
        return Err(OFFLINE.into());
    }
    drop(session.publication.lock().await);
    let old = session.sweep.recover_lock().study.clone();
    ntop_save::recover(session, worker).await?;
    if session.exports.recover_lock().deferred_recovery {
        return Ok(false);
    }
    if let Err(err) = crate::ntop_build::recover_pending(session, worker).await {
        session.exports.recover_lock().deferred_recovery = true;
        return Err(err);
    }
    if session.exports.recover_lock().deferred_recovery {
        return Ok(false);
    }
    if let Some(owner) = old {
        if owner.generation != worker.generation {
            release(session, &owner);
        }
    }
    Ok(true)
}

async fn retire(session: &Session, owner: &Lease) {
    {
        let mut gate = session.sweep.recover_lock();
        if gate.retiring_study
            || owner.publishing.get().is_some()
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
        gate.study = None;
        if gate.owner.as_ref().is_some_and(|o| {
            o.kind == Mutation::Study
                && o.generation == owner.generation
                && o.request_id == owner.request
        }) {
            gate.owner = None;
        }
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
                if active.can_cancel() && !sent && active.job.is_some() {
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
            if owner.can_cancel() {
                retire(&session, &owner).await;
            } else if owner.publishing.get().is_none() {
                disconnect_for_recovery(&session, &owner).await;
            }
        }
        // Do not exit while a blocking rename or target verification is in progress.
        drop(session.publication.lock().await);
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
    use crate::workspace::uuid;

    fn adjoint_task() -> Value {
        // Match the fixed-flow case in test_adjoint_study.py.
        let mut fixture: Value = serde_json::from_str(include_str!(
            "../../../tests/python/worker/fixtures/study_v1/continuous_hx_request.json"
        ))
        .unwrap();
        let mut base = fixture["request"]["task"]["base"].take();
        let cfg = &mut base["config"];
        cfg["solver"]["Nx"] = json!(6);
        cfg["solver"]["Ny"] = json!(4);
        cfg["geometry"] = json!({"tpms":"Gyroid","L_cell_mm":7.0,"t_wall_mm":0.6,"k_s_W_mK":22.0,
            "L_dom_m":0.054,"H_dom_m":0.026,"Lz_m":0.024,"delta_levelset":0.0});
        for (side, flow, dir) in [("A", 0.004, 0), ("B", 0.06, 3)] {
            cfg[format!("fluid_{side}")]["mass_flow_kg_s"] = json!(flow);
            cfg[format!("bc_{side}")] = json!({"dir":dir,"in_ctr":0.0,"in_w":0.0,"out_ctr":0.0,"out_w":0.0,
                "in_z_ctr":null,"in_z_w":null,"out_z_ctr":null,"out_z_w":null,"uniform_inlet_2d":false});
        }
        json!({"kind":"adjoint","base":base,"topology":"Gyroid",
            "field_spec":{"n_ctrl_x":2,"n_ctrl_y":2,"n_ctrl_z":2,"symmetric_y":false,
                "spline_order":1,"L_bounds":[7.02,7.6],"t_bounds":[0.405,0.499]},
            "smoothness":{"kind":"spline_gradient_v1","max_grad_L":0.035,"max_grad_t":0.005},
            "adjoint":{"initial_mm":[7.251,0.48],"min_wall_mm":0.405,"filter_radius_m":[0.008,0.006],
                "smooth_weight":0.002,"penalty":2,"pressure_factor":[1.03,1.03],"steps":1,
                "max_evaluations":32,"branch_policy":"one_sided","qc":"on_demand"}})
    }

    fn selection() -> Value {
        json!({"key":{"ref":{"study_id":uuid().unwrap(),"attempt_id":uuid().unwrap(),
            "revision":2,"evidence_sha256":"a".repeat(64)},"index":1,"row_sha256":"b".repeat(64)},
            "condition_id":"base","grid":"coarse","variant":"field"})
    }

    #[test]
    fn adjoint_and_resume_have_closed_tasks_and_cancellable_leases() {
        let mut q = json!({"v":1,"op":"submit","request_id":uuid().unwrap(),"task":adjoint_task()});
        validate(&q, "Request").unwrap();
        let lease = Lease::new(3, &q).unwrap();
        assert!(lease.can_cancel() && !lease.helper);
        for (path, invalid) in [
            ("/task/field_spec/symmetric_y", json!(true)),
            ("/task/field_spec/spline_order", json!(2)),
            ("/task/field_spec/n_ctrl_z", json!(1)),
            ("/task/field_spec/n_ctrl_y", json!(5)),
            ("/task/base/config/solver/Nx", json!(217)),
            ("/task/topology", json!("Diamond")),
            ("/task/adjoint/steps", json!(true)),
            ("/task/adjoint/steps", json!(21)),
            ("/task/adjoint/max_evaluations", json!(1)),
            ("/task/adjoint/max_evaluations", json!(129)),
            ("/task/adjoint/initial_mm", json!([7.1, 0.405])),
            ("/task/adjoint/filter_radius_m", json!([0, 0.1])),
            ("/task/adjoint/pressure_factor", json!([0.9, 1])),
            ("/task/adjoint/smooth_weight", json!(-1)),
            ("/task/smoothness", json!({"kind":"spline_gradient_v1"})),
        ] {
            let mut bad = q.clone();
            *bad.pointer_mut(path).unwrap() = invalid;
            assert!(validate(&bad, "Request").is_err(), "{path}");
        }
        for key in [
            "search",
            "conditions",
            "mass_requirements",
            "objective_mode",
            "format",
            "study_token",
        ] {
            let mut bad = q.clone();
            bad["task"][key] = Value::Null;
            assert!(validate(&bad, "Request").is_err(), "{key}");
        }
        q["task"] = json!({"kind":"resume","ref":selection()["key"]["ref"]});
        validate(&q, "Request").unwrap();
        assert!(Lease::new(4, &q).unwrap().can_cancel());
        q["task"]["adjoint"] = adjoint_task()["adjoint"].take();
        assert!(validate(&q, "Request").is_err());
    }

    #[test]
    fn trace_requires_one_source_and_a_contiguous_committed_prefix() {
        let pick = selection();
        let r = &pick["key"]["ref"];
        let mut q = json!({"v":1,"op":"trace","ref":r,"after_seq":1,"limit":1});
        validate(&q, "Request").unwrap();
        let page = json!({"attempt_id":r["attempt_id"],"watermark":3,"last_committed_seq":3,
            "has_more":true,"rows":[{"seq":2,"step":1,"source":"geometry_surrogate_v1"}]});
        let attempt = r["attempt_id"].as_str();
        assert!(trace_matches(&q, attempt, &page));
        for (path, value) in [
            ("/attempt_id", json!(uuid().unwrap())),
            ("/rows/0/seq", json!(3)),
            ("/has_more", json!(false)),
            ("/last_committed_seq", json!(1)),
            ("/rows", json!([])),
        ] {
            let mut bad = page.clone();
            *bad.pointer_mut(path).unwrap() = value;
            assert!(!trace_matches(&q, attempt, &bad));
        }
        for n in [json!(0), json!(65), json!(1.0)] {
            q["limit"] = n;
            assert!(validate(&q, "Request").is_err());
        }
        q["limit"] = json!(64);
        q["job"] = json!({"request_id":uuid().unwrap(),"job_id":uuid().unwrap()});
        assert!(validate(&q, "Request").is_err());
        q.as_object_mut().unwrap().remove("ref");
        validate(&q, "Request").unwrap();
        q.as_object_mut().unwrap().remove("job");
        assert!(validate(&q, "Request").is_err());
        let mut open = json!({"v":1,"op":"open_design","pick":pick});
        open["pick"]["variant"] = json!("screening");
        assert_eq!(validate(&open, "Request"), Err("unsupported"));
        for op in ["submit", "control", "load", "promote", "save", "ntop_build"] {
            assert!(crate::engine::study_read_method(&json!(op)).is_none());
        }
    }

    async fn read_data(s: &Session, g: u32, q: Value) -> Value {
        validate(&q, "Request").unwrap();
        let mut reply = read(s, g, &q).await.unwrap();
        assert_eq!(reply["ok"], true, "{reply}");
        reply["data"].take()
    }

    #[tokio::test]
    async fn adjoint_submit_and_control_bypass_pending_trace_and_ticket_reads() {
        use tokio::io::{AsyncReadExt, AsyncWriteExt, DuplexStream};
        async fn frame(io: &mut DuplexStream) -> Value {
            let mut data = vec![0; io.read_u32().await.unwrap() as usize];
            io.read_exact(&mut data).await.unwrap();
            serde_json::from_slice(&data).unwrap()
        }
        async fn answer(io: &mut DuplexStream, frame: &Value, value: &Value) {
            let data =
                serde_json::to_vec(&json!({"jsonrpc":"2.0","id":frame["id"],"result":value}))
                    .unwrap();
            io.write_u32(data.len() as u32).await.unwrap();
            io.write_all(&data).await.unwrap();
        }
        let s = Session::default();
        let (mut w, mut io, _child) = Worker::study_test_pair(&[
            "lookup",
            "submit",
            "trace",
            "open_design",
            "cached_quality",
            "control",
            "status",
        ]);
        let g = w.generation;
        let mut q = json!({"v":1,"op":"submit","request_id":uuid().unwrap(),"task":adjoint_task()});
        let cfg = &mut q["task"]["base"]["config"];
        cfg["fluid_A"]["mass_flow_kg_s"] = Value::Null;
        cfg["fluid_B"]["mass_flow_kg_s"] = Value::Null;
        let grid = json!({"format":"tm1.grid-preview/0","actual_shape":[6,4,4],"dimension":3,"cell_count":96,"axes":{},"errors":[]});
        let side = |name: &str| json!({"drag":{"mode":"experimental"},"thermal":{},"reasons":[],"resolved_u_mps":cfg[name]["u_mps"]});
        w.hello = json!({"resources_sha256":"d".repeat(64)});
        let report = json!({"errors":[],"calibration_evidence":{"version":"CalibrationEvidence/v1","stage":"prepared",
            "policy_id":"desktop_hx_v1","resources_sha256":w.hello["resources_sha256"],
            "overall":{"evidence_sha256":"e".repeat(64)},"sides":{"A":side("fluid_A"),"B":side("fluid_B")}}});
        w.set_validated(
            1,
            json!({"config":cfg,"resolved":cfg,"grid":grid,"report":report}),
        );
        let normalized = json!({"format":"tm1.compute-config/1","config":cfg,"resources_sha256":w.hello["resources_sha256"]});
        validate(&q, "Request").unwrap();
        *s.worker.lock().await = Some(w.clone());
        s.active_generation.store(g, Ordering::Release);
        let job = json!({"job_id":uuid().unwrap(),"request_id":q["request_id"]});
        let attempt = uuid().unwrap();
        let pick = selection();
        let trace = json!({"v":1,"op":"trace","job":job,"after_seq":0,"limit":1});
        let open = json!({"v":1,"op":"open_design","pick":pick});
        let ticket = json!({"study_token":"9".repeat(64),"config_sha256":"c".repeat(64),"pick":pick,
            "result_id":uuid().unwrap(),"expires_utc":"2030-01-01T00:00:00Z","read_capabilities":{
                "export_field_block":true,"export_field_group":true,"cached_quality":true,"export_study_mesh":true}});
        let (ready, waiting) = oneshot::channel();
        let client = async {
            let mut lease = Lease::new(g, &q).unwrap();
            let start = admit(&s, &mut lease, &q).await.unwrap();
            assert_eq!(start["data"]["job"], job);
            let control = async {
                waiting.await.unwrap();
                assert_eq!(s.sweep.recover_lock().study.as_ref(), Some(&lease));
                assert!(lease.controls(g, &job));
                assert!(!lease.controls(g + 1, &job));
                assert!(!lease.controls(
                    g,
                    &json!({"request_id":lease.request,"job_id":uuid().unwrap()})
                ));
                assert!(s.worker.try_lock().is_ok());
                let other = Lease::new(
                    g,
                    &json!({"request_id":uuid().unwrap(),"task":{"kind":"load"}}),
                )
                .unwrap();
                assert_eq!(reserve(&s, &other), Err("busy"));
                for action in ["pause", "cancel"] {
                    let control = json!({"v":1,"op":"control","job":job,"action":action});
                    assert_eq!(
                        rpc(&mut w, "study.control", &control).await.unwrap()["ok"],
                        true
                    );
                }
                let status = drive(&s, &lease, job.clone(), None).await.unwrap().unwrap();
                assert_eq!(status["data"]["state"], "cancelled");
            };
            let (page, t, _) = tokio::join!(
                read_data(&s, g, trace.clone()),
                read_data(&s, g, open.clone()),
                control
            );
            assert_eq!(page["attempt_id"], attempt);
            assert_eq!(t, ticket);
            assert!(s.sweep.recover_lock().study.is_none());
            for kind in ["export", "ntop_check", "ntop_build"] {
                assert_eq!(
                    w.check_study_write(
                        &json!({"kind":kind,"preview_token":ticket["study_token"]})
                    ),
                    Err("stale_source")
                );
            }
            let identity = json!({"v":1,"op":"cached_quality","study_token":ticket["study_token"],"pick":pick,
                "config_sha256":ticket["config_sha256"],"expected_result_id":ticket["result_id"]});
            for (key, value) in [
                ("pick", selection()),
                ("config_sha256", json!("4".repeat(64))),
                ("expected_result_id", json!(uuid().unwrap())),
            ] {
                let mut wrong = identity.clone();
                wrong[key] = value;
                assert!(w.design_read("cached_quality", wrong).await.is_err());
            }
            let stale = read(&s, g, &trace).await.unwrap();
            assert_eq!(stale["error"]["code"], "stale_generation");
        };
        let server = async {
            let mut snap = json!({"kind":"adjoint","job":job,"attempt_id":attempt,"state":"running","settled":false,"seq":1});
            for (method, value) in [
                ("study.lookup", &Value::Null),
                ("case.normalize_config", &normalized),
                ("case.preview_grid", &grid),
                ("case.preflight", &report),
                ("study.submit", &snap),
            ] {
                let f = frame(&mut io).await;
                assert_eq!(f["method"], method);
                if method == "study.submit" {
                    assert_eq!(f["params"]["request"], q);
                }
                answer(&mut io, &f, value).await;
            }
            let mut pending = [frame(&mut io).await, frame(&mut io).await];
            pending.sort_by(|a, b| a["method"].as_str().cmp(&b["method"].as_str()));
            assert_eq!(pending[0]["params"]["request"], open);
            assert_eq!(pending[1]["params"]["request"], trace);
            ready.send(()).unwrap();
            for method in ["study.control", "study.control", "study.status"] {
                let f = frame(&mut io).await;
                assert_eq!(f["method"], method);
                assert_eq!(f["params"]["request"]["job"], job);
                if method == "study.status" {
                    snap["state"] = json!("cancelled");
                    snap["settled"] = json!(true);
                    snap["seq"] = json!(2);
                }
                answer(&mut io, &f, &snap).await;
            }
            let page = json!({"attempt_id":attempt,"watermark":0,"last_committed_seq":0,"rows":[],"has_more":false});
            answer(&mut io, &pending[1], &page).await;
            answer(&mut io, &pending[0], &ticket).await;
            let late = frame(&mut io).await;
            assert_eq!(late["method"], "study.trace");
            s.active_generation.store(g + 1, Ordering::Release);
            answer(&mut io, &late, &page).await;
        };
        tokio::time::timeout(Duration::from_secs(10), async {
            tokio::join!(client, server);
        })
        .await
        .unwrap();
    }

    async fn run(
        s: &Session,
        g: u32,
        task: Value,
        parent: Option<ntop_save::Destination>,
    ) -> Value {
        run_until(s, g, task, parent, "completed").await
    }

    async fn run_until(
        s: &Session,
        g: u32,
        task: Value,
        parent: Option<ntop_save::Destination>,
        state: &str,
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
        assert_eq!(result["data"]["state"], state, "{result}");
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
        let before_ack_io = ntop_save::test_ack_io_failures();
        let commits = ntop_save::COMMIT_CALLS.load(Ordering::SeqCst);
        let restore = async {
            if transient {
                let observed_io = tokio::time::timeout(Duration::from_secs(30), async {
                    while ntop_save::test_ack_io_failures() == before_ack_io {
                        tokio::time::sleep(Duration::from_millis(5)).await;
                    }
                })
                .await;
                let locked = s
                    .reserve_run(generation, crate::engine::RUNNING_CLOSE)
                    .is_err();
                fs::set_permissions(&ledger, original.clone()).unwrap();
                observed_io.unwrap();
                assert!(locked);
            }
        };
        let (result, ()) = tokio::join!(drive(s, &lease, job.clone(), Some(destination)), restore);
        let mut worker = if transient {
            assert!(ntop_save::test_ack_io_failures() > before_ack_io);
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
            let old = s.worker.lock().await.take().unwrap();
            old.confirm_exit().await.unwrap();
            assert!(s
                .reserve_run(generation, crate::engine::RUNNING_CLOSE)
                .is_err());
            drop(old);
            let mut next = Worker::start(&s.watch).await.unwrap();
            let acks = EXPORT_ACK_CALLS.load(Ordering::SeqCst);
            recover(s, &mut next).await.unwrap();
            let sent = EXPORT_ACK_CALLS.load(Ordering::SeqCst) - acks;
            assert_eq!(sent, usize::from(!matches!(fault, AckFault::LostReply)));
            assert_ne!(next.generation, generation);
            s.active_generation
                .store(next.generation, Ordering::Release);
            next
        };
        assert!(s.sweep.lock().unwrap().study.is_none());
        assert_eq!(ntop_save::COMMIT_CALLS.load(Ordering::SeqCst), commits + 1);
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

    async fn notebook_run(
        s: &Session,
        req: Value,
        folder: Option<&std::path::Path>,
        fault: &'static str,
    ) -> Value {
        use crate::ntop_build as nb;
        let g = s.active_generation.load(Ordering::Acquire);
        let mut lease = Lease::new(g, &req).unwrap();
        assert!(lease.cancellable && !lease.helper);
        let first = admit(s, &mut lease, &req).await.unwrap();
        assert_eq!(first["ok"], true, "{first}");
        let job = first["data"]["job"].clone();
        let dest = folder.map(|p| ntop_save::destination(p.into()).unwrap());
        *nb::FAULT.recover_lock() = fault;
        let result = tokio::time::timeout(
            Duration::from_secs(240),
            drive(s, &lease, job.clone(), dest),
        )
        .await
        .unwrap();
        if !fault.is_empty() && !matches!(fault, "unknown" | "collision" | "second_layer" | "copy")
        {
            assert!(result.is_err(), "missing fault {fault}: {result:?}");
            s.current(g).await.unwrap().confirm_exit().await.unwrap();
            s.worker.lock().await.take();
            let mut w = Worker::start(&s.watch).await.unwrap();
            recover(s, &mut w).await.unwrap();
            s.active_generation.store(w.generation, Ordering::Release);
            *s.worker.lock().await = Some(w);
        } else {
            result.unwrap();
            release(s, &lease);
        }
        let g = s.active_generation.load(Ordering::Acquire);
        let mut w = s.current(g).await.unwrap();
        let mut result = rpc(
            &mut w,
            "study.status",
            &json!({"v":1,"op":"status","job":job}),
        )
        .await
        .unwrap();
        drop(w);
        nb::merge(s, g, &mut result, false).await;
        public(result)["data"].take()
    }

    #[tokio::test]
    #[ignore = "requires the repository Python and native libraries"]
    async fn ntop_real_worker_round_trip() {
        use crate::{
            ntop_build as nb,
            workspace::{paths, uuid},
        };
        use std::{
            fs,
            io::{BufRead, BufReader},
            process::{Command, Stdio},
        };
        let lab = paths().root.parent().unwrap();
        let dir = lab.join("ntop-fixture");
        let target = lab.join("生成目录");
        fs::create_dir(&dir).unwrap();
        fs::create_dir(&target).unwrap();
        let root = std::path::PathBuf::from(std::env::var_os("TM1_ROOT").unwrap());
        let mut server = Command::new(std::env::var_os("TM1_PYTHON").unwrap())
            .arg("-B")
            .arg(root.join("tests/python/worker/test_ntop_build.py"))
            .arg(&dir)
            .env(
                "PYTHONPATH",
                std::env::join_paths([root.clone(), root.join("src")]).unwrap(),
            )
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .unwrap();
        let mut origin = String::new();
        BufReader::new(server.stdout.take().unwrap())
            .read_line(&mut origin)
            .unwrap();
        let origin = origin.trim();
        assert!(origin.starts_with("http://127.0.0.1:"));
        let s = Session::default();
        let mut w = Worker::start(&s.watch).await.unwrap();
        assert!(w.supports_ntop());
        let g = w.generation;
        let mut req: Value = serde_json::from_str(include_str!(
            "../../../tests/python/worker/fixtures/study_v1/continuous_hx_request.json"
        ))
        .unwrap();
        w.preview_revision(
            req["request"]["task"]["base"]["config"].clone(),
            false,
            1,
            false,
        )
        .await
        .unwrap();
        s.active_generation.store(g, Ordering::Release);
        *s.worker.lock().await = Some(w);
        let snap = run(&s, g, req["request"]["task"].take(), None).await;
        let pick = {
            let mut w = s.current(g).await.unwrap();
            let view=rpc(&mut w,"study.open",&json!({"v":1,"op":"open","study_id":snap["study_id"],"revision":snap["revision"],"limit":2,"attempt_id":null,"cursor":null})).await.unwrap();
            let detail = rpc(
                &mut w,
                "study.detail",
                &json!({"v":1,"op":"detail","key":view["data"]["rows"]["items"][0]["key"]}),
            )
            .await
            .unwrap();
            detail["data"]["choices"][0]["pick"].clone()
        };
        let mut count = 0;
        for (mode, fault) in [
            ("local", ""),
            ("remote", ""),
            ("remote", "drop"),
            ("remote", "partial"),
            ("remote", "second_layer"),
            ("remote", "copy"),
            ("remote", "collision"),
            ("remote", "before_rename"),
            ("remote", "after_rename"),
            ("local", "before_rename"),
            ("local", "after_rename"),
            ("local", "after_receipt"),
            ("local", "unknown"),
            ("local", "lost_ack"),
            ("local", "collision"),
        ] {
            let g = s.active_generation.load(Ordering::Acquire);
            tokio::time::timeout(Duration::from_secs(15), async {
                loop {
                    let detail = rpc(
                        &mut s.current(g).await.unwrap(),
                        "study.detail",
                        &json!({"v":1,"op":"detail","key":pick["key"]}),
                    )
                    .await
                    .unwrap();
                    if detail["ok"] == true {
                        break;
                    }
                    assert_eq!(detail["error"]["code"], "not_ready", "{detail}");
                    tokio::time::sleep(Duration::from_millis(50)).await;
                }
            })
            .await
            .unwrap();
            let remote = mode == "remote";
            let profile = s
                .current(g)
                .await
                .unwrap()
                .ntop
                .mock_profile(&dir, remote.then(|| origin.into()));
            let implicit = !remote && fault.is_empty();
            let mut sample = json!({"counts":[2,2,2],"route":"phase_v2","sampling":"boundaries"});
            if implicit {
                sample["implicit_counts"] = json!([97, 97, 97]);
            }
            let preview = run(
                &s,
                g,
                json!({"kind":"preview","source":{"kind":"candidate","pick":pick},"sample":sample}),
                None,
            )
            .await;
            let p = &preview["result"]["value"];
            let target_spec = if remote {
                json!({"stage":"shell_ntop","t_shell_mm":1.5})
            } else {
                json!({"stage":"phase_ntop"})
            };
            let check = json!({"v":1,"request_id":uuid().unwrap(),"mode":mode,"profile_id":profile,
                "target":target_spec,"preview_token":p["preview_token"],"plan_sha256":p["plan_sha256"]});
            validate(&check, "NtopCheck").unwrap();
            if remote && fault.is_empty() {
                s.current(g).await.unwrap().ntop.expire_test_token();
                let mut denied = check.clone();
                denied["request_id"] = json!(uuid().unwrap());
                let result = notebook_run(&s, nb::submit(denied, "ntop_check"), None, "").await;
                assert_eq!(result["error"]["code"], "credential_required", "{result}");
                let mut w = s.current(g).await.unwrap();
                assert_eq!(
                    w.ntop.test_summary(false)["data"]["credential_present"],
                    false
                );
                assert_eq!(w.ntop.mock_profile(&dir, Some(origin.into())), profile);
            }
            let checked = notebook_run(&s, nb::submit(check.clone(), "ntop_check"), None, "").await;
            assert_eq!(checked["state"], "completed", "{checked}");
            let ticket = &checked["result"]["value"];
            let mut request = check.clone();
            let rid = uuid().unwrap();
            request["request_id"] = json!(rid);
            request["check_id"] = ticket["check_id"].clone();
            request["execution_sha256"] = ticket["execution_sha256"].clone();
            request["confirmed_warning_sha256"] = p["warning_sha256"].clone();
            if remote {
                request["confirmed_transfer_sha256"] = ticket["transfer_sha256"].clone();
            }
            validate(&request, "NtopBuild").unwrap();
            let network = matches!(fault, "drop" | "partial");
            if network {
                fs::write(dir.join(fault), []).unwrap();
            }
            let mut built = notebook_run(
                &s,
                nb::submit(request.clone(), "ntop_build"),
                Some(&target),
                if network { "" } else { fault },
            )
            .await;
            let aborted = matches!(
                fault,
                "second_layer" | "copy" | "collision" | "before_rename"
            );
            if aborted {
                assert_eq!(built["state"], "failed");
                let label = built["error"]["staging"].as_str().unwrap();
                assert!(label.strip_prefix(".tm1-").is_some_and(id), "{built}");
                let path = target.join(label);
                assert!(path.is_dir());
                assert_eq!(path.join("bundle").exists(), fault != "second_layer");
                if fault == "copy" {
                    assert_eq!(built["error"]["code"], "disk_full");
                }
                if fault == "collision" {
                    assert_eq!(built["error"]["code"], "destination_exists");
                }
            }
            let retry = remote && aborted;
            if network || retry {
                let expected = if fault == "drop" {
                    "submit_unknown"
                } else {
                    "download_pending"
                };
                if network {
                    assert_eq!(built["error"]["code"], expected, "{built}");
                    fs::rename(dir.join(fault), dir.join(format!("{fault}.done"))).unwrap();
                }
                let g = s.active_generation.load(Ordering::Acquire);
                s.current(g).await.unwrap().confirm_exit().await.unwrap();
                s.worker.lock().await.take();
                let mut fresh = Worker::start(&s.watch).await.unwrap();
                recover(&s, &mut fresh).await.unwrap();
                let g = fresh.generation;
                fresh.ntop.mock_profile(&dir, Some(origin.into()));
                s.active_generation.store(g, Ordering::Release);
                *s.worker.lock().await = Some(fresh);
                let info = rpc(
                    &mut s.current(g).await.unwrap(),
                    "study.ntop_recover",
                    &json!({"v":1,"action":"inspect","request_id":rid}),
                )
                .await
                .unwrap();
                let mut summary = info.clone();
                summary["data"].as_object_mut().unwrap().remove("ack");
                assert_eq!(summary["data"]["pending"], true);
                assert_eq!(summary["data"]["code"], expected);
                if retry {
                    assert_eq!(info["data"]["ack"]["outcome"], "aborted");
                    let status = rpc(
                        &mut s.current(g).await.unwrap(),
                        "study.status",
                        &json!({"v":1,"op":"status","job":built["job"]}),
                    )
                    .await
                    .unwrap();
                    let snap = status["data"].clone();
                    let label = nb::residue(snap.clone()).await;
                    assert_eq!(label, built["error"]["staging"]);
                    let path = target.join(label.as_str().unwrap());
                    let backup = target.join(uuid().unwrap());
                    fs::rename(&path, &backup).unwrap();
                    fs::create_dir(&path).unwrap();
                    fs::write(path.join("other.txt"), b"keep").unwrap();
                    assert_eq!(nb::residue(snap).await, "unverified");
                    assert_eq!(fs::read(path.join("other.txt")).unwrap(), b"keep");
                    fs::rename(&path, target.join(uuid().unwrap())).unwrap();
                    fs::rename(backup, path).unwrap();
                }
                eprintln!("P2A_inspect_{fault} {summary}");
                let fetch = nb::recovery_request(
                    &info["data"],
                    json!({"v":1,"action":"fetch","request_id":rid}),
                )
                .unwrap();
                let new_target = lab.join(uuid().unwrap());
                fs::create_dir(&new_target).unwrap();
                let saved = notebook_run(
                    &s,
                    fetch,
                    Some(if retry { &new_target } else { &target }),
                    "",
                )
                .await;
                if retry {
                    assert_eq!(saved["state"], "completed", "{saved}");
                    assert_eq!(saved["result"]["value"]["request_id"], rid);
                    assert!(new_target
                        .join(saved["result"]["value"]["folder_label"].as_str().unwrap())
                        .join("model.ntop")
                        .is_file());
                    let old = rpc(
                        &mut s.current(g).await.unwrap(),
                        "study.status",
                        &json!({"v":1,"op":"status","job":built["job"]}),
                    )
                    .await
                    .unwrap();
                    assert_eq!(old["data"]["build_ack"], info["data"]["ack"]);
                    continue;
                }
                built = saved;
                eprintln!("P2A_fetch_{fault} {built}");
            }
            if fault == "unknown" {
                assert_eq!(built["error"]["code"], "publish_unknown");
                let mut response = rpc(
                    &mut s.current(g).await.unwrap(),
                    "study.status",
                    &json!({"v":1,"op":"status","job":built["job"]}),
                )
                .await
                .unwrap();
                nb::merge(&s, g, &mut response, true).await;
                assert_eq!(response["data"]["build_ack"]["outcome"], "unknown");
                let resolved = rpc(
                    &mut s.current(g).await.unwrap(),
                    "study.ntop_recover",
                    &json!({"v":1,"request_id":rid,"action":"reconcile"}),
                )
                .await
                .unwrap();
                assert_eq!(resolved["data"]["pending"], false, "{resolved}");
                assert_eq!(response["data"]["state"], "completed");
                built = public(response)["data"].take();
            }
            if fault == "collision" {
                assert_eq!(built["state"], "failed");
                assert_eq!(built["error"]["code"], "destination_exists");
                let prior = fs::read_dir(&target)
                    .unwrap()
                    .flatten()
                    .find(|d| d.path().join("prior.txt").exists())
                    .unwrap()
                    .path();
                assert_eq!(fs::read(prior.join("prior.txt")).unwrap(), b"keep");
                assert_eq!(fs::read_dir(prior).unwrap().count(), 1);
            } else if fault == "before_rename" {
                assert_eq!(built["state"], "failed", "{built}");
                assert_eq!(built["error"]["code"], "io");
            } else {
                count += 1;
                assert_eq!(built["state"], "completed", "{mode} {fault}: {built}");
                assert_eq!(built["result"]["type"], "ntop_build");
                assert_eq!(built["result"]["value"]["request_id"], rid);
                let expected = if implicit { 15 } else { 14 };
                assert_eq!(built["result"]["value"]["bundle_count"], expected);
                let folder =
                    target.join(built["result"]["value"]["folder_label"].as_str().unwrap());
                assert_eq!(fs::read_dir(&folder).unwrap().count(), 7);
                assert_eq!(
                    fs::read_dir(folder.join("bundle")).unwrap().count(),
                    expected
                );
                if !network && !fault.is_empty() {
                    let g = s.active_generation.load(Ordering::Acquire);
                    assert_eq!(
                        built["result"]["value"]["reveal_token"].is_null(),
                        fault != "unknown"
                    );
                    let mut data = rpc(
                        &mut s.current(g).await.unwrap(),
                        "study.status",
                        &json!({"v":1,"op":"status","job":built["job"]}),
                    )
                    .await
                    .unwrap();
                    nb::merge(&s, g, &mut data, true).await;
                    assert!(data["data"]["result"]["value"]["reveal_token"]
                        .as_str()
                        .is_some_and(hash));
                    let model = folder.join("model.ntop");
                    if fault == "after_rename" {
                        let old = target.join(format!("{rid}-old.ntop"));
                        fs::rename(&model, &old).unwrap();
                        fs::copy(&old, &model).unwrap();
                    } else {
                        fs::write(model, b"changed").unwrap();
                    }
                    let mut status = rpc(
                        &mut s.current(g).await.unwrap(),
                        "study.status",
                        &json!({"v":1,"op":"status","job":built["job"]}),
                    )
                    .await
                    .unwrap();
                    nb::merge(&s, g, &mut status, false).await;
                    assert_eq!(status["data"]["error"]["code"], "delivery_unverified");
                    assert!(status["data"]["result"].is_null());
                } else {
                    assert!(built["result"]["value"]["reveal_token"]
                        .as_str()
                        .is_some_and(hash));
                    if fault.is_empty() {
                        eprintln!(
                            "P2A_{mode} {}",
                            json!({"generation":g,"profile":s.current(g).await.unwrap().ntop.test_summary(!remote),
                                "check":check,"checked":checked,"build":request,"built":built})
                        );
                    }
                }
            }
            let delivered = fs::read_dir(&target)
                .unwrap()
                .flatten()
                .filter(|e| {
                    e.file_name().to_string_lossy().starts_with("nTop-")
                        && !e.path().join("prior.txt").exists()
                })
                .count();
            assert_eq!(delivered, count);
            eprintln!("P2A {mode} {fault}: {delivered} delivered");
        }
        s.stop(Duration::from_secs(8)).await;
        server.stdin.take();
        assert!(server.wait().unwrap().success());
        let jobs = fs::read_dir(dir.join("bridge"))
            .unwrap()
            .flatten()
            .filter(|e| e.path().join("input.json").is_file())
            .count();
        assert_eq!(jobs, 8);
        let scan=Command::new(std::env::var_os("TM1_PYTHON").unwrap()).args(["-B","-c","import runpy,sys,pathlib;scan=runpy.run_path(sys.argv[1])['check_private'];scan(pathlib.Path(sys.argv[2]));scan(pathlib.Path(sys.argv[3]))"])
            .arg(root.join("tests/python/worker/test_ntop_build.py")).arg(&paths().root).arg(&target).status().unwrap();
        assert!(scan.success());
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
        crate::harness::actor::tests::b3_proposals(&s, g, std::slice::from_ref(&pick), false).await;
        crate::harness::actor::tests::b3_worker(&s, g, &pick).await;
        let load = run(&s, g, json!({"kind":"load","base":base,"pick":pick}), None).await;
        let locked = &load["result"]["value"];
        let mut w = s.current(g).await.unwrap();
        let mut read = json!({"v":1,"op":"export_field_block","pick":pick,
            "config_sha256":locked["source"]["config_sha256"],"study_token":locked["study_token"],
            "expected_result_id":locked["result_id"]});
        crate::result_export::verify_staged_volume(&w, read.clone()).await;
        let field = w
            .design_read("export_field_block", read.clone())
            .await
            .unwrap();
        assert_eq!(field["producer_job_id"], snap["job"]["job_id"]);
        let desc = &field["descriptor"];
        let raw = w
            .consume(desc["resource_id"].as_str().unwrap(), false)
            .await
            .unwrap();
        assert_eq!(desc["byte_length"], raw.len());
        read["op"] = json!("export_field_group");
        read["group"] = json!("pressure");
        let group = w
            .design_read("export_field_group", read.clone())
            .await
            .unwrap();
        let d = &group["descriptor"];
        let raw = w
            .consume_group(d["resource_id"].as_str().unwrap(), false)
            .await
            .unwrap();
        assert_eq!(d["byte_length"], raw.len());
        assert!(w
            .design_read("export_field_block", read.clone())
            .await
            .is_err());
        read["expected_result_id"] = Value::Null;
        assert!(w.design_read("export_field_group", read).await.is_err());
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
        adjoint_publication(&s, g, parent).await;
        s.stop(Duration::from_secs(6)).await;
    }

    async fn adjoint_publication(s: &Session, g: u32, parent: std::path::PathBuf) {
        let mut w = s.current(g).await.unwrap();
        let caps = read_data(s, g, json!({"v":1,"op":"caps"})).await;
        let a = &caps["adjoint"];
        assert_eq!(a["enabled"], true, "{a}");
        assert_eq!(a["interface_version"], 2);
        for (name, item) in [
            ("fluids", "air"),
            ("fluids", "water"),
            ("fluids", "sco2"),
            ("fluids", "co2"),
            ("energy_models", "eos_h_TP"),
            ("preconditioners", "continuity_shift"),
        ] {
            assert!(a[name].as_array().unwrap().contains(&json!(item)));
        }
        assert_eq!(a["limits"]["adjoint_max_cells"], 3456);
        assert_eq!(a["default_settings"]["adjoint"]["steps"], 3);
        let mut task = adjoint_task();
        let preview = w
            .preview_revision(task["base"]["config"].take(), false, 2, false)
            .await
            .unwrap();
        task["base"] = json!({"revision":2,"config":preview["config"]});
        let mut strict = task.clone();
        strict["adjoint"]["branch_policy"] = json!("reject");
        strict["adjoint"]["initial_mm"] = json!([7.0, 0.5]);
        strict["field_spec"]["L_bounds"] = json!([6.0, 8.0]);
        strict["field_spec"]["t_bounds"] = json!([0.405, 0.6]);
        let failed = run_until(s, g, strict, None, "failed").await;
        let issue = &failed["error"];
        assert_eq!(issue["code"], "nonsmooth");
        assert_eq!(issue["nonsmooth"]["branch"], "df_knot");
        assert!(issue["message_zh"].as_str().unwrap().contains("严格拒绝"));
        let snap = run(s, g, task.clone(), None).await;
        let out = crate::workspace::paths()
            .v1
            .join("studies")
            .join(snap["study_id"].as_str().unwrap())
            .join("attempts")
            .join(snap["attempt_id"].as_str().unwrap())
            .join("out/optimization.json");
        let report: Value = serde_json::from_slice(&std::fs::read(out).unwrap()).unwrap();
        assert_eq!(report["format"], "optimization_adjoint_v1");
        assert!(report.get("pareto_indices").is_none());
        let opened = read_data(
            s,
            g,
            json!({"v":1,"op":"open","study_id":snap["study_id"],
            "revision":snap["revision"],"attempt_id":snap["attempt_id"],"limit":2,"cursor":null}),
        )
        .await;
        assert_eq!(opened["input"]["kind"], "adjoint");
        assert_eq!(opened["last_committed_seq"], 2);
        let first = read_data(
            s,
            g,
            json!({"v":1,"op":"trace","job":snap["job"],"after_seq":0,"limit":1}),
        )
        .await;
        let last = read_data(
            s,
            g,
            json!({"v":1,"op":"trace","ref":opened["ref"],"after_seq":1,"limit":64}),
        )
        .await;
        assert_eq!(first["has_more"], true);
        assert_eq!(last["rows"][0]["seq"], 2);
        assert_eq!(last["rows"][0]["df_side"], "right");
        assert_eq!(last["watermark"], last["last_committed_seq"]);
        assert_eq!(last["has_more"], false);
        let pick = json!({"key":opened["rows"]["items"][1]["key"],"condition_id":"base","grid":"coarse","variant":"field"});
        let ticket = read_data(s, g, json!({"v":1,"op":"open_design","pick":pick})).await;
        let mut req = json!({"v":1,"op":"cached_quality","pick":pick,"study_token":ticket["study_token"],
            "config_sha256":ticket["config_sha256"],"expected_result_id":ticket["result_id"]});
        let quality = w.design_read("cached_quality", req.clone()).await.unwrap();
        assert_eq!(quality["result_id"], ticket["result_id"]);
        req["op"] = json!("export_field_block");
        let field = w
            .design_read("export_field_block", req.clone())
            .await
            .unwrap();
        w.consume(field["descriptor"]["resource_id"].as_str().unwrap(), false)
            .await
            .unwrap();
        req["op"] = json!("export_field_group");
        req["group"] = json!("pressure");
        let group = w
            .design_read("export_field_group", req.clone())
            .await
            .unwrap();
        w.consume_group(group["descriptor"]["resource_id"].as_str().unwrap(), false)
            .await
            .unwrap();
        let desc = w
            .describe_mesh(
                crate::engine::MeshRequest::Study {
                    study_token: ticket["study_token"].as_str().unwrap().into(),
                    pick: pick.clone(),
                    config_sha256: ticket["config_sha256"].as_str().unwrap().into(),
                },
                "S".into(),
                "low".into(),
            )
            .await
            .unwrap();
        assert_eq!(desc["study_result_id"], ticket["result_id"]);
        w.consume_mesh(desc["resource_id"].as_str().unwrap(), false)
            .await
            .unwrap();
        for index in [0, 1] {
            let mut p = pick.clone();
            p["key"] = opened["rows"]["items"][index]["key"].clone();
            let load = run(
                s,
                g,
                json!({"kind":"load","base":task["base"],"pick":p}),
                None,
            )
            .await;
            let locked = &load["result"]["value"];
            assert_ne!(locked["study_token"], ticket["study_token"]);
            crate::result_export::verify_staged_volume(&w,json!({"study_token":locked["study_token"],
                "pick":p,"config_sha256":locked["source"]["config_sha256"],"expected_result_id":locked["result_id"]})).await;
        }
        let plan = run(
            s,
            g,
            json!({"kind":"preview","source":{"kind":"candidate","pick":pick},
            "sample":{"route":"phase_v2","counts":[9,5,5],"sampling":"boundaries"}}),
            None,
        )
        .await;
        let p = &plan["result"]["value"];
        assert_eq!(p["states"]["handoff"], "research_only", "{p}");
        for kind in ["ntop_check", "ntop_build"] {
            assert_eq!(
                w.check_study_write(
                    &json!({"kind":kind,"mode":"remote","preview_token":p["preview_token"]})
                ),
                Err("handoff_disabled")
            );
        }
        let req = ntop_save::save_request(&json!({"v":1,"request_id":uuid().unwrap(),"preview_token":p["preview_token"],
            "plan_sha256":p["plan_sha256"],"confirmed_warning_sha256":p["warning_sha256"],"route":"phase_v2",
            "research_handoff":true,"research_acknowledgment_sha256":p["research_acknowledgment_sha256"]})).unwrap();
        let done = run(
            s,
            g,
            req["task"].clone(),
            Some(ntop_save::destination(parent.clone()).unwrap()),
        )
        .await;
        let m = &done["result"]["value"];
        assert_eq!(m["files"].as_array().unwrap().len(), 14);
        assert_eq!(m["watermark"], "research_unqualified");
        assert_eq!(m["design"], p["design"]);
        let file = parent
            .join(m["folder_label"].as_str().unwrap())
            .join("provenance.json");
        let provenance: Value = serde_json::from_slice(&std::fs::read(file).unwrap()).unwrap();
        assert_eq!(provenance["watermark"], m["watermark"]);
        assert_eq!(provenance["plan_sha256"], p["plan_sha256"]);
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
            &mut s.current(g).await.unwrap(),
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
            let pick = detail["data"]["choices"][0]["pick"].clone();
            let second = rpc(
                &mut w,
                "study.detail",
                &json!({"v":1,"op":"detail","key":view["data"]["rows"]["items"][0]["key"]}),
            )
            .await
            .unwrap();
            crate::harness::actor::tests::b3_proposals(
                &s,
                g,
                &[pick.clone(), second["data"]["choices"][0]["pick"].clone()],
                true,
            )
            .await;
            pick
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

    #[test]
    fn settled_status_releases_only_the_observed_non_publisher() {
        let s = Session::default();
        for (kind, state) in [
            ("ntop_check", "completed"),
            ("ntop_build", "failed"),
            ("ntop_build", "cancelled"),
        ] {
            let req = json!({"request_id":crate::workspace::uuid().unwrap(),"task":{"kind":kind}});
            let mut lease = Lease::new(7, &req).unwrap();
            lease.job = Some(crate::workspace::uuid().unwrap());
            let snap = json!({"job":{"request_id":lease.request,"job_id":lease.job},"kind":kind,"settled":true,"state":state});
            reserve(&s, &lease).unwrap();
            s.sweep.recover_lock().retiring_study = true;
            release_settled(&s, 7, Some(&lease), &snap);
            s.sweep.recover_lock().retiring_study = false;
            release_settled(&s, 8, Some(&lease), &snap);
            let mut stale = snap.clone();
            stale["job"]["job_id"] = json!(crate::workspace::uuid().unwrap());
            release_settled(&s, 7, Some(&lease), &stale);
            assert_eq!(s.sweep.recover_lock().study.as_ref(), Some(&lease));
            release_settled(&s, 7, Some(&lease), &snap);
            for generation in [7, 8] {
                let mut next = Lease::new(generation, &req).unwrap();
                next.job = lease.job.clone();
                reserve(&s, &next).unwrap();
                release_settled(&s, 7, Some(&lease), &snap);
                next.publishing.set(()).unwrap();
                let mut published = snap.clone();
                published["state"] = json!("completed");
                release_settled(&s, generation, Some(&next), &published);
                assert_eq!(s.sweep.recover_lock().study.as_ref(), Some(&next));
                release(&s, &next);
            }
        }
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

    #[tokio::test]
    async fn ntop_watchdog_owns_one_serial_and_one_deadline() {
        let s = Session::default();
        for step in 0..128 {
            let request = json!({"request_id":crate::workspace::uuid().unwrap(),
                "task":{"kind": if step % 2 == 0 {"ntop_check"} else {"ntop_build"}}});
            let mut first = Lease::new(7, &request).unwrap();
            first.job = Some(crate::workspace::uuid().unwrap());
            let watchdog = first.clone();
            reserve(&s, &first).unwrap();
            let now = tokio::time::Instant::now();
            let deadline = first.stop_deadline();
            assert!(deadline >= now + Duration::from_secs(10));
            assert!(watchdog.watchdog.set(()).is_ok());
            assert!(first.watchdog.set(()).is_err());
            assert_eq!(watchdog.stop_deadline(), deadline);
            assert!(watchdog.can_cancel());
            first.publishing.set(()).unwrap();
            assert!(!watchdog.can_cancel());
            release(&s, &first);
            let replacement = Lease::new(7 + step % 2, &request).unwrap();
            assert!(!watchdog.owns(&replacement));
            reserve(&s, &replacement).unwrap();
            retire(&s, &watchdog).await;
            assert_eq!(s.sweep.recover_lock().study.as_ref(), Some(&replacement));
            release(&s, &replacement);
        }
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

    #[tokio::test]
    #[ignore = "requires the repository Python and native libraries"]
    async fn deferred_recovery_recovers_in_place_on_same_generation() {
        use crate::workspace::{paths, uuid};
        use std::fs;

        let s = Session::default();
        let req_dir = paths().v1.join("studies/_requests");
        fs::create_dir_all(&req_dir).unwrap();
        let rid = uuid().unwrap();
        let jid = uuid().unwrap();
        let ledger = req_dir.join(format!("{rid}.json"));
        let raw = json!({
            "format": "tm1.desktop-study/1",
            "session_id": format!("{}-1", uuid().unwrap()),
            "job": {"request_id": rid, "job_id": jid},
            "kind": "preview",
            "study_id": Value::Null,
            "attempt_id": Value::Null,
            "revision": Value::Null,
            "intent": "0".repeat(64),
            "state": "submitted",
            "settled": false,
            "seq": 1,
            "last_seq": 1,
            "cpu_limit": 1,
            "actions": [],
            "pause_requested": false,
            "cancel_requested": false,
            "error": Value::Null,
            "progress": Value::Null,
        });
        fs::write(&ledger, serde_json::to_vec(&raw).unwrap()).unwrap();

        // Hold an open read handle on Windows so Python can read the ledger while os.replace fails.
        let held = fs::File::open(&ledger).unwrap();
        let mut worker = Worker::start(&s.watch).await.unwrap();
        let g = worker.generation;
        recover(&s, &mut worker).await.unwrap();
        assert!(worker.alive());
        assert!(s.exports.recover_lock().deferred_recovery);
        s.active_generation.store(g, Ordering::Release);
        *s.worker.lock().await = Some(worker);

        // While still locked: deferred recovery remains pending, caps reports recovering, admit is blocked.
        {
            let mut w = s.current(g).await.unwrap();
            assert!(!try_complete_deferred_recovery(&s, &mut w).await.unwrap());
            let caps = rpc(&mut w, "study.caps", &json!({"v":1,"op":"caps"}))
                .await
                .unwrap();
            assert_eq!(caps["ok"], true, "{caps}");
            assert_eq!(caps["data"]["owner"], "recovering", "{caps}");
        }
        let probe_req =
            json!({"v":1,"op":"submit","request_id":uuid().unwrap(),"task":{"kind":"quick"}});
        let mut probe_lease = Lease::new(g, &probe_req).unwrap();
        let blocked = admit(&s, &mut probe_lease, &probe_req).await.unwrap();
        assert_eq!(blocked["ok"], false);
        assert_eq!(blocked["error"]["code"], "busy");

        // Release the handle: in-place recovery completes on the SAME generation without restarting Worker.
        drop(held);
        {
            let mut w = s.current(g).await.unwrap();
            assert!(try_complete_deferred_recovery(&s, &mut w).await.unwrap());
            assert_eq!(w.generation, g);
            assert!(w.alive());
            assert!(!s.exports.recover_lock().deferred_recovery);
            let caps = rpc(&mut w, "study.caps", &json!({"v":1,"op":"caps"}))
                .await
                .unwrap();
            assert_eq!(caps["ok"], true, "{caps}");
            assert_eq!(caps["data"]["owner"], "idle", "{caps}");
        }
        s.stop(Duration::from_secs(6)).await;
    }

    #[tokio::test]
    #[ignore = "requires the repository Python and native libraries"]
    async fn round5_drive_io_backoff_and_post_start_takeover() {
        use crate::{
            harness::actor::verify_deferred_approval_preserves_proposal,
            ntop_build as nb,
            workspace::{paths, uuid},
        };
        use std::{
            fs,
            io::{BufRead, BufReader},
            os::windows::fs::OpenOptionsExt,
            process::{Command, Stdio},
        };

        let lab = paths().root.parent().unwrap();
        let dir = lab.join("ntop-fixture");
        let target = lab.join("r5-target");
        fs::create_dir(&dir).unwrap();
        fs::create_dir(&target).unwrap();
        let root = std::path::PathBuf::from(std::env::var_os("TM1_ROOT").unwrap());
        let mut server = Command::new(std::env::var_os("TM1_PYTHON").unwrap())
            .arg("-B")
            .arg(root.join("tests/python/worker/test_ntop_build.py"))
            .arg(&dir)
            .env(
                "PYTHONPATH",
                std::env::join_paths([root.clone(), root.join("src")]).unwrap(),
            )
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .unwrap();
        let mut origin = String::new();
        BufReader::new(server.stdout.take().unwrap())
            .read_line(&mut origin)
            .unwrap();
        let origin = origin.trim().to_string();
        assert!(origin.starts_with("http://127.0.0.1:"));

        let s = Session::default();
        let mut w = Worker::start(&s.watch).await.unwrap();
        let g1 = w.generation;
        let mut req: Value = serde_json::from_str(include_str!(
            "../../../tests/python/worker/fixtures/study_v1/continuous_hx_request.json"
        ))
        .unwrap();
        w.preview_revision(
            req["request"]["task"]["base"]["config"].clone(),
            false,
            1,
            false,
        )
        .await
        .unwrap();
        s.active_generation.store(g1, Ordering::Release);
        *s.worker.lock().await = Some(w);
        let snap = run(&s, g1, req["request"]["task"].take(), None).await;
        let pick = {
            let mut w = s.current(g1).await.unwrap();
            let view = rpc(
                &mut w,
                "study.open",
                &json!({"v":1,"op":"open","study_id":snap["study_id"],"revision":snap["revision"],"limit":2,"attempt_id":null,"cursor":null}),
            )
            .await
            .unwrap();
            let detail = rpc(
                &mut w,
                "study.detail",
                &json!({"v":1,"op":"detail","key":view["data"]["rows"]["items"][0]["key"]}),
            )
            .await
            .unwrap();
            detail["data"]["choices"][0]["pick"].clone()
        };
        let profile = s
            .current(g1)
            .await
            .unwrap()
            .ntop
            .mock_profile(&dir, Some(origin.clone()));

        // Helper to prepare a checked remote phase_ntop request.
        async fn make_build_req(
            s: &Session,
            g: u32,
            pick: &Value,
            profile: &str,
        ) -> (String, Value) {
            let preview = run(
                s,
                g,
                json!({"kind":"preview","source":{"kind":"candidate","pick":pick},
                    "sample":{"counts":[2,2,2],"route":"phase_v2","sampling":"boundaries"}}),
                None,
            )
            .await;
            let p = &preview["result"]["value"];
            let check = json!({"v":1,"request_id":uuid().unwrap(),"mode":"remote","profile_id":profile,
                "target":{"stage":"phase_ntop"},"preview_token":p["preview_token"],"plan_sha256":p["plan_sha256"]});
            let checked = notebook_run(s, nb::submit(check.clone(), "ntop_check"), None, "").await;
            assert_eq!(checked["state"], "completed", "{checked}");
            let ticket = &checked["result"]["value"];
            let rid = uuid().unwrap();
            let mut build_req = check;
            build_req["request_id"] = json!(rid);
            build_req["check_id"] = ticket["check_id"].clone();
            build_req["execution_sha256"] = ticket["execution_sha256"].clone();
            build_req["confirmed_warning_sha256"] = p["warning_sha256"].clone();
            build_req["confirmed_transfer_sha256"] = ticket["transfer_sha256"].clone();
            (rid, nb::submit(build_req, "ntop_build"))
        }

        // --- Part 1 (V4-01-R5): concurrent drive() survives >= 5 consecutive study.io polls ---
        let (rid1, submit_req1) = make_build_req(&s, g1, &pick, &profile).await;
        fs::write(dir.join("pause-audit"), []).unwrap();
        let mut lease1 = Lease::new(g1, &submit_req1).unwrap();
        let accepted1 = admit(&s, &mut lease1, &submit_req1).await.unwrap();
        assert_eq!(accepted1["ok"], true, "{accepted1}");
        let job1 = accepted1["data"]["job"].clone();
        let dest1 = ntop_save::destination(target.clone()).unwrap();
        let ledger1 = paths().v1.join(format!("studies/_requests/{rid1}.json"));
        let hold_and_release = async {
            let deadline = tokio::time::Instant::now() + Duration::from_secs(30);
            while !dir.join("audit-ready").exists() {
                assert!(tokio::time::Instant::now() < deadline);
                tokio::time::sleep(Duration::from_millis(40)).await;
            }
            let held = fs::OpenOptions::new()
                .read(true)
                .share_mode(0)
                .open(&ledger1)
                .unwrap();
            fs::write(dir.join("audit-release"), []).unwrap();
            // Hold across >= 5 real Rust drive() status polls (350ms + 5*500ms > 2.8s).
            let mut io_seen = 0;
            let hold_until = tokio::time::Instant::now() + Duration::from_millis(2900);
            while tokio::time::Instant::now() < hold_until {
                {
                    let mut w = s.current(g1).await.unwrap();
                    let st = rpc(
                        &mut w,
                        "study.status",
                        &json!({"v":1,"op":"status","job":job1}),
                    )
                    .await
                    .unwrap();
                    assert_eq!(st["ok"], false, "{st}");
                    assert_eq!(st["error"]["code"], "io", "{st}");
                    io_seen += 1;
                }
                tokio::time::sleep(Duration::from_millis(450)).await;
            }
            assert!(io_seen >= 5, "expected >= 5 io observations, got {io_seen}");
            drop(held);
        };
        let (drive_res, ()) = tokio::join!(
            tokio::time::timeout(
                Duration::from_secs(60),
                drive(&s, &lease1, job1.clone(), Some(dest1))
            ),
            hold_and_release
        );
        drive_res.unwrap().unwrap();
        release(&s, &lease1);
        for m in ["pause-audit", "audit-ready", "audit-release"] {
            let _ = fs::remove_file(dir.join(m));
        }
        {
            let mut w = s.current(g1).await.unwrap();
            assert_eq!(w.generation, g1);
            assert!(w.alive());
            let st = rpc(
                &mut w,
                "study.status",
                &json!({"v":1,"op":"status","job":job1}),
            )
            .await
            .unwrap();
            assert_eq!(st["data"]["state"], "completed", "{st}");
            assert_eq!(st["data"]["build_ack"]["outcome"], "published", "{st}");
            let caps = rpc(&mut w, "study.caps", &json!({"v":1,"op":"caps"}))
                .await
                .unwrap();
            assert_eq!(caps["data"]["owner"], "idle", "{caps}");
        }
        let delivered = fs::read_dir(&target).unwrap().count();
        assert_eq!(delivered, 1);
        let bridge_jobs = fs::read_dir(dir.join("bridge"))
            .unwrap()
            .flatten()
            .filter(|e| e.path().join("input.json").is_file())
            .count();
        assert_eq!(bridge_jobs, 1);

        // --- Part 2 (V4-09-R5): post-Worker::start ledger lock with & without old lease + open('rb') ---
        for (with_old_lease, readable_only) in [(true, false), (false, false), (true, true)] {
            let g_cur = s.active_generation.load(Ordering::Acquire);
            tokio::time::timeout(Duration::from_secs(15), async {
                loop {
                    let detail = rpc(
                        &mut s.current(g_cur).await.unwrap(),
                        "study.detail",
                        &json!({"v":1,"op":"detail","key":pick["key"]}),
                    )
                    .await
                    .unwrap();
                    if detail["ok"] == true {
                        break;
                    }
                    assert_eq!(detail["error"]["code"], "not_ready", "{detail}");
                    tokio::time::sleep(Duration::from_millis(50)).await;
                }
            })
            .await
            .unwrap();
            let profile_cur = s
                .current(g_cur)
                .await
                .unwrap()
                .ntop
                .mock_profile(&dir, Some(origin.clone()));
            let (rid_p, submit_p) = make_build_req(&s, g_cur, &pick, &profile_cur).await;
            let mut lease_p = Lease::new(g_cur, &submit_p).unwrap();
            let acc_p = admit(&s, &mut lease_p, &submit_p).await.unwrap();
            let job_p = acc_p["data"]["job"].clone();
            let deadline = tokio::time::Instant::now() + Duration::from_secs(30);
            loop {
                let mut w = s.current(g_cur).await.unwrap();
                let st = rpc(
                    &mut w,
                    "study.status",
                    &json!({"v":1,"op":"status","job":job_p}),
                )
                .await
                .unwrap();
                if st["data"]["state"] == "publishing" {
                    break;
                }
                assert!(tokio::time::Instant::now() < deadline, "{st}");
                drop(w);
                tokio::time::sleep(Duration::from_millis(80)).await;
            }
            // Simulate disconnect before publication started (no target written).
            s.current(g_cur)
                .await
                .unwrap()
                .confirm_exit()
                .await
                .unwrap();
            s.worker.lock().await.take();
            if !with_old_lease {
                release(&s, &lease_p);
            }
            // Start next Worker FIRST so initial reconcile() succeeds and sees active publishing.
            let mut next = Worker::start(&s.watch).await.unwrap();
            let g_next = next.generation;
            let ledger_p = paths().v1.join(format!("studies/_requests/{rid_p}.json"));
            // Lock AFTER Worker::start completes, BEFORE study::recover calls caps/ack.
            let held = if readable_only {
                fs::File::open(&ledger_p).unwrap()
            } else {
                fs::OpenOptions::new()
                    .read(true)
                    .share_mode(0)
                    .open(&ledger_p)
                    .unwrap()
            };
            recover(&s, &mut next).await.unwrap();
            assert!(next.alive());
            assert!(s.exports.recover_lock().deferred_recovery);
            if with_old_lease {
                assert_eq!(s.sweep.recover_lock().study.as_ref(), Some(&lease_p));
            }
            s.active_generation.store(g_next, Ordering::Release);
            *s.worker.lock().await = Some(next);

            // While locked: deferred recovery stays pending, admit is rejected with busy.
            {
                let mut w = s.current(g_next).await.unwrap();
                assert!(!try_complete_deferred_recovery(&s, &mut w).await.unwrap());
            }
            let probe =
                json!({"v":1,"op":"submit","request_id":uuid().unwrap(),"task":{"kind":"quick"}});
            let mut probe_lease = Lease::new(g_next, &probe).unwrap();
            assert_eq!(
                admit(&s, &mut probe_lease, &probe).await.unwrap()["error"]["code"],
                "busy"
            );

            // Release lock: SAME generation reconciles publishing, persists ack, and clears old lease.
            drop(held);
            {
                let mut w = s.current(g_next).await.unwrap();
                assert!(try_complete_deferred_recovery(&s, &mut w).await.unwrap());
                assert_eq!(w.generation, g_next);
                assert!(!s.exports.recover_lock().deferred_recovery);
                assert!(s.sweep.recover_lock().study.is_none());
                let caps = rpc(&mut w, "study.caps", &json!({"v":1,"op":"caps"}))
                    .await
                    .unwrap();
                assert_eq!(caps["data"]["owner"], "idle", "{caps}");
                let st = rpc(
                    &mut w,
                    "study.status",
                    &json!({"v":1,"op":"status","job":job_p}),
                )
                .await
                .unwrap();
                assert_eq!(st["data"]["settled"], true, "{st}");
                assert_eq!(st["data"]["build_ack"]["outcome"], "unknown", "{st}");
            }
        }

        // --- Part 3 (V4-11): approve_single preserves unconsumed proposal during deferred recovery ---
        for with_old_lease in [false, true] {
            let g_cur = s.active_generation.load(Ordering::Acquire);
            s.current(g_cur)
                .await
                .unwrap()
                .confirm_exit()
                .await
                .unwrap();
            s.worker.lock().await.take();
            let req_dir = paths().v1.join("studies/_requests");
            let prev_rid = uuid().unwrap();
            let prev_jid = uuid().unwrap();
            let prev_ledger = req_dir.join(format!("{prev_rid}.json"));
            fs::write(
                &prev_ledger,
                serde_json::to_vec(&json!({
                    "format": "tm1.desktop-study/1",
                    "session_id": format!("{}-1", uuid().unwrap()),
                    "job": {"request_id": prev_rid, "job_id": prev_jid},
                    "kind": "preview",
                    "study_id": Value::Null, "attempt_id": Value::Null, "revision": Value::Null,
                    "intent": "0".repeat(64), "state": "submitted", "settled": false,
                    "seq": 1, "last_seq": 1, "cpu_limit": 1, "actions": [],
                    "pause_requested": false, "cancel_requested": false,
                    "error": Value::Null, "progress": Value::Null,
                }))
                .unwrap(),
            )
            .unwrap();
            let old_lease = if with_old_lease {
                let q = json!({"request_id":uuid().unwrap(),"task":{"kind":"quick"}});
                let l = Lease::new(g_cur, &q).unwrap();
                reserve(&s, &l).unwrap();
                Some(l)
            } else {
                None
            };
            let held = fs::File::open(&prev_ledger).unwrap();
            let mut next = Worker::start(&s.watch).await.unwrap();
            let g_next = next.generation;
            recover(&s, &mut next).await.unwrap();
            assert!(s.exports.recover_lock().deferred_recovery);
            s.active_generation.store(g_next, Ordering::Release);
            *s.worker.lock().await = Some(next);

            let threads_root = paths().v1.join(format!("r5-threads-{with_old_lease}"));
            verify_deferred_approval_preserves_proposal(
                &s,
                g_next,
                &threads_root,
                held,
                old_lease.as_ref(),
            )
            .await;
            // Wait for the submitted air-2d run to settle before next iteration.
            let deadline = tokio::time::Instant::now() + Duration::from_secs(30);
            loop {
                let mut w = s.current(g_next).await.unwrap();
                let st = w.control("status", None).await.unwrap();
                if st["state"] == "completed" || st["state"] == "failed" {
                    break;
                }
                assert!(tokio::time::Instant::now() < deadline, "{st}");
                drop(w);
                tokio::time::sleep(Duration::from_millis(80)).await;
            }
        }

        s.stop(Duration::from_secs(8)).await;
        server.stdin.take();
        assert!(server.wait().unwrap().success());
    }

    #[tokio::test]
    #[ignore = "requires the repository Python and native libraries"]
    async fn round6_confirm_io_pending_and_export_recovery() {
        use crate::{
            ntop_build as nb,
            workspace::{paths, uuid},
        };
        use std::{
            fs,
            io::{BufRead, BufReader},
            os::windows::fs::OpenOptionsExt,
            process::{Command, Stdio},
        };

        let lab = paths().root.parent().unwrap();
        let dir = lab.join("ntop-fixture");
        let target_a = lab.join("r6-target-a");
        let target_a2 = lab.join("r6-target-a2");
        let target_b = lab.join("r6-target-b");
        let target_c = lab.join("r6-target-c");
        let target_e2 = lab.join("r6-export-2");
        for d in [
            &dir, &target_a, &target_a2, &target_b, &target_c, &target_e2,
        ] {
            fs::create_dir(d).unwrap();
        }
        let root = std::path::PathBuf::from(std::env::var_os("TM1_ROOT").unwrap());
        let mut server = Command::new(std::env::var_os("TM1_PYTHON").unwrap())
            .arg("-B")
            .arg(root.join("tests/python/worker/test_ntop_build.py"))
            .arg(&dir)
            .env(
                "PYTHONPATH",
                std::env::join_paths([root.clone(), root.join("src")]).unwrap(),
            )
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .unwrap();
        let mut origin = String::new();
        BufReader::new(server.stdout.take().unwrap())
            .read_line(&mut origin)
            .unwrap();
        let origin = origin.trim().to_string();
        assert!(origin.starts_with("http://127.0.0.1:"));

        let s = Session::default();
        let mut w = Worker::start(&s.watch).await.unwrap();
        let g1 = w.generation;
        let mut req: Value = serde_json::from_str(include_str!(
            "../../../tests/python/worker/fixtures/study_v1/continuous_hx_request.json"
        ))
        .unwrap();
        w.preview_revision(
            req["request"]["task"]["base"]["config"].clone(),
            false,
            1,
            false,
        )
        .await
        .unwrap();
        s.active_generation.store(g1, Ordering::Release);
        *s.worker.lock().await = Some(w);
        let snap = run(&s, g1, req["request"]["task"].take(), None).await;
        let pick = {
            let mut w = s.current(g1).await.unwrap();
            let view = rpc(
                &mut w,
                "study.open",
                &json!({"v":1,"op":"open","study_id":snap["study_id"],"revision":snap["revision"],"limit":2,"attempt_id":null,"cursor":null}),
            )
            .await
            .unwrap();
            let detail = rpc(
                &mut w,
                "study.detail",
                &json!({"v":1,"op":"detail","key":view["data"]["rows"]["items"][0]["key"]}),
            )
            .await
            .unwrap();
            detail["data"]["choices"][0]["pick"].clone()
        };

        async fn wait_detail(s: &Session, g: u32, pick: &Value) {
            tokio::time::timeout(Duration::from_secs(15), async {
                loop {
                    let detail = rpc(
                        &mut s.current(g).await.unwrap(),
                        "study.detail",
                        &json!({"v":1,"op":"detail","key":pick["key"]}),
                    )
                    .await
                    .unwrap();
                    if detail["ok"] == true {
                        break;
                    }
                    assert_eq!(detail["error"]["code"], "not_ready", "{detail}");
                    tokio::time::sleep(Duration::from_millis(50)).await;
                }
            })
            .await
            .unwrap();
        }

        async fn make_build_req(
            s: &Session,
            g: u32,
            pick: &Value,
            dir: &std::path::Path,
            origin: &str,
        ) -> (String, Value) {
            let profile = s
                .current(g)
                .await
                .unwrap()
                .ntop
                .mock_profile(dir, Some(origin.into()));
            let preview = run(
                s,
                g,
                json!({"kind":"preview","source":{"kind":"candidate","pick":pick},
                    "sample":{"counts":[2,2,2],"route":"phase_v2","sampling":"boundaries"}}),
                None,
            )
            .await;
            let p = &preview["result"]["value"];
            let check = json!({"v":1,"request_id":uuid().unwrap(),"mode":"remote","profile_id":profile,
                "target":{"stage":"phase_ntop"},"preview_token":p["preview_token"],"plan_sha256":p["plan_sha256"]});
            let checked = notebook_run(s, nb::submit(check.clone(), "ntop_check"), None, "").await;
            assert_eq!(checked["state"], "completed", "{checked}");
            let ticket = &checked["result"]["value"];
            let rid = uuid().unwrap();
            let mut build_req = check;
            build_req["request_id"] = json!(rid);
            build_req["check_id"] = ticket["check_id"].clone();
            build_req["execution_sha256"] = ticket["execution_sha256"].clone();
            build_req["confirmed_warning_sha256"] = p["warning_sha256"].clone();
            build_req["confirmed_transfer_sha256"] = ticket["transfer_sha256"].clone();
            (rid, nb::submit(build_req, "ntop_build"))
        }

        let bridge_count = || {
            fs::read_dir(dir.join("bridge"))
                .unwrap()
                .flatten()
                .filter(|e| e.path().join("input.json").is_file())
                .count()
        };

        // --- Case A (V4-01-R6): dual lock (model.ntop share=0 + ledger share=3) during live publish ---
        let (rid_a, req_a) = make_build_req(&s, g1, &pick, &dir, &origin).await;
        let mut lease_a = Lease::new(g1, &req_a).unwrap();
        let acc_a = admit(&s, &mut lease_a, &req_a).await.unwrap();
        let job_a = acc_a["data"]["job"].clone();
        let sid_a = s.current(g1).await.unwrap().study_session().unwrap();
        let deadline = tokio::time::Instant::now() + Duration::from_secs(30);
        loop {
            let mut w = s.current(g1).await.unwrap();
            let st = rpc(
                &mut w,
                "study.status",
                &json!({"v":1,"op":"status","job":job_a}),
            )
            .await
            .unwrap();
            if st["data"]["state"] == "publishing" {
                break;
            }
            assert!(tokio::time::Instant::now() < deadline, "{st}");
            drop(w);
            tokio::time::sleep(Duration::from_millis(60)).await;
        }
        let src_model = paths()
            .v1
            .join(format!("tmp/{sid_a}/{rid_a}/out/model.ntop"));
        let ledger_a = paths().v1.join(format!("studies/_requests/{rid_a}.json"));
        let held_src = fs::OpenOptions::new()
            .read(true)
            .share_mode(0)
            .open(&src_model)
            .unwrap();
        let held_ledger = fs::OpenOptions::new()
            .read(true)
            .share_mode(3)
            .open(&ledger_a)
            .unwrap();
        let dest_a = ntop_save::destination(target_a.clone()).unwrap();
        let (drive_a, ()) = tokio::join!(
            tokio::time::timeout(
                Duration::from_secs(60),
                drive(&s, &lease_a, job_a.clone(), Some(dest_a))
            ),
            async move {
                tokio::time::sleep(Duration::from_millis(1200)).await;
                drop(held_src);
                drop(held_ledger);
            }
        );
        drive_a.unwrap().unwrap();
        release(&s, &lease_a);
        assert_eq!(fs::read_dir(&target_a).unwrap().count(), 0);
        {
            let mut w = s.current(g1).await.unwrap();
            assert_eq!(w.generation, g1);
            let st = rpc(
                &mut w,
                "study.status",
                &json!({"v":1,"op":"status","job":job_a}),
            )
            .await
            .unwrap();
            assert_eq!(st["data"]["state"], "failed", "{st}");
            assert_eq!(st["data"]["build_ack"]["outcome"], "aborted", "{st}");
            let info = rpc(
                &mut w,
                "study.ntop_recover",
                &json!({"v":1,"action":"inspect","request_id":rid_a}),
            )
            .await
            .unwrap();
            assert_eq!(info["data"]["pending"], true, "{info}");
            assert_eq!(info["data"]["code"], "download_pending", "{info}");
            drop(w);
            let fetch = nb::recovery_request(
                &info["data"],
                json!({"v":1,"action":"fetch","request_id":rid_a}),
            )
            .unwrap();
            let saved = notebook_run(&s, fetch, Some(&target_a2), "").await;
            assert_eq!(saved["state"], "completed", "{saved}");
        }
        assert_eq!(fs::read_dir(&target_a2).unwrap().count(), 1);
        assert_eq!(bridge_count(), 1);

        // --- Case B (V4-01-R6): ledger-only share=3 during live publish -> same gen single delivery ---
        let (rid_b, req_b) = make_build_req(&s, g1, &pick, &dir, &origin).await;
        let mut lease_b = Lease::new(g1, &req_b).unwrap();
        let acc_b = admit(&s, &mut lease_b, &req_b).await.unwrap();
        let job_b = acc_b["data"]["job"].clone();
        let deadline = tokio::time::Instant::now() + Duration::from_secs(30);
        loop {
            let mut w = s.current(g1).await.unwrap();
            let st = rpc(
                &mut w,
                "study.status",
                &json!({"v":1,"op":"status","job":job_b}),
            )
            .await
            .unwrap();
            if st["data"]["state"] == "publishing" {
                break;
            }
            assert!(tokio::time::Instant::now() < deadline, "{st}");
            drop(w);
            tokio::time::sleep(Duration::from_millis(60)).await;
        }
        let ledger_b = paths().v1.join(format!("studies/_requests/{rid_b}.json"));
        let held_b = fs::OpenOptions::new()
            .read(true)
            .share_mode(3)
            .open(&ledger_b)
            .unwrap();
        let dest_b = ntop_save::destination(target_b.clone()).unwrap();
        let (drive_b, ()) = tokio::join!(
            tokio::time::timeout(
                Duration::from_secs(60),
                drive(&s, &lease_b, job_b.clone(), Some(dest_b))
            ),
            async move {
                tokio::time::sleep(Duration::from_millis(1200)).await;
                drop(held_b);
            }
        );
        drive_b.unwrap().unwrap();
        release(&s, &lease_b);
        assert_eq!(fs::read_dir(&target_b).unwrap().count(), 1);
        {
            let mut w = s.current(g1).await.unwrap();
            assert_eq!(w.generation, g1);
            let st = rpc(
                &mut w,
                "study.status",
                &json!({"v":1,"op":"status","job":job_b}),
            )
            .await
            .unwrap();
            assert_eq!(st["data"]["state"], "completed", "{st}");
            assert_eq!(st["data"]["build_ack"]["outcome"], "published", "{st}");
        }
        assert_eq!(bridge_count(), 2);

        // --- Case C (V4-01-R6): cross-gen reconnect with valid pending=aborted & conflict hard-reject ---
        let (rid_c, req_c) = make_build_req(&s, g1, &pick, &dir, &origin).await;
        let mut lease_c = Lease::new(g1, &req_c).unwrap();
        let acc_c = admit(&s, &mut lease_c, &req_c).await.unwrap();
        let job_c = acc_c["data"]["job"].clone();
        let deadline = tokio::time::Instant::now() + Duration::from_secs(30);
        let pub_c = loop {
            let mut w = s.current(g1).await.unwrap();
            let st = rpc(
                &mut w,
                "study.status",
                &json!({"v":1,"op":"status","job":job_c}),
            )
            .await
            .unwrap();
            if st["data"]["state"] == "publishing" {
                break st["data"].clone();
            }
            assert!(tokio::time::Instant::now() < deadline, "{st}");
            drop(w);
            tokio::time::sleep(Duration::from_millis(60)).await;
        };
        let jdir_c = paths().v1.join(format!("studies/_exports/{rid_c}"));
        fs::create_dir_all(&jdir_c).unwrap();
        nb::test_set_pending_aborted(&s, lease_c.clone(), pub_c);
        s.current(g1).await.unwrap().confirm_exit().await.unwrap();
        s.worker.lock().await.take();

        // Conflicting evidence control: renaming.json present -> recover MUST fail closed.
        let conflict_file = jdir_c.join("renaming.json");
        fs::write(&conflict_file, b"[1,2,3]").unwrap();
        let mut next_bad = Worker::start(&s.watch).await.unwrap();
        assert!(recover(&s, &mut next_bad).await.is_err());
        next_bad.confirm_exit().await.unwrap();
        fs::remove_file(&conflict_file).unwrap();

        // Clean empty journal with matching pending=aborted -> preserves aborted & allows fetch!
        let mut next_c = Worker::start(&s.watch).await.unwrap();
        let g2 = next_c.generation;
        recover(&s, &mut next_c).await.unwrap();
        assert!(!s.exports.recover_lock().deferred_recovery);
        assert!(s.sweep.recover_lock().study.is_none());
        next_c.ntop.mock_profile(&dir, Some(origin.clone()));
        s.active_generation.store(g2, Ordering::Release);
        *s.worker.lock().await = Some(next_c);
        {
            let mut w = s.current(g2).await.unwrap();
            let info = rpc(
                &mut w,
                "study.ntop_recover",
                &json!({"v":1,"action":"inspect","request_id":rid_c}),
            )
            .await
            .unwrap();
            assert_eq!(info["data"]["pending"], true, "{info}");
            assert_eq!(info["data"]["code"], "download_pending", "{info}");
            assert_eq!(info["data"]["ack"]["outcome"], "aborted", "{info}");
            drop(w);
            let fetch = nb::recovery_request(
                &info["data"],
                json!({"v":1,"action":"fetch","request_id":rid_c}),
            )
            .unwrap();
            let saved = notebook_run(&s, fetch, Some(&target_c), "").await;
            assert_eq!(saved["state"], "completed", "{saved}");
        }
        assert_eq!(fs::read_dir(&target_c).unwrap().count(), 1);
        assert_eq!(bridge_count(), 3);

        // --- Case D (V4-12): regular 14-file export recovery with & without pending under share=3 ---
        for with_pending in [false, true] {
            let g_cur = s.active_generation.load(Ordering::Acquire);
            wait_detail(&s, g_cur, &pick).await;
            let preview = run(
                &s,
                g_cur,
                json!({"kind":"preview","source":{"kind":"candidate","pick":pick},
                    "sample":{"counts":[2,2,2],"route":"phase_v2","sampling":"boundaries"}}),
                None,
            )
            .await;
            let p = &preview["result"]["value"];
            let exp_rid = uuid().unwrap();
            let exp_req = json!({"v":1,"op":"submit","request_id":exp_rid,
                "task":{"kind":"export","plan_sha256":p["plan_sha256"],"preview_token":p["preview_token"],
                    "confirmed_warning_sha256":p["warning_sha256"]}});
            let mut lease_e = Lease::new(g_cur, &exp_req).unwrap();
            let acc_e = admit(&s, &mut lease_e, &exp_req).await.unwrap();
            let job_e = acc_e["data"]["job"].clone();
            let deadline = tokio::time::Instant::now() + Duration::from_secs(30);
            loop {
                let mut w = s.current(g_cur).await.unwrap();
                let st = rpc(
                    &mut w,
                    "study.status",
                    &json!({"v":1,"op":"status","job":job_e}),
                )
                .await
                .unwrap();
                if st["data"]["state"] == "publishing" {
                    break;
                }
                assert!(tokio::time::Instant::now() < deadline, "{st}");
                drop(w);
                tokio::time::sleep(Duration::from_millis(60)).await;
            }
            let ledger_e = paths().v1.join(format!("studies/_requests/{exp_rid}.json"));
            let held_e = if with_pending {
                let h = fs::OpenOptions::new()
                    .read(true)
                    .share_mode(3)
                    .open(&ledger_e)
                    .unwrap();
                let dest_e = ntop_save::destination(target_e2.clone()).unwrap();
                let dr = drive(&s, &lease_e, job_e.clone(), Some(dest_e)).await;
                assert!(dr.is_err());
                assert_eq!(fs::read_dir(&target_e2).unwrap().count(), 1);
                h
            } else {
                fs::OpenOptions::new()
                    .read(true)
                    .share_mode(3)
                    .open(&ledger_e)
                    .unwrap()
            };
            s.current(g_cur)
                .await
                .unwrap()
                .confirm_exit()
                .await
                .unwrap();
            s.worker.lock().await.take();

            let mut next_e = Worker::start(&s.watch).await.unwrap();
            let g_next = next_e.generation;
            // Must NOT kill Worker when export confirm hits study.io during recover!
            recover(&s, &mut next_e).await.unwrap();
            assert!(next_e.alive());
            assert!(s.exports.recover_lock().deferred_recovery);
            assert_eq!(s.sweep.recover_lock().study.as_ref(), Some(&lease_e));
            s.active_generation.store(g_next, Ordering::Release);
            *s.worker.lock().await = Some(next_e);

            // Survive > 4 deferred recovery polls while locked; admit stays busy.
            for _ in 0..5 {
                let mut w = s.current(g_next).await.unwrap();
                assert!(!try_complete_deferred_recovery(&s, &mut w).await.unwrap());
                assert!(w.alive());
            }
            let probe =
                json!({"v":1,"op":"submit","request_id":uuid().unwrap(),"task":{"kind":"quick"}});
            let mut probe_lease = Lease::new(g_next, &probe).unwrap();
            assert_eq!(
                admit(&s, &mut probe_lease, &probe).await.unwrap()["error"]["code"],
                "busy"
            );

            // Unlock: SAME generation verifies & confirms once, releases old lease, no duplicate folder.
            drop(held_e);
            {
                let mut w = s.current(g_next).await.unwrap();
                assert!(try_complete_deferred_recovery(&s, &mut w).await.unwrap());
                assert_eq!(w.generation, g_next);
                assert!(w.alive());
                assert!(!s.exports.recover_lock().deferred_recovery);
                assert!(s.sweep.recover_lock().study.is_none());
                let st = rpc(
                    &mut w,
                    "study.status",
                    &json!({"v":1,"op":"status","job":job_e}),
                )
                .await
                .unwrap();
                assert_eq!(st["data"]["settled"], true, "{st}");
                assert_eq!(
                    st["data"]["state"],
                    if with_pending { "completed" } else { "failed" },
                    "{st}"
                );
            }
            if with_pending {
                assert_eq!(fs::read_dir(&target_e2).unwrap().count(), 1);
            }
        }

        s.stop(Duration::from_secs(8)).await;
        server.stdin.take();
        assert!(server.wait().unwrap().success());
    }

    #[tokio::test]
    #[ignore = "requires the repository Python and native libraries"]
    async fn round7_pending_unknown_upgraded_to_published_lost_reply() {
        use crate::{
            ntop_build as nb,
            workspace::{paths, uuid},
        };
        use std::{
            fs,
            io::{BufRead, BufReader},
            os::windows::fs::OpenOptionsExt,
            process::{Command, Stdio},
        };

        let lab = paths().root.parent().unwrap();
        let dir = lab.join("ntop-fixture");
        let target1 = lab.join("r7-target-1");
        let target2 = lab.join("r7-target-2");
        let target3 = lab.join("r7-target-3");
        for d in [&dir, &target1, &target2, &target3] {
            fs::create_dir(d).unwrap();
        }
        let root = std::path::PathBuf::from(std::env::var_os("TM1_ROOT").unwrap());
        let mut server = Command::new(std::env::var_os("TM1_PYTHON").unwrap())
            .arg("-B")
            .arg(root.join("tests/python/worker/test_ntop_build.py"))
            .arg(&dir)
            .env(
                "PYTHONPATH",
                std::env::join_paths([root.clone(), root.join("src")]).unwrap(),
            )
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .unwrap();
        let mut origin = String::new();
        BufReader::new(server.stdout.take().unwrap())
            .read_line(&mut origin)
            .unwrap();
        let origin = origin.trim().to_string();
        assert!(origin.starts_with("http://127.0.0.1:"));

        let s = Session::default();
        let mut w = Worker::start(&s.watch).await.unwrap();
        let g0 = w.generation;
        let mut req: Value = serde_json::from_str(include_str!(
            "../../../tests/python/worker/fixtures/study_v1/continuous_hx_request.json"
        ))
        .unwrap();
        w.preview_revision(
            req["request"]["task"]["base"]["config"].clone(),
            false,
            1,
            false,
        )
        .await
        .unwrap();
        s.active_generation.store(g0, Ordering::Release);
        *s.worker.lock().await = Some(w);
        let snap = run(&s, g0, req["request"]["task"].take(), None).await;
        let pick = {
            let mut w = s.current(g0).await.unwrap();
            let view = rpc(
                &mut w,
                "study.open",
                &json!({"v":1,"op":"open","study_id":snap["study_id"],"revision":snap["revision"],"limit":2,"attempt_id":null,"cursor":null}),
            )
            .await
            .unwrap();
            let detail = rpc(
                &mut w,
                "study.detail",
                &json!({"v":1,"op":"detail","key":view["data"]["rows"]["items"][0]["key"]}),
            )
            .await
            .unwrap();
            detail["data"]["choices"][0]["pick"].clone()
        };

        let bridge_count = || {
            fs::read_dir(dir.join("bridge"))
                .unwrap()
                .flatten()
                .filter(|e| e.path().join("input.json").is_file())
                .count()
        };

        // Helper: trigger real post-rename unknown + ledger share=3 lock + Gen1 disconnect -> pending=unknown on Gen1.
        async fn stage_real_pending_unknown(
            s: &Session,
            pick: &Value,
            dir: &std::path::Path,
            origin: &str,
            target: &std::path::Path,
        ) -> (String, Value, Lease) {
            let g = s.active_generation.load(Ordering::Acquire);
            tokio::time::timeout(Duration::from_secs(15), async {
                loop {
                    let detail = rpc(
                        &mut s.current(g).await.unwrap(),
                        "study.detail",
                        &json!({"v":1,"op":"detail","key":pick["key"]}),
                    )
                    .await
                    .unwrap();
                    if detail["ok"] == true {
                        break;
                    }
                    assert_eq!(detail["error"]["code"], "not_ready", "{detail}");
                    tokio::time::sleep(Duration::from_millis(50)).await;
                }
            })
            .await
            .unwrap();
            let profile = s
                .current(g)
                .await
                .unwrap()
                .ntop
                .mock_profile(dir, Some(origin.into()));
            let preview = run(
                s,
                g,
                json!({"kind":"preview","source":{"kind":"candidate","pick":pick},
                    "sample":{"counts":[2,2,2],"route":"phase_v2","sampling":"boundaries"}}),
                None,
            )
            .await;
            let p = &preview["result"]["value"];
            let check = json!({"v":1,"request_id":uuid().unwrap(),"mode":"remote","profile_id":profile,
                "target":{"stage":"phase_ntop"},"preview_token":p["preview_token"],"plan_sha256":p["plan_sha256"]});
            let checked = notebook_run(s, nb::submit(check.clone(), "ntop_check"), None, "").await;
            assert_eq!(checked["state"], "completed", "{checked}");
            let ticket = &checked["result"]["value"];
            let rid = uuid().unwrap();
            let mut build_req = check;
            build_req["request_id"] = json!(rid);
            build_req["check_id"] = ticket["check_id"].clone();
            build_req["execution_sha256"] = ticket["execution_sha256"].clone();
            build_req["confirmed_warning_sha256"] = p["warning_sha256"].clone();
            build_req["confirmed_transfer_sha256"] = ticket["transfer_sha256"].clone();
            let submit_req = nb::submit(build_req, "ntop_build");
            let mut lease = Lease::new(g, &submit_req).unwrap();
            let acc = admit(s, &mut lease, &submit_req).await.unwrap();
            let job = acc["data"]["job"].clone();
            let deadline = tokio::time::Instant::now() + Duration::from_secs(30);
            loop {
                let mut w = s.current(g).await.unwrap();
                let st = rpc(
                    &mut w,
                    "study.status",
                    &json!({"v":1,"op":"status","job":job}),
                )
                .await
                .unwrap();
                if st["data"]["state"] == "publishing" {
                    break;
                }
                assert!(tokio::time::Instant::now() < deadline, "{st}");
                drop(w);
                tokio::time::sleep(Duration::from_millis(60)).await;
            }
            let ledger = paths().v1.join(format!("studies/_requests/{rid}.json"));
            let held = fs::OpenOptions::new()
                .read(true)
                .share_mode(3)
                .open(&ledger)
                .unwrap();
            let dest = ntop_save::destination(target.to_path_buf()).unwrap();
            *nb::FAULT.recover_lock() = "unknown";
            let (dr, ()) = tokio::join!(drive(s, &lease, job.clone(), Some(dest)), async {
                let wait_dl = tokio::time::Instant::now() + Duration::from_secs(20);
                while fs::read_dir(target).unwrap().count() == 0 {
                    assert!(tokio::time::Instant::now() < wait_dl);
                    tokio::time::sleep(Duration::from_millis(30)).await;
                }
                tokio::time::sleep(Duration::from_millis(250)).await;
                s.current(g).await.unwrap().confirm_exit().await.unwrap();
            });
            assert!(dr.is_err());
            s.worker.lock().await.take();
            drop(held);
            (rid, job, lease)
        }

        // Case 1: pending=unknown -> Gen2 upgrades to published + lost_ack -> Gen3 recovers cleanly!
        let (_rid1, job1, lease1) =
            stage_real_pending_unknown(&s, &pick, &dir, &origin, &target1).await;
        let first_acks = BUILD_ACK_CALLS.load(Ordering::SeqCst);
        *nb::FAULT.recover_lock() = "lost_ack";
        let mut w2 = Worker::start(&s.watch).await.unwrap();
        assert!(recover(&s, &mut w2).await.is_err());
        w2.confirm_exit().await.unwrap();
        assert_eq!(s.sweep.recover_lock().study.as_ref(), Some(&lease1));
        // Gen3 starts on the SAME Session: must immediately confirm published and clear pending & lease!
        let mut w3 = Worker::start(&s.watch).await.unwrap();
        let g3 = w3.generation;
        recover(&s, &mut w3).await.unwrap();
        assert!(!s.exports.recover_lock().deferred_recovery);
        assert!(s.sweep.recover_lock().study.is_none());
        let st1 = rpc(
            &mut w3,
            "study.status",
            &json!({"v":1,"op":"status","job":job1}),
        )
        .await
        .unwrap();
        assert_eq!(st1["data"]["state"], "completed", "{st1}");
        assert_eq!(st1["data"]["build_ack"]["outcome"], "published", "{st1}");
        assert_eq!(fs::read_dir(&target1).unwrap().count(), 1);
        assert_eq!(bridge_count(), 1);
        assert_eq!(fs::read(dir.join("post-count")).unwrap().len(), 1);
        assert_eq!(nb::COMMIT_CALLS.load(Ordering::SeqCst), 1);
        assert_eq!(BUILD_ACK_CALLS.load(Ordering::SeqCst), first_acks + 1);
        s.active_generation.store(g3, Ordering::Release);
        *s.worker.lock().await = Some(w3);

        // Case 2: pending=unknown -> Gen2 hits io FIRST, then unlock + lost_ack -> Gen3 recovers cleanly!
        let (rid2, job2, lease2) =
            stage_real_pending_unknown(&s, &pick, &dir, &origin, &target2).await;
        let ledger2 = paths().v1.join(format!("studies/_requests/{rid2}.json"));
        let held2 = fs::OpenOptions::new()
            .read(true)
            .share_mode(3)
            .open(&ledger2)
            .unwrap();
        let mut w4 = Worker::start(&s.watch).await.unwrap();
        let g4 = w4.generation;
        recover(&s, &mut w4).await.unwrap();
        assert!(w4.alive());
        assert!(s.exports.recover_lock().deferred_recovery);
        assert_eq!(s.sweep.recover_lock().study.as_ref(), Some(&lease2));
        s.active_generation.store(g4, Ordering::Release);
        *s.worker.lock().await = Some(w4);
        drop(held2);
        let second_acks = BUILD_ACK_CALLS.load(Ordering::SeqCst);
        // Now trigger lost_ack during deferred recovery completion on Gen4.
        *nb::FAULT.recover_lock() = "lost_ack";
        {
            let mut w = s.current(g4).await.unwrap();
            assert!(try_complete_deferred_recovery(&s, &mut w).await.is_err());
            w.confirm_exit().await.unwrap();
        }
        s.worker.lock().await.take();
        // Gen5 connects on the SAME Session: must immediately succeed!
        let mut w5 = Worker::start(&s.watch).await.unwrap();
        let g5 = w5.generation;
        recover(&s, &mut w5).await.unwrap();
        assert!(!s.exports.recover_lock().deferred_recovery);
        assert!(s.sweep.recover_lock().study.is_none());
        let st2 = rpc(
            &mut w5,
            "study.status",
            &json!({"v":1,"op":"status","job":job2}),
        )
        .await
        .unwrap();
        assert_eq!(st2["data"]["state"], "completed", "{st2}");
        assert_eq!(st2["data"]["build_ack"]["outcome"], "published", "{st2}");
        assert_eq!(fs::read_dir(&target2).unwrap().count(), 1);
        assert_eq!(bridge_count(), 2);
        assert_eq!(fs::read(dir.join("post-count")).unwrap().len(), 2);
        assert_eq!(nb::COMMIT_CALLS.load(Ordering::SeqCst), 2);
        assert_eq!(BUILD_ACK_CALLS.load(Ordering::SeqCst), second_acks + 1);
        s.active_generation.store(g5, Ordering::Release);
        *s.worker.lock().await = Some(w5);

        // Case 3 (negative tamper control): upgraded pending=published + io -> target tampered -> HARD REJECT!
        let (rid3, _job3, _lease3) =
            stage_real_pending_unknown(&s, &pick, &dir, &origin, &target3).await;
        let ledger3 = paths().v1.join(format!("studies/_requests/{rid3}.json"));
        let held3 = fs::OpenOptions::new()
            .read(true)
            .share_mode(3)
            .open(&ledger3)
            .unwrap();
        let mut w6 = Worker::start(&s.watch).await.unwrap();
        let g6 = w6.generation;
        recover(&s, &mut w6).await.unwrap();
        assert!(s.exports.recover_lock().deferred_recovery);
        s.active_generation.store(g6, Ordering::Release);
        *s.worker.lock().await = Some(w6);
        // Tamper the delivered model.ntop while ack is deferred.
        let delivered_dir = fs::read_dir(&target3)
            .unwrap()
            .next()
            .unwrap()
            .unwrap()
            .path();
        let model_path = delivered_dir.join("model.ntop");
        let backup = fs::read(&model_path).unwrap();
        fs::write(&model_path, b"tampered-bytes").unwrap();
        drop(held3);
        {
            let mut w = s.current(g6).await.unwrap();
            assert!(try_complete_deferred_recovery(&s, &mut w).await.is_err());
        }
        // Restore genuine model bytes -> recovery succeeds cleanly!
        fs::write(&model_path, &backup).unwrap();
        {
            let mut w = s.current(g6).await.unwrap();
            assert!(try_complete_deferred_recovery(&s, &mut w).await.unwrap());
            assert!(s.sweep.recover_lock().study.is_none());
        }
        assert_eq!(fs::read_dir(&target3).unwrap().count(), 1);
        assert_eq!(bridge_count(), 3);
        assert_eq!(fs::read(dir.join("post-count")).unwrap().len(), 3);
        assert_eq!(nb::COMMIT_CALLS.load(Ordering::SeqCst), 3);

        s.stop(Duration::from_secs(8)).await;
        server.stdin.take();
        assert!(server.wait().unwrap().success());
    }
}
