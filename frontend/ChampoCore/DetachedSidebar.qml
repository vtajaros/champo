import QtQuick
import QtQuick.Layouts

// Antigravity-inspired collapsible left sidebar for detached ChampoWindow.
// Houses "+ New Conversation", live conversation search, scrollable history list
// with relative timestamps, and Settings pinned to the bottom.
Rectangle {
    id: root

    required property var client
    required property var theme
    property bool settingsOpen: false
    property string searchQuery: ""
    property string editingSessionId: ""
    property string editingTitle: ""

    function startRename(sessionObj) {
        if (!sessionObj) return;
        root.editingSessionId = String(sessionObj.id || "");
        root.editingTitle = (sessionObj.title && String(sessionObj.title).length > 0)
            ? String(sessionObj.title)
            : String(sessionObj.id || "");
    }

    function commitRename() {
        var sid = root.editingSessionId;
        var nextTitle = String(root.editingTitle || "").trim();
        root.editingSessionId = "";
        root.editingTitle = "";
        if (sid.length > 0 && nextTitle.length > 0) {
            client.renameSession(sid, nextTitle);
        }
    }

    function cancelRename() {
        root.editingSessionId = "";
        root.editingTitle = "";
    }

    signal collapseRequested()
    signal settingsToggled()

    color: theme.shellBg
    clip: true

    readonly property var filteredSessions: {
        var raw = client.sessions || [];
        var q = String(root.searchQuery || "").trim().toLowerCase();
        var out = [];
        for (var i = 0; i < raw.length; i++) {
            var s = raw[i];
            if (!s) continue;
            // Hide empty 0-message sessions so fresh startup chats don't clutter History
            var mc = Number(s.message_count !== undefined ? s.message_count : 1);
            if (mc <= 0) continue;
            if (q.length > 0) {
                var title = String(s.title || s.id || "").toLowerCase();
                if (title.indexOf(q) === -1) continue;
            }
            out.push(s);
        }
        return out;
    }

    function formatRelativeTime(ms) {
        var ts = Number(ms || 0);
        if (ts <= 0) return "";
        var diffSec = Math.max(0, Math.floor((Date.now() - ts) / 1000));
        if (diffSec < 60) return "now";
        var mins = Math.floor(diffSec / 60);
        if (mins < 60) return mins + "m";
        var hrs = Math.floor(mins / 60);
        if (hrs < 24) return hrs + "h";
        var days = Math.floor(hrs / 24);
        if (days < 30) return days + "d";
        var mos = Math.floor(days / 30);
        return mos + "mo";
    }

    onVisibleChanged: {
        if (visible && client && client.connected) {
            client.fetchSessions(60);
        }
    }

    Connections {
        target: client
        function onConnectedChanged() {
            if (client.connected && root.visible) {
                client.fetchSessions(60);
            }
        }
        function onSessionIdChanged() {
            if (client.connected && root.visible) {
                client.fetchSessions(60);
            }
        }
        function onTurnCompleted() {
            if (client.connected && root.visible) {
                client.fetchSessions(60);
            }
        }
    }

    // Right hairline border separating sidebar from main chat canvas
    Rectangle {
        anchors.top: parent.top
        anchors.bottom: parent.bottom
        anchors.right: parent.right
        width: 1
        color: theme.alpha(theme.border, 0.6)
    }

    ColumnLayout {
        anchors.fill: parent
        anchors.leftMargin: 12
        anchors.rightMargin: 13
        anchors.topMargin: 14
        anchors.bottomMargin: 12
        spacing: 10

        // Top row: Mascot + Brand + Collapse button
        RowLayout {
            Layout.fillWidth: true
            spacing: 9

            ChampoMascot {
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

            Text {
                text: "Champo"
                color: theme.fg
                font.family: theme.fontFamily
                font.pixelSize: theme.fontSize + 2
                font.weight: Font.DemiBold
                Layout.fillWidth: true
            }

            Rectangle {
                Layout.preferredWidth: 30
                Layout.preferredHeight: 30
                radius: 7
                color: collapseMouse.containsMouse ? theme.alpha(theme.elevated, 0.9) : "transparent"

                Text {
                    anchors.centerIn: parent
                    text: "󰞓"
                    color: collapseMouse.containsMouse ? theme.fg : theme.muted
                    font.family: theme.fontFamily
                    font.pixelSize: Math.max(14, theme.fontSize + 1)
                }

                MouseArea {
                    id: collapseMouse
                    anchors.fill: parent
                    hoverEnabled: true
                    cursorShape: Qt.PointingHandCursor
                    onClicked: root.collapseRequested()
                }
            }
        }

        // "+ New Conversation" primary sidebar action (Antigravity proportions)
        Rectangle {
            Layout.fillWidth: true
            Layout.preferredHeight: 40
            radius: 9
            color: newConvMouse.containsMouse
                ? theme.alpha(theme.elevated, 0.98)
                : theme.alpha(theme.surface, 0.94)
            border.width: 1
            border.color: newConvMouse.containsMouse
                ? theme.alpha(theme.accent, 0.45)
                : theme.alpha(theme.border, 0.7)
            opacity: (!client.connected || client.busy) ? 0.5 : 1.0

            RowLayout {
                anchors.fill: parent
                anchors.leftMargin: 12
                anchors.rightMargin: 12
                spacing: 9

                Text {
                    text: "+"
                    color: theme.accent
                    font.family: theme.fontFamily
                    font.pixelSize: theme.fontSize + 3
                    font.weight: Font.Medium
                }

                Text {
                    text: "New Conversation"
                    color: theme.fg
                    font.family: theme.fontFamily
                    font.pixelSize: Math.max(12, theme.fontSize - 1)
                    font.weight: Font.Medium
                    Layout.fillWidth: true
                }
            }

            MouseArea {
                id: newConvMouse
                anchors.fill: parent
                hoverEnabled: true
                enabled: client.connected && !client.busy
                cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                onClicked: client.resetChat()
            }
        }

        // Search conversations input (Antigravity-style instant filter)
        Rectangle {
            Layout.fillWidth: true
            Layout.preferredHeight: 34
            radius: 8
            color: theme.alpha(theme.bg, 0.65)
            border.width: 1
            border.color: searchInput.activeFocus
                ? theme.alpha(theme.accent, 0.55)
                : theme.alpha(theme.border, 0.45)

            RowLayout {
                anchors.fill: parent
                anchors.leftMargin: 10
                anchors.rightMargin: 8
                spacing: 7

                Text {
                    text: "󰍉"
                    color: searchInput.activeFocus ? theme.accent : theme.muted
                    font.family: theme.fontFamily
                    font.pixelSize: Math.max(12, theme.fontSize - 1)
                }

                Item {
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    clip: true

                    Text {
                        anchors.verticalCenter: parent.verticalCenter
                        visible: searchInput.text.length === 0
                        text: "Search conversations…"
                        color: theme.muted
                        opacity: 0.72
                        font.family: theme.fontFamily
                        font.pixelSize: Math.max(11, theme.fontSize - 2)
                    }

                    TextInput {
                        id: searchInput
                        anchors.fill: parent
                        verticalAlignment: TextInput.AlignVCenter
                        color: theme.fg
                        selectionColor: theme.accent
                        selectedTextColor: theme.bg
                        font.family: theme.fontFamily
                        font.pixelSize: Math.max(11, theme.fontSize - 2)
                        text: root.searchQuery
                        onTextChanged: root.searchQuery = text
                        Keys.onEscapePressed: {
                            text = "";
                            focus = false;
                        }
                    }
                }

                Text {
                    visible: root.searchQuery.length > 0
                    text: "✕"
                    color: theme.muted
                    font.family: theme.fontFamily
                    font.pixelSize: Math.max(10, theme.fontSize - 4)

                    MouseArea {
                        anchors.fill: parent
                        anchors.margins: -4
                        cursorShape: Qt.PointingHandCursor
                        onClicked: {
                            searchInput.text = "";
                            root.searchQuery = "";
                        }
                    }
                }
            }
        }

        // Section header
        RowLayout {
            Layout.fillWidth: true
            Layout.topMargin: 2
            spacing: 6

            Text {
                text: root.searchQuery.length > 0 ? "Matches" : "Conversations"
                color: theme.muted
                font.family: theme.fontFamily
                font.pixelSize: Math.max(11, theme.fontSize - 3)
                font.weight: Font.Medium
                Layout.fillWidth: true
            }

            Text {
                visible: root.filteredSessions.length > 0
                text: String(root.filteredSessions.length)
                color: theme.muted
                opacity: 0.7
                font.family: theme.fontFamily
                font.pixelSize: Math.max(10, theme.fontSize - 4)
            }
        }

        // Scrollable conversation history list
        Item {
            Layout.fillWidth: true
            Layout.fillHeight: true

            Text {
                visible: root.filteredSessions.length === 0
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.top: parent.top
                anchors.topMargin: 8
                text: root.searchQuery.length > 0
                    ? "No conversations match \"" + root.searchQuery + "\"."
                    : "No saved conversations yet."
                color: theme.muted
                opacity: 0.75
                font.family: theme.fontFamily
                font.pixelSize: Math.max(12, theme.fontSize - 2)
                wrapMode: Text.Wrap
            }

            ListView {
                id: sessionList
                anchors.fill: parent
                visible: root.filteredSessions.length > 0
                clip: true
                spacing: 3
                boundsBehavior: Flickable.StopAtBounds
                model: root.filteredSessions

                delegate: Rectangle {
                    id: sessionRow
                    required property var modelData
                    readonly property bool isCurrent: modelData.id === client.sessionId
                    readonly property bool isPinned: Boolean(modelData.is_pinned)
                    readonly property bool isEditing: root.editingSessionId === modelData.id
                    readonly property bool hovered: rowMouse.containsMouse || pinMouse.containsMouse || renameMouse.containsMouse || delMouse.containsMouse

                    width: sessionList.width
                    height: 38
                    radius: 8
                    color: isEditing
                        ? theme.alpha(theme.elevated, 0.98)
                        : (isCurrent
                            ? theme.alpha(theme.elevated, 0.95)
                            : (hovered ? theme.alpha(theme.surface, 0.88) : "transparent"))
                    border.width: (isCurrent || isEditing) ? 1 : 0
                    border.color: isEditing ? theme.alpha(theme.accent, 0.65) : theme.alpha(theme.border, 0.65)

                    RowLayout {
                        anchors.fill: parent
                        anchors.leftMargin: 10
                        anchors.rightMargin: 6
                        spacing: 5

                        // Pinned indicator icon (always visible when pinned and not editing)
                        Text {
                            visible: sessionRow.isPinned && !sessionRow.isEditing
                            text: "󰐃"
                            color: theme.accent
                            font.family: theme.fontFamily
                            font.pixelSize: Math.max(10, theme.fontSize - 3)
                        }

                        // Normal title display
                        Text {
                            visible: !sessionRow.isEditing
                            Layout.fillWidth: true
                            elide: Text.ElideRight
                            text: (modelData.title && String(modelData.title).length > 0)
                                ? String(modelData.title)
                                : String(modelData.id)
                            color: isCurrent ? theme.fg : (sessionRow.hovered ? theme.fg : theme.muted)
                            font.family: theme.fontFamily
                            font.pixelSize: Math.max(12, theme.fontSize - 1)
                            font.weight: isCurrent ? Font.Medium : Font.Normal
                        }

                        // Inline rename input (Enter saves, Esc cancels)
                        TextInput {
                            id: renameInput
                            visible: sessionRow.isEditing
                            Layout.fillWidth: true
                            clip: true
                            color: theme.fg
                            selectionColor: theme.accent
                            selectedTextColor: theme.bg
                            font.family: theme.fontFamily
                            font.pixelSize: Math.max(12, theme.fontSize - 1)
                            text: sessionRow.isEditing ? root.editingTitle : ""
                            onTextChanged: {
                                if (sessionRow.isEditing) root.editingTitle = text;
                            }
                            onVisibleChanged: {
                                if (visible) {
                                    Qt.callLater(function() {
                                        renameInput.forceActiveFocus();
                                        renameInput.selectAll();
                                    });
                                }
                            }
                            Keys.onReturnPressed: root.commitRename()
                            Keys.onEnterPressed: root.commitRename()
                            Keys.onEscapePressed: root.cancelRename()
                        }

                        // Relative timestamp (hidden on hover or while editing)
                        Text {
                            visible: !sessionRow.hovered && !sessionRow.isEditing
                            text: root.formatRelativeTime(modelData.updated_at_ms || modelData.created_at_ms)
                            color: theme.muted
                            opacity: 0.65
                            font.family: theme.fontFamily
                            font.pixelSize: Math.max(10, theme.fontSize - 3)
                        }

                        // Save checkmark while editing
                        Rectangle {
                            visible: sessionRow.isEditing
                            Layout.preferredWidth: 22
                            Layout.preferredHeight: 22
                            radius: 5
                            color: saveRenMouse.containsMouse ? theme.alpha(theme.accent, 0.25) : "transparent"

                            Text {
                                anchors.centerIn: parent
                                text: "✓"
                                color: theme.accent
                                font.family: theme.fontFamily
                                font.pixelSize: Math.max(11, theme.fontSize - 3)
                                font.weight: Font.Bold
                            }

                            MouseArea {
                                id: saveRenMouse
                                anchors.fill: parent
                                hoverEnabled: true
                                cursorShape: Qt.PointingHandCursor
                                onClicked: function(mouse) {
                                    mouse.accepted = true;
                                    root.commitRename();
                                }
                            }
                        }

                        // Hover action 1: Pin / Unpin
                        Rectangle {
                            visible: sessionRow.hovered && !sessionRow.isEditing
                            Layout.preferredWidth: 22
                            Layout.preferredHeight: 22
                            radius: 5
                            color: pinMouse.containsMouse ? theme.alpha(theme.accent, 0.22) : "transparent"

                            Text {
                                anchors.centerIn: parent
                                text: "󰐃"
                                color: sessionRow.isPinned || pinMouse.containsMouse ? theme.accent : theme.muted
                                font.family: theme.fontFamily
                                font.pixelSize: Math.max(10, theme.fontSize - 3)
                            }

                            MouseArea {
                                id: pinMouse
                                anchors.fill: parent
                                hoverEnabled: true
                                enabled: client.connected
                                cursorShape: Qt.PointingHandCursor
                                onClicked: function(mouse) {
                                    mouse.accepted = true;
                                    client.pinSession(modelData.id, !sessionRow.isPinned);
                                }
                            }
                        }

                        // Hover action 2: Rename
                        Rectangle {
                            visible: sessionRow.hovered && !sessionRow.isEditing
                            Layout.preferredWidth: 22
                            Layout.preferredHeight: 22
                            radius: 5
                            color: renameMouse.containsMouse ? theme.alpha(theme.elevated, 0.95) : "transparent"

                            Text {
                                anchors.centerIn: parent
                                text: "󰏫"
                                color: renameMouse.containsMouse ? theme.fg : theme.muted
                                font.family: theme.fontFamily
                                font.pixelSize: Math.max(10, theme.fontSize - 3)
                            }

                            MouseArea {
                                id: renameMouse
                                anchors.fill: parent
                                hoverEnabled: true
                                enabled: client.connected
                                cursorShape: Qt.PointingHandCursor
                                onClicked: function(mouse) {
                                    mouse.accepted = true;
                                    root.startRename(modelData);
                                }
                            }
                        }

                        // Hover action 3: Delete
                        Rectangle {
                            visible: sessionRow.hovered && !sessionRow.isEditing
                            Layout.preferredWidth: 22
                            Layout.preferredHeight: 22
                            radius: 5
                            color: delMouse.containsMouse ? theme.alpha(theme.critical, 0.22) : "transparent"
                            opacity: client.busy ? 0.35 : 1.0

                            Text {
                                anchors.centerIn: parent
                                text: "✕"
                                color: delMouse.containsMouse ? theme.critical : theme.muted
                                font.family: theme.fontFamily
                                font.pixelSize: Math.max(10, theme.fontSize - 4)
                            }

                            MouseArea {
                                id: delMouse
                                anchors.fill: parent
                                hoverEnabled: true
                                enabled: client.connected && !client.busy
                                cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                                onClicked: function(mouse) {
                                    mouse.accepted = true;
                                    client.deleteSession(modelData.id);
                                }
                            }
                        }
                    }

                    MouseArea {
                        id: rowMouse
                        visible: !sessionRow.isEditing
                        anchors.fill: parent
                        anchors.rightMargin: 76
                        hoverEnabled: true
                        enabled: client.connected && !client.busy
                        cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                        onClicked: {
                            if (!sessionRow.isCurrent) {
                                client.loadSession(modelData.id);
                            }
                        }
                    }
                }
            }
        }

        // Bottom hairline divider
        Rectangle {
            Layout.fillWidth: true
            Layout.preferredHeight: 1
            color: theme.alpha(theme.border, 0.45)
        }

        // Pinned Settings button (Antigravity bottom-left style)
        Rectangle {
            Layout.fillWidth: true
            Layout.preferredHeight: 38
            radius: 8
            color: root.settingsOpen
                ? theme.alpha(theme.accent, 0.16)
                : (settingsBtnMouse.containsMouse ? theme.alpha(theme.elevated, 0.85) : "transparent")
            border.width: root.settingsOpen ? 1 : 0
            border.color: theme.alpha(theme.accent, 0.45)

            RowLayout {
                anchors.fill: parent
                anchors.leftMargin: 10
                anchors.rightMargin: 10
                spacing: 9

                Text {
                    text: "󰒓"
                    color: root.settingsOpen ? theme.accent : (settingsBtnMouse.containsMouse ? theme.fg : theme.muted)
                    font.family: theme.fontFamily
                    font.pixelSize: Math.max(15, theme.fontSize + 1)
                }

                Text {
                    text: "Settings"
                    color: root.settingsOpen ? theme.fg : (settingsBtnMouse.containsMouse ? theme.fg : theme.muted)
                    font.family: theme.fontFamily
                    font.pixelSize: Math.max(12, theme.fontSize - 1)
                    font.weight: root.settingsOpen ? Font.Medium : Font.Normal
                    Layout.fillWidth: true
                }
            }

            MouseArea {
                id: settingsBtnMouse
                anchors.fill: parent
                hoverEnabled: true
                cursorShape: Qt.PointingHandCursor
                onClicked: root.settingsToggled()
            }
        }
    }
}
