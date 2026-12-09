use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use std::cmp::Ordering;
use std::collections::HashMap;

fn cmp_desc_nan_last(a: f64, b: f64) -> Ordering {
    match (a.is_nan(), b.is_nan()) {
        (true, true) => Ordering::Equal,
        (true, false) => Ordering::Greater,
        (false, true) => Ordering::Less,
        (false, false) => b.total_cmp(&a),
    }
}

/// 纯内存极速 Okapi BM25 局部候选池重排引擎
/// 接收 query 分词与候选文档分词列表，直接输出混合重排后的 (原下标, 混合得分)
#[pyfunction]
#[pyo3(signature = (query_tokens, doc_tokens, upstream_scores, weight=0.4, k1=1.5, b=0.75))]
pub fn fast_bm25_rerank(
    py: Python<'_>,
    query_tokens: Vec<String>,
    doc_tokens: Vec<Vec<String>>,
    upstream_scores: Vec<f64>,
    weight: Option<f64>,
    k1: Option<f64>,
    b: Option<f64>,
) -> PyResult<Vec<(usize, f64)>> {
    let n = doc_tokens.len();
    if n != upstream_scores.len() {
        return Err(PyValueError::new_err(
            "doc_tokens and upstream_scores must have equal length",
        ));
    }
    if n == 0 {
        return Ok(Vec::new());
    }

    Ok(py.detach(move || {
        let raw_weight = weight.unwrap_or(0.4);
        let blend_weight = if raw_weight.is_finite() {
            raw_weight.clamp(0.0, 1.0)
        } else {
            0.0
        };
        let raw_k1 = k1.unwrap_or(1.5);
        let bm25_k1 = if raw_k1.is_finite() && raw_k1 >= 0.0 {
            raw_k1
        } else {
            1.5
        };
        let raw_b = b.unwrap_or(0.75);
        let bm25_b = if raw_b.is_finite() {
            raw_b.clamp(0.0, 1.0)
        } else {
            0.75
        };

        // 1. 统计文档长度与 avgdl
        let mut doc_lens = Vec::with_capacity(n);
        let mut total_len = 0usize;
        let mut df: HashMap<&str, usize> = HashMap::new();

        // 2. 统计各文档内部 TF 与全局 DF
        let mut doc_tfs: Vec<HashMap<&str, usize>> = Vec::with_capacity(n);
        for doc in &doc_tokens {
            let len = doc.len();
            doc_lens.push(len);
            total_len += len;

            let mut tf_map: HashMap<&str, usize> = HashMap::with_capacity(len);
            for tok in doc {
                *tf_map.entry(tok.as_str()).or_insert(0) += 1;
            }
            for &unique_term in tf_map.keys() {
                *df.entry(unique_term).or_insert(0) += 1;
            }
            doc_tfs.push(tf_map);
        }

        let avgdl = if n > 0 {
            (total_len as f64) / (n as f64)
        } else {
            1.0
        };

        // 3. 计算 BM25 得分
        let mut lexical_scores = vec![0.0f64; n];
        for q_term in &query_tokens {
            let doc_freq = match df.get(q_term.as_str()) {
                Some(&c) if c > 0 => c,
                _ => continue,
            };

            let idf = (((n as f64) - (doc_freq as f64) + 0.5) / ((doc_freq as f64) + 0.5) + 1.0).ln();

            for i in 0..n {
                let tf = doc_tfs[i].get(q_term.as_str()).copied().unwrap_or(0) as f64;
                if tf > 0.0 {
                    let dl = doc_lens[i] as f64;
                    let denominator = tf + bm25_k1 * (1.0 - bm25_b + bm25_b * (dl / avgdl.max(1e-6)));
                    let score = idf * (tf * (bm25_k1 + 1.0)) / denominator.max(1e-6);
                    lexical_scores[i] += score;
                }
            }
        }

        // 4. Min-max 归一化 (防 NaN/Inf/溢出)
        let normalise = |vals: &[f64]| -> Vec<f64> {
            if vals.is_empty() {
                return Vec::new();
            }
            let mut min_val = f64::INFINITY;
            let mut max_val = f64::NEG_INFINITY;
            let mut any_finite = false;
            for &v in vals {
                if v.is_finite() {
                    any_finite = true;
                    if v < min_val {
                        min_val = v;
                    }
                    if v > max_val {
                        max_val = v;
                    }
                }
            }
            if !any_finite {
                return vec![0.0; vals.len()];
            }
            let span = max_val - min_val;
            if span <= 1e-12 {
                vec![0.0; vals.len()]
            } else if span.is_finite() {
                vals.iter()
                    .map(|&v| if v.is_finite() { (v - min_val) / span } else { 0.0 })
                    .collect()
            } else {
                let half_min = min_val * 0.5;
                let half_span = max_val * 0.5 - half_min;
                vals.iter()
                    .map(|&v| {
                        if v.is_finite() {
                            (v * 0.5 - half_min) / half_span
                        } else {
                            0.0
                        }
                    })
                    .collect()
            }
        };

        let upstream_norm = normalise(&upstream_scores);
        let lexical_norm = normalise(&lexical_scores);

        // 5. 混合打分
        let mut blended: Vec<(usize, f64)> = (0..n)
            .map(|i| {
                let score = (1.0 - blend_weight) * upstream_norm[i] + blend_weight * lexical_norm[i];
                let rounded = (score * 1_000_000.0).round() / 1_000_000.0;
                (i, rounded)
            })
            .collect();

        // 6. 稳定排序：得分降序，平局保持原下标升序
        blended.sort_by(|a, b| cmp_desc_nan_last(a.1, b.1).then_with(|| a.0.cmp(&b.0)));

        blended
    }))
}
