use super::transport::{INVALID, LIMIT};
use crate::engine::Reply;
use serde_json::Value;

const FRAME: usize = 256 * 1024;
const BODY: usize = 4 * 1024 * 1024;
#[derive(Default)]
pub struct Stream {
    total: usize,
    line: Vec<u8>,
    data: Vec<u8>,
    name: String,
    first_line_done: bool,
    skip_lf: bool,
    done: bool,
}
pub enum Frame {
    Json(String, Value),
    Done,
}
pub fn object(bytes: &[u8]) -> Reply<Value> {
    crate::case_file::decode(bytes).map_err(|_| INVALID.into())
}
impl Stream {
    pub fn push(&mut self, bytes: &[u8], mut sink: impl FnMut(Frame) -> Reply<()>) -> Reply<()> {
        self.total = self.total.saturating_add(bytes.len());
        if self.total > BODY {
            return Err(LIMIT.into());
        }
        for &b in bytes {
            let skip = std::mem::replace(&mut self.skip_lf, b == b'\r');
            if b == b'\n' && skip {
                continue;
            }
            if !matches!(b, b'\n' | b'\r') {
                if self.line.len() + self.data.len() >= FRAME {
                    return Err(LIMIT.into());
                }
                self.line.push(b);
                continue;
            }
            let mut line = std::str::from_utf8(&self.line).map_err(|_| INVALID)?;
            if !self.first_line_done {
                line = line.trim_start_matches('\u{feff}');
                self.first_line_done = true
            }
            if line.is_empty() {
                if !self.data.is_empty() {
                    self.data.pop();
                    if self.data.iter().all(u8::is_ascii_whitespace) && self.name.is_empty() {
                        self.data.clear();
                        continue;
                    }
                    if self.done {
                        return Err(INVALID.into());
                    }
                    if self.data == b"[DONE]" {
                        self.done = true;
                        sink(Frame::Done)?;
                    } else {
                        sink(Frame::Json(
                            std::mem::take(&mut self.name),
                            object(&self.data)?,
                        ))?;
                    }
                    self.data.clear();
                }
                self.name.clear()
            } else {
                let (field, value) = line.split_once(':').unwrap_or((line, ""));
                let value = value.strip_prefix(' ').unwrap_or(value);
                match field {
                    "data" => {
                        self.data.extend(value.as_bytes());
                        self.data.push(b'\n')
                    }
                    "event" => self.name = value.to_string(),
                    "id" | "retry" | "" => {}
                    _ => return Err(INVALID.into()),
                }
            }
            self.line.clear()
        }
        Ok(())
    }
    pub fn end(self) -> Reply<()> {
        if self.line.is_empty() && self.data.is_empty() && self.name.is_empty() {
            Ok(())
        } else {
            Err(INVALID.into())
        }
    }
}
#[cfg(test)]
#[test]
fn chunking() {
    let s = "\u{feff}: 心跳\r\n\r\ndata: \r\n\r\ndata: {\"a\":\r\ndata: \"测试\"}\r\n\r\ndata: [DONE]\n\n";
    for mut seed in 0..32u32 {
        let mut state = Stream::default();
        let mut rest = s.as_bytes();
        let mut count = 0;
        while !rest.is_empty() {
            let n = (1 + seed as usize % 31).min(rest.len());
            seed = seed.wrapping_mul(1664525);
            state
                .push(&rest[..n], |v| {
                    count += 1;
                    match v {
                        Frame::Json(_, v) => assert_eq!(v["a"], "测试"),
                        Frame::Done => assert_eq!(count, 2),
                    };
                    Ok(())
                })
                .unwrap();
            rest = &rest[n..];
        }
        state.end().unwrap();
        assert_eq!(count, 2)
    }
    for bad in [
        b"data: {\"k\":1,\"\\u006b\":2}\n\n".as_slice(),
        b"data: {}\n",
        b"data: \xff\n\n",
        b"data: [DONE]\n\ndata: {}\n\n",
        &vec![b'a'; FRAME + 1],
        &vec![0; BODY + 1],
    ] {
        let mut p = Stream::default();
        assert!(p.push(bad, |_| Ok(())).and_then(|_| p.end()).is_err())
    }
}
