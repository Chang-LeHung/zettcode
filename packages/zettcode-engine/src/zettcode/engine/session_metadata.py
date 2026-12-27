"""Namespaced per-session runtime metadata store.

Replaces scattered per-feature ``dict[session_id, ...]`` caches on :class:`ZettCodeEngine` with one
extensible bag so built-in engine state and plugins can attach, read, invalidate, and clear session-scoped
attributes without adding fields to the engine.
"""

from __future__ import annotations

from collections.abc import Iterator, MutableMapping
from typing import Any

_MISSING = object()


def _check_name(label: str, value: str) -> str:
    """Validate that a namespace or key is a non-empty string."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value


class _BagKeyView(MutableMapping[str, Any]):
    """Lightweight ``dict[session_id, Any]`` view over one ``(namespace, key)`` slot in a bag.

    Allows existing callers that invalidate per-session cache entries via ``mapping.pop(session_id, None)``
    to operate directly on the unified :class:`SessionMetadataBag` with zero duplicate storage.
    """

    __slots__ = ("_bag", "_key", "_namespace")

    def __init__(self, bag: SessionMetadataBag, namespace: str, key: str) -> None:
        self._bag = bag
        self._namespace = namespace
        self._key = key

    def __getitem__(self, session_id: str) -> Any:
        value = self._bag.get(session_id, self._namespace, self._key, _MISSING)
        if value is _MISSING:
            raise KeyError(session_id)
        return value

    def __setitem__(self, session_id: str, value: Any) -> None:
        self._bag.set(session_id, self._namespace, self._key, value)

    def __delitem__(self, session_id: str) -> None:
        if not self._bag.delete(session_id, self._namespace, self._key):
            raise KeyError(session_id)

    def __contains__(self, session_id: object) -> bool:
        return isinstance(session_id, str) and self._bag.has(session_id, self._namespace, self._key)

    def __iter__(self) -> Iterator[str]:
        return iter(self._bag.sessions_with(self._namespace, self._key))

    def __len__(self) -> int:
        return len(self._bag.sessions_with(self._namespace, self._key))


class SessionMetadataBag:
    """In-memory per-session key-value store partitioned by namespace.

    ``None`` is a first-class stored value: :meth:`has` distinguishes an explicitly stored ``None``
    from an absent key, which is required for lazily cached session settings whose persisted value
    may be ``None`` (meaning "follow the workspace default").
    """

    __slots__ = ("_data",)

    def __init__(self) -> None:
        self._data: dict[str, dict[str, dict[str, Any]]] = {}

    def has(self, session_id: str, namespace: str, key: str) -> bool:
        """Return whether ``(namespace, key)`` is currently stored for ``session_id``."""
        _check_name("namespace", namespace)
        _check_name("key", key)
        namespaces = self._data.get(session_id)
        if namespaces is None:
            return False
        bucket = namespaces.get(namespace)
        return bucket is not None and key in bucket

    def get(self, session_id: str, namespace: str, key: str, default: Any = None) -> Any:
        """Return the value stored under ``(session_id, namespace, key)``, or ``default`` if absent."""
        _check_name("namespace", namespace)
        _check_name("key", key)
        namespaces = self._data.get(session_id)
        if namespaces is None:
            return default
        bucket = namespaces.get(namespace)
        if bucket is None:
            return default
        return bucket.get(key, default)

    def set(self, session_id: str, namespace: str, key: str, value: Any) -> None:
        """Store ``value`` under ``(session_id, namespace, key)``."""
        _check_name("namespace", namespace)
        _check_name("key", key)
        namespaces = self._data.setdefault(session_id, {})
        bucket = namespaces.setdefault(namespace, {})
        bucket[key] = value

    def delete(self, session_id: str, namespace: str, key: str) -> bool:
        """Remove ``(session_id, namespace, key)`` if present, returning whether an entry was deleted."""
        _check_name("namespace", namespace)
        _check_name("key", key)
        namespaces = self._data.get(session_id)
        if namespaces is None:
            return False
        bucket = namespaces.get(namespace)
        if bucket is None or key not in bucket:
            return False
        del bucket[key]
        if not bucket:
            del namespaces[namespace]
            if not namespaces:
                del self._data[session_id]
        return True

    def clear(self, session_id: str, *, namespace: str | None = None) -> None:
        """Remove all attributes for ``session_id``, or only those in ``namespace`` when specified."""
        if namespace is None:
            self._data.pop(session_id, None)
            return
        _check_name("namespace", namespace)
        namespaces = self._data.get(session_id)
        if namespaces is None:
            return
        namespaces.pop(namespace, None)
        if not namespaces:
            del self._data[session_id]

    def attrs(self, session_id: str, namespace: str) -> dict[str, Any]:
        """Return a shallow copy of all key-value pairs in ``namespace`` for ``session_id``."""
        _check_name("namespace", namespace)
        namespaces = self._data.get(session_id)
        if namespaces is None:
            return {}
        bucket = namespaces.get(namespace)
        return dict(bucket) if bucket is not None else {}

    def sessions_with(self, namespace: str, key: str) -> tuple[str, ...]:
        """Return session IDs that currently store ``(namespace, key)``."""
        _check_name("namespace", namespace)
        _check_name("key", key)
        return tuple(
            session_id
            for session_id, namespaces in self._data.items()
            if (bucket := namespaces.get(namespace)) is not None and key in bucket
        )

    def key_view(self, namespace: str, key: str) -> MutableMapping[str, Any]:
        """Return a live ``MutableMapping[session_id, value]`` view backed by ``(namespace, key)``."""
        _check_name("namespace", namespace)
        _check_name("key", key)
        return _BagKeyView(self, namespace, key)
