"""Anthropic's Messages API with synthetic HTTP: request shape, the event stream,
thinking blocks round-tripped unchanged, tool results, images, failures, the model
entry and the configuration. No live API."""
import asyncio
import inspect
import json
import unittest
from unittest.mock import patch

import httpx
import pytest

from boring_pirates.common import chat, ipc
from boring_pirates.common.overrides import Caps, apply
from boring_pirates.common.providers import ProviderFailure
from boring_pirates.anthropic import provider as anthropic
import test_pirates as base

KEY = "sk-ant-synthetic-never-shown"


def mocked(handler, endpoint=None):
    return anthropic.client(KEY, 2, endpoint=endpoint, transport=httpx.MockTransport(handler))


THINK = {"type": "thinking", "thinking": "", "signature": "sig-opaque-1"}


def tool_use(tid="toolu_1", name="file_read", arguments=None):
    return {"type": "tool_use", "id": tid, "name": name, "input": arguments or {"root": "work", "path": "note.txt"}}


def message(*content, stop="end_turn", **extra):
    return {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
            "content": list(content), "stop_reason": stop, "stop_sequence": None,
            "usage": {"input_tokens": 30, "cache_read_input_tokens": 400, "cache_creation_input_tokens": 70,
                      "output_tokens": 12}, **extra}


def sse(*events):
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


def streamed(final):
    """The event stream that makes `final`: thinking and text by deltas, tool input as JSON pieces."""
    start = {**final, "content": [], "stop_reason": None, "usage": {"input_tokens": final["usage"]["input_tokens"],
                                                                     "output_tokens": 1}}
    events = [{"type": "message_start", "message": start}, {"type": "ping"}]
    for i, block in enumerate(final["content"]):
        if block["type"] == "thinking":
            events += [{"type": "content_block_start", "index": i,
                        "content_block": {"type": "thinking", "thinking": "", "signature": ""}},
                       {"type": "content_block_delta", "index": i, "delta": {"type": "thinking_delta", "thinking": ""}},
                       {"type": "content_block_delta", "index": i,
                        "delta": {"type": "signature_delta", "signature": block["signature"]}}]
        elif block["type"] == "text":
            half = len(block["text"]) // 2
            events += [{"type": "content_block_start", "index": i, "content_block": {"type": "text", "text": ""}},
                       {"type": "content_block_delta", "index": i, "delta": {"type": "text_delta", "text": block["text"][:half]}},
                       {"type": "content_block_delta", "index": i, "delta": {"type": "text_delta", "text": block["text"][half:]}}]
        elif block["type"] == "tool_use":
            raw = json.dumps(block["input"])
            events += [{"type": "content_block_start", "index": i,
                        "content_block": {"type": "tool_use", "id": block["id"], "name": block["name"], "input": {}}},
                       {"type": "content_block_delta", "index": i, "delta": {"type": "input_json_delta", "partial_json": raw[:5]}},
                       {"type": "content_block_delta", "index": i, "delta": {"type": "input_json_delta", "partial_json": raw[5:]}}]
        else:
            events.append({"type": "content_block_start", "index": i, "content_block": block})  # arrives whole
        events.append({"type": "content_block_stop", "index": i})
    events += [{"type": "message_delta", "delta": {"stop_reason": final["stop_reason"], "stop_sequence": None},
                "usage": final["usage"]}, {"type": "message_stop"}]
    return sse(*events)


def server(*answers, seen=None):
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


def test_settings_and_endpoint():
    assert anthropic.settings(None, "f") == {"max_tokens": 32000}
    for effort in ("low", "medium", "high", "xhigh", "max"):
        assert anthropic.settings({"effort": effort}, "f")["effort"] == effort
    assert anthropic.settings({"cache_ttl": "1h", "stream": False, "max_tokens": 9}, "f") == {
        "max_tokens": 9, "cache_ttl": "1h", "stream": False}
    for bad in ({"effort": "adaptive"}, {"temperature": 1}, {"cache_ttl": "2h"}, {"max_tokens": 0}, {"stream": 1}):
        with pytest.raises(ValueError):
            anthropic.settings(bad, "f")
    assert anthropic.validate_endpoint(None) == "https://api.anthropic.com/v1"
    with pytest.raises(ValueError):
        anthropic.validate_endpoint("https://user:pw@x/v1")


async def test_exact_request_and_plain_answer():
    seen = []
    async with mocked(server(message({"type": "text", "text": "Hi."}), seen=seen)) as client:
        provider = anthropic.AnthropicProvider("claude-haiku-5-5", client, allowed_tools=frozenset({"file_read"}),
                                               options={"effort": "low"})
        turn = await provider.complete(CONVERSATION)
    assert (turn.text, turn.finish_reason, turn.model) == ("Hi.", "stop", "claude-haiku-5-5")
    assert (turn.usage["prompt_tokens"], turn.usage["completion_tokens"]) == (500, 12)
    assert turn.usage["prompt_tokens_details"] == {"cached_tokens": 400} and turn.usage["cache_write_tokens"] == 70
    request = seen[0]
    assert (request.method, request.url.path) == ("POST", "/v1/messages")
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert request.headers["anthropic-version"] == "2026-10-21"
    assert request.headers["anthropic-beta"] == "thinking-binding-controls-2026-08-01"
    body = json.loads(request.content)
    assert body["system"] == "Be brief." and body["messages"] == [{"role": "user", "content": [
        {"type": "text", "text": "Read note.txt"}]}]
    assert body["thinking"] == {"type": "adaptive", "block_binding": {"prefix_mismatch_behavior": "drop_block"}}
    assert body["output_config"] == {"effort": "low"} and body["cache_control"] == {"type": "ephemeral"}
    assert body["max_tokens"] == 32000 and body["stream"] is True
    assert body["tools"][0]["name"] == "file_read" and set(body["tools"][0]) == {"name", "description", "input_schema"}
    assert not {"temperature", "top_p", "top_k", "tool_choice"} & set(body)  # 2026-10-21 refuses sampling parameters


BATCHES = "/v1/messages/batches"
BATCH = BATCHES + "/msgbatch_1"
RESULTS_URL = "https://api.anthropic.com" + BATCH + "/results"


def batch_status(status="in_progress"):
    return {"id": "msgbatch_1", "processing_status": status,
            "results_url": RESULTS_URL if status == "ended" else None}


def batch_results(custom_id, result):
    rows = [{"custom_id": "unrelated", "result": {"type": "expired"}},
            {"custom_id": custom_id, "result": result}]
    return httpx.Response(200, content="\n".join(json.dumps(row) for row in rows) + "\n")


def test_batch_settings():
    assert anthropic.settings({"batch": True, "batch_poll_seconds": 5.5}, "f") == {
        "max_tokens": 32000, "batch": True, "batch_poll_seconds": 5.5}
    for value in (False, None, "5", 4.99, -1, float("inf"), float("nan")):
        with pytest.raises(ValueError, match=r"anthropic\.batch_poll_seconds"):
            anthropic.settings({"batch_poll_seconds": value}, "f")
    with pytest.raises(ValueError, match=r"anthropic\.batch must"):
        anthropic.settings({"batch": 1}, "f")


async def test_batch_false_preserves_messages_request_bytes():
    expected = (b'{"model":"m","max_tokens":32000,"messages":[{"role":"user","content":'
                b'[{"type":"text","text":"Read note.txt"}]}],"stream":true,"cache_control":'
                b'{"type":"ephemeral"},"thinking":{"type":"adaptive","block_binding":'
                b'{"prefix_mismatch_behavior":"drop_block"}},"system":"Be brief."}')
    seen = []
    async with mocked(server(message(), message(), seen=seen)) as client:
        for options in ({}, {"batch": False, "batch_poll_seconds": 60}):
            provider = anthropic.AnthropicProvider("m", client, options=options, allowed_tools=frozenset())
            assert "batch" not in (await provider.complete(CONVERSATION)).usage
    assert [(r.method, r.url.path, r.content) for r in seen] == [("POST", "/v1/messages", expected)] * 2
    assert [r.headers["accept"] for r in seen] == ["text/event-stream"] * 2


async def test_batch_gets_retry_transient_failures_without_resubmitting():
    calls = []
    failures = {BATCH: iter([429, 503, None]), BATCH + "/results": iter([None, 529, 429])}
    custom_id = None

    def handler(request):
        nonlocal custom_id
        path = request.url.path
        calls.append((request.method, path))
        if path == BATCHES:
            custom_id = json.loads(request.content)["requests"][0]["custom_id"]
            return httpx.Response(200, json=batch_status())
        if path == BATCH + "/cancel":
            return httpx.Response(200)
        status = next(failures[path], 200)
        if status is None:
            raise httpx.ConnectError("connection refused", request=request)
        if status != 200:
            return httpx.Response(status, stream=httpx.ByteStream(b"{}"))
        if path == BATCH:
            return httpx.Response(200, json=batch_status("ended"))
        return batch_results(custom_id, {"type": "succeeded", "message": message()})

    with patch.object(chat, "BACKOFF_SECONDS", (.001, .004)):
        async with mocked(handler) as client:
            provider = anthropic.AnthropicProvider("m", client, options={"batch": True})
            provider.options["batch_poll_seconds"] = 0
            await provider.complete(CONVERSATION)
    assert calls == [("POST", BATCHES)] + [("GET", BATCH)] * 4 + [("GET", BATCH + "/results")] * 4


async def test_batch_submit_retries_pre_connection_failure():
    sent = []

    def handler(request):
        if request.method == "POST":
            sent.append(request.content)
            if len(sent) == 1:
                raise httpx.ConnectError("connection refused", request=request)
            return httpx.Response(200, json=batch_status("ended"))
        custom_id = json.loads(sent[-1])["requests"][0]["custom_id"]
        return batch_results(custom_id, {"type": "succeeded", "message": message()})

    with patch.object(chat, "BACKOFF_SECONDS", (.001, .004)):
        async with mocked(handler) as client:
            await anthropic.AnthropicProvider("m", client, options={"batch": True}).complete(CONVERSATION)
    assert len(sent) == 2 and sent[0] == sent[1]


async def test_batch_submit_does_not_retry_ambiguous_failure():
    for ambiguous in (httpx.Response(503), httpx.ReadError):
        calls = []

        def handler(request):
            calls.append(request)
            if ambiguous is httpx.ReadError:
                raise httpx.ReadError("response lost", request=request)
            return ambiguous

        with patch.object(chat, "BACKOFF_SECONDS", (.001, .004)), patch.object(chat, "RETRY_SECONDS", .05):
            async with mocked(handler) as client:
                provider = anthropic.AnthropicProvider("m", client, options={"batch": True})
                with pytest.raises(ProviderFailure) as raised:
                    await provider.complete(CONVERSATION)
        assert raised.value.reason == "unavailable"
        assert [(r.method, r.url.path) for r in calls] == [("POST", BATCHES)]


async def check_batch_size_limit(path, limit_name):
    reads = []
    closed = []
    custom_id = None

    def result():
        return batch_results(custom_id, {"type": "succeeded", "message": message()})

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            reads.append("valid response")
            yield json.dumps(batch_status("ended")).encode() if path == BATCH else result().content
            reads.append("over limit")
            yield b" " * 1024
            reads.append("should not be read")
            yield b" "

        async def aclose(self):
            closed.append(True)

    def handler(request):
        nonlocal custom_id
        if request.url.path == BATCHES:
            custom_id = json.loads(request.content)["requests"][0]["custom_id"]
            return httpx.Response(200, json=batch_status("in_progress" if path == BATCH else "ended"))
        if request.url.path == path:
            return httpx.Response(200, stream=Body())  # no Content-Length
        if request.url.path == BATCH + "/cancel":
            return httpx.Response(200)
        return result()

    with patch.object(anthropic, limit_name, 1024, create=True):
        async with mocked(handler) as client:
            provider = anthropic.AnthropicProvider("m", client, options={"batch": True})
            provider.options["batch_poll_seconds"] = 0
            with pytest.raises(ProviderFailure, match="size limit") as raised:
                await provider.complete(CONVERSATION)
    assert raised.value.reason == "invalid_response"
    assert reads == ["valid response", "over limit"]
    assert closed == [True]


async def test_batch_status_size_limit():
    await check_batch_size_limit(BATCH, "MAX_BATCH_STATUS_BYTES")


async def test_batch_results_size_limit():
    await check_batch_size_limit(BATCH + "/results", "MAX_BATCH_RESULTS_BYTES")


async def test_batch_result_failures():
    cases = [({"type": "errored", "error": {"type": "error", "error": {
        "type": "rate_limit_error", "message": "Quota exceeded"}}}, "rate_limited", "Quota exceeded"),
        ({"type": "expired"}, "timed_out", "expired"), ({"type": "canceled"}, "unavailable", "canceled")]
    for result, reason, detail in cases:
        custom_id = None

        def handler(request):
            nonlocal custom_id
            if request.method == "POST" and request.url.path == BATCHES:
                custom_id = json.loads(request.content)["requests"][0]["custom_id"]
                # An already ended batch does not need polling.
                return httpx.Response(200, json=batch_status("ended"))
            assert str(request.url) == RESULTS_URL
            return batch_results(custom_id, result)

        async with mocked(handler) as client:
            provider = anthropic.AnthropicProvider("m", client, options={"batch": True})
            with pytest.raises(ProviderFailure, match=detail) as raised:
                await provider.complete(CONVERSATION)
            assert raised.value.reason == reason


async def test_batch_results_url_cannot_send_credentials_to_another_origin():
    ended = {**batch_status("ended"), "results_url": "https://other.example.test/results"}
    seen = []
    async with mocked(server(ended, seen=seen)) as client:
        provider = anthropic.AnthropicProvider("m", client, options={"batch": True})
        with pytest.raises(ProviderFailure, match="results_url") as raised:
            await provider.complete(CONVERSATION)
    assert raised.value.reason == "invalid_response"
    assert len(seen) == 1


async def test_batch_create_has_its_own_request_timeout():
    seen = []

    async def stalled(request):
        seen.append(request)
        await asyncio.Event().wait()

    async with mocked(stalled) as client:
        provider = anthropic.AnthropicProvider("m", client, request_timeout=0.02, options={"batch": True})
        with pytest.raises(ProviderFailure, match="provider_request_timeout_seconds") as raised:
            await asyncio.wait_for(provider.complete(CONVERSATION), 2)
    assert raised.value.reason == "timed_out"
    assert [(r.method, r.url.path) for r in seen] == [("POST", BATCHES)]


async def test_streamed_tool_turn_and_thinking_round_trip():
    seen = []
    first = message(THINK, {"type": "text", "text": "Reading."}, tool_use("toolu_1"),
                    tool_use("toolu_2", "file_list", {"root": "work"}), stop="tool_use")
    second = message({"type": "thinking", "thinking": "", "signature": "sig-opaque-2"},
                     {"type": "text", "text": "Done."})
    async with mocked(server(streamed(first), streamed(second), seen=seen)) as client:
        provider = anthropic.AnthropicProvider("claude-opus-5-5", client)
        turn = await provider.complete(CONVERSATION)
        assert turn.finish_reason == "tool_calls" and turn.text == "Reading."
        assert [(c["id"], c["name"], c["arguments"]) for c in turn.calls] == [
            ("toolu_1", "file_read", {"root": "work", "path": "note.txt"}), ("toolu_2", "file_list", {"root": "work"})]
        assert turn.usage["thinking_blocks"] == 1
        assert "sig-opaque" not in json.dumps(turn.message)  # the transcript gets the reference only
        conversation = [*CONVERSATION, turn.message,
                        {"role": "tool", "tool_call_id": "toolu_1", "content": '{"ok": true}'},
                        {"role": "tool", "tool_call_id": "toolu_2", "content": '{"ok": true}'},
                        {"role": "user", "content": [{"type": "text", "text": "The image you asked to see: a.png"},
                                                     {"type": "image_url", "image_url": "data:image/png;base64,AAAA"}]}]
        final = await provider.complete(conversation)
    assert (final.text, final.finish_reason) == ("Done.", "stop")
    sent = json.loads(seen[1].content)["messages"]
    assert sent[1] == {"role": "assistant", "content": first["content"]}  # exactly as the API returned it
    assert sent[2] == {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "toolu_1", "content": '{"ok": true}'},
        {"type": "tool_result", "tool_use_id": "toolu_2", "content": '{"ok": true}'},
        {"type": "text", "text": "The image you asked to see: a.png"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}}]}
    assert len(sent) == 3  # tool results and the image share one user turn


async def test_whole_blocks_and_unknown_events_pass_through():
    redacted = {"type": "redacted_thinking", "data": "opaque-redacted"}
    final = message(redacted, {"type": "text", "text": "ok"})
    stream = streamed(final).replace(b"event: message_stop", b"event: something_new\ndata: {\"type\": \"something_new\"}\n\nevent: message_stop")
    seen = []
    async with mocked(server(stream, message({"type": "text", "text": "again"}), seen=seen)) as client:
        provider = anthropic.AnthropicProvider("m", client)
        turn = await provider.complete(CONVERSATION)
        await provider.complete([*CONVERSATION, turn.message, {"role": "user", "content": "more"}])
    assert json.loads(seen[1].content)["messages"][1]["content"][0] == redacted


async def test_forgotten_content_falls_back_to_the_chat_message():
    seen = []
    with patch.object(anthropic, "MAX_KEPT", 1):
        async with mocked(server(message(THINK, tool_use("a"), stop="tool_use"),
                                 message(tool_use("b"), stop="tool_use"), message({"type": "text", "text": "x"}),
                                 seen=seen)) as client:
            provider = anthropic.AnthropicProvider("m", client)
            one = await provider.complete(CONVERSATION)
            await provider.complete(CONVERSATION)  # evicts the first turn's content
            await provider.complete([*CONVERSATION, one.message, {"role": "tool", "tool_call_id": "a", "content": "{}"}])
    assistant = json.loads(seen[2].content)["messages"][1]
    assert assistant == {"role": "assistant", "content": [tool_use("a")]}  # no thinking: it is gone with the memory


async def test_later_system_messages_stay_in_place():
    seen = []
    conversation = [*CONVERSATION, {"role": "assistant", "content": "ok"}, {"role": "system", "content": "Note."},
                    {"role": "user", "content": "go"}]
    async with mocked(server(message({"type": "text", "text": "x"}), seen=seen)) as client:
        await anthropic.AnthropicProvider("m", client).complete(conversation)
    sent = json.loads(seen[0].content)["messages"]
    assert sent[2] == {"role": "system", "content": [{"type": "text", "text": "Note."}]}


async def test_stop_reasons_drops_and_errors():
    cases = [(message({"type": "text", "text": "cut"}, stop="max_tokens"), "length"),
             (message({"type": "text", "text": "no"}, stop="refusal"), "refusal"),
             (message({"type": "text", "text": "full"}, stop="model_context_window_exceeded"), "length")]
    for answer, reason in cases:
        async with mocked(server(answer)) as client:
            assert (await anthropic.AnthropicProvider("m", client).complete(CONVERSATION)).finish_reason == reason
    dropped = message({"type": "text", "text": "ok"}, input_transformations=[
        {"type": "thinking_dropped", "path": "messages.1.content.0", "reason": "prefix_binding_mismatch"}])
    async with mocked(server(dropped)) as client:
        assert (await anthropic.AnthropicProvider("m", client).complete(CONVERSATION)).usage["thinking_dropped"] == 1
    overloaded = sse({"type": "message_start", "message": message(stop=None)},
                     {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}})
    async with mocked(server(overloaded)) as client:
        with pytest.raises(ProviderFailure) as raised:
            await anthropic.AnthropicProvider("m", client).complete(CONVERSATION)
    assert raised.value.reason == "unavailable"
    cut = sse({"type": "message_start", "message": message(stop=None)})
    async with mocked(server(cut)) as client:
        with pytest.raises(ProviderFailure) as raised:
            await anthropic.AnthropicProvider("m", client).complete(CONVERSATION)
    assert raised.value.reason == "invalid_response"


async def test_http_failures_keep_the_key_out_and_529_is_retried():
    for status, reason in ((400, "rejected"), (401, "unauthorized"), (429, "rate_limited")):
        refusal = httpx.Response(status, json={"type": "error", "error": {"type": "x", "message": "Bad thing"}})
        with patch("boring_pirates.common.chat.RETRY_SECONDS", 0.0):
            async with mocked(server(refusal)) as client:
                with pytest.raises(ProviderFailure) as raised:
                    await anthropic.AnthropicProvider("m", client).complete(CONVERSATION)
        assert raised.value.reason == reason and KEY not in str(raised.value) and "Bad thing" in raised.value.detail
    seen = []
    async with mocked(server(httpx.Response(529), message({"type": "text", "text": "ok"}), seen=seen)) as client:
        with patch("boring_pirates.common.chat.BACKOFF_SECONDS", (0.01, 0.01)):
            turn = await anthropic.AnthropicProvider("m", client).complete(CONVERSATION)
    assert (turn.text, len(seen)) == ("ok", 2)


async def test_a_silent_stream_fails_after_the_idle_time():
    async def content():
        yield sse({"type": "message_start", "message": message(stop=None)})
        await asyncio.sleep(5)
        yield b""

    def handler(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=content())
    async with mocked(handler) as client:
        with pytest.raises(ProviderFailure) as raised:
            await anthropic.AnthropicProvider("m", client, request_timeout=2, idle_timeout=0.2).complete(CONVERSATION)
    assert raised.value.reason == "timed_out"


async def test_inspect_known_unknown_and_unreachable():
    entry = {"type": "model", "id": "claude-haiku-5-5", "display_name": "Claude Haiku 5.5", "max_tokens": 128000}
    async with mocked(server(entry)) as client:
        problems, warnings, card = await anthropic.inspect(client, "claude-haiku-5-5", frozenset())
    assert (problems, warnings, card["display_name"], card["max_tokens"]) == ([], [], "Claude Haiku 5.5", 128000)
    async with mocked(server(httpx.Response(404, json={"type": "error"}))) as client:
        problems, _, card = await anthropic.inspect(client, "claude-none", frozenset())
    assert problems and card is None
    async with mocked(server(httpx.Response(500))) as client:
        problems, warnings, _ = await anthropic.inspect(client, "m", frozenset())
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


FLAVOURS = {"haiku": {"active": True, "model": "claude-haiku-5-5", "allowed_tools": base.ALL_TOOLS,
                      "anthropic": {"effort": "medium"}},
            "haiku-batch": {"active": True, "model": "claude-haiku-5-5", "allowed_tools": base.ALL_TOOLS,
                            "anthropic": {"batch": True, "cache_ttl": "1h", "stream": True}},
            "opus": {"active": True, "model": "claude-opus-5-5", "allowed_tools": base.ALL_TOOLS,
                     "anthropic": {"effort": "high", "max_tokens": 64000}, "allow_overrides": True}}


class AnthropicConfigAndLoop(base.TempCase):
    run_with = base.AssignmentTest.run_with
    trail = base.AssignmentTest.trail

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.config = ipc.settings(base.make_site(self.root, profiles=FLAVOURS, provider="anthropic"))

    async def test_config_reads_the_block_and_key(self):
        self.assertEqual(self.config.provider_endpoint, "https://api.anthropic.com/v1")
        self.assertEqual(self.config.profiles["opus"].settings, {"max_tokens": 64000, "effort": "high"})
        self.assertEqual(self.config.key_file.name, "anthropic-api-key")

    async def test_override_output_tokens_stay_under_the_cap(self):
        spec = self.config.profiles["opus"]
        with self.assertRaises(ValueError):  # the flavour's own 64000 is above the default cap of 8192
            apply(spec, {"settings": {"effort": "max"}}, Caps(), anthropic.settings)
        changed, _ = apply(spec, {"settings": {"effort": "max"}}, Caps(max_output_tokens=64000), anthropic.settings)
        self.assertIn(("effort", "max"), changed.options)

    def batch_provider(self, client, **kwargs):
        spec = self.config.profiles["haiku-batch"]
        return anthropic.AnthropicProvider(spec.model, client, allowed_tools=spec.tools, options=spec.settings, **kwargs)

    async def test_batched_tool_round_trip_and_usage_outlast_request_budget(self):
        (self.root / "checkout" / "note.txt").write_text("hello")
        first = message(THINK, tool_use(), stop="tool_use")
        answers = iter([first, message({"type": "text", "text": "Done."})])
        creations, calls, times = [], [], []
        budget = 0.1

        def handler(request):
            calls.append((request.method, request.url.path))
            times.append(asyncio.get_running_loop().time())
            assert 0 < request.extensions["timeout"]["read"] <= budget
            if request.method == "POST" and request.url.path == BATCHES:
                [creation] = json.loads(request.content)["requests"]
                creations.append(creation)
                return httpx.Response(200, json={**batch_status(), "id": f"msgbatch_{len(creations)}"})
            path = f"{BATCHES}/msgbatch_{len(creations)}"
            if request.url.path == path:
                # The first batch takes two polls; the second takes one.
                status = batch_status("in_progress" if len(calls) == 2 else "ended")
                return httpx.Response(200, json={**status, "id": path.rsplit("/", 1)[1],
                                                 "results_url": path + "/results"})
            assert request.url.path == path + "/results"
            return batch_results(creations[-1]["custom_id"], {"type": "succeeded", "message": next(answers)})

        async with mocked(handler) as client:
            provider = self.batch_provider(client, request_timeout=budget)
            # Shorten the test only, after checking the real config. The wait is
            # still longer than the HTTP budget, which applies afresh to each call.
            provider.options["batch_poll_seconds"] = 0.12
            result = await self.run_with(provider, flavour="haiku-batch")
        self.assertEqual((result["state"], result["answer"]), ("completed", "Done."))
        self.assertEqual(calls, [("POST", BATCHES), ("GET", BATCH), ("GET", BATCH), ("GET", BATCH + "/results"),
                                 ("POST", BATCHES), ("GET", BATCHES + "/msgbatch_2"),
                                 ("GET", BATCHES + "/msgbatch_2/results")])
        for poll in (1, 2, 5):
            self.assertGreater(times[poll] - times[poll - 1], budget)
        self.assertNotEqual(creations[0]["custom_id"], creations[1]["custom_id"])
        for creation in creations:
            self.assertRegex(creation["custom_id"], r"^[a-zA-Z0-9_-]{1,64}$")
            params = creation["params"]
            self.assertIs(params["stream"], False)
            self.assertEqual(params["cache_control"], {"type": "ephemeral", "ttl": "1h"})
        sent = creations[1]["params"]["messages"]
        self.assertEqual(sent[1]["content"], first["content"])
        self.assertIn("hello", sent[2]["content"][0]["content"])
        usage = result["usage"]
        self.assertEqual((usage["model_calls"], usage["input_tokens"], usage["output_tokens"],
                          usage["cached_input_tokens"], usage["cache_write_input_tokens"]), (2, 1000, 24, 800, 140))
        turns = [r["data"]["usage"] for r in self.trail() if r["kind"] == "provider_response"]
        self.assertEqual([u["batch"] for u in turns], [True, True])
        self.assertEqual([(u["batch_id"], u["custom_id"]) for u in turns],
                         [(f"msgbatch_{i}", creation["custom_id"]) for i, creation in enumerate(creations, 1)])
        self.assertEqual([u["discount"] for u in turns],
                         [{"mode": "batch", "window": None, "id": f"msgbatch_{i}"} for i in (1, 2)])
        self.assertEqual(usage["discount"], turns[-1]["discount"])

    async def test_job_stop_cancels_batch_and_leaves_no_poll_task(self):
        polling, poll_closed = asyncio.Event(), asyncio.Event()
        calls = []

        async def handler(request):
            calls.append((request.method, request.url.path))
            if request.url.path == BATCH:
                polling.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    poll_closed.set()
            return httpx.Response(200, json=batch_status())

        async with mocked(handler) as client:
            provider = self.batch_provider(client)
            provider.options["batch_poll_seconds"] = 0.01
            tasks = asyncio.all_tasks()
            running = asyncio.create_task(self.run_with(provider, flavour="haiku-batch"))
            try:
                await asyncio.wait_for(polling.wait(), 1)
                running.cancel("client disconnected")
                with self.assertRaises(asyncio.CancelledError):
                    await running
            finally:
                if not running.done():
                    running.cancel()
                    await asyncio.gather(running, return_exceptions=True)
                elif not running.cancelled():
                    running.result()
            self.assertTrue(poll_closed.is_set())
            self.assertEqual(asyncio.all_tasks() - tasks, set())
        self.assertEqual(calls, [("POST", BATCHES), ("GET", BATCH), ("POST", BATCH + "/cancel")])
        self.assertEqual(self.trail()[-1]["data"]["state"], "cancelled")

    async def test_job_deadline_cancels_batch_with_default_poll_interval(self):
        seen = []
        with self.assertLogs("boring_pirates", level="WARNING") as logs:
            error = httpx.Response(500, stream=httpx.ByteStream(b"{}"))
            async with mocked(server(batch_status(), error, seen=seen)) as client:
                result = await self.run_with(self.batch_provider(client), flavour="haiku-batch", timeout=0.1)
        self.assertTrue(any("msgbatch_1" in line and "HTTP 500" in line for line in logs.output))
        [attempt] = [row["data"] for row in self.trail() if row["kind"] == "provider_cancel_attempt"]
        self.assertEqual((attempt["batch_id"], attempt["status"], attempt["cause"]),
                         ("msgbatch_1", "unknown", "HTTP 500"))
        self.assertEqual((result["state"], result["reason"]), ("timed_out", "deadline"))
        self.assertEqual([(r.method, r.url.path) for r in seen], [("POST", BATCHES), ("POST", BATCH + "/cancel")])

    async def test_run_usage_distinguishes_missing_cache_writes_and_thinking_drops_from_zero(self):
        for written, dropped in ((0, 0), (None, 0), (0, None), (None, None)):
            with self.subTest(cache_writes=written, thinking_drops=dropped):
                answer = message({"type": "text", "text": "Done."})
                if written is None:
                    del answer["usage"]["cache_creation_input_tokens"]
                else:
                    answer["usage"]["cache_creation_input_tokens"] = written
                if dropped == 0:
                    answer["input_transformations"] = []
                async with mocked(server(answer)) as client:
                    result = await self.run_with(anthropic.AnthropicProvider("claude-haiku-5-5", client), flavour="haiku")
                self.assertEqual(result["state"], "completed")
                usage = result["usage"]
                self.assertEqual((usage["input_tokens"], usage["output_tokens"], usage["cached_input_tokens"]), (430, 12, 400))
                self.assertEqual((usage["cache_write_input_tokens"], usage["thinking_dropped"]), (written, dropped))

    async def test_loop_reads_a_file_and_the_transcript_keeps_no_thinking(self):
        (self.root / "checkout" / "note.txt").write_text("hello")
        answers = [message(THINK, tool_use("toolu_1"), stop="tool_use"),
                   message({"type": "thinking", "thinking": "", "signature": "sig-opaque-2"},
                           {"type": "text", "text": "It says hello."})]
        seen = []
        async with mocked(server(*answers, seen=seen)) as client:
            result = await self.run_with(anthropic.AnthropicProvider("claude-haiku-5-5", client), flavour="haiku")
        self.assertEqual((result["state"], result["answer"]), ("completed", "It says hello."))
        self.assertEqual((result["usage"]["model_calls"], result["usage"]["input_tokens"],
                          result["usage"]["cached_input_tokens"]), (2, 1000, 800))
        sent = json.loads(seen[1].content)["messages"]
        self.assertEqual(sent[1]["content"][0], THINK)
        self.assertIn("hello", sent[2]["content"][0]["content"])
        transcript = json.dumps(self.trail())
        self.assertNotIn("sig-opaque", transcript)
        self.assertNotIn(KEY, transcript)
