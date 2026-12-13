import QtQuick
import QtQuick.Layouts

// 3-sample 'Hey Google'-style personal voice enrollment card inside ChampoDrawer.
Rectangle {
    id: root

    required property var client
    required property var theme
    property bool open: false
    property bool recording: false
    property int currentStep: 1
    property int enrolledCount: 0
    property string statusHint: "Record 3 samples of your voice saying 'Hey Champo'."

    visible: open
    implicitHeight: visible ? col.implicitHeight + 20 : 0
    radius: 10
    color: theme.alpha(theme.elevated, 0.96)
    border.width: 1
    border.color: theme.alpha(theme.accent, 0.65)

    ColumnLayout {
        id: col
        anchors.fill: parent
        anchors.margins: 10
        spacing: 8

        RowLayout {
            Layout.fillWidth: true
            Text {
                text: "Enroll 'Hey Champo' (" + root.enrolledCount + "/3)"
                color: theme.fg
                font.family: theme.fontFamily
                font.pixelSize: Math.max(11, theme.fontSize - 1)
                font.weight: Font.DemiBold
            }
            Item { Layout.fillWidth: true }
            Text {
                text: "Close"
                color: theme.muted
                font.family: theme.fontFamily
                font.pixelSize: Math.max(10, theme.fontSize - 2)
                MouseArea {
                    anchors.fill: parent
                    cursorShape: Qt.PointingHandCursor
                    onClicked: root.open = false
                }
            }
        }

        Text {
            Layout.fillWidth: true
            wrapMode: Text.WordWrap
            color: theme.muted
            font.family: theme.fontFamily
            font.pixelSize: Math.max(11, theme.fontSize - 2)
            text: root.recording
                ? ("Listening… say 'Hey Champo' now (" + root.currentStep + "/3)")
                : root.statusHint
        }

        RowLayout {
            Layout.fillWidth: true
            spacing: 6

            Rectangle {
                Layout.fillWidth: true
                Layout.preferredHeight: 28
                radius: 7
                color: root.recording ? theme.warning : theme.accent
                opacity: (!client.connected || client.busy) ? 0.5 : 1.0

                Text {
                    anchors.centerIn: parent
                    text: root.recording
                        ? "Recording (2.2s)…"
                        : ("Record sample " + root.currentStep + "/3")
                    color: theme.bg
                    font.family: theme.fontFamily
                    font.pixelSize: Math.max(11, theme.fontSize - 1)
                    font.weight: Font.DemiBold
                }

                MouseArea {
                    anchors.fill: parent
                    enabled: client.connected && !client.busy && !root.recording
                    cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                    onClicked: {
                        root.recording = true;
                        var step = root.currentStep;
                        client.enrollWakeSample(step, function(ok, data, err) {
                            root.recording = false;
                            if (ok && data) {
                                root.enrolledCount = Number(data.enrolled_count || step);
                                if (root.enrolledCount >= 3) {
                                    root.currentStep = 1;
                                    root.statusHint = "Voice enrolled (3/3)! Say 'Hey Champo' hands-free.";
                                } else {
                                    root.currentStep = Math.min(3, step + 1);
                                    root.statusHint = "Saved sample " + step + "/3. Click again for next sample.";
                                }
                            } else {
                                root.statusHint = err || "Recording failed — try again.";
                            }
                        });
                    }
                }
            }

            Rectangle {
                Layout.preferredHeight: 28
                implicitWidth: clearLbl.implicitWidth + 16
                radius: 7
                color: theme.alpha(theme.surface, 0.9)
                border.width: 1
                border.color: theme.alpha(theme.border, 0.6)

                Text {
                    id: clearLbl
                    anchors.centerIn: parent
                    text: "Reset"
                    color: theme.muted
                    font.family: theme.fontFamily
                    font.pixelSize: Math.max(11, theme.fontSize - 2)
                }

                MouseArea {
                    anchors.fill: parent
                    enabled: client.connected && !root.recording
                    cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
                    onClicked: {
                        client.clearWakeEnrollment(function(ok) {
                            if (ok) {
                                root.enrolledCount = 0;
                                root.currentStep = 1;
                                root.statusHint = "Cleared. Record 3 samples of 'Hey Champo'.";
                            }
                        });
                    }
                }
            }
        }
    }
}
