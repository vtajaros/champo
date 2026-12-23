import QtQuick
import QtQuick.Layouts

// Soft-modern minimalist collapsible left sidebar for detached ChampoWindow.
// Recessed darker surface, borderless tonal controls, date-grouped history,
// and bottom-pinned Settings.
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

    color: theme.sidebarBg !== undefined ? theme.sidebarBg : theme.bg
    clip: true

    readonly property var filteredSessions: {
        var raw = client.sessions || [];
        var q = String(root.searchQuery || "").trim().toLowerCase();
        var out = [];
        for (var i = 0; i < raw.length; i++) {
            var s = raw[i];
            if (!s) continue;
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

    // Group conversations into Pinned / Today / Yesterday / Previous 7 Days / Older
    readonly property var groupedListItems: {
        var list = root.filteredSessions || [];
        if (list.length === 0) return [];
        if (root.searchQuery.trim().length > 0) {
            var flat = [{ isHeader: true, label: "Matches (" + list.length + ")" }];
            for (var f = 0; f < list.length; f++) {
                flat.push({ isHeader: false, session: list[f] });
            }
            return flat;
        }

        var now = new Date();
        var startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
        var startOfYesterday = startOfToday - 86400000;
        var startOfWeek = startOfToday - 7 * 86400000;

        var buckets = {
            pinned: [],
            today: [],
            yesterday: [],
            week: [],
            older: []
        };

        for (var i = 0; i < list.length; i++) {
            var s = list[i];
            if (Boolean(s.is_pinned)) {
                buckets.pinned.push(s);
                continue;
            }
            var ts = Number(s.updated_at_ms || s.created_at_ms || 0);
            if (ts >= startOfToday) buckets.today.push(s);
            else if (ts >= startOfYesterday) buckets.yesterday.push(s);
            else if (ts >= startOfWeek) buckets.week.push(s);
            else buckets.older.push(s);
        }

        var out = [];
        function pushGroup(label, arr) {
            if (arr.length === 0) return;
            out.push({ isHeader: true, label: label });
            for (var j = 0; j < arr.length; j++) {
                out.push({ isHeader: false, session: arr[j] });
            }
        }
        pushGroup("Pinned", buckets.pinned);
        pushGroup("Today", buckets.today);
        pushGroup("Yesterday", buckets.yesterday);
        pushGroup("Previous 7 days", buckets.week);
        pushGroup("Older", buckets.older);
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

    // Crisp 1px structural divider separating recessed sidebar from main canvas
    Rectangle {
        anchors.top: parent.top
        anchors.bottom: parent.bottom
        anchors.right: parent.right
        width: 1
        color: theme.alpha(theme.fg, 0.08)
    }

    ColumnLayout {
        anchors.fill: parent
        anchors.leftMargin: 12
        anchors.rightMargin: 13
        anchors.topMargin: 14
        anchors.bottomMargin: 12
        spacing: 8

        // Top row: Mascot + Brand + Collapse button
        RowLayout {
            Layout.fillWidth: true
            Layout.bottomMargin: 4
            spacing: 9

            ChampoMascot {
                implicitWidth: 28
                implicitHeight: 28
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
                font.pixelSize: theme.fontSize + 1
                font.weight: Font.DemiBold
                Layout.fillWidth: true
            }

            Rectangle {
                Layout.preferredWidth: 28
                Layout.preferredHeight: 28
                radius: 8
                color: collapseMouse.containsMouse ? theme.alpha(theme.fg, 0.07) : "transparent"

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

        // "+ New Conversation" borderless tonal action
        Rectangle {
            Layout.fillWidth: true
            Layout.preferredHeight: 36
            radius: 8
            color: newConvMouse.containsMouse
                ? theme.alpha(theme.elevated, 0.95)
                : theme.alpha(theme.surface, 0.82)
            opacity: (!client.connected || client.busy) ? 0.5 : 1.0

            Behavior on color { ColorAnimation { duration: 110 } }

            RowLayout {
                anchors.fill: parent
                anchors.leftMargin: 11
                anchors.rightMargin: 11
                spacing: 8

                Text {
                    text: "+"
                    color: theme.accent
                    font.family: theme.fontFamily
                    font.pixelSize: theme.fontSize + 2
                    font.weight: Font.Medium
                }

                Text {
                    text: "New conversation"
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

        // Quiet tonal search bar (no harsh outline)
        Rectangle {
            Layout.fillWidth: true
            Layout.preferredHeight: 34
            radius: 8
            color: searchInput.activeFocus
                ? theme.alpha(theme.surface, 0.95)
                : theme.alpha(theme.surface, 0.45)
            border.width: searchInput.activeFocus ? 1 : 0
            border.color: theme.alpha(theme.accent, 0.35)

            RowLayout {
                anchors.fill: parent
                anchors.leftMargin: 10
                anchors.rightMargin: 8
                spacing: 7

                Text {
                    text: "󰍉"
                    color: searchInput.activeFocus ? theme.accent : theme.muted
                    opacity: searchInput.activeFocus ? 1.0 : 0.75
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
                        text: "Search…"
                        color: theme.muted
                        opacity: 0.65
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

        // Scrollable date-grouped conversation history list
        Item {
            Layout.fillWidth: true
            Layout.fillHeight: true
            Layout.topMargin: 2

            Text {
                visible: root.filteredSessions.length === 0
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.top: parent.top
                anchors.topMargin: 10
                anchors.leftMargin: 4
                text: root.searchQuery.length > 0
                    ? "No conversations match \"" + root.searchQuery + "\"."
                    : "No saved conversations yet."
                color: theme.muted
                opacity: 0.65
                font.family: theme.fontFamily
                font.pixelSize: Math.max(11, theme.fontSize - 2)
                wrapMode: Text.Wrap
            }

            ListView {
                id: sessionList
                anchors.fill: parent
                visible: root.filteredSessions.length > 0
                clip: true
                spacing: 2
                boundsBehavior: Flickable.StopAtBounds
                model: root.groupedListItems

                delegate: Item {
                    id: rowWrapper
                    required property var modelData
                    required property int index
                    readonly property bool isHeader: Boolean(modelData && modelData.isHeader)
                    readonly property var sess: isHeader ? null : modelData.session

                    width: sessionList.width
                    height: isHeader ? (index === 0 ? 24 : 32) : 34

                    // Date group header
                    Text {
                        visible: rowWrapper.isHeader
                        anchors.left: parent.left
                        anchors.leftMargin: 8
                        anchors.bottom: parent.bottom
                        anchors.bottomMargin: 4
                        text: rowWrapper.isHeader ? String(rowWrapper.modelData.label || "") : ""
                        color: theme.muted
                        opacity: 0.65
                        font.family: theme.fontFamily
                        font.pixelSize: Math.max(10, theme.fontSize - 3)
                        font.weight: Font.Medium
                    }

                    // Conversation row
                    Rectangle {
                        id: sessionRow
                        visible: !rowWrapper.isHeader && rowWrapper.sess !== null
                        anchors.fill: parent
                        readonly property var s: rowWrapper.sess || ({})
                        readonly property bool isCurrent: s.id === client.sessionId
                        readonly property bool isPinned: Boolean(s.is_pinned)
                        readonly property bool isEditing: root.editingSessionId === s.id
                        readonly property bool hovered: rowMouse.containsMouse || pinMouse.containsMouse || renameMouse.containsMouse || delMouse.containsMouse

                        radius: 8
                        color: isEditing
                            ? theme.alpha(theme.elevated, 0.96)
                            : (isCurrent
                                ? theme.alpha(theme.elevated, 0.92)
                                : (hovered ? theme.alpha(theme.surface, 0.72) : "transparent"))

                        RowLayout {
                            anchors.fill: parent
                            anchors.leftMargin: 9
                            anchors.rightMargin: 6
                            spacing: 5

                            // Pinned indicator icon
                            Text {
                                visible: sessionRow.isPinned && !sessionRow.isEditing
                                text: "󰐃"
                                color: theme.accent
                                opacity: 0.85
                                font.family: theme.fontFamily
                                font.pixelSize: Math.max(10, theme.fontSize - 3)
                            }

                            // Normal title display
                            Text {
                                visible: !sessionRow.isEditing
                                Layout.fillWidth: true
                                elide: Text.ElideRight
                                text: (sessionRow.s.title && String(sessionRow.s.title).length > 0)
                                    ? String(sessionRow.s.title)
                                    : String(sessionRow.s.id || "")
                                color: sessionRow.isCurrent
                                    ? theme.fg
                                    : (sessionRow.hovered ? theme.fg : theme.alpha(theme.fg, 0.76))
                                font.family: theme.fontFamily
                                font.pixelSize: Math.max(12, theme.fontSize - 2)
                                font.weight: sessionRow.isCurrent ? Font.Medium : Font.Normal
                            }

                            // Inline rename input
                            TextInput {
                                id: renameInput
                                visible: sessionRow.isEditing
                                Layout.fillWidth: true
                                clip: true
                                color: theme.fg
                                selectionColor: theme.accent
                                selectedTextColor: theme.bg
                                font.family: theme.fontFamily
                                font.pixelSize: Math.max(12, theme.fontSize - 2)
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

                            // Relative timestamp (quiet, hidden on hover or edit)
                            Text {
                                visible: !sessionRow.hovered && !sessionRow.isEditing
                                text: root.formatRelativeTime(sessionRow.s.updated_at_ms || sessionRow.s.created_at_ms)
                                color: theme.muted
                                opacity: 0.52
                                font.family: theme.fontFamily
                                font.pixelSize: Math.max(10, theme.fontSize - 4)
                            }

                            // Save checkmark while editing
                            Rectangle {
                                visible: sessionRow.isEditing
                                Layout.preferredWidth: 22
                                Layout.preferredHeight: 22
                                radius: 6
                                color: saveRenMouse.containsMouse ? theme.alpha(theme.accent, 0.22) : "transparent"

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
                                radius: 6
                                color: pinMouse.containsMouse ? theme.alpha(theme.accent, 0.18) : "transparent"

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
                                        client.pinSession(sessionRow.s.id, !sessionRow.isPinned);
                                    }
                                }
                            }

                            // Hover action 2: Rename
                            Rectangle {
                                visible: sessionRow.hovered && !sessionRow.isEditing
                                Layout.preferredWidth: 22
                                Layout.preferredHeight: 22
                                radius: 6
                                color: renameMouse.containsMouse ? theme.alpha(theme.fg, 0.08) : "transparent"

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
                                        root.startRename(sessionRow.s);
                                    }
                                }
                            }

                            // Hover action 3: Delete
                            Rectangle {
                                visible: sessionRow.hovered && !sessionRow.isEditing
                                Layout.preferredWidth: 22
                                Layout.preferredHeight: 22
                                radius: 6
                                color: delMouse.containsMouse ? theme.alpha(theme.critical, 0.18) : "transparent"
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
                                        client.deleteSession(sessionRow.s.id);
                                    }
                                }
                            }
                        }

                        MouseArea {
                            id: rowMouse
                            visible: !sessionRow.isEditing
                            anchors.fill: parent
                            anchors.rightMargin: 72
                            hoverEnabled: true
                            enabled: client.connected && !client.busy
                            cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                            onClicked: {
                                if (!sessionRow.isCurrent) {
                                    client.loadSession(sessionRow.s.id);
                                }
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
            color: theme.alpha(theme.fg, 0.07)
        }

        // Pinned Settings row
        Rectangle {
            Layout.fillWidth: true
            Layout.preferredHeight: 36
            radius: 8
            color: root.settingsOpen
                ? theme.alpha(theme.elevated, 0.92)
                : (settingsBtnMouse.containsMouse ? theme.alpha(theme.surface, 0.72) : "transparent")

            RowLayout {
                anchors.fill: parent
                anchors.leftMargin: 10
                anchors.rightMargin: 10
                spacing: 9

                Text {
                    text: "󰒓"
                    color: root.settingsOpen ? theme.accent : (settingsBtnMouse.containsMouse ? theme.fg : theme.muted)
                    font.family: theme.fontFamily
                    font.pixelSize: Math.max(14, theme.fontSize + 1)
                }

                Text {
                    text: "Settings"
                    color: root.settingsOpen ? theme.fg : (settingsBtnMouse.containsMouse ? theme.fg : theme.muted)
                    font.family: theme.fontFamily
                    font.pixelSize: Math.max(12, theme.fontSize - 2)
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
