import QtQuick
import QtQuick.Layouts

// 1-click quick-action chips for CHAMPO's desktop & memory tools.
Flow {
    id: root

    required property var client
    required property var theme

    spacing: 6

    readonly property var actions: [
        { label: "System summary", prompt: "Give me a quick system summary." },
        { label: "Open windows", prompt: "List my open Hyprland windows." },
        { label: "Reminders", prompt: "List my pending reminders." },
        { label: "Preferences", prompt: "What preferences do you remember about me?" },
        { label: "Play / Pause", prompt: "Toggle media playback." }
    ]

    Repeater {
        model: root.actions

        delegate: Rectangle {
            required property var modelData
            height: 26
            width: chipLabel.implicitWidth + 18
            radius: 13
            color: theme.alpha(theme.surface, 0.92)
            border.width: 1
            border.color: theme.alpha(theme.border, 0.55)
            opacity: (!client.connected || client.busy) ? 0.5 : 1.0

            Text {
                id: chipLabel
                anchors.centerIn: parent
                text: modelData.label
                color: theme.fg
                font.family: theme.fontFamily
                font.pixelSize: Math.max(10, theme.fontSize - 2)
            }

            MouseArea {
                anchors.fill: parent
                enabled: client.connected && !client.busy
                cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                onClicked: client.sendChat(modelData.prompt)
            }
        }
    }
}
