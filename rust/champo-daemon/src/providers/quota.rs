use crate::providers::RateLimitSnapshot;
use champo_proto::now_ms;
use chrono::{Duration as ChronoDuration, TimeZone, Timelike, Utc};
use regex::Regex;
use std::collections::BTreeMap;
use std::sync::OnceLock;

#[derive(Debug, Clone, Copy)]
pub struct ProviderQuotaBaseline {
    pub label: &'static str,
    pub requests_limit: Option<i64>,
    pub tokens_limit: Option<i64>,
    pub reset_utc_hour: u32,
    pub unlimited: bool,
}

pub fn get_quota_baseline(provider_id: &str) -> ProviderQuotaBaseline {
    match provider_id {
        "groq" => ProviderQuotaBaseline {
            label: "Groq",
            requests_limit: Some(1_000),
            tokens_limit: Some(200_000),
            reset_utc_hour: 0,
            unlimited: false,
        },
        "gemini" => ProviderQuotaBaseline {
            label: "Gemini",
            requests_limit: Some(1_000),
            tokens_limit: Some(250_000),
            reset_utc_hour: 8,
            unlimited: false,
        },
        "cloudflare" => ProviderQuotaBaseline {
            label: "Cloudflare",
            requests_limit: Some(500),
            tokens_limit: Some(150_000),
            reset_utc_hour: 0,
            unlimited: false,
        },
        "openrouter" => ProviderQuotaBaseline {
            label: "OpenRouter",
            requests_limit: Some(50),
            tokens_limit: Some(100_000),
            reset_utc_hour: 0,
            unlimited: false,
        },
        "nvidia" => ProviderQuotaBaseline {
            label: "NVIDIA",
            requests_limit: Some(1_000),
            tokens_limit: Some(200_000),
            reset_utc_hour: 0,
            unlimited: false,
        },
        _ => ProviderQuotaBaseline {
            label: "Provider",
            requests_limit: Some(500),
            tokens_limit: Some(100_000),
            reset_utc_hour: 0,
            unlimited: false,
        },
    }
}

fn duration_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?i)(\d+(?:\.\d+)?)\s*(ms|h|m|s)").unwrap())
}

fn full_duration_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?i)^\s*(?:\d+(?:\.\d+)?\s*(?:ms|h|m|s)\s*)+$").unwrap())
}

/// Parse rate-limit reset strings like `'2m59.56s'`, `'1h20m'`, `'45'`, `'500ms'`, or RFC 2822 HTTP-dates into seconds.
pub fn parse_reset_duration_sec(raw: Option<&str>) -> Option<f64> {
    parse_reset_duration_sec_at(raw, None)
}

fn parse_reset_duration_sec_at(raw: Option<&str>, now_override_ms: Option<i64>) -> Option<f64> {
    let val = raw?.trim();
    if val.is_empty() {
        return None;
    }
    let now_sec = now_override_ms.unwrap_or_else(now_ms) as f64 / 1000.0;
    if let Ok(mut num) = val.parse::<f64>() {
        if !num.is_finite() {
            return None;
        }
        if num > 1_000_000_000.0 {
            if num > 1_000_000_000_000.0 {
                num /= 1000.0;
            }
            return Some((num - now_sec).max(0.0));
        }
        return Some(num.max(0.0));
    }
    // Parse RFC 2822 / HTTP-date Retry-After headers (e.g. "Thu, 21 May 2026 07:28:00 GMT").
    if let Ok(dt) = chrono::DateTime::parse_from_rfc2822(val) {
        let target_sec = dt.timestamp_millis() as f64 / 1000.0;
        return Some((target_sec - now_sec).max(0.0));
    }

    if !full_duration_re().is_match(val) {
        return None;
    }

    let mut total_sec = 0.0;
    let mut matched = false;
    for cap in duration_re().captures_iter(val) {
        matched = true;
        let amount: f64 = cap[1].parse().unwrap_or(0.0);
        match cap[2].to_ascii_lowercase().as_str() {
            "h" => total_sec += amount * 3600.0,
            "m" => total_sec += amount * 60.0,
            "s" => total_sec += amount,
            "ms" => total_sec += amount / 1000.0,
            _ => {}
        }
    }
    if matched {
        Some(total_sec.max(0.0))
    } else {
        None
    }
}

fn parse_int(raw: Option<&String>) -> Option<i64> {
    raw?.trim().parse::<f64>().ok().map(|v| v as i64)
}

pub fn parse_rate_limit_headers(
    headers: &BTreeMap<String, String>,
    now_override_ms: Option<i64>,
) -> Option<RateLimitSnapshot> {
    if headers.is_empty() {
        return None;
    }
    let now = now_override_ms.unwrap_or_else(now_ms);
    let req_limit = parse_int(headers.get("x-ratelimit-limit-requests"));
    let req_rem = parse_int(headers.get("x-ratelimit-remaining-requests"));
    let tok_limit = parse_int(headers.get("x-ratelimit-limit-tokens"));
    let tok_rem = parse_int(headers.get("x-ratelimit-remaining-tokens"));

    let req_reset = parse_reset_duration_sec_at(
        headers.get("x-ratelimit-reset-requests").map(String::as_str),
        Some(now),
    );
    let tok_reset = parse_reset_duration_sec_at(
        headers.get("x-ratelimit-reset-tokens").map(String::as_str),
        Some(now),
    );
    let retry_after = parse_reset_duration_sec_at(
        headers.get("retry-after").map(String::as_str),
        Some(now),
    );

    if req_limit.is_none()
        && req_rem.is_none()
        && tok_limit.is_none()
        && tok_rem.is_none()
        && req_reset.is_none()
        && tok_reset.is_none()
        && retry_after.is_none()
    {
        return None;
    }

    let max_reset = [req_reset, tok_reset, retry_after]
        .into_iter()
        .flatten()
        .fold(None::<f64>, |acc, v| Some(acc.map_or(v, |a| a.max(v))));
    let reset_at_ms = max_reset.map(|s| now + (s * 1000.0) as i64);

    Some(RateLimitSnapshot {
        requests_limit: req_limit,
        requests_remaining: req_rem,
        tokens_limit: tok_limit,
        tokens_remaining: tok_rem,
        reset_at_ms,
        retry_after_sec: retry_after,
        observed_at_ms: now,
    })
}

pub fn next_daily_reset_ms(reset_utc_hour: u32, now_override_ms: Option<i64>) -> i64 {
    let now_dt = match now_override_ms {
        Some(ms) => Utc.timestamp_millis_opt(ms).single().unwrap_or_else(Utc::now),
        None => Utc::now(),
    };
    let mut candidate = now_dt
        .with_hour(reset_utc_hour % 24)
        .and_then(|d| d.with_minute(0))
        .and_then(|d| d.with_second(0))
        .and_then(|d| d.with_nanosecond(0))
        .unwrap_or(now_dt);
    if candidate <= now_dt {
        candidate += ChronoDuration::days(1);
    }
    candidate.timestamp_millis()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_compound_reset_durations() {
        assert!((parse_reset_duration_sec(Some("2m59.5s")).unwrap() - 179.5).abs() < 0.01);
        assert!((parse_reset_duration_sec(Some("500ms")).unwrap() - 0.5).abs() < 0.001);
        assert!((parse_reset_duration_sec(Some("45")).unwrap() - 45.0).abs() < 0.01);
    }
}
