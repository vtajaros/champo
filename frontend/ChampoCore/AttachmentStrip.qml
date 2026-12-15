import QtQuick
import QtQuick.Layouts

// Claude-style attachment strip rendered above the composer text input (and reusable in user bubbles).
// Supports multiple "pasted_text" chips and at most 1 "image" thumbnail card.
Flow {
    id: root

    required property var theme
    property var attachments: []
    property bool editable: true

    signal removeRequested(int index)
    signal inspectPastedRequested(int index, var attachment)
    signal inspectImageRequested(var attachment)

    spacing: 8
    visible: (attachments || []).length > 0

    function _previewLines(text) {
        var s = String(text || "").replace(/\r\n/g, "\n").trim();
        var lines = s.split("\n");
        var out = [];
        for (var i = 0; i < Math.min(3, lines.length); i++) {
            out.push(lines[i]);
        }
        return out.join("\n");
    }

    Repeater {
        model: root.attachments || []

        delegate: Item {
            id: attDelegate
            required property var modelData
            required property int index
            readonly property bool isImage: modelData && modelData.type === "image"

            width: isImage ? 88 : 168
            height: 88

            // ==================== IMAGE THUMBNAIL CARD ====================
            Rectangle {
                visible: attDelegate.isImage
                anchors.fill: parent
                radius: 10
                color: theme.alpha(theme.elevated, 0.92)
                border.width: 1
                border.color: imgHover.containsMouse
                    ? theme.alpha(theme.accent, 0.7)
                    : theme.alpha(theme.border, 0.75)
                clip: true

                Image {
                    anchors.fill: parent
                    anchors.margins: 1
                    source: attDelegate.isImage && modelData.path ? ("file://" + String(modelData.path)) : ""
                    fillMode: Image.PreserveAspectCrop
                    asynchronous: true
                    smooth: true
                    mipmap: true
                    sourceSize.width: 176
                    sourceSize.height: 176
                }

                // Subtle bottom scrim + label
                Rectangle {
                    anchors.left: parent.left
                    anchors.right: parent.right
                    anchors.bottom: parent.bottom
                    height: 22
                    color: theme.alpha(theme.bg, 0.78)

                    Text {
                        anchors.fill: parent
                        anchors.leftMargin: 6
                        anchors.rightMargin: 6
                        verticalAlignment: Text.AlignVCenter
                        elide: Text.ElideRight
                        text: "IMG"
                        color: theme.fg
                        font.family: theme.fontFamily
                        font.pixelSize: Math.max(9, theme.fontSize - 4)
                        font.weight: Font.DemiBold
                    }
                }

                MouseArea {
                    id: imgHover
                    anchors.fill: parent
                    hoverEnabled: true
                    cursorShape: Qt.PointingHandCursor
                    onClicked: root.inspectImageRequested(attDelegate.modelData)
                }

                // Remove button (top-right)
                Rectangle {
                    visible: root.editable
                    anchors.top: parent.top
                    anchors.right: parent.right
                    anchors.margins: 4
                    width: 20
                    height: 20
                    radius: 10
                    color: imgRemoveMouse.containsMouse
                        ? theme.critical
                        : theme.alpha(theme.bg, 0.85)
                    border.width: 1
                    border.color: theme.alpha(theme.border, 0.65)

                    Text {
                        anchors.centerIn: parent
                        text: "✕"
                        color: theme.fg
                        font.family: theme.fontFamily
                        font.pixelSize: 9
                    }

                    MouseArea {
                        id: imgRemoveMouse
                        anchors.fill: parent
                        hoverEnabled: true
                        cursorShape: Qt.PointingHandCursor
                        onClicked: function(mouse) {
                            mouse.accepted = true;
                            root.removeRequested(attDelegate.index);
                        }
                    }
                }
            }

            // ==================== CLAUDE-STYLE PASTED TEXT CARD ====================
            Rectangle {
                visible: !attDelegate.isImage
                anchors.fill: parent
                radius: 10
                color: pasteCardMouse.containsMouse
                    ? theme.alpha(theme.elevated, 0.98)
                    : theme.alpha(theme.bg, 0.72)
                border.width: 1
                border.color: pasteCardMouse.containsMouse
                    ? theme.alpha(theme.accent, 0.55)
                    : theme.alpha(theme.border, 0.65)
                clip: true

                MouseArea {
                    id: pasteCardMouse
                    anchors.fill: parent
                    hoverEnabled: true
                    cursorShape: Qt.PointingHandCursor
                    onClicked: root.inspectPastedRequested(attDelegate.index, attDelegate.modelData)
                }

                ColumnLayout {
                    anchors.fill: parent
                    anchors.leftMargin: 9
                    anchors.rightMargin: 8
                    anchors.topMargin: 7
                    anchors.bottomMargin: 7
                    spacing: 4

                    // Faded 3-line text preview
                    Text {
                        Layout.fillWidth: true
                        Layout.fillHeight: true
                        text: root._previewLines(modelData ? modelData.content : "")
                        color: theme.muted
                        font.family: theme.fontFamily
                        font.pixelSize: Math.max(10, theme.fontSize - 3)
                        wrapMode: Text.Wrap
                        maximumLineCount: 3
                        elide: Text.ElideRight
                        lineHeight: 1.15
                    }

                    // Bottom bar: PASTED pill + line count + edit/remove icons
                    RowLayout {
                        Layout.fillWidth: true
                        spacing: 4

                        Rectangle {
                            height: 18
                            implicitWidth: pastedLbl.implicitWidth + 10
                            radius: 9
                            color: theme.alpha(theme.elevated, 0.95)
                            border.width: 1
                            border.color: theme.alpha(theme.border, 0.65)

                            Text {
                                id: pastedLbl
                                anchors.centerIn: parent
                                text: "PASTED"
                                color: theme.fg
                                opacity: 0.85
                                font.family: theme.fontFamily
                                font.pixelSize: Math.max(8, theme.fontSize - 5)
                                font.weight: Font.DemiBold
                                font.letterSpacing: 0.6
                            }
                        }

                        Text {
                            readonly property int lc: Number(modelData && modelData.line_count ? modelData.line_count : 0)
                            readonly property int cc: Number(modelData && modelData.char_count ? modelData.char_count : 0)
                            text: lc > 1 ? (lc + "L") : (cc + "c")
                            color: theme.muted
                            opacity: 0.72
                            font.family: theme.monoFontFamily || "JetBrains Mono"
                            font.pixelSize: Math.max(8, theme.fontSize - 5)
                        }

                        Item { Layout.fillWidth: true }

                        // Edit/View pencil button
                        Rectangle {
                            width: 20
                            height: 20
                            radius: 5
                            color: editBtnMouse.containsMouse
                                ? theme.alpha(theme.accent, 0.22)
                                : theme.alpha(theme.elevated, 0.85)
                            border.width: 1
                            border.color: theme.alpha(theme.border, 0.5)

                            Text {
                                anchors.centerIn: parent
                                text: root.editable ? "󰏫" : "󰈈"
                                color: editBtnMouse.containsMouse ? theme.accent : theme.muted
                                font.family: theme.fontFamily
                                font.pixelSize: 10
                            }

                            MouseArea {
                                id: editBtnMouse
                                anchors.fill: parent
                                hoverEnabled: true
                                cursorShape: Qt.PointingHandCursor
                                onClicked: function(mouse) {
                                    mouse.accepted = true;
                                    root.inspectPastedRequested(attDelegate.index, attDelegate.modelData);
                                }
                            }
                        }

                        // Remove button
                        Rectangle {
                            visible: root.editable
                            width: 20
                            height: 20
                            radius: 5
                            color: pasteRemoveMouse.containsMouse
                                ? theme.alpha(theme.critical, 0.24)
                                : "transparent"

                            Text {
                                anchors.centerIn: parent
                                text: "✕"
                                color: pasteRemoveMouse.containsMouse ? theme.critical : theme.muted
                                font.family: theme.fontFamily
                                font.pixelSize: 9
                            }

                            MouseArea {
                                id: pasteRemoveMouse
                                anchors.fill: parent
                                hoverEnabled: true
                                cursorShape: Qt.PointingHandCursor
                                onClicked: function(mouse) {
                                    mouse.accepted = true;
                                    root.removeRequested(attDelegate.index);
                                }
                            }
                        }
                    }
                }
            }
        }
    }
}
