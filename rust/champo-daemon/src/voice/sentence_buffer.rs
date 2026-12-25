//! Markdown stripping, speech normalization (LaTeX, times, temps), and streaming
//! sentence segmentation for low-latency TTS.

use regex::{Captures, Regex};
use std::sync::OnceLock;

const ABBREVIATIONS: &[&str] = &[
    "dr.", "mr.", "mrs.", "ms.", "prof.", "sr.", "jr.", "st.", "vs.", "etc.", "e.g.", "i.e.",
    "u.s.", "u.k.", "a.m.", "p.m.", "fig.", "no.", "inc.", "ltd.", "approx.", "mon.", "tue.",
    "tues.", "wed.", "thu.", "thur.", "thurs.", "fri.", "sat.", "sun.", "jan.", "feb.", "mar.",
    "apr.", "jun.", "jul.", "aug.", "sep.", "sept.", "oct.", "nov.", "dec.",
];

fn normalize_latex_for_speech(text: &str) -> String {
    if !text.contains('$') && !text.contains('\\') {
        return text.to_string();
    }
    static SQRT_RE: OnceLock<Regex> = OnceLock::new();
    static FRAC_RE: OnceLock<Regex> = OnceLock::new();
    static CMD_RE: OnceLock<Regex> = OnceLock::new();
    let sqrt_re = SQRT_RE.get_or_init(|| Regex::new(r"\\sqrt\{([^{}]+)\}").unwrap());
    let frac_re = FRAC_RE.get_or_init(|| Regex::new(r"\\[dt]?frac\{([^{}]+)\}\{([^{}]+)\}").unwrap());
    let cmd_re = CMD_RE.get_or_init(|| Regex::new(r"\\[A-Za-z]+").unwrap());

    let mut s = text
        .replace("$$", " ")
        .replace('$', " ")
        .replace(r"\[", " ")
        .replace(r"\]", " ")
        .replace(r"\(", " ")
        .replace(r"\)", " ");
    s = sqrt_re.replace_all(&s, " square root of $1 ").into_owned();
    s = frac_re.replace_all(&s, " $1 over $2 ").into_owned();
    for (cmd, spoken) in [
        (r"\approx", " is approximately "),
        (r"\times", " times "),
        (r"\cdot", " times "),
        (r"\div", " divided by "),
        (r"\pm", " plus or minus "),
        (r"\neq", " is not equal to "),
        (r"\leq", " is less than or equal to "),
        (r"\geq", " is greater than or equal to "),
        (r"\pi", " pi "),
        (r"\theta", " theta "),
        (r"\omega", " omega "),
        (r"\Omega", " ohms "),
        (r"\infty", " infinity "),
    ] {
        s = s.replace(cmd, spoken);
    }
    s = cmd_re.replace_all(&s, " ").into_owned();
    s.replace(['{', '}'], " ")
}

fn normalize_times_for_speech(text: &str) -> String {
    if !text.contains(':') {
        return text.to_string();
    }
    static TIME_RE: OnceLock<Regex> = OnceLock::new();
    let re = TIME_RE.get_or_init(|| {
        Regex::new(r"(?i)\b(\d{1,2}):(\d{2})(?:\s*(a\.?m\.?|p\.?m\.?))?\b").unwrap()
    });
    re.replace_all(text, |caps: &Captures| {
        let raw_h = &caps[1];
        let raw_m = &caps[2];
        let Ok(h) = raw_h.parse::<u32>() else {
            return caps[0].to_string();
        };
        let Ok(m) = raw_m.parse::<u32>() else {
            return caps[0].to_string();
        };
        if h > 23 || m > 59 {
            return caps[0].to_string();
        }
        let (spoken_h, meridiem) = if let Some(mer) = caps.get(3) {
            let mer_str = if mer.as_str().to_ascii_lowercase().starts_with('a') {
                "AM"
            } else {
                "PM"
            };
            let sh = if (1..=12).contains(&h) {
                h
            } else {
                let r = h % 12;
                if r == 0 { 12 } else { r }
            };
            (sh, mer_str)
        } else {
            if raw_h.len() == 1 && h < 13 && m != 0 {
                return caps[0].to_string();
            }
            let mer_str = if h < 12 { "AM" } else { "PM" };
            let r = h % 12;
            (if r == 0 { 12 } else { r }, mer_str)
        };
        if m == 0 {
            format!("{spoken_h} {meridiem}")
        } else if m < 10 {
            format!("{spoken_h} oh {m} {meridiem}")
        } else {
            format!("{spoken_h} {m} {meridiem}")
        }
    })
    .into_owned()
}

fn shorten_bare_urls(text: &str) -> String {
    if !text.contains("http://") && !text.contains("https://") {
        return text.to_string();
    }
    static URL_RE: OnceLock<Regex> = OnceLock::new();
    let re = URL_RE.get_or_init(|| {
        Regex::new(r"https?://(?:www\.)?([A-Za-z0-9.-]+\.[A-Za-z]{2,})(?::\d+)?(?:/[^\s)\]>]*)?")
            .unwrap()
    });
    re.replace_all(text, "$1").into_owned()
}

fn normalize_coding_symbols_for_speech(text: &str) -> String {
    static CSHARP_RE: OnceLock<Regex> = OnceLock::new();
    static FSHARP_RE: OnceLock<Regex> = OnceLock::new();
    static CPP_RE: OnceLock<Regex> = OnceLock::new();
    static NEQ_RE: OnceLock<Regex> = OnceLock::new();
    static GTE_RE: OnceLock<Regex> = OnceLock::new();
    static LTE_RE: OnceLock<Regex> = OnceLock::new();
    static EQ_RE: OnceLock<Regex> = OnceLock::new();
    static GT_RE: OnceLock<Regex> = OnceLock::new();
    static LT_RE: OnceLock<Regex> = OnceLock::new();

    let csharp = CSHARP_RE.get_or_init(|| Regex::new(r"(?i)\bC#").unwrap());
    let fsharp = FSHARP_RE.get_or_init(|| Regex::new(r"(?i)\bF#").unwrap());
    let cpp = CPP_RE.get_or_init(|| Regex::new(r"(?i)\bC\+\+").unwrap());
    let neq = NEQ_RE.get_or_init(|| Regex::new(r"(\w)\s*!=\s*(\w)").unwrap());
    let gte = GTE_RE.get_or_init(|| Regex::new(r"(\w)\s*>=\s*(\w)").unwrap());
    let lte = LTE_RE.get_or_init(|| Regex::new(r"(\w)\s*<=\s*(\w)").unwrap());
    let eq = EQ_RE.get_or_init(|| Regex::new(r"(\w)\s*==\s*(\w)").unwrap());
    let gt = GT_RE.get_or_init(|| Regex::new(r"(\w)\s*>\s*(\w)").unwrap());
    let lt = LT_RE.get_or_init(|| Regex::new(r"(\w)\s*<\s*(\w)").unwrap());

    let s = csharp.replace_all(text, "C sharp");
    let s = fsharp.replace_all(&s, "F sharp");
    let s = cpp.replace_all(&s, "C plus plus");
    let s = neq.replace_all(&s, "$1 not equal to $2");
    let s = gte.replace_all(&s, "$1 greater than or equal to $2");
    let s = lte.replace_all(&s, "$1 less than or equal to $2");
    let s = eq.replace_all(&s, "$1 equals $2");
    let s = gt.replace_all(&s, "$1 greater than $2");
    lt.replace_all(&s, "$1 less than $2").into_owned()
}

/// Strip Markdown formatting and normalize math/times/temperatures/URLs/code symbols for clean spoken TTS.
pub fn clean_for_speech(text: &str) -> String {
    static FENCED_RE: OnceLock<Regex> = OnceLock::new();
    static IMG_RE: OnceLock<Regex> = OnceLock::new();
    static LINK_RE: OnceLock<Regex> = OnceLock::new();
    static INLINE_RE: OnceLock<Regex> = OnceLock::new();
    static HEADING_RE: OnceLock<Regex> = OnceLock::new();
    static QUOTE_RE: OnceLock<Regex> = OnceLock::new();
    static STAR_RE: OnceLock<Regex> = OnceLock::new();
    static UNDER_BOLD_RE: OnceLock<Regex> = OnceLock::new();
    static UNDER_ITALIC_RE: OnceLock<Regex> = OnceLock::new();
    static STRIKE_RE: OnceLock<Regex> = OnceLock::new();
    static TEMP_RANGE_RE: OnceLock<Regex> = OnceLock::new();
    static TEMP_SINGLE_RE: OnceLock<Regex> = OnceLock::new();
    static WS_RE: OnceLock<Regex> = OnceLock::new();

    let fenced = FENCED_RE.get_or_init(|| Regex::new(r"(?s)```.*?```").unwrap());
    let img = IMG_RE.get_or_init(|| Regex::new(r"!\[([^\]]*)\]\([^)]*\)").unwrap());
    let link = LINK_RE.get_or_init(|| Regex::new(r"\[([^\]]+)\]\([^)]*\)").unwrap());
    let inline = INLINE_RE.get_or_init(|| Regex::new(r"`([^`]+)`").unwrap());
    let heading = HEADING_RE.get_or_init(|| Regex::new(r"(?m)^\s*#{1,6}(?:\s+|$)").unwrap());
    let quote = QUOTE_RE.get_or_init(|| Regex::new(r"(?m)^\s*>\s*").unwrap());
    let star = STAR_RE.get_or_init(|| Regex::new(r"\*{1,3}([^*\n]+?)\*{1,3}").unwrap());
    let under_bold = UNDER_BOLD_RE.get_or_init(|| Regex::new(r"__([^_\n]+?)__").unwrap());
    let under_italic =
        UNDER_ITALIC_RE.get_or_init(|| Regex::new(r"(^|[\s(])_([^_\n]+?)_([\s).,!?;:]|$)").unwrap());
    let strike = STRIKE_RE.get_or_init(|| Regex::new(r"~~([^~\n]+?)~~").unwrap());
    let temp_range = TEMP_RANGE_RE
        .get_or_init(|| Regex::new(r"(?i)(-?\d+(?:\.\d+)?)\s*[–—-]\s*(-?\d+(?:\.\d+)?)\s*°\s*([CFK])?\b").unwrap());
    let temp_single = TEMP_SINGLE_RE
        .get_or_init(|| Regex::new(r"(?i)(-?\d+(?:\.\d+)?)\s*°\s*([CFK])\b").unwrap());
    let ws = WS_RE.get_or_init(|| Regex::new(r"\s+").unwrap());

    let s = fenced.replace_all(text, " ");
    let s = img.replace_all(&s, "$1");
    let s = link.replace_all(&s, "$1");
    let s = shorten_bare_urls(&s);
    let s = inline.replace_all(&s, "$1");
    let s = heading.replace_all(&s, "");
    let s = quote.replace_all(&s, "");
    let s = star.replace_all(&s, "$1");
    let s = under_bold.replace_all(&s, "$1");
    let s = under_italic.replace_all(&s, "$1$2$3");
    let s = strike.replace_all(&s, "$1");
    let s = normalize_latex_for_speech(&s);
    let s = normalize_coding_symbols_for_speech(&s);
    let s = normalize_times_for_speech(&s);
    let s = temp_range.replace_all(&s, |caps: &Captures| {
        let unit = match caps.get(3).map(|m| m.as_str().to_ascii_uppercase()).as_deref() {
            Some("C") => " degrees Celsius",
            Some("F") => " degrees Fahrenheit",
            Some("K") => " Kelvin",
            _ => " degrees",
        };
        format!("{} to {}{}", &caps[1], &caps[2], unit)
    });
    let s = temp_single.replace_all(&s, |caps: &Captures| {
        let unit = match caps[2].to_ascii_uppercase().as_str() {
            "C" => "degrees Celsius",
            "F" => "degrees Fahrenheit",
            _ => "Kelvin",
        };
        format!("{} {unit}", &caps[1])
    });
    let s = s.replace(['#', '*', '|', '>'], " ");
    ws.replace_all(&s, " ").trim().to_string()
}

const FIRST_CLAUSE_SPLIT_MIN_BYTES: usize = 120;
const FIRST_HARD_CHUNK_MAX_BYTES: usize = 200;
const LATER_CLAUSE_SPLIT_MIN_BYTES: usize = 240;
const LATER_HARD_CHUNK_MAX_BYTES: usize = 320;

/// Natural inter-chunk breath pause (ms) inserted in the persistent PCM stream
/// between adjacent spoken chunks: short breath for mid-sentence comma/clause
/// splits, normal cadence pause for sentence-ending punctuation.
pub fn pause_after_chunk_ms(chunk: &str) -> u64 {
    let trimmed = chunk.trim_end();
    if trimmed.ends_with([',', ';', ':', '—', '–']) {
        60
    } else if trimmed.ends_with(['.', '!', '?']) {
        165
    } else {
        110
    }
}

/// Incremental sentence chunker buffering streamed LLM deltas into speakable sentences.
pub struct SentenceBuffer {
    buf: String,
    in_code_fence: bool,
    emitted_any: bool,
}

impl Default for SentenceBuffer {
    fn default() -> Self {
        Self::new()
    }
}

impl SentenceBuffer {
    pub fn new() -> Self {
        Self {
            buf: String::new(),
            in_code_fence: false,
            emitted_any: false,
        }
    }

    fn drain_code_fences(&mut self, emitted: &mut Vec<String>) {
        while let Some(idx) = self.buf.find("```") {
            if self.in_code_fence {
                self.buf.drain(..idx + 3);
                self.in_code_fence = false;
            } else {
                let prefix = self.buf[..idx].to_string();
                self.buf.drain(..idx + 3);
                self.in_code_fence = true;
                let cleaned = clean_for_speech(&prefix);
                if !cleaned.is_empty() {
                    self.emitted_any = true;
                    emitted.push(cleaned);
                }
            }
        }
    }

    pub fn push(&mut self, delta: &str) -> Vec<String> {
        self.buf.push_str(delta);
        let mut emitted = Vec::new();
        self.drain_code_fences(&mut emitted);
        if self.in_code_fence {
            // Preserve up to 2 trailing backticks in case a closing ``` is split across tokens.
            let trailing_bt = self.buf.bytes().rev().take_while(|&b| b == b'`').count().min(2);
            self.buf.clear();
            for _ in 0..trailing_bt {
                self.buf.push('`');
            }
            return emitted;
        }
        emitted.extend(self.extract_ready_sentences());
        emitted
    }

    pub fn flush(&mut self) -> Vec<String> {
        let mut emitted = Vec::new();
        self.drain_code_fences(&mut emitted);
        if self.in_code_fence {
            self.buf.clear();
            self.in_code_fence = false;
            return emitted;
        }
        emitted.extend(self.extract_ready_sentences());
        let cleaned = clean_for_speech(&std::mem::take(&mut self.buf));
        if !cleaned.is_empty() {
            self.emitted_any = true;
            emitted.push(cleaned);
        }
        emitted
    }

    fn extract_ready_sentences(&mut self) -> Vec<String> {
        let mut out = Vec::new();
        loop {
            let (clause_min, hard_max) = if self.emitted_any {
                (LATER_CLAUSE_SPLIT_MIN_BYTES, LATER_HARD_CHUNK_MAX_BYTES)
            } else {
                (FIRST_CLAUSE_SPLIT_MIN_BYTES, FIRST_HARD_CHUNK_MAX_BYTES)
            };
            let split_at = find_sentence_boundary(&self.buf, clause_min, hard_max);
            let Some(end_idx) = split_at else {
                break;
            };
            let raw_sent = self.buf[..end_idx].to_string();
            self.buf.drain(..end_idx);
            let cleaned = clean_for_speech(&raw_sent);
            if !cleaned.is_empty() {
                self.emitted_any = true;
                out.push(cleaned);
            }
        }
        out
    }
}

fn find_sentence_boundary(
    s: &str,
    clause_split_min_bytes: usize,
    hard_chunk_max_bytes: usize,
) -> Option<usize> {
    let bytes = s.as_bytes();
    let mut clause_split: Option<usize> = None;
    let mut space_split: Option<usize> = None;

    for (i, ch) in s.char_indices() {
        let end = i + ch.len_utf8();
        if matches!(ch, '.' | '!' | '?') {
            if end < bytes.len() && bytes[end].is_ascii_whitespace() {
                if ch == '.' {
                    let prefix = &s[..end];
                    let last_word = prefix
                        .split_whitespace()
                        .last()
                        .unwrap_or("")
                        .trim_start_matches(['(', '[', '"', '\'', '“', '‘'])
                        .to_ascii_lowercase();
                    if ABBREVIATIONS.contains(&last_word.as_str()) {
                        continue;
                    }
                    // Don't split decimal numbers like 3.14
                    if i > 0
                        && bytes[i - 1].is_ascii_digit()
                        && end < bytes.len()
                        && bytes[end].is_ascii_digit()
                    {
                        continue;
                    }
                }
                return Some(end);
            }
        } else if ch == '\n' && i >= 20 {
            return Some(end);
        } else if i >= clause_split_min_bytes
            && clause_split.is_none()
            && ((matches!(ch, ',' | ';' | ':')
                && end < bytes.len()
                && bytes[end].is_ascii_whitespace())
                || matches!(ch, '—' | '–'))
        {
            clause_split = Some(end);
        } else if i >= hard_chunk_max_bytes && ch.is_ascii_whitespace() {
            space_split = Some(end);
            break;
        }
    }

    if s.len() >= hard_chunk_max_bytes {
        clause_split.or(space_split)
    } else if s.len() >= clause_split_min_bytes + 24 {
        clause_split
    } else {
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sentence_buffer_handles_post_fence_text_and_split_closing_fence() {
        let mut sb = SentenceBuffer::new();
        let mut all = sb.push("Before code. ```rust\nfn main() {}\n``` After code.");
        all.extend(sb.flush());
        let joined = all.join(" ");
        assert!(joined.contains("Before code."), "got: {joined}");
        assert!(joined.contains("After code."), "got: {joined}");
        assert!(!joined.contains("fn main"), "got: {joined}");

        // Split closing fence across tokens (` + ``)
        let mut sb2 = SentenceBuffer::new();
        let mut all2 = sb2.push("Intro. ```\ncode`");
        all2.extend(sb2.push("`` Done speaking."));
        all2.extend(sb2.flush());
        let joined2 = all2.join(" ");
        assert!(joined2.contains("Intro."), "got: {joined2}");
        assert!(joined2.contains("Done speaking."), "got: {joined2}");
    }

    #[test]
    fn clean_for_speech_handles_coding_symbols_urls_italics_and_abbreviations() {
        let cleaned = clean_for_speech(
            "In C# and C++, check if x > 5 and y != 0 (see https://docs.rs/tokio/latest/tokio/ for _details_ and __notes__).",
        );
        assert!(cleaned.contains("C sharp"), "got: {cleaned}");
        assert!(cleaned.contains("C plus plus"), "got: {cleaned}");
        assert!(cleaned.contains("x greater than 5"), "got: {cleaned}");
        assert!(cleaned.contains("y not equal to 0"), "got: {cleaned}");
        assert!(cleaned.contains("docs.rs"), "got: {cleaned}");
        assert!(!cleaned.contains("https://"), "got: {cleaned}");
        assert!(cleaned.contains("details"), "got: {cleaned}");
        assert!(!cleaned.contains("_details_"), "got: {cleaned}");
        assert!(cleaned.contains("notes"), "got: {cleaned}");

        // Parenthesized abbreviation `(e.g. foo)` must not split early.
        let mut sb = SentenceBuffer::new();
        let chunks = sb.push("Use a fast tool (e.g. ripgrep) when searching. Next sentence.");
        assert_eq!(chunks.len(), 1);
        assert!(chunks[0].contains("(e.g. ripgrep)"), "got: {:?}", chunks);
    }

    #[test]
    fn sentence_buffer_splits_very_long_sentences_on_clauses() {
        let long = "This is a deliberately long explanation about how PipeWire audio pipelines route streams between capture nodes and playback sinks without adding latency, and it continues for another clause so Kokoro can synthesize smaller chunks quickly for snappier barge-in.";
        let mut sb = SentenceBuffer::new();
        let mut chunks = sb.push(long);
        chunks.extend(sb.flush());
        assert!(
            chunks.len() >= 2,
            "expected long sentence to split on clause boundary, got: {chunks:?}"
        );
        assert_eq!(pause_after_chunk_ms("First clause,"), 60);
        assert_eq!(pause_after_chunk_ms("Complete sentence."), 165);

        // Subsequent medium sentences (<240 bytes) keep commas intact in one Kokoro pass.
        let mut sb2 = SentenceBuffer::new();
        let mut out2 = sb2.push("Short intro. ");
        out2.extend(sb2.push(
            "When you use a persistent audio stream, the pauses between clauses stay completely natural without extra process spawns.",
        ));
        out2.extend(sb2.flush());
        assert_eq!(out2.len(), 2, "expected 2 natural sentences, got: {out2:?}");
    }
}
