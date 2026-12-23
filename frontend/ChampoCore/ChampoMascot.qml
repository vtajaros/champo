import QtQuick

// Pixel-art Siamese cat butler mascot reacting live to CHAMPO's backend FSM state.
// - Thinking / Executing: calm ring + Instagram/Messenger-style corner '•••' typing bubble
// - Speaking: voice-level-driven pulse scale & outer halo (completely still during pauses)
// - Easter egg: click/pet Champo 3 times for a playful meow, 5+ times for a warm purr!
Item {
    id: root

    property string state: "IDLE"
    property bool connected: true
    property bool listening: false
    property bool speaking: false
    property real voiceLevel: 0.0
    property bool showTypingBadge: true
    property var client: null
    property bool interactive: true
    property bool heroGlow: false
    required property var theme

    signal petted(string reaction)

    implicitWidth: 36
    implicitHeight: 36

    property real pulsePhase: 0.0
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

    readonly property bool isThinking: effectiveMood === "PROCESSING" || effectiveMood === "EXECUTING"

    // Smoothly follows live TTS playback amplitude [0..1]; drops to 0 during pauses
    property real smoothedLevel: (effectiveMood === "SPEAKING")
        ? Math.max(0.0, Math.min(1.0, voiceLevel))
        : 0.0

    Behavior on smoothedLevel {
        NumberAnimation {
            duration: 65
            easing.type: Easing.OutQuad
        }
    }

    readonly property real speakScale: 1.0 + 0.08 * smoothedLevel

    readonly property color ringColor: {
        if (effectiveMood === "OFFLINE") return theme.alpha(theme.muted, 0.35);
        if (effectiveMood === "LISTENING") return theme.accent;
        if (effectiveMood === "SPEAKING") return theme.alpha(theme.accent, 0.65 + 0.35 * smoothedLevel);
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

    // Listening pulse ring only (no pulsing during thinking)
    SequentialAnimation on pulsePhase {
        loops: Animation.Infinite
        running: root.visible && root.effectiveMood === "LISTENING"
        NumberAnimation { to: 1.0; duration: 600; easing.type: Easing.InOutSine }
        NumberAnimation { to: 0.0; duration: 600; easing.type: Easing.InOutSine }
    }

    // Subtle ambient aura behind hero mascot (no heavy ring or border)
    Rectangle {
        visible: root.heroGlow
        anchors.centerIn: parent
        width: parent.width + 18
        height: parent.height + 18
        radius: width / 2
        color: theme.alpha(theme.accent, 0.05)
    }

    // Acoustic halo while listening
    Rectangle {
        anchors.centerIn: parent
        width: parent.width + 6 * root.pulsePhase
        height: parent.height + 6 * root.pulsePhase
        radius: width / 2
        color: "transparent"
        border.width: 1.5
        border.color: theme.alpha(root.ringColor, 0.45 * (1.0 - root.pulsePhase * 0.5))
        visible: root.effectiveMood === "LISTENING"
    }

    // Live voice-synced halo while speaking (expands & brightens with TTS amplitude, still during pauses)
    Rectangle {
        anchors.centerIn: parent
        width: parent.width + 10 * root.smoothedLevel
        height: parent.height + 10 * root.smoothedLevel
        radius: width / 2
        color: "transparent"
        border.width: 1.4 + 1.2 * root.smoothedLevel
        border.color: theme.alpha(theme.accent, 0.72 * root.smoothedLevel)
        visible: root.effectiveMood === "SPEAKING" && root.smoothedLevel > 0.015
    }

    // Clean ringless mascot badge (only shows a reactive border when listening/speaking/error)
    Rectangle {
        anchors.fill: parent
        radius: width / 2
        color: root.heroGlow ? "transparent" : theme.alpha(theme.surface, 0.75)
        border.width: (root.effectiveMood === "LISTENING"
            || (root.effectiveMood === "SPEAKING" && root.smoothedLevel > 0.05)
            || root.effectiveMood === "ERROR") ? 1.5 : 0
        border.color: root.ringColor
        scale: root.petBounce

        Image {
            anchors.fill: parent
            anchors.margins: root.heroGlow ? 0 : 1
            source: Qt.resolvedUrl("assets/champo-mascot.png")
            fillMode: Image.PreserveAspectFit
            smooth: true
            mipmap: true
            opacity: root.effectiveMood === "OFFLINE" ? 0.5 : 1.0
            scale: root.effectiveMood === "SPEAKING" ? root.speakScale : 1.0
            transformOrigin: Item.Center
        }
    }

    // Instagram / Messenger-style corner '•••' typing bubble while thinking / executing tools
    Rectangle {
        id: typingBadge
        visible: root.showTypingBadge && root.isThinking
        z: 3
        anchors.right: parent.right
        anchors.bottom: parent.bottom
        anchors.rightMargin: -4
        anchors.bottomMargin: -2
        readonly property int dotSz: Math.max(3, Math.round(root.width * 0.095))
        readonly property int dotGap: Math.max(2, Math.round(dotSz * 0.65))
        width: dotSz * 3 + dotGap * 2 + Math.max(8, dotSz * 2)
        height: dotSz + Math.max(8, Math.round(dotSz * 2.1))
        radius: height / 2
        color: theme.elevated
        border.width: 1
        border.color: theme.alpha(theme.border, 0.85)

        Row {
            anchors.centerIn: parent
            spacing: typingBadge.dotGap

            Repeater {
                model: 3
                delegate: Item {
                    required property int index
                    width: typingBadge.dotSz
                    height: typingBadge.dotSz

                    Rectangle {
                        id: dotRect
                        width: typingBadge.dotSz
                        height: typingBadge.dotSz
                        radius: width / 2
                        color: theme.fg
                        opacity: 0.35
                        y: 0

                        SequentialAnimation {
                            loops: Animation.Infinite
                            running: typingBadge.visible && root.visible
                            PauseAnimation { duration: index * 140 }
                            ParallelAnimation {
                                NumberAnimation { target: dotRect; property: "y"; to: -2.2; duration: 220; easing.type: Easing.OutQuad }
                                NumberAnimation { target: dotRect; property: "opacity"; to: 1.0; duration: 220; easing.type: Easing.OutQuad }
                            }
                            ParallelAnimation {
                                NumberAnimation { target: dotRect; property: "y"; to: 0; duration: 220; easing.type: Easing.InQuad }
                                NumberAnimation { target: dotRect; property: "opacity"; to: 0.35; duration: 220; easing.type: Easing.InQuad }
                            }
                            PauseAnimation { duration: (2 - index) * 140 + 220 }
                        }
                    }
                }
            }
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
