use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use std::cmp::Ordering;
use std::collections::{HashMap, HashSet};
use std::sync::Arc;

fn cmp_desc_nan_last(a: f64, b: f64) -> Ordering {
    match (a.is_nan(), b.is_nan()) {
        (true, true) => Ordering::Equal,
        (true, false) => Ordering::Greater,
        (false, true) => Ordering::Less,
        (false, false) => b.total_cmp(&a),
    }
}

/// 快速 Personalized PageRank (PPR) 随机游走
/// 严格对齐 `tool_search.py` 的算法公式
#[pyfunction]
#[pyo3(signature = (adj, seed_keys, alpha=None, steps=None))]
pub fn fast_personalized_pagerank(
    py: Python<'_>,
    adj: HashMap<String, Vec<(String, f64)>>,
    seed_keys: Vec<String>,
    alpha: Option<f64>,
    steps: Option<usize>,
) -> Vec<(String, f64)> {
    py.detach(move || {
        if seed_keys.is_empty() || adj.is_empty() {
            return Vec::new();
        }

        let raw_alpha = alpha.unwrap_or(0.85);
        let alpha_val = if raw_alpha.is_finite() {
            raw_alpha.clamp(0.0, 1.0)
        } else {
            0.85
        };
        let step_count = steps.unwrap_or(2);
        let seed_set: HashSet<String> = seed_keys.iter().cloned().collect();
        let num_seeds = seed_set.len() as f64;
        let restart_mass = (1.0 - alpha_val) / num_seeds;
        let mut seeds_in_adj: Vec<String> = seed_set
            .iter()
            .filter(|s| adj.contains_key(*s))
            .cloned()
            .collect();
        seeds_in_adj.sort();

        let mut ppr_scores: HashMap<String, f64> = HashMap::with_capacity(seed_set.len());
        for seed in &seed_set {
            ppr_scores.insert(seed.clone(), 1.0 / num_seeds);
        }

        for _ in 0..step_count {
            let mut next_scores: HashMap<String, f64> = HashMap::with_capacity(adj.len());
            for k in adj.keys() {
                let initial = if seed_set.contains(k) {
                    restart_mass
                } else {
                    0.0
                };
                next_scores.insert(k.clone(), initial);
            }

            let mut sorted_nodes: Vec<String> = ppr_scores.keys().cloned().collect();
            sorted_nodes.sort();

            let mut dangling_mass = 0.0f64;
            for node in &sorted_nodes {
                let current_score = ppr_scores[node];
                if let Some(neighbors) = adj.get(node) {
                    let total_weight: f64 = neighbors
                        .iter()
                        .filter(|(_, w)| w.is_finite() && *w > 0.0)
                        .map(|(_, w)| *w)
                        .sum();
                    if total_weight <= 0.0 || !total_weight.is_finite() {
                        dangling_mass += current_score;
                        continue;
                    }
                    for (neighbor, w) in neighbors {
                        if !w.is_finite() || *w <= 0.0 {
                            continue;
                        }
                        let mass = alpha_val * current_score * (w / total_weight);
                        *next_scores.entry(neighbor.clone()).or_insert(0.0) += mass;
                    }
                } else {
                    dangling_mass += current_score;
                }
            }
            if dangling_mass > 0.0 && !seeds_in_adj.is_empty() {
                let share = alpha_val * dangling_mass / (seeds_in_adj.len() as f64);
                for s in &seeds_in_adj {
                    *next_scores.entry(s.clone()).or_insert(0.0) += share;
                }
            }
            ppr_scores = next_scores;
        }

        let mut result: Vec<(String, f64)> = ppr_scores.into_iter().collect();
        result.sort_by(|a, b| cmp_desc_nan_last(a.1, b.1).then_with(|| a.0.cmp(&b.0)));
        result
    })
}

struct PprIndexData {
    /// 所有节点名，字典序。Python 的 str 排序与 UTF-8 字节序一致，故两处顺序相同。
    nodes: Vec<String>,
    index_of: HashMap<String, u32>,
    /// 该节点是否是输入邻接表的键：旧实现里只有键会在每轮被重置为 restart_mass，
    /// 也只会在结果里以 0.0 分的形态出现。
    in_adj: Vec<bool>,
    edge_offsets: Vec<u32>,
    edge_targets: Vec<u32>,
    edge_weights: Vec<f64>,
    row_sum: Vec<f64>,
}

/// 预构建的 Personalized PageRank 索引。
#[pyclass]
#[derive(Clone)]
pub struct PprIndex {
    inner: Arc<PprIndexData>,
}

#[pymethods]
impl PprIndex {
    #[new]
    pub fn new(py: Python<'_>, adj: HashMap<String, Vec<(String, f64)>>) -> Self {
        let data = py.detach(move || {
            // 节点集 = 邻接表键 ∪ 邻居目标。悬挂目标（只作为邻居出现）必须收进来：旧实现里
            // 它们能通过 entry 拿分并出现在结果中。
            let mut nodes: Vec<String> = adj.keys().cloned().collect();
            for (_source, neighbors) in adj.iter() {
                for (target, _weight) in neighbors {
                    if !adj.contains_key(target) {
                        nodes.push(target.clone());
                    }
                }
            }
            nodes.sort();
            nodes.dedup();

            let index_of: HashMap<String, u32> = nodes
                .iter()
                .enumerate()
                .map(|(i, key)| (key.clone(), i as u32))
                .collect();
            let in_adj: Vec<bool> = nodes.iter().map(|key| adj.contains_key(key)).collect();

            let mut adj_by_idx: Vec<&Vec<(String, f64)>> = Vec::new();
            let total_edges: usize = adj.values().map(|v| v.len()).sum();
            let mut edge_offsets: Vec<u32> = Vec::with_capacity(nodes.len() + 1);
            let mut edge_targets: Vec<u32> = Vec::with_capacity(total_edges);
            let mut edge_weights: Vec<f64> = Vec::with_capacity(total_edges);
            let mut row_sum: Vec<f64> = vec![0.0; nodes.len()];
            let _ = &mut adj_by_idx;

            for (i, node_key) in nodes.iter().enumerate() {
                edge_offsets.push(edge_targets.len() as u32);
                if let Some(neighbors) = adj.get(node_key) {
                    let mut total = 0.0f64;
                    for (target, weight) in neighbors {
                        edge_targets.push(index_of[target]);
                        edge_weights.push(*weight);
                        if weight.is_finite() && *weight > 0.0 {
                            total += *weight;
                        }
                    }
                    row_sum[i] = total;
                }
            }
            edge_offsets.push(edge_targets.len() as u32);

            PprIndexData {
                nodes,
                index_of,
                in_adj,
                edge_offsets,
                edge_targets,
                edge_weights,
                row_sum,
            }
        });
        PprIndex {
            inner: Arc::new(data),
        }
    }

    fn __len__(&self) -> usize {
        self.inner.nodes.len()
    }

    /// 已解析出边的节点数，供 Python 侧的缓存键与自检使用。
    fn edge_count(&self) -> usize {
        self.inner.edge_targets.len()
    }
}

/// 在预构建索引上做 Personalized PageRank；与 `fast_personalized_pagerank` 逐位相同。
#[pyfunction]
#[pyo3(signature = (index, seed_keys, alpha=None, steps=None, positive_only=false))]
pub fn prepared_personalized_pagerank(
    py: Python<'_>,
    index: &PprIndex,
    seed_keys: Vec<String>,
    alpha: Option<f64>,
    steps: Option<usize>,
    positive_only: bool,
) -> Vec<(String, f64)> {
    let data = Arc::clone(&index.inner);
    py.detach(move || {
        let index = &data;
        let node_count = index.nodes.len();
        if seed_keys.is_empty() || node_count == 0 {
            return Vec::new();
        }

        let raw_alpha = alpha.unwrap_or(0.85);
        let alpha_val = if raw_alpha.is_finite() {
            raw_alpha.clamp(0.0, 1.0)
        } else {
            0.85
        };
        let step_count = steps.unwrap_or(2);
        let seed_set: HashSet<&String> = seed_keys.iter().collect();
        let num_seeds = seed_set.len() as f64;
        if step_count == 0 {
            // No propagation: legacy retains every initial seed, including unknown keys.
            let mut result: Vec<(String, f64)> = seed_set
                .iter()
                .map(|seed| (seed.to_string(), 1.0 / num_seeds))
                .collect();
            result.sort_by(|a, b| a.0.cmp(&b.0));
            return result;
        }
        let restart_mass = (1.0 - alpha_val) / num_seeds;

        // 未知种子（不在图里）仍然计入分母：旧实现用整个 seed_set 的长度算 restart_mass，
        // 而它没有出边，所以只需略过传播。
        //
        // ``present`` 必须显式跟踪：旧实现的键集不是“分数非零”的集合，而是一个 HashMap 的
        // 键集——每轮初始化为全部 adj 键，累积阶段又会把邻居（哪怕质量是 0.0）插进去。
        // 只按分数判存在会丢掉“零分但存在”的项，边界用例已抓到这一点（种子完全不在图里时，
        // 旧函数仍会把零分节点的邻居以 0.0 分返回）。
        let mut seeds_in_adj: Vec<usize> = Vec::new();
        let mut initial_in_graph: Vec<usize> = Vec::new();
        let mut unknown_seed_count: usize = 0;
        for seed in &seed_set {
            if let Some(&i) = index.index_of.get(seed.as_str()) {
                let idx = i as usize;
                initial_in_graph.push(idx);
                if index.in_adj[idx] {
                    seeds_in_adj.push(idx);
                }
            } else {
                unknown_seed_count += 1;
            }
        }
        seeds_in_adj.sort_unstable();

        // Sparse active-frontier branch for positive_only queries on larger graphs:
        // visits only reachable nodes in ascending index order for deterministic IEEE-754 parity.
        if positive_only && unknown_seed_count == 0 && node_count > 256 {
            let init_score = 1.0 / num_seeds;
            let mut cur_map: HashMap<usize, f64> = HashMap::with_capacity(initial_in_graph.len() * 4 + 16);
            let mut next_map: HashMap<usize, f64> = HashMap::with_capacity(initial_in_graph.len() * 8 + 32);
            let mut active: Vec<usize> = Vec::with_capacity(initial_in_graph.len());
            for idx in initial_in_graph {
                cur_map.insert(idx, init_score);
            }
            for _step_idx in 0..step_count {
                next_map.clear();
                for &idx in &seeds_in_adj {
                    next_map.insert(idx, restart_mass);
                }
                active.clear();
                active.extend(cur_map.keys().copied());
                active.sort_unstable();

                let mut dangling_mass = 0.0f64;
                for &i in &active {
                    let score = cur_map[&i];
                    if score == 0.0 {
                        continue;
                    }
                    let total = index.row_sum[i];
                    if !index.in_adj[i] || total <= 0.0 || !total.is_finite() {
                        dangling_mass += score;
                        continue;
                    }
                    let start = index.edge_offsets[i] as usize;
                    let end = index.edge_offsets[i + 1] as usize;
                    for pos in start..end {
                        let weight = index.edge_weights[pos];
                        if !weight.is_finite() || weight <= 0.0 {
                            continue;
                        }
                        let j = index.edge_targets[pos] as usize;
                        *next_map.entry(j).or_insert(0.0) += alpha_val * score * (weight / total);
                    }
                }
                if dangling_mass > 0.0 && !seeds_in_adj.is_empty() {
                    let share = alpha_val * dangling_mass / (seeds_in_adj.len() as f64);
                    for &idx in &seeds_in_adj {
                        *next_map.entry(idx).or_insert(0.0) += share;
                    }
                }
                std::mem::swap(&mut cur_map, &mut next_map);
            }

            let mut result: Vec<(String, f64)> = cur_map
                .into_iter()
                .filter(|&(_, score)| score > 0.0)
                .map(|(i, score)| (index.nodes[i].clone(), score))
                .collect();
            result.sort_by(|a, b| cmp_desc_nan_last(a.1, b.1).then_with(|| a.0.cmp(&b.0)));
            return result;
        }

        let mut seed_mask = vec![false; node_count];
        let mut cur = vec![0.0f64; node_count];
        let mut cur_present = vec![false; node_count];
        for idx in initial_in_graph {
            seed_mask[idx] = true;
            cur[idx] = 1.0 / num_seeds;
            cur_present[idx] = true;
        }

        let mut next = vec![0.0f64; node_count];
        let mut next_present = vec![false; node_count];
        for step_idx in 0..step_count {
            for i in 0..node_count {
                next[i] = if index.in_adj[i] && seed_mask[i] {
                    restart_mass
                } else {
                    0.0
                };
                next_present[i] = index.in_adj[i];
            }
            let mut dangling_mass = 0.0f64;
            for i in 0..node_count {
                if !cur_present[i] {
                    continue;
                }
                let score = cur[i];
                let total = index.row_sum[i];
                if !index.in_adj[i] || total <= 0.0 || !total.is_finite() {
                    dangling_mass += score;
                    continue;
                }
                let start = index.edge_offsets[i] as usize;
                let end = index.edge_offsets[i + 1] as usize;
                for pos in start..end {
                    let weight = index.edge_weights[pos];
                    if !weight.is_finite() || weight <= 0.0 {
                        continue;
                    }
                    let j = index.edge_targets[pos] as usize;
                    next[j] += alpha_val * score * (weight / total);
                    next_present[j] = true;
                }
            }
            if step_idx == 0 && unknown_seed_count > 0 {
                let unknown_score = 1.0 / num_seeds;
                for _ in 0..unknown_seed_count {
                    dangling_mass += unknown_score;
                }
            }
            if dangling_mass > 0.0 && !seeds_in_adj.is_empty() {
                let share = alpha_val * dangling_mass / (seeds_in_adj.len() as f64);
                for &idx in &seeds_in_adj {
                    next[idx] += share;
                }
            }
            std::mem::swap(&mut cur, &mut next);
            std::mem::swap(&mut cur_present, &mut next_present);
        }

        let mut result: Vec<(String, f64)> = if positive_only {
            Vec::new()
        } else {
            Vec::with_capacity(node_count)
        };
        for i in 0..node_count {
            if cur_present[i] && (!positive_only || cur[i] > 0.0) {
                result.push((index.nodes[i].clone(), cur[i]));
            }
        }
        result.sort_by(|a, b| cmp_desc_nan_last(a.1, b.1).then_with(|| a.0.cmp(&b.0)));
        result
    })
}

/// 快速 Reciprocal Rank Fusion (RRF) 融合
#[pyfunction]
#[pyo3(signature = (ranked_lists, k=None))]
pub fn fast_reciprocal_rank_fusion(
    py: Python<'_>,
    ranked_lists: Vec<Vec<String>>,
    k: Option<f64>,
) -> PyResult<Vec<(String, f64)>> {
    let rrf_k = k.unwrap_or(60.0);
    if !rrf_k.is_finite() || rrf_k < 0.0 {
        return Err(PyValueError::new_err("RRF k must be finite and non-negative"));
    }
    Ok(py.detach(move || {
        let mut scores: HashMap<String, f64> = HashMap::new();

        for list in ranked_lists {
            let mut seen: HashSet<String> = HashSet::with_capacity(list.len());
            for (rank, key) in list.into_iter().enumerate() {
                if !seen.insert(key.clone()) {
                    continue;
                }
                let contribution = 1.0 / (rrf_k + rank as f64 + 1.0);
                *scores.entry(key).or_insert(0.0) += contribution;
            }
        }

        let mut out: Vec<(String, f64)> = scores.into_iter().collect();
        out.sort_by(|a, b| cmp_desc_nan_last(a.1, b.1).then_with(|| a.0.cmp(&b.0)));
        out
    }))
}
