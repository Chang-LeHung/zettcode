"""The compact banner the shell writes into a new transcript."""

from zettcode.version import __version__

# WelcomePresenter uses a double space before the version and `  ·  ` between command hints.
WELCOME = (
    f"ZettCode  v{__version__}\n"
    "Finish tasks faster with a token-saving JIT harness and agent teams that work in parallel.\n"
    "Type a task to get started.\n"
    "/help  ·  Shift+Tab sidebar  ·  Ctrl+\\ toggle  ·  Ctrl+X k switch"
)
