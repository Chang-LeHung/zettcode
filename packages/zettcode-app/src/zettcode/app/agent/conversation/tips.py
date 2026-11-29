"""Rotate the loaded plugins' tips under the waiting row while a request runs.

The deck is shuffled once at startup, and each request begins one tip further along.
Tip text belongs to the plugin that offers the feature, not to this display mechanism.
"""

from __future__ import annotations

import random
from collections.abc import Callable, MutableSequence, Sequence


class TipDeck:
    """Hands each request its tips, beginning one further along than the request before.

    Args:
        tips: The hints contributed by successfully loaded plugins.
        shuffle: Puts them in an order once, when the program starts; ``random.shuffle`` by default, injectable so
            a test can fix the order.
    """

    def __init__(
        self, tips: Sequence[str], *, shuffle: Callable[[MutableSequence[str]], None] = random.shuffle
    ) -> None:
        self._tips = list(tips)
        shuffle(self._tips)
        self._requests = 0

    def next(self) -> tuple[str, ...]:
        """Return all the tips in the order this request will show them: the first it shows is the one that follows."""
        if not self._tips:
            return ()
        start = self._requests % len(self._tips)
        self._requests += 1
        return tuple(self._tips[start:] + self._tips[:start])
