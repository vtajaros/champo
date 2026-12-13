import QtQuick

// Animated vector Siamese cat butler mascot reacting live to CHAMPO's backend FSM state.
Item {
    id: root

    property string state: "IDLE"
    property bool connected: true
    property bool listening: false
    property bool speaking: false
    required property var theme

    implicitWidth: 36
    implicitHeight: 36

    property real breathPhase: 0.0
    property real speakPhase: 0.0
    property bool blinking: false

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
        if (effectiveMood === "LISTENING") return "#ef4444";
        if (effectiveMood === "SPEAKING") return theme.accent;
        if (effectiveMood === "PROCESSING" || effectiveMood === "EXECUTING") return theme.warning;
        if (effectiveMood === "ERROR") return theme.critical;
        return theme.alpha(theme.accent, 0.55);
    }

    // Gentle breathing / listening pulse
    SequentialAnimation on breathPhase {
        loops: Animation.Infinite
        running: root.visible && root.connected
        NumberAnimation { to: 1.0; duration: root.effectiveMood === "LISTENING" ? 550 : 1800; easing.type: Easing.InOutSine }
        NumberAnimation { to: 0.0; duration: root.effectiveMood === "LISTENING" ? 550 : 1800; easing.type: Easing.InOutSine }
    }

    // Mouth / bowtie cadence while speaking
    SequentialAnimation on speakPhase {
        loops: Animation.Infinite
        running: root.visible && root.effectiveMood === "SPEAKING"
        NumberAnimation { to: 1.0; duration: 150; easing.type: Easing.InOutQuad }
        NumberAnimation { to: 0.0; duration: 150; easing.type: Easing.InOutQuad }
    }

    // Occasional natural blink in IDLE
    Timer {
        interval: 3800
        repeat: true
        running: root.visible && root.effectiveMood === "IDLE"
        onTriggered: {
            root.blinking = true;
            blinkEnd.restart();
        }
    }
    Timer {
        id: blinkEnd
        interval: 140
        repeat: false
        onTriggered: root.blinking = false
    }

    onEffectiveMoodChanged: canvas.requestPaint()
    onBreathPhaseChanged: canvas.requestPaint()
    onSpeakPhaseChanged: canvas.requestPaint()
    onBlinkingChanged: canvas.requestPaint()

    // Outer subtle reactive ring
    Rectangle {
        anchors.fill: parent
        radius: width / 2
        color: theme.alpha(theme.surface, 0.95)
        border.width: (root.effectiveMood === "LISTENING" || root.effectiveMood === "SPEAKING") ? 2 : 1
        border.color: root.ringColor
    }

    Canvas {
        id: canvas
        anchors.fill: parent
        anchors.margins: 2
        antialiasing: true

        onPaint: {
            var ctx = getContext("2d");
            var w = width;
            var h = height;
            ctx.reset();
            ctx.clearRect(0, 0, w, h);

            var bobY = (root.breathPhase - 0.5) * (h * 0.03);
            var cx = w * 0.5;
            var cy = h * 0.54 + bobY;
            var r = Math.min(w, h) * 0.34;

            var sealDark = "#3b2c25";
            var cream = "#efe6d5";
            var eyeBlue = root.effectiveMood === "OFFLINE" ? "#77828a" : "#5fb3f6";
            var earLift = root.effectiveMood === "LISTENING" ? (r * 0.14) : 0;

            // Left & right Siamese pointed ears (seal chocolate)
            ctx.fillStyle = sealDark;
            ctx.beginPath();
            ctx.moveTo(cx - r * 0.85, cy - r * 0.25);
            ctx.lineTo(cx - r * 0.72, cy - r * 1.18 - earLift);
            ctx.lineTo(cx - r * 0.18, cy - r * 0.72);
            ctx.closePath();
            ctx.fill();

            ctx.beginPath();
            ctx.moveTo(cx + r * 0.85, cy - r * 0.25);
            ctx.lineTo(cx + r * 0.72, cy - r * 1.18 - earLift);
            ctx.lineTo(cx + r * 0.18, cy - r * 0.72);
            ctx.closePath();
            ctx.fill();

            // Cream head oval
            ctx.fillStyle = cream;
            ctx.beginPath();
            ctx.ellipse(cx - r * 0.88, cy - r * 0.78, r * 1.76, r * 1.52);
            ctx.fill();

            // Siamese seal-point facial mask
            ctx.fillStyle = sealDark;
            ctx.beginPath();
            ctx.ellipse(cx - r * 0.56, cy - r * 0.28, r * 1.12, r * 0.78);
            ctx.fill();

            // Eyes
            var eyeY = cy - r * 0.04;
            var eyeOffX = r * 0.30;
            var eyeR = r * 0.16;
            if (root.blinking || root.effectiveMood === "OFFLINE") {
                ctx.strokeStyle = cream;
                ctx.lineWidth = Math.max(1.2, r * 0.09);
                ctx.beginPath();
                ctx.moveTo(cx - eyeOffX - eyeR, eyeY);
                ctx.lineTo(cx - eyeOffX + eyeR, eyeY);
                ctx.moveTo(cx + eyeOffX - eyeR, eyeY);
                ctx.lineTo(cx + eyeOffX + eyeR, eyeY);
                ctx.stroke();
            } else {
                var gazeX = root.effectiveMood === "PROCESSING" ? (r * 0.06) : 0;
                ctx.fillStyle = eyeBlue;
                ctx.beginPath();
                ctx.arc(cx - eyeOffX + gazeX, eyeY, eyeR, 0, Math.PI * 2);
                ctx.arc(cx + eyeOffX + gazeX, eyeY, eyeR, 0, Math.PI * 2);
                ctx.fill();

                // Pupils
                ctx.fillStyle = "#16191d";
                var pupilR = root.effectiveMood === "ERROR" ? eyeR * 0.38 : eyeR * 0.52;
                ctx.beginPath();
                ctx.arc(cx - eyeOffX + gazeX, eyeY, pupilR, 0, Math.PI * 2);
                ctx.arc(cx + eyeOffX + gazeX, eyeY, pupilR, 0, Math.PI * 2);
                ctx.fill();
            }

            // Tiny nose + mouth (animated when SPEAKING)
            ctx.fillStyle = "#d99b9b";
            ctx.beginPath();
            ctx.arc(cx, cy + r * 0.16, r * 0.08, 0, Math.PI * 2);
            ctx.fill();

            if (root.effectiveMood === "SPEAKING" && root.speakPhase > 0.35) {
                ctx.fillStyle = "#e8c4b8";
                ctx.beginPath();
                ctx.ellipse(cx - r * 0.12, cy + r * 0.25, r * 0.24, r * 0.16 * root.speakPhase);
                ctx.fill();
            }

            // Crisp butler tuxedo collar + bowtie
            var bowY = cy + r * 0.72;
            var bowScale = root.effectiveMood === "SPEAKING" ? (1.0 + 0.08 * root.speakPhase) : 1.0;
            ctx.fillStyle = "#f5f2eb";
            ctx.beginPath();
            ctx.moveTo(cx - r * 0.44, bowY - r * 0.12);
            ctx.lineTo(cx, bowY + r * 0.14);
            ctx.lineTo(cx + r * 0.44, bowY - r * 0.12);
            ctx.closePath();
            ctx.fill();

            // Bowtie (accent color)
            ctx.fillStyle = String(root.ringColor);
            ctx.beginPath();
            ctx.moveTo(cx, bowY);
            ctx.lineTo(cx - r * 0.30 * bowScale, bowY - r * 0.15 * bowScale);
            ctx.lineTo(cx - r * 0.30 * bowScale, bowY + r * 0.15 * bowScale);
            ctx.closePath();
            ctx.fill();

            ctx.beginPath();
            ctx.moveTo(cx, bowY);
            ctx.lineTo(cx + r * 0.30 * bowScale, bowY - r * 0.15 * bowScale);
            ctx.lineTo(cx + r * 0.30 * bowScale, bowY + r * 0.15 * bowScale);
            ctx.closePath();
            ctx.fill();
        }
    }
}
