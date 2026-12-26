//! Select and lock one local workspace before any WebView or Worker starts.
use crate::{
    block::{token, Pinned},
    engine::Reply,
};
use std::{
    ffi::{OsStr, OsString},
    fs::{self, File, OpenOptions},
    os::windows::{
        ffi::OsStringExt,
        fs::{MetadataExt, OpenOptionsExt},
        io::AsRawHandle,
    },
    path::{Component, Path, PathBuf},
    sync::OnceLock,
};
use windows_sys::{
    core::GUID,
    Win32::{
        Storage::FileSystem::*,
        UI::WindowsAndMessaging::{MessageBoxW, MB_ICONWARNING, MB_OK},
    },
};

#[link(name = "ole32")]
extern "system" {
    fn CoCreateGuid(id: *mut GUID) -> i32;
    fn CoTaskMemFree(ptr: *mut std::ffi::c_void);
}
#[link(name = "shell32")]
extern "system" {
    fn SHGetKnownFolderPath(
        id: *const GUID,
        flags: u32,
        token: *mut std::ffi::c_void,
        path: *mut *mut u16,
    ) -> i32;
}

pub fn uuid() -> Reply<String> {
    let mut g = GUID::from_u128(0);
    if unsafe { CoCreateGuid(&mut g) } != 0 {
        return Err("无法生成运行标识".into());
    }
    let tail = u64::from_be_bytes(g.data4);
    Ok(format!(
        "{:08x}-{:04x}-{:04x}-{:04x}-{:012x}",
        g.data1,
        g.data2,
        g.data3,
        tail >> 48,
        tail & 0xffffffffffff
    ))
}

const INVALID: &str = "工作区路径或测试标记无效，未启动工作台。";
const BUSY: &str = "TM1 已在使用此工作区。请返回已打开的窗口，或待其关闭后重试。";
const NONCE: &str = "TM1_DESKTOP_TEST_NONCE";
const MARKER: &str = ".tm1-lab";
fn production_root() -> Reply<PathBuf> {
    let id = GUID::from_u128(0xf1b32785_6fba_4fcf_9d55_7b8e7f157091);
    let mut buf = std::ptr::null_mut();
    // KF_FLAG_DONT_VERIFY asks for the name only. Do not create or open the production directory.
    unsafe {
        let hr = SHGetKnownFolderPath(&id, 0x4000, std::ptr::null_mut(), &mut buf);
        if hr < 0 || buf.is_null() {
            CoTaskMemFree(buf.cast());
            return Err("无法定位当前用户的本地数据目录".into());
        }
        let mut n = 0;
        while *buf.add(n) != 0 {
            n += 1
        }
        let dir = OsString::from_wide(std::slice::from_raw_parts(buf, n));
        CoTaskMemFree(buf.cast());
        Ok(PathBuf::from(dir).join("TM1-Next"))
    }
}
pub struct Paths {
    pub root: PathBuf,
    pub v1: PathBuf,
    pub mode: &'static str,
    pub id: String,
    pub check: bool,
    pub benchmark: bool,
    pub job: Option<PathBuf>,
}
struct WorkspaceGuard {
    paths: Paths,
    _lock: File,
    _pins: Vec<Pinned>,
}
// Keep the non-inheritable lock through application teardown, including forced Worker shutdown.
static WORKSPACE: OnceLock<WorkspaceGuard> = OnceLock::new();
pub fn paths() -> &'static Paths {
    #[cfg(test)]
    let guard = WORKSPACE.get_or_init(|| {
        let lab = Path::new(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .join("tmp/rust-labs/sandbox")
            .join(format!("Rust 单测 {}", uuid().unwrap()));
        fs::create_dir_all(&lab).unwrap();
        acquire(lab.join("data"), "test", Default::default()).unwrap()
    });
    #[cfg(not(test))]
    let guard = WORKSPACE.get().expect("workspace initialized");
    &guard.paths
}
#[derive(Default)]
struct Options {
    test: Option<PathBuf>,
    check: bool,
    benchmark: bool,
    scene: bool,
    job: Option<PathBuf>,
    dialog: bool,
}
fn options(args: impl Iterator<Item = OsString>) -> Reply<Options> {
    let mut opts = Options::default();
    let mut it = args;
    while let Some(arg) = it.next() {
        match arg.to_str().ok_or(INVALID)? {
            "--test-workspace" if opts.test.is_none() => {
                opts.test = Some(it.next().ok_or(INVALID)?.into())
            }
            "--self-check" if !opts.check => opts.check = true,
            "--benchmark" if !opts.benchmark => opts.benchmark = true,
            "--job" if opts.job.is_none() => opts.job = Some(it.next().ok_or(INVALID)?.into()),
            "--scene" | "--diamond" if !opts.scene => opts.scene = true,
            "--test-dialog" if !opts.dialog => opts.dialog = true,
            _ => return Err(INVALID.into()),
        }
    }
    if (opts.check && opts.benchmark)
        || ((opts.job.is_some() || opts.scene) && !opts.benchmark)
        || (opts.job.is_some() && opts.scene)
        || ((opts.check || opts.benchmark || opts.dialog) && opts.test.is_none())
    {
        return Err(INVALID.into());
    }
    Ok(opts)
}
fn local(path: &Path) -> Reply<()> {
    crate::save::local_path(path).map_err(|_| INVALID)?;
    for c in path.components() {
        if let Component::Normal(part) = c {
            let part = part.to_str().ok_or(INVALID)?;
            if part.ends_with([' ', '.']) || crate::save::device_name(part) {
                return Err(INVALID.into());
            }
        }
    }
    Ok(())
}
fn overlap(a: &Path, b: &Path) -> bool {
    let key = |p: &Path| PathBuf::from(p.to_string_lossy().replace('/', "\\").to_uppercase());
    let (a, b) = (key(a), key(b));
    a.starts_with(&b) || b.starts_with(&a)
}
fn checked_lab(app: &Path, data: &Path, production: &Path, nonce: &OsStr) -> Reply<Vec<Pinned>> {
    local(data)?;
    local(app)?;
    let lab = app.parent().ok_or(INVALID)?;
    if !matches!(
        app.file_name().and_then(OsStr::to_str),
        Some("app" | "app-2")
    ) || data != lab.join("data")
        || lab.parent().and_then(Path::file_name) != Some(OsStr::new("sandbox"))
        || overlap(lab, production)
        || !nonce.to_str().is_some_and(token)
    {
        return Err(INVALID.into());
    }
    let mut pins = pin_chain(lab)?;
    let parent = pins.last().ok_or(INVALID)?;
    if overlap(&parent.absolute_name()?, production) {
        return Err(INVALID.into());
    }
    let marker = parent.read(MARKER, 32)?;
    pins.push(Pinned::new(app.into())?);
    if marker != nonce.to_str().ok_or(INVALID)?.as_bytes() {
        return Err(INVALID.into());
    }
    Ok(pins)
}
pub fn pin_chain(path: &Path) -> Reply<Vec<Pinned>> {
    local(path)?;
    let mut pins = vec![];
    for dir in path
        .ancestors()
        .filter(|p| p.parent().is_some())
        .collect::<Vec<_>>()
        .into_iter()
        .rev()
    {
        pins.push(Pinned::new(dir.into())?);
    }
    Ok(pins)
}
pub(crate) fn directory(path: &Path) -> Reply<Pinned> {
    match fs::create_dir(path) {
        Ok(()) => (),
        Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => (),
        Err(e) => return Err(format!("无法创建工作区目录：{e}")),
    }
    Pinned::new(path.into())
}
fn acquire(root: PathBuf, mode: &'static str, opts: Options) -> Reply<WorkspaceGuard> {
    local(&root)?;
    let mut pins = pin_chain(root.parent().ok_or(INVALID)?)?;
    pins.push(directory(&root)?);
    let lock = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .share_mode(0)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT)
        .open(root.join("workspace.lock"))
        .map_err(|e| {
            if matches!(e.raw_os_error(), Some(32 | 33)) {
                BUSY.to_string()
            } else {
                format!("无法锁定工作区：{e}")
            }
        })?;
    let m = lock.metadata().map_err(|_| INVALID)?;
    let mut info = BY_HANDLE_FILE_INFORMATION::default();
    if !m.is_file()
        || m.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0
        || unsafe { GetFileInformationByHandle(lock.as_raw_handle(), &mut info) } == 0
        || info.nNumberOfLinks != 1
    {
        return Err(INVALID.into());
    }
    let v1 = root.join("v1");
    pins.push(directory(&v1)?);
    for name in ["webview", "runs", "exchange", "tmp", "studies"] {
        pins.push(directory(&v1.join(name))?)
    }
    let id = format!(
        "{:08x}{:08x}",
        info.dwVolumeSerialNumber, info.nFileIndexLow
    );
    Ok(WorkspaceGuard {
        paths: Paths {
            root,
            v1,
            mode,
            id,
            check: opts.check,
            benchmark: opts.benchmark,
            job: opts.job,
        },
        _lock: lock,
        _pins: pins,
    })
}
pub fn init() -> Reply<()> {
    let app = std::env::current_exe()
        .map_err(|_| INVALID)?
        .parent()
        .ok_or(INVALID)?
        .to_owned();
    let opts = options(std::env::args_os().skip(1))?;
    let nonce = std::env::var_os(NONCE);
    let marked = app.parent().is_some_and(|lab| {
        lab.parent()
            .and_then(Path::file_name)
            .is_some_and(|s| s.eq_ignore_ascii_case("sandbox"))
            || lab.join(MARKER).try_exists().unwrap_or(true)
    });
    let (root, mode, _lab) = match (&opts.test, nonce.as_deref()) {
        (Some(data), Some(n)) => (
            data.clone(),
            "test",
            checked_lab(&app, data, &production_root()?, n)?,
        ),
        (None, None) if !marked && !cfg!(debug_assertions) && !cfg!(test) => {
            (production_root()?, "user", Vec::new())
        }
        _ => return Err(INVALID.into()),
    };
    if let Some(job) = &opts.job {
        local(job)?;
        if mode != "test" || !job.starts_with(root.join("v1/runs")) {
            return Err(INVALID.into());
        }
    }
    let mut guard = acquire(root, mode, opts)?;
    if let Some(n) = nonce {
        guard.paths.id = n.to_str().ok_or(INVALID)?[..16].to_owned()
    }
    WORKSPACE.set(guard).map_err(|_| INVALID.into())
}
pub fn fail(message: &str) -> ! {
    // Silent refusal for unattended labs. Only the explicit dialog test exercises the interactive path.
    let no_args = std::env::args_os().len() == 1 && std::env::var_os(NONCE).is_none();
    if (no_args && message != INVALID && !cfg!(debug_assertions))
        || (message == BUSY && std::env::args_os().any(|a| a == "--test-dialog"))
    {
        let text: Vec<_> = message.encode_utf16().chain([0]).collect();
        unsafe {
            MessageBoxW(
                std::ptr::null_mut(),
                text.as_ptr(),
                windows_sys::w!("TM1 工作区"),
                MB_OK | MB_ICONWARNING,
            );
        }
    }
    std::process::exit(if message == BUSY { 3 } else { 2 })
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn lock_and_identity() {
        let root = paths().v1.join("tmp/锁 测试");
        let lock = root.join("workspace.lock");
        fs::create_dir(&root).unwrap();
        fs::write(&lock, b"test").unwrap();
        let held = acquire(root.clone(), "test", Options::default()).unwrap();
        assert_eq!(
            acquire(root.clone(), "test", Options::default())
                .err()
                .unwrap(),
            BUSY
        );
        let id = held.paths.id.clone();
        drop(held);
        assert_eq!(fs::read(&lock).unwrap(), b"test");
        assert_eq!(
            acquire(root, "test", Options::default()).unwrap().paths.id,
            id
        );
        assert_ne!(uuid().unwrap(), uuid().unwrap());
    }
    #[test]
    fn closed_by_default() {
        for args in [
            vec!["--benchmark"],
            vec!["--self-check"],
            vec!["--job", "x"],
            vec!["--test-workspace"],
            vec!["--test-dialog"],
            vec!["--test-workspace", "x", "--self-check", "--benchmark"],
        ] {
            assert!(options(args.into_iter().map(OsString::from)).is_err());
        }
        for bad in [
            r"\\server\share",
            r"\\?\E:\abc",
            r"E:\abc:ads",
            r"E:\aux.log",
            r"E:\abc\..\x",
            "relative",
        ] {
            assert!(local(Path::new(bad)).is_err());
        }
        let lab = paths().root.parent().unwrap();
        let app = lab.join("app");
        fs::create_dir(&app).unwrap();
        let nonce = uuid().unwrap().replace('-', "");
        let data = lab.join("data");
        let other = lab.with_file_name("other");
        assert!(checked_lab(&app, &data, &other, nonce.as_ref()).is_err());
        fs::write(lab.join(MARKER), &nonce).unwrap();
        checked_lab(&app, &data, &other, nonce.as_ref()).unwrap();
        for prod in [
            data.clone(),
            lab.to_owned(),
            data.join("nested"),
            lab.parent().unwrap().to_owned(),
        ] {
            assert!(checked_lab(&app, &data, &prod, nonce.as_ref()).is_err());
        }
    }
}
