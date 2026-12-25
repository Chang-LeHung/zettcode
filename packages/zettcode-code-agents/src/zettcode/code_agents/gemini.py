"""A text-only broker bot backed by the Gemini Developer API, without a local runtime."""

from __future__ import annotations

import asyncio
import base64
import logging
import math
import os
import re
from collections import OrderedDict, deque
from dataclasses import dataclass
from pathlib import Path

import google.genai as genai
from google.genai import errors, types

from zettcode.broker.external import ExternalNotConnected, ExternalSession
from zettcode.broker.models import Incoming, Receipt, SendError
from zettcode.broker.protocol import MAX_TEXT
from zettcode.gateway.agents import AgentError, BotProvider, BotSpec

DEFAULT_MODEL = "gemini-3.5-flash-lite"
_TEXT_MODEL = re.compile(r"^gemini-(\d+)(?=[.-])")
_TEXT_ALIASES = {"gemini-pro-latest", "gemini-flash-latest", "gemini-flash-lite-latest"}
_RETIRED_TEXT_MODELS = {
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    "gemini-2.5-pro",
    "gemini-3.5-flash",
    "gemini-3.7-flash",
    "gemini-4-argon",
}
# generateContent also serves specialized models that cannot answer plain text chat.
_NON_CHAT = re.compile(r"(?:^|-)(?:image|tts|live|transcribe|audio|video|customtools|computer-use)(?:-|$)")
_HISTORY_CHATS = 16
_HISTORY_TURNS = 8
_HISTORY_TEXT = 4096
_MISSING_KEY = "Set GEMINI_API_KEY or GOOGLE_API_KEY in the gateway server's environment to use Gemini."
_TIMEOUT = 900.0

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Overrides:
    """Bot-local Gemini settings; None leaves that option to the default."""

    model: str | None = None
    system_prompt: str | None = None

    def __post_init__(self) -> None:
        for key, value in (("model", self.model), ("system_prompt", self.system_prompt)):
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ValueError(f"{key} must be a non-empty string or None")


def _timeout() -> float:
    """Return how long one turn may run, read from the environment and checked before use."""
    raw = os.environ.get("ZETTCODE_CODE_AGENTS_TIMEOUT", str(_TIMEOUT))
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


def _api_key() -> str:
    # Match the SDK's precedence while treating blank values as unset.
    return os.environ.get("GOOGLE_API_KEY", "").strip() or os.environ.get("GEMINI_API_KEY", "").strip()


class GeminiProvider(BotProvider):
    name = "gemini"
    title = "Gemini"
    description = "Google Gemini text chat, without workspace or tool access"
    avatar = _logo("gemini.svg")
    gateway_groups = True

    def probe(self) -> str:
        return "" if _api_key() else _MISSING_KEY

    async def models(self) -> list[tuple[str, str]]:
        key = _api_key()
        if not key:
            raise AgentError(_MISSING_KEY)
        catalog: dict[str, tuple[int, str]] = {}
        try:
            with genai.Client(api_key=key, vertexai=False) as client:
                async with client.aio as aio:
                    async for model in await aio.models.list():
                        if "generateContent" not in (model.supported_actions or ()):
                            continue
                        model_id = (model.name or "").removeprefix("models/")
                        match = _TEXT_MODEL.match(model_id)
                        if (not match and model_id not in _TEXT_ALIASES) or _NON_CHAT.search(model_id):
                            continue
                        # Google can retire an ID while keeping it in the catalog for compatibility routing.
                        if model_id in _RETIRED_TEXT_MODELS or "deprecated" in (model.description or "").casefold():
                            continue
                        catalog[model_id] = (int(match[1]) if match else 0, model.display_name or model_id)
        except Exception:
            # The SDK may include API credentials or request details in its errors.
            raise AgentError("Could not list Gemini models.") from None

        return [
            (model_id, label)
            for model_id, (_, label) in sorted(catalog.items(), key=lambda item: (-item[1][0], item[0]))
        ]

    def create(self, session_id: str, title: str) -> ExternalSession:
        return self._create(session_id, title)

    def create_bot(self, session_id: str, title: str, spec: BotSpec) -> ExternalSession:
        return self._create(session_id, title, spec)

    def _create(self, session_id: str, title: str, spec: BotSpec | None = None) -> GeminiSession:
        if reason := self.probe():
            raise AgentError(reason)
        try:
            return GeminiSession(session_id, title, spec)
        except (ValueError, RuntimeError) as error:
            raise AgentError(str(error)) from None


class GeminiSession(ExternalSession):
    """Serialize turns and remember a small, separate text history for each active chat."""

    def __init__(self, session_id: str, title: str, spec: BotSpec | None) -> None:
        overrides = Overrides(spec.model, spec.system_prompt) if spec is not None else Overrides()
        self._gateway_id = spec.gateway_id if spec is not None else ""
        self._model = overrides.model or DEFAULT_MODEL
        self._system_prompt = overrides.system_prompt
        self._timeout = _timeout()
        self._limit = max(1, int(os.environ.get("ZETTCODE_CODE_AGENTS_QUEUE", "4")))
        self._turns: set[asyncio.Task[None]] = set()
        self._lock = asyncio.Lock()
        self._stopping = False
        self._history: OrderedDict[tuple[str, str, float], deque[tuple[str, str]]] = OrderedDict()
        super().__init__(session_id, title, direct=True, on_message=self._start_turn)

    def _start_turn(self, message: Incoming) -> Receipt:
        gateway = bool(self._gateway_id) and message.sender.session_id == self._gateway_id
        if message.group:
            if not gateway:
                return Receipt(False, reason=f"{self.title} only takes group prompts from its gateway's chat")
        elif not message.direct or (self._gateway_id and not gateway):
            # Only answer private chat prompts, never ordinary bot-to-bot messages.
            return Receipt(False, reason=f"{self.title} only takes direct chat prompts")
        if message.images:
            return Receipt(False, reason=f"{self.title} only takes text")
        if self._stopping:
            return Receipt(False, reason=f"{self.title} is stopping")
        if len(self._turns) >= self._limit:
            return Receipt(False, reason=f"{self.title} has {self._limit} turns waiting", busy=True)
        task = asyncio.create_task(self._turn(message))
        self._turns.add(task)
        task.add_done_callback(self._turns.discard)
        return Receipt(True, disposition="queued")

    async def _turn(self, message: Incoming) -> None:
        async with self._lock:
            await self.set_status("working")
            try:
                answer = await self._answer(message)
            finally:
                await self.set_status("idle")
            try:
                if message.group:
                    # Only a gateway-authored group prompt gets here; peer replies cannot start another turn.
                    await self.send_group(message.group, answer, hops=message.hops)
                else:
                    await self.reply(message, answer)
            except (ExternalNotConnected, SendError):
                logger.warning("gemini.reply_failed (%s)", self.session_id)

    def _chat(self, message: Incoming) -> tuple[str, str, float] | None:
        if not message.group:
            return ("private", message.sender.session_id, 0)
        # A group deleted and recreated under the same name must not inherit the old group's conversation.
        return next(
            (("group", group.name, group.created) for group in self.groups if group.name == message.group), None
        )

    async def _answer(self, message: Incoming) -> str:
        key = _api_key()
        if not key:
            return _MISSING_KEY
        chat = self._chat(message)
        history = self._history.get(chat) if chat is not None else None
        try:
            answer = await asyncio.wait_for(self._generate(key, message.text, history), self._timeout)
        except asyncio.TimeoutError:
            return "The Gemini request timed out. Try again."
        except errors.APIError as error:
            if error.code in (401, 403):
                return "Gemini denied the request. Check the gateway's API key and its access to the model."
            if error.code == 404:
                return "This Gemini model is unavailable to the gateway. Create a new bot with another model."
            if error.code == 429:
                return "Gemini's rate or quota limit was reached. Try again later."
            if error.code >= 500:
                return "Gemini is temporarily unavailable. Try again later."
            return "The Gemini request failed. Check the gateway's API key and the bot's model setting."
        except Exception:  # noqa: BLE001 - SDK/transport errors can contain credentials or request data
            return "The Gemini request failed. Check the gateway's network connection and try again."
        if not answer:
            return "Gemini returned no text."
        limit = min(MAX_TEXT, self.limits.max_text)
        if len(answer) > limit:
            answer = answer[: limit - 1] + "…"
        if chat is not None:
            if history is None:
                history = self._history[chat] = deque(maxlen=_HISTORY_TURNS)
            history.append((message.text[:_HISTORY_TEXT], answer[:_HISTORY_TEXT]))
            self._history.move_to_end(chat)
            if len(self._history) > _HISTORY_CHATS:
                self._history.popitem(last=False)
        return answer

    async def _generate(self, key: str, text: str, history: deque[tuple[str, str]] | None) -> str:
        contents: list[types.ContentUnion] = []
        for prompt, answer in history or ():
            contents.extend((_content("user", prompt), _content("model", answer)))
        contents.append(_content("user", text))
        config = types.GenerateContentConfig(
            system_instruction=self._system_prompt,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            max_output_tokens=4096,
        )
        with genai.Client(api_key=key, vertexai=False) as client:
            async with client.aio as aio:
                result = await aio.models.generate_content(model=self._model, contents=contents, config=config)
        return (result.text or "").strip()

    async def close(self) -> None:
        self._stopping = True
        tasks = list(self._turns)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._history.clear()
        await super().close()


def _content(role: str, text: str) -> types.Content:
    return types.Content(role=role, parts=[types.Part(text=text)])
