.pragma library

// Splits assistant Markdown into alternating prose ("text") and fenced code ("code") blocks,
// including unclosed fences while streaming, and provides single-pass HTML syntax highlighting
// for Qt RichText code cards.

function splitMarkdownBlocks(rawText) {
    var src = String(rawText || "");
    if (src.length === 0) return [];

    var lines = src.split("\n");
    var blocks = [];
    var textBuf = [];
    var codeBuf = [];
    var inCode = false;
    var codeLang = "";
    var fenceChar = "`";
    var fenceLen = 3;

    function flushText() {
        if (textBuf.length === 0) return;
        var joined = textBuf.join("\n").replace(/^\n+|\n+$/g, "");
        textBuf = [];
        if (joined.length > 0) {
            blocks.push({ type: "text", content: joined });
        }
    }

    for (var i = 0; i < lines.length; i++) {
        var line = lines[i];
        var trimmed = line.trim();

        if (!inCode) {
            var openMatch = trimmed.match(/^(`{3,}|~{3,})\s*([a-zA-Z0-9_+#.\-]*)\s*$/);
            if (openMatch) {
                flushText();
                inCode = true;
                fenceChar = openMatch[1].charAt(0);
                fenceLen = openMatch[1].length;
                codeLang = (openMatch[2] || "").toLowerCase();
                codeBuf = [];
                continue;
            }
            textBuf.push(line);
        } else {
            var closeRe = new RegExp("^" + fenceChar + "{" + fenceLen + ",}\\s*$");
            if (closeRe.test(trimmed)) {
                blocks.push({
                    type: "code",
                    lang: codeLang,
                    code: codeBuf.join("\n"),
                    closed: true
                });
                inCode = false;
                codeLang = "";
                codeBuf = [];
                continue;
            }
            codeBuf.push(line);
        }
    }

    if (inCode) {
        blocks.push({
            type: "code",
            lang: codeLang,
            code: codeBuf.join("\n"),
            closed: false
        });
    } else {
        flushText();
    }

    return blocks;
}

function hasCodeBlock(rawText) {
    var src = String(rawText || "");
    return src.indexOf("```") !== -1 || src.indexOf("~~~") !== -1;
}

function _escapeHtml(s) {
    return String(s)
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;");
}

var _COMMON_KEYWORDS = {
    "if": 1, "else": 1, "elif": 1, "for": 1, "while": 1, "do": 1, "switch": 1,
    "case": 1, "default": 1, "break": 1, "continue": 1, "return": 1, "yield": 1,
    "try": 1, "except": 1, "catch": 1, "finally": 1, "raise": 1, "throw": 1,
    "def": 1, "class": 1, "function": 1, "fn": 1, "func": 1, "struct": 1,
    "enum": 1, "trait": 1, "impl": 1, "interface": 1, "type": 1, "const": 1,
    "let": 1, "var": 1, "mut": 1, "pub": 1, "static": 1, "async": 1, "await": 1,
    "import": 1, "from": 1, "as": 1, "export": 1, "module": 1, "package": 1,
    "in": 1, "not": 1, "and": 1, "or": 1, "is": 1, "with": 1, "pass": 1,
    "lambda": 1, "del": 1, "global": 1, "nonlocal": 1, "assert": 1, "match": 1,
    "new": 1, "delete": 1, "typeof": 1, "instanceof": 1, "extends": 1,
    "implements": 1, "property": 1, "readonly": 1, "required": 1, "signal": 1,
    "select": 1, "where": 1, "join": 1, "insert": 1, "into": 1, "update": 1,
    "create": 1, "table": 1, "order": 1, "group": 1, "by": 1, "limit": 1,
    "SELECT": 1, "FROM": 1, "WHERE": 1, "JOIN": 1, "INSERT": 1, "INTO": 1,
    "UPDATE": 1, "DELETE": 1, "CREATE": 1, "TABLE": 1, "ORDER": 1, "GROUP": 1,
    "BY": 1, "LIMIT": 1, "AND": 1, "OR": 1, "NOT": 1, "AS": 1, "IN": 1
};

var _BUILTINS = {
    "true": 1, "false": 1, "null": 1, "undefined": 1, "True": 1, "False": 1,
    "None": 1, "self": 1, "cls": 1, "this": 1, "super": 1, "print": 1,
    "input": 1, "len": 1, "range": 1, "int": 1, "float": 1, "str": 1,
    "bool": 1, "list": 1, "dict": 1, "set": 1, "tuple": 1, "open": 1,
    "String": 1, "Number": 1, "Boolean": 1, "Array": 1, "Object": 1,
    "Promise": 1, "Option": 1, "Result": 1, "Some": 1, "Ok": 1, "Err": 1,
    "Vec": 1, "usize": 1, "i32": 1, "i64": 1, "u32": 1, "u64": 1, "f64": 1,
    "void": 1, "auto": 1, "console": 1, "Math": 1, "JSON": 1
};

// Single-pass syntax highlighter returning HTML safe for Qt RichText inside <pre>.
function highlightCode(code, lang, palette) {
    var src = String(code || "");
    var p = palette || {};
    var cKeyword = p.keyword || "#c792ea";
    var cString  = p.string  || "#98c379";
    var cComment = p.comment || "#7f848e";
    var cNumber  = p.number  || "#d19a66";
    var cBuiltin = p.builtin || "#61afef";
    var cDecor   = p.decor   || "#e5c07b";

    var l = String(lang || "").toLowerCase();
    var hashComment = (
        l === "" || l === "py" || l === "python" || l === "sh" || l === "bash"
        || l === "zsh" || l === "shell" || l === "yaml" || l === "yml"
        || l === "toml" || l === "rb" || l === "ruby" || l === "perl"
        || l === "r" || l === "dockerfile" || l === "makefile" || l === "conf"
    );
    var slashComment = (
        l === "" || l === "js" || l === "javascript" || l === "ts" || l === "typescript"
        || l === "jsx" || l === "tsx" || l === "qml" || l === "rs" || l === "rust"
        || l === "c" || l === "cpp" || l === "c++" || l === "h" || l === "hpp"
        || l === "cs" || l === "java" || l === "kt" || l === "kotlin" || l === "go"
        || l === "golang" || l === "swift" || l === "dart" || l === "css" || l === "scss"
        || l === "jsonc" || l === "php" || l === "zig"
    );
    var dashComment = (l === "sql" || l === "lua" || l === "haskell");

    // Combined single-pass regex; order matters (comments & strings first).
    var tokenRe = /("""[\s\S]*?"""|'''[\s\S]*?'''|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|`(?:\\.|[^`\\])*`|\/\*[\s\S]*?\*\/|\/\/[^\n]*|#[^\n]*|--[^\n]*|@[A-Za-z_][A-Za-z0-9_]*|\b0[xX][0-9a-fA-F_]+\b|\b\d+(?:\.\d+)?\b|\b[A-Za-z_][A-Za-z0-9_]*\b)/g;

    var out = [];
    var lastIdx = 0;
    var m;

    while ((m = tokenRe.exec(src)) !== null) {
        if (m.index > lastIdx) {
            out.push(_escapeHtml(src.slice(lastIdx, m.index)));
        }
        var tok = m[0];
        var ch = tok.charAt(0);
        var esc = _escapeHtml(tok);

        if ((ch === "#" && hashComment)
            || (tok.indexOf("//") === 0 && slashComment)
            || (tok.indexOf("/*") === 0 && slashComment)
            || (tok.indexOf("--") === 0 && dashComment)) {
            out.push("<span style=\"color:" + cComment + ";font-style:italic;\">" + esc + "</span>");
        } else if (ch === "\"" || ch === "'" || ch === "`") {
            out.push("<span style=\"color:" + cString + ";\">" + esc + "</span>");
        } else if (ch === "@") {
            out.push("<span style=\"color:" + cDecor + ";\">" + esc + "</span>");
        } else if (ch >= "0" && ch <= "9") {
            out.push("<span style=\"color:" + cNumber + ";\">" + esc + "</span>");
        } else if (_COMMON_KEYWORDS[tok]) {
            out.push("<span style=\"color:" + cKeyword + ";font-weight:600;\">" + esc + "</span>");
        } else if (_BUILTINS[tok]) {
            out.push("<span style=\"color:" + cBuiltin + ";\">" + esc + "</span>");
        } else {
            out.push(esc);
        }

        lastIdx = tokenRe.lastIndex;
    }

    if (lastIdx < src.length) {
        out.push(_escapeHtml(src.slice(lastIdx)));
    }

    return "<pre style=\"margin:0;white-space:pre;\">" + out.join("") + "</pre>";
}
