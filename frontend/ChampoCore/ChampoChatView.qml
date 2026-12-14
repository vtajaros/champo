import QtQuick
import QtQuick.Layouts

// Full Champo assistant view — reusable in both ChampoDrawer.qml and standalone frontend/shell.qml.
ColumnLayout {
    id: root

    required property var client
    property var theme: defaultTheme
    property bool canDetach: false
    property bool detached: false

    signal closeRequested()
    signal detachToggled()

    ChampoThemeDefaults { id: defaultTheme }

    spacing: 10

    property bool dictatedInput: false

    Connections {
        target: client
        function onLiveTranscriptChanged() {
            if (client.listening && client.liveTranscript.length > 0) {
                root.dictatedInput = true;
                promptInput.text = client.liveTranscript;
            }
        }
        function onTranscriptCommitted() {
            root.dictatedInput = false;
            promptInput.text = "";
        }
        function onListeningChanged() {
            if (!client.listening) {
                root.dictatedInput = false;
                promptInput.text = "";
            }
        }
    }

    function focusInput() {
        promptInput.forceActiveFocus();
    }

    function submitPrompt() {
        var txt = promptInput.text.trim();
        if (!txt || !client.connected) return;
        if (txt.charAt(0) === "/") {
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
        client.liveTranscript = "";
        client.sendChat(txt, wasVoice);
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
        client.lastError = "";
        client.lastToast = String(msg || "");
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

    // Slim Claude/Antigravity-style header: mascot + title + 4 borderless ghost icon controls
    RowLayout {
        Layout.fillWidth: true
        spacing: 6
        z: 20

        ChampoMascot {
            implicitWidth: 34
            implicitHeight: 34
            state: client.state
            connected: client.connected
            listening: client.listening
            speaking: client.speaking
            voiceLevel: client.ttsLevel
            client: root.client
            theme: root.theme
        }

        Column {
            spacing: 0

            Text {
                text: "Champo"
                color: theme.fg
                font.family: theme.fontFamily
                font.pixelSize: theme.fontSize + 1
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
                    text: !client.connected ? "offline" : client.state.toLowerCase()
                    color: theme.muted
                    font.family: theme.fontFamily
                    font.pixelSize: Math.max(9, theme.fontSize - 3)
                }
            }
        }

        Item { Layout.fillWidth: true }

        // 1. History ghost icon button (also houses "+ New chat")
        Rectangle {
            Layout.preferredHeight: 28
            Layout.preferredWidth: 28
            radius: 7
            z: histMouse.containsMouse ? 20 : 1
            color: sessionHistory.open
                ? theme.alpha(theme.accent, 0.18)
                : (histMouse.containsMouse ? theme.alpha(theme.elevated, 0.72) : "transparent")
            border.width: sessionHistory.open ? 1 : 0
            border.color: theme.alpha(theme.accent, 0.5)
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
                color: theme.alpha(theme.bg, 0.96)
                border.width: 1
                border.color: theme.alpha(theme.border, 0.65)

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

        // 2. Voice / TTS ghost icon button (live 3-bar speaking waveform; hover reveals Stop ■)
        Rectangle {
            id: headerVoiceBtn
            readonly property bool showStopOnHover: client.speaking && voiceMouse.containsMouse
            Layout.preferredHeight: 28
            Layout.preferredWidth: 28
            radius: 7
            z: voiceMouse.containsMouse ? 20 : 1
            color: headerVoiceBtn.showStopOnHover
                ? theme.alpha(theme.critical, 0.22)
                : (client.speaking
                    ? theme.alpha(theme.accent, 0.18)
                    : (voiceMouse.containsMouse ? theme.alpha(theme.elevated, 0.72) : "transparent"))
            border.width: (client.speaking || headerVoiceBtn.showStopOnHover) ? 1 : 0
            border.color: headerVoiceBtn.showStopOnHover
                ? theme.alpha(theme.critical, 0.65)
                : theme.alpha(theme.accent, 0.5)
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
                    : (voiceMouse.containsMouse ? theme.fg : theme.muted)
                font.family: theme.fontFamily
                font.pixelSize: headerVoiceBtn.showStopOnHover
                    ? Math.max(10, theme.fontSize - 2)
                    : Math.max(14, theme.fontSize + 2)
            }

            Rectangle {
                visible: voiceMouse.containsMouse
                anchors.horizontalCenter: parent.horizontalCenter
                anchors.top: parent.bottom
                anchors.topMargin: 5
                z: 50
                height: 22
                width: voiceTip.implicitWidth + 12
                radius: 6
                color: theme.alpha(theme.bg, 0.96)
                border.width: 1
                border.color: theme.alpha(theme.border, 0.65)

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

        // 3. Settings ghost icon button (houses Quotas & Usage, Voice Enrollment & Shortcuts)
        Rectangle {
            Layout.preferredHeight: 28
            Layout.preferredWidth: 28
            radius: 7
            z: settingsMouse.containsMouse ? 20 : 1
            color: root.settingsOpen
                ? theme.alpha(theme.accent, 0.18)
                : (settingsMouse.containsMouse ? theme.alpha(theme.elevated, 0.72) : "transparent")
            border.width: root.settingsOpen ? 1 : 0
            border.color: theme.alpha(theme.accent, 0.5)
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
                color: theme.alpha(theme.bg, 0.96)
                border.width: 1
                border.color: theme.alpha(theme.border, 0.65)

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

        // 4. Detach to Hyprland window / Dock back to side drawer ghost icon button
        Rectangle {
            visible: root.canDetach
            Layout.preferredHeight: 28
            Layout.preferredWidth: 28
            radius: 7
            z: detachMouse.containsMouse ? 20 : 1
            color: root.detached
                ? theme.alpha(theme.accent, 0.18)
                : (detachMouse.containsMouse ? theme.alpha(theme.elevated, 0.72) : "transparent")
            border.width: root.detached ? 1 : 0
            border.color: theme.alpha(theme.accent, 0.5)

            Text {
                anchors.centerIn: parent
                text: root.detached ? "󰖰" : "󰏌"
                color: root.detached ? theme.accent : (detachMouse.containsMouse ? theme.fg : theme.muted)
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
                color: theme.alpha(theme.bg, 0.96)
                border.width: 1
                border.color: theme.alpha(theme.border, 0.65)

                Text {
                    id: detachTip
                    anchors.centerIn: parent
                    text: root.detached ? "Dock to drawer" : "Detach window"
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

    // Quiet hairline divider below header
    Rectangle {
        Layout.fillWidth: true
        Layout.preferredHeight: 1
        color: theme.alpha(theme.border, 0.25)
    }

    // Modern segmented Settings panel (no X button — toggle via Gear icon)
    Rectangle {
        visible: root.settingsOpen
        Layout.fillWidth: true
        implicitHeight: visible ? settingsCol.implicitHeight + 20 : 0
        radius: 12
        color: theme.alpha(theme.elevated, 0.92)
        border.width: 1
        border.color: theme.alpha(theme.border, 0.48)

        ColumnLayout {
            id: settingsCol
            anchors.fill: parent
            anchors.margins: 10
            spacing: 10

            // Sleek segmented control: Usage & Quotas | Voice & Shortcuts
            Rectangle {
                Layout.fillWidth: true
                Layout.preferredHeight: 30
                radius: 8
                color: theme.alpha(theme.bg, 0.55)

                RowLayout {
                    anchors.fill: parent
                    anchors.margins: 3
                    spacing: 3

                    Rectangle {
                        Layout.fillWidth: true
                        Layout.fillHeight: true
                        radius: 6
                        color: root.settingsTab === 0 ? theme.alpha(theme.surface, 0.98) : "transparent"
                        border.width: root.settingsTab === 0 ? 1 : 0
                        border.color: theme.alpha(theme.border, 0.45)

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
                        color: root.settingsTab === 1 ? theme.alpha(theme.surface, 0.98) : "transparent"
                        border.width: root.settingsTab === 1 ? 1 : 0
                        border.color: theme.alpha(theme.border, 0.45)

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
                    color: theme.alpha(theme.border, 0.28)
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
                                color: theme.alpha(theme.bg, 0.65)
                                border.width: 1
                                border.color: theme.alpha(theme.border, 0.45)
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
        Layout.fillWidth: true
        client: root.client
        theme: root.theme
    }

    ContextTransferBanner {
        Layout.fillWidth: true
        client: root.client
        theme: root.theme
    }

    Tier2ConfirmCard {
        Layout.fillWidth: true
        client: root.client
        theme: root.theme
    }

    ChatMessageList {
        Layout.fillWidth: true
        Layout.fillHeight: true
        client: root.client
        theme: root.theme
    }

    // Compact auto-dismissing error or toast banner (click ✕ to dismiss immediately)
    Rectangle {
        id: statusBanner
        readonly property string bannerText: client.lastError.length > 0 ? client.lastError : client.lastToast
        readonly property bool isError: client.lastError.length > 0
        visible: bannerText.length > 0
        Layout.fillWidth: true
        implicitHeight: bannerRow.implicitHeight + 10
        radius: 7
        color: isError ? theme.alpha(theme.critical, 0.16) : theme.alpha(theme.accent, 0.14)
        border.width: 1
        border.color: isError ? theme.alpha(theme.critical, 0.55) : theme.alpha(theme.accent, 0.45)

        RowLayout {
            id: bannerRow
            anchors.fill: parent
            anchors.leftMargin: 8
            anchors.rightMargin: 8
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

    // Interactive keyboard-navigable /model picker (agy CLI style)
    Rectangle {
        id: modelPickerPalette
        visible: root.modelPickerOpen
        Layout.fillWidth: true
        implicitHeight: visible ? Math.min(240, Math.max(64, modelPickerList.contentHeight + 34)) : 0
        radius: 10
        color: theme.alpha(theme.elevated, 0.98)
        border.width: 1
        border.color: theme.alpha(theme.accent, 0.65)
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
                    height: 28
                    radius: 6
                    color: selected ? theme.alpha(theme.accent, 0.24) : "transparent"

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
                            color: selected ? theme.fg : theme.alpha(theme.fg, 0.88)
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

    // Slash-command autocomplete palette (agy CLI style, pops above composer when typing '/')
    Rectangle {
        id: slashPalette
        visible: root.slashMenuActive && root.filteredSlashCommands.length > 0
        Layout.fillWidth: true
        implicitHeight: visible ? Math.min(220, slashCol.implicitHeight + 10) : 0
        radius: 10
        color: theme.alpha(theme.elevated, 0.98)
        border.width: 1
        border.color: theme.alpha(theme.accent, 0.55)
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
                        height: 28
                        radius: 6
                        color: selected ? theme.alpha(theme.accent, 0.22) : "transparent"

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

    // Unified Claude / Antigravity-style bottom composer card:
    // multi-line prompt input on top + compact model/route/think/mic/send toolbar underneath.
    Rectangle {
        id: composerCard
        Layout.fillWidth: true
        Layout.preferredHeight: composerCol.implicitHeight + 16
        radius: 14
        color: theme.alpha(theme.surface, 0.96)
        border.width: 1
        border.color: client.listening
            ? theme.accent
            : (promptInput.activeFocus ? theme.alpha(theme.accent, 0.72) : theme.alpha(theme.border, 0.55))

        ColumnLayout {
            id: composerCol
            anchors.fill: parent
            anchors.leftMargin: 12
            anchors.rightMargin: 10
            anchors.topMargin: 9
            anchors.bottomMargin: 7
            spacing: 8

            // Multi-line scrollable text input
            Item {
                Layout.fillWidth: true
                Layout.preferredHeight: Math.min(112, Math.max(24, promptInput.implicitHeight + 4))
                clip: true

                Text {
                    anchors.left: parent.left
                    anchors.top: parent.top
                    anchors.topMargin: 2
                    visible: promptInput.text.length === 0
                    text: root.modelPickerOpen
                        ? "Filter models…"
                        : (client.connected ? "Ask Champo…" : "Waiting for champo-daemon…")
                    color: theme.muted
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
                        enabled: client.connected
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
                                if (client.listening) {
                                    client.cancelTurn();
                                } else {
                                    root.closeRequested();
                                }
                            } else if (!client.listening && event.text && event.text.length > 0) {
                                root.dictatedInput = false;
                            }
                        }
                    }
                }
            }

            // Bottom toolbar inside composer card
            RowLayout {
                Layout.fillWidth: true
                spacing: 6

                // Compact Model selector chip (opens upward model picker)
                Rectangle {
                    id: modelChip
                    readonly property var provObj: root._activeProviderObj()
                    readonly property bool hasKey: Boolean(provObj && provObj.has_key)

                    Layout.preferredHeight: 26
                    Layout.preferredWidth: Math.min(210, modelChipRow.implicitWidth + 14)
                    Layout.maximumWidth: 210
                    radius: 7
                    color: root.modelPickerOpen
                        ? theme.alpha(theme.accent, 0.18)
                        : (modelChipMouse.containsMouse ? theme.alpha(theme.elevated, 0.85) : theme.alpha(theme.elevated, 0.45))
                    border.width: root.modelPickerOpen ? 1 : 0
                    border.color: theme.alpha(theme.accent, 0.55)
                    opacity: client.busy ? 0.5 : 1.0

                    RowLayout {
                        id: modelChipRow
                        anchors.fill: parent
                        anchors.leftMargin: 7
                        anchors.rightMargin: 7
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

                // Auto / Manual routing toggle chip
                Rectangle {
                    id: routeChip
                    readonly property bool isAuto: client.routingMode === "auto"
                    Layout.preferredHeight: 26
                    implicitWidth: routeChipRow.implicitWidth + 14
                    radius: 7
                    color: routeChip.isAuto
                        ? theme.alpha(theme.accent, 0.16)
                        : (routeChipMouse.containsMouse ? theme.alpha(theme.elevated, 0.85) : "transparent")
                    border.width: 1
                    border.color: routeChip.isAuto ? theme.alpha(theme.accent, 0.45) : theme.alpha(theme.border, 0.4)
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

                // Optional Thinking-level chip (shown only when active model supports it)
                Rectangle {
                    id: thinkChip
                    readonly property var modelObj: root._activeModelObj()
                    readonly property bool supported: Boolean(
                        modelObj
                        && Array.isArray(modelObj.supported_thinking_levels)
                        && modelObj.supported_thinking_levels.length > 0
                    )

                    visible: supported
                    Layout.preferredHeight: 26
                    implicitWidth: thinkLbl.implicitWidth + 14
                    radius: 7
                    color: client.thinkingLevel !== null
                        ? theme.alpha(theme.accent, 0.16)
                        : (thinkChipMouse.containsMouse ? theme.alpha(theme.elevated, 0.85) : "transparent")
                    border.width: 1
                    border.color: client.thinkingLevel !== null
                        ? theme.alpha(theme.accent, 0.45)
                        : theme.alpha(theme.border, 0.4)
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

                // Push-to-talk Mic button (neutral when idle/speaking; expands to Claude/AGY "● Listening…" pill while recording)
                Rectangle {
                    id: micBtn
                    Layout.preferredHeight: 28
                    Layout.preferredWidth: client.listening ? (listeningRow.implicitWidth + 18) : 28
                    radius: 14
                    color: client.listening
                        ? theme.alpha(theme.accent, 0.18)
                        : (micMouse.containsMouse ? theme.alpha(theme.elevated, 0.9) : "transparent")
                    border.width: client.listening ? 1 : 0
                    border.color: theme.alpha(theme.accent, 0.65)
                    opacity: (!client.connected || (client.busy && !client.listening)) ? 0.45 : 1.0
                    Behavior on Layout.preferredWidth { NumberAnimation { duration: 160; easing.type: Easing.OutCubic } }

                    // Neutral mic icon when not recording (never yellow during TTS)
                    Text {
                        visible: !client.listening
                        anchors.centerIn: parent
                        text: "󰍬"
                        color: micMouse.containsMouse ? theme.fg : theme.muted
                        font.family: theme.fontFamily
                        font.pixelSize: Math.max(13, theme.fontSize + 1)
                    }

                    // Claude/Antigravity-style active listening pill (pulsing dot + "Listening…")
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
                        onClicked: client.togglePtt()
                    }
                }

                // Circular accent Send (↑) / Live Speaking Waveform (hover → Stop ■) / Cancel (■) button
                Rectangle {
                    id: sendBtn
                    readonly property bool isSpeakingOnly: !client.busy && client.speaking
                    readonly property bool showSpeakingWave: isSpeakingOnly && !sendMouse.containsMouse
                    readonly property bool showStop: client.busy || (isSpeakingOnly && sendMouse.containsMouse)
                    readonly property bool canSend: promptInput.text.trim().length > 0 && client.connected
                    Layout.preferredWidth: 28
                    Layout.preferredHeight: 28
                    radius: 14
                    color: sendBtn.showStop
                        ? theme.alpha(theme.critical, 0.88)
                        : (sendBtn.showSpeakingWave
                            ? theme.alpha(theme.accent, 0.20)
                            : (sendBtn.canSend
                                ? theme.accent
                                : theme.alpha(theme.elevated, 0.72)))
                    border.width: sendBtn.showSpeakingWave ? 1 : 0
                    border.color: theme.alpha(theme.accent, 0.55)

                    // Live 3-bar audio-reactive speaking waveform (hover reveals Stop ■)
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
}
