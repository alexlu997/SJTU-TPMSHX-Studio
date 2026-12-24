use super::{
    profile::{Config, Proxy},
    transport::{
        self, Abort, Endpoint, Pending, Transport, AUTO_PROXY_SESSIONS, NETWORK, SESSIONS, TIMEOUT,
    },
    vault::wipe,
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

use std::{
    ptr::null_mut,
    sync::mpsc::{channel, Receiver, RecvTimeoutError, Sender},
    time::Duration,
};
// Keep the POST body and the outstanding read allocation until HANDLE_CLOSING.
// Only the callback copies the completed read. Never alias a pending write.
enum Notice {
    Sent,
    Headers,
    Data(Vec<u8>),
    Error(u32),
}
struct Context {
    closed: Arc<AtomicBool>,
    tx: Sender<Notice>,
    body: Vec<u8>,
    buffer: std::cell::UnsafeCell<[u8; 16384]>,
}
unsafe extern "system" fn notify(
    _: *mut c_void,
    ctx: usize,
    status: u32,
    info: *mut c_void,
    len: u32,
) {
    if ctx == 0 {
        return;
    }
    let p = ctx as *const Context;
    if status == WINHTTP_CALLBACK_STATUS_HANDLE_CLOSING {
        let ctx = Arc::from_raw(p);
        ctx.closed.store(true, Ordering::Release);
        return;
    }
    let msg = match status {
        WINHTTP_CALLBACK_STATUS_SENDREQUEST_COMPLETE => Notice::Sent,
        WINHTTP_CALLBACK_STATUS_HEADERS_AVAILABLE => Notice::Headers,
        WINHTTP_CALLBACK_STATUS_READ_COMPLETE if len == 0 => Notice::Data(Vec::new()),
        WINHTTP_CALLBACK_STATUS_READ_COMPLETE if len <= 16384 && !info.is_null() => {
            Notice::Data(std::slice::from_raw_parts(info.cast::<u8>(), len as usize).to_vec())
        }
        WINHTTP_CALLBACK_STATUS_REQUEST_ERROR
            if !info.is_null() && len as usize >= size_of::<WINHTTP_ASYNC_RESULT>() =>
        {
            Notice::Error((*info.cast::<WINHTTP_ASYNC_RESULT>()).dwError)
        }
        _ => return,
    };
    let _ = (*p).tx.send(msg);
}
struct Handles {
    request: Pending<Handle>,
    _connection: Handle,
    _session: Handle,
    ctx: Arc<Context>,
    rx: Receiver<Notice>,
}
impl Handles {
    fn wait(&self, cancel: &Abort) -> Reply<Notice> {
        loop {
            cancel.check()?;
            match self.rx.recv_timeout(Duration::from_millis(20)) {
                Ok(Notice::Error(e)) => {
                    return Err(if e == ERROR_WINHTTP_TIMEOUT {
                        TIMEOUT
                    } else {
                        NETWORK
                    }
                    .into())
                }
                Ok(n) => {
                    cancel.check()?;
                    return Ok(n);
                }
                Err(RecvTimeoutError::Timeout) => continue,
                Err(_) => return Err(NETWORK.into()),
            }
        }
    }
}
pub struct WinHttp;
impl WinHttp {
    fn prepare(&self, config: Config, endpoint: &Endpoint, body: Vec<u8>) -> Reply<Handles> {
        let config = config.normalize()?;
        let url = tauri::Url::parse(&config.base).map_err(|_| FAIL)?;
        let wstr = |v: &str| v.encode_utf16().chain([0]).collect::<Vec<_>>();
        let host = wstr(url.domain().ok_or(FAIL)?);
        let path = wstr(&format!(
            "{}{}",
            url.path().trim_end_matches('/'),
            endpoint.path()
        ));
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
            WinHttpOpen(w!("TM1"), access, addr, null(), WINHTTP_FLAG_ASYNC)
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
                if matches!(endpoint, Endpoint::Models) {
                    w!("GET")
                } else {
                    w!("POST")
                },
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

        let (tx, rx) = channel();
        let ctx = Arc::new(Context {
            closed: Arc::new(AtomicBool::new(false)),
            tx,
            body,
            buffer: std::cell::UnsafeCell::new([0; 16384]),
        });
        let context = Arc::into_raw(ctx.clone());
        if let Err(e) = request.set(WINHTTP_OPTION_CONTEXT_VALUE, context as usize) {
            unsafe { drop(Arc::from_raw(context)) };
            return Err(e);
        }
        let mask = WINHTTP_CALLBACK_STATUS_HANDLE_CLOSING
            | WINHTTP_CALLBACK_STATUS_REQUEST_ERROR
            | WINHTTP_CALLBACK_STATUS_SENDREQUEST_COMPLETE
            | WINHTTP_CALLBACK_STATUS_READ_COMPLETE
            | WINHTTP_CALLBACK_STATUS_HEADERS_AVAILABLE;
        let prev = unsafe { WinHttpSetStatusCallback(request.0, Some(notify), mask, 0) };
        if prev.is_some_and(|cb| cb as usize == usize::MAX) {
            unsafe { drop(Arc::from_raw(context)) };
            return Err(FAIL.into());
        }
        Ok(Handles {
            request: Pending::new(request),
            _connection: connection,
            _session: session,
            ctx,
            rx,
        })
    }
}
impl Transport for WinHttp {
    fn stream(
        &self,
        req: transport::Request<'_>,
        on_data: &mut dyn FnMut(&[u8]) -> Reply<()>,
    ) -> Reply<()> {
        req.abort.check()?;
        if req.body.len() > 1 << 20 || !req.key.bytes().iter().all(u8::is_ascii_graphic) {
            return Err("请检查密钥字符或缩短对话".into());
        }
        let r = self.prepare(req.config, &req.endpoint, req.body)?;
        let handle = r.request.get()?.0;
        let mut header = Vec::<u16>::with_capacity(256 + req.key.bytes().len());
        if !matches!(req.endpoint, Endpoint::Models) {
            header.extend("Content-Type: application/json\r\n".encode_utf16());
        }
        header.extend("Authorization: Bearer ".encode_utf16());
        header.extend(req.key.bytes().iter().map(|b| *b as u16));
        header.extend(
            if matches!(req.endpoint, Endpoint::Models) {
                "\r\nAccept: application/json\r\n"
            } else {
                "\r\nAccept: text/event-stream\r\n"
            }
            .encode_utf16(),
        );
        let len = r.ctx.body.len() as u32;
        let data = if len == 0 {
            null()
        } else {
            r.ctx.body.as_ptr().cast()
        };
        req.abort.check().inspect_err(|_| wipe(&mut header))?;
        let sent = unsafe {
            WinHttpSendRequest(
                handle,
                header.as_ptr(),
                header.len() as u32,
                data,
                len,
                len,
                Arc::as_ptr(&r.ctx) as usize,
            )
        };
        wipe(&mut header);
        if sent == 0
            || !matches!(r.wait(req.abort)?, Notice::Sent)
            || unsafe { WinHttpReceiveResponse(handle, null_mut()) } == 0
            || !matches!(r.wait(req.abort)?, Notice::Headers)
        {
            return Err(NETWORK.into());
        }
        let mut code = 0u32;
        let mut size = 4;
        if unsafe {
            WinHttpQueryHeaders(
                handle,
                WINHTTP_QUERY_STATUS_CODE | WINHTTP_QUERY_FLAG_NUMBER,
                null(),
                (&mut code as *mut u32).cast(),
                &mut size,
                null_mut(),
            )
        } == 0
        {
            return Err(NETWORK.into());
        }
        transport::status(code)?;
        loop {
            req.abort.check()?;
            if unsafe { WinHttpReadData(handle, r.ctx.buffer.get().cast(), 16384, null_mut()) } == 0
            {
                return Err(NETWORK.into());
            }
            let Notice::Data(data) = r.wait(req.abort)? else {
                return Err(NETWORK.into());
            };
            if data.is_empty() {
                return Ok(());
            }
            on_data(&data)?;
        }
    }
}
#[cfg(test)]
#[test]
fn close_before_send() {
    for i in 0..12 {
        let mut c = super::profile::mock("https://unused.invalid/v1");
        c.proxy = Proxy::Direct;
        let mut r = WinHttp.prepare(c, &Endpoint::Chat, vec![]).unwrap();
        let flag = r.ctx.closed.clone();
        let abort = Abort::new();
        abort.cancel();
        r.ctx.tx.send(Notice::Data(vec![1])).unwrap();
        assert!(matches!(r.wait(&abort),Err(e) if e==transport::CANCEL));
        if i % 2 == 0 {
            r.request.cancel();
            r.request.cancel()
        }
        drop(r);
        let end = std::time::Instant::now() + Duration::from_secs(2);
        while !flag.load(Ordering::Acquire) || Arc::strong_count(&flag) != 1 {
            assert!(std::time::Instant::now() < end);
            std::thread::sleep(Duration::from_millis(5));
        }
    }
}
