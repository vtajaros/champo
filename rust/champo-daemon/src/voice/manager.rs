//! High-level VoiceController coordinating PipeWire capture, ducking, STT, sentence-streamed
//! TTS, barge-in, and personal wake-word enrollment.

use crate::tools::runner::{home_dir, run_exec, which};
use crate::voice::capture::PipeWireRecorder;
use crate::voice::ducking::PipeWireDucker;
use crate::voice::sentence_buffer::{pause_after_chunk_ms, SentenceBuffer};
use crate::voice::stt::SttManager;
use crate::voice::tts::{PersistentPcmPlayer, SynthesizedChunk, TtsEngine};
use crate::voice::TranscriptResult;
use champo_proto::{ChampoError, SttMode, VoiceStatus};
use std::fs;
use std::future::Future;
use std::path::PathBuf;
use std::pin::Pin;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Arc;
use tokio::sync::{mpsc, Mutex, RwLock};
use tokio::task::JoinHandle;
use tracing::warn;

type StopSpeakingCallback =
    Arc<dyn Fn() -> Pin<Box<dyn Future<Output = ()> + Send>> + Send + Sync>;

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
    tts_generation: AtomicU64,
    tts_lifecycle: Mutex<()>,
    tts_task: Mutex<Option<JoinHandle<()>>>,
    on_stop_speaking: Mutex<Option<StopSpeakingCallback>>,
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
            tts_generation: AtomicU64::new(0),
            tts_lifecycle: Mutex::new(()),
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

    pub async fn transcribe_wav_final(
        &self,
        wav_bytes: &[u8],
    ) -> Result<TranscriptResult, ChampoError> {
        let mode = *self.stt_mode.read().await;
        self.stt.transcribe_final(wav_bytes, mode).await
    }

    pub async fn is_cloud_stt(&self) -> bool {
        let mode = *self.stt_mode.read().await;
        self.stt.is_cloud_only(mode)
    }

    pub async fn should_suppress_cloud_partials(&self) -> bool {
        let mode = *self.stt_mode.read().await;
        self.stt.should_suppress_cloud_partials(mode)
    }

    /// Begin a spoken-reply streaming TTS session fed sentence-by-sentence.
    /// `on_speaking(speaking, sentence, duration_ms)` fires when playback starts (`true`)
    /// with the exact synthesized audio duration, and when finished (`false`, "", 0).
    pub async fn start_tts_stream<FState, FLevel, FutS, FutL>(
        self: &Arc<Self>,
        on_speaking: FState,
        on_level: FLevel,
    ) -> Option<mpsc::UnboundedSender<String>>
    where
        FState: Fn(bool, String, u64) -> FutS + Send + Sync + 'static,
        FutS: std::future::Future<Output = ()> + Send,
        FLevel: Fn(f32) -> FutL + Send + Sync + 'static,
        FutL: std::future::Future<Output = ()> + Send,
    {
        if !*self.tts_enabled.read().await || !self.tts.is_available() {
            return None;
        }
        let _lifecycle_guard = self.tts_lifecycle.lock().await;
        self.stop_tts_locked().await;
        let gen = self.tts_generation.fetch_add(1, Ordering::SeqCst) + 1;

        let (tx, mut rx) = mpsc::unbounded_channel::<String>();

        let vc = Arc::clone(self);
        let on_speaking = Arc::new(on_speaking);
        let on_speaking_stop_cb = Arc::clone(&on_speaking);
        *self.on_stop_speaking.lock().await = Some(Arc::new(move || {
            let cb = Arc::clone(&on_speaking_stop_cb);
            Box::pin(async move {
                cb(false, String::new(), 0).await;
            })
        }));
        let on_level = Arc::new(on_level);

        struct AbortOnDrop(JoinHandle<()>);
        impl Drop for AbortOnDrop {
            fn drop(&mut self) {
                self.0.abort();
            }
        }

        // 2-stage producer/consumer pipeline:
        // Stage 1 synthesizes upcoming sentences ahead of time into a bounded queue while
        // Stage 2 streams already-synthesized PCM continuously through a single `pw-play`.
        let (synth_tx, mut synth_rx) = mpsc::channel::<(String, SynthesizedChunk)>(3);
        let vc_synth = Arc::clone(&vc);
        let synth_handle = tokio::spawn(async move {
            let mut buf = SentenceBuffer::new();
            while let Some(chunk) = rx.recv().await {
                if vc_synth.tts_generation.load(Ordering::SeqCst) != gen {
                    return;
                }
                let sentences = if chunk.is_empty() {
                    buf.flush()
                } else {
                    buf.push(&chunk)
                };
                for sent in sentences {
                    if vc_synth.tts_generation.load(Ordering::SeqCst) != gen {
                        return;
                    }
                    match vc_synth.tts.synthesize_pcm(&sent).await {
                        Ok(audio) if !audio.pcm.is_empty() => {
                            if vc_synth.tts_generation.load(Ordering::SeqCst) != gen {
                                return;
                            }
                            if synth_tx.send((sent, audio)).await.is_err() {
                                return;
                            }
                        }
                        Ok(_) => {}
                        Err(err) => {
                            warn!(error = %err, "TTS sentence synthesis failed");
                        }
                    }
                }
            }

            // Flush any remaining sentence after the text stream closes.
            for sent in buf.flush() {
                if vc_synth.tts_generation.load(Ordering::SeqCst) != gen {
                    return;
                }
                match vc_synth.tts.synthesize_pcm(&sent).await {
                    Ok(audio) if !audio.pcm.is_empty() => {
                        if vc_synth.tts_generation.load(Ordering::SeqCst) != gen {
                            return;
                        }
                        if synth_tx.send((sent, audio)).await.is_err() {
                            return;
                        }
                    }
                    Ok(_) => {}
                    Err(err) => {
                        warn!(error = %err, "TTS final sentence synthesis failed");
                    }
                }
            }
        });

        let handle = tokio::spawn(async move {
            let _synth_guard = AbortOnDrop(synth_handle);
            let mut started_speaking = false;
            let mut prev_sentence: Option<String> = None;
            let duck = *vc.ducking_enabled.read().await;
            let mut player = PersistentPcmPlayer::new(Arc::clone(&vc.tts));
            let is_cancelled = || vc.tts_generation.load(Ordering::SeqCst) != gen;

            while let Some((sent, audio)) = synth_rx.recv().await {
                if is_cancelled() {
                    player.finish().await;
                    return;
                }
                if !started_speaking {
                    started_speaking = true;
                    vc.speaking.store(true, Ordering::SeqCst);
                    if duck {
                        vc.ducker.duck(vc.duck_factor).await;
                    }
                } else if let Some(ref prev) = prev_sentence {
                    let gap_ms = pause_after_chunk_ms(prev);
                    let _ = player.write_silence_ms(gap_ms, &is_cancelled).await;
                    if is_cancelled() {
                        player.finish().await;
                        return;
                    }
                }

                if vc.tts_generation.load(Ordering::SeqCst) == gen {
                    on_speaking(true, sent.clone(), audio.duration_ms).await;
                }
                let lvl_cb = Arc::clone(&on_level);
                if let Err(err) = player
                    .write_pcm(&audio.pcm, audio.sample_rate, &is_cancelled, &move |lvl| {
                        let cb = Arc::clone(&lvl_cb);
                        async move { cb(lvl).await }
                    })
                    .await
                {
                    warn!(error = %err, "TTS stream playback failed");
                }
                prev_sentence = Some(sent);
            }

            if started_speaking {
                on_level(0.0).await;
                player.finish().await;
            }

            let _finish_guard = vc.tts_lifecycle.lock().await;
            if vc.tts_generation.load(Ordering::SeqCst) != gen {
                return;
            }
            vc.speaking.store(false, Ordering::SeqCst);
            let _ = vc.on_stop_speaking.lock().await.take();
            if started_speaking && duck {
                vc.ducker.restore().await;
            }
            on_speaking(false, String::new(), 0).await;
        });

        *self.tts_task.lock().await = Some(handle);
        Some(tx)
    }

    pub async fn stop_tts(&self) {
        let _lifecycle_guard = self.tts_lifecycle.lock().await;
        self.stop_tts_locked().await;
    }

    async fn stop_tts_locked(&self) {
        self.tts_generation.fetch_add(1, Ordering::SeqCst);
        if let Some(h) = self.tts_task.lock().await.take() {
            h.abort();
            let _ = h.await;
        }
        self.tts.stop().await;
        self.speaking.store(false, Ordering::SeqCst);
        self.ducker.restore().await;
        if let Some(cb) = self.on_stop_speaking.lock().await.take() {
            cb().await;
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

#[cfg(test)]
mod tests {
    use super::*;
    use crate::secrets::SecretStore;
    use std::sync::atomic::AtomicUsize;
    use tokio::time::{timeout, Duration};

    #[tokio::test]
    async fn tts_stream_terminates_and_notifies_when_sender_dropped() {
        let tts = Arc::new(TtsEngine::new("am_puck".into(), 1.05, None, 60));
        if !tts.is_available() {
            // Skip if local TTS binaries/models are absent in CI environment.
            return;
        }
        let vc = VoiceController::new(
            PipeWireRecorder::new("auto_internal".into()),
            SttManager::new("whisper-cli".into(), None, SecretStore::env_only()),
            tts,
            Arc::new(PipeWireDucker::new()),
            true,
            SttMode::Auto,
            false,
            0.45,
        );

        let finished_count = Arc::new(AtomicUsize::new(0));
        let finished_notify = Arc::new(tokio::sync::Notify::new());
        let fc = Arc::clone(&finished_count);
        let fn_clone = Arc::clone(&finished_notify);

        let tx = vc
            .start_tts_stream(
                move |speaking, _sentence, _dur_ms| {
                    let fc = Arc::clone(&fc);
                    let n = Arc::clone(&fn_clone);
                    async move {
                        if !speaking {
                            fc.fetch_add(1, Ordering::SeqCst);
                            n.notify_one();
                        }
                    }
                },
                |_lvl| async {},
            )
            .await
            .expect("tts stream should start when TTS is available");

        // Send whitespace-only text so no audio device playback is needed, then drop sole sender.
        tx.send("   ".to_string()).unwrap();
        drop(tx);

        timeout(Duration::from_secs(2), finished_notify.notified())
            .await
            .expect("TTS stream must terminate and call on_speaking(false) after sender drop");
        assert_eq!(finished_count.load(Ordering::SeqCst), 1);
        assert!(!vc.is_speaking());
    }

    #[tokio::test]
    async fn replacing_tts_stream_invokes_previous_stop_once_and_does_not_clobber_new_stream() {
        let tts = Arc::new(TtsEngine::new("am_puck".into(), 1.05, None, 60));
        if !tts.is_available() {
            return;
        }
        let vc = VoiceController::new(
            PipeWireRecorder::new("auto_internal".into()),
            SttManager::new("whisper-cli".into(), None, SecretStore::env_only()),
            tts,
            Arc::new(PipeWireDucker::new()),
            true,
            SttMode::Auto,
            false,
            0.45,
        );

        let gen1_stops = Arc::new(AtomicUsize::new(0));
        let gen2_stops = Arc::new(AtomicUsize::new(0));
        let gen2_done = Arc::new(tokio::sync::Notify::new());

        let g1 = Arc::clone(&gen1_stops);
        let tx1 = vc
            .start_tts_stream(
                move |speaking, _, _| {
                    let g1 = Arc::clone(&g1);
                    async move {
                        if !speaking {
                            g1.fetch_add(1, Ordering::SeqCst);
                        }
                    }
                },
                |_| async {},
            )
            .await
            .unwrap();

        let g2 = Arc::clone(&gen2_stops);
        let g2n = Arc::clone(&gen2_done);
        let tx2 = vc
            .start_tts_stream(
                move |speaking, _, _| {
                    let g2 = Arc::clone(&g2);
                    let g2n = Arc::clone(&g2n);
                    async move {
                        if !speaking {
                            g2.fetch_add(1, Ordering::SeqCst);
                            g2n.notify_one();
                        }
                    }
                },
                |_| async {},
            )
            .await
            .unwrap();

        // Dropping superseded tx1 must not trigger a second gen1 stop or disturb gen2.
        drop(tx1);
        assert_eq!(gen1_stops.load(Ordering::SeqCst), 1);
        assert_eq!(gen2_stops.load(Ordering::SeqCst), 0);

        tx2.send("   ".to_string()).unwrap();
        drop(tx2);

        timeout(Duration::from_secs(2), gen2_done.notified())
            .await
            .expect("second TTS stream must complete cleanly");
        assert_eq!(gen1_stops.load(Ordering::SeqCst), 1);
        assert_eq!(gen2_stops.load(Ordering::SeqCst), 1);
    }
}
