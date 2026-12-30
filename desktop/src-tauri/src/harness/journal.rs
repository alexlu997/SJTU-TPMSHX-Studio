use super::{
    events::{Event, Kind, Record},
    recycle, valid_id, IO,
};
use crate::{
    block::Pinned,
    engine::Reply,
    workspace::{directory, uuid},
};
use serde::Serialize;
use serde_json::Value;
use std::{
    fs,
    io::{Read, Write},
    path::Path,
    time::{SystemTime, UNIX_EPOCH},
};

use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::{Arc, Mutex, OnceLock, RwLock, Weak};

#[derive(Default)]
struct JournalLocks {
    journal_barrier: RwLock<()>,
    threads: Mutex<HashMap<String, Weak<RwLock<()>>>>,
}
fn locks(root: &Path) -> Arc<JournalLocks> {
    static WORKSPACES: OnceLock<Mutex<HashMap<PathBuf, Arc<JournalLocks>>>> = OnceLock::new();
    WORKSPACES
        .get_or_init(Default::default)
        .lock()
        .unwrap_or_else(|p| p.into_inner())
        .entry(root.into())
        .or_default()
        .clone()
}
impl JournalLocks {
    fn thread(&self, id: &str) -> Arc<RwLock<()>> {
        let mut map = self.threads.lock().unwrap_or_else(|p| p.into_inner());
        if let Some(lock) = map.get(id).and_then(Weak::upgrade) {
            return lock;
        }
        let lock = Arc::new(RwLock::new(()));
        map.insert(id.into(), Arc::downgrade(&lock));
        lock
    }
}
// The Worker takes the exclusive byte lock only inside its index scan. No Rust guard
// crosses the RPC. Close the shared file to release it even after a failed append.
fn mutation(root: &Path) -> Reply<fs::File> {
    use std::os::windows::fs::OpenOptionsExt;
    let f = fs::OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .custom_flags(windows_sys::Win32::Storage::FileSystem::FILE_FLAG_OPEN_REPARSE_POINT)
        .open(root.join(".journal.lock"))
        .map_err(|_| IO)?;
    if !f.metadata().map_err(|_| IO)?.is_file() {
        return Err(IO.into());
    }
    f.lock_shared().map_err(|_| IO)?;
    Ok(f)
}
pub fn scan_fence(root: &Path) {
    let ws = locks(root);
    drop(
        ws.journal_barrier
            .write()
            .unwrap_or_else(|p| p.into_inner()),
    );
}
pub fn asset_read<T>(root: &Path, id: &str, read: impl FnOnce() -> Reply<T>) -> Reply<T> {
    let ws = locks(root);
    let lock = ws.thread(id);
    let _guard = lock.read().map_err(|_| IO)?;
    read()
}
const LOG: &str = "thread.jsonl";
const LIMIT: usize = 16 * 1024 * 1024;
const BAD: &str = "报告日志损坏或顺序异常，原件已保留";
const END: &str = "报告日志尾行不完整，原件已保留";
const NEW: &str = "报告来自更高版本，请升级后打开";
pub const STALE: &str = "报告已变更，请刷新后重试";

#[derive(Serialize)]
pub struct Summary {
    pub id: String,
    pub title: String,
    pub seq: u64,
    pub utc_ms: u64,
    pub hidden: bool,
    pub hash: String,
    pub events: Vec<Event>,
}
fn schema_version(kind: Kind) -> u32 {
    match kind {
        Kind::Evidence | Kind::Figure => 2,
        Kind::Compaction => 3,
        Kind::Sweep => 4,
        Kind::StudyEvidence
        | Kind::QcEvidence
        | Kind::StudyProposal
        | Kind::StudyApproved
        | Kind::StudyBinding
        | Kind::CompactionV2 => 5,
        _ => 1,
    }
}
pub(super) fn decode(id: &str, bytes: &[u8]) -> Reply<Summary> {
    if !bytes.ends_with(b"\n") {
        return Err(END.into());
    }
    if bytes.len() > LIMIT {
        return Err(BAD.into());
    }
    let mut row = Summary {
        id: id.into(),
        title: format!("新报告 · {}", &id[..8]),
        seq: 0,
        utc_ms: 0,
        hidden: false,
        hash: "0".repeat(64),
        events: Vec::new(),
    };
    let mut aliases = super::claims::Claims::default();
    for line in bytes[..bytes.len() - 1].split(|b| *b == b'\n') {
        if line.len() > 512 * 1024 {
            return Err(BAD.into());
        }
        let header: Value = serde_json::from_slice(line).map_err(|_| BAD)?;
        let event = &header["event"];
        let expected_v = match event["kind"].as_str() {
            Some("evidence" | "figure") => Some(2u64),
            Some("compaction") => Some(3u64),
            Some("sweep") => Some(4u64),
            Some(
                "study_evidence" | "qc_evidence" | "study_proposal" | "study_approved"
                | "study_binding" | "compaction_v2",
            ) => Some(5),
            Some(
                "created" | "hidden" | "restored" | "user" | "assistant" | "proposal" | "approved"
                | "tool" | "binding" | "error" | "cancelled" | "title",
            ) => Some(1u64),
            _ => None,
        };
        if event["schema_version"]
            .as_u64()
            .is_some_and(|v| v > expected_v.unwrap_or(1))
        {
            return Err(NEW.into());
        }
        let parsed: Record = serde_json::from_slice(line).map_err(|_| BAD)?;
        let e = &parsed.event;
        if schema_version(e.kind) == 5 {
            let payload = data(e)?;
            super::study_report::validate(&row, e.kind, &payload)?;
            if matches!(e.kind, Kind::StudyEvidence | Kind::QcEvidence) {
                aliases.grant_study(&payload);
            }
        } else if e.kind == Kind::Evidence {
            let set = data(e)?;
            super::document::validate(id, e.seq, &set)?;
            for i in 0..set["runs"].as_array().ok_or(BAD)?.len() {
                aliases.grant(&set, i);
            }
        } else if e.kind == Kind::Figure {
            super::assets::parse(&row, &data(e)?)?;
        } else if e.kind == Kind::Compaction {
            super::compaction::validate(&row, e.seq, &data(e)?)?;
        } else if e.kind == Kind::Sweep {
            super::sweep::validate_event(&row, &data(e)?)?;
        } else if e.kind == Kind::Approved {
            super::sweep::validate_point_approved(&row, &data(e)?)?;
        } else if e.kind == Kind::Assistant {
            let msg = data(e)?;
            if let Some(parts) = msg.get("segments") {
                for part in parts.as_array().filter(|v| v.len() <= 258).ok_or(BAD)? {
                    if !part.as_object().is_some_and(|o| o.len() == 1)
                        || !(part["text"].is_string() || aliases.contains(&part["reference"]))
                    {
                        return Err(BAD.into());
                    }
                }
            }
        }
        if matches!(
            e.kind,
            Kind::Approved | Kind::Binding | Kind::Sweep | Kind::Evidence
        ) {
            super::study_report::check_legacy_collision(&row, e.kind, &data(e)?)?;
        }
        let legal = match e.kind {
            Kind::Created => row.seq == 0 && e.payload.is_none(),
            Kind::Hidden => row.seq > 0 && !row.hidden && e.payload.is_none(),
            Kind::Restored => row.hidden && e.payload.is_none(),
            _ => {
                row.seq > 0
                    && !row.hidden
                    && e.payload.as_ref().is_some_and(|s| {
                        crate::case_file::decode(s.as_bytes()).is_ok_and(|v| v.is_object())
                    })
            }
        };
        if e.schema_version != schema_version(e.kind)
            || e.thread_id != id
            || e.seq != row.seq + 1
            || !legal
            || e.utc_ms < row.utc_ms
            || e.utc_ms > 8_640_000_000_000_000
            || e.prev_hash != row.hash
            || e.digest()? != parsed.hash
            || serde_json::to_vec(&parsed).map_err(|_| BAD)? != line
        {
            return Err(BAD.into());
        }
        row.hash = parsed.hash;
        row.seq = e.seq;
        row.utc_ms = e.utc_ms;
        row.hidden = e.kind == Kind::Hidden;
        if e.kind == Kind::Title {
            let value = data(e)?;
            let title = value["text"].as_str().ok_or(BAD)?;
            if title.is_empty() || title.chars().count() > 36 || title.chars().any(char::is_control)
            {
                return Err(BAD.into());
            }
            row.title = title.into()
        }
        row.events.push(parsed.event);
    }
    Ok(row)
}
fn append(
    file: &mut fs::File,
    id: &str,
    old: Option<&Summary>,
    kind: Kind,
    payload: Option<String>,
) -> Reply<Summary> {
    let utc = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_err(|_| IO)?
        .as_millis() as u64;
    let event = Event {
        schema_version: schema_version(kind),
        thread_id: id.into(),
        seq: old.map_or(1, |r| r.seq + 1),
        utc_ms: utc.max(old.map_or(0, |r| r.utc_ms)),
        kind,
        payload,
        prev_hash: old.map_or_else(|| "0".repeat(64), |r| r.hash.clone()),
    };
    let hash = event.digest()?;
    let mut bytes = serde_json::to_vec(&Record { event, hash }).map_err(|_| IO)?;
    if bytes.len() > 512 * 1024 {
        return Err("单条报告记录过大".into());
    }
    bytes.push(b'\n');
    let reserve = match kind {
        Kind::StudyProposal => 4096,
        Kind::StudyApproved => 2048,
        _ => 0,
    };
    if file.metadata().map_err(|_| IO)?.len() + bytes.len() as u64 + reserve > LIMIT as u64 {
        return Err("报告日志已达上限".into());
    }
    file.write_all(&bytes)
        .and_then(|_| file.sync_all())
        .map_err(|_| IO)?;
    read_row(file, id)
}
fn read_row(file: &mut fs::File, id: &str) -> Reply<Summary> {
    use std::io::Seek;
    file.rewind().map_err(|_| IO)?;
    let mut bytes = Vec::new();
    file.take((LIMIT + 1) as u64)
        .read_to_end(&mut bytes)
        .map_err(|_| IO)?;
    decode(id, &bytes)
}
pub fn create(root: &Path) -> Reply<Summary> {
    let _parent = directory(root)?;
    let ws = locks(root);
    let _barrier = ws.journal_barrier.read().map_err(|_| IO)?;
    let _mutation = mutation(root)?;
    let id = uuid()?;
    let folder = root.join(&id);
    fs::create_dir(&folder).map_err(|_| IO)?;
    let _child = Pinned::new(folder.clone())?;
    let mut f = fs::File::create_new(folder.join(LOG)).map_err(|_| IO)?;
    append(&mut f, &id, None, Kind::Created, None)
}
pub fn open_latest(root: &Path, id: &str) -> Reply<Summary> {
    if !valid_id(id) {
        return Err(IO.into());
    }
    let _parent = directory(root)?;
    let ws = locks(root);
    let _barrier = ws.journal_barrier.read().map_err(|_| IO)?;
    let lock = ws.thread(id);
    let _journal = lock.write().map_err(|_| IO)?;
    let pin = Pinned::new(root.join(id))?;
    let mut file = pin.journal().map_err(|_| IO)?;
    let row = read_row(&mut file, id)?;
    if row.hidden {
        return Err("请先恢复报告".into());
    }
    Ok(row)
}
pub fn access(root: &Path, id: &str, hash: &str, hidden: Option<bool>) -> Reply<Summary> {
    if !valid_id(id) {
        return Err(IO.into());
    }
    let _parent = directory(root)?;
    let ws = locks(root);
    let _barrier = ws.journal_barrier.read().map_err(|_| IO)?;
    let _mutation = if hidden.is_some() {
        Some(mutation(root)?)
    } else {
        None
    };
    let lock = ws.thread(id);
    let _journal = lock.write().map_err(|_| IO)?;
    let pin = Pinned::new(root.join(id))?;
    let mut file = pin.journal().map_err(|_| IO)?;
    let row = read_row(&mut file, id)?;
    if row.hash != hash {
        return Err(STALE.into());
    }
    match hidden {
        Some(v) if v != row.hidden => append(
            &mut file,
            id,
            Some(&row),
            if v { Kind::Hidden } else { Kind::Restored },
            None,
        ),
        _ => Ok(row),
    }
}
pub fn clear(root: &Path, id: &str, hash: &str) -> Reply<()> {
    let _parent = directory(root)?;
    let ws = locks(root);
    let _barrier = ws.journal_barrier.read().map_err(|_| IO)?;
    let _mutation = mutation(root)?;
    let lock = ws.thread(id);
    let _journal = lock.write().map_err(|_| IO)?;
    if !valid_id(id) {
        return Err(IO.into());
    }
    {
        let pin = Pinned::new(root.join(id))?;
        let mut file = pin.journal().map_err(|_| IO)?;
        if read_row(&mut file, id)?.hash != hash {
            return Err(STALE.into());
        }
    }
    let folder = root.join(id);
    {
        let _chain = crate::workspace::pin_chain(&folder)?;
        for f in fs::read_dir(&folder).map_err(|_| IO)? {
            let item = f.map_err(|_| IO)?;
            match item.file_name().to_str() {
                Some(LOG) => (),
                Some("assets") => super::assets::check_tree(&item.path())?,
                _ => return Err(IO.into()),
            }
        }
    }
    recycle(&folder)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn integrity() {
        let root = crate::workspace::paths().v1.join("journal-test");
        let a = create(&root).unwrap();
        let path = root.join(&a.id).join(LOG);
        let first = fs::read(&path).unwrap();
        let b = access(&root, &a.id, &a.hash, Some(true)).unwrap();
        assert!(b.hidden && access(&root, &a.id, &a.hash, Some(false)).is_err());
        let both = fs::read(&path).unwrap();
        let second = &both[first.len()..];
        assert!(decode(&a.id, &both[..both.len() - 1])
            .err()
            .unwrap()
            .contains("尾行"));
        for invalid in [
            [first.as_slice(), first.as_slice()].concat(),
            [second, first.as_slice()].concat(),
            String::from_utf8(both.clone())
                .unwrap()
                .replace("hidden", "restored")
                .into_bytes(),
        ] {
            assert!(decode(&a.id, &invalid).is_err());
        }
        let higher = String::from_utf8(both.clone())
            .unwrap()
            .replace("version\":1", "version\":2");
        assert!(decode(&a.id, higher.as_bytes())
            .err()
            .unwrap()
            .contains("更高"));
        assert!(!access(&root, &a.id, &b.hash, Some(false)).unwrap().hidden);
        assert!(fs::read(path).unwrap().starts_with(&both));
        assert!(access(&root, "..", &b.hash, None).is_err());
    }
}

pub fn data(e: &Event) -> Reply<Value> {
    crate::case_file::decode(e.payload.as_deref().ok_or(BAD)?.as_bytes()).map_err(|_| BAD.into())
}
pub fn record(root: &Path, row: &mut Summary, kind: Kind, value: Value) -> Reply<()> {
    if !valid_id(&row.id)
        || row.hidden
        || !value.is_object()
        || matches!(kind, Kind::Hidden | Kind::Restored | Kind::Created)
    {
        return Err(BAD.into());
    }
    let payload = value.to_string();
    crate::case_file::decode(payload.as_bytes()).map_err(|_| BAD)?;
    let _parent = directory(root)?;
    let ws = locks(root);
    let _barrier = ws.journal_barrier.read().map_err(|_| IO)?;
    let _mutation = mutation(root)?;
    let lock = ws.thread(&row.id);
    let _journal = lock.write().map_err(|_| IO)?;
    let pin = Pinned::new(root.join(&row.id))?;
    let mut file = pin.journal().map_err(|_| IO)?;
    let last = read_row(&mut file, &row.id)?;
    if last.hash != row.hash || last.hidden {
        return Err(STALE.into());
    }
    if schema_version(kind) == 5 {
        super::study_report::validate(&last, kind, &value)?;
    } else if matches!(
        kind,
        Kind::Approved | Kind::Binding | Kind::Sweep | Kind::Evidence
    ) {
        super::study_report::check_legacy_collision(&last, kind, &value)?;
    }
    if kind == Kind::Sweep {
        super::sweep::validate_event(&last, &value)?;
    } else if kind == Kind::Approved {
        super::sweep::validate_point_approved(&last, &value)?;
    }
    *row = append(&mut file, &last.id, Some(&last), kind, Some(payload))?;
    Ok(())
}
