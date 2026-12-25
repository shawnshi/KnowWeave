use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyTuple};
use rayon::prelude::*;
use serde::Deserialize;
use std::cmp::Ordering;
use std::collections::{BinaryHeap, HashMap};
use std::sync::Arc;

use crate::bin_codec::{read_snapshot, write_snapshot, BinReader, BinWriter};

const MEMORY_SNAP_VERSION: u32 = 2;

const FIELD_WEIGHTS: [u32; 16] = [0, 4, 3, 7, 1, 5, 4, 8, 0, 0, 0, 0, 0, 0, 0, 0];

// Exact match to governance_store.VALIDITY_FACTORS:
//  0: active -> 1.0
//  1: provisional -> 0.58
//  2: expiring-soon -> 0.82
//  3: needs-review -> 0.62
//  4: review-due -> 0.72
//  5: unsupported -> 0.42
//  6: conflicted -> 0.18
//  7: superseded -> 0.08
//  8: expired -> 0.0
//  9: archived -> 0.0
// 10: not-yet-valid -> 0.0
// 11: fallback -> 0.5
const VALIDITY_FACTORS: [f64; 12] = [
    1.0, 0.58, 0.82, 0.62, 0.72, 0.42, 0.18, 0.08, 0.0, 0.0, 0.0, 0.5,
];

const FLAG_HAS_CONFIDENCE: u8 = 1 << 0;
const FLAG_NEEDS_PYTHON_EVAL: u8 = 1 << 1;

#[inline]
fn round4(x: f64) -> f64 {
    (x * 10000.0).round_ties_even() / 10000.0
}

#[inline]
fn idf_weight(df: u32, total_docs: u32) -> f64 {
    let total = (total_docs as f64).max(1.0);
    if df == 0 {
        return 0.0;
    }
    (1.0 + total / (df as f64)).ln()
}

fn validity_code_from_str(s: &str) -> u8 {
    match s {
        "active" => 0,
        "provisional" => 1,
        "expiring-soon" => 2,
        "needs-review" => 3,
        "review-due" => 4,
        "unsupported" => 5,
        "conflicted" => 6,
        "superseded" => 7,
        "expired" => 8,
        "archived" => 9,
        "not-yet-valid" => 10,
        _ => 11,
    }
}

#[inline]
fn is_hidden_validity(code: u8) -> bool {
    matches!(code, 7 | 8 | 9 | 10)
}

fn parse_iso_utc_micros(raw: &str) -> Option<i64> {
    let s = raw.trim();
    if s.is_empty() {
        return None;
    }
    // Fast ISO-8601 parser supporting YYYY-MM-DD[T| ]HH:MM[:SS[.ffffff]][Z|+HH:MM|-HH:MM]
    let bytes = s.as_bytes();
    if bytes.len() < 10 {
        return None;
    }
    let year: i64 = s.get(0..4)?.parse().ok()?;
    if bytes[4] != b'-' || bytes[7] != b'-' {
        return None;
    }
    let month: i64 = s.get(5..7)?.parse().ok()?;
    let day: i64 = s.get(8..10)?.parse().ok()?;
    if !(1..=12).contains(&month) || !(1..=9999).contains(&year) {
        return None;
    }
    let is_leap = (year % 4 == 0 && year % 100 != 0) || (year % 400 == 0);
    let max_day = match month {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 => {
            if is_leap {
                29
            } else {
                28
            }
        }
        _ => return None,
    };
    if !(1..=max_day).contains(&day) {
        return None;
    }

    let mut hour = 0i64;
    let mut minute = 0i64;
    let mut second = 0i64;
    let mut micros = 0i64;
    let mut tz_offset_secs = 0i64;

    if bytes.len() > 10 {
        if bytes[10] != b'T' && bytes[10] != b't' && bytes[10] != b' ' {
            return None;
        }
        let mut idx = 11usize;
        if idx + 5 > bytes.len() || bytes[idx + 2] != b':' {
            return None;
        }
        hour = s.get(idx..idx + 2)?.parse().ok()?;
        minute = s.get(idx + 3..idx + 5)?.parse().ok()?;
        idx += 5;
        if idx < bytes.len() && bytes[idx] == b':' {
            idx += 1;
            if idx + 2 > bytes.len() {
                return None;
            }
            second = s.get(idx..idx + 2)?.parse().ok()?;
            idx += 2;
            if idx < bytes.len() && bytes[idx] == b'.' {
                idx += 1;
                let frac_start = idx;
                while idx < bytes.len() && bytes[idx].is_ascii_digit() {
                    idx += 1;
                }
                let frac = s.get(frac_start..idx)?;
                if !frac.is_empty() {
                    let mut val = 0i64;
                    let mut digits = 0;
                    for &b in frac.as_bytes().iter().take(6) {
                        val = val * 10 + (b - b'0') as i64;
                        digits += 1;
                    }
                    while digits < 6 {
                        val *= 10;
                        digits += 1;
                    }
                    micros = val;
                }
            }
        }
        if idx < bytes.len() {
            let tz = &s[idx..];
            if tz == "Z" || tz == "z" {
                tz_offset_secs = 0;
            } else if tz.starts_with('+') || tz.starts_with('-') {
                let sign = if tz.starts_with('-') { -1i64 } else { 1i64 };
                let rest = &tz[1..];
                if rest.len() == 5 && rest.as_bytes()[2] == b':' {
                    let th: i64 = rest[0..2].parse().ok()?;
                    let tm: i64 = rest[3..5].parse().ok()?;
                    if !(0..=23).contains(&th) || !(0..=59).contains(&tm) {
                        return None;
                    }
                    tz_offset_secs = sign * (th * 3600 + tm * 60);
                } else if rest.len() == 4 {
                    let th: i64 = rest[0..2].parse().ok()?;
                    let tm: i64 = rest[2..4].parse().ok()?;
                    if !(0..=23).contains(&th) || !(0..=59).contains(&tm) {
                        return None;
                    }
                    tz_offset_secs = sign * (th * 3600 + tm * 60);
                } else {
                    return None;
                }
            } else {
                return None;
            }
        }
    }

    if !(0..=23).contains(&hour) || !(0..=59).contains(&minute) || !(0..=59).contains(&second) {
        return None;
    }
    let days = days_from_civil(year, month, day);
    let total_secs = days * 86_400 + hour * 3600 + minute * 60 + second - tz_offset_secs;
    Some(total_secs * 1_000_000 + micros)
}

#[inline]
fn days_from_civil(mut y: i64, m: i64, d: i64) -> i64 {
    if m <= 2 {
        y -= 1;
    }
    let era = if y >= 0 { y } else { y - 399 } / 400;
    let yoe = y - era * 400;
    let doy = (153 * (m + if m > 2 { -3 } else { 9 }) + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe - 719_468
}

#[derive(Deserialize)]
#[serde(untagged)]
enum StringOrVec {
    One(String),
    Many(Vec<serde_json::Value>),
}

fn deserialize_present_value<'de, D>(deserializer: D) -> Result<Option<serde_json::Value>, D::Error>
where
    D: serde::Deserializer<'de>,
{
    serde_json::Value::deserialize(deserializer).map(Some)
}

fn deserialize_present_opt_vec<'de, D>(
    deserializer: D,
) -> Result<Option<Option<Vec<serde_json::Value>>>, D::Error>
where
    D: serde::Deserializer<'de>,
{
    Option::<Vec<serde_json::Value>>::deserialize(deserializer).map(Some)
}

#[derive(Deserialize)]
struct RawMemoryPayload {
    #[serde(default)]
    memory_key: Option<String>,
    #[serde(default)]
    text: Option<String>,
    #[serde(default)]
    source_page: Option<String>,
    #[serde(default)]
    status: Option<String>,
    #[serde(default)]
    validity_state: Option<String>,
    #[serde(default)]
    freshness_tier: Option<String>,
    #[serde(default)]
    evidence_support: Option<String>,
    #[serde(default, deserialize_with = "deserialize_present_opt_vec")]
    evidence_ids: Option<Option<Vec<serde_json::Value>>>,
    #[serde(default)]
    verified_evidence_ids: Option<Vec<serde_json::Value>>,
    #[serde(default)]
    contradicts_claim_ids: Option<Vec<serde_json::Value>>,
    #[serde(default)]
    subject_entity_ids: Option<StringOrVec>,
    #[serde(default, deserialize_with = "deserialize_present_value")]
    confidence: Option<serde_json::Value>,
    #[serde(default)]
    authority_score: Option<serde_json::Value>,
    #[serde(default)]
    base_importance_score: Option<serde_json::Value>,
    #[serde(default)]
    importance_score: Option<serde_json::Value>,
    #[serde(default)]
    reinforcement_count: Option<serde_json::Value>,
    #[serde(default)]
    memory_score: Option<serde_json::Value>,
    #[serde(default)]
    ttl_days: Option<serde_json::Value>,
    #[serde(default)]
    updated_at: Option<String>,
    #[serde(default)]
    created_at: Option<String>,
    #[serde(default)]
    valid_from: Option<serde_json::Value>,
    #[serde(default)]
    valid_to: Option<serde_json::Value>,
    #[serde(default)]
    review_after: Option<serde_json::Value>,
    #[serde(default, deserialize_with = "deserialize_present_value")]
    supersession_bases: Option<serde_json::Value>,
}

fn json_as_f64_preserve_nonfinite(v: Option<&serde_json::Value>, default: f64) -> f64 {
    match v {
        Some(serde_json::Value::Number(n)) => n.as_f64().unwrap_or(default),
        Some(serde_json::Value::String(s)) => s.trim().parse::<f64>().unwrap_or(default),
        Some(serde_json::Value::Bool(_)) => 0.0,
        _ => default,
    }
}

fn json_as_f64(v: Option<&serde_json::Value>, default: f64) -> f64 {
    let parsed = match v {
        Some(serde_json::Value::Number(n)) => n.as_f64().unwrap_or(default),
        Some(serde_json::Value::String(s)) => s.parse::<f64>().unwrap_or(default),
        Some(serde_json::Value::Bool(b)) => {
            if *b {
                1.0
            } else {
                0.0
            }
        }
        _ => default,
    };
    if parsed.is_finite() {
        parsed
    } else {
        default
    }
}

fn json_as_unit_f64(v: Option<&serde_json::Value>, default: f64) -> f64 {
    json_as_f64(v, default).clamp(0.0, 1.0)
}

fn json_as_i64(v: Option<&serde_json::Value>, default: i64) -> i64 {
    match v {
        Some(serde_json::Value::Number(n)) => {
            n.as_i64().or_else(|| n.as_f64().map(|f| f as i64)).unwrap_or(default)
        }
        Some(serde_json::Value::String(s)) => s.parse::<i64>().unwrap_or(default),
        Some(serde_json::Value::Bool(b)) => {
            if *b {
                1
            } else {
                0
            }
        }
        _ => default,
    }
}

fn json_is_truthy_nonnull(v: &Option<serde_json::Value>) -> bool {
    match v {
        None | Some(serde_json::Value::Null) => false,
        Some(serde_json::Value::String(s)) => !s.is_empty(),
        Some(serde_json::Value::Array(a)) => !a.is_empty(),
        Some(serde_json::Value::Object(o)) => !o.is_empty(),
        Some(serde_json::Value::Bool(b)) => *b,
        Some(serde_json::Value::Number(_)) => true,
    }
}

fn infer_static_validity_code(p: &RawMemoryPayload, default_code: u8) -> u8 {
    let raw_state = p.validity_state.as_deref().unwrap_or("active").to_ascii_lowercase();
    if raw_state == "expired" || raw_state == "archived" {
        return validity_code_from_str(&raw_state);
    }
    let holds = raw_state == "superseded";
    let base_code = if let Some(Some(ev_ids)) = p.evidence_ids.as_ref() {
        let status = p.status.as_deref().unwrap_or("Active").to_ascii_lowercase();
        if status == "deprecated" || status == "archived" || status == "inactive" {
            8 // expired
        } else if p.contradicts_claim_ids.as_ref().map_or(false, |c| !c.is_empty()) {
            6 // conflicted
        } else {
            if ev_ids.is_empty() {
                5 // unsupported
            } else {
                let support = p.evidence_support.as_deref().unwrap_or("");
                let ver_ids = p.verified_evidence_ids.as_deref().unwrap_or(&[]);
                let has_verified = support == "verified"
                    && ver_ids.iter().any(|v| ev_ids.iter().any(|e| e == v));
                if !has_verified {
                    3 // needs-review
                } else {
                    let tier = p.freshness_tier.as_deref().unwrap_or("unknown").to_ascii_lowercase();
                    if matches!(tier.as_str(), "volatile" | "breaking" | "fast-changing") {
                        3 // needs-review
                    } else {
                        let conf = json_as_unit_f64(p.confidence.as_ref(), 0.0);
                        if conf < 0.55 {
                            1 // provisional
                        } else {
                            0 // active
                        }
                    }
                }
            }
        }
    } else {
        let status = p.status.as_deref().unwrap_or("Active").to_ascii_lowercase();
        if status == "deprecated" || status == "archived" || status == "inactive" {
            8 // expired
        } else if holds {
            3 // needs-review (unless base_validity_state overridden -> handled by needs_python_eval if unusual)
        } else {
            default_code
        }
    };
    if holds {
        7
    } else {
        base_code
    }
}

struct ParsedDoc {
    doc: u32,
    memory_id: String,
    memory_type: String,
    domain: String,
    cluster: String,
    source_page_key: String,
    subjects: Vec<String>,
    confidence: f64,
    authority: f64,
    base_importance: f64,
    reinforcement: f64,
    updated_us: i64,
    ttl_days: f64,
    updated_rank: f64,
    validity_code: u8,
    purpose_hit: u8,
    stored_score: f64,
    flags: u8,
}

fn default_ttl_for_type(mt: &str) -> f64 {
    match mt {
        "preference" => 365.0,
        "decision" => 730.0,
        "task_state" => 45.0,
        "fact" => 365.0,
        _ => 365.0,
    }
}

fn source_basename_no_ext(src: &str) -> String {
    let norm = src.replace('\\', "/");
    let base = norm.rsplit('/').next().unwrap_or("");
    if base.len() >= 3 && base[base.len() - 3..].eq_ignore_ascii_case(".md") {
        base[..base.len() - 3].to_string()
    } else {
        base.to_string()
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
struct HeapKey {
    rel_bits: u64,
    mem_bits: u64,
    rank_bits: u64,
    doc: u32,
}

struct HeapItem {
    total_rel: f64,
    mem_score: f64,
    updated_rank: f64,
    doc: u32,
}

impl PartialEq for HeapItem {
    fn eq(&self, other: &Self) -> bool {
        self.doc == other.doc
            && self.total_rel == other.total_rel
            && self.mem_score == other.mem_score
            && self.updated_rank == other.updated_rank
    }
}
impl Eq for HeapItem {}

struct RankedHeapItem<'a> {
    item: HeapItem,
    memory_id: &'a str,
}

impl<'a> PartialEq for RankedHeapItem<'a> {
    fn eq(&self, other: &Self) -> bool {
        self.item == other.item
    }
}
impl<'a> Eq for RankedHeapItem<'a> {}

impl<'a> PartialOrd for RankedHeapItem<'a> {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl<'a> Ord for RankedHeapItem<'a> {
    fn cmp(&self, other: &Self) -> Ordering {
        other
            .item
            .total_rel
            .total_cmp(&self.item.total_rel)
            .then_with(|| other.item.mem_score.total_cmp(&self.item.mem_score))
            .then_with(|| other.item.updated_rank.total_cmp(&self.item.updated_rank))
            .then_with(|| self.memory_id.cmp(other.memory_id))
    }
}

struct MemoryRamData {
    max_doc: usize,
    live_doc_count: u32,
    postings_data: Vec<u32>,
    gram_bytes: Vec<u8>,
    /// Sorted lexicographically by `&gram_bytes[off..off+len]`: `(gram_off, gram_len, post_off, post_len)`.
    gram_entries: Vec<(u32, u16, u32, u32)>,

    present: Vec<u8>,
    memory_id_bytes: Vec<u8>,
    memory_id_offsets: Vec<u32>,

    type_names: Vec<String>,
    type_lookup: HashMap<String, u8>,
    type_id: Vec<u8>,
    docs_by_type: Vec<Vec<u32>>,

    domain_names: Vec<String>,
    domain_lookup: HashMap<String, u16>,
    domain_id: Vec<u16>,
    domain_counts: Vec<u32>,

    cluster_names: Vec<String>,
    cluster_lookup: HashMap<String, u16>,
    cluster_id: Vec<u16>,
    cluster_counts: Vec<u32>,

    /// Key `(domain_id << 16) | cluster_id` -> live doc count.
    scope_counts: HashMap<u32, u32>,

    source_page_lookup: HashMap<String, u32>,
    source_page_id: Vec<u32>,

    subject_lookup: HashMap<String, u32>,
    subject_offsets: Vec<u32>,
    subject_ids: Vec<u32>,

    confidence: Vec<f64>,
    authority: Vec<f64>,
    base_importance: Vec<f64>,
    reinforcement: Vec<f64>,
    updated_us: Vec<i64>,
    ttl_days: Vec<f64>,
    updated_rank: Vec<f64>,
    validity_code: Vec<u8>,
    purpose_hit: Vec<u8>,
    stored_score: Vec<f64>,
    flags: Vec<u8>,

    dynamic_docs: Vec<u32>,
    byte_size: usize,
}

fn str_vec_heap_bytes(v: &Vec<String>) -> usize {
    v.capacity() * std::mem::size_of::<String>() + v.iter().map(|s| s.capacity()).sum::<usize>()
}

fn map_str_heap_bytes<V>(m: &HashMap<String, V>) -> usize {
    m.capacity() * (std::mem::size_of::<String>() + std::mem::size_of::<V>() + 8)
        + m.keys().map(|k| k.capacity()).sum::<usize>()
}

impl MemoryRamData {
    #[inline]
    fn lookup_gram(&self, gram: &str) -> Option<(u32, u32)> {
        let needle = gram.as_bytes();
        let bytes = &self.gram_bytes;
        let idx = self
            .gram_entries
            .binary_search_by(|&(g_off, g_len, _, _)| {
                let s = g_off as usize;
                let e = s + g_len as usize;
                bytes[s..e].cmp(needle)
            })
            .ok()?;
        let (_, _, p_off, p_len) = self.gram_entries[idx];
        Some((p_off, p_len))
    }

    #[inline]
    fn memory_id_str(&self, doc: usize) -> &str {
        let s = self.memory_id_offsets[doc] as usize;
        let e = self.memory_id_offsets[doc + 1] as usize;
        std::str::from_utf8(&self.memory_id_bytes[s..e]).unwrap_or("")
    }

    fn compute_resident_bytes(&self) -> usize {
        std::mem::size_of::<Self>()
            + self.postings_data.capacity() * std::mem::size_of::<u32>()
            + self.gram_bytes.capacity()
            + self.gram_entries.capacity() * std::mem::size_of::<(u32, u16, u32, u32)>()
            + self.present.capacity()
            + self.memory_id_bytes.capacity()
            + self.memory_id_offsets.capacity() * std::mem::size_of::<u32>()
            + str_vec_heap_bytes(&self.type_names)
            + map_str_heap_bytes(&self.type_lookup)
            + self.type_id.capacity()
            + self.docs_by_type.capacity() * std::mem::size_of::<Vec<u32>>()
            + self.docs_by_type.iter().map(|v| v.capacity() * std::mem::size_of::<u32>()).sum::<usize>()
            + str_vec_heap_bytes(&self.domain_names)
            + map_str_heap_bytes(&self.domain_lookup)
            + self.domain_id.capacity() * std::mem::size_of::<u16>()
            + self.domain_counts.capacity() * std::mem::size_of::<u32>()
            + str_vec_heap_bytes(&self.cluster_names)
            + map_str_heap_bytes(&self.cluster_lookup)
            + self.cluster_id.capacity() * std::mem::size_of::<u16>()
            + self.cluster_counts.capacity() * std::mem::size_of::<u32>()
            + self.scope_counts.capacity() * (std::mem::size_of::<u32>() * 2 + 8)
            + map_str_heap_bytes(&self.source_page_lookup)
            + self.source_page_id.capacity() * std::mem::size_of::<u32>()
            + map_str_heap_bytes(&self.subject_lookup)
            + self.subject_offsets.capacity() * std::mem::size_of::<u32>()
            + self.subject_ids.capacity() * std::mem::size_of::<u32>()
            + self.confidence.capacity() * std::mem::size_of::<f64>()
            + self.authority.capacity() * std::mem::size_of::<f64>()
            + self.base_importance.capacity() * std::mem::size_of::<f64>()
            + self.reinforcement.capacity() * std::mem::size_of::<f64>()
            + self.updated_us.capacity() * std::mem::size_of::<i64>()
            + self.ttl_days.capacity() * std::mem::size_of::<f64>()
            + self.updated_rank.capacity() * std::mem::size_of::<f64>()
            + self.validity_code.capacity()
            + self.purpose_hit.capacity()
            + self.stored_score.capacity() * std::mem::size_of::<f64>()
            + self.flags.capacity()
            + self.dynamic_docs.capacity() * std::mem::size_of::<u32>()
    }

    fn rebuild_scope_counts(&mut self) {
        self.domain_counts = vec![0; self.domain_names.len()];
        self.cluster_counts = vec![0; self.cluster_names.len()];
        self.docs_by_type = vec![Vec::new(); self.type_names.len()];
        self.scope_counts.clear();
        for doc in 0..self.max_doc {
            if self.present[doc] == 0 {
                continue;
            }
            let tid = self.type_id[doc] as usize;
            if tid < self.docs_by_type.len() {
                self.docs_by_type[tid].push(doc as u32);
            }
            let did = self.domain_id[doc] as usize;
            let cid = self.cluster_id[doc] as usize;
            if did < self.domain_counts.len() {
                self.domain_counts[did] += 1;
            }
            if cid < self.cluster_counts.len() {
                self.cluster_counts[cid] += 1;
            }
            let key = ((did as u32) << 16) | (cid as u32);
            *self.scope_counts.entry(key).or_insert(0) += 1;
        }
    }

    fn encode(&self) -> Vec<u8> {
        let mut w = BinWriter::with_capacity(self.byte_size.min(64 * 1024 * 1024) + 65536);
        w.write_u32(self.max_doc as u32);
        w.write_u32(self.live_doc_count);

        w.write_vec_u32(&self.postings_data);
        w.write_vec_u8(&self.gram_bytes);
        w.write_u32(self.gram_entries.len() as u32);
        for &(g_off, g_len, p_off, p_len) in &self.gram_entries {
            w.write_u32(g_off);
            w.write_u16(g_len);
            w.write_u32(p_off);
            w.write_u32(p_len);
        }

        w.write_vec_u8(&self.present);
        w.write_vec_u8(&self.memory_id_bytes);
        w.write_vec_u32(&self.memory_id_offsets);

        w.write_vec_str(&self.type_names);
        w.write_vec_u8(&self.type_id);

        w.write_vec_str(&self.domain_names);
        w.write_vec_u16(&self.domain_id);

        w.write_vec_str(&self.cluster_names);
        w.write_vec_u16(&self.cluster_id);

        w.write_u32(self.source_page_lookup.len() as u32);
        for (key, &val) in &self.source_page_lookup {
            w.write_str(key);
            w.write_u32(val);
        }
        w.write_vec_u32(&self.source_page_id);

        w.write_u32(self.subject_lookup.len() as u32);
        for (key, &val) in &self.subject_lookup {
            w.write_str(key);
            w.write_u32(val);
        }
        w.write_vec_u32(&self.subject_offsets);
        w.write_vec_u32(&self.subject_ids);

        w.write_vec_f64(&self.confidence);
        w.write_vec_f64(&self.authority);
        w.write_vec_f64(&self.base_importance);
        w.write_vec_f64(&self.reinforcement);
        w.write_vec_i64(&self.updated_us);
        w.write_vec_f64(&self.ttl_days);
        w.write_vec_f64(&self.updated_rank);
        w.write_vec_u8(&self.validity_code);
        w.write_vec_u8(&self.purpose_hit);
        w.write_vec_f64(&self.stored_score);
        w.write_vec_u8(&self.flags);
        w.write_vec_u32(&self.dynamic_docs);

        w.into_vec()
    }

    fn decode(raw: &[u8]) -> Option<Self> {
        let mut r = BinReader::new(raw);
        let max_doc = r.read_u32()? as usize;
        let live_doc_count = r.read_u32()?;

        let postings_data = r.read_vec_u32()?;
        let gram_bytes = r.read_vec_u8()?;
        let gram_n = r.read_u32()? as usize;
        let mut gram_entries = Vec::with_capacity(gram_n);
        for _ in 0..gram_n {
            let g_off = r.read_u32()?;
            let g_len = r.read_u16()?;
            let p_off = r.read_u32()?;
            let p_len = r.read_u32()?;
            if (g_off as usize).saturating_add(g_len as usize) > gram_bytes.len() {
                return None;
            }
            if (p_off as usize).saturating_add(p_len as usize) > postings_data.len() {
                return None;
            }
            gram_entries.push((g_off, g_len, p_off, p_len));
        }

        let present = r.read_vec_u8()?;
        let memory_id_bytes = r.read_vec_u8()?;
        let memory_id_offsets = r.read_vec_u32()?;
        let type_names = r.read_vec_str()?;
        let type_id = r.read_vec_u8()?;
        let domain_names = r.read_vec_str()?;
        let domain_id = r.read_vec_u16()?;
        let cluster_names = r.read_vec_str()?;
        let cluster_id = r.read_vec_u16()?;

        let mut type_lookup = HashMap::with_capacity(type_names.len());
        for (i, s) in type_names.iter().enumerate() {
            type_lookup.insert(s.clone(), i as u8);
        }
        let mut domain_lookup = HashMap::with_capacity(domain_names.len());
        for (i, s) in domain_names.iter().enumerate() {
            domain_lookup.insert(s.clone(), i as u16);
        }
        let mut cluster_lookup = HashMap::with_capacity(cluster_names.len());
        for (i, s) in cluster_names.iter().enumerate() {
            cluster_lookup.insert(s.clone(), i as u16);
        }

        let sp_n = r.read_u32()? as usize;
        let mut source_page_lookup = HashMap::with_capacity(sp_n);
        for _ in 0..sp_n {
            let k = r.read_str()?;
            let v = r.read_u32()?;
            source_page_lookup.insert(k, v);
        }
        let source_page_id = r.read_vec_u32()?;

        let subj_n = r.read_u32()? as usize;
        let mut subject_lookup = HashMap::with_capacity(subj_n);
        for _ in 0..subj_n {
            let k = r.read_str()?;
            let v = r.read_u32()?;
            subject_lookup.insert(k, v);
        }
        let subject_offsets = r.read_vec_u32()?;
        let subject_ids = r.read_vec_u32()?;

        let confidence = r.read_vec_f64()?;
        let authority = r.read_vec_f64()?;
        let base_importance = r.read_vec_f64()?;
        let reinforcement = r.read_vec_f64()?;
        let updated_us = r.read_vec_i64()?;
        let ttl_days = r.read_vec_f64()?;
        let updated_rank = r.read_vec_f64()?;
        let validity_code = r.read_vec_u8()?;
        let purpose_hit = r.read_vec_u8()?;
        let stored_score = r.read_vec_f64()?;
        let flags = r.read_vec_u8()?;
        let dynamic_docs = r.read_vec_u32()?;

        if !r.finished() {
            return None;
        }
        if present.len() != max_doc
            || memory_id_offsets.len() != max_doc + 1
            || type_id.len() != max_doc
            || domain_id.len() != max_doc
            || cluster_id.len() != max_doc
            || source_page_id.len() != max_doc
            || confidence.len() != max_doc
            || authority.len() != max_doc
            || base_importance.len() != max_doc
            || reinforcement.len() != max_doc
            || updated_us.len() != max_doc
            || ttl_days.len() != max_doc
            || updated_rank.len() != max_doc
            || validity_code.len() != max_doc
            || purpose_hit.len() != max_doc
            || stored_score.len() != max_doc
            || flags.len() != max_doc
            || subject_offsets.len() != max_doc + 1
        {
            return None;
        }
        for w in memory_id_offsets.windows(2) {
            if w[0] > w[1] || (w[1] as usize) > memory_id_bytes.len() {
                return None;
            }
        }

        let mut data = Self {
            max_doc,
            live_doc_count,
            postings_data,
            gram_bytes,
            gram_entries,
            present,
            memory_id_bytes,
            memory_id_offsets,
            type_names,
            type_lookup,
            type_id,
            docs_by_type: Vec::new(),
            domain_names,
            domain_lookup,
            domain_id,
            domain_counts: Vec::new(),
            cluster_names,
            cluster_lookup,
            cluster_id,
            cluster_counts: Vec::new(),
            scope_counts: HashMap::new(),
            source_page_lookup,
            source_page_id,
            subject_lookup,
            subject_offsets,
            subject_ids,
            confidence,
            authority,
            base_importance,
            reinforcement,
            updated_us,
            ttl_days,
            updated_rank,
            validity_code,
            purpose_hit,
            stored_score,
            flags,
            dynamic_docs,
            byte_size: 0,
        };
        data.rebuild_scope_counts();
        data.byte_size = data.compute_resident_bytes();
        Some(data)
    }
}

#[pyclass]
pub struct MemoryRamIndex {
    inner: Arc<MemoryRamData>,
}

#[pyclass]
pub struct MemoryRamIndexBuilder {
    max_doc: usize,
    max_bytes: usize,
    approx_bytes: usize,
    purpose_keywords: Vec<String>,

    postings_data: Vec<u32>,
    gram_ranges: HashMap<String, (u32, u32)>,

    present: Vec<u8>,
    memory_ids: Vec<String>,
    type_names: Vec<String>,
    type_lookup: HashMap<String, u8>,
    type_id: Vec<u8>,
    domain_names: Vec<String>,
    domain_lookup: HashMap<String, u16>,
    domain_id: Vec<u16>,
    cluster_names: Vec<String>,
    cluster_lookup: HashMap<String, u16>,
    cluster_id: Vec<u16>,
    source_page_lookup: HashMap<String, u32>,
    source_page_next: u32,
    source_page_id: Vec<u32>,
    subject_lookup: HashMap<String, u32>,
    subject_next: u32,
    doc_subjects: Vec<Vec<u32>>,

    confidence: Vec<f64>,
    authority: Vec<f64>,
    base_importance: Vec<f64>,
    reinforcement: Vec<f64>,
    updated_us: Vec<i64>,
    ttl_days: Vec<f64>,
    updated_rank: Vec<f64>,
    validity_code: Vec<u8>,
    purpose_hit: Vec<u8>,
    stored_score: Vec<f64>,
    flags: Vec<u8>,
    live_doc_count: u32,
    dynamic_docs: Vec<u32>,
    finished: bool,
    over_budget: bool,
}

#[pymethods]
impl MemoryRamIndexBuilder {
    #[new]
    pub fn new(max_doc: u32, max_bytes: usize, purpose_keywords: Vec<String>) -> Self {
        let len = (max_doc as usize).saturating_add(1);
        let row_bytes: usize = 1 // present
            + 24 // String header for memory_ids
            + 1 + 2 + 2 + 4 // type, domain, cluster, source_page
            + 8 * 7 // 7 f64 cols
            + 8 // updated_us
            + 1 + 1 + 1 // validity_code, purpose_hit, flags
            + 4; // subject_offsets
        let fixed_cols_bytes = len.checked_mul(row_bytes).unwrap_or(usize::MAX);
        let over_budget = fixed_cols_bytes > max_bytes;
        let alloc_len = if over_budget { 0 } else { len };
        let mut type_names = Vec::new();
        let mut type_lookup = HashMap::new();
        type_names.push(String::new());
        type_lookup.insert(String::new(), 0);

        let mut domain_names = Vec::new();
        let mut domain_lookup = HashMap::new();
        domain_names.push(String::new());
        domain_lookup.insert(String::new(), 0);

        let mut cluster_names = Vec::new();
        let mut cluster_lookup = HashMap::new();
        cluster_names.push(String::new());
        cluster_lookup.insert(String::new(), 0);

        MemoryRamIndexBuilder {
            max_doc: alloc_len,
            max_bytes,
            approx_bytes: fixed_cols_bytes,
            purpose_keywords: purpose_keywords
                .into_iter()
                .map(|k| k.to_lowercase())
                .filter(|k| !k.is_empty())
                .collect(),
            postings_data: Vec::new(),
            gram_ranges: HashMap::new(),
            present: vec![0; alloc_len],
            memory_ids: vec![String::new(); alloc_len],
            type_names,
            type_lookup,
            type_id: vec![0; alloc_len],
            domain_names,
            domain_lookup,
            domain_id: vec![0; alloc_len],
            cluster_names,
            cluster_lookup,
            cluster_id: vec![0; alloc_len],
            source_page_lookup: HashMap::new(),
            source_page_next: 1,
            source_page_id: vec![0; alloc_len],
            subject_lookup: HashMap::new(),
            subject_next: 1,
            doc_subjects: vec![Vec::new(); alloc_len],
            confidence: vec![0.0; alloc_len],
            authority: vec![0.0; alloc_len],
            base_importance: vec![0.0; alloc_len],
            reinforcement: vec![0.0; alloc_len],
            updated_us: vec![i64::MIN; alloc_len],
            ttl_days: vec![365.0; alloc_len],
            updated_rank: vec![0.0; alloc_len],
            validity_code: vec![0; alloc_len],
            purpose_hit: vec![0; alloc_len],
            stored_score: vec![0.0; alloc_len],
            flags: vec![0; alloc_len],
            live_doc_count: 0,
            dynamic_docs: Vec::new(),
            finished: false,
            over_budget,
        }
    }

    pub fn add_grams(&mut self, py: Python<'_>, rows: Vec<(String, Vec<u8>)>) -> bool {
        py.detach(|| {
            if self.over_budget || self.approx_bytes > self.max_bytes {
                return false;
            }
            for (gram, blob) in rows {
                if blob.len() % 4 != 0 || gram.len() > u16::MAX as usize {
                    continue;
                }
                let count = blob.len() / 4;
                // Account for decoded postings u32 + arena entry (~16 bytes + gram len)
                let add_bytes = count * 4 + 16 + gram.len();
                if self.approx_bytes + add_bytes > self.max_bytes {
                    return false;
                }
                let offset = self.postings_data.len() as u32;
                self.postings_data.reserve(count);
                for chunk in blob.chunks_exact(4) {
                    self.postings_data.push(u32::from_le_bytes([
                        chunk[0], chunk[1], chunk[2], chunk[3],
                    ]));
                }
                self.gram_ranges.insert(gram, (offset, count as u32));
                self.approx_bytes += add_bytes;
            }
            true
        })
    }

    /// Parse raw JSON rows in parallel using Rayon and populate dense doc columns.
    /// Input tuple: `(doc, memory_id, memory_type, effective_domain, effective_cluster, updated_rank, raw_json_bytes)`
    pub fn add_raw_docs(
        &mut self,
        py: Python<'_>,
        rows: Vec<(u32, String, String, String, String, f64, Vec<u8>)>,
    ) -> PyResult<bool> {
        if self.over_budget || self.approx_bytes > self.max_bytes {
            return Ok(false);
        }
        let keywords = self.purpose_keywords.clone();
        let parsed: Result<Vec<ParsedDoc>, ()> = py.detach(|| {
            rows.into_par_iter()
                .map(|(doc, memory_id, memory_type, domain, cluster, updated_rank, raw)| {
                    let p: RawMemoryPayload = serde_json::from_slice(&raw).map_err(|_| ())?;
                    let has_conf = p.confidence.is_some();
                    let has_ev = p.evidence_ids.is_some();
                    let has_supersession_bases = p.supersession_bases.is_some();
                    let base_imp_val = p
                        .base_importance_score
                        .as_ref()
                        .or(p.importance_score.as_ref());
                    let base_imp = json_as_unit_f64(base_imp_val, 0.55);
                    let mt = memory_type.to_ascii_lowercase();
                    let dom = domain.to_ascii_lowercase();
                    let clu = cluster.to_ascii_lowercase();

                    let conf = json_as_unit_f64(p.confidence.as_ref(), 0.72);
                    let auth = json_as_unit_f64(p.authority_score.as_ref(), 0.65);
                    let reinf_cnt = json_as_i64(p.reinforcement_count.as_ref(), 0).max(0) as f64;
                    let reinf = (1.0f64 + reinf_cnt).ln() / 8.0f64.ln();
                    let reinf = if reinf > 1.0 { 1.0 } else { reinf };

                    let default_ttl = default_ttl_for_type(&mt);
                    let raw_ttl = match p.ttl_days.as_ref() {
                        None | Some(serde_json::Value::Null) => default_ttl,
                        Some(_) => {
                            let val = json_as_f64(p.ttl_days.as_ref(), default_ttl);
                            if val > 0.0 && val.is_finite() {
                                val
                            } else {
                                default_ttl
                            }
                        }
                    };
                    let ttl_days = if raw_ttl >= 1.0 { raw_ttl } else { 1.0 };

                    let sort_us = p.updated_at.as_deref().and_then(parse_iso_utc_micros);
                    let updated_us = sort_us
                        .or_else(|| p.created_at.as_deref().and_then(parse_iso_utc_micros))
                        .unwrap_or(i64::MIN);
                    let effective_rank = match sort_us {
                        Some(us) => (us as f64) / 1_000_000.0,
                        None => updated_rank,
                    };

                    let ev_is_none = matches!(p.evidence_ids, None | Some(None));
                    let needs_py = json_is_truthy_nonnull(&p.valid_from)
                        || json_is_truthy_nonnull(&p.valid_to)
                        || json_is_truthy_nonnull(&p.review_after)
                        || has_supersession_bases
                        || (has_ev && ev_is_none);

                    let raw_vcode =
                        validity_code_from_str(&p.validity_state.as_deref().unwrap_or("active").to_ascii_lowercase());
                    let vcode = if needs_py {
                        raw_vcode
                    } else {
                        infer_static_validity_code(&p, raw_vcode)
                    };

                    let mut purpose_hit = 0u8;
                    if !keywords.is_empty() {
                        let text_l = p.text.as_deref().unwrap_or("").to_lowercase();
                        let key_l = p.memory_key.as_deref().unwrap_or("").to_lowercase();
                        for kw in &keywords {
                            if text_l.contains(kw) || key_l.contains(kw) {
                                purpose_hit = 1;
                                break;
                            }
                        }
                    }

                    let stored_score = json_as_f64_preserve_nonfinite(p.memory_score.as_ref(), 0.0);
                    let source_page_key = p.source_page.as_deref().map(source_basename_no_ext).unwrap_or_default();
                    let subjects = match p.subject_entity_ids {
                        Some(StringOrVec::One(s)) => vec![s],
                        Some(StringOrVec::Many(vec)) => vec
                            .into_iter()
                            .filter_map(|v| v.as_str().map(|s| s.to_string()))
                            .collect(),
                        None => Vec::new(),
                    };

                    let mut flags = 0u8;
                    if has_conf || vcode != raw_vcode {
                        flags |= FLAG_HAS_CONFIDENCE;
                    }
                    if needs_py {
                        flags |= FLAG_NEEDS_PYTHON_EVAL;
                    }

                    Ok(ParsedDoc {
                        doc,
                        memory_id,
                        memory_type: mt,
                        domain: dom,
                        cluster: clu,
                        source_page_key,
                        subjects,
                        confidence: conf,
                        authority: auth,
                        base_importance: base_imp,
                        reinforcement: reinf,
                        updated_us,
                        ttl_days,
                        updated_rank: effective_rank,
                        validity_code: vcode,
                        purpose_hit,
                        stored_score,
                        flags,
                    })
                })
                .collect()
        });
        let parsed = match parsed {
            Ok(v) => v,
            Err(()) => return Ok(false),
        };

        for item in parsed {
            let idx = item.doc as usize;
            if idx >= self.max_doc {
                continue;
            }
            let add_bytes = item.memory_id.len() + item.subjects.len() * 4;
            if self.approx_bytes + add_bytes > self.max_bytes {
                return Ok(false);
            }
            self.approx_bytes += add_bytes;

            if self.present[idx] == 0 {
                self.present[idx] = 1;
                self.live_doc_count += 1;
            }
            self.memory_ids[idx] = item.memory_id;

            let tid = if let Some(&id) = self.type_lookup.get(&item.memory_type) {
                id
            } else {
                let id = self.type_names.len() as u8;
                self.type_names.push(item.memory_type.clone());
                self.type_lookup.insert(item.memory_type, id);
                id
            };
            self.type_id[idx] = tid;

            let did = if let Some(&id) = self.domain_lookup.get(&item.domain) {
                id
            } else {
                let id = self.domain_names.len() as u16;
                self.domain_names.push(item.domain.clone());
                self.domain_lookup.insert(item.domain, id);
                id
            };
            self.domain_id[idx] = did;

            let cid = if let Some(&id) = self.cluster_lookup.get(&item.cluster) {
                id
            } else {
                let id = self.cluster_names.len() as u16;
                self.cluster_names.push(item.cluster.clone());
                self.cluster_lookup.insert(item.cluster, id);
                id
            };
            self.cluster_id[idx] = cid;

            if !item.source_page_key.is_empty() {
                let spid = if let Some(&id) = self.source_page_lookup.get(&item.source_page_key) {
                    id
                } else {
                    let id = self.source_page_next;
                    self.source_page_next += 1;
                    self.source_page_lookup.insert(item.source_page_key, id);
                    id
                };
                self.source_page_id[idx] = spid;
            }

            if !item.subjects.is_empty() {
                let mut sids = Vec::with_capacity(item.subjects.len());
                for s in item.subjects {
                    let sid = if let Some(&id) = self.subject_lookup.get(&s) {
                        id
                    } else {
                        let id = self.subject_next;
                        self.subject_next += 1;
                        self.subject_lookup.insert(s, id);
                        id
                    };
                    sids.push(sid);
                }
                self.doc_subjects[idx] = sids;
            }

            self.confidence[idx] = item.confidence;
            self.authority[idx] = item.authority;
            self.base_importance[idx] = item.base_importance;
            self.reinforcement[idx] = item.reinforcement;
            self.updated_us[idx] = item.updated_us;
            self.ttl_days[idx] = item.ttl_days;
            self.updated_rank[idx] = item.updated_rank;
            self.validity_code[idx] = item.validity_code;
            self.purpose_hit[idx] = item.purpose_hit;
            self.stored_score[idx] = item.stored_score;
            self.flags[idx] = item.flags;
            if (item.flags & FLAG_NEEDS_PYTHON_EVAL) != 0 {
                self.dynamic_docs.push(item.doc);
            }
        }
        Ok(true)
    }

    pub fn finish(&mut self) -> PyResult<MemoryRamIndex> {
        if self.finished {
            return Err(pyo3::exceptions::PyRuntimeError::new_err(
                "MemoryRamIndexBuilder already finished",
            ));
        }
        self.finished = true;

        let mut subject_offsets = Vec::with_capacity(self.max_doc + 1);
        let mut subject_ids = Vec::new();
        for sids in std::mem::take(&mut self.doc_subjects) {
            subject_offsets.push(subject_ids.len() as u32);
            subject_ids.extend_from_slice(&sids);
        }
        subject_offsets.push(subject_ids.len() as u32);

        let raw_ids = std::mem::take(&mut self.memory_ids);
        let total_id_bytes: usize = raw_ids.iter().map(|s| s.len()).sum();
        let mut memory_id_bytes = Vec::with_capacity(total_id_bytes);
        let mut memory_id_offsets = Vec::with_capacity(self.max_doc + 1);
        for mid in raw_ids {
            memory_id_offsets.push(memory_id_bytes.len() as u32);
            memory_id_bytes.extend_from_slice(mid.as_bytes());
        }
        memory_id_offsets.push(memory_id_bytes.len() as u32);

        let raw_grams = std::mem::take(&mut self.gram_ranges);
        let mut sorted_grams: Vec<(String, (u32, u32))> = raw_grams.into_iter().collect();
        sorted_grams.sort_by(|a, b| a.0.as_bytes().cmp(b.0.as_bytes()));
        let total_gram_bytes: usize = sorted_grams.iter().map(|(g, _)| g.len()).sum();
        let mut gram_bytes = Vec::with_capacity(total_gram_bytes);
        let mut gram_entries = Vec::with_capacity(sorted_grams.len());
        for (gram, (p_off, p_len)) in sorted_grams {
            if gram.len() > u16::MAX as usize {
                continue;
            }
            let g_off = gram_bytes.len() as u32;
            let g_len = gram.len() as u16;
            gram_bytes.extend_from_slice(gram.as_bytes());
            gram_entries.push((g_off, g_len, p_off, p_len));
        }

        self.postings_data.shrink_to_fit();

        let mut data = MemoryRamData {
            max_doc: self.max_doc,
            live_doc_count: self.live_doc_count,
            postings_data: std::mem::take(&mut self.postings_data),
            gram_bytes,
            gram_entries,
            present: std::mem::take(&mut self.present),
            memory_id_bytes,
            memory_id_offsets,
            type_names: std::mem::take(&mut self.type_names),
            type_lookup: std::mem::take(&mut self.type_lookup),
            type_id: std::mem::take(&mut self.type_id),
            docs_by_type: Vec::new(),
            domain_names: std::mem::take(&mut self.domain_names),
            domain_lookup: std::mem::take(&mut self.domain_lookup),
            domain_id: std::mem::take(&mut self.domain_id),
            domain_counts: Vec::new(),
            cluster_names: std::mem::take(&mut self.cluster_names),
            cluster_lookup: std::mem::take(&mut self.cluster_lookup),
            cluster_id: std::mem::take(&mut self.cluster_id),
            cluster_counts: Vec::new(),
            scope_counts: HashMap::new(),
            source_page_lookup: std::mem::take(&mut self.source_page_lookup),
            source_page_id: std::mem::take(&mut self.source_page_id),
            subject_lookup: std::mem::take(&mut self.subject_lookup),
            subject_offsets,
            subject_ids,
            confidence: std::mem::take(&mut self.confidence),
            authority: std::mem::take(&mut self.authority),
            base_importance: std::mem::take(&mut self.base_importance),
            reinforcement: std::mem::take(&mut self.reinforcement),
            updated_us: std::mem::take(&mut self.updated_us),
            ttl_days: std::mem::take(&mut self.ttl_days),
            updated_rank: std::mem::take(&mut self.updated_rank),
            validity_code: std::mem::take(&mut self.validity_code),
            purpose_hit: std::mem::take(&mut self.purpose_hit),
            stored_score: std::mem::take(&mut self.stored_score),
            flags: std::mem::take(&mut self.flags),
            dynamic_docs: std::mem::take(&mut self.dynamic_docs),
            byte_size: 0,
        };
        data.rebuild_scope_counts();
        data.byte_size = data.compute_resident_bytes();

        Ok(MemoryRamIndex {
            inner: Arc::new(data),
        })
    }
}

impl MemoryRamData {
    #[inline]
    fn in_scope(
        &self,
        doc: usize,
        domain_mask: Option<&[bool]>,
        cluster_id: Option<u16>,
    ) -> bool {
        if let Some(dmask) = domain_mask {
            let did = self.domain_id[doc] as usize;
            if did >= dmask.len() || !dmask[did] {
                return false;
            }
        }
        if let Some(cid) = cluster_id {
            if self.cluster_id[doc] != cid {
                return false;
            }
        }
        true
    }

    #[inline]
    fn current_score_and_hidden(&self, doc: usize, now_us: i64, purpose_boost: f64) -> (f64, bool) {
        let vcode = self.validity_code[doc];
        let hidden = is_hidden_validity(vcode);
        if (self.flags[doc] & FLAG_HAS_CONFIDENCE) == 0 {
            return (self.stored_score[doc], hidden);
        }
        let u_us = self.updated_us[doc];
        let freshness = if u_us == i64::MIN {
            0.55
        } else {
            // Match Python: age_days = max(0, (now - updated_at).days)
            // Floor division of microseconds diff by 86_400_000_000
            let age_days = if now_us <= u_us {
                0i64
            } else {
                (now_us - u_us) / 86_400_000_000
            };
            round4(0.5f64.powf((age_days as f64) / self.ttl_days[doc]))
        };
        let imp = (self.base_importance[doc]
            + if self.purpose_hit[doc] != 0 {
                purpose_boost
            } else {
                0.0
            })
        .min(1.0);
        let vf = VALIDITY_FACTORS[vcode as usize];
        let raw = (0.30 * self.confidence[doc]
            + 0.25 * freshness
            + 0.20 * self.authority[doc]
            + 0.15 * imp
            + 0.10 * self.reinforcement[doc])
            * vf;
        (round4(raw), hidden)
    }

    #[inline]
    fn entity_fact_status(
        &self,
        doc: usize,
        fact_type_id: Option<u8>,
        entity_page_id: u32,
        entity_subject_id: u32,
    ) -> u8 {
        // Returns:
        // 0 = non-fact or source/subject matched (definitely aligned, no text regex needed)
        // 1 = fact without source/subject match (Python must check _confident_name_mentions)
        if let Some(fid) = fact_type_id {
            if self.type_id[doc] != fid {
                return 0;
            }
        } else {
            return 0;
        }
        if entity_page_id != 0 && self.source_page_id[doc] == entity_page_id {
            return 0;
        }
        if entity_subject_id != 0 {
            let start = self.subject_offsets[doc] as usize;
            let end = self.subject_offsets[doc + 1] as usize;
            if self.subject_ids[start..end].contains(&entity_subject_id) {
                return 0;
            }
        }
        1
    }
}

#[pymethods]
impl MemoryRamIndex {
    pub fn ram_bytes(&self) -> usize {
        self.inner.byte_size
    }

    pub fn doc_count(&self) -> u32 {
        self.inner.live_doc_count
    }

    #[inline]
    pub fn gram_count(&self) -> usize {
        self.inner.gram_entries.len()
    }

    pub fn save_snapshot(&self, py: Python<'_>, path: &str, stamp: &Bound<'_, PyBytes>) -> PyResult<()> {
        let stamp_bytes = stamp.as_bytes().to_vec();
        let data = Arc::clone(&self.inner);
        py.detach(move || {
            let payload = data.encode();
            write_snapshot(path, MEMORY_SNAP_VERSION, &stamp_bytes, &payload)
        })
    }

    #[staticmethod]
    pub fn load_snapshot(py: Python<'_>, path: &str, expected_stamp: &Bound<'_, PyBytes>) -> Option<Self> {
        let expected = expected_stamp.as_bytes().to_vec();
        let path_owned = path.to_string();
        let decoded = py.detach(move || {
            let raw = read_snapshot(&path_owned, MEMORY_SNAP_VERSION, &expected)?;
            MemoryRamData::decode(&raw)
        })?;
        Some(Self {
            inner: Arc::new(decoded),
        })
    }

    pub fn dynamic_doc_count(&self) -> usize {
        self.inner.dynamic_docs.len()
    }

    /// Resolve lowercased domain aliases and optional cluster into compact scope IDs and doc count.
    #[pyo3(signature = (domains, cluster=None, tombstone_docs=None))]
    pub fn resolve_scope(
        &self,
        py: Python<'_>,
        domains: Vec<String>,
        cluster: Option<String>,
        tombstone_docs: Option<Vec<u32>>,
    ) -> (Option<Vec<u16>>, Option<u16>, bool, u32) {
        let data = Arc::clone(&self.inner);
        py.detach(move || {
            let dom_ids: Option<Vec<u16>> = if domains.is_empty() {
                None
            } else {
                let mut ids = Vec::new();
                for d in domains {
                    if let Some(&id) = data.domain_lookup.get(&d.to_ascii_lowercase()) {
                        ids.push(id);
                    }
                }
                if ids.is_empty() {
                    return (Some(Vec::new()), None, true, 0);
                }
                ids.sort_unstable();
                ids.dedup();
                Some(ids)
            };

            let clu_id: Option<u16> = if let Some(c) = cluster {
                let lc = c.to_ascii_lowercase();
                if !lc.is_empty() {
                    match data.cluster_lookup.get(&lc) {
                        Some(&id) => Some(id),
                        None => return (dom_ids, None, true, 0),
                    }
                } else {
                    None
                }
            } else {
                None
            };

            let mut count: u32 = match (&dom_ids, clu_id) {
                (None, None) => data.live_doc_count,
                (Some(ids), None) => ids
                    .iter()
                    .filter_map(|&id| data.domain_counts.get(id as usize).copied())
                    .sum(),
                (None, Some(cid)) => data.cluster_counts.get(cid as usize).copied().unwrap_or(0),
                (Some(ids), Some(cid)) => ids
                    .iter()
                    .map(|&did| {
                        let key = ((did as u32) << 16) | (cid as u32);
                        data.scope_counts.get(&key).copied().unwrap_or(0)
                    })
                    .sum(),
            };
            if let Some(mut tombs) = tombstone_docs {
                if !tombs.is_empty() {
                    tombs.sort_unstable();
                    tombs.dedup();
                    let dmask_vec: Option<Vec<bool>> = dom_ids.as_ref().map(|ids| {
                        let mut m = vec![false; data.domain_names.len()];
                        for &id in ids {
                            if (id as usize) < m.len() {
                                m[id as usize] = true;
                            }
                        }
                        m
                    });
                    let dmask_opt = dmask_vec.as_deref();
                    for doc in tombs {
                        let idx = doc as usize;
                        if idx < data.max_doc
                            && data.present[idx] != 0
                            && data.in_scope(idx, dmask_opt, clu_id)
                        {
                            count = count.saturating_sub(1);
                        }
                    }
                }
            }
            (dom_ids, clu_id, false, count)
        })
    }

    /// Intersect bigram posting lists in RAM and return matching live doc IDs.
    #[pyo3(signature = (bigrams, domain_ids=None, cluster_id=None))]
    pub fn intersect_bigrams(
        &self,
        py: Python<'_>,
        bigrams: Vec<String>,
        domain_ids: Option<Vec<u16>>,
        cluster_id: Option<u16>,
    ) -> Vec<u32> {
        let data = Arc::clone(&self.inner);
        py.detach(move || {
            if bigrams.is_empty() {
                return Vec::new();
            }
            let mut slices: Vec<&[u32]> = Vec::with_capacity(bigrams.len());
            for b in &bigrams {
                match data.lookup_gram(b) {
                    Some((off, len)) if len > 0 => {
                        let start = off as usize;
                        slices.push(&data.postings_data[start..start + len as usize]);
                    }
                    _ => return Vec::new(),
                }
            }
            slices.sort_by_key(|s| s.len());

            let dmask_vec: Option<Vec<bool>> = domain_ids.map(|ids| {
                let mut m = vec![false; data.domain_names.len()];
                for id in ids {
                    if (id as usize) < m.len() {
                        m[id as usize] = true;
                    }
                }
                m
            });
            let dmask_opt = dmask_vec.as_deref();

            let mut current: Vec<u32> = Vec::with_capacity(slices[0].len());
            let mut doc = 0u32;
            for &val in slices[0] {
                doc = doc.wrapping_add(val >> 4);
                let idx = doc as usize;
                if idx < data.max_doc
                    && data.present[idx] != 0
                    && (val & 0x0F) != 0
                    && data.in_scope(idx, dmask_opt, cluster_id)
                {
                    current.push(doc);
                }
            }
            if current.is_empty() {
                return current;
            }

            let mut next_docs: Vec<u32> = Vec::with_capacity(current.len());
            for slice in &slices[1..] {
                next_docs.clear();
                let mut d = 0u32;
                let mut pos = 0usize;
                for &val in *slice {
                    d = d.wrapping_add(val >> 4);
                    while pos < current.len() && current[pos] < d {
                        pos += 1;
                    }
                    if pos >= current.len() {
                        break;
                    }
                    if current[pos] == d && (val & 0x0F) != 0 {
                        next_docs.push(d);
                        pos += 1;
                    }
                }
                std::mem::swap(&mut current, &mut next_docs);
                if current.is_empty() {
                    return current;
                }
            }
            current
        })
    }

    /// Execute multi-window operational memory ranking in RAM.
    ///
    /// Returns: `(df_map, total_docs, window_candidates, dynamic_docs_in_scope, dynamic_rel)`
    /// Each entry in `window_candidates[w]` is `(memory_id, needs_entity_text_check)` where
    /// `needs_entity_text_check` is `false` unless `fact_entity_mode` is true and the doc is
    /// a `fact` whose `source_page` / `subject_entity_ids` didn't already confirm alignment.
    #[allow(clippy::too_many_arguments)]
    #[pyo3(signature = (
        short_terms,
        long_term_postings,
        all_terms,
        total_docs,
        domain_ids,
        cluster_id,
        windows,
        now_us,
        purpose_boost,
        fact_entity_page=None,
        fact_entity_id=None,
        fact_entity_mode=false,
        tombstone_docs=None,
        delta_df=None,
        delta_total=0
    ))]
    pub fn search_windows(
        &self,
        py: Python<'_>,
        short_terms: Vec<String>,
        long_term_postings: Vec<(String, Vec<(u32, u8)>)>,
        all_terms: Vec<String>,
        total_docs: u32,
        domain_ids: Option<Vec<u16>>,
        cluster_id: Option<u16>,
        windows: Vec<(usize, bool, Option<Vec<String>>)>,
        now_us: i64,
        purpose_boost: f64,
        fact_entity_page: Option<String>,
        fact_entity_id: Option<String>,
        fact_entity_mode: bool,
        tombstone_docs: Option<Vec<u32>>,
        delta_df: Option<HashMap<String, u32>>,
        delta_total: u32,
    ) -> PyResult<Py<PyTuple>> {
        let data = Arc::clone(&self.inner);
        let effective_total = total_docs.saturating_add(delta_total);
        let (df_map, window_results, dyn_docs, dyn_rel, fact_overflow, nonfinite_score) = py.detach(move || {
            let mut df_map: HashMap<String, u32> = HashMap::with_capacity(all_terms.len());
            if effective_total == 0 || windows.iter().all(|(k, _, _)| *k == 0) {
                return (
                    df_map,
                    vec![Vec::<(String, bool)>::new(); windows.len()],
                    Vec::<u32>::new(),
                    HashMap::<u32, f64>::new(),
                    false,
                    false,
                );
            }
            let tomb_set: Option<std::collections::HashSet<u32>> = tombstone_docs.and_then(|v| {
                if v.is_empty() {
                    None
                } else {
                    Some(v.into_iter().collect())
                }
            });
            let is_tomb = |doc: u32| -> bool {
                tomb_set.as_ref().is_some_and(|s| s.contains(&doc))
            };

            let dmask_vec: Option<Vec<bool>> = domain_ids.map(|ids| {
                let mut m = vec![false; data.domain_names.len()];
                for id in ids {
                    if (id as usize) < m.len() {
                        m[id as usize] = true;
                    }
                }
                m
            });
            let dmask_opt = dmask_vec.as_deref();

            // 1. Accumulate postings in exact `all_terms` order for identical IEEE-754 addition.
            let long_map: HashMap<String, Vec<(u32, u8)>> = long_term_postings.into_iter().collect();
            let short_set: std::collections::HashSet<&str> =
                short_terms.iter().map(|s| s.as_str()).collect();

            let mut total_raw_postings: usize = 0;
            if !all_terms.is_empty() {
                for term in &all_terms {
                    if term.is_empty() {
                        continue;
                    }
                    if short_set.contains(term.as_str()) {
                        if let Some((_, len)) = data.lookup_gram(term) {
                            total_raw_postings = total_raw_postings.saturating_add(len as usize);
                        }
                    } else if let Some(postings) = long_map.get(term) {
                        total_raw_postings = total_raw_postings.saturating_add(postings.len());
                    }
                }
            }
            let use_sparse = !all_terms.is_empty() && total_raw_postings < (data.max_doc / 4);

            let mut dense_scores: Vec<f64> = if use_sparse {
                Vec::new()
            } else {
                vec![0.0f64; data.max_doc]
            };
            let mut dense_touched_flag: Vec<u8> = if use_sparse {
                Vec::new()
            } else {
                vec![0u8; data.max_doc]
            };
            let mut sparse_scores: HashMap<u32, f64> = if use_sparse {
                HashMap::with_capacity(total_raw_postings.max(16))
            } else {
                HashMap::new()
            };
            let mut touched_docs: Vec<u32> = Vec::with_capacity(if use_sparse {
                total_raw_postings.min(4096)
            } else {
                4096
            });
            let mut term_weights: Vec<(u32, u32)> = Vec::with_capacity(1024);

            for term in &all_terms {
                if term.is_empty() {
                    continue;
                }
                term_weights.clear();
                if short_set.contains(term.as_str()) {
                    if let Some((off, len)) = data.lookup_gram(term) {
                        let slice = &data.postings_data[off as usize..(off + len) as usize];
                        let mut doc = 0u32;
                        for &val in slice {
                            doc = doc.wrapping_add(val >> 4);
                            let idx = doc as usize;
                            let mask = (val & 0x0F) as usize;
                            if mask > 0
                                && idx < data.max_doc
                                && data.present[idx] != 0
                                && !is_tomb(doc)
                                && data.in_scope(idx, dmask_opt, cluster_id)
                            {
                                let w = FIELD_WEIGHTS[mask];
                                if w > 0 {
                                    term_weights.push((doc, w));
                                }
                            }
                        }
                    }
                } else if let Some(postings) = long_map.get(term) {
                    for &(doc, mask) in postings {
                        let idx = doc as usize;
                        let m = (mask & 0x0F) as usize;
                        if m > 0
                            && idx < data.max_doc
                            && data.present[idx] != 0
                            && !is_tomb(doc)
                            && data.in_scope(idx, dmask_opt, cluster_id)
                        {
                            let w = FIELD_WEIGHTS[m];
                            if w > 0 {
                                term_weights.push((doc, w));
                            }
                        }
                    }
                }

                // Deduplicate/fold consecutive same-doc entries if any (postings are ordered by doc).
                let mut df = 0u32;
                let mut folded_idx = 0usize;
                for i in 0..term_weights.len() {
                    let (d, w) = term_weights[i];
                    if folded_idx > 0 && term_weights[folded_idx - 1].0 == d {
                        term_weights[folded_idx - 1].1 += w;
                    } else {
                        term_weights[folded_idx] = (d, w);
                        folded_idx += 1;
                        df += 1;
                    }
                }
                term_weights.truncate(folded_idx);
                let extra_df = delta_df
                    .as_ref()
                    .and_then(|m| m.get(term.as_str()).copied())
                    .unwrap_or(0);
                let combined_df = df.saturating_add(extra_df);
                df_map.insert(term.clone(), combined_df);

                let factor = idf_weight(combined_df, effective_total);
                if factor <= 0.0 {
                    continue;
                }
                if use_sparse {
                    for &(d, w) in &term_weights {
                        let delta = factor * (w as f64);
                        match sparse_scores.entry(d) {
                            std::collections::hash_map::Entry::Vacant(e) => {
                                touched_docs.push(d);
                                e.insert(delta);
                            }
                            std::collections::hash_map::Entry::Occupied(mut e) => {
                                *e.get_mut() += delta;
                            }
                        }
                    }
                } else {
                    for &(d, w) in &term_weights {
                        let idx = d as usize;
                        if dense_touched_flag[idx] == 0 {
                            dense_touched_flag[idx] = 1;
                            touched_docs.push(d);
                        }
                        dense_scores[idx] += factor * (w as f64);
                    }
                }
            }

            // 2. Per-type relevance bonus (constant per memory_type)
            let mut type_weights = vec![0.0f64; data.type_names.len()];
            let mut any_type_weight = false;
            for (tid, tname) in data.type_names.iter().enumerate() {
                if tname.is_empty() {
                    continue;
                }
                let mut tw = 0.0f64;
                for term in &all_terms {
                    if term.is_empty() {
                        continue;
                    }
                    if tname.contains(term.as_str()) {
                        let df = df_map.get(term).copied().unwrap_or(0);
                        tw += idf_weight(df, effective_total);
                    }
                }
                type_weights[tid] = tw;
                if tw > 0.0 {
                    any_type_weight = true;
                }
            }

            let score_of = |doc_u32: u32| -> f64 {
                if use_sparse {
                    sparse_scores.get(&doc_u32).copied().unwrap_or(0.0)
                } else {
                    dense_scores[doc_u32 as usize]
                }
            };

            // 3. Collect in-scope dynamic docs (those carrying valid_from/valid_to/review_after/supersession_bases)
            let mut dyn_docs = Vec::new();
            let mut dyn_rel = HashMap::new();
            for &d in &data.dynamic_docs {
                let idx = d as usize;
                if data.present[idx] != 0 && !is_tomb(d) && data.in_scope(idx, dmask_opt, cluster_id) {
                    dyn_docs.push(d);
                    let r = score_of(d) + type_weights[data.type_id[idx] as usize];
                    if r > 0.0 || all_terms.is_empty() {
                        dyn_rel.insert(d, round4(r));
                    }
                }
            }

            // 4. Resolve entity identity hints if fact_entity_mode
            let fact_type_id = data.type_lookup.get("fact").copied();
            let entity_page_id = fact_entity_page
                .as_deref()
                .and_then(|s| data.source_page_lookup.get(s).copied())
                .unwrap_or(0);
            let entity_subject_id = fact_entity_id
                .as_deref()
                .and_then(|s| data.subject_lookup.get(s).copied())
                .unwrap_or(0);

            // Prepare allowed_type masks per window
            let win_type_masks: Vec<Option<Vec<bool>>> = windows
                .iter()
                .map(|(_, _, allowed)| {
                    allowed.as_ref().map(|names| {
                        let mut m = vec![false; data.type_names.len()];
                        for name in names {
                            if let Some(&tid) = data.type_lookup.get(&name.to_ascii_lowercase()) {
                                m[tid as usize] = true;
                            }
                        }
                        m
                    })
                })
                .collect();

            let full_scan_needed = all_terms.is_empty();
            let mut heaps: Vec<BinaryHeap<RankedHeapItem<'_>>> = windows
                .iter()
                .map(|(k, _, _)| BinaryHeap::with_capacity((*k).min(1024) + 1))
                .collect();
            let mut unconfirmed_lists: Vec<Vec<RankedHeapItem<'_>>> = if fact_entity_mode {
                (0..windows.len()).map(|_| Vec::new()).collect()
            } else {
                Vec::new()
            };
            let mut fact_overflow = false;
            let mut nonfinite_score = false;
            const FACT_UNCONFIRMED_CAP: usize = 2000;

            let mut visit_all = |doc: usize| {
                if is_tomb(doc as u32) || (data.flags[doc] & FLAG_NEEDS_PYTHON_EVAL) != 0 {
                    return;
                }
                let tid = data.type_id[doc] as usize;
                let total_rel = round4(score_of(doc as u32) + type_weights[tid]);
                if total_rel <= 0.0 && !all_terms.is_empty() {
                    return;
                }
                let (mem_score, hidden) = data.current_score_and_hidden(doc, now_us, purpose_boost);
                if !mem_score.is_finite() || !data.stored_score[doc].is_finite() {
                    nonfinite_score = true;
                    return;
                }
                let mem_id = data.memory_id_str(doc);
                let u_rank = data.updated_rank[doc];
                let needs_text_check = fact_entity_mode
                    && data.entity_fact_status(
                        doc,
                        fact_type_id,
                        entity_page_id,
                        entity_subject_id,
                    ) != 0;

                for (w_idx, &(win_k, include_history, _)) in windows.iter().enumerate() {
                    if win_k == 0 || (!include_history && hidden) {
                        continue;
                    }
                    if let Some(ref tmask) = win_type_masks[w_idx] {
                        if !tmask[tid] {
                            continue;
                        }
                    }
                    let item = RankedHeapItem {
                        item: HeapItem {
                            total_rel,
                            mem_score,
                            updated_rank: u_rank,
                            doc: doc as u32,
                        },
                        memory_id: mem_id,
                    };
                    if needs_text_check {
                        unconfirmed_lists[w_idx].push(item);
                    } else {
                        let heap = &mut heaps[w_idx];
                        if heap.len() < win_k {
                            heap.push(item);
                        } else if let Some(worst) = heap.peek() {
                            if item < *worst {
                                heap.pop();
                                heap.push(item);
                            }
                        }
                    }
                }
            };

            if full_scan_needed {
                for doc in 0..data.max_doc {
                    if data.present[doc] != 0 && data.in_scope(doc, dmask_opt, cluster_id) {
                        visit_all(doc);
                    }
                }
            } else if any_type_weight {
                // Visit only term-matched docs plus in-scope docs whose memory_type matched a query term,
                // avoiding an O(max_doc) scan on substring hits like "a", "de", or "preference".
                let mut type_extra: usize = 0;
                for (tid, &tw) in type_weights.iter().enumerate() {
                    if tw > 0.0 {
                        if let Some(docs) = data.docs_by_type.get(tid) {
                            type_extra = type_extra.saturating_add(docs.len());
                        }
                    }
                }
                if touched_docs.len().saturating_add(type_extra) >= data.max_doc {
                    for doc in 0..data.max_doc {
                        if data.present[doc] != 0 && data.in_scope(doc, dmask_opt, cluster_id) {
                            visit_all(doc);
                        }
                    }
                } else {
                    let mut candidates: Vec<u32> = Vec::with_capacity(touched_docs.len() + type_extra);
                    candidates.extend_from_slice(&touched_docs);
                    for (tid, &tw) in type_weights.iter().enumerate() {
                        if tw > 0.0 {
                            if let Some(docs) = data.docs_by_type.get(tid) {
                                for &d in docs {
                                    if data.in_scope(d as usize, dmask_opt, cluster_id) {
                                        candidates.push(d);
                                    }
                                }
                            }
                        }
                    }
                    candidates.sort_unstable();
                    candidates.dedup();
                    for d in candidates {
                        visit_all(d as usize);
                    }
                }
            } else {
                for &d in &touched_docs {
                    visit_all(d as usize);
                }
            }

            let mut window_results = Vec::with_capacity(windows.len());
            for (w_idx, heap) in heaps.into_iter().enumerate() {
                let win_k = windows[w_idx].0;
                let mut combined: Vec<(RankedHeapItem<'_>, bool)> = Vec::new();
                if fact_entity_mode {
                    let heap_full = heap.len() >= win_k && win_k > 0;
                    let mut surviving = Vec::new();
                    if let Some(worst) = heap.peek() {
                        for item in unconfirmed_lists[w_idx].drain(..) {
                            if !heap_full || item < *worst {
                                surviving.push(item);
                            }
                        }
                    } else {
                        surviving = std::mem::take(&mut unconfirmed_lists[w_idx]);
                    }
                    if surviving.len() > FACT_UNCONFIRMED_CAP {
                        fact_overflow = true;
                        window_results.push(Vec::new());
                        continue;
                    }
                    for item in heap.into_vec() {
                        combined.push((item, false));
                    }
                    for item in surviving {
                        combined.push((item, true));
                    }
                } else {
                    for item in heap.into_vec() {
                        combined.push((item, false));
                    }
                }
                combined.sort_unstable_by(|a, b| a.0.cmp(&b.0));
                let mut out = Vec::with_capacity(combined.len());
                for (entry, needs_check) in combined {
                    out.push((entry.memory_id.to_string(), needs_check));
                }
                window_results.push(out);
            }

            (df_map, window_results, dyn_docs, dyn_rel, fact_overflow, nonfinite_score)
        });

        if nonfinite_score {
            return Err(pyo3::exceptions::PyValueError::new_err(
                "Non-finite scoped memory score has no supported ranking",
            ));
        }

        let obj = PyTuple::new(
            py,
            &[
                df_map.into_pyobject(py)?.into_any(),
                effective_total.into_pyobject(py)?.into_any(),
                window_results.into_pyobject(py)?.into_any(),
                dyn_docs.into_pyobject(py)?.into_any(),
                dyn_rel.into_pyobject(py)?.into_any(),
                fact_overflow.into_pyobject(py)?.to_owned().into_any(),
            ],
        )?;
        Ok(obj.unbind())
    }
}
