"""OpenAI's API through its Responses endpoint (POST BASE/responses).

Why not chat completions: OpenAI's current models call tools there only in part
(read 2026-11-19 on developers.openai.com: gpt-6.1-terra only through Responses,
gpt-6-luna only at reasoning effort "none"). A Pirate is a tool loop, so this
folder speaks Responses and translates; the conversation stays in the chat shape
common/ keeps (common/providers.py).

Requests set `store` to false. Background mode still stores responses
temporarily for polling. The model's encrypted reasoning items stay in the
provider's memory between turns, and the assistant message names them by a
short reference (OPENAI_REF), so the transcript holds the reference, never the
items. A reference that is no longer known (a restart, or more than MAX_KEPT
turns later) only loses that continuity; the request is still complete.

Ordinary requests use common/chat.py's budget, retries and idle time with this
folder's own attempt. Background requests have a separate budget per HTTP call, including poll retries.
"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections import OrderedDict
from typing import Any
from urllib.parse import quote

import httpx

from ..common import chat
from ..common.limits import (DEFAULT_PROVIDER_IDLE_SECONDS, DEFAULT_PROVIDER_TIMEOUT_SECONDS, positive_integer,
                             positive_seconds)
from ..common.providers import (OPENAI_COMPLETION_WINDOWS, ProviderCancelled, ProviderFailure, RemoteObserver, Turn,
                                valid_request_id)
from ..common.streaming import MAX_STREAM_CHUNKS
from ..common.tools import TOOLS

log = logging.getLogger(__name__)

NAME = "openai"
BASE = "https://api.openai.com/v1"
DEFAULT_MAX_OUTPUT_TOKENS = 8192
OPENAI_REF = "openai_reasoning"  # the assistant message's key naming its reasoning items
MAX_KEPT = 1024  # assistant turns whose reasoning items are kept, per flavour
# The API's full sets; not every model takes every value, and the API says which.
REASONING_EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh", "max"}
VERBOSITIES = {"low", "medium", "high"}
SERVICE_TIERS = {"auto", "default", "flex", "priority"}
DEFAULT_BACKGROUND_POLL_SECONDS = 30.0
SETTINGS = {"max_output_tokens", "reasoning_effort", "verbosity", "service_tier", "stream",
            "completion_window", "background_poll_seconds"}
TERMINAL = {"response.completed", "response.incomplete", "response.failed"}


def settings(raw: object, flavour: str) -> dict[str, Any]:
    """A flavour's "openai" block, checked."""
    raw = {} if raw is None else raw
    if not isinstance(raw, dict) or set(raw) - SETTINGS:
        raise ValueError(f"profile {flavour}: the openai block takes {sorted(SETTINGS)}")
    prefix = f"profile {flavour}: openai."
    result: dict[str, Any] = {"max_output_tokens": positive_integer(
        raw.get("max_output_tokens", DEFAULT_MAX_OUTPUT_TOKENS), prefix + "max_output_tokens")}
    if raw.get("stream") is not None:
        if type(raw["stream"]) is not bool:
            raise ValueError(prefix + "stream must be true or false")
        result["stream"] = raw["stream"]
    for key, allowed in (("reasoning_effort", REASONING_EFFORTS), ("verbosity", VERBOSITIES),
                         ("service_tier", SERVICE_TIERS)):
        value = raw.get(key)
        if value is not None:
            if not isinstance(value, str) or value not in allowed:
                raise ValueError(f"{prefix}{key} must be one of {sorted(allowed)}")
            result[key] = value
    if "background_poll_seconds" in raw:
        seconds = positive_seconds(raw["background_poll_seconds"], prefix + "background_poll_seconds")
        if seconds < 5:
            raise ValueError(prefix + "background_poll_seconds must be at least 5")
        result["background_poll_seconds"] = seconds
    if "completion_window" in raw:
        if raw["completion_window"] not in OPENAI_COMPLETION_WINDOWS:
            raise ValueError(prefix + "completion_window must be 2h or 8h")
        if result.get("stream") is True:
            raise ValueError(prefix + "stream must be false or unset with completion_window")
        if result.get("service_tier", "default") != "default":
            raise ValueError(prefix + "service_tier must be default or unset with completion_window")
        result["completion_window"] = raw["completion_window"]
        result.setdefault("background_poll_seconds", DEFAULT_BACKGROUND_POLL_SECONDS)
    return result


def validate_endpoint(value: object) -> str:
    """OpenAI's API by default; an operator may name another base (a gateway)."""
    if value is None:
        return BASE
    if not isinstance(value, str) or not value or any(c.isspace() or ord(c) < 32 for c in value):
        raise ValueError("provider_endpoint must be an HTTP(S) base URL")
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL as error:
        raise ValueError("invalid provider_endpoint") from error
    if url.scheme not in ("http", "https") or not url.host or url.userinfo or url.query or url.fragment:
        raise ValueError("provider_endpoint needs HTTP(S), a host, no credentials, query or fragment")
    return str(url).rstrip("/")


def client(key: str, timeout: float, *, endpoint: object = None,
           transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    return chat.client(validate_endpoint(endpoint), key, timeout, transport=transport)


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _object(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _usage(response: dict[str, Any], *, missing: int | None = 0) -> dict[str, Any]:
    raw = _object(response.get("usage"))

    def count(value: object, default: int | None = missing) -> int | None:
        return value if type(value) is int and value >= 0 else default

    in_details = _object(raw.get("input_tokens_details"))
    out_details = _object(raw.get("output_tokens_details"))
    return {"prompt_tokens": count(raw.get("input_tokens")),
            "completion_tokens": count(raw.get("output_tokens")),
            "prompt_tokens_details": {"cached_tokens": count(in_details.get("cached_tokens"))},
            "completion_tokens_details": {"reasoning_tokens": count(out_details.get("reasoning_tokens"), None)}}


def _failed(error: object) -> ProviderFailure:
    """A failed response or an error event as our failure reasons."""
    fields = _object(error)
    code, words = _text(fields.get("code")), _text(fields.get("message"))
    reason = ("rate_limited" if "rate_limit" in code or code == "insufficient_quota"
              else "unauthorized" if code in ("invalid_api_key", "unauthorized")
              else "unavailable" if code in ("server_error", "service_unavailable", "overloaded") or "timeout" in code
              else "rejected")
    return ProviderFailure(reason, (code or "error") + (f": {words[:500]}" if words else ""))


def _response_object(response: httpx.Response) -> dict[str, Any]:
    try:
        value = response.json()
    except ValueError as error:
        raise ProviderFailure("invalid_response", f"not JSON: {error}") from error
    if not isinstance(value, dict):
        raise ProviderFailure("invalid_response", "expected a response object")
    return value


async def attempt(client: httpx.AsyncClient, body: dict[str, Any], remaining: float, idle: float,
                  text: Any = None) -> dict[str, Any]:
    """One request to BASE/responses; the response object. Streamed: no event for
    `idle` seconds fails it. The final object comes from the terminal event; output
    items announced as done fill it in if the terminal event carries none."""
    streamed = body.get("stream") is True
    gap = min(idle, remaining) if streamed else remaining
    request = client.build_request("POST", "responses", json=body,
                                   headers={"Accept": "text/event-stream" if streamed else "application/json"},
                                   timeout=httpx.Timeout(remaining, connect=min(5.0, remaining)))
    try:
        response = await asyncio.wait_for(client.send(request, stream=True), gap)
    except asyncio.TimeoutError:
        if not streamed:
            raise
        raise ProviderFailure("timed_out", f"no answer for {gap:g} s (provider_idle_timeout_seconds)") from None
    try:
        if response.status_code >= 400:
            await response.aread()
            response.raise_for_status()
        if not streamed or not response.headers.get("content-type", "").startswith("text/event-stream"):
            await response.aread()
            return _response_object(response)
        final: dict[str, Any] | None = None
        done: list[dict[str, Any]] = []
        events = 0
        async for data in chat.sse_data(response, gap):
            if data == "[DONE]":
                break
            events += 1
            if events > MAX_STREAM_CHUNKS:
                raise ProviderFailure("invalid_response", "stream exceeds event limit")
            try:
                event = json.loads(data)
            except ValueError as error:
                raise ProviderFailure("invalid_response", f"stream: {error}") from error
            if not isinstance(event, dict):
                raise ProviderFailure("invalid_response", "stream event is not an object")
            kind = event.get("type")
            if kind == "error":
                raise _failed(event.get("error") if isinstance(event.get("error"), dict) else event)
            if kind == "response.output_item.done" and isinstance(event.get("item"), dict):
                done.append(event["item"])
            elif kind in TERMINAL:
                if not isinstance(event.get("response"), dict):
                    raise ProviderFailure("invalid_response", f"{kind} without a response")
                final = event["response"]
                break
        if final is None:
            raise ProviderFailure("invalid_response", "stream ended without a final response")
        if not final.get("output") and done:
            final = {**final, "output": done}
        return final
    finally:
        await response.aclose()


def _content(value: Any) -> Any:
    """A chat message's content as Responses input content."""
    if isinstance(value, str) or value is None:
        return value or ""
    if not isinstance(value, list):
        raise ValueError("unsupported message content")
    parts = []
    for part in value:
        if not isinstance(part, dict):
            raise ValueError("unsupported content part")
        if part.get("type") == "text":
            parts.append({"type": "input_text", "text": part.get("text", "")})
        elif part.get("type") == "image_url":
            url = part.get("image_url")
            url = url.get("url") if isinstance(url, dict) else url
            if not isinstance(url, str):
                raise ValueError("image part without a URL")
            parts.append({"type": "input_image", "image_url": url, "detail": "auto"})
        else:
            raise ValueError(f"unsupported content part {part.get('type')!r}")
    return parts


def _replayable(item: dict[str, Any]) -> dict[str, Any] | None:
    """An output item as input for the next turn, without OpenAI's item IDs (nothing is
    stored there, so an ID would name nothing) and without output-only fields."""
    kind = item.get("type")
    if kind == "reasoning":
        if not isinstance(item.get("encrypted_content"), str):
            return None  # without it the item cannot be replayed statelessly
        return {"type": "reasoning", "summary": item.get("summary") or [],
                "encrypted_content": item["encrypted_content"]}
    if kind == "message":
        parts = []
        for part in item.get("content") or []:
            if isinstance(part, dict) and part.get("type") == "output_text":
                parts.append({"type": "output_text", "text": part.get("text", "")})
            elif isinstance(part, dict) and part.get("type") == "refusal":
                parts.append({"type": "refusal", "refusal": part.get("refusal", "")})
        return {"type": "message", "role": "assistant", "content": parts} if parts else None
    if kind == "function_call":
        return {"type": "function_call", "call_id": item.get("call_id"), "name": item.get("name"),
                "arguments": item.get("arguments", "")}
    return None


class OpenAIProvider:
    """One flavour's model and settings over the Pirate's shared client."""

    settings = staticmethod(settings)

    def __init__(self, model: str, client: httpx.AsyncClient,
                 request_timeout: float = DEFAULT_PROVIDER_TIMEOUT_SECONDS,
                 allowed_tools: frozenset[str] = chat.ALL_TOOLS,
                 options: dict[str, Any] | None = None, idle_timeout: float = DEFAULT_PROVIDER_IDLE_SECONDS):
        self.model, self.client = model, client
        self.request_timeout = positive_seconds(request_timeout, "provider_request_timeout_seconds")
        self.idle_timeout = min(positive_seconds(idle_timeout, "provider_idle_timeout_seconds"),
                                self.request_timeout)
        self.allowed_tools = allowed_tools
        self.options = settings(options, model)
        self.kept: OrderedDict[str, list[dict[str, Any]]] = OrderedDict()  # reference -> replayable items

    def tools(self) -> list[dict[str, Any]]:
        return [{"type": "function", "name": tool["name"], "description": tool.get("description", ""),
                 "parameters": tool["parameters"], "strict": False}
                for tool in TOOLS if tool["name"] in self.allowed_tools]

    def translate(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The chat-shaped conversation as ordered Responses input items."""
        items: list[dict[str, Any]] = []
        for message in messages:
            role = message.get("role")
            if role == "system":
                # Keep opening instructions in the cacheable input prefix.
                items.append({"role": "developer", "content": _content(message.get("content"))})
            elif role == "user":
                items.append({"role": "user", "content": _content(message.get("content"))})
            elif role == "assistant":
                kept = self.kept.get(message.get(OPENAI_REF) or "")
                if kept is not None:
                    self.kept.move_to_end(message[OPENAI_REF])
                    items.extend(kept)  # the turn's own items, in OpenAI's order
                    continue
                if message.get("content"):
                    items.append({"role": "assistant", "content": message["content"]})
                for call in message.get("tool_calls") or []:
                    function = call.get("function") or {}
                    arguments = function.get("arguments", "")
                    items.append({"type": "function_call", "call_id": call.get("id"), "name": function.get("name"),
                                  "arguments": arguments if isinstance(arguments, str) else json.dumps(arguments)})
            elif role == "tool":
                output = message.get("content")
                items.append({"type": "function_call_output", "call_id": message.get("tool_call_id"),
                              "output": output if isinstance(output, str) else json.dumps(output)})
            else:
                raise ValueError(f"unsupported message role {role!r}")
        return items

    def body(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        try:
            items = self.translate(messages)
        except ValueError as error:
            raise ProviderFailure("rejected", f"conversation cannot be sent: {error}") from error
        body: dict[str, Any] = {"model": self.model, "input": items, "store": False,
                                "include": ["reasoning.encrypted_content"],
                                "max_output_tokens": self.options["max_output_tokens"],
                                "stream": self.options.get("stream", True)}
        selected = self.tools()
        if selected:
            body.update(tools=selected, tool_choice="auto", parallel_tool_calls=True)
        if "reasoning_effort" in self.options:
            body["reasoning"] = {"effort": self.options["reasoning_effort"]}
        if "verbosity" in self.options:
            body["text"] = {"verbosity": self.options["verbosity"]}
        if "service_tier" in self.options:
            body["service_tier"] = self.options["service_tier"]
        if "completion_window" in self.options:
            body.update(background=True, stream=False, service_tier="default",
                        background_options={"completion_window": self.options["completion_window"]})
        # Key the prompt cache by the system message alone, as for Mistral (common/chat.py).
        body["prompt_cache_key"] = chat.cache_key(messages)
        return body

    def turn(self, response: Any) -> Turn:
        """A response object as the assignment loop's turn."""
        if not isinstance(response, dict):
            raise ProviderFailure("invalid_response", "expected a response object")
        status = response.get("status")
        if status == "failed":
            raise _failed(response.get("error"))
        output = response.get("output")
        if not isinstance(output, list) or any(not isinstance(item, dict) for item in output):
            raise ProviderFailure("invalid_response", "expected a list of output items")
        texts: list[str] = []
        calls: list[dict[str, Any]] = []
        for item in output:
            if item.get("type") == "message":
                for part in item.get("content") or []:
                    if isinstance(part, dict) and part.get("type") == "output_text" and isinstance(part.get("text"), str):
                        texts.append(part["text"])
                    elif isinstance(part, dict) and part.get("type") == "refusal" and isinstance(part.get("refusal"), str):
                        texts.append(part["refusal"])
            elif item.get("type") == "function_call":
                calls.append({"id": item.get("call_id"), "type": "function",
                              "function": {"name": item.get("name"), "arguments": item.get("arguments")}})
        if status == "incomplete":
            details = response.get("incomplete_details")
            cause = details.get("reason") if isinstance(details, dict) else None
            reason = "length" if cause == "max_output_tokens" else str(cause or "incomplete")
        elif status in ("completed", None):
            reason = "tool_calls" if calls else "stop"
        else:
            raise ProviderFailure("invalid_response", f"unexpected response status {status!r}")
        chat_body = {"choices": [{"message": {"role": "assistant", "content": "".join(texts) if texts else None,
                                              **({"tool_calls": calls} if calls else {})},
                                  "finish_reason": reason}],
                     "usage": _usage(response), "model": response.get("model")}
        result = chat.turn_of(chat_body)  # the same call checks as every provider
        replay = [r for r in (_replayable(item) for item in output) if r is not None]
        if any(r["type"] == "reasoning" for r in replay):
            ref = uuid.uuid4().hex
            self.kept[ref] = replay
            while len(self.kept) > MAX_KEPT:
                self.kept.popitem(last=False)
            result.message[OPENAI_REF] = ref
        reasoning_items = sum(1 for item in output if item.get("type") == "reasoning")
        result.usage["reasoning_items"] = reasoning_items
        return result

    async def _background_http(self, method: str, path: str,
                               body: dict[str, Any] | None = None) -> httpx.Response:
        """One budget per exchange (including retries for polls only)."""
        async def once(remaining: float) -> httpx.Response:
            response = await self.client.request(
                method, path, json=body, headers={"Accept": "application/json"}, follow_redirects=False,
                timeout=httpx.Timeout(remaining, connect=min(5.0, remaining)))
            return response.raise_for_status()

        def retry_if(error: httpx.HTTPError) -> bool:
            return method == "GET" and chat.retryable(error)

        try:
            return await chat.with_retries(once, self.request_timeout, retry_if=retry_if)
        except httpx.HTTPError as error:
            raise ProviderFailure("invalid_response", type(error).__name__) from error

    async def _background(self, body: dict[str, Any], observe: RemoteObserver | None = None,
                          cleanup_deadline: float | None = None) -> Turn:
        window = self.options["completion_window"]
        if observe is not None:
            observe("provider_submission", {"completion_window": window})
        response = _response_object(await self._background_http("POST", "responses", body))
        response_id = response.get("id")
        if not valid_request_id(response_id):
            raise ProviderFailure("invalid_response", "background creation did not return a valid id")
        metadata = {"completion_window": window, "response_id": response_id}
        path = "responses/" + quote(response_id, safe="")
        async def cancel() -> str:
            reply = _response_object(await self._background_http("POST", path + "/cancel"))
            if reply.get("id") != response_id:
                return "unknown"
            return "confirmed" if reply.get("status") == "cancelled" else "requested"

        status = response.get("status")
        ended = status in ("completed", "failed", "incomplete", "cancelled")
        try:
            if observe is not None:
                observe("provider_accepted", metadata)
            while status in ("queued", "in_progress"):
                await asyncio.sleep(self.options["background_poll_seconds"])
                response = _response_object(await self._background_http("GET", path))
                if response.get("id") != response_id:
                    raise ProviderFailure("invalid_response", "background poll returned a different or missing id")
                status = response.get("status")
            ended = status in ("completed", "failed", "incomplete", "cancelled")
            if status == "completed":
                turn = self.turn(response)
                turn.usage.update(metadata)
                return turn
            if status == "failed":
                raise _failed(response.get("error"))
            if status == "incomplete":
                reason = _text(_object(response.get("incomplete_details")).get("reason"))
                raise ProviderFailure("rejected", "background response incomplete" + (f": {reason[:500]}" if reason else ""))
            if status == "cancelled":
                raise ProviderFailure("unavailable", "background response cancelled")
            raise ProviderFailure("invalid_response", "unexpected background response status")
        except ProviderFailure as failure:
            failure.usage = {**(_usage(response, missing=None) if ended else {}), **metadata}
            raise
        except asyncio.CancelledError as error:
            raise ProviderCancelled(metadata, *error.args) from error
        finally:
            if not ended:
                await chat.cancel_remote(cancel, metadata, observe, cleanup_deadline, log)

    async def complete(self, messages: list[dict[str, Any]]) -> Turn:
        return await self.complete_tracked(messages)

    async def complete_tracked(self, messages: list[dict[str, Any]], *,
                               observe: RemoteObserver | None = None,
                               cleanup_deadline: float | None = None) -> Turn:
        body = self.body(messages)
        if "completion_window" in self.options:
            return await self._background(body, observe, cleanup_deadline)
        response = await chat.completion(self.client, body, self.request_timeout, self.idle_timeout,
                                         send=attempt)
        return self.turn(response)


async def inspect(client: httpx.AsyncClient, model: str, tools: frozenset[str]) -> tuple[list[str], list[str], dict[str, Any] | None]:
    """OpenAI's entry for the model, once at start. An unknown model keeps the flavour
    from being offered; no answer is no reason to refuse. The entry does not say what
    the model can do: tools and images are proven by tasks."""
    try:
        response = await asyncio.wait_for(client.get("models/" + quote(model, safe=""), timeout=chat.CARD_SECONDS),
                                          chat.CARD_SECONDS)
    except (httpx.HTTPError, asyncio.TimeoutError) as error:
        return [], [f"no model entry for {model}: {chat.failure(error) or type(error).__name__}"], None
    if response.status_code == 404:
        return [f"OpenAI does not know the model {model} (404)"], [], None
    try:
        response.raise_for_status()
        card = response.json()
        if not isinstance(card, dict):
            raise ValueError("expected a model object")
    except (httpx.HTTPError, ValueError) as error:
        return [], [f"no model entry for {model}: {chat.failure(error) or error}"], None
    return [], [], {"id": card.get("id") if isinstance(card.get("id"), str) else model,
                    "owned_by": card.get("owned_by") if isinstance(card.get("owned_by"), str) else None,
                    "endpoint_host": client.base_url.host}
