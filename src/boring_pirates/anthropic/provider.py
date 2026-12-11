"""Anthropic's Messages API (POST BASE/messages), for Claude.

Read 2026-11-20 on platform.claude.com (API version 2026-10-21): current models
think adaptively, steered by `output_config.effort`; thinking blocks carry an
encrypted `signature` and must go back unchanged with the tool results of their
turn; models with preserved thinking check that nothing before a returned block
changed. This folder translates the chat-shaped conversation common/ keeps
(common/providers.py) and keeps each assistant turn's content exactly as the API
returned it, in memory, named in the message by a short reference (CLAUDE_REF):
the transcript holds the reference, never the thinking.

The Pirate's loop is append-only except in two places: a newer image replaces an
older one with a note (common/images.py), and a flavour's digest rides on the
latest message only. Both change a message that thinking may follow, so requests
set `prefix_mismatch_behavior: "drop_block"` (beta header
thinking-binding-controls-2026-08-01): such a block is dropped instead of failing
the request, and each drop is counted in the turn's usage.

Caching is automatic (a top-level `cache_control`): the API moves the breakpoint
forward as the loop appends messages. The transport is common/chat.py's (budget,
retries, idle time, failure reasons) with this folder's own attempt. Batch
flavours instead use one Message Batch per turn, with a fresh HTTP budget for
each request and the assignment's deadline for the wait.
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
from ..common.providers import ProviderCancelled, ProviderFailure, RemoteObserver, Turn, valid_request_id
from ..common.streaming import MAX_STREAM_CHUNKS
from ..common.tools import TOOLS

log = logging.getLogger(__name__)

NAME = "anthropic"
BASE = "https://api.anthropic.com/v1"
API_VERSION = "2026-10-21"
BETA = "thinking-binding-controls-2026-08-01"
DEFAULT_MAX_TOKENS = 32000
DEFAULT_BATCH_POLL_SECONDS = 30.0
MIN_BATCH_POLL_SECONDS = 5.0
BATCHES = "messages/batches"
MAX_BATCH_STATUS_BYTES = 64 * 1024
MAX_BATCH_RESULTS_BYTES = 4 * 1024 * 1024  # one model turn per batch
CLAUDE_REF = "anthropic_content"  # the assistant message's key naming its kept content
MAX_KEPT = 1024  # assistant turns whose content is kept, per flavour
EFFORTS = {"low", "medium", "high", "xhigh", "max"}  # not every model takes every level; the API says which
CACHE_TTLS = {"5m", "1h"}
SETTINGS = {"max_tokens", "effort", "cache_ttl", "stream", "batch", "batch_poll_seconds"}




def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _object(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def settings(raw: object, flavour: str) -> dict[str, Any]:
    """A flavour's "anthropic" block, checked."""
    raw = {} if raw is None else raw
    if not isinstance(raw, dict) or set(raw) - SETTINGS:
        raise ValueError(f"profile {flavour}: the anthropic block takes {sorted(SETTINGS)}")
    prefix = f"profile {flavour}: anthropic."
    result: dict[str, Any] = {"max_tokens": positive_integer(raw.get("max_tokens", DEFAULT_MAX_TOKENS),
                                                             prefix + "max_tokens")}
    for key in ("stream", "batch"):
        if raw.get(key) is not None:
            if type(raw[key]) is not bool:
                raise ValueError(prefix + key + " must be true or false")
            result[key] = raw[key]
    if "batch_poll_seconds" in raw:
        poll = positive_seconds(raw["batch_poll_seconds"], prefix + "batch_poll_seconds")
        if poll < MIN_BATCH_POLL_SECONDS:
            raise ValueError(f"{prefix}batch_poll_seconds must be at least {MIN_BATCH_POLL_SECONDS:g}")
        result["batch_poll_seconds"] = poll
    for key, allowed in (("effort", EFFORTS), ("cache_ttl", CACHE_TTLS)):
        if raw.get(key) is not None:
            if raw[key] not in allowed:
                raise ValueError(f"{prefix}{key} must be one of {sorted(allowed)}")
            result[key] = raw[key]
    return result


def validate_endpoint(value: object) -> str:
    """Anthropic's API by default; an operator may name another base (a gateway)."""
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
    """The shared client (the key as a Bearer token, which the API accepts) with the
    API version and the beta that enables drop_block."""
    made = chat.client(validate_endpoint(endpoint), key, timeout, transport=transport)
    made.headers.update({"anthropic-version": API_VERSION, "anthropic-beta": BETA})
    return made


def _failed(error: object) -> ProviderFailure:
    """An error event or error body as our failure reasons."""
    fields = _object(_object(error).get("error")) or _object(error)
    kind, words = _text(fields.get("type")), _text(fields.get("message"))
    reason = ("rate_limited" if kind == "rate_limit_error"
              else "unauthorized" if kind in ("authentication_error", "permission_error")
              else "unavailable" if kind in ("overloaded_error", "api_error")
              else "timed_out" if kind == "timeout_error"
              else "rejected")
    return ProviderFailure(reason, (kind or "error") + (f": {words[:500]}" if words else ""))


class _Assembly:
    """Stream events in, the message object out: content blocks rebuilt exactly
    (text, thinking with its signature, tool_use with its input, blocks that arrive
    whole such as redacted_thinking)."""

    def __init__(self) -> None:
        self.message: dict[str, Any] | None = None
        self.blocks: dict[int, dict[str, Any]] = {}
        self.json: dict[int, str] = {}
        self.stop_reason: str | None = None
        self.usage: dict[str, Any] = {}
        self.done = False

    def add(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        if kind == "message_start":
            self.message = _object(event.get("message"))
            self.usage.update(_object(self.message.get("usage")))
        elif kind == "content_block_start":
            index, block = event.get("index"), event.get("content_block")
            if type(index) is not int or not isinstance(block, dict):
                raise ProviderFailure("invalid_response", "content_block_start without index or block")
            self.blocks[index] = dict(block)
            if block.get("type") == "tool_use":
                self.json[index] = ""
        elif kind == "content_block_delta":
            index, delta = event.get("index"), _object(event.get("delta"))
            block = self.blocks.get(index) if isinstance(index, int) else None
            if block is None or not isinstance(index, int):
                raise ProviderFailure("invalid_response", "delta for a block that never started")
            step = delta.get("type")
            if step == "text_delta":
                block["text"] = _text(block.get("text")) + _text(delta.get("text"))
            elif step == "thinking_delta":
                block["thinking"] = _text(block.get("thinking")) + _text(delta.get("thinking"))
            elif step == "signature_delta":
                block["signature"] = _text(block.get("signature")) + _text(delta.get("signature"))
            elif step == "input_json_delta":
                self.json[index] = self.json.get(index, "") + _text(delta.get("partial_json"))
            elif step == "citations_delta":
                block.setdefault("citations", []).append(delta.get("citation"))
            # other delta types: newer than this code; the block keeps what it has
        elif kind == "content_block_stop":
            index = event.get("index")
            if type(index) is int and index in self.json:
                text = self.json.pop(index)
                try:
                    self.blocks[index]["input"] = json.loads(text) if text else {}
                except ValueError:
                    self.blocks[index]["input"] = {"__unparsed__": text}  # the model's mistake: answered as a tool error
        elif kind == "message_delta":
            delta = _object(event.get("delta"))
            if isinstance(delta.get("stop_reason"), str):
                self.stop_reason = delta["stop_reason"]
            self.usage.update(_object(event.get("usage")))  # cumulative counts
            if isinstance(event.get("input_transformations"), list) and self.message is not None:
                self.message["input_transformations"] = event["input_transformations"]
        elif kind == "message_stop":
            self.done = True
        elif kind == "error":
            raise _failed(event)
        # ping and event types newer than this code: nothing to do

    def body(self) -> dict[str, Any]:
        if self.message is None or not self.done:
            raise ProviderFailure("invalid_response", "stream ended before message_stop")
        return {**self.message, "content": [self.blocks[i] for i in sorted(self.blocks)],
                "stop_reason": self.stop_reason, "usage": self.usage}


async def attempt(client: httpx.AsyncClient, body: dict[str, Any], remaining: float, idle: float,
                  text: Any = None) -> dict[str, Any]:
    """One request to BASE/messages; the message object. Streamed: no event for
    `idle` seconds fails it."""
    streamed = body.get("stream") is True
    gap = min(idle, remaining) if streamed else remaining
    request = client.build_request("POST", "messages", json=body,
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
            try:
                value = response.json()
            except ValueError as error:
                raise ProviderFailure("invalid_response", f"not JSON: {error}") from error
            if not isinstance(value, dict):
                raise ProviderFailure("invalid_response", "expected a message object")
            if value.get("type") == "error":
                raise _failed(value)
            return value
        assembly = _Assembly()
        events = 0
        async for data in chat.sse_data(response, gap):
            events += 1
            if events > MAX_STREAM_CHUNKS:
                raise ProviderFailure("invalid_response", "stream exceeds event limit")
            try:
                event = json.loads(data)
            except ValueError as error:
                raise ProviderFailure("invalid_response", f"stream: {error}") from error
            if not isinstance(event, dict):
                raise ProviderFailure("invalid_response", "stream event is not an object")
            assembly.add(event)
            if assembly.done:
                break
        return assembly.body()
    finally:
        await response.aclose()


def _batch_status(body: bytes) -> dict[str, Any]:
    try:
        value = json.loads(body)
    except ValueError as error:
        raise ProviderFailure("invalid_response", "batch status is not JSON") from error
    if not isinstance(value, dict):
        raise ProviderFailure("invalid_response", "expected a batch status object")
    return value


def _batch_result(body: bytes, custom_id: str) -> dict[str, Any]:
    for line in body.split(b"\n"):
        if not line.strip():
            continue
        try:
            row = _object(json.loads(line))
        except ValueError as error:
            raise ProviderFailure("invalid_response", "batch results are not JSONL") from error
        if row.get("custom_id") != custom_id:
            continue
        result = _object(row.get("result"))
        kind = result.get("type")
        if kind == "succeeded":
            return _object(result.get("message"))  # turn() checks the message contents
        if kind == "errored":
            raise _failed(result.get("error"))
        if kind == "expired":
            raise ProviderFailure("timed_out", "batch request expired")
        if kind == "canceled":
            raise ProviderFailure("unavailable", "batch request was canceled")
        raise ProviderFailure("invalid_response", "unknown batch result type")
    raise ProviderFailure("invalid_response", "no batch result for this turn")


def _results_url(base: httpx.URL, value: object) -> httpx.URL:
    if not isinstance(value, str) or not value.strip():
        raise ProviderFailure("invalid_response", "ended batch did not return a results_url")
    try:
        url = base.join(value)
    except httpx.InvalidURL as error:
        raise ProviderFailure("invalid_response", "invalid batch results_url") from error
    # The client carries the provider key. Never send it to a different origin.
    if url.userinfo or url.fragment or (url.scheme, url.host, url.port) != (base.scheme, base.host, base.port):
        raise ProviderFailure("invalid_response", "batch results_url must be on the provider's origin")
    return url


def _image(url: str) -> dict[str, Any]:
    """An image_url (a data URL from view_image, or a web URL) as an image block."""
    if url.startswith("data:"):
        head, _, data = url[5:].partition(",")
        media, _, encoding = head.partition(";")
        if encoding != "base64" or not media or not data:
            raise ValueError("image data URL must be base64")
        return {"type": "image", "source": {"type": "base64", "media_type": media, "data": data}}
    return {"type": "image", "source": {"type": "url", "url": url}}


def _blocks(value: Any) -> list[dict[str, Any]]:
    """A chat message's content as content blocks."""
    if value is None or value == "":
        return []
    if isinstance(value, str):
        return [{"type": "text", "text": value}]
    if not isinstance(value, list):
        raise ValueError("unsupported message content")
    blocks = []
    for part in value:
        if not isinstance(part, dict):
            raise ValueError("unsupported content part")
        if part.get("type") == "text":
            blocks.append({"type": "text", "text": _text(part.get("text"))})
        elif part.get("type") == "image_url":
            url = part.get("image_url")
            url = url.get("url") if isinstance(url, dict) else url
            if not isinstance(url, str):
                raise ValueError("image part without a URL")
            blocks.append(_image(url))
        else:
            raise ValueError(f"unsupported content part {part.get('type')!r}")
    return blocks


class AnthropicProvider:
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
        self.kept: OrderedDict[str, list[dict[str, Any]]] = OrderedDict()  # reference -> content as returned

    def tools(self) -> list[dict[str, Any]]:
        return [{"name": tool["name"], "description": tool.get("description", ""), "input_schema": tool["parameters"]}
                for tool in TOOLS if tool["name"] in self.allowed_tools]

    def translate(self, messages: list[dict[str, Any]]) -> tuple[str | None, list[dict[str, Any]]]:
        """(system, messages) for the API. The first system message is `system`; later
        ones stay in their place as role "system" messages. Tool results and the user
        content after them (an image, a reminder) share one user message, results first."""
        system: str | None = None
        out: list[dict[str, Any]] = []
        for index, message in enumerate(messages):
            role = message.get("role")
            if role == "system":
                content = message.get("content")
                if index == 0 and isinstance(content, str):
                    system = content
                else:
                    out.append({"role": "system", "content": _blocks(content)})
            elif role == "assistant":
                kept = self.kept.get(_text(message.get(CLAUDE_REF)))
                if kept is not None:
                    self.kept.move_to_end(message[CLAUDE_REF])
                    out.append({"role": "assistant", "content": kept})  # exactly as returned
                    continue
                content = _blocks(message.get("content"))
                for call in message.get("tool_calls") or []:
                    function = _object(call.get("function"))
                    arguments = function.get("arguments")
                    if isinstance(arguments, str):
                        try:
                            arguments = json.loads(arguments) if arguments else {}
                        except ValueError:
                            arguments = {}
                    content.append({"type": "tool_use", "id": call.get("id"), "name": function.get("name"),
                                    "input": arguments if isinstance(arguments, dict) else {}})
                out.append({"role": "assistant", "content": content})
            elif role in ("tool", "user"):
                if role == "tool":
                    output = message.get("content")
                    blocks = [{"type": "tool_result", "tool_use_id": message.get("tool_call_id"),
                               "content": output if isinstance(output, str) else json.dumps(output)}]
                else:
                    blocks = _blocks(message.get("content"))
                if out and out[-1]["role"] == "user":
                    out[-1]["content"].extend(blocks)  # one user turn: tool results, then what follows them
                else:
                    out.append({"role": "user", "content": blocks})
            else:
                raise ValueError(f"unsupported message role {role!r}")
        return system, out

    def body(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        try:
            system, items = self.translate(messages)
        except ValueError as error:
            raise ProviderFailure("rejected", f"conversation cannot be sent: {error}") from error
        cache: dict[str, Any] = {"type": "ephemeral"}
        if "cache_ttl" in self.options:
            cache["ttl"] = self.options["cache_ttl"]
        body: dict[str, Any] = {"model": self.model, "max_tokens": self.options["max_tokens"], "messages": items,
                                "stream": self.options.get("stream", True), "cache_control": cache,
                                "thinking": {"type": "adaptive",
                                             "block_binding": {"prefix_mismatch_behavior": "drop_block"}}}
        if system is not None:
            body["system"] = system
        selected = self.tools()
        if selected:
            body["tools"] = selected
        if "effort" in self.options:
            body["output_config"] = {"effort": self.options["effort"]}
        return body

    def turn(self, message: Any) -> Turn:
        """A message object as the assignment loop's turn."""
        if not isinstance(message, dict) or not isinstance(message.get("content"), list):
            raise ProviderFailure("invalid_response", "expected a message with content")
        content = [block for block in message["content"] if isinstance(block, dict)]
        texts = [_text(b.get("text")) for b in content if b.get("type") == "text"]
        calls = []
        for block in content:
            if block.get("type") == "tool_use":
                arguments = block.get("input")
                unparsed = _object(arguments).get("__unparsed__") if isinstance(arguments, dict) else None
                calls.append({"id": block.get("id"), "type": "function",
                              "function": {"name": block.get("name"),
                                           "arguments": unparsed if isinstance(unparsed, str) else
                                           json.dumps(arguments) if isinstance(arguments, dict) else arguments}})
        stop = _text(message.get("stop_reason"))
        reason = ("tool_calls" if stop == "tool_use" or (stop in ("end_turn", "stop_sequence") and calls)
                  else "stop" if stop in ("end_turn", "stop_sequence")
                  else "length" if stop in ("max_tokens", "model_context_window_exceeded")
                  else stop or "missing_stop_reason")
        raw = _object(message.get("usage"))
        def count(value: object) -> int | None:
            return value if type(value) is int and value >= 0 else None
        read = count(raw.get("cache_read_input_tokens")) or 0
        written = count(raw.get("cache_creation_input_tokens"))
        usage = {"prompt_tokens": (count(raw.get("input_tokens")) or 0) + read + (written or 0),
                 "completion_tokens": count(raw.get("output_tokens")) or 0,
                 "prompt_tokens_details": {"cached_tokens": read}, "cache_write_tokens": written}
        chat_body = {"choices": [{"message": {"role": "assistant", "content": "".join(texts) if texts else None,
                                              **({"tool_calls": calls} if calls else {})},
                                  "finish_reason": reason}],
                     "usage": usage, "model": message.get("model")}
        result = chat.turn_of(chat_body)  # the same call checks as every provider
        ref = uuid.uuid4().hex
        self.kept[ref] = content
        while len(self.kept) > MAX_KEPT:
            self.kept.popitem(last=False)
        result.message[CLAUDE_REF] = ref
        result.usage["thinking_blocks"] = sum(1 for b in content if b.get("type") in ("thinking", "redacted_thinking"))
        changes = message.get("input_transformations")
        result.usage["thinking_dropped"] = len(changes) if isinstance(changes, list) else None
        return result

    async def _batch_http(self, method: str, url: str | httpx.URL,
                          body: dict[str, Any] | None = None, *, limit: int) -> bytes:
        """A bounded HTTP exchange, including any retries and response download."""
        async def once(remaining: float) -> bytes:
            async with self.client.stream(
                method, url, json=body, follow_redirects=False,
                timeout=httpx.Timeout(remaining, connect=min(5.0, remaining)),
            ) as response:
                # Classify errors without downloading potentially large error bodies.
                response.raise_for_status()
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(content) + len(chunk) > limit:
                        raise ProviderFailure("invalid_response", f"batch response exceeds {limit} byte size limit")
                    content.extend(chunk)
                return bytes(content)

        def retry_if(error: httpx.HTTPError) -> bool:
            if method == "GET":
                return chat.retryable(error)
            # Only failure to establish a connection proves the submit was not sent.
            # A lost response or an HTTP error from a gateway is ambiguous.
            return body is not None and chat.connection_failed(error)

        try:
            return await chat.with_retries(once, self.request_timeout, retry_if=retry_if)
        except httpx.HTTPError as error:
            raise ProviderFailure("invalid_response", type(error).__name__) from error

    async def _batch(self, body: dict[str, Any], observe: RemoteObserver | None = None,
                     cleanup_deadline: float | None = None) -> Turn:
        custom_id = uuid.uuid4().hex  # unique to this turn, without sharing the job ID
        if observe is not None:
            observe("provider_submission", {"custom_id": custom_id})
        payload = {"requests": [{"custom_id": custom_id, "params": {**body, "stream": False}}]}
        status = _batch_status(await self._batch_http("POST", BATCHES, payload, limit=MAX_BATCH_STATUS_BYTES))
        batch_id = status.get("id")
        if not valid_request_id(batch_id):
            raise ProviderFailure("invalid_response", "batch creation did not return a valid id")
        path = f"{BATCHES}/{quote(batch_id, safe='')}"
        identifiers = {"batch_id": batch_id, "custom_id": custom_id}
        ended = status.get("processing_status") == "ended"

        async def cancel() -> str:
            reply = _batch_status(await self._batch_http("POST", path + "/cancel", limit=MAX_BATCH_STATUS_BYTES))
            if reply.get("id") != batch_id:
                return "unknown"
            canceled = _object(reply.get("request_counts")).get("canceled")
            return "confirmed" if reply.get("processing_status") == "ended" and canceled == 1 else "requested"

        try:
            if observe is not None:
                observe("provider_accepted", identifiers)
            while status.get("processing_status") in ("in_progress", "canceling"):
                await asyncio.sleep(self.options.get("batch_poll_seconds", DEFAULT_BATCH_POLL_SECONDS))
                status = _batch_status(await self._batch_http("GET", path, limit=MAX_BATCH_STATUS_BYTES))
                if status.get("id") != batch_id:
                    raise ProviderFailure("invalid_response", "batch poll returned a different or missing id")
            if status.get("processing_status") != "ended":
                raise ProviderFailure("invalid_response", "unknown batch processing_status")
            ended = True
            url = _results_url(self.client.base_url, status.get("results_url"))
            result = await self._batch_http("GET", url, limit=MAX_BATCH_RESULTS_BYTES)
            turn = self.turn(_batch_result(result, custom_id))
            turn.usage.update(batch=True, **identifiers)
            return turn
        except asyncio.CancelledError as error:
            raise ProviderCancelled({"batch": True, **identifiers}, *error.args) from error
        finally:
            if not ended:
                await chat.cancel_remote(cancel, identifiers, observe, cleanup_deadline, log)

    async def complete(self, messages: list[dict[str, Any]]) -> Turn:
        return await self.complete_tracked(messages)

    async def complete_tracked(self, messages: list[dict[str, Any]], *,
                               observe: RemoteObserver | None = None,
                               cleanup_deadline: float | None = None) -> Turn:
        body = self.body(messages)
        if self.options.get("batch", False):
            return await self._batch(body, observe, cleanup_deadline)
        response = await chat.completion(self.client, body, self.request_timeout, self.idle_timeout, send=attempt)
        return self.turn(response)


async def inspect(client: httpx.AsyncClient, model: str, tools: frozenset[str]) -> tuple[list[str], list[str], dict[str, Any] | None]:
    """Anthropic's entry for the model, once at start. An unknown model keeps the
    flavour from being offered; no answer is no reason to refuse."""
    try:
        response = await asyncio.wait_for(client.get("models/" + quote(model, safe=""), timeout=chat.CARD_SECONDS),
                                          chat.CARD_SECONDS)
    except (httpx.HTTPError, asyncio.TimeoutError) as error:
        return [], [f"no model entry for {model}: {chat.failure(error) or type(error).__name__}"], None
    if response.status_code == 404:
        return [f"Anthropic does not know the model {model} (404)"], [], None
    try:
        response.raise_for_status()
        card = response.json()
        if not isinstance(card, dict):
            raise ValueError("expected a model object")
    except (httpx.HTTPError, ValueError) as error:
        return [], [f"no model entry for {model}: {chat.failure(error) or error}"], None
    limit = card.get("max_tokens")
    return [], [], {"id": card.get("id") if isinstance(card.get("id"), str) else model,
                    "display_name": card.get("display_name") if isinstance(card.get("display_name"), str) else None,
                    "max_tokens": limit if type(limit) is int else None,
                    "endpoint_host": client.base_url.host}
