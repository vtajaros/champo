import QtQuick
import QtQuick.Layouts

// Compact Groq vs. Gemini session API usage visual strip (click to expand prompt/completion details).
Rectangle {
    id: root

    required property var client
    required property var theme

    property bool expanded: false

    readonly property var usage: client.usageSession || ({})
    readonly property var byProv: (usage && usage.by_provider && typeof usage.by_provider === "object")
        ? usage.by_provider
        : ({})

    readonly property var groqStats: byProv.groq || ({ requests: 0, prompt_tokens: 0, completion_tokens: 0 })
    readonly property var geminiStats: byProv.gemini || ({ requests: 0, prompt_tokens: 0, completion_tokens: 0 })

    readonly property int groqTotal: Number(groqStats.prompt_tokens || 0) + Number(groqStats.completion_tokens || 0)
    readonly property int geminiTotal: Number(geminiStats.prompt_tokens || 0) + Number(geminiStats.completion_tokens || 0)
    readonly property int combinedTotal: groqTotal + geminiTotal

    readonly property real groqRatio: combinedTotal > 0 ? (groqTotal / combinedTotal) : 0.0
    readonly property real geminiRatio: combinedTotal > 0 ? (geminiTotal / combinedTotal) : 0.0

    function formatTokens(n) {
        var v = Number(n || 0);
        if (v >= 1000000) return (v / 1000000).toFixed(1) + "M";
        if (v >= 1000) return (v / 1000).toFixed(1) + "k";
        return String(v);
    }

    implicitHeight: mainCol.implicitHeight + 12
    radius: 8
    color: theme.alpha(theme.surface, 0.78)
    border.width: 1
    border.color: theme.alpha(theme.border, 0.42)

    MouseArea {
        anchors.fill: parent
        cursorShape: Qt.PointingHandCursor
        onClicked: root.expanded = !root.expanded
    }

    ColumnLayout {
        id: mainCol
        anchors.fill: parent
        anchors.leftMargin: 10
        anchors.rightMargin: 10
        anchors.topMargin: 6
        anchors.bottomMargin: 6
        spacing: 5

        // Top summary line: Groq vs Gemini requests & total tokens
        RowLayout {
            Layout.fillWidth: true
            spacing: 8

            RowLayout {
                spacing: 5
                Rectangle {
                    width: 6
                    height: 6
                    radius: 3
                    color: theme.accent
                }
                Text {
                    text: "Groq " + Number(root.groqStats.requests || 0) + " req · " + root.formatTokens(root.groqTotal) + " tok"
                    color: root.groqTotal > 0 ? theme.fg : theme.muted
                    font.family: theme.fontFamily
                    font.pixelSize: Math.max(10, theme.fontSize - 2)
                }
            }

            Item { Layout.fillWidth: true }

            RowLayout {
                spacing: 5
                Rectangle {
                    width: 6
                    height: 6
                    radius: 3
                    color: "#68b684"
                }
                Text {
                    text: "Gemini " + Number(root.geminiStats.requests || 0) + " req · " + root.formatTokens(root.geminiTotal) + " tok"
                    color: root.geminiTotal > 0 ? theme.fg : theme.muted
                    font.family: theme.fontFamily
                    font.pixelSize: Math.max(10, theme.fontSize - 2)
                }
            }
        }

        // Dual-segment proportional usage bar
        Rectangle {
            Layout.fillWidth: true
            Layout.preferredHeight: 4
            radius: 2
            color: theme.alpha(theme.bg, 0.75)
            clip: true

            Rectangle {
                id: groqBar
                anchors.left: parent.left
                anchors.top: parent.top
                anchors.bottom: parent.bottom
                width: root.combinedTotal > 0 ? Math.max(root.groqTotal > 0 ? 4 : 0, parent.width * root.groqRatio) : 0
                radius: 2
                color: theme.accent
                Behavior on width { NumberAnimation { duration: 180; easing.type: Easing.OutQuad } }
            }

            Rectangle {
                anchors.left: groqBar.right
                anchors.leftMargin: (root.groqTotal > 0 && root.geminiTotal > 0) ? 2 : 0
                anchors.top: parent.top
                anchors.bottom: parent.bottom
                width: root.combinedTotal > 0 ? Math.max(root.geminiTotal > 0 ? 4 : 0, parent.width * root.geminiRatio - ((root.groqTotal > 0 && root.geminiTotal > 0) ? 2 : 0)) : 0
                radius: 2
                color: "#68b684"
                Behavior on width { NumberAnimation { duration: 180; easing.type: Easing.OutQuad } }
            }
        }

        // Optional expanded prompt / completion breakdown
        RowLayout {
            visible: root.expanded
            Layout.fillWidth: true
            spacing: 8

            Text {
                text: "in " + root.formatTokens(root.groqStats.prompt_tokens) + " / out " + root.formatTokens(root.groqStats.completion_tokens)
                color: theme.muted
                font.family: theme.fontFamily
                font.pixelSize: Math.max(10, theme.fontSize - 3)
            }

            Item { Layout.fillWidth: true }

            Text {
                text: "in " + root.formatTokens(root.geminiStats.prompt_tokens) + " / out " + root.formatTokens(root.geminiStats.completion_tokens)
                color: theme.muted
                font.family: theme.fontFamily
                font.pixelSize: Math.max(10, theme.fontSize - 3)
            }
        }
    }
}
