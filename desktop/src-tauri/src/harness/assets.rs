//! A figure names an earlier fact set. The client never supplies a file name.
use super::{document, events::sha256, journal::Summary, IO};
use crate::{
    block::Pinned,
    engine::Reply,
    workspace::{directory, pin_chain},
};
use serde::Deserialize;
use serde_json::{json, Value};
use std::{fs, path::Path};
pub const BAD: &str = "场图身份或视图参数无效";
const DAMAGED: &str = "场图缺失或已损坏，请重新生成";
pub(super) fn digest(data: &[u8]) -> Reply<String> {
    Ok(sha256(data)?.iter().map(|b| format!("{b:02x}")).collect())
}
fn hex(s: &str) -> bool {
    s.len() == 64
        && s.bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct View {
    format: String,
    render_version: u8,
    axes: String,
    quantity: String,
    phase: u8,
    domain: u8,
    mode: u8,
    detail: u8,
    ports: bool,
    arrows: bool,
    smooth: bool,
    map: String,
    independent: bool,
    limits: [f64; 2],
    k: usize,
    z_m: Option<f64>,
    axis: u8,
    fraction: f64,
    camera: String,
    zoom: f64,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Figure {
    format: String,
    pub evidence_seq: u64,
    pub column: usize,
    pub fact_set_id: String,
    view: Value,
    pub request_key: String,
    png_sha256: String,
    width: usize,
    height: usize,
    bytes: usize,
}

fn key(set: &Value, col: usize, view: &Value, w: usize, h: usize) -> Reply<String> {
    let run = set["runs"].get(col).ok_or(BAD)?;
    let v: View = serde_json::from_value(view.clone()).map_err(|_| BAD)?;
    let dim3 = run["dimension"] == 3;
    let temp = v.quantity == "temperature";
    let layers = if dim3 {
        run["actual_shape"][2].as_u64().ok_or(BAD)? as usize
    } else {
        1
    };
    if v.format != "ViewSpec/v1"
        || v.render_version != 1
        || !hex(&v.axes)
        || !matches!(v.quantity.as_str(), "temperature" | "pressure" | "speed")
        || v.phase > if temp { 2 } else { 1 }
        || v.domain > 2
        || v.mode > 3
        || !dim3 && v.mode != 3
        || v.detail > 2
        || v.k >= layers
        || dim3 != v.z_m.is_some()
        || v.z_m.is_some_and(|z| z < 0.)
        || v.axis > 2
        || !(0.0..=1.0).contains(&v.fraction)
        || v.zoom != 1.0
        || !matches!(v.camera.as_str(), "iso" | "reset")
        || !matches!(
            v.map.as_str(),
            "Turbo" | "Plasma" | "Coolwarm" | "Viridis" | "Inferno"
        )
        || v.arrows
        || !v.ports
        || !v.independent
        || (v.smooth && v.mode != 3)
        || v.limits[0] > v.limits[1]
        || !(1..=4096).contains(&w)
        || !(1..=4096).contains(&h)
        || w * h > 8_000_000
    {
        return Err(BAD.into());
    }
    digest(
        &serde_json::to_vec(&json!([
            set["id"],
            col,
            run["result_id"],
            run["result_sha256"],
            run["metrics_sha256"],
            run["axes_sha256"],
            view,
            w,
            h
        ]))
        .map_err(|_| BAD)?,
    )
}
pub fn parse(row: &Summary, event: &Value) -> Reply<Figure> {
    let f: Figure = serde_json::from_value(event.clone()).map_err(|_| BAD)?;
    let set = document::lookup(row, f.evidence_seq)?;
    if f.format != "Figure/v1"
        || f.fact_set_id != set["id"]
        || !hex(&f.png_sha256)
        || !(45..=16 << 20).contains(&f.bytes)
        || key(&set, f.column, &f.view, f.width, f.height)? != f.request_key
    {
        return Err(BAD.into());
    }
    Ok(f)
}

pub fn prepare(set: &Value, column: usize, view: Value, bytes: &[u8]) -> Reply<Value> {
    crate::result_export::png(bytes)?;
    let w = u32::from_be_bytes(bytes[16..20].try_into().unwrap()) as usize;
    let h = u32::from_be_bytes(bytes[20..24].try_into().unwrap()) as usize;
    let request_key = key(set, column, &view, w, h)?;
    Ok(
        json!({"format":"Figure/v1","fact_set_id":set["id"],"column":column,"evidence_seq":set["seq"],
        "request_key":request_key,"png_sha256":digest(bytes)?,"width":w,"height":h,"bytes":bytes.len(),"view":view}),
    )
}

fn verified(pin: &Pinned, f: &Figure) -> Reply<Vec<u8>> {
    let bytes = pin
        .read(&format!("{}.png", f.png_sha256), f.bytes)
        .map_err(|_| DAMAGED)?;
    if digest(&bytes)? != f.png_sha256
        || word(&bytes[16..20]) != f.width
        || word(&bytes[20..24]) != f.height
    {
        return Err(DAMAGED.into());
    }
    Ok(bytes)
}
fn word(b: &[u8]) -> usize {
    u32::from_be_bytes(b.try_into().unwrap()) as usize
}

pub fn read(root: &Path, id: &str, f: &Figure) -> Reply<Vec<u8>> {
    let pins = pin_chain(&root.join(id).join("assets")).map_err(|_| DAMAGED)?;
    let bytes = verified(pins.last().ok_or(DAMAGED)?, f)?;
    crate::result_export::png(&bytes).map_err(|_| DAMAGED)?;
    Ok(bytes)
}
pub fn install(root: &Path, id: &str, f: &Figure, bytes: &[u8]) -> Reply<()> {
    let thread = root.join(id);
    let _pins = pin_chain(&thread)?;
    let path = thread.join("assets");
    let pin = directory(&path)?;
    let name = format!("{}.png", f.png_sha256);
    if path
        .join(&name)
        .symlink_metadata()
        .is_err_and(|e| e.kind() == std::io::ErrorKind::NotFound)
    {
        super::publish(&path, &name, bytes, false)?;
    }
    verified(&pin, f)?;
    Ok(())
}
pub fn check_tree(path: &Path) -> Reply<()> {
    let pin = Pinned::new(path.to_owned())?;
    for entry in fs::read_dir(path).map_err(|_| IO)? {
        let name = entry
            .map_err(|_| IO)?
            .file_name()
            .into_string()
            .map_err(|_| IO)?;
        if !name.strip_suffix(".png").is_some_and(hex) {
            return Err("场图目录含未知文件，已保留整个报告".into());
        }
        // Verify the single link and final name even for a damaged asset.
        pin.check_leaf(&name)?;
    }
    Ok(())
}
#[test]
fn view_boundary() {
    let set = json!({"runs":[{"dimension":2}]});
    let mut v = json!({"format":"ViewSpec/v1","render_version":1,"axes":"f".repeat(64),
        "quantity":"temperature","phase":2,"domain":1,"mode":3,"detail":0,"ports":true,"arrows":false,
        "smooth":false,"map":"Turbo","independent":true,"limits":[0,2],
        "k":0,"z_m":null,"axis":1,"fraction":0.5,"camera":"iso","zoom":1});
    let k = key(&set, 0, &v, 800, 500).unwrap();
    v["limits"] = json!([0, 3]);
    assert_ne!(key(&set, 0, &v, 800, 500).unwrap(), k);
    assert!(key(&set, 1, &v, 800, 500).is_err());
    assert!(key(&set, 0, &v, 4096, 4096).is_err());
    v["quantity"] = json!("speed");
    assert!(key(&set, 0, &v, 800, 500).is_err());
    v["phase"] = json!(0);
    v["path"] = json!("../keep");
    assert!(key(&set, 0, &v, 800, 500).is_err());
}
