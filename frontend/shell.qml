//@ pragma UseQApplication
import QtQuick
import Quickshell
import Quickshell.Wayland
import "ChampoCore"

// Standalone Quickshell dev harness for open-source users and isolated testing:
//   quickshell -p frontend/shell.qml
ShellRoot {
    id: root

    ChampoClient {
        id: champoClient
    }

    ChampoThemeDefaults {
        id: standaloneTheme
    }

    PanelWindow {
        id: panel
        visible: true
        color: "transparent"
        exclusionMode: ExclusionMode.Ignore
        WlrLayershell.namespace: "champo-standalone"
        WlrLayershell.layer: WlrLayer.Overlay
        WlrLayershell.keyboardFocus: WlrKeyboardFocus.OnDemand

        anchors {
            top: true
            right: true
        }
        margins {
            top: 48
            right: 16
        }
        implicitWidth: 440
        implicitHeight: 620

        Rectangle {
            anchors.fill: parent
            radius: standaloneTheme.radius
            color: standaloneTheme.alpha(standaloneTheme.shellBg, 0.96)
            border.width: 1
            border.color: standaloneTheme.border

            ChampoChatView {
                anchors.fill: parent
                anchors.margins: 14
                client: champoClient
                theme: standaloneTheme
                onCloseRequested: Qt.quit()
            }
        }
    }
}
