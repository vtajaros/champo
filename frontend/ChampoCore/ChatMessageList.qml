import QtQuick
import QtQuick.Layouts
import "MathFormat.js" as MathFormat

// Scrollable conversation transcript with dedicated live streaming footer + inline tool badges.
Item {
    id: root

    required property var client
    required property var theme

    readonly property var displayMessages: {
        var raw = client.messages || [];
        var out = [];
        for (var i = 0; i < raw.length; i++) {
            var m = raw[i];
            if (!m) continue;
            // Only display user and non-empty assistant messages in chat transcript
            if (m.role === "user" || (m.role === "assistant" && String(m.content || "").length > 0)) {
                out.push(m);
            }
        }
        return out;
    }

    property bool autoFollow: true

    function scrollToBottom() {
        root.autoFollow = true;
        Qt.callLater(function() {
            if (flick.contentHeight > flick.height) {
                flick.contentY = flick.contentHeight - flick.height;
            }
        });
    }

    Connections {
        target: client
        function onMessagesChanged() { root.scrollToBottom(); }
        function onStreamingTextChanged() { root.scrollToBottom(); }
        function onActiveToolsChanged() { root.scrollToBottom(); }
    }

    property string petReactionText: ""

    Timer {
        id: petReactionTimer
        interval: 2200
        onTriggered: root.petReactionText = ""
    }

    function timeGreeting() {
        var h = new Date().getHours();
        if (h < 12) return "Good morning.";
        if (h < 18) return "Good afternoon.";
        return "Good evening.";
    }

    // Elevated empty state: glowing hero mascot + time-aware greeting + 2x3 Bento grid
    ColumnLayout {
        id: emptyState
        z: 2
        anchors.centerIn: parent
        width: Math.min(parent.width - 20, 440)
        spacing: 14
        visible: root.displayMessages.length === 0 && !client.busy && client.streamingText.length === 0

        ChampoMascot {
            Layout.alignment: Qt.AlignHCenter
            implicitWidth: 108
            implicitHeight: 108
            state: client.state
            connected: client.connected
            listening: client.listening
            speaking: client.speaking
            client: root.client
            heroGlow: true
            theme: root.theme
            onPetted: function(kind) {
                root.petReactionText = (kind === "purr") ? "purrrr… 🐾" : "Meow~ 🐾";
                petReactionTimer.restart();
            }
        }

        ColumnLayout {
            Layout.fillWidth: true
            spacing: 4

            Text {
                Layout.alignment: Qt.AlignHCenter
                text: root.petReactionText.length > 0 ? root.petReactionText : root.timeGreeting()
                color: root.petReactionText.length > 0 ? theme.accent : theme.fg
                font.family: theme.fontFamily
                font.pixelSize: theme.fontSize + 5
                font.weight: Font.DemiBold
            }

            Text {
                Layout.fillWidth: true
                horizontalAlignment: Text.AlignHCenter
                wrapMode: Text.WordWrap
                color: theme.muted
                font.family: theme.fontFamily
                font.pixelSize: Math.max(11, theme.fontSize - 1)
                text: !client.connected
                    ? "Daemon offline. Start champo.service to connect."
                    : (!client.activeProviderHasKey
                        ? (client.activeProvider === "ollama"
                            ? "Ollama isn't running locally (127.0.0.1:11434). Start ollama to use local fallback."
                            : ("No API key configured for " + client.activeProvider + "."))
                        : "Say \"Hey Champo\", press Super+Space, or pick an action.")
            }
        }

        QuickActionChips {
            Layout.fillWidth: true
            Layout.topMargin: 4
            visible: client.connected && client.activeProviderHasKey
            client: root.client
            theme: root.theme
        }
    }

    Flickable {
        id: flick
        anchors.fill: parent
        visible: !emptyState.visible
        clip: true
        contentWidth: width
        contentHeight: msgColumn.implicitHeight + 12
        boundsBehavior: Flickable.StopAtBounds

        onContentHeightChanged: {
            if (root.autoFollow && contentHeight > height) {
                contentY = contentHeight - height;
            }
        }
        onHeightChanged: {
            if (root.autoFollow && contentHeight > height) {
                contentY = contentHeight - height;
            }
        }
        onMovementEnded: {
            // Pause auto-follow only if the user intentionally scrolled up > 48px from bottom
            root.autoFollow = (contentHeight - height - contentY) < 48;
        }

        ColumnLayout {
            id: msgColumn
            width: flick.width
            spacing: 10

            Repeater {
                model: root.displayMessages

                delegate: Item {
                    id: msgDelegate
                    required property var modelData
                    readonly property bool isUser: modelData.role === "user"

                    Layout.fillWidth: true
                    implicitHeight: bubble.implicitHeight

                    Rectangle {
                        id: bubble
                        anchors.right: parent.isUser ? parent.right : undefined
                        anchors.left: parent.isUser ? undefined : parent.left
                        width: Math.min(parent.width * 0.90, Math.max(80, msgText.implicitWidth + 22))
                        implicitHeight: bubbleCol.implicitHeight + 16
                        radius: 10
                        color: parent.isUser
                            ? theme.alpha(theme.accent, 0.20)
                            : theme.alpha(theme.surface, 0.92)
                        border.width: 1
                        border.color: parent.isUser
                            ? theme.alpha(theme.accent, 0.45)
                            : theme.alpha(theme.border, 0.45)

                        ColumnLayout {
                            id: bubbleCol
                            anchors.fill: parent
                            anchors.margins: 8
                            spacing: 4

                            TextEdit {
                                id: msgText
                                Layout.fillWidth: true
                                readOnly: true
                                selectByMouse: true
                                textFormat: msgDelegate.isUser ? TextEdit.PlainText : TextEdit.MarkdownText
                                wrapMode: TextEdit.Wrap
                                color: theme.fg
                                selectedTextColor: theme.bg
                                selectionColor: theme.accent
                                font.family: theme.fontFamily
                                font.pixelSize: theme.fontSize
                                text: msgDelegate.isUser
                                    ? String(modelData.content || "")
                                    : MathFormat.formatLatex(String(modelData.content || ""))
                            }

                            Text {
                                visible: !msgDelegate.isUser && Boolean(modelData.model)
                                text: String(modelData.provider || "") + " / " + String(modelData.model || "")
                                color: theme.muted
                                font.family: theme.fontFamily
                                font.pixelSize: Math.max(10, theme.fontSize - 3)
                            }
                        }
                    }
                }
            }

            // Active tool execution pills
            Repeater {
                model: client.activeTools || []

                delegate: Rectangle {
                    required property var modelData
                    Layout.fillWidth: true
                    implicitHeight: toolRow.implicitHeight + 12
                    radius: 8
                    color: theme.alpha(theme.surface, 0.85)
                    border.width: 1
                    border.color: modelData.status === "failed" || modelData.status === "denied" || modelData.status === "timed_out"
                        ? theme.alpha(theme.critical, 0.65)
                        : (modelData.tier === 2 ? theme.alpha(theme.warning, 0.7) : theme.alpha(theme.border, 0.5))

                    RowLayout {
                        id: toolRow
                        anchors.fill: parent
                        anchors.margins: 6
                        spacing: 8

                        Rectangle {
                            width: 6
                            height: 6
                            radius: 3
                            color: modelData.status === "succeeded" ? "#68b684"
                                : (modelData.status === "running" || modelData.status === "awaiting_confirm" ? theme.warning : theme.critical)
                        }

                        Text {
                            Layout.fillWidth: true
                            elide: Text.ElideRight
                            color: theme.fg
                            font.family: theme.fontFamily
                            font.pixelSize: Math.max(11, theme.fontSize - 2)
                            text: String(modelData.tool_name || "tool") + " — " + String(modelData.summary || modelData.status || "")
                        }
                    }
                }
            }

            // Live streaming response bubble
            Rectangle {
                visible: client.streamingText.length > 0 || client.busy
                Layout.fillWidth: true
                implicitHeight: streamCol.implicitHeight + 16
                radius: 10
                color: theme.alpha(theme.surface, 0.94)
                border.width: 1
                border.color: theme.alpha(theme.accent, 0.55)

                ColumnLayout {
                    id: streamCol
                    anchors.fill: parent
                    anchors.margins: 8
                    spacing: 4

                    Text {
                        Layout.fillWidth: true
                        wrapMode: Text.Wrap
                        color: client.streamingText.length > 0 ? theme.fg : theme.muted
                        font.family: theme.fontFamily
                        font.pixelSize: theme.fontSize
                        textFormat: Text.MarkdownText
                        text: client.streamingText.length > 0
                            ? MathFormat.formatLatex(client.streamingText)
                            : (client.state === "EXECUTING" ? "Running tool…" : "Thinking…")
                    }

                    Text {
                        visible: client.streamingModel.length > 0
                        text: client.streamingProvider + " / " + client.streamingModel
                        color: theme.muted
                        font.family: theme.fontFamily
                        font.pixelSize: Math.max(10, theme.fontSize - 3)
                    }
                }
            }
        }
    }
}
