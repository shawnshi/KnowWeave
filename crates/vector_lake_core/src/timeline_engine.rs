use std::cmp::Ordering;
use std::collections::{HashMap, HashSet};
use std::sync::Arc;

use pyo3::prelude::*;
use pyo3::types::PyBytes;
use rayon::prelude::*;

use crate::bin_codec::{read_snapshot, sha256_hex_24, sha256_hex_64, write_snapshot, BinReader, BinWriter};

const TIMELINE_SNAP_VERSION: u32 = 2;

#[inline]
fn is_leap_year(y: i32) -> bool {
    (y % 4 == 0 && y % 100 != 0) || (y % 400 == 0)
}

#[inline]
fn days_in_month(y: i32, m: u32) -> Option<u32> {
    match m {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => Some(31),
        4 | 6 | 9 | 11 => Some(30),
        2 => Some(if is_leap_year(y) { 29 } else { 28 }),
        _ => None,
    }
}

#[inline]
fn valid_ymd(y: i32, m: u32, d: u32) -> bool {
    if !(1..=9999).contains(&y) {
        return false;
    }
    matches!(days_in_month(y, m), Some(max_d) if d >= 1 && d <= max_d)
}

#[inline]
pub fn timeline_date_order(value: Option<&str>) -> Option<String> {
    let text = value.unwrap_or("");
    let b = text.as_bytes();
    // Exact YYYY-MM-DD
    if b.len() == 10 && b[4] == b'-' && b[7] == b'-' {
        if let (Ok(ys), Ok(ms), Ok(ds)) = (
            text[0..4].parse::<i32>(),
            text[5..7].parse::<u32>(),
            text[8..10].parse::<u32>(),
        ) {
            if b[0..4].iter().all(|c| c.is_ascii_digit())
                && b[5..7].iter().all(|c| c.is_ascii_digit())
                && b[8..10].iter().all(|c| c.is_ascii_digit())
                && valid_ymd(ys, ms, ds)
            {
                return Some(format!("{:04}-{:02}-{:02}", ys, ms, ds));
            }
            return if text.is_empty() { None } else { Some(text.to_string()) };
        }
    }
    // (\d{4})(?:-(\d{2}|Q[1-4]|H[12]))?
    if b.len() >= 4 && b[0..4].iter().all(|c| c.is_ascii_digit()) {
        if let Ok(year) = text[0..4].parse::<i32>() {
            if b.len() == 4 {
                if let Some(last_d) = days_in_month(year, 12) {
                    if valid_ymd(year, 12, last_d) {
                        return Some(format!("{:04}-12-{:02}", year, last_d));
                    }
                }
            } else if b.len() == 7 && b[4] == b'-' {
                let p = &text[5..7];
                let month_opt = match p.as_bytes() {
                    [b'Q', q @ b'1'..=b'4'] => Some(((q - b'0') as u32) * 3),
                    [b'H', h @ b'1'..=b'2'] => Some(((h - b'0') as u32) * 6),
                    [d0, d1] if d0.is_ascii_digit() && d1.is_ascii_digit() => {
                        p.parse::<u32>().ok()
                    }
                    _ => None,
                };
                if let Some(month) = month_opt {
                    if let Some(last_d) = days_in_month(year, month) {
                        if valid_ymd(year, month, last_d) {
                            return Some(format!("{:04}-{:02}-{:02}", year, month, last_d));
                        }
                    }
                }
            }
        }
    }
    if text.is_empty() {
        None
    } else {
        Some(text.to_string())
    }
}

/// Exact ASCII case-insensitive SQLite LIKE matcher (`%` = 0+ chars, `_` = 1 char).
fn sqlite_like_match(haystack: &str, pattern: &str) -> bool {
    let h: Vec<char> = haystack.chars().collect();
    let p: Vec<char> = pattern.chars().collect();
    let (hlen, plen) = (h.len(), p.len());
    let (mut hi, mut pi) = (0usize, 0usize);
    let mut star_pi: Option<usize> = None;
    let mut match_hi = 0usize;

    while hi < hlen {
        if pi < plen && (p[pi] == '_' || p[pi].to_ascii_lowercase() == h[hi].to_ascii_lowercase()) {
            hi += 1;
            pi += 1;
        } else if pi < plen && p[pi] == '%' {
            star_pi = Some(pi);
            match_hi = hi;
            pi += 1;
        } else if let Some(sp) = star_pi {
            pi = sp + 1;
            match_hi += 1;
            hi = match_hi;
        } else {
            return false;
        }
    }
    while pi < plen && p[pi] == '%' {
        pi += 1;
    }
    pi == plen
}

struct TimelineRow {
    id: String,
    event_date: Option<String>,
    order_key: Option<String>,
    action: String,
    action_lower: String,
    description: String,
    description_lower: String,
    entity_id: String,
    entity_id_lower: String,
    entity_title: String,
    entity_title_lower: String,
    source_file: String,
}

struct TimelineIndexData {
    rows: Vec<TimelineRow>,
    order_coarse: Vec<u32>,
    order_raw: Vec<u32>,
    action_coarse: HashMap<String, Vec<u32>>,
    action_raw: HashMap<String, Vec<u32>>,
    has_coarse: bool,
}

#[pyclass]
pub struct TimelineRamIndex {
    inner: Arc<TimelineIndexData>,
}

impl TimelineRamIndex {
    fn sort_indices(rows: &[TimelineRow], use_coarse_order: bool) -> Vec<u32> {
        let mut order: Vec<u32> = (0..rows.len() as u32).collect();
        order.sort_by(|&ia, &ib| {
            let a = &rows[ia as usize];
            let b = &rows[ib as usize];
            let ka = if use_coarse_order { a.order_key.as_deref() } else { a.event_date.as_deref() };
            let kb = if use_coarse_order { b.order_key.as_deref() } else { b.event_date.as_deref() };
            match (ka, kb) {
                (Some(sa), Some(sb)) => sb.cmp(sa),
                (Some(_), None) => Ordering::Less,
                (None, Some(_)) => Ordering::Greater,
                (None, None) => Ordering::Equal,
            }
            .then_with(|| a.id.cmp(&b.id))
        });
        order
    }

    fn build_action_buckets(rows: &[TimelineRow], order: &[u32]) -> HashMap<String, Vec<u32>> {
        let mut buckets: HashMap<String, Vec<u32>> = HashMap::new();
        for &idx in order {
            let act = &rows[idx as usize].action_lower;
            if let Some(bucket) = buckets.get_mut(act) {
                bucket.push(idx);
            } else {
                buckets.insert(act.clone(), vec![idx]);
            }
        }
        buckets
    }

    fn build_row(
        id: String,
        event_date: Option<String>,
        action: String,
        description: String,
        entity_id: String,
        entity_title: String,
        source_file: String,
    ) -> TimelineRow {
        let order_key = timeline_date_order(event_date.as_deref());
        TimelineRow {
            id,
            event_date,
            order_key,
            action_lower: action.to_ascii_lowercase(),
            action,
            description_lower: description.to_ascii_lowercase(),
            description,
            entity_id_lower: entity_id.to_ascii_lowercase(),
            entity_id,
            entity_title_lower: entity_title.to_ascii_lowercase(),
            entity_title,
            source_file,
        }
    }

    fn encode_data(data: &TimelineIndexData) -> Vec<u8> {
        let mut w = BinWriter::with_capacity(data.rows.len() * 200 + 16);
        w.write_bool(data.has_coarse);
        w.write_u32(data.rows.len() as u32);
        for r in &data.rows {
            w.write_str(&r.id);
            w.write_opt_str(r.event_date.as_deref());
            w.write_opt_str(r.order_key.as_deref());
            w.write_str(&r.action);
            w.write_str(&r.description);
            w.write_str(&r.entity_id);
            w.write_str(&r.entity_title);
            w.write_str(&r.source_file);
        }
        w.write_vec_u32(&data.order_coarse);
        w.write_vec_u32(&data.order_raw);
        w.into_vec()
    }

    fn decode_data(raw: &[u8]) -> Option<TimelineIndexData> {
        let mut rd = BinReader::new(raw);
        let has_coarse = rd.read_bool()?;
        let n = rd.read_u32()? as usize;
        let mut rows = Vec::with_capacity(n);
        for _ in 0..n {
            let id = rd.read_str()?;
            let event_date = rd.read_opt_str()?;
            let order_key = rd.read_opt_str()?;
            let action = rd.read_str()?;
            let description = rd.read_str()?;
            let entity_id = rd.read_str()?;
            let entity_title = rd.read_str()?;
            let source_file = rd.read_str()?;
            rows.push(TimelineRow {
                id,
                event_date,
                order_key,
                action_lower: action.to_ascii_lowercase(),
                action,
                description_lower: description.to_ascii_lowercase(),
                description,
                entity_id_lower: entity_id.to_ascii_lowercase(),
                entity_id,
                entity_title_lower: entity_title.to_ascii_lowercase(),
                entity_title,
                source_file,
            });
        }
        let order_coarse = rd.read_vec_u32()?;
        let order_raw = rd.read_vec_u32()?;
        if !rd.finished()
            || order_coarse.len() != rows.len()
            || order_raw.len() != rows.len()
            || order_coarse.iter().any(|&i| (i as usize) >= rows.len())
            || order_raw.iter().any(|&i| (i as usize) >= rows.len())
        {
            return None;
        }
        let action_coarse = Self::build_action_buckets(&rows, &order_coarse);
        let action_raw = Self::build_action_buckets(&rows, &order_raw);
        Some(TimelineIndexData {
            rows,
            order_coarse,
            order_raw,
            action_coarse,
            action_raw,
            has_coarse,
        })
    }
}

#[pymethods]
impl TimelineRamIndex {
    #[new]
    pub fn new(
        py: Python<'_>,
        rows: Vec<(
            String,
            Option<String>,
            String,
            String,
            String,
            String,
            String,
        )>,
        has_coarse: bool,
    ) -> Self {
        let data = py.detach(move || {
            let built_rows: Vec<TimelineRow> = rows
                .into_iter()
                .map(|(id, dt, act, desc, eid, etitle, src)| {
                    Self::build_row(id, dt, act, desc, eid, etitle, src)
                })
                .collect();
            let order_raw = Self::sort_indices(&built_rows, false);
            let order_coarse = Self::sort_indices(&built_rows, true);
            let action_coarse = Self::build_action_buckets(&built_rows, &order_coarse);
            let action_raw = Self::build_action_buckets(&built_rows, &order_raw);
            TimelineIndexData {
                rows: built_rows,
                order_coarse,
                order_raw,
                action_coarse,
                action_raw,
                has_coarse,
            }
        });
        Self {
            inner: Arc::new(data),
        }
    }

    #[pyo3(signature = (entity_name=None, action=None, limit=10, use_coarse=None))]
    pub fn query(
        &self,
        py: Python<'_>,
        entity_name: Option<&str>,
        action: Option<&str>,
        limit: usize,
        use_coarse: Option<bool>,
    ) -> Vec<(Option<String>, String, String, String, String, String)> {
        let data = Arc::clone(&self.inner);
        let entity_owned = entity_name.map(|s| s.to_string());
        let action_owned = action.map(|s| s.to_string());
        py.detach(move || {
            let max_out = limit.max(1);
            let coarse = use_coarse.unwrap_or(data.has_coarse);
            let order: &[u32] = if coarse {
                &data.order_coarse
            } else {
                &data.order_raw
            };

            let ent_filter = entity_owned.as_deref().filter(|s| !s.is_empty());
            let ent_wildcard = ent_filter.is_some_and(|s| s.contains('%') || s.contains('_'));
            let ent_pattern = ent_filter.map(|s| {
                let low = s.to_ascii_lowercase();
                if ent_wildcard {
                    format!("%{}%", low)
                } else {
                    low
                }
            });

            let act_clean = action_owned.as_deref().map(|s| s.trim()).filter(|s| !s.is_empty());
            let act_is_like =
                act_clean.is_some_and(|s| s.contains('%') || s.contains('*') || s.contains('?'));
            let act_pattern = act_clean.map(|s| {
                let low = s.to_ascii_lowercase();
                if act_is_like {
                    format!("%{}%", low.replace('*', "%"))
                } else {
                    low
                }
            });

            let candidate_indices: &[u32] = if let (Some(ref apat), false) = (&act_pattern, act_is_like) {
                let buckets = if coarse {
                    &data.action_coarse
                } else {
                    &data.action_raw
                };
                match buckets.get(apat.as_str()) {
                    Some(b) => b.as_slice(),
                    None => return Vec::new(),
                }
            } else {
                order
            };

            let mut out = Vec::with_capacity(max_out.min(64));
            for &idx in candidate_indices {
                let row = &data.rows[idx as usize];
                if let Some(ref pat) = ent_pattern {
                    let matched = if ent_wildcard {
                        sqlite_like_match(&row.entity_id_lower, pat)
                            || sqlite_like_match(&row.entity_title_lower, pat)
                            || sqlite_like_match(&row.description_lower, pat)
                    } else {
                        let p = pat.as_str();
                        row.entity_id_lower.contains(p)
                            || row.entity_title_lower.contains(p)
                            || row.description_lower.contains(p)
                    };
                    if !matched {
                        continue;
                    }
                }
                if let Some(ref apat) = act_pattern {
                    if act_is_like && !sqlite_like_match(&row.action_lower, apat) {
                        continue;
                    }
                }
                out.push((
                    row.event_date.clone(),
                    row.action.clone(),
                    row.description.clone(),
                    row.entity_id.clone(),
                    row.entity_title.clone(),
                    row.source_file.clone(),
                ));
                if out.len() >= max_out {
                    break;
                }
            }
            out
        })
    }

    pub fn len(&self) -> usize {
        self.inner.rows.len()
    }

    pub fn has_coarse(&self) -> bool {
        self.inner.has_coarse
    }

    pub fn save_snapshot(&self, py: Python<'_>, path: &str, stamp: &Bound<'_, PyBytes>) -> PyResult<()> {
        let data = Arc::clone(&self.inner);
        let path_owned = path.to_string();
        let stamp_owned = stamp.as_bytes().to_vec();
        py.detach(move || {
            let payload = Self::encode_data(&data);
            write_snapshot(&path_owned, TIMELINE_SNAP_VERSION, &stamp_owned, &payload)
        })
    }

    #[staticmethod]
    pub fn load_snapshot(py: Python<'_>, path: &str, expected_stamp: &Bound<'_, PyBytes>) -> Option<Self> {
        let path_owned = path.to_string();
        let expected = expected_stamp.as_bytes().to_vec();
        let decoded = py.detach(move || {
            let raw = read_snapshot(&path_owned, TIMELINE_SNAP_VERSION, &expected)?;
            Self::decode_data(&raw)
        })?;
        Some(Self {
            inner: Arc::new(decoded),
        })
    }
}

#[inline]
fn extract_day_prefix(text: &str) -> Option<&str> {
    let mut trimmed = text.trim_start();
    let b = trimmed.as_bytes();
    if b.len() >= 12 && b[0] == b'[' && b[5] == b'-' && b[8] == b'-' && b[11] == b']' {
        if b[1..5].iter().all(|c| c.is_ascii_digit())
            && b[6..8].iter().all(|c| c.is_ascii_digit())
            && b[9..11].iter().all(|c| c.is_ascii_digit())
        {
            trimmed = &trimmed[1..11];
            return Some(trimmed);
        }
    }
    None
}

#[inline]
fn extract_coarse_prefix(text: &str) -> Option<&str> {
    let trimmed = text.trim_start();
    let b = trimmed.as_bytes();
    if !b.starts_with(b"[") {
        return None;
    }
    let close = trimmed[1..].find(']')? + 1;
    let inner = &trimmed[1..close];
    let ib = inner.as_bytes();
    if ib.len() == 4 && ib.iter().all(|c| c.is_ascii_digit()) {
        return Some(inner);
    }
    if ib.len() == 7 && ib[4] == b'-' && ib[0..4].iter().all(|c| c.is_ascii_digit()) {
        match &ib[5..7] {
            [b'Q', q @ b'1'..=b'4'] => {
                let _ = q;
                return Some(inner);
            }
            [b'H', h @ b'1'..=b'2'] => {
                let _ = h;
                return Some(inner);
            }
            [b'0', b'1'..=b'9'] | [b'1', b'0'..=b'2'] => return Some(inner),
            _ => {}
        }
    }
    None
}

#[inline]
fn extract_text_tag(text: &str) -> &str {
    let trimmed = text.trim_start();
    if !trimmed.starts_with('[') {
        return "";
    }
    let Some(close1) = trimmed[1..].find(']') else {
        return "";
    };
    let date_inner = &trimmed[1..1 + close1];
    let is_date = extract_day_prefix(&format!("[{}]", date_inner)).is_some()
        || extract_coarse_prefix(&format!("[{}]", date_inner)).is_some();
    if !is_date {
        return "";
    }
    let after1 = trimmed[1 + close1 + 1..].trim_start();
    if !after1.starts_with('[') {
        return "";
    }
    let Some(close2) = after1[1..].find(']') else {
        return "";
    };
    let tag = &after1[1..1 + close2];
    if (1..=40).contains(&tag.chars().count()) && !tag.contains('\n') {
        tag.trim()
    } else {
        ""
    }
}

#[inline]
fn py_str_scalar(v: &serde_json::Value) -> String {
    match v {
        serde_json::Value::String(s) => s.clone(),
        serde_json::Value::Bool(true) => "True".to_string(),
        serde_json::Value::Bool(false) => "False".to_string(),
        serde_json::Value::Number(n) => n.to_string(),
        serde_json::Value::Null => "None".to_string(),
        other => other.to_string(),
    }
}

#[inline]
fn truthy_str(v: Option<&serde_json::Value>) -> Option<String> {
    match v {
        None | Some(serde_json::Value::Null) => None,
        Some(serde_json::Value::Bool(false)) => None,
        Some(serde_json::Value::String(s)) if s.is_empty() => None,
        Some(serde_json::Value::Array(a)) if a.is_empty() => None,
        Some(serde_json::Value::Object(m)) if m.is_empty() => None,
        Some(serde_json::Value::Number(n)) if n.as_i64() == Some(0) || n.as_f64() == Some(0.0) => None,
        Some(other) => Some(py_str_scalar(other)),
    }
}

#[inline]
fn parse_str_or_list(v: Option<&serde_json::Value>) -> Vec<String> {
    match v {
        None | Some(serde_json::Value::Null) | Some(serde_json::Value::Bool(false)) => Vec::new(),
        Some(serde_json::Value::String(s)) if s.is_empty() => Vec::new(),
        Some(serde_json::Value::String(s)) => vec![s.clone()],
        Some(serde_json::Value::Array(arr)) => arr.iter().map(py_str_scalar).collect(),
        _ => Vec::new(),
    }
}

#[inline]
fn is_day_precision(s: &str) -> bool {
    let b = s.as_bytes();
    b.len() == 10
        && b[4] == b'-'
        && b[7] == b'-'
        && b[0..4].iter().all(|c| c.is_ascii_digit())
        && b[5..7].iter().all(|c| c.is_ascii_digit())
        && b[8..10].iter().all(|c| c.is_ascii_digit())
}

#[pyfunction]
pub fn fast_timeline_parity(
    py: Python<'_>,
    claim_rows: Vec<(String, Option<String>, String)>,
    event_rows: Vec<(
        String,
        Option<String>,
        Option<String>,
        Option<String>,
        Option<String>,
        Option<String>,
        Option<String>,
        Option<String>,
        Option<String>,
        Option<String>,
    )>,
    entity_titles: HashMap<String, String>,
) -> PyResult<Option<(usize, usize, usize, usize, usize, usize)>> {
    py.detach(move || {
        let mut actual_map: HashMap<String, usize> = HashMap::with_capacity(event_rows.len());
        for (idx, row) in event_rows.iter().enumerate() {
            actual_map.insert(row.0.clone(), idx);
        }

        struct ComputedEvent {
            id: String,
            claim_id: String,
            event_date: Option<String>,
            event_date_source: String,
            action: String,
            sentiment: String,
            description: String,
            entity_id: String,
            entity_title: String,
            source_file: String,
            is_coarse: bool,
        }

        let computed: Result<Vec<ComputedEvent>, ()> = claim_rows
            .par_iter()
            .map(|(claim_id, claim_text_opt, data_json)| {
                let claim_text = claim_text_opt.as_deref().ok_or(())?;
                let data: serde_json::Value = serde_json::from_str(data_json).map_err(|_| ())?;
                let obj = data.as_object().ok_or(())?;
                let temporal = truthy_str(obj.get("temporal_anchor"));
                let ev_date_field = truthy_str(obj.get("event_date"));
                if matches!(obj.get("temporal_anchor"), Some(serde_json::Value::Object(_)) | Some(serde_json::Value::Array(_)))
                    || matches!(obj.get("event_date"), Some(serde_json::Value::Object(_)) | Some(serde_json::Value::Array(_)))
                    || matches!(obj.get("action"), Some(serde_json::Value::Object(_)) | Some(serde_json::Value::Array(_)))
                    || matches!(obj.get("event_tag"), Some(serde_json::Value::Object(_)) | Some(serde_json::Value::Array(_)))
                    || matches!(obj.get("sentiment"), Some(serde_json::Value::Object(_)) | Some(serde_json::Value::Array(_)))
                {
                    return Err(());
                }
                let stable = temporal
                    .or(ev_date_field)
                    .or_else(|| extract_day_prefix(claim_text).map(|s| s.to_string()));
                let event_date = stable
                    .clone()
                    .or_else(|| extract_coarse_prefix(claim_text).map(|s| s.to_string()));
                let event_date_source = match event_date.as_deref() {
                    None | Some("") => "unknown".to_string(),
                    Some(d) if is_day_precision(d) => "day".to_string(),
                    Some(_) => "coarse".to_string(),
                };
                let entities = parse_str_or_list(obj.get("subject_entity_ids"));
                let sources = parse_str_or_list(obj.get("source_ids"));
                let entity_id = entities.first().cloned().unwrap_or_default();
                let entity_title = entities
                    .iter()
                    .map(|item| {
                        entity_titles
                            .get(item)
                            .map(|s| s.as_str())
                            .unwrap_or(item.as_str())
                    })
                    .collect::<Vec<_>>()
                    .join(", ");
                let source_file = sources.join(", ");
                let action = truthy_str(obj.get("action"))
                    .or_else(|| truthy_str(obj.get("event_tag")))
                    .or_else(|| {
                        let t = extract_text_tag(claim_text);
                        if t.is_empty() {
                            None
                        } else {
                            Some(t.to_string())
                        }
                    })
                    .or_else(|| truthy_str(obj.get("claim_type")))
                    .unwrap_or_else(|| "timeline-event".to_string());
                let sentiment = truthy_str(obj.get("sentiment")).unwrap_or_else(|| "neutral".to_string());

                let id_input = format!(
                    "{}\0{}\0{}",
                    claim_id,
                    stable.as_deref().unwrap_or(""),
                    claim_text
                );
                let id = sha256_hex_24(id_input.as_bytes());
                let is_coarse = event_date.is_some() && event_date_source == "coarse";
                Ok(ComputedEvent {
                    id,
                    claim_id: claim_id.clone(),
                    event_date,
                    event_date_source,
                    action,
                    sentiment,
                    description: claim_text.to_string(),
                    entity_id,
                    entity_title,
                    source_file,
                    is_coarse,
                })
            })
            .collect();

        let Ok(events) = computed else {
            return Ok(None);
        };

        let mut expected_ids: HashSet<&str> = HashSet::with_capacity(events.len());
        let mut mismatches = 0usize;
        let mut coarse = 0usize;
        for ev in &events {
            expected_ids.insert(&ev.id);
            if ev.is_coarse {
                coarse += 1;
            }
            if let Some(&idx) = actual_map.get(&ev.id) {
                let row = &event_rows[idx];
                let differs = row.1.as_deref() != Some(ev.claim_id.as_str())
                    || row.2.as_deref() != ev.event_date.as_deref()
                    || row.3.as_deref() != Some(ev.event_date_source.as_str())
                    || row.4.as_deref() != Some(ev.action.as_str())
                    || row.5.as_deref() != Some(ev.sentiment.as_str())
                    || row.6.as_deref() != Some(ev.description.as_str())
                    || row.7.as_deref() != Some(ev.entity_id.as_str())
                    || row.8.as_deref() != Some(ev.entity_title.as_str())
                    || row.9.as_deref() != Some(ev.source_file.as_str());
                if differs {
                    mismatches += 1;
                }
            }
        }
        let missing = expected_ids
            .iter()
            .filter(|id| !actual_map.contains_key(**id))
            .count();
        let extra = actual_map
            .keys()
            .filter(|id| !expected_ids.contains(id.as_str()))
            .count();

        Ok(Some((
            expected_ids.len(),
            actual_map.len(),
            missing,
            extra,
            mismatches,
            coarse,
        )))
    })
}

#[pyfunction]
pub fn fast_timeline_fingerprint(
    py: Python<'_>,
    claim_rows: Vec<(String, String, Option<String>)>,
    event_rows: Vec<(
        String,
        Option<String>,
        Option<String>,
        Option<String>,
        Option<String>,
        Option<String>,
        Option<String>,
        Option<String>,
        Option<String>,
        Option<String>,
    )>,
    entity_rows: Vec<(String, Option<String>)>,
) -> String {
    py.detach(move || {
        let mut buf = Vec::with_capacity(claim_rows.len() * 128 + event_rows.len() * 128 + 1024);
        buf.extend_from_slice(b"timeline-health-v4\0");
        buf.extend_from_slice(&(claim_rows.len() as u64).to_le_bytes());
        for (cid, ctext, cfields) in &claim_rows {
            buf.extend_from_slice(&(cid.len() as u32).to_le_bytes());
            buf.extend_from_slice(cid.as_bytes());
            buf.extend_from_slice(&(ctext.len() as u32).to_le_bytes());
            buf.extend_from_slice(ctext.as_bytes());
            match cfields {
                Some(s) => {
                    buf.push(1);
                    buf.extend_from_slice(&(s.len() as u32).to_le_bytes());
                    buf.extend_from_slice(s.as_bytes());
                }
                None => buf.push(0),
            }
        }
        buf.extend_from_slice(&(event_rows.len() as u64).to_le_bytes());
        for (id, a, b, c, d, e, f, g, h, i) in &event_rows {
            buf.extend_from_slice(&(id.len() as u32).to_le_bytes());
            buf.extend_from_slice(id.as_bytes());
            for opt in [a, b, c, d, e, f, g, h, i] {
                match opt {
                    Some(s) => {
                        buf.push(1);
                        buf.extend_from_slice(&(s.len() as u32).to_le_bytes());
                        buf.extend_from_slice(s.as_bytes());
                    }
                    None => buf.push(0),
                }
            }
        }
        buf.extend_from_slice(&(entity_rows.len() as u64).to_le_bytes());
        for (eid, ename) in &entity_rows {
            buf.extend_from_slice(&(eid.len() as u32).to_le_bytes());
            buf.extend_from_slice(eid.as_bytes());
            match ename {
                Some(s) => {
                    buf.push(1);
                    buf.extend_from_slice(&(s.len() as u32).to_le_bytes());
                    buf.extend_from_slice(s.as_bytes());
                }
                None => buf.push(0),
            }
        }
        sha256_hex_64(&buf)
    })
}
