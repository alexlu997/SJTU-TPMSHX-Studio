//! Export only revalidated metrics and bounded raster images.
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
