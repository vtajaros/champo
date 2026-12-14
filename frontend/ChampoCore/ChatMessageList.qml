import QtQuick
import QtQuick.Layouts
import "MathFormat.js" as MathFormat
import "CodeFormat.js" as CodeFormat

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

    function formatSeconds(ms) {
        var v = Number(ms || 0);
        if (v <= 0) return "";
        if (v >= 60000) {
            var totalSec = Math.round(v / 1000);
            var mins = Math.floor(totalSec / 60);
            var remSec = totalSec % 60;
            return mins + "m " + remSec + "s";
        }
        return (Math.max(100, v) / 1000.0).toFixed(1) + "s";
    }

    function formatTimingSuffix(elapsedMs, ttftMs) {
        var el = Number(elapsedMs || 0);
        var ttft = Number(ttftMs || 0);
        if (el <= 0) return "";
        if (ttft >= 1500 && ttft < el + 200) {
            return " · Thought " + formatSeconds(ttft) + " · " + formatSeconds(el);
        }
        return " · " + formatSeconds(el);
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
            voiceLevel: client.ttsLevel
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
        spacing: 14
        topMargin: 4
        bottomMargin: 16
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
            readonly property bool isError: Boolean(modelData.isError)
            readonly property string rawContent: String(modelData.content || "")
            readonly property bool containsCode: !isUser && CodeFormat.hasCodeBlock(rawContent)
            readonly property var parsedBlocks: containsCode ? CodeFormat.splitMarkdownBlocks(rawContent) : []
            readonly property int avatarSize: 24
            readonly property int avatarGap: 10
            readonly property real maxBubbleW: isUser
                ? Math.max(80, width * 0.82)
                : Math.max(120, width - avatarSize - avatarGap - 6)
            readonly property real minBubbleW: 64

            width: ListView.view ? ListView.view.width : root.width
            height: Math.max(bubble.height, isUser ? 0 : avatarSize)

            // Circular Champo avatar top-aligned beside assistant messages
            Rectangle {
                id: avatarCircle
                visible: !msgDelegate.isUser
                anchors.left: parent.left
                anchors.top: bubble.top
                anchors.topMargin: msgDelegate.isError ? 6 : 1
                width: msgDelegate.avatarSize
                height: msgDelegate.avatarSize
                radius: width / 2
                color: theme.alpha(theme.surface, 0.96)
                border.width: 1
                border.color: msgDelegate.isError
                    ? theme.alpha(theme.critical, 0.7)
                    : theme.alpha(theme.border, 0.65)

                Image {
                    anchors.fill: parent
                    anchors.margins: 2
                    source: Qt.resolvedUrl("assets/champo-mascot.png")
                    fillMode: Image.PreserveAspectFit
                    smooth: true
                    mipmap: true
                    asynchronous: true
                    sourceSize.width: 48
                    sourceSize.height: 48
                }
            }

            // User messages: sleek right-aligned pill.
            // Assistant messages: borderless editorial column (only errors get a tinted card).
            Rectangle {
                id: bubble
                anchors.right: msgDelegate.isUser ? parent.right : undefined
                anchors.left: msgDelegate.isUser ? undefined : avatarCircle.right
                anchors.leftMargin: msgDelegate.isUser ? 0 : msgDelegate.avatarGap
                width: msgDelegate.isUser
                    ? Math.min(
                        msgDelegate.maxBubbleW,
                        Math.max(msgDelegate.minBubbleW, Math.ceil(msgText.implicitWidth) + 26)
                    )
                    : msgDelegate.maxBubbleW
                height: bubbleCol.implicitHeight + (msgDelegate.isUser ? 16 : (msgDelegate.isError ? 16 : 2))
                radius: msgDelegate.isUser ? 14 : 10
                color: msgDelegate.isUser
                    ? theme.alpha(theme.elevated, 0.82)
                    : (msgDelegate.isError
                        ? theme.alpha(theme.critical, 0.14)
                        : "transparent")
                border.width: (msgDelegate.isUser || msgDelegate.isError) ? 1 : 0
                border.color: msgDelegate.isUser
                    ? theme.alpha(theme.border, 0.5)
                    : (msgDelegate.isError
                        ? theme.alpha(theme.critical, 0.55)
                        : "transparent")

                Column {
                    id: bubbleCol
                    anchors.left: parent.left
                    anchors.right: parent.right
                    anchors.top: parent.top
                    anchors.leftMargin: msgDelegate.isUser ? 13 : (msgDelegate.isError ? 10 : 0)
                    anchors.rightMargin: msgDelegate.isUser ? 13 : (msgDelegate.isError ? 10 : 0)
                    anchors.topMargin: (msgDelegate.isUser || msgDelegate.isError) ? 8 : 0
                    spacing: 8

                    // Fast path for user messages and plain prose assistant messages (no code fences)
                    TextEdit {
                        id: msgText
                        visible: !msgDelegate.containsCode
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
                        text: msgDelegate.containsCode
                            ? ""
                            : (msgDelegate.isUser
                                ? msgDelegate.rawContent
                                : MathFormat.formatLatex(msgDelegate.rawContent))
                    }

                    // Rich path for assistant messages containing fenced code blocks
                    Repeater {
                        model: msgDelegate.containsCode ? msgDelegate.parsedBlocks : []

                        delegate: Item {
                            required property var modelData
                            width: bubbleCol.width
                            implicitHeight: modelData.type === "code" ? codeCardLoader.implicitHeight : proseEditLoader.implicitHeight
                            height: implicitHeight

                            Loader {
                                id: proseEditLoader
                                active: modelData.type !== "code"
                                width: parent.width
                                sourceComponent: TextEdit {
                                    width: parent ? parent.width : 0
                                    readOnly: true
                                    selectByMouse: true
                                    textFormat: TextEdit.MarkdownText
                                    wrapMode: TextEdit.Wrap
                                    color: theme.fg
                                    selectedTextColor: theme.bg
                                    selectionColor: theme.accent
                                    font.family: theme.fontFamily
                                    font.pixelSize: theme.fontSize
                                    text: MathFormat.formatLatex(String(modelData.content || ""))
                                }
                            }

                            Loader {
                                id: codeCardLoader
                                active: modelData.type === "code"
                                width: parent.width
                                sourceComponent: CodeBlockCard {
                                    width: parent ? parent.width : 0
                                    code: String(modelData.code || "")
                                    language: String(modelData.lang || "")
                                    closed: Boolean(modelData.closed)
                                    theme: root.theme
                                }
                            }
                        }
                    }

                    Text {
                        id: metaText
                        visible: !msgDelegate.isUser && Boolean(msgDelegate.modelData.model)
                        width: Math.min(parent.width, implicitWidth)
                        elide: Text.ElideRight
                        text: String(msgDelegate.modelData.provider || "")
                            + " · " + String(msgDelegate.modelData.model || "")
                            + root.formatTimingSuffix(msgDelegate.modelData.elapsed_ms, msgDelegate.modelData.ttft_ms)
                        color: theme.muted
                        opacity: 0.68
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
                    anchors.topMargin: 1
                    width: 24
                    height: 24
                    radius: 12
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
                        sourceSize.width: 48
                        sourceSize.height: 48
                    }
                }

                Rectangle {
                    id: streamBubble
                    readonly property bool isTypingOnly: client.streamingText.length === 0
                    anchors.left: streamAvatar.right
                    anchors.leftMargin: 10
                    width: isTypingOnly ? Math.max(54, typingDotsRow.implicitWidth + 20) : Math.max(80, parent.width - streamAvatar.width - 16)
                    height: isTypingOnly ? 26 : (streamCol.implicitHeight + 2)
                    radius: isTypingOnly ? 13 : 0
                    color: isTypingOnly ? theme.alpha(theme.elevated, 0.72) : "transparent"
                    border.width: isTypingOnly ? 1 : 0
                    border.color: isTypingOnly ? theme.alpha(theme.border, 0.5) : "transparent"

                    // Instagram / Messenger-style animated '• • •' typing pill before first token arrives
                    Row {
                        id: typingDotsRow
                        visible: streamBubble.isTypingOnly
                        anchors.centerIn: parent
                        spacing: 5

                        Repeater {
                            model: 3
                            delegate: Item {
                                required property int index
                                width: 6
                                height: 6

                                Rectangle {
                                    id: chatDot
                                    width: 6
                                    height: 6
                                    radius: 3
                                    color: theme.muted
                                    opacity: 0.4
                                    y: 0

                                    SequentialAnimation {
                                        loops: Animation.Infinite
                                        running: typingDotsRow.visible && footerCol.isStreaming
                                        PauseAnimation { duration: index * 140 }
                                        ParallelAnimation {
                                            NumberAnimation { target: chatDot; property: "y"; to: -3; duration: 220; easing.type: Easing.OutQuad }
                                            NumberAnimation { target: chatDot; property: "opacity"; to: 1.0; duration: 220; easing.type: Easing.OutQuad }
                                        }
                                        ParallelAnimation {
                                            NumberAnimation { target: chatDot; property: "y"; to: 0; duration: 220; easing.type: Easing.InQuad }
                                            NumberAnimation { target: chatDot; property: "opacity"; to: 0.4; duration: 220; easing.type: Easing.InQuad }
                                        }
                                        PauseAnimation { duration: (2 - index) * 140 + 220 }
                                    }
                                }
                            }
                        }

                        Text {
                            visible: client.liveElapsedMs >= 1000
                            text: root.formatSeconds(client.liveElapsedMs)
                            color: theme.muted
                            font.family: theme.fontFamily
                            font.pixelSize: Math.max(9, theme.fontSize - 3)
                            anchors.verticalCenter: parent.verticalCenter
                            leftPadding: 4
                        }
                    }

                    Column {
                        id: streamCol
                        visible: !streamBubble.isTypingOnly
                        anchors.left: parent.left
                        anchors.right: parent.right
                        anchors.top: parent.top
                        spacing: 8

                        readonly property bool streamHasCode: CodeFormat.hasCodeBlock(client.streamingText)
                        readonly property var streamBlocks: streamHasCode ? CodeFormat.splitMarkdownBlocks(client.streamingText) : []

                        Text {
                            visible: !streamCol.streamHasCode
                            width: parent.width
                            wrapMode: Text.Wrap
                            color: theme.fg
                            font.family: theme.fontFamily
                            font.pixelSize: theme.fontSize
                            textFormat: Text.MarkdownText
                            text: streamCol.streamHasCode ? "" : MathFormat.formatLatex(client.streamingText)
                        }

                        Repeater {
                            model: streamCol.streamHasCode ? streamCol.streamBlocks : []

                            delegate: Item {
                                required property var modelData
                                width: streamCol.width
                                implicitHeight: modelData.type === "code" ? streamCodeLoader.implicitHeight : streamProseLoader.implicitHeight
                                height: implicitHeight

                                Loader {
                                    id: streamProseLoader
                                    active: modelData.type !== "code"
                                    width: parent.width
                                    sourceComponent: Text {
                                        width: parent ? parent.width : 0
                                        wrapMode: Text.Wrap
                                        color: theme.fg
                                        font.family: theme.fontFamily
                                        font.pixelSize: theme.fontSize
                                        textFormat: Text.MarkdownText
                                        text: MathFormat.formatLatex(String(modelData.content || ""))
                                    }
                                }

                                Loader {
                                    id: streamCodeLoader
                                    active: modelData.type === "code"
                                    width: parent.width
                                    sourceComponent: CodeBlockCard {
                                        width: parent ? parent.width : 0
                                        code: String(modelData.code || "")
                                        language: String(modelData.lang || "")
                                        closed: Boolean(modelData.closed)
                                        theme: root.theme
                                    }
                                }
                            }
                        }

                        Text {
                            visible: client.streamingModel.length > 0
                            width: parent.width
                            elide: Text.ElideRight
                            text: client.streamingProvider
                                + " · " + client.streamingModel
                                + root.formatTimingSuffix(
                                    client.liveElapsedMs,
                                    (client.turnStartedMs > 0 && client.turnFirstTokenMs >= client.turnStartedMs)
                                        ? (client.turnFirstTokenMs - client.turnStartedMs)
                                        : 0
                                )
                            color: theme.muted
                            opacity: 0.68
                            font.family: theme.fontFamily
                            font.pixelSize: Math.max(10, theme.fontSize - 3)
                        }
                    }
                }
            }
        }
    }
}
