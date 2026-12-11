"""The pirate-script/1 JSON contract for a sandboxed local program."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import stat
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from ..common.limits import positive_integer, positive_seconds
from ..common.protocol_json import decode_object
from ..common.providers import ProviderFailure, Turn, valid_request_id
from ..common.tools import TOOLS
from .sandbox import BWRAP, OutputLimit, check_sandbox, exchange

NAME = "script"
NEEDS_KEY = False
USAGE = {"prompt_tokens": 0, "completion_tokens": 0, "prompt_tokens_details": {"cached_tokens": 0},
         "cache_write_input_tokens": 0, "completion_tokens_details": {"reasoning_tokens": 0}, "thinking_dropped": 0}
KEYS = {"command", "timeout_seconds", "max_stdout_bytes", "max_stderr_bytes", "env"}
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
SYSTEM_ENV = {"PATH", "HOME", "LANG", "CREDENTIALS_DIRECTORY", "RUNTIME_DIRECTORY", "STATE_DIRECTORY"}


def validate_endpoint(raw: object) -> None:
    if raw is not None:
        raise ValueError("script takes no provider_endpoint")


def client(key: str | None, timeout: float, *, endpoint: str | None = None) -> nullcontext[None]:
    validate_endpoint(endpoint)
    if key is not None:
        raise ValueError("script takes no provider credential")
    return nullcontext()


def _command(value: object, name: str) -> list[str]:
    if (not isinstance(value, list) or not value
            or any(not isinstance(arg, str) or "\0" in arg for arg in value)
            or not Path(value[0]).is_absolute()):
        raise ValueError(f"profile {name}: script.command must be an argv list with an absolute executable")
    try:
        program = Path(value[0]).resolve(strict=True)
        if not (program.is_relative_to("/usr/bin") or program.is_relative_to("/usr/local/bin")
                or (program.is_relative_to("/opt") and program.parent != Path("/opt"))):
            raise ValueError("script executable must be installed under /usr/bin, /usr/local/bin or an /opt package")
        if not program.is_file() or not os.access(program, os.X_OK):
            raise ValueError("script program is not executable")
        for part in (program, *program.parents):
            info = part.stat()
            if info.st_uid != 0 or stat.S_IMODE(info.st_mode) & 0o022:
                raise ValueError("script executable and its directories must be root-owned and non-writable")
    except (OSError, RuntimeError) as error:
        raise ValueError(f"profile {name}: script executable unavailable: {error}") from None
    return [str(program), *value[1:]]


def settings(raw: object, flavour: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or set(raw) - KEYS:
        raise ValueError(f"profile {flavour}: script needs a settings object with keys from {sorted(KEYS)}")
    env = raw.get("env", {})
    if not isinstance(env, dict) or any(
        not isinstance(k, str) or not ENV_NAME.fullmatch(k) or k in SYSTEM_ENV
        or not isinstance(v, str) or "\0" in v for k, v in env.items()
    ):
        raise ValueError(f"profile {flavour}: invalid script.env entry")
    stdout = positive_integer(raw.get("max_stdout_bytes", 1024 * 1024), "script.max_stdout_bytes")
    stderr = positive_integer(raw.get("max_stderr_bytes", 64 * 1024), "script.max_stderr_bytes")
    if stdout > 1024 * 1024 or stderr > 64 * 1024:
        raise ValueError("script output limits are at most 1 MiB stdout and 64 KiB stderr")
    timeout = raw.get("timeout_seconds")
    return {"command": _command(raw.get("command"), flavour), "env": env, "max_stdout_bytes": stdout,
            "max_stderr_bytes": stderr,
            "timeout_seconds": None if timeout is None else positive_seconds(timeout, "script.timeout_seconds")}


def validate_profile(options: dict[str, Any], forbidden: tuple[Path, ...]) -> None:
    program = Path(options["command"][0])
    bundle = program.parent if program.is_relative_to("/opt") else program
    for root in forbidden:
        if program.is_relative_to(root) or (bundle.is_dir() and root.is_relative_to(bundle)):
            raise ValueError("script executable or bundle overlaps a writable Pirate root")


def _bad(detail: str) -> ProviderFailure:
    return ProviderFailure("invalid_response", detail)


def _turn(output: bytes, messages: list[dict[str, Any]], tools: frozenset[str],
          model: str, diagnostic: str) -> Turn:
    try:
        answer = decode_object(output.decode("utf-8"))
    except (ValueError, RecursionError):
        raise _bad("script stdout must be one UTF-8 JSON object") from None
    if set(answer) - {"text", "tool_calls", "finish_reason"}:
        raise _bad("unknown script response fields")
    text, raw = answer.get("text", ""), answer.get("tool_calls", [])
    if not isinstance(text, str) or not isinstance(raw, list) or (not text.strip() and not raw):
        raise _bad("script must return text or tool calls")
    reason = "tool_calls" if raw else "stop"
    finish_reason = answer.get("finish_reason", reason)
    if not isinstance(finish_reason, str) or finish_reason not in ({reason} if raw else {"stop", "length"}):
        raise _bad("unexpected script finish_reason")
    seen = {message.get("tool_call_id") for message in messages if message.get("role") == "tool"}
    calls = []
    wire = []
    for call in raw:
        if not isinstance(call, dict) or set(call) != {"id", "name", "arguments"}:
            raise _bad("invalid script tool call")
        identity, name, arguments = call["id"], call["name"], call["arguments"]
        if not valid_request_id(identity) or identity in seen:
            raise _bad("invalid or duplicate script tool call ID")
        if not isinstance(name, str) or name not in tools or not isinstance(arguments, dict):
            raise _bad("script tool call must use an allowed tool and object arguments")
        seen.add(identity)
        calls.append(call)
        wire.append({"id": identity, "type": "function",
                     "function": {"name": name, "arguments": json.dumps(arguments)}})
    message: dict[str, Any] = {"role": "assistant", "content": text}
    if wire:
        message["tool_calls"] = wire
    return Turn(message, calls, text, finish_reason, dict(USAGE), model, diagnostic or None)


class Provider:
    def __init__(self, model: str, _: object, timeout: float, tools: frozenset[str],
                 options: dict[str, Any], *, pirate: str, flavour: str, max_turns: int):
        self.model, self.tools, self.options = model, tools, options
        self.pirate, self.flavour, self.max_turns = pirate, flavour, max_turns
        configured = options["timeout_seconds"]
        if configured is not None and configured > timeout:
            raise ValueError("script.timeout_seconds exceeds provider_request_timeout_seconds")
        self.timeout = min(60.0, timeout) if configured is None else configured

    async def complete(self, messages: list[dict[str, Any]]) -> Turn:
        payload = {"protocol": "pirate-script/1", "pirate": self.pirate, "flavour": self.flavour, "model": self.model,
                   "tools": [tool for tool in TOOLS if tool["name"] in self.tools], "messages": messages,
                   "turn": sum(message.get("role") == "assistant" for message in messages) + 1,
                   "max_turns": self.max_turns, "workdir": "/tmp"}
        options = self.options
        if not os.access(BWRAP, os.X_OK) or not os.access(options["command"][0], os.X_OK):
            raise ProviderFailure("unavailable", "script executable or sandbox is unavailable")
        try:
            status, data, error = await exchange(options["command"], options["env"], json.dumps(payload).encode(),
                                                 self.timeout, options["max_stdout_bytes"], options["max_stderr_bytes"])
        except TimeoutError:
            raise ProviderFailure("timed_out", "script turn timed out") from None
        except OutputLimit as exc:
            raise _bad(str(exc)) from None
        except OSError as exc:
            raise ProviderFailure("unavailable", f"could not start script sandbox: {exc}") from None
        diagnostic = error.decode(errors="replace")
        if status:
            raise ProviderFailure("rejected", diagnostic[-2000:] or f"script exited {status}")
        return _turn(data, messages, self.tools, self.model, diagnostic)


async def inspect(_: object, model: str, tools: frozenset[str],
                  options: dict[str, Any]) -> tuple[list[str], list[str], dict[str, str] | None]:
    program = Path(options["command"][0])
    try:
        await asyncio.to_thread(check_sandbox)
        with program.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
    except (OSError, ValueError) as error:
        return [str(error)], [], None
    return [], [], {"id": model, "server": NAME, "command": program.name, "sha256": digest}
