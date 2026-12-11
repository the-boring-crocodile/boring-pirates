"""OpenAI's Responses API with synthetic HTTP: request shape, stream, reasoning
round trip, images, failures, the model entry and the configuration. No live API."""
import asyncio
import inspect
import json
import unittest
from unittest.mock import patch

import httpx
import pytest

from boring_pirates.common import ipc
from boring_pirates.common.overrides import Caps, apply
from boring_pirates.common.providers import ProviderFailure
from boring_pirates.openai import provider as openai
import test_pirates as base

KEY = "sk-synthetic-never-shown"


def mocked(handler, endpoint=None):
    return openai.client(KEY, 2, endpoint=endpoint, transport=httpx.MockTransport(handler))


def reasoning(n=1):
    return {"type": "reasoning", "id": f"rs_{n}", "summary": [], "encrypted_content": f"opaque-{n}"}


def call_item(call_id="call_1", name="file_read", arguments='{"root":"work","path":"note.txt"}'):
    return {"type": "function_call", "id": "fc_" + call_id, "call_id": call_id, "name": name,
            "arguments": arguments, "status": "completed"}


def message_item(text="Done."):
    return {"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}]}


def response(*output, status="completed", **extra):
    return {"id": "resp_1", "object": "response", "status": status, "model": "gpt-6-luna",
            "output": list(output),
            "usage": {"input_tokens": 50, "input_tokens_details": {"cached_tokens": 20},
                      "output_tokens": 9, "output_tokens_details": {"reasoning_tokens": 4}}, **extra}


def sse(*events):
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


def streamed(final, *, items=(), kind="response.completed"):
    events = [{"type": "response.created", "response": {**final, "status": "in_progress", "output": []}}]
    events += [{"type": "response.output_item.done", "output_index": i, "item": item} for i, item in enumerate(items)]
    events.append({"type": kind, "response": final})
    return sse(*events)


def server(*answers, seen=None):
    """Answers in order: a dict (JSON), bytes (event stream) or an httpx.Response."""
    queue = list(answers)

    def handler(request):
        if seen is not None:
            seen.append(request)
        answer = queue.pop(0)
        if isinstance(answer, httpx.Response):
            return answer
        if isinstance(answer, bytes):
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=answer)
        return httpx.Response(200, json=answer)
    return handler


CONVERSATION = [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "Read note.txt"}]


# -- settings and endpoint ------------------------------------------------------

def test_settings_defaults_full_effort_set_and_refusals():
    assert openai.settings(None, "f") == {"max_output_tokens": 8192}
    for effort in ("none", "minimal", "low", "medium", "high", "xhigh", "max"):
        assert openai.settings({"reasoning_effort": effort}, "f")["reasoning_effort"] == effort
    full = openai.settings({"max_output_tokens": 100, "verbosity": "low", "service_tier": "flex", "stream": False}, "f")
    assert full == {"max_output_tokens": 100, "verbosity": "low", "service_tier": "flex", "stream": False}
    for bad in ({"max_tokens": 5}, {"reasoning_effort": "huge"}, {"verbosity": "chatty"},
                {"max_output_tokens": 0}, {"stream": "yes"}, {"temperature": 1}):
        with pytest.raises(ValueError):
            openai.settings(bad, "f")


def test_endpoint_defaults_to_openai_and_refuses_credentials():
    assert openai.validate_endpoint(None) == "https://api.openai.com/v1"
    assert openai.validate_endpoint("https://gateway.example.test/v1/") == "https://gateway.example.test/v1"
    for bad in ("", "ftp://x/v1", "https://user:pw@x/v1", "https://x/v1?key=1", "https://x/v1#f"):
        with pytest.raises(ValueError):
            openai.validate_endpoint(bad)


def test_compat_takes_max_completion_tokens_and_the_full_effort_set():
    from boring_pirates.openai_compat.provider import settings as compat
    assert compat({"max_completion_tokens": 900}, "f") == {"max_completion_tokens": 900, "keep_reasoning": False}
    assert compat(None, "f")["max_tokens"] == 2048  # local servers keep the old default
    assert compat({"reasoning_effort": "xhigh"}, "f")["reasoning_effort"] == "xhigh"
    with pytest.raises(ValueError, match="set one"):
        compat({"max_tokens": 5, "max_completion_tokens": 5}, "f")


# -- requests and turns ------------------------------------------------------------

async def test_exact_request_and_plain_answer():
    seen = []
    async with mocked(server(response(message_item("Hi.")), seen=seen)) as client:
        provider = openai.OpenAIProvider("gpt-6-luna", client, allowed_tools=frozenset({"file_read", "exec"}),
                                         options={"reasoning_effort": "low", "verbosity": "low"})
        turn = await provider.complete(CONVERSATION)
    assert (turn.text, turn.finish_reason, turn.model) == ("Hi.", "stop", "gpt-6-luna")
    assert (turn.usage["prompt_tokens"], turn.usage["completion_tokens"]) == (50, 9)
    assert turn.usage["prompt_tokens_details"] == {"cached_tokens": 20}
    assert turn.usage["completion_tokens_details"] == {"reasoning_tokens": 4}
    request = seen[0]
    assert (request.method, request.url.path) == ("POST", "/v1/responses")
    assert request.headers["authorization"] == f"Bearer {KEY}"
    body = json.loads(request.content)
    assert body["store"] is False and body["include"] == ["reasoning.encrypted_content"]
    assert "instructions" not in body and "messages" not in body
    assert body["input"] == [{"role": "developer", "content": "Be brief."},
                             {"role": "user", "content": "Read note.txt"}]
    assert body["max_output_tokens"] == 8192 and body["stream"] is True
    assert body["reasoning"] == {"effort": "low"} and body["text"] == {"verbosity": "low"}
    assert sorted(t["name"] for t in body["tools"]) == ["exec", "file_read"]
    assert all(set(t) == {"type", "name", "description", "parameters", "strict"} for t in body["tools"])
    assert (body["tool_choice"], body["parallel_tool_calls"]) == ("auto", True)
    assert len(body["prompt_cache_key"]) == 32
    assert "prompt_cache_options" not in body
    assert openai.OPENAI_REF not in turn.message  # no reasoning items, nothing kept


async def test_request_bytes_without_completion_window():
    seen = []
    async with mocked(server(response(message_item()), response(message_item()), seen=seen)) as client:
        for options in (None, {"stream": False, "service_tier": "flex", "background_poll_seconds": 5}):
            turn = await openai.OpenAIProvider("m", client, allowed_tools=frozenset(),
                                               options=options).complete(CONVERSATION)
            assert "completion_window" not in turn.usage
    prefix = (b'{"model":"m","input":[{"role":"developer","content":"Be brief."},'
              b'{"role":"user","content":"Read note.txt"}],"store":false,'
              b'"include":["reasoning.encrypted_content"],"max_output_tokens":8192,')
    suffix = b'"prompt_cache_key":"2fe59f5282b6e7e3c1dfd804b44d7c17"}'
    assert [req.content for req in seen] == [prefix + b'"stream":true,' + suffix,
                                            prefix + b'"stream":false,"service_tier":"flex",' + suffix]
    assert [req.headers["accept"] for req in seen] == ["text/event-stream", "application/json"]


async def test_background_terminal_failures():
    for terminal, reason, detail in (
        (response(status="failed", error={"code": "server_error", "message": "boom"}), "unavailable", "boom"),
        (response(status="incomplete", incomplete_details={"reason": "max_output_tokens"}),
         "rejected", "max_output_tokens"),
        (response(status="cancelled"), "unavailable", "cancelled"),
    ):
        seen = []
        with patch.object(openai, "DEFAULT_BACKGROUND_POLL_SECONDS", 0, create=True):
            async with mocked(server(response(status="queued"), terminal, seen=seen)) as client:
                with pytest.raises(ProviderFailure) as raised:
                    await openai.OpenAIProvider("m", client, options={"completion_window": "2h"}).complete(CONVERSATION)
        assert raised.value.reason == reason and detail in raised.value.detail
        assert [req.method for req in seen] == ["POST", "GET"]


async def test_background_submit_is_not_retried_without_an_id():
    seen = []
    async with mocked(server(httpx.Response(503), seen=seen)) as client:
        with pytest.raises(ProviderFailure) as raised:
            await openai.OpenAIProvider("m", client, options={"completion_window": "2h"}).complete(CONVERSATION)
    assert raised.value.reason == "unavailable"
    assert [req.method for req in seen] == ["POST"]


async def test_background_poll_retries_transient_status():
    seen = []
    with patch.object(openai, "DEFAULT_BACKGROUND_POLL_SECONDS", 0), \
            patch.object(openai.chat, "BACKOFF_SECONDS", (0, 0)):
        async with mocked(server(response(status="queued"), httpx.Response(503),
                                 response(message_item()), seen=seen)) as client:
            turn = await openai.OpenAIProvider("m", client, options={"completion_window": "2h"}).complete(CONVERSATION)
    assert turn.text == "Done."
    assert [(req.method, req.url.path) for req in seen] == [
        ("POST", "/v1/responses"), ("GET", "/v1/responses/resp_1"), ("GET", "/v1/responses/resp_1")]


async def test_background_poll_http_timeout_cancels_best_effort():
    seen = []

    async def handler(request):
        seen.append((request.method, request.url.path))
        if request.method == "GET":
            await asyncio.Future()  # no reply: must use the per-HTTP budget
        if request.url.path.endswith("/cancel"):
            return httpx.Response(503, text="private fixture detail")  # keep response bodies out of logs
        return httpx.Response(200, json=response(status="queued"))

    with patch.object(openai, "DEFAULT_BACKGROUND_POLL_SECONDS", 0, create=True):
        async with mocked(handler) as client:
            provider = openai.OpenAIProvider("m", client, request_timeout=0.05, options={"completion_window": "2h"})
            with unittest.TestCase().assertLogs("boring_pirates.openai.provider", "WARNING") as logs:
                with pytest.raises(ProviderFailure) as raised:
                    await asyncio.wait_for(provider.complete(CONVERSATION), 2)
    assert "resp_1" in logs.output[0] and "HTTP 503" in logs.output[0]
    assert "private fixture detail" not in "\n".join(logs.output)
    assert raised.value.reason == "timed_out" and "provider_request_timeout_seconds" in raised.value.detail
    assert seen == [("POST", "/v1/responses"), ("GET", "/v1/responses/resp_1"),
                    ("POST", "/v1/responses/resp_1/cancel")]


async def test_background_cancel_stall_records_timeout_and_preserves_cancellation():
    polling = asyncio.Event()
    cancellation_started = asyncio.Event()
    events = {}

    async def handler(request):
        if request.method == "GET":
            polling.set()
            await asyncio.Event().wait()
        if request.url.path.endswith("/cancel"):
            cancellation_started.set()
            await asyncio.Event().wait()
        return httpx.Response(200, json=response(status="queued"))

    with patch.object(openai, "DEFAULT_BACKGROUND_POLL_SECONDS", 0), \
         patch.object(openai.chat, "REMOTE_CANCEL_SECONDS", .02):
        async with mocked(handler) as client:
            provider = openai.OpenAIProvider("m", client, options={"completion_window": "2h"})
            work = asyncio.create_task(provider.complete_tracked(CONVERSATION, observe=events.__setitem__))
            try:
                await asyncio.wait_for(polling.wait(), 1)
            finally:
                work.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(work, 1)
    assert cancellation_started.is_set()
    attempt = events["provider_cancel_attempt"]
    assert attempt["response_id"] == "resp_1"
    assert (attempt["status"], attempt["cause"]) == ("unknown", "cancellation timed out")


async def test_one_cache_key_per_system_message():
    # The key comes from the system message alone: runs of one flavour share it
    # whatever their prompt; another system text gets another key.
    seen = []
    runs = (("Handbook A", "First job"), ("Handbook A", "Second job"), ("Handbook B", "First job"))
    async with mocked(server(*(response(message_item()) for _ in runs), seen=seen)) as client:
        provider = openai.OpenAIProvider("m", client, options={"stream": False})
        for system, prompt in runs:
            await provider.complete([{"role": "system", "content": system}, {"role": "user", "content": prompt}])
    first, second, other = (json.loads(request.content)["prompt_cache_key"] for request in seen)
    assert len(first) == 32
    assert first == second
    assert first != other


async def test_system_messages_stay_in_conversation_order():
    seen = []
    conversation = [{"role": "user", "content": "First question."},
                    {"role": "system", "content": "Use metric units."},
                    {"role": "assistant", "content": "Noted."},
                    {"role": "system", "content": [{"type": "text", "text": "Round to whole numbers."}]}]
    async with mocked(server(response(message_item()), seen=seen)) as client:
        await openai.OpenAIProvider("m", client).complete(conversation)
    body = json.loads(seen[0].content)
    assert body["input"] == [
        {"role": "user", "content": "First question."},
        {"role": "developer", "content": "Use metric units."},
        {"role": "assistant", "content": "Noted."},
        {"role": "developer", "content": [{"type": "input_text", "text": "Round to whole numbers."}]}]
    assert "instructions" not in body


async def test_request_without_system_messages():
    seen = []
    conversation = [{"role": "user", "content": "First question."},
                    {"role": "assistant", "content": "First answer."},
                    {"role": "user", "content": "Follow-up question."}]
    async with mocked(server(response(message_item()), seen=seen)) as client:
        provider = openai.OpenAIProvider("m", client, options={"stream": False})
        await provider.complete(conversation)
    body = json.loads(seen[0].content)
    assert body["input"] == conversation
    assert "instructions" not in body
    assert "prompt_cache_options" not in body


async def test_no_tools_sends_no_tool_fields():
    seen = []
    async with mocked(server(response(message_item()), seen=seen)) as client:
        await openai.OpenAIProvider("m", client, allowed_tools=frozenset()).complete(CONVERSATION)
    body = json.loads(seen[0].content)
    assert not {"tools", "tool_choice", "parallel_tool_calls", "reasoning"} & set(body)


async def test_streamed_tool_turn_and_reasoning_round_trip():
    seen = []
    first = response(reasoning(1), call_item("call_1"), call_item("call_2", "file_list", '{"root":"work"}'))
    second = response(reasoning(2), message_item("Done."))
    async with mocked(server(streamed(first), streamed(second), seen=seen)) as client:
        provider = openai.OpenAIProvider("gpt-6.1-terra", client)
        turn = await provider.complete(CONVERSATION)
        assert turn.finish_reason == "tool_calls"
        assert [(c["id"], c["name"], c["arguments"]) for c in turn.calls] == [
            ("call_1", "file_read", {"root": "work", "path": "note.txt"}), ("call_2", "file_list", {"root": "work"})]
        ref = turn.message[openai.OPENAI_REF]
        assert "opaque" not in json.dumps(turn.message)  # the transcript gets the reference only
        conversation = [*CONVERSATION, turn.message,
                        {"role": "tool", "tool_call_id": "call_1", "content": '{"ok": true}'},
                        {"role": "tool", "tool_call_id": "call_2", "content": '{"ok": true}'}]
        final = await provider.complete(conversation)
    assert (final.text, final.finish_reason) == ("Done.", "stop")
    replayed = json.loads(seen[1].content)["input"]
    assert replayed == [
        {"role": "developer", "content": "Be brief."},
        {"role": "user", "content": "Read note.txt"},
        {"type": "reasoning", "summary": [], "encrypted_content": "opaque-1"},
        {"type": "function_call", "call_id": "call_1", "name": "file_read",
         "arguments": '{"root":"work","path":"note.txt"}'},
        {"type": "function_call", "call_id": "call_2", "name": "file_list", "arguments": '{"root":"work"}'},
        {"type": "function_call_output", "call_id": "call_1", "output": '{"ok": true}'},
        {"type": "function_call_output", "call_id": "call_2", "output": '{"ok": true}'}]
    assert all("id" not in item for item in replayed)  # store is false: OpenAI's IDs would name nothing
    assert ref in provider.kept


async def test_output_items_fill_a_terminal_event_without_output():
    final = {**response(), "output": []}
    async with mocked(server(streamed(final, items=[call_item()]))) as client:
        turn = await openai.OpenAIProvider("m", client).complete(CONVERSATION)
    assert [c["name"] for c in turn.calls] == ["file_read"]


async def test_forgotten_reasoning_falls_back_to_the_chat_message():
    seen = []
    with patch.object(openai, "MAX_KEPT", 1):
        async with mocked(server(response(reasoning(1), call_item("a")), response(reasoning(2), call_item("b")),
                                 response(message_item()), seen=seen)) as client:
            provider = openai.OpenAIProvider("m", client)
            one = await provider.complete(CONVERSATION)
            two = await provider.complete(CONVERSATION)  # evicts the first turn's items
            assert one.message[openai.OPENAI_REF] not in provider.kept
            await provider.complete([*CONVERSATION, one.message,
                                     {"role": "tool", "tool_call_id": "a", "content": "{}"}])
    replayed = json.loads(seen[2].content)["input"]
    assert {"type": "function_call", "call_id": "a", "name": "file_read",
            "arguments": '{"root":"work","path":"note.txt"}'} in replayed
    assert not any(item.get("type") == "reasoning" for item in replayed)
    assert two.message[openai.OPENAI_REF] in provider.kept


async def test_images_and_extra_system_messages_translate():
    seen = []
    conversation = [*CONVERSATION, {"role": "system", "content": "Later note."},
                    {"role": "user", "content": [{"type": "text", "text": "The image you asked to see: a.png"},
                                                 {"type": "image_url", "image_url": "data:image/png;base64,AAAA"}]}]
    async with mocked(server(response(message_item()), seen=seen)) as client:
        await openai.OpenAIProvider("m", client).complete(conversation)
    items = json.loads(seen[0].content)["input"]
    assert items[2] == {"role": "developer", "content": "Later note."}
    assert items[3]["content"] == [
        {"type": "input_text", "text": "The image you asked to see: a.png"},
        {"type": "input_image", "image_url": "data:image/png;base64,AAAA", "detail": "auto"}]


async def test_incomplete_failed_and_error_event():
    async with mocked(server(response(message_item("Partial"), status="incomplete",
                                      incomplete_details={"reason": "max_output_tokens"}))) as client:
        turn = await openai.OpenAIProvider("m", client).complete(CONVERSATION)
    assert turn.finish_reason == "length"
    failed = response(status="failed", error={"code": "server_error", "message": "boom"})
    async with mocked(server(failed)) as client:
        with pytest.raises(ProviderFailure) as raised:
            await openai.OpenAIProvider("m", client).complete(CONVERSATION)
    assert raised.value.reason == "unavailable" and "boom" in raised.value.detail
    error = sse({"type": "error", "code": "rate_limit_exceeded", "message": "slow down"})
    async with mocked(server(error)) as client:
        with pytest.raises(ProviderFailure) as raised:
            await openai.OpenAIProvider("m", client).complete(CONVERSATION)
    assert raised.value.reason == "rate_limited"
    cut = sse({"type": "response.created", "response": response(status="in_progress")})
    async with mocked(server(cut)) as client:
        with pytest.raises(ProviderFailure) as raised:
            await openai.OpenAIProvider("m", client).complete(CONVERSATION)
    assert raised.value.reason == "invalid_response"


async def test_http_failures_keep_the_key_out():
    for status, reason in ((400, "rejected"), (401, "unauthorized"), (404, "rejected")):
        refusal = httpx.Response(status, json={"error": {"message": "Unsupported parameter", "code": "x"}})
        async with mocked(server(refusal)) as client:
            with pytest.raises(ProviderFailure) as raised:
                await openai.OpenAIProvider("m", client).complete(CONVERSATION)
        assert raised.value.reason == reason
        assert KEY not in str(raised.value) and "Unsupported parameter" in raised.value.detail


async def test_server_error_is_retried():
    seen = []
    async with mocked(server(httpx.Response(503), response(message_item("ok")), seen=seen)) as client:
        with patch("boring_pirates.common.chat.BACKOFF_SECONDS", (0.01, 0.01)):
            turn = await openai.OpenAIProvider("m", client).complete(CONVERSATION)
    assert (turn.text, len(seen)) == ("ok", 2)


async def test_a_silent_stream_fails_after_the_idle_time():
    async def content():
        yield sse({"type": "response.created", "response": response(status="in_progress")})
        await asyncio.sleep(5)
        yield b""

    def handler(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=content())
    async with mocked(handler) as client:
        with pytest.raises(ProviderFailure) as raised:
            await openai.OpenAIProvider("m", client, request_timeout=2, idle_timeout=0.2).complete(CONVERSATION)
    assert raised.value.reason == "timed_out"


# -- the model entry ------------------------------------------------------------------

async def test_inspect_known_unknown_and_unreachable():
    async with mocked(server({"id": "gpt-6-luna", "object": "model", "owned_by": "openai"})) as client:
        problems, warnings, card = await openai.inspect(client, "gpt-6-luna", frozenset({"exec"}))
    assert (problems, warnings, card["id"], card["owned_by"]) == ([], [], "gpt-6-luna", "openai")
    async with mocked(server(httpx.Response(404, json={"error": {"code": "model_not_found"}}))) as client:
        problems, _, card = await openai.inspect(client, "gpt-6.9", frozenset())
    assert problems and card is None
    async with mocked(server(httpx.Response(500))) as client:
        problems, warnings, _ = await openai.inspect(client, "gpt-6-luna", frozenset())
    assert not problems and warnings


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    """The async tests above, run as the repository runs async tests (unittest)."""


def _method(test):
    async def method(self):
        await test()
    method.__name__ = test.__name__
    return method


for _name, _test in list(globals().items()):
    if _name.startswith("test_") and inspect.iscoroutinefunction(_test):
        setattr(ProviderTests, _name, _method(_test))
        del globals()[_name]


# -- configuration and the assignment loop --------------------------------------------

FLAVOURS = {"luna": {"active": True, "model": "gpt-6-luna", "allowed_tools": base.ALL_TOOLS,
                     "openai": {"reasoning_effort": "low"}},
            "sol": {"active": True, "model": "gpt-6.2-sol", "allowed_tools": base.ALL_TOOLS,
                    "openai": {"reasoning_effort": "high", "max_output_tokens": 32000}, "allow_overrides": True}}


class OpenAIConfigAndLoop(base.TempCase):
    run_with = base.AssignmentTest.run_with
    trail = base.AssignmentTest.trail

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.config = ipc.settings(base.make_site(self.root, profiles=FLAVOURS, provider="openai"))

    async def test_config_reads_the_openai_block_and_key(self):
        self.assertEqual(self.config.provider_endpoint, "https://api.openai.com/v1")
        self.assertEqual(self.config.profiles["sol"].settings, {"max_output_tokens": 32000, "reasoning_effort": "high"})
        self.assertEqual(self.config.key_file.name, "openai-api-key")
        wrong = {"x": {"active": True, "model": "m", "openai_compat": {"max_tokens": 5}}}
        with self.assertRaises(ValueError):
            ipc.settings(base.make_site(self.root, profiles=wrong, provider="openai"))

    async def test_background_settings_are_checked_at_load(self):
        for options in ({"completion_window": "2h"},
                        {"completion_window": "8h", "stream": False, "service_tier": "default",
                         "background_poll_seconds": 5}):
            profile = {**FLAVOURS["sol"], "openai": options}
            config = ipc.settings(base.make_site(self.root, profiles={"sol": profile}, provider="openai"))
            self.assertEqual(config.profiles["sol"].settings["completion_window"], options["completion_window"])
            self.assertEqual(config.profiles["sol"].settings["background_poll_seconds"],
                             options.get("background_poll_seconds", 30))
        for options, field in (
            ({"completion_window": "soonest"}, "completion_window"),
            ({"completion_window": []}, "completion_window"),
            ({"completion_window": "2h", "stream": True}, "stream"),
            *[({"completion_window": "2h", "service_tier": tier}, "service_tier")
              for tier in ("auto", "flex", "priority", [])],
            *[({"background_poll_seconds": value}, "background_poll_seconds") for value in (4.9, True, "5")],
        ):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, field):
                profile = {**FLAVOURS["sol"], "openai": options}
                ipc.settings(base.make_site(self.root, profiles={"sol": profile}, provider="openai"))

    async def test_background_terminal_failure_usage_in_result_and_transcript(self):
        marker = {"mode": "window", "window": "2h", "id": "resp_1"}
        for status, reason in (("failed", "rejected"), ("incomplete", "rejected"), ("cancelled", "unavailable")):
            for raw_usage, counts in ((response()["usage"], (50, 9, 20, 4)),
                                      ({"input_tokens": 0}, (0, None, None, None)),
                                      (None, (None, None, None, None))):
                with self.subTest(status=status, raw_usage=raw_usage):
                    async with mocked(server(response(status=status, usage=raw_usage))) as client:
                        provider = openai.OpenAIProvider("m", client, options={"completion_window": "2h"})
                        result = await self.run_with(provider, flavour="sol")
                    self.assertEqual((result["state"], result["reason"]), ("failed", "provider_" + reason))
                    usage = result["usage"]
                    self.assertEqual(tuple(usage[k] for k in ("input_tokens", "output_tokens",
                                                             "cached_input_tokens", "reasoning_tokens")), counts)
                    self.assertEqual(usage["discount"], marker)
                    [failure] = [r["data"] for r in self.trail() if r["kind"] == "provider_failure"]
                    self.assertEqual(failure["usage"]["discount"], marker)
                    self.assertEqual(failure["usage"]["prompt_tokens"], counts[0])
                    self.assertEqual(failure["usage"]["completion_tokens"], counts[1])

    async def test_loop_drops_untrusted_discount_fields(self):
        for provider, window, response_id in (("openai_compat", "2h", "resp_1"),
                                               ("openai", "24h", "resp_1"),
                                               ("openai", ["2h"], "resp_1"),
                                               ("anthropic", "8h", "resp_1"),
                                               ("openai", "2h", [])):
            with self.subTest(provider=provider, window=window, response_id=response_id):
                turn = base.answer("Done.")
                turn.usage.update(completion_window=window, response_id=response_id,
                                  discount={"mode": "window", "window": "2h", "id": "forged"},
                                  batch=True, batch_id=" ", custom_id="custom")
                profile = {"active": True, "model": "m", "allowed_tools": base.ALL_TOOLS}
                self.config = ipc.settings(base.make_site(self.root, profiles={"sol": profile}, provider=provider,
                                                          provider_endpoint="https://gateway.example.test/v1"))
                result = await self.run_with(base.Script(turn), flavour="sol")
                [record] = [r["data"]["usage"] for r in self.trail() if r["kind"] == "provider_response"]
                for usage in (result["usage"], record):
                    self.assertTrue(usage.keys().isdisjoint({"discount", "response_id", "batch", "batch_id", "custom_id"}))
                    self.assertEqual(usage.get("completion_window"), "2h" if response_id == [] else None)

    async def test_background_tool_round_trip_and_usage(self):
        (self.root / "checkout" / "note.txt").write_text("hello")
        answers = [response(status="queued"), response(status="in_progress"), response(reasoning(), call_item()),
                   {**response(status="queued"), "id": "resp_2"},
                   {**response(message_item("It says hello.")), "id": "resp_2"}]
        seen = []
        with patch.object(openai, "DEFAULT_BACKGROUND_POLL_SECONDS", 0, create=True):
            async with mocked(server(*answers, seen=seen)) as client:
                provider = openai.OpenAIProvider("gpt-6.2-sol", client, options={"completion_window": "8h"})
                result = await self.run_with(provider, flavour="sol")
        self.assertEqual((result["state"], result["answer"]), ("completed", "It says hello."))
        self.assertEqual((result["usage"]["model_calls"], result["usage"]["input_tokens"]), (2, 100))
        self.assertEqual(result["usage"]["completion_window"], "8h")
        turns = [r["data"]["usage"] for r in self.trail() if r["kind"] == "provider_response"]
        self.assertEqual([u["completion_window"] for u in turns], ["8h", "8h"])
        self.assertEqual([u["discount"] for u in turns],
                         [{"mode": "window", "window": "8h", "id": rid} for rid in ("resp_1", "resp_2")])
        self.assertEqual(result["usage"]["discount"], turns[-1]["discount"])
        self.assertEqual([(req.method, req.url.path) for req in seen],
                         [("POST", "/v1/responses"), ("GET", "/v1/responses/resp_1"),
                          ("GET", "/v1/responses/resp_1"), ("POST", "/v1/responses"),
                          ("GET", "/v1/responses/resp_2")])
        for req in (seen[0], seen[3]):
            body = json.loads(req.content)
            self.assertIs(body["background"], True)
            self.assertIs(body.get("stream", False), False)
            self.assertIs(body["store"], False)
            self.assertEqual(body["service_tier"], "default")
            self.assertEqual(body["background_options"], {"completion_window": "8h"})
        followup = json.loads(seen[3].content)["input"]
        self.assertTrue(any(item.get("encrypted_content") == "opaque-1" for item in followup))
        output = [item for item in followup if item.get("type") == "function_call_output"]
        self.assertEqual(len(output), 1)
        self.assertEqual(output[0]["call_id"], "call_1")
        self.assertIn("hello", output[0]["output"])

    async def test_background_job_stop_cancels_in_flight_poll(self):
        seen = []
        polling = asyncio.Event()
        poll_ended = asyncio.Event()

        async def handler(request):
            seen.append((request.method, request.url.path))
            if request.method == "GET":
                polling.set()
                try:
                    await asyncio.Future()
                finally:
                    poll_ended.set()
            if request.url.path.endswith("/cancel"):
                self.assertTrue(poll_ended.is_set())
                return httpx.Response(200, json=response(status="cancelled"))
            return httpx.Response(200, json=response(status="queued"))

        with patch.object(openai, "DEFAULT_BACKGROUND_POLL_SECONDS", 0, create=True):
            async with mocked(handler) as client:
                provider = openai.OpenAIProvider("m", client, options={"completion_window": "2h"})
                work = asyncio.create_task(self.run_with(provider, flavour="sol"))
                try:
                    await asyncio.wait_for(polling.wait(), 2)
                finally:
                    work.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await work
        self.assertEqual(self.trail()[-1]["data"]["state"], "cancelled")
        [record] = [r["data"] for r in self.trail() if r["kind"] == "provider_cancelled"]
        self.assertEqual(record["usage"]["discount"], {"mode": "window", "window": "2h", "id": "resp_1"})
        self.assertEqual(seen, [("POST", "/v1/responses"), ("GET", "/v1/responses/resp_1"),
                                ("POST", "/v1/responses/resp_1/cancel")])

    async def test_background_job_deadline_cancels_while_waiting_to_poll(self):
        seen = []
        async with mocked(server(response(status="queued"), response(status="cancelled"), seen=seen)) as client:
            provider = openai.OpenAIProvider("m", client, options={"completion_window": "2h"})
            result = await self.run_with(provider, flavour="sol", timeout=0.1)
        self.assertEqual((result["state"], result["reason"]), ("timed_out", "deadline"))
        self.assertIsNone(result["usage"]["input_tokens"])
        self.assertEqual(result["usage"]["discount"], {"mode": "window", "window": "2h", "id": "resp_1"})
        [record] = [r["data"] for r in self.trail() if r["kind"] == "provider_cancelled"]
        self.assertEqual(record["usage"]["discount"], result["usage"]["discount"])
        self.assertEqual([(req.method, req.url.path) for req in seen],
                         [("POST", "/v1/responses"), ("POST", "/v1/responses/resp_1/cancel")])

    async def test_override_output_tokens_stay_under_the_cap(self):
        spec = self.config.profiles["sol"]
        with self.assertRaises(ValueError):
            apply(spec, {"settings": {"max_output_tokens": 9000}}, Caps(), openai.settings)
        changed, _ = apply(spec, {"settings": {"max_output_tokens": 4000}}, Caps(), openai.settings)
        self.assertIn(("max_output_tokens", 4000), changed.options)

    async def test_run_usage_distinguishes_missing_reasoning_tokens_from_zero(self):
        for details, expected in (({"reasoning_tokens": 0}, 0), ({}, None), (None, None)):
            with self.subTest(output_tokens_details=details):
                answer = response(message_item())
                if details is None:
                    del answer["usage"]["output_tokens_details"]
                else:
                    answer["usage"]["output_tokens_details"] = details
                async with mocked(server(answer)) as client:
                    result = await self.run_with(openai.OpenAIProvider("gpt-6-luna", client), flavour="luna")
                self.assertEqual(result["state"], "completed")
                usage = result["usage"]
                self.assertEqual((usage["input_tokens"], usage["output_tokens"], usage["cached_input_tokens"]), (50, 9, 20))
                self.assertEqual(usage["reasoning_tokens"], expected)

    async def test_loop_reads_a_file_and_the_transcript_keeps_no_reasoning(self):
        (self.root / "checkout" / "note.txt").write_text("hello")
        answers = [response(reasoning(1), call_item("call_1")), response(reasoning(2), message_item("It says hello."))]
        seen = []
        async with mocked(server(*answers, seen=seen)) as client:
            result = await self.run_with(openai.OpenAIProvider("gpt-6-luna", client), flavour="luna")
        self.assertEqual((result["state"], result["answer"]), ("completed", "It says hello."))
        self.assertEqual((result["usage"]["model_calls"], result["usage"]["input_tokens"]), (2, 100))
        replayed = json.loads(seen[1].content)["input"]
        output = [i for i in replayed if i.get("type") == "function_call_output"]
        self.assertEqual(len(output), 1)
        self.assertIn("hello", output[0]["output"])
        self.assertEqual(replayed[2], {"type": "reasoning", "summary": [], "encrypted_content": "opaque-1"})
        transcript = json.dumps(self.trail())
        self.assertNotIn("opaque-", transcript)
        self.assertNotIn(KEY, transcript)
