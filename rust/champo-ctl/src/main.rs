use champo_ctl::{current_uid, resolve_socket_path, NdjsonClient};
use serde_json::Value;
use std::env;
use std::io::{self, BufReader};
use std::os::unix::net::UnixStream;
use std::process::ExitCode;

enum Command {
    Ping,
    Status,
    PttStart,
    PttStop,
    TtsStop,
    Cancel,
    Reset,
    Ask(String),
    Repl,
}

struct CliArgs {
    socket: Option<String>,
    command: Command,
}

fn usage() -> &'static str {
    "Usage: champo-ctl [--socket <path>] <command>\n\
     \n\
     Commands:\n\
       ping          Send a ping and print the JSON response\n\
       status        Print the initial server snapshot JSON\n\
       ptt-start     Start push-to-talk capture (voice.ptt_start)\n\
       ptt-stop      Stop push-to-talk capture (voice.ptt_stop)\n\
       tts-stop      Interrupt active TTS playback (tts.stop)\n\
       cancel        Cancel the active turn (chat.cancel)\n\
       reset         Reset the active conversation (chat.reset)\n\
       ask <text..>  Send a prompt and stream assistant deltas to stdout\n\
       repl          Interactive headless chat REPL (replaces Python champo-cli)\n"
}

fn parse_args<I>(args: I) -> Result<CliArgs, String>
where
    I: IntoIterator<Item = String>,
{
    let mut iter = args.into_iter().peekable();
    let mut socket: Option<String> = None;

    while let Some(arg) = iter.peek() {
        if arg == "--socket" || arg == "-s" {
            iter.next();
            let path = iter
                .next()
                .ok_or_else(|| "--socket requires a path argument".to_string())?;
            socket = Some(path);
        } else if let Some(val) = arg.strip_prefix("--socket=") {
            socket = Some(val.to_string());
            iter.next();
        } else if arg == "--help" || arg == "-h" {
            return Err(usage().to_string());
        } else {
            break;
        }
    }

    let sub = iter
        .next()
        .ok_or_else(|| format!("missing subcommand\n\n{}", usage()))?;

    let command = match sub.as_str() {
        "ping" => Command::Ping,
        "status" => Command::Status,
        "ptt-start" => Command::PttStart,
        "ptt-stop" => Command::PttStop,
        "tts-stop" => Command::TtsStop,
        "cancel" => Command::Cancel,
        "reset" => Command::Reset,
        "ask" => {
            let rest: Vec<String> = iter.collect();
            let text = rest.join(" ");
            if text.trim().is_empty() {
                return Err("ask requires a non-empty prompt".to_string());
            }
            Command::Ask(text)
        }
        "repl" => Command::Repl,
        other => return Err(format!("unknown subcommand '{other}'\n\n{}", usage())),
    };

    Ok(CliArgs { socket, command })
}

fn run(cli: CliArgs) -> Result<(), String> {
    let xdg = env::var("XDG_RUNTIME_DIR").ok();
    let socket_path = resolve_socket_path(cli.socket.as_deref(), xdg.as_deref(), current_uid());

    let stream = UnixStream::connect(&socket_path)
        .map_err(|e| format!("failed to connect to {}: {e}", socket_path.display()))?;
    let reader_stream = stream
        .try_clone()
        .map_err(|e| format!("failed to clone unix stream: {e}"))?;
    let _ = reader_stream.set_read_timeout(Some(std::time::Duration::from_secs(120)));

    let mut client = NdjsonClient::new(BufReader::new(reader_stream), stream);

    match cli.command {
        Command::Status => {
            let snapshot = client.read_until_type("snapshot")?;
            println!("{snapshot}");
            Ok(())
        }
        Command::Ask(text) => {
            let _ = client.send_hello(Some(&[
                "chat.chunk",
                "chat.done",
                "error",
                "tool.confirm_request",
            ]))?;
            let mut stdout = io::stdout().lock();
            client.ask(&text, &mut stdout)
        }
        Command::Repl => {
            use std::io::{BufRead, Write};
            let _ = client.send_hello(Some(&[
                "chat.chunk",
                "chat.done",
                "error",
                "tool.status",
                "tool.confirm_request",
            ]))?;
            let stdin = io::stdin();
            let mut stdout = io::stdout().lock();
            writeln!(stdout, "CHAMPO REPL (commands: /reset, /cancel, /status, /quit)").ok();
            let mut line = String::new();
            loop {
                write!(stdout, "you> ").ok();
                stdout.flush().ok();
                line.clear();
                let n = stdin
                    .lock()
                    .read_line(&mut line)
                    .map_err(|e| format!("stdin read failed: {e}"))?;
                if n == 0 {
                    break;
                }
                let trimmed = line.trim();
                if trimmed.is_empty() {
                    continue;
                }
                match trimmed {
                    "/quit" | "/exit" => break,
                    "/reset" => {
                        let resp = client.call_op("chat.reset", None)?;
                        writeln!(stdout, "{resp}").ok();
                    }
                    "/cancel" => {
                        let resp = client.call_op("chat.cancel", None)?;
                        writeln!(stdout, "{resp}").ok();
                    }
                    "/status" => {
                        let snap = client.get_snapshot()?;
                        writeln!(stdout, "{snap}").ok();
                    }
                    prompt => {
                        write!(stdout, "champo> ").ok();
                        stdout.flush().ok();
                        if let Err(err) = client.ask(prompt, &mut stdout) {
                            writeln!(stdout, "\n[error] {err}").ok();
                        }
                    }
                }
            }
            Ok(())
        }
        simple => {
            let _ = client.send_hello(Some(&[]))?;
            let op = match simple {
                Command::Ping => "ping",
                Command::PttStart => "voice.ptt_start",
                Command::PttStop => "voice.ptt_stop",
                Command::TtsStop => "tts.stop",
                Command::Cancel => "chat.cancel",
                Command::Reset => "chat.reset",
                Command::Status | Command::Ask(_) | Command::Repl => unreachable!(),
            };
            let resp = client.call_op(op, None)?;
            println!("{resp}");
            if resp.get("ok").and_then(Value::as_bool) == Some(true) {
                Ok(())
            } else {
                let code = resp
                    .get("error_code")
                    .and_then(Value::as_str)
                    .unwrap_or("ERROR");
                let msg = resp
                    .get("error")
                    .and_then(Value::as_str)
                    .unwrap_or("operation failed");
                Err(format!("{code}: {msg}"))
            }
        }
    }
}

fn main() -> ExitCode {
    let cli = match parse_args(env::args().skip(1)) {
        Ok(c) => c,
        Err(msg) => {
            eprintln!("{msg}");
            return ExitCode::from(2);
        }
    };

    if let Err(err) = run(cli) {
        eprintln!("champo-ctl: {err}");
        return ExitCode::from(1);
    }

    ExitCode::SUCCESS
}
