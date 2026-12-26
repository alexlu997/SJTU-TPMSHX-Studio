//! User-editable explicit engineering preferences (v1/harness/memory.md + memory.json).
use super::{
    context::{self, MemorySnapshot},
    events::sha256,
    wide, IO,
};
use crate::{
    block::Pinned,
    engine::Reply,
    workspace::{directory, uuid},
};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::{
    fs::OpenOptions,
    io::{Read, Write},
    os::windows::{fs::OpenOptionsExt, io::AsRawHandle},
    path::{Path, PathBuf},
};
use windows_sys::Win32::Storage::FileSystem::{
    GetFileInformationByHandle, BY_HANDLE_FILE_INFORMATION, DELETE, FILE_GENERIC_WRITE,
};

pub const MAX_BYTES: usize = 4096;
const MAX_HASH_SCAN_BYTES: usize = 1024 * 1024;
const FILE_MD: &str = "memory.md";
const FILE_META: &str = "memory.json";
const CONFLICT: &str = "工程偏好文件已在外部修改，请先刷新后再保存";

pub const TEMPLATE: &str = "## 常用单位与表达\n\
- 温度优先同时标注 ℃ 与 K，压降优先以 kPa 表示。\n\
- 对比多工况时优先列出相对基准的百分比变化。\n\n\
## 分析关注重点\n\
- 重点关注换热量与压降之间的权衡，并在能量不平衡率偏高时提醒复核。\n\n\
## 解读与汇报风格\n\
- 结论先行、分点陈述，不展开通用教科书定义。\n";

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Meta {
    version: u32,
    enabled: bool,
}

#[derive(Clone, Debug, Serialize)]
pub struct MemoryView {
    pub enabled: bool,
    pub content: String,
    pub bytes: usize,
    pub max_bytes: usize,
    pub digest: String,
    pub health: &'static str,
    pub warning: Option<String>,
    pub template: &'static str,
}

#[derive(Clone, Debug)]
pub struct LoadedMemory {
    pub snapshot: Option<MemorySnapshot>,
    pub fingerprint: String,
    pub enabled: bool,
    pub bytes: usize,
    pub warning: Option<String>,
}

enum RawFile {
    Missing {
        fp: String,
    },
    Ok {
        text: String,
        raw: Vec<u8>,
        fp: String,
    },
    Unsafe {
        text: String,
        raw: Vec<u8>,
        fp: String,
        warn: String,
    },
    Invalid {
        fp: String,
        warn: String,
    },
}

struct MetaState {
    enabled: bool,
    fp: String,
    warning: Option<String>,
}

fn hex_sha256(bytes: &[u8]) -> Reply<String> {
    Ok(sha256(bytes)?.iter().map(|b| format!("{b:02x}")).collect())
}

fn combined_digest(md_fp: &str, meta_fp: &str) -> Reply<String> {
    let payload = json!({"md": md_fp, "meta": meta_fp}).to_string();
    hex_sha256(payload.as_bytes())
}

fn handle_fingerprint(file: &mut std::fs::File, total_len: u64) -> Reply<String> {
    let mut info = BY_HANDLE_FILE_INFORMATION::default();
    let meta_tag = if unsafe { GetFileInformationByHandle(file.as_raw_handle(), &mut info) } != 0 {
        format!(
            "{}:{}:{}:{}:{}:{}",
            total_len,
            info.ftLastWriteTime.dwHighDateTime,
            info.ftLastWriteTime.dwLowDateTime,
            info.nFileIndexHigh,
            info.nFileIndexLow,
            info.dwVolumeSerialNumber
        )
    } else {
        format!("len:{total_len}")
    };
    let mut sample = Vec::new();
    file.take(MAX_HASH_SCAN_BYTES as u64)
        .read_to_end(&mut sample)
        .map_err(|_| IO)?;
    let content_hash = hex_sha256(&sample)?;
    hex_sha256(format!("{meta_tag}:{content_hash}").as_bytes())
}

fn read_meta_pinned(pin: &Pinned, dir: &Path) -> Reply<MetaState> {
    let path = dir.join(FILE_META);
    let stat = match path.symlink_metadata() {
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            return Ok(MetaState {
                enabled: false,
                fp: "missing".into(),
                warning: None,
            });
        }
        Err(_) => {
            return Ok(MetaState {
                enabled: false,
                fp: "corrupt:stat".into(),
                warning: Some("工程偏好开关配置不可读，已暂时停用".into()),
            });
        }
        Ok(m) => m,
    };
    if stat.file_type().is_symlink() || !stat.is_file() {
        return Ok(MetaState {
            enabled: false,
            fp: "corrupt:type".into(),
            warning: Some("工程偏好开关配置不是本地普通文件，已暂时停用".into()),
        });
    }
    let Ok(mut file) = pin.open_leaf(FILE_META) else {
        return Ok(MetaState {
            enabled: false,
            fp: "corrupt:link".into(),
            warning: Some("工程偏好开关配置不可读或为非法链接，已暂时停用".into()),
        });
    };
    let len = stat.len();
    if len > 4096 {
        let fp = handle_fingerprint(&mut file, len)?;
        return Ok(MetaState {
            enabled: false,
            fp: format!("oversize:{fp}"),
            warning: Some("工程偏好开关配置损坏，已暂时停用".into()),
        });
    }
    let mut bytes = Vec::with_capacity(len as usize);
    if file.read_to_end(&mut bytes).is_err() {
        return Ok(MetaState {
            enabled: false,
            fp: "corrupt:read".into(),
            warning: Some("工程偏好开关配置不可读，已暂时停用".into()),
        });
    }
    let fp = hex_sha256(&bytes)?;
    // Require a strict JSON object with no duplicate keys (reject arrays like [1, true]).
    let parsed: Option<Meta> = crate::case_file::decode(&bytes)
        .ok()
        .filter(Value::is_object)
        .and_then(|v| serde_json::from_value(v).ok());
    match parsed {
        Some(meta) if meta.version == 1 => Ok(MetaState {
            enabled: meta.enabled,
            fp,
            warning: None,
        }),
        _ => Ok(MetaState {
            enabled: false,
            fp,
            warning: Some("工程偏好开关配置损坏，已暂时停用".into()),
        }),
    }
}

fn read_md_pinned(pin: &Pinned, dir: &Path) -> Reply<RawFile> {
    let path = dir.join(FILE_MD);
    let stat = match path.symlink_metadata() {
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            return Ok(RawFile::Missing {
                fp: "missing".into(),
            });
        }
        Err(_) => {
            return Ok(RawFile::Invalid {
                fp: "corrupt:stat".into(),
                warn: "工程偏好文件不可读，已跳过注入".into(),
            });
        }
        Ok(m) => m,
    };
    if stat.file_type().is_symlink() || !stat.is_file() {
        return Ok(RawFile::Invalid {
            fp: "corrupt:type".into(),
            warn: "工程偏好文件不是本地普通文件，已跳过注入".into(),
        });
    }
    let Ok(mut file) = pin.open_leaf(FILE_MD) else {
        return Ok(RawFile::Invalid {
            fp: "corrupt:link".into(),
            warn: "工程偏好文件不可读或为非法链接，已跳过注入".into(),
        });
    };
    let len = stat.len();
    if len > MAX_BYTES as u64 {
        // Hash actual content/metadata so two distinct 4097-byte edits never share a digest.
        let fp = handle_fingerprint(&mut file, len)?;
        return Ok(RawFile::Invalid {
            fp: format!("oversize:{fp}"),
            warn: "工程偏好文件超过 4 KiB 上限，已跳过注入".into(),
        });
    }
    let mut bytes = Vec::with_capacity(len as usize);
    if file.read_to_end(&mut bytes).is_err() {
        return Ok(RawFile::Invalid {
            fp: "corrupt:read".into(),
            warn: "工程偏好文件不可读，已跳过注入".into(),
        });
    }
    let fp = hex_sha256(&bytes)?;
    let Ok(text) = String::from_utf8(bytes.clone()) else {
        return Ok(RawFile::Invalid {
            fp,
            warn: "工程偏好文件不是有效 UTF-8 编码，已跳过注入".into(),
        });
    };
    if !text.trim().is_empty() && (!context::safe(&text) || context::has_internal_id(&text)) {
        return Ok(RawFile::Unsafe {
            text,
            raw: bytes,
            fp,
            warn: "工程偏好包含疑似密钥、本机路径或内部标识，已整份跳过注入".into(),
        });
    }
    Ok(RawFile::Ok {
        text,
        raw: bytes,
        fp,
    })
}

/// Safe atomic replacement inside an already-pinned harness directory.
/// Unlike harness::publish, this allows overwriting an arbitrarily large (>64 KiB) plain file
/// so users can recover or clear an oversized external memory.md.
fn atomic_replace_pinned(pin: &Pinned, dir: &Path, name: &str, bytes: &[u8]) -> Reply<()> {
    let target = dir.join(name);
    match target.symlink_metadata() {
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
        Ok(m) if !m.file_type().is_symlink() && m.is_file() => {
            pin.check_leaf(name)
                .map_err(|_| "工程偏好文件不是安全的本地普通文件")?;
        }
        _ => return Err("工程偏好文件不是安全的本地普通文件".into()),
    }
    let tmp = dir.join(format!("{}.tmp", uuid()?));
    let mut out = OpenOptions::new()
        .access_mode(FILE_GENERIC_WRITE | DELETE)
        .create_new(true)
        .share_mode(0)
        .open(&tmp)
        .map_err(|_| IO)?;
    out.write_all(bytes)
        .and_then(|_| out.sync_all())
        .map_err(|_| IO)?;
    crate::save::publish(&out, &target, true).map_err(|_| IO.to_string())
}

fn raw_fp(raw: &RawFile) -> &str {
    match raw {
        RawFile::Missing { fp }
        | RawFile::Ok { fp, .. }
        | RawFile::Unsafe { fp, .. }
        | RawFile::Invalid { fp, .. } => fp,
    }
}

pub fn load_view(root: &Path) -> Reply<MemoryView> {
    let dir = root.join("harness");
    let pin = directory(&dir)?;
    let meta = read_meta_pinned(&pin, &dir)?;
    let raw = read_md_pinned(&pin, &dir)?;
    let digest = combined_digest(raw_fp(&raw), &meta.fp)?;
    let (content, bytes, file_warn) = match raw {
        RawFile::Missing { .. } => (String::new(), 0, None),
        RawFile::Ok { text, .. } => {
            let n = text.len();
            (text, n, None)
        }
        RawFile::Unsafe { text, warn, .. } => {
            let n = text.len();
            (text, n, Some(warn))
        }
        RawFile::Invalid { warn, .. } => (String::new(), 0, Some(warn)),
    };
    let warning = file_warn.or(meta.warning);
    Ok(MemoryView {
        enabled: meta.enabled,
        content,
        bytes,
        max_bytes: MAX_BYTES,
        digest,
        health: if warning.is_some() { "invalid" } else { "ok" },
        warning,
        template: TEMPLATE,
    })
}

pub fn load_active(root: &Path) -> Reply<LoadedMemory> {
    let dir = root.join("harness");
    let pin = directory(&dir)?;
    let meta = read_meta_pinned(&pin, &dir)?;
    let raw = read_md_pinned(&pin, &dir)?;
    let digest = combined_digest(raw_fp(&raw), &meta.fp)?;
    if !meta.enabled {
        return Ok(LoadedMemory {
            snapshot: None,
            fingerprint: format!("disabled:{digest}"),
            enabled: false,
            bytes: 0,
            warning: meta.warning,
        });
    }
    match raw {
        RawFile::Missing { .. } => Ok(LoadedMemory {
            snapshot: None,
            fingerprint: format!("empty:{digest}"),
            enabled: true,
            bytes: 0,
            warning: None,
        }),
        RawFile::Ok { text, .. } => {
            let bytes = text.len();
            if text.trim().is_empty() {
                Ok(LoadedMemory {
                    snapshot: None,
                    fingerprint: format!("empty:{digest}"),
                    enabled: true,
                    bytes,
                    warning: None,
                })
            } else {
                Ok(LoadedMemory {
                    snapshot: Some(MemorySnapshot { content: text }),
                    fingerprint: format!("on:{digest}"),
                    enabled: true,
                    bytes,
                    warning: None,
                })
            }
        }
        RawFile::Unsafe { warn, .. } | RawFile::Invalid { warn, .. } => Ok(LoadedMemory {
            snapshot: None,
            fingerprint: format!("invalid:{digest}"),
            enabled: true,
            bytes: 0,
            warning: Some(warn),
        }),
    }
}

pub fn save(
    root: &Path,
    enabled: bool,
    content: String,
    expected_digest: String,
) -> Reply<MemoryView> {
    if content.len() > MAX_BYTES {
        return Err("工程偏好不能超过 4 KiB（4096 字节）".into());
    }
    if !content.trim().is_empty()
        && (!context::safe(&content) || context::has_internal_id(&content))
    {
        return Err("工程偏好包含疑似密钥、本机路径或内部标识，请移除后再保存".into());
    }
    let dir = root.join("harness");
    let pin = directory(&dir)?;
    let old_meta = read_meta_pinned(&pin, &dir)?;
    let old_raw = read_md_pinned(&pin, &dir)?;
    let current_digest = combined_digest(raw_fp(&old_raw), &old_meta.fp)?;
    if current_digest != expected_digest {
        return Err(CONFLICT.into());
    }

    let meta_bytes = serde_json::to_vec(&Meta {
        version: 1,
        enabled,
    })
    .map_err(|_| IO)?;
    let disable_bytes = serde_json::to_vec(&Meta {
        version: 1,
        enabled: false,
    })
    .map_err(|_| IO)?;

    // Fail-closed two-file commit ordering:
    // - When disabling (or keeping disabled), update memory.json FIRST so a failed meta write
    //   never leaves old enabled=true paired with newly published draft content.
    // - When enabling from disabled, update memory.md FIRST so a failed md write keeps disabled.
    // - When staying enabled (true -> true), backup old bytes and rollback/disable on partial failure.
    if !enabled {
        atomic_replace_pinned(&pin, &dir, FILE_META, &meta_bytes)?;
        atomic_replace_pinned(&pin, &dir, FILE_MD, content.as_bytes())?;
    } else if !old_meta.enabled {
        atomic_replace_pinned(&pin, &dir, FILE_MD, content.as_bytes())?;
        atomic_replace_pinned(&pin, &dir, FILE_META, &meta_bytes)?;
    } else {
        let backup = match old_raw {
            RawFile::Ok { raw, .. } | RawFile::Unsafe { raw, .. } => Some(raw),
            _ => None,
        };
        atomic_replace_pinned(&pin, &dir, FILE_MD, content.as_bytes())?;
        if let Err(err) = atomic_replace_pinned(&pin, &dir, FILE_META, &meta_bytes) {
            if let Some(prev) = backup {
                let _ = atomic_replace_pinned(&pin, &dir, FILE_MD, &prev);
            } else {
                let _ = atomic_replace_pinned(&pin, &dir, FILE_META, &disable_bytes);
            }
            return Err(err);
        }
    }

    load_view(root)
}

pub(crate) fn is_invisible(c: char) -> bool {
    // Cover Unicode Default_Ignorable_Code_Point (including ZWSP, bidi, soft hyphen,
    // Mongolian free variation selectors U+180B..=U+180F, variation selectors, and tags).
    matches!(
        c,
        '\u{00AD}'
            | '\u{034F}'
            | '\u{061C}'
            | '\u{115F}'..='\u{1160}'
            | '\u{17B4}'..='\u{17B5}'
            | '\u{180B}'..='\u{180F}'
            | '\u{200B}'..='\u{200F}'
            | '\u{202A}'..='\u{202E}'
            | '\u{2060}'..='\u{206F}'
            | '\u{3164}'
            | '\u{FE00}'..='\u{FE0F}'
            | '\u{FEFF}'
            | '\u{FFA0}'
            | '\u{FFF0}'..='\u{FFF8}'
            | '\u{1BCA0}'..='\u{1BCA3}'
            | '\u{1D173}'..='\u{1D17A}'
            | '\u{E0000}'..='\u{E0FFF}'
    )
}

pub(crate) fn strip_invisible(s: &str) -> String {
    s.chars()
        .filter(|&c| !is_invisible(c) && (!c.is_control() || matches!(c, '\n' | '\r' | '\t')))
        .collect()
}

fn is_scrub_punctuation(c: char) -> bool {
    c.is_ascii_punctuation()
        || matches!(
            c,
            '\u{2000}'..='\u{206F}'
                | '\u{3000}'..='\u{303F}'
                | '\u{FF01}'..='\u{FF0F}'
                | '\u{FF1A}'..='\u{FF20}'
                | '\u{FF3B}'..='\u{FF40}'
                | '\u{FF5B}'..='\u{FF65}'
                | '·'
        )
}

fn visible(s: &str) -> impl Iterator<Item = (usize, char)> + '_ {
    s.char_indices()
        .filter(|(_, c)| {
            !c.is_whitespace() && !is_invisible(*c) && !c.is_control() && !is_scrub_punctuation(*c)
        })
        .map(|(i, c)| (i, c.to_ascii_lowercase()))
}

fn split_clauses(line: &str) -> Vec<&str> {
    let mut parts = Vec::new();
    let mut start = 0;
    let bytes = line.as_bytes();
    for (idx, c) in line.char_indices() {
        let is_sep = matches!(
            c,
            '，' | ','
                | '；'
                | ';'
                | '。'
                | '！'
                | '？'
                | '!'
                | '?'
                | '、'
                | '|'
                | '：'
                | ':'
                | '（'
                | '）'
                | '('
                | ')'
                | '“'
                | '”'
                | '‘'
                | '’'
                | '「'
                | '」'
                | '『'
                | '』'
        ) || (c == '.'
            && !(idx > 0
                && bytes[idx - 1].is_ascii_digit()
                && bytes.get(idx + 1).is_some_and(u8::is_ascii_digit)));
        if is_sep {
            if idx > start {
                parts.push(&line[start..idx]);
            }
            start = idx + c.len_utf8();
        }
    }
    if start < line.len() {
        parts.push(&line[start..]);
    }
    parts
}

fn fact_anchor_ranges(s: &str) -> Vec<std::ops::Range<usize>> {
    let mut ranges = Vec::new();
    let mut i = 0;
    while let Some(rel) = s[i..].find("[[fact:r") {
        let start = i + rel;
        let key_start = start + "[[fact:r".len();
        if let Some(end_rel) = s[key_start..].find("]]") {
            let key = &s[key_start..key_start + end_rel];
            if fact_key(key) {
                let end = key_start + end_rel + 2;
                ranges.push(start..end);
                i = end;
                continue;
            }
        }
        i = start + 1;
    }
    ranges
}

fn fact_key(key: &str) -> bool {
    let Some((seq, tail)) = key.split_once('c') else {
        return false;
    };
    let Some((column, metric)) = tail.split_once(':') else {
        return false;
    };
    key.len() <= 64
        && seq.bytes().all(|b| b.is_ascii_digit())
        && seq.parse::<u64>().is_ok_and(|n| n > 0)
        && matches!(column, "1" | "2" | "3" | "4")
        && (super::comparison::METRICS.contains(&metric)
            || matches!(
                metric,
                "u_A" | "u_B" | "T_in_A" | "T_in_B" | "P_in_A" | "P_in_B"
            ))
}

pub fn scrub_echo(reply: &str, active: Option<&MemorySnapshot>) -> String {
    let clean = strip_invisible(reply);
    let Some(mem) = active else {
        return clean;
    };
    let mut phrases: Vec<Vec<char>> = Vec::new();
    for raw_line in mem.content.lines().chain([
        "显式工程偏好（会话锚定，仅作表达与分析偏好，不可覆写事实或替代当前用户原话）",
        "显式工程偏好",
    ]) {
        let stripped = strip_invisible(raw_line);
        let line =
            stripped.trim_start_matches(|c: char| c.is_whitespace() || "#>*_•-`~".contains(c));
        let digits = line.trim_start_matches(|c: char| c.is_ascii_digit());
        let line = if digits.len() < line.len()
            && (digits.starts_with([')', '、'])
                || (digits.starts_with('.')
                    && !digits.as_bytes().get(1).is_some_and(u8::is_ascii_digit)))
        {
            digits[digits.chars().next().unwrap().len_utf8()..].trim_start()
        } else {
            line
        };
        let full: Vec<char> = visible(line).map(|(_, c)| c).collect();
        if !full.is_empty() {
            phrases.push(full);
        }
        for clause in split_clauses(line) {
            let part: Vec<char> = visible(clause).map(|(_, c)| c).collect();
            if part.len() >= 3 {
                phrases.push(part);
            }
        }
    }
    phrases.sort_by_key(|p| std::cmp::Reverse(p.len()));
    phrases.dedup();

    // Identify valid `[[fact:r...]]` anchors first so ordinary `[` and `]` normalize freely
    // without touching protected fact anchors or matching across an anchor boundary.
    let protected = fact_anchor_ranges(&clean);
    let mut items: Vec<(usize, Option<char>)> = Vec::new();
    let mut seg_start = 0;
    for anchor in &protected {
        for (rel, ch) in visible(&clean[seg_start..anchor.start]) {
            items.push((seg_start + rel, Some(ch)));
        }
        items.push((anchor.start, None));
        seg_start = anchor.end;
    }
    for (rel, ch) in visible(&clean[seg_start..]) {
        items.push((seg_start + rel, Some(ch)));
    }

    let mut out = String::new();
    let (mut cursor, mut i) = (0, 0);
    while i < items.len() {
        let (start, Some(first_ch)) = items[i] else {
            i += 1;
            continue;
        };
        let hit = phrases.iter().find(|p| {
            if i + p.len() > items.len() {
                return false;
            }
            if !p
                .iter()
                .enumerate()
                .all(|(k, &want)| items[i + k].1 == Some(want))
            {
                return false;
            }
            if p.len() > 1 {
                return true;
            }
            let boundary = |c: char| !c.is_alphanumeric();
            clean[..start].chars().next_back().is_none_or(boundary)
                && clean[start + first_ch.len_utf8()..]
                    .chars()
                    .next()
                    .is_none_or(boundary)
        });
        if let Some(p) = hit {
            out.push_str(&clean[cursor..start]);
            out.push_str("〔偏好已隐藏〕");
            let end_idx = i + p.len() - 1;
            let (end_pos, Some(end_ch)) = items[end_idx] else {
                unreachable!()
            };
            i += p.len();
            cursor = end_pos + end_ch.len_utf8();
        } else {
            i += 1;
        }
    }
    out.push_str(&clean[cursor..]);
    out
}

pub(crate) fn reveal_target(root: &Path) -> Reply<(Pinned, std::fs::File, PathBuf)> {
    let dir = root.join("harness");
    let pin = directory(&dir)?;
    match dir.join(FILE_MD).symlink_metadata() {
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            atomic_replace_pinned(&pin, &dir, FILE_MD, b"")?;
        }
        Err(_) => return Err(IO.into()),
        Ok(_) => {}
    }
    let leaf = pin
        .open_leaf(FILE_MD)
        .map_err(|_| "工程偏好文件不是安全的本地普通文件")?;
    let path = pin.absolute_name()?.join(FILE_MD);
    Ok((pin, leaf, path))
}

#[link(name = "ole32")]
extern "system" {
    fn CoInitializeEx(reserved: *mut std::ffi::c_void, coinit: u32) -> i32;
    fn CoUninitialize();
}
#[link(name = "shell32")]
extern "system" {
    fn ILCreateFromPathW(path: *const u16) -> *mut std::ffi::c_void;
    fn SHOpenFolderAndSelectItems(
        pidl_folder: *const std::ffi::c_void,
        cidl: u32,
        apidl: *const *const std::ffi::c_void,
        flags: u32,
    ) -> i32;
    fn ILFree(pidl: *mut std::ffi::c_void);
}

pub fn reveal(root: &Path) -> Reply<()> {
    // Hold both directory pin and single-link leaf file handle while selecting via Shell API.
    let (_pin, _leaf, target) = reveal_target(root)?;
    let w = wide(&target);
    unsafe {
        let hr_init = CoInitializeEx(std::ptr::null_mut(), 0x2); // COINIT_APARTMENTTHREADED
        let pidl = ILCreateFromPathW(w.as_ptr());
        let ok = if pidl.is_null() {
            false
        } else {
            let hr = SHOpenFolderAndSelectItems(pidl, 0, std::ptr::null(), 0);
            ILFree(pidl);
            hr >= 0
        };
        if hr_init >= 0 {
            CoUninitialize();
        }
        if !ok {
            return Err("无法在资源管理器中定位工程偏好文件".into());
        }
    }
    Ok(())
}
