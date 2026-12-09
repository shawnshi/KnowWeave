use pyo3::prelude::*;
use std::collections::{HashMap, VecDeque};

/// Byte-level Aho-Corasick automaton over UTF-8 bytes of lowercased declared names.
///
/// Stored as flat CSR arrays for compact resident RAM and zero per-state heap allocations.
#[pyclass]
pub struct NameMatcherIndex {
    root_trans: [u32; 256],
    trans_offsets: Vec<u32>,
    trans_bytes: Vec<u8>,
    trans_next: Vec<u32>,
    fail: Vec<u32>,
    direct_pat: Vec<u32>,
    dict_suffix: Vec<u32>,
    pat_offsets: Vec<u32>,
    pat_ordinals: Vec<u32>,
    num_patterns: usize,
}

const NO_PAT: u32 = u32::MAX;

impl NameMatcherIndex {
    fn set_goto(
        root_trans: &mut [u32; 256],
        transitions: &mut [Vec<(u8, u32)>],
        state: u32,
        byte: u8,
        next: u32,
    ) {
        if state == 0 {
            root_trans[byte as usize] = next;
        }
        let table = &mut transitions[state as usize];
        match table.binary_search_by_key(&byte, |&(b, _)| b) {
            Ok(idx) => table[idx].1 = next,
            Err(idx) => table.insert(idx, (byte, next)),
        }
    }
}

#[pymethods]
impl NameMatcherIndex {
    #[new]
    pub fn new(py: Python<'_>, entries: Vec<(u32, Vec<String>)>) -> Self {
        py.detach(move || {
            let mut pat_map: HashMap<String, u32> = HashMap::new();
            let mut pattern_ordinals: Vec<Vec<u32>> = Vec::new();

            let mut root_trans = [0u32; 256];
            let mut transitions: Vec<Vec<(u8, u32)>> = vec![Vec::new()];
            let mut direct_pat: Vec<u32> = vec![NO_PAT];

            for (ordinal, names) in entries {
                for raw in names {
                    if raw.chars().count() < 2 {
                        continue;
                    }
                    if let Some(&existing) = pat_map.get(&raw) {
                        let list = &mut pattern_ordinals[existing as usize];
                        if list.last() != Some(&ordinal) {
                            list.push(ordinal);
                        }
                    } else {
                        let id = pattern_ordinals.len() as u32;
                        pat_map.insert(raw.clone(), id);
                        pattern_ordinals.push(vec![ordinal]);

                        let mut state = 0u32;
                        for &b in raw.as_bytes() {
                            let next_opt = {
                                let table = &transitions[state as usize];
                                table
                                    .binary_search_by_key(&b, |&(ch, _)| ch)
                                    .ok()
                                    .map(|idx| table[idx].1)
                            };
                            state = match next_opt {
                                Some(s) => s,
                                None => {
                                    let new_state = transitions.len() as u32;
                                    transitions.push(Vec::new());
                                    direct_pat.push(NO_PAT);
                                    Self::set_goto(&mut root_trans, &mut transitions, state, b, new_state);
                                    new_state
                                }
                            };
                        }
                        direct_pat[state as usize] = id;
                    }
                }
            }

            drop(pat_map);

            let num_states = transitions.len();
            let mut fail = vec![0u32; num_states];
            let mut dict_suffix = vec![0u32; num_states];
            let mut queue = VecDeque::new();

            for &(_b, child) in &transitions[0] {
                fail[child as usize] = 0;
                queue.push_back(child);
            }

            while let Some(state) = queue.pop_front() {
                let len = transitions[state as usize].len();
                for idx in 0..len {
                    let (b, child) = transitions[state as usize][idx];
                    let mut f = fail[state as usize];
                    while f != 0 {
                        let t = &transitions[f as usize];
                        if t.binary_search_by_key(&b, |&(ch, _)| ch).is_ok() {
                            break;
                        }
                        f = fail[f as usize];
                    }
                    let next_fail = if f == 0 {
                        root_trans[b as usize]
                    } else {
                        let t = &transitions[f as usize];
                        match t.binary_search_by_key(&b, |&(ch, _)| ch) {
                            Ok(pos) => t[pos].1,
                            Err(_) => 0,
                        }
                    };
                    let child_fail = if next_fail == child { 0 } else { next_fail };
                    fail[child as usize] = child_fail;
                    dict_suffix[child as usize] = if direct_pat[child_fail as usize] != NO_PAT {
                        child_fail
                    } else {
                        dict_suffix[child_fail as usize]
                    };
                    queue.push_back(child);
                }
            }

            // Pack transitions & pattern_ordinals into flat CSR vectors
            let total_trans: usize = transitions.iter().map(|t| t.len()).sum();
            let mut trans_offsets = Vec::with_capacity(num_states + 1);
            let mut trans_bytes = Vec::with_capacity(total_trans);
            let mut trans_next = Vec::with_capacity(total_trans);
            for t in transitions {
                trans_offsets.push(trans_bytes.len() as u32);
                for (b, nxt) in t {
                    trans_bytes.push(b);
                    trans_next.push(nxt);
                }
            }
            trans_offsets.push(trans_bytes.len() as u32);

            let num_patterns = pattern_ordinals.len();
            let mut pat_offsets = Vec::with_capacity(num_patterns + 1);
            let mut pat_ordinals = Vec::with_capacity(num_patterns);
            for mut list in pattern_ordinals {
                list.sort_unstable();
                list.dedup();
                pat_offsets.push(pat_ordinals.len() as u32);
                pat_ordinals.extend_from_slice(&list);
            }
            pat_offsets.push(pat_ordinals.len() as u32);

            NameMatcherIndex {
                root_trans,
                trans_offsets,
                trans_bytes,
                trans_next,
                fail,
                direct_pat,
                dict_suffix,
                pat_offsets,
                pat_ordinals,
                num_patterns,
            }
        })
    }

    pub fn match_ordinals(&self, py: Python<'_>, lower_query: &str) -> Vec<u32> {
        let bytes = lower_query.as_bytes();
        if bytes.is_empty() || self.num_patterns == 0 {
            return Vec::new();
        }
        // Snapshot immutable slices are safe inside &self while GIL is released? Wait: &self borrows Python object,
        // wait: py.detach requires Send/Sync which &self has! Let's verify Arc or &self: NameMatcherIndex is Sync.
        let root_trans = &self.root_trans;
        let trans_offsets = &self.trans_offsets;
        let trans_bytes = &self.trans_bytes;
        let trans_next = &self.trans_next;
        let fail = &self.fail;
        let direct_pat = &self.direct_pat;
        let dict_suffix = &self.dict_suffix;
        let pat_offsets = &self.pat_offsets;
        let pat_ordinals = &self.pat_ordinals;
        py.detach(|| {
            let mut state = 0u32;
            let mut matched_pats: Vec<u32> = Vec::new();

            for &b in bytes {
                loop {
                    let next = if state == 0 {
                        root_trans[b as usize]
                    } else {
                        let s = trans_offsets[state as usize] as usize;
                        let e = trans_offsets[state as usize + 1] as usize;
                        match trans_bytes[s..e].binary_search(&b) {
                            Ok(idx) => trans_next[s + idx],
                            Err(_) => u32::MAX,
                        }
                    };
                    if next != u32::MAX {
                        state = next;
                        break;
                    }
                    if state == 0 {
                        break;
                    }
                    state = fail[state as usize];
                }

                let pat = direct_pat[state as usize];
                if pat != NO_PAT {
                    matched_pats.push(pat);
                }
                let mut d = dict_suffix[state as usize];
                while d != 0 {
                    let p = direct_pat[d as usize];
                    if p != NO_PAT {
                        matched_pats.push(p);
                    }
                    d = dict_suffix[d as usize];
                }
            }

            if matched_pats.is_empty() {
                return Vec::new();
            }
            matched_pats.sort_unstable();
            matched_pats.dedup();

            let mut out = Vec::new();
            for pat in matched_pats {
                let s = pat_offsets[pat as usize] as usize;
                let e = pat_offsets[pat as usize + 1] as usize;
                out.extend_from_slice(&pat_ordinals[s..e]);
            }
            out.sort_unstable();
            out.dedup();
            out
        })
    }

    pub fn pattern_count(&self) -> usize {
        self.num_patterns
    }
}
