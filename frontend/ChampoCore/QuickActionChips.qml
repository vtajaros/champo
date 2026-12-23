import QtQuick
import QtQuick.Layouts

// Clean single-row tonal action chips (horizontally centered, never vertically stacked).
Row {
    id: root

    required property var client
    required property var theme

    spacing: 8

    readonly property var presets: [
        { icon: "󰇮", label: "Emails",    prompt: "Check my recent emails." },
        { icon: "󰖙", label: "Weather",   prompt: "What's the weather today?" },
        { icon: "󰂚", label: "Reminders", prompt: "List my active reminders." },
        { icon: "󰒓", label: "System",    prompt: "Give me a quick system summary." }
    ]

    Repeater {
        model: root.presets

        delegate: Rectangle {
            id: chip
            required property var modelData

            height: 32
            width: chipRow.implicitWidth + 22
            radius: 8
            color: chipArea.containsMouse
                ? theme.alpha(theme.elevated, 0.95)
                : theme.alpha(theme.surface, 0.85)
            border.width: 1
            border.color: chipArea.containsMouse
                ? theme.alpha(theme.fg, 0.14)
                : theme.alpha(theme.fg, 0.06)
            opacity: (!client.connected || client.busy) ? 0.45 : 1.0

            Behavior on color { ColorAnimation { duration: 110 } }
            Behavior on border.color { ColorAnimation { duration: 110 } }

            Row {
                id: chipRow
                anchors.centerIn: parent
                spacing: 7

                Text {
                    text: chip.modelData.icon
                    color: chipArea.containsMouse ? theme.accent : theme.muted
                    font.family: theme.fontFamily
                    font.pixelSize: Math.max(13, theme.fontSize)
                    anchors.verticalCenter: parent.verticalCenter
                }

                Text {
                    text: chip.modelData.label
                    color: chipArea.containsMouse ? theme.fg : theme.alpha(theme.fg, 0.86)
                    font.family: theme.fontFamily
                    font.pixelSize: Math.max(12, theme.fontSize - 2)
                    font.weight: Font.Medium
                    anchors.verticalCenter: parent.verticalCenter
                }
            }

            MouseArea {
                id: chipArea
                anchors.fill: parent
                hoverEnabled: true
                enabled: client.connected && !client.busy
                cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                onClicked: client.sendChat(chip.modelData.prompt, false)
            }
        }
    }
}
