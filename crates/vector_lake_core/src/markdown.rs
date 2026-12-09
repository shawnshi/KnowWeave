use pulldown_cmark::{Event, Parser, Tag, TagEnd};
use pyo3::prelude::*;
use std::collections::HashSet;

#[pyclass]
#[derive(Clone, Debug)]
pub struct MarkdownBlock {
    #[pyo3(get)]
    pub kind: String,
    #[pyo3(get)]
    pub heading: Option<String>,
    #[pyo3(get)]
    pub raw_text: String,
    #[pyo3(get)]
    pub text: String,
}

#[pymethods]
impl MarkdownBlock {
    fn __repr__(&self) -> String {
        format!(
            "MarkdownBlock(kind={:?}, heading={:?}, text_len={})",
            self.kind,
            self.heading,
            self.text.len()
        )
    }
}

/// 清洗 claim 文本中的 Wikilink 与 Typed Link，使其变成纯文本
pub fn clean_claim_text(raw: &str, limit: usize) -> String {
    let mut out = String::with_capacity(raw.len().min(limit * 4));
    let mut idx = 0usize;
    let mut char_count = 0usize;
    let bytes = raw.as_bytes();

    while idx < raw.len() && char_count < limit {
        if bytes[idx] == b'[' && raw[idx..].starts_with("[[") {
            let after_open = idx + 2;
            if let Some(close_rel) = raw[after_open..].find("]]") {
                let inner = &raw[after_open..after_open + close_rel];
                if !inner.contains('\n') && !inner.contains('[') && !inner.is_empty() {
                    let text_to_use = match inner.rfind('|') {
                        Some(pipe_idx) => &inner[pipe_idx + 1..],
                        None => inner,
                    };
                    for ch in text_to_use.chars() {
                        if char_count >= limit {
                            break;
                        }
                        out.push(ch);
                        char_count += 1;
                    }
                    idx = after_open + close_rel + 2;
                    continue;
                }
            }
        }
        let ch = raw[idx..].chars().next().unwrap();
        out.push(ch);
        char_count += 1;
        idx += ch.len_utf8();
    }
    out
}

/// 快速分割 Frontmatter 与 Body
#[pyfunction]
pub fn fast_split_frontmatter(content: &str) -> (String, String) {
    if !content.starts_with("---\n") && !content.starts_with("---\r\n") {
        return (String::new(), content.to_string());
    }

    // Include the opening line's newline so an empty YAML section can close immediately.
    // Match complete closing lines, as the Python reference's \r?\n---(?:\r?\n|$) does.
    for (offset, _) in content[3..].match_indices("\n---") {
        let newline = 3 + offset;
        let delimiter_end = newline + 4;
        let suffix = &content[delimiter_end..];
        let body_start = if suffix.starts_with("\r\n") {
            delimiter_end + 2
        } else if suffix.starts_with('\n') {
            delimiter_end + 1
        } else if suffix.is_empty() {
            delimiter_end
        } else {
            continue;
        };
        let yaml_end = if content.as_bytes()[newline - 1] == b'\r' {
            newline - 1
        } else {
            newline
        };
        // Python slices from byte 4 even for CRLF; its slice is empty when end < start.
        let yaml_part = &content[4..yaml_end.max(4)];
        return (yaml_part.to_string(), content[body_start..].to_string());
    }
    (String::new(), content.to_string())
}

/// 快速统计指定章节标记下的列表项数量
#[pyfunction]
pub fn fast_count_list_items(body: &str, section_marker: &str) -> usize {
    let mut count = 0;
    let mut in_section = false;

    for line in body.lines() {
        let stripped = line.trim_matches(|c: char| c.is_whitespace() || ('\x1c'..='\x1f').contains(&c));
        if stripped.starts_with("## ") {
            in_section = stripped.contains(section_marker);
        } else if stripped.starts_with("# ") {
            in_section = false;
        }

        if in_section && (stripped.starts_with("- ") || stripped.starts_with("* ")) {
            count += 1;
        }
    }

    count
}

/// The block-extraction contract this build implements: `kind`/`heading`/`raw_text` byte-identical
/// to `claim_extractor._iter_blocks` (mistune) on well-formed bodies, with the carve-outs recorded
/// in that module.  Callers **must** check this before using `fast_extract_blocks`.
///
/// Why a marker instead of a bare `hasattr`: the pre-2026-09-25 build exported
/// `fast_extract_blocks` too, with different semantics (280-character cleaning, nested list items
/// emitted, headings inside lists moving `current_heading`, code blocks appended).  A presence check
/// therefore accepts a build that silently changes the claim corpus -- measured live on
/// 2026-09-25, when the installed wheel was still that older build while the Python side had already
/// been switched to prefer the Rust path.
#[pyfunction]
pub fn blocks_contract() -> &'static str {
    "claim-blocks-parity-2026-09-25"
}

/// Extract the blocks claim extraction consumes: top-level paragraphs and the items of top-level
/// lists, each with the text mistune's `extract_text` would have produced.
///
/// This is a **parity port**, not an approximation.  `vector_lake/claim_extractor.py::_iter_blocks`
/// walks mistune's AST and emits a block per top-level `paragraph` and per item of a top-level
/// `list`; the extraction rule it applies (`extract_text`) is: a code block contributes a single
/// space and nothing else, a soft/hard break contributes a space, and a node contributes its own
/// `raw` followed by its children's.  Three things therefore differ from the naive pulldown walk
/// this function used to do, and each was a measured divergence:
///
/// * **code blocks are skipped** (they used to be appended to whatever buffer was open);
/// * **only items of a top-level list emit a block** -- a nested list's items are not separate
///   claims, their text accumulates into the enclosing item, which is what mistune's recursion
///   does when it walks the outer `list_item`;
/// * **paragraphs inside a list item do not emit** (the Python walk never visits them).
///
/// `raw_text` is the extracted text; `text` repeats it uncleaned on purpose.  Porting
/// `_clean_claim_text` here would mean re-implementing a five-step regex chain (whitespace
/// collapse, non-greedy `(Source: ...)` stripping, typed links, legacy links, truncation) without
/// the regex crate, which is exactly where a silent divergence would come from -- so the cleaner
/// stays in Python and the parity test compares the text this function returns.
#[pyfunction]
pub fn fast_extract_blocks(body: &str) -> Vec<MarkdownBlock> {
    let parser = Parser::new(body);
    let mut blocks = Vec::new();

    let mut current_heading: Option<String> = None;
    // What is accumulating now: a heading, a top-level paragraph, or a top-level list item.
    #[derive(PartialEq)]
    enum Buffer {
        Heading,
        Paragraph,
        Item,
    }
    let mut buffer: Option<Buffer> = None;
    let mut text = String::new();
    // Nesting of `Item` starts.  Only depth 1 emits; deeper items share the enclosing buffer.
    let mut item_depth: usize = 0;
    // The Python walk visits only the *top level* of mistune's AST: `block_quote`, `table` and
    // footnote definitions are never entered, so nothing inside them is a claim.  Measured -- a
    // templated blockquote (`> **Chunking Rule...**`, shipped in the page template) was being
    // emitted as a paragraph here and shifted every later block on those pages by one.
    let mut list_depth: usize = 0;
    let mut other_container_depth: usize = 0;
    let mut in_code_block = false;

    for event in parser {
        match event {
            Event::Start(Tag::Heading { .. }) => {
                // Nested headings contribute text to an enclosing item, not a new buffer.
                if list_depth == 0 && other_container_depth == 0 && item_depth == 0 {
                    buffer = Some(Buffer::Heading);
                    text.clear();
                }
            }
            Event::End(TagEnd::Heading(_)) => {
                // Only the buffer opened by a top-level heading may be consumed here.
                if buffer == Some(Buffer::Heading) {
                    current_heading = Some(text.trim().to_string());
                    text.clear();
                    buffer = None;
                }
            }
            Event::Start(Tag::Paragraph) => {
                // A paragraph inside a list item, a blockquote or a table is not its own claim.
                if item_depth == 0 && list_depth == 0 && other_container_depth == 0 {
                    buffer = Some(Buffer::Paragraph);
                    text.clear();
                }
            }
            Event::End(TagEnd::Paragraph) => {
                if item_depth == 0
                    && list_depth == 0
                    && other_container_depth == 0
                    && buffer == Some(Buffer::Paragraph)
                {
                    let raw = text.trim().to_string();
                    if !raw.is_empty() {
                        blocks.push(MarkdownBlock {
                            kind: "paragraph".to_string(),
                            heading: current_heading.clone(),
                            raw_text: raw.clone(),
                            text: raw,
                        });
                    }
                    text.clear();
                    buffer = None;
                }
            }
            Event::Start(Tag::List(_)) => {
                list_depth += 1;
            }
            Event::End(TagEnd::List(_)) => {
                list_depth = list_depth.saturating_sub(1);
            }
            Event::Start(Tag::BlockQuote(_))
            | Event::Start(Tag::Table(_))
            | Event::Start(Tag::TableHead)
            | Event::Start(Tag::TableRow)
            | Event::Start(Tag::TableCell)
            | Event::Start(Tag::FootnoteDefinition(_)) => {
                other_container_depth += 1;
            }
            Event::End(TagEnd::BlockQuote(_))
            | Event::End(TagEnd::Table)
            | Event::End(TagEnd::TableHead)
            | Event::End(TagEnd::TableRow)
            | Event::End(TagEnd::TableCell)
            | Event::End(TagEnd::FootnoteDefinition) => {
                other_container_depth = other_container_depth.saturating_sub(1);
            }
            Event::Start(Tag::Item) => {
                item_depth += 1;
                if item_depth == 1 && list_depth == 1 && other_container_depth == 0 {
                    buffer = Some(Buffer::Item);
                    text.clear();
                }
                // Deeper: keep accumulating into the enclosing item's buffer.
            }
            Event::End(TagEnd::Item) => {
                if item_depth == 1
                    && list_depth == 1
                    && other_container_depth == 0
                    && buffer == Some(Buffer::Item)
                {
                    let raw = text.trim().to_string();
                    if !raw.is_empty() {
                        blocks.push(MarkdownBlock {
                            kind: "bullet".to_string(),
                            heading: current_heading.clone(),
                            raw_text: raw.clone(),
                            text: raw,
                        });
                    }
                    text.clear();
                    buffer = None;
                }
                item_depth = item_depth.saturating_sub(1);
            }
            Event::Start(Tag::CodeBlock(_)) => {
                in_code_block = true;
                // ``block_code`` contributes one space, and only where a buffer is open (a
                // top-level code block belongs to no emitted block at all).
                if buffer.is_some() {
                    text.push(' ');
                }
            }
            Event::End(TagEnd::CodeBlock) => {
                in_code_block = false;
            }
            Event::Text(t) => {
                if buffer.is_some() && !in_code_block {
                    text.push_str(&t);
                }
            }
            // Inline code and inline HTML are text in mistune's ``raw`` walk.
            Event::Code(c) => {
                if buffer.is_some() && !in_code_block {
                    text.push_str(&c);
                }
            }
            Event::Html(h) | Event::InlineHtml(h) => {
                if buffer.is_some() && !in_code_block {
                    text.push_str(&h);
                }
            }
            // A soft break becomes a space; a hard break becomes nothing.  That asymmetry is
            // mistune's, not a choice: mistune 3 emits the token ``linebreak`` for a hard break,
            // and `claim_extractor.extract_text` only special-cases ``("softbreak",
            // "hardbreak")`` -- so ``linebreak`` falls through to ``node.get("raw", "")`` and
            // contributes nothing.  The obvious port (space for both) is what the first parity run
            // measured: 7 pages differing by exactly the number of hard breaks.
            Event::SoftBreak => {
                if buffer.is_some() && !in_code_block {
                    text.push(' ');
                }
            }
            Event::HardBreak => {}
            _ => {}
        }
    }

    blocks
}

/// 快速提取正文中的 Wikilinks: `[[Target]]` or `[[Target|Alias]]`
#[pyfunction]
pub fn fast_extract_wikilinks(content: &str) -> Vec<(String, Option<String>)> {
    let mut links = Vec::new();
    let mut idx = 0usize;
    let bytes = content.as_bytes();

    while idx < content.len() {
        if bytes[idx] == b'[' && content[idx..].starts_with("[[") {
            let start = idx + 2;
            if let Some(end_offset) = content[start..].find("]]") {
                let inner = &content[start..start + end_offset];
                if !inner.contains('\n') && !inner.contains('[') {
                    if let Some(pipe_pos) = inner.find('|') {
                        let target = inner[..pipe_pos].trim().to_string();
                        let alias = inner[pipe_pos + 1..].trim().to_string();
                        if !target.is_empty() {
                            links.push((target, Some(alias)));
                        }
                    } else {
                        let target = inner.trim().to_string();
                        if !target.is_empty() {
                            links.push((target, None));
                        }
                    }
                    idx = start + end_offset + 2;
                    continue;
                }
            }
        }
        let ch = content[idx..].chars().next().unwrap();
        idx += ch.len_utf8();
    }

    links
}

#[inline]
fn is_cjk(ch: char) -> bool {
    ('\u{4E00}'..='\u{9FFF}').contains(&ch)
}

#[inline]
fn find_frontmatter_end(content: &str) -> usize {
    let bytes = content.as_bytes();
    if !bytes.starts_with(b"---") {
        return 0;
    }
    let mut i = 3usize;
    while i < bytes.len() && matches!(bytes[i], b' ' | b'\t' | b'\r' | b'\x0b' | b'\x0c') {
        i += 1;
    }
    // Note Python `\A---\s*\n.*?\n---\s*\n` also lets `\s*` eat empty newlines, wait: match first \n then shortest `.*?\n---\s*\n`
    while i < bytes.len() && bytes[i].is_ascii_whitespace() {
        let was_nl = bytes[i] == b'\n';
        i += 1;
        if was_nl {
            break;
        }
    }
    if i == 3 {
        return 0;
    }
    // If previous line wasn't newline, ensure we actually consumed a newline in `\s*\n`
    if bytes.get(i.saturating_sub(1)) != Some(&b'\n') {
        return 0;
    }
    // Allow extra blank lines consumed by `\s*` before `.` ONLY by scanning for `\n---` from `i - 1`
    let search_start = i - 1;
    let mut pos = search_start;
    while let Some(rel) = content[pos..].find("\n---") {
        let after_marker = pos + rel + 4;
        let mut k = after_marker;
        while k < bytes.len() && bytes[k].is_ascii_whitespace() {
            if bytes[k] == b'\n' {
                return k + 1;
            }
            k += 1;
        }
        pos = pos + rel + 1;
    }
    0
}

#[inline]
fn count_unicode_line_breaks(slice: &str) -> usize {
    let mut count = 0usize;
    let mut it = slice.chars().peekable();
    while let Some(ch) = it.next() {
        match ch {
            '\r' => {
                if it.peek() == Some(&'\n') {
                    it.next();
                }
                count += 1;
            }
            '\n' | '\x0b' | '\x0c' | '\x1c' | '\x1d' | '\x1e' | '\u{0085}' | '\u{2028}'
            | '\u{2029}' => {
                count += 1;
            }
            _ => {}
        }
    }
    count
}

#[inline]
fn char_slice<'a>(s: &'a str, char_bounds: &[usize], start_c: usize, end_c: usize) -> &'a str {
    let b0 = char_bounds[start_c];
    let b1 = char_bounds[end_c];
    &s[b0..b1]
}

fn trim_char_limit(s: &str, max_chars: usize) -> String {
    let trimmed = s.trim();
    let mut chars = trimmed.chars();
    let mut out = String::new();
    for _ in 0..max_chars {
        match chars.next() {
            Some(c) => out.push(c),
            None => break,
        }
    }
    out
}

/// Fast Rust equivalent of `tool_search._relevant_excerpt(content, query, limit)`.
/// Returns `None` if limit == 0 or non-1:1 Unicode case folding is encountered.
#[pyfunction]
#[pyo3(signature = (content, query, limit=2500))]
pub fn fast_evidence_excerpt(
    py: Python<'_>,
    content: &str,
    query: &str,
    limit: usize,
) -> Option<(String, String)> {
    if limit == 0 {
        return None;
    }
    let content_owned = content.to_string();
    let query_owned = query.to_string();
    py.detach(move || {
        let offset = find_frontmatter_end(&content_owned);
        let body = &content_owned[offset..];
        if body.is_empty() {
            return Some((String::new(), "L1".to_string()));
        }

        // Check 1:1 Unicode lowercase mapping & build char->byte map on body.
        let mut char_bounds: Vec<usize> = Vec::with_capacity(body.len() + 1);
        let mut body_lower = String::with_capacity(body.len());
        let mut lower_char_bounds: Vec<usize> = Vec::with_capacity(body.len() + 1);
        for (byte_idx, ch) in body.char_indices() {
            char_bounds.push(byte_idx);
            lower_char_bounds.push(body_lower.len());
            let mut it = ch.to_lowercase();
            let first = it.next()?;
            if it.next().is_some() {
                return None;
            }
            body_lower.push(first);
        }
        char_bounds.push(body.len());
        lower_char_bounds.push(body_lower.len());
        let n_chars = char_bounds.len() - 1;

        // Parse ATX headings `(?m)^(#{1,6})\s+(.+)$` -> section char intervals
        let mut headings: Vec<(usize, usize, String)> = Vec::new();
        let mut path: Vec<String> = Vec::new();
        let mut line_char_start = 0usize;
        for (ci, (bi, ch)) in body.char_indices().enumerate() {
            let is_line_start = ci == 0 || body[..bi].ends_with('\n');
            if !is_line_start {
                continue;
            }
            line_char_start = ci;
            if ch != '#' {
                continue;
            }
            let rest = &body[bi..];
            let line_end_rel = rest.find('\n').unwrap_or(rest.len());
            let mut line_str = &rest[..line_end_rel];
            if line_str.ends_with('\r') {
                line_str = &line_str[..line_str.len() - 1];
            }
            let hashes = line_str.bytes().take_while(|&b| b == b'#').count();
            if !(1..=6).contains(&hashes) {
                continue;
            }
            let after_hashes = &line_str[hashes..];
            let mut ws_chars = after_hashes.chars();
            let first_ws = match ws_chars.next() {
                Some(c) if c.is_whitespace() => c,
                _ => continue,
            };
            let _ = first_ws;
            let trimmed_title = after_hashes.trim_start();
            if trimmed_title.is_empty() {
                continue;
            }
            let heading_title = trim_char_limit(after_hashes.trim(), 512);
            path.truncate(hashes - 1);
            path.push(heading_title);
            headings.push((line_char_start, 0, path.join(" > ")));
        }

        let mut sections: Vec<(usize, usize, String)> = Vec::with_capacity(headings.len() + 1);
        for i in 0..headings.len() {
            let end_c = if i + 1 < headings.len() {
                headings[i + 1].0
            } else {
                n_chars
            };
            sections.push((headings[i].0, end_c, headings[i].2.clone()));
        }
        if sections.is_empty() || sections[0].0 > 0 {
            let first_end = if sections.is_empty() { n_chars } else { sections[0].0 };
            sections.insert(0, (0, first_end, String::new()));
        }

        // Extract query terms + CJK 2-grams identical to Python
        let q_lower = query_owned.to_lowercase();
        let mut term_set: HashSet<String> = HashSet::new();
        let q_chars: Vec<char> = q_lower.chars().collect();
        let mut i = 0usize;
        while i < q_chars.len() {
            let c = q_chars[i];
            if c.is_ascii_alphanumeric() {
                let start = i;
                while i < q_chars.len() && q_chars[i].is_ascii_alphanumeric() {
                    i += 1;
                }
                if i - start >= 2 {
                    term_set.insert(q_chars[start..i].iter().collect());
                }
            } else if is_cjk(c) {
                let start = i;
                while i < q_chars.len() && is_cjk(q_chars[i]) {
                    i += 1;
                }
                if i - start >= 2 {
                    term_set.insert(q_chars[start..i].iter().collect());
                }
            } else {
                i += 1;
            }
        }
        let base_terms: Vec<String> = term_set.iter().cloned().collect();
        for t in base_terms {
            if t.chars().any(is_cjk) {
                let tc: Vec<char> = t.chars().collect();
                for j in 0..tc.len().saturating_sub(1) {
                    term_set.insert(tc[j..j + 2].iter().collect());
                }
            }
        }
        let terms_with_len: Vec<(String, isize)> = term_set
            .into_iter()
            .map(|t| {
                let l = t.chars().count() as isize;
                (t, l)
            })
            .collect();
        let phrase = q_lower.trim();

        let step = (limit / 2).max(1);
        let mut best_score: isize = -1;
        let mut best_start: usize = 0;
        let mut best_end: usize = 0;
        let mut best_heading = String::new();

        for (sec_start, sec_end, heading) in &sections {
            let mut pos = *sec_start;
            while pos < *sec_end {
                let win_end = (*sec_end).min(pos + limit);
                let seg_lower = char_slice(&body_lower, &lower_char_bounds, pos, win_end);
                let mut score: isize = if !phrase.is_empty() && seg_lower.contains(phrase) {
                    10
                } else {
                    0
                };
                for (term, tlen) in &terms_with_len {
                    let cnt = seg_lower.match_indices(term.as_str()).count() as isize;
                    score += tlen * cnt;
                }
                if score > best_score {
                    best_score = score;
                    best_start = pos;
                    best_end = win_end;
                    best_heading = heading.clone();
                }
                pos += step;
            }
        }

        let start_byte_in_body = char_bounds[best_start];
        let end_byte_in_body = char_bounds[best_end];
        let excerpt = body[start_byte_in_body..end_byte_in_body].trim().to_string();
        let line = count_unicode_line_breaks(&content_owned[..offset + start_byte_in_body]) + 1;
        let locator = if best_heading.is_empty() {
            format!("L{}", line)
        } else {
            format!("L{} ({})", line, trim_char_limit(&best_heading, 1024))
        };
        Some((excerpt, locator))
    })
}
