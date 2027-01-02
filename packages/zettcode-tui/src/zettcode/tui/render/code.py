"""Line-oriented syntax highlighting whose colours come from a theme.

The tokenizer is deliberately small: it covers the shapes a terminal reader
actually scans for (comments, strings, numbers, keywords, called names) and
merges everything else into plain code text. Nothing here picks a colour — a
:class:`CodeTheme` supplies every one, so a palette is data, not code.

Languages are data too. Almost every language a fence can name shares the same
shapes and differs only in its word lists and markers — JavaScript's ``//``
against SQL's ``--``, quotes, keywords — so :func:`_scanner` compiles one from
that description and :data:`_SPECS` holds the descriptions: the brace languages,
the config formats and SQL. The markup family uses a line-local tag scanner
with plain text nodes and JS/TS brace expressions. Python and shell keep
hand-written scanners because their lexical rules (decorators and triple
quotes; variables and command positions) do not fit the shared shape, and LaTeX
has its own because ``\\command``, math mode, and ``%`` are unlike any of them.
An unknown fence label still falls back to the generic scanner.
"""

from __future__ import annotations

import builtins
import keyword
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from .style import Span, Style

PYTHON = "python"
SHELL = "shell"
LATEX = "latex"
GENERIC = "generic"


@dataclass(frozen=True, slots=True)
class CodeTheme:
    """Token colours for highlighted code.

    Attributes:
        name: Palette name, shown in theme listings.
        inline: Colour of inline code spans inside Markdown prose.
        text: Colour of code that belongs to no other token class.
        keyword: Colour of language keywords.
        string: Colour of quoted literals.
        comment: Colour of comments; also drawn italic.
        number: Colour of numeric literals.
        function: Colour of a name that is immediately called.
        builtin: Colour of builtin names and the ``True``/``False``/``None`` trio.
        operator: Colour of arithmetic and comparison operators.
        punctuator: Colour of brackets, commas, and other separators.
    """

    name: str = "default"
    inline: str = "#9bddad"
    text: str = "#f2f5f3"
    keyword: str = "#e58fa8"
    string: str = "#9bddad"
    comment: str = "#839085"
    number: str = "#d8b46a"
    function: str = "#7fb7d8"
    builtin: str = "#b8a6e0"
    operator: str = "#a3ada6"
    punctuator: str = "#a3ada6"

    def style_for(self, kind: str) -> Style:
        """Return the style for one token class."""
        return _cached_theme_style(self, kind)


@lru_cache(maxsize=256)
def _cached_theme_style(theme: CodeTheme, kind: str) -> Style:
    """Return a cached :class:`Style` for ``(theme, kind)``."""
    return Style(foreground=getattr(theme, kind, theme.text), italic=kind == "comment")


DEFAULT_CODE_THEME = CodeTheme()

_PYTHON_PATTERN = (
    r"(?P<space>\s+)"
    r"|(?P<comment>#[^\n]*)"
    r"|(?P<string>[rbfuRBFU]{0,2}(?:'''[^\n]*|'''|\"\"\"[^\n]*|\"\"\"|'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"))"
    r"|(?P<number>\b(?:0[xXbBoO][0-9a-fA-F_]+|\d[\d_]*(?:\.\d[\d_]*)?(?:[eE][+-]?\d+)?)\b)"
    r"|(?P<name>[A-Za-z_][A-Za-z0-9_]*)"
    r"|(?P<operator>[-+*/%=<>!&|^~]+)"
    r"|(?P<other>.)"
)

_GENERIC_PATTERN = (
    r"(?P<space>\s+)"
    r"|(?P<comment>//[^\n]*|#[^\n]*|--[^\n]*)"
    r"|(?P<string>'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\")"
    r"|(?P<number>\b\d[\d_]*(?:\.\d+)?\b)"
    r"|(?P<name>[A-Za-z_][A-Za-z0-9_]*)"
    r"|(?P<other>.)"
)

_SHELL_PATTERN = (
    r"(?P<space>\s+)"
    r"|(?P<comment>#[^\n]*)"
    r"|(?P<string>'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\")"
    r"|(?P<variable>\$\{?[A-Za-z_][A-Za-z0-9_]*\}?|\$[0-9@*#?!$])"
    r"|(?P<operator>\|\||&&|\d*[<>]&?\d*|[|;&<>])"
    r"|(?P<number>\b\d[\d_]*(?:\.\d+)?\b)"
    r"|(?P<name>[A-Za-z_][\w./-]*)"
    r"|(?P<other>.)"
)

_LATEX_PATTERN = (
    r"(?P<space>\s+)"
    r"|(?P<comment>%[^\n]*)"
    r"|(?P<string>\$\$[^\n]*?\$\$|\$[^$\n]*\$)"
    r"|(?P<function>\\[A-Za-z@]+|\\.)"
    r"|(?P<number>\b\d[\d_]*(?:\.\d+)?\b)"
    r"|(?P<name>[A-Za-z][A-Za-z0-9]*)"
    r"|(?P<other>.)"
)

_BUILTINS = frozenset(dir(builtins))

#: Token kinds that borrow another kind's colour.
_ALIASES = {"variable": "builtin"}

#: Shell operators that start a new command, so the next word is a command
#: name; redirections such as ``2>`` leave the following word an argument.
_SHELL_SEPARATORS = frozenset({"&&", "||", "|", ";", "&"})


def _scanner(
    *, comments: tuple[str, ...] = (), block: tuple[str, str] | None = None, quotes: str = "\"'"
) -> re.Pattern[str]:
    """Compile the scanner shared by the languages that differ only in markers.

    Args:
        comments: Prefixes that start a comment running to the end of the line.
        block: Opening and closing markers of an inline block comment; a block
            left open is treated as a comment to the end of the line, which is
            all a line-oriented highlighter can promise while text streams.
        quotes: Quote characters; a string that never closes still takes the
            rest of the line, so a half-streamed literal is not painted as code.
    """
    comment: list[str] = []
    if block is not None:
        opening, closing = block
        comment.append(rf"{re.escape(opening)}.*?(?:{re.escape(closing)}|$)")
    comment.extend(rf"{re.escape(marker)}[^\n]*" for marker in comments)
    escaped = "".join(re.escape(quote) for quote in quotes)
    parts = [r"(?P<space>\s+)"]
    if comment:
        parts.append("|(?P<comment>" + "|".join(comment) + ")")
    if escaped:
        parts.append(rf"|(?P<string>[{escaped}](?:\\.|[^\\{escaped}])*(?:[{escaped}]|$))")
    parts.append(r"|(?P<number>\b\d[\d_]*(?:\.\d+)?\b)")
    parts.append(r"|(?P<name>[A-Za-z_][\w./-]*)")
    parts.append(r"|(?P<other>.)")
    return re.compile("".join(parts))


def _words(text: str) -> frozenset[str]:
    """Return the words of one compact keyword list as a set."""
    return frozenset(text.split())


#: Keyword lists, one line per language; the scanner colours whatever it finds.
_KEYWORDS = {
    "javascript": _words(
        "async await break case catch class const continue debugger default delete do else export extends false "
        "finally for from function get if import in instanceof let new null of return set static super switch this "
        "throw true try typeof undefined var void while with yield"
    ),
    "typescript": _words(
        "abstract any as asserts async await boolean break case catch class const constructor continue declare "
        "default delete do else enum export extends false finally for from function get if implements import in "
        "infer instanceof interface is keyof let module namespace never new null number object of out override "
        "private protected public readonly return satisfies set static string super switch symbol this throw true "
        "try type typeof undefined unique unknown var void while yield"
    ),
    "rust": _words(
        "as async await break const continue crate dyn else enum extern false fn for if impl in let loop match mod "
        "move mut pub ref return self Self static struct super trait true type unsafe use where while"
    ),
    "go": _words(
        "break case chan const continue default defer else fallthrough false for func go goto if import interface "
        "map nil package range return select struct switch true type var"
    ),
    "java": _words(
        "abstract assert boolean break byte case catch char class const continue default do double else enum "
        "extends false final finally float for goto if implements import instanceof int interface long native new "
        "null package private protected public return short static strictfp super switch synchronized this throw "
        "throws transient true try void volatile while"
    ),
    "c": _words(
        "auto break case char const continue default do double else enum extern false float for goto if inline int "
        "long register restrict return short signed sizeof static struct switch typedef union unsigned void volatile "
        "while"
    ),
    "cpp": _words(
        "alignas alignof asm auto bool break case catch class concept const constexpr const_cast continue decltype "
        "default delete do double dynamic_cast else enum explicit export extern false float for friend goto if "
        "inline int long mutable namespace new noexcept nullptr operator override private protected public "
        "reinterpret_cast requires return short signed sizeof static static_assert static_cast struct switch "
        "template this thread_local throw true try typedef typename union unsigned using virtual void volatile while"
    ),
    "csharp": _words(
        "abstract as async await base bool break byte case catch char checked class const continue decimal default "
        "delegate do double else enum event explicit extern false finally fixed float for foreach goto if implicit "
        "in int interface internal is lock long namespace new null object operator out override params private "
        "protected public readonly ref return sbyte sealed short sizeof stackalloc static string struct switch this "
        "throw true try typeof uint ulong unchecked unsafe ushort using var virtual void volatile while"
    ),
    "ruby": _words(
        "alias and begin break case class def defined do else elsif end ensure false for if in module next nil not "
        "or redo rescue retry return self super then true undef unless until when while yield"
    ),
    "php": _words(
        "abstract and array as break case catch class clone const continue declare default do echo else elseif empty "
        "enddeclare endfor endforeach endif endswitch endwhile eval exit extends false final finally fn for foreach "
        "function global goto if implements include instanceof interface isset list match namespace new null or "
        "print private protected public readonly require return static switch throw trait true try unset use var "
        "while xor yield"
    ),
    "sql": _words(
        "add all alter and any as asc begin between by case cast check column commit constraint create cross default "
        "delete desc distinct drop else end exists foreign from full group having if in index inner insert into is "
        "join key left like limit not null offset on or order outer primary references right rollback select set "
        "table then transaction union unique update values view when where"
    ),
    "lua": _words(
        "and break do else elseif end false for function goto if in local nil not or repeat return then true until "
        "while"
    ),
    "haskell": _words(
        "case class data default deriving do else foreign if import in infix instance let module newtype of then "
        "type where"
    ),
    "swift": _words(
        "as associatedtype break case catch class continue default defer deinit do else enum extension fallthrough "
        "false fileprivate for func guard if import in init inout internal is let nil open operator private "
        "protocol public repeat return self static struct subscript super switch throw throws true try typealias "
        "var where while"
    ),
    "kotlin": _words(
        "abstract actual as break by catch class companion const constructor continue crossinline data delegate do "
        "dynamic else enum expect external false field file final finally for fun get if import in infix init "
        "inline inner interface internal is lateinit noinline null object open operator out override package "
        "private protected public reified return sealed set super suspend tailrec this throw true try typealias "
        "val var vararg when where while"
    ),
    "yaml": _words("true false null yes no on off"),
    "toml": _words("true false"),
    "json": _words("true false null"),
    "css": frozenset(),
    "dart": _words(
        "abstract as assert async await break case catch class const continue covariant default deferred do dynamic "
        "else enum export extends extension external factory false final finally for Function get hide if implements "
        "import in interface is late library mixin new null on operator part required rethrow return sealed set show "
        "static super switch sync this throw true try typedef var void when while with yield"
    ),
    "scala": _words(
        "abstract case catch class def do else enum export extends false final finally for given if implicit import "
        "inline lazy match new null object opaque override package private protected return sealed super then this "
        "throw trait transparent true try type using val var while with yield"
    ),
    "r": _words("break else FALSE for function if in Inf NA NaN next NULL repeat return TRUE while"),
    "elixir": _words(
        "after alias and case catch cond def defimpl defmacro defmodule defp defprotocol do else end false fn for "
        "if import in nil not or quote raise receive require rescue super true try unless unquote use when with"
    ),
    "powershell": _words(
        "begin break catch class continue data default do dynamicparam else elseif end enum exit filter finally "
        "for foreach from function if in param process return switch throw trap try until using while"
    ),
    "graphql": _words(
        "query mutation subscription fragment on schema scalar type interface union enum input extend true false null"
    ),
    "hcl": _words("true false null for in if"),
    "protobuf": _words(
        "syntax package import public weak option message enum service rpc returns stream repeated optional required "
        "oneof map reserved extensions extend to max true false"
    ),
}


@dataclass(frozen=True, slots=True)
class Language:
    """One language: its scanner and the word lists the scanner asks about.

    Attributes:
        name: Canonical name, which is what :func:`language_for` returns.
        pattern: Compiled scanner for one line.
        keywords: Words drawn with the keyword colour.
        builtins: Words drawn with the builtin colour.
        fold_case: Match the word lists case-insensitively, as SQL keywords are.
        segments: A word after an operator opens a command (the shell scanner).
    """

    name: str
    pattern: re.Pattern[str]
    keywords: frozenset[str] = frozenset()
    builtins: frozenset[str] = frozenset()
    fold_case: bool = False
    segments: bool = False


def _language(
    name: str,
    *,
    comments: tuple[str, ...] = (),
    block: tuple[str, str] | None = None,
    quotes: str = "\"'",
    fold_case: bool = False,
    keyword_source: str | None = None,
) -> Language:
    """Build one scanner-backed language from its markers and keyword list."""
    return Language(
        name=name,
        pattern=_scanner(comments=comments, block=block, quotes=quotes),
        keywords=_KEYWORDS.get(keyword_source or name, frozenset()),
        fold_case=fold_case,
    )


@dataclass(frozen=True, slots=True)
class _LanguageSpec:
    """Uncompiled description of one scanner-backed language, compiled on first highlight."""

    comments: tuple[str, ...] = ()
    block: tuple[str, str] | None = None
    quotes: str = "\"'"
    fold_case: bool = False
    keyword_source: str | None = None


# Declarative per-language specs compiled lazily on first use so importing ``code.py``
# does not pay to compile 35+ regular expressions before the first frame paints.
_LANGUAGE_SPECS: dict[str, _LanguageSpec] = {
    "javascript": _LanguageSpec(comments=("//",), block=("/*", "*/"), quotes="\"'`"),
    "typescript": _LanguageSpec(comments=("//",), block=("/*", "*/"), quotes="\"'`"),
    "rust": _LanguageSpec(comments=("//",), block=("/*", "*/")),
    "go": _LanguageSpec(comments=("//",), block=("/*", "*/"), quotes="\"'`"),
    "java": _LanguageSpec(comments=("//",), block=("/*", "*/")),
    "c": _LanguageSpec(comments=("//",), block=("/*", "*/")),
    "cpp": _LanguageSpec(comments=("//",), block=("/*", "*/")),
    "csharp": _LanguageSpec(comments=("//",), block=("/*", "*/")),
    "ruby": _LanguageSpec(comments=("#",)),
    "php": _LanguageSpec(comments=("#", "//"), block=("/*", "*/")),
    "sql": _LanguageSpec(comments=("--",), block=("/*", "*/"), fold_case=True),
    "lua": _LanguageSpec(comments=("--",), block=("--[[", "]]")),
    "haskell": _LanguageSpec(comments=("--",), block=("{-", "-}")),
    "swift": _LanguageSpec(comments=("//",), block=("/*", "*/")),
    "kotlin": _LanguageSpec(comments=("//",), block=("/*", "*/")),
    "yaml": _LanguageSpec(comments=("#",)),
    "toml": _LanguageSpec(comments=("#",)),
    "ini": _LanguageSpec(comments=("#", ";")),
    "json": _LanguageSpec(quotes='"', block=("/*", "*/")),
    "css": _LanguageSpec(block=("/*", "*/")),
    "dart": _LanguageSpec(comments=("//",), block=("/*", "*/")),
    "scala": _LanguageSpec(comments=("//",), block=("/*", "*/")),
    "r": _LanguageSpec(comments=("#",)),
    "elixir": _LanguageSpec(comments=("#",)),
    "powershell": _LanguageSpec(comments=("#",), block=("<#", "#>"), fold_case=True),
    "graphql": _LanguageSpec(comments=("#",)),
    "hcl": _LanguageSpec(comments=("#", "//"), block=("/*", "*/")),
    "protobuf": _LanguageSpec(comments=("//",), block=("/*", "*/")),
    "jsonc": _LanguageSpec(comments=("//",), block=("/*", "*/"), quotes='"', keyword_source="json"),
    "scss": _LanguageSpec(comments=("//",), block=("/*", "*/")),
    "sass": _LanguageSpec(comments=("//",), block=("/*", "*/")),
}

_BUILTIN_SPEC_NAMES = frozenset({PYTHON, SHELL, LATEX}) | frozenset(_LANGUAGE_SPECS)
_SPECS: dict[str, Language] = {}
_GENERIC_TOKENS_CACHE: re.Pattern[str] | None = None


def _generic_tokens() -> re.Pattern[str]:
    """Return the lazily compiled generic fallback scanner."""
    global _GENERIC_TOKENS_CACHE
    if _GENERIC_TOKENS_CACHE is None:
        _GENERIC_TOKENS_CACHE = re.compile(_GENERIC_PATTERN)
    return _GENERIC_TOKENS_CACHE


def _get_spec(language: str) -> Language | None:
    """Return the compiled :class:`Language` scanner for ``language``, compiling it on first use."""
    cached = _SPECS.get(language)
    if cached is not None:
        return cached
    if language == PYTHON:
        built = Language(
            name=PYTHON,
            pattern=re.compile(_PYTHON_PATTERN),
            keywords=frozenset(keyword.kwlist) | {"match", "case"},
            builtins=_BUILTINS | {"True", "False", "None"},
        )
    elif language == SHELL:
        built = Language(name=SHELL, pattern=re.compile(_SHELL_PATTERN), segments=True)
    elif language == LATEX:
        built = Language(name=LATEX, pattern=re.compile(_LATEX_PATTERN))
    else:
        desc = _LANGUAGE_SPECS.get(language)
        if desc is None:
            return None
        built = _language(
            language,
            comments=desc.comments,
            block=desc.block,
            quotes=desc.quotes,
            fold_case=desc.fold_case,
            keyword_source=desc.keyword_source,
        )
    _SPECS[language] = built
    return built


#: Fence labels that resolve to one of the scanners above; anything else is
#: generic. Aliases exist because fences name a language in whatever way its
#: users write it — ``py``, ``python3``, ``c++``, ``yml``.
_LABELS = {
    "py": PYTHON,
    "python": PYTHON,
    "python3": PYTHON,
    "sh": SHELL,
    "bash": SHELL,
    "zsh": SHELL,
    "shell": SHELL,
    "console": SHELL,
    "make": SHELL,
    "makefile": SHELL,
    "dockerfile": SHELL,
    "docker": SHELL,
    "tex": LATEX,
    "latex": LATEX,
    "js": "javascript",
    "mjs": "javascript",
    "cjs": "javascript",
    "node": "javascript",
    "ts": "typescript",
    "rs": "rust",
    "golang": "go",
    "h": "c",
    "cc": "cpp",
    "c++": "cpp",
    "cxx": "cpp",
    "hpp": "cpp",
    "cs": "csharp",
    "rb": "ruby",
    "kt": "kotlin",
    "kts": "kotlin",
    "hs": "haskell",
    "pyi": "python",
    "yml": "yaml",
    "htm": "html",
    "xml": "html",
    "svg": "html",
    "less": "css",
    "styl": "css",
    "mts": "typescript",
    "cts": "typescript",
    "hxx": "cpp",
    "hh": "cpp",
    "ex": "elixir",
    "exs": "elixir",
    "ps1": "powershell",
    "psm1": "powershell",
    "psd1": "powershell",
    "gql": "graphql",
    "tf": "hcl",
    "tfvars": "hcl",
    "terraform": "hcl",
    "proto": "protobuf",
    "json5": "jsonc",
    "env": "shell",
    "fish": "shell",
    "properties": "ini",
    "cfg": "ini",
    "conf": "ini",
    "xhtml": "html",
    "xsd": "html",
    "xsl": "html",
    "xaml": "html",
}


def language_for(label: str) -> str:
    """Map a fence label to a canonical language name.

    Args:
        label: Text after the opening fence; case and surrounding space are
            ignored, and an unknown label falls back to ``GENERIC``.
    """
    key = label.strip().lower()
    if key in _BUILTIN_SPEC_NAMES or key in _MARKUP_LANGUAGES:
        return key
    return _LABELS.get(key, GENERIC)


def language_for_path(path: str) -> str | None:
    """Return a file's scanner, including conventional extensionless names."""
    name = Path(path).name.lower()
    filenames = {
        "makefile": "makefile",
        "gnumakefile": "makefile",
        "gemfile": "ruby",
        "rakefile": "ruby",
        "podfile": "ruby",
        ".bashrc": "shell",
        ".zshrc": "shell",
        ".profile": "shell",
    }
    if name in filenames:
        label = filenames[name]
    elif name == "dockerfile" or name.startswith("dockerfile.") or name.endswith(".dockerfile"):
        label = "dockerfile"
    elif name == ".env" or name.startswith(".env."):
        label = "env"
    else:
        label = Path(path).suffix.lstrip(".")
    language = language_for(label)
    return None if language == GENERIC else language


def languages() -> tuple[str, ...]:
    """Return every language name a fence can select, in a stable order."""
    return tuple(sorted(_BUILTIN_SPEC_NAMES | _MARKUP_LANGUAGES))


# No cross-line state: previews may begin inside a file. Brace expressions are
# scanned with a depth counter; markup text is never scanned as source code.
_MARKUP_LANGUAGES = frozenset({"html", "vue", "svelte", "astro", "jsx", "tsx"})
_TAG_START = re.compile(r"</?[A-Za-z][\w:.-]*(?=[\s/>]|$)|<!|<\?")
_ATTRIBUTE = re.compile(r"\s+[:@#]?[A-Za-z_][\w:.-]*\s*=\s*")
_TAG_NAME = re.compile(r"[:@#]?[A-Za-z_][\w:.-]*")


def _quoted_end(text: str, start: int) -> int:
    """Skip a quoted literal, including escapes and unfinished streamed text."""
    quote = text[start]
    position = start + 1
    while position < len(text):
        if text[position] == "\\":
            position += 2
        elif text[position] == quote:
            return position + 1
        else:
            position += 1
    return len(text)


def _brace_end(text: str, start: int) -> int:
    """Find a balanced expression's end without a recursive regex."""
    depth = 0
    position = start
    while position < len(text):
        char = text[position]
        if char in "\"'`":
            position = _quoted_end(text, position)
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if not depth:
                return position + 1
        position += 1
    return len(text)


def _tag_end(text: str, start: int) -> int:
    """Ignore greater-than signs inside attribute strings and expressions."""
    position = start
    while position < len(text):
        char = text[position]
        if char in "\"'":
            position = _quoted_end(text, position)
        elif char == "{":
            position = _brace_end(text, position)
        elif char == ">":
            return position + 1
        else:
            position += 1
    return len(text)


def _tag_spans(text: str, base: str, theme: CodeTheme, *, first_name: bool = True) -> list[Span]:
    """Colour tag names, attributes, strings and embedded expressions."""
    spans: list[Span] = []
    position = 0
    while position < len(text):
        char = text[position]
        if char in "\"'":
            end = _quoted_end(text, position)
            spans.append(Span(text[position:end], theme.style_for("string")))
        elif char == "{":
            end = _brace_end(text, position)
            spans.extend(_highlight_code(text[position:end], base, theme))
        else:
            name = _TAG_NAME.match(text, position)
            end = name.end() if name else position + 1
            kind = "keyword" if first_name else "builtin"
            if name:
                first_name = False
            else:
                kind = "text" if char.isspace() else "punctuator"
            spans.append(Span(text[position:end], theme.style_for(kind)))
        position = end
    return spans


def _attribute_line(text: str) -> bool:
    """Recognise a whole wrapped attribute run, not an ordinary assignment.

    An indented quoted or balanced-brace assignment without a semicolon remains
    ambiguous without cross-line state. Numeric, call and open-brace assignments
    are never attributes.
    """
    position = 0
    while position < len(text):
        match = _ATTRIBUTE.match(text, position)
        if match is None or match.end() == len(text):
            return False
        position = match.end()
        if text[position] in "\"'":
            position = _quoted_end(text, position)
        elif text[position] == "{":
            position = _brace_end(text, position)
            if text[position - 1] != "}":
                return False
        else:
            return False
        if not text[position:].strip():
            return True
    return position > 0


@lru_cache(maxsize=8192)
def _highlight_cached(line: str, canonical: str, theme: CodeTheme) -> tuple[Span, ...]:
    """Highlight one code line into an immutable cached tuple of styled spans."""
    if canonical in _MARKUP_LANGUAGES:
        return tuple(_highlight_markup(line, canonical, theme))
    return tuple(_highlight_code(line, canonical, theme))


def highlight(line: str, language: str = GENERIC, theme: CodeTheme = DEFAULT_CODE_THEME) -> list[Span]:
    """Return styled spans for one line of code.

    Args:
        line: Single source line, without its trailing newline.
        language: Fence label such as ``"python"``, ``"rust"``, ``"latex"``, or
            ``"generic"``; an unknown label falls back to the generic scanner.
        theme: Palette the token colours are read from.
    """
    return list(_highlight_cached(line, language_for(language), theme))


def _highlight_markup(line: str, language: str, theme: CodeTheme) -> list[Span]:
    """Colour tags, attributes and same-line embedded code without parser state."""
    base = "javascript" if language == "jsx" else "typescript"
    spans: list[Span] = []

    if language != "html" and _attribute_line(line):
        return _merge(_tag_spans(line, base, theme, first_name=False))

    position = 0
    start = 0
    depth = 0

    def flush(end: int) -> None:
        text = line[start:end]
        if language == "html" or depth:
            spans.append(Span(text, theme.style_for("text")))
        else:
            spans.extend(_highlight_code(text, base, theme))

    while position < len(line):
        char = line[position]
        if language != "html" and not depth:
            # Do not search for tags inside code literals, comments or regexes.
            if char in "\"'`":
                position = _quoted_end(line, position)
                continue
            if line.startswith("//", position):
                break
            if line.startswith("/*", position):
                closing = line.find("*/", position + 2)
                position = closing + 2 if closing >= 0 else len(line)
                continue
            if char == "/" and not line.startswith("</", position):
                previous = line[:position].rstrip()
                if not previous or previous[-1] in "=(:,[!&|?":
                    end = position + 1
                    while end < len(line):
                        if line[end] == "\\":
                            end += 2
                        elif line[end] == "/":
                            position = end + 1
                            break
                        else:
                            end += 1
                    else:
                        position += 1
                    continue
        if char == "{" and depth and language != "html":
            flush(position)
            end = _brace_end(line, position)
            spans.extend(_highlight_code(line[position:end], base, theme))
            position = start = end
            continue
        if line.startswith("<!--", position):
            flush(position)
            closing = line.find("-->", position + 4)
            end = closing + 3 if closing >= 0 else len(line)
            spans.append(Span(line[position:end], theme.style_for("comment")))
            position = start = end
            continue
        tag = _TAG_START.match(line, position) if char == "<" else None
        if tag and language != "html" and not depth and position:
            previous_char = line[position - 1]
            if previous_char.isalnum() or previous_char in "_)]\"'/`":
                tag = None
        if tag:
            end = _tag_end(line, tag.end())
            text = line[position:end]
            # Generic arrows in TSX conventionally separate `<T>` from `=`.
            # Unlike an element, their type list is followed by parameters.
            name = text.lstrip("</")[:1]
            if language != "html" and not depth and name.isupper() and line[end:].lstrip().startswith("("):
                position = end
                continue
            flush(position)
            spans.extend(_tag_spans(text, base, theme))
            if text.startswith("</"):
                depth = max(0, depth - 1)
            elif not text.startswith(("<!", "<?")) and not text.rstrip().endswith("/>"):
                depth += 1
            position = start = end
        else:
            position += 1
    flush(len(line))
    return _merge(spans)


def _next_nonspace(matches: list[re.Match[str]], index: int) -> str:
    """Return the next non-whitespace token text after ``index``, or ``""``."""
    for pos in range(index + 1, len(matches)):
        nxt = matches[pos]
        if nxt.lastgroup != "space":
            return nxt.group()
    return ""


def _prev_nonspace_index(matches: list[re.Match[str]], index: int) -> int | None:
    """Return the index of the previous non-whitespace token before ``index``, or ``None``."""
    for pos in range(index - 1, -1, -1):
        if matches[pos].lastgroup != "space":
            return pos
    return None


def _is_python_decorator_name(matches: list[re.Match[str]], index: int) -> bool:
    """Return whether ``matches[index]`` is the leading name of a Python ``@decorator`` line."""
    prev_idx = _prev_nonspace_index(matches, index)
    if prev_idx is None or matches[prev_idx].group() != "@":
        return False
    return _prev_nonspace_index(matches, prev_idx) is None


def _is_yaml_key(matches: list[re.Match[str]], index: int) -> bool:
    """Return whether ``matches[index]`` is a YAML mapping key rather than part of a value."""
    if not _next_nonspace(matches, index).startswith(":"):
        return False
    prev_idx = _prev_nonspace_index(matches, index)
    if prev_idx is None:
        return True
    prev_tok = matches[prev_idx].group()
    if prev_tok == "{":
        return True
    if prev_tok == ",":
        # Only treat `, key:` as a flow-mapping key when nested inside an open `{...}`.
        depth = 0
        for pos in range(prev_idx - 1, -1, -1):
            tok = matches[pos].group()
            if tok == "}":
                depth += 1
            elif tok == "{":
                if depth == 0:
                    return True
                depth -= 1
        return False
    for pos in range(index - 1, -1, -1):
        prev = matches[pos]
        if prev.lastgroup == "space":
            continue
        if prev.group() != "-":
            return False
    return True


def _is_toml_or_ini_key(matches: list[re.Match[str]], index: int, language: str) -> bool:
    """Return whether ``matches[index]`` is a TOML/INI key on the LHS of an assignment."""
    nxt = _next_nonspace(matches, index)[:1]
    if language == "toml":
        if nxt != "=":
            return False
    elif nxt not in ("=", ":"):
        return False
    for pos in range(index - 1, -1, -1):
        prev = matches[pos]
        if prev.lastgroup == "space":
            continue
        tok = prev.group()
        if language == "toml" and tok in ("{", ","):
            return True
        if "=" in tok or (language == "ini" and ":" in tok):
            return False
    return True


def _highlight_code(line: str, language: str, theme: CodeTheme) -> list[Span]:
    """Apply a scanner to a non-markup segment."""
    spec = _get_spec(language)
    pattern = spec.pattern if spec is not None else _generic_tokens()
    matches = list(pattern.finditer(line))
    spans: list[Span] = []
    for index, match in enumerate(matches):
        kind = match.lastgroup or "other"
        kind = _ALIASES.get(kind, kind)
        text = match.group()
        if kind == "string" and language in ("json", "jsonc") and _next_nonspace(matches, index).startswith(":"):
            prev_idx = _prev_nonspace_index(matches, index)
            if prev_idx is None or matches[prev_idx].group() in ("{", ","):
                kind = "function"
        elif kind == "name":
            if language == "python" and _is_python_decorator_name(matches, index):
                kind = "builtin"
            elif language == "yaml" and _is_yaml_key(matches, index):
                kind = "function"
            elif language in ("toml", "ini") and _is_toml_or_ini_key(matches, index, language):
                kind = "function"
            else:
                kind = _classify_name(text, matches, index, spec)
        elif kind == "other":
            kind = "punctuator" if text.strip() else "text"
        spans.append(Span(text, theme.style_for(kind)))
    return _merge(spans)


def _classify_name(text: str, matches: list[re.Match[str]], index: int, spec: Language | None) -> str:
    """Decide whether an identifier is a keyword, a builtin, or a call target."""
    if spec is None:
        return "text"
    word = text.lower() if spec.fold_case else text
    if word in spec.keywords:
        return "keyword"
    if word in spec.builtins:
        return "builtin"
    if spec.segments:
        return "function" if _opens_a_shell_segment(matches[:index]) else "text"
    # A name that is immediately called is a function in every C-like language,
    # and in Python too; nothing else about the identifier is known.
    following = matches[index + 1].group() if index + 1 < len(matches) else ""
    return "function" if following.lstrip().startswith("(") else "text"


def _opens_a_shell_segment(previous: list[re.Match[str]]) -> bool:
    """Say whether a shell word starts a command rather than being its argument.

    A word opens a segment when nothing but whitespace precedes it, or when the
    last meaningful token is an operator such as ``&&``, ``|``, or ``;``. That
    is what colours ``cd`` and ``rm`` in ``cd /tmp && rm -rf build`` while the
    paths and flags after them stay plain text.
    """
    for match in reversed(previous):
        kind = match.lastgroup
        if kind == "space":
            continue
        return kind == "operator" and match.group() in _SHELL_SEPARATORS
    return True


def _merge(spans: list[Span]) -> list[Span]:
    """Join adjacent runs that ended up with the same style."""
    merged: list[Span] = []
    for span in spans:
        if not span.text:
            continue
        if merged and merged[-1].style == span.style:
            merged[-1] = Span(merged[-1].text + span.text, span.style)
        else:
            merged.append(span)
    return merged
