import QtQuick

QtObject {
    id: root

    property color bg: "#121619"
    property color shellBg: "#171c20"
    property color surface: "#1b2126"
    property color elevated: "#2b3238"
    property color fg: "#e0dacc"
    property color muted: "#9c988e"
    property color accent: "#c4bca6"
    property color secondary: "#85867c"
    property color warning: "#d79921"
    property color critical: "#cc241d"
    property color border: "#3a4044"

    property string fontFamily: "Sans"
    property string monoFontFamily: "JetBrains Mono"
    property int fontSize: 13
    property int radius: 12
    property int borderSize: 1

    function alpha(c, opacity) {
        var col = Qt.color(c);
        return Qt.rgba(col.r, col.g, col.b, opacity);
    }
}
