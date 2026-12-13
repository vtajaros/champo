import QtQuick

// Pixel-art Siamese cat butler mascot reacting live to CHAMPO's backend FSM state.
// Easter egg: click/pet Champo 3 times for a playful meow, 5+ times for a warm purr!
Item {
    id: root

    property string state: "IDLE"
    property bool connected: true
    property bool listening: false
    property bool speaking: false
    property var client: null
    property bool interactive: true
    property bool heroGlow: false
    required property var theme

    signal petted(string reaction)

    implicitWidth: 36
    implicitHeight: 36

    property real pulsePhase: 0.0
    property real speakScale: 1.0
    property real petBounce: 1.0
    property int petClicks: 0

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

    Timer {
        id: petResetTimer
        interval: 2600
        onTriggered: root.petClicks = 0
    }

    SequentialAnimation {
        id: bounceAnim
        NumberAnimation { target: root; property: "petBounce"; to: 1.13; duration: 90; easing.type: Easing.OutQuad }
        NumberAnimation { target: root; property: "petBounce"; to: 0.96; duration: 90; easing.type: Easing.InOutQuad }
        NumberAnimation { target: root; property: "petBounce"; to: 1.00; duration: 110; easing.type: Easing.OutBack }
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

    // Soft ambient hero glow behind the big center mascot
    Rectangle {
        visible: root.heroGlow
        anchors.centerIn: parent
        width: parent.width + 26
        height: parent.height + 26
        radius: width / 2
        color: theme.alpha(theme.accent, 0.09)
        border.width: 1
        border.color: theme.alpha(theme.accent, 0.16)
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
        border.width: (root.effectiveMood === "LISTENING" || root.effectiveMood === "SPEAKING") ? 2 : 1.4
        border.color: root.ringColor
        scale: root.petBounce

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

    MouseArea {
        anchors.fill: parent
        enabled: root.interactive
        cursorShape: Qt.PointingHandCursor
        onClicked: {
            root.petClicks += 1;
            petResetTimer.restart();
            bounceAnim.restart();
            if (root.petClicks === 3) {
                if (root.client && root.client.playSfx) root.client.playSfx("meow");
                root.petted("meow");
            } else if (root.petClicks >= 5) {
                if (root.client && root.client.playSfx) root.client.playSfx("purr");
                root.petted("purr");
                root.petClicks = 0;
            }
        }
    }
}
