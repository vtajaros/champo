import QtQuick
import QtQuick.Layouts

// Clean 2x3 Bento quick-action grid shown in CHAMPO's empty state.
GridLayout {
    id: root

    required property var client
    required property var theme

    columns: 3
    columnSpacing: 8
    rowSpacing: 8

    readonly property var presets: [
        { icon: "󰖙", label: "Weather",   prompt: "What's the weather today?" },
        { icon: "󰔟", label: "Timer 5m",  prompt: "Set a 5 minute timer in Tether." },
        { icon: "󰍹", label: "Windows",   prompt: "What windows are currently open?" },
        { icon: "󰒓", label: "System",    prompt: "Give me a quick system summary." },
        { icon: "󰎈", label: "Media",     prompt: "Toggle play/pause media." },
        { icon: "󰂚", label: "Reminders", prompt: "List my active reminders." }
    ]

    Repeater {
        model: root.presets

        delegate: Rectangle {
            id: card
            required property var modelData

            Layout.fillWidth: true
            Layout.preferredHeight: 46
            radius: 10
            color: cardArea.containsMouse
                ? theme.alpha(theme.accent, 0.16)
                : theme.alpha(theme.surface, 0.82)
            border.width: 1
            border.color: cardArea.containsMouse
                ? theme.alpha(theme.accent, 0.72)
                : theme.alpha(theme.border, 0.45)
            opacity: (!client.connected || client.busy) ? 0.5 : 1.0

            Behavior on color { ColorAnimation { duration: 120 } }
            Behavior on border.color { ColorAnimation { duration: 120 } }

            RowLayout {
                anchors.centerIn: parent
                spacing: 7

                Text {
                    text: card.modelData.icon
                    color: cardArea.containsMouse ? theme.accent : theme.muted
                    font.family: theme.fontFamily
                    font.pixelSize: Math.max(13, theme.fontSize + 1)
                }

                Text {
                    text: card.modelData.label
                    color: cardArea.containsMouse ? theme.fg : theme.alpha(theme.fg, 0.88)
                    font.family: theme.fontFamily
                    font.pixelSize: Math.max(11, theme.fontSize - 1)
                    font.weight: Font.Medium
                }
            }

            MouseArea {
                id: cardArea
                anchors.fill: parent
                hoverEnabled: true
                enabled: client.connected && !client.busy
                cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                onClicked: client.sendChat(card.modelData.prompt, false)
            }
        }
    }
}
