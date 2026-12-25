use crate::providers::quota::{get_quota_baseline, next_daily_reset_ms};
use crate::intent::TurnIntent;
use crate::providers::router::{decide_route, RouteDecision, RouteInputs};
use crate::providers::{
    AiProvider, GenerationOptions, RateLimitSnapshot, StreamEvent, ToolDefinition,
};
use champo_proto::protocol::TransferDecision;
use champo_proto::{
    now_ms, ChampoError, ContextTransferPolicy, ErrorCode, Message, RoutingMode, ThinkingLevel,
    Usage,
};
use serde_json::{json, Value};
use std::collections::{BTreeMap, HashMap};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;
use tokio::sync::{mpsc, RwLock};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ContextTransferAction {
    ProceedCarry,
    ProceedIsolated,
    AskUser,
}

#[derive(Debug, Clone, Default)]
pub struct ProviderUsageCounter {
    pub requests: u64,
    pub prompt_tokens: u64,
    pub completion_tokens: u64,
}

#[derive(Debug, Clone)]
pub struct StreamChunkEnvelope {
    pub event: StreamEvent,
    pub provider_id: String,
    pub model: String,
    pub fallback_used: bool,
    pub context_isolated: bool,
    pub fallback_error: Option<ChampoError>,
    pub stream_reset: bool,
}

pub struct ProviderManager {
    providers: Vec<Arc<dyn AiProvider>>,
    by_id: HashMap<String, Arc<dyn AiProvider>>,
    pub active_provider: RwLock<String>,
    pub active_model: RwLock<String>,
    pub routing_mode: RwLock<RoutingMode>,
    pub fallback_enabled: RwLock<bool>,
    pub context_transfer_policy: RwLock<ContextTransferPolicy>,
    pub thinking_level: RwLock<Option<ThinkingLevel>>,
    usage_total: RwLock<ProviderUsageCounter>,
    usage_by_provider: RwLock<BTreeMap<String, ProviderUsageCounter>>,
    rate_limit_info: RwLock<HashMap<String, RateLimitSnapshot>>,
    rate_limited_until_ms: RwLock<HashMap<String, i64>>,
    auto_turn_counter: AtomicUsize,
}

impl ProviderManager {
    #[allow(clippy::too_many_arguments)]
    pub fn new(
        providers: Vec<Arc<dyn AiProvider>>,
        active_provider: String,
        active_model: String,
        routing_mode: RoutingMode,
        fallback_enabled: bool,
        context_transfer_policy: ContextTransferPolicy,
        thinking_level: Option<ThinkingLevel>,
    ) -> Self {
        let mut by_id = HashMap::new();
        let mut usage_by_provider = BTreeMap::new();
        for p in &providers {
            let pid = p.provider_id().to_string();
            by_id.insert(pid.clone(), Arc::clone(p));
            usage_by_provider.insert(pid, ProviderUsageCounter::default());
        }
        Self {
            providers,
            by_id,
            active_provider: RwLock::new(active_provider),
            active_model: RwLock::new(active_model),
            routing_mode: RwLock::new(routing_mode),
            fallback_enabled: RwLock::new(fallback_enabled),
            context_transfer_policy: RwLock::new(context_transfer_policy),
            thinking_level: RwLock::new(thinking_level),
            usage_total: RwLock::new(ProviderUsageCounter::default()),
            usage_by_provider: RwLock::new(usage_by_provider),
            rate_limit_info: RwLock::new(HashMap::new()),
            rate_limited_until_ms: RwLock::new(HashMap::new()),
            auto_turn_counter: AtomicUsize::new(0),
        }
    }

    pub fn get_provider(&self, provider_id: &str) -> Result<Arc<dyn AiProvider>, ChampoError> {
        self.by_id.get(provider_id).cloned().ok_or_else(|| {
            ChampoError::invalid_request(format!("Unknown provider: '{provider_id}'."))
        })
    }

    pub fn validate_selection(
        &self,
        provider_id: &str,
        model: Option<&str>,
        thinking_level: Option<ThinkingLevel>,
    ) -> Result<(String, String, Option<ThinkingLevel>), ChampoError> {
        let provider = self.get_provider(provider_id)?;
        let resolved_model = model
            .map(ToString::to_string)
            .unwrap_or_else(|| provider.default_model().to_string());
        let spec = provider.get_model_spec(&resolved_model).ok_or_else(|| {
            ChampoError::invalid_request(format!(
                "Model '{resolved_model}' is not available on provider '{provider_id}'."
            ))
        })?;
        if let Some(lvl) = thinking_level {
            if !spec.supported_thinking_levels.contains(&lvl) {
                let supported = if spec.supported_thinking_levels.is_empty() {
                    "none".to_string()
                } else {
                    spec.supported_thinking_levels
                        .iter()
                        .map(|l| l.as_str())
                        .collect::<Vec<_>>()
                        .join(", ")
                };
                return Err(ChampoError::invalid_request(format!(
                    "Thinking level '{}' is not supported by model '{}' (supported: {}).",
                    lvl.as_str(),
                    resolved_model,
                    supported
                )));
            }
        }
        Ok((provider_id.to_string(), resolved_model, thinking_level))
    }

    pub async fn check_context_transfer(
        &self,
        current_provider: Option<&str>,
        target_provider: &str,
        session_has_messages: bool,
        transfer_decision: Option<TransferDecision>,
    ) -> ContextTransferAction {
        if !session_has_messages || current_provider.is_none() {
            return ContextTransferAction::ProceedCarry;
        }
        if current_provider == Some(target_provider) {
            return ContextTransferAction::ProceedCarry;
        }
        if let Some(decision) = transfer_decision {
            return match decision {
                TransferDecision::CarryOver => ContextTransferAction::ProceedCarry,
                TransferDecision::Isolated => ContextTransferAction::ProceedIsolated,
            };
        }
        match *self.context_transfer_policy.read().await {
            ContextTransferPolicy::CarryOver => ContextTransferAction::ProceedCarry,
            ContextTransferPolicy::Isolated => ContextTransferAction::ProceedIsolated,
            ContextTransferPolicy::Ask => ContextTransferAction::AskUser,
        }
    }

    pub async fn provider_availability(&self) -> BTreeMap<String, bool> {
        let mut handles = Vec::with_capacity(self.providers.len());
        for p in &self.providers {
            let p_clone = Arc::clone(p);
            handles.push(tokio::spawn(async move {
                (p_clone.provider_id().to_string(), p_clone.is_ready().await)
            }));
        }
        let mut out = BTreeMap::new();
        for h in handles {
            if let Ok((pid, ready)) = h.await {
                out.insert(pid, ready);
            }
        }
        out
    }

    pub async fn provider_catalog_snapshot(&self) -> Vec<Value> {
        let availability = self.provider_availability().await;
        self.providers
            .iter()
            .map(|p| {
                let pid = p.provider_id();
                let models: Vec<Value> = p
                    .model_specs()
                    .into_iter()
                    .map(|spec| {
                        json!({
                            "id": spec.id,
                            "supported_thinking_levels": spec
                                .supported_thinking_levels
                                .iter()
                                .map(|l| l.as_str())
                                .collect::<Vec<_>>(),
                        })
                    })
                    .collect();
                json!({
                    "id": pid,
                    "label": p.label(),
                    "has_key": availability.get(pid).copied().unwrap_or(false),
                    "default_model": p.default_model(),
                    "models": models,
                })
            })
            .collect()
    }

    pub async fn record_usage(&self, usage: Usage, provider_id: &str) {
        {
            let mut total = self.usage_total.write().await;
            total.requests += 1;
            total.prompt_tokens += usage.prompt_tokens;
            total.completion_tokens += usage.completion_tokens;
        }
        {
            let mut map = self.usage_by_provider.write().await;
            let entry = map.entry(provider_id.to_string()).or_default();
            entry.requests += 1;
            entry.prompt_tokens += usage.prompt_tokens;
            entry.completion_tokens += usage.completion_tokens;
        }
    }

    pub async fn usage_snapshot(&self) -> Value {
        let total = self.usage_total.read().await.clone();
        let by_prov = self.usage_by_provider.read().await.clone();
        let rl_info = self.rate_limit_info.read().await.clone();
        let cooldowns = self.rate_limited_until_ms.read().await.clone();
        let now = now_ms();

        let mut by_provider_json = serde_json::Map::new();
        let mut quota_json = serde_json::Map::new();

        for (pid, ctr) in &by_prov {
            by_provider_json.insert(
                pid.clone(),
                json!({
                    "requests": ctr.requests,
                    "prompt_tokens": ctr.prompt_tokens,
                    "completion_tokens": ctr.completion_tokens,
                }),
            );
            let base = get_quota_baseline(pid);
            let rl = rl_info.get(pid);
            let cooled_until = cooldowns.get(pid).copied().filter(|&u| u > now);
            let req_limit = rl.and_then(|r| r.requests_limit).or(base.requests_limit);
            let tok_limit = rl.and_then(|r| r.tokens_limit).or(base.tokens_limit);
            let req_rem = rl
                .and_then(|r| r.requests_remaining)
                .or_else(|| req_limit.map(|l| (l - ctr.requests as i64).max(0)));
            let tok_rem = rl
                .and_then(|r| r.tokens_remaining)
                .or_else(|| tok_limit.map(|l| (l - (ctr.prompt_tokens + ctr.completion_tokens) as i64).max(0)));
            let reset_at_ms = rl
                .and_then(|r| r.reset_at_ms)
                .filter(|&t| t > now)
                .or(cooled_until)
                .unwrap_or_else(|| next_daily_reset_ms(base.reset_utc_hour, Some(now)));
            let source = if rl.is_some() { "headers" } else { "baseline" };
            let remaining_pct: Option<f64> = if base.unlimited {
                Some(100.0)
            } else {
                let req_pct = match (req_rem, req_limit) {
                    (Some(rem), Some(lim)) if lim > 0 => Some((rem as f64 / lim as f64) * 100.0),
                    _ => None,
                };
                let tok_pct = match (tok_rem, tok_limit) {
                    (Some(rem), Some(lim)) if lim > 0 => Some((rem as f64 / lim as f64) * 100.0),
                    _ => None,
                };
                match (req_pct, tok_pct) {
                    (Some(a), Some(b)) => Some(a.min(b).clamp(0.0, 100.0)),
                    (Some(a), None) | (None, Some(a)) => Some(a.clamp(0.0, 100.0)),
                    (None, None) => None,
                }
            };
            let status = if base.unlimited {
                "unlimited"
            } else if cooled_until.is_some() || remaining_pct.is_some_and(|p| p <= 0.0) {
                "limited"
            } else if remaining_pct.is_some_and(|p| p < 20.0) {
                "low"
            } else {
                "ready"
            };

            quota_json.insert(
                pid.clone(),
                json!({
                    "label": base.label,
                    "source": source,
                    "status": status,
                    "remaining_pct": remaining_pct,
                    "requests_limit": req_limit,
                    "requests_used": ctr.requests,
                    "requests_remaining": req_rem,
                    "tokens_limit": tok_limit,
                    "tokens_used": ctr.prompt_tokens + ctr.completion_tokens,
                    "tokens_remaining": tok_rem,
                    "reset_at_ms": reset_at_ms,
                    "rate_limited": cooled_until.is_some(),
                    "rate_limited_until_ms": cooled_until,
                    "unlimited": base.unlimited,
                }),
            );
        }

        json!({
            "requests": total.requests,
            "prompt_tokens": total.prompt_tokens,
            "completion_tokens": total.completion_tokens,
            "by_provider": by_provider_json,
            "quotas": quota_json,
        })
    }

    #[allow(clippy::too_many_arguments)]
    pub async fn decide_route(
        &self,
        user_text: &str,
        has_attachments: bool,
        privacy_google_only: bool,
        provider_override: Option<&str>,
        model_override: Option<&str>,
        previous_turn_had_code: bool,
        sticky_provider: Option<&str>,
        sticky_model: Option<&str>,
        turn_intent: TurnIntent,
    ) -> Result<RouteDecision, ChampoError> {
        let mut available_keys = self.provider_availability().await;
        let now = now_ms();
        let active_cooldowns: Vec<String> = {
            let mut map = self.rate_limited_until_ms.write().await;
            map.retain(|_, &mut until| until > now);
            map.keys().cloned().collect()
        };
        if !active_cooldowns.is_empty() {
            let has_non_cooled = available_keys
                .iter()
                .any(|(pid, &ok)| ok && !active_cooldowns.contains(pid));
            if has_non_cooled {
                for pid in &active_cooldowns {
                    if let Some(entry) = available_keys.get_mut(pid) {
                        *entry = false;
                    }
                }
            }
        }

        let default_groq = self
            .by_id
            .get("groq")
            .map(|p| p.default_model().to_string())
            .unwrap_or_else(|| "openai/gpt-oss-120b".to_string());
        let default_gemini = self
            .by_id
            .get("gemini")
            .map(|p| p.default_model().to_string())
            .unwrap_or_else(|| "gemini-3.5-flash-lite".to_string());

        let balanced_pool: Vec<(String, String)> = self
            .providers
            .iter()
            .filter(|p| available_keys.get(p.provider_id()).copied().unwrap_or(false))
            .map(|p| (p.provider_id().to_string(), p.default_model().to_string()))
            .collect();

        let fallback_enabled = *self.fallback_enabled.read().await;

        if let Some(p_override) = provider_override {
            let (rp, rm, _) = self.validate_selection(p_override, model_override, None)?;
            return Ok(decide_route(&RouteInputs {
                user_text,
                active_provider: &rp,
                active_model: &rm,
                routing_mode: RoutingMode::Manual,
                fallback_enabled,
                default_groq_model: &default_groq,
                default_gemini_model: &default_gemini,
                has_attachments,
                privacy_google_only,
                available_keys: Some(&available_keys),
                balance_turn_index: None,
                balanced_pool: &balanced_pool,
                previous_turn_had_code: false,
                sticky_provider: None,
                sticky_model: None,
                turn_intent,
            }));
        }

        let routing_mode = *self.routing_mode.read().await;
        let active_provider = self.active_provider.read().await.clone();
        let active_model = self.active_model.read().await.clone();

        let balance_idx = if routing_mode == RoutingMode::Auto && sticky_provider.is_none() {
            Some(self.auto_turn_counter.fetch_add(1, Ordering::Relaxed))
        } else {
            None
        };

        let resolved_sticky_provider =
            sticky_provider.filter(|pid| self.by_id.contains_key(*pid));
        let resolved_sticky_model = resolved_sticky_provider.and_then(|pid| {
            let prov = self.by_id.get(pid)?;
            if let Some(sm) = sticky_model {
                if prov.get_model_spec(sm).is_some() {
                    return Some(sm.to_string());
                }
            }
            Some(prov.default_model().to_string())
        });

        Ok(decide_route(&RouteInputs {
            user_text,
            active_provider: &active_provider,
            active_model: &active_model,
            routing_mode,
            fallback_enabled,
            default_groq_model: &default_groq,
            default_gemini_model: &default_gemini,
            has_attachments,
            privacy_google_only,
            available_keys: Some(&available_keys),
            balance_turn_index: balance_idx,
            balanced_pool: &balanced_pool,
            previous_turn_had_code,
            sticky_provider: resolved_sticky_provider,
            sticky_model: resolved_sticky_model.as_deref(),
            turn_intent,
        }))
    }

    async fn record_rate_limit_error(
        &self,
        provider_id: &str,
        provider: &Arc<dyn AiProvider>,
        default_cooldown_ms: i64,
    ) {
        let now = now_ms();
        let mut until = now + default_cooldown_ms;
        if let Some(rl) = provider.last_rate_limit().await {
            // Only trust freshly observed rate-limit headers (avoid stale 200 OK snapshots).
            if now.saturating_sub(rl.observed_at_ms) <= 5_000 {
                if let Some(ra) = rl.retry_after_sec.filter(|&s| s.is_finite() && s > 0.0) {
                    until = now + (ra * 1000.0) as i64;
                } else if let Some(reset_ms) = rl.reset_at_ms.filter(|&t| t > now) {
                    until = reset_ms;
                }
            }
            self.rate_limit_info
                .write()
                .await
                .insert(provider_id.to_string(), rl);
        }
        self.rate_limited_until_ms
            .write()
            .await
            .insert(provider_id.to_string(), until);
    }

    fn sanitize_options_for_target(
        provider: &Arc<dyn AiProvider>,
        model: &str,
        options: Option<&GenerationOptions>,
    ) -> Option<GenerationOptions> {
        let opts = options?;
        let spec = provider.get_model_spec(model);
        let thinking = match (opts.thinking_level, spec) {
            (Some(lvl), Some(s)) if s.supported_thinking_levels.contains(&lvl) => Some(lvl),
            _ => None,
        };
        Some(GenerationOptions {
            temperature: opts.temperature,
            thinking_level: thinking,
            reasoning_effort: opts.reasoning_effort,
        })
    }

    /// Stream a single model round with automatic retryable-error fallback & mid-stream reset.
    #[allow(clippy::too_many_arguments)]
    pub async fn stream_with_fallback(
        &self,
        route: &RouteDecision,
        messages: &[Message],
        current_turn_messages: &[Message],
        system_prompt: &str,
        tools: &[ToolDefinition],
        options: Option<&GenerationOptions>,
        allow_history_on_fallback: bool,
        out_tx: mpsc::Sender<StreamChunkEnvelope>,
    ) -> Result<(), ChampoError> {
        let primary = self.get_provider(&route.provider_id)?;
        let projected_primary: Vec<Message> = messages
            .iter()
            .map(|m| m.without_foreign_metadata(&route.provider_id))
            .collect();
        let primary_opts = Self::sanitize_options_for_target(&primary, &route.model, options);

        let (inner_tx, mut inner_rx) = mpsc::channel::<StreamEvent>(64);
        let p_clone = Arc::clone(&primary);
        let sys = system_prompt.to_string();
        let model = route.model.clone();
        let tools_owned = tools.to_vec();
        let mut producer = AbortOnDrop(Some(tokio::spawn(async move {
            p_clone
                .stream_turn(
                    &projected_primary,
                    &sys,
                    &model,
                    &tools_owned,
                    primary_opts.as_ref(),
                    inner_tx,
                )
                .await
        })));

        let mut emitted_text = false;
        let mut emitted_tool = false;
        while let Some(ev) = inner_rx.recv().await {
            match &ev {
                StreamEvent::TextDelta(_) => emitted_text = true,
                StreamEvent::ToolCall(_) => emitted_tool = true,
                StreamEvent::TurnComplete { usage, .. } => {
                    if let Some(rl) = primary.last_rate_limit().await {
                        self.rate_limit_info
                            .write()
                            .await
                            .insert(route.provider_id.clone(), rl);
                    }
                    self.record_usage(*usage, &route.provider_id).await;
                }
            }
            if out_tx
                .send(StreamChunkEnvelope {
                    event: ev,
                    provider_id: route.provider_id.clone(),
                    model: route.model.clone(),
                    fallback_used: false,
                    context_isolated: false,
                    fallback_error: None,
                    stream_reset: false,
                })
                .await
                .is_err()
            {
                return Ok(());
            }
        }

        let primary_res = producer
            .take()
            .await
            .map_err(|e| ChampoError::unknown(format!("Provider task join error: {e}")))?;
        let primary_err = match primary_res {
            Ok(()) => return Ok(()),
            Err(err) => err,
        };

        if primary_err.code == ErrorCode::RateLimit || primary_err.status_code == Some(503) {
            let cooldown = if primary_err.status_code == Some(503) {
                30_000
            } else {
                60_000
            };
            self.record_rate_limit_error(&route.provider_id, &primary, cooldown)
                .await;
        }
        if emitted_tool || !primary_err.retryable {
            return Err(primary_err);
        }

        let mut candidates: Vec<(String, String)> = Vec::new();
        for (fb_id, fb_model) in &route.fallback_chain {
            if self.by_id.contains_key(fb_id)
                && (fb_id, fb_model) != (&route.provider_id, &route.model)
                && candidates.iter().all(|c| c != &(fb_id.clone(), fb_model.clone()))
            {
                candidates.push((fb_id.clone(), fb_model.clone()));
            }
        }
        if route.reason == "privacy_google_only" && route.provider_id == "gemini" {
            let mut alt_models: Vec<String> = primary
                .model_specs()
                .into_iter()
                .map(|s| s.id)
                .filter(|id| id != &route.model)
                .collect();
            alt_models.sort_by_key(|id| if id.contains("flash") { 0 } else { 1 });
            for m in alt_models {
                if candidates.iter().all(|c| c != &("gemini".to_string(), m.clone())) {
                    candidates.push(("gemini".to_string(), m));
                }
            }
        }

        if candidates.is_empty() {
            return Err(primary_err);
        }

        let mut last_err = primary_err;
        let mut needs_reset = emitted_text;

        for (fb_id, fb_model) in candidates {
            let Ok(fb_provider) = self.get_provider(&fb_id) else {
                continue;
            };
            let (fb_messages, context_isolated) =
                if allow_history_on_fallback || fb_id == route.provider_id {
                    (
                        messages
                            .iter()
                            .map(|m| m.without_foreign_metadata(&fb_id))
                            .collect::<Vec<_>>(),
                        false,
                    )
                } else {
                    (
                        current_turn_messages
                            .iter()
                            .map(|m| m.without_foreign_metadata(&fb_id))
                            .collect::<Vec<_>>(),
                        true,
                    )
                };

            let fb_opts = Self::sanitize_options_for_target(&fb_provider, &fb_model, options);
            let (fb_tx, mut fb_rx) = mpsc::channel::<StreamEvent>(64);
            let p_clone = Arc::clone(&fb_provider);
            let sys = system_prompt.to_string();
            let model_owned = fb_model.clone();
            let tools_owned = tools.to_vec();
            let mut fb_producer = AbortOnDrop(Some(tokio::spawn(async move {
                p_clone
                    .stream_turn(
                        &fb_messages,
                        &sys,
                        &model_owned,
                        &tools_owned,
                        fb_opts.as_ref(),
                        fb_tx,
                    )
                    .await
            })));

            let mut fb_emitted_text = false;
            let mut fb_emitted_tool = false;
            while let Some(ev) = fb_rx.recv().await {
                match &ev {
                    StreamEvent::TextDelta(_) => fb_emitted_text = true,
                    StreamEvent::ToolCall(_) => fb_emitted_tool = true,
                    StreamEvent::TurnComplete { usage, .. } => {
                        if let Some(rl) = fb_provider.last_rate_limit().await {
                            self.rate_limit_info.write().await.insert(fb_id.clone(), rl);
                        }
                        self.record_usage(*usage, &fb_id).await;
                    }
                }
                let reset_now = needs_reset;
                if reset_now {
                    needs_reset = false;
                }
                if out_tx
                    .send(StreamChunkEnvelope {
                        event: ev,
                        provider_id: fb_id.clone(),
                        model: fb_model.clone(),
                        fallback_used: true,
                        context_isolated,
                        fallback_error: Some(last_err.clone()),
                        stream_reset: reset_now,
                    })
                    .await
                    .is_err()
                {
                    return Ok(());
                }
            }

            let fb_res = fb_producer
                .take()
                .await
                .map_err(|e| ChampoError::unknown(format!("Fallback task join error: {e}")))?;
            match fb_res {
                Ok(()) => return Ok(()),
                Err(fb_err) => {
                    if fb_err.code == ErrorCode::RateLimit || fb_err.status_code == Some(503) {
                        let cooldown = if fb_err.status_code == Some(503) {
                            30_000
                        } else {
                            60_000
                        };
                        self.record_rate_limit_error(&fb_id, &fb_provider, cooldown)
                            .await;
                    }
                    if fb_emitted_text {
                        needs_reset = true;
                    }
                    if fb_emitted_tool || !fb_err.retryable {
                        return Err(fb_err);
                    }
                    last_err = fb_err;
                }
            }
        }

        Err(last_err)
    }
}

struct AbortOnDrop<T>(Option<tokio::task::JoinHandle<T>>);

impl<T> AbortOnDrop<T> {
    fn take(&mut self) -> tokio::task::JoinHandle<T> {
        self.0.take().expect("AbortOnDrop handle already taken")
    }
}

impl<T> Drop for AbortOnDrop<T> {
    fn drop(&mut self) {
        if let Some(handle) = self.0.take() {
            handle.abort();
        }
    }
}
