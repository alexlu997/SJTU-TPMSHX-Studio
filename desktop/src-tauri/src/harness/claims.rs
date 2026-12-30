//! Sealed FactSet/v1 records in this thread supply verifiable metric claims.
use super::{
    comparison::{value, H30_METRICS, METRICS},
    events::Kind,
    journal::{self, Summary},
};
use crate::engine::Reply;
use serde_json::{json, Value};
use std::collections::HashMap;
#[derive(Default)]
pub struct Claims(HashMap<String, Value>);
pub fn alias_for(seq: u64, column: usize) -> String {
    format!("r{seq}c{}", column + 1)
}
pub fn is_allowed_fact_metric(key: &str) -> bool {
    METRICS.contains(&key)
        || H30_METRICS.contains(&key)
        || matches!(
            key,
            "u_A" | "u_B" | "T_in_A" | "T_in_B" | "P_in_A" | "P_in_B"
        )
}
pub fn metric(run: &Value, key: &str) -> Option<Value> {
    if METRICS.contains(&key) || H30_METRICS.contains(&key) {
        let m = &run["metrics"][key];
        value(m)?;
        return Some(m.clone());
    }
    let (field, unit) = match key {
        "u_A" | "u_B" => ("u_mps", "m/s"),
        "T_in_A" | "T_in_B" => ("T_in_K", "K"),
        "P_in_A" | "P_in_B" => ("P_in_Pa", "Pa"),
        _ => return None,
    };
    let n = run["inlets"][&key[key.len() - 1..]][field].as_f64()?;
    Some(json!({"value":n,"unit":unit,"status":"available"}))
}
pub fn study_column(set: &Value, i: usize) -> Option<(&Value, String)> {
    let seq = set["seq"].as_u64()?;
    match set["format"].as_str()? {
        "StudyFactSet/v1" => Some((set["columns"].get(i)?, format!("s{seq}c{}", i + 1))),
        "QcFactSet/v1" if i == 0 => Some((set, format!("q{seq}"))),
        _ => None,
    }
}
pub fn study_metric(set: &Value, i: usize, key: &str) -> Option<Value> {
    let (c, _) = study_column(set, i)?;
    let unit = super::study_report::metric_unit(
        key,
        c["dimension"].as_u64().unwrap_or_default(),
        c["grid"] == "screening",
        set["format"] == "QcFactSet/v1",
    )?;
    let m = &c["metrics"][key];
    value(m)?;
    (m["unit"] == unit).then(|| m.clone())
}
impl Claims {
    pub fn from_thread(row: &Summary) -> Reply<Self> {
        let mut claims = Self::default();
        for event in &row.events {
            if matches!(event.kind, Kind::StudyEvidence | Kind::QcEvidence) {
                claims.grant_study(&journal::data(event)?);
            } else if event.kind == Kind::Evidence {
                let set = journal::data(event)?;
                let len = set["runs"].as_array().map_or(0, Vec::len);
                for i in 0..len {
                    claims.grant(&set, i);
                }
            }
        }
        Ok(claims)
    }
    pub fn grant(&mut self, set: &Value, i: usize) -> String {
        let alias = alias_for(set["seq"].as_u64().unwrap_or(0), i);
        let run = &set["runs"][i];
        for k in METRICS
            .into_iter()
            .chain(H30_METRICS)
            .chain(["u_A", "u_B", "T_in_A", "T_in_B", "P_in_A", "P_in_B"])
        {
            if metric(run, k).is_some() {
                self.0.insert(
                    format!("{alias}:{k}"),
                    json!({"seq":set["seq"],"fact_set_id":set["id"],"column":i,"metric":k}),
                );
            }
        }
        alias
    }
    pub fn grant_study(&mut self, set: &Value) -> Vec<String> {
        let mut names = Vec::new();
        let n = set["columns"].as_array().map_or(1, Vec::len);
        for i in 0..n {
            let Some((column, alias)) = study_column(set, i) else {
                continue;
            };
            for key in column["metrics"]
                .as_object()
                .into_iter()
                .flat_map(|m| m.keys())
            {
                if study_metric(set, i, key).is_some() {
                    self.0.insert(
                        format!("{alias}:{key}"),
                        json!({"seq":set["seq"],"fact_set_id":set["id"],"column":i,"metric":key}),
                    );
                }
            }
            names.push(alias);
        }
        names
    }
    pub fn contains(&self, r: &Value) -> bool {
        self.0.values().any(|v| v == r)
    }
    pub fn parse(&self, mut s: &str) -> Value {
        let mut segments = vec![];
        let mut text = String::new();
        while let Some(p) = s.find("[[fact") {
            text.push_str(&s[..p]);
            segments.push(json!({"text":&s[..p]}));
            s = &s[p + 6..];
            let Some((raw, tail)) = s.split_once("]]") else {
                text.push_str("引用未核验");
                segments.push(json!({"text":"引用未核验"}));
                s = "";
                break;
            };
            if let Some(r) = raw
                .strip_prefix(':')
                .filter(|k| k.len() <= 64)
                .and_then(|k| self.0.get(k))
                .filter(|_| segments.len() < 129)
            {
                segments.push(json!({"reference":r}));
                text.push_str("〔核验指标〕")
            } else {
                segments.push(json!({"text":"引用未核验"}));
                text.push_str("引用未核验")
            }
            s = tail;
            if segments.len() >= 256 {
                text.push_str("引用未核验");
                segments.push(json!({"text":"引用未核验"}));
                s = "";
                break;
            }
        }
        text.push_str(s);
        segments.push(json!({"text":s}));
        json!({"text":text,"segments":segments,"verified":false})
    }
}
#[test]
fn scope_and_syntax() {
    let mut c = Claims::default();
    let set = json!({"id":"one","seq":5,"runs":[{"metrics":{"Q":{"unit":"W","status":"available","value":3}}}]});
    let good = "[[fact:r5c1:Q]]";
    assert_eq!(c.parse(good)["text"], "引用未核验");
    c.grant(&set, 0);
    assert_eq!(c.parse(good)["segments"][1]["reference"]["metric"], "Q");
    for k in [
        "r5c1:Q:8",
        "r5c1:Q W",
        "r5c1:Q<script>",
        "r5c1:Q/../",
        "r5c1:dP_A",
        "r５c1:Q",
        "r5c2:Q",
        "r4c1:Q",
        "r5c1:八",
    ] {
        assert_eq!(c.parse(&format!("[[fact:{k}]]"))["text"], "引用未核验");
    }
    assert_eq!(c.parse("[[fact:x")["text"], "引用未核验");
    assert_eq!(Claims::default().parse(good)["text"], "引用未核验");
}
