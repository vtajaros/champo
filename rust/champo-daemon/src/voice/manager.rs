//! High-level VoiceController coordinating PipeWire capture, ducking, STT, sentence-streamed
//! TTS, barge-in, and personal wake-word enrollment.

use crate::tools::runner::{home_dir, run_exec, which};
use crate::voice::capture::PipeWireRecorder;
use crate::voice::ducking::PipeWireDucker;
use crate::voice::sentence_buffer::SentenceBuffer;
use crate::voice::stt::SttManager;
use crate::voice::tts::TtsEngine;
use crate::voice::TranscriptResult;
use champo_proto::{ChampoError, SttMode, VoiceStatus};
use std::fs;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use tokio::sync::{mpsc, Mutex, RwLock};
use tokio::task::JoinHandle;
use tracing::warn;

pub struct VoiceController {
    pub recorder: PipeWireRecorder,
    pub stt: SttManager,
    pub tts: Arc<TtsEngine>,
    pub ducker: Arc<PipeWireDucker>,
    pub tts_enabled: RwLock<bool>,
    pub stt_mode: RwLock<SttMode>,
    pub ducking_enabled: RwLock<bool>,
    pub duck_factor: f64,
    speaking: AtomicBool,
    tts_tx: Mutex<Option<mpsc::UnboundedSender<String>>>,
    tts_task: Mutex<Option<JoinHandle<()>>>,
    on_stop_speaking: Mutex<Option<Arc<dyn Fn() -> std::pin::Pin<Box<dyn std::future::Future<Output = ()> + Send>> + Send + Sync>>>,
}

impl VoiceController {
    #[allow(clippy::too_many_arguments)]
    pub fn new(
        recorder: PipeWireRecorder,
        stt: SttManager,
        tts: Arc<TtsEngine>,
        ducker: Arc<PipeWireDucker>,
        tts_enabled: bool,
        stt_mode: SttMode,
        ducking_enabled: bool,
        duck_factor: f64,
    ) -> Arc<Self> {
        Arc::new(Self {
            recorder,
            stt,
            tts,
            ducker,
            tts_enabled: RwLock::new(tts_enabled),
            stt_mode: RwLock::new(stt_mode),
            ducking_enabled: RwLock::new(ducking_enabled),
            duck_factor,
            speaking: AtomicBool::new(false),
            tts_tx: Mutex::new(None),
            tts_task: Mutex::new(None),
            on_stop_speaking: Mutex::new(None),
        })
    }

    pub async fn recover_ducking(&self) {
        self.ducker.recover().await;
    }

    pub fn is_speaking(&self) -> bool {
        self.speaking.load(Ordering::SeqCst)
    }

    pub async fn status(&self) -> VoiceStatus {
        VoiceStatus {
            tts_enabled: *self.tts_enabled.read().await,
            stt_mode: *self.stt_mode.read().await,
            ducking_enabled: *self.ducking_enabled.read().await,
            listening: self.recorder.is_recording().await,
            speaking: self.is_speaking(),
            stt_engines: self.stt.engines_status().await,
            tts_available: self.tts.is_available(),
        }
    }

    pub async fn transcribe_wav(&self, wav_bytes: &[u8]) -> Result<TranscriptResult, ChampoError> {
        let mode = *self.stt_mode.read().await;
        self.stt.transcribe(wav_bytes, mode).await
    }

    /// Begin a spoken-reply streaming TTS session fed sentence-by-sentence.
    pub async fn start_tts_stream<FState, FLevel, FutS, FutL>(
        self: &Arc<Self>,
        on_speaking: FState,
        on_level: FLevel,
    ) -> Option<mpsc::UnboundedSender<String>>
    where
        FState: Fn(bool, String) -> FutS + Send + Sync + 'static,
        FutS: std::future::Future<Output = ()> + Send,
        FLevel: Fn(f32) -> FutL + Send + Sync + 'static,
        FutL: std::future::Future<Output = ()> + Send,
    {
        if !*self.tts_enabled.read().await || !self.tts.is_available() {
            return None;
        }
        self.stop_tts().await;

        let (tx, mut rx) = mpsc::unbounded_channel::<String>();
        *self.tts_tx.lock().await = Some(tx.clone());

        let vc = Arc::clone(self);
        let on_speaking = Arc::new(on_speaking);
        let on_speaking_stop_cb = Arc::clone(&on_speaking);
        *self.on_stop_speaking.lock().await = Some(Arc::new(move || {
            let cb = Arc::clone(&on_speaking_stop_cb);
            Box::pin(async move {
                cb(false, String::new()).await;
            })
        }));
        let on_level = Arc::new(on_level);

        let handle = tokio::spawn(async move {
            let mut buf = SentenceBuffer::new();
            let mut started_speaking = false;
            let duck = *vc.ducking_enabled.read().await;

            while let Some(chunk) = rx.recv().await {
                let sentences = if chunk.is_empty() {
                    buf.flush()
                } else {
                    buf.push(&chunk)
                };
                for sent in sentences {
                    if !started_speaking {
                        started_speaking = true;
                        vc.speaking.store(true, Ordering::SeqCst);
                        if duck {
                            vc.ducker.duck(vc.duck_factor).await;
                        }
                    }
                    on_speaking(true, sent.clone()).await;
                    let lvl_cb = Arc::clone(&on_level);
                    if let Err(err) = vc
                        .tts
                        .speak_sentence(&sent, move |lvl| {
                            let cb = Arc::clone(&lvl_cb);
                            async move { cb(lvl).await }
                        })
                        .await
                    {
                        warn!(error = %err, "TTS sentence playback failed");
                    }
                }
            }

            // Flush any leftover text when channel closes
            for sent in buf.flush() {
                if !started_speaking {
                    started_speaking = true;
                    vc.speaking.store(true, Ordering::SeqCst);
                    if duck {
                        vc.ducker.duck(vc.duck_factor).await;
                    }
                }
                on_speaking(true, sent.clone()).await;
                let lvl_cb = Arc::clone(&on_level);
                let _ = vc
                    .tts
                    .speak_sentence(&sent, move |lvl| {
                        let cb = Arc::clone(&lvl_cb);
                        async move { cb(lvl).await }
                    })
                    .await;
            }

            if started_speaking {
                vc.speaking.store(false, Ordering::SeqCst);
                let _ = vc.on_stop_speaking.lock().await.take();
                if duck {
                    vc.ducker.restore().await;
                }
                on_speaking(false, String::new()).await;
            }
        });

        *self.tts_task.lock().await = Some(handle);
        Some(tx)
    }

    pub async fn stop_tts(&self) {
        self.tts_tx.lock().await.take();
        if let Some(h) = self.tts_task.lock().await.take() {
            h.abort();
            let _ = h.await;
        }
        self.tts.stop().await;
        let was_speaking = self.speaking.swap(false, Ordering::SeqCst);
        self.ducker.restore().await;
        if let Some(cb) = self.on_stop_speaking.lock().await.take() {
            if was_speaking {
                cb().await;
            }
        }
    }

    /// Record 1 of 5 personal "Hey Champo" enrollment WAV samples into `~/.local/share/champo/wake/enrollments/`.
    pub async fn enroll_wake_sample(&self, sample_index: u8) -> Result<PathBuf, ChampoError> {
        let dir = home_dir().join(".local/share/champo/wake/enrollments");
        fs::create_dir_all(&dir)
            .map_err(|e| ChampoError::unknown(format!("Failed creating enrollment dir: {e}")))?;
        self.recorder.start().await?;
        tokio::time::sleep(std::time::Duration::from_millis(2400)).await;
        let wav = self.recorder.stop().await?;
        let dest = dir.join(format!("sample_{sample_index}.wav"));
        fs::write(&dest, wav)
            .map_err(|e| ChampoError::unknown(format!("Failed writing enrollment WAV: {e}")))?;

        // Notify champo-ear to reload personal voiceprints via SIGHUP / restart if running
        if which("pkill").is_some() {
            let _ = run_exec(&["pkill", "-HUP", "-x", "champo-ear"], None, 2.0).await;
        }
        Ok(dest)
    }

    pub async fn clear_wake_enrollment(&self) -> Result<usize, ChampoError> {
        let dir = home_dir().join(".local/share/champo/wake/enrollments");
        let mut removed = 0usize;
        if let Ok(entries) = fs::read_dir(&dir) {
            for e in entries.flatten() {
                let p = e.path();
                if p.extension().and_then(|x| x.to_str()) == Some("wav") && fs::remove_file(&p).is_ok()
                {
                    removed += 1;
                }
            }
        }
        Ok(removed)
    }
}
