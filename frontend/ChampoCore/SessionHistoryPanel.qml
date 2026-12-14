import QtQuick
import QtQuick.Layouts

// Collapsible SQLite session history switcher powered by Phase 4 session.list / load / delete.
Rectangle {
    id: root

    required property var client
    required property var theme
    property bool open: false

    visible: open
    implicitHeight: visible ? Math.min(200, col.implicitHeight + 16) : 0
    radius: 10
    color: theme.alpha(theme.elevated, 0.96)
    border.width: 1
    border.color: theme.alpha(theme.border, 0.65)
    clip: true

    ColumnLayout {
        id: col
        anchors.fill: parent
        anchors.margins: 8
        spacing: 6

        RowLayout {
            Layout.fillWidth: true
            spacing: 8

            Text {
                text: "Conversations"
                color: theme.fg
                font.family: theme.fontFamily
                font.pixelSize: Math.max(11, theme.fontSize - 1)
                font.weight: Font.DemiBold
            }

            Item { Layout.fillWidth: true }

            // "+ New chat" pill inside History panel (replaces old top-bar New button)
            Rectangle {
                Layout.preferredHeight: 22
                implicitWidth: newChatRow.implicitWidth + 14
                radius: 6
                color: newChatMouse.containsMouse
                    ? theme.alpha(theme.accent, 0.28)
                    : theme.alpha(theme.accent, 0.16)
                border.width: 1
                border.color: theme.alpha(theme.accent, 0.45)
                opacity: (!client.connected || client.busy) ? 0.45 : 1.0

                Row {
                    id: newChatRow
                    anchors.centerIn: parent
                    spacing: 4

                    Text {
                        text: "󰐕"
                        color: theme.accent
                        font.family: theme.fontFamily
                        font.pixelSize: Math.max(10, theme.fontSize - 2)
                        anchors.verticalCenter: parent.verticalCenter
                    }

                    Text {
                        text: "New chat"
                        color: theme.fg
                        font.family: theme.fontFamily
                        font.pixelSize: Math.max(10, theme.fontSize - 2)
                        font.weight: Font.Medium
                        anchors.verticalCenter: parent.verticalCenter
                    }
                }

                MouseArea {
                    id: newChatMouse
                    anchors.fill: parent
                    hoverEnabled: true
                    enabled: client.connected && !client.busy
                    cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                    onClicked: {
                        client.resetChat();
                        root.open = false;
                    }
                }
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
                    onClicked: root.open = false
                }
            }
        }

        Text {
            visible: !client.sessions || client.sessions.length === 0
            text: "No saved conversations yet."
            color: theme.muted
            font.family: theme.fontFamily
            font.pixelSize: Math.max(11, theme.fontSize - 2)
        }

        Flickable {
            Layout.fillWidth: true
            Layout.preferredHeight: Math.min(148, listCol.implicitHeight)
            contentWidth: width
            contentHeight: listCol.implicitHeight
            clip: true
            visible: client.sessions && client.sessions.length > 0

            ColumnLayout {
                id: listCol
                width: parent.width
                spacing: 4

                Repeater {
                    model: client.sessions || []

                    delegate: Rectangle {
                        required property var modelData
                        readonly property bool isCurrent: modelData.id === client.sessionId

                        Layout.fillWidth: true
                        Layout.preferredHeight: 28
                        radius: 6
                        color: isCurrent ? theme.alpha(theme.accent, 0.20) : theme.alpha(theme.surface, 0.85)
                        border.width: 1
                        border.color: isCurrent ? theme.accent : theme.alpha(theme.border, 0.4)

                        RowLayout {
                            anchors.fill: parent
                            anchors.leftMargin: 8
                            anchors.rightMargin: 6
                            spacing: 6

                            Text {
                                Layout.fillWidth: true
                                elide: Text.ElideRight
                                text: (modelData.title && String(modelData.title).length > 0)
                                    ? String(modelData.title)
                                    : String(modelData.id)
                                color: isCurrent ? theme.fg : theme.muted
                                font.family: theme.fontFamily
                                font.pixelSize: Math.max(11, theme.fontSize - 2)
                            }

                            Text {
                                text: Number(modelData.message_count || 0) + "m"
                                color: theme.muted
                                font.family: theme.fontFamily
                                font.pixelSize: Math.max(10, theme.fontSize - 3)
                            }

                            Text {
                                text: "×"
                                color: theme.muted
                                font.pixelSize: 13
                                visible: !client.busy

                                MouseArea {
                                    anchors.fill: parent
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: function(mouse) {
                                        mouse.accepted = true;
                                        client.deleteSession(modelData.id);
                                    }
                                }
                            }
                        }

                        MouseArea {
                            anchors.fill: parent
                            anchors.rightMargin: 20
                            enabled: !client.busy && !isCurrent
                            cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                            onClicked: {
                                client.loadSession(modelData.id);
                                root.open = false;
                            }
                        }
                    }
                }
            }
        }
    }
}
