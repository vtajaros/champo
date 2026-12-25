import QtQuick
import QtQuick.Layouts
import Quickshell
import Quickshell.Io

// Full Champo assistant view — reusable in ChampoDrawer.qml (compact),
// ChampoWindow.qml (detached Antigravity-style sidebar + centered column), and standalone shell.qml.
Item {
    id: root

    required property var client
    property var theme: defaultTheme
    property bool canDetach: false
    property bool detached: false
    property bool followSystemTheme: false

    signal closeRequested()
    signal detachToggled()
    signal followSystemThemeToggled()

    ChampoThemeDefaults { id: defaultTheme }

    // Detached sidebar state (auto-collapses when narrow < 780px)
    property bool sidebarUserCollapsed: false
    property bool sidebarForceOpenNarrow: false
    readonly property bool isNarrowDetached: root.detached && root.width > 0 && root.width < 780
    readonly property bool effectiveSidebarOpen: root.detached && (
        isNarrowDetached ? sidebarForceOpenNarrow : !sidebarUserCollapsed
    )

    function toggleSidebar() {
        if (root.isNarrowDetached) {
            root.sidebarForceOpenNarrow = !root.sidebarForceOpenNarrow;
        } else {
            root.sidebarUserCollapsed = !root.sidebarUserCollapsed;
        }
    }

    // Active working directory (Antigravity-style folder context bar above composer)
    property string activeWorkingDir: ""
    readonly property string activeWorkingDirLabel: {
        var p = String(activeWorkingDir || "").replace(/\/+$/, "");
        if (!p) return "";
        var idx = p.lastIndexOf("/");
        return idx !== -1 && idx + 1 < p.length ? p.slice(idx + 1) : p;
    }

    // True when no visible messages or live streaming response exist yet (Claude-style centered hero)
    readonly property bool isEmptyConversation: {
        if (client.busy || String(client.streamingText || "").length > 0) return false;
        var raw = client.messages || [];
        for (var i = 0; i < raw.length; i++) {
            var m = raw[i];
            if (!m) continue;
            var hasAtts = Array.isArray(m.attachments) && m.attachments.length > 0;
            if ((m.role === "user" && (String(m.content || "").length > 0 || hasAtts))
                || (m.role === "assistant" && String(m.content || "").length > 0)) {
                return false;
            }
        }
        return true;
    }

    readonly property string activeSessionTitle: {
        var sid = String(client.sessionId || "");
        if (!sid) return "";
        var list = client.sessions || [];
        for (var i = 0; i < list.length; i++) {
            var s = list[i];
            if (s && s.id === sid && s.title && String(s.title).trim().length > 0) {
                return String(s.title).trim();
            }
        }
        return "";
    }

    property string heroPetReaction: ""
    Timer {
        id: heroPetTimer
        interval: 2200
        onTriggered: root.heroPetReaction = ""
    }

    function timeGreeting() {
        var h = new Date().getHours();
        if (h < 12) return "Good morning.";
        if (h < 18) return "Good afternoon.";
        return "Good evening.";
    }

    function handleEscapeKey() {
        if (pastedModal.open) {
            pastedModal.close();
            promptInput.forceActiveFocus();
            return;
        }
        if (root.settingsOpen) {
            root.settingsOpen = false;
            promptInput.forceActiveFocus();
            return;
        }
        if (root.modelPickerOpen) {
            root.modelPickerOpen = false;
            promptInput.text = "";
            promptInput.forceActiveFocus();
            return;
        }
        if (sessionHistory.open) {
            sessionHistory.open = false;
            promptInput.forceActiveFocus();
            return;
        }
        if (client.listening) {
            client.cancelTurn();
            return;
        }
        // In detached mode, behave like a normal tiled Hyprland window (don't close on Esc).
        if (!root.detached) {
            root.closeRequested();
        }
    }

    Keys.onEscapePressed: function(event) {
        event.accepted = true;
        root.handleEscapeKey();
    }

    function displayStateLabel() {
        if (!client.connected) return "offline";
        var s = String(client.state || "IDLE").toUpperCase();
        if (s === "PROCESSING" || s === "EXECUTING") return "cooking";
        return s.toLowerCase();
    }

    function resetTransientPanels() {
        root.settingsOpen = false;
        sessionHistory.open = false;
        root.modelPickerOpen = false;
        pastedModal.open = false;
    }

    function openFolderPicker() {
        if (folderPickerProc.running) return;
        var startDir = root.activeWorkingDir.length > 0 ? root.activeWorkingDir : Quickshell.env("HOME");
        folderPickerProc.command = [
            "sh",
            "-c",
            "picked=$(zenity --file-selection --directory --title='Select working folder for Champo' "
            + "--filename=\"$1/\" 2>/dev/null); [ -n \"$picked\" ] && [ -d \"$picked\" ] && printf '%s' \"$picked\"",
            "_",
            String(startDir || "")
        ];
        folderPickerProc.running = true;
    }

    Process {
        id: folderPickerProc
        running: false
        stdout: StdioCollector {
            waitForEnd: true
            onStreamFinished: {
                var dir = String(this.text || "").trim();
                if (dir.length > 0) {
                    root.activeWorkingDir = dir;
                    root._showToast("Working folder set: " + root.activeWorkingDirLabel);
                }
            }
        }
    }

    // Pending composer attachments: multiple "pasted_text" chips + at most 1 "image"
    property var pendingAttachments: []
    readonly property bool hasImageAttachment: {
        for (var i = 0; i < pendingAttachments.length; i++) {
            if (pendingAttachments[i] && pendingAttachments[i].type === "image") return true;
        }
        return false;
    }

    function addPastedTextChip(rawText) {
        var text = String(rawText || "");
        if (!text.trim()) return;
        var lines = text.replace(/\r\n/g, "\n").split("\n").length;
        var next = root.pendingAttachments.slice(0);
        next.push({
            type: "pasted_text",
            id: "paste_" + Date.now() + "_" + next.length,
            title: "Pasted text",
            content: text,
            char_count: text.length,
            line_count: lines
        });
        root.pendingAttachments = next;
    }

    function addImageAttachment(path, mimeType, name) {
        if (root.hasImageAttachment) {
            root._showToast("Limit: 1 image per message — remove the current image first.");
            return;
        }
        var next = root.pendingAttachments.slice(0);
        next.push({
            type: "image",
            id: "img_" + Date.now(),
            path: String(path || ""),
            mime_type: String(mimeType || "image/jpeg"),
            name: String(name || "image")
        });
        root.pendingAttachments = next;
    }

    function removeAttachment(idx) {
        if (idx < 0 || idx >= root.pendingAttachments.length) return;
        var next = root.pendingAttachments.slice(0);
        next.splice(idx, 1);
        root.pendingAttachments = next;
    }

    function updatePastedText(idx, updatedText) {
        if (idx < 0 || idx >= root.pendingAttachments.length) return;
        var next = root.pendingAttachments.slice(0);
        var item = Object.assign({}, next[idx]);
        var t = String(updatedText || "");
        item.content = t;
        item.char_count = t.length;
        item.line_count = t.length > 0 ? t.replace(/\r\n/g, "\n").split("\n").length : 0;
        next[idx] = item;
        root.pendingAttachments = next;
    }

    function handleClipboardPaste() {
        if (clipboardPasteProc.running) return;
        clipboardPasteProc.command = [
            "sh",
            "-c",
            "types=$(wl-paste --list-types 2>/dev/null); "
            + "if printf '%s\\n' \"$types\" | grep -q '^text/uri-list$'; then "
            + "  uri=$(wl-paste --type text/uri-list 2>/dev/null | grep '^file://' | head -n1 | tr -d '\\r'); "
            + "  if [ -n \"$uri\" ]; then "
            + "    p=$(python3 -c 'import sys,urllib.parse; print(urllib.parse.unquote(urllib.parse.urlparse(sys.argv[1]).path))' \"$uri\" 2>/dev/null); "
            + "    if [ -d \"$p\" ]; then printf 'DIR\\n%s' \"$p\"; exit 0; fi; "
            + "  fi; "
            + "fi; "
            + "if printf '%s\\n' \"$types\" | grep -q '^image/'; then "
            + "  dir=\"$HOME/.local/share/champo/attachments\"; mkdir -p \"$dir\"; "
            + "  ts=$(date +%s%3N); raw=\"$dir/raw_${ts}.img\"; out=\"$dir/img_${ts}.jpg\"; "
            + "  mime=$(printf '%s\\n' \"$types\" | grep -E '^image/(png|jpeg|webp)$' | head -n1); "
            + "  [ -z \"$mime\" ] && mime=$(printf '%s\\n' \"$types\" | grep '^image/' | head -n1); "
            + "  if wl-paste --type \"$mime\" > \"$raw\" 2>/dev/null && [ -s \"$raw\" ]; then "
            + "    if command -v magick >/dev/null 2>&1 && magick \"$raw\" -auto-orient -resize '1536x1536>' -quality 88 \"$out\" 2>/dev/null; then "
            + "      rm -f \"$raw\"; printf 'IMAGE\\n%s\\nimage/jpeg\\nclipboard.jpg' \"$out\"; "
            + "    else "
            + "      ext=\"png\"; [ \"$mime\" = \"image/jpeg\" ] && ext=\"jpg\"; "
            + "      final=\"$dir/img_${ts}.${ext}\"; mv \"$raw\" \"$final\"; "
            + "      printf 'IMAGE\\n%s\\n%s\\nclipboard.%s' \"$final\" \"$mime\" \"$ext\"; "
            + "    fi; "
            + "    exit 0; "
            + "  fi; "
            + "fi; "
            + "printf 'TEXT\\n'; wl-paste --no-newline 2>/dev/null || true"
        ];
        clipboardPasteProc.running = true;
    }

    function openImagePicker() {
        if (root.hasImageAttachment) {
            root._showToast("Limit: 1 image per message — remove the current image first.");
            return;
        }
        if (imagePickerProc.running) return;
        imagePickerProc.command = [
            "sh",
            "-c",
            "picked=$(zenity --file-selection --title='Attach image to Champo' "
            + "--file-filter='Images | *.png *.jpg *.jpeg *.webp *.bmp' 2>/dev/null); "
            + "[ -n \"$picked\" ] && [ -f \"$picked\" ] || exit 0; "
            + "dir=\"$HOME/.local/share/champo/attachments\"; mkdir -p \"$dir\"; "
            + "ts=$(date +%s%3N); base=$(basename \"$picked\"); out=\"$dir/img_${ts}.jpg\"; "
            + "if command -v magick >/dev/null 2>&1 && magick \"$picked\" -auto-orient -resize '1536x1536>' -quality 88 \"$out\" 2>/dev/null; then "
            + "  printf '%s\\nimage/jpeg\\n%s' \"$out\" \"$base\"; "
            + "else "
            + "  cp \"$picked\" \"$dir/img_${ts}_${base}\" && printf '%s\\nimage/png\\n%s' \"$dir/img_${ts}_${base}\" \"$base\"; "
            + "fi"
        ];
        imagePickerProc.running = true;
    }

    Process {
        id: clipboardPasteProc
        running: false
        stdout: StdioCollector {
            waitForEnd: true
            onStreamFinished: {
                var out = String(this.text || "");
                if (out.indexOf("DIR\n") === 0) {
                    var dirPath = out.slice(4).trim();
                    if (dirPath.length > 0) {
                        root.activeWorkingDir = dirPath;
                        root._showToast("Working folder set from clipboard: " + root.activeWorkingDirLabel);
                    }
                    return;
                }
                if (out.indexOf("IMAGE\n") === 0) {
                    var parts = out.split("\n");
                    if (parts.length >= 4 && parts[1].length > 0) {
                        root.addImageAttachment(parts[1].trim(), parts[2].trim(), parts[3].trim());
                    }
                    return;
                }
                var body = out.indexOf("TEXT\n") === 0 ? out.slice(5) : out;
                if (!body || body.length === 0) return;
                var lineCount = body.replace(/\r\n/g, "\n").split("\n").length;
                if (body.length >= 400 || lineCount >= 8) {
                    root.addPastedTextChip(body);
                } else {
                    promptInput.insert(promptInput.cursorPosition, body);
                }
            }
        }
    }

    Process {
        id: imagePickerProc
        running: false
        stdout: StdioCollector {
            waitForEnd: true
            onStreamFinished: {
                var out = String(this.text || "").trim();
                if (!out) return;
                var parts = out.split("\n");
                if (parts.length >= 3 && parts[0].length > 0) {
                    root.addImageAttachment(parts[0].trim(), parts[1].trim(), parts[2].trim());
                }
            }
        }
    }

    property bool dictatedInput: false
    // Text the user had typed before dictation started; live/final transcript is appended to it.
    property string dictationBaseText: ""

    function _joinDictation(t) {
        var base = root.dictationBaseText;
        if (!t) return base;
        return base.length > 0 ? base + " " + t : t;
    }

    function _endDictation(finalText) {
        promptInput.text = root._joinDictation(String(finalText || "").trim());
        root.dictatedInput = false;
        root.dictationBaseText = "";
        promptInput.cursorPosition = promptInput.text.length;
    }

    Connections {
        target: client
        function onLiveTranscriptChanged() {
            if (client.liveTranscript.length === 0) return;
            if (!root.dictatedInput) {
                root.dictationBaseText = promptInput.text.trim();
                root.dictatedInput = true;
            }
            promptInput.text = root._joinDictation(client.liveTranscript);
            promptInput.cursorPosition = promptInput.text.length;
        }
        function onDictationCommitted(text) {
            // Manual-send mode: leave the transcript in the box so the user can review/edit, then press Enter.
            if (!root.dictatedInput) {
                root.dictationBaseText = promptInput.text.trim();
            }
            root._endDictation(text);
            root.focusInput();
        }
        function onTranscriptCommitted() {
            // Auto-send mode: the turn was submitted by the daemon; restore any pre-dictation draft.
            if (root.dictatedInput) root._endDictation("");
        }
        function onListeningChanged() {
            // Listening cancelled (Esc / mic toggle) without a transcript: revert to the draft.
            // While transcribing the state is PROCESSING, so keep the live text visible.
            if (!client.listening && root.dictatedInput
                    && (client.state === "IDLE" || client.state === "ERROR")) {
                root._endDictation("");
            }
        }
    }

    function focusInput() {
        promptInput.forceActiveFocus();
    }

    function submitPrompt() {
        var txt = promptInput.text.trim();
        var atts = root.pendingAttachments ? root.pendingAttachments.slice(0) : [];
        if ((!txt && atts.length === 0) || !client.connected) return;
        if (txt.charAt(0) === "/" && atts.length === 0) {
            // If autocomplete popup is visible with a highlighted command and user pressed Enter on a prefix
            if (root.slashMenuActive && root.filteredSlashCommands.length > 0) {
                var chosen = root.filteredSlashCommands[Math.min(root.slashSelectedIdx, root.filteredSlashCommands.length - 1)];
                if (chosen) txt = chosen.cmd;
            }
            root.dictatedInput = false;
            promptInput.text = "";
            root.slashSelectedIdx = 0;
            root.executeSlashCommand(txt);
            return;
        }
        if (client.busy) return;
        var wasVoice = root.dictatedInput || client.listening;
        root.dictatedInput = false;
        promptInput.text = "";
        root.pendingAttachments = [];
        client.liveTranscript = "";
        client.sendChat(txt, wasVoice, atts, root.activeWorkingDir);
    }

    property bool settingsOpen: false
    property int settingsTab: 0  // 0 = Usage & Quotas, 1 = Voice & Shortcuts
    property int slashSelectedIdx: 0
    property bool modelPickerOpen: false
    property int modelPickerIdx: 0

    readonly property var flatModelList: {
        var provs = client.providers || [];
        var q = modelPickerOpen ? promptInput.text.trim().toLowerCase() : "";
        var out = [];
        for (var i = 0; i < provs.length; i++) {
            var p = provs[i];
            if (!p || !Array.isArray(p.models)) continue;
            var pId = String(p.id || "");
            var pLabel = String(p.label || pId);
            var hasKey = Boolean(p.has_key);
            for (var j = 0; j < p.models.length; j++) {
                var m = p.models[j];
                if (!m) continue;
                var mId = String(m.id || "");
                if (q.length > 0) {
                    var hay = (pId + " " + pLabel + " " + mId).toLowerCase();
                    if (hay.indexOf(q) === -1) continue;
                }
                out.push({
                    provider: p,
                    model: m,
                    providerId: pId,
                    providerLabel: pLabel,
                    modelId: mId,
                    hasKey: hasKey,
                    isCurrent: (pId === client.activeProvider && mId === client.activeModel)
                });
            }
        }
        return out;
    }

    function _activeProviderObj() {
        var list = client.providers || [];
        for (var i = 0; i < list.length; i++) {
            if (list[i] && list[i].id === client.activeProvider) return list[i];
        }
        return null;
    }

    function _activeModelObj() {
        var prov = _activeProviderObj();
        if (!prov || !Array.isArray(prov.models)) return null;
        for (var i = 0; i < prov.models.length; i++) {
            if (prov.models[i] && prov.models[i].id === client.activeModel) return prov.models[i];
        }
        return null;
    }

    function _shortModelName(modelId) {
        var s = String(modelId || "");
        if (!s) return "No model";
        var slash = s.lastIndexOf("/");
        if (slash !== -1 && slash + 1 < s.length) s = s.slice(slash + 1);
        s = s.replace(/:free$/i, "");
        return s;
    }

    function _selectModel(providerObj, modelObj) {
        if (!providerObj || !modelObj) return;
        var patch = {
            provider: providerObj.id,
            model: modelObj.id,
            routing_mode: "manual"
        };
        if (client.thinkingLevel !== null) {
            var levels = modelObj.supported_thinking_levels || [];
            if (levels.indexOf(client.thinkingLevel) === -1) {
                patch.thinking_level = null;
            }
        }
        client.setProvider(patch);
    }

    function _cycleThinkingLevel() {
        var modelObj = _activeModelObj();
        if (!modelObj || !Array.isArray(modelObj.supported_thinking_levels) || modelObj.supported_thinking_levels.length === 0) {
            return;
        }
        var options = [null].concat(modelObj.supported_thinking_levels);
        var idx = 0;
        for (var i = 0; i < options.length; i++) {
            if (options[i] === client.thinkingLevel) { idx = i; break; }
        }
        var nextLevel = options[(idx + 1) % options.length];
        client.setProvider({ thinking_level: nextLevel });
    }

    function openModelPicker() {
        root.settingsOpen = false;
        sessionHistory.open = false;
        promptInput.text = "";
        root.modelPickerOpen = true;
        var list = root.flatModelList;
        var cur = 0;
        for (var i = 0; i < list.length; i++) {
            if (list[i].isCurrent) { cur = i; break; }
        }
        root.modelPickerIdx = cur;
        promptInput.forceActiveFocus();
        Qt.callLater(function() {
            if (modelPickerList.count > 0) {
                modelPickerList.positionViewAtIndex(root.modelPickerIdx, ListView.Contain);
            }
        });
    }

    function commitModelPickerSelection() {
        var list = root.flatModelList;
        if (!list || list.length === 0) {
            root.modelPickerOpen = false;
            promptInput.text = "";
            return;
        }
        var item = list[Math.min(root.modelPickerIdx, list.length - 1)];
        root.modelPickerOpen = false;
        promptInput.text = "";
        if (item) {
            root._selectModel(item.provider, item.model);
        }
        promptInput.forceActiveFocus();
    }

    readonly property var slashCommands: [
        { cmd: "/clear",    args: "",              desc: "Start a fresh chat session" },
        { cmd: "/new",      args: "",              desc: "Alias for /clear" },
        { cmd: "/model",    args: "[name]",        desc: "Open model picker or switch by name" },
        { cmd: "/route",    args: "[auto|manual]", desc: "Switch or toggle Auto / Manual routing" },
        { cmd: "/think",    args: "[level]",       desc: "Cycle or set model thinking level" },
        { cmd: "/voice",    args: "",              desc: "Toggle TTS voice replies on/off" },
        { cmd: "/mute",     args: "",              desc: "Mute TTS voice replies" },
        { cmd: "/stop",     args: "",              desc: "Stop active TTS or cancel current turn" },
        { cmd: "/history",  args: "",              desc: "Toggle saved conversation history" },
        { cmd: "/usage",    args: "",              desc: "Show model quotas & token usage" },
        { cmd: "/settings", args: "",              desc: "Toggle voice enrollment & shortcuts" },
        { cmd: "/detach",   args: "",              desc: "Detach Champo into a Hyprland window" },
        { cmd: "/dock",     args: "",              desc: "Dock Champo back into the side drawer" },
        { cmd: "/status",   args: "",              desc: "Show active provider, mode, and usage" },
        { cmd: "/commands", args: "",              desc: "List all available slash commands" },
        { cmd: "/help",     args: "",              desc: "Alias for /commands" }
    ]

    readonly property bool slashMenuActive: {
        if (modelPickerOpen) return false;
        var t = promptInput.text;
        if (!t || t.charAt(0) !== "/") return false;
        // Hide popup once user starts typing arguments after a space (except bare "/")
        return t.indexOf(" ") === -1 && t.indexOf("\n") === -1;
    }

    readonly property var filteredSlashCommands: {
        if (!slashMenuActive) return [];
        var q = promptInput.text.toLowerCase();
        var out = [];
        for (var i = 0; i < slashCommands.length; i++) {
            if (slashCommands[i].cmd.indexOf(q) === 0) {
                out.push(slashCommands[i]);
            }
        }
        return out;
    }

    function _showToast(msg) {
        client.showToast(msg);
    }

    function _switchModelByQuery(query) {
        var q = String(query || "").trim().toLowerCase();
        var provs = client.providers || [];
        var best = null;
        for (var i = 0; i < provs.length; i++) {
            var p = provs[i];
            if (!p || !Array.isArray(p.models)) continue;
            var pId = String(p.id || "").toLowerCase();
            var pLabel = String(p.label || "").toLowerCase();
            for (var j = 0; j < p.models.length; j++) {
                var m = p.models[j];
                if (!m) continue;
                var mId = String(m.id || "").toLowerCase();
                var combo = pId + "/" + mId;
                if (mId === q || combo === q || pId === q) {
                    best = { provider: p, model: m };
                    break;
                }
                if (!best && (mId.indexOf(q) !== -1 || pId.indexOf(q) !== -1 || pLabel.indexOf(q) !== -1)) {
                    best = { provider: p, model: m };
                }
            }
            if (best && (String(best.model.id || "").toLowerCase() === q || String(best.provider.id || "").toLowerCase() === q)) {
                break;
            }
        }
        if (!best) {
            client.lastError = "No model matching \"" + query + "\". Try /model to browse.";
            return;
        }
        root._selectModel(best.provider, best.model);
    }

    function executeSlashCommand(raw) {
        var trimmed = String(raw || "").trim();
        if (!trimmed || trimmed.charAt(0) !== "/") return false;
        var sp = trimmed.indexOf(" ");
        var cmd = (sp === -1 ? trimmed : trimmed.slice(0, sp)).toLowerCase();
        var arg = sp === -1 ? "" : trimmed.slice(sp + 1).trim();

        if (cmd === "/clear" || cmd === "/new") {
            if (client.busy) {
                client.lastError = "Cannot clear while a turn is running. Use /stop first.";
                return true;
            }
            sessionHistory.open = false;
            client.resetChat();
            _showToast("Started a fresh conversation.");
            return true;
        }
        if (cmd === "/model" || cmd === "/models") {
            if (!arg) {
                root.openModelPicker();
            } else {
                _switchModelByQuery(arg);
            }
            return true;
        }
        if (cmd === "/route") {
            var target = arg.toLowerCase();
            if (!target) {
                target = client.routingMode === "auto" ? "manual" : "auto";
            } else if (target !== "auto" && target !== "manual") {
                client.lastError = "Usage: /route auto | manual";
                return true;
            }
            client.setProvider({ routing_mode: target });
            _showToast("Routing mode: " + target);
            return true;
        }
        if (cmd === "/think") {
            if (!arg) {
                root._cycleThinkingLevel();
                return true;
            }
            var lvl = arg.toLowerCase();
            client.setProvider({ thinking_level: (lvl === "default" || lvl === "off" || lvl === "none") ? null : lvl });
            _showToast("Thinking level: " + lvl);
            return true;
        }
        if (cmd === "/voice") {
            client.setVoice({ tts_enabled: !client.ttsEnabled });
            _showToast(!client.ttsEnabled ? "Voice replies enabled." : "Voice replies muted.");
            return true;
        }
        if (cmd === "/mute") {
            if (client.speaking) client.stopTts();
            client.setVoice({ tts_enabled: false });
            _showToast("Voice replies muted.");
            return true;
        }
        if (cmd === "/stop") {
            if (client.busy || client.listening) client.cancelTurn();
            if (client.speaking) client.stopTts();
            _showToast("Stopped.");
            return true;
        }
        if (cmd === "/history") {
            sessionHistory.open = !sessionHistory.open;
            if (sessionHistory.open) {
                root.settingsOpen = false;
                client.fetchSessions(20);
            }
            return true;
        }
        if (cmd === "/usage") {
            if (root.settingsOpen && root.settingsTab === 0) {
                root.settingsOpen = false;
            } else {
                sessionHistory.open = false;
                root.settingsTab = 0;
                root.settingsOpen = true;
                client.requestSnapshot();
            }
            return true;
        }
        if (cmd === "/settings") {
            root.settingsOpen = !root.settingsOpen;
            if (root.settingsOpen) sessionHistory.open = false;
            return true;
        }
        if (cmd === "/detach") {
            if (!root.canDetach) {
                _showToast("Window detach is only available in the Quickshell drawer.");
            } else if (root.detached) {
                _showToast("Already detached in a Hyprland window.");
            } else {
                root.detachToggled();
            }
            return true;
        }
        if (cmd === "/dock") {
            if (!root.canDetach) {
                _showToast("Window dock is only available in Quickshell.");
            } else if (!root.detached) {
                _showToast("Already docked in the side drawer.");
            } else {
                root.detachToggled();
            }
            return true;
        }
        if (cmd === "/status") {
            var u = client.usageSession || {};
            var toks = Number(u.prompt_tokens || 0) + Number(u.completion_tokens || 0);
            _showToast(
                client.activeProvider + " · " + client.activeModel
                + " | Route: " + client.routingMode
                + " | Voice: " + (client.ttsEnabled ? "on" : "muted")
                + " | Tokens: " + toks
            );
            return true;
        }
        if (cmd === "/commands" || cmd === "/help") {
            promptInput.text = "/";
            promptInput.cursorPosition = 1;
            root.slashSelectedIdx = 0;
            promptInput.forceActiveFocus();
            return true;
        }

        client.lastError = "Unknown command \"" + cmd + "\". Type /commands to see commands.";
        return true;
    }

    RowLayout {
        id: rootSplit
        anchors.fill: parent
        spacing: 0

        DetachedSidebar {
            id: detachedSidebar
            visible: root.effectiveSidebarOpen
            Layout.preferredWidth: visible ? 284 : 0
            Layout.fillHeight: true
            client: root.client
            theme: root.theme
            settingsOpen: root.settingsOpen
            onCollapseRequested: root.toggleSidebar()
            onSettingsToggled: root.settingsOpen = !root.settingsOpen
        }

        Item {
            Layout.fillWidth: true
            Layout.fillHeight: true

            ColumnLayout {
                id: mainColumn
                anchors.fill: parent
                anchors.leftMargin: root.detached ? 24 : 0
                anchors.rightMargin: root.detached ? 24 : 0
                anchors.topMargin: root.detached ? 12 : 0
                anchors.bottomMargin: root.detached ? 16 : 0
                spacing: 10

    // Slim borderless header: status + active chat title + top-right global Sound/TTS control
    RowLayout {
        Layout.fillWidth: true
        Layout.preferredHeight: 32
        spacing: 8
        z: 20

        // Detached sidebar expand button when sidebar is collapsed
        Rectangle {
            visible: root.detached && !root.effectiveSidebarOpen
            Layout.preferredHeight: 28
            Layout.preferredWidth: 28
            radius: 8
            color: expandSidebarMouse.containsMouse ? theme.alpha(theme.fg, 0.07) : "transparent"

            Text {
                anchors.centerIn: parent
                text: "󰞔"
                color: expandSidebarMouse.containsMouse ? theme.fg : theme.muted
                font.family: theme.fontFamily
                font.pixelSize: Math.max(14, theme.fontSize + 2)
            }

            MouseArea {
                id: expandSidebarMouse
                anchors.fill: parent
                hoverEnabled: true
                cursorShape: Qt.PointingHandCursor
                onClicked: root.toggleSidebar()
            }
        }

        ChampoMascot {
            visible: !root.detached || !root.effectiveSidebarOpen
            implicitWidth: 30
            implicitHeight: 30
            state: client.state
            connected: client.connected
            listening: client.listening
            speaking: client.speaking
            voiceLevel: client.ttsLevel
            client: root.client
            theme: root.theme
        }

        Column {
            visible: !root.detached || !root.effectiveSidebarOpen
            spacing: 0

            Text {
                text: "Champo"
                color: theme.fg
                font.family: theme.fontFamily
                font.pixelSize: theme.fontSize
                font.weight: Font.DemiBold
            }

            Row {
                spacing: 4

                Rectangle {
                    width: 5
                    height: 5
                    radius: 3
                    anchors.verticalCenter: parent.verticalCenter
                    color: !client.connected
                        ? theme.critical
                        : (client.listening
                            ? theme.warning
                            : (client.busy || client.speaking ? theme.accent : "#68b684"))
                }

                Text {
                    text: root.displayStateLabel()
                    color: theme.muted
                    opacity: 0.78
                    font.family: theme.fontFamily
                    font.pixelSize: Math.max(9, theme.fontSize - 3)
                }
            }
        }

        // Subtle status indicator in detached mode when sidebar is open
        Row {
            visible: root.detached && root.effectiveSidebarOpen
            spacing: 6

            Rectangle {
                width: 6
                height: 6
                radius: 3
                anchors.verticalCenter: parent.verticalCenter
                color: !client.connected
                    ? theme.critical
                    : (client.listening
                        ? theme.warning
                        : (client.busy || client.speaking ? theme.accent : "#68b684"))
            }

            Text {
                text: root.displayStateLabel()
                color: theme.muted
                opacity: 0.78
                font.family: theme.fontFamily
                font.pixelSize: Math.max(10, theme.fontSize - 3)
                anchors.verticalCenter: parent.verticalCenter
            }
        }

        // Subtle active conversation title in detached mode once inside a chat
        Text {
            visible: root.detached && !root.isEmptyConversation && root.activeSessionTitle.length > 0
            Layout.fillWidth: true
            Layout.leftMargin: 8
            Layout.rightMargin: 8
            horizontalAlignment: Text.AlignHCenter
            elide: Text.ElideRight
            text: root.activeSessionTitle
            color: theme.muted
            opacity: 0.85
            font.family: theme.fontFamily
            font.pixelSize: Math.max(12, theme.fontSize - 2)
            font.weight: Font.Medium
        }

        Item {
            visible: !(root.detached && !root.isEmptyConversation && root.activeSessionTitle.length > 0)
            Layout.fillWidth: true
        }

        // 1. History ghost icon button (docked drawer only; detached uses left sidebar)
        Rectangle {
            visible: !root.detached
            Layout.preferredHeight: 28
            Layout.preferredWidth: 28
            radius: 8
            z: histMouse.containsMouse ? 20 : 1
            color: sessionHistory.open
                ? theme.alpha(theme.accent, 0.16)
                : (histMouse.containsMouse ? theme.alpha(theme.fg, 0.07) : "transparent")
            opacity: !client.connected ? 0.45 : 1.0

            Text {
                anchors.centerIn: parent
                text: "󰋚"
                color: sessionHistory.open ? theme.accent : (histMouse.containsMouse ? theme.fg : theme.muted)
                font.family: theme.fontFamily
                font.pixelSize: Math.max(14, theme.fontSize + 2)
            }

            Rectangle {
                visible: histMouse.containsMouse
                anchors.horizontalCenter: parent.horizontalCenter
                anchors.top: parent.bottom
                anchors.topMargin: 5
                z: 50
                height: 22
                width: histTip.implicitWidth + 12
                radius: 6
                color: theme.elevated
                border.width: 1
                border.color: theme.alpha(theme.fg, 0.1)

                Text {
                    id: histTip
                    anchors.centerIn: parent
                    text: "History"
                    color: theme.fg
                    font.family: theme.fontFamily
                    font.pixelSize: Math.max(10, theme.fontSize - 3)
                }
            }

            MouseArea {
                id: histMouse
                anchors.fill: parent
                hoverEnabled: true
                enabled: client.connected
                cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                onClicked: {
                    sessionHistory.open = !sessionHistory.open;
                    if (sessionHistory.open) {
                        root.settingsOpen = false;
                        client.fetchSessions(20);
                    }
                }
            }
        }

        // 2. Voice / TTS global toggle in top-right (live 3-bar speaking waveform; hover reveals Stop ■)
        Rectangle {
            id: headerVoiceBtn
            readonly property bool showStopOnHover: client.speaking && voiceMouse.containsMouse
            Layout.preferredHeight: 28
            Layout.preferredWidth: 28
            radius: 8
            z: voiceMouse.containsMouse ? 20 : 1
            color: headerVoiceBtn.showStopOnHover
                ? theme.alpha(theme.critical, 0.18)
                : (client.speaking
                    ? theme.alpha(theme.accent, 0.14)
                    : (voiceMouse.containsMouse ? theme.alpha(theme.fg, 0.07) : "transparent"))
            opacity: !client.connected ? 0.45 : 1.0

            // Live 3-bar audio-reactive speaking waveform (shown while speaking, hidden on hover)
            Row {
                anchors.centerIn: parent
                spacing: 2.5
                visible: client.speaking && !headerVoiceBtn.showStopOnHover

                Repeater {
                    model: [0.68, 1.0, 0.74]
                    delegate: Rectangle {
                        required property real modelData
                        required property int index
                        property real idlePulse: 0.35
                        readonly property real level: Math.max(idlePulse, Math.min(1.0, client.ttsLevel * 1.45 * modelData))

                        width: 2.5
                        height: Math.max(4, Math.round(4 + 10 * level))
                        radius: 1.5
                        color: theme.accent
                        anchors.verticalCenter: parent.verticalCenter
                        Behavior on height { NumberAnimation { duration: 75; easing.type: Easing.OutQuad } }

                        SequentialAnimation on idlePulse {
                            running: client.speaking && !headerVoiceBtn.showStopOnHover
                            loops: Animation.Infinite
                            PauseAnimation { duration: index * 110 }
                            NumberAnimation { to: 0.72 * modelData; duration: 240; easing.type: Easing.InOutSine }
                            NumberAnimation { to: 0.22; duration: 260; easing.type: Easing.InOutSine }
                        }
                    }
                }
            }

            // Speaker / muted icon (idle) or Stop ■ icon (hover while speaking)
            Text {
                anchors.centerIn: parent
                visible: !client.speaking || headerVoiceBtn.showStopOnHover
                text: headerVoiceBtn.showStopOnHover ? "■" : (client.ttsEnabled ? "󰕾" : "󰖁")
                color: headerVoiceBtn.showStopOnHover
                    ? theme.critical
                    : (voiceMouse.containsMouse ? theme.fg : (client.ttsEnabled ? theme.muted : theme.alpha(theme.muted, 0.5)))
                font.family: theme.fontFamily
                font.pixelSize: headerVoiceBtn.showStopOnHover
                    ? Math.max(10, theme.fontSize - 2)
                    : Math.max(14, theme.fontSize + 2)
            }

            Rectangle {
                visible: voiceMouse.containsMouse
                anchors.right: root.detached ? parent.right : undefined
                anchors.horizontalCenter: root.detached ? undefined : parent.horizontalCenter
                anchors.top: parent.bottom
                anchors.topMargin: 5
                z: 50
                height: 22
                width: voiceTip.implicitWidth + 12
                radius: 6
                color: theme.elevated
                border.width: 1
                border.color: theme.alpha(theme.fg, 0.1)

                Text {
                    id: voiceTip
                    anchors.centerIn: parent
                    text: client.speaking ? "Stop speaking" : (client.ttsEnabled ? "Mute voice" : "Unmute voice")
                    color: theme.fg
                    font.family: theme.fontFamily
                    font.pixelSize: Math.max(10, theme.fontSize - 3)
                }
            }

            MouseArea {
                id: voiceMouse
                anchors.fill: parent
                hoverEnabled: true
                enabled: client.connected
                cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                onClicked: {
                    if (client.speaking) client.stopTts();
                    else client.setVoice({ tts_enabled: !client.ttsEnabled });
                }
            }
        }

        // 3. Settings ghost icon button (docked drawer only; detached uses left sidebar)
        Rectangle {
            visible: !root.detached
            Layout.preferredHeight: 28
            Layout.preferredWidth: 28
            radius: 8
            z: settingsMouse.containsMouse ? 20 : 1
            color: root.settingsOpen
                ? theme.alpha(theme.accent, 0.16)
                : (settingsMouse.containsMouse ? theme.alpha(theme.fg, 0.07) : "transparent")
            opacity: !client.connected ? 0.45 : 1.0

            Text {
                anchors.centerIn: parent
                text: "󰒓"
                color: root.settingsOpen ? theme.accent : (settingsMouse.containsMouse ? theme.fg : theme.muted)
                font.family: theme.fontFamily
                font.pixelSize: Math.max(14, theme.fontSize + 2)
            }

            Rectangle {
                visible: settingsMouse.containsMouse
                anchors.right: root.canDetach ? undefined : parent.right
                anchors.horizontalCenter: root.canDetach ? parent.horizontalCenter : undefined
                anchors.top: parent.bottom
                anchors.topMargin: 5
                z: 50
                height: 22
                width: settingsTip.implicitWidth + 12
                radius: 6
                color: theme.elevated
                border.width: 1
                border.color: theme.alpha(theme.fg, 0.1)

                Text {
                    id: settingsTip
                    anchors.centerIn: parent
                    text: "Settings"
                    color: theme.fg
                    font.family: theme.fontFamily
                    font.pixelSize: Math.max(10, theme.fontSize - 3)
                }
            }

            MouseArea {
                id: settingsMouse
                anchors.fill: parent
                hoverEnabled: true
                enabled: client.connected
                cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                onClicked: {
                    root.settingsOpen = !root.settingsOpen;
                    if (root.settingsOpen) sessionHistory.open = false;
                }
            }
        }

        // 4. Detach to Hyprland window button (docked drawer ONLY — closing detached window already redocks)
        Rectangle {
            visible: root.canDetach && !root.detached
            Layout.preferredHeight: 28
            Layout.preferredWidth: 28
            radius: 8
            z: detachMouse.containsMouse ? 20 : 1
            color: detachMouse.containsMouse ? theme.alpha(theme.fg, 0.07) : "transparent"

            Text {
                anchors.centerIn: parent
                text: "󰏌"
                color: detachMouse.containsMouse ? theme.fg : theme.muted
                font.family: theme.fontFamily
                font.pixelSize: Math.max(14, theme.fontSize + 2)
            }

            Rectangle {
                visible: detachMouse.containsMouse
                anchors.right: parent.right
                anchors.top: parent.bottom
                anchors.topMargin: 5
                z: 50
                height: 22
                width: detachTip.implicitWidth + 12
                radius: 6
                color: theme.elevated
                border.width: 1
                border.color: theme.alpha(theme.fg, 0.1)

                Text {
                    id: detachTip
                    anchors.centerIn: parent
                    text: "Detach window"
                    color: theme.fg
                    font.family: theme.fontFamily
                    font.pixelSize: Math.max(10, theme.fontSize - 3)
                }
            }

            MouseArea {
                id: detachMouse
                anchors.fill: parent
                hoverEnabled: true
                cursorShape: Qt.PointingHandCursor
                onClicked: root.detachToggled()
            }
        }
    }

    // Quiet hairline divider below header (docked drawer only)
    Rectangle {
        visible: !root.detached
        Layout.fillWidth: true
        Layout.preferredHeight: 1
        color: theme.alpha(theme.fg, 0.07)
    }

    // Modern segmented Settings panel (inline in docked drawer; detached uses centered modal overlay)
    Rectangle {
        visible: !root.detached && root.settingsOpen
        Layout.fillWidth: true
        implicitHeight: visible ? settingsCol.implicitHeight + 20 : 0
        radius: 10
        color: theme.surface
        border.width: 1
        border.color: theme.alpha(theme.fg, 0.08)

        ColumnLayout {
            id: settingsCol
            anchors.fill: parent
            anchors.margins: 10
            spacing: 10

            // Sleek borderless segmented control: Usage & Quotas | Voice & Shortcuts
            Rectangle {
                Layout.fillWidth: true
                Layout.preferredHeight: 30
                radius: 8
                color: theme.alpha(theme.bg, 0.45)

                RowLayout {
                    anchors.fill: parent
                    anchors.margins: 3
                    spacing: 3

                    Rectangle {
                        Layout.fillWidth: true
                        Layout.fillHeight: true
                        radius: 6
                        color: root.settingsTab === 0 ? theme.elevated : "transparent"

                        Row {
                            anchors.centerIn: parent
                            spacing: 5

                            Text {
                                text: "󰄪"
                                color: root.settingsTab === 0 ? theme.accent : theme.muted
                                font.family: theme.fontFamily
                                font.pixelSize: Math.max(11, theme.fontSize - 1)
                                anchors.verticalCenter: parent.verticalCenter
                            }

                            Text {
                                text: "Quotas & Usage"
                                color: root.settingsTab === 0 ? theme.fg : theme.muted
                                font.family: theme.fontFamily
                                font.pixelSize: Math.max(10, theme.fontSize - 2)
                                font.weight: root.settingsTab === 0 ? Font.DemiBold : Font.Normal
                                anchors.verticalCenter: parent.verticalCenter
                            }
                        }

                        MouseArea {
                            anchors.fill: parent
                            cursorShape: Qt.PointingHandCursor
                            onClicked: root.settingsTab = 0
                        }
                    }

                    Rectangle {
                        Layout.fillWidth: true
                        Layout.fillHeight: true
                        radius: 6
                        color: root.settingsTab === 1 ? theme.elevated : "transparent"

                        Row {
                            anchors.centerIn: parent
                            spacing: 5

                            Text {
                                text: "󰍬"
                                color: root.settingsTab === 1 ? theme.accent : theme.muted
                                font.family: theme.fontFamily
                                font.pixelSize: Math.max(11, theme.fontSize - 1)
                                anchors.verticalCenter: parent.verticalCenter
                            }

                            Text {
                                text: "Voice & Keys"
                                color: root.settingsTab === 1 ? theme.fg : theme.muted
                                font.family: theme.fontFamily
                                font.pixelSize: Math.max(10, theme.fontSize - 2)
                                font.weight: root.settingsTab === 1 ? Font.DemiBold : Font.Normal
                                anchors.verticalCenter: parent.verticalCenter
                            }
                        }

                        MouseArea {
                            anchors.fill: parent
                            cursorShape: Qt.PointingHandCursor
                            onClicked: root.settingsTab = 1
                        }
                    }
                }
            }

            // Tab 0: Live & Estimated Provider Quotas + Reset Timers
            UsageStrip {
                visible: root.settingsTab === 0
                Layout.fillWidth: true
                embedded: true
                expanded: true
                client: root.client
                theme: root.theme
            }

            // Tab 1: Voice Wake-Word Enrollment + Keycap Shortcuts
            ColumnLayout {
                visible: root.settingsTab === 1
                Layout.fillWidth: true
                spacing: 10

                VoiceEnrollCard {
                    id: voiceEnrollCard
                    Layout.fillWidth: true
                    embedded: true
                    open: root.settingsOpen && root.settingsTab === 1
                    client: root.client
                    theme: root.theme
                }

                // Hairline divider
                Rectangle {
                    Layout.fillWidth: true
                    Layout.preferredHeight: 1
                    color: theme.alpha(theme.fg, 0.07)
                }

                // Clean keycap shortcut chips
                Flow {
                    Layout.fillWidth: true
                    spacing: 8

                    Repeater {
                        model: [
                            { key: "Super+Enter", label: "Toggle / Focus" },
                            { key: "Super+Space", label: "Voice / Stop" },
                            { key: "/commands",   label: "Slash menu" },
                            { key: "Esc",         label: "Cancel" }
                        ]

                        delegate: Row {
                            required property var modelData
                            spacing: 4

                            Rectangle {
                                height: 18
                                implicitWidth: keyTxt.implicitWidth + 10
                                radius: 4
                                color: theme.alpha(theme.bg, 0.55)
                                anchors.verticalCenter: parent.verticalCenter

                                Text {
                                    id: keyTxt
                                    anchors.centerIn: parent
                                    text: modelData.key
                                    color: theme.fg
                                    font.family: theme.monoFontFamily || "JetBrains Mono"
                                    font.pixelSize: Math.max(9, theme.fontSize - 4)
                                }
                            }

                            Text {
                                text: modelData.label
                                color: theme.muted
                                font.family: theme.fontFamily
                                font.pixelSize: Math.max(9, theme.fontSize - 3)
                                anchors.verticalCenter: parent.verticalCenter
                            }
                        }
                    }
                }
            }
        }
    }

    SessionHistoryPanel {
        id: sessionHistory
        visible: !root.detached && open
        Layout.fillWidth: true
        client: root.client
        theme: root.theme
    }

    ContextTransferBanner {
        Layout.fillWidth: true
        Layout.maximumWidth: root.detached ? 720 : 100000
        Layout.alignment: Qt.AlignHCenter
        client: root.client
        theme: root.theme
    }

    Tier2ConfirmCard {
        Layout.fillWidth: true
        Layout.maximumWidth: root.detached ? 720 : 100000
        Layout.alignment: Qt.AlignHCenter
        client: root.client
        theme: root.theme
    }

    // Claude-style top spacer & centered hero greeting when conversation is empty
    Item {
        visible: root.isEmptyConversation
        Layout.fillHeight: true
        Layout.preferredHeight: 1
    }

    ColumnLayout {
        id: heroEmptyBlock
        visible: root.isEmptyConversation
        Layout.fillWidth: true
        Layout.maximumWidth: root.detached ? 720 : 100000
        Layout.alignment: Qt.AlignHCenter
        Layout.bottomMargin: root.detached ? 14 : 8
        spacing: 12

        ChampoMascot {
            Layout.alignment: Qt.AlignHCenter
            implicitWidth: root.detached ? 82 : 68
            implicitHeight: root.detached ? 82 : 68
            state: client.state
            connected: client.connected
            listening: client.listening
            speaking: client.speaking
            voiceLevel: client.ttsLevel
            client: root.client
            heroGlow: true
            theme: root.theme
            onPetted: function(kind) {
                root.heroPetReaction = (kind === "purr") ? "purrrr… 🐾" : "Meow~ 🐾";
                heroPetTimer.restart();
            }
        }

        ColumnLayout {
            Layout.fillWidth: true
            spacing: 4

            Text {
                Layout.alignment: Qt.AlignHCenter
                text: root.heroPetReaction.length > 0 ? root.heroPetReaction : root.timeGreeting()
                color: root.heroPetReaction.length > 0 ? theme.accent : theme.fg
                font.family: theme.fontFamily
                font.pixelSize: root.detached ? (theme.fontSize + 9) : (theme.fontSize + 5)
                font.weight: Font.Medium
            }

            Text {
                Layout.fillWidth: true
                horizontalAlignment: Text.AlignHCenter
                wrapMode: Text.WordWrap
                color: theme.muted
                opacity: 0.78
                font.family: theme.fontFamily
                font.pixelSize: Math.max(11, theme.fontSize - 2)
                text: !client.connected
                    ? "Daemon offline. Start champo.service to connect."
                    : (!client.activeProviderHasKey
                        ? (client.activeProvider === "ollama"
                            ? "Ollama isn't running locally (127.0.0.1:11434). Start ollama to use local fallback."
                            : ("No API key configured for " + client.activeProvider + "."))
                        : "Say \"Hey Champo\" or press Super+Space to speak.")
            }
        }

        // In docked mode, keep quick-action chips cleanly tucked under the hero while the composer stays pinned at the bottom
        QuickActionChips {
            visible: !root.detached && client.connected && client.activeProviderHasKey
            Layout.alignment: Qt.AlignHCenter
            Layout.topMargin: 6
            client: root.client
            theme: root.theme
        }
    }

    // In docked mode, push the composer cleanly to the bottom of the drawer
    Item {
        visible: root.isEmptyConversation && !root.detached
        Layout.fillHeight: true
        Layout.preferredHeight: 1.15
    }

    ChatMessageList {
        visible: !root.isEmptyConversation
        Layout.fillWidth: true
        Layout.fillHeight: true
        client: root.client
        theme: root.theme
        centeredLayout: root.detached
        onInspectPastedRequested: function(att) { pastedModal.openPasted(-1, att, false); }
        onInspectImageRequested: function(att) { pastedModal.openImage(att); }
    }

    // Compact auto-dismissing error or toast banner (click ✕ to dismiss immediately)
    Rectangle {
        id: statusBanner
        readonly property string bannerText: client.lastError.length > 0 ? client.lastError : client.lastToast
        readonly property bool isError: client.lastError.length > 0
        visible: bannerText.length > 0
        Layout.fillWidth: true
        Layout.maximumWidth: root.detached ? 720 : 100000
        Layout.alignment: Qt.AlignHCenter
        implicitHeight: bannerRow.implicitHeight + 10
        radius: 8
        color: isError ? theme.alpha(theme.critical, 0.14) : theme.alpha(theme.accent, 0.12)
        border.width: 1
        border.color: isError ? theme.alpha(theme.critical, 0.35) : theme.alpha(theme.accent, 0.25)

        RowLayout {
            id: bannerRow
            anchors.fill: parent
            anchors.leftMargin: 10
            anchors.rightMargin: 10
            anchors.topMargin: 5
            anchors.bottomMargin: 5
            spacing: 8

            Text {
                id: bannerLabel
                Layout.fillWidth: true
                wrapMode: Text.WordWrap
                maximumLineCount: 2
                elide: Text.ElideRight
                color: theme.fg
                font.family: theme.fontFamily
                font.pixelSize: Math.max(10, theme.fontSize - 2)
                text: statusBanner.bannerText
            }

            Text {
                text: "✕"
                color: theme.muted
                font.family: theme.fontFamily
                font.pixelSize: Math.max(10, theme.fontSize - 2)
                MouseArea {
                    anchors.fill: parent
                    anchors.margins: -4
                    cursorShape: Qt.PointingHandCursor
                    onClicked: {
                        client.lastError = "";
                        client.lastToast = "";
                    }
                }
            }
        }
    }

    // Interactive keyboard-navigable /model picker
    Rectangle {
        id: modelPickerPalette
        visible: root.modelPickerOpen
        Layout.fillWidth: true
        Layout.maximumWidth: root.detached ? 720 : 100000
        Layout.alignment: Qt.AlignHCenter
        implicitHeight: visible ? Math.min(240, Math.max(64, modelPickerList.contentHeight + 34)) : 0
        radius: 10
        color: theme.surface
        border.width: 1
        border.color: theme.alpha(theme.fg, 0.1)
        clip: true

        ColumnLayout {
            anchors.fill: parent
            anchors.margins: 6
            spacing: 4

            RowLayout {
                Layout.fillWidth: true
                Layout.leftMargin: 4
                Layout.rightMargin: 4

                Text {
                    text: "Select model (↑↓ navigate · Enter select · Esc cancel · type to filter)"
                    color: theme.muted
                    font.family: theme.fontFamily
                    font.pixelSize: Math.max(9, theme.fontSize - 3)
                    elide: Text.ElideRight
                    Layout.fillWidth: true
                }
            }

            ListView {
                id: modelPickerList
                Layout.fillWidth: true
                Layout.fillHeight: true
                clip: true
                spacing: 2
                model: root.flatModelList
                boundsBehavior: Flickable.StopAtBounds

                delegate: Rectangle {
                    required property var modelData
                    required property int index
                    readonly property bool selected: index === root.modelPickerIdx

                    width: modelPickerList.width
                    height: 30
                    radius: 6
                    color: selected ? theme.alpha(theme.elevated, 0.96) : "transparent"

                    RowLayout {
                        anchors.fill: parent
                        anchors.leftMargin: 8
                        anchors.rightMargin: 8
                        spacing: 7

                        Rectangle {
                            width: 6
                            height: 6
                            radius: 3
                            color: modelData.hasKey ? "#68b684" : theme.warning
                        }

                        Text {
                            text: modelData.providerLabel
                            color: selected ? theme.accent : theme.muted
                            font.family: theme.fontFamily
                            font.pixelSize: Math.max(10, theme.fontSize - 2)
                            font.weight: Font.DemiBold
                        }

                        Text {
                            Layout.fillWidth: true
                            elide: Text.ElideRight
                            text: modelData.modelId
                            color: selected ? theme.fg : theme.alpha(theme.fg, 0.85)
                            font.family: theme.fontFamily
                            font.pixelSize: Math.max(11, theme.fontSize - 1)
                        }

                        Text {
                            visible: modelData.isCurrent
                            text: "active"
                            color: theme.accent
                            font.family: theme.fontFamily
                            font.pixelSize: Math.max(9, theme.fontSize - 3)
                            font.weight: Font.DemiBold
                        }
                    }

                    MouseArea {
                        anchors.fill: parent
                        hoverEnabled: true
                        cursorShape: Qt.PointingHandCursor
                        onEntered: root.modelPickerIdx = index
                        onClicked: {
                            root.modelPickerIdx = index;
                            root.commitModelPickerSelection();
                        }
                    }
                }
            }
        }
    }

    // Slash-command autocomplete palette (pops above composer when typing '/')
    Rectangle {
        id: slashPalette
        visible: root.slashMenuActive && root.filteredSlashCommands.length > 0
        Layout.fillWidth: true
        Layout.maximumWidth: root.detached ? 720 : 100000
        Layout.alignment: Qt.AlignHCenter
        implicitHeight: visible ? Math.min(220, slashCol.implicitHeight + 10) : 0
        radius: 10
        color: theme.surface
        border.width: 1
        border.color: theme.alpha(theme.fg, 0.1)
        clip: true

        Flickable {
            anchors.fill: parent
            anchors.margins: 5
            contentWidth: width
            contentHeight: slashCol.implicitHeight
            clip: true

            Column {
                id: slashCol
                width: parent.width
                spacing: 2

                Repeater {
                    model: root.filteredSlashCommands

                    delegate: Rectangle {
                        required property var modelData
                        required property int index
                        readonly property bool selected: index === root.slashSelectedIdx

                        width: slashCol.width
                        height: 30
                        radius: 6
                        color: selected ? theme.alpha(theme.elevated, 0.96) : "transparent"

                        RowLayout {
                            anchors.fill: parent
                            anchors.leftMargin: 8
                            anchors.rightMargin: 8
                            spacing: 8

                            Text {
                                text: modelData.cmd + (modelData.args ? (" " + modelData.args) : "")
                                color: selected ? theme.accent : theme.fg
                                font.family: theme.fontFamily
                                font.pixelSize: Math.max(11, theme.fontSize - 1)
                                font.weight: Font.DemiBold
                            }

                            Text {
                                Layout.fillWidth: true
                                elide: Text.ElideRight
                                text: modelData.desc
                                color: theme.muted
                                font.family: theme.fontFamily
                                font.pixelSize: Math.max(10, theme.fontSize - 2)
                            }
                        }

                        MouseArea {
                            anchors.fill: parent
                            hoverEnabled: true
                            cursorShape: Qt.PointingHandCursor
                            onEntered: root.slashSelectedIdx = index
                            onClicked: {
                                if (modelData.args && modelData.cmd === "/route") {
                                    promptInput.text = modelData.cmd + " ";
                                    promptInput.cursorPosition = promptInput.text.length;
                                } else {
                                    promptInput.text = "";
                                    root.slashSelectedIdx = 0;
                                    root.executeSlashCommand(modelData.cmd);
                                }
                                promptInput.forceActiveFocus();
                            }
                        }
                    }
                }
            }
        }
    }

    // Soft-modern elevated tonal composer card (Claude-style: faint hairline, ghost controls, solid send)
    Rectangle {
        id: composerCard
        Layout.fillWidth: true
        Layout.maximumWidth: root.detached ? 720 : 100000
        Layout.alignment: Qt.AlignHCenter
        Layout.preferredHeight: composerCol.implicitHeight + (root.detached ? 22 : 16)
        radius: 10
        color: theme.surface
        border.width: 1
        border.color: client.listening
            ? theme.alpha(theme.accent, 0.7)
            : (promptInput.activeFocus ? theme.alpha(theme.fg, 0.16) : theme.alpha(theme.fg, 0.07))

        Behavior on border.color { ColorAnimation { duration: 120 } }

        ColumnLayout {
            id: composerCol
            anchors.fill: parent
            anchors.leftMargin: root.detached ? 14 : 12
            anchors.rightMargin: root.detached ? 14 : 10
            anchors.topMargin: root.detached ? 10 : 9
            anchors.bottomMargin: root.detached ? 10 : 7
            spacing: root.detached ? 9 : 7

            // Working folder context bar (quiet ghost chip; tinted only when a folder is active)
            RowLayout {
                Layout.fillWidth: true
                spacing: 6

                Rectangle {
                    Layout.preferredHeight: root.detached ? 24 : 22
                    implicitWidth: Math.min(340, folderRow.implicitWidth + 14)
                    radius: 6
                    color: root.activeWorkingDir.length > 0
                        ? theme.alpha(theme.accent, 0.13)
                        : (folderBtnMouse.containsMouse ? theme.alpha(theme.fg, 0.06) : "transparent")

                    RowLayout {
                        id: folderRow
                        anchors.fill: parent
                        anchors.leftMargin: 7
                        anchors.rightMargin: 7
                        spacing: 5

                        Text {
                            text: "󰉋"
                            color: root.activeWorkingDir.length > 0 ? theme.accent : theme.muted
                            opacity: root.activeWorkingDir.length > 0 ? 1.0 : 0.72
                            font.family: theme.fontFamily
                            font.pixelSize: Math.max(11, theme.fontSize - 2)
                        }

                        Text {
                            text: root.activeWorkingDir.length > 0
                                ? root.activeWorkingDirLabel
                                : "Set working folder"
                            color: root.activeWorkingDir.length > 0 ? theme.fg : theme.muted
                            opacity: root.activeWorkingDir.length > 0 ? 1.0 : 0.72
                            font.family: theme.fontFamily
                            font.pixelSize: Math.max(10, theme.fontSize - 3)
                            font.weight: root.activeWorkingDir.length > 0 ? Font.Medium : Font.Normal
                            elide: Text.ElideMiddle
                            Layout.maximumWidth: 260
                        }
                    }

                    MouseArea {
                        id: folderBtnMouse
                        anchors.fill: parent
                        hoverEnabled: true
                        cursorShape: Qt.PointingHandCursor
                        onClicked: root.openFolderPicker()
                    }
                }

                Rectangle {
                    visible: root.activeWorkingDir.length > 0
                    Layout.preferredWidth: 20
                    Layout.preferredHeight: 20
                    radius: 6
                    color: clearDirMouse.containsMouse ? theme.alpha(theme.fg, 0.08) : "transparent"

                    Text {
                        anchors.centerIn: parent
                        text: "✕"
                        color: clearDirMouse.containsMouse ? theme.fg : theme.muted
                        font.family: theme.fontFamily
                        font.pixelSize: Math.max(9, theme.fontSize - 5)
                    }

                    MouseArea {
                        id: clearDirMouse
                        anchors.fill: parent
                        hoverEnabled: true
                        cursorShape: Qt.PointingHandCursor
                        onClicked: root.activeWorkingDir = ""
                    }
                }

                Item { Layout.fillWidth: true }
            }

            // Claude-style pasted long-context chips + 1-image thumbnail card
            AttachmentStrip {
                id: composerAttachments
                Layout.fillWidth: true
                theme: root.theme
                attachments: root.pendingAttachments
                editable: true
                onRemoveRequested: function(idx) { root.removeAttachment(idx); }
                onInspectPastedRequested: function(idx, att) { pastedModal.openPasted(idx, att, true); }
                onInspectImageRequested: function(att) { pastedModal.openImage(att); }
            }

            // Subtle notice when an image is attached while pinned to a non-vision provider
            Row {
                visible: root.hasImageAttachment && client.activeProvider !== "gemini"
                spacing: 5

                Text {
                    text: "󰋩"
                    color: theme.accent
                    font.family: theme.fontFamily
                    font.pixelSize: Math.max(10, theme.fontSize - 3)
                }

                Text {
                    text: "Vision active — this turn will auto-route to Gemini"
                    color: theme.muted
                    font.family: theme.fontFamily
                    font.pixelSize: Math.max(10, theme.fontSize - 3)
                }
            }

            // Multi-line scrollable text input
            Item {
                Layout.fillWidth: true
                Layout.preferredHeight: Math.min(112, Math.max(26, promptInput.implicitHeight + 4))
                clip: true

                Text {
                    anchors.left: parent.left
                    anchors.top: parent.top
                    anchors.topMargin: 2
                    visible: promptInput.text.length === 0
                    text: root.modelPickerOpen
                        ? "Filter models…"
                        : (!client.connected ? "Waiting for champo-daemon…"
                            : (client.listening ? "Listening… speak, then click the mic to finish"
                                : (client.stateReason === "transcribing" && client.busy ? "Transcribing…" : "Ask Champo…")))
                    color: theme.muted
                    opacity: 0.68
                    font.family: theme.fontFamily
                    font.pixelSize: theme.fontSize
                }

                Flickable {
                    id: inputFlick
                    anchors.fill: parent
                    contentWidth: width
                    contentHeight: promptInput.implicitHeight + 4
                    flickableDirection: Flickable.VerticalFlick
                    boundsBehavior: Flickable.StopAtBounds
                    clip: true

                    TextEdit {
                        id: promptInput
                        width: inputFlick.width
                        wrapMode: TextEdit.Wrap
                        color: theme.fg
                        selectionColor: theme.accent
                        selectedTextColor: theme.bg
                        font.family: theme.fontFamily
                        font.pixelSize: theme.fontSize
                        enabled: client.connected && !(root.detached && root.settingsOpen) && !pastedModal.open
                        topPadding: 2
                        bottomPadding: 2

                        onCursorRectangleChanged: {
                            if (cursorRectangle.y < inputFlick.contentY) {
                                inputFlick.contentY = cursorRectangle.y;
                            } else if (cursorRectangle.y + cursorRectangle.height > inputFlick.contentY + inputFlick.height) {
                                inputFlick.contentY = cursorRectangle.y + cursorRectangle.height - inputFlick.height;
                            }
                        }

                        onTextChanged: {
                            if (root.slashSelectedIdx >= root.filteredSlashCommands.length) {
                                root.slashSelectedIdx = 0;
                            }
                            if (root.modelPickerOpen && root.modelPickerIdx >= root.flatModelList.length) {
                                root.modelPickerIdx = 0;
                            }
                        }

                        Keys.onPressed: function(event) {
                            if (event.matches(StandardKey.Paste) && !root.modelPickerOpen) {
                                event.accepted = true;
                                root.handleClipboardPaste();
                                return;
                            }
                            if (root.modelPickerOpen) {
                                if (event.key === Qt.Key_Down) {
                                    event.accepted = true;
                                    if (root.flatModelList.length > 0) {
                                        root.modelPickerIdx = (root.modelPickerIdx + 1) % root.flatModelList.length;
                                        modelPickerList.positionViewAtIndex(root.modelPickerIdx, ListView.Contain);
                                    }
                                    return;
                                } else if (event.key === Qt.Key_Up) {
                                    event.accepted = true;
                                    if (root.flatModelList.length > 0) {
                                        root.modelPickerIdx = (root.modelPickerIdx - 1 + root.flatModelList.length) % root.flatModelList.length;
                                        modelPickerList.positionViewAtIndex(root.modelPickerIdx, ListView.Contain);
                                    }
                                    return;
                                } else if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter) {
                                    event.accepted = true;
                                    root.commitModelPickerSelection();
                                    return;
                                } else if (event.key === Qt.Key_Escape) {
                                    event.accepted = true;
                                    root.modelPickerOpen = false;
                                    promptInput.text = "";
                                    return;
                                }
                                return;
                            }
                            if (root.slashMenuActive && root.filteredSlashCommands.length > 0) {
                                if (event.key === Qt.Key_Down) {
                                    event.accepted = true;
                                    root.slashSelectedIdx = (root.slashSelectedIdx + 1) % root.filteredSlashCommands.length;
                                    return;
                                } else if (event.key === Qt.Key_Up) {
                                    event.accepted = true;
                                    root.slashSelectedIdx = (root.slashSelectedIdx - 1 + root.filteredSlashCommands.length) % root.filteredSlashCommands.length;
                                    return;
                                } else if (event.key === Qt.Key_Tab) {
                                    event.accepted = true;
                                    var item = root.filteredSlashCommands[Math.min(root.slashSelectedIdx, root.filteredSlashCommands.length - 1)];
                                    if (item) {
                                        promptInput.text = item.cmd + (item.args ? " " : "");
                                        promptInput.cursorPosition = promptInput.text.length;
                                    }
                                    return;
                                } else if (event.key === Qt.Key_Escape) {
                                    event.accepted = true;
                                    promptInput.text = "";
                                    root.slashSelectedIdx = 0;
                                    return;
                                }
                            }
                            if ((event.key === Qt.Key_Return || event.key === Qt.Key_Enter)
                                    && !(event.modifiers & Qt.ShiftModifier)) {
                                event.accepted = true;
                                root.submitPrompt();
                            } else if (event.key === Qt.Key_Escape) {
                                event.accepted = true;
                                root.handleEscapeKey();
                            } else if (!client.listening && event.text && event.text.length > 0) {
                                root.dictatedInput = false;
                            }
                        }
                    }
                }
            }

            // Bottom toolbar inside composer card (borderless ghost controls + clean solid send)
            RowLayout {
                Layout.fillWidth: true
                spacing: 4

                // Attach image (+) ghost button
                Rectangle {
                    id: attachImgBtn
                    Layout.preferredWidth: 28
                    Layout.preferredHeight: 28
                    radius: 8
                    color: root.hasImageAttachment
                        ? theme.alpha(theme.accent, 0.14)
                        : (attachImgMouse.containsMouse ? theme.alpha(theme.fg, 0.07) : "transparent")
                    opacity: (!client.connected || client.busy) ? 0.45 : (root.hasImageAttachment ? 0.7 : 1.0)

                    Text {
                        anchors.centerIn: parent
                        text: root.hasImageAttachment ? "󰋩" : "+"
                        color: root.hasImageAttachment
                            ? theme.accent
                            : (attachImgMouse.containsMouse ? theme.fg : theme.muted)
                        font.family: theme.fontFamily
                        font.pixelSize: root.hasImageAttachment ? Math.max(12, theme.fontSize) : (theme.fontSize + 3)
                    }

                    MouseArea {
                        id: attachImgMouse
                        anchors.fill: parent
                        hoverEnabled: true
                        enabled: client.connected && !client.busy
                        cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                        onClicked: root.openImagePicker()
                    }
                }

                // Compact borderless Model selector chip
                Rectangle {
                    id: modelChip
                    readonly property var provObj: root._activeProviderObj()
                    readonly property bool hasKey: Boolean(provObj && provObj.has_key)

                    Layout.preferredHeight: 28
                    Layout.preferredWidth: Math.min(210, modelChipRow.implicitWidth + 16)
                    Layout.maximumWidth: 210
                    radius: 8
                    color: root.modelPickerOpen
                        ? theme.alpha(theme.accent, 0.15)
                        : (modelChipMouse.containsMouse ? theme.alpha(theme.fg, 0.07) : "transparent")
                    opacity: client.busy ? 0.5 : 1.0

                    RowLayout {
                        id: modelChipRow
                        anchors.fill: parent
                        anchors.leftMargin: 8
                        anchors.rightMargin: 8
                        spacing: 5

                        Rectangle {
                            width: 6
                            height: 6
                            radius: 3
                            color: modelChip.hasKey ? "#68b684" : theme.warning
                        }

                        Text {
                            Layout.fillWidth: true
                            text: root._shortModelName(client.activeModel)
                            color: theme.fg
                            elide: Text.ElideRight
                            font.family: theme.fontFamily
                            font.pixelSize: Math.max(10, theme.fontSize - 2)
                            font.weight: Font.Medium
                        }

                        Text {
                            text: root.modelPickerOpen ? "▴" : "▾"
                            color: theme.muted
                            font.family: theme.fontFamily
                            font.pixelSize: Math.max(9, theme.fontSize - 3)
                        }
                    }

                    MouseArea {
                        id: modelChipMouse
                        anchors.fill: parent
                        hoverEnabled: true
                        enabled: client.connected && !client.busy
                        cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                        onClicked: {
                            if (root.modelPickerOpen) {
                                root.modelPickerOpen = false;
                                promptInput.text = "";
                                promptInput.forceActiveFocus();
                            } else {
                                root.openModelPicker();
                            }
                        }
                    }
                }

                // Borderless Auto / Manual routing toggle chip
                Rectangle {
                    id: routeChip
                    readonly property bool isAuto: client.routingMode === "auto"
                    Layout.preferredHeight: 28
                    implicitWidth: routeChipRow.implicitWidth + 16
                    radius: 8
                    color: routeChip.isAuto
                        ? theme.alpha(theme.accent, 0.13)
                        : (routeChipMouse.containsMouse ? theme.alpha(theme.fg, 0.07) : "transparent")
                    opacity: client.busy ? 0.5 : 1.0

                    Row {
                        id: routeChipRow
                        anchors.centerIn: parent
                        spacing: 4

                        Text {
                            text: routeChip.isAuto ? "󰁨" : "󰒔"
                            color: routeChip.isAuto ? theme.accent : theme.muted
                            font.family: theme.fontFamily
                            font.pixelSize: Math.max(10, theme.fontSize - 2)
                            anchors.verticalCenter: parent.verticalCenter
                        }

                        Text {
                            text: routeChip.isAuto ? "Auto" : "Manual"
                            color: routeChip.isAuto ? theme.fg : theme.muted
                            font.family: theme.fontFamily
                            font.pixelSize: Math.max(10, theme.fontSize - 2)
                            font.weight: Font.Medium
                            anchors.verticalCenter: parent.verticalCenter
                        }
                    }

                    MouseArea {
                        id: routeChipMouse
                        anchors.fill: parent
                        hoverEnabled: true
                        enabled: client.connected && !client.busy
                        cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                        onClicked: client.setProvider({ routing_mode: routeChip.isAuto ? "manual" : "auto" })
                    }
                }

                // Optional borderless Thinking-level chip
                Rectangle {
                    id: thinkChip
                    readonly property var modelObj: root._activeModelObj()
                    readonly property bool supported: Boolean(
                        modelObj
                        && Array.isArray(modelObj.supported_thinking_levels)
                        && modelObj.supported_thinking_levels.length > 0
                    )

                    visible: supported
                    Layout.preferredHeight: 28
                    implicitWidth: thinkLbl.implicitWidth + 16
                    radius: 8
                    color: client.thinkingLevel !== null
                        ? theme.alpha(theme.accent, 0.13)
                        : (thinkChipMouse.containsMouse ? theme.alpha(theme.fg, 0.07) : "transparent")
                    opacity: client.busy ? 0.5 : 1.0

                    Text {
                        id: thinkLbl
                        anchors.centerIn: parent
                        text: client.thinkingLevel !== null ? ("Think: " + client.thinkingLevel) : "Think"
                        color: client.thinkingLevel !== null ? theme.fg : theme.muted
                        font.family: theme.fontFamily
                        font.pixelSize: Math.max(10, theme.fontSize - 2)
                    }

                    MouseArea {
                        id: thinkChipMouse
                        anchors.fill: parent
                        hoverEnabled: true
                        enabled: client.connected && !client.busy
                        cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                        onClicked: root._cycleThinkingLevel()
                    }
                }

                Item { Layout.fillWidth: true }

                // Push-to-talk Mic ghost button (expands to tonal "● Listening…" pill while recording)
                Rectangle {
                    id: micBtn
                    Layout.preferredHeight: 28
                    Layout.preferredWidth: client.listening ? (listeningRow.implicitWidth + 18) : 28
                    radius: 8
                    color: client.listening
                        ? theme.alpha(theme.accent, 0.16)
                        : (micMouse.containsMouse ? theme.alpha(theme.fg, 0.07) : "transparent")
                    opacity: (!client.connected || (client.busy && !client.listening)) ? 0.45 : 1.0
                    Behavior on Layout.preferredWidth { NumberAnimation { duration: 160; easing.type: Easing.OutCubic } }

                    Text {
                        visible: !client.listening
                        anchors.centerIn: parent
                        text: "󰍬"
                        color: micMouse.containsMouse ? theme.fg : theme.muted
                        font.family: theme.fontFamily
                        font.pixelSize: Math.max(13, theme.fontSize + 1)
                    }

                    Row {
                        id: listeningRow
                        visible: client.listening
                        anchors.centerIn: parent
                        spacing: 6

                        Rectangle {
                            id: recDot
                            width: 7
                            height: 7
                            radius: 4
                            color: theme.accent
                            anchors.verticalCenter: parent.verticalCenter

                            SequentialAnimation on opacity {
                                running: client.listening
                                loops: Animation.Infinite
                                NumberAnimation { to: 0.3; duration: 480; easing.type: Easing.InOutSine }
                                NumberAnimation { to: 1.0; duration: 480; easing.type: Easing.InOutSine }
                            }
                        }

                        Text {
                            text: "Listening…"
                            color: theme.fg
                            font.family: theme.fontFamily
                            font.pixelSize: Math.max(10, theme.fontSize - 2)
                            font.weight: Font.Medium
                            anchors.verticalCenter: parent.verticalCenter
                        }
                    }

                    MouseArea {
                        id: micMouse
                        anchors.fill: parent
                        hoverEnabled: true
                        enabled: client.connected && (!client.busy || client.listening)
                        cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                        // Drawer/window mic = dictation: transcript fills the box, you press Enter to send.
                        onClicked: client.togglePtt(null, false)
                    }
                }

                // Clean rounded-square Send (↑) / Speaking Waveform / Stop (■) button
                Rectangle {
                    id: sendBtn
                    readonly property bool isSpeakingOnly: !client.busy && client.speaking
                    readonly property bool showSpeakingWave: isSpeakingOnly && !sendMouse.containsMouse
                    readonly property bool showStop: client.busy || (isSpeakingOnly && sendMouse.containsMouse)
                    readonly property bool canSend: (promptInput.text.trim().length > 0 || root.pendingAttachments.length > 0) && client.connected
                    Layout.preferredWidth: 28
                    Layout.preferredHeight: 28
                    radius: 8
                    color: sendBtn.showStop
                        ? theme.alpha(theme.critical, 0.88)
                        : (sendBtn.showSpeakingWave
                            ? theme.alpha(theme.accent, 0.16)
                            : (sendBtn.canSend
                                ? theme.accent
                                : theme.alpha(theme.fg, 0.08)))

                    Row {
                        anchors.centerIn: parent
                        spacing: 2.5
                        visible: sendBtn.showSpeakingWave

                        Repeater {
                            model: [0.68, 1.0, 0.74]
                            delegate: Rectangle {
                                required property real modelData
                                required property int index
                                property real idlePulse: 0.35
                                readonly property real level: Math.max(idlePulse, Math.min(1.0, client.ttsLevel * 1.45 * modelData))

                                width: 2.5
                                height: Math.max(4, Math.round(4 + 10 * level))
                                radius: 1.5
                                color: theme.accent
                                anchors.verticalCenter: parent.verticalCenter
                                Behavior on height { NumberAnimation { duration: 75; easing.type: Easing.OutQuad } }

                                SequentialAnimation on idlePulse {
                                    running: sendBtn.showSpeakingWave
                                    loops: Animation.Infinite
                                    PauseAnimation { duration: index * 110 }
                                    NumberAnimation { to: 0.72 * modelData; duration: 240; easing.type: Easing.InOutSine }
                                    NumberAnimation { to: 0.22; duration: 260; easing.type: Easing.InOutSine }
                                }
                            }
                        }
                    }

                    Text {
                        anchors.centerIn: parent
                        visible: !sendBtn.showSpeakingWave
                        text: sendBtn.showStop ? "■" : "󰁝"
                        color: sendBtn.showStop
                            ? "#ffffff"
                            : (sendBtn.canSend ? theme.bg : theme.muted)
                        font.family: theme.fontFamily
                        font.pixelSize: sendBtn.showStop ? Math.max(10, theme.fontSize - 2) : Math.max(14, theme.fontSize + 2)
                        font.weight: Font.Bold
                    }

                    MouseArea {
                        id: sendMouse
                        anchors.fill: parent
                        hoverEnabled: true
                        enabled: client.busy || client.speaking || sendBtn.canSend
                        cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                        onClicked: {
                            if (client.busy) client.cancelTurn();
                            else if (client.speaking) client.stopTts();
                            else root.submitPrompt();
                        }
                    }
                }
            }
        }
    }

    // Compact single-line quick-action chips tucked cleanly below the centered composer in detached mode
    QuickActionChips {
        visible: root.detached && root.isEmptyConversation && client.connected && client.activeProviderHasKey
        Layout.alignment: Qt.AlignHCenter
        Layout.topMargin: 4
        client: root.client
        theme: root.theme
    }

    // Bottom spacer in detached mode to keep empty-state hero + composer + chips gracefully centered
    Item {
        visible: root.detached && root.isEmptyConversation
        Layout.fillHeight: true
        Layout.preferredHeight: 1.35
    }
            }
        }
    }

    // ==================== DETACHED SETTINGS OVERLAY MODAL ====================
    Item {
        id: detachedSettingsOverlay
        visible: root.detached && root.settingsOpen
        anchors.fill: parent
        z: 80
        focus: visible

        onVisibleChanged: {
            if (visible) {
                promptInput.focus = false;
                detachedSettingsOverlay.forceActiveFocus();
            } else if (root.visible) {
                Qt.callLater(function() {
                    if (root.visible && !root.settingsOpen && !pastedModal.open) {
                        promptInput.forceActiveFocus();
                    }
                });
            }
        }

        Keys.onEscapePressed: function(event) {
            event.accepted = true;
            root.settingsOpen = false;
        }

        Rectangle {
            anchors.fill: parent
            color: theme.alpha("#000000", 0.56)

            MouseArea {
                anchors.fill: parent
                onClicked: root.settingsOpen = false
            }
        }

        Rectangle {
            anchors.centerIn: parent
            width: Math.min(parent.width - 40, 520)
            height: Math.min(parent.height - 48, modalSettingsCol.implicitHeight + 32)
            radius: 10
            color: theme.surface
            border.width: 1
            border.color: theme.alpha(theme.fg, 0.09)
            clip: true

            MouseArea {
                anchors.fill: parent
                onClicked: function(mouse) { mouse.accepted = true; }
            }

            Flickable {
                anchors.fill: parent
                anchors.margins: 16
                contentWidth: width
                contentHeight: modalSettingsCol.implicitHeight
                flickableDirection: Flickable.VerticalFlick
                boundsBehavior: Flickable.StopAtBounds
                clip: true

                ColumnLayout {
                    id: modalSettingsCol
                    width: parent.width
                    spacing: 12

                    // Modal header
                    RowLayout {
                        Layout.fillWidth: true
                        spacing: 8

                        Text {
                            text: "󰒓"
                            color: theme.accent
                            font.family: theme.fontFamily
                            font.pixelSize: theme.fontSize + 2
                        }

                        Text {
                            text: "Settings"
                            color: theme.fg
                            font.family: theme.fontFamily
                            font.pixelSize: theme.fontSize + 2
                            font.weight: Font.DemiBold
                            Layout.fillWidth: true
                        }

                        Rectangle {
                            width: 28
                            height: 28
                            radius: 8
                            color: closeSetMouse.containsMouse ? theme.alpha(theme.fg, 0.08) : "transparent"

                            Text {
                                anchors.centerIn: parent
                                text: "✕"
                                color: closeSetMouse.containsMouse ? theme.fg : theme.muted
                                font.family: theme.fontFamily
                                font.pixelSize: Math.max(11, theme.fontSize - 2)
                            }

                            MouseArea {
                                id: closeSetMouse
                                anchors.fill: parent
                                hoverEnabled: true
                                cursorShape: Qt.PointingHandCursor
                                onClicked: root.settingsOpen = false
                            }
                        }
                    }

                    // Appearance: Hybrid theme toggle (borderless tonal row)
                    Rectangle {
                        Layout.fillWidth: true
                        Layout.preferredHeight: 46
                        radius: 8
                        color: theme.alpha(theme.bg, 0.45)

                        RowLayout {
                            anchors.fill: parent
                            anchors.leftMargin: 12
                            anchors.rightMargin: 12
                            spacing: 10

                            Column {
                                Layout.fillWidth: true
                                spacing: 1

                                Text {
                                    text: "Follow system theme"
                                    color: theme.fg
                                    font.family: theme.fontFamily
                                    font.pixelSize: Math.max(11, theme.fontSize - 1)
                                    font.weight: Font.Medium
                                }

                                Text {
                                    text: root.followSystemTheme
                                        ? "Using dynamic Quickshell wallpaper colors"
                                        : "Using Champo's dedicated obsidian palette"
                                    color: theme.muted
                                    opacity: 0.78
                                    font.family: theme.fontFamily
                                    font.pixelSize: Math.max(9, theme.fontSize - 3)
                                }
                            }

                            Rectangle {
                                Layout.preferredWidth: 38
                                Layout.preferredHeight: 20
                                radius: 10
                                color: root.followSystemTheme ? theme.accent : theme.elevated

                                Rectangle {
                                    width: 14
                                    height: 14
                                    radius: 7
                                    anchors.verticalCenter: parent.verticalCenter
                                    x: root.followSystemTheme ? parent.width - width - 3 : 3
                                    color: root.followSystemTheme ? theme.bg : theme.muted
                                    Behavior on x { NumberAnimation { duration: 140; easing.type: Easing.OutCubic } }
                                }

                                MouseArea {
                                    anchors.fill: parent
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: root.followSystemThemeToggled()
                                }
                            }
                        }
                    }

                    // Borderless segmented tabs: Quotas & Usage | Voice & Keys
                    Rectangle {
                        Layout.fillWidth: true
                        Layout.preferredHeight: 32
                        radius: 8
                        color: theme.alpha(theme.bg, 0.45)

                        RowLayout {
                            anchors.fill: parent
                            anchors.margins: 3
                            spacing: 3

                            Rectangle {
                                Layout.fillWidth: true
                                Layout.fillHeight: true
                                radius: 6
                                color: root.settingsTab === 0 ? theme.elevated : "transparent"

                                Text {
                                    anchors.centerIn: parent
                                    text: "󰄪  Quotas & Usage"
                                    color: root.settingsTab === 0 ? theme.fg : theme.muted
                                    font.family: theme.fontFamily
                                    font.pixelSize: Math.max(10, theme.fontSize - 2)
                                    font.weight: root.settingsTab === 0 ? Font.DemiBold : Font.Normal
                                }

                                MouseArea {
                                    anchors.fill: parent
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: root.settingsTab = 0
                                }
                            }

                            Rectangle {
                                Layout.fillWidth: true
                                Layout.fillHeight: true
                                radius: 6
                                color: root.settingsTab === 1 ? theme.elevated : "transparent"

                                Text {
                                    anchors.centerIn: parent
                                    text: "󰍬  Voice & Keys"
                                    color: root.settingsTab === 1 ? theme.fg : theme.muted
                                    font.family: theme.fontFamily
                                    font.pixelSize: Math.max(10, theme.fontSize - 2)
                                    font.weight: root.settingsTab === 1 ? Font.DemiBold : Font.Normal
                                }

                                MouseArea {
                                    anchors.fill: parent
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: root.settingsTab = 1
                                }
                            }
                        }
                    }

                    UsageStrip {
                        visible: root.settingsTab === 0
                        Layout.fillWidth: true
                        embedded: true
                        expanded: true
                        client: root.client
                        theme: root.theme
                    }

                    ColumnLayout {
                        visible: root.settingsTab === 1
                        Layout.fillWidth: true
                        spacing: 10

                        VoiceEnrollCard {
                            Layout.fillWidth: true
                            embedded: true
                            open: root.detached && root.settingsOpen && root.settingsTab === 1
                            client: root.client
                            theme: root.theme
                        }

                        Rectangle {
                            Layout.fillWidth: true
                            Layout.preferredHeight: 1
                            color: theme.alpha(theme.fg, 0.07)
                        }

                        Flow {
                            Layout.fillWidth: true
                            spacing: 8

                            Repeater {
                                model: [
                                    { key: "Super+Enter", label: "Toggle / Focus" },
                                    { key: "Super+Space", label: "Voice / Stop" },
                                    { key: "Ctrl+V",      label: "Paste text / image" },
                                    { key: "/commands",   label: "Slash menu" },
                                    { key: "Esc",         label: "Cancel" }
                                ]

                                delegate: Row {
                                    required property var modelData
                                    spacing: 4

                                    Rectangle {
                                        height: 18
                                        implicitWidth: mKeyTxt.implicitWidth + 10
                                        radius: 4
                                        color: theme.alpha(theme.bg, 0.55)
                                        anchors.verticalCenter: parent.verticalCenter

                                        Text {
                                            id: mKeyTxt
                                            anchors.centerIn: parent
                                            text: modelData.key
                                            color: theme.fg
                                            font.family: theme.monoFontFamily || "JetBrains Mono"
                                            font.pixelSize: Math.max(9, theme.fontSize - 4)
                                        }
                                    }

                                    Text {
                                        text: modelData.label
                                        color: theme.muted
                                        font.family: theme.fontFamily
                                        font.pixelSize: Math.max(9, theme.fontSize - 3)
                                        anchors.verticalCenter: parent.verticalCenter
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
    }

    // ==================== PASTED TEXT / IMAGE PREVIEW MODAL ====================
    PastedTextModal {
        id: pastedModal
        theme: root.theme
        onSaved: function(idx, updatedText) {
            root.updatePastedText(idx, updatedText);
        }
    }
}
