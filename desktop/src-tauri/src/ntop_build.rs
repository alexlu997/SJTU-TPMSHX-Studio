//! Publish one pinned, audited notebook tree and reconcile its immutable journal.
use crate::{
    block::Pinned,
    engine::{Reply, Worker, OFFLINE},
    ntop_save::{
        self as export, create, hex, identity, io_error, journal, token, transfer, verify_parent,
        Destination, Member,
    },
    save,
    study::{self, fail, ok, rpc},
    workspace::{self, paths},
    RecoverLock, Session,
};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    collections::HashMap,
    fs::{self, File},
    io::Write,
    os::windows::{ffi::OsStrExt, io::AsRawHandle},
    path::{Path, PathBuf},
};
use tauri::Manager;
use windows_sys::Win32::Storage::FileSystem::*;

const FORMAT: &str = "tm1.ntop-build/1";
const UNKNOWN: &str = "publish_unknown";
const INVALID: &str = "evidence_invalid";
const ROOT_FILES: [&str; 6] = [
    "model.ntop",
    "probe_values.csv",
    "output.json",
    "inputs.json",
    "job_probes.csv",
    "build_receipt.json",
];
const DIGESTS: [&str; 3] = ["provenance_sha256", "receipt_sha256", "tree_sha256"];
type Id = [u32; 3];

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Reservation {
    job: Value,
    original: Value,
    tree_sha256: Value,
    parent: PathBuf,
    parent_id: Id,
    staging: String,
}

#[derive(Default)]
pub struct Publications {
    live: HashMap<String, (u32, String, Intent)>,
    pending: Option<(study::Lease, Value, Value)>,
    failures: HashMap<String, String>,
}
impl Publications {
    pub(crate) fn revoke_generation(&mut self, generation: u32) {
        self.live.retain(|_, (g, _, _)| *g != generation);
    }
}

#[cfg(test)]
pub(crate) fn test_set_pending_aborted(s: &Session, owner: study::Lease, snap: Value) {
    let ack = confirmation(&snap, "aborted");
    s.builds.recover_lock().pending = Some((owner, snap, ack));
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Bundle {
    format: String,
    include_implicit: bool,
    files: Vec<Member>,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Tree {
    format: String,
    bundle: Bundle,
    artifacts: Vec<Member>,
    receipt: Member,
}

fn sha(value: &Value) -> Reply<String> {
    Ok(hex(&Sha256::digest(
        serde_json::to_vec(value).map_err(|_| INVALID)?,
    )))
}
fn files(s: &Value) -> Reply<Vec<Member>> {
    let tree: Tree = serde_json::from_value(s["tree"].clone()).map_err(|_| INVALID)?;
    let names: &[&str] = if tree.bundle.include_implicit {
        &export::V2_IMPLICIT_NAMES
    } else {
        &export::V2_NAMES
    };
    if s["format"] != FORMAT
        || tree.format != FORMAT
        || tree.bundle.format != export::V2_FORMAT
        || tree.bundle.files.len() != names.len()
        || tree.artifacts.len() != 5
        || tree.receipt.sha256 != s["receipt_sha256"]
        || tree.bundle.files.last().unwrap().sha256 != s["provenance_sha256"]
        || ![
            "execution_sha256",
            "plan_sha256",
            "template_sha256",
            "policy_sha256",
            "schema_sha256",
        ]
        .iter()
        .all(|k| s[*k].as_str().is_some_and(study::hash))
        || tree.artifacts[0].sha256 == s["template_sha256"]
    {
        return Err(INVALID.into());
    }
    let mut all = tree.bundle.files;
    all.extend(tree.artifacts);
    all.push(tree.receipt);
    let mut totals = [0u64; 3];
    let mut rows = vec![];
    for (i, (m, name)) in all
        .iter()
        .zip(names.iter().chain(ROOT_FILES.iter()))
        .enumerate()
    {
        if m.name != *name
            || m.bytes == 0
            || !study::hash(&m.sha256)
            || m.name == "output.json" && m.bytes > 1 << 20
        {
            return Err(INVALID.into());
        }
        let bucket = match i.cmp(&names.len()) {
            std::cmp::Ordering::Less => 0,
            std::cmp::Ordering::Equal => 1,
            _ => 2,
        };
        totals[bucket] = totals[bucket].checked_add(m.bytes).ok_or("capacity")?;
        rows.push(json!([
            if bucket == 0 { "bundle" } else { "root" },
            m.name,
            m.bytes,
            m.sha256
        ]));
    }
    if totals[0] > 512 << 20 || totals[1] > 64 << 20 || totals[2] > 16 << 20 {
        return Err("capacity".into());
    }
    if sha(&json!(rows))? != s["tree_sha256"] {
        return Err(INVALID.into());
    }
    rows.pop();
    if sha(&json!(rows))? != s["content_sha256"] {
        return Err(INVALID.into());
    }
    Ok(all)
}

#[derive(Serialize, Deserialize, Clone, PartialEq)]
#[serde(deny_unknown_fields)]
struct Intent {
    format: String,
    job: Value,
    staged: Value,
    parent: PathBuf,
    parent_id: Id,
    folder_id: Id,
    bundle_id: Id,
    file_ids: Vec<Id>,
    staging: String,
    folder_label: String,
}
struct Held {
    _pins: Vec<Pinned>,
    _files: Vec<File>,
}

fn file_id(file: &File) -> Reply<Id> {
    let mut info = BY_HANDLE_FILE_INFORMATION::default();
    if unsafe { GetFileInformationByHandle(file.as_raw_handle(), &mut info) } == 0
        || info.nNumberOfLinks != 1
        || info.dwFileAttributes & (FILE_ATTRIBUTE_REPARSE_POINT | FILE_ATTRIBUTE_DIRECTORY) != 0
    {
        return Err(INVALID.into());
    }
    Ok([
        info.dwVolumeSerialNumber,
        info.nFileIndexHigh,
        info.nFileIndexLow,
    ])
}
fn exact(pin: &Pinned, names: &[&str]) -> Reply<()> {
    let mut actual = vec![];
    for entry in fs::read_dir(pin.absolute_name()?).map_err(io_error)? {
        actual.push(
            entry
                .map_err(io_error)?
                .file_name()
                .into_string()
                .map_err(|_| INVALID)?,
        );
    }
    actual.sort();
    let mut expected = names.to_vec();
    expected.sort();
    if actual != expected {
        return Err(INVALID.into());
    }
    Ok(())
}
fn check_layers(root: &Pinned, bundle: &Pinned, all: &[Member]) -> Reply<()> {
    let mut top = ROOT_FILES.to_vec();
    top.push("bundle");
    exact(root, &top)?;
    exact(
        bundle,
        &all[..all.len() - 6]
            .iter()
            .map(|m| m.name.as_str())
            .collect::<Vec<_>>(),
    )?;
    if bundle.absolute_name()? != root.absolute_name()?.join("bundle") {
        return Err(INVALID.into());
    }
    Ok(())
}
fn open_tree(root: &Pinned, bundle: &Pinned, all: &[Member]) -> Reply<Vec<File>> {
    check_layers(root, bundle, all)?;
    all.iter()
        .enumerate()
        .map(|(i, m)| if i < all.len() - 6 { bundle } else { root }.open_leaf(&m.name))
        .collect()
}

fn write(journal: &Path, name: &str, record: &impl Serialize) -> Reply<()> {
    let mut file = create(&journal.join(name))?;
    file.write_all(&serde_json::to_vec(record).map_err(|_| INVALID)?)
        .map_err(io_error)?;
    file.sync_all().map_err(io_error)
}

fn check_receipt(root: &Pinned, s: &Value) -> Reply<()> {
    let raw = root.read_bounded("build_receipt.json")?;
    let doc: Value = serde_json::from_slice(&raw).map_err(|_| INVALID)?;
    if hex(&Sha256::digest(&raw)) != s["receipt_sha256"]
        || raw.last() != Some(&b'\n')
        || doc["bundle"] != s["tree"]["bundle"]
        || doc["artifacts"] != s["tree"]["artifacts"]
        || [
            "format",
            "request_id",
            "job_id",
            "plan_sha256",
            "execution_sha256",
            "provenance_sha256",
            "content_sha256",
            "mode",
            "stage",
            "topology",
            "template_sha256",
            "engine_version",
            "schema_sha256",
            "policy_sha256",
            "warning_sha256",
            "t_shell_mm",
            "volumes_mm3",
            "closure_rel",
            "probes",
            "template",
        ]
        .iter()
        .any(|k| doc.get(*k).is_none() || doc[*k] != s[*k])
    {
        return Err(INVALID.into());
    }
    let warnings = s["warnings_zh"].as_array().ok_or(INVALID)?;
    if warnings
        .iter()
        .any(|w| w.as_str().is_none_or(|s| s.len() > 4096))
        || if warnings.is_empty() {
            !s["warning_sha256"].is_null()
        } else {
            sha(&json!([s["plan_sha256"], warnings]))? != s["warning_sha256"]
        }
    {
        return Err(INVALID.into());
    }
    Ok(())
}

impl Intent {
    fn validate(&self, job: &Value) -> Reply<Vec<Member>> {
        if self.format != FORMAT
            || self.job != *job
            || self.staged["job_id"] != job["job_id"]
            || !self.staged["request_id"].as_str().is_some_and(study::id)
            || !self.staging.strip_prefix(".tm1-").is_some_and(study::id)
            || !self
                .folder_label
                .strip_prefix("nTop-建模结果-")
                .is_some_and(study::id)
            || self.parent_id[0] != self.folder_id[0]
            || self.parent_id[0] != self.bundle_id[0]
        {
            return Err(UNKNOWN.into());
        }
        let all = files(&self.staged)?;
        if all.len() != self.file_ids.len() {
            return Err(UNKNOWN.into());
        }
        Ok(all)
    }
    fn check(&self, root: &Pinned, bundle: &Pinned, all: &[Member]) -> Reply<Vec<File>> {
        if identity(root)? != self.folder_id || identity(bundle)? != self.bundle_id {
            return Err(UNKNOWN.into());
        }
        let mut opened = open_tree(root, bundle, all)?;
        for ((file, m), expected) in opened.iter_mut().zip(all).zip(&self.file_ids) {
            if file_id(file)? != *expected {
                return Err(UNKNOWN.into());
            }
            transfer(file, m, None)?;
        }
        check_receipt(root, &self.staged)?;
        check_layers(root, bundle, all)?;
        Ok(opened)
    }
    fn verified(&self) -> Reply<Held> {
        let all = self.validate(&self.job)?;
        let exe = std::env::current_exe().map_err(io_error)?;
        let mut pins = verify_parent(&self.parent, &[&paths().root, exe.parent().ok_or(INVALID)?])?;
        if identity(pins.last().ok_or(UNKNOWN)?)? != self.parent_id {
            return Err(UNKNOWN.into());
        }
        let target = self.parent.join(&self.folder_label);
        let dir = Pinned::new(target.clone())?;
        if dir.absolute_name()? != target {
            return Err(UNKNOWN.into());
        }
        let bundle = Pinned::new(target.join("bundle"))?;
        let opened = self.check(&dir, &bundle, &all)?;
        pins.extend([dir, bundle]);
        Ok(Held {
            _pins: pins,
            _files: opened,
        })
    }
    fn receipt(&self, reveal: Option<&str>) -> Value {
        let mut result = json!({"folder_label":self.folder_label,"reveal_token":reveal,
            "model_bytes":self.staged["tree"]["artifacts"][0]["bytes"],
            "bundle_count":self.staged["tree"]["bundle"]["files"].as_array().map(Vec::len)});
        for key in [
            "format",
            "request_id",
            "plan_sha256",
            "execution_sha256",
            "tree_sha256",
            "receipt_sha256",
            "provenance_sha256",
            "mode",
            "stage",
            "topology",
            "template_sha256",
            "engine_version",
            "volumes_mm3",
            "closure_rel",
            "probes",
            "warnings_zh",
        ] {
            result[key] = self.staged[key].clone();
        }
        if result["stage"] == "shell_ntop" {
            result["t_shell_mm"] = self.staged["t_shell_mm"].clone();
        }
        result
    }
}

#[cfg(test)]
pub(crate) static COMMIT_CALLS: std::sync::atomic::AtomicUsize =
    std::sync::atomic::AtomicUsize::new(0);

fn commit(source: &Path, selected: Destination, journal: &Path, snap: &Value) -> Reply<Intent> {
    #[cfg(test)]
    COMMIT_CALLS.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
    let s = &snap["staged"];
    let all = files(s)?;
    let parent = &selected.path;
    let chain = workspace::pin_chain(source)?;
    let src = chain.last().ok_or(INVALID)?;
    let child = Pinned::new(source.join("bundle"))?;
    let mut inputs = open_tree(src, &child, &all)?;
    check_receipt(src, s)?;
    let exe = std::env::current_exe().map_err(io_error)?;
    let pins = verify_parent(parent, &[&paths().root, exe.parent().ok_or(INVALID)?])?;
    let parent_pin = pins.last().ok_or(INVALID)?;
    let wide: Vec<_> = parent.as_os_str().encode_wide().chain([0]).collect();
    let mut free = 0;
    if unsafe {
        GetDiskFreeSpaceExW(
            wide.as_ptr(),
            &mut free,
            std::ptr::null_mut(),
            std::ptr::null_mut(),
        )
    } == 0
    {
        return Err("io".into());
    }
    if free < all.iter().map(|m| m.bytes).sum::<u64>() {
        return Err("disk_full".into());
    }
    let staging = format!(".tm1-{}", workspace::uuid()?);
    let path = parent.join(&staging);
    let parent_id = identity(parent_pin)?;
    write(
        journal,
        "reservation.json",
        &Reservation {
            job: snap["job"].clone(),
            original: snap["original_request_id"].clone(),
            tree_sha256: s["tree_sha256"].clone(),
            parent: parent.clone(),
            parent_id,
            staging: staging.clone(),
        },
    )?;
    fs::create_dir(&path).map_err(io_error)?;
    let dir = Pinned::for_rename(path.clone()).map_err(|_| UNKNOWN)?;
    if dir.absolute_name()? != parent_pin.absolute_name()?.join(&staging) {
        return Err(UNKNOWN.into());
    }
    let folder_id = identity(&dir).map_err(|_| UNKNOWN)?;
    write(journal, "folder.json", &folder_id).map_err(|_| UNKNOWN)?;
    #[cfg(test)]
    fault_at("second_layer").map_err(|_| "io")?;
    fs::create_dir(path.join("bundle")).map_err(io_error)?;
    let bundle = Pinned::new(path.join("bundle"))?;
    let mut outputs = vec![];
    for (i, m) in all.iter().enumerate() {
        let base = if i < all.len() - 6 {
            path.join("bundle")
        } else {
            path.clone()
        };
        outputs.push(create(&base.join(&m.name))?);
    }
    let intent = Intent {
        format: FORMAT.into(),
        job: snap["job"].clone(),
        staged: s.clone(),
        parent: parent.clone(),
        parent_id,
        folder_id,
        bundle_id: identity(&bundle)?,
        file_ids: outputs.iter().map(file_id).collect::<Reply<_>>()?,
        staging,
        folder_label: format!("nTop-建模结果-{}", workspace::uuid()?),
    };
    intent.validate(&snap["job"])?;
    write(journal, "intent.json", &intent)?;
    for ((file, m), out) in inputs.iter_mut().zip(&all).zip(outputs) {
        let before = file_id(file)?;
        transfer(file, m, Some(out))?;
        #[cfg(test)]
        fault_at("copy").map_err(|_| "disk_full")?;
        if file_id(file)? != before {
            return Err(INVALID.into());
        }
    }
    check_layers(src, &child, &all)?;
    intent.check(&dir, &bundle, &all)?;
    drop(bundle);
    let target = parent.join(&intent.folder_label);
    #[cfg(test)]
    fault_at("before_rename")?;
    // After this point a crash needs full delivery reconciliation.
    write(journal, "renaming.json", &folder_id)?;
    #[cfg(test)]
    if fault_at("collision").is_err() {
        fs::create_dir(&target).unwrap();
        fs::write(target.join("prior.txt"), b"keep").unwrap();
    }
    save::publish(dir.file(), &target, false).map_err(|_| {
        if target.symlink_metadata().is_ok() {
            "destination_exists"
        } else {
            "io"
        }
    })?;
    drop(dir);
    #[cfg(test)]
    fault_at("after_rename")?;
    #[cfg(test)]
    fault_at("unknown").map_err(|_| UNKNOWN)?;
    let _hold = intent.verified().map_err(|_| UNKNOWN)?;
    write(journal, "receipt.json", &intent).map_err(|_| UNKNOWN)?;
    #[cfg(test)]
    fault_at("after_receipt")?;
    Ok(intent)
}

fn confirmation(snap: &Value, outcome: &str) -> Value {
    let s = &snap["staged"];
    let mut ack = json!({"v":1,"job":snap["job"],"plan_sha256":s["plan_sha256"],"execution_sha256":s["execution_sha256"],"outcome":outcome});
    for k in DIGESTS {
        ack[k] = if outcome == "published" {
            s[k].clone()
        } else {
            Value::Null
        }
    }
    ack
}
fn confirmed(status: &Value, ack: &Value) -> bool {
    status["ok"] == true
        && status["data"]["job"] == ack["job"]
        && status["data"]["kind"] == "ntop_build"
        && status["data"]["settled"] == true
        && status["data"]["build_ack"] == *ack
        && status["data"]["state"]
            == if ack["outcome"] == "published" {
                "completed"
            } else {
                "failed"
            }
}
async fn status(w: &mut Worker, job: &Value) -> Reply<Value> {
    rpc(w, "study.status", &json!({"v":1,"op":"status","job":job})).await
}
const DEFERRED_IO: &str = "__TM1_DEFERRED_IO__";
const RETRY_LOST_REPLY: &str = "__TM1_RETRY_LOST_REPLY__";

async fn confirm_once(w: &mut Worker, snap: &Value, ack: &Value) -> Reply<()> {
    study::validate(ack, "BuildAck")?;
    let current = status(w, &snap["job"]).await?;
    if confirmed(&current, ack) {
        return Ok(());
    }
    if current["ok"] == false && current["error"]["code"] == "io" && w.alive() {
        return Err(DEFERRED_IO.into());
    }
    let data = &current["data"];
    if current["ok"] != true
        || data["kind"] != "ntop_build"
        || data["job"] != snap["job"]
        || data["state"] != "publishing"
        || data["staged"] != snap["staged"]
        || data["settled"] != false
    {
        return Err(OFFLINE.into());
    }
    let reply = rpc(w, "study.ntop_publish_ack", ack).await?;
    #[cfg(test)]
    fault_at("lost_ack")?;
    if confirmed(&reply, ack) {
        return Ok(());
    }
    if reply["ok"] == false && reply["error"]["code"] == "io" && w.alive() {
        return Err(DEFERRED_IO.into());
    }
    Err(RETRY_LOST_REPLY.into())
}

async fn confirm_mode(w: &mut Worker, snap: &Value, ack: &Value, defer_io: bool) -> Reply<()> {
    for _ in 0..2 {
        match confirm_once(w, snap, ack).await {
            Ok(()) => return Ok(()),
            Err(err) if err == DEFERRED_IO => {
                if defer_io {
                    return Err(DEFERRED_IO.into());
                }
            }
            Err(err) if err == RETRY_LOST_REPLY => {}
            Err(err) => return Err(err),
        }
    }
    Err(OFFLINE.into())
}

fn read_intent(pin: &Pinned, name: &str, job: &Value) -> Reply<Intent> {
    let i: Intent = serde_json::from_slice(&pin.read_bounded(name)?).map_err(|_| UNKNOWN)?;
    i.validate(job)?;
    Ok(i)
}

fn reconcile(snap: &Value, repair: bool) -> Reply<Intent> {
    let job = &snap["job"];
    let (path, pins) = journal(job, false)?;
    let pin = pins.last().ok_or(UNKNOWN)?;
    let i = read_intent(pin, "intent.json", job)?;
    if i.staged["request_id"] != snap["original_request_id"] {
        return Err(UNKNOWN.into());
    }
    if snap["state"] == "publishing" {
        if snap["staged"] != i.staged {
            return Err(UNKNOWN.into());
        }
    } else {
        let ack = &snap["build_ack"];
        let outcome = ack["outcome"].as_str().ok_or(UNKNOWN)?;
        if !matches!(outcome, "published" | "unknown")
            || DIGESTS
                .iter()
                .any(|k| i.staged[*k] != snap["build_proof"][*k])
            || confirmation(&json!({"job":job,"staged":i.staged}), outcome) != *ack
        {
            return Err(UNKNOWN.into());
        }
    }
    let _hold = i.verified()?;
    if path.join("receipt.json").try_exists().map_err(io_error)? {
        if read_intent(pin, "receipt.json", job)? != i {
            return Err(UNKNOWN.into());
        }
    } else if repair {
        write(&path, "receipt.json", &i)?;
    } else {
        return Err(UNKNOWN.into());
    }
    if snap["build_ack"]["outcome"] == "unknown" {
        let resolution = json!({"ack_sha256":sha(&snap["build_ack"])?,"job":job,"tree_sha256":i.staged["tree_sha256"]});
        if path
            .join("resolution.json")
            .try_exists()
            .map_err(io_error)?
        {
            let raw = pin.read_bounded("resolution.json")?;
            if serde_json::from_slice::<Value>(&raw).map_err(|_| UNKNOWN)? != resolution {
                return Err(UNKNOWN.into());
            }
        } else if repair {
            write(&path, "resolution.json", &resolution)?
        } else {
            return Err(UNKNOWN.into());
        }
    }
    Ok(i)
}

fn staging(snap: &Value, interrupted: bool) -> Reply<Option<String>> {
    let (path, pins) = journal(&snap["job"], false)?;
    let pin = pins.last().ok_or(UNKNOWN)?;
    if path.join("receipt.json").try_exists().map_err(io_error)?
        || interrupted && path.join("renaming.json").try_exists().map_err(io_error)?
    {
        return Err(UNKNOWN.into());
    }
    if !path
        .join("reservation.json")
        .try_exists()
        .map_err(io_error)?
    {
        if path.join("intent.json").try_exists().map_err(io_error)?
            || path.join("folder.json").try_exists().map_err(io_error)?
        {
            return Err(UNKNOWN.into());
        }
        return Ok(None);
    }
    let r: Reservation =
        serde_json::from_slice(&pin.read_bounded("reservation.json")?).map_err(|_| UNKNOWN)?;
    let proof = if snap["state"] == "publishing" {
        &snap["staged"]
    } else {
        &snap["build_proof"]
    };
    if r.job != snap["job"]
        || r.original != snap["original_request_id"]
        || r.tree_sha256 != proof["tree_sha256"]
        || !r.staging.strip_prefix(".tm1-").is_some_and(study::id)
    {
        return Err(UNKNOWN.into());
    }
    let exe = std::env::current_exe().map_err(io_error)?;
    let parent = verify_parent(&r.parent, &[&paths().root, exe.parent().ok_or(INVALID)?])?;
    let base = parent.last().ok_or(UNKNOWN)?;
    if identity(base)? != r.parent_id {
        return Err(UNKNOWN.into());
    }
    let dir = r.parent.join(&r.staging);
    if !path.join("folder.json").try_exists().map_err(io_error)?
        && !dir.try_exists().map_err(io_error)?
    {
        return Ok(None);
    }
    let expected: Id =
        serde_json::from_slice(&pin.read_bounded("folder.json")?).map_err(|_| UNKNOWN)?;
    let held = Pinned::new(dir)?;
    if identity(&held)? != expected
        || held.absolute_name()? != base.absolute_name()?.join(&r.staging)
    {
        return Err(UNKNOWN.into());
    }
    Ok(Some(r.staging))
}

pub(crate) async fn residue(snap: Value) -> Value {
    match tauri::async_runtime::spawn_blocking(move || staging(&snap, false)).await {
        Ok(Ok(Some(name))) => json!(name),
        Ok(Ok(None)) => json!("none"),
        _ => json!("unverified"),
    }
}
pub async fn recover_publication(s: &Session, w: &mut Worker, snap: &Value) -> Reply<()> {
    if !w.supports_ntop() {
        return Err(OFFLINE.into());
    }
    let pending = s.builds.recover_lock().pending.clone();
    let task = snap.clone();
    let mut expected = pending.clone();
    let ack = if let Some((owner, p_snap, p_ack)) = pending {
        if s.sweep.recover_lock().study.as_ref() != Some(&owner)
            || p_snap["job"] != snap["job"]
            || p_snap["staged"] != snap["staged"]
            || p_snap["original_request_id"] != snap["original_request_id"]
        {
            return Err(OFFLINE.into());
        }
        let outcome = p_ack["outcome"].as_str().unwrap_or("");
        if p_ack != confirmation(snap, outcome) {
            return Err(OFFLINE.into());
        }
        match outcome {
            "published" => {
                let ok_target =
                    tauri::async_runtime::spawn_blocking(move || reconcile(&task, false).is_ok())
                        .await
                        .map_err(|_| OFFLINE)?;
                if !ok_target {
                    return Err(
                        "已发布的文件未通过复核，请核对原目标后重新连接，请勿重复建模。".into(),
                    );
                }
                p_ack
            }
            "aborted" => {
                let consistent = tauri::async_runtime::spawn_blocking(move || {
                    staging(&task, true).is_ok() && reconcile(&task, false).is_err()
                })
                .await
                .map_err(|_| OFFLINE)?;
                if !consistent {
                    return Err(OFFLINE.into());
                }
                p_ack
            }
            "unknown" => {
                let resolved = tauri::async_runtime::spawn_blocking(move || {
                    if reconcile(&task, true).is_ok() {
                        "published"
                    } else {
                        "unknown"
                    }
                })
                .await
                .map_err(|_| OFFLINE)?;
                let resolved_ack = confirmation(snap, resolved);
                if resolved_ack != p_ack {
                    let mut builds = s.builds.recover_lock();
                    match builds.pending.as_mut() {
                        Some((cur_owner, cur_snap, cur_ack))
                            if *cur_owner == owner && *cur_snap == p_snap && *cur_ack == p_ack =>
                        {
                            *cur_ack = resolved_ack.clone();
                            expected = builds.pending.clone();
                        }
                        _ => return Err(OFFLINE.into()),
                    }
                }
                resolved_ack
            }
            _ => return Err(OFFLINE.into()),
        }
    } else {
        let outcome = tauri::async_runtime::spawn_blocking(move || {
            if reconcile(&task, true).is_ok() {
                "published"
            } else if matches!(staging(&task, true), Ok(Some(_))) {
                "aborted"
            } else {
                "unknown"
            }
        })
        .await
        .map_err(|_| OFFLINE)?;
        confirmation(snap, outcome)
    };
    if let Err(err) = confirm_mode(w, snap, &ack, true).await {
        if err == DEFERRED_IO {
            s.exports.recover_lock().deferred_recovery = true;
            return Ok(());
        }
        return Err(err);
    }
    clear_pending(s, expected.as_ref())?;
    Ok(())
}
fn clear_pending(s: &Session, expected: Option<&(study::Lease, Value, Value)>) -> Reply<()> {
    let mut builds = s.builds.recover_lock();
    if builds.pending.as_ref() != expected {
        return Err(OFFLINE.into());
    }
    builds.pending = None;
    Ok(())
}

pub async fn recover_pending(s: &Session, w: &mut Worker) -> Reply<()> {
    let pending = s.builds.recover_lock().pending.clone();
    if let Some((owner, snap, ack)) = pending {
        if s.sweep.recover_lock().study.as_ref() != Some(&owner) {
            return Err(OFFLINE.into());
        }
        let current = status(w, &snap["job"]).await?;
        if current["ok"] == false && current["error"]["code"] == "io" {
            s.exports.recover_lock().deferred_recovery = true;
            return Ok(());
        }
        if !confirmed(&current, &ack) {
            return Err(OFFLINE.into());
        }
        // Recheck a completed target before exposing it. An offline disk cannot undo an ack.
        if ack["outcome"] == "published" {
            let _ =
                tauri::async_runtime::spawn_blocking(move || reconcile(&current["data"], false))
                    .await;
        }
        clear_pending(s, Some(&(owner, snap, ack)))?;
    }
    Ok(())
}

pub async fn publish(
    session: &Session,
    owner: &study::Lease,
    sid: String,
    snap: Value,
    parent: Option<Destination>,
    permit: tokio::sync::MutexGuard<'_, ()>,
) -> Reply<()> {
    let task = snap.clone();
    let result = tauri::async_runtime::spawn_blocking(move || -> Reply<Intent> {
        if !sid
            .rsplit_once('-')
            .is_some_and(|(id, pid)| study::id(id) && pid.parse::<u32>().is_ok())
            || task["original_request_id"] != task["staged"]["request_id"]
        {
            return Err(INVALID.into());
        }
        let parent = parent.ok_or("path_denied")?;
        let (dir, _pins) = journal(&task["job"], true)?;
        let source = paths()
            .v1
            .join("tmp")
            .join(sid)
            .join(task["job"]["request_id"].as_str().ok_or(INVALID)?)
            .join("out");
        let result = commit(&source, parent, &dir, &task);
        if let Err(e) = &result {
            if e != UNKNOWN && e != "power_loss" && staging(&task, false).is_err() {
                return Err(UNKNOWN.into());
            }
        }
        result
    })
    .await;
    let key = owner.request.clone();
    let outcome = match result {
        Ok(Ok(intent)) => {
            if let Ok(t) = token() {
                session
                    .builds
                    .recover_lock()
                    .live
                    .insert(key, (owner.generation, t, intent));
            }
            "published"
        }
        #[cfg(test)]
        Ok(Err(e)) if e == "power_loss" => return Err(OFFLINE.into()),
        Ok(Err(e)) if e != UNKNOWN => {
            let code = match e.as_str() {
                "disk_full" | "path_denied" | "destination_exists" | "capacity" => e,
                _ => "io".into(),
            };
            session.builds.recover_lock().failures.insert(key, code);
            "aborted"
        }
        _ => "unknown",
    };
    let ack = confirmation(&snap, outcome);
    let pending = (owner.clone(), snap.clone(), ack.clone());
    {
        let mut builds = session.builds.recover_lock();
        if builds.pending.is_some() {
            return Err(OFFLINE.into());
        }
        builds.pending = Some(pending.clone());
    }
    drop(permit);
    let mut io_started: Option<tokio::time::Instant> = None;
    let mut delay = 150u64;
    let mut non_io_tries = 0u32;
    loop {
        let res = {
            let mut w = session.current(owner.generation).await?;
            if session.sweep.recover_lock().study.as_ref() != Some(owner) {
                return Err(OFFLINE.into());
            }
            confirm_once(&mut w, &snap, &ack).await
        };
        match res {
            Ok(()) => break,
            Err(err) if err == DEFERRED_IO => {
                let first = *io_started.get_or_insert_with(tokio::time::Instant::now);
                if first.elapsed() >= std::time::Duration::from_secs(60) {
                    return Err(OFFLINE.into());
                }
                tokio::time::sleep(std::time::Duration::from_millis(delay)).await;
                delay = (delay * 2).min(500);
            }
            Err(err) if err == RETRY_LOST_REPLY => {
                non_io_tries += 1;
                if non_io_tries >= 2 {
                    return Err(OFFLINE.into());
                }
            }
            Err(err) => return Err(err),
        }
    }
    clear_pending(session, Some(&pending))?;
    Ok(())
}

pub async fn merge(s: &Session, generation: u32, reply: &mut Value, authorize: bool) {
    if reply["data"]["kind"] != "ntop_build" || reply["data"]["settled"] != true {
        return;
    }
    let Some(rid) = reply["data"]["job"]["request_id"]
        .as_str()
        .map(str::to_owned)
    else {
        return;
    };
    if reply["data"]["build_ack"]["outcome"] == "aborted" {
        let hint = residue(reply["data"].clone()).await;
        if let Some(code) = s.builds.recover_lock().failures.get(&rid) {
            let local = study::error(code);
            for (key, value) in local.as_object().unwrap() {
                reply["data"]["error"][key] = value.clone();
            }
        }
        reply["data"]["error"]["staging"] = hint;
        return;
    }
    let unknown = reply["data"]["build_ack"]["outcome"] == "unknown";
    if !unknown && reply["data"]["state"] != "completed" {
        return;
    }
    let task = reply["data"].clone();
    let result = tauri::async_runtime::spawn_blocking(move || reconcile(&task, authorize)).await;
    let Ok(Ok(intent)) = result else {
        let mut records = s.builds.recover_lock();
        if records
            .live
            .get(&rid)
            .is_some_and(|(g, _, _)| *g == generation)
        {
            records.live.remove(&rid);
        }
        if !unknown || reply["data"]["resolved"] == true {
            reply["data"]["state"] = json!("failed");
            reply["data"]["error"] = study::error("delivery_unverified");
        }
        return;
    };
    if !study::generation_ok(s, generation) {
        *reply = fail("stale_generation");
        return;
    }
    let mut records = s.builds.recover_lock();
    if authorize {
        if let Ok(t) = token() {
            records
                .live
                .insert(rid.clone(), (generation, t, intent.clone()));
        }
    }
    let reveal = records
        .live
        .get(&rid)
        .filter(|(g, _, i)| *g == generation && i == &intent)
        .map(|(_, t, _)| t.as_str());
    if unknown {
        reply["data"]["state"] = json!("completed");
        reply["data"]["error"] = Value::Null;
        reply["data"]["warnings_zh"] = json!(["经复核已找到原交付。"]);
    }
    reply["data"]["result"] = json!({"type":"ntop_build","value":intent.receipt(reveal)});
}

pub async fn reveal(app: tauri::AppHandle, generation: u32, request: Value) -> Reply<Value> {
    let intent = app
        .state::<Session>()
        .builds
        .recover_lock()
        .live
        .values()
        .find(|(g, t, _)| *g == generation && request["reveal_token"] == *t)
        .map(|(_, _, i)| i.clone());
    let Some(i) = intent else {
        return Ok(fail("stale_source"));
    };
    let result = tauri::async_runtime::spawn_blocking(move || -> Reply<bool> {
        let _held = i.verified()?;
        let path: Vec<u16> = i
            .parent
            .join(&i.folder_label)
            .as_os_str()
            .encode_wide()
            .chain([0])
            .collect();
        if !study::generation_ok(&app.state::<Session>(), generation) {
            return Ok(false);
        }
        let code = unsafe {
            windows::Win32::UI::Shell::ShellExecuteW(
                None,
                windows::core::w!("open"),
                windows::core::PCWSTR(path.as_ptr()),
                None,
                None,
                windows::Win32::UI::WindowsAndMessaging::SW_SHOWNORMAL,
            )
        };
        Ok(code.0 as isize > 32)
    })
    .await;
    Ok(if matches!(result, Ok(Ok(true))) {
        ok(json!({"shown":true}))
    } else {
        fail("delivery_unverified")
    })
}

pub(crate) fn submit(mut request: Value, kind: &str) -> Value {
    let id = request["request_id"].take();
    let task = request.as_object_mut().unwrap();
    task.remove("request_id");
    task.remove("v");
    task.insert("kind".into(), json!(kind));
    json!({"v":1,"op":"submit","request_id":id,"task":request})
}

#[tauri::command]
pub async fn ntop_check(app: tauri::AppHandle, generation: u32, request: Value) -> Reply<Value> {
    if !study::generation_ok(&app.state::<Session>(), generation) {
        return Ok(fail("stale_generation"));
    }
    if let Err(code) = study::validate(&request, "NtopCheck") {
        return Ok(fail(code));
    }
    study::start(app, generation, submit(request, "ntop_check"), None).await
}

async fn folder(window: &tauri::WebviewWindow) -> Reply<Option<Destination>> {
    let owner = window.hwnd().map_err(|_| "path_denied")?.0 as isize;
    let selected =
        tauri::async_runtime::spawn_blocking(move || export::choose_native(owner, "build"))
            .await
            .map_err(|_| "path_denied")?
            .map_err(|_| "path_denied")?;
    selected.map(export::destination).transpose()
}

#[tauri::command]
pub async fn ntop_build(
    app: tauri::AppHandle,
    window: tauri::WebviewWindow,
    generation: u32,
    request: Value,
) -> Reply<Value> {
    let s = app.state::<Session>();
    if !study::generation_ok(&s, generation) {
        return Ok(fail("stale_generation"));
    }
    if let Err(code) = study::validate(&request, "NtopBuild") {
        return Ok(fail(code));
    }
    let Ok(_dialog) = s.dialog.try_lock() else {
        return Ok(fail("busy"));
    };
    let rid = request["request_id"].as_str().unwrap();
    if let Some(old) = s.exports.recover_lock().cancelled.get(rid) {
        return Ok(if old == &request {
            ok(Value::Null)
        } else {
            fail("request_conflict")
        });
    }
    let req = submit(request.clone(), "ntop_build");
    {
        let mut w = s.current(generation).await?;
        if !w.supports_ntop() {
            return Ok(fail("unsupported"));
        }
        if !study::try_complete_deferred_recovery(&s, &mut w).await? {
            return Ok(fail("busy"));
        }
        let prior = rpc(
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
        if w.close_prompt().is_some() || s.sweep.recover_lock().occupied() {
            return Ok(fail("busy"));
        }
    }
    let destination = match folder(&window).await {
        Ok(Some(d)) => d,
        Ok(None) => {
            s.exports
                .recover_lock()
                .cancelled
                .insert(rid.into(), request);
            return Ok(ok(Value::Null));
        }
        Err(_) => return Ok(fail("path_denied")),
    };
    if !study::generation_ok(&s, generation) {
        return Ok(fail("stale_generation"));
    }
    study::start(app.clone(), generation, req, Some(destination)).await
}

pub(crate) fn recovery_request(inspect: &Value, mut request: Value) -> Reply<Value> {
    let id = workspace::uuid()?;
    request["recovery_id"] = json!(id);
    Ok(
        json!({"v":1,"request_id":id,"op":"submit","recovery":request,
        "task":{"kind":"ntop_build","mode":"remote","profile_id":inspect["profile_id"]}}),
    )
}

#[tauri::command]
pub async fn ntop_recover(
    app: tauri::AppHandle,
    window: tauri::WebviewWindow,
    generation: u32,
    request: Value,
) -> Reply<Value> {
    let s = app.state::<Session>();
    if !study::generation_ok(&s, generation) {
        return Ok(fail("stale_generation"));
    }
    if let Err(code) = study::validate(&request, "NtopRecover") {
        return Ok(fail(code));
    }
    let Ok(_dialog) = s.dialog.try_lock() else {
        return Ok(fail("busy"));
    };
    let mut w = s.current(generation).await?;
    if !w.supports_ntop() {
        return Ok(fail("unsupported"));
    }
    if !study::try_complete_deferred_recovery(&s, &mut w).await? {
        return Ok(fail(
            if matches!(request["action"].as_str(), Some("inspect" | "reconcile")) {
                "io"
            } else {
                "busy"
            },
        ));
    }
    let mut inspect = rpc(
        &mut w,
        "study.ntop_recover",
        &json!({"v":1,"request_id":request["request_id"],"action":"inspect"}),
    )
    .await?;
    if inspect["ok"] != true {
        return Ok(inspect);
    }
    let aborted = inspect["data"]["ack"]["outcome"] == "aborted";
    if aborted {
        let snap = status(&mut w, &inspect["data"]["job"]).await?;
        if !confirmed(&snap, &inspect["data"]["ack"]) {
            return Ok(fail(UNKNOWN));
        }
        let hint = residue(snap["data"].clone()).await;
        if hint == "unverified" {
            inspect["data"]["code"] = json!(UNKNOWN);
        }
        inspect["data"]["staging"] = hint;
    }
    if request["action"] == "inspect" {
        if let Some(map) = inspect["data"].as_object_mut() {
            map.remove("ack");
        }
        return Ok(inspect);
    }
    let info = &inspect["data"];
    if request["action"] == "reconcile" {
        let Ok(_owner) = s.begin(&mut w, crate::harness::sweep::Mutation::Notebook) else {
            return Ok(fail("busy"));
        };
        let mut result = status(&mut w, &info["job"]).await?;
        drop(w);
        merge(&s, generation, &mut result, true).await;
        if result["data"]["state"] == "completed"
            && result["data"]["build_ack"]["outcome"] == "unknown"
        {
            let resolved = rpc(
                &mut s.current(generation).await?,
                "study.ntop_recover",
                &request,
            )
            .await?;
            if resolved["ok"] != true {
                return Ok(resolved);
            }
        }
        return Ok(study::public(result));
    }
    if info["mode"] != "remote"
        || info["pending"] != true
        || (!info["ack"].is_null()
            && !(aborted
                && request["action"] == "fetch"
                && info["code"] == "download_pending"
                && info["staging"] != "unverified"))
        || info["state"] == "publishing"
        || s.sweep.recover_lock().occupied()
    {
        return Ok(fail("unsupported"));
    }
    drop(w);
    let parent = if request["action"] == "fetch" {
        match folder(&window).await {
            Ok(Some(d)) => Some(d),
            Ok(None) => return Ok(ok(Value::Null)),
            Err(_) => return Ok(fail("path_denied")),
        }
    } else {
        None
    };
    if !study::generation_ok(&s, generation) {
        return Ok(fail("stale_generation"));
    }
    study::start(
        app.clone(),
        generation,
        recovery_request(info, request)?,
        parent,
    )
    .await
}

#[cfg(test)]
pub(crate) static FAULT: std::sync::Mutex<&'static str> = std::sync::Mutex::new("");
#[cfg(test)]
fn fault_at(stage: &str) -> Reply<()> {
    let mut fault = FAULT.recover_lock();
    if *fault == stage {
        *fault = "";
        return Err("power_loss".into());
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn examples() -> Value {
        serde_json::from_str(include_str!("../../tests/fixtures/study_v1/examples.json")).unwrap()
    }

    #[test]
    fn privileged_requests_never_pass_generic_study() {
        let examples = examples();
        for (key, name) in [("ntop_check", "NtopCheck"), ("ntop_build", "NtopBuild")] {
            let mut req = examples[key]["request"].clone();
            study::validate(&req, name).unwrap();
            assert!(study::validate(&submit(req.clone(), key), "Request").is_err());
            if name == "NtopBuild" {
                let mut local = req.clone();
                local["mode"] = json!("local");
                assert!(study::validate(&local, name).is_err());
            }
            req["target"]["t_shell_mm"] = json!(0.2);
            assert!(study::validate(&req, name).is_err());
        }
        let mut ack = examples["ntop_build_ack"]["request"].clone();
        study::validate(&ack, "BuildAck").unwrap();
        ack["outcome"] = json!("unknown");
        assert!(study::validate(&ack, "BuildAck").is_err());
        for key in [
            "path",
            "command",
            "token",
            "origin",
            "exe",
            "allow_tailscale_http",
        ] {
            let mut req = json!({"v":1,"mode":"remote","action":"set_endpoint"});
            study::validate(&req, "NtopConfigure").unwrap();
            req[key] = json!("forbidden");
            assert!(study::validate(&req, "NtopConfigure").is_err());
        }
        for op in ["ntop_bind", "ntop_publish_ack", "ntop_recover"] {
            assert!(study::validate(&json!({"v":1,"op":op}), "Request").is_err());
        }
        let redacted = study::public(ok(
            json!({"staged":{},"build_proof":{},"build_ack":{},"resolved":true}),
        ));
        assert_eq!(redacted["data"], json!({}));
    }

    fn vector() -> Value {
        let examples = examples();
        let mut s = examples["ntop_build_receipt"]["value"].clone();
        let sample = &examples["ntop_tree_vector"];
        let rows: Vec<_> = sample["rows"]
            .as_array()
            .unwrap()
            .iter()
            .map(|r| json!({"name":r[1],"bytes":r[2],"sha256":r[3]}))
            .collect();
        s["tree"] = json!({"format":FORMAT,"bundle":{"format":export::V2_FORMAT,
            "include_implicit":false,"files":&rows[..14]},"artifacts":&rows[14..19],"receipt":rows[19]});
        s["content_sha256"] = sample["content_sha256"].clone();
        s["schema_sha256"] = json!("1".repeat(64));
        s["policy_sha256"] = json!("2".repeat(64));
        s
    }

    #[test]
    fn tree_vector_checks_order_digest_and_each_budget() {
        let s = vector();
        assert_eq!(files(&s).unwrap().len(), 20);
        for (path, n) in [
            ("/tree/bundle/files/0/bytes", 512u64 << 20),
            ("/tree/bundle/files/0/bytes", u64::MAX),
            ("/tree/artifacts/0/bytes", (64 << 20) + 1),
            ("/tree/artifacts/1/bytes", 16 << 20),
            ("/tree/receipt/bytes", 16 << 20),
        ] {
            let mut large = s.clone();
            *large.pointer_mut(path).unwrap() = json!(n);
            assert_eq!(files(&large).err().as_deref(), Some("capacity"));
        }
        for (path, bad) in [
            ("/tree/bundle/files/0/name", json!("../Lfield.csv")),
            ("/tree/bundle/files/0/bytes", json!(0)),
            ("/tree/artifacts/2/bytes", json!((1 << 20) + 1)),
            ("/tree/artifacts/1/name", json!("model.ntop")),
            ("/tree_sha256", json!("f".repeat(64))),
            ("/content_sha256", json!("e".repeat(64))),
        ] {
            let mut changed = s.clone();
            *changed.pointer_mut(path).unwrap() = bad;
            assert!(files(&changed).is_err());
        }
    }
}
