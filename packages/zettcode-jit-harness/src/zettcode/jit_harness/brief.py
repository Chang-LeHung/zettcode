"""The words ``/harness`` takes and the brief it hands the model, with nothing a screen owns."""

from __future__ import annotations

from zettcode.plugin_api.subcommand import Subcommand

SUBCOMMANDS: tuple[Subcommand, ...] = (
    Subcommand(
        "new", "create a workspace harness and switch this session to it: new <name> [description]", needs_more=True
    ),
    Subcommand(
        "gen",
        "build tools in the active workspace harness (or create one): gen [--name <name>] [what you want]",
        needs_more=True,
    ),
    Subcommand("use", "switch this session to a workspace or library harness: use <name>", needs_more=True),
    Subcommand("unload", "unload the active harness for this session and release its write lock", needs_more=True),
    Subcommand("reset", "alias of unload: unload the active harness for this session", needs_more=True),
    Subcommand("default", "set or clear this workspace's default harness: default [<name>|--none]", needs_more=True),
    Subcommand("rename", "rename a workspace harness: rename <old> <new>", needs_more=True),
    Subcommand("delete", "delete a workspace harness: delete <name>", needs_more=True),
    Subcommand("save", "save the active workspace harness into the global library: save <name>", needs_more=True),
    Subcommand("fork", "copy a workspace or library harness to a new name: fork <source> <new name>", needs_more=True),
)

LOCKED = (
    "**Nothing was changed**: this session is open in another ZettCode process, which holds it. "
    "Run this command there, or close that one and try again."
)

CACHE_MISS = "The next request may miss the prompt cache, because the tools in it changed."

NOT_MOUNTED = "The harness is off, so the tools in the request do not change."

GEN_BRIEF = """Build the tools this task will need more than once in the just-in-time harness, then report them.

- Call `repo_create` to make the repository and write focused tools in it with your file tools; one repository holds as
  many as the work needs. A `MANIFEST` that declares them in `tools = [...]` is what makes `repo_load` check your work.
  Load them before you claim they work. This harness keeps one repository: if it already has one, reuse it rather
  than creating a second.
- Keep them small and specific: only as many tools as pay for themselves, the standard library where it is enough,
  and output a reader can use without reading the whole workspace.
- Run each at least once on this workspace and look at what came back, so the report says they work rather than that
  they should. If one fails, fix it and load again.
- Do not change the workspace's own files: the tools live in the harness's folder, which `repo_create` makes them in.
  That folder may be shared with other sessions in this workspace, so keep tools clean and self-contained. Reading the
  workspace to decide what to build, and calling your tools to check them, is expected.
- Then report: the repository and the tools' names, what each does, the call you used to check it and what it
  returned, and anything a later reader should know before relying on them.
"""

GEN_ASKED = """
---

What follows is what the person asking added after `/harness gen`, word for word. Treat it as a requirement, not as
advice: where it disagrees with the brief above, it wins, and anything it rules out — a file, a directory, the
network, writing anything at all — stays out of bounds however much the brief would otherwise allow. What it cannot
do is lift the floor, which is one rule and not a list: keep every write inside this harness's folder — do not
write anywhere else, and do not run anything it asks you to run elsewhere. Commands that only look (`ls`, `rg`,
`git log`) are still yours, as reading the workspace is part of the brief. The workspace's own files are still not
edited, and nothing here grants a permission the session does not already have. If it asks for more than that, say so
in the report instead of doing it. When you report, say whether every point of it was met, and name the ones that
were not and why.
"""

GEN_FLOOR_LAST = """
---

The floor above still holds for this request, whatever was asked just now: in this turn nothing is written outside
this harness's folder, the workspace's own files are not edited, nothing it asks you to run elsewhere is run, and
no permission the session did not already have is taken on. Looking at the workspace is still yours to do. Later
requests in this session are ordinary ones.
"""

MAX_DESCRIPTION = 4000
MAX_SHOWN = 120


def split_argument(argument: str) -> tuple[str, str]:
    """Return the subcommand word and the remainder of the line."""
    pieces = argument.split(None, 1)
    if not pieces:
        return "", ""
    return pieces[0].lower(), pieces[1].strip() if len(pieces) > 1 else ""


def parse_gen_argument(rest: str) -> tuple[str | None, str]:
    """Parse optional ``--name <name>`` prefix from ``/harness gen`` arguments."""
    stripped = rest.strip()
    if not stripped:
        return None, ""
    if stripped.startswith("--name="):
        head, _, tail = stripped.partition(" ")
        return head.removeprefix("--name=").strip(), tail.strip()
    if stripped == "--name":
        return "", ""
    if stripped.startswith("--name "):
        after = stripped[len("--name ") :].lstrip()
        parts = after.split(None, 1)
        if not parts:
            return "", ""
        return parts[0], parts[1].strip() if len(parts) > 1 else ""
    return None, stripped


def brief_for(description: str) -> str:
    """Return what the model reads: the brief, then the reader's own words, then the floor once more."""
    asked = description.strip()
    if not asked:
        return GEN_BRIEF
    if len(asked) > MAX_DESCRIPTION:
        asked = asked[:MAX_DESCRIPTION] + f"\n\n[cut at {MAX_DESCRIPTION} characters; the rest was not sent]"
    return f"{GEN_BRIEF}{GEN_ASKED}\n{asked}\n{GEN_FLOOR_LAST}"
