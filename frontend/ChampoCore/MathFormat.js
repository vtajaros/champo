.pragma library

// Zero-overhead LaTeX-to-Unicode math renderer for Qt Quick MarkdownText bubbles.
// Handles display ($$...$$, \[...\]) and inline ($...$, \(...\)) equations without WebEngine.

var _SUP = {
    "0": "⁰", "1": "¹", "2": "²", "3": "³", "4": "⁴",
    "5": "⁵", "6": "⁶", "7": "⁷", "8": "⁸", "9": "⁹",
    "+": "⁺", "-": "⁻", "=": "⁼", "(": "⁽", ")": "⁾",
    "n": "ⁿ", "i": "ⁱ", "x": "ˣ", "y": "ʸ", "t": "ᵗ"
};

var _SUB = {
    "0": "₀", "1": "₁", "2": "₂", "3": "₃", "4": "₄",
    "5": "₅", "6": "₆", "7": "₇", "8": "₈", "9": "₉",
    "+": "₊", "-": "₋", "=": "₌", "(": "₍", ")": "₎",
    "a": "ₐ", "e": "ₑ", "i": "ᵢ", "n": "ₙ", "o": "ₒ",
    "r": "ᵣ", "s": "ₛ", "t": "ₜ", "u": "ᵤ", "v": "ᵥ", "x": "ₓ"
};

var _SYMBOLS = [
    ["\\approx", "≈"], ["\\neq", "≠"], ["\\ne", "≠"],
    ["\\leq", "≤"], ["\\le", "≤"], ["\\geq", "≥"], ["\\ge", "≥"],
    ["\\pm", "±"], ["\\mp", "∓"], ["\\times", "×"], ["\\cdot", "·"],
    ["\\div", "÷"], ["\\infty", "∞"], ["\\degree", "°"], ["\\circ", "°"],
    ["\\angle", "∠"], ["\\phase", "∠"], ["\\perp", "⊥"], ["\\parallel", "∥"],
    ["\\propto", "∝"], ["\\equiv", "≡"], ["\\sim", "∼"],
    ["\\rightarrow", "→"], ["\\to", "→"], ["\\leftarrow", "←"],
    ["\\Rightarrow", "⇒"], ["\\Leftarrow", "⇐"], ["\\leftrightarrow", "↔"],
    ["\\sum", "∑"], ["\\prod", "∏"], ["\\int", "∫"], ["\\partial", "∂"],
    ["\\nabla", "∇"], ["\\forall", "∀"], ["\\exists", "∃"], ["\\in", "∈"],
    ["\\notin", "∉"], ["\\subset", "⊂"], ["\\cup", "∪"], ["\\cap", "∩"],
    ["\\therefore", "∴"], ["\\because", "∵"],
    // Greek uppercase & lowercase
    ["\\Alpha", "Α"], ["\\Beta", "Β"], ["\\Gamma", "Γ"], ["\\Delta", "Δ"],
    ["\\Theta", "Θ"], ["\\Lambda", "Λ"], ["\\Pi", "Π"], ["\\Sigma", "Σ"],
    ["\\Phi", "Φ"], ["\\Psi", "Ψ"], ["\\Omega", "Ω"],
    ["\\alpha", "α"], ["\\beta", "β"], ["\\gamma", "γ"], ["\\delta", "δ"],
    ["\\epsilon", "ε"], ["\\varepsilon", "ε"], ["\\zeta", "ζ"], ["\\eta", "η"],
    ["\\theta", "θ"], ["\\iota", "ι"], ["\\kappa", "κ"], ["\\lambda", "λ"],
    ["\\mu", "μ"], ["\\nu", "ν"], ["\\xi", "ξ"], ["\\pi", "π"],
    ["\\rho", "ρ"], ["\\sigma", "σ"], ["\\tau", "τ"], ["\\phi", "φ"],
    ["\\varphi", "φ"], ["\\chi", "χ"], ["\\psi", "ψ"], ["\\omega", "ω"]
];

function _toScript(str, map) {
    var out = "";
    for (var i = 0; i < str.length; i++) {
        var ch = str.charAt(i);
        if (map[ch] !== undefined) out += map[ch];
        else return null;
    }
    return out;
}

function _convertMathExpr(expr) {
    var s = String(expr || "").trim();
    if (!s) return "";

    // \left and \right sizing delimiters -> plain delimiters
    s = s.replace(/\\left\s*/g, "").replace(/\\right\s*/g, "");
    // Spacing commands
    s = s.replace(/\\[,;:! ]/g, " ").replace(/\\quad/g, "  ").replace(/\\qquad/g, "   ");
    // \text{...}, \mathrm{...}, \mathbf{...}, \operatorname{...}
    s = s.replace(/\\(?:text|mathrm|mathbf|mathit|mathsf|operatorname|SI)\{([^{}]*)\}/g, "$1");

    // \sqrt[n]{x} and \sqrt{x}
    for (var pass = 0; pass < 3; pass++) {
        s = s.replace(/\\sqrt\[([^\]]+)\]\{([^{}]+)\}/g, function(_, n, inner) {
            var supN = _toScript(n.trim(), _SUP);
            var body = inner.trim();
            var wrap = body.length > 1 && !/^[0-9.,]+$/.test(body);
            return (supN ? supN : n + "th ") + "√" + (wrap ? "(" + body + ")" : body);
        });
        s = s.replace(/\\sqrt\{([^{}]+)\}/g, function(_, inner) {
            var body = inner.trim();
            var wrap = body.length > 1 && !/^[0-9.,]+$/.test(body);
            return "√" + (wrap ? "(" + body + ")" : body);
        });
        // \frac{a}{b} / \dfrac{a}{b} / \tfrac{a}{b}
        s = s.replace(/\\[dt]?frac\{([^{}]+)\}\{([^{}]+)\}/g, function(_, num, den) {
            var n = num.trim();
            var d = den.trim();
            var nWrap = /[+\- ]/.test(n) ? "(" + n + ")" : n;
            var dWrap = /[+\- ]/.test(d) ? "(" + d + ")" : d;
            return nWrap + "/" + dWrap;
        });
    }

    // Named symbols & Greek letters
    for (var i = 0; i < _SYMBOLS.length; i++) {
        var cmd = _SYMBOLS[i][0];
        var sym = _SYMBOLS[i][1];
        // Match command not followed by ASCII letters
        var re = new RegExp(cmd.replace("\\", "\\\\") + "(?![A-Za-z])", "g");
        s = s.replace(re, sym);
    }

    // Superscripts: ^{...} and ^x
    s = s.replace(/\^\{([^{}]+)\}/g, function(_, inner) {
        var sup = _toScript(inner.trim(), _SUP);
        return sup !== null ? sup : "^(" + inner.trim() + ")";
    });
    s = s.replace(/\^([0-9a-zA-Z+\-])/g, function(_, ch) {
        return _SUP[ch] !== undefined ? _SUP[ch] : "^" + ch;
    });

    // Subscripts: _{...} and _x
    s = s.replace(/_\{([^{}]+)\}/g, function(_, inner) {
        var sub = _toScript(inner.trim(), _SUB);
        return sub !== null ? sub : "_" + inner.trim();
    });
    s = s.replace(/_([0-9a-zA-Z])/g, function(_, ch) {
        return _SUB[ch] !== undefined ? _SUB[ch] : "_" + ch;
    });

    // Common trig/log functions: \sin -> sin
    s = s.replace(/\\(sin|cos|tan|csc|sec|cot|arcsin|arccos|arctan|sinh|cosh|tanh|log|ln|exp|lim|max|min|det|mod)\b/g, "$1");
    // Strip leftover grouping braces
    s = s.replace(/[{}]/g, "");
    return s.replace(/\s{2,}/g, " ").trim();
}

function formatLatex(text) {
    var raw = String(text || "");
    if (raw.indexOf("$") === -1 && raw.indexOf("\\") === -1) {
        return raw;
    }

    // Protect fenced code blocks from math replacement
    var codeBlocks = [];
    var protectedText = raw.replace(/```[\s\S]*?```/g, function(m) {
        codeBlocks.push(m);
        return "@@CODEBLOCK_" + (codeBlocks.length - 1) + "@@";
    });

    // Display math: $$...$$ and \[...\]
    protectedText = protectedText.replace(/\$\$([\s\S]+?)\$\$/g, function(_, inner) {
        return "\n**" + _convertMathExpr(inner) + "**\n";
    });
    protectedText = protectedText.replace(/\\\[([\s\S]+?)\\\]/g, function(_, inner) {
        return "\n**" + _convertMathExpr(inner) + "**\n";
    });

    // Inline math: $...$ (avoid matching currency like "$5 and $10") and \(...\)
    protectedText = protectedText.replace(/\$(?!\s)([^$\n]+?)(?!\s)\$/g, function(full, inner) {
        // Only treat as math if it contains a backslash, operator, ^, _, or digits/vars without trailing currency words
        if (/[\\^_=<>+\-*/()]/.test(inner) || /^[a-zA-Z0-9., ]+$/.test(inner)) {
            return _convertMathExpr(inner);
        }
        return full;
    });
    protectedText = protectedText.replace(/\\\(([^)\n]+?)\\\)/g, function(_, inner) {
        return _convertMathExpr(inner);
    });

    // Restore fenced code blocks
    return protectedText.replace(/@@CODEBLOCK_(\d+)@@/g, function(_, idx) {
        return codeBlocks[Number(idx)] || "";
    });
}
