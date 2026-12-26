//! The same seven plots drive the UI, standalone files and report blocks.
use super::{
    assets, comparison, sweep,
    sweep_data::{Key, METRICS},
};
use crate::{engine::Reply, save::SaveKind};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::BTreeSet;

const BAD: &str = "扫描图不可用，请检查选点及单位并刷新";
#[derive(Clone, Deserialize, Serialize, PartialEq, Eq, Hash)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub enum Choice {
    Trend { metric: String },
    Tradeoff { pressure_side: String },
}
impl Choice {
    fn keys(&self) -> Reply<(Option<&'static str>, &str)> {
        match self {
            Self::Trend { metric } if METRICS.contains(&metric.as_str()) => Ok((None, metric)),
            Self::Tradeoff { pressure_side } => match pressure_side.as_str() {
                "A" => Ok((Some("dP_A"), "Q")),
                "B" => Ok((Some("dP_B"), "Q")),
                _ => Err(BAD.into()),
            },
            _ => Err(BAD.into()),
        }
    }
}
#[derive(Deserialize, Clone, Copy, PartialEq)]
#[serde(rename_all = "lowercase")]
pub enum Format {
    Svg,
    Png,
}
impl Format {
    pub fn kind(self) -> SaveKind {
        match self {
            Self::Svg => SaveKind::SweepSvg,
            Self::Png => SaveKind::SweepPng,
        }
    }
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Save {
    pub key: Key,
    pub view_digest: String,
    pub choice: Choice,
    pub format: Format,
}
#[derive(Clone, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Selection {
    pub sweep_id: String,
    pub sweep_hash: String,
    pub choice: Choice,
    pub view_digest: String,
}

fn name(k: &str) -> &'static str {
    match k {
        "Q" => "换热量 Q",
        "dP_A" => "A 侧压降 ΔP",
        "dP_B" => "B 侧压降 ΔP",
        "T_out_A" => "A 侧出口温度",
        "T_out_B" => "B 侧出口温度",
        "a_pressure" => "A 入口绝压",
        "b_pressure" => "B 入口绝压",
        _ => sweep::parameter_label(k),
    }
}
pub fn eligible(q: &Value) -> bool {
    q["converged"] == true
        && q["physics_ok"] == true
        && q["applicability_ok"] == true
        && q["eligibility"] == "eligible"
        && q["nu_only_applicability"] == false
}
#[derive(Serialize)]
struct Mark {
    index: usize,
    x: f64,
    y: f64,
    eligible: bool,
}
fn frontier(marks: &[Mark]) -> Vec<usize> {
    let valid: Vec<_> = marks.iter().filter(|m| m.eligible).collect();
    if valid.len() < 2 {
        return vec![];
    }
    valid
        .iter()
        .filter(|m| {
            !valid
                .iter()
                .any(|n| n.y >= m.y && n.x <= m.x && (n.y > m.y || n.x < m.x))
        })
        .map(|m| m.index)
        .collect()
}
fn tick(v: f64, span: f64) -> String {
    let digits = (1. - span.log10().floor()).clamp(0., 8.) as usize;
    if v.abs() >= 1e7 || (v != 0. && v.abs() < 1e-4) || digits > 6 {
        format!("{v:.5e}")
    } else {
        format!("{v:.digits$}")
    }
}
fn axis(
    key: &str,
    unit: &str,
    values: impl Iterator<Item = f64>,
    categories: Vec<Value>,
) -> Reply<(Value, Vec<Value>)> {
    let (mut lo, mut hi) = values.fold((f64::INFINITY, f64::NEG_INFINITY), |(a, b), v| {
        (a.min(v), b.max(v))
    });
    if lo > hi {
        lo = 0.;
        hi = 1.
    }
    let span = hi - lo;
    let pad = if !categories.is_empty() {
        0.4
    } else if span > 0. {
        span * 0.08
    } else {
        lo.abs().max(1.) * 0.05
    };
    lo -= pad;
    hi += pad;
    if !(hi - lo).is_finite() || hi <= lo {
        return Err(BAD.into());
    }
    let ticks = if categories.is_empty() {
        // Use 1, 2, 2.5 or 5 times a power of ten. Keep every tick inside the plot.
        let target = (hi - lo) / 5.;
        let scale = 10f64.powf(target.log10().floor());
        let step = [1., 2., 2.5, 5., 10.]
            .into_iter()
            .map(|x| x * scale)
            .find(|v| v.is_finite() && *v >= target && *v > 0.)
            .ok_or(BAD)?;
        let first = (lo / step).ceil();
        (0..=5)
            .map(|i| (first + i as f64) * step)
            .filter(|v| *v >= lo && *v <= hi)
            .map(|v| json!({"value":v,"label":tick(v,step)}))
            .collect()
    } else {
        categories
    };
    Ok((
        json!({"label":name(key),"unit":unit,"min":lo,"max":hi}),
        ticks,
    ))
}

fn plot(view: &Value, choice: Choice) -> Reply<Value> {
    let (trade, metric) = choice.keys()?;
    let points = view["points"].as_array().ok_or(BAD)?;
    let category = trade.is_none() && view["axis_kind"] == "categorical";
    let mut categories = vec![];
    let mut notes = BTreeSet::new();
    let mut units = None;
    let mut mixed = false;
    let mut comparable = true;
    let mut marks = Vec::new();
    let mut segments = Vec::new();
    for point in points {
        let sample = &point["sample"];
        if point["status"] != "verified" {
            continue;
        }
        let ms = &sample["metrics"];
        if sample["changed_factors"]
            .as_array()
            .is_some_and(|v| !v.is_empty())
        {
            comparable = false;
            notes.insert("存在额外工况、网格或热流方向差异，仅供对比");
        }
        let Some(y) = comparison::value(&ms[metric]) else {
            continue;
        };
        let (x, u) = if let Some(k) = trade {
            let Some(d) = comparison::value(&ms[k]) else {
                continue;
            };
            if d < 0. || y < 0. {
                comparable = false;
                notes.insert("压降或换热量为负，暂停非支配判定");
            }
            if ms[k]["unit"] != "Pa" {
                mixed = true
            }
            (d, "Pa")
        } else if category {
            let pos = point["position"].as_u64().ok_or(BAD)?;
            categories.push(json!({"value":pos,"label":sample["x"]["key"]}));
            (pos as f64, "")
        } else {
            (
                sample["x"]["value"].as_f64().ok_or(BAD)?,
                sample["x"]["unit"].as_str().ok_or(BAD)?,
            )
        };
        let pair = (u, ms[metric]["unit"].as_str().ok_or(BAD)?);
        if !matches!(
            (metric, pair.1),
            ("Q", "W/m" | "W") | ("dP_A" | "dP_B", "Pa") | ("T_out_A" | "T_out_B", "K")
        ) {
            mixed = true
        }
        if *units.get_or_insert(pair) != pair {
            mixed = true
        }
        let index = point["index"].as_u64().ok_or(BAD)? as usize;
        marks.push(Mark {
            index,
            x,
            y,
            eligible: eligible(&sample["qualification"]),
        });
    }
    if mixed {
        marks.clear();
        categories.clear();
        notes.insert("指标单位不同，不能合并作图");
    }
    if marks.len() < points.len() {
        notes.insert("缺失点保留空位，不作插值");
    }
    if marks.iter().any(|m| !m.eligible) {
        notes.insert("空心方块仅供诊断，不参与非支配判定");
    }
    let mut front = vec![];
    if trade.is_some() {
        if comparable {
            front = frontier(&marks)
        }
        if front.is_empty() {
            notes.insert("可比样本不足，未标注非支配点");
        }
    } else if !category {
        let mono =
            marks.windows(2).all(|m| m[0].x < m[1].x) || marks.windows(2).all(|m| m[0].x > m[1].x);
        if mono {
            for m in marks.windows(2) {
                if m[0].eligible && m[1].eligible && m[0].index + 1 == m[1].index {
                    segments.push([m[0].index, m[1].index])
                }
            }
        } else {
            notes.insert("参数重复或非单调，仅显示散点");
        }
    }
    let (xu, yu) = units.unwrap_or_default();
    let (x, xt) = axis(
        trade.unwrap_or(view["parameter"].as_str().ok_or(BAD)?),
        xu,
        marks.iter().map(|m| m.x),
        categories,
    )?;
    let (y, yt) = axis(metric, yu, marks.iter().map(|m| m.y), vec![])?;
    let mut out = json!({"choice":choice,"available":marks.len()>=2,"axes":{"x":x,"y":y},"ticks":{"x":xt,"y":yt},"marks":marks,"segments":segments,"nondominated_indices":front,"notes":notes});
    if marks.len() < 2 {
        out["reason_code"] = json!(if mixed {
            "unit_mismatch"
        } else {
            "insufficient_points"
        })
    }
    Ok(out)
}
pub fn plots(view: &Value) -> Reply<Value> {
    let mut all = Vec::new();
    for metric in METRICS {
        all.push(plot(
            view,
            Choice::Trend {
                metric: metric.into(),
            },
        )?)
    }
    for side in ["A", "B"] {
        all.push(plot(
            view,
            Choice::Tradeoff {
                pressure_side: side.into(),
            },
        )?)
    }
    Ok(Value::Array(all))
}

pub fn selected<'a>(view: &'a Value, choice: &Choice) -> Reply<&'a Value> {
    choice.keys()?;
    view["plots"]
        .as_array()
        .and_then(|p| {
            p.iter()
                .find(|p| p["choice"] == json!(choice) && p["available"] == true)
        })
        .ok_or_else(|| BAD.into())
}
pub fn title(plot: &Value) -> String {
    let x = plot["axes"]["x"]["label"].as_str().unwrap_or_default();
    let y = plot["axes"]["y"]["label"].as_str().unwrap_or_default();
    if plot["choice"]["kind"] == "tradeoff" {
        format!("{y} 与 {x} 权衡")
    } else {
        format!("{x} · {y} 趋势")
    }
}
const INK: u32 = 0x17283b;
const SUB: u32 = 0x40566e;
const GRID: u32 = 0xd2dce4;
const GREEN: u32 = 0x007460;
const AMBER: u32 = 0x994500;
const RED: u32 = 0x971536;

#[derive(Clone, Copy)]
enum Align {
    Left,
    Center,
    Right,
}
enum Shape {
    Text(i32, i32, i32, Align, u32, String),
    Line(i32, i32, i32, i32, i32, u32),
    Dot(i32, i32, i32, u32, bool),
    Square(i32, i32, i32, u32),
}
fn scene(view: &Value, plot: &Value) -> Reply<Vec<Shape>> {
    use Align::*;
    use Shape::*;
    let points = view["points"].as_array().ok_or(BAD)?;
    let marks = plot["marks"].as_array().ok_or(BAD)?;
    let front = plot["nondominated_indices"].as_array().ok_or(BAD)?;
    let (l, r, t, b) = (220, 1490, 172, 662);
    let axis = |k: &str| -> Reply<String> {
        let a = &plot["axes"][k];
        let label = a["label"].as_str().ok_or(BAD)?;
        let unit = a["unit"].as_str().ok_or(BAD)?;
        Ok(if unit.is_empty() {
            label.to_owned()
        } else {
            format!("{label} ({unit})")
        })
    };
    let mut items = vec![
        Line(66, 30, 66, 78, 7, RED),
        Text(90, 54, 38, Left, INK, title(plot)),
        Dot(902, 55, 9, GREEN, true),
        Text(923, 54, 22, Left, INK, "资格通过".into()),
        Square(1059, 55, 9, AMBER),
        Text(1080, 54, 22, Left, INK, "仅诊断".into()),
        Text(l, 124, 26, Left, INK, axis("y")?),
        Text((l + r) / 2, 745, 26, Center, INK, axis("x")?),
    ];
    if !front.is_empty() {
        items.push(Dot(1194, 55, 14, RED, false));
        items.push(Text(1220, 54, 22, Left, INK, "当前样本非支配点".into()))
    }
    let coord = |key: &str, v: &Value| -> Reply<i32> {
        let a = &plot["axes"][key];
        let min = a["min"].as_f64().ok_or(BAD)?;
        let max = a["max"].as_f64().ok_or(BAD)?;
        let f = (v.as_f64().ok_or(BAD)? - min) / (max - min);
        if !f.is_finite() || !(-0.0001..=1.0001).contains(&f) {
            return Err(BAD.into());
        }
        Ok(if key == "x" {
            l + (f * f64::from(r - l)).round() as i32
        } else {
            b - (f * f64::from(b - t)).round() as i32
        })
    };
    for key in ["y", "x"] {
        for tick in plot["ticks"][key].as_array().ok_or(BAD)? {
            let pos = coord(key, &tick["value"])?;
            let label = tick["label"].as_str().ok_or(BAD)?.to_owned();
            if key == "x" {
                items.push(Line(pos, t, pos, b, 1, GRID));
                items.push(Text(pos, b + 33, 22, Center, SUB, label))
            } else {
                items.push(Line(l, pos, r, pos, 1, GRID));
                items.push(Text(l - 20, pos, 22, Right, SUB, label))
            }
        }
    }
    items.push(Line(l, t, l, b, 2, SUB));
    items.push(Line(l, b, r, b, 2, SUB));
    let xy = |m: &Value| -> Reply<_> { Ok((coord("x", &m["x"])?, coord("y", &m["y"])?)) };
    for seg in plot["segments"].as_array().ok_or(BAD)? {
        let find = |idx: &Value| xy(marks.iter().find(|m| m["index"] == *idx).ok_or(BAD)?);
        let (x, y) = find(&seg[0])?;
        let (u, v) = find(&seg[1])?;
        items.push(Line(x, y, u, v, 4, GREEN));
    }
    let mut numbers = vec![];
    for m in marks {
        let p = points
            .iter()
            .find(|p| p["index"] == m["index"])
            .ok_or(BAD)?;
        let n = p["sample"]["number"].as_u64().ok_or(BAD)?;
        numbers.push(format!("#{n}"));
        let (x, y) = xy(m)?;
        if front.contains(&m["index"]) {
            items.push(Dot(x, y, 19, RED, false))
        }
        if m["eligible"] == true {
            items.push(Dot(x, y, 10, GREEN, true))
        } else {
            items.push(Square(x, y, 10, AMBER))
        }
    }
    items.push(Line(65, 779, 1535, 779, 1, GRID));
    let source = format!(
        "原件已复核 · 绘制 {}/{} 点　{}　·　截至记录 {}",
        marks.len(),
        points.len(),
        numbers.join("、"),
        view["key"]["through_seq"]
    );
    items.push(Text(
        66,
        812,
        if source.chars().count() > 92 { 14 } else { 22 },
        Left,
        INK,
        source,
    ));
    let mut notes = plot["notes"]
        .as_array()
        .ok_or(BAD)?
        .iter()
        .filter_map(Value::as_str)
        .collect::<Vec<_>>()
        .join("。");
    if notes.is_empty() {
        notes = "图示仅限已复核样本，不作插值或设计推荐".into()
    }
    let size = if notes.chars().count() > 72 { 16 } else { 20 };
    items.push(Text(66, 856, size, Left, SUB, notes));
    Ok(items)
}

fn svg(scene: &[Shape]) -> Vec<u8> {
    use std::fmt::Write;
    let mut s = String::from(
        r#"<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1600 900" width="1600" height="900" font-family="Microsoft YaHei UI,sans-serif"><rect width="1600" height="900" fill="white"/>"#,
    );
    for shape in scene {
        match shape{
            Shape::Text(x,y,size,align,c,text)=>{
                let anchor=match align{Align::Left=>"start",Align::Center=>"middle",Align::Right=>"end"};
                let text=text.replace('&',"&amp;").replace('<',"&lt;").replace('>',"&gt;").replace('"',"&quot;").replace('\'',"&apos;");
                write!(s,r##"<text x="{x}" y="{y}" font-size="{size}" fill="#{c:06x}" text-anchor="{anchor}" dominant-baseline="central">{text}</text>"##).unwrap()
            }
            Shape::Line(x,y,u,v,w,c)=>write!(s,r##"<line x1="{x}" x2="{u}" y1="{y}" y2="{v}" stroke="#{c:06x}" stroke-width="{w}"/>"##).unwrap(),
            Shape::Dot(x,y,r,c,fill)=>{
                let fc=if *fill{format!("#{c:06x}")}else{"none".into()};
                write!(s,r##"<circle cx="{x}" cy="{y}" r="{r}" stroke="#{c:06x}" stroke-width="3" fill="{fc}"/>"##).unwrap()
            }
            Shape::Square(x,y,r,c)=>write!(s,r##"<rect x="{}" y="{}" width="{}" height="{}" fill="white" stroke="#{c:06x}" stroke-width="4"/>"##,x-r,y-r,r*2,r*2).unwrap(),
        }
    }
    s.push_str("</svg>");
    s.into_bytes()
}
pub fn render(view: &Value, choice: &Choice, format: Format) -> Reply<(Vec<u8>, String)> {
    let items = scene(view, selected(view, choice)?)?;
    let bytes = match format {
        Format::Svg => svg(&items),
        Format::Png => raster::png(&items)?,
    };
    if bytes.is_empty() || bytes.len() > format.kind().info().2 {
        return Err(BAD.into());
    }
    let digest = assets::digest(&bytes)?;
    Ok((bytes, digest))
}
#[path = "sweep_raster.rs"]
mod raster;

#[cfg(test)]
mod tests {
    use super::*;

    fn fixture() -> Value {
        let points:Vec<_>=[(1.,10.),(2.,9.),(2.,12.),(2.,12.)].into_iter().enumerate().map(|(i,(d,q))|{
            json!({"index":i,"position":i,"status":"verified","sample":{
                "number":i+1,"x":{"kind":"numeric","value":i+1,"unit":"m/s"},"metrics":{
                    "Q":{"unit":"W/m","value":q,"status":"available"},
                    "dP_A":{"unit":"Pa","value":d,"status":"available"},
                    "dP_B":{"unit":"Pa","value":1.,"status":"available"}},
                "qualification":{"converged":true,"physics_ok":true,"applicability_ok":true,"eligibility":"eligible","nu_only_applicability":false},
                "changed_factors":[]
            }})
        }).collect();
        json!({"parameter":"a_velocity","axis_kind":"numeric","points":points})
    }

    #[test]
    fn dominance_requires_strict_qualification_and_preserves_ties() {
        let view = fixture();
        let p = plots(&view).unwrap();
        assert_eq!(p.as_array().unwrap().len(), 7);
        assert_eq!(p[5]["nondominated_indices"], json!([0, 2, 3]));
        assert_eq!(p[6]["nondominated_indices"], json!([2, 3]));
        assert_eq!(p[3]["reason_code"], "insufficient_points");
        assert_eq!(p[0]["segments"], json!([[0, 1], [1, 2], [2, 3]]));
        for (field, bad) in [
            ("nu_only_applicability", json!(true)),
            ("converged", json!(false)),
            ("physics_ok", Value::Null),
            ("applicability_ok", json!(false)),
            ("eligibility", json!("rejected")),
        ] {
            let mut diag = view.clone();
            diag["points"][2]["sample"]["qualification"][field] = bad;
            let p = plots(&diag).unwrap();
            assert_eq!(p[5]["marks"][2]["eligible"], false);
            assert_eq!(p[5]["nondominated_indices"], json!([0, 3]));
            assert_eq!(p[0]["segments"], json!([[0, 1]]));
        }
        for k in ["dP_A", "Q"] {
            let mut negative = view.clone();
            negative["points"][1]["sample"]["metrics"][k]["value"] = json!(-1.);
            assert_eq!(
                plots(&negative).unwrap()[5]["nondominated_indices"],
                json!([])
            );
        }
        let mut other = view;
        other["points"][3]["sample"]["changed_factors"] = json!(["实际网格"]);
        assert_eq!(plots(&other).unwrap()[5]["nondominated_indices"], json!([]));
        other["points"][2]["sample"]["metrics"]["Q"]["unit"] = json!("W");
        assert_eq!(plots(&other).unwrap()[5]["reason_code"], "unit_mismatch");
    }

    #[test]
    fn no_interpolation_or_untrusted_markup() {
        let mut view = fixture();
        view["points"][1] = json!({"index":1,"position":1,"status":"failed"});
        let p = plots(&view).unwrap();
        assert_eq!(p[0]["segments"], json!([[2, 3]]));
        assert_eq!(p[0]["marks"].as_array().unwrap().len(), 3);
        view["points"][3]["sample"]["x"]["value"] = json!(3);
        assert_eq!(plots(&view).unwrap()[0]["segments"], json!([]));
        view["axis_kind"] = json!("categorical");
        view["parameter"] = json!("a_fluid");
        for (i, key) in [(0, "air"), (2, "water"), (3, "co2")] {
            view["points"][i]["sample"]["x"] = json!({"kind":"categorical","key":key});
        }
        let p = plots(&view).unwrap();
        assert_eq!(p[0]["segments"], json!([]));
        assert_eq!(p[0]["ticks"]["x"][1], json!({"value":2,"label":"water"}));
        assert!(
            serde_json::from_value::<Choice>(json!({"kind":"trend","metric":"Q","marks":[]}))
                .is_err()
        );
        assert!(selected(
            &view,
            &Choice::Tradeoff {
                pressure_side: "C".into()
            }
        )
        .is_err());
        let xml = String::from_utf8(svg(&[Shape::Text(
            0,
            0,
            20,
            Align::Left,
            INK,
            "<script>&\"'".into(),
        )]))
        .unwrap();
        assert!(xml.contains("&lt;script&gt;&amp;&quot;&apos;") && !xml.contains("<script>"));
    }
}
