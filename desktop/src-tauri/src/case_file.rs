//! Select, read, and publish a single local case document.
use crate::engine::Reply;
use serde_json::Value;
use std::{
    collections::{hash_map::RandomState, HashSet},
    ffi::OsString,
    fs::{self, File, OpenOptions},
    hash::BuildHasher,
    io::{Read, Write},
    mem::{offset_of, size_of},
    os::windows::{
        ffi::{OsStrExt, OsStringExt},
        fs::{MetadataExt, OpenOptionsExt},
        io::AsRawHandle,
    },
    path::{Component, Path, PathBuf, Prefix},
};
use windows_sys::Win32::{Storage::FileSystem::*, UI::Controls::Dialogs::*};

const LIMIT: usize = 1 << 20;
const INVALID: &str = "请选择本地普通 JSON 文件，不支持链接、目录或设备";
const LARGE: &str = "算例文件不能超过 1 MiB";
const CONFLICT: &str = "文件已存在，请另选文件名。原文件未修改";

fn selection(ok: bool, code: u32, file: &[u16]) -> Reply<Option<PathBuf>> {
    if !ok {
        return if code == 0 {
            Ok(None)
        } else {
            Err(format!("系统文件对话框错误（{code}）"))
        };
    }
    let n = file.iter().position(|&c| c == 0).ok_or(INVALID)?;
    Ok(Some(PathBuf::from(OsString::from_wide(&file[..n]))))
}

pub async fn choose(window: &tauri::WebviewWindow, save: bool) -> Reply<Option<PathBuf>> {
    let owner = window.hwnd().map_err(|_| "无法取得窗口")?.0 as isize;
    tauri::async_runtime::spawn_blocking(move || {
        let mut file = vec![0u16; 32768];
        let filter: Vec<u16> = "算例 JSON (*.json)\0*.json\0\0".encode_utf16().collect();
        let mut dialog = OPENFILENAMEW {
            lStructSize: size_of::<OPENFILENAMEW>() as u32,
            hwndOwner: owner as _,
            lpstrFilter: filter.as_ptr(),
            nFilterIndex: 1,
            lpstrFile: file.as_mut_ptr(),
            nMaxFile: file.len() as u32,
            lpstrDefExt: windows_sys::core::w!("json"),
            lpstrTitle: if save {
                windows_sys::core::w!("另存 JSON · 请选择新文件名")
            } else {
                windows_sys::core::w!("导入算例 JSON")
            },
            Flags: OFN_NOCHANGEDIR
                | OFN_PATHMUSTEXIST
                | OFN_EXPLORER
                | OFN_HIDEREADONLY
                | OFN_NODEREFERENCELINKS
                | if save {
                    OFN_NOTESTFILECREATE
                } else {
                    OFN_FILEMUSTEXIST
                },
            ..Default::default()
        };
        // Keep the buffers alive until the synchronous dialog returns.
        unsafe {
            let ok = if save {
                GetSaveFileNameW(&mut dialog)
            } else {
                GetOpenFileNameW(&mut dialog)
            };
            selection(
                ok != 0,
                if ok == 0 { CommDlgExtendedError() } else { 0 },
                &file,
            )
        }
    })
    .await
    .map_err(|_| "系统文件选择失败")?
}

pub(crate) fn local_path(path: &Path) -> Reply<()> {
    let Some(Component::Prefix(prefix)) = path.components().next() else {
        return Err(INVALID.into());
    };
    let Prefix::Disk(letter) = prefix.kind() else {
        return Err(INVALID.into());
    };
    let root = [letter as u16, 58, 92, 0];
    // Accept removable disks, fixed disks and RAM disks.
    if !path.is_absolute()
        || !matches!(unsafe { GetDriveTypeW(root.as_ptr()) }, 2 | 3 | 6)
        || path.components().skip(1).any(|c| {
            matches!(c, Component::ParentDir)
                || c.as_os_str().encode_wide().any(|v| v == 58 || v == 0)
        })
    {
        return Err(INVALID.into());
    }
    Ok(())
}
pub(crate) fn device_name(stem: &str) -> bool {
    let first = stem
        .split('.')
        .next()
        .unwrap()
        .trim_end()
        .to_ascii_uppercase();
    matches!(
        first.as_str(),
        "CON" | "PRN" | "AUX" | "NUL" | "CONIN$" | "CONOUT$"
    ) || (first.starts_with("COM") || first.starts_with("LPT"))
        && first.chars().count() == 4
        && first.ends_with([
            '0', '1', '2', '3', '4', '5', '6', '7', '8', '9', '¹', '²', '³',
        ])
}
fn check_path(path: &Path) -> Reply<()> {
    local_path(path)?;
    if !path
        .extension()
        .is_some_and(|s| s.eq_ignore_ascii_case("json"))
        || device_name(&path.file_name().ok_or(INVALID)?.to_string_lossy())
    {
        return Err(INVALID.into());
    }
    for parent in path.ancestors().skip(1) {
        let meta = fs::symlink_metadata(parent).map_err(|_| INVALID)?;
        if !meta.is_dir() || meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0 {
            return Err(INVALID.into());
        }
    }
    Ok(())
}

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

fn local_handle(file: &File) -> bool {
    // Check the final volume on the same handle before reading or writing.
    let mut name = vec![0u16; 32768];
    let n = unsafe {
        GetFinalPathNameByHandleW(
            file.as_raw_handle(),
            name.as_mut_ptr(),
            name.len() as u32,
            0,
        )
    } as usize;
    n >= 7
        && n < name.len()
        && name.starts_with(&[92, 92, 63, 92])
        && name[5..7] == [58, 92]
        && matches!(
            unsafe { GetDriveTypeW([name[4], 58, 92, 0].as_ptr()) },
            2 | 3 | 6
        )
}

pub fn read(path: &Path) -> Reply<Value> {
    check_path(path)?;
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
    decode(&bytes)
}

pub(crate) fn publish(file: &File, path: &Path, replace: bool) -> Reply<()> {
    let name: Vec<u16> = path.as_os_str().encode_wide().collect();
    let len = name.len() * 2;
    let size = size_of::<FILE_RENAME_INFO>() + len;
    let mut storage = vec![0usize; size.div_ceil(size_of::<usize>())];
    // The aligned buffer contains the variable-length UTF-16 name. A zero
    // ReplaceIfExists flag makes the same-volume case rename fail on conflicts.
    unsafe {
        let p = storage.as_mut_ptr().cast::<FILE_RENAME_INFO>();
        (*p).Anonymous.ReplaceIfExists = replace;
        (*p).FileNameLength = len as u32;
        let target = storage
            .as_mut_ptr()
            .cast::<u8>()
            .add(offset_of!(FILE_RENAME_INFO, FileName));
        std::ptr::copy_nonoverlapping(name.as_ptr().cast::<u8>(), target, len);
        if SetFileInformationByHandle(file.as_raw_handle(), FileRenameInfo, p.cast(), size as u32)
            == 0
        {
            return Err(if path.symlink_metadata().is_ok() {
                CONFLICT
            } else {
                "无法发布算例，请检查目录权限"
            }
            .into());
        }
    }
    Ok(())
}

pub fn write(path: &Path, config: &Value) -> Reply<()> {
    check_path(path)?;
    if path.symlink_metadata().is_ok() {
        return Err(CONFLICT.into());
    }
    let mut bytes = serde_json::to_vec_pretty(config).map_err(|_| "算例序列化失败")?;
    bytes.push(b'\n');
    if &decode(&bytes)? != config {
        return Err("算例序列化前后不一致".into());
    }
    let id = RandomState::new().hash_one(path);
    let tmp = path.with_file_name(format!(".tm1-{id:016x}.tmp"));
    let mut file = OpenOptions::new()
        .write(true)
        .access_mode(FILE_GENERIC_WRITE | DELETE)
        .share_mode(0)
        .create_new(true)
        .open(tmp)
        .map_err(|_| "无法创建临时文件，请检查目录权限")?;
    let result = if !local_handle(&file) {
        Err(INVALID.into())
    } else {
        file.write_all(&bytes)
            .and_then(|_| file.sync_all())
            .map_err(|_| "写入失败，请检查磁盘空间".to_string())
            .and_then(|_| publish(&file, path, false))
    };
    if result.is_err() {
        // Only remove our unpublished temporary file by its original handle.
        let info = FILE_DISPOSITION_INFO { DeleteFile: true };
        unsafe {
            SetFileInformationByHandle(
                file.as_raw_handle(),
                FileDispositionInfo,
                std::ptr::from_ref(&info).cast(),
                size_of::<FILE_DISPOSITION_INFO>() as u32,
            );
        }
    }
    result
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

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
        let root = crate::workspace::paths().v1.join("tmp").join(format!(
            "算例 验收 {:x}",
            RandomState::new().hash_one("tm1")
        ));
        fs::create_dir(&root).unwrap();
        let path = root.join("流体 A.json");
        let doc = json!({"配置":1.2345678901234567});
        write(&path, &doc).unwrap();
        assert_eq!(read(&path).unwrap(), doc);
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
        assert_eq!(read(&path).unwrap(), doc);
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
