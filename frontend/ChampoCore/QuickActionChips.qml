import QtQuick
import QtQuick.Layouts

// Minimalist 2x2 Bento quick-action grid retaining only the 4 daily-driver actions.
GridLayout {
    id: root

    required property var client
    required property var theme

    columns: 2
    columnSpacing: 10
    rowSpacing: 10

    readonly property var presets: [
        { icon: "󰇮", label: "Emails",    sub: "Recent inbox",       prompt: "Check my recent emails." },
        { icon: "󰖙", label: "Weather",   sub: "Today's forecast",   prompt: "What's the weather today?" },
        { icon: "󰂚", label: "Reminders", sub: "Active tasks",       prompt: "List my active reminders." },
        { icon: "󰒓", label: "System",    sub: "CPU, RAM & status",  prompt: "Give me a quick system summary." }
    ]

    Repeater {
        model: root.presets

        delegate: Rectangle {
            id: card
            required property var modelData

            Layout.fillWidth: true
            Layout.preferredHeight: 58
            radius: 12
            color: cardArea.containsMouse
                ? theme.alpha(theme.elevated, 0.92)
                : theme.alpha(theme.surface, 0.78)
            border.width: 1
            border.color: cardArea.containsMouse
                ? theme.alpha(theme.accent, 0.65)
                : theme.alpha(theme.border, 0.42)
            opacity: (!client.connected || client.busy) ? 0.5 : 1.0

            Behavior on color { ColorAnimation { duration: 120 } }
            Behavior on border.color { ColorAnimation { duration: 120 } }

            RowLayout {
                anchors.fill: parent
                anchors.leftMargin: 12
                anchors.rightMargin: 12
                spacing: 10

                // Soft circular icon badge
                Rectangle {
                    Layout.preferredWidth: 32
                    Layout.preferredHeight: 32
                    radius: 9
                    color: cardArea.containsMouse
                        ? theme.alpha(theme.accent, 0.20)
                        : theme.alpha(theme.elevated, 0.75)

                    Behavior on color { ColorAnimation { duration: 120 } }

                    Text {
                        anchors.centerIn: parent
                        text: card.modelData.icon
                        color: cardArea.containsMouse ? theme.accent : theme.muted
                        font.family: theme.fontFamily
                        font.pixelSize: Math.max(14, theme.fontSize + 2)
                    }
                }

                Column {
                    Layout.fillWidth: true
                    spacing: 1

                    Text {
                        width: parent.width
                        elide: Text.ElideRight
                        text: card.modelData.label
                        color: theme.fg
                        font.family: theme.fontFamily
                        font.pixelSize: Math.max(12, theme.fontSize - 1)
                        font.weight: Font.DemiBold
                    }

                    Text {
                        width: parent.width
                        elide: Text.ElideRight
                        text: card.modelData.sub
                        color: theme.muted
                        opacity: 0.78
                        font.family: theme.fontFamily
                        font.pixelSize: Math.max(10, theme.fontSize - 3)
                    }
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
