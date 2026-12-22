use champo_daemon::config::{default_dotenv_paths, load_dotenv_files, ChampoConfig};
use champo_daemon::ipc::{serve_ipc, BoundSocket, IpcHub};
use champo_daemon::orchestrator::Orchestrator;
use champo_daemon::providers::gemini::GeminiProvider;
use champo_daemon::providers::manager::ProviderManager;
use champo_daemon::providers::openai_compat::OpenAiCompatProvider;
use champo_daemon::providers::AiProvider;
use champo_daemon::secrets::SecretStore;
use champo_daemon::storage::SqliteMemoryStore;
use champo_daemon::tools::builtin::register_builtin_tools;
use champo_daemon::tools::desktop::gmail::GmailInboxNotifier;
use champo_daemon::tools::desktop::register_desktop_tools;
use champo_daemon::tools::mcp::McpManager;
use champo_daemon::tools::memory::register_memory_tools;
use champo_daemon::tools::rag::{register_rag_tools, LocalKnowledgeIndex};
use champo_daemon::tools::registry::ToolRegistry;
use champo_daemon::voice::capture::PipeWireRecorder;
use champo_daemon::voice::ducking::PipeWireDucker;
use champo_daemon::voice::manager::VoiceController;
use champo_daemon::voice::sfx::SoundEffectsPlayer;
use champo_daemon::voice::stt::SttManager;
use champo_daemon::voice::tts::TtsEngine;
use champo_proto::AssistantState;
use std::env;
use std::path::PathBuf;
use std::process::ExitCode;
use std::sync::Arc;
use std::time::Duration;
use tokio::process::Command;
use tokio::signal::unix::{signal, SignalKind};
use tokio::sync::watch;
use tokio::time::{sleep, timeout};
use tracing::{error, info, warn};

struct CliArgs {
    dev_tools: bool,
    socket: Option<PathBuf>,
    idle_timeout: Option<f64>,
}

fn parse_args() -> Result<CliArgs, String> {
    let mut args = env::args().skip(1);
    let mut dev_tools = false;
    let mut socket = None;
    let mut idle_timeout = None;

    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--dev-tools" => dev_tools = true,
            "--socket" => {
                let val = args
                    .next()
                    .ok_or_else(|| "--socket requires a path".to_string())?;
                socket = Some(PathBuf::from(val));
            }
            "--idle-timeout" => {
                let val = args
                    .next()
                    .ok_or_else(|| "--idle-timeout requires seconds".to_string())?;
                let parsed: f64 = val
                    .parse()
                    .map_err(|_| format!("invalid --idle-timeout value: {val}"))?;
                idle_timeout = Some(parsed.max(0.0));
            }
            "-h" | "--help" => {
                return Err(
                    "Usage: champo-daemon [--socket <path>] [--idle-timeout <sec>] [--dev-tools]"
                        .to_string(),
                );
            }
            other => return Err(format!("unknown argument: {other}")),
        }
    }

    Ok(CliArgs {
        dev_tools,
        socket,
        idle_timeout,
    })
}

async fn notify_quickshell_wake() {
    let mut cmd = Command::new("quickshell");
    cmd.args(["ipc", "call", "champo", "connect"])
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null())
        .kill_on_drop(true);
    let _ = timeout(Duration::from_secs(3), cmd.status()).await;
}

fn main() -> ExitCode {
    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| tracing_subscriber::EnvFilter::new("info")),
        )
        .init();

    let cli = match parse_args() {
        Ok(c) => c,
        Err(msg) => {
            eprintln!("{msg}");
            return ExitCode::from(2);
        }
    };

    // Mutate/read process env vars BEFORE starting the multi-threaded Tokio runtime (POSIX safety).
    load_dotenv_files(&default_dotenv_paths());
    let mut cfg = ChampoConfig::load(None);
    if cli.dev_tools {
        cfg.enable_dev_tools = true;
    }
    if let Some(sock) = cli.socket {
        cfg.socket_path = sock;
    }
    let adopted_socket = champo_daemon::ipc::adopt_systemd_socket();

    let rt = match tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .build()
    {
        Ok(r) => r,
        Err(err) => {
            error!(error = %err, "Failed to build Tokio runtime");
            return ExitCode::from(1);
        }
    };
    rt.block_on(async_main(cli.idle_timeout, cfg, adopted_socket))
}

async fn async_main(
    cli_idle_timeout: Option<f64>,
    cfg: ChampoConfig,
    adopted_socket: Option<std::os::unix::net::UnixListener>,
) -> ExitCode {

    let store = match SqliteMemoryStore::open(&cfg.db_path) {
        Ok(s) => s,
        Err(err) => {
            error!(error = %err, "Failed to open SQLite memory store");
            return ExitCode::from(1);
        }
    };

    // Start on a fresh empty conversation on daemon startup/reboot while keeping
    // all previous conversations accessible in History.
    if let Ok(active) = store.get_or_create_active().await {
        if let Ok((msgs, _)) = store.list_messages(&active.id, 1, None).await {
            if !msgs.is_empty() {
                let _ = store.reset_session(None).await;
            }
        }
    }

    let tool_registry = Arc::new(ToolRegistry::new());
    register_builtin_tools(&tool_registry);
    register_desktop_tools(&tool_registry);
    register_memory_tools(&tool_registry, store.clone());

    match LocalKnowledgeIndex::open(&cfg.knowledge_db_path) {
        Ok(idx) => {
            register_rag_tools(&tool_registry, idx, cfg.knowledge_dirs.clone());
        }
        Err(err) => warn!(error = %err, "Failed to initialize LocalKnowledgeIndex"),
    }

    let mcp_manager = McpManager::new(cfg.mcp_servers.clone());
    mcp_manager.start(&tool_registry).await;

    let bound = match BoundSocket::bind_with_adopted(&cfg.socket_path, adopted_socket) {
        Ok(b) => b,
        Err(err) => {
            error!(error = %err, "Failed to bind Unix socket");
            return ExitCode::from(1);
        }
    };

    let idle_timeout_sec = cli_idle_timeout
        .or_else(|| {
            env::var("CHAMPO_IDLE_TIMEOUT_SEC")
                .ok()
                .and_then(|v| v.trim().parse::<f64>().ok())
                .map(|v| v.max(0.0))
        })
        .unwrap_or(if bound.socket_activated { 900.0 } else { 0.0 });

    let secrets = SecretStore::new();
    let providers_list: Vec<Arc<dyn AiProvider>> = vec![
        Arc::new(OpenAiCompatProvider::groq(
            secrets.clone(),
            cfg.default_groq_model.clone(),
        )),
        Arc::new(GeminiProvider::new(
            secrets.clone(),
            cfg.default_gemini_model.clone(),
        )),
        Arc::new(OpenAiCompatProvider::openrouter(
            secrets.clone(),
            cfg.default_openrouter_model.clone(),
        )),
        Arc::new(OpenAiCompatProvider::nvidia(
            secrets.clone(),
            cfg.default_nvidia_model.clone(),
        )),
        Arc::new(OpenAiCompatProvider::cloudflare(
            secrets.clone(),
            cfg.cloudflare_account_id.clone(),
            cfg.default_cloudflare_model.clone(),
        )),
    ];

    let active_model = cfg.active_default_model().to_string();
    let provider_manager = Arc::new(ProviderManager::new(
        providers_list,
        cfg.default_provider.clone(),
        active_model,
        cfg.routing_mode,
        cfg.fallback_enabled,
        cfg.context_transfer_policy,
        cfg.thinking_level,
    ));

    let voice_controller = VoiceController::new(
        PipeWireRecorder::new(cfg.audio_input_target.clone()),
        SttManager::new(
            cfg.whisper_binary.clone(),
            cfg.whisper_model_path.clone(),
            secrets.clone(),
        ),
        Arc::new(TtsEngine::new(
            cfg.kokoro_voice.clone(),
            cfg.kokoro_speed,
            cfg.piper_model_path.clone(),
            300,
        )),
        Arc::new(PipeWireDucker::new()),
        cfg.tts_enabled,
        cfg.stt_mode,
        cfg.ducking_enabled,
        cfg.duck_factor,
    );
    voice_controller.recover_ducking().await;
    let sfx_player = SoundEffectsPlayer::new(cfg.sfx_enabled);

    let orchestrator = Orchestrator::new(
        cfg,
        store,
        secrets,
        provider_manager,
        tool_registry,
        Some(voice_controller),
        sfx_player,
    );
    let hub = IpcHub::new(orchestrator).await;

    let gmail_poll_sec: f64 = env::var("CHAMPO_GMAIL_POLL_INTERVAL_SEC")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(300.0);
    let mut gmail_notifier = GmailInboxNotifier::new(gmail_poll_sec);
    gmail_notifier.start();

    let socket_activated = bound.socket_activated;
    let (tx_stop, rx_stop) = watch::channel(false);

    if socket_activated {
        tokio::spawn(notify_quickshell_wake());
    }

    if idle_timeout_sec > 0.0 {
        let hub_idle = Arc::clone(&hub);
        let tx_idle = tx_stop.clone();
        let check_interval = Duration::from_secs_f64((idle_timeout_sec / 4.0).clamp(1.0, 30.0));
        tokio::spawn(async move {
            loop {
                sleep(check_interval).await;
                if *tx_idle.borrow() {
                    break;
                }
                if hub_idle.idle_seconds() < idle_timeout_sec {
                    continue;
                }
                if hub_idle.orchestrator.current_state().await != AssistantState::Idle
                    || hub_idle.orchestrator.has_pending_confirmations()
                {
                    hub_idle.touch_activity();
                    continue;
                }
                info!(
                    idle_sec = hub_idle.idle_seconds() as u64,
                    "Idle timeout reached; sleeping until next wake"
                );
                let _ = tx_idle.send(true);
                break;
            }
        });
    }

    let tx_sig = tx_stop.clone();
    tokio::spawn(async move {
        let mut sigterm = signal(SignalKind::terminate()).ok();
        tokio::select! {
            _ = tokio::signal::ctrl_c() => {}
            _ = async {
                if let Some(ref mut s) = sigterm {
                    s.recv().await;
                } else {
                    std::future::pending::<()>().await;
                }
            } => {}
        }
        info!("Shutting down CHAMPO Rust daemon...");
        let _ = tx_sig.send(true);
    });

    serve_ipc(bound, hub, rx_stop).await;
    gmail_notifier.stop();
    mcp_manager.close().await;
    ExitCode::SUCCESS
}
