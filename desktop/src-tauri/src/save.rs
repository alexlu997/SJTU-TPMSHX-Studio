use crate::engine::Reply;
use std::{
    ffi::OsString,
    fs::{self, File, OpenOptions},
    io::Write,
    mem::{offset_of, size_of},
    os::windows::{
        ffi::{OsStrExt, OsStringExt},
        fs::{MetadataExt, OpenOptionsExt},
        io::AsRawHandle,
    },
    path::{Component, Path, PathBuf, Prefix},
};
use windows_sys::Win32::{Storage::FileSystem::*, UI::Controls::Dialogs::*};

#[derive(Clone, Copy)]
pub enum SaveKind {
    CaseJson,
    ResultPng,
    ParaviewVtr,
    ParaviewVti,
    ParaviewVtu,
    SweepSvg,
    SweepPng,
    MetricsCsv,
    ReportHtml,
    ReportMarkdown { embed_png: bool },
}
impl SaveKind {
    pub(crate) fn info(self) -> (&'static str, &'static str, usize) {
        match self {
            Self::ParaviewVtr => ("vtr", "ParaView 直角网格体场", 0),
            Self::ParaviewVti => ("vti", "ParaView 均匀体场", 0),
            Self::ParaviewVtu => ("vtu", "ParaView 三角表面", 0),
            Self::CaseJson => ("json", "算例 JSON", 1 << 20),
            Self::SweepSvg => ("svg", "扫描图 SVG", 2 << 20),
            Self::SweepPng => ("png", "扫描图 PNG", 16 << 20),
            Self::ResultPng => ("png", "场图 PNG", 16 << 20),
            Self::ReportHtml => ("html", "报告 HTML", 32 << 20),
            Self::ReportMarkdown { embed_png } => (
                "md",
                "报告 Markdown",
                if embed_png { 32 << 20 } else { 4 << 20 },
            ),
            Self::MetricsCsv => ("csv", "指标 CSV", 2 << 20),
        }
    }
}

const INVALID: &str = "请选择本地普通文件，不支持链接、目录或设备";

pub(crate) const CONFLICT: &str = "文件已存在，请另选文件名。原文件未修改";

pub(crate) fn selection(ok: bool, code: u32, file: &[u16]) -> Reply<Option<PathBuf>> {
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

pub async fn choose(
    window: &tauri::WebviewWindow,
    save: bool,
    kind: SaveKind,
) -> Reply<Option<PathBuf>> {
    let owner = window.hwnd().map_err(|_| "无法取得窗口")?.0 as isize;
    tauri::async_runtime::spawn_blocking(move || {
        let mut file = vec![0u16; 32768];
        let (ext, label, _) = kind.info();
        let filter: Vec<u16> = format!("{label} (*.{ext})\0*.{ext}\0\0")
            .encode_utf16()
            .collect();
        let default_ext: Vec<u16> = format!("{ext}\0").encode_utf16().collect();
        let title = if save {
            format!("另存 {} · 请选择新文件名\0", ext.to_ascii_uppercase())
        } else {
            "导入算例 JSON\0".into()
        };
        let title: Vec<_> = title.encode_utf16().collect();
        let mut dialog = OPENFILENAMEW {
            lStructSize: size_of::<OPENFILENAMEW>() as u32,
            hwndOwner: owner as _,
            lpstrFilter: filter.as_ptr(),
            nFilterIndex: 1,
            lpstrFile: file.as_mut_ptr(),
            nMaxFile: file.len() as u32,
            lpstrDefExt: default_ext.as_ptr(),
            lpstrTitle: title.as_ptr(),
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
pub(crate) fn check_path(path: &Path, kind: SaveKind) -> Reply<()> {
    local_path(path)?;
    if !path
        .extension()
        .is_some_and(|s| s.eq_ignore_ascii_case(kind.info().0))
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

pub(crate) fn local_handle(file: &File) -> bool {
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

pub fn write(path: &Path, kind: SaveKind, bytes: &[u8]) -> Reply<()> {
    write_in(&stream_intents_dir(), path, kind, bytes, |_| {})
}

fn write_in(
    intents_dir: &Path,
    path: &Path,
    kind: SaveKind,
    bytes: &[u8],
    checkpoint: impl Fn(&str),
) -> Reply<()> {
    if bytes.is_empty() || bytes.len() > kind.info().2 {
        return Err("文件大小超过限制".into());
    }
    let leaf = path.file_name().and_then(|v| v.to_str()).ok_or(INVALID)?;
    if leaf.ends_with([' ', '.']) {
        return Err(INVALID.into());
    }
    let target = StreamTarget::checked(path.to_owned(), kind)?;
    with_save_intent(intents_dir, &target, |file| {
        for chunk in bytes.chunks(128 << 10) {
            file.write_all(chunk).map_err(|_| IO)?;
            checkpoint("after_chunk");
        }
        file.sync_all().map_err(|_| IO)?;
        checkpoint("after_sync");
        target.verify()?;
        publish(file, path, false)?;
        checkpoint("after_rename");
        Ok(())
    })
}
fn discard_temp(file: &File) -> bool {
    // Remove only the unpublished file by its original handle.
    let info = FILE_DISPOSITION_INFO { DeleteFile: true };
    unsafe {
        SetFileInformationByHandle(
            file.as_raw_handle(),
            FileDispositionInfo,
            std::ptr::from_ref(&info).cast(),
            size_of::<FILE_DISPOSITION_INFO>() as u32,
        ) != 0
    }
}

const STREAM_LIMIT: u64 = 2 << 30;
const SPACE: &str = "磁盘空间不足，写入后须保留至少 1 GiB";
const IO: &str = "导出读写失败，请检查文件和磁盘空间";

#[derive(serde::Serialize, serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct StreamIntent {
    version: u32,
    id: String,
    parent_path: PathBuf,
    parent_id: [u32; 3],
    tmp_name: String,
    tmp_id: Option<[u32; 3]>,
}

fn stream_intents_dir() -> PathBuf {
    crate::workspace::paths()
        .v1
        .join("tmp")
        .join("stream-intents")
}

fn final_name_raw(file: &File) -> Reply<Vec<u16>> {
    let mut buf = vec![0u16; 32768];
    let n = unsafe {
        GetFinalPathNameByHandleW(file.as_raw_handle(), buf.as_mut_ptr(), buf.len() as u32, 0)
    } as usize;
    if n == 0 || n >= buf.len() {
        return Err(INVALID.into());
    }
    buf.truncate(n);
    Ok(buf)
}

fn file_identity(file: &File) -> Reply<[u32; 3]> {
    let mut info = BY_HANDLE_FILE_INFORMATION::default();
    if !local_handle(file)
        || unsafe { GetFileInformationByHandle(file.as_raw_handle(), &mut info) } == 0
    {
        return Err(INVALID.into());
    }
    Ok([
        info.dwVolumeSerialNumber,
        info.nFileIndexHigh,
        info.nFileIndexLow,
    ])
}

fn write_stream_intent(dir: &Path, path: &Path, intent: &StreamIntent) -> Reply<()> {
    let payload = serde_json::to_vec(intent).map_err(|_| IO)?;
    let part = dir.join(format!(".{}.part", crate::workspace::uuid()?));
    let mut file = OpenOptions::new()
        .write(true)
        .access_mode(FILE_GENERIC_WRITE | DELETE)
        .share_mode(0)
        .create_new(true)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT)
        .open(&part)
        .map_err(|_| IO)?;
    let result = file
        .write_all(&payload)
        .and_then(|_| file.sync_all())
        .map_err(|_| IO.to_string())
        .and_then(|_| publish(&file, path, true));
    if result.is_err() {
        discard_temp(&file);
    }
    result
}

pub(crate) fn reclaim_stream_intents() {
    reclaim_stream_intents_in(&stream_intents_dir());
}

pub(crate) fn reclaim_stream_intents_in(intents_dir: &Path) {
    let Ok(journal) = crate::block::Pinned::new(intents_dir.to_owned()) else {
        return;
    };
    let Ok(entries) = fs::read_dir(intents_dir) else {
        return;
    };
    for entry in entries.flatten() {
        let entry_path = entry.path();
        let name = entry.file_name();
        let name_str = name.to_string_lossy();
        // Only a published intent can identify a file for recovery.
        let Some(stem) = name_str
            .strip_suffix(".json")
            .filter(|id| crate::study::id(id))
        else {
            continue;
        };
        let Ok(raw) = journal.read_bounded(&name_str) else {
            continue;
        };
        let Ok(intent) = serde_json::from_slice::<StreamIntent>(&raw) else {
            continue;
        };
        if intent.version != 1
            || intent.id != stem
            || intent.tmp_name != format!(".tm1-{}.tmp", intent.id)
        {
            continue;
        }
        let pins = match crate::workspace::pin_chain(&intent.parent_path) {
            Ok(mut pins) => {
                if pins.is_empty() {
                    match crate::block::Pinned::new(intent.parent_path.clone()) {
                        Ok(pin) => pins.push(pin),
                        Err(_) => continue,
                    }
                }
                pins
            }
            Err(_) => continue,
        };
        let Some(parent_pin) = pins.last() else {
            continue;
        };
        if crate::ntop_save::identity(parent_pin).ok() != Some(intent.parent_id) {
            continue;
        }
        let tmp_path = intent.parent_path.join(&intent.tmp_name);
        match OpenOptions::new()
            .access_mode(FILE_GENERIC_READ | DELETE)
            .share_mode(0)
            .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT)
            .open(&tmp_path)
        {
            Err(err) if err.kind() == std::io::ErrorKind::NotFound => {
                if crate::ntop_save::identity(parent_pin).ok() == Some(intent.parent_id) {
                    let _ = fs::remove_file(&entry_path);
                }
            }
            Err(_) => {}
            Ok(file) => {
                enum Check {
                    Matched,
                    IdentityMismatch,
                    Indeterminate,
                }
                let check = (|| -> Check {
                    let Ok(meta) = file.metadata() else {
                        return Check::Indeterminate;
                    };
                    if !meta.is_file()
                        || meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0
                        || !local_handle(&file)
                    {
                        return Check::Indeterminate;
                    }
                    let (Ok(mut expected_name), Ok(actual_name)) =
                        (final_name_raw(parent_pin.file()), final_name_raw(&file))
                    else {
                        return Check::Indeterminate;
                    };
                    if expected_name.last() != Some(&(b'\\' as u16)) {
                        expected_name.push(b'\\' as u16);
                    }
                    expected_name.extend(intent.tmp_name.encode_utf16());
                    if actual_name != expected_name {
                        return Check::Indeterminate;
                    }
                    let mut info = BY_HANDLE_FILE_INFORMATION::default();
                    if unsafe { GetFileInformationByHandle(file.as_raw_handle(), &mut info) } == 0
                        || info.nNumberOfLinks != 1
                    {
                        return Check::Indeterminate;
                    }
                    let actual_id = [
                        info.dwVolumeSerialNumber,
                        info.nFileIndexHigh,
                        info.nFileIndexLow,
                    ];
                    // An empty file can also belong to another writer.
                    if intent.tmp_id == Some(actual_id) {
                        Check::Matched
                    } else {
                        Check::IdentityMismatch
                    }
                })();
                match check {
                    Check::Matched => {
                        let disposed = discard_temp(&file);
                        drop(file);
                        let gone = matches!(
                            OpenOptions::new()
                                .access_mode(FILE_GENERIC_READ)
                                .share_mode(FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE)
                                .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT)
                                .open(&tmp_path),
                            Err(err) if err.kind() == std::io::ErrorKind::NotFound
                        );
                        if disposed
                            && gone
                            && crate::ntop_save::identity(parent_pin).ok() == Some(intent.parent_id)
                        {
                            let _ = fs::remove_file(&entry_path);
                        }
                    }
                    Check::IdentityMismatch => {
                        drop(file);
                        if crate::ntop_save::identity(parent_pin).ok() == Some(intent.parent_id) {
                            let _ = fs::remove_file(&entry_path);
                        }
                    }
                    Check::Indeterminate => {
                        drop(file);
                    }
                }
            }
        }
    }
}

pub(crate) struct StreamTarget {
    pub path: PathBuf,
    pins: Vec<crate::block::Pinned>,
}

impl StreamTarget {
    pub fn new(path: PathBuf, kind: SaveKind) -> Reply<Self> {
        if !matches!(
            kind,
            SaveKind::ParaviewVtr | SaveKind::ParaviewVti | SaveKind::ParaviewVtu
        ) {
            return Err(INVALID.into());
        }
        Self::checked(path, kind)
    }
    fn checked(path: PathBuf, kind: SaveKind) -> Reply<Self> {
        check_path(&path, kind)?;
        let parent = path.parent().ok_or(INVALID)?;
        let exe = std::env::current_exe().map_err(|_| INVALID)?;
        let pins = crate::ntop_save::verify_parent(
            parent,
            &[
                &crate::workspace::paths().root,
                exe.parent().ok_or(INVALID)?,
            ],
        )?;
        if path.symlink_metadata().is_ok() {
            return Err(CONFLICT.into());
        }
        Ok(Self { path, pins })
    }
    fn verify(&self) -> Reply<()> {
        let current = crate::block::Pinned::new(self.path.parent().ok_or(INVALID)?.to_path_buf())?;
        if crate::ntop_save::identity(self.pins.last().ok_or(INVALID)?)?
            != crate::ntop_save::identity(&current)?
        {
            return Err(INVALID.into());
        }
        if self.path.symlink_metadata().is_ok() {
            return Err(CONFLICT.into());
        }
        Ok(())
    }
}

pub(crate) fn publish_stream(
    source: &crate::block::Pinned,
    leaf: &str,
    target: StreamTarget,
    bytes: u64,
    expected: &str,
    check: impl Fn() -> Reply<()>,
    commit: impl FnOnce(&File, &Path) -> Reply<()>,
) -> Reply<()> {
    publish_stream_in(
        &stream_intents_dir(),
        source,
        leaf,
        target,
        bytes,
        expected,
        check,
        commit,
    )
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn publish_stream_in(
    intents_dir: &Path,
    source: &crate::block::Pinned,
    leaf: &str,
    target: StreamTarget,
    bytes: u64,
    expected: &str,
    check: impl Fn() -> Reply<()>,
    commit: impl FnOnce(&File, &Path) -> Reply<()>,
) -> Reply<()> {
    use sha2::{Digest, Sha256};
    use std::io::Read;
    if !(1..=STREAM_LIMIT).contains(&bytes)
        || !crate::study::hash(expected)
        || leaf.contains(['/', '\\', ':'])
    {
        return Err(INVALID.into());
    }
    let mut input = source.open_leaf(leaf)?;
    if input.metadata().map_err(|_| IO)?.len() != bytes {
        return Err(INVALID.into());
    }
    target.verify()?;
    let parent = target.path.parent().ok_or(INVALID)?;
    let mut free = 0;
    let wide: Vec<_> = parent.as_os_str().encode_wide().chain([0]).collect();
    if unsafe {
        GetDiskFreeSpaceExW(
            wide.as_ptr(),
            &mut free,
            std::ptr::null_mut(),
            std::ptr::null_mut(),
        )
    } == 0
        || free < bytes + (1 << 30)
    {
        return Err(SPACE.into());
    }
    check()?;
    with_save_intent(intents_dir, &target, |file| {
        let mut buf = vec![0; 128 << 10];
        let mut count = 0;
        let mut sha = Sha256::new();
        loop {
            check()?;
            let n = input.read(&mut buf).map_err(|_| IO)?;
            if n == 0 {
                break;
            }
            count += n as u64;
            if count > bytes {
                return Err(INVALID.into());
            }
            sha.update(&buf[..n]);
            file.write_all(&buf[..n]).map_err(|_| IO)?;
        }
        if count != bytes || crate::ntop_save::hex(&sha.finalize()) != expected {
            return Err("暂存文件长度或 SHA-256 不匹配".into());
        }
        file.sync_all().map_err(|_| IO)?;
        target.verify()?;
        check()?;
        commit(file, &target.path)
    })
}

fn with_save_intent(
    intents_dir: &Path,
    target: &StreamTarget,
    write_and_publish: impl FnOnce(&mut File) -> Reply<()>,
) -> Reply<()> {
    let _journal = crate::workspace::directory(intents_dir).map_err(|_| IO)?;
    let id = crate::workspace::uuid()?;
    let tmp_name = format!(".tm1-{id}.tmp");
    let parent_pin = target.pins.last().ok_or(INVALID)?;
    let parent_id = crate::ntop_save::identity(parent_pin)?;
    let parent_resolved = parent_pin.absolute_name()?;
    let intent_path = intents_dir.join(format!("{id}.json"));
    let mut intent = StreamIntent {
        version: 1,
        id,
        parent_path: parent_resolved,
        parent_id,
        tmp_name: tmp_name.clone(),
        tmp_id: None,
    };
    write_stream_intent(intents_dir, &intent_path, &intent)?;
    let tmp = intent.parent_path.join(&tmp_name);
    let mut file = match OpenOptions::new()
        .write(true)
        .access_mode(FILE_GENERIC_WRITE | DELETE)
        .share_mode(0)
        .create_new(true)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT)
        .open(&tmp)
    {
        Ok(file) => file,
        Err(_) => {
            let _ = fs::remove_file(&intent_path);
            return Err(IO.into());
        }
    };
    let result = (|| -> Reply<()> {
        intent.tmp_id = Some(file_identity(&file)?);
        write_stream_intent(intents_dir, &intent_path, &intent)?;
        write_and_publish(&mut file)
    })();
    if result.is_err() {
        let disposed = discard_temp(&file);
        drop(file);
        let gone = matches!(
            OpenOptions::new()
                .access_mode(FILE_GENERIC_READ)
                .share_mode(FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE)
                .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT)
                .open(&tmp),
            Err(err) if err.kind() == std::io::ErrorKind::NotFound
        );
        if disposed && gone {
            let _ = fs::remove_file(&intent_path);
        }
    } else {
        drop(file);
        let _ = fs::remove_file(&intent_path);
    }
    result
}

#[cfg(test)]
mod paraview_tests {
    use super::*;
    use crate::{block::Pinned, workspace::uuid};
    use sha2::{Digest, Sha256};
    fn commit(f: &File, p: &Path) -> Reply<()> {
        publish(f, p, false)
    }
    fn different_volumes(source: &File, target: &Pinned) -> bool {
        file_identity(source).unwrap()[0] != file_identity(target.file()).unwrap()[0]
    }
    #[test]
    fn stream_fixture_rejects_same_volume_path_aliases() {
        let target = Pinned::new(std::env::current_dir().unwrap()).unwrap();
        let relative = Path::new(r"src\..\Cargo.toml");
        let extended = relative.canonicalize().unwrap();
        assert!(extended.to_string_lossy().starts_with(r"\\?\"));
        for path in [relative, extended.as_path()] {
            assert!(!different_volumes(&File::open(path).unwrap(), &target));
        }
    }
    #[test]
    #[ignore = "requires TM1_TEST_STREAM_SOURCE cross-volume fixture"]
    fn stream_cross_volume_from_read_only_fixture() {
        // Set this variable to a large read-only file on another volume.
        let src = PathBuf::from(
            std::env::var_os("TM1_TEST_STREAM_SOURCE")
                .expect("requires TM1_TEST_STREAM_SOURCE cross-volume fixture"),
        );
        let dir = Pinned::new(std::env::temp_dir())
            .unwrap()
            .absolute_name()
            .unwrap()
            .join(uuid().unwrap());
        let source = File::open(&src).unwrap();
        let size = source.metadata().unwrap().len();
        assert!((128 << 20..=STREAM_LIMIT).contains(&size));
        fs::create_dir(&dir).unwrap();
        let target_dir = Pinned::new(dir.clone()).unwrap();
        assert!(
            different_volumes(&source, &target_dir),
            "TM1_TEST_STREAM_SOURCE must be on a different volume"
        );
        let digest = |path: &Path| {
            let mut hash = Sha256::new();
            use std::io::Read;
            let mut buf = vec![0u8; 128 << 10];
            let mut file = File::open(path).unwrap();
            loop {
                let n = file.read(&mut buf).unwrap();
                if n == 0 {
                    break;
                }
                hash.update(&buf[..n]);
            }
            crate::ntop_save::hex(&hash.finalize())
        };
        let expected = digest(&src);
        let dst = dir.join("saved.vtr");
        let target = StreamTarget::new(dst.clone(), SaveKind::ParaviewVtr).unwrap();
        let input = Pinned::new(src.parent().unwrap().to_owned()).unwrap();
        publish_stream(
            &input,
            src.file_name().unwrap().to_str().unwrap(),
            target,
            size,
            &expected,
            || Ok(()),
            commit,
        )
        .unwrap();
        assert_eq!(digest(&dst), expected);
        eprintln!("streamed {size} bytes across volumes, SHA-256 {expected}");
        fs::remove_file(dst).unwrap();
        drop(target_dir);
        fs::remove_dir(dir).unwrap();
    }
    #[test]
    fn stream_is_bounded_atomic_and_does_not_replace() {
        let dir = Pinned::new(std::env::temp_dir())
            .unwrap()
            .absolute_name()
            .unwrap()
            .join(uuid().unwrap());
        fs::create_dir(&dir).unwrap();
        let src = dir.join("source");
        let dst = dir.join("saved.vtr");
        let kind = SaveKind::ParaviewVtr;
        let input = Pinned::new(dir.clone()).unwrap();
        let target = || StreamTarget::new(dst.clone(), kind).unwrap();
        let buf = vec![37u8; 1 << 20];
        let mut file = File::create_new(&src).unwrap();
        let mut hash = Sha256::new();
        for _ in 0..129 {
            file.write_all(&buf).unwrap();
            hash.update(&buf);
        }
        drop(file);
        let digest = crate::ntop_save::hex(&hash.finalize());
        let bytes = 129 << 20;
        assert!(write(&dst, kind, &[0]).is_err());
        assert!(publish_stream(
            &input,
            "source",
            target(),
            bytes,
            &digest,
            || Ok(()),
            commit
        )
        .is_ok());
        assert_eq!(dst.metadata().unwrap().len(), bytes);
        assert!(StreamTarget::new(dst.clone(), kind).is_err());
        fs::remove_file(&dst).unwrap();
        fs::write(&src, b"small").unwrap();
        let sha = crate::ntop_save::hex(&Sha256::digest(b"small"));
        assert!(publish_stream(&input, "source", target(), 5, &digest, || Ok(()), commit).is_err());
        assert!(publish_stream(
            &input,
            "source",
            target(),
            5,
            &sha,
            || Ok(()),
            |_, _| Err("已取消".into())
        )
        .is_err());
        assert!(!dst.exists());
        let link = dir.join("link");
        fs::hard_link(&src, &link).unwrap();
        assert!(publish_stream(&input, "link", target(), 5, &sha, || Ok(()), commit).is_err());
        fs::remove_file(&link).unwrap();
        if std::os::windows::fs::symlink_file(&src, &link).is_ok() {
            assert!(publish_stream(&input, "link", target(), 5, &sha, || Ok(()), commit).is_err());
            fs::remove_file(&link).unwrap();
        }
        assert!(publish_stream(
            &input,
            "source",
            target(),
            STREAM_LIMIT + 1,
            &sha,
            || Ok(()),
            commit
        )
        .is_err());
        assert!(publish_stream(
            &input,
            "source",
            target(),
            5,
            &sha,
            || Ok(()),
            |f, p| {
                fs::write(p, b"existing").unwrap();
                commit(f, p)
            }
        )
        .is_err());
        assert_eq!(fs::read(&dst).unwrap(), b"existing");
        fs::remove_file(dst).unwrap();
        fs::remove_file(src).unwrap();
        drop(input);
        fs::remove_dir(dir).unwrap();
    }

    #[test]
    fn ordinary_crash_child() {
        let Ok(mode) = std::env::var("TM1_TEST_SAVE_CRASH") else {
            return;
        };
        let dir = PathBuf::from(std::env::var_os("TM1_TEST_SAVE_DIR").unwrap());
        write_in(
            &dir.join("intents"),
            &dir.join("out/report.html"),
            SaveKind::ReportHtml,
            &vec![37; 512 << 10],
            |phase| {
                if phase == mode {
                    std::process::exit(93);
                }
            },
        )
        .unwrap();
    }

    #[test]
    fn ordinary_save_reclaims_only_the_recorded_file_after_crash() {
        let base = Pinned::new(std::env::temp_dir())
            .unwrap()
            .absolute_name()
            .unwrap();
        for mode in ["after_chunk", "after_sync", "after_rename", "replacement"] {
            let root = base.join(uuid().unwrap());
            let out = root.join("out");
            let intents = root.join("intents");
            fs::create_dir_all(&out).unwrap();
            let dst = out.join("report.html");
            let neighbor = out.join(format!(".tm1-{}.tmp", uuid().unwrap()));
            fs::write(&neighbor, b"unrelated").unwrap();
            let phase = if mode == "replacement" {
                "after_sync"
            } else {
                mode
            };
            let status = std::process::Command::new(std::env::current_exe().unwrap())
                .args(["--exact", "save::paraview_tests::ordinary_crash_child"])
                .env("TM1_TEST_SAVE_CRASH", phase)
                .env("TM1_TEST_SAVE_DIR", &root)
                .status()
                .unwrap();
            assert_eq!(status.code(), Some(93), "{mode}");
            let journal = fs::read_dir(&intents)
                .unwrap()
                .next()
                .unwrap()
                .unwrap()
                .path();
            let mut intent: StreamIntent =
                serde_json::from_slice(&fs::read(&journal).unwrap()).unwrap();
            let part = intents.join(format!(".{}.part", uuid().unwrap()));
            fs::write(&part, b"external marker").unwrap();
            let tmp = out.join(&intent.tmp_name);
            let file = if mode == "after_rename" { &dst } else { &tmp };
            let len = if mode == "after_chunk" {
                128 << 10
            } else {
                512 << 10
            };
            assert_eq!(fs::read(file).unwrap(), vec![37; len]);
            assert_eq!(
                intent.tmp_id,
                Some(file_identity(&File::open(file).unwrap()).unwrap())
            );
            assert_eq!(dst.exists(), mode == "after_rename");
            if mode == "after_chunk" {
                let away = root.join("away");
                fs::rename(&out, &away).unwrap();
                fs::create_dir(&out).unwrap();
                fs::write(&tmp, b"other directory").unwrap();
                reclaim_stream_intents_in(&intents);
                assert!(journal.is_file());
                assert_eq!(fs::read(&tmp).unwrap(), b"other directory");
                fs::rename(&out, root.join("other")).unwrap();
                fs::rename(&away, &out).unwrap();
            } else if mode == "replacement" {
                fs::rename(&tmp, root.join("moved")).unwrap();
                fs::write(&tmp, b"same name").unwrap();
            } else if mode == "after_rename" {
                assert!(!tmp.exists());
                File::create_new(&tmp).unwrap();
            }
            reclaim_stream_intents_in(&intents);
            assert_eq!(fs::read(&part).unwrap(), b"external marker");
            assert_eq!(fs::read_dir(&intents).unwrap().count(), 1);
            assert!(!journal.exists());
            assert_eq!(fs::read(&neighbor).unwrap(), b"unrelated");
            assert_eq!(dst.exists(), mode == "after_rename");
            match mode {
                "after_rename" => {
                    assert_eq!(fs::read(&dst).unwrap(), vec![37; len]);
                    assert_eq!(fs::metadata(&tmp).unwrap().len(), 0);
                    // A crash before the identity update cannot authorize removal by name.
                    intent.tmp_id = None;
                    fs::write(&journal, serde_json::to_vec(&intent).unwrap()).unwrap();
                    fs::write(intents.join("unrelated.part"), b"keep").unwrap();
                    reclaim_stream_intents_in(&intents);
                    assert!(tmp.is_file());
                    assert_eq!(fs::read(intents.join("unrelated.part")).unwrap(), b"keep");
                }
                "replacement" => assert_eq!(fs::read(&tmp).unwrap(), b"same name"),
                _ => assert!(!tmp.exists()),
            }
            fs::remove_dir_all(root).unwrap();
        }
    }

    #[test]
    fn stream_crash_child() {
        let Ok(mode) = std::env::var("TM1_TEST_STREAM_CRASH_MODE") else {
            return;
        };
        let src_dir = PathBuf::from(std::env::var_os("TM1_TEST_STREAM_SRC_DIR").unwrap());
        let dst_path = PathBuf::from(std::env::var_os("TM1_TEST_STREAM_DST").unwrap());
        let intents_dir = PathBuf::from(std::env::var_os("TM1_TEST_STREAM_INTENTS").unwrap());
        let leaf = "source.bin";
        let payload = fs::read(src_dir.join(leaf)).unwrap();
        let digest = crate::ntop_save::hex(&Sha256::digest(&payload));
        let input = Pinned::new(src_dir).unwrap();
        let target = StreamTarget::new(dst_path, SaveKind::ParaviewVtr).unwrap();
        let checks = std::cell::Cell::new(0usize);
        let _ = publish_stream_in(
            &intents_dir,
            &input,
            leaf,
            target,
            payload.len() as u64,
            &digest,
            || {
                let n = checks.get() + 1;
                checks.set(n);
                if mode == "after_chunk" && n == 3 {
                    std::process::exit(93);
                }
                Ok(())
            },
            |file, path| match mode.as_str() {
                "after_sync" => std::process::exit(93),
                "after_rename" => {
                    publish(file, path, false).unwrap();
                    std::process::exit(93);
                }
                _ => publish(file, path, false),
            },
        );
    }

    #[test]
    fn stream_crash_recovery_covers_write_sync_and_post_rename() {
        let root = Pinned::new(std::env::temp_dir())
            .unwrap()
            .absolute_name()
            .unwrap()
            .join(format!("tm1-stream-crash-{}", uuid().unwrap()));
        let src_dir = root.join("src");
        let dst_dir = root.join("dst");
        let intents_dir = root.join("intents");
        fs::create_dir_all(&src_dir).unwrap();
        fs::create_dir_all(&dst_dir).unwrap();
        fs::create_dir_all(&intents_dir).unwrap();
        let payload: Vec<u8> = (0..(512 << 10)).map(|i| (i % 251) as u8).collect();
        fs::write(src_dir.join("source.bin"), &payload).unwrap();
        // Unrelated user file with .tm1-*.tmp name must never be touched by wildcard scanning.
        let bystander = dst_dir.join(".tm1-00000000-0000-4000-8000-000000000000.tmp");
        fs::write(&bystander, b"keep-me").unwrap();
        let exe = std::env::current_exe().unwrap();
        for mode in ["after_chunk", "after_sync", "after_rename"] {
            let dst = dst_dir.join(format!("{mode}.vtr"));
            let status = std::process::Command::new(&exe)
                .args([
                    "--exact",
                    "save::paraview_tests::stream_crash_child",
                    "--nocapture",
                ])
                .env("TM1_TEST_STREAM_CRASH_MODE", mode)
                .env("TM1_TEST_STREAM_SRC_DIR", &src_dir)
                .env("TM1_TEST_STREAM_DST", &dst)
                .env("TM1_TEST_STREAM_INTENTS", &intents_dir)
                .status()
                .unwrap();
            assert_eq!(status.code(), Some(93), "{mode}");
            reclaim_stream_intents_in(&intents_dir);
            let remaining_intents: Vec<_> = fs::read_dir(&intents_dir)
                .unwrap()
                .flatten()
                .map(|e| e.file_name())
                .collect();
            assert!(
                remaining_intents.is_empty(),
                "{mode}: {remaining_intents:?}"
            );
            let tmp_files: Vec<_> = fs::read_dir(&dst_dir)
                .unwrap()
                .flatten()
                .map(|e| e.file_name().to_string_lossy().into_owned())
                .filter(|n| n.starts_with(".tm1-") && n.ends_with(".tmp"))
                .collect();
            assert_eq!(
                tmp_files,
                vec![".tm1-00000000-0000-4000-8000-000000000000.tmp"],
                "{mode}"
            );
            if mode == "after_rename" {
                assert_eq!(fs::read(&dst).unwrap(), payload);
            } else {
                assert!(!dst.exists(), "{mode} should not publish target");
            }
        }
        assert_eq!(fs::read(&bystander).unwrap(), b"keep-me");

        // Two-restart recovery 1: parent directory temporarily unavailable during restart #1.
        let missing_dst = dst_dir.join("missing_parent.vtr");
        let status = std::process::Command::new(&exe)
            .args([
                "--exact",
                "save::paraview_tests::stream_crash_child",
                "--nocapture",
            ])
            .env("TM1_TEST_STREAM_CRASH_MODE", "after_chunk")
            .env("TM1_TEST_STREAM_SRC_DIR", &src_dir)
            .env("TM1_TEST_STREAM_DST", &missing_dst)
            .env("TM1_TEST_STREAM_INTENTS", &intents_dir)
            .status()
            .unwrap();
        assert_eq!(status.code(), Some(93));
        let away = root.join("dst-away");
        fs::rename(&dst_dir, &away).unwrap();
        reclaim_stream_intents_in(&intents_dir);
        let kept_intents: Vec<_> = fs::read_dir(&intents_dir).unwrap().flatten().collect();
        assert_eq!(
            kept_intents.len(),
            1,
            "intent must be retained when parent path is unavailable"
        );
        fs::rename(&away, &dst_dir).unwrap();
        reclaim_stream_intents_in(&intents_dir);
        assert!(fs::read_dir(&intents_dir).unwrap().next().is_none());
        let tmp_files: Vec<_> = fs::read_dir(&dst_dir)
            .unwrap()
            .flatten()
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .filter(|n| n.starts_with(".tm1-") && n.ends_with(".tmp"))
            .collect();
        assert_eq!(
            tmp_files,
            vec![".tm1-00000000-0000-4000-8000-000000000000.tmp"]
        );
        assert!(!missing_dst.exists());

        // Two-restart recovery 2: read-only orphan triggers Win32 error 5 on restart #1.
        let ro_dst = dst_dir.join("readonly_orphan.vtr");
        let status = std::process::Command::new(&exe)
            .args([
                "--exact",
                "save::paraview_tests::stream_crash_child",
                "--nocapture",
            ])
            .env("TM1_TEST_STREAM_CRASH_MODE", "after_sync")
            .env("TM1_TEST_STREAM_SRC_DIR", &src_dir)
            .env("TM1_TEST_STREAM_DST", &ro_dst)
            .env("TM1_TEST_STREAM_INTENTS", &intents_dir)
            .status()
            .unwrap();
        assert_eq!(status.code(), Some(93));
        let orphan = fs::read_dir(&dst_dir)
            .unwrap()
            .flatten()
            .map(|e| e.path())
            .find(|p| {
                let n = p.file_name().unwrap().to_string_lossy();
                n.starts_with(".tm1-")
                    && n.ends_with(".tmp")
                    && n != ".tm1-00000000-0000-4000-8000-000000000000.tmp"
            })
            .unwrap();
        let mut perms = fs::metadata(&orphan).unwrap().permissions();
        perms.set_readonly(true);
        fs::set_permissions(&orphan, perms.clone()).unwrap();
        reclaim_stream_intents_in(&intents_dir);
        assert!(
            orphan.is_file(),
            "read-only orphan should remain after Win32 5"
        );
        assert_eq!(
            fs::read_dir(&intents_dir).unwrap().flatten().count(),
            1,
            "intent must be retained after failed disposition"
        );
        perms.set_readonly(false);
        fs::set_permissions(&orphan, perms).unwrap();
        reclaim_stream_intents_in(&intents_dir);
        assert!(!orphan.exists());
        assert!(fs::read_dir(&intents_dir).unwrap().next().is_none());
        assert!(!ro_dst.exists());
        assert_eq!(fs::read(&bystander).unwrap(), b"keep-me");

        fs::remove_dir_all(&root).unwrap();
    }
}
