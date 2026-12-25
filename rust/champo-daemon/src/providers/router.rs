use crate::intent::TurnIntent;
use champo_proto::RoutingMode;
use regex::Regex;
use std::collections::{BTreeMap, HashSet};
use std::sync::OnceLock;

const GEMINI_DEEP_REASONING_MODEL: &str = "gemini-4-hydrogen";
const LONG_PROMPT_THRESHOLD_CHARS: usize = 600;

const CODING_MODEL_RANKING: &[(&str, &str)] = &[
    ("groq", "openai/gpt-oss-120b"),
    ("gemini", "gemini-4-hydrogen"),
    ("gemini", "gemini-3.8-flash"),
    ("cloudflare", "@cf/qwen/qwen2.5-coder-32b-instruct"),
    ("openrouter", "deepseek/deepseek-r1-0528:free"),
    ("nvidia", "nvidia/nemotron-3.5-super-vl-120b-a12b"),
];

const CODING_SYMBOL_CUES: &[&str] = &[
    "```",
    "c++",
    "c#",
    ".py",
    ".js",
    ".ts",
    ".rs",
    ".go",
    ".qml",
    ".sh",
    ".sql",
    "def ",
    "async def ",
    "import ",
    "from ",
    "const ",
    "let ",
    "fn ",
    "#!/",
    "SELECT ",
    "select ",
    "CREATE TABLE",
    "Traceback (most recent call last)",
];

const DEEP_REASONING_CUES: &[&str] = &[
    "deep analysis",
    "deep dive",
    "architecture",
    "architectural",
    "trade-off",
    "tradeoff",
    "root cause",
    "step by step",
    "comprehensive review",
    "design document",
    "refactor plan",
    "formal proof",
    "prove that",
    "compare in detail",
];

const ANALYSIS_CUES: &[&str] = &[
    "analyze",
    "analyse",
    "summarize",
    "summarise",
    "explain in detail",
    "diagnose",
    "evaluate",
    "compare",
    "critique",
    "research",
    "essay",
];

fn coding_word_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?i)\b(python|py|javascript|typescript|tsx|jsx|rust|golang|java|kotlin|swift|ruby|php|perl|lua|zig|elixir|haskell|scala|dart|bash|zsh|powershell|qml|qtquick|sql|sqlite|postgres|postgresql|mysql|mongodb|graphql|html|css|scss|tailwind|react|vue|svelte|nextjs|django|fastapi|flask|regex|regexp|dockerfile|docker|kubernetes|terraform|cmake|makefile|pytest|unittest|mypy|ruff|eslint|cargo|npm|pnpm|pip|uv|git|code|coding|program|programming|script|scripting|function|method|class|struct|enum|interface|algorithm|leetcode|snippet|boilerplate|debug|debugging|traceback|stacktrace|exception|segfault|syntax\s+error|compile|compiler|linker|refactor|refactoring|unit\s+test|api\s+endpoint|json|yaml|toml|xml|csv|cli|cron|systemd|hyprland|dict|tuple|vim|nvim|neovim|lazyvim)\b",
        )
        .unwrap()
    })
}

fn email_privacy_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"(?i)\b(?:gmail|e-?mails?|inbox|unread\s+mail|my\s+mail|check\s+mail)\b")
            .unwrap()
    })
}

pub fn is_programming_prompt(text: &str) -> bool {
    if text.is_empty() {
        return false;
    }
    if CODING_SYMBOL_CUES.iter().any(|cue| text.contains(cue)) {
        return true;
    }
    coding_word_re().is_match(text)
}

pub fn is_email_privacy_prompt(text: &str) -> bool {
    email_privacy_re().is_match(text)
}

#[derive(Debug, Clone)]
pub struct RouteDecision {
    pub provider_id: String,
    pub model: String,
    pub fallback_provider_id: Option<String>,
    pub fallback_model: Option<String>,
    pub reason: String,
    pub fallback_chain: Vec<(String, String)>,
}

pub struct RouteInputs<'a> {
    pub user_text: &'a str,
    pub active_provider: &'a str,
    pub active_model: &'a str,
    pub routing_mode: RoutingMode,
    pub fallback_enabled: bool,
    pub default_groq_model: &'a str,
    pub default_gemini_model: &'a str,
    pub has_attachments: bool,
    pub privacy_google_only: bool,
    pub available_keys: Option<&'a BTreeMap<String, bool>>,
    pub balance_turn_index: Option<usize>,
    pub balanced_pool: &'a [(String, String)],
    pub previous_turn_had_code: bool,
    pub sticky_provider: Option<&'a str>,
    pub sticky_model: Option<&'a str>,
    pub turn_intent: TurnIntent,
}

fn is_deep_coding_model(provider_id: Option<&str>, model: Option<&str>) -> bool {
    matches!(
        (provider_id, model),
        (Some("groq"), Some("openai/gpt-oss-120b"))
            | (Some("gemini"), Some(GEMINI_DEEP_REASONING_MODEL))
    )
}

fn build_deep_coding_route(
    input: &RouteInputs<'_>,
    ready_pool: &[(String, String)],
    reason: &str,
) -> Option<RouteDecision> {
    let allowed: HashSet<&str> = match input.available_keys {
        Some(map) => map
            .iter()
            .filter(|(_, &ok)| ok)
            .map(|(k, _)| k.as_str())
            .collect(),
        None if !input.balanced_pool.is_empty() => {
            input.balanced_pool.iter().map(|(k, _)| k.as_str()).collect()
        }
        None => ["groq", "gemini"].into_iter().collect(),
    };
    let coding_candidates: Vec<(String, String)> = CODING_MODEL_RANKING
        .iter()
        .filter(|(pid, _)| allowed.contains(*pid))
        .map(|(pid, m)| ((*pid).to_string(), (*m).to_string()))
        .collect();
    if coding_candidates.is_empty() {
        return None;
    }
    let (pid, pmodel) = coding_candidates[0].clone();
    let mut fb_list = Vec::new();
    if input.fallback_enabled {
        fb_list.extend(coding_candidates[1..].iter().cloned());
        for (rpid, rm) in ready_pool {
            if (rpid.as_str(), rm.as_str()) != (pid.as_str(), pmodel.as_str())
                && fb_list.iter().all(|(e1, e2)| (e1, e2) != (rpid, rm))
            {
                fb_list.push((rpid.clone(), rm.clone()));
            }
        }
    }
    let first = fb_list.first().cloned();
    Some(RouteDecision {
        provider_id: pid,
        model: pmodel,
        fallback_provider_id: first.as_ref().map(|x| x.0.clone()),
        fallback_model: first.map(|x| x.1),
        reason: reason.to_string(),
        fallback_chain: fb_list,
    })
}

fn is_fast_primary(pid: &str) -> bool {
    matches!(pid, "groq" | "gemini")
}

fn key_available(keys: Option<&BTreeMap<String, bool>>, pid: &str) -> bool {
    match keys {
        None => true,
        Some(map) => map.get(pid).copied().unwrap_or(true),
    }
}

fn secondary_target(
    primary_id: &str,
    default_groq: &str,
    default_gemini: &str,
    pool: &[(String, String)],
) -> (String, String) {
    for (pid, model) in pool {
        if pid != primary_id {
            return (pid.clone(), model.clone());
        }
    }
    if primary_id == "groq" {
        ("gemini".to_string(), default_gemini.to_string())
    } else {
        ("groq".to_string(), default_groq.to_string())
    }
}

fn fallback_chain_for(
    primary_id: &str,
    sec_id: &str,
    sec_model: &str,
    fallback_enabled: bool,
    available_keys: Option<&BTreeMap<String, bool>>,
    pool: &[(String, String)],
) -> (Option<String>, Option<String>, Vec<(String, String)>) {
    if !fallback_enabled {
        return (None, None, Vec::new());
    }
    let mut chain: Vec<(String, String)> = Vec::new();
    if key_available(available_keys, sec_id) && sec_id != primary_id {
        chain.push((sec_id.to_string(), sec_model.to_string()));
    }
    for (pid, model) in pool {
        if pid != primary_id
            && chain.iter().all(|(eid, _)| eid != pid)
            && key_available(available_keys, pid)
        {
            chain.push((pid.clone(), model.clone()));
        }
    }
    if chain.is_empty() {
        (None, None, Vec::new())
    } else {
        let first = chain[0].clone();
        (Some(first.0), Some(first.1), chain)
    }
}

pub fn decide_route(input: &RouteInputs<'_>) -> RouteDecision {
    // Hard privacy lock: email turns stay strictly on Google Gemini.
    if input.privacy_google_only || is_email_privacy_prompt(input.user_text) {
        return RouteDecision {
            provider_id: "gemini".to_string(),
            model: input.default_gemini_model.to_string(),
            fallback_provider_id: None,
            fallback_model: None,
            reason: "privacy_google_only".to_string(),
            fallback_chain: Vec::new(),
        };
    }

    let mut ready_pool: Vec<(String, String)> = input
        .balanced_pool
        .iter()
        .filter(|(pid, _)| key_available(input.available_keys, pid))
        .cloned()
        .collect();
    ready_pool.sort_by_key(|(pid, _)| if is_fast_primary(pid) { 0 } else { 1 });

    let fast_pool: Vec<(String, String)> = ready_pool
        .iter()
        .filter(|(pid, _)| is_fast_primary(pid))
        .cloned()
        .collect();
    let primary_pool = if !fast_pool.is_empty() {
        &fast_pool
    } else {
        &ready_pool
    };

    if input.routing_mode == RoutingMode::Manual {
        if input.has_attachments
            && input.active_provider != "gemini"
            && key_available(input.available_keys, "gemini")
        {
            return RouteDecision {
                provider_id: "gemini".to_string(),
                model: input.default_gemini_model.to_string(),
                fallback_provider_id: None,
                fallback_model: None,
                reason: "vision_auto_route".to_string(),
                fallback_chain: Vec::new(),
            };
        }
        let (sec_id, sec_model) = secondary_target(
            input.active_provider,
            input.default_groq_model,
            input.default_gemini_model,
            &ready_pool,
        );
        let (fb_id, fb_model, fb_chain) = fallback_chain_for(
            input.active_provider,
            &sec_id,
            &sec_model,
            input.fallback_enabled,
            input.available_keys,
            &ready_pool,
        );
        return RouteDecision {
            provider_id: input.active_provider.to_string(),
            model: input.active_model.to_string(),
            fallback_provider_id: fb_id,
            fallback_model: fb_model,
            reason: "manual_selection".to_string(),
            fallback_chain: fb_chain,
        };
    }

    // AUTO mode heuristics
    let lower_text = input.user_text.to_lowercase();
    let is_coding = is_programming_prompt(input.user_text);

    if input.has_attachments {
        let model = if DEEP_REASONING_CUES.iter().any(|c| lower_text.contains(c)) {
            GEMINI_DEEP_REASONING_MODEL.to_string()
        } else {
            input.default_gemini_model.to_string()
        };
        // Never silently fall back to non-vision providers (e.g. Groq) when images are attached.
        return RouteDecision {
            provider_id: "gemini".to_string(),
            model,
            fallback_provider_id: None,
            fallback_model: None,
            reason: "auto_attachments".to_string(),
            fallback_chain: Vec::new(),
        };
    }

    let (primary_id, primary_model, reason): (String, String, String) = if DEEP_REASONING_CUES
        .iter()
        .any(|c| lower_text.contains(c))
    {
        (
            "gemini".to_string(),
            GEMINI_DEEP_REASONING_MODEL.to_string(),
            "auto_deep_reasoning".to_string(),
        )
    } else if (is_coding || input.previous_turn_had_code)
        && input.turn_intent == TurnIntent::Deep
        && !is_deep_coding_model(input.sticky_provider, input.sticky_model)
    {
        let reason = if input.sticky_provider.is_some() {
            "auto_coding_deep_escalate"
        } else if is_coding {
            "auto_coding_deep"
        } else {
            "auto_coding_sticky"
        };
        if let Some(dec) = build_deep_coding_route(input, &ready_pool, reason) {
            return dec;
        }
        (
            "groq".to_string(),
            input.default_groq_model.to_string(),
            "auto_fast_default".to_string(),
        )
    } else if let Some(sticky_pid) = input
        .sticky_provider
        .filter(|pid| key_available(input.available_keys, pid))
    {
        let model = if let Some(sm) = input.sticky_model {
            sm.to_string()
        } else if let Some((_, m)) = ready_pool.iter().find(|(p, _)| p == sticky_pid) {
            m.clone()
        } else if sticky_pid == "gemini" {
            input.default_gemini_model.to_string()
        } else {
            input.default_groq_model.to_string()
        };
        (
            sticky_pid.to_string(),
            model,
            "auto_thread_sticky".to_string(),
        )
    } else if is_coding || input.previous_turn_had_code {
        if input.turn_intent != TurnIntent::Deep && key_available(input.available_keys, "gemini") {
            (
                "gemini".to_string(),
                input.default_gemini_model.to_string(),
                "auto_coding_quick".to_string(),
            )
        } else {
            let reason = if is_coding {
                "auto_coding_deep"
            } else {
                "auto_coding_sticky"
            };
            if let Some(dec) = build_deep_coding_route(input, &ready_pool, reason) {
                return dec;
            }
            (
                "groq".to_string(),
                input.default_groq_model.to_string(),
                "auto_fast_default".to_string(),
            )
        }
    } else if input.user_text.chars().count() >= LONG_PROMPT_THRESHOLD_CHARS {
        (
            "gemini".to_string(),
            input.default_gemini_model.to_string(),
            "auto_long_prompt".to_string(),
        )
    } else if ANALYSIS_CUES.iter().any(|c| lower_text.contains(c)) {
        (
            "gemini".to_string(),
            input.default_gemini_model.to_string(),
            "auto_analysis_cue".to_string(),
        )
    } else if let Some(idx) = input.balance_turn_index {
        if primary_pool.len() >= 2 {
            let (pid, m) = primary_pool[idx % primary_pool.len()].clone();
            let r = format!("auto_balanced_{pid}");
            (pid, m, r)
        } else if primary_pool.len() == 1 {
            let (pid, m) = primary_pool[0].clone();
            let r = format!("auto_balanced_{pid}");
            (pid, m, r)
        } else if idx % 2 == 1 && key_available(input.available_keys, "gemini") {
            (
                "gemini".to_string(),
                input.default_gemini_model.to_string(),
                "auto_balanced_gemini".to_string(),
            )
        } else {
            (
                "groq".to_string(),
                input.default_groq_model.to_string(),
                "auto_balanced_groq".to_string(),
            )
        }
    } else {
        (
            "groq".to_string(),
            input.default_groq_model.to_string(),
            "auto_fast_default".to_string(),
        )
    };

    let (sec_id, sec_model) = secondary_target(
        &primary_id,
        input.default_groq_model,
        input.default_gemini_model,
        &ready_pool,
    );

    if let Some(keys) = input.available_keys {
        if !keys.get(&primary_id).copied().unwrap_or(true)
            && keys.get(&sec_id).copied().unwrap_or(false)
        {
            let remaining: Vec<(String, String)> = ready_pool
                .iter()
                .filter(|(pid, _)| pid != &primary_id)
                .cloned()
                .collect();
            let (fb_id, fb_model, fb_chain) = if remaining.len() >= 2 {
                let (next_id, next_model) = secondary_target(
                    &sec_id,
                    input.default_groq_model,
                    input.default_gemini_model,
                    &remaining,
                );
                fallback_chain_for(
                    &sec_id,
                    &next_id,
                    &next_model,
                    input.fallback_enabled,
                    input.available_keys,
                    &remaining,
                )
            } else {
                (None, None, Vec::new())
            };
            return RouteDecision {
                provider_id: sec_id,
                model: sec_model,
                fallback_provider_id: fb_id,
                fallback_model: fb_model,
                reason: format!("{reason}_key_unavailable"),
                fallback_chain: fb_chain,
            };
        }
    }

    let (fb_id, fb_model, fb_chain) = fallback_chain_for(
        &primary_id,
        &sec_id,
        &sec_model,
        input.fallback_enabled,
        input.available_keys,
        &ready_pool,
    );
    RouteDecision {
        provider_id: primary_id,
        model: primary_model,
        fallback_provider_id: fb_id,
        fallback_model: fb_model,
        reason,
        fallback_chain: fb_chain,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn privacy_locks_email_prompts_to_gemini_without_fallback() {
        let keys = BTreeMap::from([("groq".into(), true), ("gemini".into(), true)]);
        let pool = vec![
            ("groq".into(), "openai/gpt-oss-120b".into()),
            ("gemini".into(), "gemini-3.5-flash-lite".into()),
        ];
        let dec = decide_route(&RouteInputs {
            user_text: "Check my Gmail inbox for receipts",
            active_provider: "groq",
            active_model: "openai/gpt-oss-120b",
            routing_mode: RoutingMode::Auto,
            fallback_enabled: true,
            default_groq_model: "openai/gpt-oss-120b",
            default_gemini_model: "gemini-3.5-flash-lite",
            has_attachments: false,
            privacy_google_only: false,
            available_keys: Some(&keys),
            balance_turn_index: Some(0),
            balanced_pool: &pool,
            previous_turn_had_code: false,
            sticky_provider: None,
            sticky_model: None,
            turn_intent: TurnIntent::QuickLookup,
        });
        assert_eq!(dec.provider_id, "gemini");
        assert_eq!(dec.reason, "privacy_google_only");
        assert!(dec.fallback_chain.is_empty());
    }

    #[test]
    fn routes_deep_coding_prompts_to_coding_ranking() {
        let keys = BTreeMap::from([("groq".into(), true), ("gemini".into(), true)]);
        let pool = vec![
            ("groq".into(), "openai/gpt-oss-120b".into()),
            ("gemini".into(), "gemini-3.5-flash-lite".into()),
        ];
        let dec = decide_route(&RouteInputs {
            user_text: "Review and refactor this Rust JSON parser in detail",
            active_provider: "groq",
            active_model: "openai/gpt-oss-120b",
            routing_mode: RoutingMode::Auto,
            fallback_enabled: true,
            default_groq_model: "openai/gpt-oss-120b",
            default_gemini_model: "gemini-3.5-flash-lite",
            has_attachments: false,
            privacy_google_only: false,
            available_keys: Some(&keys),
            balance_turn_index: Some(0),
            balanced_pool: &pool,
            previous_turn_had_code: false,
            sticky_provider: None,
            sticky_model: None,
            turn_intent: TurnIntent::Deep,
        });
        assert_eq!(dec.provider_id, "groq");
        assert_eq!(dec.model, "openai/gpt-oss-120b");
        assert_eq!(dec.reason, "auto_coding_deep");
        assert!(!dec.fallback_chain.is_empty());
    }

    #[test]
    fn routes_quick_coding_qa_to_flash_lite_with_groq_fallback() {
        let keys = BTreeMap::from([("groq".into(), true), ("gemini".into(), true)]);
        let pool = vec![
            ("groq".into(), "openai/gpt-oss-120b".into()),
            ("gemini".into(), "gemini-3.5-flash-lite".into()),
        ];
        let dec = decide_route(&RouteInputs {
            user_text: "can you edit values in a dict",
            active_provider: "groq",
            active_model: "openai/gpt-oss-120b",
            routing_mode: RoutingMode::Auto,
            fallback_enabled: true,
            default_groq_model: "openai/gpt-oss-120b",
            default_gemini_model: "gemini-3.5-flash-lite",
            has_attachments: false,
            privacy_google_only: false,
            available_keys: Some(&keys),
            balance_turn_index: Some(0),
            balanced_pool: &pool,
            previous_turn_had_code: false,
            sticky_provider: None,
            sticky_model: None,
            turn_intent: TurnIntent::YesNo,
        });
        assert_eq!(dec.provider_id, "gemini");
        assert_eq!(dec.model, "gemini-3.5-flash-lite");
        assert_eq!(dec.reason, "auto_coding_quick");
        assert_eq!(dec.fallback_provider_id.as_deref(), Some("groq"));
    }

    #[test]
    fn escalates_sticky_flash_lite_up_on_deep_coding_but_keeps_sticky_120b_on_quick_followup() {
        let keys = BTreeMap::from([("groq".into(), true), ("gemini".into(), true)]);
        let pool = vec![
            ("groq".into(), "openai/gpt-oss-120b".into()),
            ("gemini".into(), "gemini-3.5-flash-lite".into()),
        ];

        // Sticky flash-lite -> Deep coding escalates UP to gpt-oss-120b
        let escalated = decide_route(&RouteInputs {
            user_text: "rate this python code that i wrote",
            active_provider: "groq",
            active_model: "openai/gpt-oss-120b",
            routing_mode: RoutingMode::Auto,
            fallback_enabled: true,
            default_groq_model: "openai/gpt-oss-120b",
            default_gemini_model: "gemini-3.5-flash-lite",
            has_attachments: false,
            privacy_google_only: false,
            available_keys: Some(&keys),
            balance_turn_index: None,
            balanced_pool: &pool,
            previous_turn_had_code: true,
            sticky_provider: Some("gemini"),
            sticky_model: Some("gemini-3.5-flash-lite"),
            turn_intent: TurnIntent::Deep,
        });
        assert_eq!(escalated.provider_id, "groq");
        assert_eq!(escalated.model, "openai/gpt-oss-120b");
        assert_eq!(escalated.reason, "auto_coding_deep_escalate");

        // Sticky gpt-oss-120b -> Quick yes/no follow-up stays on 120b (tamed via prompt + reasoning_effort)
        let kept_sticky = decide_route(&RouteInputs {
            user_text: "does the word is mean the == operator?",
            active_provider: "groq",
            active_model: "openai/gpt-oss-120b",
            routing_mode: RoutingMode::Auto,
            fallback_enabled: true,
            default_groq_model: "openai/gpt-oss-120b",
            default_gemini_model: "gemini-3.5-flash-lite",
            has_attachments: false,
            privacy_google_only: false,
            available_keys: Some(&keys),
            balance_turn_index: None,
            balanced_pool: &pool,
            previous_turn_had_code: true,
            sticky_provider: Some("groq"),
            sticky_model: Some("openai/gpt-oss-120b"),
            turn_intent: TurnIntent::YesNo,
        });
        assert_eq!(kept_sticky.provider_id, "groq");
        assert_eq!(kept_sticky.model, "openai/gpt-oss-120b");
        assert_eq!(kept_sticky.reason, "auto_thread_sticky");
    }

    #[test]
    fn auto_mode_attachments_never_fallback_to_non_vision_provider() {
        let mut keys = BTreeMap::new();
        keys.insert("groq".into(), true);
        keys.insert("gemini".into(), false);
        let pool = vec![
            ("groq".into(), "openai/gpt-oss-120b".into()),
            ("gemini".into(), "gemini-3.5-flash-lite".into()),
        ];

        let dec = decide_route(&RouteInputs {
            user_text: "what is in this screenshot?",
            active_provider: "groq",
            active_model: "openai/gpt-oss-120b",
            routing_mode: RoutingMode::Auto,
            fallback_enabled: true,
            default_groq_model: "openai/gpt-oss-120b",
            default_gemini_model: "gemini-3.5-flash-lite",
            has_attachments: true,
            privacy_google_only: false,
            available_keys: Some(&keys),
            balance_turn_index: None,
            balanced_pool: &pool,
            previous_turn_had_code: false,
            sticky_provider: None,
            sticky_model: None,
            turn_intent: TurnIntent::QuickLookup,
        });
        assert_eq!(dec.provider_id, "gemini");
        assert!(dec.fallback_provider_id.is_none());
        assert!(dec.fallback_chain.is_empty());
    }
}
