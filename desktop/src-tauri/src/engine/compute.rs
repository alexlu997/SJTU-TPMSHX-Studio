use super::Reply;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::num::NonZeroU32;

const INVALID: &str = "计算设置无效，请重新检查线程上限";

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "lowercase")]
enum Mode {
    Auto,
    Manual,
}

#[derive(Deserialize, Serialize)]
struct Preview {
    effective_threads: NonZeroU32,
    max_threads: NonZeroU32,
    mode: Mode,
}

pub(super) fn preview(value: Value) -> Reply<Value> {
    let threads: Preview = serde_json::from_value(value).map_err(|_| INVALID)?;
    if threads.effective_threads > threads.max_threads {
        return Err(INVALID.into());
    }
    Ok(json!(threads))
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(super) struct FrozenCompute {
    mode: Mode,
    cpu_limit: NonZeroU32,
    policy_version: u32,
}

impl FrozenCompute {
    pub(super) fn parse(value: Value) -> Reply<Self> {
        let policy: Self = serde_json::from_value(value).map_err(|_| INVALID)?;
        if policy.policy_version != 1 {
            return Err(INVALID.into());
        }
        Ok(policy)
    }

    pub(super) fn freeze(view: &Value) -> Reply<Value> {
        let choice = &view["choice"];
        let policy = Self::parse(json!({
            "mode":choice["mode"], "cpu_limit":view["cpu_limit"], "policy_version":view["policy_version"]
        }))?;
        let limit = policy.cpu_limit.get() as u64;
        let expected = match policy.mode {
            Mode::Auto => &view["auto_threads"],
            Mode::Manual => &choice["threads"],
        };
        if expected.as_u64() != Some(limit)
            || view["max_threads"].as_u64().is_none_or(|max| limit > max)
        {
            return Err(INVALID.into());
        }
        Ok(json!(policy))
    }

    pub(super) fn apply(self, args: &mut Value) {
        if matches!(self.mode, Mode::Manual) {
            args["cpu_limit"] = json!(self.cpu_limit);
        }
        args["compute_meta"] = json!({"mode":self.mode, "policy_version":self.policy_version});
    }
}

// Do not synthesize times or carry unrelated Worker fields into a job snapshot.
pub(super) fn job_runtime(job: &Value) -> Option<Value> {
    let runtime = job.get("runtime")?;
    let positive = |v: &Value| v.as_u64().is_some_and(|n| n > 0 && n <= u32::MAX as u64);
    if !job["job_id"].is_string()
        || runtime["job_id"] != job["job_id"]
        || !positive(&runtime["attempt_no"])
        || !positive(&runtime["cpu_limit"])
        || !matches!(runtime["mode"].as_str(), Some("auto" | "manual"))
        || !matches!(
            runtime["stage"].as_str(),
            Some(
                "preparing"
                    | "solving"
                    | "writing"
                    | "completed"
                    | "paused"
                    | "cancelled"
                    | "failed"
            )
        )
    {
        return None;
    }
    let mut result = json!({});
    for key in ["job_id", "attempt_no", "cpu_limit", "mode", "stage"] {
        result[key] = runtime[key].clone();
    }
    if runtime["result_id"]
        .as_str()
        .is_some_and(|id| !id.is_empty())
    {
        result["result_id"] = runtime["result_id"].clone();
    }
    if positive(&runtime["effective_threads"]) {
        result["effective_threads"] = runtime["effective_threads"].clone();
    }
    for key in ["solve_ms", "postprocess_ms", "ready_age_ms"] {
        if runtime[key]
            .as_f64()
            .is_some_and(|n| n.is_finite() && n >= 0.)
        {
            result[key] = runtime[key].clone();
        }
    }
    for key in ["pause_requested", "cancel_requested"] {
        if job[key].is_boolean() {
            result[key] = job[key].clone();
        }
    }
    if job["last_seq"].is_u64() {
        result["seq"] = job["last_seq"].clone();
    }
    let outer = &job["latest"]["outer_iteration"];
    let data = &outer["data"];
    if outer["job_id"] == job["job_id"]
        && positive(&data["index"])
        && positive(&data["max"])
        && data["index"].as_u64() <= data["max"].as_u64()
    {
        result["outer_iteration"] = data["index"].clone();
        result["outer_max"] = data["max"].clone();
    }
    Some(result)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn preview_accepts_worker_limits_without_selecting_a_tier() {
        for mode in ["manual", "auto"] {
            let view = json!({"effective_threads":5,"max_threads":11,"mode":mode});
            assert_eq!(preview(view.clone()).unwrap(), view);
            for (key, value) in [
                ("max_threads", json!(4)),
                ("effective_threads", json!(0)),
                ("effective_threads", json!(1u64 << 32)),
                ("mode", json!("other")),
            ] {
                let mut bad = view.clone();
                bad[key] = value;
                assert!(preview(bad).is_err());
            }
        }
    }

    #[test]
    fn freeze_once_and_keep_policy_out_of_the_case() {
        for choice in [json!({"mode":"auto"}), json!({"mode":"manual","threads":8})] {
            let view = json!({"revision":1,"choice":choice,"max_threads":16,"auto_threads":8,"cpu_limit":8,"policy_version":1});
            let frozen = FrozenCompute::freeze(&view).unwrap();
            assert_eq!(
                frozen,
                json!({"mode":choice["mode"],"cpu_limit":8,"policy_version":1})
            );
            let mut args = json!({"kind":"full","config":{}});
            FrozenCompute::parse(frozen).unwrap().apply(&mut args);
            let expected_args = if choice["mode"] == "manual" {
                json!({"kind":"full","config":{},"cpu_limit":8,"compute_meta":{"mode":"manual","policy_version":1}})
            } else {
                json!({"kind":"full","config":{},"compute_meta":{"mode":"auto","policy_version":1}})
            };
            assert_eq!(args, expected_args);
            for (k, v) in [
                ("cpu_limit", json!(0)),
                ("max_threads", json!(7)),
                ("policy_version", json!(2)),
                ("cpu_limit", json!(7)),
            ] {
                let mut bad = view.clone();
                bad[k] = v;
                assert!(FrozenCompute::freeze(&bad).is_err());
            }
        }
    }

    #[test]
    fn optional_telemetry_is_bound_to_the_attempt() {
        let runtime = json!({"job_id":"j","attempt_no":2,"result_id":"r","mode":"auto","cpu_limit":8,"effective_threads":7,"stage":"completed","solve_ms":42.5,"postprocess_ms":30,"ready_age_ms":0});
        let mut job = json!({"job_id":"j","runtime":runtime});
        job["runtime"]["extra"] = json!("private");
        assert_eq!(job_runtime(&job), Some(runtime));
        job["runtime"]["solve_ms"] = json!(-1);
        assert!(job_runtime(&job).unwrap().get("solve_ms").is_none());
        job["job_id"] = json!("other");
        assert!(job_runtime(&job).is_none());
        assert!(job_runtime(&json!({"job_id":"j"})).is_none());
    }
}
