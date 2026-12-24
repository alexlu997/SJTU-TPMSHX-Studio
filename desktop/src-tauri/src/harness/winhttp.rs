//! No HTTP requests are sent in 3A. Do not initialize WinHTTP on startup.
#![allow(dead_code)]
use super::{
    profile::{Config, Proxy},
    transport::{Pending, Transport, AUTO_PROXY_SESSIONS, SESSIONS},
};
use crate::engine::Reply;
use std::{
    ffi::c_void,
    ptr::null,
    sync::{atomic::AtomicBool, atomic::Ordering, Arc},
};
use windows_sys::{w, Win32::Networking::WinHttp::*};
const FAIL: &str = "无法初始化安全 HTTPS 会话";
struct Handle(*mut c_void);
impl Handle {
    fn new(h: *mut c_void) -> Reply<Self> {
        if h.is_null() {
            Err(FAIL.into())
        } else {
            Ok(Self(h))
        }
    }
    fn set<T>(&self, option: u32, value: T) -> Reply<()> {
        if unsafe {
            WinHttpSetOption(
                self.0,
                option,
                (&value as *const T).cast(),
                size_of::<T>() as u32,
            )
        } == 0
        {
            return Err(FAIL.into());
        }
        Ok(())
    }
}
impl Drop for Handle {
    fn drop(&mut self) {
        unsafe {
            WinHttpCloseHandle(self.0);
        }
    }
}

// WinHTTP issues HANDLE_CLOSING once, after the last request notification.
// No other notification dereferences this context.
unsafe extern "system" fn closing(_: *mut c_void, ctx: usize, status: u32, _: *mut c_void, _: u32) {
    if status == WINHTTP_CALLBACK_STATUS_HANDLE_CLOSING && ctx != 0 {
        let flag = Arc::from_raw(ctx as *const AtomicBool);
        flag.store(true, Ordering::Release);
    }
}
pub struct Request {
    request: Pending<Handle>,
    connection: Handle,
    session: Handle,
    closed: Arc<AtomicBool>,
}
impl Request {
    pub fn cancel(&mut self) {
        self.request.cancel()
    }
}
pub struct WinHttp;
impl Transport for WinHttp {
    type Request = Request;
    fn prepare(&self, config: Config) -> Reply<Request> {
        let config = config.normalize()?;
        let url = tauri::Url::parse(&config.base).map_err(|_| FAIL)?;
        let wstr = |v: &str| v.encode_utf16().chain([0]).collect::<Vec<_>>();
        let host = wstr(url.domain().ok_or(FAIL)?);
        let path = wstr(url.path());
        let proxy = wstr(&config.proxy_address);
        let (access, addr) = match config.proxy {
            Proxy::SystemAuto => {
                AUTO_PROXY_SESSIONS.fetch_add(1, Ordering::Relaxed);
                (WINHTTP_ACCESS_TYPE_AUTOMATIC_PROXY, null())
            }
            Proxy::ExplicitHttps => (WINHTTP_ACCESS_TYPE_NAMED_PROXY, proxy.as_ptr()),
            Proxy::Direct => (WINHTTP_ACCESS_TYPE_NO_PROXY, null()),
        };
        SESSIONS.fetch_add(1, Ordering::Relaxed);
        // Keep the default Schannel trust, date and hostname checks.
        let session = Handle::new(unsafe {
            WinHttpOpen(w!("TM1/3A"), access, addr, null(), WINHTTP_FLAG_ASYNC)
        })?;
        if unsafe { WinHttpSetTimeouts(session.0, 10000, 15000, 30000, 60000) } == 0 {
            return Err(FAIL.into());
        }
        let connection = Handle::new(unsafe {
            WinHttpConnect(
                session.0,
                host.as_ptr(),
                url.port_or_known_default().ok_or(FAIL)?,
                0,
            )
        })?;
        let request = Handle::new(unsafe {
            WinHttpOpenRequest(
                connection.0,
                w!("POST"),
                path.as_ptr(),
                null(),
                null(),
                null(),
                WINHTTP_FLAG_SECURE,
            )
        })?;
        request.set(
            WINHTTP_OPTION_REDIRECT_POLICY,
            WINHTTP_OPTION_REDIRECT_POLICY_NEVER,
        )?;
        request.set(
            WINHTTP_OPTION_DISABLE_FEATURE,
            WINHTTP_DISABLE_REDIRECTS | WINHTTP_DISABLE_COOKIES,
        )?;
        request.set(
            WINHTTP_OPTION_AUTOLOGON_POLICY,
            WINHTTP_AUTOLOGON_SECURITY_LEVEL_HIGH,
        )?;
        let closed = Arc::new(AtomicBool::new(false));
        let context = Arc::into_raw(closed.clone());
        if let Err(error) = request.set(WINHTTP_OPTION_CONTEXT_VALUE, context as usize) {
            unsafe { drop(Arc::from_raw(context)) }
            return Err(error);
        }
        let prior = unsafe {
            WinHttpSetStatusCallback(
                request.0,
                Some(closing),
                WINHTTP_CALLBACK_STATUS_HANDLE_CLOSING,
                0,
            )
        };
        // A new handle has no old callback. An invalid callback value indicates failure.
        if prior.is_some_and(|cb| cb as usize == usize::MAX) {
            unsafe { drop(Arc::from_raw(context)) }
            return Err(FAIL.into());
        }
        Ok(Request {
            request: Pending::new(request),
            connection,
            session,
            closed,
        })
    }
}

#[cfg(test)]
#[test]
fn close_before_send() {
    for i in 0..12 {
        let mut c = super::profile::mock("https://unused.invalid/v1");
        c.proxy = Proxy::Direct;
        let mut r = WinHttp.prepare(c).unwrap();
        let flag = r.closed.clone();
        if i % 2 == 0 {
            r.cancel();
            r.cancel();
        }
        drop(r);
        let end = std::time::Instant::now() + std::time::Duration::from_secs(2);
        while !flag.load(Ordering::Acquire) || Arc::strong_count(&flag) != 1 {
            assert!(std::time::Instant::now() < end);
            std::thread::sleep(std::time::Duration::from_millis(5));
        }
    }
}
