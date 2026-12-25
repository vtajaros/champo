//! Deterministic stdin/stdout JSONL harness inspector for `eval_verbosity_replay.py`.
//!
//! Reads JSON objects line-by-line:
//!   {"text": "...", "has_prior_turns": false, "speak_reply": false,
//!    "previous_turn_had_code": false, "sticky_provider": null,
//!    "sticky_model": null, "response_style": null}
//!
//! Emits one JSON object per line with the exact `champo-daemon` classification,
//! routing decision, Groq `reasoning_effort`, and assembled `system_prompt`.

use champo_daemon::intent::{classify_turn, ResponseStylePref};
use champo_daemon::orchestrator::DEFAULT_SYSTEM_PROMPT;
use champo_daemon::providers::router::{decide_route, RouteInputs};
use champo_proto::RoutingMode;
use serde::Deserialize;
use serde_json::json;
use std::collections::BTreeMap;
use std::io::{self, BufRead, Write};

#[derive(Deserialize)]
struct InspectRequest {
    text: String,
    #[serde(default)]
    has_prior_turns: bool,
    #[serde(default)]
    speak_reply: bool,
    #[serde(default)]
    previous_turn_had_code: bool,
    #[serde(default)]
    sticky_provider: Option<String>,
    #[serde(default)]
    sticky_model: Option<String>,
    #[serde(default)]
    response_style: Option<String>,
    #[serde(default)]
    balance_turn_index: Option<usize>,
    #[serde(default)]
    routing_mode: Option<String>,
    #[serde(default)]
    available_keys: Option<BTreeMap<String, bool>>,
}

fn main() -> io::Result<()> {
    let stdin = io::stdin();
    let stdout = io::stdout();
    let mut out = io::BufWriter::new(stdout.lock());

    let default_keys = BTreeMap::from([("groq".to_string(), true), ("gemini".to_string(), true)]);
    let pool = vec![
        ("groq".to_string(), "openai/gpt-oss-120b".to_string()),
        ("gemini".to_string(), "gemini-3.5-flash-lite".to_string()),
    ];

    for (idx, line_res) in stdin.lock().lines().enumerate() {
        let line = line_res?;
        if line.trim().is_empty() {
            continue;
        }
        let req: InspectRequest = serde_json::from_str(&line).map_err(|e| {
            io::Error::new(io::ErrorKind::InvalidData, format!("invalid json on line {}: {e}", idx + 1))
        })?;

        let pref = req.response_style.as_deref().and_then(ResponseStylePref::parse);
        let plan = classify_turn(&req.text, req.has_prior_turns, req.speak_reply, pref);
        let routing_mode = match req.routing_mode.as_deref() {
            Some(m) if m.eq_ignore_ascii_case("manual") => RoutingMode::Manual,
            _ => RoutingMode::Auto,
        };
        let keys = req.available_keys.as_ref().unwrap_or(&default_keys);
        let route = decide_route(&RouteInputs {
            user_text: &req.text,
            active_provider: "groq",
            active_model: "openai/gpt-oss-120b",
            routing_mode,
            fallback_enabled: true,
            default_groq_model: "openai/gpt-oss-120b",
            default_gemini_model: "gemini-3.5-flash-lite",
            has_attachments: false,
            privacy_google_only: false,
            available_keys: Some(keys),
            balance_turn_index: req.balance_turn_index.or(Some(idx)),
            balanced_pool: &pool,
            previous_turn_had_code: req.previous_turn_had_code,
            sticky_provider: req.sticky_provider.as_deref(),
            sticky_model: req.sticky_model.as_deref(),
            turn_intent: plan.intent,
        });

        let mut system_prompt = DEFAULT_SYSTEM_PROMPT.to_string();
        if let Some(ref style) = req.response_style {
            system_prompt.push_str("\n\n[Saved User Preferences]\n");
            system_prompt.push_str(&format!("- response_style: {style}\n"));
        }
        system_prompt.push_str("\n\n");
        system_prompt.push_str(&plan.prompt_directive());

        let payload = json!({
            "intent": plan.intent.as_str(),
            "explicit_override": plan.explicit_override.map(|i| i.as_str()),
            "voice_mode": plan.voice_mode,
            "reasoning_effort": plan.groq_reasoning_effort().as_str(),
            "route_provider": route.provider_id,
            "route_model": route.model,
            "route_reason": route.reason,
            "directive": plan.prompt_directive(),
            "system_prompt": system_prompt,
        });
        serde_json::to_writer(&mut out, &payload)?;
        out.write_all(b"\n")?;
    }
    out.flush()
}
