use crate::{
    block::Pinned,
    engine::Reply,
    workspace::{paths, pin_chain},
};
use serde_json::{json, Value};
use std::{
    fs,
    mem::size_of,
    os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle, RawHandle},
    path::Path,
    sync::{Mutex, OnceLock},
    time::Instant,
};
use windows_sys::Win32::{
    Graphics::Gdi::{EnumDisplaySettingsW, DEVMODEW, ENUM_CURRENT_SETTINGS},
    System::{
        Diagnostics::ToolHelp::*,
        ProcessStatus::{GetProcessMemoryInfo, PROCESS_MEMORY_COUNTERS},
        Threading::{GetCurrentProcess, OpenProcess, PROCESS_QUERY_LIMITED_INFORMATION},
    },
};

static START: OnceLock<Instant> = OnceLock::new();
static SPANS: Mutex<Vec<Value>> = Mutex::new(Vec::new());
pub fn init() {
    if paths().benchmark {
        START.set(Instant::now()).unwrap()
    }
}
pub fn enabled() -> bool {
    START.get().is_some()
}
pub fn mark(name: &str, start: Instant) {
    if enabled() {
        SPANS
            .lock()
            .unwrap()
            .push(json!({"name":name,"ms":start.elapsed().as_secs_f64()*1000.}));
    }
}
pub fn mode() -> &'static str {
    if std::env::args_os().any(|a| a == "--job") {
        "job"
    } else if std::env::args_os().any(|a| a == "--diamond") {
        "diamond"
    } else if std::env::args_os().any(|a| a == "--scene") {
        "scene"
    } else {
        "startup"
    }
}
// A replay is confined to the selected lab. Ignore all output paths in the record.
pub fn import(session: &Path) -> Reply<Option<Value>> {
    let Some(path) = &paths().job else {
        return Ok(None);
    };
    let runs = paths().v1.join("runs");
    let mut parts = path.strip_prefix(&runs).map_err(|_| "基准路径无效")?.iter();
    let sid = parts.next().and_then(|s| s.to_str()).ok_or("缺少会话")?;
    if parts.next().is_none_or(|s| s != "jobs") || parts.count() != 2 {
        return Err("基准路径无效".into());
    }
    let mut record = read_job(path)?;
    let key = record["idempotency_key"].as_str().ok_or("基准标识无效")?;
    if !key.starts_with("run-")
        || key.len() != 40
        || !key.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-')
        || path
            .parent()
            .and_then(Path::file_name)
            .and_then(|p| p.to_str())
            != record["job_id"].as_str()
    {
        return Err("基准标识无效".into());
    }
    let source = runs.join(sid).join(key);
    let _pins = pin_chain(&source)?;
    let src = Pinned::new(source)?;
    let dst = session.join("replay");
    fs::create_dir(&dst).map_err(|e| e.to_string())?;
    for name in ["metrics.json", "results.h5"] {
        src.copy_to(name, &dst)?;
    }
    record["session_id"] = json!(sid);
    Ok(Some(record))
}
fn read_job(path: &Path) -> Reply<Value> {
    let dir = path.parent().ok_or("基准任务路径无效")?;
    let _pins = pin_chain(dir)?;
    let pin = Pinned::new(dir.into())?;
    let read = |name: &str| pin.read_bounded(name);
    let raw = read("job.json")?;
    let record: Value = serde_json::from_slice(&raw).map_err(|_| "基准任务无效")?;
    let terminal: Value =
        serde_json::from_slice(&read("terminal.json")?).map_err(|_| "任务未完成")?;
    if path.file_name().is_none_or(|n| n != "job.json")
        || record["route"] != "run.full"
        || record["format"] != "tm1_job_v1"
        || terminal["state"] != "completed"
        || !record["job_id"].is_string()
    {
        return Err("需要已完成的完整求解任务".into());
    }
    let events = read("events.jsonl")?;
    let last = events
        .strip_suffix(b"\n")
        .and_then(|lines| lines.rsplit(|b| *b == b'\n').next())
        .ok_or("基准日志已截断")?;
    let event: Value = serde_json::from_slice(last).map_err(|_| "基准日志无效")?;
    if event["type"] != "state"
        || event["job_id"] != record["job_id"]
        || event["data"]["state"] != "completed"
        || event["data"]["outputs"] != terminal["outputs"]
        || event["data"]["summary"] != terminal["summary"]
        || !terminal["outputs"]["result"].is_string()
        || !terminal["outputs"]["metrics"].is_string()
    {
        return Err("基准日志与结果身份不符".into());
    }
    Ok(record)
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn replay_checks_the_terminal_event_before_copying() {
        let base = paths()
            .v1
            .join(format!("tmp/replay-test-{}", std::process::id()));
        let src = base.join("source");
        let dst = base.join("session");
        fs::create_dir_all(base.parent().unwrap()).unwrap();
        fs::create_dir(&base).unwrap();
        fs::create_dir(&src).unwrap();
        let job = src.join("job.json");
        let log = src.join("events.jsonl");
        let record = json!({"format":"tm1_job_v1","route":"run.full","job_id":"run"});
        let terminal = json!({"state":"completed","outputs":{"result":"results.h5","metrics":"metrics.json"},"summary":{"converged":true}});
        fs::write(&job, record.to_string()).unwrap();
        fs::write(src.join("terminal.json"), terminal.to_string()).unwrap();
        let event = |id: &str| json!({"type":"state","job_id":id,"data":terminal}).to_string();
        fs::write(&log, event("run")).unwrap();
        assert!(read_job(&job).is_err());
        fs::write(&log, event("stale") + "\n").unwrap();
        assert!(read_job(&job).is_err());
        assert!(!dst.exists());
        fs::write(&log, event("run") + "\n").unwrap();
        assert_eq!(read_job(&job).unwrap(), record);
    }
}
fn rss(handle: RawHandle) -> Option<usize> {
    let mut counters = PROCESS_MEMORY_COUNTERS::default();
    (unsafe {
        GetProcessMemoryInfo(
            handle,
            &mut counters,
            size_of::<PROCESS_MEMORY_COUNTERS>() as u32,
        )
    } != 0)
        .then_some(counters.WorkingSetSize)
}
// Keep per-PID working sets. Shared pages make their sum unsuitable as total memory.
fn webview_rss() -> Option<Vec<Value>> {
    unsafe {
        let snapshot = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0);
        if snapshot == windows_sys::Win32::Foundation::INVALID_HANDLE_VALUE {
            return None;
        }
        let snapshot = OwnedHandle::from_raw_handle(snapshot);
        let mut p = PROCESSENTRY32W {
            dwSize: size_of::<PROCESSENTRY32W>() as u32,
            ..Default::default()
        };
        let mut more = Process32FirstW(snapshot.as_raw_handle(), &mut p);
        let mut pairs = Vec::new();
        while more != 0 {
            if String::from_utf16_lossy(&p.szExeFile)
                .trim_end_matches('\0')
                .eq_ignore_ascii_case("msedgewebview2.exe")
            {
                pairs.push((p.th32ProcessID, p.th32ParentProcessID));
            }
            more = Process32NextW(snapshot.as_raw_handle(), &mut p);
        }
        let mut known = vec![std::process::id()];
        let mut rows = Vec::new();
        while let Some(i) = pairs.iter().position(|(_, parent)| known.contains(parent)) {
            let (pid, parent) = pairs.swap_remove(i);
            known.push(pid);
            let h = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid);
            let bytes = if h.is_null() {
                None
            } else {
                rss(OwnedHandle::from_raw_handle(h).as_raw_handle())
            };
            rows.push(json!({"pid":pid,"parent":parent,"rss":bytes}));
        }
        Some(rows)
    }
}
pub fn sample(worker: RawHandle, pid: u32) -> Reply<Value> {
    let ms = START.get().ok_or("未启动性能测试")?.elapsed().as_secs_f64() * 1000.;
    Ok(
        json!({"sinceMainMs":ms,"spans":std::mem::take(&mut *SPANS.lock().unwrap()),"desktopPid":std::process::id(),"workerPid":pid,"desktopRss":rss(unsafe{GetCurrentProcess()}),"workerRss":rss(worker),"webview":webview_rss()}),
    )
}
#[tauri::command]
pub fn bench_monitor(window: tauri::WebviewWindow) -> Reply<Value> {
    if !enabled() {
        return Err("未启动性能测试".into());
    }
    let monitor = window
        .current_monitor()
        .map_err(|e| e.to_string())?
        .ok_or("未检测到显示器")?;
    let name = monitor
        .name()
        .map(|s| s.encode_utf16().chain([0]).collect::<Vec<_>>());
    let mut settings = DEVMODEW {
        dmSize: size_of::<DEVMODEW>() as u16,
        ..Default::default()
    };
    let hz = name.and_then(|s| {
        (unsafe { EnumDisplaySettingsW(s.as_ptr(), ENUM_CURRENT_SETTINGS, &mut settings) } != 0
            && settings.dmDisplayFrequency > 1)
            .then_some(settings.dmDisplayFrequency)
    });
    let mut report = json!({"name":monitor.name(),"hz":hz,"scale":monitor.scale_factor(),"size":monitor.size(),"mode":mode()});
    // The launcher can select only a real Shanghai scene in an isolated lab.
    if let Ok(grid) = std::env::var("TM1_BENCH_500K") {
        if mode() != "scene" || paths().mode != "test" {
            return Err("大网格基准必须使用独立的三维测试工作区".into());
        }
        let shape = match grid.as_str() {
            "200x50x50" => [200, 50, 50],
            "208x49x49" => [208, 49, 49],
            _ => return Err("大网格基准尺寸无效".into()),
        };
        let runs = std::env::var("TM1_BENCH_RUNS")
            .ok()
            .and_then(|s| s.parse::<u32>().ok())
            .filter(|&n| (1..=101).contains(&n))
            .ok_or("大网格基准次数无效")?;
        report["full"] = json!({"shape":shape,"runs":runs});
    }
    Ok(report)
}
#[tauri::command]
pub fn record_bench(app: tauri::AppHandle, report: Value) -> Reply<()> {
    if !enabled() {
        return Err("未启动性能测试".into());
    }
    let mut report = report;
    report["workspace_id"] = json!(paths().id);
    report["workspace_mode"] = json!(paths().mode);
    let file = paths()
        .v1
        .join(format!("benchmark-{}.json", std::process::id()));
    fs::File::create_new(file)
        .and_then(|mut f| std::io::Write::write_all(&mut f, report.to_string().as_bytes()))
        .map_err(|e| e.to_string())?;
    app.exit(if report["passed"] == true { 0 } else { 1 });
    Ok(())
}
