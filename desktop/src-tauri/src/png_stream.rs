//! Validate the canvas zlib stream before Windows can conceal damaged rows.
//! Support the three DEFLATE block types (RFC 1951) and the RFC 1950 checksum.

struct Bits<'a> {
    data: &'a [u8],
    index: usize,
}
impl Bits<'_> {
    fn read(&mut self, n: usize) -> Option<usize> {
        let mut result = 0;
        for i in 0..n {
            let b = self.data.get(self.index / 8)?;
            result |= ((b >> (self.index % 8)) as usize & 1) << i;
            self.index += 1;
        }
        Some(result)
    }
}

struct Tree {
    counts: [usize; 16],
    symbols: Vec<usize>,
}
impl Tree {
    fn new(lengths: &[usize]) -> Option<Self> {
        let mut counts = [0; 16];
        for &n in lengths {
            if n > 0 {
                *counts.get_mut(n)? += 1;
            }
        }
        let mut space = 1usize;
        let mut symbols = Vec::with_capacity(lengths.len());
        for (n, &count) in counts.iter().enumerate().skip(1) {
            space = (2 * space).checked_sub(count)?;
            if count > 0 {
                symbols.extend((0..lengths.len()).filter(|&i| lengths[i] == n));
            }
        }
        if space != 0 && symbols.len() > counts[1].min(1) {
            return None;
        }
        Some(Self { counts, symbols })
    }
    fn next(&self, b: &mut Bits) -> Option<usize> {
        let (mut base, mut code) = (0, 0);
        for &count in &self.counts[1..] {
            code = code * 2 + b.read(1)?;
            if code < count {
                return self.symbols.get(base + code).copied();
            }
            base += count;
            code -= count;
        }
        None
    }
}

fn dynamic(b: &mut Bits) -> Option<(Tree, Tree)> {
    let (l, d, c) = (257 + b.read(5)?, 1 + b.read(5)?, 4 + b.read(4)?);
    if l > 286 || d > 30 {
        return None;
    }
    let mut lens = [0; 19];
    for &k in &[
        16, 17, 18, 0, 8, 7, 9, 6, 10, 5, 11, 4, 12, 3, 13, 2, 14, 1, 15,
    ][..c]
    {
        lens[k] = b.read(3)?;
    }
    let codes = Tree::new(&lens)?;
    let mut sizes = Vec::with_capacity(l + d);
    while sizes.len() < l + d {
        let (size, count) = match codes.next(b)? {
            16 => (*sizes.last()?, 3 + b.read(2)?),
            17 => (0, 3 + b.read(3)?),
            18 => (0, 11 + b.read(7)?),
            size => (size, 1),
        };
        if sizes.len() + count > l + d {
            return None;
        }
        sizes.resize(sizes.len() + count, size);
    }
    if sizes[256] == 0 {
        return None;
    }
    Some((Tree::new(&sizes[..l])?, Tree::new(&sizes[l..])?))
}

fn expand(
    b: &mut Bits,
    (lit, dist): &(Tree, Tree),
    out: &mut Vec<u8>,
    limit: usize,
    window: usize,
) -> Option<()> {
    loop {
        let s = lit.next(b)?;
        if s == 256 {
            return Some(());
        }
        if out.len() >= limit {
            return None;
        }
        if s < 256 {
            out.push(s as u8);
            continue;
        }
        let len = match s {
            257..=264 => s - 254,
            265..=284 => {
                let extra = (s - 265) / 4 + 1;
                3 + ((4 + (s - 265) % 4) << extra) + b.read(extra)?
            }
            285 => 258,
            _ => return None,
        };
        let idx = dist.next(b)?;
        let distance = match idx {
            0..=3 => idx + 1,
            4..=29 => {
                let extra = idx / 2 - 1;
                1 + ((2 + idx % 2) << extra) + b.read(extra)?
            }
            _ => return None,
        };
        if out.len() + len > limit || distance > out.len() || distance > window {
            return None;
        }
        for _ in 0..len {
            out.push(out[out.len() - distance]);
        }
    }
}

pub fn validate(data: &[u8], row: usize, height: usize) -> Option<()> {
    if data.len() < 8
        || data[0] & 15 != 8
        || data[0] > 0x78
        || data[1] & 32 != 0
        || u16::from_be_bytes([data[0], data[1]]) % 31 != 0
    {
        return None;
    }
    let window = 1 << (8 + (data[0] >> 4));
    let mut b = Bits {
        data: &data[2..data.len() - 4],
        index: 0,
    };
    let limit = row.checked_mul(height)?;
    let mut out = Vec::with_capacity(limit);
    let mut sizes = [8; 288];
    sizes[144..256].fill(9);
    sizes[256..280].fill(7);
    let fixed = (Tree::new(&sizes)?, Tree::new(&[5; 32])?);
    let mut blocks = 0;
    loop {
        blocks += 1;
        if blocks > 65536 {
            return None;
        }
        let last = b.read(1)?;
        match b.read(2)? {
            0 => {
                b.index = b.index.next_multiple_of(8);
                let len = b.read(16)?;
                if len + b.read(16)? != 65535 || out.len() + len > limit {
                    return None;
                }
                let start = b.index / 8;
                out.extend_from_slice(b.data.get(start..start + len)?);
                b.index += len * 8;
            }
            1 => expand(&mut b, &fixed, &mut out, limit, window)?,
            2 => {
                let trees = dynamic(&mut b)?;
                expand(&mut b, &trees, &mut out, limit, window)?;
            }
            _ => return None,
        }
        if last != 0 {
            break;
        }
    }
    if out.len() != limit
        || b.index.div_ceil(8) != b.data.len()
        || out.chunks_exact(row).any(|r| r[0] > 4)
    {
        return None;
    }
    let (mut low, mut high) = (1u32, 0u32);
    for byte in out {
        low = (low + byte as u32) % 65521;
        high = (high + low) % 65521;
    }
    ((high << 16 | low).to_be_bytes() == data[data.len() - 4..]).then_some(())
}

#[test]
fn bounded_streams() {
    let mut data = [120, 1, 1, 5, 0, 250, 255, 0, 0, 0, 0, 0, 0, 5, 0, 1];
    assert!(validate(&data, 5, 1).is_some());
    assert!(validate(&data, 1, 1).is_none());
    data[15] ^= 1;
    assert!(validate(&data, 5, 1).is_none());
    let mut data = [120, 156, 99, 96, 0, 2, 0, 0, 5, 0, 1];
    assert!(validate(&data, 5, 1).is_some());
    assert!(validate(&data, 1, 1).is_none());
    data[10] ^= 1;
    assert!(validate(&data, 5, 1).is_none());
    let mut data = [
        120, 218, 237, 193, 1, 1, 0, 0, 0, 130, 32, 255, 175, 110, 72, 64, 1, 0, 0, 0, 0, 0, 0, 0,
        0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 124, 24, 97, 168, 0, 1,
    ];
    assert!(validate(&data, 500, 50).is_some());
    assert!(validate(&data, 1, 1).is_none());
    data[45] ^= 1;
    assert!(validate(&data, 500, 50).is_none());
}
