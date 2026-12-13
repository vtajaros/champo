import QtQuick
import QtQuick.Layouts

// Full Champo assistant view — reusable in both ChampoDrawer.qml and standalone frontend/shell.qml.
ColumnLayout {
    id: root

    required property var client
    property var theme: defaultTheme

    signal closeRequested()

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

    function openModelPicker() {
        root.settingsOpen = false;
        sessionHistory.open = false;
        providerBar.dropdownOpen = false;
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
            providerBar._selectModel(item.provider, item.model);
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
        { cmd: "/settings", args: "",              desc: "Toggle voice enrollment & shortcuts" },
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
        providerBar._selectModel(best.provider, best.model);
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
                providerBar._cycleThinkingLevel();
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
        if (cmd === "/settings") {
            root.settingsOpen = !root.settingsOpen;
            if (root.settingsOpen) sessionHistory.open = false;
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

    // Header: animated Siamese cat butler + title + History/Voice/New/Settings actions
    RowLayout {
        Layout.fillWidth: true
        spacing: 8

        ChampoMascot {
            implicitWidth: 44
            implicitHeight: 44
            state: client.state
            connected: client.connected
            listening: client.listening
            speaking: client.speaking
            client: root.client
            theme: root.theme
        }

        Text {
            text: "Champo"
            color: theme.fg
            font.family: theme.fontFamily
            font.pixelSize: theme.fontSize + 2
            font.weight: Font.DemiBold
        }

        Text {
            text: !client.connected ? "Offline" : client.state.toLowerCase()
            color: theme.muted
            font.family: theme.fontFamily
            font.pixelSize: Math.max(10, theme.fontSize - 2)
            elide: Text.ElideRight
            Layout.maximumWidth: 74
        }

        Item { Layout.fillWidth: true }

        // Session history toggle pill
        Rectangle {
            Layout.preferredHeight: 24
            implicitWidth: histLabel.implicitWidth + 12
            radius: 6
            color: sessionHistory.open ? theme.alpha(theme.accent, 0.18) : theme.alpha(theme.surface, 0.9)
            border.width: 1
            border.color: sessionHistory.open ? theme.accent : theme.alpha(theme.border, 0.5)
            opacity: !client.connected ? 0.5 : 1.0

            Text {
                id: histLabel
                anchors.centerIn: parent
                text: "History"
                color: sessionHistory.open ? theme.fg : theme.muted
                font.family: theme.fontFamily
                font.pixelSize: Math.max(10, theme.fontSize - 2)
            }

            MouseArea {
                anchors.fill: parent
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

        // TTS mute/unmute toggle pill
        Rectangle {
            Layout.preferredHeight: 24
            implicitWidth: ttsToggleLabel.implicitWidth + 10
            radius: 6
            color: client.ttsEnabled ? theme.alpha(theme.accent, 0.16) : theme.alpha(theme.surface, 0.9)
            border.width: 1
            border.color: client.ttsEnabled ? theme.alpha(theme.accent, 0.5) : theme.alpha(theme.border, 0.5)
            opacity: !client.connected ? 0.5 : 1.0

            Text {
                id: ttsToggleLabel
                anchors.centerIn: parent
                text: client.speaking ? "Stop" : (client.ttsEnabled ? "Voice" : "Muted")
                color: client.speaking ? theme.warning : (client.ttsEnabled ? theme.fg : theme.muted)
                font.family: theme.fontFamily
                font.pixelSize: Math.max(10, theme.fontSize - 2)
            }

            MouseArea {
                anchors.fill: parent
                enabled: client.connected
                cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                onClicked: {
                    if (client.speaking) client.stopTts();
                    else client.setVoice({ tts_enabled: !client.ttsEnabled });
                }
            }
        }

        Rectangle {
            Layout.preferredHeight: 24
            implicitWidth: newChatLabel.implicitWidth + 10
            radius: 6
            color: theme.alpha(theme.surface, 0.9)
            border.width: 1
            border.color: theme.alpha(theme.border, 0.5)
            opacity: (!client.connected || client.busy) ? 0.5 : 1.0

            Text {
                id: newChatLabel
                anchors.centerIn: parent
                text: "New"
                color: theme.muted
                font.family: theme.fontFamily
                font.pixelSize: Math.max(10, theme.fontSize - 2)
            }

            MouseArea {
                anchors.fill: parent
                enabled: client.connected && !client.busy
                cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                onClicked: client.resetChat()
            }
        }

        // Settings gear toggle (houses Voice Enrollment + shortcuts)
        Rectangle {
            Layout.preferredHeight: 24
            Layout.preferredWidth: 26
            radius: 6
            color: root.settingsOpen ? theme.alpha(theme.accent, 0.20) : theme.alpha(theme.surface, 0.9)
            border.width: 1
            border.color: root.settingsOpen ? theme.accent : theme.alpha(theme.border, 0.5)
            opacity: !client.connected ? 0.5 : 1.0

            Text {
                anchors.centerIn: parent
                text: "󰒓"
                color: root.settingsOpen ? theme.accent : theme.muted
                font.family: theme.fontFamily
                font.pixelSize: Math.max(12, theme.fontSize)
            }

            MouseArea {
                anchors.fill: parent
                enabled: client.connected
                cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                onClicked: {
                    root.settingsOpen = !root.settingsOpen;
                    if (root.settingsOpen) sessionHistory.open = false;
                }
            }
        }
    }

    // Collapsible Settings panel (Voice Enrollment + Hotkeys)
    Rectangle {
        visible: root.settingsOpen
        Layout.fillWidth: true
        implicitHeight: visible ? settingsCol.implicitHeight + 16 : 0
        radius: 10
        color: theme.alpha(theme.elevated, 0.94)
        border.width: 1
        border.color: theme.alpha(theme.border, 0.55)

        ColumnLayout {
            id: settingsCol
            anchors.fill: parent
            anchors.margins: 8
            spacing: 8

            VoiceEnrollCard {
                id: voiceEnrollCard
                Layout.fillWidth: true
                open: root.settingsOpen
                client: root.client
                theme: root.theme
            }

            Text {
                Layout.fillWidth: true
                text: "Shortcuts: Super+Enter Drawer  ·  Super+Space Voice / Stop TTS  ·  Esc Cancel"
                color: theme.muted
                wrapMode: Text.WordWrap
                font.family: theme.fontFamily
                font.pixelSize: Math.max(9, theme.fontSize - 3)
            }
        }
    }

    SessionHistoryPanel {
        id: sessionHistory
        Layout.fillWidth: true
        client: root.client
        theme: root.theme
    }

    ProviderBar {
        id: providerBar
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

    // Composer input bar
    Rectangle {
        Layout.fillWidth: true
        Layout.preferredHeight: Math.min(96, Math.max(40, promptInput.implicitHeight + 16))
        radius: 10
        color: theme.alpha(theme.surface, 0.96)
        border.width: 1
        border.color: promptInput.activeFocus ? theme.accent : theme.alpha(theme.border, 0.65)

        RowLayout {
            anchors.fill: parent
            anchors.leftMargin: 10
            anchors.rightMargin: 6
            anchors.topMargin: 6
            anchors.bottomMargin: 6
            spacing: 8

            Item {
                Layout.fillWidth: true
                Layout.fillHeight: true
                clip: true

                Text {
                    anchors.left: parent.left
                    anchors.verticalCenter: parent.verticalCenter
                    visible: promptInput.text.length === 0
                    text: client.connected ? "Ask Champo…" : "Waiting for champo-daemon…"
                    color: theme.muted
                    font.family: theme.fontFamily
                    font.pixelSize: theme.fontSize
                }

                TextEdit {
                    id: promptInput
                    anchors.left: parent.left
                    anchors.right: parent.right
                    anchors.verticalCenter: parent.verticalCenter
                    wrapMode: TextEdit.Wrap
                    color: theme.fg
                    selectionColor: theme.accent
                    selectedTextColor: theme.bg
                    font.family: theme.fontFamily
                    font.pixelSize: theme.fontSize
                    enabled: client.connected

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

            // Push-to-talk Mic / Listening button (Super+Space)
            Rectangle {
                Layout.preferredWidth: 32
                Layout.preferredHeight: 28
                Layout.alignment: Qt.AlignBottom
                radius: 7
                color: client.listening
                    ? theme.alpha(theme.critical, 0.9)
                    : (client.speaking
                        ? theme.alpha(theme.warning, 0.25)
                        : theme.alpha(theme.elevated, 0.85))
                border.width: 1
                border.color: client.listening
                    ? theme.critical
                    : (client.speaking ? theme.warning : theme.alpha(theme.border, 0.55))
                opacity: (!client.connected || (client.busy && !client.listening)) ? 0.45 : 1.0

                Text {
                    anchors.centerIn: parent
                    text: client.listening ? "■" : "󰍬"
                    color: client.listening ? "#ffffff" : (client.speaking ? theme.warning : theme.fg)
                    font.family: theme.fontFamily
                    font.pixelSize: Math.max(12, theme.fontSize)
                }

                MouseArea {
                    anchors.fill: parent
                    enabled: client.connected && (!client.busy || client.listening)
                    cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                    onClicked: client.togglePtt()
                }
            }

            Rectangle {
                readonly property bool canStop: client.busy || client.speaking
                Layout.preferredWidth: 56
                Layout.preferredHeight: 28
                Layout.alignment: Qt.AlignBottom
                radius: 7
                color: canStop
                    ? theme.alpha(theme.critical, 0.85)
                    : (promptInput.text.trim().length > 0 && client.connected
                        ? theme.accent
                        : theme.alpha(theme.elevated, 0.8))

                Text {
                    anchors.centerIn: parent
                    text: parent.canStop ? "Stop" : "Send"
                    color: parent.canStop
                        ? "#ffffff"
                        : (promptInput.text.trim().length > 0 && client.connected ? theme.bg : theme.muted)
                    font.family: theme.fontFamily
                    font.pixelSize: Math.max(11, theme.fontSize - 1)
                    font.weight: Font.DemiBold
                }

                MouseArea {
                    anchors.fill: parent
                    cursorShape: Qt.PointingHandCursor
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
