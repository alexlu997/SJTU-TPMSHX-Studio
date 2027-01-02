use crate::block::{token, Group, GroupLayout, Layout, Pinned};
use crate::mesh::MeshLayout;
use crate::RecoverLock;
use crate::{
    bench,
    tree::{Tree, Watch},
};
use std::sync::{
    atomic::{AtomicU32, Ordering},
    Arc, Mutex, OnceLock,
};
use std::time::Instant;
pub const OFFLINE: &str = "计算服务已断开，请重新连接。";
static GENERATION: AtomicU32 = AtomicU32::new(1);
use crate::workspace::{paths, uuid};
use serde::Deserialize;
use serde_json::{json, Value};
use std::path::Path;
use std::{collections::HashMap, fs, path::PathBuf, process::Stdio, time::Duration};
use tokio::{
    process::{Child, Command},
    time::timeout,
};

pub type Reply<T> = Result<T, String>;
mod compute;
mod transfer;
mod transport;
use crate::harness::sweep::{Mutation, Owner, OwnerPhase, SweepLease};
use compute::{job_runtime, FrozenCompute};
use transfer::Checked;
pub use transfer::{consume_block, BlockKind};
use transport::{Phase, RpcTransport};
const PROTOCOL: &str = "tm1.protocol/1";
const MAX_FRAME: usize = 16 * 1024 * 1024;
const LIB: &str = "native/lib/windows-x64";

pub(crate) fn study_read_method(op: &Value) -> Option<&'static str> {
    Some(match op.as_str()? {
        "caps" => "study.caps",
        "list" => "study.list",
        "open" => "study.open",
        "detail" => "study.detail",
        "trace" => "study.trace",
        "open_design" => "study.open_design",
        _ => return None,
    })
}

fn io_error(e: std::io::Error) -> String {
    format!("本机计算服务：{e}")
}
pub fn home() -> PathBuf {
    #[cfg(feature = "portable")]
    {
        std::env::current_exe()
            .unwrap()
            .parent()
            .unwrap()
            .to_owned()
    }
    #[cfg(not(feature = "portable"))]
    {
        Path::new(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .to_owned()
    }
}
fn root() -> PathBuf {
    if cfg!(feature = "portable") {
        home().join("engine")
    } else {
        std::env::var_os("TM1_ROOT")
            .map(PathBuf::from)
            .unwrap_or_else(|| home().parent().unwrap().to_owned())
    }
}
fn libraries() -> PathBuf {
    #[cfg(feature = "portable")]
    {
        root().join(LIB)
    }
    #[cfg(not(feature = "portable"))]
    {
        std::env::var_os("TM1_NATIVE_DIR")
            .map(PathBuf::from)
            .unwrap_or_else(|| root().join(LIB))
    }
}
fn python(temp: &Path) -> Reply<Command> {
    #[cfg(not(feature = "portable"))]
    let program = if let Some(path) = std::env::var_os("TM1_PYTHON") {
        path
    } else {
        let path = fs::read_to_string(root().join(".venv-path")).map_err(io_error)?;
        std::ffi::OsString::from(path.lines().next().ok_or("未配置计算环境")?.trim())
    };
    #[cfg(feature = "portable")]
    let program = root().join("python/python.exe").into_os_string();
    python_command(program.as_os_str(), temp)
}
fn python_command(program: &std::ffi::OsStr, temp: &Path) -> Reply<Command> {
    let mut cmd = Command::new(program);
    // The job child inherits this environment. Pass no host credentials or proxy settings.
    cmd.env_clear();
    for name in [
        "SystemRoot",
        "WINDIR",
        "SystemDrive",
        "ComSpec",
        "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE",
        "ProgramData",
        "ProgramFiles",
        "ProgramFiles(x86)",
        "LOCALAPPDATA",
        "APPDATA",
        "USERPROFILE",
    ] {
        if let Some(value) = std::env::var_os(name) {
            cmd.env(name, value);
        }
    }
    if let Some(win) = std::env::var_os("SystemRoot") {
        cmd.env("PATH", PathBuf::from(win).join("System32"));
    }
    cmd.current_dir(root())
        .arg("-B")
        .creation_flags(0x08000000)
        .env(
            "PYTHONPATH",
            std::env::join_paths([root(), root().join("src")]).map_err(|e| e.to_string())?,
        )
        .env("PYTHONUTF8", "1")
        .env("PYTHONDONTWRITEBYTECODE", "1")
        // Limit the protocol process only. The Worker restores the child policy.
        .env("OPENBLAS_NUM_THREADS", "1")
        .env("MKL_NUM_THREADS", "1")
        .env("OMP_NUM_THREADS", "1")
        .env("HDF5_PLUGIN_PATH", "")
        .env("TEMP", temp)
        .env("TMP", temp)
        .env(
            "TPMSHX_NATIVE_SOLVER_EXTENSION",
            libraries().join("_tm1_solver.pyd"),
        );
    for name in ["geometry", "result", "preparation"] {
        cmd.env(
            format!("TPMSHX_{}_EXTENSION", name.to_uppercase()),
            libraries().join(format!("_tm1_{name}.pyd")),
        );
    }
    #[cfg(not(feature = "portable"))]
    if let Some(path) = std::env::var_os("TPMSHX_GEOMETRY_EXTENSION") {
        cmd.env("TPMSHX_GEOMETRY_EXTENSION", path);
    }
    Ok(cmd)
}

fn templates() -> Vec<Value> {
    serde_json::from_str(include_str!("../../fixtures/templates.json"))
        .expect("checked case templates")
}

#[cfg(test)]
pub fn fixture(id: &str) -> Value {
    templates().into_iter().find(|t| t["id"] == id).unwrap()["config"].take()
}

fn real_gas(config: &Value) -> bool {
    ["fluid_A", "fluid_B"]
        .iter()
        .any(|side| matches!(config[*side]["type"].as_str(), Some("sco2" | "co2")))
}

// Keep the native stage, field and causes when a state falls outside its model.
fn diagnostic(data: &Value, running: bool) -> String {
    let stage = if running {
        "求解期间"
    } else {
        "请求校验"
    };
    let code = data["code"].as_str().unwrap_or("internal.error");
    let details = &data["details"];
    let raw = data["message"].as_str().unwrap_or_default();
    let lower = raw.to_ascii_lowercase();
    let reason = if lower.contains("single-phase")
        || lower.contains("two-phase")
        || lower.contains("saturation")
    {
        "CO₂ 需要稳定单相，不能使用饱和、两相或临界点状态"
    } else if lower.contains("triple-point") {
        "CO₂ 温度不高于三相点，请核对入口温度和绝压"
    } else if lower.contains("sco2") && lower.contains("pressure") {
        "sCO₂ 绝压超出物性范围（7.9–16 MPa）"
    } else if lower.contains("sco2") && lower.contains("temperature") {
        "sCO₂ 温度超出物性范围（280–700 K）"
    } else if details["field"] == "geometry.Lz_m" {
        "请填写正的物理深度，质量流量换算和三维算例需要此值"
    } else if lower.contains("extrapolation") || lower.contains("geometry must lie") {
        "请检查所选模型的胞元尺寸和壁厚范围"
    } else if lower.contains("eos") || lower.contains("heos") || lower.contains("envelope") {
        "物性状态或焓计算超出模型范围"
    } else if running {
        "计算未完成，请检查求解记录"
    } else {
        "请检查算例参数与入口工况"
    };
    let mut tags = vec![code.to_owned()];
    for (key, label) in [("stage", "阶段"), ("side", "流体"), ("field", "字段")] {
        if let Some(v) = details[key].as_str() {
            tags.push(format!("{label} {v}"));
        }
    }
    if let Some(bounds) = details["bounds"].as_array() {
        let values = bounds
            .iter()
            .map(Value::to_string)
            .collect::<Vec<_>>()
            .join("–");
        let unit = if details["field"]
            .as_str()
            .is_some_and(|k| k.ends_with("_Pa"))
        {
            " Pa"
        } else {
            ""
        };
        tags.push(format!("范围 {values}{unit}"));
    }
    let mut text = format!("{stage} · {reason}（{}）", tags.join(" · "));
    if !raw.is_empty() {
        text.push_str(&format!(" {raw}"));
    }
    if let Some(causes) = details["causes"].as_array() {
        for cause in causes {
            let label = cause["code"].as_str().unwrap_or("原因");
            let why = cause["message"].as_str().unwrap_or_default();
            let side = cause["details"]["side"].as_str().unwrap_or_default();
            text.push_str(&format!(" 原因 {label} {side}"));
            if !why.is_empty() && !raw.contains(why) {
                text.push_str(&format!(" {why}"));
            }
        }
    }
    text
}

#[derive(Deserialize)]
#[serde(tag = "source", rename_all = "lowercase", deny_unknown_fields)]
pub enum MeshRequest {
    Study {
        study_token: String,
        pick: Value,
        config_sha256: String,
    },
    Config {
        config: Value,
    },
    Result {
        job_id: String,
        result_id: String,
        field: String,
    },
}

fn check_errors(report: &Value, label: &str) -> Reply<()> {
    if let Some(error) = report["errors"].as_array().ok_or("校验响应无效")?.first() {
        let detail = error["message"].as_str().unwrap_or_default();
        return Err(format!("{label}。{detail}"));
    }
    Ok(())
}

fn inlets(config: &Value) -> Reply<[f64; 2]> {
    let read = |side: &str| {
        config[side]["T_in_K"]
            .as_f64()
            .filter(|t| t.is_finite() && *t > 0.)
            .ok_or("入口温度无效")
    };
    Ok([read("fluid_A")?, read("fluid_B")?])
}

fn guid(value: &str) -> bool {
    value.len() == 36
        && value.as_bytes().iter().enumerate().all(|(i, c)| {
            if matches!(i, 8 | 13 | 18 | 23) {
                *c == b'-'
            } else {
                c.is_ascii_digit() || (b'a'..=b'f').contains(c)
            }
        })
}
fn history_key(id: &str, version: u64) -> Reply<Value> {
    if !guid(id) || version == 0 {
        return Err("历史记录标识无效".into());
    }
    Ok(json!({"job_id":id,"row_version":version}))
}
fn mesh_limit_message(details: &Value) -> String {
    let reason = if details["limit_sample_points"].is_u64() || details["sample_points"].is_u64() {
        " · sampling"
    } else if ["max_vertices", "max_triangles", "limit_bytes"]
        .iter()
        .any(|k| details[*k].is_u64())
    {
        " · geometry"
    } else {
        ""
    };
    format!("晶格网格超过上限，请降低精细度（mesh.too_large{reason}）")
}

fn history_ids(mut ids: Vec<String>) -> Reply<Vec<String>> {
    if ids.len() > 64 || !ids.iter().all(|id| guid(id)) {
        return Err("历史记录标识无效或超过单批上限 64 项".into());
    }
    ids.sort_unstable();
    ids.dedup();
    Ok(ids)
}

fn public_entries(mut rows: Value, ids: &[String]) -> Reply<Value> {
    for (id, row) in rows.as_object_mut().ok_or("历史摘要无效")? {
        if !ids.contains(id)
            || row["job_id"] != *id
            || !guid(row["root_job_id"].as_str().unwrap_or(""))
            || !row["row_version"].as_u64().is_some_and(|v| v > 0)
            || !row["attempt_no"].as_u64().is_some_and(|n| n > 0)
            || !row["hidden"].is_boolean()
        {
            return Err("历史记录身份不匹配".into());
        }
        public_row(row)?;
    }
    Ok(rows)
}
// Keep this display rule in sync with worker/nu_policy.py. Never change the archived gates.
fn nu_only_applicability(q: &Value, converged: bool) -> bool {
    let design = &q["design"];
    let req = &design["requirements"];
    let app = &q["applicability"];
    if !converged
        || design["status"] != "rejected"
        || req["physical"] != true
        || req["applicability"] != false
        || req
            .as_object()
            .is_none_or(|obj| obj.iter().any(|(k, v)| k != "applicability" && v != true))
        || design["reasons"]
            .as_array()
            .is_none_or(|r| r.is_empty() || r.iter().any(|k| k != "applicability"))
        || !app["missing"].as_array().is_some_and(Vec::is_empty)
        || app.get("status").is_some_and(|s| s != "failed")
        || app.get("passed").is_some_and(|v| v != false)
    {
        return false;
    }
    let Some(checks) = app["checks"].as_array() else {
        return false;
    };
    let mut failed = false;
    for row in checks {
        let Some(source) = row["source"][0].as_str() else {
            return false;
        };
        if row.as_object().is_none_or(|o| {
            o.iter()
                .any(|(k, v)| k.contains("nonfinite") && v.as_u64() != Some(0))
        }) {
            return false;
        }
        let nu = matches!(source, "nu" | "nu_raw");
        match (row["passed"].as_bool(), row["status"].as_str()) {
            (Some(true), Some("within_original")) => {}
            (Some(true), Some("within_margin")) if nu => {}
            (Some(false), Some("outside_limit")) if nu => failed = true,
            _ => return false,
        }
    }
    failed
}

#[test]
fn only_finite_nu_range_can_change_the_display() {
    let q = json!({"design":{"status":"rejected","requirements":{"physical":true,"applicability":false},"reasons":["applicability"]},
        "applicability":{"missing":[],"checks":[
            {"source":["nu_raw"],"status":"outside_limit","passed":false,"nonfinite":0},
            {"source":["nu"],"status":"outside_limit","passed":false},
            {"source":["property"],"status":"within_original","passed":true}]}});
    assert!(nu_only_applicability(&q, true));
    assert!(!nu_only_applicability(&q, false));
    for (path, value) in [
        ("/design/requirements/physical", json!(false)),
        ("/design/reasons", json!(["applicability", "model_scope"])),
        ("/design/reasons", json!([])),
        ("/design/status", json!("unverified")),
        ("/applicability/missing", json!(["physical"])),
        ("/applicability/checks", json!([])),
        ("/applicability/checks/0/nonfinite", json!(1)),
        ("/applicability/checks/1/status", json!("invalid")),
        ("/applicability/checks/1/status", json!("nonfinite")),
        ("/applicability/checks/1/source", json!(["f"])),
        ("/applicability/checks/1/source", json!(["property"])),
        ("/applicability/checks/2/status", json!("within_margin")),
    ] {
        let mut mixed = q.clone();
        *mixed.pointer_mut(path).unwrap() = value;
        assert!(!nu_only_applicability(&mixed, true), "{path}");
    }
}

fn public_row(row: &mut Value) -> Reply<()> {
    let fields = row.as_object_mut().ok_or("历史摘要无效")?;
    if let Some(status) = fields.get("check_status") {
        if !matches!(status.as_str(), Some("ok" | "verifying")) {
            return Err("历史核验状态无效".into());
        }
    }
    fields.retain(|k, _| {
        matches!(
            k.as_str(),
            "number"
                | "root_job_id"
                | "job_id"
                | "created_utc"
                | "label"
                | "source_kind"
                | "dimension"
                | "topology"
                | "fluid_A"
                | "fluid_B"
                | "actual_shape"
                | "Q"
                | "converged"
                | "eligibility"
                | "nu_only_applicability"
                | "inlet_summary"
                | "physics_label"
                | "legacy_co2"
                | "calibration_summary"
                | "read_only"
                | "state"
                | "check_status"
                | "hidden"
                | "row_version"
                | "same_build"
                | "attempt_no"
        )
    });
    if !row["inlet_summary"].is_null() {
        let v = &row["inlet_summary"];
        if v.as_object().map(|o| o.len()) != Some(2)
            || !["A", "B"].iter().all(|&side| {
                let r = &v[side];
                r.as_object().map(|o| o.len()) == Some(4)
                    && ["T_in_K", "u_mps"]
                        .iter()
                        .all(|&k| r[k].as_f64().is_some_and(|n| n.is_finite() && n > 0.))
                    && ((r["control"] == "velocity" && r["mass_flow_kg_s"].is_null())
                        || (r["control"] == "mass"
                            && r["mass_flow_kg_s"].as_f64().is_some_and(|n| n > 0.)))
            })
        {
            row["inlet_summary"] = Value::Null
        }
    }
    if row["label"]
        .as_str()
        .is_some_and(|s| s.contains(['\\', '/', ':']))
    {
        row["label"] = json!("本机算例");
    }
    Ok(())
}
fn archive_path(saved: &Value) -> Reply<PathBuf> {
    let sid = saved["session_id"].as_str().ok_or("运行会话标识无效")?;
    let (session, pid) = sid.rsplit_once('-').ok_or("运行会话标识无效")?;
    let request = saved["request_id"].as_str().ok_or("运行请求标识无效")?;
    if !guid(session)
        || !guid(request)
        || !pid.bytes().all(|b| b.is_ascii_digit())
        || pid.parse::<u32>().unwrap_or(0) == 0
    {
        return Err("运行目录归属无效".into());
    }
    Ok(paths()
        .v1
        .join("runs")
        .join(sid)
        .join(format!("run-{request}")))
}
fn checked_output(path: &Path) -> Reply<Vec<Pinned>> {
    let invalid = "历史结果目录缺失或为非法链接";
    if !path.starts_with(paths().v1.join("runs")) {
        return Err(invalid.into());
    }
    let pins = crate::workspace::pin_chain(path).map_err(|_| invalid)?;
    if pins.last().ok_or(invalid)?.absolute_name()? != path {
        return Err(invalid.into());
    }
    Ok(pins)
}
fn read_metrics(folder: &Pinned) -> Reply<Value> {
    let bytes = folder
        .read_bounded("metrics.json")
        .map_err(|_| "指标文件缺失、过大或为非法链接（metrics.json）")?;
    serde_json::from_slice(&bytes).map_err(|_| "指标文件无效（metrics.json）".into())
}

// JSON.stringify emits integral floats as integers. Preserve every key and value.
fn same_case(a: &Value, b: &Value) -> bool {
    match (a, b) {
        (Value::Number(x), Value::Number(y)) if x.is_f64() || y.is_f64() => {
            x.as_f64() == y.as_f64()
        }
        (Value::Array(x), Value::Array(y)) => {
            x.len() == y.len() && x.iter().zip(y).all(|(x, y)| same_case(x, y))
        }
        (Value::Object(x), Value::Object(y)) => {
            x.len() == y.len()
                && x.iter()
                    .all(|(k, v)| y.get(k).is_some_and(|o| same_case(v, o)))
        }
        _ => a == b,
    }
}

// The registry key is the job ID. Only the current Worker can populate it.
#[derive(Clone)]
struct CompletedRun {
    inlets_k: [f64; 2],
    output_dir: PathBuf,
    converged: bool,
    result_id: Option<String>,
    archived: bool,
    legacy: bool,
    order: u64,
}

enum ResumeOrigin {
    Archive,
    Draft {
        parent: Value,
        out: PathBuf,
        child: String,
    },
}

fn decode(method: &str, mut reply: Value) -> Reply<Value> {
    if let Some(error) = reply.get("error") {
        if method.starts_with("study.")
            && !matches!(
                method,
                "study.export_field_block"
                    | "study.export_field_group"
                    | "study.cached_quality"
                    | "study.export_paraview"
            )
        {
            let business = &error["data"]["details"]["study"];
            if business.is_object() {
                return Ok(json!({"study_error":business}));
            }
            if error["data"]["code"] == "block.busy" {
                return Ok(json!({"study_error":crate::study::error("busy")}));
            }
            return Ok(json!({"study_error":crate::study::error("invalid")}));
        }
        let code = error["data"]["code"].as_str().unwrap_or("internal.error");
        if matches!(
            method,
            "case.normalize_config"
                | "case.suggest_grid_from_config"
                | "case.resolve_inlet_flow"
                | "case.preflight"
                | "case.preview_grid"
        ) {
            return Err(diagnostic(&error["data"], false));
        }
        let detail = error["data"]["message"].as_str().unwrap_or("");
        let msg = match code {
            "history.not_found" => "本机没有这条历史记录",
            "history.missing" => "归档文件或目录缺失",
            "history.path_invalid" => "归档路径包含非法链接或无法访问",
            "history.corrupt" => "历史索引损坏，请从本机记录重建",
            "history.visibility_io" => "无法保存隐藏状态，原记录未改变",
            "history.visibility_corrupt" => "隐藏状态文件异常，已停止重建",
            "job.not_found" => "结果授权已失效，请重新打开历史",
            "result.not_ready" => "此记录没有已完成的结果",
            "input.invalid" => "请检查结构参数、网格数量和入口工况",
            "block.too_large" => "场数据超过 64 MiB，请减小网格",
            "result.invalid" => "结果数据无效",
            "result.identity_mismatch" => "结果与指标不匹配",
            "history.resume_rejected" => detail,
            "history.conflict" => "任务状态已改变，请重新核对",
            "history.cpu_unavailable" => "当前可用线程不足，请检查计算设置或原任务线程数",
            "thread.stale" => "报告已变更，请刷新后重试",
            "thread.newer" => "报告来自更高版本，请升级后打开",
            "thread.unavailable" => "无法访问报告日志",
            "thread.corrupt" | "thread.truncated" => "报告日志损坏或不完整，原件已保留",
            "history.invalid" => "历史记录无效，请检查保存的文件",
            "block.io" => "交换文件读写失败",
            "block.busy" => "交换空间不足，请稍后重试",
            "geometry.not_3d" => "二维算例没有三维晶格",
            "geometry.unsupported_zone" => "仅支持连续控制场",
            "paraview.nonuniform_grid" => "网格间距不均匀，请改用 .vtr",
            "paraview.empty_phase" => "所选相没有可导出的三角面",
            "paraview.too_large" => "文件超过 2 GiB，请减少导出字段",
            "paraview.disk_full" => "暂存空间不足，请至少保留 1 GiB 可用空间",
            "paraview.cancelled" => "已取消 ParaView 导出",
            "paraview.io" => "导出失败，请检查物理场和磁盘空间",
            "mesh.cancelled" => "晶格预览已取消",
            "mesh.empty_phase" => "所选相为空，未生成网格",
            "paraview.not_3d" => "二维结果没有三角面，请选 .vtr 或 .vti",
            "paraview.invalid_mesh" => "所选晶格的三角面无效",
            "paraview.invalid_field" | "paraview.invalid_grid" => "结果网格或物理场无效",
            "paraview.invalid_options" => "请检查格式与物理场选择",
            "study.stale_source" | "study.evidence_invalid" => "研究构型已失效，请重新载入",
            "geometry.invalid" => "请核查拓扑、胞元和壁厚，壁厚须小于半个胞元",
            "mesh.too_large" => return Err(mesh_limit_message(&error["data"]["details"])),
            _ => "计算服务未能完成请求",
        };
        if let Some(role) = [
            "results.h5",
            "metrics.json",
            "run.json",
            "history.json",
            "source_result_id",
            "case_id",
            "result_id",
        ]
        .into_iter()
        .find(|name| detail.contains(name))
        {
            return Err(format!("{msg}（{role} · {code}）"));
        }
        if let Some(field) = error["data"]["details"]["field"].as_str() {
            return Err(format!("{msg}（{code} · {field}）"));
        }
        return Err(format!("{msg}（{code}）"));
    }
    let mut value = reply
        .get_mut("result")
        .map(Value::take)
        .ok_or("计算服务未返回结果")?;
    if matches!(
        method,
        "study.export_field_block" | "study.export_field_group"
    ) {
        // A2 reserves top-level resource IDs before it delivers a reply to its caller.
        if value.get("resource_id").is_some() {
            return Err("研究场封装无效".into());
        }
        if let Some(id) = value["descriptor"].get("resource_id").cloned() {
            value["resource_id"] = id;
        }
    }
    Ok(value)
}

#[derive(Default)]
struct Previews {
    tickets: [u64; 2],
    values: [Option<(u32, Value)>; 2],
}

type Gate = Arc<Mutex<SweepLease>>;

struct JobState {
    resume_origin: Option<ResumeOrigin>,
    resume_terminal: Option<Value>,
    inlets_k: Option<[f64; 2]>,
    job: Value,
    job_updated: Instant,
    report: Value,
    out: PathBuf,
    sequence: u64,
    completed: HashMap<String, Arc<CompletedRun>>,
    opens: HashMap<String, u64>,
    warnings: std::collections::HashSet<u64>,
    sample_revision: u64,
    early: std::collections::VecDeque<Value>,
    studies: std::collections::VecDeque<Value>,
    read_tickets: std::collections::VecDeque<Value>,
    owner: Option<(Gate, Owner)>,
    profiles: Arc<Mutex<crate::ntop_config::Profiles>>,
}

struct Opening {
    state: Arc<Mutex<JobState>>,
    job: String,
    epoch: u64,
}
impl Drop for Opening {
    fn drop(&mut self) {
        let mut state = self.state.recover_lock();
        if state.opens.get(&self.job) == Some(&self.epoch) {
            state.opens.remove(&self.job);
        }
    }
}

impl Default for JobState {
    fn default() -> Self {
        Self {
            resume_origin: None,
            resume_terminal: None,
            inlets_k: None,
            job: Value::Null,
            job_updated: Instant::now(),
            report: Value::Null,
            out: PathBuf::new(),
            sequence: 0,
            completed: Default::default(),
            opens: Default::default(),
            warnings: Default::default(),
            sample_revision: 0,
            early: Default::default(),
            studies: Default::default(),
            read_tickets: Default::default(),
            owner: None,
            profiles: Default::default(),
        }
    }
}

// Only the native dialog edits profiles. Move them out during discovery so no lock spans disk I/O.
#[derive(Default)]
pub struct Profiles {
    shared: Arc<Mutex<crate::ntop_config::Profiles>>,
    editing: OnceLock<crate::ntop_config::Profiles>,
}
impl Clone for Profiles {
    fn clone(&self) -> Self {
        Self {
            shared: self.shared.clone(),
            editing: OnceLock::new(),
        }
    }
}
impl std::ops::Deref for Profiles {
    type Target = crate::ntop_config::Profiles;
    fn deref(&self) -> &Self::Target {
        self.editing
            .get_or_init(|| std::mem::take(&mut *self.shared.recover_lock()))
    }
}
impl std::ops::DerefMut for Profiles {
    fn deref_mut(&mut self) -> &mut Self::Target {
        let _ = std::ops::Deref::deref(self);
        self.editing.get_mut().unwrap()
    }
}
impl Drop for Profiles {
    fn drop(&mut self) {
        if let Some(p) = self.editing.take() {
            *self.shared.recover_lock() = p;
        }
    }
}
#[cfg(test)]
impl Profiles {
    pub fn mock_profile(&mut self, dir: &Path, origin: Option<String>) -> String {
        self.shared.recover_lock().mock_profile(dir, origin)
    }
    pub fn expire_test_token(&mut self) {
        self.shared.recover_lock().expire_test_token()
    }
    pub fn test_summary(&self, local: bool) -> Value {
        self.shared.recover_lock().test_summary(local)
    }
}

#[derive(Clone)]
pub struct Worker {
    child: Arc<Mutex<Child>>,
    tree: Arc<Tree>,
    pub generation: u32,
    deadline: Duration,
    replay: Arc<Mutex<Option<Value>>>,
    session: PathBuf,
    pub hello: Value,
    pub study_ops: Vec<String>,
    pub ntop: Profiles,
    pub cases: Vec<Value>,
    previews: Arc<Mutex<Previews>>,
    state: Arc<Mutex<JobState>>,
    _root: Arc<Pinned>,
    exchange: Arc<Mutex<Option<Arc<Pinned>>>>,
    readers: Arc<transfer::ReaderGate>,
    handles: Arc<Mutex<transfer::Handles>>,
    transport: RpcTransport,
    pub(crate) gate: Option<Gate>,
    pub(crate) ticket: Option<Owner>,
    view: Option<String>,
    report: Value,
}

pub const RUNNING_CLOSE: &str =
    "正在计算。关闭将停止本次计算。需要稍后继续时，请先暂停并等待检查点保存。";
const PAUSED_CLOSE: &str = "已保存暂停点。关闭后可在相同构建的运行历史中继续，原文件必须保留。";

fn next_generation(counter: &AtomicU32) -> Reply<u32> {
    let mut current = counter.load(Ordering::Relaxed);
    loop {
        let next = current
            .checked_add(1)
            .ok_or("会话代号已耗尽，请重启工作台")?;
        match counter.compare_exchange_weak(current, next, Ordering::Relaxed, Ordering::Relaxed) {
            Ok(_) => return Ok(current),
            Err(actual) => current = actual,
        }
    }
}

impl Worker {
    pub async fn start(watch: &Watch) -> Reply<Self> {
        Self::launch(watch, "main.py").await
    }
    #[cfg(test)]
    pub(crate) async fn start_probe(watch: &Watch) -> Reply<(Self, PathBuf)> {
        let worker = Self::launch(watch, "tests/python/worker/transport_probe.py").await?;
        let directory = worker.session.clone();
        Ok((worker, directory))
    }
    async fn launch(watch: &Watch, script: &str) -> Reply<Self> {
        let id = uuid()?;
        let sid = format!("{id}-{}", std::process::id());
        let session = paths().v1.join("runs").join(&sid);
        let temp = paths().v1.join("tmp").join(&id);
        let tables = session.join("tables");
        for folder in [&session, &temp, &tables] {
            fs::create_dir(folder).map_err(io_error)?;
        }
        let log = fs::File::create_new(session.join("startup.log")).map_err(io_error)?;
        let base = paths().v1.join("exchange");
        let pinned = Pinned::new(base.clone())?;
        pinned.reclaim();
        crate::save::reclaim_stream_intents();
        let replay = bench::import(&session)?;
        let mut cmd = python(&temp)?;
        #[cfg(test)]
        if let Some(dir) = crate::ntop_config::fixture_dir() {
            cmd.env(
                "PYTHONPATH",
                std::env::join_paths([dir, root(), root().join("src")]).map_err(|_| OFFLINE)?,
            );
        }
        cmd.args([
            script,
            "worker",
            "--desktop-physics",
            "hx-v1",
            "--desktop-workspace",
        ])
        .arg(&paths().root)
        .arg("--desktop-session")
        .arg(&sid);
        #[cfg(feature = "portable")]
        let commit = match fs::read_to_string(home().join("engine-commit.txt")) {
            Ok(value) => value,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => String::new(),
            Err(e) => return Err(io_error(e)),
        };
        #[cfg(not(feature = "portable"))]
        let commit = std::env::var("TM1_SOURCE_REVISION").unwrap_or_default();
        if !commit.trim().is_empty() {
            cmd.arg("--desktop-engine-commit").arg(commit.trim());
        }
        let child = cmd
            .kill_on_drop(true)
            .env("TM1_FIELD_EXCHANGE_ROOT", base)
            .arg("--job-store")
            .arg(session.join("jobs"))
            .arg("--native-library")
            .arg(libraries().join("_tm1_solver.pyd"))
            .arg("--native-table-directory")
            .arg(tables)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(log)
            .spawn()
            .map_err(io_error)?;
        let mut service = Self::attach(child, watch, session, pinned)?;
        *service.replay.recover_lock() = replay;
        let hello_start = Instant::now();
        let hello = service
            .rpc(
                "protocol.hello",
                json!({"client":"desktop-poc", "protocols":[PROTOCOL]}),
            )
            .await?;
        bench::mark("helloRpc", hello_start);
        let operations = hello["operations"]
            .as_array()
            .ok_or("计算服务缺少操作清单")?;
        if hello["protocol"] != PROTOCOL
            || hello["desktop_physics"] != "hx-v1"
            || hello["phase_v2"] != true
            || !hello["build_fingerprint"]["resources_sha256"]
                .as_str()
                .is_some_and(crate::study::hash)
            || operations.contains(&json!("job.submit"))
            || [
                "history.submit",
                "history.compute_settings",
                "history.list",
                "history.batch",
                "history.thread_open",
                "history.lookup",
                "history.open",
                "history.report_facts",
                "history.parameters",
                "history.set_hidden",
                "history.resume_check",
                "history.rebuild",
                "case.preview_grid",
                "geometry.export_study_mesh",
                "geometry.export_lattice_mesh",
                "result.export_surface_mesh",
                "result.export_field_block",
                "result.export_field_group",
                "result.release_block",
                "case.normalize_config",
                "case.suggest_grid_from_config",
                "case.resolve_inlet_flow",
                "case.preflight",
            ]
            .iter()
            .any(|op| !operations.contains(&json!(op)))
        {
            return Err("计算协议不匹配".into());
        }
        service.study_ops = operations
            .iter()
            .filter_map(Value::as_str)
            .filter(|name| name.starts_with("study."))
            .map(str::to_owned)
            .collect();
        *service.exchange.recover_lock() = Some(Arc::new(
            service._root.session(
                hello["field_exchange_session"]
                    .as_str()
                    .ok_or("缺少交换会话")?,
            )?,
        ));
        service.hello = json!({"protocol":PROTOCOL,"desktop_physics":"hx-v1","phase_v2":true,"features":hello["features"],"operations":hello["operations"],"resources_sha256":hello["build_fingerprint"]["resources_sha256"],"package_version":hello["package_version"],"native_libraries":hello["native_libraries"]});
        let start = Instant::now();
        for mut template in templates() {
            template["config"] = service.normalize(template["config"].take(), true).await?;
            service.cases.push(template);
        }
        bench::mark("presetGrids", start);
        service.transport.advance(Phase::Recovering);
        Ok(service)
    }
    fn attach(mut child: Child, watch: &Watch, session: PathBuf, pinned: Pinned) -> Reply<Self> {
        let generation = next_generation(&GENERATION)?;
        let tree = watch
            .bind_generation(generation, &child)
            .map_err(io_error)?;
        let state = Arc::new(Mutex::new(JobState::default()));
        let handles = Arc::new(Mutex::new(transfer::Handles::new(generation)));
        let transport = RpcTransport::new(
            generation,
            child.stdin.take().ok_or(OFFLINE)?,
            child.stdout.take().ok_or(OFFLINE)?,
            state.clone(),
            handles.clone(),
        );
        let ntop = Profiles {
            shared: state.recover_lock().profiles.clone(),
            editing: Default::default(),
        };
        Ok(Self {
            child: Arc::new(Mutex::new(child)),
            tree,
            generation,
            deadline: Duration::from_secs(60),
            replay: Default::default(),
            session,
            hello: Value::Null,
            study_ops: Vec::new(),
            ntop,
            cases: Vec::new(),
            previews: Default::default(),
            state,
            _root: Arc::new(pinned),
            exchange: Arc::new(Mutex::new(None)),
            readers: Arc::new(transfer::ReaderGate::default()),
            handles,
            transport,
            gate: None,
            ticket: None,
            view: None,
            report: Value::Null,
        })
    }
    pub fn viewport(mut self, view: Option<String>) -> Reply<Self> {
        if view
            .as_ref()
            .is_some_and(|v| v.is_empty() || v.len() > 128 || v.chars().any(char::is_control))
        {
            return Err("视口标识无效".into());
        }
        self.view = view;
        Ok(self)
    }
    pub fn online(&self) {
        self.transport.advance(Phase::Online);
    }
    #[cfg(test)]
    pub(crate) fn study_test_pair(ops: &[&str]) -> (Self, tokio::io::DuplexStream, Self) {
        let child = tests::mock_worker();
        let mut w = child.clone();
        let (client, peer) = tokio::io::duplex(64 << 10);
        let (reader, writer) = tokio::io::split(client);
        w.transport = RpcTransport::new(
            w.generation,
            writer,
            reader,
            w.state.clone(),
            w.handles.clone(),
        );
        w.study_ops = ops.iter().map(|op| format!("study.{op}")).collect();
        w.online();
        // Keep the mock child's original stdin open while the test drives the duplex pipe.
        (w, peer, child)
    }
    pub fn drain(&self) {
        self.transport.advance(Phase::Draining);
    }
    pub fn sample(&self) -> Reply<Value> {
        use std::os::windows::io::{AsRawHandle, BorrowedHandle};
        let (handle, pid) = {
            let child = self.child.recover_lock();
            let handle = unsafe { BorrowedHandle::borrow_raw(child.raw_handle().ok_or(OFFLINE)?) };
            (
                handle.try_clone_to_owned().map_err(io_error)?,
                child.id().ok_or(OFFLINE)?,
            )
        };
        bench::sample(handle.as_raw_handle(), pid)
    }
    pub async fn replay(&mut self) -> Reply<Value> {
        let record = self.replay.recover_lock().take().ok_or("未指定基准任务")?;
        let config = record["args"]["config"].clone();
        let temperatures = inlets(&config)?;
        if config["solver"]["Nz"].as_u64().is_none_or(|n| n <= 1) {
            return Err("旋转和晶格基准需要三维任务".into());
        }
        let topology = config["geometry"]["tpms"].clone();
        let grid = self
            .rpc("case.preview_grid", json!({"config":config}))
            .await?;
        let key = record["idempotency_key"]
            .as_str()
            .and_then(|s| s.strip_prefix("run-"))
            .ok_or("基准请求无效")?;
        let item = self
            .rpc("history.lookup", json!({"request_id":key}))
            .await?;
        if item["state"] != "completed" || item["job_id"] != record["job_id"] {
            return Err("基准任务身份不符".into());
        }
        let opened = self
            .rpc(
                "history.open",
                json!({"job_id":item["job_id"],"row_version":item["row_version"]}),
            )
            .await?;
        if opened["resolved"] != config
            || opened["request_id"] != key
            || opened["session_id"] != record["session_id"]
        {
            return Err("基准任务参数不符".into());
        }
        let out = self.session.join("replay");
        let job = self.transport.local(move |state| {
            state.out = out;
            state.job = json!({"job_id":item["job_id"],"state":"completed","route":"run.full","summary":{"converged":opened["item"]["converged"]}});
            state.inlets_k = Some(temperatures);
            state.report = json!({"warnings":[]});
            Ok(state.status())
        }).await?;
        Ok(json!({"job":job,"topology":topology,"grid":grid,"config":config}))
    }
    fn disconnect(&self) {
        *self.exchange.recover_lock() = None;
        self.transport.retire();
        self.tree.terminate();
    }
    pub fn alive(&self) -> bool {
        self.transport.alive() && matches!(self.child.recover_lock().try_wait(), Ok(None))
    }
    pub fn close_prompt(&self) -> Option<&'static str> {
        let state = self.state.recover_lock();
        if state.active() {
            Some(RUNNING_CLOSE)
        } else if state.job["state"] == "paused" {
            Some(PAUSED_CLOSE)
        } else {
            None
        }
    }
    pub async fn thread_list(&mut self) -> Reply<Value> {
        self.rpc("history.thread_list", json!({})).await
    }
    pub async fn thread_hash(&mut self, id: &str, expected_hash: Option<&str>) -> Reply<String> {
        let row = self
            .rpc(
                "history.thread_open",
                json!({"id":id,"expected_hash":expected_hash}),
            )
            .await?;
        let hash = row["hash"].as_str().ok_or("报告摘要无效")?;
        if row["id"] != id || row["health"] != "ok" || expected_hash.is_some_and(|h| h != hash) {
            return Err("报告已变更，请刷新后重试".into());
        }
        Ok(hash.to_owned())
    }
    pub(crate) fn study_attempt(&self, job: &Value) -> Option<String> {
        self.state
            .recover_lock()
            .studies
            .iter()
            .find(|s| s["job"] == *job)?["attempt_id"]
            .as_str()
            .map(str::to_owned)
    }

    // Only the Worker can grant access. Mirror its last two tickets to check the
    // immutable result on mesh replies, which have no request-side result ID.
    fn ticket_result(&self, op: &str, request: &Value) -> Reply<Option<Value>> {
        let state = self.state.recover_lock();
        let Some(ticket) = state
            .read_tickets
            .iter()
            .find(|t| t["study_token"] == request["study_token"])
        else {
            return Ok(None);
        };
        if ticket["read_capabilities"][op] != true
            || ticket["pick"] != request["pick"]
            || ticket["config_sha256"] != request["config_sha256"]
            || (op != "export_study_mesh" && ticket["result_id"] != request["expected_result_id"])
        {
            return Err("研究只读票据与所选结果不匹配".into());
        }
        Ok(Some(ticket["result_id"].clone()))
    }

    pub(crate) fn read_only_token(&self, token: &str) -> bool {
        self.state
            .recover_lock()
            .read_tickets
            .iter()
            .any(|t| t["study_token"] == token)
    }

    pub(crate) fn check_study_write(&self, task: &Value) -> Result<(), &'static str> {
        let notebook = matches!(task["kind"].as_str(), Some("ntop_check" | "ntop_build"));
        if notebook
            && (task.get("research_handoff").is_some()
                || task.get("research_acknowledgment_sha256").is_some())
        {
            return Err("handoff_disabled");
        }
        let Some(token) = task["preview_token"].as_str() else {
            return Ok(());
        };
        if self.read_only_token(token) {
            return Err("stale_source");
        }
        // Reject known research plans before profile binding. The Worker checks
        // every preview, including plans that left the status cache.
        if notebook
            && self.state.recover_lock().studies.iter().any(|snap| {
                let plan = &snap["result"]["value"];
                snap["kind"] == "preview"
                    && plan["preview_token"] == token
                    && plan.get("states").is_some()
                    && plan["states"]["handoff"] != "ready"
            })
        {
            return Err("handoff_disabled");
        }
        Ok(())
    }

    pub fn supports_ntop(&self) -> bool {
        [
            "study.caps",
            "study.submit",
            "study.lookup",
            "study.control",
            "study.status",
            "study.ntop_bind",
            "study.ntop_publish_ack",
            "study.ntop_recover",
        ]
        .iter()
        .all(|name| self.study_ops.iter().any(|s| s == name))
    }
    pub fn study_session(&self) -> Reply<String> {
        self.session
            .file_name()
            .and_then(|s| s.to_str())
            .map(str::to_owned)
            .ok_or_else(|| OFFLINE.to_owned())
    }
    pub fn study_owner(&self) -> &'static str {
        match self.close_prompt() {
            Some(RUNNING_CLOSE) => "run",
            Some(_) => "run_paused",
            None => "idle",
        }
    }
    pub(crate) fn binding(&self, req: &Value) -> Result<Value, &'static str> {
        self.ntop.shared.recover_lock().binding(self, req)
    }
    pub(crate) async fn rpc(&self, method: &str, params: Value) -> Reply<Value> {
        if matches!(method, "history.rebuild" | "history.set_hidden")
            || (method == "history.compute_settings" && params["action"] == "save")
        {
            if let Some(gate) = &self.gate {
                let ticket = {
                    let mut lease = gate.recover_lock();
                    if lease.closing {
                        return Err("工作台正在关闭".into());
                    }
                    let owner = lease
                        .owner
                        .as_mut()
                        .filter(|o| {
                            o.phase == OwnerPhase::Reserved
                                && self.ticket.as_ref().is_some_and(|t| o.matches(t))
                        })
                        .ok_or("写入租约已失效")?;
                    owner.phase = OwnerPhase::Submitting;
                    owner.clone()
                };
                // The request owns admission until the worker answers, even if the view closes.
                let permit = crate::Permit {
                    gate: gate.clone(),
                    ticket,
                };
                let rpc = self.transport.clone();
                let method = method.to_owned();
                let deadline = self.deadline;
                return tokio::spawn(async move {
                    let _permit = permit;
                    rpc.call(&method, params, deadline, |_, _| unreachable!(), None)
                        .await
                })
                .await
                .map_err(|_| OFFLINE)?;
            }
        }
        self.transport
            .call(
                method,
                params,
                if matches!(method, "result.export_paraview" | "study.export_paraview") {
                    Duration::from_secs(600)
                } else {
                    self.deadline
                },
                |id, params| self.ntop.shared.recover_lock().frame(id, params),
                None,
            )
            .await
    }
    fn active(&self) -> bool {
        self.state.recover_lock().active()
    }
    async fn normalize(&mut self, config: Value, auto_grid: bool) -> Reply<Value> {
        Ok(self.config_document(config, auto_grid).await?["config"].take())
    }
    pub(super) async fn config_document(&mut self, config: Value, auto_grid: bool) -> Reply<Value> {
        let op = if auto_grid {
            "case.suggest_grid_from_config"
        } else {
            "case.normalize_config"
        };
        let doc = self.rpc(op, json!({"config":config})).await?;
        if doc["format"] != "tm1.compute-config/1"
            || !doc["config"].is_object()
            || doc["config"]["flags"]["desktop_hx_v1"] != true
            || doc["config"]["df_mode"] != "experimental"
            || doc["config"]["extrap"]["allow"] != true
            || doc["resources_sha256"] != self.hello["resources_sha256"]
        {
            return Err("算例协议不匹配".into());
        }
        Ok(doc)
    }
    async fn inlet_flows(&mut self, config: &Value, include_mass_flows: bool) -> Reply<Value> {
        if include_mass_flows && config["solver"]["Nz"] == 1 && config["geometry"]["Lz_m"].is_null()
        {
            return Err("请先填写物理深度（geometry.Lz_m）".into());
        }
        let flows = self
            .rpc(
                "case.resolve_inlet_flow",
                json!({"config":config,"include_mass_flows":include_mass_flows}),
            )
            .await?;
        for key in ["u_A_mps", "u_B_mps", "mass_flow_A_kg_s", "mass_flow_B_kg_s"] {
            if (include_mass_flows || key.starts_with("u_"))
                && !flows[key].as_f64().is_some_and(|v| v.is_finite() && v > 0.)
            {
                return Err("无法解析入口流量，请检查入口条件和端口".into());
            }
        }
        Ok(flows)
    }
    pub async fn resolve_flow(
        &mut self,
        config: Value,
        revision: u32,
        include_mass_flows: bool,
    ) -> Reply<Value> {
        let normalized = self.normalize(config, false).await?;
        let mut flows = self.inlet_flows(&normalized, include_mass_flows).await?;
        flows["revision"] = json!(revision);
        Ok(flows)
    }

    // A trial never replaces the last applied preview on cancel.
    pub fn apply_preview(&mut self, revision: u32) -> Reply<()> {
        let mut p = self.previews.recover_lock();
        if !p.values[1].as_ref().is_some_and(|(id, _)| *id == revision) {
            return Err("预览已更新，请重新检查参数".into());
        }
        p.tickets[0] = p.tickets[0].checked_add(1).ok_or(OFFLINE)?;
        p.values[0] = p.values[1].take();
        Ok(())
    }
    #[cfg(test)]
    pub(crate) fn preview_slot(&self, trial: bool) -> Option<(u32, Value)> {
        self.previews.recover_lock().values[trial as usize].clone()
    }
    #[cfg(test)]
    pub(crate) fn set_validated(&self, revision: u32, snapshot: Value) {
        self.previews.recover_lock().values[0] = Some((revision, snapshot));
    }
    pub async fn preview(&mut self, input: Value, auto_grid: bool) -> Reply<Value> {
        Ok(self.preview_parts(input, auto_grid, false).await?.0)
    }
    pub async fn preview_revision(
        &mut self,
        input: Value,
        auto_grid: bool,
        revision: u32,
        trial: bool,
    ) -> Reply<Value> {
        let index = trial as usize;
        let ticket = {
            let mut p = self.previews.recover_lock();
            p.tickets[index] = p.tickets[index].checked_add(1).ok_or(OFFLINE)?;
            p.values[index] = None;
            p.tickets[index]
        };
        let mut doc = self.config_document(input, false).await?;
        let (snapshot, flows) = self
            .preview_parts(doc["config"].take(), auto_grid, true)
            .await?;
        let mut display = self.store_preview(snapshot, flows, revision, trial, ticket)?;
        for key in ["changes", "migration", "source_sha256"] {
            display[key] = doc[key].take();
        }
        Ok(display)
    }
    fn store_preview(
        &mut self,
        mut snapshot: Value,
        flows: Option<Value>,
        revision: u32,
        trial: bool,
        ticket: u64,
    ) -> Reply<Value> {
        let mut p = self.previews.recover_lock();
        if p.tickets[trial as usize] != ticket {
            return Err("预览请求已过期".into());
        }
        let slot = &mut p.values[trial as usize];
        // Keep display fields out of the snapshot that submission checks.
        *slot = Some((revision, snapshot.clone()));
        snapshot["revision"] = json!(revision);
        if let Some(mut flows) = flows {
            flows["revision"] = json!(revision);
            snapshot["flows"] = flows;
        }
        Ok(snapshot)
    }
    async fn preview_parts(
        &mut self,
        input: Value,
        auto_grid: bool,
        display_flows: bool,
    ) -> Reply<(Value, Option<Value>)> {
        let mut document = self.config_document(input, auto_grid).await?;
        let config = document["config"].take();
        let grid = self
            .rpc("case.preview_grid", json!({"config":config}))
            .await?;
        let error = &grid["errors"][0];
        if error["code"] == "grid.port_zero_coverage" {
            let details = &error["details"];
            let side = details["side"].as_str().ok_or("端口侧无效")?;
            let axis = details["axis"].as_str().ok_or("端口轴无效")?;
            let (end, label) = if details["role"] == "inlet" {
                ("in", "入口")
            } else {
                ("out", "出口")
            };
            let name = format!("bc_{side}");
            let dir = config[&name]["dir"].as_u64().ok_or("端口流向无效")?;
            let suffix = if axis == "z" || (dir >= 4 && axis == "y") {
                "_z_w"
            } else {
                "_w"
            };
            return Err(format!(
                "{side} 侧{label}在 {axis} 轴未覆盖网格，请调整窗口（{name}.{end}{suffix}）"
            ));
        }
        check_errors(&grid, "端口或网格不符合要求")?;
        let shape = grid["actual_shape"].as_array().ok_or("缺少实际网格")?;
        let mut cells = 1u64;
        let mut axes = 0u64;
        for n in shape {
            let n = n.as_u64().ok_or("网格计数无效")?;
            cells = cells.saturating_mul(n);
            axes = axes.saturating_add(n);
        }
        let dim = if config["solver"]["Nz"] == 1 { 2 } else { 3 };
        if !grid["axes"].is_object()
            || grid["format"] != "tm1.grid-preview/0"
            || shape.len() != dim
            || grid["dimension"] != dim
            || !(1..=2_000_000).contains(&cells)
            || axes > 200_000
            || grid["cell_count"] != cells
        {
            return Err("实际网格大小或维度无效，请减小网格".into());
        }
        let mut resolved = config.clone();
        let sides = [("fluid_A", "u_A_mps"), ("fluid_B", "u_B_mps")];
        let mass_control = sides
            .iter()
            .any(|(side, _)| !config[*side]["mass_flow_kg_s"].is_null());
        let depth = config["geometry"]["Lz_m"].is_number();
        // Check velocity-controlled real-gas states before accepting a file.
        let include_mass = depth && (display_flows || (!mass_control && real_gas(&config)));
        let flows = if mass_control || include_mass {
            let flows = self.inlet_flows(&config, include_mass).await?;
            for (side, key) in sides {
                if !config[side]["mass_flow_kg_s"].is_null() {
                    resolved[side]["u_mps"] = flows[key].clone();
                }
            }
            Some(flows)
        } else {
            None
        };
        let report = self
            .rpc("case.preflight", json!({"config":resolved}))
            .await?;
        check_errors(&report, "预检失败，请核查网格与入口条件")?;
        let e = &report["calibration_evidence"];
        if e["version"] != "CalibrationEvidence/v1"
            || e["stage"] != "prepared"
            || e["policy_id"] != "desktop_hx_v1"
            || e["resources_sha256"] != self.hello["resources_sha256"]
            || !e["overall"]["evidence_sha256"]
                .as_str()
                .is_some_and(crate::study::hash)
            || !["A", "B"].iter().all(|&s| {
                let side = &e["sides"][s];
                side["drag"]["mode"] == "experimental"
                    && side["thermal"].is_object()
                    && side["reasons"].is_array()
                    && side["resolved_u_mps"] == resolved[format!("fluid_{s}")]["u_mps"]
            })
        {
            return Err("缺少完整实验标定预检证据".into());
        }
        Ok((
            json!({"grid":grid,"config":config,"resolved":resolved,"report":report}),
            flows,
        ))
    }
    pub async fn checked(&mut self, revision: u32, config: Value) -> Reply<Value> {
        if config["flags"]["desktop_hx_v1"] != true
            || config["df_mode"] != "experimental"
            || config["extrap"]["allow"] != true
        {
            return Err("执行前须重新确认实验标定配置".into());
        }
        let snapshot = self.preview(config.clone(), false).await?;
        if !same_case(&snapshot["config"], &config) {
            return Err("执行配置与预检规范快照不一致".into());
        }
        if !self.previews.recover_lock().values[0]
            .as_ref()
            .is_some_and(|(id, prior)| *id == revision && *prior == snapshot)
        {
            return Err("算例已更新，请等待最新预览".into());
        }
        Ok(snapshot)
    }
    #[cfg(test)]
    pub async fn start_run(&mut self, revision: u32, config: Value) -> Reply<Value> {
        self.start_run_from(revision, config, json!({"kind":"file","label":"test.json"}))
            .await
    }
    pub async fn start_run_from(
        &mut self,
        revision: u32,
        config: Value,
        source: Value,
    ) -> Reply<Value> {
        if self.close_prompt().is_some() {
            return Err("已有计算任务，请先返回草稿".into());
        }
        let mut snapshot = self.checked(revision, config).await?;
        self.report = snapshot["report"].take();
        self.submit(json!({"kind":"full", "revision":revision, "config":snapshot["config"], "resolved":snapshot["resolved"], "source":source,
             "grid_summary":{"actual_shape":snapshot["grid"]["actual_shape"]},"preflight_warnings":self.report["warnings"]}), None).await
    }
    async fn submit(&mut self, args: Value, archived: Option<[f64; 2]>) -> Reply<Value> {
        let key = match &self.ticket {
            Some(t) => t.request_id.clone(),
            None => uuid()?,
        };
        self.submit_key(args, archived, key, None).await
    }
    pub async fn compute_settings(&mut self, request: Value) -> Reply<Value> {
        let preview = request["action"] == "preview";
        let view = self.rpc("history.compute_settings", request).await?;
        if preview {
            return compute::preview(view);
        }
        Ok(view)
    }
    pub async fn freeze_compute(&mut self) -> Reply<Value> {
        let view = self.compute_settings(json!({"action":"read"})).await?;
        FrozenCompute::freeze(&view)
    }
    pub async fn report_lookup(&mut self, key: &str) -> Reply<Value> {
        self.rpc("history.lookup", json!({"request_id":key})).await
    }
    pub async fn report_facts(&mut self, args: Value) -> Reply<Value> {
        let mut facts = self.rpc("history.report_facts", args).await?;
        if facts["label"]
            .as_str()
            .is_some_and(|s| s.contains(['/', ':', '\\']))
        {
            facts["label"] = json!("本机算例")
        }
        Ok(facts)
    }
    pub async fn report_preview(&mut self, input: Value) -> Reply<Value> {
        self.report_preview_mode(input, true).await
    }
    pub async fn report_preview_mode(&mut self, input: Value, auto_grid: bool) -> Reply<Value> {
        let normalized = self.normalize(input, false).await?;
        let (mut snap, flows) = self.preview_parts(normalized, auto_grid, false).await?;
        let flows = match flows {
            Some(f) => json!({"u_A_mps":f["u_A_mps"],"u_B_mps":f["u_B_mps"]}),
            None => self.inlet_flows(&snap["config"], false).await?,
        };
        snap["grid"] = json!({"actual_shape":snap["grid"]["actual_shape"],"cell_count":snap["grid"]["cell_count"]});
        snap["flows"] = flows;
        snap["report"] = json!({"warnings":snap["report"]["warnings"],
            "calibration_evidence":snap["report"]["calibration_evidence"], "mesh_risk":snap["report"]["mesh_risk"]});
        Ok(snap)
    }
    pub fn job_id(&self) -> Option<String> {
        self.state.recover_lock().job["job_id"]
            .as_str()
            .map(str::to_owned)
    }
    pub async fn cancel_job(&mut self, expected_job_id: &str) -> Reply<Option<Value>> {
        if self.job_id().as_deref() != Some(expected_job_id) {
            return Ok(None);
        }
        self.control("cancel", Some(expected_job_id.to_owned()))
            .await
            .map(Some)
    }
    pub async fn prepare_sweep_point(&mut self, snapshot: &Value, auto_grid: bool) -> Reply<()> {
        if self.close_prompt().is_some() {
            return Err("请先处理当前计算任务".into());
        }
        if self
            .report_preview_mode(snapshot["config"].clone(), auto_grid)
            .await?
            != *snapshot
        {
            return Err("预检结果发生变化，已终止扫描".into());
        }
        Ok(())
    }
    pub async fn submit_sweep_prepared_with_compute(
        &mut self,
        key: String,
        thread: String,
        sweep_id: String,
        sweep_hash: String,
        point_index: usize,
        proposal_hash: String,
        snapshot: Value,
        frozen: Option<Value>,
    ) -> Reply<Value> {
        if self.close_prompt().is_some() {
            return Err("请先处理当前计算任务".into());
        }
        self.report = snapshot["report"].clone();
        self.submit_key(
            json!({"kind":"full","config":snapshot["config"],"resolved":snapshot["resolved"],
            "source":{"kind":"report","id":thread,"label":"报告算例","proposal_hash":proposal_hash,
            "sweep_id":sweep_id,"sweep_hash":sweep_hash,"point_index":point_index},
            "grid_summary":{"actual_shape":snapshot["grid"]["actual_shape"]},
            "preflight_warnings":self.report["warnings"]}),
            None,
            key,
            frozen,
        )
        .await
    }
    pub async fn report_submit(
        &mut self,
        key: &str,
        thread: &str,
        proposal_hash: &str,
        snapshot: &Value,
        abort: Option<&crate::harness::Abort>,
    ) -> Reply<Value> {
        if let Some(gate) = &self.gate {
            let mut gate = gate.recover_lock();
            if gate.closing {
                return Err("工作台正在关闭".into());
            }
            let reservation = gate
                .pending_approval(self.generation)
                .ok_or("审批租约已失效")?;
            let owner = gate
                .owner
                .as_mut()
                .filter(|o| {
                    o.matches(&reservation)
                        && o.kind == Mutation::Approve
                        && o.generation == self.generation
                        && o.phase == OwnerPhase::Reserved
                })
                .ok_or("审批租约已失效")?;
            owner.request_id = key.into();
            owner.thread_id = Some(thread.into());
            self.ticket = Some(owner.clone());
        }
        let _approval = self
            .gate
            .as_ref()
            .zip(self.ticket.as_ref())
            .map(|(gate, ticket)| crate::Permit {
                gate: gate.clone(),
                ticket: ticket.clone(),
            });
        let result = self
            .report_submit_mode(key, thread, proposal_hash, snapshot, true, abort, None)
            .await;
        if result.is_err() {
            self.abandon();
        }
        result
    }
    pub async fn report_submit_mode(
        &mut self,
        key: &str,
        thread: &str,
        proposal_hash: &str,
        snapshot: &Value,
        auto_grid: bool,
        abort: Option<&crate::harness::Abort>,
        sweep_gate: Option<&std::sync::Mutex<crate::harness::sweep::SweepLease>>,
    ) -> Reply<Value> {
        if self.close_prompt().is_some() {
            return Err("请先处理当前计算任务".into());
        }
        if let Some(parent) = snapshot.get("parent") {
            let id = parent["job_id"].as_str().ok_or("缺少暂停点")?;
            let ver = parent["row_version"].as_u64().ok_or("缺少暂停版本")?;
            let saved = self
                .rpc("history.parameters", history_key(id, ver)?)
                .await?;
            if saved["config"] != snapshot["config"] || saved["job_id"] != id {
                return Err("暂停参数已更改".into());
            }
            let pair = inlets(&saved["resolved"])?;
            return self
                .submit_key(
                    json!({"kind":"resume","parent_job_id":id,"parent_row_version":ver}),
                    Some(pair),
                    key.into(),
                    None,
                )
                .await;
        }
        if self
            .report_preview_mode(snapshot["config"].clone(), auto_grid)
            .await?
            != *snapshot
        {
            return Err("预检结果发生变化，请重新确认".into());
        }
        let frozen = self.freeze_compute().await?;
        if let Some(cancel) = abort {
            cancel.check()?
        }
        // Re-check freeze and stop atomically right before sending history.submit so
        // CloseRequested or Stop arriving during preview/discard never dispatches a point.
        if let Some(gate) = sweep_gate {
            let lease = gate.recover_lock();
            if lease.stop_requested {
                return Err(crate::harness::sweep::SWEEP_STOPPED_BEFORE_SUBMIT.into());
            }
            if lease.frozen_for_close {
                return Err(crate::harness::sweep::SWEEP_FROZEN_RETRY.into());
            }
        }
        self.report = snapshot["report"].clone();
        let mut source = json!({"kind":"report","id":thread,"label":"报告算例"});
        if proposal_hash.len() == 64
            && proposal_hash
                .bytes()
                .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
        {
            source["proposal_hash"] = json!(proposal_hash);
        }
        self.submit_key(
            json!({"kind":"full","config":snapshot["config"],"resolved":snapshot["resolved"],
            "source":source,"grid_summary":{"actual_shape":snapshot["grid"]["actual_shape"]},
            "preflight_warnings":self.report["warnings"]}),
            None,
            key.into(),
            Some(frozen),
        )
        .await
    }
    async fn submit_key(
        &mut self,
        mut args: Value,
        archived: Option<[f64; 2]>,
        key: String,
        frozen: Option<Value>,
    ) -> Reply<Value> {
        let resume = args["kind"] == "resume";
        let temperatures = if let Some(pair) = archived {
            pair
        } else if resume {
            self.state
                .recover_lock()
                .inlets_k
                .ok_or("缺少原始入口温度")?
        } else {
            inlets(&args["config"])?
        };
        let out = self.session.join(format!("run-{key}"));
        if !resume {
            let revision = args
                .as_object_mut()
                .ok_or("提交参数无效")?
                .remove("revision")
                .unwrap_or(json!(0));
            let e = &self.report["calibration_evidence"];
            args["physics"] = json!({"revision":revision, "resources_sha256":e["resources_sha256"],
                "evidence_sha256":e["overall"]["evidence_sha256"]});
            let policy = match frozen {
                Some(value) => value,
                None => self.freeze_compute().await?,
            };
            FrozenCompute::parse(policy)?.apply(&mut args);
        }
        args["request_id"] = json!(key);
        let parent = args["parent_job_id"].clone();
        if resume && archived.is_none() {
            let state = self.state.recover_lock();
            if parent != state.job["job_id"] || state.job["state"] != "paused" {
                return Err("暂停任务不匹配".into());
            }
        }
        let mut owner = None;
        if let Some(gate) = &self.gate {
            let mut lease = gate.recover_lock();
            if lease.closing {
                return Err("工作台正在关闭".into());
            }
            if let Some(ticket) = &self.ticket {
                let o = lease
                    .owner
                    .as_mut()
                    .filter(|o| o.matches(ticket) && o.request_id == key)
                    .ok_or("计算租约已失效")?;
                o.phase = OwnerPhase::Submitting;
                owner = Some((gate.clone(), o.clone()));
            } else if lease.stop_requested
                || !lease.owner.as_ref().is_some_and(|o| {
                    o.kind == Mutation::Sweep
                        && o.generation == self.generation
                        && args["source"]["sweep_id"] == o.request_id
                        && args["source"]["id"].as_str() == o.thread_id.as_deref()
                })
                || !lease.active.as_ref().is_some_and(|s| {
                    s.points.iter().any(|point| {
                        point.request_id == key && args["source"]["point_index"] == point.index
                    })
                })
            {
                return Err("扫描租约已失效".into());
            }
        }
        let report = self.report.clone();
        self.transport
            .call(
                "history.submit",
                args,
                self.deadline,
                |_, _| unreachable!(),
                Some(Box::new(move |state, result| {
                    let submitted = match result {
                        Ok(value) => value,
                        Err(error) => {
                            // The caller may already have dropped the submit future.
                            state.owner = owner;
                            return Err(error);
                        }
                    };
                    if !resume {
                        state.report = report;
                    }
                    state.accept(
                        submitted,
                        archived,
                        resume,
                        parent,
                        temperatures,
                        out,
                        owner,
                    )
                })),
            )
            .await
    }
    pub(crate) fn abandon(&self) {
        if let (Some(gate), Some(ticket)) = (&self.gate, &self.ticket) {
            gate.recover_lock().release(ticket);
        }
    }
}

impl JobState {
    fn accept(
        &mut self,
        mut submitted: Value,
        archived: Option<[f64; 2]>,
        resume: bool,
        parent: Value,
        temperatures: [f64; 2],
        out: PathBuf,
        owner: Option<(Gate, Owner)>,
    ) -> Reply<Value> {
        if submitted["created"] != true || !submitted["job"]["job_id"].is_string() {
            return Err("计算请求标识不匹配".into());
        }
        self.resume_terminal = None;
        self.resume_origin = if archived.is_some() {
            self.report = json!({"warnings":[]});
            Some(ResumeOrigin::Archive)
        } else if resume {
            let child = submitted["job"]["job_id"]
                .as_str()
                .ok_or("计算请求标识不匹配")?;
            if parent == child {
                return Err("续算任务标识重复".into());
            }
            Some(ResumeOrigin::Draft {
                parent: self.job.take(),
                out: self.out.clone(),
                child: child.to_owned(),
            })
        } else {
            None
        };
        self.warnings.clear();
        self.receive_job(submitted["job"].take());
        for event in std::mem::take(&mut self.early) {
            if event["job_id"] == self.job["job_id"] {
                self.event(event)?;
            }
        }
        self.owner = owner;
        self.inlets_k = Some(temperatures);
        self.out = out;
        let mut status = self.status();
        status["number"] = submitted["number"].take();
        Ok(status)
    }
    fn receive_job(&mut self, job: Value) {
        // Samples advance without a lifecycle sequence change. Ignore identical polls.
        if job != self.job {
            self.job_updated = Instant::now();
        }
        self.job = job;
    }
    fn status(&mut self) -> Value {
        self.project_status(true)
    }
    fn project_status(&mut self, consume_ready: bool) -> Value {
        if !self.active() {
            let origin = self.resume_origin.take();
            if matches!(
                self.job["state"].as_str(),
                Some("failed" | "interrupted" | "cancelled")
            ) {
                match origin {
                    Some(ResumeOrigin::Archive) => {
                        self.inlets_k = None;
                        self.job["resume_failed"] = json!(true);
                    }
                    Some(ResumeOrigin::Draft { parent, out, child })
                        if self.job["job_id"] == child =>
                    {
                        let mut terminal = self.wire_status(consume_ready);
                        terminal["resumeFailed"] = json!(true);
                        self.out = out;
                        self.receive_job(parent);
                        terminal["recovery"] =
                            json!({"reason":terminal["state"],"parent":self.wire_status(false)});
                        // A control reply and an in-flight poll can arrive in either order.
                        self.resume_terminal = Some(terminal.clone());
                        return terminal;
                    }
                    _ => {}
                }
            }
        }
        if self.job["state"] == "completed" {
            if let (Some(id), Some(inlets_k)) = (self.job["job_id"].as_str(), self.inlets_k.take())
            {
                if !self.register(
                    id.to_owned(),
                    CompletedRun {
                        inlets_k,
                        output_dir: self.out.clone(),
                        converged: self.job["summary"]["converged"] == true,
                        result_id: None,
                        archived: false,
                        legacy: false,
                        order: self.sequence,
                    },
                ) {
                    self.inlets_k = Some(inlets_k);
                }
            }
        }
        self.wire_status(consume_ready)
    }
    fn wire_status(&mut self, consume_ready: bool) -> Value {
        let calibration = if self.job["state"] == "completed" {
            &self.job["calibration_evidence"]
        } else {
            &self.report["calibration_evidence"]
        };
        let mut status = json!({"id":self.job["job_id"],"state":self.job["state"],"progress":self.job["latest"]["progress"]["data"]["percent"],"error":self.job["error"].is_object().then(||diagnostic(&self.job["error"],true)),"resumeFailed":self.job["resume_failed"]==true, "warnings":self.report["warnings"],"calibration_evidence":calibration});
        if let Some(mut runtime) = job_runtime(&self.job) {
            runtime["worker_updated_ms"] = json!(self.job_updated.elapsed().as_millis() as u64);
            if consume_ready && self.job["state"] == "completed" {
                if let Some(cached) = self.job["runtime"].as_object_mut() {
                    cached.remove("ready_age_ms");
                }
            }
            status["runtime"] = runtime;
        }
        status
    }
    fn active(&self) -> bool {
        !self.job.is_null()
            && !matches!(
                self.job["state"].as_str(),
                Some("completed" | "paused" | "cancelled" | "failed" | "interrupted")
            )
    }
    fn retire(&mut self) {
        self.job = Value::Null;
        self.completed.clear();
        self.opens.clear();
        self.studies.clear();
        self.read_tickets.clear();
        self.early.clear();
        self.resume_origin = None;
        self.resume_terminal = None;
        *self.profiles.recover_lock() = Default::default();
    }
    fn update_owner(&self) -> Option<(Gate, Owner, Option<String>)> {
        let (gate, ticket) = self.owner.as_ref()?;
        let id = self
            .active()
            .then(|| self.job["job_id"].as_str().map(str::to_owned))
            .flatten();
        Some((gate.clone(), ticket.clone(), id))
    }
    fn event(&mut self, event: Value) -> Reply<()> {
        if !event["job_id"].is_string()
            || !event["type"].is_string()
            || !event["data"].is_object()
            || (event["seq"].is_u64() == event["after_seq"].is_u64())
        {
            return Err(OFFLINE.into());
        }
        if event["job_id"] != self.job["job_id"] {
            if self.early.len() >= 128 {
                self.early.pop_front();
            }
            self.early.push_back(event);
            return Ok(());
        }
        if !self.active() && event["type"] != "warning" {
            return Ok(());
        }
        let kind = event["type"].as_str().unwrap().to_owned();
        if let Some(seq) = event["seq"].as_u64() {
            if kind == "warning" && self.warnings.insert(seq) {
                if let Some(warnings) = self.report["warnings"].as_array_mut() {
                    warnings.push(json!({"message":event["data"]["message"]}));
                }
            }
            // Only a complete snapshot can settle a job and consume its ready timestamp.
            if seq > self.job["last_seq"].as_u64().unwrap_or(0) {
                self.job["last_seq"] = json!(seq);
                self.job_updated = Instant::now();
            }
        } else if event["after_seq"].as_u64() >= self.job["last_seq"].as_u64() {
            self.sample_revision = self.sample_revision.saturating_add(1);
            self.job["latest"][&kind] = event;
            self.job_updated = Instant::now();
        }
        Ok(())
    }
    fn study(&mut self, method: &str, v: &mut Value) -> Reply<()> {
        if method == "study.open_design" {
            // Keep issuance order even if callers resume in the opposite order.
            if crate::study::validate(v, "DesignTicket").is_ok() {
                if self.read_tickets.len() == 2 {
                    self.read_tickets.pop_front();
                }
                self.read_tickets.push_back(v.clone());
            }
            return Ok(());
        }
        if method == "study.trace" {
            return Ok(());
        }
        self.profiles.recover_lock().observe_reply(method, v);
        if !matches!(
            method,
            "study.lookup"
                | "study.status"
                | "study.control"
                | "study.submit"
                | "study.report_submit"
                | "study.ntop_recover"
        ) || (method == "study.ntop_recover" && v.get("seq").is_none())
            || v.is_null()
            || v.get("study_error").is_some()
        {
            return Ok(());
        }
        let Some(seq) = v["seq"].as_u64() else {
            return Err(OFFLINE.into());
        };
        if !v["job"]["job_id"].is_string()
            || !v["job"]["request_id"].is_string()
            || !v["settled"].is_boolean()
        {
            return Err(OFFLINE.into());
        }
        if let Some(index) = self.studies.iter().position(|old| old["job"] == v["job"]) {
            let old = self.studies.remove(index).unwrap();
            if old["seq"].as_u64() > Some(seq) || (old["settled"] == true && v["settled"] != true) {
                *v = old;
            }
        }
        if self.studies.len() >= 8 {
            self.studies.pop_front();
        }
        self.studies.push_back(v.clone());
        Ok(())
    }
    fn register(&mut self, id: String, mut run: CompletedRun) -> bool {
        if !self.completed.contains_key(&id) && self.completed.len() >= 8 {
            let Some(key) = self
                .completed
                .iter()
                .filter(|(_, entry)| Arc::strong_count(entry) == 1)
                .min_by_key(|(_, entry)| entry.order)
                .map(|(key, _)| key.clone())
            else {
                return false;
            };
            self.completed.remove(&key);
        }
        self.sequence += 1;
        run.order = self.sequence;
        self.completed.insert(id, Arc::new(run));
        true
    }
    fn merge_control(
        &mut self,
        id: &str,
        action: &str,
        sample_revision: u64,
        mut job: Value,
    ) -> Reply<Value> {
        if job["job_id"] != id || !job["last_seq"].is_u64() || !job["state"].is_string() {
            return Err(OFFLINE.into());
        }
        if self.job["job_id"] != id
            || !self.active()
            || job["last_seq"].as_u64() < self.job["last_seq"].as_u64()
        {
            return self.cached(id, action);
        }
        if sample_revision != self.sample_revision && job["last_seq"] == self.job["last_seq"] {
            job["latest"] = self.job["latest"].clone();
        }
        self.receive_job(job);
        Ok(self.project_status(action == "status"))
    }
    fn cached(&mut self, id: &str, action: &str) -> Reply<Value> {
        if self.job["job_id"] != id {
            if let Some(reply) = &self.resume_terminal {
                if action == "status"
                    && reply["id"] == id
                    && reply["recovery"]["parent"]["id"] == self.job["job_id"]
                {
                    return Ok(reply.clone());
                }
            }
            return Err("任务标识冲突，当前任务已改变，请刷新后重试".into());
        }
        if action == "detach" {
            if self.job["state"] != "paused" {
                return Err("无效的任务操作".into());
            }
            self.job = Value::Null;
            self.resume_origin = None;
            self.resume_terminal = None;
            self.inlets_k = None;
            return Ok(Value::Null);
        }
        if !matches!(action, "status" | "pause" | "cancel") {
            return Err("无效的任务操作".into());
        }
        let mut status = self.project_status(action == "status");
        if let Some(ready) = status["runtime"]["ready_age_ms"].as_f64() {
            status["runtime"]["ready_age_ms"] =
                json!(ready + self.job_updated.elapsed().as_secs_f64() * 1000.);
        }
        Ok(status)
    }
}

impl Worker {
    pub async fn control(&mut self, action: &str, expected_job_id: Option<String>) -> Reply<Value> {
        let id = expected_job_id
            .or_else(|| self.job_id())
            .ok_or("尚无任务")?;
        let current = self.job_id().as_deref() == Some(id.as_str());
        if current && action == "resume" {
            let out = {
                let state = self.state.recover_lock();
                if state.job["state"] != "paused" {
                    return Err("无效的任务操作".into());
                }
                state.out.clone()
            };
            let key = out
                .file_name()
                .and_then(|s| s.to_str())
                .and_then(|s| s.strip_prefix("run-"))
                .ok_or("原始运行标识无效")?;
            let parent = self
                .rpc("history.lookup", json!({"request_id":key}))
                .await?;
            if parent["job_id"] != id || parent["state"] != "paused" {
                return Err("未找到暂停的任务".into());
            }
            return self.submit(json!({"kind":"resume","parent_job_id":id,"parent_row_version":parent["row_version"]}),None).await;
        }
        let action = action.to_owned();
        if !current || !self.active() || !matches!(action.as_str(), "status" | "pause" | "cancel") {
            return self
                .transport
                .local(move |state| state.cached(&id, &action))
                .await;
        }
        let sample_revision = self.state.recover_lock().sample_revision;
        self.transport
            .call(
                &format!("job.{action}"),
                json!({"job_id":id}),
                self.deadline,
                |_, _| unreachable!(),
                Some(Box::new(move |state, reply| {
                    state.merge_control(&id, &action, sample_revision, reply?)
                })),
            )
            .await
    }
    fn history_idle(&self) -> Reply<()> {
        if self.active() {
            return Err("计算中暂停历史操作".into());
        }
        Ok(())
    }

    pub async fn history_batch(&mut self, job_ids: Vec<String>) -> Reply<Value> {
        let ids = history_ids(job_ids)?;
        if ids.is_empty() {
            return Ok(json!({}));
        }
        let rows = self.rpc("history.batch", json!({"job_ids":ids})).await?;
        public_entries(rows, &ids)
    }
    pub async fn history_list(
        &mut self,
        visibility: String,
        limit: Option<u32>,
        cursor: Option<String>,
    ) -> Reply<Value> {
        let mut args = json!({"visibility":visibility,"limit":limit.unwrap_or(30)});
        if let Some(c) = cursor {
            args["cursor"] = json!(c);
        }
        let mut page = self.rpc("history.list", args).await?;
        for row in page["items"].as_array_mut().ok_or("历史列表无效")? {
            public_row(row)?;
        }
        Ok(page)
    }
    pub async fn history_resume_check(&mut self, id: String, version: u64) -> Reply<Value> {
        let check = self
            .rpc("history.resume_check", history_key(&id, version)?)
            .await?;
        if check["job_id"] != id
            || !check["allowed"].is_boolean()
            || !check["mismatches"].is_array()
        {
            return Err("检查点响应无效".into());
        }
        Ok(
            json!({"allowed":check["allowed"], "reason":check["reason"], "mismatches":check["mismatches"],
          "job_id":id,"number":check["number"],"checkpoint_phase":check["checkpoint_phase"]}),
        )
    }
    pub async fn history_resume(&mut self, id: String, version: u64) -> Reply<Value> {
        self.history_idle()?;
        if self.state.recover_lock().job["state"] == "paused" {
            return Err("请先返回草稿，保留当前暂停点。".into());
        }
        let saved = self
            .rpc("history.parameters", history_key(&id, version)?)
            .await?;
        if saved["read_only"] != false || saved["config"]["flags"]["desktop_hx_v1"] != true {
            return Err("历史原口径仅可回放，请复制为新草稿".into());
        }
        let pair = inlets(&saved["resolved"])?;
        if saved["job_id"] != id || pair != inlets(&saved["config"])? {
            return Err("暂停记录与入口条件不匹配".into());
        }
        self.submit(
            json!({"kind":"resume","parent_job_id":id,"parent_row_version":version}),
            Some(pair),
        )
        .await
    }
    pub async fn history_parameters(&mut self, id: String, version: u64) -> Reply<Value> {
        let saved = self
            .rpc("history.parameters", history_key(&id, version)?)
            .await?;
        if saved["job_id"] != id
            || !saved["config_sha256"]
                .as_str()
                .is_some_and(crate::study::hash)
        {
            return Err("历史参数身份无效".into());
        }
        Ok(saved)
    }
    pub async fn history_copy(&mut self, id: String, version: u64) -> Reply<Value> {
        let saved = self.history_parameters(id.clone(), version).await?;
        let doc = self.config_document(saved["config"].clone(), false).await?;
        // The editor owns both preview snapshots.
        let candidate = self.preview(saved["config"].clone(), false).await?;
        let shape = &saved["grid_summary"]["actual_shape"];
        Ok(
            json!({"job_id":id,"number":saved["number"],"config":candidate["config"],
                  "migration":doc["migration"],"changes":doc["changes"],"physics_label":saved["physics_label"],
                  "source":{"kind":"history","number":saved["number"],"job_id":id,"config_sha256":saved["config_sha256"],"label":saved["label"]},
                  "gridChanged":!shape.is_null() && *shape != candidate["grid"]["actual_shape"],
                  "flowChanged":(["fluid_A","fluid_B"].iter().any(|&side|
                    saved["resolved"][side]["u_mps"]!=candidate["resolved"][side]["u_mps"]))}),
        )
    }
    pub async fn history_open(&mut self, id: String, version: u64) -> Reply<Value> {
        self.open_bound(id, version, None).await
    }
    pub async fn open_bound(
        &mut self,
        id: String,
        version: u64,
        expected: Option<&Value>,
    ) -> Reply<Value> {
        let mut key = history_key(&id, version)?;
        let epoch = {
            let mut state = self.state.recover_lock();
            state.completed.remove(&id);
            state.sequence += 1;
            let epoch = state.sequence;
            state.opens.insert(id.clone(), epoch);
            epoch
        };
        let _opening = Opening {
            state: self.state.clone(),
            job: id.clone(),
            epoch,
        };
        key["pin_fields"] = json!(true);
        let mut saved = self.rpc("history.open", key).await?;
        if expected.is_some_and(|r| {
            ["result_id", "result_sha256", "metrics_sha256"]
                .iter()
                .any(|&k| r[k].is_null() || saved[k] != r[k])
        }) {
            return Err("封存证据与当前结果不符".into());
        }
        let folder = archive_path(&saved)?;
        let item = &mut saved["item"];
        public_row(item)?;
        if item["job_id"] != id
            || item["row_version"] != version
            || item["state"] != "completed"
            || saved["job_id"] != id
        {
            return Err("历史条目已改变，请刷新后重试".into());
        }
        let temps = inlets(&saved["resolved"])?;
        if saved["inlets_k"] != json!(temps) || temps != inlets(&saved["config"])? {
            return Err("归档入口温度不匹配".into());
        }
        let result = saved["result_id"]
            .as_str()
            .filter(|s| !s.is_empty() && !s.contains(['/', '\\', ':']))
            .ok_or("结果标识无效")?;
        let grid = &saved["grid"];
        check_errors(&grid, "归档网格不兼容")?;
        if grid["actual_shape"] != saved["item"]["actual_shape"]
            || !grid["axes"].is_object()
            || grid["dimension"] != saved["item"]["dimension"]
        {
            return Err("归档网格与原算例不符，可载入参数重新计算".into());
        }
        let pins = checked_output(&folder)?;
        let dir = pins.last().ok_or("历史目录无效")?;
        let _h5 = dir.result_file()?;
        let _metrics = dir.metrics_file()?;
        if read_metrics(dir)?["source_result_id"] != result {
            return Err("指标与归档标识不一致".into());
        }
        let warnings: Vec<_> = ["preflight_warnings", "warnings"]
            .iter()
            .filter_map(|key| saved[*key].as_array())
            .flatten()
            .filter_map(|w| w["message"].as_str())
            .map(|s| {
                let message = if s.contains(":\\") || s.contains(":/") || s.contains("\\\\") {
                    "计算服务报告文件警告，请检查结果目录。"
                } else {
                    s
                };
                json!({"message":message})
            })
            .collect();
        let mut state = self.state.recover_lock();
        if state.opens.get(&id) != Some(&epoch) {
            return Err("归档核验已过期".into());
        }
        state.opens.remove(&id);
        if !state.register(
            id.clone(),
            CompletedRun {
                inlets_k: temps,
                output_dir: folder,
                converged: saved["item"]["converged"] == true,
                result_id: Some(result.into()),
                archived: true,
                legacy: saved["item"]["read_only"] == true,
                order: 0,
            },
        ) {
            return Err("正在读取八份结果，请稍后重试".into());
        }
        drop(state);
        Ok(
            json!({"item":saved["item"],"job_id":id,"result_id":result,"inlets_k":temps,
            "config":saved["config"],"resolved":saved["resolved"],"grid":grid,"warnings":warnings,"calibration_evidence":saved["calibration_evidence"]}),
        )
    }
    pub async fn history_set_hidden(
        &mut self,
        id: String,
        version: u64,
        hidden: bool,
    ) -> Reply<Value> {
        self.history_idle()?;
        if self.close_prompt() == Some(PAUSED_CLOSE)
            && self.job_id().as_deref() == Some(id.as_str())
        {
            return Err("当前暂停任务仍可继续，暂不能隐藏".into());
        }
        let mut args = history_key(&id, version)?;
        args["hidden"] = json!(hidden);
        let mut reply = self.rpc("history.set_hidden", args).await?;
        public_row(&mut reply["item"])?;
        if let Some(current) = reply["item"]["job_id"].as_str() {
            let mut state = self.state.recover_lock();
            state.opens.remove(current);
            state.completed.remove(current);
        }
        Ok(reply)
    }
    pub async fn history_rebuild(&mut self) -> Reply<Value> {
        self.history_idle()?;
        if self.state.recover_lock().job["state"] == "paused" {
            return Err("请先处理当前暂停任务".into());
        }
        let reply = self.rpc("history.rebuild", json!({})).await?;
        let mut state = self.state.recover_lock();
        state.opens.clear();
        state.completed.clear();
        Ok(reply)
    }
    fn completed_run(&self, id: &str) -> Reply<Arc<CompletedRun>> {
        self.state
            .recover_lock()
            .completed
            .get(id)
            .cloned()
            .ok_or_else(|| "本次会话中没有该已完成任务".into())
    }
    fn authorized(&self, id: &str, run: &Arc<CompletedRun>) -> bool {
        self.state
            .recover_lock()
            .completed
            .get(id)
            .is_some_and(|v| v.order == run.order)
    }
    fn check_mesh_result(&self, job_id: &str, result_id: &str) -> Reply<()> {
        if self.completed_run(job_id)?.result_id.as_deref() != Some(result_id) {
            return Err("晶格与当前结果不匹配".into());
        }
        Ok(())
    }
    pub(crate) fn finish_read(&self, session: &crate::Session, reply: Value) -> Reply<Value> {
        if crate::study::generation_ok(session, self.generation) {
            return Ok(reply);
        }
        if let Some(id) = reply["descriptor"]["resource_id"]
            .as_str()
            .or_else(|| reply["resource_id"].as_str())
        {
            self.transport.release_later(id.to_owned());
        }
        Err(OFFLINE.into())
    }

    pub async fn design_read(&self, op: &str, request: Value) -> Reply<Value> {
        use crate::study::{fits_json, hash, id, same_design, validate};
        const BAD: &str = "研究场来源或身份不匹配";
        validate(&request, "DesignRead").map_err(|_| BAD)?;
        let method = format!("study.{op}");
        if request["op"] != op || !self.study_ops.contains(&method) {
            return Err(BAD.into());
        }
        self.ticket_result(op, &request)?;
        let check = |v: &Value| {
            fits_json(v, 2 << 20)
                && same_design(&request, v)
                && v["source"] == "study"
                && v.get("result_id") == request.get("expected_result_id")
        };
        let kind = match op {
            "export_field_block" => BlockKind::Field,
            "export_field_group" => BlockKind::Group,
            "cached_quality" => {
                let reply = self.rpc(&method, json!({"request":request})).await?;
                if !check(&reply) || reply.get("quality").is_none() {
                    return Err(BAD.into());
                }
                return Ok(reply);
            }
            _ => return Err(BAD.into()),
        };
        let claim = self
            .prepare_transfer(self.view.clone().unwrap_or_else(|| "study".into()), kind)
            .await?;
        let mut reply = self.rpc(&method, json!({"request":request})).await?;
        let rid = reply.as_object_mut().and_then(|v| v.remove("resource_id"));
        let d = &reply["descriptor"];
        let Some(rid) = rid.as_ref().and_then(Value::as_str).filter(|s| token(s)) else {
            if check(&reply)
                && reply["available"] == false
                && reply["reason"] == "screening"
                && reply["result_id"].is_null()
                && reply.get("descriptor") == Some(&Value::Null)
                && request["pick"]["grid"] == "screening"
            {
                return Ok(reply);
            }
            return Err(BAD.into());
        };
        let layout = (|| -> Reply<Checked> {
            if !check(&reply)
                || reply["available"] != true
                || request["pick"]["grid"] == "screening"
                || !["result_sha256", "metrics_sha256"]
                    .iter()
                    .all(|k| reply[*k].as_str().is_some_and(hash))
            {
                return Err(BAD.into());
            }
            let job = reply["producer_job_id"]
                .as_str()
                .filter(|s| id(s))
                .ok_or(BAD)?;
            let result = reply["result_id"].as_str().filter(|s| id(s)).ok_or(BAD)?;
            if kind == BlockKind::Group {
                let group = serde_json::from_value(request["group"].clone()).map_err(|_| BAD)?;
                GroupLayout::check(d, job, result, group).map(Checked::Group)
            } else {
                Layout::check(d, job, result).map(Checked::Field)
            }
        })();
        self.offer(claim, rid, layout)?;
        Ok(reply)
    }

    pub(crate) async fn paraview_history(
        &self,
        job: &str,
        version: u64,
        expected: &str,
    ) -> Reply<Value> {
        let run = self.completed_run(job)?;
        self.check_mesh_result(job, expected)?;
        let saved = self.rpc("history.open", history_key(job, version)?).await?;
        if !self.authorized(job, &run)
            || saved["job_id"] != job
            || saved["item"]["row_version"] != version
            || saved["result_id"] != expected
            || !["metrics_sha256", "result_sha256"]
                .iter()
                .all(|k| saved[*k].as_str().is_some_and(crate::study::hash))
        {
            return Err("历史记录已变化，请重新打开".into());
        }
        Ok(
            json!({"job_id":job,"expected_result_id":expected,"result_sha256":saved["result_sha256"],"metrics_sha256":saved["metrics_sha256"]}),
        )
    }
    pub async fn describe_group(&mut self, job: &str, result: &str, group: Group) -> Reply<Value> {
        let run = self.completed_run(job)?;
        if run.result_id.as_deref() != Some(result) {
            return Err("物理场与当前结果不匹配".into());
        }
        let claim = self
            .prepare_transfer(
                self.view.clone().unwrap_or_else(|| job.into()),
                BlockKind::Group,
            )
            .await?;
        let desc = self
            .rpc(
                "result.export_field_group",
                json!({
                    "job_id":job, "expected_result_id":result, "group":group
                }),
            )
            .await?;
        let id = desc["resource_id"]
            .as_str()
            .filter(|s| token(s))
            .ok_or("交换标识无效")?;
        let layout = GroupLayout::check(&desc, job, result, group).map(Checked::Group);
        self.offer(
            claim,
            id,
            if self.authorized(job, &run) {
                layout
            } else {
                Err("任务已失效".into())
            },
        )?;
        Ok(desc)
    }
    pub async fn describe_mesh(
        &mut self,
        request: MeshRequest,
        phase: String,
        detail: String,
    ) -> Reply<Value> {
        let mut auth = None;
        let view = self.view.clone().unwrap_or_else(|| "surface".into());
        if !matches!(phase.as_str(), "A" | "B" | "S")
            || !matches!(detail.as_str(), "low" | "medium" | "high")
        {
            return Err("无效的晶格选项".into());
        }
        let (method, params) = match request {
            MeshRequest::Study {
                study_token,
                pick,
                config_sha256,
            } => {
                if !crate::study::hash(&study_token)
                    || !crate::study::hash(&config_sha256)
                    || crate::study::validate(&pick, "Pick").is_err()
                {
                    return Err("研究构型身份无效".into());
                }
                (
                    "geometry.export_study_mesh",
                    json!({"study_token":study_token, "pick":pick, "config_sha256":config_sha256, "phase":phase, "detail":detail}),
                )
            }
            MeshRequest::Config { config } => {
                let config = self.normalize(config, false).await?;
                if config["solver"]["Nz"] == 1 {
                    return Err("二维算例没有三维晶格".into());
                }
                (
                    "geometry.export_lattice_mesh",
                    json!({"config":config,"phase":phase,"detail":detail}),
                )
            }
            MeshRequest::Result {
                job_id,
                result_id,
                field,
            } => {
                auth = Some(self.completed_run(&job_id)?);
                self.check_mesh_result(&job_id, &result_id)?;
                if !matches!(field.as_str(), "Ta" | "Tb" | "Ts") {
                    return Err("晶格与当前结果不匹配".into());
                }
                (
                    "result.export_surface_mesh",
                    json!({"job_id":job_id,"expected_result_id":result_id,"field":field,"phase":phase,"detail":detail}),
                )
            }
        };
        let ticket = if method == "geometry.export_study_mesh" {
            self.ticket_result("export_study_mesh", &params)?
        } else {
            None
        };
        let claim = self.prepare_transfer(view.clone(), BlockKind::Mesh).await?;
        let mut wire = params.clone();
        wire["generation"] = json!(self.generation);
        wire["view_id"] = json!(view);
        wire["epoch"] = json!(*claim.epoch);
        let start = Instant::now();
        let desc = self.rpc(method, wire).await?;
        bench::mark("meshExportRpc", start);
        let id = desc["resource_id"]
            .as_str()
            .filter(|id| token(id))
            .ok_or("交换标识无效")?;
        let layout = MeshLayout::check(&desc, &params).map(Checked::Mesh);
        self.offer(
            claim,
            id,
            if ticket.is_some_and(|rid| desc["study_result_id"] != rid)
                || auth.is_some_and(|run| {
                    !self.authorized(params["job_id"].as_str().unwrap_or_default(), &run)
                })
            {
                Err("任务已失效".into())
            } else {
                layout
            },
        )?;
        Ok(desc)
    }
    pub async fn describe(&mut self, job: &str) -> Reply<Value> {
        let run = self.completed_run(job)?;
        let mut verified = false;
        let result = self.describe_field(job, &run, &mut verified).await;
        if run.archived && !verified {
            let mut state = self.state.recover_lock();
            if state
                .completed
                .get(job)
                .is_some_and(|v| v.order == run.order)
            {
                state.completed.remove(job);
            }
        }
        result
    }
    async fn describe_field(
        &mut self,
        job: &str,
        run: &Arc<CompletedRun>,
        verified: &mut bool,
    ) -> Reply<Value> {
        let converged = run.converged;
        let legacy = run.legacy;
        let inlets_k = run.inlets_k;
        let start = Instant::now();
        let pins = checked_output(&run.output_dir)?;
        let folder = pins.last().ok_or("结果目录无效")?;
        let _h5 = folder.result_file()?;
        // Keep both files stable until the Worker has verified the archive.
        let _metrics = folder.metrics_file()?;
        let report = read_metrics(folder)?;
        let result = report["source_result_id"]
            .as_str()
            .ok_or("指标缺少结果标识")?;
        if run.result_id.as_deref().is_some_and(|id| id != result) {
            return Err("指标与已登记结果不匹配（result.identity_mismatch）".into());
        }
        // Quota and viewport failures do not invalidate the verified file identity.
        *verified = true;
        let claim = self
            .prepare_transfer(
                self.view.clone().unwrap_or_else(|| job.into()),
                BlockKind::Field,
            )
            .await?;
        let design = &report["qualification"]["design"];
        let mut metrics = json!({});
        for k in [
            "Q",
            "dP_A",
            "dP_B",
            "T_out_A",
            "T_out_B",
            "energy_imbalance_rel",
        ] {
            let m = &report["metrics"][k];
            metrics[k] = json!({"unit":m["spec"]["unit"],"value":m["value"],"status":m["status"]});
        }
        let mut engineering_metrics = json!({});
        if let Some(obj) = report["metrics"].as_object() {
            for &k in &crate::harness::comparison::H30_METRICS {
                if let Some(m) = obj.get(k) {
                    engineering_metrics[k] =
                        json!({"unit":m["spec"]["unit"],"value":m["value"],"status":m["status"]});
                }
            }
        }
        bench::mark("metrics", start);
        let start = Instant::now();
        let desc = self
            .rpc(
                "result.export_field_block",
                json!({"job_id":job,"expected_result_id":result}),
            )
            .await?;
        bench::mark("fieldExportRpc", start);
        let start = Instant::now();
        let id = desc["resource_id"]
            .as_str()
            .filter(|s| token(s))
            .ok_or("交换标识无效")?
            .to_owned();
        let layout = Layout::check(&desc, job, result).map(Checked::Field);
        bench::mark("fieldDescriptor", start);
        let layout = layout.and_then(|layout| {
            let mut state = self.state.recover_lock();
            let current = state
                .completed
                .get_mut(job)
                .filter(|old| old.order == run.order)
                .ok_or("任务已失效")?;
            Arc::make_mut(current).result_id = Some(result.into());
            Ok(layout)
        });
        self.offer(claim, &id, layout)?;
        Ok(
            json!({"descriptor":desc,"inletsK":inlets_k,"metrics":metrics,"engineeringMetrics":engineering_metrics,"status":design["status"],"requirements":design["requirements"],"converged":converged,
                  "nuOnlyApplicability":legacy && nu_only_applicability(&report["qualification"],converged)}),
        )
    }
    #[cfg(test)]
    pub async fn consume(&mut self, id: &str, discard: bool) -> Reply<Vec<u8>> {
        self.consume_direct(BlockKind::Field, id, discard).await
    }
    #[cfg(test)]
    pub async fn consume_group(&mut self, id: &str, discard: bool) -> Reply<Vec<u8>> {
        self.consume_direct(BlockKind::Group, id, discard).await
    }
    #[cfg(test)]
    pub async fn consume_mesh(&mut self, id: &str, discard: bool) -> Reply<Vec<u8>> {
        self.consume_direct(BlockKind::Mesh, id, discard).await
    }
    fn result_directory(&self, job_id: Option<&str>) -> Reply<PathBuf> {
        let id = job_id
            .map(str::to_owned)
            .or_else(|| self.job_id())
            .ok_or("尚无已完成结果")?;
        Ok(self.completed_run(&id)?.output_dir.clone())
    }
    pub fn show_files(&self, job_id: Option<&str>) -> Reply<()> {
        let id = job_id.ok_or("请选择已核验的结果")?;
        let path = self.result_directory(Some(id))?;
        let pins = checked_output(&path)?;
        let dir = pins.last().ok_or("结果目录无效")?;
        let _h5 = dir.result_file()?;
        let _metrics = dir.metrics_file()?;
        let report = read_metrics(dir)?;
        if self
            .completed_run(id)?
            .result_id
            .as_deref()
            .is_none_or(|r| report["source_result_id"] != r)
        {
            return Err("指标与已登记结果不匹配".into());
        }
        std::process::Command::new("explorer.exe")
            .arg(path)
            .spawn()
            .map_err(io_error)?;
        Ok(())
    }
    async fn wait_child(&self) -> Reply<()> {
        loop {
            if self
                .child
                .recover_lock()
                .try_wait()
                .map_err(io_error)?
                .is_some()
            {
                return Ok(());
            }
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
    }
    pub async fn confirm_exit(&self) -> Reply<()> {
        self.disconnect();
        timeout(Duration::from_secs(2), self.wait_child())
            .await
            .map_err(|_| OFFLINE)?
    }
    pub async fn shutdown(&self) {
        self.drain();
        *self.exchange.recover_lock() = None;
        let _ = self.readers.wait_zero(Duration::from_secs(2)).await;
        let _ = timeout(Duration::from_secs(7), async {
            let _ = self.rpc("sys.shutdown", json!({})).await;
            self.wait_child().await
        })
        .await;
        let _ = self.confirm_exit().await;
        self._root.reclaim();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn saturated_study_reads_report_retryable_busy() {
        let msg = json!({"error":{"data":{"code":"block.busy"}}});
        for method in ["study.trace", "study.open_design"] {
            let reply = decode(method, msg.clone()).unwrap();
            assert_eq!(reply["study_error"]["code"], "busy");
            assert_eq!(reply["study_error"]["retryable"], true);
        }
    }

    #[test]
    fn public_history_rows_keep_only_known_verification_states() {
        for status in ["ok", "verifying"] {
            let mut row = json!({"check_status":status, "check_reason":"internal", "Q":null});
            public_row(&mut row).unwrap();
            assert_eq!(row, json!({"check_status":status,"Q":null}));
        }
        for status in [json!("other"), json!(true), Value::Null] {
            assert!(public_row(&mut json!({"check_status":status})).is_err());
        }
    }

    #[test]
    fn generation_never_wraps_or_reuses_zero() {
        let counter = AtomicU32::new(u32::MAX - 1);
        assert_eq!(next_generation(&counter).unwrap(), u32::MAX - 1);
        assert!(next_generation(&counter).is_err());
        assert_eq!(counter.load(Ordering::Relaxed), u32::MAX);
    }

    #[test]
    fn early_duplicate_warnings_late_polls_and_terminal_are_monotone() {
        let mut state = JobState {
            report: json!({"warnings":[]}),
            ..Default::default()
        };
        for _ in 0..2 {
            state
                .event(json!({"job_id":"a","seq":2,"type":"warning","data":{"message":"once"}}))
                .unwrap();
        }
        let snapshot = json!({"job_id":"a","state":"running","last_seq":2,"latest":{}});
        let run = state
            .accept(
                json!({"created":true,"job":snapshot}),
                None,
                false,
                Value::Null,
                [1.0, 2.0],
                Default::default(),
                None,
            )
            .unwrap();
        assert_eq!(run["warnings"].as_array().unwrap().len(), 1);
        for pct in [40, 60] {
            state
                .event(json!({"job_id":"a","after_seq":2,"type":"progress","data":{"percent":pct}}))
                .unwrap();
        }
        let result = state
            .merge_control("a", "status", 0, snapshot.clone())
            .unwrap();
        assert_eq!(result["progress"], 60);
        state
            .merge_control(
                "a",
                "cancel",
                2,
                json!({"job_id":"a","last_seq":3,"state":"cancelled","latest":{}}),
            )
            .unwrap();
        let terminal = state.merge_control("a", "status", 0, snapshot).unwrap();
        assert_eq!(terminal["state"], "cancelled");
        assert!(terminal["progress"].is_null());
    }

    #[tokio::test]
    async fn dropped_preflight_releases_reservation_but_inflight_write_keeps_it() {
        let session = crate::Session::default();
        let worker = mock_worker();
        let generation = worker.generation;
        session
            .active_generation
            .store(generation, Ordering::Release);
        *session.worker.lock().await = Some(worker.clone());
        let mut w = session.current(generation).await.unwrap();
        session.reserve_run(generation, RUNNING_CLOSE).unwrap();
        session.set_prompt(generation + 1, None);
        assert_eq!(session.prompt_text(), Some(RUNNING_CLOSE));
        let snap = json!({"parent":{"job_id":uuid().unwrap(),"row_version":1}});
        tokio::select! {
            biased;
            _=w.report_submit("key","thread","hash",&snap,None)=>panic!("expected preflight to wait"),
            _=std::future::ready(())=>{}
        }
        assert!(!session.sweep.recover_lock().occupied());
        let permit = session.begin(&mut w, Mutation::History).unwrap();
        tokio::select! {
            biased;
            _=w.rpc("history.rebuild",json!({}))=>panic!("expected a pending write"),
            _=std::future::ready(())=>{}
        }
        drop(permit);
        assert!(session.begin(&mut w, Mutation::Run).is_err());
        worker.disconnect();
        timeout(Duration::from_secs(2), async {
            while session.sweep.recover_lock().occupied() {
                tokio::task::yield_now().await;
            }
        })
        .await
        .unwrap();
    }

    #[tokio::test]
    async fn two_mutations_race_then_close_freezes_and_stops_only_the_original_owner() {
        let session = crate::Session::default();
        let worker = mock_worker();
        let generation = worker.generation;
        session
            .active_generation
            .store(generation, Ordering::Release);
        *session.worker.lock().await = Some(worker.clone());
        let barrier = std::sync::Barrier::new(2);
        std::thread::scope(|scope| {
            let tasks = [Mutation::Run, Mutation::Settings].map(|kind| {
                let mut w = worker.clone();
                let barrier = &barrier;
                let session = &session;
                scope.spawn(move || {
                    barrier.wait();
                    let reservation = session.begin(&mut w, kind);
                    barrier.wait();
                    reservation.is_ok()
                })
            });
            assert_eq!(
                tasks
                    .into_iter()
                    .filter_map(|t| t.join().ok())
                    .filter(|&v| v)
                    .count(),
                1
            );
        });
        let mut w = worker.clone();
        let first = session.begin(&mut w, Mutation::Resume).unwrap();
        let stale = first.ticket.clone();
        drop(first);
        let live = session.begin(&mut w, Mutation::Run).unwrap();
        {
            let mut gate = session.sweep.recover_lock();
            assert!(!gate.release(&stale));
            gate.freeze_for_close();
            assert!(gate
                .reserve(generation, Mutation::Study, "blocked".into(), None)
                .is_err());
            gate.unfreeze_after_cancel_close();
            assert!(gate.owner.as_ref().unwrap().matches(&live.ticket));
            gate.freeze_for_close();
            let owner = gate.owner.as_mut().unwrap();
            owner.phase = OwnerPhase::Submitting;
            owner.stop_deadline = Some(tokio::time::Instant::now() + Duration::from_millis(50));
        }
        session.close_owner(stale).await;
        assert!(worker.alive());
        session.close_owner(live.ticket.clone()).await;
        assert!(!worker.alive());
        assert!(session.sweep.recover_lock().owner.is_none());
    }

    #[test]
    fn only_the_host_worker_starts_with_single_thread_limits() {
        let command =
            python_command(std::ffi::OsStr::new("python.exe"), &std::env::temp_dir()).unwrap();
        let env: HashMap<_, _> = command.as_std().get_envs().collect();
        for key in ["OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "OMP_NUM_THREADS"] {
            assert_eq!(
                env[std::ffi::OsStr::new(key)],
                Some(std::ffi::OsStr::new("1"))
            );
        }
    }
    #[tokio::test]
    async fn old_study_ops_do_not_enable_build() {
        let mut w = mock_worker();
        let old = [
            "study.caps",
            "study.submit",
            "study.lookup",
            "study.control",
            "study.status",
            "study.publish_ack",
        ];
        w.study_ops = old.iter().map(|s| s.to_string()).collect();
        assert!(!w.supports_ntop());
        for op in [
            "study.ntop_bind",
            "study.ntop_publish_ack",
            "study.ntop_recover",
        ] {
            assert!(!w.supports_ntop());
            w.study_ops.push(op.into());
        }
        assert!(w.supports_ntop());
    }

    pub(super) fn mock_worker() -> Worker {
        let dir = paths().v1.join("tmp");
        fs::create_dir_all(&dir).unwrap();
        let child = Command::new("cmd.exe")
            .args(["/d", "/q", "/c", "for /l %i in (1,1,128) do @pause >nul"])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .kill_on_drop(true)
            .spawn()
            .unwrap();
        let w = Worker::attach(
            child,
            &Watch::default(),
            dir.clone(),
            Pinned::new(dir.clone()).unwrap(),
        )
        .unwrap();
        *w.exchange.recover_lock() = Some(Arc::new(Pinned::new(dir).unwrap()));
        w
    }
    #[tokio::test]
    async fn shutdown_releases_pinned_exchange_session_dir_for_reclaim() {
        let root = std::env::temp_dir().join(format!("tm1-ex-{}", uuid().unwrap()));
        let token = "0123456789abcdef0123456789abcdef";
        let session = root.join(token);
        fs::create_dir_all(&session).unwrap();
        let child = Command::new("cmd")
            .args(["/C", "exit", "0"])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .kill_on_drop(true)
            .spawn()
            .unwrap();
        let pinned_root = Pinned::new(root.clone()).unwrap();
        let pinned_session = pinned_root.session(token).unwrap();
        let w = Worker::attach(child, &Watch::default(), root.clone(), pinned_root).unwrap();
        *w.exchange.recover_lock() = Some(Arc::new(pinned_session));
        w.shutdown().await;
        assert!(w.exchange.recover_lock().is_none());
        w._root.reclaim_entries();
        assert!(
            !session.exists(),
            "exchange session dir should be reclaimed after shutdown"
        );
        let _ = fs::remove_dir_all(&root);
    }
    #[tokio::test]
    async fn shutdown_waits_for_inflight_reader_before_reclaim() {
        let root = std::env::temp_dir().join(format!("tm1-ex-read-{}", uuid().unwrap()));
        let token = "1123456789abcdef0123456789abcdef";
        let session = root.join(token);
        fs::create_dir_all(&session).unwrap();
        fs::write(session.join("session.lock"), [0u8]).unwrap();
        let payload = session.join(format!("{token}.bin"));
        fs::write(&payload, [7u8; 64]).unwrap();
        let child = Command::new("cmd")
            .args(["/C", "exit", "0"])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .kill_on_drop(true)
            .spawn()
            .unwrap();
        let pinned_root = Pinned::new(root.clone()).unwrap();
        let pinned_session = pinned_root.session(token).unwrap();
        let w = Worker::attach(child, &Watch::default(), root.clone(), pinned_root).unwrap();
        *w.exchange.recover_lock() = Some(Arc::new(pinned_session));
        // Hold a real read-only handle (without FILE_SHARE_DELETE) and active reader guard across shutdown entry.
        let guard = w.readers.enter();
        let handle = {
            use std::os::windows::fs::OpenOptionsExt;
            use windows_sys::Win32::Storage::FileSystem::FILE_SHARE_READ;
            fs::OpenOptions::new()
                .read(true)
                .share_mode(FILE_SHARE_READ)
                .open(&payload)
                .unwrap()
        };
        let release = tokio::spawn(async move {
            tokio::time::sleep(Duration::from_millis(120)).await;
            drop(handle);
            drop(guard);
        });
        let started = Instant::now();
        w.shutdown().await;
        release.await.unwrap();
        assert!(started.elapsed() >= Duration::from_millis(100));
        w._root.reclaim_entries();
        assert!(
            !session.exists(),
            "session dir should be reclaimed cleanly once in-flight reader closes"
        );
        let _ = fs::remove_dir_all(&root);
    }
    #[tokio::test]
    async fn job_progress_is_bound_to_new_samples_and_the_locked_job() {
        let mut w = mock_worker();
        let mut job = json!({"job_id":"current","state":"running","runtime":{
            "job_id":"current","attempt_no":2,"mode":"manual","cpu_limit":4,"stage":"solving"
        },"last_seq":8,"pause_requested":true,"cancel_requested":false,
        "latest":{"outer_iteration":{"job_id":"current","data":{"index":3,"max":20}}}});
        w.state.recover_lock().receive_job(job.clone());
        w.state.recover_lock().job_updated -= Duration::from_millis(2400);
        w.state.recover_lock().receive_job(job.clone());
        let runtime = &w.state.recover_lock().status()["runtime"];
        assert_eq!(runtime["outer_iteration"], 3);
        assert_eq!(runtime["outer_max"], 20);
        assert_eq!(runtime["seq"], 8);
        assert_eq!(runtime["pause_requested"], true);
        assert_eq!(runtime["cancel_requested"], false);
        assert!(runtime["worker_updated_ms"].as_u64().unwrap() >= 2400);
        let before = w.state.recover_lock().job_updated;
        job["latest"]["outer_iteration"]["data"]["index"] = json!(4);
        w.state.recover_lock().receive_job(job.clone());
        assert!(w.state.recover_lock().job_updated > before);
        assert_eq!(
            w.state.recover_lock().status()["runtime"]["outer_iteration"],
            4
        );
        for action in ["status", "pause", "cancel", "resume", "detach"] {
            assert!(w
                .control(action, Some("old".into()))
                .await
                .unwrap_err()
                .contains("冲突"));
        }
        assert_eq!(w.transport.sequence(), 0);
        assert_eq!(w.state.recover_lock().job, job);
        for index in [json!(0), json!(21), json!("4")] {
            job["latest"]["outer_iteration"]["data"]["index"] = index;
            assert!(job_runtime(&job).unwrap().get("outer_iteration").is_none());
        }
        job["latest"]["outer_iteration"] = json!({"job_id":"old","data":{"index":4,"max":20}});
        assert!(job_runtime(&job).unwrap().get("outer_max").is_none());
    }
    #[tokio::test]
    async fn terminal_control_reply_preserves_the_first_poll_age() {
        let mut w = mock_worker();
        for action in ["pause", "cancel"] {
            w.state
                .recover_lock()
                .receive_job(json!({"job_id":"j","state":"completed","runtime":{
                    "job_id":"j","attempt_no":1,"stage":"completed","cpu_limit":8,"mode":"auto",
                    "ready_age_ms":2,"result_id":"result"
                }}));
            let reply = w.control(action, Some("j".into())).await.unwrap();
            assert_eq!(reply["state"], "completed");
            assert!(reply["runtime"]["ready_age_ms"].as_f64().unwrap() >= 2.);
            w.state.recover_lock().job_updated -= Duration::from_millis(100);
            assert!(w.control("status", Some("old".into())).await.is_err());
            let poll = w.control("status", Some("j".into())).await.unwrap();
            assert!(poll["runtime"]["ready_age_ms"].as_f64().unwrap() >= 102.);
            let next = w.control("status", None).await.unwrap();
            assert!(next["runtime"].get("ready_age_ms").is_none());
            assert_eq!(next["runtime"]["result_id"], "result");
        }
    }
    #[test]
    fn targeted_history_restricts_rows_and_preserves_attempts() {
        let id = uuid().unwrap();
        let root = uuid().unwrap();
        let ids = history_ids(vec![id.clone(); 64]).unwrap();
        assert_eq!(ids.len(), 1);
        assert!(history_ids(vec![id.clone(); 65]).is_err());
        assert!(history_ids(vec!["../".into()]).is_err());
        let mut rows = json!({});
        rows[&id] = json!({"job_id":id,"root_job_id":root,"row_version":7,"attempt_no":3,
                           "hidden":true,"label":"C:/case","source_ref":"private"});
        let public = public_entries(rows.clone(), &ids).unwrap();
        assert_eq!(
            public[&id],
            json!({"job_id":id,"root_job_id":root,"row_version":7,
                                    "attempt_no":3,"hidden":true,"label":"本机算例"})
        );
        assert!(public_entries(rows.clone(), &[]).is_err());
        rows[&id]["job_id"] = json!(root);
        assert!(public_entries(rows, &ids).is_err());
        assert_eq!(public_entries(json!({}), &ids).unwrap(), json!({}));
    }
    #[test]
    fn mesh_reasons_come_from_limit_fields() {
        for (details, reason) in [
            (json!({"limit_sample_points":4000000}), "sampling"),
            (
                json!({"max_triangles":4000000,"max_vertices":2500000}),
                "geometry",
            ),
            (json!({"limit_bytes":123}), "geometry"),
        ] {
            assert_eq!(
                mesh_limit_message(&details),
                format!("晶格网格超过上限，请降低精细度（mesh.too_large · {reason}）")
            );
        }
        assert_eq!(
            mesh_limit_message(&json!({"field":"private"})),
            "晶格网格超过上限，请降低精细度（mesh.too_large）"
        );
    }
    #[tokio::test]
    async fn editor_flows_follow_the_revision_and_stay_out_of_submit() {
        let mut w = mock_worker();
        let snapshot = json!({"config":{},"resolved":{},"report":{},"grid":{}});
        let plain = w
            .store_preview(snapshot.clone(), None, 5, false, 0)
            .unwrap();
        assert!(plain.get("flows").is_none());
        let flows =
            json!({"u_A_mps":2.,"u_B_mps":1.,"mass_flow_A_kg_s":0.1,"mass_flow_B_kg_s":0.2});
        let trial = w
            .store_preview(snapshot.clone(), Some(flows), 6, true, 0)
            .unwrap();
        assert_eq!(trial["revision"], 6);
        assert_eq!(trial["flows"]["revision"], 6);
        assert_eq!(trial["flows"]["mass_flow_B_kg_s"], 0.2);
        assert_eq!(w.preview_slot(false), Some((5, snapshot.clone())));
        w.apply_preview(6).unwrap();
        assert_eq!(w.preview_slot(false), Some((6, snapshot)));
    }
    #[tokio::test]
    async fn only_the_worker_response_carries_ready_age() {
        let mut w = mock_worker();
        w.state.recover_lock().job = json!({"job_id":"j","state":"completed","runtime":{
            "job_id":"j","attempt_no":1,"stage":"completed","cpu_limit":8,"mode":"auto",
            "solve_ms":40,"postprocess_ms":12,"ready_age_ms":2
        }});
        assert_eq!(
            w.state.recover_lock().status()["runtime"]["ready_age_ms"],
            2
        );
        let cached = w.control("status", None).await.unwrap();
        assert!(cached["runtime"].get("ready_age_ms").is_none());
        assert_eq!(cached["runtime"]["solve_ms"], 40);
    }
    #[tokio::test]
    async fn stale_generation_cannot_access_replacement() {
        let session = crate::Session::default();
        let old = mock_worker();
        let id = old.generation;
        *session.worker.lock().await = Some(old);
        assert!(session.current(id).await.is_ok());
        let new = mock_worker();
        let next = new.generation;
        *session.worker.lock().await = Some(new);
        assert!(session.current(id).await.is_err());
        assert!(session.current(next).await.is_ok());
    }
    fn complete(w: &mut Worker, id: &str, converged: bool) {
        w.state.recover_lock().inlets_k = Some(inlets(&fixture("air-3d")).unwrap());
        w.state.recover_lock().job =
            json!({"job_id":id,"state":"completed","summary":{"converged":converged}});
        w.state.recover_lock().out = w.session.join(id);
        w.state.recover_lock().status();
        Arc::make_mut(w.state.recover_lock().completed.get_mut(id).unwrap()).result_id =
            Some(format!("result-{id}"));
        w.state.recover_lock().status();
    }
    #[tokio::test]
    async fn finite_history_registry_rejects_untrusted_locations() {
        let mut w = mock_worker();
        for n in 1..=10 {
            complete(&mut w, &format!("job-{n}"), true);
        }
        assert_eq!(w.state.recover_lock().completed.len(), 8);
        assert!(w.completed_run("job-1").is_err());
        assert!(w.completed_run("job-10").is_ok());
        let id = uuid().unwrap();
        for sid in [
            "..",
            "C:/tmp",
            "a-1",
            &format!("{id}-3:1"),
            &format!("{id}-0"),
        ] {
            assert!(archive_path(&json!({"session_id":sid,"request_id":id})).is_err());
        }
        assert!(
            archive_path(&json!({"session_id":format!("{id}-123"),"request_id":"../a"})).is_err()
        );
    }
    #[tokio::test]
    async fn completed_runs_are_bound_to_their_own_directory_and_identity() {
        let mut w = mock_worker();
        assert!(w.result_directory(None).is_err());
        complete(&mut w, "first", true);
        complete(&mut w, "second", false);
        assert_eq!(w.result_directory(None).unwrap(), w.session.join("second"));
        assert!(w.show_files(Some("unknown")).is_err());
        assert!(w.describe("unknown").await.is_err());
        assert!(w.check_mesh_result("unknown", "result-first").is_err());
        assert!(w.check_mesh_result("first", "result-second").is_err());
        for state in ["running", "paused", "cancelled", "failed"] {
            w.state.recover_lock().job = json!({"job_id":"third","state":state});
            w.state.recover_lock().status();
            assert_eq!(w.state.recover_lock().completed.len(), 2);
            assert!(w.completed_run("first").unwrap().converged);
            assert!(!w.completed_run("second").unwrap().converged);
            assert_eq!(
                w.result_directory(Some("first")).unwrap(),
                w.session.join("first")
            );
            w.check_mesh_result("first", "result-first").unwrap();
            if state == "running" {
                assert!(!w.describe("first").await.unwrap_err().contains("计算中"));
            }
        }
    }
    #[tokio::test]
    async fn submitted_and_resumed_runs_keep_their_inlets() {
        let mut w = mock_worker();
        complete(&mut w, "first", true);
        let mut cfg = fixture("air-3d");
        cfg["fluid_A"]["T_in_K"] = json!(392.75);
        w.state.recover_lock().inlets_k = Some(inlets(&cfg).unwrap());
        w.state.recover_lock().resume_origin = Some(ResumeOrigin::Archive);
        w.state.recover_lock().job = json!({"job_id":"resumed","state":"completed"});
        w.state.recover_lock().status();
        assert_eq!(
            w.state.recover_lock().completed["first"].inlets_k,
            [422., 322.]
        );
        assert_eq!(
            w.state.recover_lock().completed["resumed"].inlets_k,
            [392.75, 322.]
        );
    }
    #[tokio::test]
    async fn replay_checks_inlets_before_preview() {
        let mut w = mock_worker();
        for value in [Value::Null, json!("300"), json!(0), json!(-1)] {
            let mut cfg = fixture("shanghai-3d");
            cfg["fluid_B"]["T_in_K"] = value;
            *w.replay.recover_lock() = Some(json!({"args":{"config":cfg}}));
            assert_eq!(w.replay().await.unwrap_err(), "入口温度无效");
        }
    }
    #[tokio::test]
    async fn failed_resume_keeps_the_previous_checkpoint() {
        let mut w = mock_worker();
        complete(&mut w, "old", true);
        for state in ["failed", "cancelled", "interrupted"] {
            w.state.recover_lock().job = json!({"job_id":"child","state":state});
            w.state.recover_lock().resume_origin = Some(ResumeOrigin::Draft {
                parent: json!({"state":"paused","job_id":"original","outputs":{"checkpoint":"saved.h5"}}),
                out: PathBuf::from("run-original"),
                child: "child".into(),
            });
            let terminal = w.state.recover_lock().status();
            assert_eq!(terminal["id"], "child");
            assert_eq!(terminal["state"], state);
            assert_eq!(terminal["recovery"]["reason"], state);
            assert_eq!(terminal["recovery"]["parent"]["id"], "original");
            assert_eq!(terminal["recovery"]["parent"]["state"], "paused");
            assert_eq!(w.close_prompt(), Some(PAUSED_CLOSE));
            assert_eq!(
                w.state.recover_lock().job["outputs"]["checkpoint"],
                "saved.h5"
            );
            assert_eq!(w.state.recover_lock().out, PathBuf::from("run-original"));
            assert_eq!(
                w.control("status", Some("child".into())).await.unwrap(),
                terminal
            );
            assert!(w.control("detach", Some("child".into())).await.is_err());
            w.control("detach", Some("original".into())).await.unwrap();
            assert!(w.control("status", Some("child".into())).await.is_err());
            assert_eq!(w.close_prompt(), None);
            w.state.recover_lock().resume_origin = Some(ResumeOrigin::Archive);
            w.state.recover_lock().job = json!({"job_id":"child","state":state});
            assert_eq!(w.state.recover_lock().status()["resumeFailed"], true);
            assert_eq!(w.close_prompt(), None);
        }
        w.check_mesh_result("old", "result-old").unwrap();
    }
    #[tokio::test]
    async fn timeout_and_exit_retire_handles() {
        for exit in [true, false] {
            let mut w = mock_worker();
            w.handles
                .recover_lock()
                .insert_test("f", Checked::Field(Layout::default()));
            w.handles
                .recover_lock()
                .insert_test("g", Checked::Group(GroupLayout::default()));
            w.handles
                .recover_lock()
                .insert_test("m", Checked::Mesh(MeshLayout::default()));
            complete(&mut w, "old", true);
            w.state.recover_lock().job = json!({"state":"running"});
            if exit {
                w.confirm_exit().await.unwrap();
                assert!(!w.alive())
            } else {
                w.deadline = Duration::from_millis(1);
                let error = w.rpc("history.submit", json!({})).await.unwrap_err();
                assert!(
                    error.starts_with(OFFLINE) && error.contains("超时"),
                    "{error}"
                )
            }
            assert!(!w.transport.alive() && w.handles.recover_lock().empty());
            {
                let state = w.state.recover_lock();
                assert!(state.completed.is_empty() && state.job.is_null());
            }
            assert!(!w.alive());
            assert!(w.rpc("history.submit", json!({})).await.is_err());
            for worker in [&mut w, &mut mock_worker()] {
                assert!(worker.describe("old").await.is_err());
                assert!(worker.check_mesh_result("old", "result").is_err());
                assert!(worker.show_files(Some("old")).is_err());
            }
        }
    }
    #[test]
    fn isolated_handles() {
        let mut handles = transfer::Handles::new(7);
        handles.insert_test("field", Checked::Field(Layout::default()));
        handles.insert_test("group", Checked::Group(GroupLayout::default()));
        handles.insert_test("mesh", Checked::Mesh(MeshLayout::default()));
        assert!(handles.begin(BlockKind::Mesh, "field").is_err());
        assert!(handles.begin(BlockKind::Group, "group").is_ok());
        assert!(handles.begin(BlockKind::Group, "group").is_err());
        assert!(handles.begin(BlockKind::Mesh, "mesh").is_ok());
        assert!(handles.begin(BlockKind::Field, "field").is_err());
        handles.remove("mesh");
        assert!(handles.begin(BlockKind::Field, "field").is_ok());
        assert!(handles.reserve("field").is_err());
    }
    #[test]
    fn gas_diagnostics_keep_the_phase_and_reason() {
        let depth = json!({"message":"mass_flow_kg_s requires a positive geometry.Lz_m.", "details":{"field":"geometry.Lz_m"}});
        assert!(diagnostic(&depth, false).contains("物理深度"));
        let error = json!({"code":"input.invalid","message":"sCO2 pressure","details":{"side":"B","field":"fluid_B.P_in_Pa","bounds":[7900000,16000000],"causes":[{"code":"stage.invalid_input","message":"HEOS"}]}});
        let text = diagnostic(&error, false);
        for value in [
            "请求校验",
            "input.invalid",
            "sCO₂",
            "流体 B",
            "fluid_B.P_in_Pa",
            "7900000",
            "16000000",
            "stage.invalid_input",
            "HEOS",
        ] {
            assert!(text.contains(value), "{text}");
        }
        let text = diagnostic(
            &json!({"code":"stage.invalid_input","message":"CO2 requires a stable single-phase PT state"}),
            true,
        );
        assert!(text.contains("求解期间") && text.contains("饱和、两相或临界点"));
    }
}
