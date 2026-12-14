import QtQuick
import QtQuick.Layouts
import Quickshell.Io
import "CodeFormat.js" as CodeFormat

// ChatGPT / Gemini-style fenced code snippet card with language badge,
// one-click Copy button (wl-copy + Qt clipboard fallback), horizontal scrolling,
// and live lightweight syntax highlighting.
Rectangle {
    id: root

    required property string code
    property string language: ""
    property bool closed: true
    required property var theme

    property bool copied: false

    readonly property string monoFamily: (theme && theme.monoFontFamily) ? theme.monoFontFamily : "JetBrains Mono"
    readonly property string displayLang: language.length > 0 ? language : "code"

    radius: 8
    color: theme.alpha(theme.bg, 0.94)
    border.width: 1
    border.color: theme.alpha(theme.border, 0.62)
    implicitHeight: cardCol.implicitHeight
    clip: true

    // Persistent Wayland clipboard copy via wl-copy (argv array — no shell quoting issues).
    Process {
        id: wlCopyProc
        running: false
    }

    // Fallback Qt clipboard helper (works even if wl-copy is absent).
    TextEdit {
        id: copyFallbackHelper
        visible: false
        text: ""
    }

    Timer {
        id: copiedResetTimer
        interval: 1800
        repeat: false
        onTriggered: root.copied = false
    }

    function copyToClipboard() {
        var payload = String(root.code || "");
        copyFallbackHelper.text = payload;
        copyFallbackHelper.selectAll();
        copyFallbackHelper.copy();

        // Also hand off to wl-copy so clipboard survives if the drawer closes immediately.
        wlCopyProc.running = false;
        wlCopyProc.command = ["wl-copy", "-t", "text/plain;charset=utf-8", "--", payload];
        wlCopyProc.running = true;

        root.copied = true;
        copiedResetTimer.restart();
    }

    Column {
        id: cardCol
        width: parent.width
        spacing: 0

        // Header bar: language label + streaming indicator + Copy button
        Rectangle {
            width: parent.width
            height: 28
            color: theme.alpha(theme.elevated, 0.62)
            radius: 7

            // Square off bottom corners of the header strip
            Rectangle {
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.bottom: parent.bottom
                height: 7
                color: parent.color
            }

            // Hairline separator
            Rectangle {
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.bottom: parent.bottom
                height: 1
                color: theme.alpha(theme.border, 0.45)
            }

            RowLayout {
                anchors.fill: parent
                anchors.leftMargin: 10
                anchors.rightMargin: 6
                spacing: 6

                Text {
                    text: root.displayLang
                    color: theme.muted
                    font.family: root.monoFamily
                    font.pixelSize: Math.max(10, theme.fontSize - 2)
                    font.weight: Font.Medium
                }

                Rectangle {
                    visible: !root.closed
                    width: 6
                    height: 6
                    radius: 3
                    color: theme.accent
                    opacity: 0.85
                }

                Item { Layout.fillWidth: true }

                Rectangle {
                    id: copyBtn
                    Layout.preferredHeight: 20
                    implicitWidth: copyRow.implicitWidth + 12
                    radius: 5
                    color: root.copied
                        ? theme.alpha(theme.accent, 0.24)
                        : (copyMouse.containsMouse ? theme.alpha(theme.surface, 0.95) : "transparent")
                    border.width: 1
                    border.color: root.copied
                        ? theme.alpha(theme.accent, 0.7)
                        : (copyMouse.containsMouse ? theme.alpha(theme.border, 0.65) : "transparent")

                    Row {
                        id: copyRow
                        anchors.centerIn: parent
                        spacing: 4

                        Text {
                            text: root.copied ? "󰄬" : "󰆏"
                            color: root.copied ? theme.accent : theme.muted
                            font.family: theme.fontFamily
                            font.pixelSize: Math.max(11, theme.fontSize - 1)
                            anchors.verticalCenter: parent.verticalCenter
                        }

                        Text {
                            text: root.copied ? "Copied" : "Copy"
                            color: root.copied ? theme.fg : theme.muted
                            font.family: theme.fontFamily
                            font.pixelSize: Math.max(10, theme.fontSize - 2)
                            anchors.verticalCenter: parent.verticalCenter
                        }
                    }

                    MouseArea {
                        id: copyMouse
                        anchors.fill: parent
                        hoverEnabled: true
                        cursorShape: Qt.PointingHandCursor
                        onClicked: root.copyToClipboard()
                    }
                }
            }
        }

        // Horizontally scrollable monospace code body
        Item {
            width: parent.width
            height: codeView.implicitHeight + 18 + (hScrollTrack.visible ? 6 : 0)

            Flickable {
                id: codeFlick
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.top: parent.top
                anchors.leftMargin: 10
                anchors.rightMargin: 10
                anchors.topMargin: 8
                height: codeView.implicitHeight + 4
                contentWidth: Math.max(width, codeView.implicitWidth + 4)
                contentHeight: codeView.implicitHeight
                flickableDirection: Flickable.HorizontalFlick
                boundsBehavior: Flickable.StopAtBounds
                clip: true

                TextEdit {
                    id: codeView
                    width: Math.max(codeFlick.width, implicitWidth)
                    readOnly: true
                    selectByMouse: true
                    textFormat: TextEdit.RichText
                    wrapMode: TextEdit.NoWrap
                    color: theme.fg
                    selectedTextColor: theme.bg
                    selectionColor: theme.accent
                    font.family: root.monoFamily
                    font.pixelSize: Math.max(11, theme.fontSize - 1)
                    text: CodeFormat.highlightCode(root.code, root.language, {
                        keyword: "#c792ea",
                        string: "#98c379",
                        comment: String(theme.muted),
                        number: "#d19a66",
                        builtin: "#7dc4e4",
                        decor: String(theme.warning)
                    })
                }
            }

            // Subtle horizontal scrollbar indicator when code exceeds card width
            Rectangle {
                id: hScrollTrack
                visible: codeFlick.contentWidth > codeFlick.width + 2
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.bottom: parent.bottom
                anchors.leftMargin: 10
                anchors.rightMargin: 10
                anchors.bottomMargin: 4
                height: 3
                radius: 1.5
                color: theme.alpha(theme.border, 0.28)

                Rectangle {
                    height: parent.height
                    radius: 1.5
                    color: theme.alpha(theme.accent, 0.65)
                    width: Math.max(24, parent.width * (codeFlick.width / Math.max(1, codeFlick.contentWidth)))
                    x: (parent.width - width) * (
                        codeFlick.contentX / Math.max(1, codeFlick.contentWidth - codeFlick.width)
                    )
                }
            }
        }
    }
}
