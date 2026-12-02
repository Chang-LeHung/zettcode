"""The help renderer keeps usage notes beside the command they describe."""

from zettcode.commands.help import _HelpNotes, help_text
from zettcode.plugin_api.commands import Command, CommandContext, CommandResult


def test_help_renders_multiline_notes_once_in_registration_order():
    async def run(context: CommandContext) -> CommandResult:
        return CommandResult()

    commands = (Command("/demo", "show a demo", "plugin", run), Command("/next", "next command", "plugin", run))
    service = _HelpNotes()
    service.merge((("/demo", "Example:\n\n```sh\n/demo\n```"),))
    service.merge((("/demo", "Example:\n\n```sh\n/demo\n```"), ("/demo", "Another example.")))

    result = help_text(commands, service.notes)
    assert result.count("Example:") == 1
    assert "  Example:\n\n  ```sh\n  /demo\n  ```\n\n  Another example.\n- `/next`" in result
