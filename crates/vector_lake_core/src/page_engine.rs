use pyo3::prelude::*;
use pyo3::types::PyBytes;
use rayon::prelude::*;
use std::cmp::Ordering;
use std::collections::HashMap;
use std::sync::Arc;

use crate::bin_codec::{read_snapshot, write_snapshot, BinReader, BinWriter};

const PAGE_SNAP_VERSION: u32 = 1;
const BM25_K1: f64 = 1.2;
const BM25_B: f64 = 0.75;

#[inline]
fn fold_unicode61_char(ch: char) -> char {
    if ch.is_ascii() {
        return ch.to_ascii_lowercase();
    }
    match ch {
        '\u{00C0}'..='\u{00C5}' | '\u{00E0}'..='\u{00E5}' => 'a',
        '\u{00C7}' | '\u{00E7}' => 'c',
        '\u{00C8}'..='\u{00CB}' | '\u{00E8}'..='\u{00EB}' => 'e',
        '\u{00CC}'..='\u{00CF}' | '\u{00EC}'..='\u{00EF}' => 'i',
        '\u{00D1}' | '\u{00F1}' => 'n',
        '\u{00D2}'..='\u{00D6}' | '\u{00D8}' | '\u{00F2}'..='\u{00F6}' | '\u{00F8}' => 'o',
        '\u{00D9}'..='\u{00DC}' | '\u{00F9}'..='\u{00FC}' => 'u',
        '\u{00DD}' | '\u{00FD}' | '\u{00FF}' => 'y',
        _ => ch.to_lowercase().next().unwrap_or(ch),
    }
}

#[inline]
fn is_fts_token_char(ch: char) -> bool {
    ch.is_alphanumeric()
}

/// Compact Porter1 stemmer matching SQLite FTS5 `porter` behavior on ASCII words >= 3 chars.
fn porter_stem_ascii(word: &str) -> String {
    let b = word.as_bytes();
    if b.len() < 3 || !b.iter().all(|c| c.is_ascii_lowercase()) {
        return word.to_string();
    }
    let mut w = b.to_vec();

    #[inline]
    fn is_cons(w: &[u8], i: usize) -> bool {
        match w[i] {
            b'a' | b'e' | b'i' | b'o' | b'u' => false,
            b'y' => i == 0 || !is_cons(w, i - 1),
            _ => true,
        }
    }

    fn measure(w: &[u8]) -> usize {
        let mut n = 0usize;
        let mut i = 0usize;
        let len = w.len();
        while i < len && is_cons(w, i) {
            i += 1;
        }
        while i < len {
            while i < len && !is_cons(w, i) {
                i += 1;
            }
            if i >= len {
                break;
            }
            while i < len && is_cons(w, i) {
                i += 1;
            }
            n += 1;
        }
        n
    }

    fn has_vowel(w: &[u8]) -> bool {
        (0..w.len()).any(|i| !is_cons(w, i))
    }

    fn double_cons(w: &[u8]) -> bool {
        let l = w.len();
        l >= 2 && w[l - 1] == w[l - 2] && is_cons(w, l - 1)
    }

    fn cvc(w: &[u8]) -> bool {
        let l = w.len();
        l >= 3
            && is_cons(w, l - 1)
            && !is_cons(w, l - 2)
            && is_cons(w, l - 3)
            && !matches!(w[l - 1], b'w' | b'x' | b'y')
    }

    fn ends(w: &[u8], suf: &[u8]) -> bool {
        w.ends_with(suf)
    }

    fn replace_if_m0(w: &mut Vec<u8>, suf: &[u8], rep: &[u8]) -> bool {
        if ends(w, suf) {
            let stem_len = w.len() - suf.len();
            if measure(&w[..stem_len]) > 0 {
                w.truncate(stem_len);
                w.extend_from_slice(rep);
            }
            return true;
        }
        false
    }

    fn replace_if_m1(w: &mut Vec<u8>, suf: &[u8], rep: &[u8]) -> bool {
        if ends(w, suf) {
            let stem_len = w.len() - suf.len();
            if measure(&w[..stem_len]) > 1 {
                w.truncate(stem_len);
                w.extend_from_slice(rep);
            }
            return true;
        }
        false
    }

    // Step 1a
    if ends(&w, b"sses") {
        w.truncate(w.len() - 2);
    } else if ends(&w, b"ies") {
        w.truncate(w.len() - 2);
    } else if !ends(&w, b"ss") && ends(&w, b"s") {
        w.pop();
    }

    // Step 1b
    let mut step1b_extra = false;
    if ends(&w, b"eed") {
        let stem_len = w.len() - 3;
        if measure(&w[..stem_len]) > 0 {
            w.pop();
        }
    } else if ends(&w, b"ed") {
        let stem_len = w.len() - 2;
        if has_vowel(&w[..stem_len]) {
            w.truncate(stem_len);
            step1b_extra = true;
        }
    } else if ends(&w, b"ing") {
        let stem_len = w.len() - 3;
        if has_vowel(&w[..stem_len]) {
            w.truncate(stem_len);
            step1b_extra = true;
        }
    }
    if step1b_extra {
        if ends(&w, b"at") || ends(&w, b"bl") || ends(&w, b"iz") {
            w.push(b'e');
        } else if double_cons(&w) && !matches!(w[w.len() - 1], b'l' | b's' | b'z') {
            w.pop();
        } else if measure(&w) == 1 && cvc(&w) {
            w.push(b'e');
        }
    }

    // Step 1c
    if ends(&w, b"y") {
        let stem_len = w.len() - 1;
        if has_vowel(&w[..stem_len]) {
            w[stem_len] = b'i';
        }
    }

    // Step 2
    let step2: &[(&[u8], &[u8])] = &[
        (b"ational", b"ate"),
        (b"tional", b"tion"),
        (b"enci", b"ence"),
        (b"anci", b"ance"),
        (b"izer", b"ize"),
        (b"abli", b"able"),
        (b"alli", b"al"),
        (b"entli", b"ent"),
        (b"eli", b"e"),
        (b"ousli", b"ous"),
        (b"ization", b"ize"),
        (b"ation", b"ate"),
        (b"ator", b"ate"),
        (b"alism", b"al"),
        (b"iveness", b"ive"),
        (b"fulness", b"ful"),
        (b"ousness", b"ous"),
        (b"aliti", b"al"),
        (b"iviti", b"ive"),
        (b"biliti", b"ble"),
    ];
    for &(suf, rep) in step2 {
        if replace_if_m0(&mut w, suf, rep) {
            break;
        }
    }

    // Step 3
    let step3: &[(&[u8], &[u8])] = &[
        (b"icate", b"ic"),
        (b"ative", b""),
        (b"alize", b"al"),
        (b"iciti", b"ic"),
        (b"ical", b"ic"),
        (b"ful", b""),
        (b"ness", b""),
    ];
    for &(suf, rep) in step3 {
        if replace_if_m0(&mut w, suf, rep) {
            break;
        }
    }

    // Step 4
    let step4: &[&[u8]] = &[
        b"al", b"ance", b"ence", b"er", b"ic", b"able", b"ible", b"ant", b"ement", b"ment", b"ent",
        b"ou", b"ism", b"ate", b"iti", b"ous", b"ive", b"ize",
    ];
    let mut handled4 = false;
    for &suf in step4 {
        if replace_if_m1(&mut w, suf, b"") {
            handled4 = true;
            break;
        }
    }
    if !handled4 && ends(&w, b"ion") {
        let stem_len = w.len() - 3;
        if stem_len > 0 && matches!(w[stem_len - 1], b's' | b't') && measure(&w[..stem_len]) > 1 {
            w.truncate(stem_len);
        }
    }

    // Step 5a
    if ends(&w, b"e") {
        let stem_len = w.len() - 1;
        let m = measure(&w[..stem_len]);
        if m > 1 || (m == 1 && !cvc(&w[..stem_len])) {
            w.pop();
        }
    }
    // Step 5b
    if measure(&w) > 1 && double_cons(&w) && w.ends_with(b"l") {
        w.pop();
    }

    String::from_utf8(w).unwrap_or_else(|_| word.to_string())
}

fn tokenize_into(text: &str, use_porter: bool, counts: &mut HashMap<String, u32>, total_tokens: &mut u32) {
    let mut buf = String::new();
    for ch in text.chars() {
        if is_fts_token_char(ch) {
            buf.push(fold_unicode61_char(ch));
        } else if !buf.is_empty() {
            let tok = if use_porter {
                porter_stem_ascii(&buf)
            } else {
                buf.clone()
            };
            *counts.entry(tok).or_insert(0) += 1;
            *total_tokens += 1;
            buf.clear();
        }
    }
    if !buf.is_empty() {
        let tok = if use_porter {
            porter_stem_ascii(&buf)
        } else {
            buf
        };
        *counts.entry(tok).or_insert(0) += 1;
        *total_tokens += 1;
    }
}

fn normalize_single_query_term(term: &str, use_porter: bool) -> Option<String> {
    let mut out = Vec::new();
    let mut buf = String::new();
    for ch in term.chars() {
        if is_fts_token_char(ch) {
            // Non-ASCII non-CJK letters (e.g. uncommon diacritics) fall back to SQLite for safety.
            if !ch.is_ascii() && !('\u{4E00}'..='\u{9FFF}').contains(&ch) {
                return None;
            }
            buf.push(fold_unicode61_char(ch));
        } else if !buf.is_empty() {
            out.push(if use_porter {
                porter_stem_ascii(&buf)
            } else {
                buf.clone()
            });
            buf.clear();
        }
    }
    if !buf.is_empty() {
        out.push(if use_porter {
            porter_stem_ascii(&buf)
        } else {
            buf
        });
    }
    if out.len() == 1 {
        Some(out.into_iter().next().unwrap())
    } else {
        None
    }
}

struct PageRamData {
    use_porter: bool,
    num_docs: usize,
    avg_dl: f64,
    doc_len: Vec<u32>,
    doc_keys: Vec<String>,
    doc_titles: Vec<String>,
    doc_summaries: Vec<String>,
    in_page_nodes: Vec<u8>,
    history_hidden: Vec<u8>,
    domain_lookup: HashMap<String, u16>,
    domain_id: Vec<u16>,
    cluster_lookup: HashMap<String, u16>,
    cluster_id: Vec<u16>,
    postings_doc: Vec<u32>,
    postings_tf: Vec<u32>,
    term_ranges: HashMap<String, (u32, u32)>,
}

impl PageRamData {
    fn encode(&self) -> Vec<u8> {
        let mut w = BinWriter::with_capacity(8 * 1024 * 1024);
        w.write_bool(self.use_porter);
        w.write_u32(self.num_docs as u32);
        w.write_f64(self.avg_dl);
        w.write_vec_u32(&self.doc_len);
        w.write_vec_str(&self.doc_keys);
        w.write_vec_str(&self.doc_titles);
        w.write_vec_str(&self.doc_summaries);
        w.write_vec_u8(&self.in_page_nodes);
        w.write_vec_u8(&self.history_hidden);

        w.write_u32(self.domain_lookup.len() as u32);
        for (k, &v) in &self.domain_lookup {
            w.write_str(k);
            w.write_u16(v);
        }
        w.write_vec_u16(&self.domain_id);

        w.write_u32(self.cluster_lookup.len() as u32);
        for (k, &v) in &self.cluster_lookup {
            w.write_str(k);
            w.write_u16(v);
        }
        w.write_vec_u16(&self.cluster_id);

        w.write_vec_u32(&self.postings_doc);
        w.write_vec_u32(&self.postings_tf);
        w.write_u32(self.term_ranges.len() as u32);
        for (term, &(off, len)) in &self.term_ranges {
            w.write_str(term);
            w.write_u32(off);
            w.write_u32(len);
        }
        w.into_vec()
    }

    fn decode(raw: &[u8]) -> Option<Self> {
        let mut r = BinReader::new(raw);
        let use_porter = r.read_bool()?;
        let num_docs = r.read_u32()? as usize;
        let avg_dl = r.read_f64()?;
        let doc_len = r.read_vec_u32()?;
        let doc_keys = r.read_vec_str()?;
        let doc_titles = r.read_vec_str()?;
        let doc_summaries = r.read_vec_str()?;
        let in_page_nodes = r.read_vec_u8()?;
        let history_hidden = r.read_vec_u8()?;

        let dom_n = r.read_u32()? as usize;
        let mut domain_lookup = HashMap::with_capacity(dom_n);
        for _ in 0..dom_n {
            let k = r.read_str()?;
            let v = r.read_u16()?;
            domain_lookup.insert(k, v);
        }
        let domain_id = r.read_vec_u16()?;

        let clu_n = r.read_u32()? as usize;
        let mut cluster_lookup = HashMap::with_capacity(clu_n);
        for _ in 0..clu_n {
            let k = r.read_str()?;
            let v = r.read_u16()?;
            cluster_lookup.insert(k, v);
        }
        let cluster_id = r.read_vec_u16()?;

        let postings_doc = r.read_vec_u32()?;
        let postings_tf = r.read_vec_u32()?;
        if postings_doc.len() != postings_tf.len() {
            return None;
        }
        let term_n = r.read_u32()? as usize;
        let mut term_ranges = HashMap::with_capacity(term_n);
        for _ in 0..term_n {
            let k = r.read_str()?;
            let off = r.read_u32()?;
            let len = r.read_u32()?;
            if (off as usize).saturating_add(len as usize) > postings_doc.len() {
                return None;
            }
            term_ranges.insert(k, (off, len));
        }

        if !r.finished() {
            return None;
        }
        if doc_len.len() != num_docs
            || doc_keys.len() != num_docs
            || doc_titles.len() != num_docs
            || doc_summaries.len() != num_docs
            || in_page_nodes.len() != num_docs
            || history_hidden.len() != num_docs
            || domain_id.len() != num_docs
            || cluster_id.len() != num_docs
        {
            return None;
        }

        Some(Self {
            use_porter,
            num_docs,
            avg_dl,
            doc_len,
            doc_keys,
            doc_titles,
            doc_summaries,
            in_page_nodes,
            history_hidden,
            domain_lookup,
            domain_id,
            cluster_lookup,
            cluster_id,
            postings_doc,
            postings_tf,
            term_ranges,
        })
    }
}

#[pyclass]
pub struct PageRamIndex {
    inner: Arc<PageRamData>,
}

#[pymethods]
impl PageRamIndex {
    /// Build PageRamIndex from `(node_key, title, summary, text, domain_lower, cluster_lower, history_hidden, in_page_nodes)` rows.
    #[new]
    #[pyo3(signature = (rows, use_porter=false))]
    pub fn new(
        py: Python<'_>,
        rows: Vec<(String, String, String, String, String, String, bool, bool)>,
        use_porter: bool,
    ) -> Self {
        let data = py.detach(move || {
            let num_docs = rows.len();
            let tokenized: Vec<(HashMap<String, u32>, u32)> = rows
                .par_iter()
                .map(|(k, t, s, body, _, _, _, _)| {
                    let mut counts: HashMap<String, u32> = HashMap::with_capacity(64);
                    let mut total_toks = 0u32;
                    tokenize_into(k, use_porter, &mut counts, &mut total_toks);
                    tokenize_into(t, use_porter, &mut counts, &mut total_toks);
                    tokenize_into(s, use_porter, &mut counts, &mut total_toks);
                    tokenize_into(body, use_porter, &mut counts, &mut total_toks);
                    (counts, total_toks)
                })
                .collect();

            let mut doc_keys = Vec::with_capacity(num_docs);
            let mut doc_titles = Vec::with_capacity(num_docs);
            let mut doc_summaries = Vec::with_capacity(num_docs);
            let mut in_page_nodes = Vec::with_capacity(num_docs);
            let mut history_hidden = Vec::with_capacity(num_docs);
            let mut domain_lookup: HashMap<String, u16> = HashMap::new();
            let mut domain_id = Vec::with_capacity(num_docs);
            let mut cluster_lookup: HashMap<String, u16> = HashMap::new();
            let mut cluster_id = Vec::with_capacity(num_docs);

            domain_lookup.insert(String::new(), 0);
            cluster_lookup.insert(String::new(), 0);
            let mut next_dom = 1u16;
            let mut next_clu = 1u16;

            for (key, title, summary, _body, dom, clu, hidden, in_nodes) in rows {
                doc_keys.push(key);
                doc_titles.push(title);
                doc_summaries.push(summary);
                in_page_nodes.push(if in_nodes { 1 } else { 0 });
                history_hidden.push(if hidden { 1 } else { 0 });

                let did = if let Some(&id) = domain_lookup.get(&dom) {
                    id
                } else {
                    let id = next_dom;
                    next_dom = next_dom.saturating_add(1);
                    domain_lookup.insert(dom, id);
                    id
                };
                domain_id.push(did);

                let cid = if let Some(&id) = cluster_lookup.get(&clu) {
                    id
                } else {
                    let id = next_clu;
                    next_clu = next_clu.saturating_add(1);
                    cluster_lookup.insert(clu, id);
                    id
                };
                cluster_id.push(cid);
            }

            let mut doc_len = Vec::with_capacity(num_docs);
            let mut total_all_tokens: u64 = 0;
            let mut temp_postings: HashMap<String, Vec<(u32, u32)>> = HashMap::with_capacity(16384);

            for (doc_idx, (counts, total_toks)) in tokenized.into_iter().enumerate() {
                doc_len.push(total_toks);
                total_all_tokens += total_toks as u64;
                let doc_u32 = doc_idx as u32;
                for (tok, tf) in counts {
                    temp_postings.entry(tok).or_default().push((doc_u32, tf));
                }
            }

            let avg_dl = if num_docs > 0 {
                (total_all_tokens as f64 / num_docs as f64).max(1.0)
            } else {
                1.0
            };

            let total_entries: usize = temp_postings.values().map(|v| v.len()).sum();
            let mut postings_doc = Vec::with_capacity(total_entries);
            let mut postings_tf = Vec::with_capacity(total_entries);
            let mut term_ranges = HashMap::with_capacity(temp_postings.len());

            for (tok, list) in temp_postings {
                let offset = postings_doc.len() as u32;
                let len = list.len() as u32;
                for (doc_u32, tf) in list {
                    postings_doc.push(doc_u32);
                    postings_tf.push(tf);
                }
                term_ranges.insert(tok, (offset, len));
            }

            PageRamData {
                use_porter,
                num_docs,
                avg_dl,
                doc_len,
                doc_keys,
                doc_titles,
                doc_summaries,
                in_page_nodes,
                history_hidden,
                domain_lookup,
                domain_id,
                cluster_lookup,
                cluster_id,
                postings_doc,
                postings_tf,
                term_ranges,
            }
        });
        Self {
            inner: Arc::new(data),
        }
    }

    pub fn doc_count(&self) -> usize {
        self.inner.num_docs
    }

    pub fn term_count(&self) -> usize {
        self.inner.term_ranges.len()
    }

    /// Execute conjunction then rarer-half disjunction rescue with optional `page_index_nodes` scope filters.
    /// Returns `None` if any term cannot be safely represented as a single normalized FTS5 token (caller falls back to SQLite).
    #[pyo3(signature = (terms, limit=50, enforce_page_join=false, domain=None, cluster=None, include_history=true, rescue_term_probes=16, rescue_match_budget=1500))]
    pub fn search(
        &self,
        py: Python<'_>,
        terms: Vec<String>,
        limit: usize,
        enforce_page_join: bool,
        domain: Option<String>,
        cluster: Option<String>,
        include_history: bool,
        rescue_term_probes: usize,
        rescue_match_budget: usize,
    ) -> Option<Vec<(String, String, String, f64)>> {
        if terms.is_empty() || limit == 0 {
            return Some(Vec::new());
        }
        let data = &self.inner;
        let mut norm_terms = Vec::with_capacity(terms.len());
        for t in &terms {
            let tok = normalize_single_query_term(t, data.use_porter)?;
            norm_terms.push(tok);
        }

        let target_domain_id: Option<u16> = match domain.as_deref().map(str::trim) {
            Some(d) if !d.is_empty() => match data.domain_lookup.get(d) {
                Some(&id) => Some(id),
                None => return Some(Vec::new()),
            },
            _ => None,
        };
        let target_cluster_id: Option<u16> = match cluster.as_deref().map(str::trim) {
            Some(c) if !c.is_empty() => match data.cluster_lookup.get(c) {
                Some(&id) => Some(id),
                None => return Some(Vec::new()),
            },
            _ => None,
        };

        let data_arc = Arc::clone(&self.inner);
        let hits: Vec<(String, String, String, f64)> = py.detach(move || {
            let d = &data_arc;
            if d.num_docs == 0 {
                return Vec::new();
            }

            let allow_doc = |doc: usize| -> bool {
                if enforce_page_join && d.in_page_nodes[doc] == 0 {
                    return false;
                }
                if let Some(did) = target_domain_id {
                    if d.domain_id[doc] != did {
                        return false;
                    }
                }
                if let Some(cid) = target_cluster_id {
                    if d.cluster_id[doc] != cid {
                        return false;
                    }
                }
                if !include_history && d.history_hidden[doc] != 0 {
                    return false;
                }
                true
            };

            let n_docs = d.num_docs as f64;
            let avg_dl = d.avg_dl;
            let bm25_idf = |df: u32| -> f64 {
                let df_f = df as f64;
                let ratio = ((n_docs - df_f + 0.5) / (df_f + 0.5)).max(1e-6);
                let val = ratio.ln();
                if val > 1e-6 { val } else { 1e-6 }
            };

            // Collect posting slices for all normalized terms
            let mut slices: Vec<(&[u32], &[u32], f64)> = Vec::with_capacity(norm_terms.len());
            let mut all_present = true;
            for tok in &norm_terms {
                if let Some(&(off, len)) = d.term_ranges.get(tok) {
                    let s = off as usize;
                    let e = s + len as usize;
                    slices.push((&d.postings_doc[s..e], &d.postings_tf[s..e], bm25_idf(len)));
                } else {
                    all_present = false;
                    break;
                }
            }

            let mut scored: Vec<(u32, f64)> = Vec::new();

            if all_present && !slices.is_empty() {
                // Conjunction seeded from shortest posting list
                let mut min_idx = 0usize;
                for (i, s) in slices.iter().enumerate().skip(1) {
                    if s.0.len() < slices[min_idx].0.len() {
                        min_idx = i;
                    }
                }
                let (seed_docs, seed_tfs, seed_idf) = slices[min_idx];
                let mut cursors = vec![0usize; slices.len()];

                for (pos, &doc_u32) in seed_docs.iter().enumerate() {
                    let doc = doc_u32 as usize;
                    if !allow_doc(doc) {
                        continue;
                    }
                    let dl_norm = BM25_K1 * (1.0 - BM25_B + BM25_B * (d.doc_len[doc] as f64) / avg_dl);
                    let tf0 = seed_tfs[pos] as f64;
                    let mut score = -seed_idf * tf0 * (BM25_K1 + 1.0) / (tf0 + dl_norm);
                    let mut matched_all = true;

                    for (ti, &(docs, tfs, idf)) in slices.iter().enumerate() {
                        if ti == min_idx {
                            continue;
                        }
                        let mut idx = cursors[ti];
                        if idx < docs.len() && docs[idx] < doc_u32 {
                            // Exponential gallop then binary search on large jumps
                            if docs.len() - idx > 16 {
                                let rem = &docs[idx..];
                                match rem.binary_search(&doc_u32) {
                                    Ok(found) => idx += found,
                                    Err(ins) => idx += ins,
                                }
                            } else {
                                while idx < docs.len() && docs[idx] < doc_u32 {
                                    idx += 1;
                                }
                            }
                        }
                        cursors[ti] = idx;
                        if idx >= docs.len() || docs[idx] != doc_u32 {
                            matched_all = false;
                            break;
                        }
                        let tf = tfs[idx] as f64;
                        score -= idf * tf * (BM25_K1 + 1.0) / (tf + dl_norm);
                    }
                    if matched_all {
                        scored.push((doc_u32, score));
                    }
                }
            }

            // Disjunction rescue when conjunction finds 0 matches and multiple terms exist
            if scored.is_empty() && norm_terms.len() > 1 {
                let mut raw_entries: Vec<(usize, u32)> = norm_terms
                    .iter()
                    .enumerate()
                    .map(|(i, tok)| {
                        let df = d.term_ranges.get(tok).map(|r| r.1).unwrap_or(0);
                        (i, df)
                    })
                    .collect();

                let selected_indices: Vec<usize> =
                    if raw_entries.len() > 2 && raw_entries.len() <= rescue_term_probes {
                        raw_entries.sort_by(|a, b| a.1.cmp(&b.1).then_with(|| a.0.cmp(&b.0)));
                        let keep = (raw_entries.len() + 1) / 2;
                        let mut picked: Vec<usize> = Vec::with_capacity(keep);
                        let mut spent = 0usize;
                        for (orig_i, df) in raw_entries {
                            if picked.len() >= keep {
                                break;
                            }
                            let cost = df as usize;
                            if !picked.is_empty() && spent + cost > rescue_match_budget {
                                break;
                            }
                            picked.push(orig_i);
                            spent += cost;
                        }
                        picked.sort_unstable();
                        picked
                    } else {
                        (0..norm_terms.len()).collect()
                    };

                let mut acc: HashMap<u32, f64> = HashMap::with_capacity(1024);
                for orig_i in selected_indices {
                    let tok = &norm_terms[orig_i];
                    if let Some(&(off, len)) = d.term_ranges.get(tok) {
                        let s = off as usize;
                        let e = s + len as usize;
                        let docs = &d.postings_doc[s..e];
                        let tfs = &d.postings_tf[s..e];
                        let idf = bm25_idf(len);
                        for i in 0..docs.len() {
                            let doc_u32 = docs[i];
                            let doc = doc_u32 as usize;
                            if !allow_doc(doc) {
                                continue;
                            }
                            let dl_norm =
                                BM25_K1 * (1.0 - BM25_B + BM25_B * (d.doc_len[doc] as f64) / avg_dl);
                            let tf = tfs[i] as f64;
                            let delta = -idf * tf * (BM25_K1 + 1.0) / (tf + dl_norm);
                            *acc.entry(doc_u32).or_insert(0.0) += delta;
                        }
                    }
                }
                scored.extend(acc.into_iter());
            }

            scored.sort_by(|a, b| {
                a.1.partial_cmp(&b.1)
                    .unwrap_or(Ordering::Equal)
                    .then_with(|| a.0.cmp(&b.0))
            });
            scored.truncate(limit);

            scored
                .into_iter()
                .map(|(doc_u32, rank)| {
                    let i = doc_u32 as usize;
                    (
                        d.doc_keys[i].clone(),
                        d.doc_titles[i].clone(),
                        d.doc_summaries[i].clone(),
                        rank,
                    )
                })
                .collect()
        });

        Some(hits)
    }

    pub fn save_snapshot(&self, py: Python<'_>, path: &str, stamp: &Bound<'_, PyBytes>) -> PyResult<()> {
        let stamp_bytes = stamp.as_bytes().to_vec();
        let data = Arc::clone(&self.inner);
        py.detach(move || {
            let payload = data.encode();
            write_snapshot(path, PAGE_SNAP_VERSION, &stamp_bytes, &payload)
        })
    }

    #[staticmethod]
    pub fn load_snapshot(py: Python<'_>, path: &str, expected_stamp: &Bound<'_, PyBytes>) -> Option<Self> {
        let expected = expected_stamp.as_bytes().to_vec();
        let path_owned = path.to_string();
        let decoded = py.detach(move || {
            let raw = read_snapshot(&path_owned, PAGE_SNAP_VERSION, &expected)?;
            PageRamData::decode(&raw)
        })?;
        Some(Self {
            inner: Arc::new(decoded),
        })
    }
}
