"""The compact banner the shell writes into a new transcript."""

from zettcode.version import __version__

# WelcomePresenter uses a double space before the version and `  ·  ` between command hints.
WELCOME = f"ZettCode  v{__version__}\nType a task to get started.\n/help commands  ·  /resume sessions"
