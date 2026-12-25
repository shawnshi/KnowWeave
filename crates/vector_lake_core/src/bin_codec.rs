use std::fs;
use std::io::{BufWriter, Read, Write};
use std::path::Path;
use std::sync::atomic::{AtomicU64, Ordering};
use std::thread;
use std::time::Duration;

use pyo3::exceptions::PyOSError;
use pyo3::prelude::*;

const SNAPSHOT_MAGIC: &[u8; 4] = b"VLK3";
static TMP_NONCE: AtomicU64 = AtomicU64::new(0);

#[inline]
pub fn fnv1a_64(chunks: &[&[u8]]) -> u64 {
    let mut hash: u64 = 0xcbf29ce484222325;
    for chunk in chunks {
        for &byte in *chunk {
            hash ^= byte as u64;
            hash = hash.wrapping_mul(0x100000001b3);
        }
    }
    hash
}

#[inline]
pub fn fast_checksum_64(chunks: &[&[u8]]) -> u64 {
    const P0: u64 = 0x9E37_79B1_85EB_CA87;
    const P1: u64 = 0xC2B2_AE3D_27D4_EB4F;
    const P2: u64 = 0x1656_67B1_9E37_79F9;
    const P3: u64 = 0x85EB_CA77_C2B2_AE63;
    const P4: u64 = 0x27D4_EB2F_1656_67C5;

    let mut h0: u64 = 0xCBF2_9CE4_8422_2325 ^ P0;
    let mut h1: u64 = 0x9E37_79B9_7F4A_7C15 ^ P1;
    let mut h2: u64 = 0xD1B5_4A32_D192_ED03 ^ P2;
    let mut h3: u64 = 0x94D0_49BB_1331_11EB ^ P3;
    let mut total_len: u64 = 0;

    for &chunk in chunks {
        total_len = total_len.wrapping_add(chunk.len() as u64);
        let mut blocks = chunk.chunks_exact(32);
        for blk in &mut blocks {
            let w0 = u64::from_le_bytes(blk[0..8].try_into().unwrap());
            let w1 = u64::from_le_bytes(blk[8..16].try_into().unwrap());
            let w2 = u64::from_le_bytes(blk[16..24].try_into().unwrap());
            let w3 = u64::from_le_bytes(blk[24..32].try_into().unwrap());
            h0 = (h0 ^ w0).wrapping_mul(P0).rotate_left(27);
            h1 = (h1 ^ w1).wrapping_mul(P1).rotate_left(27);
            h2 = (h2 ^ w2).wrapping_mul(P2).rotate_left(27);
            h3 = (h3 ^ w3).wrapping_mul(P3).rotate_left(27);
        }
        let rem = blocks.remainder();
        let mut words = rem.chunks_exact(8);
        for wbytes in &mut words {
            let w = u64::from_le_bytes(wbytes.try_into().unwrap());
            h0 = (h0 ^ w).wrapping_mul(P4).rotate_left(31);
        }
        for &byte in words.remainder() {
            h1 = (h1 ^ byte as u64).wrapping_mul(0x100_0000_01B3).rotate_left(11);
        }
    }

    let mut hash = h0
        ^ h1.rotate_left(12)
        ^ h2.rotate_left(23)
        ^ h3.rotate_left(37)
        ^ total_len;
    hash ^= hash >> 30;
    hash = hash.wrapping_mul(0xBF58_476D_1CE4_E5B9);
    hash ^= hash >> 27;
    hash = hash.wrapping_mul(0x94D0_49BB_1331_11EB);
    hash ^ (hash >> 31)
}

pub struct BinWriter {
    buf: Vec<u8>,
}

impl BinWriter {
    pub fn with_capacity(cap: usize) -> Self {
        Self {
            buf: Vec::with_capacity(cap),
        }
    }

    pub fn into_vec(self) -> Vec<u8> {
        self.buf
    }

    #[inline]
    pub fn write_u8(&mut self, v: u8) {
        self.buf.push(v);
    }

    #[inline]
    pub fn write_bool(&mut self, v: bool) {
        self.buf.push(if v { 1 } else { 0 });
    }

    #[inline]
    pub fn write_u16(&mut self, v: u16) {
        self.buf.extend_from_slice(&v.to_le_bytes());
    }

    #[inline]
    pub fn write_u32(&mut self, v: u32) {
        self.buf.extend_from_slice(&v.to_le_bytes());
    }

    #[inline]
    pub fn write_u64(&mut self, v: u64) {
        self.buf.extend_from_slice(&v.to_le_bytes());
    }

    #[inline]
    pub fn write_i64(&mut self, v: i64) {
        self.buf.extend_from_slice(&v.to_le_bytes());
    }

    #[inline]
    pub fn write_f64(&mut self, v: f64) {
        self.buf.extend_from_slice(&v.to_bits().to_le_bytes());
    }

    #[inline]
    pub fn write_bytes(&mut self, v: &[u8]) {
        self.write_u32(v.len() as u32);
        self.buf.extend_from_slice(v);
    }

    #[inline]
    pub fn write_bytes_u64(&mut self, v: &[u8]) {
        self.buf.reserve(8 + v.len());
        self.write_u64(v.len() as u64);
        self.buf.extend_from_slice(v);
    }

    #[inline]
    pub fn write_str(&mut self, v: &str) {
        self.write_bytes(v.as_bytes());
    }

    #[inline]
    pub fn write_opt_str(&mut self, v: Option<&str>) {
        match v {
            Some(s) => {
                self.write_u8(1);
                self.write_str(s);
            }
            None => self.write_u8(0),
        }
    }

    pub fn write_vec_str(&mut self, items: &[String]) {
        self.write_u32(items.len() as u32);
        for item in items {
            self.write_str(item);
        }
    }

    pub fn write_vec_u8(&mut self, items: &[u8]) {
        self.write_bytes(items);
    }

    pub fn write_vec_u16(&mut self, items: &[u16]) {
        self.buf.reserve(4 + items.len() * std::mem::size_of::<u16>());
        self.write_u32(items.len() as u32);
        for &item in items {
            self.write_u16(item);
        }
    }

    pub fn write_vec_u32(&mut self, items: &[u32]) {
        self.buf.reserve(4 + items.len() * std::mem::size_of::<u32>());
        self.write_u32(items.len() as u32);
        for &item in items {
            self.write_u32(item);
        }
    }

    pub fn write_vec_i64(&mut self, items: &[i64]) {
        self.buf.reserve(4 + items.len() * std::mem::size_of::<i64>());
        self.write_u32(items.len() as u32);
        for &item in items {
            self.write_i64(item);
        }
    }

    pub fn write_vec_f64(&mut self, items: &[f64]) {
        self.buf.reserve(4 + items.len() * std::mem::size_of::<f64>());
        self.write_u32(items.len() as u32);
        for &item in items {
            self.write_f64(item);
        }
    }
}

pub struct BinReader<'a> {
    data: &'a [u8],
    pos: usize,
}

impl<'a> BinReader<'a> {
    pub fn new(data: &'a [u8]) -> Self {
        Self { data, pos: 0 }
    }

    #[inline]
    pub fn finished(&self) -> bool {
        self.pos == self.data.len()
    }

    #[inline]
    fn take(&mut self, n: usize) -> Option<&'a [u8]> {
        let end = self.pos.checked_add(n)?;
        if end > self.data.len() {
            return None;
        }
        let slice = &self.data[self.pos..end];
        self.pos = end;
        Some(slice)
    }

    #[inline]
    pub fn read_u8(&mut self) -> Option<u8> {
        self.take(1).map(|s| s[0])
    }

    #[inline]
    pub fn read_bool(&mut self) -> Option<bool> {
        match self.read_u8()? {
            0 => Some(false),
            1 => Some(true),
            _ => None,
        }
    }

    #[inline]
    pub fn read_u16(&mut self) -> Option<u16> {
        let b: [u8; 2] = self.take(2)?.try_into().ok()?;
        Some(u16::from_le_bytes(b))
    }

    #[inline]
    pub fn read_u32(&mut self) -> Option<u32> {
        let b: [u8; 4] = self.take(4)?.try_into().ok()?;
        Some(u32::from_le_bytes(b))
    }

    #[inline]
    pub fn read_u64(&mut self) -> Option<u64> {
        let b: [u8; 8] = self.take(8)?.try_into().ok()?;
        Some(u64::from_le_bytes(b))
    }

    #[inline]
    pub fn read_i64(&mut self) -> Option<i64> {
        let b: [u8; 8] = self.take(8)?.try_into().ok()?;
        Some(i64::from_le_bytes(b))
    }

    #[inline]
    pub fn read_f64(&mut self) -> Option<f64> {
        Some(f64::from_bits(self.read_u64()?))
    }

    #[inline]
    pub fn read_bytes(&mut self) -> Option<&'a [u8]> {
        let len = self.read_u32()? as usize;
        self.take(len)
    }

    #[inline]
    pub fn read_bytes_u64(&mut self) -> Option<&'a [u8]> {
        let len = usize::try_from(self.read_u64()?).ok()?;
        self.take(len)
    }

    #[inline]
    pub fn read_str(&mut self) -> Option<String> {
        let bytes = self.read_bytes()?;
        std::str::from_utf8(bytes).ok().map(|s| s.to_string())
    }

    #[inline]
    pub fn read_opt_str(&mut self) -> Option<Option<String>> {
        match self.read_u8()? {
            0 => Some(None),
            1 => Some(Some(self.read_str()?)),
            _ => None,
        }
    }

    pub fn read_vec_str(&mut self) -> Option<Vec<String>> {
        let count = self.read_u32()? as usize;
        if count > self.data.len() - self.pos {
            return None;
        }
        let mut out = Vec::with_capacity(count);
        for _ in 0..count {
            out.push(self.read_str()?);
        }
        Some(out)
    }

    pub fn read_vec_u8(&mut self) -> Option<Vec<u8>> {
        self.read_bytes().map(|b| b.to_vec())
    }

    pub fn read_vec_u16(&mut self) -> Option<Vec<u16>> {
        let count = self.read_u32()? as usize;
        let byte_len = count.checked_mul(2)?;
        let raw = self.take(byte_len)?;
        Some(
            raw.chunks_exact(2)
                .map(|c| u16::from_le_bytes(c.try_into().unwrap()))
                .collect(),
        )
    }

    pub fn read_vec_u32(&mut self) -> Option<Vec<u32>> {
        let count = self.read_u32()? as usize;
        let byte_len = count.checked_mul(4)?;
        let raw = self.take(byte_len)?;
        Some(
            raw.chunks_exact(4)
                .map(|c| u32::from_le_bytes(c.try_into().unwrap()))
                .collect(),
        )
    }

    pub fn read_vec_i64(&mut self) -> Option<Vec<i64>> {
        let count = self.read_u32()? as usize;
        let byte_len = count.checked_mul(8)?;
        let raw = self.take(byte_len)?;
        Some(
            raw.chunks_exact(8)
                .map(|c| i64::from_le_bytes(c.try_into().unwrap()))
                .collect(),
        )
    }

    pub fn read_vec_f64(&mut self) -> Option<Vec<f64>> {
        let count = self.read_u32()? as usize;
        let byte_len = count.checked_mul(8)?;
        let raw = self.take(byte_len)?;
        Some(
            raw.chunks_exact(8)
                .map(|c| f64::from_le_bytes(c.try_into().unwrap()))
                .collect(),
        )
    }
}

pub fn write_snapshot(path_str: &str, version: u32, stamp: &[u8], payload: &[u8]) -> PyResult<()> {
    let path = Path::new(path_str);
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent).map_err(|e| PyOSError::new_err(e.to_string()))?;
    }
    let nonce = TMP_NONCE.fetch_add(1, Ordering::Relaxed);
    let tmp_name = format!(
        ".{}.tmp.{}.{}",
        path.file_name().and_then(|s| s.to_str()).unwrap_or("snap"),
        std::process::id(),
        nonce,
    );
    let tmp_path = path.with_file_name(tmp_name);

    let ver_bytes = version.to_le_bytes();
    let stamp_len = (stamp.len() as u32).to_le_bytes();
    let payload_len = (payload.len() as u64).to_le_bytes();
    let checksum = fast_checksum_64(&[&ver_bytes, &stamp_len, stamp, &payload_len, payload]).to_le_bytes();

    {
        let file = fs::File::create(&tmp_path).map_err(|e| PyOSError::new_err(e.to_string()))?;
        let mut writer = BufWriter::with_capacity(256 * 1024, file);
        let res = writer
            .write_all(SNAPSHOT_MAGIC)
            .and_then(|_| writer.write_all(&ver_bytes))
            .and_then(|_| writer.write_all(&stamp_len))
            .and_then(|_| writer.write_all(stamp))
            .and_then(|_| writer.write_all(&payload_len))
            .and_then(|_| writer.write_all(payload))
            .and_then(|_| writer.write_all(&checksum))
            .and_then(|_| writer.flush())
            .and_then(|_| writer.get_ref().sync_all());
        if let Err(err) = res {
            let _ = fs::remove_file(&tmp_path);
            return Err(PyOSError::new_err(err.to_string()));
        }
    }

    for attempt in 0..5 {
        match fs::rename(&tmp_path, path) {
            Ok(()) => return Ok(()),
            Err(err) if attempt < 4 && err.kind() == std::io::ErrorKind::PermissionDenied => {
                thread::sleep(Duration::from_millis(20 * (attempt as u64 + 1)));
            }
            Err(err) => {
                let _ = fs::remove_file(&tmp_path);
                return Err(PyOSError::new_err(err.to_string()));
            }
        }
    }
    Ok(())
}

pub fn read_snapshot(path_str: &str, expected_version: u32, expected_stamp: &[u8]) -> Option<Vec<u8>> {
    let mut file = fs::File::open(path_str).ok()?;
    let file_len = usize::try_from(file.metadata().ok()?.len()).ok()?;
    if file_len < 4 + 4 + 4 + 8 + 8 {
        return None;
    }

    let mut hdr = [0u8; 12];
    file.read_exact(&mut hdr).ok()?;
    if &hdr[0..4] != SNAPSHOT_MAGIC {
        return None;
    }
    let ver_bytes: [u8; 4] = hdr[4..8].try_into().ok()?;
    if u32::from_le_bytes(ver_bytes) != expected_version {
        return None;
    }
    let stamp_len_bytes: [u8; 4] = hdr[8..12].try_into().ok()?;
    let stamp_len = u32::from_le_bytes(stamp_len_bytes) as usize;
    if stamp_len != expected_stamp.len() {
        return None;
    }
    let payload_hdr_pos = 12usize.checked_add(stamp_len)?;
    if payload_hdr_pos.checked_add(8 + 8)? > file_len {
        return None;
    }

    let mut stamp = vec![0u8; stamp_len];
    file.read_exact(&mut stamp).ok()?;
    if stamp.as_slice() != expected_stamp {
        return None;
    }

    let mut payload_len_bytes = [0u8; 8];
    file.read_exact(&mut payload_len_bytes).ok()?;
    let payload_len = usize::try_from(u64::from_le_bytes(payload_len_bytes)).ok()?;
    let payload_end = payload_hdr_pos.checked_add(8)?.checked_add(payload_len)?;
    if payload_end.checked_add(8)? != file_len {
        return None;
    }

    let mut payload = vec![0u8; payload_len];
    file.read_exact(&mut payload).ok()?;
    let mut sum_bytes = [0u8; 8];
    file.read_exact(&mut sum_bytes).ok()?;
    let stored_sum = u64::from_le_bytes(sum_bytes);
    let computed_sum = fast_checksum_64(&[
        &ver_bytes,
        &stamp_len_bytes,
        &stamp,
        &payload_len_bytes,
        &payload,
    ]);
    if stored_sum != computed_sum {
        return None;
    }
    Some(payload)
}

const SHA256_K: [u32; 64] = [
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
];

#[inline]
fn sha256_compress(h: &mut [u32; 8], w: &mut [u32; 64], block: &[u8]) {
    for (i, chunk) in block.chunks_exact(4).enumerate() {
        w[i] = u32::from_be_bytes([chunk[0], chunk[1], chunk[2], chunk[3]]);
    }
    for i in 16..64 {
        let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
        let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
        w[i] = w[i - 16].wrapping_add(s0).wrapping_add(w[i - 7]).wrapping_add(s1);
    }
    let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut hh] = *h;
    for i in 0..64 {
        let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
        let ch = (e & f) ^ ((!e) & g);
        let temp1 = hh.wrapping_add(s1).wrapping_add(ch).wrapping_add(SHA256_K[i]).wrapping_add(w[i]);
        let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
        let maj = (a & b) ^ (a & c) ^ (b & c);
        let temp2 = s0.wrapping_add(maj);
        hh = g;
        g = f;
        f = e;
        e = d.wrapping_add(temp1);
        d = c;
        c = b;
        b = a;
        a = temp1.wrapping_add(temp2);
    }
    h[0] = h[0].wrapping_add(a);
    h[1] = h[1].wrapping_add(b);
    h[2] = h[2].wrapping_add(c);
    h[3] = h[3].wrapping_add(d);
    h[4] = h[4].wrapping_add(e);
    h[5] = h[5].wrapping_add(f);
    h[6] = h[6].wrapping_add(g);
    h[7] = h[7].wrapping_add(hh);
}

pub fn sha256_digest(data: &[u8]) -> [u8; 32] {
    let mut h: [u32; 8] = [
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
        0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
    ];
    let mut w = [0u32; 64];
    let chunks = data.chunks_exact(64);
    let rem = chunks.remainder();
    for block in chunks {
        sha256_compress(&mut h, &mut w, block);
    }

    let bit_len = (data.len() as u64).wrapping_mul(8);
    let mut tail = [0u8; 128];
    let rem_len = rem.len();
    tail[..rem_len].copy_from_slice(rem);
    tail[rem_len] = 0x80;
    let total_tail = if rem_len < 56 { 64 } else { 128 };
    tail[total_tail - 8..total_tail].copy_from_slice(&bit_len.to_be_bytes());
    for block in tail[..total_tail].chunks_exact(64) {
        sha256_compress(&mut h, &mut w, block);
    }

    let mut out = [0u8; 32];
    for (i, word) in h.iter().enumerate() {
        out[i * 4..i * 4 + 4].copy_from_slice(&word.to_be_bytes());
    }
    out
}

pub fn sha256_hex_24(data: &[u8]) -> String {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let digest = sha256_digest(data);
    let mut out = String::with_capacity(24);
    for &byte in &digest[0..12] {
        out.push(HEX[(byte >> 4) as usize] as char);
        out.push(HEX[(byte & 0x0f) as usize] as char);
    }
    out
}

pub fn sha256_hex_64(data: &[u8]) -> String {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let digest = sha256_digest(data);
    let mut out = String::with_capacity(64);
    for &byte in &digest {
        out.push(HEX[(byte >> 4) as usize] as char);
        out.push(HEX[(byte & 0x0f) as usize] as char);
    }
    out
}
