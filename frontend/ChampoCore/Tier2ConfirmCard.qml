import QtQuick
import QtQuick.Layouts

// Tier-2 destructive/admin confirmation prompt with plain-English summary,
// readable formatted command/code preview (real newlines, scrollable), and live countdown.
Rectangle {
    id: root

    required property var client
    required property var theme

    readonly property var request: (client.pendingConfirmations && client.pendingConfirmations.length > 0)
        ? client.pendingConfirmations[0]
        : null
    readonly property var reqArgs: (request && request.arguments && typeof request.arguments === "object")
        ? request.arguments
        : ({})
    readonly property string actionSummary: String(reqArgs.summary || "").trim()
    readonly property string targetLocation: {
        if (reqArgs.path) return "File: " + String(reqArgs.path);
        if (reqArgs.working_dir) return "Folder: " + String(reqArgs.working_dir);
        return "";
    }
    readonly property string formattedPreview: {
        if (!request) return "";
        if (request.tool_name === "run_shell_command" && reqArgs.command) {
            return String(reqArgs.command);
        }
        if (request.tool_name === "write_file" && reqArgs.content !== undefined) {
            return String(reqArgs.content);
        }
        if (request.tool_name === "web_search") {
            if (reqArgs.url) return "Open URL in Firefox:\n" + String(reqArgs.url);
            if (reqArgs.query) return "Search in Firefox (" + String(reqArgs.engine || "google") + "):\n" + String(reqArgs.query);
        }
        return JSON.stringify(reqArgs, null, 2);
    }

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

        // Plain-English explanation of what this command/script will do
        Rectangle {
            visible: root.actionSummary.length > 0
            Layout.fillWidth: true
            implicitHeight: summaryTxt.implicitHeight + 12
            radius: 7
            color: theme.alpha(theme.accent, 0.12)
            border.width: 1
            border.color: theme.alpha(theme.accent, 0.35)

            Text {
                id: summaryTxt
                anchors.fill: parent
                anchors.margins: 6
                wrapMode: Text.WordWrap
                text: root.actionSummary
                color: theme.fg
                font.family: theme.fontFamily
                font.pixelSize: Math.max(11, theme.fontSize - 1)
                font.weight: Font.Medium
            }
        }

        // Folder / file path metadata line
        Text {
            visible: root.targetLocation.length > 0
            Layout.fillWidth: true
            elide: Text.ElideMiddle
            text: root.targetLocation
            color: theme.muted
            font.family: theme.monoFontFamily || "JetBrains Mono"
            font.pixelSize: Math.max(10, theme.fontSize - 3)
        }

        // Scrollable, readable command / script preview with real newlines
        Rectangle {
            Layout.fillWidth: true
            Layout.preferredHeight: Math.min(220, Math.max(44, argsText.implicitHeight + 14))
            radius: 6
            color: theme.alpha(theme.bg, 0.8)
            border.width: 1
            border.color: theme.alpha(theme.border, 0.45)
            clip: true

            Flickable {
                anchors.fill: parent
                anchors.margins: 7
                contentWidth: width
                contentHeight: argsText.implicitHeight
                flickableDirection: Flickable.VerticalFlick
                boundsBehavior: Flickable.StopAtBounds
                clip: true

                TextEdit {
                    id: argsText
                    width: parent.width
                    readOnly: true
                    selectByMouse: true
                    wrapMode: TextEdit.Wrap
                    color: theme.fg
                    selectedTextColor: theme.bg
                    selectionColor: theme.accent
                    font.family: theme.monoFontFamily || "JetBrains Mono"
                    font.pixelSize: Math.max(10, theme.fontSize - 2)
                    text: root.formattedPreview
                }
            }
        }

        RowLayout {
            Layout.fillWidth: true
            spacing: 8

            Rectangle {
                Layout.fillWidth: true
                Layout.preferredHeight: 32
                radius: 7
                color: theme.warning

                Text {
                    anchors.centerIn: parent
                    text: request && request.tool_name === "web_search" ? "Yes, Open Browser" : "Approve"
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
                Layout.preferredHeight: 32
                radius: 7
                color: theme.alpha(theme.surface, 0.95)
                border.width: 1
                border.color: theme.alpha(theme.critical, 0.7)

                Text {
                    anchors.centerIn: parent
                    text: request && request.tool_name === "web_search" ? "No, Cancel" : "Deny"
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
