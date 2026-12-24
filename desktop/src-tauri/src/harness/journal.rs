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
use std::{
    fs,
    io::{Read, Write},
    path::Path,
    time::{SystemTime, UNIX_EPOCH},
};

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
}
fn decode(id: &str, bytes: &[u8]) -> Reply<Summary> {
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
    };
    for line in bytes[..bytes.len() - 1].split(|b| *b == b'\n') {
        if line.len() > 4096 {
            return Err(BAD.into());
        }
        let parsed: Record = serde_json::from_slice(line).map_err(|_| BAD)?;
        let e = &parsed.event;
        if e.schema_version > 1 {
            return Err(NEW.into());
        }
        let expected = if row.seq == 0 {
            Kind::Created
        } else if row.hidden {
            Kind::Restored
        } else {
            Kind::Hidden
        };
        if e.schema_version != 1
            || e.thread_id != id
            || e.seq != row.seq + 1
            || e.kind != expected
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
    }
    Ok(row)
}
fn append(file: &mut fs::File, id: &str, old: Option<&Summary>, kind: Kind) -> Reply<Summary> {
    let utc = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_err(|_| IO)?
        .as_millis() as u64;
    let event = Event {
        schema_version: 1,
        thread_id: id.into(),
        seq: old.map_or(1, |r| r.seq + 1),
        utc_ms: utc.max(old.map_or(0, |r| r.utc_ms)),
        kind,
        prev_hash: old.map_or_else(|| "0".repeat(64), |r| r.hash.clone()),
    };
    let hash = event.digest()?;
    let mut bytes = serde_json::to_vec(&Record { event, hash }).map_err(|_| IO)?;
    bytes.push(b'\n');
    if file.metadata().map_err(|_| IO)?.len() + bytes.len() as u64 > LIMIT as u64 {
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
    let id = uuid()?;
    let folder = root.join(&id);
    fs::create_dir(&folder).map_err(|_| IO)?;
    let _child = Pinned::new(folder.clone())?;
    let mut f = fs::File::create_new(folder.join(LOG)).map_err(|_| IO)?;
    append(&mut f, &id, None, Kind::Created)
}
pub fn access(root: &Path, id: &str, hash: &str, hidden: Option<bool>) -> Reply<Summary> {
    if !valid_id(id) {
        return Err(IO.into());
    }
    let _parent = directory(root)?;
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
        ),
        _ => Ok(row),
    }
}
pub fn clear(root: &Path, id: &str, hash: &str) -> Reply<()> {
    let _parent = directory(root)?;
    access(root, id, hash, None)?;
    let folder = root.join(id);
    let mut files = fs::read_dir(&folder).map_err(|_| IO)?;
    if !files
        .next()
        .is_some_and(|f| f.is_ok_and(|f| f.file_name() == LOG))
        || files.next().is_some()
    {
        return Err(IO.into());
    }
    drop(files);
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
