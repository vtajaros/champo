import QtQuick
import QtQuick.Layouts

// Centered overlay modal for inspecting/editing a Claude-style pasted_text attachment
// or previewing an attached image.
Item {
    id: root

    required property var theme
    property bool open: false
    property bool editable: true
    property int attachmentIndex: -1
    property string mode: "pasted_text" // "pasted_text" | "image"
    property string titleText: "Pasted Context"
    property string contentText: ""
    property string imagePath: ""

    signal saved(int index, string updatedText)
    signal closed()

    visible: open
    anchors.fill: parent
    z: 90

    function openPasted(index, attachment, canEdit) {
        root.mode = "pasted_text";
        root.attachmentIndex = index;
        root.editable = Boolean(canEdit);
        root.titleText = (attachment && attachment.title) ? String(attachment.title) : "Pasted Context";
        root.contentText = (attachment && attachment.content) ? String(attachment.content) : "";
        root.imagePath = "";
        root.open = true;
        Qt.callLater(function() {
            if (root.open && root.mode === "pasted_text") {
                editor.forceActiveFocus();
            }
        });
    }

    function openImage(attachment) {
        root.mode = "image";
        root.attachmentIndex = -1;
        root.editable = false;
        root.titleText = (attachment && attachment.name) ? String(attachment.name) : "Image Preview";
        root.imagePath = (attachment && attachment.path) ? ("file://" + String(attachment.path)) : "";
        root.contentText = "";
        root.open = true;
    }

    function close() {
        root.open = false;
        root.closed();
    }

    // Dimmed backdrop
    Rectangle {
        anchors.fill: parent
        color: theme.alpha("#000000", 0.58)

        MouseArea {
            anchors.fill: parent
            onClicked: root.close()
        }
    }

    // Modal card
    Rectangle {
        anchors.centerIn: parent
        width: Math.min(parent.width - 40, root.mode === "image" ? 680 : 620)
        height: Math.min(parent.height - 48, root.mode === "image" ? 540 : 460)
        radius: 14
        color: theme.surface
        border.width: 1
        border.color: theme.alpha(theme.border, 0.85)
        clip: true

        MouseArea {
            anchors.fill: parent
            onClicked: function(mouse) { mouse.accepted = true; }
        }

        ColumnLayout {
            anchors.fill: parent
            anchors.margins: 14
            spacing: 10

            // Header
            RowLayout {
                Layout.fillWidth: true
                spacing: 8

                Text {
                    text: root.mode === "image" ? "󰋩" : "󰅌"
                    color: theme.accent
                    font.family: theme.fontFamily
                    font.pixelSize: theme.fontSize + 2
                }

                Text {
                    text: root.titleText
                    color: theme.fg
                    font.family: theme.fontFamily
                    font.pixelSize: theme.fontSize + 1
                    font.weight: Font.DemiBold
                    elide: Text.ElideRight
                    Layout.fillWidth: true
                }

                Text {
                    visible: root.mode === "pasted_text"
                    readonly property int lc: editor.text.length > 0 ? editor.text.split("\n").length : 0
                    text: lc + " lines · " + editor.text.length + " chars"
                    color: theme.muted
                    font.family: theme.monoFontFamily || "JetBrains Mono"
                    font.pixelSize: Math.max(10, theme.fontSize - 3)
                }

                Rectangle {
                    width: 26
                    height: 26
                    radius: 6
                    color: closeModalMouse.containsMouse ? theme.alpha(theme.elevated, 0.9) : "transparent"

                    Text {
                        anchors.centerIn: parent
                        text: "✕"
                        color: closeModalMouse.containsMouse ? theme.fg : theme.muted
                        font.family: theme.fontFamily
                        font.pixelSize: Math.max(11, theme.fontSize - 2)
                    }

                    MouseArea {
                        id: closeModalMouse
                        anchors.fill: parent
                        hoverEnabled: true
                        cursorShape: Qt.PointingHandCursor
                        onClicked: root.close()
                    }
                }
            }

            Rectangle {
                Layout.fillWidth: true
                Layout.preferredHeight: 1
                color: theme.alpha(theme.border, 0.45)
            }

            // Body: Pasted text editor
            Rectangle {
                visible: root.mode === "pasted_text"
                Layout.fillWidth: true
                Layout.fillHeight: true
                radius: 8
                color: theme.bg
                border.width: 1
                border.color: theme.alpha(theme.border, 0.55)
                clip: true

                Flickable {
                    id: editorFlick
                    anchors.fill: parent
                    anchors.margins: 8
                    contentWidth: width
                    contentHeight: editor.implicitHeight + 8
                    flickableDirection: Flickable.VerticalFlick
                    boundsBehavior: Flickable.StopAtBounds
                    clip: true

                    TextEdit {
                        id: editor
                        width: editorFlick.width
                        wrapMode: TextEdit.Wrap
                        readOnly: !root.editable
                        selectByMouse: true
                        text: root.contentText
                        color: theme.fg
                        selectionColor: theme.accent
                        selectedTextColor: theme.bg
                        font.family: theme.monoFontFamily || "JetBrains Mono"
                        font.pixelSize: Math.max(11, theme.fontSize - 1)

                        Keys.onEscapePressed: root.close()
                    }
                }
            }

            // Body: Full image preview
            Rectangle {
                visible: root.mode === "image"
                Layout.fillWidth: true
                Layout.fillHeight: true
                radius: 8
                color: theme.bg
                clip: true

                Image {
                    anchors.fill: parent
                    anchors.margins: 8
                    source: root.imagePath
                    fillMode: Image.PreserveAspectFit
                    asynchronous: true
                    smooth: true
                }
            }

            // Footer buttons
            RowLayout {
                Layout.fillWidth: true
                spacing: 8

                Item { Layout.fillWidth: true }

                Rectangle {
                    Layout.preferredHeight: 30
                    implicitWidth: cancelTxt.implicitWidth + 24
                    radius: 7
                    color: cancelMouse.containsMouse ? theme.alpha(theme.elevated, 0.95) : theme.alpha(theme.elevated, 0.55)
                    border.width: 1
                    border.color: theme.alpha(theme.border, 0.6)

                    Text {
                        id: cancelTxt
                        anchors.centerIn: parent
                        text: root.editable && root.mode === "pasted_text" ? "Cancel" : "Close"
                        color: theme.fg
                        font.family: theme.fontFamily
                        font.pixelSize: Math.max(11, theme.fontSize - 1)
                    }

                    MouseArea {
                        id: cancelMouse
                        anchors.fill: parent
                        hoverEnabled: true
                        cursorShape: Qt.PointingHandCursor
                        onClicked: root.close()
                    }
                }

                Rectangle {
                    visible: root.editable && root.mode === "pasted_text"
                    Layout.preferredHeight: 30
                    implicitWidth: saveTxt.implicitWidth + 24
                    radius: 7
                    color: saveMouse.containsMouse ? theme.alpha(theme.accent, 0.92) : theme.accent

                    Text {
                        id: saveTxt
                        anchors.centerIn: parent
                        text: "Save Changes"
                        color: theme.bg
                        font.family: theme.fontFamily
                        font.pixelSize: Math.max(11, theme.fontSize - 1)
                        font.weight: Font.DemiBold
                    }

                    MouseArea {
                        id: saveMouse
                        anchors.fill: parent
                        hoverEnabled: true
                        cursorShape: Qt.PointingHandCursor
                        onClicked: {
                            root.saved(root.attachmentIndex, editor.text);
                            root.close();
                        }
                    }
                }
            }
        }
    }
}
