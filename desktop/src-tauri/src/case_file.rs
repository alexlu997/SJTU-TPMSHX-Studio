//! Validate case documents independently of the output format.
use crate::{
    engine::Reply,
    save::{check_path, local_handle, SaveKind},
};
use serde_json::Value;
use std::{
    collections::HashSet,
    fs::OpenOptions,
    io::Read,
    os::windows::{
        fs::{MetadataExt, OpenOptionsExt},
        io::AsRawHandle,
    },
    path::Path,
};
use windows_sys::Win32::Storage::FileSystem::*;
const LIMIT: usize = 1 << 20;
const INVALID: &str = "请选择本地普通 JSON 文件，不支持链接、目录或设备";
const LARGE: &str = "算例文件不能超过 1 MiB";
// Inspect raw tokens before serde_json can convert a large integer to f64
// or replace an earlier member. The final parser checks the JSON grammar.
pub(crate) fn decode(bytes: &[u8]) -> Reply<Value> {
    if bytes.len() > LIMIT {
        return Err(LARGE.into());
    }
    let b = bytes.strip_prefix(b"\xef\xbb\xbf").unwrap_or(bytes);
    std::str::from_utf8(b).map_err(|_| "请使用 UTF-8 编码的 JSON 文件")?;
    let mut keys = Vec::<HashSet<String>>::new();
    let mut i = 0;
    while i < b.len() {
        let start = i;
        match b[i] {
            b'{' | b'[' => {
                if keys.len() >= 32 {
                    return Err("JSON 嵌套超过 32 层".into());
                }
                keys.push(HashSet::new());
            }
            b'}' | b']' => {
                keys.pop().ok_or("JSON 结构错误")?;
            }
            b'"' => {
                i += 1;
                while i < b.len() && b[i] != b'"' {
                    if b[i] == b'\\' {
                        i += 1;
                    }
                    i += 1;
                }
                if i >= b.len() {
                    return Err("JSON 字符串未闭合".into());
                }
                if b[i + 1..].iter().find(|c| !c.is_ascii_whitespace()) == Some(&b':') {
                    let key: String =
                        serde_json::from_slice(&b[start..=i]).map_err(|_| "JSON 键无效")?;
                    if !keys.last_mut().ok_or("JSON 结构错误")?.insert(key) {
                        return Err("JSON 包含重复键".into());
                    }
                }
            }
            b'0'..=b'9' => {
                while i + 1 < b.len()
                    && matches!(b[i + 1], b'0'..=b'9' | b'.' | b'e' | b'E' | b'-' | b'+')
                {
                    i += 1;
                }
                let token = &b[start..=i];
                if token.iter().all(u8::is_ascii_digit)
                    && (token.len() > 16 || token.len() == 16 && token > &b"9007199254740991"[..])
                {
                    return Err("整数字面量超出安全范围（±9007199254740991）".into());
                }
            }
            _ => {}
        }
        i += 1;
    }
    let doc: Value = serde_json::from_slice(b)
        .map_err(|e| format!("JSON 格式错误，第 {} 行第 {} 列", e.line(), e.column()))?;
    if !doc.is_object() {
        return Err("算例必须是一个 JSON 对象".into());
    }
    Ok(doc)
}

pub fn read(path: &Path) -> Reply<(Value, String)> {
    use sha2::{Digest, Sha256};
    check_path(path, SaveKind::CaseJson)?;
    let file = OpenOptions::new()
        .read(true)
        .share_mode(FILE_SHARE_READ)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT)
        .open(path)
        .map_err(|_| INVALID)?;
    let meta = file.metadata().map_err(|_| INVALID)?;
    if !meta.is_file()
        || meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0
        || unsafe { GetFileType(file.as_raw_handle()) } != FILE_TYPE_DISK
        || !local_handle(&file)
    {
        return Err(INVALID.into());
    }
    if meta.len() > LIMIT as u64 {
        return Err(LARGE.into());
    }
    let mut bytes = Vec::new();
    file.take((LIMIT + 1) as u64)
        .read_to_end(&mut bytes)
        .map_err(|_| "读取算例失败")?;
    let config = decode(&bytes)?;
    let digest = Sha256::digest(&bytes)
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect();
    Ok((config, digest))
}

pub fn write(path: &Path, config: &Value) -> Reply<()> {
    let mut bytes = serde_json::to_vec_pretty(config).map_err(|_| "算例序列化失败")?;
    bytes.push(b'\n');
    if &decode(&bytes)? != config {
        return Err("算例序列化前后不一致".into());
    }
    crate::save::write(path, SaveKind::CaseJson, &bytes)
}
#[cfg(test)]
mod tests {
    use super::*;
    use crate::save::{publish, selection, CONFLICT};
    use serde_json::json;
    use std::{collections::hash_map::RandomState, fs, hash::BuildHasher};

    #[test]
    fn strict_json() {
        for s in [
            r#"{"a":0,"a":1}"#,
            r#"{"a":[{"x":0,"\u0078":1}]}"#,
            r#"{"a":1e600}"#,
            r#"{"a":9007199254740992}"#,
            r#"{"a":-9007199254740993}"#,
            r#"{"a":999999999999999999999999}"#,
            "[]",
            "{}{}",
            "{\"a\":NaN}",
        ] {
            assert!(decode(s.as_bytes()).is_err(), "{s}");
        }
        assert!(decode(b"{\"a\":\"\xff\"}").is_err());
        let ok=decode(b"\xef\xbb\xbf{\"i\":-9007199254740991,\"p\":9007199254740991,\"f\":1e20,\"s\":\"\\\"9007199254740993\"}").unwrap();
        assert_eq!(ok["p"], 9007199254740991u64);
        for n in [31, 32] {
            let nested = format!("{{\"k\":{}1{}}}", "[".repeat(n), "]".repeat(n));
            assert_eq!(decode(nested.as_bytes()).is_ok(), n == 31);
        }
        assert_eq!(selection(false, 0, &[]).unwrap(), None);
        assert!(selection(false, 1, &[]).is_err());
    }
    #[test]
    fn local_file_boundary() {
        let root = crate::workspace::paths()
            .root
            .parent()
            .unwrap()
            .join(format!(
                "算例 验收 {:x}",
                RandomState::new().hash_one("tm1")
            ));
        fs::create_dir(&root).unwrap();
        let path = root.join("流体 A.json");
        let doc = json!({"配置":1.2345678901234567});
        write(&path, &doc).unwrap();
        assert_eq!(read(&path).unwrap().0, doc);
        let raw = fs::read(&path).unwrap();
        assert_eq!(raw[0], b'{');
        assert_eq!(write(&path, &json!({})).unwrap_err(), CONFLICT);
        let tmp = root.join("race.tmp");
        let f = OpenOptions::new()
            .write(true)
            .access_mode(FILE_GENERIC_WRITE | DELETE)
            .create_new(true)
            .open(tmp)
            .unwrap();
        assert_eq!(publish(&f, &path, false).unwrap_err(), CONFLICT);
        assert_eq!(fs::read(&path).unwrap(), raw);
        let mut perm = path.metadata().unwrap().permissions();
        perm.set_readonly(true);
        fs::set_permissions(&path, perm).unwrap();
        assert_eq!(read(&path).unwrap().0, doc);
        let dir = root.join("folder.json");
        fs::create_dir(&dir).unwrap();
        assert!(read(&dir).is_err());
        assert!(read(&root.join("CON.json")).is_err());
        assert!(read(&root.join("file:stream.json")).is_err());
        let link = root.join("link.json");
        std::os::windows::fs::symlink_file(&path, &link).unwrap();
        assert!(read(&link).is_err());
        let full = root.join("full.json");
        let mut b = vec![b' '; LIMIT];
        b[..2].copy_from_slice(b"{}");
        fs::write(&full, &b).unwrap();
        assert!(read(&full).is_ok());
        b.push(b' ');
        fs::write(&full, b).unwrap();
        assert_eq!(read(&full).unwrap_err(), LARGE);
    }
}
