import QtQuick

// Pixel-art Siamese cat butler mascot reacting live to CHAMPO's backend FSM state.
Item {
    id: root

    property string state: "IDLE"
    property bool connected: true
    property bool listening: false
    property bool speaking: false
    required property var theme

    implicitWidth: 36
    implicitHeight: 36

    property real pulsePhase: 0.0
    property real speakScale: 1.0

    readonly property string effectiveMood: {
        if (!connected) return "OFFLINE";
        if (listening || state === "LISTENING") return "LISTENING";
        if (speaking || state === "SPEAKING") return "SPEAKING";
        if (state === "EXECUTING") return "EXECUTING";
        if (state === "PROCESSING") return "PROCESSING";
        if (state === "ERROR") return "ERROR";
        return "IDLE";
    }

    readonly property color ringColor: {
        if (effectiveMood === "OFFLINE") return theme.alpha(theme.muted, 0.35);
        if (effectiveMood === "LISTENING") return theme.accent;
        if (effectiveMood === "SPEAKING") return theme.accent;
        if (effectiveMood === "PROCESSING" || effectiveMood === "EXECUTING") return theme.warning;
        if (effectiveMood === "ERROR") return theme.critical;
        return theme.alpha(theme.accent, 0.65);
    }

    SequentialAnimation on pulsePhase {
        loops: Animation.Infinite
        running: root.visible && (root.effectiveMood === "LISTENING" || root.effectiveMood === "PROCESSING" || root.effectiveMood === "EXECUTING")
        NumberAnimation { to: 1.0; duration: 600; easing.type: Easing.InOutSine }
        NumberAnimation { to: 0.0; duration: 600; easing.type: Easing.InOutSine }
    }

    SequentialAnimation on speakScale {
        loops: Animation.Infinite
        running: root.visible && root.effectiveMood === "SPEAKING"
        NumberAnimation { to: 1.05; duration: 180; easing.type: Easing.InOutQuad }
        NumberAnimation { to: 1.00; duration: 180; easing.type: Easing.InOutQuad }
    }

    // Subtle outer acoustic/status halo when active
    Rectangle {
        anchors.centerIn: parent
        width: parent.width + 6 * root.pulsePhase
        height: parent.height + 6 * root.pulsePhase
        radius: width / 2
        color: "transparent"
        border.width: 1.5
        border.color: theme.alpha(root.ringColor, 0.45 * (1.0 - root.pulsePhase * 0.5))
        visible: root.effectiveMood === "LISTENING" || root.effectiveMood === "PROCESSING" || root.effectiveMood === "EXECUTING"
    }

    // Circular mascot badge
    Rectangle {
        anchors.fill: parent
        radius: width / 2
        color: theme.alpha(theme.surface, 0.96)
        border.width: (root.effectiveMood === "LISTENING" || root.effectiveMood === "SPEAKING") ? 2 : 1.2
        border.color: root.ringColor

        Image {
            anchors.fill: parent
            anchors.margins: 2
            source: Qt.resolvedUrl("assets/champo-mascot.png")
            fillMode: Image.PreserveAspectFit
            smooth: true
            mipmap: true
            opacity: root.effectiveMood === "OFFLINE" ? 0.5 : 1.0
            scale: root.effectiveMood === "SPEAKING" ? root.speakScale : 1.0
            transformOrigin: Item.Center
        }
    }
}
