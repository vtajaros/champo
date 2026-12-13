import QtQuick
import QtQuick.Layouts

// Dynamic multi-provider session API usage strip (click to expand per-provider in/out breakdown).
Rectangle {
    id: root

    required property var client
    required property var theme

    property bool expanded: false

    readonly property var usage: client.usageSession || ({})
    readonly property var byProv: (usage && usage.by_provider && typeof usage.by_provider === "object")
        ? usage.by_provider
        : ({})

    readonly property var providerColors: ({
        "groq": theme.accent,
        "gemini": "#68b684",
        "openrouter": "#7aa2f7",
        "nvidia": "#9ece6a",
        "cloudflare": "#ff9e64",
        "ollama": "#bb9af7"
    })

    readonly property var shortLabels: ({
        "groq": "Groq",
        "gemini": "Gem",
        "openrouter": "OR",
        "nvidia": "NV",
        "cloudflare": "CF",
        "ollama": "Oll"
    })

    function colorFor(pid) {
        return providerColors[pid] || theme.muted;
    }

    function shortLabelFor(pid) {
        return shortLabels[pid] || pid;
    }

    function formatTokens(n) {
        var v = Number(n || 0);
        if (v >= 1000000) return (v / 1000000).toFixed(1) + "M";
        if (v >= 1000) return (v / 1000).toFixed(1) + "k";
        return String(v);
    }

    readonly property var activeEntries: {
        var out = [];
        var keys = Object.keys(byProv);
        for (var i = 0; i < keys.length; i++) {
            var pid = keys[i];
            var st = byProv[pid] || ({});
            var reqs = Number(st.requests || 0);
            var pt = Number(st.prompt_tokens || 0);
            var ct = Number(st.completion_tokens || 0);
            var tot = pt + ct;
            if (reqs > 0 || tot > 0) {
                out.push({
                    id: pid,
                    label: shortLabelFor(pid),
                    color: colorFor(pid),
                    requests: reqs,
                    prompt_tokens: pt,
                    completion_tokens: ct,
                    total: tot
                });
            }
        }
        return out;
    }

    readonly property int combinedTotal: {
        var sum = 0;
        for (var i = 0; i < activeEntries.length; i++) {
            sum += activeEntries[i].total;
        }
        return sum;
    }

    readonly property int combinedRequests: Number(usage.requests || 0)

    implicitHeight: Math.max(26, mainCol.implicitHeight + 8)
    radius: 7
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
        anchors.leftMargin: 8
        anchors.rightMargin: 8
        anchors.topMargin: 4
        anchors.bottomMargin: 4
        spacing: 3

        // Top summary line: active providers or idle placeholder
        Flow {
            Layout.fillWidth: true
            spacing: 10

            Text {
                visible: root.activeEntries.length === 0
                text: "Session usage · 0 req · 0 tok"
                color: theme.muted
                font.family: theme.fontFamily
                font.pixelSize: Math.max(9, theme.fontSize - 3)
            }

            Repeater {
                model: root.activeEntries

                delegate: Row {
                    required property var modelData
                    spacing: 4

                    Rectangle {
                        width: 5
                        height: 5
                        radius: 3
                        anchors.verticalCenter: parent.verticalCenter
                        color: modelData.color
                    }

                    Text {
                        text: modelData.label + " " + modelData.requests + "·" + root.formatTokens(modelData.total)
                        color: theme.fg
                        font.family: theme.fontFamily
                        font.pixelSize: Math.max(9, theme.fontSize - 3)
                    }
                }
            }
        }

        // Multi-segment proportional usage bar
        Rectangle {
            Layout.fillWidth: true
            Layout.preferredHeight: 3
            radius: 2
            color: theme.alpha(theme.bg, 0.75)
            clip: true

            Row {
                anchors.fill: parent
                spacing: root.activeEntries.length > 1 ? 2 : 0

                Repeater {
                    model: root.activeEntries

                    delegate: Rectangle {
                        required property var modelData
                        readonly property real ratio: root.combinedTotal > 0
                            ? (modelData.total / root.combinedTotal)
                            : (root.combinedRequests > 0 ? (modelData.requests / root.combinedRequests) : 0)
                        readonly property real totalGap: Math.max(0, root.activeEntries.length - 1) * 2

                        height: parent.height
                        width: ratio > 0 ? Math.max(4, (parent.width - totalGap) * ratio) : 0
                        radius: 2
                        color: modelData.color
                        Behavior on width { NumberAnimation { duration: 180; easing.type: Easing.OutQuad } }
                    }
                }
            }
        }

        // Expanded per-provider in/out breakdown
        ColumnLayout {
            visible: root.expanded && root.activeEntries.length > 0
            Layout.fillWidth: true
            spacing: 2

            Repeater {
                model: root.activeEntries

                delegate: RowLayout {
                    required property var modelData
                    Layout.fillWidth: true
                    spacing: 6

                    Rectangle {
                        width: 5
                        height: 5
                        radius: 3
                        color: modelData.color
                    }

                    Text {
                        text: modelData.label
                        color: theme.fg
                        font.family: theme.fontFamily
                        font.pixelSize: Math.max(9, theme.fontSize - 3)
                        font.weight: Font.Medium
                    }

                    Item { Layout.fillWidth: true }

                    Text {
                        text: "in " + root.formatTokens(modelData.prompt_tokens) + " / out " + root.formatTokens(modelData.completion_tokens)
                        color: theme.muted
                        font.family: theme.fontFamily
                        font.pixelSize: Math.max(9, theme.fontSize - 3)
                    }
                }
            }
        }
    }
}
