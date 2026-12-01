"""The banner the shell writes into the transcript on startup.

It is data, not a widget: ``WelcomePresenter`` combines the shared pixel mark
with themed labels when it renders the ``welcome`` entry.

The compact mark echoes the website's sword-riding robot: shaded green head,
mint eyes, blush and smile, trailing ribbon, and jade-to-gold flying blade. Its
labels form one block vertically centered beside it, instead of leaving the hint
detached underneath. Half blocks keep the pixels square in tall terminal cells.
The version follows the name on the title line, two spaces after it, which is
where the presenter looks for it to draw it quietly.
"""

from zettcode.presenters.brand import LOGO_LINES
from zettcode.version import __version__

WELCOME = "\n".join(
    f"  {line.text}"
    + {
        1: f"   ZettCode  v{__version__}",
        2: "   A coding agent with JIT tools,",
        3: "   background daemons and groups",
        4: "   Type a task, or /help for commands.",
    }.get(index, "")
    for index, line in enumerate(LOGO_LINES)
)
