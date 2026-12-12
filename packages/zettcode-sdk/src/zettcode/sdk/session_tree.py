"""Read-only session lineage. Broker message edges are deliberately not a source of parents."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import UUID

from zettcode.broker.protocol import MAX_WORKSPACE, SESSION_ID, PeerInfo
from zettcode.broker.text import clean_text
from zettcode.daemon.state import Registry
from zettcode.engine.storage.layout import read_workspace_owner, workspace_folders
from zettcode.engine.storage.metadata import indexed_sessions
from zettcode.paths import DEFAULT_STORE

from .external_history import ExternalHistory
from .live_roster import RosterUnavailable, live_roster


@dataclass(frozen=True, slots=True, kw_only=True)
class TreeSession:
    """One source's observation, or the merged session shown in the tree."""

    session_id: str
    title: str | None = None
    name: str | None = None
    workspace: str | None = None
    harness: str | None = None
    kind: str | None = None
    status: str | None = None
    active: bool = False
    parent_session_id: str | None = None
    daemon_parent_session_id: str | None = None
    # Roster workspaces are sanitized display strings rather than exact paths.
    workspace_is_display: bool = False


@dataclass(frozen=True, slots=True)
class TreeRow:
    session: TreeSession
    depth: int
    tree_parent_id: str | None
    has_children: bool
    current: bool
    # Missing is a synthetic node, never a claim that the parent was found locally.
    issue: str | None


@dataclass(frozen=True, slots=True)
class SessionTree:
    """A snapshot in preorder, safe to traverse and serialize at arbitrary depth."""

    active: tuple[TreeRow, ...]
    all: tuple[TreeRow, ...]
    broker_error: str | None = None

    def rows(self, *, include_history: bool = False, collapsed: Collection[str] = ()) -> Iterator[TreeRow]:
        """Walk the chosen view, leaving out descendants of collapsed nodes."""
        hidden_below: int | None = None
        for row in self.all if include_history else self.active:
            if hidden_below is not None and row.depth > hidden_below:
                continue
            hidden_below = row.depth if row.session.session_id in collapsed else None
            yield row


def _uuid(value: str) -> bool:
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def _workspaces_conflict(left: TreeSession, right: TreeSession) -> bool:
    if not left.workspace or not right.workspace:
        return False
    if left.workspace_is_display == right.workspace_is_display:
        return left.workspace != right.workspace
    if left.workspace_is_display:
        return left.workspace != clean_text(right.workspace)[:MAX_WORKSPACE]
    return clean_text(left.workspace)[:MAX_WORKSPACE] != right.workspace


def project_tree(
    sessions: Iterable[TreeSession], *, current_id: str | None = None, broker_error: str | None = None
) -> SessionTree:
    """Merge observations (best display source first), accepting only exact, non-conflicting parent IDs.

    A daemon attachment takes precedence over the conversation parent, which can describe a fork instead.
    Conversation lineage uses UUIDs; explicit attachments also accept the broker's exact legacy IDs.
    """
    found: dict[str, TreeSession] = {}
    claims: dict[str, set[str]] = {}
    attachments: dict[str, set[str]] = {}
    issues: dict[str, str] = {}
    for session in sessions:
        sid = session.session_id
        if not SESSION_ID.fullmatch(sid):
            continue
        previous = found.get(sid)
        if previous is not None and _workspaces_conflict(previous, session):
            issues[sid] = "conflicting workspaces"
            if session.active and not previous.active:
                found[sid] = session
            continue
        if session.parent_session_id is not None:
            claims.setdefault(sid, set()).add(session.parent_session_id)
        if session.daemon_parent_session_id is not None:
            attachments.setdefault(sid, set()).add(session.daemon_parent_session_id)
        if previous is None:
            found[sid] = session
        else:
            workspace = previous if previous.workspace else session
            if workspace.workspace_is_display and session.workspace and not session.workspace_is_display:
                workspace = session
            found[sid] = replace(
                previous,
                title=previous.title or session.title,
                name=previous.name or session.name,
                workspace=workspace.workspace,
                workspace_is_display=workspace.workspace_is_display,
                harness=previous.harness or session.harness,
                kind="daemon" if "daemon" in (previous.kind, session.kind) else previous.kind or session.kind,
                status=(previous.status or session.status)
                if previous.active == session.active
                else (previous.status if previous.active else session.status),
                active=previous.active or session.active,
            )

    parents: dict[str, str] = {}
    for sid in claims.keys() | attachments.keys() | issues.keys():
        choices = attachments.get(sid) or claims.get(sid, set())
        if sid in issues or len(choices) != 1:
            found[sid] = replace(found[sid], parent_session_id=None, daemon_parent_session_id=None)
            issues.setdefault(sid, "conflicting parents")
            continue
        parent = next(iter(choices))
        attached = sid in attachments
        found[sid] = replace(
            found[sid], parent_session_id=parent, daemon_parent_session_id=parent if attached else None
        )
        if not (SESSION_ID.fullmatch(parent) if attached else _uuid(parent) and _uuid(sid)):
            issues[sid] = "invalid parent link"
            continue
        if issues.get(parent) == "conflicting workspaces":
            issues[sid] = "ambiguous parent workspace"
            continue
        parents[sid] = parent
        if parent not in found:
            found[parent] = TreeSession(session_id=parent)
            issues[parent] = "unknown parent"

    # Each vertex has at most one parent. Visit every chain once, detaching one known edge per cycle.
    done: set[str] = set()
    for sid in found:
        path: dict[str, None] = {}
        node = sid
        while node in parents and node not in done and node not in path:
            path[node] = None
            node = parents[node]
        if node in path:
            detached = node
            member = parents[node]
            while member != node:
                detached = min(detached, member)
                member = parents[member]
            del parents[detached]
            issues[detached] = "parent cycle"
        done.update(path)

    active: set[str] = set()
    for session in found.values():
        if session.active:
            node = session.session_id
            while node not in active:
                active.add(node)
                if node not in parents:
                    break
                node = parents[node]

    def flatten(visible: Collection[str]) -> tuple[TreeRow, ...]:
        children: dict[str | None, list[str]] = {}
        for sid in sorted(visible):
            children.setdefault(parents.get(sid), []).append(sid)
        pending = [(sid, 0) for sid in reversed(children.get(None, ()))]
        rows = []
        while pending:
            sid, depth = pending.pop()
            nested = children.get(sid, ())
            rows.append(TreeRow(found[sid], depth, parents.get(sid), bool(nested), sid == current_id, issues.get(sid)))
            pending.extend((child, depth + 1) for child in reversed(nested))
        return tuple(rows)

    return SessionTree(flatten(active), flatten(found.keys()), broker_error)


def _peers(roster: Iterable[PeerInfo]) -> Iterator[TreeSession]:
    for peer in roster:
        yield TreeSession(
            session_id=peer.session_id,
            title=peer.title,
            name=peer.handle,
            workspace=peer.workspace,
            workspace_is_display=True,
            harness=peer.harness,
            kind=peer.kind,
            status=peer.status,
            active=True,
        )


def _daemons(registry: Registry) -> Iterator[TreeSession]:
    for record in registry.all():
        state = record.state
        if state is not None and state.session_id != record.folder.name:
            continue
        yield TreeSession(
            session_id=record.session_id,
            title=state.title if state else None,
            name=state.name if state else None,
            workspace=state.workspace if state else read_workspace_owner(record.folder.parent),
            harness=state.harness if state else None,
            kind="daemon",
            status=record.status,
            active=record.alive,
            daemon_parent_session_id=state.parent_session_id if state else None,
        )


def _history(store: Path, registry: Registry) -> Iterator[TreeSession]:
    for workspace, sid, title, parent, attachment in indexed_sessions(store):
        yield TreeSession(
            session_id=sid,
            title=title,
            workspace=workspace,
            parent_session_id=parent,
            daemon_parent_session_id=attachment,
            kind="daemon" if attachment is not None else None,
        )
    for folder in workspace_folders(registry.root / "external-history"):
        workspace = read_workspace_owner(folder)
        for directory in workspace_folders(folder):
            sid = directory.name
            if not _uuid(sid):
                continue
            summary = ExternalHistory(directory / "events.jsonl").summary(sid)
            if summary is not None:
                yield TreeSession(
                    session_id=sid,
                    workspace=workspace,
                    harness=summary.harness,
                    kind=None if summary.foreground else "daemon",
                    daemon_parent_session_id=summary.parent_session_id,
                )


def read_session_tree(
    *,
    store: Path = DEFAULT_STORE,
    registry: Registry | None = None,
    current_id: str | None = None,
    local: TreeSession | None = None,
) -> SessionTree:
    """Read the current broker and all locally indexed workspaces without joining the broker or writing to disk."""
    registry = registry if registry is not None else Registry()
    broker_error = None
    try:
        roster = live_roster()
    except RosterUnavailable as error:
        roster = ()
        broker_error = str(error)
    return project_tree(
        (*_peers(roster), *_daemons(registry), *(() if local is None else (local,)), *_history(store, registry)),
        current_id=current_id,
        broker_error=broker_error,
    )
