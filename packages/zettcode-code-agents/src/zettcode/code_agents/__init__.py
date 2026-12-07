"""Run persistent Codex and Claude Code SDK conversations as gateway agents.

The vendor owns the conversation; we keep only its ID, handle broker delivery, and expose session tools over MCP.
Explicit command templates still use the legacy CLI path, with no injected MCP tools.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import math
import os
import shlex
import signal
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any

from zettcode.broker.external import ExternalNotConnected, ExternalSession
from zettcode.broker.models import Incoming, Receipt, SendError
from zettcode.broker.protocol import KIND_EXTERNAL
from zettcode.code_agents import messaging, sdk
from zettcode.code_agents.config import (
    TIMEOUT,
    ConfigError,
    Settings,
    Tool,
    missing,
    problem,
    resolve,
    state_directory,
    work_directory,
)
from zettcode.gateway.agents import AgentError, BotProvider, BotSpec

#: The one place this plugin's version is written.
__version__ = "0.5.5"

logger = logging.getLogger(__name__)


def _timeout() -> float:
    """Return how long one turn may run without a setting, read from the environment and checked before use."""
    raw = os.environ.get("ZETTCODE_CODE_AGENTS_TIMEOUT", str(TIMEOUT))
    try:
        value = float(raw)
    except ValueError:
        raise RuntimeError(f"ZETTCODE_CODE_AGENTS_TIMEOUT must be a number of seconds, not {raw!r}") from None
    if not math.isfinite(value) or value <= 0:
        raise RuntimeError("ZETTCODE_CODE_AGENTS_TIMEOUT must be a positive number of seconds")
    return value


def _logo(name: str) -> str:
    """Return one of the package's brand marks as a data URL."""
    path = Path(__file__).with_name("logos") / name
    try:
        return "data:image/svg+xml;base64," + base64.b64encode(path.read_bytes()).decode()
    except OSError:
        return ""


@dataclass(frozen=True, slots=True)
class Command:
    """One tool's command line, new and resumed."""

    binary: str
    new_args: str
    resume_args: str

    def argv(
        self, prompt: str, session: str, cwd: Path, *, resume: bool = True, permission: tuple[str, ...] = ()
    ) -> list[str]:
        """Return the command to run. The word ``{permission}``, alone, becomes the arguments of the trust level.

        A template without that word is the person's own command line and is run exactly as written.
        """
        template = self.resume_args if resume and session and "{session}" in self.resume_args else self.new_args
        values = {"prompt": prompt, "session": session, "cwd": str(cwd)}
        argv = [self.binary]
        for part in shlex.split(template):
            if part == "{permission}":
                argv.extend(permission)
            else:
                argv.append(part.format(**values))
        return argv


@dataclass(frozen=True, slots=True)
class Launch:
    """What one turn runs with: the command, where, for how long, and the trust arguments for a new and a resumed turn."""

    command: Command
    cwd: Path
    timeout: float
    new_flags: tuple[str, ...]
    resume_flags: tuple[str, ...]


def _events(stdout: str) -> tuple[str, str]:
    """Return the last text and session id in a JSON or JSONL answer."""
    text = ""
    session = ""
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        for key in ("session_id", "thread_id"):
            value = event.get(key)
            if isinstance(value, str) and value:
                session = value
        for key in ("result", "text", "message", "content"):
            value = event.get(key)
            if isinstance(value, str) and value.strip():
                text = value
        item = event.get("item")
        if isinstance(item, dict) and isinstance(item.get("text"), str):
            text = item["text"]
    return text, session


class _Said(RuntimeError):
    """A failure whose text is already the whole sentence the person reads, not a detail to put after "failed:"."""


class CliAgent(ExternalSession):
    """A broker session that runs one vendor turn at a time and keeps the conversation ID."""

    def __init__(
        self,
        session_id: str,
        title: str,
        source: Tool | Command,
        *,
        overrides: sdk.Overrides = sdk.NO_OVERRIDES,
        spec: BotSpec | None = None,
    ) -> None:
        self._overrides = overrides
        self._spec = spec
        self._turns: set[asyncio.Task[None]] = set()
        self._limit = max(1, int(os.environ.get("ZETTCODE_CODE_AGENTS_QUEUE", "4")))
        super().__init__(session_id, title, kind=KIND_EXTERNAL, direct=True, on_message=self._start_turn)
        #: A tool's settings are read again for every turn; a bare command (a caller's own) is run as it is given.
        self.source = source
        self.state = state_directory() / f"{session_id}.json"
        self._lock = asyncio.Lock()
        self._process: asyncio.subprocess.Process | None = None

    def _start_turn(self, message: Incoming) -> Receipt:
        """Answer the broker now and run one turn on a task."""
        if self._spec is not None and message.group:
            gateway_id = self._spec.gateway_id
            if not gateway_id or message.sender.session_id != gateway_id:
                # The gateway and vendor peers all send via=external. Only the gateway may trigger a group turn.
                return Receipt(False, reason=f"{self.title} only takes group prompts from its gateway's chat")
        if message.images:
            # A headless CLI has nowhere to put a picture, and one dropped without a word would look like it was seen.
            return Receipt(False, reason=f"{self.title} cannot take pictures")
        if len(self._turns) >= self._limit:
            return Receipt(False, reason=f"{self.title} has {self._limit} turns waiting", busy=True)
        task = asyncio.ensure_future(self._turn(message))
        self._turns.add(task)
        task.add_done_callback(self._turns.discard)
        return Receipt(True, disposition="queued")

    async def _turn(self, message: Incoming) -> None:
        async with self._lock:
            await self.set_status("working")
            legacy = isinstance(self.source, Command)
            failed = False
            try:
                plan = self._plan()
                legacy = isinstance(plan, Launch)
                answer = await self._execute(message.text, plan, message)
            except _Said as error:
                failed = True
                answer = str(error)
            except Exception as error:  # noqa: BLE001 - the person gets the reason, the agent stays alive
                failed = True
                answer = f"{self.title} failed: {error}"
            finally:
                await self.set_status("idle")
            direct = message.direct and not message.group
            if failed:
                logger.warning("code_agent.turn_failed (%s): %s", self.session_id, answer)
            elif not legacy and not direct:
                # SDK peers and groups reply through MCP, not by broadcasting the final text.
                return
            try:
                if failed and not direct:
                    await self.reply(message, f"{self.title} could not process the message")
                elif message.group:
                    await self.send_group(message.group, answer, hops=message.hops)
                else:
                    await self.reply(message, answer)
            except (SendError, ExternalNotConnected) as error:
                logger.warning("code_agent.reply_failed: %s", error)

    def _plan(self) -> Launch | Settings:
        """Resolve once so a turn's execution and reply policy use the same settings."""
        source = self.source
        if isinstance(source, Command):
            return Launch(source, work_directory(), _timeout(), (), ())
        if self._spec is not None:
            settings = resolve(
                source,
                timeout=_timeout(),
                workspace=self._spec.workspace,
                permission_override=self._spec.permission,
            )
            if settings.use_cli:
                raise ConfigError("gateway-owned bots require the vendor SDK, not a custom command")
            return settings
        settings = resolve(source, timeout=_timeout())
        return self._launch(source, settings) if settings.use_cli else settings

    async def _run(self, prompt: str, *, incoming: Incoming | None = None) -> str:
        return await self._execute(prompt, self._plan(), incoming)

    async def _execute(self, prompt: str, plan: Launch | Settings, incoming: Incoming | None) -> str:
        state = self._conversation_state(incoming)
        if isinstance(plan, Launch):
            self._require_cli_defaults()
            return await self._run_cli(prompt, plan, state)
        if incoming is not None and (not incoming.direct or incoming.group):
            sender = incoming.sender.handle
            location = f" in #{incoming.group}" if incoming.group else ""
            prompt = f"{messaging.INSTRUCTIONS}\n\nIncoming message from @{sender}{location}:\n{prompt}"
        return await self._run_sdk(plan, prompt, state, hops=incoming.hops if incoming is not None else 0)

    def _require_cli_defaults(self) -> None:
        if self._overrides != sdk.NO_OVERRIDES:
            raise ConfigError("model and system prompt overrides require the vendor SDK, not a custom command")

    async def _run_sdk(self, settings: Settings, prompt: str, state: Path, *, hops: int) -> str:
        source = self.source
        assert isinstance(source, Tool)
        run = sdk.codex if source.name == "codex" else sdk.claude
        session = self._session(state)

        async def turn() -> tuple[str, str]:
            async with messaging.endpoint(self, hops=hops) as endpoint:
                try:
                    return await run(settings, prompt, session, endpoint, overrides=self._overrides)
                except (asyncio.TimeoutError, OSError, sdk.LocalRuntimeError):
                    raise
                except Exception as error:
                    if not session:
                        raise
                    # Neither vendor exposes a portable, specific missing-conversation error. Never clear or retry:
                    # a failure may arrive after the prompt has already run and had external effects.
                    raise RuntimeError(
                        f"turn using saved {source.name} conversation failed: {error}. "
                        "No turn was replayed and saved state was kept. "
                        f"If the conversation is gone, move {state.absolute()} aside before a new message to start "
                        "fresh in this chat; check for side effects before resending."
                    ) from error

        try:
            answer, session_id = await asyncio.wait_for(turn(), settings.timeout)
        except asyncio.TimeoutError:
            raise RuntimeError(f"the {self.title} turn did not finish in {settings.timeout:g} seconds") from None
        if session_id and session_id != session:
            self._save(state, session_id)
        return answer

    @staticmethod
    def _launch(source: Tool, settings: Settings) -> Launch:
        command = Command(settings.binary, settings.args, settings.resume_args)
        return Launch(
            command,
            settings.cwd,
            settings.timeout,
            source.flags[settings.permission],
            source.resume_flags[settings.permission],
        )

    def _not_found(self, binary: str) -> str:
        """Return the sentence for a program that is not there: the tool's own, or a bare command's."""
        source = self.source
        if isinstance(source, Tool):
            return missing(binary, source)
        return f"'{binary}' was not found on this gateway's PATH"

    async def _run_cli(self, prompt: str, launch: Launch, state: Path) -> str:
        command, timeout = launch.command, launch.timeout
        session = self._session(state)
        resumed = bool(session)
        if not session and "session-id" in command.new_args:
            session = str(uuid.uuid4())
        # The trust arguments follow the template that is used: a resume template without {session} is the new one.
        continuing = resumed and "{session}" in command.resume_args
        argv = command.argv(
            prompt,
            session,
            launch.cwd,
            resume=resumed,
            permission=launch.resume_flags if continuing else launch.new_flags,
        )
        options: dict[str, Any] = {}
        if os.name != "nt":
            options["start_new_session"] = True
        try:
            self._process = await asyncio.create_subprocess_exec(
                *argv,
                cwd=str(launch.cwd),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **options,
            )
        except (FileNotFoundError, PermissionError) as gone:
            # Which of the three it was decides the sentence: the folder, a program that is there but not runnable, or
            # a program that is not there (the settings now name one, or it was removed since the agent was started).
            if not launch.cwd.is_dir():
                raise _Said(f"{self.title} could not run: the folder {launch.cwd} does not exist any more") from gone
            if isinstance(gone, PermissionError):
                raise _Said(
                    f"{self.title} could not run: '{command.binary}' cannot be executed ({gone.strerror})"
                ) from gone
            raise _Said(self._not_found(command.binary)) from gone
        process = self._process
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
        except asyncio.TimeoutError:
            self._kill(process)
            await process.wait()
            raise RuntimeError(f"the {self.title} command did not finish in {timeout:g} seconds") from None
        finally:
            self._process = None
        output = stdout.decode(errors="replace")
        error = stderr.decode(errors="replace").strip()
        if process.returncode not in (None, 0):
            raise RuntimeError(error or f"exit code {process.returncode}")
        text, found = _events(output)
        if found:
            self._save(state, found)
        if text:
            return text
        if output.strip():
            return output.strip()
        raise RuntimeError(error or "the command said nothing")

    async def close(self) -> None:
        """Stop a running CLI process before closing the session."""
        process, self._process = self._process, None
        tasks, self._turns = list(self._turns), set()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if process is not None and process.returncode is None:
            self._kill(process)
            await process.wait()
        await super().close()

    @staticmethod
    def _kill(process: asyncio.subprocess.Process) -> None:
        """Kill the CLI and the children it forked, when the platform gives the process a session."""
        if os.name == "nt":
            process.kill()
            return
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            process.kill()

    def _conversation_state(self, incoming: Incoming | None) -> Path:
        if incoming is None or (incoming.direct and not incoming.group):
            # Keep the pre-existing conversation for the user's direct chat only.
            return self.state
        scope = "group" if incoming.group else "peer"
        key = incoming.group or incoming.sender.session_id
        digest = sha256(key.encode()).hexdigest()
        return self.state.with_suffix("") / f"{scope}-{digest}.json"

    @staticmethod
    def _session(state: Path) -> str:
        try:
            data = json.loads(state.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ""
        value = data.get("session") if isinstance(data, dict) else None
        return value if isinstance(value, str) else ""

    @staticmethod
    def _save(state: Path, session: str) -> None:
        state.parent.mkdir(parents=True, exist_ok=True)
        temporary = state.with_suffix(".tmp")
        temporary.write_text(json.dumps({"session": session}), encoding="utf-8")
        os.replace(temporary, state)


_CODEX_FULL = ("--dangerously-bypass-approvals-and-sandbox",)

#: Codex. ``exec`` takes ``--sandbox``; ``exec resume`` does not, and takes the same choice as a config override.
CODEX = Tool(
    name="codex",
    env="ZETTCODE_CODEX",
    binary="codex",
    args="exec --json --skip-git-repo-check {permission} {prompt}",
    resume_args="exec resume {session} --json {permission} {prompt}",
    flags={
        "full": _CODEX_FULL,
        "workspace": ("--sandbox", "workspace-write"),
        "read": ("--sandbox", "read-only"),
    },
    resume_flags={
        "full": _CODEX_FULL,
        "workspace": ("-c", 'sandbox_mode="workspace-write"'),
        "read": ("-c", 'sandbox_mode="read-only"'),
    },
)

_CLAUDE_FLAGS = {
    "full": ("--permission-mode", "bypassPermissions"),
    "workspace": ("--permission-mode", "acceptEdits"),
    "read": ("--permission-mode", "plan"),
}

#: Claude Code, which takes the same ``--permission-mode`` for a new conversation and a resumed one.
CLAUDE = Tool(
    name="claude",
    env="ZETTCODE_CLAUDE",
    binary="claude",
    args="{permission} -p {prompt} --output-format json --session-id {session}",
    resume_args="{permission} -p {prompt} --output-format json --resume {session}",
    flags=_CLAUDE_FLAGS,
    resume_flags=_CLAUDE_FLAGS,
)


class _VendorBotProvider(BotProvider):
    gateway_groups = True
    source: Tool

    def probe(self) -> str:
        return problem(self.source)

    async def _models(self, discover: Callable[[Settings], Awaitable[list[tuple[str, str]]]]) -> list[tuple[str, str]]:
        try:
            settings = resolve(self.source)
            if settings.use_cli:
                return []
            return await discover(settings)
        except sdk.LocalRuntimeError as error:
            raise AgentError(str(error)) from None  # Discovery uses this only for a missing executable.
        except Exception:
            # SDK and config errors can contain credentials or local paths.
            raise AgentError(
                f"Could not list {self.title} models. Check the runtime and login on the gateway."
            ) from None

    def create(self, session_id: str, title: str) -> ExternalSession:
        return CliAgent(session_id, title, self.source)

    def create_bot(self, session_id: str, title: str, spec: BotSpec) -> ExternalSession:
        try:
            agent = CliAgent(
                session_id, title, self.source, overrides=sdk.Overrides(spec.model, spec.system_prompt), spec=spec
            )
            settings = agent._plan()
            assert isinstance(settings, Settings)
            sdk._binary(settings)
        except (ValueError, RuntimeError, OSError) as error:
            raise AgentError(str(error)) from error
        return agent


class CodexAgent(_VendorBotProvider):
    source = CODEX
    name = CODEX.name
    title = "Codex"
    description = "OpenAI Codex, in the same session every time"
    avatar = _logo("codex.svg")

    async def models(self) -> list[tuple[str, str]]:
        return await self._models(sdk.codex_models)


class ClaudeCodeAgent(_VendorBotProvider):
    source = CLAUDE
    name = CLAUDE.name
    title = "Claude Code"
    description = "Anthropic Claude Code, in the same session every time"
    avatar = _logo("claude.svg")

    async def models(self) -> list[tuple[str, str]]:
        return await self._models(sdk.claude_models)


__all__ = [
    "CLAUDE",
    "CODEX",
    "ClaudeCodeAgent",
    "CliAgent",
    "CodexAgent",
    "Command",
    "ConfigError",
    "Launch",
    "state_directory",
    "work_directory",
]
