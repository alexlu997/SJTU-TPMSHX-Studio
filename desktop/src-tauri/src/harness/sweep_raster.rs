//! Render the chart in a private top-down DIB. Encode it in an in-memory PNG stream.
use super::{Align, Shape, BAD};
use crate::engine::Reply;
use std::{
    ffi::c_void,
    ptr::{null, null_mut},
};
use windows_sys::Win32::{Foundation::RECT, Graphics::Gdi::*};

const WIDTH: i32 = 3200;
const HEIGHT: i32 = 1800;
type Ptr = *mut c_void;

struct Dc(HDC);
impl Drop for Dc {
    fn drop(&mut self) {
        unsafe {
            DeleteDC(self.0);
        }
    }
}
struct Selected(HDC, HGDIOBJ, HGDIOBJ);
impl Selected {
    unsafe fn new(dc: HDC, obj: HGDIOBJ) -> Reply<Self> {
        if obj.is_null() {
            return Err(BAD.into());
        }
        let prev = SelectObject(dc, obj);
        if prev.is_null() {
            DeleteObject(obj);
            return Err(BAD.into());
        }
        Ok(Self(dc, obj, prev))
    }
}
impl Drop for Selected {
    fn drop(&mut self) {
        unsafe {
            SelectObject(self.0, self.2);
            DeleteObject(self.1);
        }
    }
}

fn color(rgb: u32) -> u32 {
    rgb.swap_bytes() >> 8
}
unsafe fn draw(dc: HDC, shape: &Shape) -> Reply<()> {
    let ok = match *shape {
        Shape::Line(x, y, x2, y2, w, c) => {
            let _pen = Selected::new(dc, CreatePen(PS_SOLID, w * 2, color(c)))?;
            MoveToEx(dc, x * 2, y * 2, null_mut()) != 0 && LineTo(dc, x2 * 2, y2 * 2) != 0
        }
        Shape::Square(x, y, r, c) => {
            let _pen = Selected::new(dc, CreatePen(PS_SOLID, 8, color(c)))?;
            let _brush = Selected::new(dc, CreateSolidBrush(0xffffff))?;
            Rectangle(dc, (x - r) * 2, (y - r) * 2, (x + r) * 2, (y + r) * 2) != 0
        }
        Shape::Dot(x, y, r, c, solid) => {
            let _pen = Selected::new(dc, CreatePen(PS_SOLID, 6, color(c)))?;
            let _brush = Selected::new(
                dc,
                CreateSolidBrush(if solid { color(c) } else { 0xffffff }),
            )?;
            Ellipse(dc, (x - r) * 2, (y - r) * 2, (x + r) * 2, (y + r) * 2) != 0
        }
        Shape::Text(x, y, size, align, c, ref text) => {
            let font = CreateFontW(
                -size * 2,
                0,
                0,
                0,
                if size >= 30 { 600 } else { 400 },
                0,
                0,
                0,
                DEFAULT_CHARSET.into(),
                0,
                0,
                ANTIALIASED_QUALITY.into(),
                0,
                windows_sys::w!("Microsoft YaHei UI"),
            );
            let _font = Selected::new(dc, font)?;
            let (left, right, flags) = match align {
                Align::Left => (x * 2, WIDTH, DT_LEFT),
                Align::Center => (x * 2 - 300, x * 2 + 300, DT_CENTER),
                Align::Right => (0, x * 2, DT_RIGHT),
            };
            let mut rect = RECT {
                left,
                right,
                top: y * 2 - 80,
                bottom: y * 2 + 80,
            };
            let chars: Vec<_> = text.encode_utf16().collect();
            SetTextColor(dc, color(c)) != u32::MAX
                && DrawTextW(
                    dc,
                    chars.as_ptr(),
                    chars.len() as i32,
                    &mut rect,
                    flags | DT_VCENTER | DT_NOPREFIX | DT_SINGLELINE,
                ) != 0
        }
    };
    if !ok {
        return Err(BAD.into());
    }
    Ok(())
}

#[repr(C)]
struct Startup {
    version: u32,
    callback: Ptr,
    background: i32,
    codecs: i32,
}
#[link(name = "gdiplus")]
extern "system" {
    fn GdiplusStartup(token: *mut usize, input: *const Startup, output: Ptr) -> i32;
    fn GdiplusShutdown(token: usize);
    fn GdipCreateBitmapFromScan0(
        w: i32,
        h: i32,
        stride: i32,
        format: i32,
        data: *mut u8,
        image: *mut Ptr,
    ) -> i32;
    fn GdipSaveImageToStream(
        image: Ptr,
        stream: Ptr,
        codec: *const windows_sys::core::GUID,
        params: Ptr,
    ) -> i32;
    fn GdipDisposeImage(image: Ptr) -> i32;
}
#[link(name = "shlwapi")]
extern "system" {
    fn SHCreateMemStream(data: *const u8, size: u32) -> Ptr;
}

// IStream inherits IUnknown and ISequentialStream. The slots are Release, Read and Seek.
unsafe fn encode(data: *mut u8) -> Reply<Vec<u8>> {
    const RGB24: i32 = 0x21808;
    let png = windows_sys::core::GUID::from_u128(0x557cf406_1a04_11d3_9a73_0000f81ef32e);
    let mut token = 0;
    let start = Startup {
        version: 1,
        callback: null_mut(),
        background: 0,
        codecs: 1,
    };
    if GdiplusStartup(&mut token, &start, null_mut()) != 0 {
        return Err(BAD.into());
    }
    let stream = SHCreateMemStream(null(), 0);
    let mut bitmap = null_mut();
    let result = (|| -> Reply<Vec<u8>> {
        if stream.is_null()
            || GdipCreateBitmapFromScan0(WIDTH, HEIGHT, WIDTH * 3, RGB24, data, &mut bitmap) != 0
            || GdipSaveImageToStream(bitmap, stream, &png, null_mut()) != 0
        {
            return Err(BAD.into());
        }
        let vt = *(stream as *const *const Ptr);
        let seek: unsafe extern "system" fn(Ptr, i64, u32, *mut u64) -> i32 =
            std::mem::transmute(*vt.add(5));
        let read: unsafe extern "system" fn(Ptr, *mut u8, u32, *mut u32) -> i32 =
            std::mem::transmute(*vt.add(3));
        let mut len = 0;
        if seek(stream, 0, 2, &mut len) != 0
            || len == 0
            || len > 16 << 20
            || seek(stream, 0, 0, null_mut()) != 0
        {
            return Err(BAD.into());
        }
        let mut bytes = vec![0; len as usize];
        let mut n = 0;
        if read(stream, bytes.as_mut_ptr(), len as u32, &mut n) != 0 || n != len as u32 {
            return Err(BAD.into());
        }
        Ok(bytes)
    })();
    if !bitmap.is_null() {
        GdipDisposeImage(bitmap);
    }
    if !stream.is_null() {
        let vt = *(stream as *const *const Ptr);
        let release: unsafe extern "system" fn(Ptr) -> u32 = std::mem::transmute(*vt.add(2));
        release(stream);
    }
    GdiplusShutdown(token);
    result
}

pub(super) fn png(items: &[Shape]) -> Reply<Vec<u8>> {
    let mut info = BITMAPINFO::default();
    info.bmiHeader.biSize = std::mem::size_of::<BITMAPINFOHEADER>() as u32;
    info.bmiHeader.biWidth = WIDTH;
    info.bmiHeader.biHeight = -HEIGHT;
    info.bmiHeader.biPlanes = 1;
    info.bmiHeader.biBitCount = 24;
    // The width makes every row DWORD aligned. Keep both handles alive through encoding.
    let bytes = unsafe {
        let dc = Dc(CreateCompatibleDC(null_mut()));
        if dc.0.is_null() {
            return Err(BAD.into());
        }
        let mut pixels = null_mut();
        let bmp = CreateDIBSection(dc.0, &info, DIB_RGB_COLORS, &mut pixels, null_mut(), 0);
        let _surface = Selected::new(dc.0, bmp)?;
        if pixels.is_null() || SetBkMode(dc.0, TRANSPARENT as i32) == 0 {
            return Err(BAD.into());
        }
        pixels
            .cast::<u8>()
            .write_bytes(255, (WIDTH * HEIGHT * 3) as usize);
        for item in items {
            draw(dc.0, item)?
        }
        if GdiFlush() == 0 {
            return Err(BAD.into());
        }
        encode(pixels.cast())?
    };
    crate::result_export::png(&bytes)?;
    Ok(bytes)
}
