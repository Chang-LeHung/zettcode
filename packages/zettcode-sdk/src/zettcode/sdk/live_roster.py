"""Read an already running broker's authenticated roster without registering a session."""

from __future__ import annotations

import httpx

from zettcode.broker.files import broker_dir, read_note
from zettcode.broker.protocol import PROTOCOL_VERSION, PeerInfo, roster_from_wire


class RosterUnavailable(RuntimeError):
    """No trustworthy roster could be obtained from the configured broker."""


def live_roster() -> tuple[PeerInfo, ...]:
    """Read all workspaces on the configured broker, or explain why it could not be read."""
    try:
        note = read_note(broker_dir())
    except RecursionError as error:
        raise RosterUnavailable("The session broker has an invalid note") from error
    if note is None:
        raise RosterUnavailable("no session broker is running")
    if note.version != PROTOCOL_VERSION:
        advice = (
            "run `zettcode broker restart` when safe"
            if note.version < PROTOCOL_VERSION
            else "update this ZettCode client"
        )
        raise RosterUnavailable(f"Broker protocol {note.version} ≠ client {PROTOCOL_VERSION}; {advice}")
    try:
        response = httpx.get(
            f"http://127.0.0.1:{note.port}/sessions",
            headers={"Authorization": f"Bearer {note.token}"},
            timeout=2.0,
            trust_env=False,
        )
    except (httpx.HTTPError, ValueError) as error:
        raise RosterUnavailable("The session broker could not be reached") from error
    if response.status_code != 200:
        raise RosterUnavailable(f"The session broker could not list live sessions (HTTP {response.status_code})")
    try:
        body = response.json()
    except (ValueError, RecursionError) as error:
        raise RosterUnavailable("The session broker returned an invalid roster") from error
    if not isinstance(body, dict) or not isinstance(body.get("sessions"), list):
        raise RosterUnavailable("The session broker returned an invalid roster")
    return roster_from_wire(body["sessions"])
