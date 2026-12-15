.pragma library

// Parses Markdown into structured render blocks for ChatMessageList:
//   { type: "prose", content: string }
//   { type: "code",  lang: string, code: string, closed: bool }
//   { type: "table", headers: string[], rows: string[][] }
//   { type: "quote", content: string }
//   { type: "hr" }

function _splitTableRow(line) {
    var trimmed = line.trim();
    if (trimmed.charAt(0) === "|") trimmed = trimmed.slice(1);
    if (trimmed.length > 0 && trimmed.charAt(trimmed.length - 1) === "|") {
        trimmed = trimmed.slice(0, trimmed.length - 1);
    }
    var parts = trimmed.split("|");
    var out = [];
    for (var i = 0; i < parts.length; i++) {
        out.push(parts[i].trim());
    }
    return out;
}

function _isTableSeparator(line) {
    var t = line.trim();
    if (t.indexOf("|") === -1) return false;
    var cells = _splitTableRow(t);
    if (cells.length === 0) return false;
    for (var i = 0; i < cells.length; i++) {
        if (!/^:?-{2,}:?$/.test(cells[i])) return false;
    }
    return true;
}

function _isHrLine(line) {
    return /^\s*(?:---+|\*\*\*+|___+)\s*$/.test(line);
}

function hasRichBlocks(text) {
    if (!text) return false;
    var s = String(text);
    if (s.indexOf("```") !== -1) return true;
    if (/^\s*>/m.test(s)) return true;
    if (/^\s*(?:---+|\*\*\*+|___+)\s*$/m.test(s)) return true;
    if (/\|.*\|\s*\n\s*\|?\s*:?-{2,}:?\s*\|/.test(s)) return true;
    return false;
}

function _parseProseSegment(segment, out) {
    var lines = segment.split("\n");
    var proseBuf = [];

    function flushProse() {
        if (proseBuf.length > 0) {
            var joined = proseBuf.join("\n").replace(/^\n+|\n+$/g, "");
            if (joined.length > 0) {
                out.push({ type: "prose", content: joined });
            }
            proseBuf = [];
        }
    }

    var i = 0;
    while (i < lines.length) {
        var line = lines[i];

        // Horizontal rule
        if (_isHrLine(line)) {
            flushProse();
            out.push({ type: "hr" });
            i++;
            continue;
        }

        // Markdown pipe table: header row + separator row
        if (
            i + 1 < lines.length
            && line.indexOf("|") !== -1
            && _isTableSeparator(lines[i + 1])
        ) {
            flushProse();
            var headers = _splitTableRow(line);
            var rows = [];
            i += 2;
            while (i < lines.length && lines[i].trim().length > 0 && lines[i].indexOf("|") !== -1) {
                var r = _splitTableRow(lines[i]);
                while (r.length < headers.length) r.push("");
                rows.push(r.slice(0, headers.length));
                i++;
            }
            out.push({ type: "table", headers: headers, rows: rows });
            continue;
        }

        // Blockquote / callout lines starting with ">"
        if (/^\s*>\s?/.test(line)) {
            flushProse();
            var qLines = [];
            while (i < lines.length && /^\s*>\s?/.test(lines[i])) {
                qLines.push(lines[i].replace(/^\s*>\s?/, ""));
                i++;
            }
            out.push({ type: "quote", content: qLines.join("\n").trim() });
            continue;
        }

        proseBuf.push(line);
        i++;
    }
    flushProse();
}

function parseBlocks(text) {
    if (!text) return [];
    var s = String(text).replace(/\r\n/g, "\n");
    var lines = s.split("\n");
    var blocks = [];
    var proseLines = [];
    var inCode = false;
    var codeLang = "";
    var codeLines = [];

    for (var i = 0; i < lines.length; i++) {
        var line = lines[i];
        var fenceMatch = line.match(/^\s*```([A-Za-z0-9_+#.-]*)\s*$/);
        if (!inCode && fenceMatch) {
            if (proseLines.length > 0) {
                _parseProseSegment(proseLines.join("\n"), blocks);
                proseLines = [];
            }
            inCode = true;
            codeLang = fenceMatch[1] || "";
            codeLines = [];
        } else if (inCode && /^\s*```\s*$/.test(line)) {
            blocks.push({
                type: "code",
                lang: codeLang,
                code: codeLines.join("\n"),
                closed: true
            });
            inCode = false;
            codeLang = "";
            codeLines = [];
        } else if (inCode) {
            codeLines.push(line);
        } else {
            proseLines.push(line);
        }
    }

    if (inCode) {
        blocks.push({
            type: "code",
            lang: codeLang,
            code: codeLines.join("\n"),
            closed: false
        });
    } else if (proseLines.length > 0) {
        _parseProseSegment(proseLines.join("\n"), blocks);
    }

    return blocks;
}
