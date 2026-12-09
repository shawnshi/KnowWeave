use pyo3::prelude::*;
use pyo3::types::PyBytes;
use rayon::prelude::*;
use std::cmp::Ordering;
use std::collections::HashMap;
use std::sync::Arc;

use crate::bin_codec::{read_snapshot, write_snapshot, BinReader, BinWriter};

const PAGE_SNAP_VERSION: u32 = 2;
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
            if use_porter {
                let tok = porter_stem_ascii(&buf);
                *counts.entry(tok).or_insert(0) += 1;
            } else if let Some(c) = counts.get_mut(&buf) {
                *c += 1;
            } else {
                counts.insert(buf.clone(), 1);
            }
            *total_tokens += 1;
            buf.clear();
        }
    }
    if !buf.is_empty() {
        if use_porter {
            let tok = porter_stem_ascii(&buf);
            *counts.entry(tok).or_insert(0) += 1;
        } else if let Some(c) = counts.get_mut(&buf) {
            *c += 1;
        } else {
            counts.insert(buf, 1);
        }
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
    postings_tf: Vec<u16>,
    term_bytes: Vec<u8>,
    /// Sorted lexicographically by `&term_bytes[off..off+len]`: `(term_off, term_len, post_off, post_len)`.
    term_entries: Vec<(u32, u16, u32, u32)>,
    byte_size: usize,
}

fn string_vec_heap_bytes(v: &Vec<String>) -> usize {
    v.capacity() * std::mem::size_of::<String>() + v.iter().map(|s| s.capacity()).sum::<usize>()
}

fn lookup_map_heap_bytes(m: &HashMap<String, u16>) -> usize {
    m.capacity() * (std::mem::size_of::<String>() + std::mem::size_of::<u16>() + 8)
        + m.keys().map(|k| k.capacity()).sum::<usize>()
}

impl PageRamData {
    fn compute_resident_bytes(&self) -> usize {
        std::mem::size_of::<Self>()
            + self.doc_len.capacity() * std::mem::size_of::<u32>()
            + string_vec_heap_bytes(&self.doc_keys)
            + string_vec_heap_bytes(&self.doc_titles)
            + string_vec_heap_bytes(&self.doc_summaries)
            + self.in_page_nodes.capacity()
            + self.history_hidden.capacity()
            + lookup_map_heap_bytes(&self.domain_lookup)
            + self.domain_id.capacity() * std::mem::size_of::<u16>()
            + lookup_map_heap_bytes(&self.cluster_lookup)
            + self.cluster_id.capacity() * std::mem::size_of::<u16>()
            + self.postings_doc.capacity() * std::mem::size_of::<u32>()
            + self.postings_tf.capacity() * std::mem::size_of::<u16>()
            + self.term_bytes.capacity()
            + self.term_entries.capacity() * std::mem::size_of::<(u32, u16, u32, u32)>()
    }

    #[inline]
    fn lookup_term(&self, term: &str) -> Option<(u32, u32)> {
        let needle = term.as_bytes();
        let bytes = &self.term_bytes;
        let idx = self
            .term_entries
            .binary_search_by(|&(t_off, t_len, _, _)| {
                let s = t_off as usize;
                let e = s + t_len as usize;
                bytes[s..e].cmp(needle)
            })
            .ok()?;
        let (_, _, p_off, p_len) = self.term_entries[idx];
        Some((p_off, p_len))
    }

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
        w.write_vec_u16(&self.postings_tf);
        w.write_vec_u8(&self.term_bytes);
        w.write_u32(self.term_entries.len() as u32);
        for &(t_off, t_len, p_off, p_len) in &self.term_entries {
            w.write_u32(t_off);
            w.write_u16(t_len);
            w.write_u32(p_off);
            w.write_u32(p_len);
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
        let postings_tf = r.read_vec_u16()?;
        if postings_doc.len() != postings_tf.len() {
            return None;
        }
        let term_bytes = r.read_vec_u8()?;
        let term_n = r.read_u32()? as usize;
        let mut term_entries = Vec::with_capacity(term_n);
        for _ in 0..term_n {
            let t_off = r.read_u32()?;
            let t_len = r.read_u16()?;
            let p_off = r.read_u32()?;
            let p_len = r.read_u32()?;
            if (t_off as usize).saturating_add(t_len as usize) > term_bytes.len() {
                return None;
            }
            if (p_off as usize).saturating_add(p_len as usize) > postings_doc.len() {
                return None;
            }
            term_entries.push((t_off, t_len, p_off, p_len));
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

        let mut data = Self {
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
            term_bytes,
            term_entries,
            byte_size: 0,
        };
        data.byte_size = data.compute_resident_bytes();
        Some(data)
    }
}

struct PageBuildAcc {
    use_porter: bool,
    max_bytes: usize,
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
    next_dom: u16,
    next_clu: u16,
    total_all_tokens: u64,
    total_postings: usize,
    temp_postings: HashMap<String, Vec<(u32, u16)>>,
    term_key_bytes: usize,
}

impl PageBuildAcc {
    fn new(use_porter: bool, max_bytes: usize) -> Self {
        let mut domain_lookup = HashMap::new();
        domain_lookup.insert(String::new(), 0);
        let mut cluster_lookup = HashMap::new();
        cluster_lookup.insert(String::new(), 0);
        Self {
            use_porter,
            max_bytes,
            doc_len: Vec::new(),
            doc_keys: Vec::new(),
            doc_titles: Vec::new(),
            doc_summaries: Vec::new(),
            in_page_nodes: Vec::new(),
            history_hidden: Vec::new(),
            domain_lookup,
            domain_id: Vec::new(),
            cluster_lookup,
            cluster_id: Vec::new(),
            next_dom: 1,
            next_clu: 1,
            total_all_tokens: 0,
            total_postings: 0,
            temp_postings: HashMap::with_capacity(4096),
            term_key_bytes: 0,
        }
    }

    fn estimated_final_bytes(&self) -> usize {
        std::mem::size_of::<PageRamData>()
            + self.doc_len.len() * 10
            + self.doc_keys.iter().map(|s| s.len() + 24).sum::<usize>()
            + self.doc_titles.iter().map(|s| s.len() + 24).sum::<usize>()
            + self.doc_summaries.iter().map(|s| s.len() + 24).sum::<usize>()
            + self.total_postings * 6
            + self.term_key_bytes
            + self.temp_postings.len() * std::mem::size_of::<(u32, u16, u32, u32)>()
    }

    fn add_batch(&mut self, rows: Vec<(String, String, String, String, String, String, bool, bool)>) -> bool {
        if rows.is_empty() {
            return self.max_bytes == 0 || self.estimated_final_bytes() <= self.max_bytes;
        }
        let use_porter = self.use_porter;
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

        let base_doc = self.doc_keys.len();
        self.doc_keys.reserve(rows.len());
        self.doc_titles.reserve(rows.len());
        self.doc_summaries.reserve(rows.len());
        self.in_page_nodes.reserve(rows.len());
        self.history_hidden.reserve(rows.len());
        self.domain_id.reserve(rows.len());
        self.cluster_id.reserve(rows.len());
        self.doc_len.reserve(rows.len());

        for (key, title, summary, _body, dom, clu, hidden, in_nodes) in rows {
            self.doc_keys.push(key);
            self.doc_titles.push(title);
            self.doc_summaries.push(summary);
            self.in_page_nodes.push(if in_nodes { 1 } else { 0 });
            self.history_hidden.push(if hidden { 1 } else { 0 });

            let did = if let Some(&id) = self.domain_lookup.get(&dom) {
                id
            } else {
                let id = self.next_dom;
                self.next_dom = self.next_dom.saturating_add(1);
                self.domain_lookup.insert(dom, id);
                id
            };
            self.domain_id.push(did);

            let cid = if let Some(&id) = self.cluster_lookup.get(&clu) {
                id
            } else {
                let id = self.next_clu;
                self.next_clu = self.next_clu.saturating_add(1);
                self.cluster_lookup.insert(clu, id);
                id
            };
            self.cluster_id.push(cid);
        }

        for (offset, (counts, total_toks)) in tokenized.into_iter().enumerate() {
            self.doc_len.push(total_toks);
            self.total_all_tokens += total_toks as u64;
            let doc_u32 = (base_doc + offset) as u32;
            for (tok, tf) in counts {
                if tok.len() > u16::MAX as usize {
                    continue;
                }
                let tf_u16 = tf.min(u16::MAX as u32) as u16;
                if let Some(vec) = self.temp_postings.get_mut(&tok) {
                    vec.push((doc_u32, tf_u16));
                } else {
                    self.term_key_bytes += tok.len();
                    self.temp_postings.insert(tok, vec![(doc_u32, tf_u16)]);
                }
                self.total_postings += 1;
            }
        }

        self.max_bytes == 0 || self.estimated_final_bytes() <= self.max_bytes
    }

    fn finish(mut self) -> PageRamData {
        self.doc_keys.shrink_to_fit();
        self.doc_titles.shrink_to_fit();
        self.doc_summaries.shrink_to_fit();
        self.doc_len.shrink_to_fit();
        self.in_page_nodes.shrink_to_fit();
        self.history_hidden.shrink_to_fit();
        self.domain_id.shrink_to_fit();
        self.cluster_id.shrink_to_fit();

        let num_docs = self.doc_keys.len();
        let avg_dl = if num_docs > 0 {
            (self.total_all_tokens as f64 / num_docs as f64).max(1.0)
        } else {
            1.0
        };

        let mut sorted_terms: Vec<(String, Vec<(u32, u16)>)> = self.temp_postings.into_iter().collect();
        sorted_terms.sort_by(|a, b| a.0.as_bytes().cmp(b.0.as_bytes()));

        let mut postings_doc = Vec::with_capacity(self.total_postings);
        let mut postings_tf = Vec::with_capacity(self.total_postings);
        let mut term_bytes = Vec::with_capacity(self.term_key_bytes);
        let mut term_entries = Vec::with_capacity(sorted_terms.len());

        for (tok, list) in sorted_terms {
            let t_off = term_bytes.len() as u32;
            let t_len = tok.len() as u16;
            term_bytes.extend_from_slice(tok.as_bytes());
            let p_off = postings_doc.len() as u32;
            let p_len = list.len() as u32;
            for (doc_u32, tf_u16) in list {
                postings_doc.push(doc_u32);
                postings_tf.push(tf_u16);
            }
            term_entries.push((t_off, t_len, p_off, p_len));
        }

        let mut data = PageRamData {
            use_porter: self.use_porter,
            num_docs,
            avg_dl,
            doc_len: self.doc_len,
            doc_keys: self.doc_keys,
            doc_titles: self.doc_titles,
            doc_summaries: self.doc_summaries,
            in_page_nodes: self.in_page_nodes,
            history_hidden: self.history_hidden,
            domain_lookup: self.domain_lookup,
            domain_id: self.domain_id,
            cluster_lookup: self.cluster_lookup,
            cluster_id: self.cluster_id,
            postings_doc,
            postings_tf,
            term_bytes,
            term_entries,
            byte_size: 0,
        };
        data.byte_size = data.compute_resident_bytes();
        data
    }
}

#[pyclass]
pub struct PageRamIndexBuilder {
    acc: Option<PageBuildAcc>,
}

#[pymethods]
impl PageRamIndexBuilder {
    #[new]
    #[pyo3(signature = (use_porter=false, max_bytes=134217728))]
    pub fn new(use_porter: bool, max_bytes: usize) -> Self {
        Self {
            acc: Some(PageBuildAcc::new(use_porter, max_bytes)),
        }
    }

    pub fn add_batch(
        &mut self,
        py: Python<'_>,
        rows: Vec<(String, String, String, String, String, String, bool, bool)>,
    ) -> PyResult<bool> {
        let Some(acc) = self.acc.as_mut() else {
            return Err(pyo3::exceptions::PyValueError::new_err(
                "PageRamIndexBuilder already finished",
            ));
        };
        Ok(py.detach(move || acc.add_batch(rows)))
    }

    pub fn estimated_bytes(&self) -> usize {
        self.acc.as_ref().map(|a| a.estimated_final_bytes()).unwrap_or(0)
    }

    pub fn doc_count(&self) -> usize {
        self.acc.as_ref().map(|a| a.doc_keys.len()).unwrap_or(0)
    }

    pub fn finish(&mut self, py: Python<'_>) -> PyResult<PageRamIndex> {
        let Some(acc) = self.acc.take() else {
            return Err(pyo3::exceptions::PyValueError::new_err(
                "PageRamIndexBuilder already finished",
            ));
        };
        let data = py.detach(move || acc.finish());
        Ok(PageRamIndex {
            inner: Arc::new(data),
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
            let mut acc = PageBuildAcc::new(use_porter, 0);
            acc.add_batch(rows);
            acc.finish()
        });
        Self {
            inner: Arc::new(data),
        }
    }

    pub fn doc_count(&self) -> usize {
        self.inner.num_docs
    }

    pub fn term_count(&self) -> usize {
        self.inner.term_entries.len()
    }

    pub fn ram_bytes(&self) -> usize {
        self.inner.byte_size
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
            let mut slices: Vec<(&[u32], &[u16], f64)> = Vec::with_capacity(norm_terms.len());
            let mut all_present = true;
            for tok in &norm_terms {
                if let Some((off, len)) = d.lookup_term(tok) {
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
                        let df = d.lookup_term(tok).map(|r| r.1).unwrap_or(0);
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
                    if let Some((off, len)) = d.lookup_term(tok) {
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

            let cmp = |a: &(u32, f64), b: &(u32, f64)| {
                a.1.partial_cmp(&b.1)
                    .unwrap_or(Ordering::Equal)
                    .then_with(|| a.0.cmp(&b.0))
            };
            if scored.len() > limit.saturating_mul(2) {
                scored.select_nth_unstable_by(limit, cmp);
                scored.truncate(limit);
            }
            scored.sort_by(cmp);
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
