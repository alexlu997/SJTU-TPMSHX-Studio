use crate::engine::Reply;
use serde_json::{json, Value};
use std::{
    fs::{self, File, OpenOptions},
    io::Read,
    os::windows::{
        fs::{MetadataExt, OpenOptionsExt},
        io::AsRawHandle,
    },
    path::{Path, PathBuf},
};
use windows_sys::Win32::Storage::FileSystem::*;

const INVALID: &str = "场数据格式或身份不匹配";
const ACCESS: &str = "交换文件不可用或不安全";
const CAP: usize = 64 * 1024 * 1024;

pub fn token(s: &str) -> bool {
    s.len() == 32
        && s.bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

// Resolve the open handle, not a second lookup of the pathname.
fn final_name(f: &File) -> Reply<Vec<u16>> {
    let mut buf = vec![0u16; 32768];
    let n = unsafe {
        GetFinalPathNameByHandleW(f.as_raw_handle(), buf.as_mut_ptr(), buf.len() as u32, 0)
    } as usize;
    if n == 0 || n >= buf.len() {
        return Err(ACCESS.into());
    }
    buf.truncate(n);
    Ok(buf)
}
fn open(path: &Path, dir: bool, lock: bool) -> Reply<File> {
    let file = OpenOptions::new()
        .read(true)
        .write(lock)
        .share_mode(if dir || lock {
            FILE_SHARE_READ | FILE_SHARE_WRITE
        } else {
            FILE_SHARE_READ
        })
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS)
        .open(path)
        .map_err(|_| ACCESS)?;
    let meta = file.metadata().map_err(|_| ACCESS)?;
    if meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0
        || (if dir { !meta.is_dir() } else { !meta.is_file() })
    {
        return Err(ACCESS.into());
    }
    if !dir {
        let mut info = BY_HANDLE_FILE_INFORMATION::default();
        if unsafe { GetFileInformationByHandle(file.as_raw_handle(), &mut info) } == 0
            || info.nNumberOfLinks != 1
        {
            return Err(ACCESS.into());
        }
    }
    Ok(file)
}
// The directory handle denies rename and deletion for the entire read.
pub struct Pinned {
    path: PathBuf,
    handle: File,
}
impl Pinned {
    pub(crate) fn file(&self) -> &File {
        &self.handle
    }
    pub(crate) fn for_rename(path: PathBuf) -> Reply<Self> {
        let handle = OpenOptions::new()
            .access_mode(FILE_GENERIC_READ | DELETE)
            .share_mode(FILE_SHARE_READ | FILE_SHARE_WRITE)
            .custom_flags(FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT)
            .open(&path)
            .map_err(|_| ACCESS)?;
        let meta = handle.metadata().map_err(|_| ACCESS)?;
        if !meta.is_dir() || meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0 {
            return Err(ACCESS.into());
        }
        Ok(Self { path, handle })
    }
    pub fn new(path: PathBuf) -> Reply<Self> {
        Ok(Self {
            handle: open(&path, true, false)?,
            path,
        })
    }
    fn child(&self, name: &str, dir: bool, lock: bool) -> Reply<File> {
        let f = open(&self.path.join(name), dir, lock)?;
        let mut expected = final_name(&self.handle)?;
        expected.push(b'\\' as u16);
        expected.extend(name.encode_utf16());
        if final_name(&f)? != expected {
            return Err(ACCESS.into());
        }
        Ok(f)
    }
    pub fn session(&self, id: &str) -> Reply<Self> {
        if !token(id) {
            return Err(ACCESS.into());
        }
        Ok(Self {
            path: self.path.join(id),
            handle: self.child(id, true, false)?,
        })
    }
    pub fn read(&self, name: &str, n: usize) -> Reply<Vec<u8>> {
        let mut f = self.child(name, false, false)?;
        if n > crate::mesh::CAP || f.metadata().map_err(|_| ACCESS)?.len() != n as u64 {
            return Err(INVALID.into());
        }
        let mut bytes = vec![0; n];
        f.read_exact(&mut bytes).map_err(|_| ACCESS)?;
        Ok(bytes)
    }
    pub fn absolute_name(&self) -> Reply<PathBuf> {
        let resolved = String::from_utf16(&final_name(&self.handle)?).map_err(|_| ACCESS)?;
        Ok(PathBuf::from(resolved.strip_prefix(r"\\?\").ok_or(ACCESS)?))
    }
    pub(crate) fn journal(&self) -> Reply<File> {
        self.child("thread.jsonl", false, true)
    }
    pub fn metrics_file(&self) -> Reply<File> {
        self.child("metrics.json", false, false)
            .map_err(|_| "指标文件缺失或为非法链接（metrics.json）".into())
    }
    pub fn result_file(&self) -> Reply<File> {
        self.child("results.h5", false, false)
            .map_err(|_| "结果文件缺失或为非法链接（results.h5）".into())
    }
    pub(crate) fn check_leaf(&self, name: &str) -> Reply<()> {
        self.child(name, false, false).map(drop)
    }
    pub(crate) fn open_leaf(&self, name: &str) -> Reply<File> {
        self.child(name, false, false)
    }
    pub fn read_bounded(&self, name: &str) -> Reply<Vec<u8>> {
        let mut buf = Vec::new();
        let max = 16 * 1024 * 1024;
        self.child(name, false, false)?
            .take(max + 1)
            .read_to_end(&mut buf)
            .map_err(|_| ACCESS)?;
        if buf.len() as u64 > max {
            return Err(INVALID.into());
        }
        Ok(buf)
    }
    pub fn copy_to(&self, name: &str, dst: &Path) -> Reply<()> {
        let mut src = self.child(name, false, false)?;
        let mut out = File::create_new(dst.join(name)).map_err(|_| ACCESS)?;
        std::io::copy(&mut src, &mut out).map_err(|_| ACCESS)?;
        Ok(())
    }
    pub fn reclaim(&self) {
        if self.path != crate::workspace::paths().v1.join("exchange") {
            return;
        }
        self.reclaim_entries();
    }
    pub(crate) fn reclaim_entries(&self) {
        let Ok(entries) = fs::read_dir(&self.path) else {
            return;
        };
        for entry in entries.flatten() {
            let Ok(dir) = self.session(&entry.file_name().to_string_lossy()) else {
                continue;
            };
            let lock = match dir.child("session.lock", false, true) {
                Ok(lock) => {
                    if lock.try_lock().is_err() {
                        continue;
                    }
                    Some(lock)
                }
                Err(_) => None,
            };
            let Ok(files) = fs::read_dir(&dir.path) else {
                continue;
            };
            let mut clean = true;
            let mut has_non_lock = false;
            for f in files.flatten() {
                let name = f.file_name();
                let name = name.to_string_lossy();
                if name == "session.lock" {
                    continue;
                }
                has_non_lock = true;
                let id = name
                    .strip_prefix(".tmp-")
                    .unwrap_or(&name)
                    .strip_suffix(".bin");
                if lock.is_none()
                    || !id.is_some_and(token)
                    || dir.child(&name, false, false).is_err()
                    || fs::remove_file(f.path()).is_err()
                {
                    clean = false
                }
            }
            if clean {
                if let Some(lock) = lock {
                    drop(lock);
                    if fs::remove_file(dir.path.join("session.lock")).is_ok() {
                        drop(dir.handle);
                        let _ = fs::remove_dir(dir.path);
                    }
                } else if !has_non_lock {
                    drop(dir.handle);
                    let _ = fs::remove_dir(dir.path);
                }
            }
        }
    }
}

#[cfg_attr(test, derive(Default))]
pub struct Layout {
    pub bytes: usize,
    edges: Vec<usize>,
}
impl Layout {
    pub fn check(v: &Value, job: &str, result: &str) -> Reply<Self> {
        let shape: Vec<usize> =
            serde_json::from_value(v["cell_shape"].clone()).map_err(|_| INVALID)?;
        let d = shape.len();
        if !(2..=3).contains(&d)
            || v["dimension"] != d
            || v["format"] != "tm1.field-block/0"
            || v["job_id"] != job
            || result.is_empty()
            || v["result_id"] != result
            || !v["resource_id"].as_str().is_some_and(token)
            || v["schema_version"] != "three_module_v1"
            || !v["backend_version"].as_str().is_some_and(|x| !x.is_empty())
            || v["length_unit"] != "m"
            || v["dtype"] != "float64-le"
            || v["order"] != "C"
            || v["axis_order"] != json!(&["x", "y", "z"][..d])
        {
            return Err(INVALID.into());
        }
        let mut edges = vec![];
        let mut cells = 1usize;
        let mut bytes = 0usize;
        for (&n, axis) in shape.iter().zip(["x", "y", "z"]) {
            if n == 0 || n > CAP / 8 {
                return Err(INVALID.into());
            }
            cells = cells
                .checked_mul(n)
                .filter(|n| *n <= CAP / 24)
                .ok_or(INVALID)?;
            edges.push(json!({"axis":axis,"shape":[n+1],"offset_bytes":bytes}));
            bytes += 8 * (n + 1);
        }
        let mut fields = vec![];
        for name in ["Ta", "Tb", "Ts"] {
            fields.push(json!({"name":name,"shape":shape,"offset_bytes":bytes,"association":"cell-centered","component":null,"unit":"K"}));
            bytes += cells * 8;
        }
        if bytes > CAP
            || v["byte_length"] != bytes
            || v["edges"] != Value::Array(edges)
            || v["fields"] != Value::Array(fields)
        {
            return Err(INVALID.into());
        }
        Ok(Self {
            bytes,
            edges: shape.iter().map(|x| x + 1).collect(),
        })
    }
    pub fn validate(&self, raw: &[u8]) -> Reply<()> {
        let mut data = raw
            .chunks_exact(8)
            .map(|x| f64::from_le_bytes(x.try_into().unwrap()));
        if raw.len() != self.bytes {
            return Err(INVALID.into());
        }
        for &n in &self.edges {
            if data.next() != Some(0.) {
                return Err(INVALID.into());
            }
            let mut last = 0.;
            for v in data.by_ref().take(n - 1) {
                if !v.is_finite() || v <= last {
                    return Err(INVALID.into());
                }
                last = v;
            }
        }
        if !data.all(f64::is_finite) {
            return Err(INVALID.into());
        }
        Ok(())
    }
}

#[derive(Clone, Copy, serde::Deserialize, serde::Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Group {
    Pressure,
    Speed,
    #[serde(rename = "velocity_A")]
    VelocityA,
    #[serde(rename = "velocity_B")]
    VelocityB,
}

#[cfg_attr(test, derive(Default))]
pub struct GroupLayout {
    layout: Layout,
    speed: bool,
}
impl GroupLayout {
    pub fn check(v: &Value, job: &str, result: &str, group: Group) -> Reply<Self> {
        let shape = v["cell_shape"].as_array().ok_or(INVALID)?;
        let d = shape.len();
        if !(2..=3).contains(&d)
            || job.is_empty()
            || result.is_empty()
            || !v["resource_id"].as_str().is_some_and(token)
            || !v["backend_version"].as_str().is_some_and(|s| !s.is_empty())
        {
            return Err(INVALID.into());
        }
        let axes = &["x", "y", "z"][..d];
        let mut counts = Vec::new();
        let mut edges = Vec::new();
        let mut cells = 1usize;
        let mut bytes = 0usize;
        for (size, axis) in shape.iter().zip(axes) {
            let n = size
                .as_u64()
                .filter(|n| (1..=(CAP / 8) as u64).contains(n))
                .ok_or(INVALID)? as usize;
            cells = cells
                .checked_mul(n)
                .filter(|n| *n <= CAP / 16)
                .ok_or(INVALID)?;
            counts.push(n + 1);
            edges.push(json!({"axis":axis,"shape":[n+1],"offset_bytes":bytes}));
            bytes += 8 * (n + 1);
        }
        let mut fields = Vec::new();
        let mut add = |name: &str, component: Option<&str>, unit: &str, provenance: &str| {
            fields.push(
                json!({"name":name,"component":component,"unit":unit,"provenance":provenance,
                "association":"cell-centered","shape":shape,"offset_bytes":bytes}),
            );
            bytes += cells * 8;
        };
        let side = match group {
            Group::Pressure => {
                for name in ["P_report_A", "P_report_B"] {
                    add(name, None, "Pa", "stored");
                }
                None
            }
            Group::Speed => {
                let source = if d == 2 {
                    "derived_2d_hypot"
                } else {
                    "stored_3d"
                };
                for name in ["vmag_A", "vmag_B"] {
                    add(name, None, "m/s", source);
                }
                None
            }
            Group::VelocityA | Group::VelocityB => {
                let side = if matches!(group, Group::VelocityA) {
                    "A"
                } else {
                    "B"
                };
                for (prefix, axis) in ["uc", "vc", "wc"].into_iter().zip(axes) {
                    add(&format!("{prefix}{side}"), Some(axis), "m/s", "stored");
                }
                Some(side)
            }
        };
        let expected = json!({
            "format":"tm1.field-block/1", "resource_id":v["resource_id"], "job_id":job, "result_id":result,
            "schema_version":"three_module_v1", "backend_version":v["backend_version"], "group":group,
            "side":side, "dimension":d, "axis_order":axes, "cell_shape":shape, "length_unit":"m",
            "dtype":"float64-le", "order":"C", "byte_length":bytes, "edges":edges, "fields":fields
        });
        if bytes > CAP || v != &expected {
            return Err(INVALID.into());
        }
        Ok(Self {
            layout: Layout {
                bytes,
                edges: counts,
            },
            speed: matches!(group, Group::Speed),
        })
    }
    pub fn bytes(&self) -> usize {
        self.layout.bytes
    }
    pub fn validate(&self, raw: &[u8]) -> Reply<()> {
        self.layout.validate(raw)?;
        if self.speed {
            let start = self.layout.edges.iter().sum::<usize>() * 8;
            if raw[start..]
                .chunks_exact(8)
                .any(|x| f64::from_le_bytes(x.try_into().unwrap()) < 0.)
            {
                return Err(INVALID.into());
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn descriptor(group: &str, shape: &[usize]) -> Value {
        let dim = shape.len();
        let axes = ["x", "y", "z"];
        let mut offset = 0;
        let mut edges = Vec::new();
        for (i, n) in shape.iter().enumerate() {
            edges.push(json!({"axis":axes[i],"shape":[n+1],"offset_bytes":offset}));
            offset += (n + 1) * 8;
        }
        let (names, side, unit, source) = match group {
            "pressure" => (vec!["P_report_A", "P_report_B"], None, "Pa", "stored"),
            "speed" => (
                vec!["vmag_A", "vmag_B"],
                None,
                "m/s",
                if dim == 2 {
                    "derived_2d_hypot"
                } else {
                    "stored_3d"
                },
            ),
            "velocity_A" => (vec!["ucA", "vcA", "wcA"], Some("A"), "m/s", "stored"),
            "velocity_B" => (vec!["ucB", "vcB", "wcB"], Some("B"), "m/s", "stored"),
            _ => unreachable!(),
        };
        let mut fields = Vec::new();
        for (i, name) in names.iter().take(dim).enumerate() {
            fields.push(
                json!({"association":"cell-centered","name":name,"component":side.map(|_| axes[i]),
                "unit":unit,"provenance":source,"offset_bytes":offset,"shape":shape}),
            );
            offset += shape.iter().product::<usize>() * 8;
        }
        json!({"format":"tm1.field-block/1","job_id":"j","result_id":"r","resource_id":"a".repeat(32),
            "schema_version":"three_module_v1","backend_version":"test","group":group,"side":side,
            "dimension":dim,"axis_order":&axes[..dim],"cell_shape":shape,"length_unit":"m","dtype":"float64-le",
            "order":"C","byte_length":offset,"edges":edges,"fields":fields})
    }

    #[test]
    fn group_records_and_bytes() {
        for shape in [&[2, 1][..], &[2, 1, 2][..]] {
            for name in ["pressure", "speed", "velocity_A", "velocity_B"] {
                let d = descriptor(name, shape);
                let group = serde_json::from_value(json!(name)).unwrap();
                let layout = GroupLayout::check(&d, "j", "r", group).unwrap();
                let mut raw: Vec<u8> = shape
                    .iter()
                    .flat_map(|n| 0..=*n)
                    .flat_map(|n| (n as f64).to_le_bytes())
                    .collect();
                let start = raw.len();
                raw.resize(layout.bytes(), 0);
                layout.validate(&raw).unwrap();
                assert!(layout.validate(&raw[..raw.len() - 1]).is_err());
                raw[start..start + 8].copy_from_slice(&(-1f64).to_le_bytes());
                assert_eq!(layout.validate(&raw).is_err(), name == "speed");
                raw[start..start + 8].copy_from_slice(&f64::NAN.to_le_bytes());
                assert!(layout.validate(&raw).is_err());
                raw[start..start + 8].fill(0);
                raw[8..16].fill(0);
                assert!(layout.validate(&raw).is_err());
            }
        }
    }

    #[test]
    fn reject_invalid_group_descriptor() {
        assert!(serde_json::from_value::<Group>(json!("velocity_S")).is_err());
        let d = descriptor("velocity_A", &[2, 1]);
        assert_eq!(d["byte_length"], 72);
        assert!(GroupLayout::check(&d, "j", "r", Group::VelocityB).is_err());
        for (path, value) in [
            ("/format", json!("tm1.field-block/0")),
            ("/side", json!("B")),
            ("/group", json!("speed")),
            ("/job_id", json!("other")),
            ("/result_id", json!("wrong")),
            ("/resource_id", json!("../x")),
            ("/byte_length", json!(71)),
            ("/cell_shape/0", json!(u64::MAX)),
            ("/cell_shape/1", json!(0)),
            ("/edges/1/offset_bytes", json!(0)),
            ("/fields/0/name", json!("ucB")),
            ("/fields/0/unit", json!("Pa")),
            ("/fields/0/component", Value::Null),
            ("/fields/0/association", json!("node-centered")),
            ("/fields/0/provenance", json!("stored_3d")),
            ("/fields/1/shape", json!([1, 2])),
            ("/fields/1/offset_bytes", json!(40)),
        ] {
            let mut bad = d.clone();
            *bad.pointer_mut(path).unwrap() = value;
            assert!(
                GroupLayout::check(&bad, "j", "r", Group::VelocityA).is_err(),
                "{path}"
            );
        }
        let mut scalar = descriptor("pressure", &[2, 1]);
        scalar.as_object_mut().unwrap().remove("side");
        assert!(GroupLayout::check(&scalar, "j", "r", Group::Pressure).is_err());
    }

    #[test]
    fn group_block_cap_includes_edges() {
        for (nx, valid) in [(645_277, true), (645_278, false)] {
            let d = descriptor("velocity_B", &[nx, 2, 2]);
            if valid {
                assert_eq!(d["byte_length"], CAP);
            }
            assert_eq!(
                GroupLayout::check(&d, "j", "r", Group::VelocityB).is_ok(),
                valid
            );
        }
    }
    #[test]
    fn bad_bytes() {
        let layout = Layout {
            bytes: 88,
            edges: vec![3, 2],
        };
        let mut raw: Vec<_> = [
            0f64, 0.01, 0.03, 0., 0.02, 400., 390., 300., 310., 350., 348.,
        ]
        .into_iter()
        .flat_map(f64::to_le_bytes)
        .collect();
        layout.validate(&raw).unwrap();
        assert!(layout.validate(&raw[..80]).is_err());
        raw[80..].copy_from_slice(&f64::NAN.to_le_bytes());
        assert!(layout.validate(&raw).is_err());
        raw[80..].copy_from_slice(&348f64.to_le_bytes());
        raw[8..16].fill(0);
        assert!(layout.validate(&raw).is_err());
    }
    #[test]
    fn field_identity() {
        let mut d = json!({"job_id":"job","result_id":"result","resource_id":"a".repeat(32),"format":"tm1.field-block/0","dimension":2,"cell_shape":[1,1],"length_unit":"m","order":"C","schema_version":"three_module_v1","backend_version":"test","dtype":"float64-le","axis_order":["x","y"],"byte_length":56,
            "edges":[{"axis":"x","shape":[2],"offset_bytes":0},{"axis":"y","shape":[2],"offset_bytes":16}]});
        d["fields"]=Value::Array(["Ta","Tb","Ts"].iter().enumerate().map(|(i,name)|json!({"name":name,"shape":[1,1],"offset_bytes":32+8*i,"association":"cell-centered","component":null,"unit":"K"})).collect());
        Layout::check(&d, "job", "result").unwrap();
        assert!(Layout::check(&d, "other", "result").is_err());
        assert!(Layout::check(&d, "job", "stale").is_err());
        d["fields"][1]["offset_bytes"] = json!(32);
        assert!(Layout::check(&d, "job", "result").is_err());
    }
    #[test]
    fn links_and_locks() {
        let root = crate::workspace::paths().v1.join("exchange");
        let id = "abcdef0123456789abcdef0123456789";
        let path = root.join(id);
        fs::create_dir_all(&path).unwrap();
        let pin = Pinned::new(root.clone()).unwrap();
        assert!(pin.session("../x").is_err());
        let lock = File::create(path.join("session.lock")).unwrap();
        lock.try_lock().unwrap();
        let name = format!("{id}.bin");
        let p = path.join(&name);
        fs::write(&p, [1u8]).unwrap();
        fs::hard_link(&p, root.join("other")).unwrap();
        assert!(pin.session(id).unwrap().read(&name, 1).is_err());
        fs::remove_file(root.join("other")).unwrap();
        assert!(pin.session(id).unwrap().read(&name, 2).is_err());
        assert_eq!(pin.session(id).unwrap().read(&name, 1).unwrap(), [1u8]);
        let orphan = root.join("b".repeat(32));
        fs::create_dir(&orphan).unwrap();
        fs::write(orphan.join("session.lock"), [0]).unwrap();
        fs::write(orphan.join(format!(".tmp-{name}")), [1]).unwrap();
        let saved = root.join("results.h5");
        fs::write(&saved, [42]).unwrap();
        pin.reclaim();
        assert!(!orphan.exists());
        assert_eq!(fs::read(&saved).unwrap(), [42]);
        fs::remove_file(saved).unwrap();
        assert!(p.exists());
        drop(lock);
        pin.reclaim();
        assert!(!path.exists());
        drop(pin);
        assert!(root.is_dir());
    }
}
