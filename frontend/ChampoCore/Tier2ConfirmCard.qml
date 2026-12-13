import QtQuick
import QtQuick.Layouts

// Tier-2 destructive/admin confirmation prompt with live fail-closed countdown.
Rectangle {
    id: root

    required property var client
    required property var theme

    readonly property var request: (client.pendingConfirmations && client.pendingConfirmations.length > 0)
        ? client.pendingConfirmations[0]
        : null

    property int remainingSec: 0

    visible: request !== null
    implicitHeight: visible ? contentCol.implicitHeight + 24 : 0
    radius: 10
    color: theme.alpha(theme.elevated, 0.98)
    border.width: 1
    border.color: theme.warning

    function _refreshCountdown() {
        if (!request) {
            remainingSec = 0;
            return;
        }
        var nowServer = Date.now() + Number(client.serverClockOffsetMs || 0);
        var exp = Number(request.expires_at_ms || 0);
        var remMs = exp > 0 ? Math.max(0, exp - nowServer) : Number(request.remaining_ms || 0);
        remainingSec = Math.ceil(remMs / 1000);
    }

    onRequestChanged: _refreshCountdown()

    Timer {
        interval: 500
        repeat: true
        running: root.visible
        onTriggered: root._refreshCountdown()
    }

    ColumnLayout {
        id: contentCol
        anchors.fill: parent
        anchors.margins: 12
        spacing: 8

        RowLayout {
            Layout.fillWidth: true
            spacing: 8

            Rectangle {
                width: 8
                height: 8
                radius: 4
                color: theme.warning
            }

            Text {
                Layout.fillWidth: true
                text: request ? ("Approve action: " + request.tool_name) : ""
                color: theme.fg
                font.family: theme.fontFamily
                font.pixelSize: theme.fontSize
                font.weight: Font.DemiBold
                elide: Text.ElideRight
            }

            Text {
                text: root.remainingSec + "s"
                color: root.remainingSec <= 10 ? theme.critical : theme.warning
                font.family: theme.fontFamily
                font.pixelSize: Math.max(11, theme.fontSize - 1)
                font.weight: Font.DemiBold
            }
        }

        Text {
            Layout.fillWidth: true
            visible: text.length > 0
            wrapMode: Text.WordWrap
            text: request ? String(request.description || "") : ""
            color: theme.muted
            font.family: theme.fontFamily
            font.pixelSize: Math.max(11, theme.fontSize - 1)
        }

        Rectangle {
            Layout.fillWidth: true
            implicitHeight: argsText.implicitHeight + 12
            radius: 6
            color: theme.alpha(theme.bg, 0.75)
            border.width: 1
            border.color: theme.alpha(theme.border, 0.4)

            Text {
                id: argsText
                anchors.fill: parent
                anchors.margins: 6
                wrapMode: Text.WrapAnywhere
                color: theme.fg
                font.family: "monospace"
                font.pixelSize: Math.max(10, theme.fontSize - 2)
                text: request ? JSON.stringify(request.arguments || {}, null, 2) : ""
            }
        }

        RowLayout {
            Layout.fillWidth: true
            spacing: 8

            Rectangle {
                Layout.fillWidth: true
                Layout.preferredHeight: 30
                radius: 7
                color: theme.warning

                Text {
                    anchors.centerIn: parent
                    text: "Approve"
                    color: theme.bg
                    font.family: theme.fontFamily
                    font.pixelSize: Math.max(11, theme.fontSize - 1)
                    font.weight: Font.DemiBold
                }

                MouseArea {
                    anchors.fill: parent
                    cursorShape: Qt.PointingHandCursor
                    onClicked: {
                        if (root.request) client.confirmTool(root.request.confirm_id, true);
                    }
                }
            }

            Rectangle {
                Layout.fillWidth: true
                Layout.preferredHeight: 30
                radius: 7
                color: theme.alpha(theme.surface, 0.95)
                border.width: 1
                border.color: theme.alpha(theme.critical, 0.7)

                Text {
                    anchors.centerIn: parent
                    text: "Deny"
                    color: theme.fg
                    font.family: theme.fontFamily
                    font.pixelSize: Math.max(11, theme.fontSize - 1)
                }

                MouseArea {
                    anchors.fill: parent
                    cursorShape: Qt.PointingHandCursor
                    onClicked: {
                        if (root.request) client.confirmTool(root.request.confirm_id, false);
                    }
                }
            }
        }
    }
}
