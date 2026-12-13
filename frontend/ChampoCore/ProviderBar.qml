import QtQuick
import QtQuick.Layouts

// Compact provider, model, routing mode, and Gemini thinking_level selector bar.
ColumnLayout {
    id: root

    required property var client
    required property var theme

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

    function _cycleModel() {
        var prov = _activeProviderObj();
        if (!prov || !Array.isArray(prov.models) || prov.models.length <= 1) return;
        var idx = 0;
        for (var i = 0; i < prov.models.length; i++) {
            if (prov.models[i].id === client.activeModel) { idx = i; break; }
        }
        var nextModel = prov.models[(idx + 1) % prov.models.length];
        var patch = { provider: client.activeProvider, model: nextModel.id };
        // Clear thinking_level if the next model does not support the current level
        if (client.thinkingLevel !== null) {
            var levels = nextModel.supported_thinking_levels || [];
            if (levels.indexOf(client.thinkingLevel) === -1) {
                patch.thinking_level = null;
            }
        }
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

    // Row 1: Provider pills + Routing mode pill
    RowLayout {
        Layout.fillWidth: true
        spacing: 6

        Repeater {
            model: client.providers || []

            delegate: Rectangle {
                required property var modelData
                readonly property bool isActive: modelData.id === client.activeProvider
                readonly property bool hasKey: Boolean(modelData.has_key)

                Layout.preferredHeight: 26
                implicitWidth: provRow.implicitWidth + 16
                radius: 7
                color: isActive ? theme.alpha(theme.accent, 0.22) : theme.alpha(theme.surface, 0.9)
                border.width: 1
                border.color: isActive ? theme.accent : theme.alpha(theme.border, 0.55)
                opacity: client.busy ? 0.55 : 1.0

                RowLayout {
                    id: provRow
                    anchors.centerIn: parent
                    spacing: 6

                    Rectangle {
                        width: 6
                        height: 6
                        radius: 3
                        color: hasKey ? "#68b684" : theme.warning
                    }

                    Text {
                        text: modelData.label || modelData.id
                        color: isActive ? theme.fg : theme.muted
                        font.family: theme.fontFamily
                        font.pixelSize: Math.max(11, theme.fontSize - 1)
                        font.weight: isActive ? Font.DemiBold : Font.Normal
                    }
                }

                MouseArea {
                    anchors.fill: parent
                    enabled: client.connected && !client.busy && !isActive
                    cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                    onClicked: {
                        client.setProvider({
                            provider: modelData.id,
                            model: modelData.default_model
                        });
                    }
                }
            }
        }

        Item { Layout.fillWidth: true }

        // Manual / Auto routing pill
        Rectangle {
            Layout.preferredHeight: 26
            implicitWidth: routeLabel.implicitWidth + 16
            radius: 7
            color: client.routingMode === "auto" ? theme.alpha(theme.accent, 0.18) : theme.alpha(theme.surface, 0.85)
            border.width: 1
            border.color: client.routingMode === "auto" ? theme.accent : theme.alpha(theme.border, 0.5)
            opacity: client.busy ? 0.55 : 1.0

            Text {
                id: routeLabel
                anchors.centerIn: parent
                text: client.routingMode === "auto" ? "Route: Auto" : "Route: Manual"
                color: client.routingMode === "auto" ? theme.fg : theme.muted
                font.family: theme.fontFamily
                font.pixelSize: Math.max(11, theme.fontSize - 2)
            }

            MouseArea {
                anchors.fill: parent
                enabled: client.connected && !client.busy
                cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                onClicked: {
                    client.setProvider({
                        routing_mode: client.routingMode === "auto" ? "manual" : "auto"
                    });
                }
            }
        }
    }

    // Row 2: Compact model selector pill (left) + optional Think chip + merged Groq/Gemini usage bar (right)
    RowLayout {
        Layout.fillWidth: true
        spacing: 6

        Rectangle {
            Layout.preferredHeight: 28
            Layout.maximumWidth: 210
            implicitWidth: Math.min(210, modelRow.implicitWidth + 16)
            radius: 7
            color: theme.alpha(theme.surface, 0.85)
            border.width: 1
            border.color: theme.alpha(theme.border, 0.5)
            opacity: client.busy ? 0.55 : 1.0

            RowLayout {
                id: modelRow
                anchors.fill: parent
                anchors.leftMargin: 8
                anchors.rightMargin: 7
                spacing: 5

                Text {
                    Layout.fillWidth: true
                    text: client.activeModel || "No model"
                    color: theme.fg
                    elide: Text.ElideRight
                    font.family: theme.fontFamily
                    font.pixelSize: Math.max(10, theme.fontSize - 2)
                }

                Text {
                    text: "▾"
                    color: theme.muted
                    font.family: theme.fontFamily
                    font.pixelSize: Math.max(10, theme.fontSize - 2)
                }
            }

            MouseArea {
                anchors.fill: parent
                enabled: client.connected && !client.busy
                cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                onClicked: root._cycleModel()
            }
        }

        // Thinking level chip (shown only for models with supported_thinking_levels, e.g. Gemini 3.5+/4)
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

        UsageStrip {
            Layout.fillWidth: true
            client: root.client
            theme: root.theme
        }
    }
}
