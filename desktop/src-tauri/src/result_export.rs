//! Export verified metrics, bounded raster images and streamed ParaView files.
use crate::{
    engine::Reply,
    harness::{comparison, document, facts::Reference},
    save::{self, SaveKind},
    Session,
};
use serde_json::{json, Value};
use std::{ffi::c_void, ptr::null_mut};
use tauri::{State, WebviewWindow};
const BAD: &str = "场图无效、损坏或超过大小限制";
const BUSY: &str = "请先关闭文件对话框";

fn text(v: &Value) -> String {
    match v {
        Value::Null => String::new(),
        Value::String(s) => s.clone(),
        _ => v.to_string(),
    }
}
fn quote(s: &str) -> String {
    let numeric = s.parse::<f64>().is_ok_and(f64::is_finite);
    let prefix = if !numeric
        && s.trim_start()
            .starts_with(['=', '+', '-', '@', '＝', '＋', '－', '＠'])
    {
        "'"
    } else {
        ""
    };
    format!("\"{prefix}{}\"", s.replace('"', "\"\""))
}
fn csv(runs: &[Value]) -> Reply<Vec<u8>> {
    let diff = if runs.len() > 1 {
        comparison::compare(runs)?
    } else {
        Value::Null
    };
    let mut out=String::from("\u{feff}基准,编号,结果ID,维度,拓扑,实际网格,A工质,A入口K,A入口Pa,A速度m/s,A流控,A质量kg/s,B工质,B入口K,B入口Pa,B速度m/s,B流控,B质量kg/s,指标,原值,单位,状态,相对基准差值,差值单位,相对变化%,不可比原因,收敛,物理,适用范围,原始资格,仅Nu超限,桌面核查,差异因素,标定口径,资源SHA256,执行证据SHA256,A侧阻力源,A侧换热,B侧阻力源,B侧换热,标定原因\r\n");
    for (i, r) in runs.iter().enumerate() {
        let shape = r["actual_shape"]
            .as_array()
            .ok_or(BAD)?
            .iter()
            .map(text)
            .collect::<Vec<_>>()
            .join("×");
        let mut fields = vec![
            text(&diff["baseline"]),
            text(&r["number"]),
            text(&r["result_id"]),
            text(&r["dimension"]),
            text(&r["topology"]),
            shape,
        ];
        for side in ["A", "B"] {
            for key in [
                "type",
                "T_in_K",
                "P_in_Pa",
                "u_mps",
                "control",
                "mass_flow_kg_s",
            ] {
                fields.push(text(&r["inlets"][side][key]))
            }
        }
        let factors = diff["columns"][i]["changed_factors"]
            .as_array()
            .map(|a| a.iter().map(text).collect::<Vec<_>>().join("、"))
            .unwrap_or_default();
        let gate = if comparison::eligible(r) {
            "通过计算门槛"
        } else if r["eligibility"] == "rejected" {
            "不可用于设计"
        } else {
            "未核实"
        };
        let calibration = &r["calibration_evidence"];
        let label = crate::harness::facts::physics_label(r);
        let push_row = |out: &mut String,
                        metric_name: &str,
                        val: &Value,
                        unit: &Value,
                        status: &Value,
                        delta: &Value,
                        delta_unit: String,
                        rel_pct: &Value,
                        reason: &Value| {
            let values = [
                metric_name.to_string(),
                text(val),
                text(unit),
                text(status),
                text(delta),
                delta_unit,
                text(rel_pct),
                if diff["grouped_only"] == true {
                    "标定口径不同，仅可分组对照".into()
                } else {
                    text(reason)
                },
                text(&r["converged"]),
                text(&r["physics_ok"]),
                text(&r["applicability_ok"]),
                text(&r["eligibility"]),
                text(&r["nu_only_applicability"]),
                gate.into(),
                factors.clone(),
                label.into(),
                text(&calibration["resources_sha256"]),
                text(&calibration["overall"]["evidence_sha256"]),
                text(&calibration["sides"]["A"]["source_fluid"]),
                text(&calibration["sides"]["A"]["thermal"]["mode"]),
                text(&calibration["sides"]["B"]["source_fluid"]),
                text(&calibration["sides"]["B"]["thermal"]["mode"]),
                text(&calibration["overall"]["reasons"]),
            ];
            out.push_str(
                &fields
                    .iter()
                    .chain(&values)
                    .map(|s| quote(s))
                    .collect::<Vec<_>>()
                    .join(","),
            );
            out.push_str("\r\n");
        };
        for (j, k) in comparison::METRICS.iter().enumerate() {
            let m = &r["metrics"][*k];
            let c = &diff["rows"][j]["cells"][i];
            let delta_unit = if *k == "energy_imbalance_rel" {
                "百分点".into()
            } else {
                text(&m["unit"])
            };
            push_row(
                &mut out,
                k,
                &m["value"],
                &m["unit"],
                &m["status"],
                &c["delta"],
                delta_unit,
                &c["relative_pct"],
                &c["reason"],
            );
        }
        if let Some(metrics_obj) = r["metrics"].as_object() {
            for (j, k) in comparison::H30_METRICS.iter().enumerate() {
                let Some(m) = metrics_obj.get(*k) else {
                    continue;
                };
                let c = &diff["engineering_rows"][j]["cells"][i];
                push_row(
                    &mut out,
                    k,
                    &m["value"],
                    &m["unit"],
                    &m["status"],
                    &c["delta"],
                    text(&m["unit"]),
                    &c["relative_pct"],
                    &c["reason"],
                );
            }
        }
        if runs.len() > 1 {
            for (side, key) in [("A", "PEC_A"), ("B", "PEC_B")] {
                let p = &diff["pec"][side][i];
                if p.is_object() {
                    push_row(
                        &mut out,
                        key,
                        &p["value"],
                        &p["unit"],
                        &p["status"],
                        &Value::Null,
                        String::new(),
                        &Value::Null,
                        &p["reason"],
                    );
                }
            }
        }
    }
    Ok(out.into_bytes())
}

#[tauri::command]
pub async fn export_metrics(
    window: WebviewWindow,
    session: State<'_, Session>,
    generation: u32,
    references: Vec<Reference>,
) -> Reply<Value> {
    let _guard = session.dialog.try_lock().map_err(|_| BUSY)?;
    document::check_refs(&references, 1)?;
    drop(session.current(generation).await?);
    let kind = SaveKind::MetricsCsv;
    let Some(path) = save::choose(&window, true, kind).await? else {
        return Ok(Value::Null);
    };
    let runs = document::read(&session, generation, &references).await?;
    let bytes = csv(&runs)?;
    let _current = session.current(generation).await?;
    save::write(&path, kind, &bytes)?;
    Ok(json!({"label":path.file_name().unwrap().to_string_lossy()}))
}

fn crc(input: &[u8]) -> u32 {
    let mut c = u32::MAX;
    for b in input {
        c ^= *b as u32;
        for _ in 0..8 {
            c = (c >> 1) ^ (0xedb88320 & 0u32.wrapping_sub(c & 1))
        }
    }
    !c
}
fn word(bytes: &[u8]) -> u32 {
    u32::from_be_bytes(bytes[..4].try_into().unwrap())
}
#[path = "png_stream.rs"]
mod png_stream;
pub(crate) fn png(bytes: &[u8]) -> Reply<()> {
    if bytes.len() > 16 << 20 || !bytes.starts_with(b"\x89PNG\r\n\x1a\n") {
        return Err(BAD.into());
    }
    let mut rest = &bytes[8..];
    let mut dims = None;
    let mut data = Vec::new();
    let mut row = 0;
    while rest.len() >= 12 {
        let n = word(rest) as usize;
        if n > rest.len() - 12 || crc(&rest[4..8 + n]) != word(&rest[8 + n..]) {
            return Err(BAD.into());
        }
        let part = &rest[8..8 + n];
        match &rest[4..8] {
            b"IHDR" if dims.is_none() && n == 13 => {
                let (w, h) = (word(part), word(&part[4..]));
                if w == 0
                    || h == 0
                    || w > 4096
                    || h > 4096
                    || w * h > 8_000_000
                    || part[8] != 8
                    || !matches!(part[9], 2 | 6)
                    || part[10..] != [0, 0, 0]
                {
                    return Err(BAD.into());
                }
                row = w as usize * if part[9] == 2 { 3 } else { 4 } + 1;
                dims = Some((w, h))
            }
            b"IDAT" if dims.is_some() => data.extend_from_slice(part),
            b"sRGB" if data.is_empty() && dims.is_some() && n == 1 => {}
            b"pHYs" if data.is_empty() && dims.is_some() && n == 9 => {}
            b"gAMA" if data.is_empty() && dims.is_some() && n == 4 => {}
            b"cHRM" if data.is_empty() && dims.is_some() && n == 32 => {}
            b"IEND" if !data.is_empty() && n == 0 && rest.len() == 12 => {
                let dims = dims.ok_or(BAD)?;
                png_stream::validate(&data, row, dims.1 as usize).ok_or(BAD)?;
                return decode(bytes, dims);
            }
            _ => return Err(BAD.into()),
        }
        rest = &rest[12 + n..];
    }
    Err(BAD.into())
}

// GDI+ reads from a memory stream. Keep the stream alive until the image is gone.
type Ptr = *mut c_void;
#[repr(C)]
struct Startup {
    version: u32,
    callback: Ptr,
    background: i32,
    codecs: i32,
}
#[link(name = "gdiplus")]
extern "system" {
    fn GdiplusStartup(token: *mut usize, input: *const Startup, output: Ptr) -> i32;
    fn GdiplusShutdown(token: usize);
    fn GdipCreateBitmapFromStream(stream: Ptr, bitmap: *mut Ptr) -> i32;
    fn GdipGetImageWidth(image: Ptr, w: *mut u32) -> i32;
    fn GdipGetImageHeight(image: Ptr, h: *mut u32) -> i32;
    fn GdipCreateHBITMAPFromBitmap(bitmap: Ptr, handle: *mut Ptr, bg: u32) -> i32;
    fn GdipDisposeImage(image: Ptr) -> i32;
}
#[link(name = "shlwapi")]
extern "system" {
    fn SHCreateMemStream(data: *const u8, size: u32) -> Ptr;
}
fn decode(b: &[u8], dims: (u32, u32)) -> Reply<()> {
    let mut token = 0;
    let start = Startup {
        version: 1,
        callback: null_mut(),
        background: 0,
        codecs: 1,
    };
    let (mut bitmap, mut handle) = (null_mut(), null_mut());
    let (mut w, mut h) = (0, 0);
    unsafe {
        if GdiplusStartup(&mut token, &start, null_mut()) != 0 {
            return Err(BAD.into());
        }
        let stream = SHCreateMemStream(b.as_ptr(), b.len() as u32);
        let ok = !stream.is_null()
            && GdipCreateBitmapFromStream(stream, &mut bitmap) == 0
            && !bitmap.is_null()
            && GdipGetImageWidth(bitmap, &mut w) == 0
            && GdipGetImageHeight(bitmap, &mut h) == 0
            && (w, h) == dims
            && GdipCreateHBITMAPFromBitmap(bitmap, &mut handle, 0xffffffff) == 0
            && !handle.is_null();
        if !handle.is_null() {
            windows_sys::Win32::Graphics::Gdi::DeleteObject(handle);
        }
        if !bitmap.is_null() {
            GdipDisposeImage(bitmap);
        }
        if !stream.is_null() {
            // IUnknown::Release is the third entry in every IStream vtable.
            let vt = *(stream as *const *const Ptr);
            let release: unsafe extern "system" fn(Ptr) -> u32 = std::mem::transmute(*vt.add(2));
            release(stream);
        }
        GdiplusShutdown(token);
        if !ok {
            return Err(BAD.into());
        }
    }
    Ok(())
}

#[test]
fn decode_all_pixels() {
    let good = [120, 156, 99, 96, 0, 2, 0, 0, 5, 0, 1];
    for idat in [good.as_slice(), b"abc", b"\x78\x9cxxxxxxxxxxxxxxxx"] {
        let mut bytes = b"\x89PNG\r\n\x1a\n".to_vec();
        for (name, part) in [
            (b"IHDR", b"\0\0\0\x01\0\0\0\x01\x08\x06\0\0\0".as_slice()),
            (b"IDAT", idat),
            (b"IEND", b""),
        ] {
            bytes.extend((part.len() as u32).to_be_bytes());
            let offset = bytes.len();
            bytes.extend(name);
            bytes.extend(part);
            bytes.extend(crc(&bytes[offset..]).to_be_bytes());
        }
        assert_eq!(png(&bytes).is_ok(), idat == good, "{idat:?}");
    }
}

#[tauri::command]
pub async fn export_png(
    window: WebviewWindow,
    session: State<'_, Session>,
    request: tauri::ipc::Request<'_>,
) -> Reply<Value> {
    let _guard = session.dialog.try_lock().map_err(|_| BUSY)?;
    let header = |key: &str| {
        request
            .headers()
            .get(key)
            .and_then(|s| s.to_str().ok())
            .ok_or(BAD)
    };
    let generation = header("x-tm1-generation")?
        .parse::<u32>()
        .map_err(|_| BAD)?;
    let r: Reference = serde_json::from_str(header("x-tm1-run")?).map_err(|_| BAD)?;
    if !r.valid() || r.expected_result_id.is_none() {
        return Err(BAD.into());
    }
    drop(session.current(generation).await?);
    let tauri::ipc::InvokeBody::Raw(raw) = request.body() else {
        return Err(BAD.into());
    };
    if raw.len() > 16 << 20 {
        return Err(BAD.into());
    }
    let bytes = raw.clone();
    tauri::async_runtime::spawn_blocking(move || png(&bytes))
        .await
        .map_err(|_| BAD)??;
    let kind = SaveKind::ResultPng;
    let Some(path) = save::choose(&window, true, kind).await? else {
        return Ok(Value::Null);
    };
    let mut worker = session.current(generation).await?;
    r.read(&mut worker).await?;
    save::write(&path, kind, raw)?;
    Ok(json!({"label":path.file_name().unwrap().to_string_lossy()}))
}
#[test]
fn export_boundary() {
    assert_eq!(quote("-2.5"), "\"-2.5\"");
    assert_eq!(quote(" =A1"), "\"' =A1\"");
    assert_eq!(quote("a\",b"), "\"a\"\",b\"");
    for bad in [
        b"".as_slice(),
        b"\x89PNG\r\n\x1a\n",
        b"\x89PNG\r\n\x1a\n\xff\xff\xff\xffIHDRabcd",
    ] {
        assert!(png(bad).is_err())
    }
    assert_eq!(crc(b"123456789"), 0xcbf43926);
    let root = crate::workspace::paths().root.clone();
    for p in [
        root.join("other.csv"),
        std::env::current_exe().unwrap().with_file_name("x.csv"),
        r"\\server\file.csv".into(),
        r"\\?\E:\x.csv".into(),
        root.join("x:stream.csv"),
        root.join("z.csv."),
    ] {
        assert!(save::write(&p, SaveKind::MetricsCsv, b"a").is_err());
    }
}

use crate::{study, RecoverLock};
use tauri::Manager;

#[derive(Clone)]
pub(crate) struct ExportTicket {
    generation: u32,
    caller: String,
    request_id: String,
    cancelled: bool,
    committed: bool,
}

#[derive(serde::Deserialize)]
#[serde(tag = "kind", rename_all = "lowercase", deny_unknown_fields)]
pub(crate) enum ExportSource {
    History {
        job_id: String,
        row_version: u64,
        expected_result_id: String,
    },
    Study {
        study_token: String,
        pick: Value,
        config_sha256: String,
        expected_result_id: String,
    },
}

const STALE: &str = "导出来源已失效或操作已取消";

pub(crate) async fn drain_pending_paraview_release(
    s: &Session,
    w: &crate::engine::Worker,
) -> Reply<()> {
    let pending = {
        let mut slot = s.paraview_pending_release.recover_lock();
        match slot.as_ref() {
            Some((generation, id)) if *generation == w.generation => Some(id.clone()),
            Some(_) => {
                *slot = None;
                None
            }
            None => None,
        }
    };
    if let Some(old_id) = pending {
        w.rpc("result.release_paraview", json!({"request_id": old_id}))
            .await?;
        clear_pending_paraview_release(s, w.generation, &old_id);
    }
    Ok(())
}

pub(crate) fn record_pending_paraview_release(s: &Session, generation: u32, request_id: String) {
    if study::generation_ok(s, generation) {
        *s.paraview_pending_release.recover_lock() = Some((generation, request_id));
    }
}

pub(crate) fn clear_pending_paraview_release(s: &Session, generation: u32, request_id: &str) {
    let mut slot = s.paraview_pending_release.recover_lock();
    if slot
        .as_ref()
        .is_some_and(|(g, id)| *g == generation && id == request_id)
    {
        *slot = None;
    }
}

fn verify_export(s: &Session, t: &ExportTicket) -> Reply<()> {
    if !study::generation_ok(s, t.generation)
        || s.sweep.recover_lock().closing
        || !s
            .paraview
            .recover_lock()
            .as_ref()
            .is_some_and(|a| a.request_id == t.request_id && !a.cancelled)
    {
        return Err(STALE.into());
    }
    Ok(())
}

#[tauri::command]
pub async fn cancel_paraview(
    session: State<'_, Session>,
    generation: u32,
    ticket: String,
) -> Reply<bool> {
    let id = {
        let mut active = session.paraview.recover_lock();
        let Some(t) = active
            .as_mut()
            .filter(|t| t.generation == generation && t.caller == ticket && !t.committed)
        else {
            return Ok(false);
        };
        t.cancelled = true;
        t.request_id.clone()
    };
    session
        .current(generation)
        .await?
        .rpc("result.cancel_paraview", json!({"request_id":id}))
        .await?;
    Ok(true)
}

#[tauri::command]
pub async fn export_paraview(
    window: WebviewWindow,
    generation: u32,
    ticket: String,
    source: ExportSource,
    options: Value,
) -> Reply<Value> {
    if !study::id(&ticket) {
        return Err(STALE.into());
    }
    let state = window.state::<Session>();
    let request = ExportTicket {
        generation,
        caller: ticket,
        request_id: crate::workspace::uuid()?,
        cancelled: false,
        committed: false,
    };
    {
        let mut active = state.paraview.recover_lock();
        if active.is_some() {
            return Err("已有 ParaView 导出正在进行".into());
        }
        *active = Some(request.clone());
    }
    // Keep the export and its cleanup alive if the WebView leaves this panel.
    tokio::spawn(async move {
        let state = window.state::<Session>();
        let result = stage_and_publish(&window, &state, &request, source, options).await;
        *state.paraview.recover_lock() = None;
        result
    })
    .await
    .map_err(|_| "导出任务中断")?
}

struct OfficialVtr {
    role: &'static str,
    grid: Value,
    diagnostic: bool,
}

// A continuous study can use the same Pick shape. Get the role and the grid
// from the committed row before the Worker stages the file.
async fn official_vtr(
    w: &mut crate::engine::Worker,
    request: &Value,
) -> Reply<Option<OfficialVtr>> {
    let pick = &request["pick"];
    if request["options"]["format"] != "vtr"
        || pick["condition_id"] != "base"
        || pick["grid"] != "coarse"
        || pick["variant"] != "field"
    {
        return Ok(None);
    }
    let reply = study::rpc(
        w,
        "study.detail",
        &json!({"v":1,"op":"detail","key":pick["key"]}),
    )
    .await?;
    let detail = &reply["data"];
    let row = &detail["row"];
    if reply["ok"] != true || row["key"] != pick["key"] {
        return Err(STALE.into());
    }
    if row.get("role").is_none()
        && row["source"] != "official"
        && detail.get("certification").is_none()
    {
        return Ok(None);
    }
    let role = match pick["key"]["index"].as_u64() {
        Some(0) => "baseline",
        Some(1) => "candidate",
        _ => return Err(STALE.into()),
    };
    let metric = &detail["metrics"][0];
    if row["source"] != "official"
        || row["role"] != role
        || row["result_id"] != request["expected_result_id"]
        || row["config_sha256"] != request["config_sha256"]
        || metric["result_id"] != row["result_id"]
        || detail["choices"][0]["pick"] != *pick
        || detail["certification"]["states"]["recompute"] != "passed"
    {
        return Err(STALE.into());
    }
    Ok(Some(OfficialVtr {
        role,
        grid: metric["shape"].clone(),
        diagnostic: detail["qualification"]["design"]["eligible"] != true
            || detail["certification"]["design"]["eligible"] != true,
    }))
}

fn verify_receipt(
    receipt: &Value,
    request_id: &str,
    result: &str,
    options: &Value,
    official: Option<&OfficialVtr>,
) -> Reply<(u64, String)> {
    let fields = options["fields"].as_array().ok_or(STALE)?;
    let arrays = receipt["arrays"].as_array().ok_or(STALE)?;
    if receipt["request_id"] != request_id
        || receipt["result_id"] != result
        || receipt["format"] != options["format"]
        || receipt["compression"] != options["compression"]
        || !receipt["source_sha256"].as_str().is_some_and(study::hash)
        || !["points", "cells"]
            .iter()
            .all(|k| receipt[*k].as_u64().is_some_and(|n| n > 0))
        || arrays.len() != fields.len()
        || arrays
            .iter()
            .zip(fields)
            .any(|(item, f)| item["name"] != *f)
    {
        return Err(STALE.into());
    }
    if let Some(expected) = official {
        let grid = &receipt["grid"];
        study::validate(grid, "Grid").map_err(|_| STALE)?;
        let product = |extra: u64| {
            grid.as_array()?.iter().try_fold(1u64, |n, axis| {
                n.checked_mul(axis.as_u64()?.checked_add(extra)?)
            })
        };
        if options["format"] != "vtr"
            || receipt["role"] != expected.role
            || !study::id(result)
            || *grid != expected.grid
            || receipt["cells"].as_u64() != product(0)
            || receipt["points"].as_u64() != product(1)
            || receipt["diagnostic_only"] != expected.diagnostic
            || (if expected.diagnostic {
                receipt["limitation_zh"]
                    != "设计资格未通过或未核实。仅限诊断，禁止用于设计放行或制造。"
            } else {
                receipt.get("limitation_zh").is_some()
            })
        {
            return Err(STALE.into());
        }
        for item in arrays {
            let (unit, components) = match item["name"].as_str() {
                Some("Ta" | "Tb" | "Ts") => ("K", 1),
                Some("P_report_A" | "P_report_B") => ("Pa", 1),
                Some("vmag_A" | "vmag_B") => ("m/s", 1),
                Some("velocity_A" | "velocity_B") => ("m/s", 3),
                Some("L_field_m" | "t_field_m") => ("m", 1),
                _ => return Err(STALE.into()),
            };
            if item["unit"] != unit
                || item["components"] != components
                || item["tuples"] != receipt["cells"]
            {
                return Err(STALE.into());
            }
        }
    } else if ["role", "grid", "diagnostic_only", "limitation_zh"]
        .iter()
        .any(|k| receipt.get(k).is_some())
    {
        return Err(STALE.into());
    }
    let bytes = receipt["bytes"]
        .as_u64()
        .filter(|n| (1..=2 << 30).contains(n))
        .ok_or(STALE)?;
    let hash = receipt["sha256"]
        .as_str()
        .filter(|s| study::hash(s))
        .ok_or(STALE)?;
    Ok((bytes, hash.to_owned()))
}

async fn stage_and_publish(
    window: &WebviewWindow,
    s: &Session,
    t: &ExportTicket,
    source: ExportSource,
    options: Value,
) -> Reply<Value> {
    study::validate(&options, "Paraview").map_err(|_| "导出选项无效")?;
    let fields = options["fields"].as_array().ok_or(STALE)?;
    if fields
        .iter()
        .enumerate()
        .any(|(i, f)| fields[..i].contains(f))
    {
        return Err("请勿重复选择物理场".into());
    }
    let kind = match options["format"].as_str() {
        Some("vtr") => SaveKind::ParaviewVtr,
        Some("vti") => SaveKind::ParaviewVti,
        Some("vtu") => SaveKind::ParaviewVtu,
        _ => return Err("导出格式无效".into()),
    };
    let mut w = s.current(t.generation).await?;
    if let ExportSource::Study { study_token, .. } = &source {
        if w.read_only_token(study_token) {
            return Err("预览票据仅供读取，请先载入研究构型。".into());
        }
    }
    drain_pending_paraview_release(s, &w).await?;
    let target = {
        let _guard = s.dialog.try_lock().map_err(|_| BUSY)?;
        let Some(path) = save::choose(window, true, kind).await? else {
            return Ok(Value::Null);
        };
        save::StreamTarget::new(path, kind)?
    };
    verify_export(s, t)?;
    let (method, params, result, official) = match source {
        ExportSource::History {
            job_id,
            row_version,
            expected_result_id,
        } => {
            let mut p = w
                .paraview_history(&job_id, row_version, &expected_result_id)
                .await?;
            p["request_id"] = json!(t.request_id);
            p["options"] = options.clone();
            study::validate(&p, "ResultExport").map_err(|_| STALE)?;
            ("result.export_paraview", p, expected_result_id, None)
        }
        ExportSource::Study {
            study_token,
            pick,
            config_sha256,
            expected_result_id,
        } => {
            let p = json!({"v":1,"op":"export_paraview","request_id":t.request_id,"study_token":study_token,
              "pick":pick,"config_sha256":config_sha256,"expected_result_id":expected_result_id,"options":options});
            study::validate(&p, "DesignRead").map_err(|_| STALE)?;
            let official = official_vtr(&mut w, &p).await?;
            (
                "study.export_paraview",
                json!({"request":p}),
                expected_result_id,
                official,
            )
        }
    };
    let dir = crate::workspace::paths()
        .v1
        .join("tmp")
        .join(w.study_session()?);
    let pins = crate::workspace::pin_chain(&dir)?;
    if pins.last().ok_or(STALE)?.absolute_name()? != dir {
        return Err(STALE.into());
    }
    verify_export(s, t)?;
    let doc = w.rpc(method, params).await;
    let published = async {
        let mut receipt = doc?;
        verify_export(s, t)?;
        let (bytes, hash) = verify_receipt(
            &receipt,
            &t.request_id,
            &result,
            &options,
            official.as_ref(),
        )?;
        let name = format!("export-{}.{}", t.request_id, kind.info().0);
        receipt["label"] = json!(target.path.file_name().ok_or(STALE)?.to_string_lossy());
        let t = t.clone();
        let app = window.app_handle().clone();
        tokio::task::spawn_blocking(move || {
            let session = app.state::<Session>();
            save::publish_stream(
                pins.last().ok_or(STALE)?,
                &name,
                target,
                bytes,
                &hash,
                || verify_export(&session, &t),
                |file, path| {
                    let _guard = session.publication.blocking_lock();
                    verify_export(&session, &t)?;
                    let mut active = session.paraview.recover_lock();
                    let owner = active
                        .as_mut()
                        .filter(|x| x.request_id == t.request_id && !x.cancelled)
                        .ok_or(STALE)?;
                    save::publish(file, path, false)?;
                    owner.committed = true;
                    Ok(())
                },
            )
        })
        .await
        .map_err(|_| "流式复制中断")??;
        Ok::<_, String>(receipt)
    }
    .await;
    let release = w
        .rpc(
            "result.release_paraview",
            json!({"request_id":t.request_id}),
        )
        .await;
    if release.is_err() {
        record_pending_paraview_release(s, t.generation, t.request_id.clone());
    } else {
        clear_pending_paraview_release(s, t.generation, &t.request_id);
    }
    published.map(|mut receipt| {
        if !release.is_ok_and(|v| v["released"] == true) {
            receipt["warning"] = json!("文件已保存，暂存清理未确认。请勿重复导出。");
        }
        receipt
    })
}

#[cfg(test)]
pub(crate) async fn verify_staged_volume(worker: &crate::engine::Worker, mut request: Value) {
    use crate::workspace::{paths, pin_chain, uuid};
    let rid = uuid().unwrap();
    request["request_id"] = json!(rid);
    request["options"] = json!({"format":"vtr","compression":"none","fields":["Ts","velocity_B"]});
    let (method, params) = if request.get("pick").is_some() {
        request["op"] = json!("export_paraview");
        request["v"] = json!(1);
        study::validate(&request, "DesignRead").unwrap();
        ("study.export_paraview", json!({"request": request.clone()}))
    } else {
        study::validate(&request, "ResultExport").unwrap();
        ("result.export_paraview", request.clone())
    };
    let dir = paths().v1.join("tmp").join(worker.study_session().unwrap());
    let pins = pin_chain(&dir).unwrap();
    let official = official_vtr(&mut worker.clone(), &request).await.unwrap();
    let doc = worker.rpc(method, params).await.unwrap();
    assert_eq!(doc["request_id"], rid);
    verify_receipt(
        &doc,
        &rid,
        request["expected_result_id"].as_str().unwrap(),
        &request["options"],
        official.as_ref(),
    )
    .unwrap();
    let leaf = format!("export-{rid}.vtr");
    let to = crate::block::Pinned::new(std::env::temp_dir())
        .unwrap()
        .absolute_name()
        .unwrap()
        .join(format!("{}.vtr", uuid().unwrap()));
    save::publish_stream(
        pins.last().unwrap(),
        &leaf,
        save::StreamTarget::new(to.clone(), SaveKind::ParaviewVtr).unwrap(),
        doc["bytes"].as_u64().unwrap(),
        doc["sha256"].as_str().unwrap(),
        || Ok(()),
        |f, path| save::publish(f, path, false),
    )
    .unwrap();
    let released = worker
        .rpc("result.release_paraview", json!({"request_id":rid}))
        .await
        .unwrap();
    assert_eq!(released["released"], true);
    assert!(!dir.join(&leaf).exists());
    assert_eq!(to.metadata().unwrap().len(), doc["bytes"].as_u64().unwrap());
    std::fs::remove_file(to).unwrap();

    // Exercise transient paraview.io release failure -> pending drain -> clean next export.
    let rid_retry = uuid().unwrap();
    let mut req_retry = request.clone();
    if req_retry.get("pick").is_some() {
        req_retry["request_id"] = json!(rid_retry);
        let doc2 = worker
            .rpc("study.export_paraview", json!({"request": req_retry}))
            .await
            .unwrap();
        assert_eq!(doc2["request_id"], rid_retry);
    } else {
        req_retry["request_id"] = json!(rid_retry);
        let doc2 = worker
            .rpc("result.export_paraview", req_retry)
            .await
            .unwrap();
        assert_eq!(doc2["request_id"], rid_retry);
    }
    let leaf2 = format!("export-{rid_retry}.vtr");
    let session = Session::default();
    session
        .active_generation
        .store(worker.generation, std::sync::atomic::Ordering::Release);
    {
        use std::os::windows::fs::OpenOptionsExt;
        use windows_sys::Win32::Storage::FileSystem::FILE_SHARE_READ;
        let _hold = std::fs::OpenOptions::new()
            .read(true)
            .share_mode(FILE_SHARE_READ)
            .open(dir.join(&leaf2))
            .unwrap();
        assert!(worker
            .rpc("result.release_paraview", json!({"request_id": rid_retry}))
            .await
            .is_err());
        record_pending_paraview_release(&session, worker.generation, rid_retry.clone());
    }
    drain_pending_paraview_release(&session, worker)
        .await
        .unwrap();
    assert!(session.paraview_pending_release.recover_lock().is_none());
    assert!(!dir.join(&leaf2).exists());
}

#[cfg(test)]
mod paraview_recovery_tests {
    use super::*;
    use std::sync::atomic::Ordering;

    #[test]
    fn official_vtr_requires_matching_role_grid_arrays_and_diagnostic_notice() {
        let rid = crate::workspace::uuid().unwrap();
        let result = crate::workspace::uuid().unwrap();
        let options = json!({"format":"vtr","compression":"zlib","fields":["Ts","velocity_B"]});
        let legacy = json!({"request_id":rid,"result_id":result,"format":"vtr","compression":"zlib",
            "points":175,"cells":96,"bytes":1234,"sha256":"a".repeat(64),"source_sha256":"b".repeat(64),
            "arrays":[{"name":"Ts","unit":"K","components":1,"tuples":96},
                {"name":"velocity_B","unit":"m/s","components":3,"tuples":96}]});
        let verify = |doc: &Value, official: Option<&OfficialVtr>| {
            verify_receipt(doc, &rid, &result, &options, official)
        };
        assert_eq!(verify(&legacy, None).unwrap(), (1234, "a".repeat(64)));
        let mut expected = OfficialVtr {
            role: "candidate",
            grid: json!([6, 4, 4]),
            diagnostic: true,
        };
        assert!(verify(&legacy, Some(&expected)).is_err());
        let mut receipt = legacy.clone();
        receipt["role"] = json!("candidate");
        receipt["grid"] = expected.grid.clone();
        receipt["diagnostic_only"] = json!(true);
        receipt["limitation_zh"] =
            json!("设计资格未通过或未核实。仅限诊断，禁止用于设计放行或制造。");
        assert!(verify(&receipt, None).is_err());
        assert!(verify(&receipt, Some(&expected)).is_ok());
        for (path, value) in [
            ("/role", json!("baseline")),
            ("/role", json!("design")),
            ("/result_id", json!(crate::workspace::uuid().unwrap())),
            ("/request_id", json!(crate::workspace::uuid().unwrap())),
            ("/grid", json!([4, 6, 4])),
            ("/grid", json!([6, 4])),
            ("/cells", json!(95)),
            ("/points", json!(176)),
            ("/arrays/0/name", json!("Ta")),
            ("/arrays/0/unit", json!("C")),
            ("/arrays/1/components", json!(1)),
            ("/arrays/1/tuples", json!(175)),
            ("/diagnostic_only", json!(false)),
            ("/diagnostic_only", json!(1)),
            ("/limitation_zh", json!(" ")),
            ("/sha256", json!("A".repeat(64))),
            ("/bytes", json!(0)),
            ("/bytes", json!(-1)),
        ] {
            let mut bad = receipt.clone();
            *bad.pointer_mut(path).unwrap() = value;
            assert!(verify(&bad, Some(&expected)).is_err(), "{path}");
        }
        for key in [
            "role",
            "grid",
            "arrays",
            "diagnostic_only",
            "limitation_zh",
            "result_id",
            "sha256",
            "bytes",
        ] {
            let mut bad = receipt.clone();
            bad.as_object_mut().unwrap().remove(key);
            assert!(verify(&bad, Some(&expected)).is_err(), "{key}");
        }
        expected.role = "baseline";
        expected.diagnostic = false;
        receipt["role"] = json!("baseline");
        receipt["diagnostic_only"] = json!(false);
        assert!(verify(&receipt, Some(&expected)).is_err());
        receipt.as_object_mut().unwrap().remove("limitation_zh");
        assert!(verify(&receipt, Some(&expected)).is_ok());
    }

    #[test]
    fn pending_paraview_release_is_generation_scoped_and_cleared_on_retire() {
        let session = Session::default();
        session.active_generation.store(7, Ordering::Release);
        record_pending_paraview_release(&session, 6, "stale-id".into());
        assert!(session.paraview_pending_release.recover_lock().is_none());
        record_pending_paraview_release(&session, 7, "gen7-id".into());
        assert_eq!(
            session.paraview_pending_release.recover_lock().as_ref(),
            Some(&(7, "gen7-id".to_owned()))
        );
        clear_pending_paraview_release(&session, 7, "other-id");
        assert!(session.paraview_pending_release.recover_lock().is_some());
        session.retired(7);
        assert!(session.paraview_pending_release.recover_lock().is_none());
    }
}
