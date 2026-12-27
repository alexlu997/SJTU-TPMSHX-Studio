use crate::{block::token, engine::Reply};
use serde_json::{json, Value};

pub const CAP: usize = 128 * 1024 * 1024;
const INVALID: &str = "晶格网格格式或身份不匹配";

#[derive(Debug)]
#[cfg_attr(test, derive(Default))]
pub struct MeshLayout {
    pub bytes: usize,
    vertices: usize,
    triangles: usize,
    result: bool,
    domain: [f64; 3],
}

fn count(v: &Value, max: usize) -> Reply<usize> {
    v.as_u64()
        .and_then(|x| usize::try_from(x).ok())
        .filter(|&n| n <= max)
        .ok_or(INVALID.into())
}

impl MeshLayout {
    // The caller builds params from validated inputs, never from the descriptor.
    pub fn check(v: &Value, params: &Value) -> Reply<Self> {
        let (source, result) = match (
            params.get("config"),
            params.get("job_id"),
            params.get("study_token"),
        ) {
            (Some(_), None, None) => ("config", false),
            (None, Some(_), None) => ("result", true),
            (None, None, Some(t)) if t.as_str().is_some_and(crate::study::hash) => ("study", false),
            _ => return Err(INVALID.into()),
        };
        let study = source == "study";
        if v["format"]
            != if study {
                "tm1.surface-mesh/1"
            } else {
                "tm1.surface-mesh/0"
            }
            || v["source"] != source
            || v["order"] != "C"
            || v["length_unit"] != "m"
            || v["winding"] != "ccw-outward"
            || !matches!(v["topology"].as_str(), Some("Gyroid" | "Diamond"))
            || !matches!(v["phase"].as_str(), Some("A" | "B" | "S"))
            || v["phase"] != params["phase"]
            || !matches!(v["detail"].as_str(), Some("low" | "medium" | "high"))
            || v["detail"] != params["detail"]
            || !v["phase_rule"].as_str().is_some_and(|s| !s.is_empty())
            || !v["delta"].as_f64().is_some_and(f64::is_finite)
        {
            return Err(INVALID.into());
        }
        if study {
            use sha2::{Digest, Sha256};
            let mut pick = params["pick"].clone();
            pick.sort_all_objects();
            let canonical = serde_json::to_vec(&pick).map_err(|_| INVALID)?;
            let pick_hash: String = Sha256::digest(&canonical)
                .iter()
                .map(|v| format!("{v:02x}"))
                .collect();
            if crate::study::validate(&params["pick"], "Pick").is_err()
                || v["pick"] != params["pick"]
                || v["pick_sha256"] != pick_hash
                || !params["config_sha256"]
                    .as_str()
                    .is_some_and(crate::study::hash)
                || v["config_sha256"] != params["config_sha256"]
                || v["geometry_only"] != true
                || !v
                    .get("study_result_id")
                    .is_some_and(|id| id.is_null() || id.as_str().is_some_and(crate::study::id))
                || v["source_mode"] != "control_field"
                || v["wall_rule"] != "normal_offset_v2"
                || !v["phase_plan_sha256"]
                    .as_str()
                    .is_some_and(crate::study::hash)
                || !v["unit"].is_null()
                || !v["schema_version"].is_null()
                || !v["backend_version"].is_null()
                || v["phase_rule"]
                    != match v["phase"].as_str() {
                        Some("A") => "normal_offset_v2 d < -T/2",
                        Some("B") => "normal_offset_v2 d > T/2",
                        _ => "normal_offset_v2 |d| ≤ T/2",
                    }
            {
                return Err(INVALID.into());
            }
        }
        if result {
            if v["job_id"] != params["job_id"]
                || v["result_id"] != params["expected_result_id"]
                || v["schema_version"] != "three_module_v1"
                || !v["backend_version"].as_str().is_some_and(|s| !s.is_empty())
                || v["field"] != params["field"]
                || !matches!(v["field"].as_str(), Some("Ta" | "Tb" | "Ts"))
                || v["unit"] != "K"
            {
                return Err(INVALID.into());
            }
        } else if (!study && v["topology"] != params["config"]["geometry"]["tpms"])
            || !v["field"].is_null()
            || !v["job_id"].is_null()
            || !v["result_id"].is_null()
        {
            return Err(INVALID.into());
        }
        let domain: [f64; 3] =
            serde_json::from_value(v["domain_m"].clone()).map_err(|_| INVALID)?;
        let shape: [usize; 3] =
            serde_json::from_value(v["sample_shape"].clone()).map_err(|_| INVALID)?;
        if !domain.iter().all(|&x| x.is_finite() && x > 0.)
            || shape.iter().any(|&n| n < 2)
            || !shape
                .into_iter()
                .try_fold(1usize, usize::checked_mul)
                .is_some_and(|n| n <= 4_000_000)
        {
            return Err(INVALID.into());
        }
        // These bounds also bound every product and offset below on 32-bit hosts.
        let vertices = count(&v["vertex_count"], 2_500_000)?;
        let triangles = count(&v["triangle_count"], 4_000_000)?;
        let bytes = count(&v["byte_length"], CAP)?;
        if (vertices == 0) != (triangles == 0)
            || bytes != 24 * vertices + 12 * triangles + if result { 4 * vertices } else { 0 }
        {
            return Err(INVALID.into());
        }
        if vertices == 0 {
            if v.get("resource_id") != Some(&Value::Null) || v.get("bounds_m") != Some(&Value::Null)
            {
                return Err(INVALID.into());
            }
        } else {
            let [lo, hi]: [[f64; 3]; 2] =
                serde_json::from_value(v["bounds_m"].clone()).map_err(|_| INVALID)?;
            if !v["resource_id"].as_str().is_some_and(token)
                || (0..3).any(|d| {
                    !(lo[d] >= 0.
                        && lo[d] <= hi[d]
                        && hi[d] <= domain[d] * (1. + f32::EPSILON as f64))
                })
            {
                return Err(INVALID.into());
            }
        }
        let mut arrays = json!({
            "positions":{"dtype":"float32-le","shape":[vertices,3],"offset_bytes":0,"byte_length":12*vertices},
            "normals":{"dtype":"float32-le","shape":[vertices,3],"offset_bytes":12*vertices,"byte_length":12*vertices},
            "indices":{"dtype":"uint32-le","shape":[triangles,3],"offset_bytes":24*vertices,"byte_length":12*triangles}
        });
        if result {
            arrays["scalars"] = json!({"dtype":"float32-le","shape":[vertices],"offset_bytes":24*vertices+12*triangles,"byte_length":4*vertices});
        }
        if arrays != v["arrays"] {
            return Err(INVALID.into());
        }
        Ok(Self {
            vertices,
            triangles,
            bytes,
            result,
            domain,
        })
    }
    pub fn validate(&self, raw: &[u8]) -> Reply<()> {
        if raw.len() != self.bytes {
            return Err(INVALID.into());
        }
        let mut words = raw.chunks_exact(4).map(|b| <[u8; 4]>::try_from(b).unwrap());
        if !words
            .by_ref()
            .take(3 * self.vertices)
            .enumerate()
            .all(|(i, b)| {
                let v = f32::from_le_bytes(b) as f64;
                v >= 0. && v <= self.domain[i % 3] * (1. + f32::EPSILON as f64)
            })
        {
            return Err(INVALID.into());
        }
        for _ in 0..self.vertices {
            let length_squared = words
                .by_ref()
                .take(3)
                .map(|b| f32::from_le_bytes(b).powi(2))
                .sum::<f32>();
            if !valid_length(length_squared) {
                return Err(INVALID.into());
            }
        }
        if !words
            .by_ref()
            .take(3 * self.triangles)
            .all(|b| (u32::from_le_bytes(b) as usize) < self.vertices)
            || (self.result && !words.all(|b| f32::from_le_bytes(b).is_finite()))
        {
            return Err(INVALID.into());
        }
        Ok(())
    }
}

fn valid_length(squared: f32) -> bool {
    // The f32 square root rounds at both inclusive limits.
    (0.9..=1.1).contains(&squared.sqrt())
}

#[cfg(test)]
mod tests {
    use super::*;
    fn sample(result: bool, empty: bool) -> (Value, Value, Vec<u8>) {
        let mut p = json!({"phase":"S","detail":"low"});
        let mut d = json!({"format":"tm1.surface-mesh/0","resource_id":null,"bounds_m":null,"source":"config","topology":"Diamond","phase":"S","detail":"low","phase_rule":"|φ| ≤ C","delta":0.,"sample_shape":[4,5,6],"length_unit":"m","domain_m":[1,1,1],"order":"C","winding":"ccw-outward"});
        let mut raw = Vec::new();
        let n = if empty { 0 } else { 1 };
        if !empty {
            d["resource_id"] = json!("a".repeat(32));
            d["bounds_m"] = json!([[0, 0, 0], [1, 1, 0]]);
            for v in [
                0f32, 0., 0., 1., 0., 0., 0., 1., 0., 0., 0., 1., 0., 0., 1., 0., 0., 1.,
            ] {
                raw.extend(v.to_le_bytes())
            }
            for v in [0u32, 1, 2] {
                raw.extend(v.to_le_bytes())
            }
        }
        d["vertex_count"] = json!(3 * n);
        d["triangle_count"] = json!(n);
        d["arrays"] = json!({"positions":{"dtype":"float32-le","shape":[3*n,3],"offset_bytes":0,"byte_length":36*n},"normals":{"dtype":"float32-le","shape":[3*n,3],"offset_bytes":36*n,"byte_length":36*n},"indices":{"dtype":"uint32-le","shape":[n,3],"offset_bytes":72*n,"byte_length":12*n}});
        if result {
            p["job_id"] = json!("j");
            p["expected_result_id"] = json!("r");
            p["field"] = json!("Ts");
            d["source"] = json!("result");
            d["job_id"] = json!("j");
            d["result_id"] = json!("r");
            d["field"] = json!("Ts");
            d["unit"] = json!("K");
            d["schema_version"] = json!("three_module_v1");
            d["backend_version"] = json!("v");
            d["arrays"]["scalars"] =
                json!({"dtype":"float32-le","shape":[3*n],"offset_bytes":84*n,"byte_length":12*n});
            if !empty {
                for v in [300f32, 301., 302.] {
                    raw.extend(v.to_le_bytes())
                }
            }
        } else {
            p["config"] = json!({"geometry":{"tpms":"Diamond"}})
        }
        d["byte_length"] = json!(raw.len());
        (d, p, raw)
    }
    #[test]
    fn valid_and_empty() {
        for result in [true, false] {
            for empty in [true, false] {
                let (mut d, p, b) = sample(result, empty);
                MeshLayout::check(&d, &p).unwrap().validate(&b).unwrap();
                d["resource_id"] = if empty {
                    json!("b".repeat(32))
                } else {
                    Value::Null
                };
                assert!(MeshLayout::check(&d, &p).is_err());
            }
        }
    }
    #[test]
    fn invalid_descriptor() {
        let (d, p, _) = sample(true, false);
        for (key, value) in [
            ("vertex_count", json!(u64::MAX)),
            ("triangle_count", json!(4_000_001)),
            ("byte_length", json!(CAP + 1)),
            ("sample_shape", json!([usize::MAX, 3, 3])),
            ("sample_shape", json!([200, 200, 200])),
            ("result_id", json!("stale")),
            ("field", json!("Tb")),
            ("source", json!("config")),
            ("bounds_m", json!([[0, 0, 0], [1, 2, 3]])),
        ] {
            let mut bad = d.clone();
            bad[key] = value;
            assert!(MeshLayout::check(&bad, &p).is_err(), "{key}");
        }
        let mut bad = d;
        bad["arrays"]["indices"]["offset_bytes"] = json!(36);
        assert!(MeshLayout::check(&bad, &p).is_err());
    }
    #[test]
    fn normal_limits_use_the_rounded_f32_length() {
        for (bits, accepted) in [
            (0x3f4f5c27, false),
            (0x3f4f5c28, true),
            (0x3f4f5c29, true),
            (0x3f9ae148, true),
            (0x3f9ae149, true),
            (0x3f9ae14a, false),
        ] {
            assert_eq!(valid_length(f32::from_bits(bits)), accepted, "{bits:x}");
        }
        let (d, p, mut raw) = sample(true, false);
        let layout = MeshLayout::check(&d, &p).unwrap();
        for (x, y, expected) in [
            (0.9f32, 0f32, true),
            (1.1, 0.000245, true),
            (0.9f32.next_down(), 0., false),
            (1.1f32.next_up(), 0., false),
            (0., 0., false),
            (f32::NAN, 0., false),
            (f32::INFINITY, 0., false),
        ] {
            raw[36..40].copy_from_slice(&x.to_le_bytes());
            raw[40..44].copy_from_slice(&y.to_le_bytes());
            raw[44..48].copy_from_slice(&0f32.to_le_bytes());
            assert_eq!(layout.validate(&raw).is_ok(), expected);
        }
    }
    #[test]
    fn corrupt_bytes() {
        let (d, p, b) = sample(true, false);
        let l = MeshLayout::check(&d, &p).unwrap();
        assert!(l.validate(&b[..95]).is_err());
        for (off, bytes) in [
            (0, f32::NAN.to_le_bytes()),
            (36, f32::INFINITY.to_le_bytes()),
            (44, 0.89f32.to_le_bytes()),
            (44, 1.11f32.to_le_bytes()),
            (72, 3u32.to_le_bytes()),
            (92, f32::NAN.to_le_bytes()),
        ] {
            let mut bad = b.clone();
            bad[off..off + 4].copy_from_slice(&bytes);
            assert!(l.validate(&bad).is_err(), "{off}");
        }
    }
}
