use pyo3::prelude::*;
use std::collections::{HashMap, VecDeque};

/// Byte-level Aho-Corasick automaton over UTF-8 bytes of lowercased declared names.
///
/// Exact semantics: finds every pattern occurrence in ``lower_query`` and yields the
/// sorted, deduplicated list of page ordinals whose declared names appeared at least
/// once. Python still applies word-boundary checks (``_complete_name_mentions``) only
/// on the tiny subset of matched ordinals instead of compiling thousands of regexes.
#[pyclass]
pub struct NameMatcherIndex {
    /// Transitions stored as sorted `(byte, next_state)` slices for compact RAM (~few MB).
    /// Root state (0) uses a 256-entry direct lookup table for O(1) first-byte dispatch.
    root_trans: [u32; 256],
    transitions: Vec<Vec<(u8, u32)>>,
    fail: Vec<u32>,
    /// Matched pattern IDs emitted at a state (direct + failure-link suffix matches,
    /// already flattened into `state_outputs` or linked via `dict_suffix`).
    direct_pat: Vec<u32>,
    dict_suffix: Vec<u32>,
    /// Pattern ID -> sorted unique page ordinals.
    pattern_ordinals: Vec<Vec<u32>>,
}

const NO_PAT: u32 = u32::MAX;

impl NameMatcherIndex {
    #[inline]
    fn goto(&self, state: u32, byte: u8) -> u32 {
        if state == 0 {
            return self.root_trans[byte as usize];
        }
        let table = &self.transitions[state as usize];
        match table.binary_search_by_key(&byte, |&(b, _)| b) {
            Ok(idx) => table[idx].1,
            Err(_) => u32::MAX,
        }
    }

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
    pub fn new(entries: Vec<(u32, Vec<String>)>) -> Self {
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
                let pat_id = if let Some(&existing) = pat_map.get(&raw) {
                    let list = &mut pattern_ordinals[existing as usize];
                    if list.last() != Some(&ordinal) {
                        list.push(ordinal);
                    }
                    existing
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
                    id
                };
                let _ = pat_id;
            }
        }

        for list in &mut pattern_ordinals {
            list.sort_unstable();
            list.dedup();
        }

        let num_states = transitions.len();
        let mut fail = vec![0u32; num_states];
        let mut dict_suffix = vec![0u32; num_states];
        let mut queue = VecDeque::new();

        // Depth-1 transitions from root fail back to root (0).
        let root_children: Vec<(u8, u32)> = transitions[0].clone();
        for (_b, child) in root_children {
            fail[child as usize] = 0;
            queue.push_back(child);
        }

        while let Some(state) = queue.pop_front() {
            let children = transitions[state as usize].clone();
            for (b, child) in children {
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
                        Ok(idx) => t[idx].1,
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

        NameMatcherIndex {
            root_trans,
            transitions,
            fail,
            direct_pat,
            dict_suffix,
            pattern_ordinals,
        }
    }

    pub fn match_ordinals(&self, py: Python<'_>, lower_query: &str) -> Vec<u32> {
        let bytes = lower_query.as_bytes();
        if bytes.is_empty() || self.pattern_ordinals.is_empty() {
            return Vec::new();
        }
        py.detach(|| {
            let mut state = 0u32;
            let mut matched_pats: Vec<u32> = Vec::new();

            for &b in bytes {
                loop {
                    let next = self.goto(state, b);
                    if next != u32::MAX {
                        state = next;
                        break;
                    }
                    if state == 0 {
                        break;
                    }
                    state = self.fail[state as usize];
                }

                let pat = self.direct_pat[state as usize];
                if pat != NO_PAT {
                    matched_pats.push(pat);
                }
                let mut d = self.dict_suffix[state as usize];
                while d != 0 {
                    let p = self.direct_pat[d as usize];
                    if p != NO_PAT {
                        matched_pats.push(p);
                    }
                    d = self.dict_suffix[d as usize];
                }
            }

            if matched_pats.is_empty() {
                return Vec::new();
            }
            matched_pats.sort_unstable();
            matched_pats.dedup();

            let mut out = Vec::new();
            for pat in matched_pats {
                out.extend_from_slice(&self.pattern_ordinals[pat as usize]);
            }
            out.sort_unstable();
            out.dedup();
            out
        })
    }

    pub fn pattern_count(&self) -> usize {
        self.pattern_ordinals.len()
    }
}
