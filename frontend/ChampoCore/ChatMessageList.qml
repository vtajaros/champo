import QtQuick
import QtQuick.Layouts
import "MathFormat.js" as MathFormat

// Virtualized scrollable conversation transcript with circular Champo avatars,
// inline tool pills, and a live streaming footer.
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
            if (msgList.contentHeight > msgList.height) {
                msgList.positionViewAtEnd();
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

    ListView {
        id: msgList
        anchors.fill: parent
        visible: !emptyState.visible
        clip: true
        spacing: 10
        bottomMargin: 12
        cacheBuffer: 400
        boundsBehavior: Flickable.StopAtBounds
        model: root.displayMessages

        onContentHeightChanged: {
            if (root.autoFollow && contentHeight > height) {
                positionViewAtEnd();
            }
        }
        onHeightChanged: {
            if (root.autoFollow && contentHeight > height) {
                positionViewAtEnd();
            }
        }
        onMovementEnded: {
            // Pause auto-follow only if the user intentionally scrolled up > 48px from bottom
            root.autoFollow = (originY + contentHeight - height - contentY) < 48;
        }

        delegate: Item {
            id: msgDelegate
            required property var modelData
            readonly property bool isUser: modelData.role === "user"
            readonly property int avatarSize: 28
            readonly property int avatarGap: 8
            readonly property real maxBubbleW: isUser
                ? Math.max(80, width * 0.86)
                : Math.max(120, width - avatarSize - avatarGap - 16)
            readonly property real minBubbleW: (!isUser && metaText.visible)
                ? Math.min(maxBubbleW, Math.max(80, Math.ceil(metaText.implicitWidth) + 20))
                : 80

            width: ListView.view ? ListView.view.width : root.width
            height: Math.max(bubble.height, isUser ? 0 : avatarSize)

            // Circular Champo avatar top-aligned beside assistant messages
            Rectangle {
                id: avatarCircle
                visible: !msgDelegate.isUser
                anchors.left: parent.left
                anchors.top: bubble.top
                anchors.topMargin: 2
                width: msgDelegate.avatarSize
                height: msgDelegate.avatarSize
                radius: width / 2
                color: theme.alpha(theme.surface, 0.96)
                border.width: 1.2
                border.color: theme.alpha(theme.accent, 0.55)

                Image {
                    anchors.fill: parent
                    anchors.margins: 2
                    source: Qt.resolvedUrl("assets/champo-mascot.png")
                    fillMode: Image.PreserveAspectFit
                    smooth: true
                    mipmap: true
                    asynchronous: true
                    sourceSize.width: 56
                    sourceSize.height: 56
                }
            }

            Rectangle {
                id: bubble
                anchors.right: msgDelegate.isUser ? parent.right : undefined
                anchors.left: msgDelegate.isUser ? undefined : avatarCircle.right
                anchors.leftMargin: msgDelegate.isUser ? 0 : msgDelegate.avatarGap
                width: Math.min(
                    msgDelegate.maxBubbleW,
                    Math.max(msgDelegate.minBubbleW, Math.ceil(msgText.implicitWidth) + 22)
                )
                height: bubbleCol.implicitHeight + 16
                radius: 10
                color: msgDelegate.isUser
                    ? theme.alpha(theme.accent, 0.20)
                    : theme.alpha(theme.surface, 0.92)
                border.width: 1
                border.color: msgDelegate.isUser
                    ? theme.alpha(theme.accent, 0.45)
                    : theme.alpha(theme.border, 0.45)

                Column {
                    id: bubbleCol
                    anchors.left: parent.left
                    anchors.right: parent.right
                    anchors.top: parent.top
                    anchors.margins: 8
                    spacing: 4

                    TextEdit {
                        id: msgText
                        width: parent.width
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
                            ? String(msgDelegate.modelData.content || "")
                            : MathFormat.formatLatex(String(msgDelegate.modelData.content || ""))
                    }

                    Text {
                        id: metaText
                        visible: !msgDelegate.isUser && Boolean(msgDelegate.modelData.model)
                        width: Math.min(parent.width, implicitWidth)
                        elide: Text.ElideRight
                        text: String(msgDelegate.modelData.provider || "") + " / " + String(msgDelegate.modelData.model || "")
                        color: theme.muted
                        font.family: theme.fontFamily
                        font.pixelSize: Math.max(10, theme.fontSize - 3)
                    }
                }
            }
        }

        footer: Column {
            id: footerCol
            width: msgList.width
            readonly property bool hasTools: (client.activeTools || []).length > 0
            readonly property bool isStreaming: client.streamingText.length > 0 || client.busy
            topPadding: (hasTools || isStreaming) && root.displayMessages.length > 0 ? 10 : 0
            spacing: 10

            // Active tool execution pills
            Repeater {
                model: client.activeTools || []

                delegate: Rectangle {
                    required property var modelData
                    width: footerCol.width
                    height: toolRow.implicitHeight + 12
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

            // Live streaming response row with circular Champo avatar
            Item {
                visible: footerCol.isStreaming
                width: footerCol.width
                height: visible ? Math.max(streamBubble.height, streamAvatar.height) : 0

                Rectangle {
                    id: streamAvatar
                    anchors.left: parent.left
                    anchors.top: streamBubble.top
                    anchors.topMargin: 2
                    width: 28
                    height: 28
                    radius: 14
                    color: theme.alpha(theme.surface, 0.96)
                    border.width: 1.4
                    border.color: theme.accent

                    Image {
                        anchors.fill: parent
                        anchors.margins: 2
                        source: Qt.resolvedUrl("assets/champo-mascot.png")
                        fillMode: Image.PreserveAspectFit
                        smooth: true
                        mipmap: true
                        asynchronous: true
                        sourceSize.width: 56
                        sourceSize.height: 56
                    }
                }

                Rectangle {
                    id: streamBubble
                    anchors.left: streamAvatar.right
                    anchors.leftMargin: 8
                    anchors.right: parent.right
                    anchors.rightMargin: 16
                    height: streamCol.implicitHeight + 16
                    radius: 10
                    color: theme.alpha(theme.surface, 0.94)
                    border.width: 1
                    border.color: theme.alpha(theme.accent, 0.55)

                    Column {
                        id: streamCol
                        anchors.left: parent.left
                        anchors.right: parent.right
                        anchors.top: parent.top
                        anchors.margins: 8
                        spacing: 4

                        Text {
                            width: parent.width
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
                            width: parent.width
                            elide: Text.ElideRight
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
}
