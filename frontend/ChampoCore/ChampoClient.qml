import QtQuick
import Quickshell
import Quickshell.Io

// Pure NDJSON v1 Unix Domain Socket client for champo-daemon ($XDG_RUNTIME_DIR/champo.sock).
// Zero dependency on personal shell singletons so it works standalone and inside ~/.config/quickshell.
Item {
    id: root
    visible: false
    width: 0
    height: 0

    property string socketPath: {
        var dir = Quickshell.env("XDG_RUNTIME_DIR");
        if (dir && dir.length > 0) return dir + "/champo.sock";
        return "/run/user/1000/champo.sock";
    }

    property bool autoConnect: true
    property bool _wantConnected: autoConnect
    property var _pendingSends: []

    property bool connected: false
    property string state: "IDLE"
    property string stateReason: ""
    property string sessionId: ""
    property string activeTurnId: ""

    property string activeProvider: "groq"
    property string activeModel: "openai/gpt-oss-20b"
    property string routingMode: "manual"
    property bool fallbackEnabled: true
    property string contextTransferPolicy: "ask"
    property var thinkingLevel: null

    property var providers: []
    property var messages: []
    property bool hasMoreMessages: false
    property var oldestSeq: null
    property var pendingConfirmations: []
    property var sessions: []
    property var usageSession: ({ requests: 0, prompt_tokens: 0, completion_tokens: 0 })

    // Phase 2 Voice / TTS state
    property bool ttsEnabled: true
    property string sttMode: "auto"
    property bool duckingEnabled: true
    property bool listening: false
    property bool speaking: false
    property real ttsLevel: 0.0
    property bool ttsAvailable: false
    property var sttEngines: ({ local: false, groq: false })
    property string speakingSentence: ""
    property int speakingDurationMs: 0
    property real speakingStartedMs: 0
    property int speakingSeq: 0
    property string liveTranscript: ""
    property string committedTranscript: ""
    property string lastAssistantText: ""

    // Live streaming state (bound separately from messages to avoid ListView thrash)
    property string streamingText: ""
    property string _pendingStreamDelta: ""
    property string streamingProvider: ""
    property string streamingModel: ""
    property int lastStreamSeq: 0

    // Live per-turn timing (TTFT + total elapsed ms)
    property real turnStartedMs: 0
    property real turnFirstTokenMs: 0
    property real liveElapsedMs: 0

    Timer {
        id: turnClockTimer
        interval: 100
        repeat: true
        running: root.turnStartedMs > 0 && (root.busy || root.streamingText.length > 0)
        onTriggered: root.liveElapsedMs = Math.max(0, Date.now() - root.turnStartedMs)
    }

    function _startTurnTimer() {
        root.turnStartedMs = Date.now();
        root.turnFirstTokenMs = 0;
        root.liveElapsedMs = 0;
    }

    function _resetTurnTimer() {
        root.turnStartedMs = 0;
        root.turnFirstTokenMs = 0;
        root.liveElapsedMs = 0;
    }

    Timer {
        id: streamFlushTimer
        interval: 33
        repeat: false
        onTriggered: {
            if (root._pendingStreamDelta.length > 0) {
                root.streamingText += root._pendingStreamDelta;
                root._pendingStreamDelta = "";
            }
        }
    }

    // Transient UI state
    property var pendingTransfer: null
    property var activeTools: []
    property string lastError: ""
    property string _pendingTurnError: ""
    property string lastToast: ""

    Timer {
        id: errorAutoClearTimer
        interval: 5500
        onTriggered: root.lastError = ""
    }
    property real serverClockOffsetMs: 0

    property int _reconnectDelayMs: 1000
    property int _reqSeq: 0
    property var _callbacks: ({})

    readonly property bool busy: activeTurnId.length > 0 || state === "PROCESSING" || state === "EXECUTING"
    readonly property bool hasPendingConfirm: pendingConfirmations.length > 0

    readonly property bool activeProviderHasKey: {
        for (var i = 0; i < providers.length; i++) {
            if (providers[i] && providers[i].id === activeProvider) {
                return Boolean(providers[i].has_key);
            }
        }
        return false;
    }

    signal confirmRequested(var request)
    signal toolToast(var status)
    signal turnCompleted(var payload)
    signal wakeDetected(var payload)
    signal transcriptCommitted()
    signal dictationCommitted(string text)
    signal errorReceived(var err)

    // false = dictation mode: transcript lands in the input box for manual send
    property bool pttAutoSend: true

    Timer {
        id: reconnectTimer
        interval: root._reconnectDelayMs
        repeat: false
        onTriggered: {
            if (root._wantConnected && !champoSocket.connected) {
                champoSocket.connected = false;
                champoSocket.connected = true;
            }
        }
    }

    function ensureConnected() {
        root._wantConnected = true;
        if (!champoSocket.connected) {
            reconnectTimer.stop();
            root._reconnectDelayMs = 500;
            champoSocket.connected = false;
            champoSocket.connected = true;
        }
    }

    function disconnectIdle() {
        root._wantConnected = false;
        reconnectTimer.stop();
        root._pendingSends = [];
    }

    function _flushPendingSends() {
        if (!champoSocket.connected || root._pendingSends.length === 0) return;
        var q = root._pendingSends;
        root._pendingSends = [];
        for (var i = 0; i < q.length; i++) {
            var item = q[i];
            root.send(item.op, item.fields, item.callback);
        }
    }

    Timer {
        id: toastClearTimer
        interval: 4500
        repeat: false
        onTriggered: root.lastToast = ""
    }

    function _scheduleReconnect() {
        if (!root._wantConnected) return;
        if (reconnectTimer.running) return;
        reconnectTimer.interval = root._reconnectDelayMs;
        reconnectTimer.start();
        root._reconnectDelayMs = Math.min(10000, root._reconnectDelayMs * 2);
    }

    Timer {
        id: callbackSweepTimer
        interval: 10000
        repeat: true
        running: false
        onTriggered: {
            var now = Date.now();
            var remaining = 0;
            for (var k in root._callbacks) {
                var entry = root._callbacks[k];
                if (!entry || (now - entry.ts) >= 30000) {
                    delete root._callbacks[k];
                    if (entry && typeof entry.fn === "function") {
                        try { entry.fn(false, null, "Request timed out", "TIMEOUT"); } catch (e) {}
                    }
                } else {
                    remaining += 1;
                }
            }
            if (remaining === 0) {
                callbackSweepTimer.stop();
            }
        }
    }

    function _failPendingCallbacks(reason) {
        callbackSweepTimer.stop();
        var cbs = root._callbacks;
        root._callbacks = ({});
        for (var k in cbs) {
            var entry = cbs[k];
            var fn = (entry && typeof entry.fn === "function") ? entry.fn : entry;
            if (typeof fn === "function") {
                try { fn(false, null, reason, "NETWORK"); } catch (e) {}
            }
        }
    }

    Socket {
        id: champoSocket
        path: root.socketPath
        connected: root._wantConnected

        onConnectionStateChanged: {
            root.connected = champoSocket.connected;
            if (champoSocket.connected) {
                reconnectTimer.stop();
                root._reconnectDelayMs = 1000;
                root.lastError = "";
                root._pendingTurnError = "";
                root.send("client.hello", { role: "ui", subscribe: null });
                root._flushPendingSends();
            } else {
                streamFlushTimer.stop();
                root._pendingStreamDelta = "";
                root._pendingTurnError = "";
                root.ttsLevel = 0.0;
                root.listening = false;
                root.speaking = false;
                root.speakingSentence = "";
                root.speakingDurationMs = 0;
                root.speakingStartedMs = 0;
                root.liveTranscript = "";
                root.committedTranscript = "";
                root.state = "IDLE";
                root.activeTurnId = "";
                root._resetTurnTimer();
                root._failPendingCallbacks("Disconnected from champo-daemon");
                if (root._wantConnected) {
                    root._scheduleReconnect();
                }
            }
        }

        onError: function(err) {
            root.connected = false;
            root._failPendingCallbacks("Socket error");
            if (root._wantConnected) {
                root._scheduleReconnect();
            }
        }

        parser: SplitParser {
            splitMarker: "\n"
            onRead: function(line) {
                if (!line || !line.trim()) return;
                try {
                    var msg = JSON.parse(line);
                    root._handleMessage(msg);
                } catch (e) {
                    console.warn("[ChampoClient] Failed to parse NDJSON:", e);
                }
            }
        }
    }

    function _handleMessage(msg) {
        if (!msg || !msg.type) return;

        if (msg.type === "snapshot") {
            streamFlushTimer.stop();
            root._pendingStreamDelta = "";
            root._pendingTurnError = "";
            var now = Date.now();
            if (msg.server_time_ms) {
                root.serverClockOffsetMs = Number(msg.server_time_ms) - now;
            }
            root.state = String(msg.state || "IDLE");
            root.sessionId = String(msg.session_id || "");
            root.activeTurnId = msg.active_turn_id ? String(msg.active_turn_id) : "";
            root.activeProvider = String(msg.active_provider || "groq");
            root.activeModel = String(msg.active_model || "");
            root.routingMode = String(msg.routing_mode || "manual");
            root.fallbackEnabled = Boolean(msg.fallback_enabled);
            root.contextTransferPolicy = String(msg.context_transfer_policy || "ask");
            root.thinkingLevel = (msg.thinking_level !== undefined) ? msg.thinking_level : null;
            root.providers = Array.isArray(msg.providers) ? msg.providers : [];
            root.messages = Array.isArray(msg.messages) ? msg.messages : [];
            root.hasMoreMessages = Boolean(msg.has_more_messages);
            root.oldestSeq = (msg.oldest_seq !== undefined) ? msg.oldest_seq : null;
            root.pendingConfirmations = Array.isArray(msg.pending_confirmations) ? msg.pending_confirmations : [];
            root.usageSession = (msg.usage_session && typeof msg.usage_session === "object")
                ? msg.usage_session
                : ({ requests: 0, prompt_tokens: 0, completion_tokens: 0 });
            if (msg.voice && typeof msg.voice === "object") {
                root._applyVoiceStatus(msg.voice);
            }

            if (msg.active_turn && typeof msg.active_turn === "object") {
                root.streamingText = String(msg.active_turn.partial_text || "");
                root.streamingProvider = String(msg.active_turn.provider || root.activeProvider);
                root.streamingModel = String(msg.active_turn.model || root.activeModel);
                root.lastStreamSeq = Number(msg.active_turn.last_seq || 0);
            } else if (!root.activeTurnId) {
                root.streamingText = "";
                root.streamingProvider = "";
                root.streamingModel = "";
                root.lastStreamSeq = 0;
                root.activeTools = [];
                root.committedTranscript = "";
                root._resetTurnTimer();
            }
            return;
        }

        if (msg.type === "provider.updated") {
            var prevProvider = root.activeProvider;
            root.activeProvider = String(msg.active_provider || root.activeProvider);
            root.activeModel = String(msg.active_model || root.activeModel);
            root.routingMode = String(msg.routing_mode || root.routingMode);
            root.fallbackEnabled = Boolean(msg.fallback_enabled);
            root.contextTransferPolicy = String(msg.context_transfer_policy || root.contextTransferPolicy);
            root.thinkingLevel = (msg.thinking_level !== undefined) ? msg.thinking_level : null;
            if (Array.isArray(msg.providers) && msg.providers.length > 0) {
                root.providers = msg.providers;
            }
            root.pendingTransfer = null;
            return;
        }

        if (msg.type === "state.changed") {
            root.state = String(msg.state || "IDLE");
            root.stateReason = String(msg.reason || "");
            root.listening = (root.state === "LISTENING");
            if (root.listening) {
                root.committedTranscript = "";
            }
            if (root.state === "IDLE" || root.state === "ERROR") {
                root.activeTurnId = "";
                root.committedTranscript = "";
                root.speaking = false;
                root.speakingSentence = "";
                root.speakingDurationMs = 0;
                root.speakingStartedMs = 0;
                root.ttsLevel = 0.0;
                if (root.streamingText.length === 0) {
                    root._resetTurnTimer();
                }
            } else if (root.state === "PROCESSING" || root.state === "EXECUTING") {
                if (msg.turn_id) {
                    root.activeTurnId = String(msg.turn_id);
                }
                if (root.state === "PROCESSING" && root.turnStartedMs === 0) {
                    root._startTurnTimer();
                }
            }
            return;
        }

        if (msg.type === "chat.chunk") {
            var seq = Number(msg.seq || 0);
            if (seq > 0 && seq <= root.lastStreamSeq && String(msg.turn_id || "") === root.activeTurnId) {
                return; // Dedup replay overlap
            }
            var nextProv = String(msg.provider || root.activeProvider);
            var nextModel = String(msg.model || root.activeModel);
            // Mid-stream fallback switched provider/model: clear aborted partial stream cleanly.
            if (root.streamingText.length > 0
                && root.streamingModel.length > 0
                && (nextProv !== root.streamingProvider || nextModel !== root.streamingModel)) {
                streamFlushTimer.stop();
                root._pendingStreamDelta = "";
                root.streamingText = "";
            }
            root.activeTurnId = String(msg.turn_id || root.activeTurnId);
            root.streamingProvider = nextProv;
            root.streamingModel = nextModel;
            var delta = String(msg.delta || "");
            if (delta.length > 0) {
                if (root.turnStartedMs === 0) {
                    root._startTurnTimer();
                }
                if (root.turnFirstTokenMs === 0) {
                    root.turnFirstTokenMs = Date.now();
                }
                // Flush the very first chunk immediately for zero-latency TTFT,
                // then batch subsequent bursts at ~30fps to avoid Markdown/layout stutter.
                if (root.streamingText.length === 0 && root._pendingStreamDelta.length === 0) {
                    root.streamingText = delta;
                } else {
                    root._pendingStreamDelta += delta;
                    if (!streamFlushTimer.running) {
                        streamFlushTimer.start();
                    }
                }
            }
            root.lastStreamSeq = seq;
            return;
        }

        if (msg.type === "chat.done") {
            streamFlushTimer.stop();
            var pendingDelta = root._pendingStreamDelta;
            root._pendingStreamDelta = "";
            root.committedTranscript = "";
            var nowMs = Date.now();
            var finalElapsedMs = root.turnStartedMs > 0 ? Math.max(0, nowMs - root.turnStartedMs) : 0;
            var finalTtftMs = (root.turnStartedMs > 0 && root.turnFirstTokenMs >= root.turnStartedMs)
                ? Math.max(0, root.turnFirstTokenMs - root.turnStartedMs)
                : 0;
            root._resetTurnTimer();

            if (msg.message && typeof msg.message === "object") {
                var enriched = Object.assign({}, msg.message);
                root.lastAssistantText = String(msg.message.content || "").trim();
                if (finalElapsedMs > 0) {
                    enriched.elapsed_ms = finalElapsedMs;
                }
                if (finalTtftMs > 0) {
                    enriched.ttft_ms = finalTtftMs;
                }
                if (root.activeTools && root.activeTools.length > 0) {
                    enriched.tool_runs = root.activeTools.slice(0);
                }
                var next = root.messages.slice(0);
                next.push(enriched);
                root.messages = next;
            } else if (!Boolean(msg.cancelled) && (root.streamingText.length > 0 || pendingDelta.length > 0)) {
                // Preserve whatever partial text was already streamed and mark why it stopped.
                var preserved = root.streamingText + pendingDelta;
                var interruptNote = root._pendingTurnError.length > 0
                    ? ("\n\n⚠ *Response interrupted: " + root._pendingTurnError + "*")
                    : "\n\n⚠ *Response interrupted before completion.*";
                var partialList = root.messages.slice(0);
                partialList.push({
                    id: "partial-" + Date.now(),
                    seq: 0,
                    role: "assistant",
                    content: preserved + interruptNote,
                    provider: msg.provider || root.streamingProvider || null,
                    model: msg.model || root.streamingModel || null,
                    elapsed_ms: finalElapsedMs > 0 ? finalElapsedMs : undefined,
                    created_at_ms: Date.now()
                });
                root.messages = partialList;
            } else if (!Boolean(msg.cancelled) && root._pendingTurnError.length > 0) {
                var errList = root.messages.slice(0);
                errList.push({
                    id: "err-" + Date.now(),
                    seq: 0,
                    role: "assistant",
                    content: "⚠ " + root._pendingTurnError,
                    isError: true,
                    provider: msg.provider || null,
                    model: msg.model || null,
                    created_at_ms: Date.now()
                });
                root.messages = errList;
            }
            root._pendingTurnError = "";
            root.activeTurnId = "";
            root.streamingText = "";
            root.streamingProvider = "";
            root.streamingModel = "";
            root.lastStreamSeq = 0;
            root.activeTools = [];
            root.pendingConfirmations = [];
            if (msg.usage && typeof msg.usage === "object") {
                var prevByProv = (root.usageSession && root.usageSession.by_provider && typeof root.usageSession.by_provider === "object")
                    ? Object.assign({}, root.usageSession.by_provider)
                    : ({});
                var prevQuotas = (root.usageSession && root.usageSession.quotas && typeof root.usageSession.quotas === "object")
                    ? Object.assign({}, root.usageSession.quotas)
                    : ({});
                var pid = String(msg.provider || root.activeProvider || "");
                var addPt = Number(msg.usage.prompt_tokens || 0);
                var addCt = Number(msg.usage.completion_tokens || 0);
                if (pid.length > 0) {
                    var prevP = prevByProv[pid] || ({ requests: 0, prompt_tokens: 0, completion_tokens: 0 });
                    prevByProv[pid] = {
                        requests: Number(prevP.requests || 0) + 1,
                        prompt_tokens: Number(prevP.prompt_tokens || 0) + addPt,
                        completion_tokens: Number(prevP.completion_tokens || 0) + addCt
                    };
                    if (prevQuotas[pid] && !prevQuotas[pid].unlimited) {
                        var q = Object.assign({}, prevQuotas[pid]);
                        q.requests_used = Number(q.requests_used || 0) + 1;
                        q.tokens_used = Number(q.tokens_used || 0) + addPt + addCt;
                        if (q.requests_remaining !== null && q.requests_remaining !== undefined) {
                            q.requests_remaining = Math.max(0, Number(q.requests_remaining) - 1);
                        }
                        if (q.tokens_remaining !== null && q.tokens_remaining !== undefined) {
                            q.tokens_remaining = Math.max(0, Number(q.tokens_remaining) - (addPt + addCt));
                        }
                        prevQuotas[pid] = q;
                    }
                }
                root.usageSession = {
                    requests: Number(root.usageSession.requests || 0) + 1,
                    prompt_tokens: Number(root.usageSession.prompt_tokens || 0) + addPt,
                    completion_tokens: Number(root.usageSession.completion_tokens || 0) + addCt,
                    by_provider: prevByProv,
                    quotas: prevQuotas
                };
            }
            root.turnCompleted(msg);
            return;
        }

        if (msg.type === "context.transfer_required") {
            root.pendingTransfer = msg;
            return;
        }

        if (msg.type === "tool.status") {
            var tools = root.activeTools.slice(0);
            var updated = false;
            for (var i = 0; i < tools.length; i++) {
                if (tools[i].call_id === msg.call_id) {
                    tools[i] = msg;
                    updated = true;
                    break;
                }
            }
            if (!updated) tools.push(msg);
            root.activeTools = tools;

            if (msg.status === "succeeded" || msg.status === "denied" || msg.status === "timed_out" || msg.status === "failed") {
                // Remove resolved pending confirmation for this call_id
                var rem = [];
                for (var j = 0; j < root.pendingConfirmations.length; j++) {
                    if (root.pendingConfirmations[j].call_id !== msg.call_id) {
                        rem.push(root.pendingConfirmations[j]);
                    }
                }
                root.pendingConfirmations = rem;
            }

            if (msg.toast) {
                root.lastToast = String(msg.tool_name || "tool") + ": " + String(msg.summary || msg.status || "");
                toastClearTimer.restart();
                root.toolToast(msg);
            }
            return;
        }

        if (msg.type === "tool.confirm_request") {
            var list = root.pendingConfirmations.slice(0);
            var exists = false;
            for (var k = 0; k < list.length; k++) {
                if (list[k].confirm_id === msg.confirm_id) {
                    list[k] = msg;
                    exists = true;
                    break;
                }
            }
            if (!exists) list.push(msg);
            root.pendingConfirmations = list;
            root.confirmRequested(msg);
            return;
        }

        if (msg.type === "voice.wake") {
            root.listening = true;
            root.liveTranscript = "";
            root.committedTranscript = "";
            root.lastToast = "Wake word detected (" + String(msg.wake_word || "hey_champo") + ")";
            toastClearTimer.restart();
            root.wakeDetected(msg);
            return;
        }

        if (msg.type === "voice.updated") {
            root._applyVoiceStatus(msg);
            return;
        }

        if (msg.type === "voice.partial") {
            root.liveTranscript = String(msg.text || "").trim();
            return;
        }

        if (msg.type === "voice.transcript") {
            var autoSend = (msg.auto_send === undefined) ? true : Boolean(msg.auto_send);
            root.listening = false;
            root.liveTranscript = "";
            root.lastError = "";
            root._pendingTurnError = "";
            var txt = String(msg.text || "").trim();
            if (!autoSend) {
                // Dictation: hand the text to the input box; nothing is sent yet.
                root.committedTranscript = "";
                root.dictationCommitted(txt);
                return;
            }
            root.lastAssistantText = "";
            root.transcriptCommitted();
            root.committedTranscript = txt;
            if (txt.length > 0) {
                root._startTurnTimer();
                var nextM = root.messages.slice(0);
                nextM.push({
                    id: "voice-" + Date.now(),
                    seq: 0,
                    role: "user",
                    content: txt,
                    provider: null,
                    model: null,
                    created_at_ms: Date.now()
                });
                root.messages = nextM;
                root.lastToast = "Heard (" + String(msg.engine || "stt") + "): " + txt;
                toastClearTimer.restart();
            }
            return;
        }

        if (msg.type === "tts.speaking") {
            root.speaking = Boolean(msg.speaking);
            root.speakingSentence = root.speaking ? String(msg.sentence || "") : "";
            root.speakingDurationMs = root.speaking ? Number(msg.duration_ms || 0) : 0;
            root.speakingStartedMs = root.speaking ? Date.now() : 0;
            if (root.speaking) {
                root.committedTranscript = "";
                root.speakingSeq += 1;
            } else {
                root.ttsLevel = 0.0;
            }
            return;
        }

        if (msg.type === "tts.level") {
            var rawLvl = Number(msg.level || 0);
            root.ttsLevel = root.speaking ? Math.max(0.0, Math.min(1.0, rawLvl)) : 0.0;
            return;
        }

        if (msg.type === "error") {
            root.errorReceived(msg);
            // Suppress silent recoverable fallback notices (e.g. Groq rate-limited -> fell back)
            var errMsg = String(msg.message || msg.code || "Unknown error");
            if (Boolean(msg.recoverable) && errMsg.indexOf("fell back to") !== -1) {
                return;
            }
            if (msg.turn_id || root.busy) {
                root._pendingTurnError = errMsg;
            }
            root.lastError = errMsg;
            errorAutoClearTimer.restart();
            return;
        }

        if (msg.type === "response") {
            var rid = String(msg.req_id || "");
            var ok = Boolean(msg.ok);
            var err = msg.error ? String(msg.error) : "";
            var errCode = msg.error_code ? String(msg.error_code) : "";
            if (!ok && err.length > 0) {
                root.lastError = err;
                errorAutoClearTimer.restart();
            }
            if (rid && root._callbacks[rid]) {
                var entry = root._callbacks[rid];
                delete root._callbacks[rid];
                if (Object.keys(root._callbacks).length === 0) {
                    callbackSweepTimer.stop();
                }
                var cb = (entry && typeof entry.fn === "function") ? entry.fn : entry;
                if (typeof cb === "function") {
                    try { cb(ok, msg.data || null, err, errCode); } catch (e) {}
                }
            }
        }
    }

    function showToast(msg) {
        var text = String(msg || "");
        root.lastError = "";
        root.lastToast = text;
        if (text.length > 0) {
            toastClearTimer.restart();
        } else {
            toastClearTimer.stop();
        }
    }

    function send(op, fields, callback) {
        if (!champoSocket.connected) {
            if (!root.autoConnect && op !== "client.hello") {
                root._pendingSends.push({ op: op, fields: fields || {}, callback: callback || null });
                root.ensureConnected();
                return "pending";
            }
            if (callback) callback(false, null, "champo-daemon is offline", "NETWORK");
            return "";
        }
        root._reqSeq += 1;
        var reqId = "qs-" + root._reqSeq;
        if (typeof callback === "function") {
            root._callbacks[reqId] = { fn: callback, ts: Date.now() };
            if (!callbackSweepTimer.running) {
                callbackSweepTimer.start();
            }
        }
        var payload = Object.assign({ op: op, req_id: reqId }, fields || {});
        champoSocket.write(JSON.stringify(payload) + "\n");
        champoSocket.flush();
        return reqId;
    }

    function requestSnapshot(callback) {
        return send("snapshot.get", {}, callback);
    }

    function sendChat(text, speakReplyOrCb, maybeCb, maybeAttachments, maybeWorkingDir) {
        var speakReply = false;
        var callback = null;
        var attachments = [];
        var workingDir = "";
        if (typeof speakReplyOrCb === "function") {
            callback = speakReplyOrCb;
        } else if (Array.isArray(speakReplyOrCb)) {
            attachments = speakReplyOrCb;
            if (typeof maybeCb === "function") callback = maybeCb;
            else if (typeof maybeCb === "string") workingDir = maybeCb;
        } else {
            speakReply = Boolean(speakReplyOrCb);
            if (Array.isArray(maybeCb)) {
                attachments = maybeCb;
                if (typeof maybeAttachments === "string") workingDir = maybeAttachments;
                else if (typeof maybeAttachments === "function") callback = maybeAttachments;
                if (typeof maybeWorkingDir === "string") workingDir = maybeWorkingDir;
                else if (typeof maybeWorkingDir === "function") callback = maybeWorkingDir;
            } else {
                callback = maybeCb || null;
                if (Array.isArray(maybeAttachments)) attachments = maybeAttachments;
                if (typeof maybeWorkingDir === "string") workingDir = maybeWorkingDir;
            }
        }
        var trimmed = String(text || "").trim();
        if (!trimmed && attachments.length === 0) return "";
        root.lastError = "";
        root._pendingTurnError = "";
        // Optimistically display user message immediately; authoritative snapshot/turn follows
        var next = root.messages.slice(0);
        var optimisticMsg = {
            id: "local-" + Date.now(),
            seq: 0,
            role: "user",
            content: trimmed,
            provider: null,
            model: null,
            created_at_ms: Date.now()
        };
        if (attachments.length > 0) {
            optimisticMsg.attachments = attachments.slice(0);
        }
        next.push(optimisticMsg);
        root.messages = next;
        root._startTurnTimer();
        var reqPayload = { text: trimmed, speak_reply: speakReply };
        if (attachments.length > 0) {
            reqPayload.attachments = attachments;
        }
        var cleanDir = String(workingDir || "").trim();
        if (cleanDir.length > 0) {
            reqPayload.working_dir = cleanDir;
        }
        return send("chat.send", reqPayload, function(ok, data, err, errCode) {
            if (!ok) {
                // Resync from daemon on rejection (e.g. BUSY)
                requestSnapshot();
            } else if (data && data.turn_id && root.state !== "IDLE") {
                root.activeTurnId = String(data.turn_id);
            }
            if (callback) callback(ok, data, err, errCode);
        });
    }

    function cancelTurn(callback) {
        return send("chat.cancel", { turn_id: root.activeTurnId || null }, callback);
    }

    function resetChat(callback) {
        root.pendingTransfer = null;
        root.lastError = "";
        root._pendingTurnError = "";
        return send("chat.reset", {}, callback);
    }

    function setProvider(patch, callback) {
        root.lastError = "";
        root._pendingTurnError = "";
        return send("provider.set", patch || {}, callback);
    }

    function respondTransfer(decision, callback) {
        if (!root.pendingTransfer) return "";
        var pt = root.pendingTransfer;
        root.pendingTransfer = null;
        return setProvider({
            provider: pt.to_provider,
            model: pt.to_model,
            transfer_decision: decision
        }, callback);
    }

    function dismissTransfer() {
        root.pendingTransfer = null;
    }

    function confirmTool(confirmId, approved, callback) {
        return send("tool.confirm", {
            confirm_id: String(confirmId || ""),
            approved: Boolean(approved)
        }, function(ok, data, err, errCode) {
            var rem = [];
            for (var i = 0; i < root.pendingConfirmations.length; i++) {
                if (root.pendingConfirmations[i].confirm_id !== confirmId) {
                    rem.push(root.pendingConfirmations[i]);
                }
            }
            root.pendingConfirmations = rem;
            if (callback) callback(ok, data, err, errCode);
        });
    }

    function _applyVoiceStatus(v) {
        if (!v || typeof v !== "object") return;
        if (v.tts_enabled !== undefined) root.ttsEnabled = Boolean(v.tts_enabled);
        if (v.stt_mode !== undefined) root.sttMode = String(v.stt_mode);
        if (v.ducking_enabled !== undefined) root.duckingEnabled = Boolean(v.ducking_enabled);
        if (v.listening !== undefined) root.listening = Boolean(v.listening);
        if (v.speaking !== undefined) root.speaking = Boolean(v.speaking);
        if (v.tts_available !== undefined) root.ttsAvailable = Boolean(v.tts_available);
        if (v.stt_engines && typeof v.stt_engines === "object") root.sttEngines = v.stt_engines;
    }

    function startPtt(callback, autoSend) {
        var auto = (autoSend === undefined || autoSend === null) ? true : Boolean(autoSend);
        root.lastError = "";
        root._pendingTurnError = "";
        root.liveTranscript = "";
        root.pttAutoSend = auto;
        return send("voice.ptt_start", { auto_send: auto }, callback);
    }

    function stopPtt(callback) {
        return send("voice.ptt_stop", {}, callback);
    }

    function togglePtt(callback, autoSend) {
        if (root.speaking || root.state === "SPEAKING") {
            if (root.busy) return cancelTurn(callback);
            return stopTts(callback);
        }
        if (root.listening || root.state === "LISTENING") {
            return stopPtt(callback);
        }
        if (root.busy) {
            return cancelTurn(callback);
        }
        return startPtt(callback, autoSend);
    }

    function stopTts(callback) {
        return send("tts.stop", {}, callback);
    }

    function setVoice(patch, callback) {
        return send("voice.set", patch || {}, callback);
    }

    function enrollWakeSample(sampleIndex, callback) {
        return send("voice.enroll_sample", { sample_index: Number(sampleIndex) }, callback);
    }

    function clearWakeEnrollment(callback) {
        return send("voice.enroll_clear", {}, callback);
    }

    function playSfx(name) {
        return send("sfx.play", { name: String(name || "meow") });
    }

    function fetchSessions(limit, callback) {
        return send("session.list", { limit: Number(limit || 20) }, function(ok, data, err, errCode) {
            if (ok && data && Array.isArray(data.sessions)) {
                root.sessions = data.sessions;
            }
            if (callback) callback(ok, data, err, errCode);
        });
    }

    function loadSession(sessionId, callback) {
        return send("session.load", { session_id: String(sessionId || "") }, function(ok, data, err, errCode) {
            if (ok) fetchSessions();
            if (callback) callback(ok, data, err, errCode);
        });
    }

    function deleteSession(sessionId, callback) {
        return send("session.delete", { session_id: String(sessionId || "") }, function(ok, data, err, errCode) {
            if (ok) fetchSessions(60);
            if (callback) callback(ok, data, err, errCode);
        });
    }

    function renameSession(sessionId, title, callback) {
        return send("session.rename", { session_id: String(sessionId || ""), title: String(title || "") }, function(ok, data, err, errCode) {
            if (ok) fetchSessions(60);
            if (callback) callback(ok, data, err, errCode);
        });
    }

    function pinSession(sessionId, pinned, callback) {
        return send("session.pin", { session_id: String(sessionId || ""), pinned: Boolean(pinned) }, function(ok, data, err, errCode) {
            if (ok) fetchSessions(60);
            if (callback) callback(ok, data, err, errCode);
        });
    }

    function statusJson() {
        return JSON.stringify({
            connected: root.connected,
            state: root.state,
            sessionId: root.sessionId,
            activeProvider: root.activeProvider,
            activeModel: root.activeModel,
            routingMode: root.routingMode,
            busy: root.busy,
            listening: root.listening,
            speaking: root.speaking,
            ttsEnabled: root.ttsEnabled,
            ttsAvailable: root.ttsAvailable,
            pendingConfirmations: root.pendingConfirmations.length
        });
    }
}
