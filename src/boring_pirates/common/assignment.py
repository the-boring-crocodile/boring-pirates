"""One bounded assignment: the model loop, its file tools and its transcript."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import suppress
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from .claims import check as check_claims
from .files import CheckoutFiles
from .hints import hint
from .history import FileHistory
from .images import attach, read_image
from .limits import MAX_ANSWER, MAX_CONVERSATION, MAX_TOOL_RESULT
from .profiles import ResolvedProfile
from .providers import (OPENAI_COMPLETION_WINDOWS, REMOTE_CANCEL_SECONDS, ProviderCancelled,
                        ProviderFailure, RemoteObserver, Turn, valid_request_id)
from .runtime import ToolRuntime
from .tools import NAMES as TOOLS
from boring_worker_kit.settlement import settled
from boring_worker_kit.outcomes import Refused
from boring_outcomes import Failed
from .outcomes import failure_data
from boring_worker_kit.services import ServiceFailure
from boring_worker_kit.task_client import ContainmentError
from boring_worker_kit.execution import ForegroundInterrupted

log = logging.getLogger(__name__)

MAX_WRITE_ACTIONS = 32
MAX_TOOL_ERRORS = 32
MAX_TOOL_ERROR_TEXT = 256  # characters; the tool name is cut to 64
SAVE_PROBLEMS = ("save_to_refused", "save_to_failed")  # a service_call save that did not land
# A turn with neither text nor a tool call is asked again, at most this often per
# assignment. Local servers can drop a tool call they fail to parse (observed:
# Ollama 0.40.10 with Gemma 4, about every second turn after a file read); a new
# sample usually parses. Exhausted empty answers are incomplete, with receipts kept.
EMPTY_TURN_RETRIES = 3
WRITE_REMINDER = ("You have made {calls} tool calls and written no file yet. Write the file the "
                  "assignment asks for now, with what you have; list what you could not settle "
                  "under DOUBTS. Do not look up more first.")
DIGEST = "\n\n---\nKey rules from the handbook (a reminder, not a new task):\n\n{digest}"


def with_digest(messages: list[dict[str, Any]], digest: str) -> list[dict[str, Any]]:
    """The conversation to send, with the digest at the very end; history keeps none of it.

    Appended to the last message (the prompt on the first call, then the latest tool
    result), not sent as a user message of its own: Gemma 4 answered such a message
    as a new task ("ready for the task details") after its work was done. After an
    image the digest is a text part of that message."""
    block = DIGEST.format(digest=digest)
    last = messages[-1]
    if last.get("role") in ("user", "tool") and isinstance(last.get("content"), str):
        return [*messages[:-1], {**last, "content": last["content"] + block}]
    if last.get("role") == "user" and isinstance(last.get("content"), list):  # an image (view_image)
        return [*messages[:-1], {**last, "content": [*last["content"], {"type": "text", "text": block.lstrip()}]}]
    return [*messages, {"role": "user", "content": block.lstrip()}]


class _Provider(Protocol):
    async def complete(self, messages: list[dict[str, Any]], /) -> Turn: ...


@runtime_checkable
class _TrackedProvider(Protocol):
    async def complete_tracked(self, messages: list[dict[str, Any]], *,
                               observe: RemoteObserver, cleanup_deadline: float) -> Turn: ...


def _turn_usage(provider: str, reported: dict[str, Any]) -> dict[str, Any]:
    """Only the matching adapter may report a discount. Build the marker here,
    rather than forwarding arbitrary accounting metadata from a chat server."""
    reserved = {"discount", "completion_window", "response_id", "batch", "batch_id", "custom_id"}
    result = {key: value for key, value in reported.items() if key not in reserved}
    window, response_id = reported.get("completion_window"), reported.get("response_id")
    batch_id, custom_id = reported.get("batch_id"), reported.get("custom_id")
    if provider == "openai" and isinstance(window, str) and window in OPENAI_COMPLETION_WINDOWS:
        result["completion_window"] = window
        if valid_request_id(response_id):
            result["discount"] = {"mode": "window", "window": window, "id": response_id}
    if provider == "anthropic" and reported.get("batch") is True and valid_request_id(batch_id):
        result["discount"] = {"mode": "batch", "window": None, "id": batch_id}
        result.update(batch=True, batch_id=batch_id)
        if valid_request_id(custom_id):
            result["custom_id"] = custom_id
    return result


async def run(provider: _Provider, checkout: Path, profile: ResolvedProfile, history: FileHistory,
              prompt: str, timeout: float, runtime: ToolRuntime | None = None, *,
              cancellation_reason: Callable[[], str | None] | None = None) -> Mapping[str, object]:
    """Return the outcome as data; raise only for failures (and cancellation)."""
    started = time.monotonic()
    count_fields = ("input_tokens", "output_tokens", "cached_input_tokens",
                    "cache_write_input_tokens", "reasoning_tokens", "thinking_dropped")
    usage: dict[str, Any] = {"provider": profile.spec.provider, "requested_model": profile.spec.model,
                   "reported_model": None, "model_calls": 0, **dict.fromkeys(count_fields, 0),
                   "tool_calls": 0, "finish_reason": None,
                   "empty_turn_retries": 0, "service_calls": 0, "write_reminders": 0, "digest_calls": 0}
    models: set[str] = set()
    writes: list[dict[str, object]] = []
    errors: list[dict[str, str | None]] = []
    pending = False

    def add(key: str, count: object) -> None:
        known = type(count) is int and count >= 0 and usage[key] is not None
        usage[key] = usage[key] + count if known else None

    def record_usage(reported: dict[str, Any], *, count_turn: bool = True) -> dict[str, Any]:
        turn_usage = _turn_usage(profile.spec.provider, reported)
        # The run summary keeps the last marker; the transcript keeps every ID.
        for key in ("discount", "completion_window"):
            if key in turn_usage:
                usage[key] = turn_usage[key]
        if count_turn:
            usage["model_calls"] += 1
            add("input_tokens", turn_usage.get("prompt_tokens"))
            add("output_tokens", turn_usage.get("completion_tokens"))
            details = turn_usage.get("prompt_tokens_details")
            add("cached_input_tokens", details.get("cached_tokens") if isinstance(details, dict) else None)
            add("cache_write_input_tokens", turn_usage.get("cache_write_tokens"))
            details = turn_usage.get("completion_tokens_details")
            add("reasoning_tokens", details.get("reasoning_tokens") if isinstance(details, dict) else None)
            add("thinking_dropped", turn_usage.get("thinking_dropped"))
        return turn_usage

    def finish(state: str, reason: str | None = None, answer: str | None = None) -> Mapping[str, object]:
        if pending:  # a provider call was unanswered: its counts are unknown
            usage.update(dict.fromkeys(count_fields, None))
        usage["reported_model"] = next(iter(models)) if len(models) == 1 else None
        history.append("outcome", {"state": state, "reason": reason})
        result = {"state": state, "reason": reason, "answer": answer, "usage": usage,
                  "write_actions": writes[:MAX_WRITE_ACTIONS], "write_actions_count": len(writes),
                  "tool_errors": errors[:MAX_TOOL_ERRORS], "tool_errors_count": len(errors),
                  "elapsed_seconds": round(time.monotonic() - started, 3)}
        files = check_claims(answer, writes)  # only when the answer has a FILES line
        if files is not None:
            result["files_check"] = files
        return result

    own_runtime = runtime is None
    runtime = runtime or ToolRuntime()
    files = CheckoutFiles(checkout, profile.spec.files, profile.spec.workdir)
    deadline = asyncio.get_running_loop().time() + timeout
    messages = [{"role": "system", "content": profile.system_message()}, {"role": "user", "content": prompt}]
    seen: set[str] = set()

    async def complete_turn(sent: list[dict[str, Any]], turn_number: int) -> Turn:
        if not isinstance(provider, _TrackedProvider):
            return await provider.complete(sent)

        def observe(kind: str, identifiers: dict[str, str]) -> None:
            try:
                history.append(kind, {"turn": turn_number, **identifiers})
            except (OSError, ValueError):
                if kind != "provider_submission":
                    # The normal transcript is unavailable. Leave the recovery ID
                    # in the Pirate's own service log before unwinding.
                    log.error("could not write %s for job %s turn %d: %s",
                              kind, history.header["job_id"], turn_number, identifiers)
                raise

        # The worker waits an extra 15 s for cleanup and reply. Remote cancellation
        # can use at most three seconds of that reserve on assignment timeout.
        return await provider.complete_tracked(sent, observe=observe,
                                               cleanup_deadline=deadline + REMOTE_CANCEL_SECONDS)

    async def steps() -> Mapping[str, object]:
        nonlocal pending
        last_progress = ""
        for turn_number in range(1, profile.spec.max_turns + 1):
            if len(json.dumps(messages, ensure_ascii=False).encode()) > MAX_CONVERSATION:
                return finish("incomplete", "conversation_limit")
            pending = True
            sent = messages
            if profile.digest:  # on every call, at the end; not kept in history
                sent = with_digest(messages, profile.digest)
                usage["digest_calls"] += 1
            try:
                turn = await complete_turn(sent, turn_number)
            except ProviderCancelled as cancelled:
                turn_usage = record_usage(cancelled.usage, count_turn=False)
                with suppress(OSError, ValueError):
                    history.append("provider_cancelled", {"usage": turn_usage})
                # Python 3.12 wait_for recognizes its deadline by the exact
                # CancelledError type. Provider metadata is already recorded.
                raise asyncio.CancelledError(*cancelled.args) from cancelled
            except ProviderFailure as failure:
                data: dict[str, Any] = {"reason": failure.reason, "detail": failure.detail[:2000]}
                if failure.usage is not None:
                    pending = False
                    data["usage"] = record_usage(failure.usage)
                history.append("provider_failure", data)
                return finish("failed", "provider_" + failure.reason)
            pending = False
            turn_usage = record_usage(turn.usage)
            usage["finish_reason"] = turn.finish_reason
            if turn.model is not None:
                models.add(turn.model)
            history.append("provider_response", {"message": turn.message, "actual_model": turn.model,
                                                 "finish_reason": turn.finish_reason, "usage": turn_usage,
                                                 **({"diagnostics": turn.diagnostics} if turn.diagnostics else {})})
            messages.append(turn.message)
            if turn.text.strip():
                last_progress = turn.text.strip()
            if turn.finish_reason in ("length", "model_length"):
                return finish("incomplete", "truncated")
            if turn.finish_reason not in ("stop", "tool_calls"):
                return finish("incomplete", "finish_reason_" + turn.finish_reason)
            if not turn.calls and not turn.text.strip() and usage["empty_turn_retries"] < EMPTY_TURN_RETRIES:
                # Ask again without keeping the empty turn; it costs a turn of max_turns.
                usage["empty_turn_retries"] += 1
                messages.pop()
                history.append("empty_turn", {"retry": usage["empty_turn_retries"]})
                continue
            if not turn.calls:
                if not turn.text.strip():
                    return finish("incomplete", "empty_answer", answer=turn.text)
                if len(turn.text.encode()) > MAX_ANSWER:
                    return finish("incomplete", "answer_limit")
                return finish("completed", answer=turn.text)
            # A turn's calls run in order. One that failed (it may have had effects) stops the
            # rest; a refusal does not (nothing ran, and writes are hash-checked anyway).
            failed_before: str | None = None
            image: tuple[str, str] | None = None  # (path, data URL) to show after this turn's results
            for call in turn.calls:
                if call["id"] in seen:
                    raise ValueError("duplicate tool-call ID")
                seen.add(call["id"])
                outcome: dict[str, Any]
                if failed_before is not None:
                    # Every call needs an answer; this one was never started.
                    outcome = {"ok": False, "status": "not_started",
                               "error": f"not run: call {failed_before} before it in this turn failed"}
                    history.append("tool_result", {"id": call["id"], **outcome})
                    messages.append({"role": "tool", "tool_call_id": call["id"],
                                     "content": json.dumps(outcome, ensure_ascii=True)})
                    continue
                usage["tool_calls"] += 1
                history.append("tool_intent", call)
                try:
                    if "error" in call:  # malformed by the model; the provider says what
                        raise Refused("invalid_request", call["error"])
                    if call["name"] == "service_call":
                        budget = profile.spec.max_service_calls
                        if budget is not None and usage["service_calls"] >= budget:
                            raise Refused("limit", f"service_call budget of {budget} for this assignment is used up: "
                                             "write your result now with what you have; list the gaps under DOUBTS")
                        usage["service_calls"] += 1
                    if call["name"] not in profile.spec.tools:
                        allowed = ", ".join(sorted(profile.spec.tools)) or "none"
                        known = "is disabled by profile" if call["name"] in TOOLS else "is unknown"
                        raise Refused("invalid_request", f"tool {call['name']!r} {known}; allowed tools: {allowed}")
                    # Bound now: a cancelled call may settle after the loop moved on.
                    def record_write(value: dict[str, Any], call: dict[str, Any] = call) -> None:
                        if call["name"] in {"file_write", "file_patch", "file_write_bytes"}:
                            writes.append({"root": call["arguments"].get("root", "work"),
                                           "path": call["arguments"]["path"], **value})
                        elif call["name"] == "service_call" and isinstance(value, dict) \
                                and isinstance(value.get("saved_to"), dict):
                            writes.append(dict(value["saved_to"]))  # an answer saved with save_to is a write
                    def cancelled_result(value: dict[str, Any], call: dict[str, Any] = call,
                                         record_write: Callable[[dict[str, Any]], None] = record_write) -> None:
                        # A file tool or save that settled after the assignment stopped waiting: a
                        # cancellation, or (a save only) its own timeout, as the kit's landed_after says.
                        record_write(value)
                        after_timeout = isinstance(value, dict) and value.get("landed_after") == "timeout"
                        history.append("tool_result", {"id": call["id"], "ok": True, "value": value,
                                                       "settled_after_timeout" if after_timeout
                                                       else "settled_after_cancellation": True})
                    if call["name"] == "view_image":
                        if image is not None:
                            raise Refused("limit", "one image per turn; ask for the next image in a later turn")
                        args = call["arguments"]
                        if set(args) != {"root", "path"} or not all(isinstance(args[k], str) for k in args):
                            raise Refused("invalid_request", "view_image arguments: exactly root and path, both strings")
                        value, url = await read_image(files, call["id"], args["root"], args["path"])
                        image = (args["path"], url)
                    else:
                        value = await runtime.dispatch(files, profile.spec, call, deadline, cancelled_result)
                    record_write(value)
                    if len(json.dumps(value, ensure_ascii=True).encode()) > MAX_TOOL_RESULT:
                        raise Failed("limit", "tool result exceeds limit",
                                     effects="unknown" if call["name"] == "service_call" else "completed")
                    outcome = {"ok": True, "value": value}
                    save = (next((code for code in SAVE_PROBLEMS if code in value), None)
                            if call["name"] == "service_call" and isinstance(value, dict) else None)
                    if save is not None:
                        # The service ran and answered, but save_to did not land (refused,
                        # failed or unknown): the model gets the answer and a failure, and the
                        # rest of this turn's calls, which may rely on the file, do not run
                        # (review finding F1, 2026-10-25).
                        detail = value[save] if isinstance(value[save], dict) else {}
                        message = (f"the service answered, but its answer was not saved ({save}"
                                   + (f": {detail.get('code') or detail.get('message')}" if detail else "") + ")")
                        outcome = {"ok": False, "value": value,
                                   "failure": Failed(save, message,
                                       effects="unknown" if save == "save_to_failed" else "completed").as_data()}
                        errors.append({"tool": "service_call", "error": message[:MAX_TOOL_ERROR_TEXT],
                                       "status": "failed"})

                except Refused as error:
                    data = error.as_data()
                    outcome = {"ok": False, "refusal": data}
                    next_step = hint(call["name"], data, profile.spec.tools)
                    if next_step:
                        outcome["hint"] = next_step
                    fields = data.get("fields")  # argument names only, never values
                    text = str(error) + (f" (fields: {', '.join(map(str, fields))})"
                                         if isinstance(fields, list) and fields else "")
                    errors.append({"tool": call["name"][:64], "error": text[:MAX_TOOL_ERROR_TEXT]})
                except ContainmentError:
                    raise  # admission is poisoned by the shared executor; fatal cleanup failure
                except (Failed, ServiceFailure, ForegroundInterrupted, RuntimeError, OSError) as error:
                    outcome = {"ok": False, "failure": failure_data(error)}
                    errors.append({"tool": call["name"][:64], "error": outcome["failure"]["message"][:MAX_TOOL_ERROR_TEXT], "status": "failed"})
                except (ValueError, UnicodeError, TypeError) as error:
                    # Typed input refusals were caught above. An untyped programming/decoding
                    # error after dispatch has unknown effects.
                    outcome = {"ok": False, "failure": failure_data(error)}
                    name = call["name"][:64] if isinstance(call["name"], str) else None
                    errors.append({"tool": name, "error": outcome["failure"]["message"][:MAX_TOOL_ERROR_TEXT], "status": "failed"})
                history.append("tool_result", {"id": call["id"], **outcome})
                messages.append({"role": "tool", "tool_call_id": call["id"],
                                 "content": json.dumps(outcome, ensure_ascii=True)})
                if "failure" in outcome:
                    failed_before = call["id"]
            if image is not None:  # after every tool result of the turn, as the next user message
                attach(messages, *image)
            reminder = profile.spec.write_reminder_after
            if (reminder is not None and not writes and not usage["write_reminders"]
                    and usage["tool_calls"] >= reminder):
                usage["write_reminders"] = 1
                history.append("write_reminder", {"tool_calls": usage["tool_calls"]})
                messages.append({"role": "user", "content": WRITE_REMINDER.format(calls=usage["tool_calls"])})
        receipt = (f"Incomplete (turn limit). {usage['tool_calls']} tool calls, "
                   f"{len(writes)} recorded writes, {len(errors)} tool errors.")
        if last_progress:
            receipt += "\nLast assistant update (partial):\n"
            room = MAX_ANSWER - len(receipt.encode())
            progress = last_progress.encode()
            if len(progress) > room:
                marker = "\n[update truncated]"
                receipt += progress[:room - len(marker)].decode("utf-8", errors="ignore") + marker
            else:
                receipt += last_progress
        else:
            receipt += "\nThe assistant supplied no progress text. Tool results are in the assignment history."
        return finish("incomplete", "turn_limit", answer=receipt)

    try:
        try:
            return await asyncio.wait_for(steps(), timeout)
        except asyncio.TimeoutError:
            return finish("timed_out", "deadline")
    except BaseException as error:
        state = "cancelled" if isinstance(error, asyncio.CancelledError) else "failed"
        reason = cancellation_reason() if state == "cancelled" and cancellation_reason else None
        with suppress(OSError, ValueError):  # the original error is raised regardless
            history.append("outcome", {"state": state, "reason": reason or str(error) or type(error).__name__,
                                       "write_actions_count": len(writes)})
        raise
    finally:
        await settled(asyncio.to_thread(files.close))
        if own_runtime:
            await runtime.close()
