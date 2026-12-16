import QtQuick
import QtQuick.Layouts
import Quickshell
import "MathFormat.js" as MathFormat
import "MarkdownBlocks.js" as MarkdownBlocks

// Virtualized scrollable conversation transcript with circular Champo avatars,
// structured Markdown blocks (tables, callouts, code cards, HRs), user attachment chips,
// hover copy action, inline tool pills, and a live streaming footer.
Item {
    id: root

    required property var client
    required property var theme
    property bool centeredLayout: false

    signal inspectPastedRequested(var attachment)
    signal inspectImageRequested(var attachment)

    readonly property var displayMessages: {
        var raw = client.messages || [];
        var out = [];
        for (var i = 0; i < raw.length; i++) {
            var m = raw[i];
            if (!m) continue;
            // Only display user and non-empty assistant messages in chat transcript
            var hasAtts = Array.isArray(m.attachments) && m.attachments.length > 0;
            if ((m.role === "user" && (String(m.content || "").length > 0 || hasAtts))
                || (m.role === "assistant" && String(m.content || "").length > 0)) {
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

    function copyTextToClipboard(text) {
        Quickshell.execDetached(["sh", "-c", "printf '%s' \"$1\" | wl-copy", "_", String(text || "")]);
    }

    function openFolderPath(dirPath) {
        var p = String(dirPath || "").trim();
        if (!p) return;
        Quickshell.execDetached(["xdg-open", p]);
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
        width: Math.min(parent.width - 20, root.centeredLayout ? 560 : 440)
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
        spacing: 16
        topMargin: 8
        bottomMargin: 18
        cacheBuffer: 400
        boundsBehavior: Flickable.StopAtBounds
        model: root.displayMessages

        readonly property real columnWidth: root.centeredLayout ? Math.min(width, 840) : width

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
            root.autoFollow = (originY + contentHeight - height - contentY) < 48;
        }

        delegate: Item {
            id: msgDelegate
            required property var modelData
            readonly property bool isUser: modelData.role === "user"
            readonly property bool isError: Boolean(modelData.isError)
            readonly property string rawContent: String(modelData.content || "")
            readonly property var msgAttachments: Array.isArray(modelData.attachments) ? modelData.attachments : []
            readonly property bool hasAttachments: isUser && msgAttachments.length > 0
            readonly property bool hasRich: !isUser && MarkdownBlocks.hasRichBlocks(rawContent)
            readonly property var parsedBlocks: hasRich ? MarkdownBlocks.parseBlocks(rawContent) : []
            readonly property int avatarSize: 24
            readonly property int avatarGap: 10

            property bool copiedFeedback: false

            Timer {
                id: copyResetTimer
                interval: 1600
                onTriggered: msgDelegate.copiedFeedback = false
            }

            width: ListView.view ? ListView.view.width : root.width
            height: rowContainer.height

            Item {
                id: rowContainer
                width: msgList.columnWidth
                anchors.horizontalCenter: parent.horizontalCenter
                height: Math.max(userStack.visible ? userStack.height : bubble.height, msgDelegate.isUser ? 0 : msgDelegate.avatarSize)

                readonly property real maxBubbleW: msgDelegate.isUser
                    ? Math.max(80, width * 0.82)
                    : Math.max(120, width - msgDelegate.avatarSize - msgDelegate.avatarGap - 6)
                readonly property real minBubbleW: 64

                // ==================== USER MESSAGE (ATTACHMENTS + TEXT PILL) ====================
                Column {
                    id: userStack
                    visible: msgDelegate.isUser
                    anchors.right: parent.right
                    width: Math.min(rowContainer.maxBubbleW, Math.max(
                        msgDelegate.hasAttachments ? Math.min(rowContainer.maxBubbleW, 360) : 0,
                        userTextBubble.visible ? userTextBubble.width : 0
                    ))
                    spacing: 6

                    AttachmentStrip {
                        visible: msgDelegate.hasAttachments
                        width: parent.width
                        layoutDirection: Qt.RightToLeft
                        theme: root.theme
                        attachments: msgDelegate.msgAttachments
                        editable: false
                        onInspectPastedRequested: function(idx, att) { root.inspectPastedRequested(att); }
                        onInspectImageRequested: function(att) { root.inspectImageRequested(att); }
                    }

                    Rectangle {
                        id: userTextBubble
                        visible: msgDelegate.rawContent.length > 0
                        anchors.right: parent.right
                        width: Math.min(
                            rowContainer.maxBubbleW,
                            Math.max(rowContainer.minBubbleW, Math.ceil(userMsgText.implicitWidth) + 26)
                        )
                        height: userMsgText.implicitHeight + 16
                        radius: 14
                        color: theme.alpha(theme.elevated, 0.86)
                        border.width: 1
                        border.color: theme.alpha(theme.border, 0.55)

                        TextEdit {
                            id: userMsgText
                            anchors.left: parent.left
                            anchors.right: parent.right
                            anchors.top: parent.top
                            anchors.leftMargin: 13
                            anchors.rightMargin: 13
                            anchors.topMargin: 8
                            readOnly: true
                            selectByMouse: true
                            textFormat: TextEdit.PlainText
                            wrapMode: TextEdit.Wrap
                            color: theme.fg
                            selectedTextColor: theme.bg
                            selectionColor: theme.accent
                            font.family: theme.fontFamily
                            font.pixelSize: theme.fontSize
                            text: msgDelegate.rawContent
                        }
                    }
                }

                // ==================== ASSISTANT MESSAGE ====================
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

                Rectangle {
                    id: bubble
                    visible: !msgDelegate.isUser
                    anchors.left: avatarCircle.right
                    anchors.leftMargin: msgDelegate.avatarGap
                    width: rowContainer.maxBubbleW
                    height: bubbleCol.implicitHeight + (msgDelegate.isError ? 16 : 2)
                    radius: 10
                    color: msgDelegate.isError ? theme.alpha(theme.critical, 0.14) : "transparent"
                    border.width: msgDelegate.isError ? 1 : 0
                    border.color: msgDelegate.isError ? theme.alpha(theme.critical, 0.55) : "transparent"

                    HoverHandler {
                        id: assistantHover
                    }

                    Column {
                        id: bubbleCol
                        anchors.left: parent.left
                        anchors.right: parent.right
                        anchors.top: parent.top
                        anchors.leftMargin: msgDelegate.isError ? 10 : 0
                        anchors.rightMargin: msgDelegate.isError ? 10 : 0
                        anchors.topMargin: msgDelegate.isError ? 8 : 0
                        spacing: 10

                        // Fast path for plain prose assistant messages (no code/tables/quotes/HR)
                        TextEdit {
                            id: msgText
                            visible: !msgDelegate.hasRich
                            width: parent.width
                            readOnly: true
                            selectByMouse: true
                            textFormat: TextEdit.MarkdownText
                            wrapMode: TextEdit.Wrap
                            color: theme.fg
                            selectedTextColor: theme.bg
                            selectionColor: theme.accent
                            font.family: theme.fontFamily
                            font.pixelSize: theme.fontSize
                            text: msgDelegate.hasRich ? "" : MathFormat.formatLatex(msgDelegate.rawContent)
                        }

                        // Rich structured path: prose, fenced code cards, Markdown tables, accent callouts, HRs
                        Repeater {
                            model: msgDelegate.hasRich ? msgDelegate.parsedBlocks : []

                            delegate: Item {
                                required property var modelData
                                width: bubbleCol.width
                                implicitHeight: {
                                    var t = modelData.type;
                                    if (t === "code") return codeCardLoader.implicitHeight;
                                    if (t === "table") return tableCardLoader.implicitHeight;
                                    if (t === "quote") return quoteCardLoader.implicitHeight;
                                    if (t === "hr") return 9;
                                    return proseEditLoader.implicitHeight;
                                }
                                height: implicitHeight

                                Loader {
                                    id: proseEditLoader
                                    active: modelData.type === "prose"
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

                                Loader {
                                    id: tableCardLoader
                                    active: modelData.type === "table"
                                    width: parent.width
                                    sourceComponent: MarkdownTableCard {
                                        width: parent ? parent.width : 0
                                        headers: modelData.headers || []
                                        rows: modelData.rows || []
                                        theme: root.theme
                                    }
                                }

                                Loader {
                                    id: quoteCardLoader
                                    active: modelData.type === "quote"
                                    width: parent.width
                                    sourceComponent: Rectangle {
                                        width: parent ? parent.width : 0
                                        implicitHeight: quoteEdit.implicitHeight + 16
                                        height: implicitHeight
                                        radius: 8
                                        color: theme.alpha(theme.surface, 0.78)
                                        border.width: 1
                                        border.color: theme.alpha(theme.border, 0.4)

                                        Rectangle {
                                            anchors.left: parent.left
                                            anchors.top: parent.top
                                            anchors.bottom: parent.bottom
                                            anchors.margins: 1
                                            width: 3
                                            radius: 2
                                            color: theme.accent
                                        }

                                        TextEdit {
                                            id: quoteEdit
                                            anchors.left: parent.left
                                            anchors.right: parent.right
                                            anchors.top: parent.top
                                            anchors.leftMargin: 14
                                            anchors.rightMargin: 12
                                            anchors.topMargin: 8
                                            readOnly: true
                                            selectByMouse: true
                                            textFormat: TextEdit.MarkdownText
                                            wrapMode: TextEdit.Wrap
                                            color: theme.fg
                                            selectedTextColor: theme.bg
                                            selectionColor: theme.accent
                                            font.family: theme.fontFamily
                                            font.pixelSize: Math.max(11, theme.fontSize - 1)
                                            text: MathFormat.formatLatex(String(modelData.content || ""))
                                        }
                                    }
                                }

                                Rectangle {
                                    visible: modelData.type === "hr"
                                    anchors.left: parent.left
                                    anchors.right: parent.right
                                    anchors.verticalCenter: parent.verticalCenter
                                    height: 1
                                    color: theme.alpha(theme.border, 0.45)
                                }
                            }
                        }

                        // Completed tool run pills (expandable terminal output + Open Folder action)
                        Repeater {
                            model: Array.isArray(msgDelegate.modelData.tool_runs) ? msgDelegate.modelData.tool_runs : []

                            delegate: Rectangle {
                                id: doneToolCard
                                required property var modelData
                                property bool expanded: false
                                readonly property string detailText: String(modelData.detail || "")
                                readonly property string outDir: String(modelData.output_dir || "")

                                width: bubbleCol.width
                                height: doneToolCol.implicitHeight + 12
                                radius: 8
                                color: theme.alpha(theme.surface, 0.88)
                                border.width: 1
                                border.color: modelData.status === "failed" || modelData.status === "denied" || modelData.status === "timed_out"
                                    ? theme.alpha(theme.critical, 0.55)
                                    : theme.alpha(theme.border, 0.5)

                                ColumnLayout {
                                    id: doneToolCol
                                    anchors.fill: parent
                                    anchors.margins: 6
                                    spacing: 6

                                    RowLayout {
                                        Layout.fillWidth: true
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

                                            MouseArea {
                                                anchors.fill: parent
                                                enabled: doneToolCard.detailText.length > 0
                                                cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                                                onClicked: doneToolCard.expanded = !doneToolCard.expanded
                                            }
                                        }

                                        Rectangle {
                                            visible: doneToolCard.detailText.length > 0
                                            Layout.preferredHeight: 20
                                            implicitWidth: toggleOutTxt.implicitWidth + 10
                                            radius: 5
                                            color: toggleOutMouse.containsMouse ? theme.alpha(theme.elevated, 0.95) : theme.alpha(theme.elevated, 0.55)

                                            Text {
                                                id: toggleOutTxt
                                                anchors.centerIn: parent
                                                text: doneToolCard.expanded ? "Hide output" : "Output"
                                                color: theme.muted
                                                font.family: theme.fontFamily
                                                font.pixelSize: Math.max(9, theme.fontSize - 4)
                                            }

                                            MouseArea {
                                                id: toggleOutMouse
                                                anchors.fill: parent
                                                hoverEnabled: true
                                                cursorShape: Qt.PointingHandCursor
                                                onClicked: doneToolCard.expanded = !doneToolCard.expanded
                                            }
                                        }

                                        Rectangle {
                                            visible: doneToolCard.outDir.length > 0 && modelData.status === "succeeded"
                                            Layout.preferredHeight: 20
                                            implicitWidth: openDirRow.implicitWidth + 10
                                            radius: 5
                                            color: openDirMouse.containsMouse
                                                ? theme.alpha(theme.accent, 0.25)
                                                : theme.alpha(theme.accent, 0.14)
                                            border.width: 1
                                            border.color: theme.alpha(theme.accent, 0.45)

                                            Row {
                                                id: openDirRow
                                                anchors.centerIn: parent
                                                spacing: 4

                                                Text {
                                                    text: "󰉋"
                                                    color: theme.accent
                                                    font.family: theme.fontFamily
                                                    font.pixelSize: Math.max(10, theme.fontSize - 4)
                                                }

                                                Text {
                                                    text: "Open Folder"
                                                    color: theme.fg
                                                    font.family: theme.fontFamily
                                                    font.pixelSize: Math.max(9, theme.fontSize - 4)
                                                    font.weight: Font.Medium
                                                }
                                            }

                                            MouseArea {
                                                id: openDirMouse
                                                anchors.fill: parent
                                                hoverEnabled: true
                                                cursorShape: Qt.PointingHandCursor
                                                onClicked: root.openFolderPath(doneToolCard.outDir)
                                            }
                                        }
                                    }

                                    Rectangle {
                                        visible: doneToolCard.expanded && doneToolCard.detailText.length > 0
                                        Layout.fillWidth: true
                                        Layout.preferredHeight: Math.min(200, doneToolOutEdit.implicitHeight + 12)
                                        radius: 6
                                        color: theme.alpha(theme.bg, 0.85)
                                        border.width: 1
                                        border.color: theme.alpha(theme.border, 0.4)
                                        clip: true

                                        Flickable {
                                            anchors.fill: parent
                                            anchors.margins: 6
                                            contentWidth: width
                                            contentHeight: doneToolOutEdit.implicitHeight
                                            flickableDirection: Flickable.VerticalFlick
                                            boundsBehavior: Flickable.StopAtBounds
                                            clip: true

                                            TextEdit {
                                                id: doneToolOutEdit
                                                width: parent.width
                                                readOnly: true
                                                selectByMouse: true
                                                wrapMode: TextEdit.Wrap
                                                text: doneToolCard.detailText
                                                color: theme.muted
                                                selectedTextColor: theme.bg
                                                selectionColor: theme.accent
                                                font.family: theme.monoFontFamily || "JetBrains Mono"
                                                font.pixelSize: Math.max(10, theme.fontSize - 3)
                                            }
                                        }
                                    }
                                }
                            }
                        }

                        // Metadata + Copy button footer
                        RowLayout {
                            width: parent.width
                            spacing: 8
                            visible: Boolean(msgDelegate.modelData.model) || msgDelegate.rawContent.length > 0

                            Text {
                                visible: Boolean(msgDelegate.modelData.model)
                                Layout.maximumWidth: parent.width - 70
                                elide: Text.ElideRight
                                text: String(msgDelegate.modelData.provider || "")
                                    + " · " + String(msgDelegate.modelData.model || "")
                                    + root.formatTimingSuffix(msgDelegate.modelData.elapsed_ms, msgDelegate.modelData.ttft_ms)
                                color: theme.muted
                                opacity: 0.68
                                font.family: theme.fontFamily
                                font.pixelSize: Math.max(10, theme.fontSize - 3)
                            }

                            Rectangle {
                                visible: msgDelegate.rawContent.length > 0
                                opacity: (assistantHover.hovered || copyBtnMouse.containsMouse || msgDelegate.copiedFeedback) ? 1.0 : 0.68
                                Layout.preferredHeight: 20
                                implicitWidth: copyBtnRow.implicitWidth + 10
                                radius: 5
                                color: copyBtnMouse.containsMouse
                                    ? theme.alpha(theme.elevated, 0.9)
                                    : "transparent"

                                Row {
                                    id: copyBtnRow
                                    anchors.centerIn: parent
                                    spacing: 4

                                    Text {
                                        text: msgDelegate.copiedFeedback ? "✓" : "󰆏"
                                        color: msgDelegate.copiedFeedback ? "#68b684" : theme.muted
                                        font.family: theme.fontFamily
                                        font.pixelSize: Math.max(10, theme.fontSize - 3)
                                    }

                                    Text {
                                        text: msgDelegate.copiedFeedback ? "Copied" : "Copy"
                                        color: msgDelegate.copiedFeedback ? "#68b684" : theme.muted
                                        font.family: theme.fontFamily
                                        font.pixelSize: Math.max(9, theme.fontSize - 4)
                                    }
                                }

                                MouseArea {
                                    id: copyBtnMouse
                                    anchors.fill: parent
                                    hoverEnabled: true
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: {
                                        root.copyTextToClipboard(msgDelegate.rawContent);
                                        msgDelegate.copiedFeedback = true;
                                        copyResetTimer.restart();
                                    }
                                }
                            }

                            Item { Layout.fillWidth: true }
                        }
                    }
                }
            }
        }

        footer: Item {
            width: msgList.width
            height: footerCol.implicitHeight

            Column {
                id: footerCol
                width: msgList.columnWidth
                anchors.horizontalCenter: parent.horizontalCenter
                readonly property bool hasTools: (client.activeTools || []).length > 0
                readonly property bool isStreaming: client.streamingText.length > 0 || client.busy
                topPadding: (hasTools || isStreaming) && root.displayMessages.length > 0 ? 12 : 0
                spacing: 10

                // Active tool execution pills (expandable output + Open Folder)
                Repeater {
                    model: client.activeTools || []

                    delegate: Rectangle {
                        id: liveToolCard
                        required property var modelData
                        property bool expanded: false
                        readonly property string detailText: String(modelData.detail || "")
                        readonly property string outDir: String(modelData.output_dir || "")

                        width: footerCol.width
                        height: toolCol.implicitHeight + 12
                        radius: 8
                        color: theme.alpha(theme.surface, 0.85)
                        border.width: 1
                        border.color: modelData.status === "failed" || modelData.status === "denied" || modelData.status === "timed_out"
                            ? theme.alpha(theme.critical, 0.65)
                            : (modelData.tier === 2 ? theme.alpha(theme.warning, 0.7) : theme.alpha(theme.border, 0.5))

                        ColumnLayout {
                            id: toolCol
                            anchors.fill: parent
                            anchors.margins: 6
                            spacing: 6

                            RowLayout {
                                Layout.fillWidth: true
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

                                Rectangle {
                                    visible: liveToolCard.detailText.length > 0
                                    Layout.preferredHeight: 20
                                    implicitWidth: liveToggleTxt.implicitWidth + 10
                                    radius: 5
                                    color: liveToggleMouse.containsMouse ? theme.alpha(theme.elevated, 0.95) : theme.alpha(theme.elevated, 0.55)

                                    Text {
                                        id: liveToggleTxt
                                        anchors.centerIn: parent
                                        text: liveToolCard.expanded ? "Hide" : "Output"
                                        color: theme.muted
                                        font.family: theme.fontFamily
                                        font.pixelSize: Math.max(9, theme.fontSize - 4)
                                    }

                                    MouseArea {
                                        id: liveToggleMouse
                                        anchors.fill: parent
                                        hoverEnabled: true
                                        cursorShape: Qt.PointingHandCursor
                                        onClicked: liveToolCard.expanded = !liveToolCard.expanded
                                    }
                                }

                                Rectangle {
                                    visible: liveToolCard.outDir.length > 0 && modelData.status === "succeeded"
                                    Layout.preferredHeight: 20
                                    implicitWidth: liveOpenTxt.implicitWidth + 12
                                    radius: 5
                                    color: liveOpenMouse.containsMouse ? theme.alpha(theme.accent, 0.25) : theme.alpha(theme.accent, 0.14)
                                    border.width: 1
                                    border.color: theme.alpha(theme.accent, 0.45)

                                    Text {
                                        id: liveOpenTxt
                                        anchors.centerIn: parent
                                        text: "󰉋 Open Folder"
                                        color: theme.fg
                                        font.family: theme.fontFamily
                                        font.pixelSize: Math.max(9, theme.fontSize - 4)
                                    }

                                    MouseArea {
                                        id: liveOpenMouse
                                        anchors.fill: parent
                                        hoverEnabled: true
                                        cursorShape: Qt.PointingHandCursor
                                        onClicked: root.openFolderPath(liveToolCard.outDir)
                                    }
                                }
                            }

                            Rectangle {
                                visible: liveToolCard.expanded && liveToolCard.detailText.length > 0
                                Layout.fillWidth: true
                                Layout.preferredHeight: Math.min(180, liveToolOutEdit.implicitHeight + 12)
                                radius: 6
                                color: theme.alpha(theme.bg, 0.85)
                                border.width: 1
                                border.color: theme.alpha(theme.border, 0.4)
                                clip: true

                                Flickable {
                                    anchors.fill: parent
                                    anchors.margins: 6
                                    contentWidth: width
                                    contentHeight: liveToolOutEdit.implicitHeight
                                    flickableDirection: Flickable.VerticalFlick
                                    boundsBehavior: Flickable.StopAtBounds
                                    clip: true

                                    TextEdit {
                                        id: liveToolOutEdit
                                        width: parent.width
                                        readOnly: true
                                        selectByMouse: true
                                        wrapMode: TextEdit.Wrap
                                        text: liveToolCard.detailText
                                        color: theme.muted
                                        selectedTextColor: theme.bg
                                        selectionColor: theme.accent
                                        font.family: theme.monoFontFamily || "JetBrains Mono"
                                        font.pixelSize: Math.max(10, theme.fontSize - 3)
                                    }
                                }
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
                            spacing: 10

                            readonly property bool streamHasRich: MarkdownBlocks.hasRichBlocks(client.streamingText)
                            readonly property var streamBlocks: streamHasRich ? MarkdownBlocks.parseBlocks(client.streamingText) : []

                            Text {
                                visible: !streamCol.streamHasRich
                                width: parent.width
                                wrapMode: Text.Wrap
                                color: theme.fg
                                font.family: theme.fontFamily
                                font.pixelSize: theme.fontSize
                                textFormat: Text.MarkdownText
                                text: streamCol.streamHasRich ? "" : MathFormat.formatLatex(client.streamingText)
                            }

                            Repeater {
                                model: streamCol.streamHasRich ? streamCol.streamBlocks : []

                                delegate: Item {
                                    required property var modelData
                                    width: streamCol.width
                                    implicitHeight: {
                                        var t = modelData.type;
                                        if (t === "code") return streamCodeLoader.implicitHeight;
                                        if (t === "table") return streamTableLoader.implicitHeight;
                                        if (t === "quote") return streamQuoteLoader.implicitHeight;
                                        if (t === "hr") return 9;
                                        return streamProseLoader.implicitHeight;
                                    }
                                    height: implicitHeight

                                    Loader {
                                        id: streamProseLoader
                                        active: modelData.type === "prose"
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

                                    Loader {
                                        id: streamTableLoader
                                        active: modelData.type === "table"
                                        width: parent.width
                                        sourceComponent: MarkdownTableCard {
                                            width: parent ? parent.width : 0
                                            headers: modelData.headers || []
                                            rows: modelData.rows || []
                                            theme: root.theme
                                        }
                                    }

                                    Loader {
                                        id: streamQuoteLoader
                                        active: modelData.type === "quote"
                                        width: parent.width
                                        sourceComponent: Rectangle {
                                            width: parent ? parent.width : 0
                                            implicitHeight: streamQuoteTxt.implicitHeight + 16
                                            height: implicitHeight
                                            radius: 8
                                            color: theme.alpha(theme.surface, 0.78)
                                            border.width: 1
                                            border.color: theme.alpha(theme.border, 0.4)

                                            Rectangle {
                                                anchors.left: parent.left
                                                anchors.top: parent.top
                                                anchors.bottom: parent.bottom
                                                anchors.margins: 1
                                                width: 3
                                                radius: 2
                                                color: theme.accent
                                            }

                                            Text {
                                                id: streamQuoteTxt
                                                anchors.left: parent.left
                                                anchors.right: parent.right
                                                anchors.top: parent.top
                                                anchors.leftMargin: 14
                                                anchors.rightMargin: 12
                                                anchors.topMargin: 8
                                                wrapMode: Text.Wrap
                                                textFormat: Text.MarkdownText
                                                color: theme.fg
                                                font.family: theme.fontFamily
                                                font.pixelSize: Math.max(11, theme.fontSize - 1)
                                                text: MathFormat.formatLatex(String(modelData.content || ""))
                                            }
                                        }
                                    }

                                    Rectangle {
                                        visible: modelData.type === "hr"
                                        anchors.left: parent.left
                                        anchors.right: parent.right
                                        anchors.verticalCenter: parent.verticalCenter
                                        height: 1
                                        color: theme.alpha(theme.border, 0.45)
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
}
