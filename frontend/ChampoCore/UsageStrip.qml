import QtQuick
import QtQuick.Layouts

// Modern per-provider quota headroom & reset countdown dashboard.
// Shows remaining requests/tokens, reset timers, and session usage so you can
// tell at a glance which provider/model has headroom left.
Item {
    id: root

    required property var client
    required property var theme
    property bool expanded: true
    property bool embedded: true

    // Live clock tick (every 15s while visible) so reset countdowns stay fresh
    property real nowMs: Date.now()
    Timer {
        interval: 15000
        repeat: true
        running: root.visible
        onTriggered: root.nowMs = Date.now()
    }
    onVisibleChanged: {
        if (visible) root.nowMs = Date.now();
    }

    readonly property var usage: client.usageSession || ({})
    readonly property var byProv: (usage && usage.by_provider && typeof usage.by_provider === "object")
        ? usage.by_provider
        : ({})
    readonly property var quotas: (usage && usage.quotas && typeof usage.quotas === "object")
        ? usage.quotas
        : ({})

    readonly property var providerColors: ({
        "groq": theme.accent,
        "gemini": "#68b684",
        "openrouter": "#7aa2f7",
        "nvidia": "#9ece6a",
        "cloudflare": "#ff9e64",
        "ollama": "#bb9af7"
    })

    function colorFor(pid) {
        return providerColors[pid] || theme.muted;
    }

    function formatTokens(n) {
        var v = Number(n || 0);
        if (v >= 1000000) return (v / 1000000).toFixed(1) + "M";
        if (v >= 1000) return (v / 1000).toFixed(1) + "k";
        return String(Math.round(v));
    }

    function formatResetCountdown(resetAtMs) {
        if (!resetAtMs) return "";
        var diffSec = Math.max(0, Math.round((Number(resetAtMs) - root.nowMs) / 1000));
        if (diffSec <= 5) return "resets soon";
        if (diffSec < 60) return "resets in " + diffSec + "s";
        var mins = Math.floor(diffSec / 60);
        if (mins < 60) return "resets in " + mins + "m";
        var hrs = Math.floor(mins / 60);
        var remMins = mins % 60;
        return "resets in " + hrs + "h" + (remMins > 0 ? (" " + remMins + "m") : "");
    }

    readonly property var quotaRows: {
        var provList = client.providers || [];
        var keyMap = {};
        var labelMap = {};
        var orderedIds = [];

        for (var i = 0; i < provList.length; i++) {
            var p = provList[i];
            if (!p || !p.id) continue;
            keyMap[p.id] = Boolean(p.has_key);
            labelMap[p.id] = p.label || p.id;
            if (p.has_key) orderedIds.push(p.id);
        }

        // Include any provider that already has usage even if keyMap is empty
        var qKeys = Object.keys(quotas);
        for (var j = 0; j < qKeys.length; j++) {
            var qid = qKeys[j];
            if (orderedIds.indexOf(qid) === -1) {
                var st = byProv[qid] || ({});
                if (orderedIds.length === 0 || Number(st.requests || 0) > 0) {
                    orderedIds.push(qid);
                }
            }
        }

        var out = [];
        for (var k = 0; k < orderedIds.length; k++) {
            var pid = orderedIds[k];
            var q = quotas[pid] || null;
            var s = byProv[pid] || ({});
            var reqUsed = Number(s.requests || (q ? q.requests_used : 0) || 0);
            var pt = Number(s.prompt_tokens || 0);
            var ct = Number(s.completion_tokens || 0);
            var tokUsed = pt + ct;
            var unlimited = q ? Boolean(q.unlimited) : (pid === "ollama");
            var remPct = q && q.remaining_pct !== undefined ? Number(q.remaining_pct) : 100.0;
            var status = q ? String(q.status || "ready") : (unlimited ? "unlimited" : "ready");

            out.push({
                id: pid,
                label: (q && q.label) ? String(q.label) : (labelMap[pid] || pid),
                color: colorFor(pid),
                unlimited: unlimited,
                source: q ? String(q.source || "estimated") : "estimated",
                status: status,
                remainingPct: Math.max(0, Math.min(100, remPct)),
                reqUsed: reqUsed,
                reqRem: (q && q.requests_remaining !== null && q.requests_remaining !== undefined) ? Number(q.requests_remaining) : -1,
                reqLim: (q && q.requests_limit !== null && q.requests_limit !== undefined) ? Number(q.requests_limit) : -1,
                tokRem: (q && q.tokens_remaining !== null && q.tokens_remaining !== undefined) ? Number(q.tokens_remaining) : -1,
                tokLim: (q && q.tokens_limit !== null && q.tokens_limit !== undefined) ? Number(q.tokens_limit) : -1,
                promptTokens: pt,
                completionTokens: ct,
                tokUsed: tokUsed,
                resetAtMs: (q && q.reset_at_ms) ? Number(q.reset_at_ms) : 0,
                isActive: pid === client.activeProvider
            });
        }
        return out;
    }

    implicitHeight: mainCol.implicitHeight

    ColumnLayout {
        id: mainCol
        anchors.left: parent.left
        anchors.right: parent.right
        spacing: 8

        Text {
            visible: root.quotaRows.length === 0
            text: "No providers configured yet."
            color: theme.muted
            font.family: theme.fontFamily
            font.pixelSize: Math.max(10, theme.fontSize - 2)
        }

        Repeater {
            model: root.quotaRows

            delegate: Rectangle {
                id: rowCard
                required property var modelData
                readonly property color barColor: modelData.status === "limited"
                    ? theme.critical
                    : (modelData.status === "low" ? theme.warning : modelData.color)
                readonly property string resetText: modelData.unlimited
                    ? "Local · no limit"
                    : root.formatResetCountdown(modelData.resetAtMs)

                Layout.fillWidth: true
                implicitHeight: rowCol.implicitHeight + 14
                radius: 9
                color: modelData.isActive
                    ? theme.alpha(theme.surface, 0.92)
                    : theme.alpha(theme.surface, 0.56)
                border.width: 1
                border.color: modelData.status === "limited"
                    ? theme.alpha(theme.critical, 0.55)
                    : (modelData.isActive ? theme.alpha(theme.accent, 0.35) : theme.alpha(theme.border, 0.32))

                ColumnLayout {
                    id: rowCol
                    anchors.left: parent.left
                    anchors.right: parent.right
                    anchors.top: parent.top
                    anchors.margins: 7
                    anchors.leftMargin: 9
                    anchors.rightMargin: 9
                    spacing: 5

                    // Row 1: Provider name + source tag + remaining % / status
                    RowLayout {
                        Layout.fillWidth: true
                        spacing: 6

                        Rectangle {
                            width: 6
                            height: 6
                            radius: 3
                            color: rowCard.barColor
                        }

                        Text {
                            text: modelData.label
                            color: theme.fg
                            font.family: theme.fontFamily
                            font.pixelSize: Math.max(11, theme.fontSize - 2)
                            font.weight: Font.DemiBold
                        }

                        // Subtle source pill (live headers vs estimated daily vs local)
                        Rectangle {
                            visible: !modelData.unlimited
                            height: 15
                            implicitWidth: srcLbl.implicitWidth + 8
                            radius: 4
                            color: modelData.source === "live"
                                ? theme.alpha("#68b684", 0.16)
                                : theme.alpha(theme.border, 0.25)

                            Text {
                                id: srcLbl
                                anchors.centerIn: parent
                                text: modelData.source === "live" ? "live" : "est"
                                color: modelData.source === "live" ? "#68b684" : theme.muted
                                font.family: theme.fontFamily
                                font.pixelSize: Math.max(8, theme.fontSize - 4)
                                font.weight: Font.Medium
                            }
                        }

                        Item { Layout.fillWidth: true }

                        Text {
                            text: {
                                if (modelData.unlimited) return "Unlimited";
                                if (modelData.status === "limited") return "Cooldown";
                                return Math.round(modelData.remainingPct) + "% left";
                            }
                            color: modelData.status === "limited"
                                ? theme.critical
                                : (modelData.status === "low" ? theme.warning : theme.fg)
                            font.family: theme.fontFamily
                            font.pixelSize: Math.max(10, theme.fontSize - 2)
                            font.weight: Font.DemiBold
                        }
                    }

                    // Row 2: Clean quota headroom progress bar
                    Rectangle {
                        Layout.fillWidth: true
                        Layout.preferredHeight: 4
                        radius: 2
                        color: theme.alpha(theme.bg, 0.78)
                        clip: true

                        Rectangle {
                            height: parent.height
                            radius: 2
                            width: modelData.unlimited
                                ? parent.width
                                : Math.max(modelData.remainingPct > 0 ? 4 : 0, parent.width * (modelData.remainingPct / 100.0))
                            color: rowCard.barColor
                            opacity: modelData.unlimited ? 0.55 : 0.92
                            Behavior on width { NumberAnimation { duration: 200; easing.type: Easing.OutQuad } }
                        }
                    }

                    // Row 3: Tokens/requests remaining on left · Reset countdown on right
                    RowLayout {
                        Layout.fillWidth: true
                        spacing: 6

                        Text {
                            Layout.fillWidth: true
                            elide: Text.ElideRight
                            color: theme.muted
                            font.family: theme.fontFamily
                            font.pixelSize: Math.max(9, theme.fontSize - 3)
                            text: {
                                if (modelData.unlimited) {
                                    return modelData.reqUsed > 0
                                        ? ("Session: " + modelData.reqUsed + " req · " + root.formatTokens(modelData.tokUsed) + " tok")
                                        : "Local inference";
                                }
                                var parts = [];
                                if (modelData.tokRem >= 0) {
                                    parts.push(root.formatTokens(modelData.tokRem) + " tok left");
                                }
                                if (modelData.reqRem >= 0) {
                                    parts.push(modelData.reqRem + " req");
                                }
                                if (modelData.tokUsed > 0) {
                                    parts.push("used " + root.formatTokens(modelData.tokUsed));
                                }
                                return parts.join(" · ");
                            }
                        }

                        Text {
                            visible: rowCard.resetText.length > 0
                            text: rowCard.resetText
                            color: modelData.status === "limited" ? theme.warning : theme.muted
                            font.family: theme.fontFamily
                            font.pixelSize: Math.max(9, theme.fontSize - 3)
                        }
                    }
                }
            }
        }
    }
}
