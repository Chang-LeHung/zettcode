"""What a plugin hands the agent: extensions, ready now or built when the agent is."""

from __future__ import annotations

import weakref
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, TypeAlias

if TYPE_CHECKING:  # pragma: no cover - annotations only, so the imports stay lazy
    from zett_agent.extensions.base import AgentExtension
    from zett_agent.model import AgentModel

    from zettcode.config import ZettCodeConfig

    from .plugin import Plugins

#: Optional class-level attribute an extension can set to declare its default subagent-sharing policy.
CHILD_SHARED_ATTR = "_zettcode_child_shared"

#: Whether a ``coding`` subagent inherits a parent extension: a boolean, or a predicate over config.
ChildSharedPolicy: TypeAlias = bool | Callable[["ZettCodeConfig"], bool]

#: Out-of-band policy registry keyed by extension instance so foreign/slotted extensions are never mutated.
_CHILD_SHARED: weakref.WeakKeyDictionary[object, ChildSharedPolicy] = weakref.WeakKeyDictionary()


def tag_child_shared(extension: AgentExtension, policy: ChildSharedPolicy) -> AgentExtension:
    """Associate a declarative subagent-sharing ``policy`` with ``extension`` and return it."""
    try:
        _CHILD_SHARED[extension] = policy
    except TypeError:
        setattr(extension, CHILD_SHARED_ATTR, policy)
    return extension


def child_shared_policy(extension: AgentExtension) -> ChildSharedPolicy | None:
    """Return the declarative subagent-sharing policy for ``extension``, or ``None`` if untagged."""
    try:
        policy = _CHILD_SHARED.get(extension)
    except TypeError:
        policy = None
    if policy is not None:
        return policy
    return getattr(extension, CHILD_SHARED_ATTR, None)


@dataclass(frozen=True, slots=True)
class AgentBuild:
    """What exists when the agent is being built, and not before.

    A plugin activates while the shell is still being drawn, before any provider exists. An extension
    that needs one, or that is costly to import, is registered as a factory and called with this when
    the runtime builds the agent.

    Attributes:
        model: The provider the agent starts on.
        plugins: The active collection; ``Plugins.agent_extensions`` supplies it when not passed explicitly.
    """

    model: AgentModel
    #: The loaded collection, so factories can ask each active plugin for fresh child extensions at call time.
    plugins: Plugins | None = None


#: Builds an extension once the agent is being built; ``None`` means this run has none to add.
ExtensionFactory: TypeAlias = Callable[[AgentBuild], "AgentExtension | None"]


@dataclass(frozen=True, slots=True)
class Contribution:
    """One ``zett-agent`` extension a plugin hands the agent: ready now, or built when the agent is.

    Attributes:
        name: The extension's name, known before it exists so that a clash is caught at load.
        extension: The extension itself, when it was registered whole.
        factory: What builds it, when it was registered as a factory.
        child_shared: Whether a ``coding`` subagent inherits this extension from its parent (bool or config
            predicate). Defaults to ``True`` so third-party capabilities reach children unless they opt out.
    """

    name: str
    extension: AgentExtension | None = None
    factory: ExtensionFactory | None = None
    child_shared: ChildSharedPolicy = True

    def build(self, build: AgentBuild | None) -> AgentExtension | None:
        """Return the extension, building it if it is a factory and the agent is being built.

        Args:
            build: What exists at build time; ``None`` outside a build, where a factory yields nothing.

        Raises:
            ValueError: When the factory built an extension under another name than it announced; the
                load-time clash check would have been checking the wrong name.
        """
        if self.extension is not None:
            return tag_child_shared(self.extension, self.child_shared)
        if build is None or self.factory is None:
            return None
        made = self.factory(build)
        if made is not None:
            if made.name != self.name:
                raise ValueError(f"Extension registered as {self.name!r} was built as {made.name!r}")
            tag_child_shared(made, self.child_shared)
        return made
