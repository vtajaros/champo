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
        if (!txt || !client.connected || client.busy) return;
        var wasVoice = root.dictatedInput || client.listening;
        root.dictatedInput = false;
        promptInput.text = "";
        client.liveTranscript = "";
        client.sendChat(txt, wasVoice);
    }

    property bool settingsOpen: false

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
                text: "Shortcuts: Super+Shift+C Drawer  ·  Super+Space Voice  ·  Super+Shift+Space Stop TTS"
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

                    Keys.onPressed: function(event) {
                        if ((event.key === Qt.Key_Return || event.key === Qt.Key_Enter)
                                && !(event.modifiers & Qt.ShiftModifier)) {
                            event.accepted = true;
                            root.submitPrompt();
                        } else if (event.key === Qt.Key_Escape) {
                            event.accepted = true;
                            root.closeRequested();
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
