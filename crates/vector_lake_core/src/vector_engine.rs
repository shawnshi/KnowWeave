//! Compact SQ8 + 1-bit Binary POPCNT vector engine for large single-node corpora.
//!
//! Layout per vector of dimension ``D`` (e.g. ``3072``):
//! - Binary signature: ``(D + 63) / 64`` ``u64`` words (384 B at D=3072) for SIMD/POPCNT prefiltering.
//! - Affine SQ8 codes: ``min_val: f32``, ``scale: f32``, ``u8[D]`` (3,080 B at D=3072 — 4x smaller than f32).
//! - Flat metadata columns for pre-filter scope gating before the Hamming shortlist.

use std::cmp::Ordering;
use std::collections::HashMap;
use std::sync::Arc;

use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use rayon::prelude::*;

use crate::bin_codec::{read_snapshot, write_snapshot, BinReader, BinWriter};

const VECTOR_SNAP_VERSION: u32 = 1;

#[inline]
fn quantize_binary_into(vec_f32: &[f32], out_words: &mut [u64]) {
    for w in out_words.iter_mut() {
        *w = 0;
    }
    for (i, &v) in vec_f32.iter().enumerate() {
        if v >= 0.0 {
            out_words[i >> 6] |= 1u64 << (i & 63);
        }
    }
}

#[inline]
fn quantize_sq8(vec_f32: &[f32], out_codes: &mut [u8]) -> (f32, f32) {
    let mut min_val = f32::INFINITY;
    let mut max_val = f32::NEG_INFINITY;
    for &v in vec_f32 {
        if v < min_val {
            min_val = v;
        }
        if v > max_val {
            max_val = v;
        }
    }
    let span = max_val - min_val;
    let scale = if span > 0.0 && span.is_finite() {
        span / 255.0
    } else {
        0.0
    };
    if scale == 0.0 {
        for c in out_codes.iter_mut() {
            *c = 0;
        }
    } else {
        let inv_scale = 1.0 / scale;
        for (c, &v) in out_codes.iter_mut().zip(vec_f32.iter()) {
            *c = ((v - min_val) * inv_scale).round().clamp(0.0, 255.0) as u8;
        }
    }
    (min_val, scale)
}

#[inline]
fn hamming_distance(a: &[u64], b: &[u64]) -> u32 {
    let mut dist = 0u32;
    for (&x, &y) in a.iter().zip(b.iter()) {
        dist += (x ^ y).count_ones();
    }
    dist
}

#[inline]
fn sq8_l2_sq(query: &[f32], codes: &[u8], min_val: f32, scale: f32) -> f64 {
    let mut acc = 0.0f64;
    for (&q, &c) in query.iter().zip(codes.iter()) {
        let recon = min_val + scale * (c as f32);
        let diff = (q - recon) as f64;
        acc += diff * diff;
    }
    acc
}

fn parse_f32_slice(raw: &[u8], dim: usize) -> PyResult<Vec<f32>> {
    let expected = dim
        .checked_mul(4)
        .ok_or_else(|| PyValueError::new_err("Vector dimension overflow"))?;
    if raw.len() != expected {
        return Err(PyValueError::new_err(format!(
            "Vector byte length mismatch: expected {}, got {}",
            expected,
            raw.len()
        )));
    }
    let mut out = Vec::with_capacity(dim);
    for chunk in raw.chunks_exact(4) {
        let v = f32::from_le_bytes([chunk[0], chunk[1], chunk[2], chunk[3]]);
        if !v.is_finite() {
            return Err(PyValueError::new_err("Vector contains non-finite value"));
        }
        out.push(v);
    }
    Ok(out)
}

struct CompactVectorData {
    dim: usize,
    words_per_vec: usize,
    count: usize,

    key_bytes: Vec<u8>,
    key_offsets: Vec<u32>,

    domain_names: Vec<String>,
    domain_lookup: HashMap<String, u16>,
    domain_id: Vec<u16>,

    cluster_names: Vec<String>,
    cluster_lookup: HashMap<String, u16>,
    cluster_id: Vec<u16>,

    is_historical: Vec<u8>,

    bits_data: Vec<u64>,
    sq8_codes: Vec<u8>,
    sq8_mins: Vec<f32>,
    sq8_scales: Vec<f32>,

    byte_size: usize,
}

impl CompactVectorData {
    #[inline]
    fn key_str(&self, idx: usize) -> &str {
        let s = self.key_offsets[idx] as usize;
        let e = self.key_offsets[idx + 1] as usize;
        std::str::from_utf8(&self.key_bytes[s..e]).unwrap_or("")
    }

    #[inline]
    fn in_scope(
        &self,
        idx: usize,
        domain_mask: Option<&[bool]>,
        cluster_id: Option<u16>,
        include_history: bool,
    ) -> bool {
        if !include_history && self.is_historical[idx] != 0 {
            return false;
        }
        if let Some(mask) = domain_mask {
            let did = self.domain_id[idx] as usize;
            if did >= mask.len() || !mask[did] {
                return false;
            }
        }
        if let Some(cid) = cluster_id {
            if self.cluster_id[idx] != cid {
                return false;
            }
        }
        true
    }

    fn compute_resident_bytes(&self) -> usize {
        std::mem::size_of::<Self>()
            + self.key_bytes.capacity()
            + self.key_offsets.capacity() * std::mem::size_of::<u32>()
            + self.domain_id.capacity() * std::mem::size_of::<u16>()
            + self.cluster_id.capacity() * std::mem::size_of::<u16>()
            + self.is_historical.capacity()
            + self.bits_data.capacity() * std::mem::size_of::<u64>()
            + self.sq8_codes.capacity()
            + self.sq8_mins.capacity() * std::mem::size_of::<f32>()
            + self.sq8_scales.capacity() * std::mem::size_of::<f32>()
    }

    fn encode(&self) -> Vec<u8> {
        let mut w = BinWriter::with_capacity(self.byte_size + 4096);
        w.write_u64(self.dim as u64);
        w.write_u64(self.words_per_vec as u64);
        w.write_u64(self.count as u64);
        w.write_bytes_u64(&self.key_bytes);
        w.write_vec_u32(&self.key_offsets);
        w.write_vec_str(&self.domain_names);
        w.write_vec_u16(&self.domain_id);
        w.write_vec_str(&self.cluster_names);
        w.write_vec_u16(&self.cluster_id);
        w.write_bytes_u64(&self.is_historical);

        let mut bits_raw = Vec::with_capacity(self.bits_data.len() * 8);
        for &word in &self.bits_data {
            bits_raw.extend_from_slice(&word.to_le_bytes());
        }
        w.write_bytes_u64(&bits_raw);
        w.write_bytes_u64(&self.sq8_codes);

        let mut mins_raw = Vec::with_capacity(self.sq8_mins.len() * 4);
        for &v in &self.sq8_mins {
            mins_raw.extend_from_slice(&v.to_le_bytes());
        }
        w.write_bytes_u64(&mins_raw);

        let mut scales_raw = Vec::with_capacity(self.sq8_scales.len() * 4);
        for &v in &self.sq8_scales {
            scales_raw.extend_from_slice(&v.to_le_bytes());
        }
        w.write_bytes_u64(&scales_raw);
        w.into_vec()
    }

    fn decode(raw: &[u8]) -> Option<Self> {
        let mut r = BinReader::new(raw);
        let dim = usize::try_from(r.read_u64()?).ok()?;
        let words_per_vec = usize::try_from(r.read_u64()?).ok()?;
        let count = usize::try_from(r.read_u64()?).ok()?;
        if dim == 0 || words_per_vec != dim.div_ceil(64) {
            return None;
        }
        let key_bytes = r.read_bytes_u64()?.to_vec();
        let key_offsets = r.read_vec_u32()?;
        let domain_names = r.read_vec_str()?;
        let domain_id = r.read_vec_u16()?;
        let cluster_names = r.read_vec_str()?;
        let cluster_id = r.read_vec_u16()?;
        let is_historical = r.read_bytes_u64()?.to_vec();
        let bits_raw = r.read_bytes_u64()?;
        let sq8_codes = r.read_bytes_u64()?.to_vec();
        let mins_raw = r.read_bytes_u64()?;
        let scales_raw = r.read_bytes_u64()?;
        if !r.finished() {
            return None;
        }
        if key_offsets.len() != count.checked_add(1)?
            || domain_id.len() != count
            || cluster_id.len() != count
            || is_historical.len() != count
            || bits_raw.len() != count.checked_mul(words_per_vec)?.checked_mul(8)?
            || sq8_codes.len() != count.checked_mul(dim)?
            || mins_raw.len() != count.checked_mul(4)?
            || scales_raw.len() != count.checked_mul(4)?
        {
            return None;
        }
        let mut domain_lookup = HashMap::with_capacity(domain_names.len());
        for (i, name) in domain_names.iter().enumerate() {
            domain_lookup.insert(name.clone(), i as u16);
        }
        let mut cluster_lookup = HashMap::with_capacity(cluster_names.len());
        for (i, name) in cluster_names.iter().enumerate() {
            cluster_lookup.insert(name.clone(), i as u16);
        }
        let bits_data: Vec<u64> = bits_raw
            .chunks_exact(8)
            .map(|c| u64::from_le_bytes(c.try_into().unwrap()))
            .collect();
        let sq8_mins: Vec<f32> = mins_raw
            .chunks_exact(4)
            .map(|c| f32::from_le_bytes(c.try_into().unwrap()))
            .collect();
        let sq8_scales: Vec<f32> = scales_raw
            .chunks_exact(4)
            .map(|c| f32::from_le_bytes(c.try_into().unwrap()))
            .collect();

        let mut data = Self {
            dim,
            words_per_vec,
            count,
            key_bytes,
            key_offsets,
            domain_names,
            domain_lookup,
            domain_id,
            cluster_names,
            cluster_lookup,
            cluster_id,
            is_historical,
            bits_data,
            sq8_codes,
            sq8_mins,
            sq8_scales,
            byte_size: 0,
        };
        data.byte_size = data.compute_resident_bytes();
        Some(data)
    }
}

#[pyclass]
pub struct CompactVectorIndexBuilder {
    dim: usize,
    words_per_vec: usize,
    max_bytes: usize,
    approx_bytes: usize,
    key_bytes: Vec<u8>,
    key_offsets: Vec<u32>,
    domain_names: Vec<String>,
    domain_lookup: HashMap<String, u16>,
    domain_id: Vec<u16>,
    cluster_names: Vec<String>,
    cluster_lookup: HashMap<String, u16>,
    cluster_id: Vec<u16>,
    is_historical: Vec<u8>,
    bits_data: Vec<u64>,
    sq8_codes: Vec<u8>,
    sq8_mins: Vec<f32>,
    sq8_scales: Vec<f32>,
    count: usize,
    finished: bool,
}

#[pymethods]
impl CompactVectorIndexBuilder {
    #[new]
    pub fn new(dim: usize, max_bytes: usize) -> PyResult<Self> {
        if dim == 0 || dim > 16_384 {
            return Err(PyValueError::new_err(format!("Unsupported vector dimension: {dim}")));
        }
        let mut domain_names = vec![String::new()];
        let mut domain_lookup = HashMap::new();
        domain_lookup.insert(String::new(), 0);
        let mut cluster_names = vec![String::new()];
        let mut cluster_lookup = HashMap::new();
        cluster_lookup.insert(String::new(), 0);

        Ok(Self {
            dim,
            words_per_vec: dim.div_ceil(64),
            max_bytes,
            approx_bytes: 0,
            key_bytes: Vec::new(),
            key_offsets: vec![0],
            domain_names,
            domain_lookup,
            domain_id: Vec::new(),
            cluster_names,
            cluster_lookup,
            cluster_id: Vec::new(),
            is_historical: Vec::new(),
            bits_data: Vec::new(),
            sq8_codes: Vec::new(),
            sq8_mins: Vec::new(),
            sq8_scales: Vec::new(),
            count: 0,
            finished: false,
        })
    }

    /// Add ``(page_key, float32_le_bytes, domain_lower, cluster_lower, is_historical)`` rows.
    /// Returns ``False`` without partial commit when ``max_bytes`` would be exceeded.
    pub fn add_batch(&mut self, rows: Vec<(String, Vec<u8>, String, String, bool)>) -> PyResult<bool> {
        if self.finished {
            return Err(PyRuntimeError::new_err("CompactVectorIndexBuilder already finished"));
        }
        let per_row_fixed = self.words_per_vec * 8 + self.dim + 4 + 4 + 2 + 2 + 1 + 4;
        let incoming_bytes: usize = rows
            .iter()
            .map(|(k, _, _, _, _)| per_row_fixed + k.len())
            .sum();
        if self.approx_bytes.saturating_add(incoming_bytes) > self.max_bytes {
            return Ok(false);
        }

        let mut tmp_bits = vec![0u64; self.words_per_vec];
        let mut tmp_codes = vec![0u8; self.dim];
        for (key, raw, dom, clu, hist) in rows {
            let vals = parse_f32_slice(&raw, self.dim)?;
            quantize_binary_into(&vals, &mut tmp_bits);
            let (min_val, scale) = quantize_sq8(&vals, &mut tmp_codes);

            self.key_bytes.extend_from_slice(key.as_bytes());
            let new_off = u32::try_from(self.key_bytes.len())
                .map_err(|_| PyRuntimeError::new_err("Key arena exceeded u32 offset"))?;
            self.key_offsets.push(new_off);

            let dl = dom.to_ascii_lowercase();
            let did = if let Some(&id) = self.domain_lookup.get(&dl) {
                id
            } else {
                let id = u16::try_from(self.domain_names.len())
                    .map_err(|_| PyRuntimeError::new_err("Too many unique domains"))?;
                self.domain_names.push(dl.clone());
                self.domain_lookup.insert(dl, id);
                id
            };
            self.domain_id.push(did);

            let cl = clu.to_ascii_lowercase();
            let cid = if let Some(&id) = self.cluster_lookup.get(&cl) {
                id
            } else {
                let id = u16::try_from(self.cluster_names.len())
                    .map_err(|_| PyRuntimeError::new_err("Too many unique clusters"))?;
                self.cluster_names.push(cl.clone());
                self.cluster_lookup.insert(cl, id);
                id
            };
            self.cluster_id.push(cid);

            self.is_historical.push(if hist { 1 } else { 0 });
            self.bits_data.extend_from_slice(&tmp_bits);
            self.sq8_codes.extend_from_slice(&tmp_codes);
            self.sq8_mins.push(min_val);
            self.sq8_scales.push(scale);
            self.count += 1;
        }
        self.approx_bytes = self.approx_bytes.saturating_add(incoming_bytes);
        Ok(true)
    }

    pub fn finish(&mut self) -> PyResult<CompactVectorIndex> {
        if self.finished {
            return Err(PyRuntimeError::new_err("CompactVectorIndexBuilder already finished"));
        }
        self.finished = true;
        let mut data = CompactVectorData {
            dim: self.dim,
            words_per_vec: self.words_per_vec,
            count: self.count,
            key_bytes: std::mem::take(&mut self.key_bytes),
            key_offsets: std::mem::take(&mut self.key_offsets),
            domain_names: std::mem::take(&mut self.domain_names),
            domain_lookup: std::mem::take(&mut self.domain_lookup),
            domain_id: std::mem::take(&mut self.domain_id),
            cluster_names: std::mem::take(&mut self.cluster_names),
            cluster_lookup: std::mem::take(&mut self.cluster_lookup),
            cluster_id: std::mem::take(&mut self.cluster_id),
            is_historical: std::mem::take(&mut self.is_historical),
            bits_data: std::mem::take(&mut self.bits_data),
            sq8_codes: std::mem::take(&mut self.sq8_codes),
            sq8_mins: std::mem::take(&mut self.sq8_mins),
            sq8_scales: std::mem::take(&mut self.sq8_scales),
            byte_size: 0,
        };
        data.byte_size = data.compute_resident_bytes();
        Ok(CompactVectorIndex {
            inner: Arc::new(data),
        })
    }
}

#[pyclass]
pub struct CompactVectorIndex {
    inner: Arc<CompactVectorData>,
}

#[pymethods]
impl CompactVectorIndex {
    pub fn __len__(&self) -> usize {
        self.inner.count
    }

    pub fn dim(&self) -> usize {
        self.inner.dim
    }

    pub fn ram_bytes(&self) -> usize {
        self.inner.byte_size
    }

    pub fn save_snapshot(&self, py: Python<'_>, path: &str, stamp: &Bound<'_, PyBytes>) -> PyResult<()> {
        let stamp_bytes = stamp.as_bytes().to_vec();
        let data = Arc::clone(&self.inner);
        py.detach(move || {
            let payload = data.encode();
            write_snapshot(path, VECTOR_SNAP_VERSION, &stamp_bytes, &payload)
        })
    }

    #[staticmethod]
    pub fn load_snapshot(py: Python<'_>, path: &str, expected_stamp: &Bound<'_, PyBytes>) -> Option<Self> {
        let expected = expected_stamp.as_bytes().to_vec();
        let path_owned = path.to_string();
        let decoded = py.detach(move || {
            let raw = read_snapshot(&path_owned, VECTOR_SNAP_VERSION, &expected)?;
            CompactVectorData::decode(&raw)
        })?;
        Some(Self {
            inner: Arc::new(decoded),
        })
    }

    #[pyo3(signature = (query_bytes, top_k, shortlist=256, domains=None, cluster=None, include_history=false))]
    pub fn search(
        &self,
        py: Python<'_>,
        query_bytes: &[u8],
        top_k: usize,
        shortlist: usize,
        domains: Option<Vec<String>>,
        cluster: Option<String>,
        include_history: bool,
    ) -> PyResult<Vec<(String, f32)>> {
        if top_k == 0 || self.inner.count == 0 {
            return Ok(Vec::new());
        }
        let query = parse_f32_slice(query_bytes, self.inner.dim)?;
        let data = Arc::clone(&self.inner);
        let result = py.detach(move || {
            let dom_mask: Option<Vec<bool>> = domains.map(|ds| {
                let mut m = vec![false; data.domain_names.len()];
                for d in ds {
                    if let Some(&id) = data.domain_lookup.get(&d.to_ascii_lowercase()) {
                        m[id as usize] = true;
                    }
                }
                m
            });
            let clu_id: Option<u16> = match cluster {
                Some(ref c) if !c.is_empty() => {
                    match data.cluster_lookup.get(&c.to_ascii_lowercase()) {
                        Some(&id) => Some(id),
                        None => return Vec::new(),
                    }
                }
                _ => None,
            };

            let w = data.words_per_vec;
            let mut q_bits = vec![0u64; w];
            quantize_binary_into(&query, &mut q_bits);

            let dm_opt = dom_mask.as_deref();
            let mut scored_hamming: Vec<(u32, usize)> = if data.count >= 2048 {
                (0..data.count)
                    .into_par_iter()
                    .filter_map(|idx| {
                        if !data.in_scope(idx, dm_opt, clu_id, include_history) {
                            return None;
                        }
                        let off = idx * w;
                        let h = hamming_distance(&q_bits, &data.bits_data[off..off + w]);
                        Some((h, idx))
                    })
                    .collect()
            } else {
                let mut v = Vec::new();
                for idx in 0..data.count {
                    if !data.in_scope(idx, dm_opt, clu_id, include_history) {
                        continue;
                    }
                    let off = idx * w;
                    let h = hamming_distance(&q_bits, &data.bits_data[off..off + w]);
                    v.push((h, idx));
                }
                v
            };

            if scored_hamming.is_empty() {
                return Vec::new();
            }

            let target_shortlist = shortlist.max(top_k.saturating_mul(4)).min(scored_hamming.len());
            if target_shortlist < scored_hamming.len() {
                scored_hamming.select_nth_unstable_by(target_shortlist - 1, |a, b| {
                    a.0.cmp(&b.0).then_with(|| a.1.cmp(&b.1))
                });
                scored_hamming.truncate(target_shortlist);
            }

            let dim = data.dim;
            let mut reranked: Vec<(f64, String)> = scored_hamming
                .into_iter()
                .map(|(_, idx)| {
                    let c_off = idx * dim;
                    let d2 = sq8_l2_sq(
                        &query,
                        &data.sq8_codes[c_off..c_off + dim],
                        data.sq8_mins[idx],
                        data.sq8_scales[idx],
                    );
                    (d2.max(0.0).sqrt(), data.key_str(idx).to_string())
                })
                .collect();

            reranked.sort_by(|a, b| {
                a.0.partial_cmp(&b.0)
                    .unwrap_or(Ordering::Equal)
                    .then_with(|| a.1.cmp(&b.1))
            });
            reranked.truncate(top_k);
            reranked.into_iter().map(|(d, k)| (k, d as f32)).collect()
        });
        Ok(result)
    }
}
