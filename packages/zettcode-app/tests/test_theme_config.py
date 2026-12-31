"""Tests for syntax highlighting and the configurable code palette."""

from dataclasses import replace

import pytest

from zettcode.presenters.presenters import relay_detail
from zettcode.tui import DARK, EXAMPLE, LIGHT, ThemeFileError, load_theme, theme_from_toml
from zettcode.tui.render import contrast, highlight, language_for, languages, relative_luminance
from zettcode.tui.widgets.markdown import render_markdown


def color_of(spans, needle: str) -> str | None:
    """Return the colour of the run containing needle.

    Adjacent runs that share a style are merged, so a token is looked up by
    containment rather than by exact span text.
    """
    for span in spans:
        if needle in span.text:
            return span.style.foreground
    raise AssertionError(f"{needle!r} missing from {[span.text for span in spans]}")


def test_every_language_resolves_from_its_own_name_and_common_aliases():
    for name in languages():
        assert language_for(name) == name

    assert language_for("  PY  ") == "python"
    assert language_for("yml") == "yaml"
    assert language_for("c++") == "cpp"
    assert language_for("tex") == "latex"
    assert language_for("no-such-language") == "generic"
    # The names a fence is most likely to carry are all covered.
    common = {
        "python",
        "javascript",
        "typescript",
        "rust",
        "go",
        "java",
        "c",
        "cpp",
        "csharp",
        "ruby",
        "php",
        "sql",
        "json",
        "yaml",
        "toml",
        "html",
        "css",
        "latex",
        "shell",
    }
    assert common <= set(languages())


def test_highlight_classifies_python_tokens():
    spans = highlight("def parse(path: str) -> int:  # note", "python", DARK.code)

    assert color_of(spans, "def") == DARK.code.keyword
    assert color_of(spans, "parse") == DARK.code.function
    assert color_of(spans, "str") == DARK.code.builtin
    assert color_of(spans, "# note") == DARK.code.comment
    comment = next(span for span in spans if span.text == "# note")
    assert comment.style.italic is True


def test_highlight_marks_numbers_strings_and_builtins():
    spans = highlight('count = values[3] + len("ab")', "python", DARK.code)

    assert color_of(spans, "3") == DARK.code.number
    assert color_of(spans, '"ab"') == DARK.code.string
    assert color_of(spans, "len") == DARK.code.builtin
    assert color_of(spans, "values") == DARK.code.text


def test_highlight_falls_back_to_a_generic_tokenizer():
    # A label no scanner knows still colours the shapes every language shares.
    spans = highlight("const total = 3; // note", "cobol", DARK.code)

    assert color_of(spans, "3") == DARK.code.number
    assert color_of(spans, "// note") == DARK.code.comment
    assert color_of(spans, "const") == DARK.code.text


def test_highlight_reads_shell_commands_flags_and_strings():
    spans = highlight('cd /tmp && rm -f -- "a b.txt" 2>/dev/null', "bash", DARK.code)

    assert color_of(spans, "cd") == DARK.code.function
    assert color_of(spans, "rm") == DARK.code.function
    assert color_of(spans, "&&") == DARK.code.operator
    assert color_of(spans, '"a b.txt"') == DARK.code.string
    # ``--`` is a flag in a shell command, not the comment a generic tokenizer
    # would see, so the strings after it must stay strings; a redirection does
    # not turn its target into a command name either.
    assert color_of(spans, "dev/null") == DARK.code.text


def test_highlight_leaves_shell_variables_and_arguments_plain():
    spans = highlight('echo "$HOME" > $OUT', "sh", DARK.code)

    assert color_of(spans, "$HOME") == DARK.code.string
    assert color_of(spans, "$OUT") == DARK.code.builtin
    assert color_of(spans, "echo") == DARK.code.function


def test_highlight_reads_the_brace_languages():
    javascript = highlight("const total = 3; // note", "js", DARK.code)
    assert color_of(javascript, "const") == DARK.code.keyword
    assert color_of(javascript, "3") == DARK.code.number
    assert color_of(javascript, "// note") == DARK.code.comment

    rust = highlight("fn main() { let x = 1; }", "rs", DARK.code)
    assert color_of(rust, "fn") == DARK.code.keyword
    assert color_of(rust, "let") == DARK.code.keyword
    # A name that is called is a function, whatever the language calls it.
    assert color_of(rust, "main") == DARK.code.function

    go = highlight('func main() { fmt.Println("hi") }', "go", DARK.code)
    assert color_of(go, "func") == DARK.code.keyword
    assert color_of(go, '"hi"') == DARK.code.string


def test_highlight_matches_sql_keywords_case_insensitively():
    spans = highlight("SELECT id FROM users WHERE id = 1 -- note", "sql", DARK.code)

    assert color_of(spans, "SELECT") == DARK.code.keyword
    assert color_of(spans, "FROM") == DARK.code.keyword
    assert color_of(spans, "-- note") == DARK.code.comment
    assert color_of(spans, "users") == DARK.code.text


def test_highlight_reads_config_formats_and_markup():
    json_spans = highlight('{"name": "zett", "ok": true}', "json", DARK.code)
    assert color_of(json_spans, '"zett"') == DARK.code.string
    assert color_of(json_spans, "true") == DARK.code.keyword

    yaml_spans = highlight("key: value # note", "yml", DARK.code)
    assert color_of(yaml_spans, "# note") == DARK.code.comment

    html_spans = highlight('<div class="row">hi</div>', "html", DARK.code)
    assert color_of(html_spans, "div") == DARK.code.keyword
    assert color_of(html_spans, '"row"') == DARK.code.string


@pytest.mark.parametrize("language", ["vue", "svelte", "astro", "jsx", "tsx"])
def test_component_templates_highlight_tags_directives_strings_and_script(language):
    line = '<t-icon name="refresh" :disabled="loading" @click="refresh" />'
    spans = highlight(line, language, DARK.code)
    assert "".join(span.text for span in spans) == line
    assert color_of(spans, "t-icon") == DARK.code.keyword
    assert color_of(spans, ":disabled") == DARK.code.builtin
    assert color_of(spans, "@click") == DARK.code.builtin
    assert color_of(spans, '"refresh"') == DARK.code.string

    directive = '  aria-label="刷新虚拟文件"'
    spans = highlight(directive, language, DARK.code)
    assert color_of(spans, "aria-label") == DARK.code.builtin
    assert color_of(spans, '"刷新虚拟文件"') == DARK.code.string
    assert "".join(span.text for span in spans) == directive

    script = highlight("const count = ref(0); // note", language, DARK.code)
    assert color_of(script, "const") == DARK.code.keyword
    assert color_of(script, "ref") == DARK.code.function
    assert color_of(script, "// note") == DARK.code.comment
    comment = highlight("<!-- shared KV -->", language, DARK.code)
    assert color_of(comment, "<!-- shared KV -->") == DARK.code.comment


@pytest.mark.parametrize("language", ["vue", "svelte", "astro", "jsx", "tsx"])
def test_markup_wrapped_attributes_and_assignments(language):
    line = '  className="x" onClick={() => f()} :disabled="x"'
    spans = highlight(line, language, DARK.code)
    for name in ("className", "onClick", ":disabled"):
        assert color_of(spans, name) == DARK.code.builtin
    assert color_of(spans, "f") == DARK.code.function
    assert "".join(span.text for span in spans) == line
    for line in ("  loading = ref(false);", "x = 1", "    x = 1", "    this.events = {", "    options = {"):
        spans = highlight(line, language, DARK.code)
        assert color_of(spans, line.strip().split()[0]) == DARK.code.text


@pytest.mark.parametrize("language", ["vue", "svelte", "astro", "jsx", "tsx"])
def test_markup_preserves_code_literals_and_type_arguments(language):
    for line in (
        'const html = "<div>hi</div>";',
        "const s = `<b>${name}</b>`;",
        "const re = /<div>/;",
        "const x: Array<string> = [];",
        "const f = <T extends unknown>(v: T) => v;",
        "  all: <T extends Element = Element>(selector: string) => T,",
        "type F = <T>(x: T) => T;",
        "if (x<y && y>z) {",
        "// <div> comment",
        "/* <div> comment */",
    ):
        base = "javascript" if language == "jsx" else "typescript"
        assert highlight(line, language, DARK.code) == highlight(line, base, DARK.code)


@pytest.mark.parametrize("language", ["html", "vue", "svelte", "astro", "jsx", "tsx"])
def test_markup_plain_text_and_balanced_expressions(language):
    for line, text in (
        ("<p>Don't panic</p>", "Don't panic"),
        ('<a href="#">https://example.com</a>', "https://example.com"),
        ("<td>42</td>", "42"),
    ):
        spans = highlight(line, language, DARK.code)
        assert color_of(spans, text) == DARK.code.text
        assert "".join(span.text for span in spans) == line
    if language != "html":
        line = "<Foo onClick={() => bar({x: 1})} hidden={a > b}>{item.name}</Foo>"
        spans = highlight(line, language, DARK.code)
        assert color_of(spans, "bar") == DARK.code.function
        assert color_of(spans, "1") == DARK.code.number
        assert color_of(spans, "item.name") == DARK.code.text
        assert "".join(span.text for span in spans) == line


@pytest.mark.parametrize("line", ["<!DOCTYPE html>", '<?xml version="1.0"?>', "<![CDATA[ x ]]>"])
def test_markup_declarations_are_not_body_text(line):
    spans = highlight(line, "html", DARK.code)
    assert spans[0].style.foreground == DARK.code.punctuator
    assert "".join(span.text for span in spans) == line


def test_markup_handles_custom_tags_closing_tags_and_plain_text():
    line = '<MyComponent data-id="1">button</MyComponent>'
    spans = highlight(line, "html", DARK.code)
    assert color_of(spans, "MyComponent") == DARK.code.keyword
    assert color_of(spans, "data-id") == DARK.code.builtin
    assert color_of(spans, "button") == DARK.code.text
    assert "".join(span.text for span in spans) == line


@pytest.mark.parametrize(
    ("language", "line", "word", "comment"),
    [
        ("dart", "final count = 3; // note", "final", "// note"),
        ("scala", "val count = 3 // note", "val", "// note"),
        ("r", "if (TRUE) 3 # note", "if", "# note"),
        ("elixir", "def run do # note", "def", "# note"),
        ("powershell", "FUNCTION Run { # note", "FUNCTION", "# note"),
        ("graphql", "query Users { # note", "query", "# note"),
        ("hcl", "enabled = true # note", "true", "# note"),
        ("protobuf", "message User { // note", "message", "// note"),
        ("jsonc", '{"enabled": true} // note', "true", "// note"),
    ],
)
def test_additional_languages_have_real_keyword_and_comment_highlighting(language, line, word, comment):
    spans = highlight(line, language, DARK.code)
    assert color_of(spans, word) == DARK.code.keyword
    assert color_of(spans, comment) == DARK.code.comment
    assert "".join(span.text for span in spans) == line


def test_highlight_reads_latex_commands_math_and_comments():
    spans = highlight(r"\frac{1}{2} = $x^2$ % note", "tex", DARK.code)

    assert color_of(spans, r"\frac") == DARK.code.function
    assert color_of(spans, "$x^2$") == DARK.code.string
    assert color_of(spans, "% note") == DARK.code.comment


def test_fenced_code_and_inline_code_stay_transparent():
    block = render_markdown("```python\nvalue = 1\n```\n\nrun `values[0]` now", 40, DARK)
    code_spans = [span for line in block[:1] for span in line.spans]
    prose_spans = [span for line in block[1:] for span in line.spans]

    assert code_spans and prose_spans
    assert all(span.style.background is None for span in code_spans)
    assert all(span.style.background is None for span in prose_spans)
    assert color_of(prose_spans, "values[0]") == DARK.code.inline


def test_a_custom_palette_changes_the_rendered_colours():
    custom = replace(DARK, code=replace(DARK.code, keyword="#ff0000"))
    source = "```python\ndef f():\n    return 1\n```"

    default = [span for line in render_markdown(source, 40, DARK) for span in line.spans]
    themed = [span for line in render_markdown(source, 40, custom) for span in line.spans]

    assert color_of(default, "def") == DARK.code.keyword
    assert color_of(themed, "def") == "#ff0000"
    assert color_of(themed, "return") == "#ff0000"


def test_theme_file_overrides_ui_and_code_colours():
    text = 'base = "light"\n\n[ui]\naccent = "#123456"\nsurface_side = "#0f1e14"\n\n[code]\nkeyword = "#abcdef"\n'

    theme = theme_from_toml(text)

    assert theme.name == "light"
    assert theme.accent == "#123456"
    assert theme.surface_side == "#0f1e14"
    assert theme.surface_alt == LIGHT.surface_alt  # the roles it did not name stay
    assert theme.code.keyword == "#abcdef"
    assert theme.code.string == LIGHT.code.string


def test_theme_file_rejects_unknown_keys_and_bad_values():
    with pytest.raises(ThemeFileError, match="Unknown theme key"):
        theme_from_toml('[ui]\nnope = "#000000"\n')
    with pytest.raises(ThemeFileError, match="#rrggbb"):
        theme_from_toml('[code]\nkeyword = "red"\n')
    with pytest.raises(ThemeFileError, match="Invalid theme file"):
        theme_from_toml("this is not toml")
    with pytest.raises(ThemeFileError, match="Unknown theme"):
        theme_from_toml('base = "neon"\n')
    with pytest.raises(ThemeFileError, match="must be tables"):
        theme_from_toml('ui = "dark"\n')


def test_the_example_comments_state_the_diff_defaults_the_program_derives():
    """What the example writes as a commented default is what leaving the key out gives, or it is a lie.

    The half of the example that is commented out is read back here, so a value that drifts from the
    palette — the emphasis band was once written as the share it used to be — fails rather than being
    copied into a reader's file.
    """
    commented = [line.removeprefix("# ") for line in EXAMPLE.splitlines() if line.startswith("# ") and " = " in line]
    keys = {line.split(" = ")[0] for line in commented}
    promised = {
        "diff_added": "addition",
        "diff_removed": "deletion",
        "diff_added_fill": "addition_fill",
        "diff_removed_fill": "deletion_fill",
        "diff_added_emphasis_fill": "addition_emphasis_fill",
        "diff_removed_emphasis_fill": "deletion_emphasis_fill",
    }

    assert set(promised) == keys, "a commented default the test does not know is a default nothing checks"
    read = theme_from_toml("\n".join(["[ui]", *commented]))
    for key, effective in promised.items():
        assert getattr(read, effective) == getattr(DARK, effective), key


def test_load_theme_reads_the_documented_example(tmp_path):
    path = tmp_path / "theme.toml"
    path.write_text(EXAMPLE, encoding="utf-8")

    theme = load_theme(path)

    assert theme.code.keyword == "#e58fa8"
    assert theme.accent == "#a7c080"
    assert theme.tools.read == "#89b4fa" != DARK.tools.read
    assert theme.tools.shell == "#fab387" != DARK.tools.shell
    assert theme.tools.write == DARK.tools.write, "what the example leaves out keeps the palette's own"


def test_a_theme_file_can_recolour_one_tool_family(tmp_path):
    path = tmp_path / "theme.toml"
    path.write_text('[tools]\nshell = "#123456"\n', encoding="utf-8")

    theme = load_theme(path)

    assert theme.tools.shell == "#123456"
    assert theme.tools.read == DARK.tools.read  # untouched roles keep the base palette


def test_a_web_search_has_a_role_of_its_own_spelled_with_a_hyphen(tmp_path):
    """It leaves the workspace for the open web, so a theme may colour it apart from `search`."""
    path = tmp_path / "theme.toml"
    path.write_text('[tools]\nweb-search = "#123456"\n', encoding="utf-8")

    theme = load_theme(path)

    assert theme.tools.web_search == "#123456" != theme.tools.search
    assert theme.tools.search == DARK.tools.search, "search itself is untouched"


def test_the_web_search_role_can_also_be_written_as_a_field_name(tmp_path):
    path = tmp_path / "theme.toml"
    path.write_text('[tools]\nweb_search = "#654321"\n', encoding="utf-8")

    assert load_theme(path).tools.web_search == "#654321"


def test_a_question_to_the_reader_has_a_role_of_its_own_too(tmp_path):
    """``ask-user`` is the one row that waited for a person; a theme may colour it apart from the plan."""
    path = tmp_path / "theme.toml"
    path.write_text('[tools]\nask-user = "#0aa0a0"\n', encoding="utf-8")

    theme = load_theme(path)

    assert theme.tools.ask_user == "#0aa0a0" != theme.tools.plan
    assert theme.tools.plan == DARK.tools.plan, "the plan itself is untouched"


def test_the_ask_user_role_can_also_be_written_as_a_field_name(tmp_path):
    path = tmp_path / "theme.toml"
    path.write_text('[tools]\nask_user = "#0a0a0a"\n', encoding="utf-8")

    assert load_theme(path).tools.ask_user == "#0a0a0a"


def test_a_role_the_theme_does_not_know_is_still_refused(tmp_path):
    path = tmp_path / "theme.toml"
    path.write_text('[tools]\nweb-fetch = "#123456"\n', encoding="utf-8")

    with pytest.raises(ThemeFileError, match="Unknown theme key"):
        load_theme(path)


def test_load_theme_reports_a_missing_file(tmp_path):
    with pytest.raises(ThemeFileError, match="Cannot read"):
        load_theme(tmp_path / "missing.toml")


def test_a_side_question_stays_readable_on_its_own_surface():
    """The side surface is a background, and the muted ink must survive on it.

    ``surface_side`` is the one surface that leans a different way from the
    green-toned neutrals, so a palette — or a theme file — that pushes it too
    close to the ink would leave the row unreadable.
    """
    for theme in (DARK, LIGHT):
        assert contrast(theme.subtle, theme.surface_side) >= 4.5, theme.name

    washed = theme_from_toml('[ui]\nsurface_side = "#7f8a86"\n')
    assert contrast(washed.subtle, washed.surface_side) < 4.5  # the pinned pair is not accidental


def test_a_message_between_sessions_stays_readable_on_its_own_surface():
    """The peer surface leans blue; the body text and the header's quiet detail have to survive on it."""
    for theme in (DARK, LIGHT):
        assert contrast(theme.text, theme.surface_peer) >= 7, theme.name
        assert contrast(relay_detail(theme), theme.surface_peer) >= 4.5, theme.name
        # It is a neighbour of the reader's own message, not a band of its own: about as light as it.
        assert abs(relative_luminance(theme.surface_peer) - relative_luminance(theme.surface_alt)) < 0.05, theme.name
        assert contrast(theme.tools.message, theme.surface_peer) >= 3, theme.name
        assert contrast(theme.warning, theme.surface_peer) >= 3, theme.name
        assert contrast(theme.accent, theme.surface_peer) >= 3, theme.name


def test_the_peer_surface_can_be_recoloured_from_a_theme_file():
    assert theme_from_toml('[ui]\nsurface_peer = "#102030"\n').surface_peer == "#102030"
