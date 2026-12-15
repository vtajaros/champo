import QtQuick
import QtQuick.Layouts

// Styled Markdown table card with tinted header row, subtle zebra striping,
// selectable cells, and horizontal scroll fallback for wide tables.
Rectangle {
    id: root

    required property var theme
    property var headers: []
    property var rows: []

    readonly property int colCount: Math.max(1, (headers || []).length)
    readonly property int minTableWidth: colCount * 110

    radius: 10
    color: theme.alpha(theme.surface, 0.92)
    border.width: 1
    border.color: theme.alpha(theme.border, 0.65)
    implicitHeight: tableCol.implicitHeight + 2
    height: implicitHeight
    clip: true

    Flickable {
        id: hFlick
        anchors.fill: parent
        anchors.margins: 1
        contentWidth: Math.max(width, root.minTableWidth)
        contentHeight: tableCol.implicitHeight
        flickableDirection: Flickable.HorizontalFlick
        boundsBehavior: Flickable.StopAtBounds
        clip: true

        Column {
            id: tableCol
            width: hFlick.contentWidth
            spacing: 0

            // Header row
            Rectangle {
                width: parent.width
                height: Math.max(30, headerRow.implicitHeight + 12)
                color: theme.alpha(theme.elevated, 0.85)

                Row {
                    id: headerRow
                    anchors.fill: parent
                    anchors.leftMargin: 10
                    anchors.rightMargin: 10
                    spacing: 10

                    Repeater {
                        model: root.headers || []
                        delegate: TextEdit {
                            required property var modelData
                            width: Math.max(80, (headerRow.width - (root.colCount - 1) * 10) / root.colCount)
                            anchors.verticalCenter: parent.verticalCenter
                            readOnly: true
                            selectByMouse: true
                            textFormat: TextEdit.MarkdownText
                            wrapMode: TextEdit.Wrap
                            text: String(modelData || "")
                            color: theme.fg
                            selectedTextColor: theme.bg
                            selectionColor: theme.accent
                            font.family: theme.fontFamily
                            font.pixelSize: Math.max(11, theme.fontSize - 1)
                            font.weight: Font.DemiBold
                        }
                    }
                }

                Rectangle {
                    anchors.left: parent.left
                    anchors.right: parent.right
                    anchors.bottom: parent.bottom
                    height: 1
                    color: theme.alpha(theme.border, 0.65)
                }
            }

            // Data rows
            Repeater {
                model: root.rows || []

                delegate: Rectangle {
                    id: dataRowRect
                    required property var modelData
                    required property int index

                    width: tableCol.width
                    height: Math.max(28, cellsRow.implicitHeight + 12)
                    color: (index % 2 === 1) ? theme.alpha(theme.elevated, 0.32) : "transparent"

                    Row {
                        id: cellsRow
                        anchors.fill: parent
                        anchors.leftMargin: 10
                        anchors.rightMargin: 10
                        spacing: 10

                        Repeater {
                            model: dataRowRect.modelData || []
                            delegate: TextEdit {
                                required property var modelData
                                width: Math.max(80, (cellsRow.width - (root.colCount - 1) * 10) / root.colCount)
                                anchors.verticalCenter: parent.verticalCenter
                                readOnly: true
                                selectByMouse: true
                                textFormat: TextEdit.MarkdownText
                                wrapMode: TextEdit.Wrap
                                text: String(modelData || "")
                                color: theme.fg
                                selectedTextColor: theme.bg
                                selectionColor: theme.accent
                                font.family: theme.fontFamily
                                font.pixelSize: Math.max(11, theme.fontSize - 1)
                            }
                        }
                    }

                    Rectangle {
                        visible: dataRowRect.index < ((root.rows || []).length - 1)
                        anchors.left: parent.left
                        anchors.right: parent.right
                        anchors.bottom: parent.bottom
                        height: 1
                        color: theme.alpha(theme.border, 0.35)
                    }
                }
            }
        }
    }
}
