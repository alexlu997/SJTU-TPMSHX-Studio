use crate::{
    block::Pinned,
    engine::{Reply, Worker},
    save,
    study::{self, fail, ok},
    workspace::{self, paths},
    RecoverLock, Session,
};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    collections::HashMap,
    fs::{self, File, OpenOptions},
    io::{Read, Write},
    os::windows::{ffi::OsStrExt, fs::OpenOptionsExt, io::AsRawHandle},
    path::{Path, PathBuf},
};
use tauri::Manager;
use windows::{
    core::{w, PCWSTR},
    Win32::{
        Foundation::HWND,
        System::{Com::*, SystemInformation::GetSystemTime},
        UI::{Shell::*, WindowsAndMessaging::SW_SHOWNORMAL},
    },
};
use windows_sys::Win32::{
    Security::Cryptography::{BCryptGenRandom, BCRYPT_USE_SYSTEM_PREFERRED_RNG},
    Storage::FileSystem::*,
};

const NAMES: [&str; 7] = [
    "Lfield.csv",
    "tfield.csv",
    "geometry.csv",
    "controls.csv",
    "ports.csv",
    "ntop_mapping.json",
    "provenance.json",
];
pub(crate) const V2_NAMES: [&str; 14] = [
    "Lfield.csv",
    "tfield.csv",
    "geometry.csv",
    "controls.csv",
    "ports.csv",
    "phase_x.csv",
    "phase_y.csv",
    "phase_z.csv",
    "grad_phase_x.csv",
    "grad_phase_y.csv",
    "grad_phase_z.csv",
    "ntop_formula_zh.md",
    "ntop_mapping.json",
    "provenance.json",
];
pub(crate) const V2_IMPLICIT_NAMES: [&str; 15] = [
    "Lfield.csv",
    "tfield.csv",
    "geometry.csv",
    "controls.csv",
    "ports.csv",
    "phase_x.csv",
    "phase_y.csv",
    "phase_z.csv",
    "grad_phase_x.csv",
    "grad_phase_y.csv",
    "grad_phase_z.csv",
    "ntop_formula_zh.md",
    "tpms_implicit.csv",
    "ntop_mapping.json",
    "provenance.json",
];
pub(crate) const V2_FORMAT: &str = "tm1.ntop-reverse-mapping/2";
const DENIED: &str = "path_denied";
const UNKNOWN: &str = "publish_unknown";
const IO: &str = "io";

#[derive(Default)]
pub struct Publications {
    pub(crate) cancelled: HashMap<String, Value>,
    published: HashMap<String, (u32, String, Intent)>,
    failures: HashMap<String, &'static str>,
    pending: Option<Pending>,
    pub(crate) deferred_recovery: bool,
}
impl Publications {
    pub(crate) fn revoke_generation(&mut self, generation: u32) {
        self.published.retain(|_, (g, _, _)| *g != generation);
    }
}

#[derive(Clone, PartialEq)]
struct Pending {
    owner: study::Lease,
    snap: Value,
    confirmation: Value,
}
#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub(crate) struct Member {
    pub(crate) name: String,
    pub(crate) bytes: u64,
    pub(crate) sha256: String,
}
#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
struct Intent {
    job: Value,
    parent: PathBuf,
    parent_id: [u32; 3],
    folder_id: [u32; 3],
    folder_label: String,
    staging: String,
    plan_sha256: String,
    files: Vec<Member>,
    #[serde(default)]
    metadata: PackageMeta,
}

pub(crate) fn identity(dir: &Pinned) -> Reply<[u32; 3]> {
    let mut info = BY_HANDLE_FILE_INFORMATION::default();
    if !save::local_handle(dir.file())
        || unsafe { GetFileInformationByHandle(dir.file().as_raw_handle(), &mut info) } == 0
    {
        return Err(DENIED.into());
    }
    Ok([
        info.dwVolumeSerialNumber,
        info.nFileIndexHigh,
        info.nFileIndexLow,
    ])
}

pub(crate) fn verify_parent(parent: &Path, protected: &[&Path]) -> Reply<Vec<Pinned>> {
    let raw = parent.to_str().ok_or(DENIED)?;
    if raw.split(['\\', '/']).any(|c| matches!(c, "." | "..")) {
        return Err(DENIED.into());
    }
    let mut pins = workspace::pin_chain(parent).map_err(|_| DENIED)?;
    if pins.is_empty() {
        pins.push(Pinned::new(parent.to_owned()).map_err(|_| DENIED)?);
    }
    let actual = pins.last().unwrap().absolute_name()?;
    if actual.to_string_lossy().to_uppercase() != raw.replace('/', "\\").to_uppercase() {
        return Err(DENIED.into());
    }
    for root in protected {
        let pin = Pinned::new(root.to_path_buf())?;
        let id = identity(&pin)?;
        for dir in &pins {
            if identity(dir)? == id {
                return Err(DENIED.into());
            }
        }
    }
    Ok(pins)
}
pub(crate) fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}
pub struct Destination {
    pub(crate) path: PathBuf,
    _pins: Vec<Pinned>,
}
pub fn destination(path: PathBuf) -> Reply<Destination> {
    let exe = std::env::current_exe().map_err(io_error)?;
    let pins = verify_parent(&path, &[&paths().root, exe.parent().unwrap()])?;
    Ok(Destination { path, _pins: pins })
}

pub(crate) fn token() -> Reply<String> {
    let mut bytes = [0u8; 32];
    if unsafe {
        BCryptGenRandom(
            std::ptr::null_mut(),
            bytes.as_mut_ptr(),
            32,
            BCRYPT_USE_SYSTEM_PREFERRED_RNG,
        )
    } != 0
    {
        return Err(IO.into());
    }
    Ok(bytes.iter().map(|b| format!("{b:02x}")).collect())
}
fn label() -> Reply<String> {
    let t = unsafe { GetSystemTime() };
    Ok(format!(
        "TM1-nTop-{:04}{:02}{:02}T{:02}{:02}{:02}Z-{}",
        t.wYear,
        t.wMonth,
        t.wDay,
        t.wHour,
        t.wMinute,
        t.wSecond,
        workspace::uuid()?
    ))
}
fn valid_label(s: &str) -> bool {
    s.is_ascii()
        && s.len() == 62
        && s.starts_with("TM1-nTop-")
        && s[9..17].bytes().all(|b| b.is_ascii_digit())
        && &s[17..18] == "T"
        && s[18..24].bytes().all(|b| b.is_ascii_digit())
        && &s[24..26] == "Z-"
        && study::id(&s[26..])
}
#[derive(Clone, Debug, Default, Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
struct PackageMeta {
    format: Option<String>,
    include_implicit: Option<bool>,
    #[serde(default)]
    warnings_zh: Vec<String>,
    warning_sha256: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    adjoint: Option<AdjointReceipt>,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
struct AdjointReceipt {
    states: Value,
    design: Value,
    watermark: Option<String>,
}

impl PackageMeta {
    fn from_staged(staged: &Value) -> Reply<Self> {
        serde_json::from_value(json!({
            "format":staged["format"], "include_implicit":staged["include_implicit"],
            "warnings_zh":staged.get("warnings_zh").cloned().unwrap_or_else(|| json!([])),
            "warning_sha256":staged["warning_sha256"],
            "adjoint":staged.get("states").map(|states| json!({
                "states":states, "design":staged["design"], "watermark":staged["watermark"]
            }))
        }))
        .map_err(|_| IO.into())
    }

    fn names(&self, plan: &str) -> Reply<&'static [&'static str]> {
        let names: &[&str] = match (self.format.as_deref(), self.include_implicit) {
            (None, None) if self == &Self::default() => &NAMES,
            (Some(V2_FORMAT), Some(false)) => &V2_NAMES,
            (Some(V2_FORMAT), Some(true)) => &V2_IMPLICIT_NAMES,
            _ => return Err(IO.into()),
        };
        let warning = (!self.warnings_zh.is_empty()).then(|| {
            hex(&Sha256::digest(
                serde_json::to_vec(&json!([plan, self.warnings_zh])).unwrap(),
            ))
        });
        if warning != self.warning_sha256 || !study::hash(plan) {
            return Err(IO.into());
        }
        if let Some(a) = &self.adjoint {
            let research = a.states["handoff"] == "research_only";
            let status = if research { "rejected" } else { "eligible" };
            if a.states
                != json!({
                    "recompute":"passed", "comparison":"improved", "physical":"passed",
                    "qc":if warning.is_some() { "warn" } else { "pass" },
                    "design":status, "handoff":if research { "research_only" } else { "ready" }
                })
                || a.watermark.as_deref() != research.then_some("research_unqualified")
                || a.design["status"] != status
                || a.design["eligible"] != !research
                || !a.design["reasons"].as_array().is_some_and(|reasons| {
                    reasons.is_empty() != research
                        && reasons
                            .iter()
                            .all(|r| r.as_str().is_some_and(|s| !s.trim().is_empty()))
                })
            {
                return Err(IO.into());
            }
        }
        Ok(names)
    }
}
fn members(staged: &Value) -> Reply<Vec<Member>> {
    let files: Vec<Member> = serde_json::from_value(staged["files"].clone()).map_err(|_| IO)?;
    let meta = PackageMeta::from_staged(staged)?;
    check_members(&files, &meta, staged["plan_sha256"].as_str().ok_or(IO)?)?;
    Ok(files)
}
fn check_members(files: &[Member], meta: &PackageMeta, plan: &str) -> Reply<()> {
    let names = meta.names(plan)?;
    if files.len() != names.len() {
        return Err(IO.into());
    }
    let mut total = 0;
    for (name, m) in names.iter().zip(files) {
        if m.name != *name
            || m.bytes == 0
            || !study::hash(&m.sha256)
            || m.bytes > 512 * 1024 * 1024 - total
        {
            return Err(IO.into());
        }
        total += m.bytes;
    }
    Ok(())
}
fn exact(dir: &Path, files: &[Member]) -> Reply<()> {
    let mut entries = fs::read_dir(dir).map_err(|_| IO)?;
    let mut count = 0;
    for entry in entries.by_ref() {
        let name = entry.map_err(|_| IO)?.file_name();
        if !files.iter().any(|m| name.to_str() == Some(m.name.as_str())) {
            return Err(IO.into());
        }
        count += 1;
    }
    if count != files.len() {
        return Err(IO.into());
    }
    Ok(())
}
pub(crate) fn io_error(e: std::io::Error) -> String {
    if matches!(e.raw_os_error(), Some(39 | 112)) {
        "disk_full"
    } else {
        IO
    }
    .into()
}
pub(crate) fn create(p: &Path) -> Reply<File> {
    OpenOptions::new()
        .write(true)
        .create_new(true)
        .share_mode(0)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT)
        .open(p)
        .map_err(io_error)
}
pub(crate) fn transfer(file: &mut File, m: &Member, mut dest: Option<File>) -> Reply<()> {
    if file.metadata().map_err(io_error)?.len() != m.bytes {
        return Err(IO.into());
    }
    let mut digest = Sha256::new();
    let mut buf = vec![0u8; 128 * 1024];
    let mut read = 0;
    loop {
        let n = file.read(&mut buf).map_err(io_error)?;
        if n == 0 {
            break;
        }
        read += n as u64;
        if read > m.bytes {
            return Err(IO.into());
        }
        digest.update(&buf[..n]);
        if let Some(ref mut dst) = dest {
            dst.write_all(&buf[..n]).map_err(io_error)?
        }
    }
    if read != m.bytes || hex(&digest.finalize()) != m.sha256 {
        return Err(IO.into());
    }
    if let Some(dst) = dest {
        dst.sync_all().map_err(io_error)?
    }
    Ok(())
}
fn check_files(pin: &Pinned, files: &[Member]) -> Reply<()> {
    let path = pin.absolute_name()?;
    exact(&path, files)?;
    let mut handles = vec![];
    for m in files {
        let mut f = pin.open_leaf(&m.name)?;
        transfer(&mut f, m, None)?;
        handles.push(f);
    }
    exact(&path, files)
}
fn write_record(journal: &Path, name: &str, record: &Intent) -> Reply<()> {
    let mut file = create(&journal.join(name))?;
    file.write_all(&serde_json::to_vec(record).map_err(|_| IO)?)
        .map_err(io_error)?;
    file.sync_all().map_err(io_error)
}
fn read_record(journal: &Pinned, name: &str, job: &Value) -> Reply<Intent> {
    let data = journal.read_bounded(name)?;
    let r: Intent = serde_json::from_slice(&data).map_err(|_| UNKNOWN)?;
    if r.job != *job
        || !valid_label(&r.folder_label)
        || !r.staging.starts_with(".tm1-")
        || !study::id(&r.staging[5..])
    {
        return Err(UNKNOWN.into());
    }
    check_members(&r.files, &r.metadata, &r.plan_sha256)?;
    Ok(r)
}
impl Intent {
    fn verified(&self, protected: &[&Path]) -> Reply<Vec<Pinned>> {
        let mut pins = verify_parent(&self.parent, protected)?;
        if identity(pins.last().unwrap())? != self.parent_id {
            return Err(UNKNOWN.into());
        }
        let target = Pinned::new(self.parent.join(&self.folder_label))?;
        if identity(&target)? != self.folder_id
            || target.absolute_name()?.file_name() != Some(self.folder_label.as_ref())
        {
            return Err(UNKNOWN.into());
        }
        check_files(&target, &self.files)?;
        pins.push(target);
        Ok(pins)
    }
    fn receipt(&self, reveal: Option<&str>) -> Value {
        let mut data = json!({"request_id":self.job["request_id"],"folder_label":self.folder_label,"plan_sha256":self.plan_sha256,
            "provenance_sha256":self.files.last().unwrap().sha256,"files":self.files,"reveal_token":reveal,"warnings_zh":self.metadata.warnings_zh,"warning_sha256":self.metadata.warning_sha256,"format":self.metadata.format,"include_implicit":self.metadata.include_implicit});
        if let Some(a) = &self.metadata.adjoint {
            data["states"] = a.states.clone();
            data["design"] = a.design.clone();
            data["watermark"] = json!(a.watermark);
        }
        data
    }
}

#[cfg(test)]
pub(crate) static COMMIT_CALLS: std::sync::atomic::AtomicUsize =
    std::sync::atomic::AtomicUsize::new(0);

fn commit(
    source: &Path,
    parent: &Path,
    journal: &Path,
    snap: &Value,
    protected: &[&Path],
    name: String,
) -> Reply<Intent> {
    #[cfg(test)]
    COMMIT_CALLS.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
    let staged = &snap["staged"];
    let files = members(staged)?;
    if !valid_label(&name) {
        return Err(DENIED.into());
    }
    let pins = verify_parent(parent, protected)?;
    let parent_pin = pins.last().unwrap();
    let src = workspace::pin_chain(source)?;
    let out = src.last().ok_or(IO)?;
    exact(source, &files)?;
    let absolute: Vec<_> = parent_pin
        .absolute_name()?
        .as_os_str()
        .encode_wide()
        .chain([0])
        .collect();
    let mut free = 0;
    if unsafe {
        GetDiskFreeSpaceExW(
            absolute.as_ptr(),
            &mut free,
            std::ptr::null_mut(),
            std::ptr::null_mut(),
        )
    } == 0
    {
        return Err(IO.into());
    }
    if free < files.iter().map(|m| m.bytes).sum::<u64>() {
        return Err("disk_full".into());
    }
    let mut inputs = Vec::new();
    for m in &files {
        inputs.push(out.open_leaf(&m.name)?)
    }
    let staging = format!(".tm1-{}", workspace::uuid()?);
    let path = parent.join(&staging);
    fs::create_dir(&path).map_err(io_error)?;
    let dir = Pinned::for_rename(path.clone())?;
    if dir.absolute_name()? != parent_pin.absolute_name()?.join(&staging) {
        return Err(DENIED.into());
    }
    let intent = Intent {
        job: snap["job"].clone(),
        parent: parent.to_path_buf(),
        parent_id: identity(parent_pin)?,
        folder_id: identity(&dir)?,
        folder_label: name,
        staging,
        plan_sha256: staged["plan_sha256"].as_str().unwrap().into(),
        files,
        metadata: PackageMeta::from_staged(staged)?,
    };
    if intent.parent_id[0] != intent.folder_id[0] {
        return Err(DENIED.into());
    }
    write_record(journal, "intent.json", &intent)?;
    for (m, f) in intent.files.iter().zip(&mut inputs) {
        transfer(f, m, Some(create(&path.join(&m.name))?))?;
    }
    check_files(&dir, &intent.files)?;
    exact(source, &intent.files)?;
    let dest = parent.join(&intent.folder_label);
    save::publish(dir.file(), &dest, false).map_err(|_| {
        if dest.symlink_metadata().is_ok() {
            "destination_exists"
        } else {
            IO
        }
    })?;
    drop(dir);
    let _pins = intent.verified(protected).map_err(|_| UNKNOWN)?;
    write_record(journal, "receipt.json", &intent).map_err(|_| UNKNOWN)?;
    Ok(intent)
}
pub(crate) fn journal(job: &Value, init: bool) -> Reply<(PathBuf, Vec<Pinned>)> {
    let id = job["request_id"]
        .as_str()
        .filter(|s| study::id(s))
        .ok_or(IO)?;
    let dir = paths().v1.join("studies").join("_exports");
    let mut pins = workspace::pin_chain(dir.parent().unwrap())?;
    if init {
        pins.push(workspace::directory(&dir)?);
        fs::create_dir(dir.join(id)).map_err(io_error)?;
    } else {
        pins.push(Pinned::new(dir.clone())?)
    }
    pins.push(Pinned::new(dir.join(id))?);
    Ok((dir.join(id), pins))
}
fn reconcile(journal: &Pinned, job: &Value, staged: &Value, protected: &[&Path]) -> Reply<Intent> {
    let intent = read_record(journal, "intent.json", job)?;
    if staged["plan_sha256"] != intent.plan_sha256
        || intent.files != members(staged)?
        || intent.metadata != PackageMeta::from_staged(staged)?
    {
        return Err(UNKNOWN.into());
    }
    let _pins = intent.verified(protected)?;
    let dir = journal.absolute_name()?;
    if dir.join("receipt.json").try_exists().map_err(io_error)? {
        if read_record(journal, "receipt.json", job)? != intent {
            return Err(UNKNOWN.into());
        }
    } else {
        write_record(&dir, "receipt.json", &intent)?
    }
    Ok(intent)
}
fn ack(snap: &Value, outcome: &str) -> Value {
    let s = &snap["staged"];
    json!({"v":1,"job":snap["job"],"plan_sha256":s["plan_sha256"],"outcome":outcome,
        "provenance_sha256":if outcome=="published"{s["files"].as_array().and_then(|a| a.last()).filter(|m| m["name"] == "provenance.json").map_or(Value::Null, |m| m["sha256"].clone())}else{Value::Null}})
}
fn confirmed(reply: &Value, confirmation: &Value) -> bool {
    let data = &reply["data"];
    reply["ok"] == true
        && data["job"] == confirmation["job"]
        && data["kind"] == "export"
        && data["settled"] == true
        && data["state"]
            == if confirmation["outcome"] == "published" {
                "completed"
            } else {
                "failed"
            }
}

const DEFERRED_IO: &str = "__TM1_DEFERRED_IO__";

#[cfg(test)]
static TEST_ACK_IO_FAILURES: std::sync::atomic::AtomicUsize =
    std::sync::atomic::AtomicUsize::new(0);

#[cfg(test)]
pub(crate) fn test_ack_io_failures() -> usize {
    TEST_ACK_IO_FAILURES.load(std::sync::atomic::Ordering::SeqCst)
}

// Only the acknowledgement is repeatable. Never retry the file transaction.
async fn confirm(w: &mut Worker, confirmation: &Value) -> Reply<()> {
    confirm_mode(w, confirmation, false).await
}

async fn confirm_mode(w: &mut Worker, confirmation: &Value, defer_io: bool) -> Reply<()> {
    let query = json!({"v":1,"op":"status","job":confirmation["job"]});
    let exchange = async {
        let delays: &[u64] = if defer_io { &[0] } else { &[0, 150, 400, 900] };
        for &delay in delays {
            if delay > 0 {
                tokio::time::sleep(std::time::Duration::from_millis(delay)).await;
            }
            let reply = study::rpc(w, "study.publish_ack", confirmation).await?;
            if confirmed(&reply, confirmation) {
                return Ok(());
            }
            #[cfg(test)]
            if reply["ok"] == false && reply["error"]["code"] == "io" {
                TEST_ACK_IO_FAILURES.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            }
            if defer_io && reply["ok"] == false && reply["error"]["code"] == "io" && w.alive() {
                return Err(DEFERRED_IO.into());
            }
            let status = study::rpc(w, "study.status", &query).await?;
            if confirmed(&status, confirmation) {
                return Ok(());
            }
            if defer_io && status["ok"] == false && status["error"]["code"] == "io" && w.alive() {
                return Err(DEFERRED_IO.into());
            }
            if status["ok"] == true
                && (status["data"]["job"] != confirmation["job"]
                    || status["data"]["state"] != "publishing"
                    || status["data"]["settled"] != false)
            {
                break;
            }
        }
        Err(engine_error())
    };
    tokio::time::timeout(std::time::Duration::from_secs(6), exchange)
        .await
        .map_err(|_| engine_error())?
}

async fn verified_target(task: Value) -> bool {
    tauri::async_runtime::spawn_blocking(move || -> Reply<Intent> {
        let exe = std::env::current_exe().map_err(io_error)?;
        let (_, pins) = journal(&task["job"], false)?;
        reconcile(
            pins.last().unwrap(),
            &task["job"],
            &task["staged"],
            &[&paths().root, exe.parent().unwrap()],
        )
    })
    .await
    .is_ok_and(|r| r.is_ok())
}

pub async fn recover(session: &Session, w: &mut Worker) -> Reply<()> {
    let pending = session.exports.recover_lock().pending.clone();
    if !w.study_ops.iter().any(|x| x == "study.publish_ack") {
        return if pending.is_some() {
            Err(engine_error())
        } else {
            Ok(())
        };
    }
    let caps = study::rpc(w, "study.caps", &json!({"v":1,"op":"caps"})).await?;
    if caps["ok"] != true {
        return Err(engine_error());
    }
    if caps["data"]["owner"] == "recovering" {
        // Keep the Worker alive in restricted mode so in-process recovery can finish on refresh.
        session.exports.recover_lock().deferred_recovery = true;
        return Ok(());
    }
    if caps["data"]["owner"] == "study" {
        return Err(engine_error());
    }
    if let Some(p) = pending {
        if session.sweep.recover_lock().study.as_ref() != Some(&p.owner) {
            return Err(engine_error());
        }
        let query = json!({"v":1,"op":"status","job":p.snap["job"]});
        let status = study::rpc(w, "study.status", &query).await?;
        if status["ok"] == false && status["error"]["code"] == "io" {
            session.exports.recover_lock().deferred_recovery = true;
            return Ok(());
        }
        if status["ok"] != true || status["data"]["job"] != p.snap["job"] {
            return Err(engine_error());
        }
        if p.confirmation["outcome"] == "published" && !verified_target(p.snap.clone()).await {
            return Err("已发布的文件未通过复核，请核对原目标后重新连接，请勿重复导出。".into());
        }
        if !confirmed(&status, &p.confirmation) {
            if caps["data"]["active"] != p.snap["job"]
                || status["data"]["state"] != "publishing"
                || status["data"]["staged"] != p.snap["staged"]
            {
                return Err(engine_error());
            }
            if let Err(err) = confirm_mode(w, &p.confirmation, true).await {
                if err == DEFERRED_IO {
                    session.exports.recover_lock().deferred_recovery = true;
                    return Ok(());
                }
                return Err(err);
            }
        }
        let mut exports = session.exports.recover_lock();
        if exports.pending.as_ref() != Some(&p) {
            return Err(engine_error());
        }
        exports.pending = None;
        exports.deferred_recovery = false;
        return Ok(());
    }
    if caps["data"]["owner"] != "publishing" {
        session.exports.recover_lock().deferred_recovery = false;
        return Ok(());
    }
    let key = &caps["data"]["active"];
    let status = study::rpc(w, "study.status", &json!({"v":1,"op":"status","job":key})).await?;
    if status["ok"] == false && status["error"]["code"] == "io" {
        session.exports.recover_lock().deferred_recovery = true;
        return Ok(());
    }
    let snap = &status["data"];
    if status["ok"] != true
        || snap["job"] != *key
        || snap["state"] != "publishing"
        || snap["settled"] != false
    {
        return Err(engine_error());
    }
    session.exports.recover_lock().deferred_recovery = false;
    let res = if snap["kind"] == "ntop_build" {
        crate::ntop_build::recover_publication(session, w, snap).await
    } else {
        let success = verified_target(snap.clone()).await;
        match confirm_mode(
            w,
            &ack(snap, if success { "published" } else { "unknown" }),
            true,
        )
        .await
        {
            Ok(()) => Ok(()),
            Err(err) if err == DEFERRED_IO => {
                session.exports.recover_lock().deferred_recovery = true;
                Ok(())
            }
            Err(err) => Err(err),
        }
    };
    if res.is_err() {
        session.exports.recover_lock().deferred_recovery = true;
    }
    res
}
fn engine_error() -> String {
    crate::engine::OFFLINE.into()
}

pub async fn publish(
    session: &Session,
    owner: &study::Lease,
    sid: String,
    snap: Value,
    parent: Option<Destination>,
    permit: tokio::sync::MutexGuard<'_, ()>,
) -> Reply<()> {
    let generation = owner.generation;
    let task = snap.clone();
    let research_plan = owner.research_plan.clone();
    let result = tauri::async_runtime::spawn_blocking(move || -> Reply<Intent> {
        let staged = &task["staged"];
        if research_plan.is_some() != (staged["states"]["handoff"] == "research_only")
            || research_plan.is_some() != (staged["watermark"] == "research_unqualified")
            || research_plan.is_some_and(|plan| staged["plan_sha256"] != plan)
        {
            return Err(IO.into());
        }
        if !sid
            .rsplit_once('-')
            .is_some_and(|(id, pid)| study::id(id) && pid.parse::<u32>().is_ok())
        {
            return Err(IO.into());
        }
        let (dir, _pins) = journal(&task["job"], true)?;
        let source = paths()
            .v1
            .join("tmp")
            .join(sid)
            .join(task["job"]["request_id"].as_str().unwrap())
            .join("out");
        let exe = std::env::current_exe().map_err(io_error)?;
        let selected = parent.ok_or(DENIED)?;
        commit(
            &source,
            &selected.path,
            &dir,
            &task,
            &[&paths().root, exe.parent().unwrap()],
            label()?,
        )
    })
    .await;
    let outcome = match result {
        Ok(Ok(intent)) => {
            if let Ok(reveal) = token() {
                session.exports.recover_lock().published.insert(
                    intent.job["request_id"].as_str().unwrap().into(),
                    (generation, reveal, intent),
                );
            }
            "published"
        }
        Ok(Err(e)) if e != UNKNOWN => {
            let code = match e.as_str() {
                "disk_full" => "disk_full",
                "destination_exists" => "destination_exists",
                "path_denied" => DENIED,
                _ => IO,
            };
            session
                .exports
                .recover_lock()
                .failures
                .insert(snap["job"]["request_id"].as_str().unwrap().into(), code);
            "aborted"
        }
        _ => "unknown",
    };
    let confirmation = ack(&snap, outcome);
    let pending = Pending {
        owner: owner.clone(),
        snap,
        confirmation: confirmation.clone(),
    };
    {
        let mut records = session.exports.recover_lock();
        if records.pending.is_some() {
            return Err(engine_error());
        }
        records.pending = Some(pending.clone());
    }
    drop(permit);
    let mut w = session.current(generation).await?;
    if session.sweep.recover_lock().study.as_ref() != Some(owner) {
        return Err(engine_error());
    }
    confirm(&mut w, &confirmation).await?;
    let mut records = session.exports.recover_lock();
    if records.pending.as_ref() != Some(&pending) {
        return Err(engine_error());
    }
    records.pending = None;
    Ok(())
}

pub fn merge(session: &Session, generation: u32, value: &mut Value) {
    if value["data"]["kind"] == "export" && value["data"]["state"] == "failed" {
        if let Some(id) = value["data"]["job"]["request_id"].as_str() {
            if let Some(code) = session.exports.recover_lock().failures.get(id) {
                value["data"]["error"] = study::error(code);
            }
        }
    }
    if value["data"]["kind"] != "export" || value["data"]["state"] != "completed" {
        return;
    }
    let job = &value["data"]["job"];
    let Some(id) = job["request_id"].as_str() else {
        return;
    };
    let live = session.exports.recover_lock().published.get(id).cloned();
    let receipt = if let Some((g, token, intent)) = live.filter(|(_, _, i)| i.job == *job) {
        Some(intent.receipt((g == generation).then_some(token.as_str())))
    } else {
        journal(job, false)
            .and_then(|(_, pins)| read_record(pins.last().unwrap(), "receipt.json", job))
            .ok()
            .map(|i| i.receipt(None))
    };
    if let Some(data) = receipt {
        value["data"]["result"] = json!({"type":"export","value":data})
    } else {
        value["data"]["state"] = json!("failed");
        value["data"]["error"] = study::error(UNKNOWN)
    }
}
pub(crate) fn choose_native(owner: isize, purpose: &str) -> windows::core::Result<Option<PathBuf>> {
    struct Apartment;
    impl Drop for Apartment {
        fn drop(&mut self) {
            unsafe { CoUninitialize() }
        }
    }
    unsafe {
        CoInitializeEx(None, COINIT_APARTMENTTHREADED).ok()?;
        let _apt = Apartment;
        let dialog: IFileOpenDialog =
            CoCreateInstance(&FileOpenDialog, None, CLSCTX_INPROC_SERVER)?;
        dialog.SetOptions(
            dialog.GetOptions()?
                | if purpose == "choose_exe" {
                    FOS_FILEMUSTEXIST
                } else {
                    FOS_PICKFOLDERS
                }
                | FOS_FORCEFILESYSTEM
                | FOS_PATHMUSTEXIST
                | FOS_NOCHANGEDIR
                | FOS_NODEREFERENCELINKS
                | FOS_DONTADDTORECENT,
        )?;
        dialog.SetTitle(match purpose {
            "choose_exe" => w!("选择已安装的 ntopcl.exe"),
            "choose_templates" => w!("选择 nTop 模板文件夹"),
            "build" => w!("选择 nTop 建模结果的上级文件夹"),
            _ => w!("选择 nTop 逆向包的上级文件夹"),
        })?;
        if let Err(err) = dialog.Show(Some(HWND(owner as _))) {
            if err.code().0 as u32 == 0x800704c7 {
                return Ok(None);
            }
            return Err(err);
        }
        let name = dialog.GetResult()?.GetDisplayName(SIGDN_FILESYSPATH)?;
        let path = name.to_string();
        CoTaskMemFree(Some(name.0.cast()));
        Ok(Some(PathBuf::from(path?)))
    }
}

pub(crate) fn validate_research(request: &Value) -> Result<(), &'static str> {
    let digest = hex(&Sha256::digest(
        serde_json::to_vec(&json!([
            "research_unqualified",
            "phase_v2",
            request["plan_sha256"]
        ]))
        .map_err(|_| "invalid")?,
    ));
    if request["research_handoff"] != true
        || request["route"] != "phase_v2"
        || request["research_acknowledgment_sha256"] != digest
        || request["confirmed_warning_sha256"] == digest
    {
        return Err("research_ack_required");
    }
    Ok(())
}

pub(crate) fn save_request(request: &Value) -> Result<Value, &'static str> {
    let ty = if request.get("route").is_some() {
        "ResearchSave"
    } else {
        "Save"
    };
    study::validate(request, ty)?;
    let mut task = request.as_object().ok_or("invalid")?.clone();
    task.remove("v");
    task.remove("request_id");
    task.insert("kind".into(), json!("export"));
    Ok(json!({"v":1,"op":"submit","request_id":request["request_id"],"task":task}))
}

#[tauri::command]
pub async fn ntop_save(
    app: tauri::AppHandle,
    window: tauri::WebviewWindow,
    generation: u32,
    request: Value,
) -> Reply<Value> {
    let session = app.state::<Session>();
    if !study::generation_ok(&session, generation) {
        return Ok(fail("stale_generation"));
    }
    let req = match save_request(&request) {
        Ok(req) => req,
        Err(code) => return Ok(fail(code)),
    };
    let rid = request["request_id"].as_str().unwrap();
    let Ok(_dialog) = session.dialog.try_lock() else {
        return Ok(fail("busy"));
    };
    if let Some(old) = session.exports.recover_lock().cancelled.get(rid) {
        return Ok(if old == &request {
            ok(Value::Null)
        } else {
            fail("request_conflict")
        });
    }
    {
        let mut w = session.current(generation).await?;
        if let Err(code) = w.check_study_write(&req["task"]) {
            return Ok(fail(code));
        }
        if !study::try_complete_deferred_recovery(&session, &mut w).await? {
            return Ok(fail("busy"));
        }
        let prior = study::rpc(
            &mut w,
            "study.lookup",
            &json!({"v":1,"op":"lookup","request_id":rid}),
        )
        .await?;
        if prior["ok"] != true {
            return Ok(prior);
        }
        if !prior["data"].is_null() {
            drop(w);
            return study::start(app.clone(), generation, req, None).await;
        }
        let gate = session.sweep.recover_lock();
        if gate.closing {
            return Ok(fail("closing"));
        }
        if w.close_prompt().is_some() || gate.occupied() {
            return Ok(fail("busy"));
        }
    }
    let owner = window.hwnd().map_err(|_| IO)?.0 as isize;
    let path = tauri::async_runtime::spawn_blocking(move || choose_native(owner, "export")).await;
    let parent = match path {
        Ok(Ok(Some(path))) => path,
        Ok(Ok(None)) => {
            session
                .exports
                .recover_lock()
                .cancelled
                .insert(rid.into(), request);
            return Ok(ok(Value::Null));
        }
        _ => return Ok(fail(DENIED)),
    };
    if !study::generation_ok(&session, generation) {
        return Ok(fail("stale_generation"));
    }
    let Ok(parent) = destination(parent) else {
        return Ok(fail(DENIED));
    };
    study::start(app.clone(), generation, req, Some(parent)).await
}
#[tauri::command]
pub async fn ntop_reveal(app: tauri::AppHandle, generation: u32, request: Value) -> Reply<Value> {
    let session = app.state::<Session>();
    if !study::generation_ok(&session, generation) {
        return Ok(fail("stale_generation"));
    }
    if let Err(code) = study::validate(&request, "Reveal") {
        return Ok(fail(code));
    }
    let intent = session
        .exports
        .recover_lock()
        .published
        .values()
        .find(|(g, t, _)| *g == generation && request["reveal_token"] == *t)
        .map(|(_, _, i)| i.clone());
    let Some(intent) = intent else {
        return crate::ntop_build::reveal(app.clone(), generation, request).await;
    };
    let result = tauri::async_runtime::spawn_blocking(move || -> Reply<bool> {
        let exe = std::env::current_exe().map_err(io_error)?;
        let _pins = intent.verified(&[&paths().root, exe.parent().unwrap()])?;
        let name: Vec<u16> = intent
            .parent
            .join(&intent.folder_label)
            .as_os_str()
            .encode_wide()
            .chain(Some(0))
            .collect();
        if !study::generation_ok(&app.state::<Session>(), generation) {
            return Ok(false);
        }
        let value = unsafe {
            ShellExecuteW(
                None,
                w!("open"),
                PCWSTR(name.as_ptr()),
                None,
                None,
                SW_SHOWNORMAL,
            )
        };
        Ok(value.0 as isize > 32)
    })
    .await;
    Ok(if matches!(result, Ok(Ok(true))) {
        ok(json!({"shown":true}))
    } else {
        fail("stale_source")
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn research_save_binds_consent_to_the_plan_and_keeps_the_warning_separate() {
        let ack = "d4242e3ad9a4b553e941ab76167f66b4e8ef5df29062c57ba4d8233782211e47";
        let ordinary = json!({"v":1,"request_id":workspace::uuid().unwrap(),
            "preview_token":"b".repeat(64),"plan_sha256":"c".repeat(64),"confirmed_warning_sha256":"a".repeat(64)});
        let mut request = ordinary.clone();
        request["route"] = json!("phase_v2");
        request["research_handoff"] = json!(true);
        request["research_acknowledgment_sha256"] = json!(ack);
        assert!(study::validate(&request, "Save").is_err());
        assert!(study::validate(&ordinary, "ResearchSave").is_err());
        for save in [&ordinary, &request] {
            let submitted = save_request(save).unwrap();
            let task = &submitted["task"];
            study::validate(task, "Task").unwrap();
            assert_eq!(submitted["request_id"], save["request_id"]);
            assert_eq!(submitted["op"], "submit");
            assert_eq!(task["kind"], "export");
            for k in [
                "route",
                "research_handoff",
                "research_acknowledgment_sha256",
                "confirmed_warning_sha256",
                "plan_sha256",
                "preview_token",
            ] {
                assert_eq!(task.get(k), save.get(k), "{k}");
            }
            assert!(study::validate(&submitted, "Request").is_err());
        }
        let mut no_warning = request.clone();
        no_warning
            .as_object_mut()
            .unwrap()
            .remove("confirmed_warning_sha256");
        assert!(save_request(&no_warning).unwrap()["task"]
            .get("confirmed_warning_sha256")
            .is_none());
        for key in [
            "route",
            "research_handoff",
            "research_acknowledgment_sha256",
        ] {
            let mut bad = request.clone();
            bad.as_object_mut().unwrap().remove(key);
            assert!(save_request(&bad).is_err(), "{key}");
        }
        for (key, value) in [
            ("route", json!("csv")),
            ("research_handoff", json!(false)),
            ("research_handoff", json!(1)),
            ("confirmed_warning_sha256", json!(ack)),
            ("research_acknowledgment_sha256", json!("a".repeat(64))),
            ("plan_sha256", json!("d".repeat(64))),
            ("mode", json!("remote")),
            ("study_token", json!("e".repeat(64))),
        ] {
            let mut bad = request.clone();
            bad[key] = value;
            assert!(save_request(&bad).is_err(), "{key}");
        }
        let mut remote = json!({"v":1,"request_id":workspace::uuid().unwrap(),"mode":"remote",
            "preview_token":request["preview_token"],"plan_sha256":request["plan_sha256"],
            "target":{"stage":"phase_ntop"},"profile_id":workspace::uuid().unwrap()});
        for ty in ["NtopCheck", "NtopBuild"] {
            if ty == "NtopBuild" {
                remote["check_id"] = json!(workspace::uuid().unwrap());
                remote["execution_sha256"] = json!("a".repeat(64));
                remote["confirmed_transfer_sha256"] = json!("1".repeat(64));
            }
            study::validate(&remote, ty).unwrap();
            for key in [
                "route",
                "research_handoff",
                "research_acknowledgment_sha256",
            ] {
                let mut bad = remote.clone();
                bad[key] = request[key].clone();
                assert!(study::validate(&bad, ty).is_err(), "{ty} {key}");
            }
        }
    }

    #[test]
    fn poisoned_export_lock_preserves_failure_receipts() {
        let session = Session::default();
        let _ = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            let mut exports = session.exports.recover_lock();
            exports.failures.insert("r".into(), "stale_source");
            panic!("interrupted publication");
        }));
        assert!(session.exports.is_poisoned());
        let mut reply = json!({"data":{"kind":"export","state":"failed","job":{"request_id":"r"}}});
        merge(&session, 1, &mut reply);
        assert_eq!(reply["data"]["error"], study::error("stale_source"));
    }

    #[test]
    fn only_a_settled_matching_ack_or_status_confirms_publication() {
        let job = json!({"job_id":"j","request_id":"r"});
        let pending = json!({"job":job,"outcome":"published"});
        let good = ok(json!({"job":job,"settled":true,"state":"completed","kind":"export"}));
        assert!(confirmed(&good, &pending));
        assert!(!confirmed(&study::fail("io"), &pending));
        for key in ["job_id", "request_id"] {
            let mut wrong = good.clone();
            wrong["data"]["job"][key] = json!("other");
            assert!(!confirmed(&wrong, &pending));
        }
        for (k, v) in [
            ("state", json!("failed")),
            ("settled", json!(false)),
            ("kind", json!("quick")),
        ] {
            let mut wrong = good.clone();
            wrong["data"][k] = v;
            assert!(!confirmed(&wrong, &pending));
        }
    }

    #[test]
    fn directory_commit_recovery_and_no_replace() {
        for names in [&NAMES[..], &V2_NAMES[..], &V2_IMPLICIT_NAMES[..]] {
            exercise_commit(names, false);
        }
    }
    #[test]
    fn research_receipt_survives_reconciliation() {
        exercise_commit(&V2_NAMES, true);
    }
    fn exercise_commit(names: &[&str], research: bool) {
        let base = Pinned::new(std::env::temp_dir())
            .unwrap()
            .absolute_name()
            .unwrap();
        let root = base.join(workspace::uuid().unwrap());
        fs::create_dir(&root).unwrap();
        let src = root.join("source");
        let external = root.join("外部");
        let log = root.join("record");
        let crash = root.join("crash");
        let second = root.join("second");
        for p in [&src, &external, &log, &crash, &second] {
            fs::create_dir(p).unwrap()
        }
        let files:Vec<_>=names.iter().map(|name|{
            fs::write(src.join(name),name.as_bytes()).unwrap();
            json!({"name":name,"bytes":name.len(),"sha256":hex(&Sha256::digest(name.as_bytes()))})
        }).collect();
        let mut snap = json!({"job":{"job_id":workspace::uuid().unwrap(),"request_id":workspace::uuid().unwrap()},
            "staged":{"files":files,"plan_sha256":token().unwrap()}});
        if names.len() != NAMES.len() {
            let s = &mut snap["staged"];
            s["format"] = json!(V2_FORMAT);
            s["include_implicit"] = json!(names == V2_IMPLICIT_NAMES);
            s["warnings_zh"] = json!(["请检查偏差"]);
            s["warning_sha256"] = json!(hex(&Sha256::digest(
                serde_json::to_vec(&json!([s["plan_sha256"], s["warnings_zh"]])).unwrap()
            )));
            if research {
                s["states"] = json!({"recompute":"passed","comparison":"improved","physical":"passed",
                    "design":"rejected","qc":"warn","handoff":"research_only"});
                s["watermark"] = json!("research_unqualified");
                s["design"] = json!({"status":"rejected","eligible":false,"reasons":["calibration_transfer"]});
                let mut forged = s.clone();
                forged["design"]["eligible"] = json!(true);
                assert!(members(&forged).is_err());
            }
            let mut changed = s.clone();
            changed["warnings_zh"] = json!([]);
            assert!(members(&changed).is_err());
        }
        let mut swapped = snap["staged"].clone();
        swapped["files"].as_array_mut().unwrap().swap(1, 2);
        assert!(members(&swapped).is_err());
        let name = label().unwrap();
        assert!(valid_label(&name));
        assert!(verify_parent(&external, &[&root]).is_err());
        assert!(verify_parent(&root.join(".\\外部"), &[]).is_err());
        let published = commit(&src, &external, &log, &snap, &[&src], name.clone()).unwrap();
        assert_eq!(
            commit(&src, &external, &second, &snap, &[], name.clone()).unwrap_err(),
            "destination_exists"
        );
        write_record(&crash, "intent.json", &published).unwrap();
        let j = Pinned::new(crash).unwrap();
        let recovered = reconcile(&j, &snap["job"], &snap["staged"], &[]).unwrap();
        assert_eq!(recovered, published);
        for k in ["states", "watermark", "design"] {
            assert_eq!(recovered.receipt(None).get(k), snap["staged"].get(k));
        }
        assert_eq!(
            ack(&snap, "published")["provenance_sha256"],
            recovered.receipt(None)["provenance_sha256"]
        );
        assert_eq!(
            read_record(&j, "receipt.json", &snap["job"]).unwrap(),
            published
        );
        fs::write(external.join(name).join(NAMES[0]), b"corrupt").unwrap();
        assert!(reconcile(&j, &snap["job"], &snap["staged"], &[]).is_err());
        assert!(published.verified(&[]).is_err());
        fs::hard_link(src.join(NAMES[0]), root.join("extra")).unwrap();
        assert!(commit(&src, &external, &log, &snap, &[], label().unwrap()).is_err());
        assert!(study::validate(
            &json!({"v":1,"reveal_token":token().unwrap(),"path":"free"}),
            "Reveal"
        )
        .is_err());
    }
}
