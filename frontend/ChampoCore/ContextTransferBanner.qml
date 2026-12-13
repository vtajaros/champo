import QtQuick
import QtQuick.Layouts

// Shown when switching providers mid-thread under context_transfer_policy == "ask".
Rectangle {
    id: root

    required property var client
    required property var theme

    visible: client.pendingTransfer !== null
    implicitHeight: visible ? contentCol.implicitHeight + 20 : 0
    radius: 10
    color: theme.alpha(theme.elevated, 0.96)
    border.width: 1
    border.color: theme.alpha(theme.accent, 0.65)

    ColumnLayout {
        id: contentCol
        anchors.fill: parent
        anchors.margins: 10
        spacing: 8

        Text {
            Layout.fillWidth: true
            wrapMode: Text.WordWrap
            color: theme.fg
            font.family: theme.fontFamily
            font.pixelSize: Math.max(11, theme.fontSize - 1)
            text: {
                var pt = client.pendingTransfer;
                if (!pt) return "";
                return "Switch from " + pt.from_provider + " to " + pt.to_provider
                    + "? Current thread has " + pt.message_count + " messages.";
            }
        }

        RowLayout {
            Layout.fillWidth: true
            spacing: 6

            Rectangle {
                Layout.fillWidth: true
                Layout.preferredHeight: 28
                radius: 7
                color: theme.accent

                Text {
                    anchors.centerIn: parent
                    text: "Start fresh"
                    color: theme.bg
                    font.family: theme.fontFamily
                    font.pixelSize: Math.max(11, theme.fontSize - 1)
                    font.weight: Font.DemiBold
                }

                MouseArea {
                    anchors.fill: parent
                    cursorShape: Qt.PointingHandCursor
                    onClicked: client.respondTransfer("isolated")
                }
            }

            Rectangle {
                Layout.fillWidth: true
                Layout.preferredHeight: 28
                radius: 7
                color: theme.alpha(theme.surface, 0.95)
                border.width: 1
                border.color: theme.alpha(theme.border, 0.8)

                Text {
                    anchors.centerIn: parent
                    text: "Carry over"
                    color: theme.fg
                    font.family: theme.fontFamily
                    font.pixelSize: Math.max(11, theme.fontSize - 1)
                }

                MouseArea {
                    anchors.fill: parent
                    cursorShape: Qt.PointingHandCursor
                    onClicked: client.respondTransfer("carry_over")
                }
            }

            Rectangle {
                Layout.preferredWidth: 28
                Layout.preferredHeight: 28
                radius: 7
                color: "transparent"

                Text {
                    anchors.centerIn: parent
                    text: "×"
                    color: theme.muted
                    font.pixelSize: 15
                }

                MouseArea {
                    anchors.fill: parent
                    cursorShape: Qt.PointingHandCursor
                    onClicked: client.dismissTransfer()
                }
            }
        }
    }
}
