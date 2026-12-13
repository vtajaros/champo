import QtQuick
import QtQuick.Layouts

// Compact grouped Provider · Model dropdown, Think chip, Route: Auto/Manual toggle, and UsageStrip.
ColumnLayout {
    id: root

    required property var client
    required property var theme

    property bool dropdownOpen: false

    spacing: 6

    function _activeProviderObj() {
        var list = client.providers || [];
        for (var i = 0; i < list.length; i++) {
            if (list[i] && list[i].id === client.activeProvider) return list[i];
        }
        return null;
    }

    function _activeModelObj() {
        var prov = _activeProviderObj();
        if (!prov || !Array.isArray(prov.models)) return null;
        for (var i = 0; i < prov.models.length; i++) {
            if (prov.models[i] && prov.models[i].id === client.activeModel) return prov.models[i];
        }
        return null;
    }

    function _selectModel(providerObj, modelObj) {
        if (!providerObj || !modelObj) return;
        var patch = {
            provider: providerObj.id,
            model: modelObj.id,
            routing_mode: "manual"
        };
        if (client.thinkingLevel !== null) {
            var levels = modelObj.supported_thinking_levels || [];
            if (levels.indexOf(client.thinkingLevel) === -1) {
                patch.thinking_level = null;
            }
        }
        root.dropdownOpen = false;
        client.setProvider(patch);
    }

    function _cycleThinkingLevel() {
        var modelObj = _activeModelObj();
        if (!modelObj || !Array.isArray(modelObj.supported_thinking_levels) || modelObj.supported_thinking_levels.length === 0) {
            return;
        }
        var options = [null].concat(modelObj.supported_thinking_levels);
        var idx = 0;
        for (var i = 0; i < options.length; i++) {
            if (options[i] === client.thinkingLevel) { idx = i; break; }
        }
        var nextLevel = options[(idx + 1) % options.length];
        client.setProvider({ thinking_level: nextLevel });
    }

    // Row 1: Single Provider · Model dropdown trigger + optional Think chip + Route: Auto/Manual pill
    RowLayout {
        Layout.fillWidth: true
        spacing: 6

        // Compact Provider · Model selector button
        Rectangle {
            readonly property var provObj: root._activeProviderObj()
            readonly property bool hasKey: Boolean(provObj && provObj.has_key)
            readonly property string provLabel: (provObj && provObj.label) ? provObj.label : (client.activeProvider || "Provider")

            Layout.fillWidth: true
            Layout.preferredHeight: 28
            radius: 7
            color: root.dropdownOpen ? theme.alpha(theme.accent, 0.16) : theme.alpha(theme.surface, 0.9)
            border.width: 1
            border.color: root.dropdownOpen ? theme.accent : theme.alpha(theme.border, 0.55)
            opacity: client.busy ? 0.55 : 1.0

            RowLayout {
                anchors.fill: parent
                anchors.leftMargin: 9
                anchors.rightMargin: 8
                spacing: 6

                Rectangle {
                    width: 6
                    height: 6
                    radius: 3
                    color: parent.parent.hasKey ? "#68b684" : theme.warning
                }

                Text {
                    Layout.fillWidth: true
                    text: parent.parent.provLabel + " · " + (client.activeModel || "No model")
                    color: theme.fg
                    elide: Text.ElideRight
                    font.family: theme.fontFamily
                    font.pixelSize: Math.max(11, theme.fontSize - 2)
                    font.weight: Font.Medium
                }

                Text {
                    text: root.dropdownOpen ? "▴" : "▾"
                    color: theme.muted
                    font.family: theme.fontFamily
                    font.pixelSize: Math.max(10, theme.fontSize - 2)
                }
            }

            MouseArea {
                anchors.fill: parent
                enabled: client.connected && !client.busy
                cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                onClicked: root.dropdownOpen = !root.dropdownOpen
            }
        }

        // Thinking level chip (shown only for models with supported_thinking_levels)
        Rectangle {
            readonly property var modelObj: root._activeModelObj()
            readonly property bool supported: Boolean(modelObj && modelObj.supported_thinking_levels && modelObj.supported_thinking_levels.length > 0)
            visible: supported
            Layout.preferredHeight: 28
            implicitWidth: thinkText.implicitWidth + 12
            radius: 7
            color: client.thinkingLevel ? theme.alpha(theme.accent, 0.18) : theme.alpha(theme.surface, 0.85)
            border.width: 1
            border.color: client.thinkingLevel ? theme.accent : theme.alpha(theme.border, 0.5)
            opacity: client.busy ? 0.55 : 1.0

            Text {
                id: thinkText
                anchors.centerIn: parent
                text: "Think: " + (client.thinkingLevel ? String(client.thinkingLevel) : "default")
                color: client.thinkingLevel ? theme.fg : theme.muted
                font.family: theme.fontFamily
                font.pixelSize: Math.max(10, theme.fontSize - 2)
            }

            MouseArea {
                anchors.fill: parent
                enabled: client.connected && !client.busy && parent.supported
                cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                onClicked: root._cycleThinkingLevel()
            }
        }

        // Manual / Auto routing pill (always visible on the right)
        Rectangle {
            Layout.preferredHeight: 28
            implicitWidth: routeLabel.implicitWidth + 16
            radius: 7
            color: client.routingMode === "auto" ? theme.alpha(theme.accent, 0.2) : theme.alpha(theme.surface, 0.85)
            border.width: 1
            border.color: client.routingMode === "auto" ? theme.accent : theme.alpha(theme.border, 0.5)
            opacity: client.busy ? 0.55 : 1.0

            Text {
                id: routeLabel
                anchors.centerIn: parent
                text: client.routingMode === "auto" ? "Route: Auto" : "Route: Manual"
                color: client.routingMode === "auto" ? theme.fg : theme.muted
                font.family: theme.fontFamily
                font.pixelSize: Math.max(10, theme.fontSize - 2)
                font.weight: client.routingMode === "auto" ? Font.DemiBold : Font.Normal
            }

            MouseArea {
                anchors.fill: parent
                enabled: client.connected && !client.busy
                cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                onClicked: {
                    root.dropdownOpen = false;
                    client.setProvider({
                        routing_mode: client.routingMode === "auto" ? "manual" : "auto"
                    });
                }
            }
        }
    }

    // Grouped Provider -> Models dropdown list
    Rectangle {
        visible: root.dropdownOpen
        Layout.fillWidth: true
        Layout.preferredHeight: visible ? Math.min(260, dropdownCol.implicitHeight + 12) : 0
        radius: 8
        color: theme.alpha(theme.surface, 0.98)
        border.width: 1
        border.color: theme.alpha(theme.border, 0.7)
        clip: true

        Flickable {
            anchors.fill: parent
            anchors.margins: 6
            contentHeight: dropdownCol.implicitHeight
            clip: true
            boundsBehavior: Flickable.StopAtBounds

            ColumnLayout {
                id: dropdownCol
                width: parent.width
                spacing: 6

                Repeater {
                    model: client.providers || []

                    delegate: ColumnLayout {
                        id: provGroup
                        required property var modelData
                        readonly property bool hasKey: Boolean(modelData && modelData.has_key)

                        Layout.fillWidth: true
                        spacing: 2

                        // Provider section header
                        RowLayout {
                            Layout.fillWidth: true
                            Layout.leftMargin: 4
                            Layout.rightMargin: 4
                            Layout.topMargin: 2
                            spacing: 6

                            Rectangle {
                                width: 6
                                height: 6
                                radius: 3
                                color: provGroup.hasKey ? "#68b684" : theme.warning
                            }

                            Text {
                                text: (provGroup.modelData.label || provGroup.modelData.id)
                                color: theme.muted
                                font.family: theme.fontFamily
                                font.pixelSize: Math.max(10, theme.fontSize - 3)
                                font.weight: Font.DemiBold
                            }

                            Item { Layout.fillWidth: true }

                            Text {
                                text: provGroup.hasKey ? "ready" : "no key"
                                color: provGroup.hasKey ? "#68b684" : theme.warning
                                font.family: theme.fontFamily
                                font.pixelSize: Math.max(9, theme.fontSize - 4)
                                opacity: 0.85
                            }
                        }

                        // Models belonging to this provider
                        Repeater {
                            model: (provGroup.modelData && provGroup.modelData.models) ? provGroup.modelData.models : []

                            delegate: Rectangle {
                                id: modelItem
                                required property var modelData
                                readonly property bool isSelected: (
                                    provGroup.modelData.id === client.activeProvider &&
                                    modelData.id === client.activeModel
                                )

                                Layout.fillWidth: true
                                Layout.preferredHeight: 26
                                radius: 6
                                color: isSelected
                                    ? theme.alpha(theme.accent, 0.22)
                                    : (itemMouse.containsMouse ? theme.alpha(theme.fg, 0.08) : "transparent")
                                border.width: isSelected ? 1 : 0
                                border.color: theme.accent

                                RowLayout {
                                    anchors.fill: parent
                                    anchors.leftMargin: 16
                                    anchors.rightMargin: 8
                                    spacing: 6

                                    Text {
                                        Layout.fillWidth: true
                                        text: modelItem.modelData.id
                                        color: modelItem.isSelected ? theme.fg : (provGroup.hasKey ? theme.fg : theme.muted)
                                        elide: Text.ElideRight
                                        font.family: theme.fontFamily
                                        font.pixelSize: Math.max(11, theme.fontSize - 2)
                                        font.weight: modelItem.isSelected ? Font.DemiBold : Font.Normal
                                    }

                                    Text {
                                        visible: modelItem.isSelected
                                        text: "✓"
                                        color: theme.accent
                                        font.family: theme.fontFamily
                                        font.pixelSize: Math.max(11, theme.fontSize - 2)
                                    }
                                }

                                MouseArea {
                                    id: itemMouse
                                    anchors.fill: parent
                                    hoverEnabled: true
                                    enabled: client.connected && !client.busy
                                    cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                                    onClicked: root._selectModel(provGroup.modelData, modelItem.modelData)
                                }
                            }
                        }
                    }
                }
            }
        }
    }

    // Row 2: Dynamic multi-provider session usage strip
    UsageStrip {
        Layout.fillWidth: true
        client: root.client
        theme: root.theme
    }
}
