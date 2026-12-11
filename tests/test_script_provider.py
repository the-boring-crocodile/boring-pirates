from __future__ import annotations

import asyncio
import json
import os
import secrets
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from boring_pirates.common import ipc, overrides
from boring_pirates.common.providers import ProviderFailure
from boring_pirates.common.runtime import Services
from boring_pirates.script import Provider, settings
from boring_pirates.script.provider import _turn
from boring_pirates.script.sandbox import check_sandbox
from test_pirates import SocketCase, make_site, records


PYTHON = "/usr/bin/python3"
ECHO = r"""
import json, os, socket, sys
request = json.load(sys.stdin)
assert request["protocol"] == "pirate-script/1"
assert request["flavour"] == "dummy"
assert request["max_turns"] == 4
assert request["workdir"] == os.getcwd() == "/tmp"
assert [item["name"] for item in request["tools"]] == ["service_call"]
assert "CREDENTIALS_DIRECTORY" not in os.environ
assert not os.path.exists("/run/boring-crocodile-authority")
assert not os.path.exists("/home")
assert {name for _, name in socket.if_nameindex()} <= {"lo"}
turn = request["turn"]
result = [json.loads(message["content"]) for message in request["messages"] if message["role"] == "tool"]
assert len(result) == turn - 1
assert all(value["ok"] and value["value"]["echo"] == index for index, value in enumerate(result, start=1))
if turn <= 2:
    print(json.dumps({"tool_calls": [{"id": f"dummy-{turn}", "name": "service_call",
                                      "arguments": {"service": "dummy-service", "tool": "echo",
                                                    "arguments": {"index": turn}}}]}))
else:
    print(json.dumps({"text": "DUMMY OK"}))
print("dummy diagnostic", file=sys.stderr)
"""


def config(text, **overrides):
    return {"command": [PYTHON, "-I", "-c", text], **overrides}


def provider(text, **overrides):
    return Provider("dummy", None, 4, frozenset(), settings(config(text, **overrides), "dummy"),
                    pirate="parrot", flavour="dummy", max_turns=4)


def test_script_command_cannot_be_overridden(tmp_path):
    site = make_site(tmp_path, provider="script", profiles={
        "dummy": {"active": True, "model": "dummy", "allow_overrides": True, "script": config(ECHO)}})
    environment = {"RUNTIME_DIRECTORY": str(tmp_path), "STATE_DIRECTORY": str(tmp_path / "history")}
    spec = ipc.settings(site, environment=environment).profiles["dummy"]
    with pytest.raises(ValueError, match="cannot change the installed script"):
        overrides.apply(spec, {"settings": config("print('arbitrary command')")}, overrides.Caps(), settings)
    scoped, _ = overrides.apply(spec, {"max_turns": 2}, overrides.Caps(), settings)
    assert scoped.max_turns == 2 and scoped.options == spec.options


def require_bwrap():
    try:
        check_sandbox()
    except ValueError as exc:
        pytest.skip(str(exc))


class ScriptJobTest(SocketCase):
    async def test_real_listener_setup_and_script_turns_without_a_key(self):
        require_bwrap()
        site = make_site(self.root, provider="script", profiles={
            "dummy": {"active": True, "model": "dummy", "max_turns": 4,
                      "allowed_tools": ["service_call"], "allowed_services": ["dummy-service"],
                      "script": config(ECHO)}})
        secret_dir = os.environ.pop("CREDENTIALS_DIRECTORY")
        self.addCleanup(os.environ.__setitem__, "CREDENTIALS_DIRECTORY", secret_dir)
        assert ipc.check_config(site)["credential"] == "not required"
        authority = AsyncMock()
        authority.request.return_value = {"caller": "pirate/parrot", "token": "fake-secret",
                                          "grant": {"name": "dummy-service", "url": "http://service.test/mcp"}}

        async def service(name, tool, arguments, token, **_):
            assert (name, tool, token) == ("dummy-service", "echo", "fake-secret")
            return {"echo": arguments["index"]}

        async def exercise(pirate):
            self.parrot = pirate
            pirate.register_glob = str(self.root / "ponds" / "*" / "register.sock")
            await self.admit_fixture()
            pirate.runtime.authority = authority
            self.path = self.root / "listen.sock"
            try:
                async with await asyncio.start_unix_server(pirate.handle, path=self.path):
                    described = (await self.ask("describe", "dummy"))["result"]
                    assert described["profile"]["script"]["model_card"]["server"] == "script"
                    job_id, reply = await self.run_job("dummy")
                result = reply["result"]
                assert result["state"] == "completed" and result["answer"] == "DUMMY OK"
                usage = result["usage"]
                assert usage["provider"] == "script" and usage["model_calls"] == 3
                assert usage["service_calls"] == 2 and usage["input_tokens"] == usage["output_tokens"] == 0
                assert authority.request.await_count == 2
                trace = records(self.root / "history" / (job_id + ".jsonl"))
                turns = [r["data"] for r in trace if r["kind"] == "provider_response"]
                assert len(turns) == 3 and all(t["diagnostics"].strip() == "dummy diagnostic" for t in turns)
                assert "fake-secret" not in json.dumps(trace)
            finally:
                await pirate.runtime.close()

        with patch.object(ipc, "serve_instance", exercise), patch.object(Services, "call", side_effect=service):
            await ipc.serve(site)

    async def test_runtime_failures_and_output_limits(self):
        require_bwrap()
        examples = [
            ("print('x' * 60000)", {"max_stdout_bytes": 64}, "invalid_response", "byte limit"),
            ("import sys; sys.stderr.write('x' * 9000 + 'tail'); sys.exit(5)",
             {"max_stderr_bytes": 64}, "rejected", "tail"),
            ("import time; time.sleep(30)", {"timeout_seconds": 0.3}, "timed_out", "timed out"),
        ]
        for body, parameters, reason, detail in examples:
            with self.subTest(reason=reason), self.assertRaises(ProviderFailure) as caught:
                await provider(body, **parameters).complete([])
            assert caught.exception.reason == reason and detail in caught.exception.detail

    async def test_cancel_reaps_a_detached_descendant(self):
        require_bwrap()
        marker = "brp-" + secrets.token_hex(4)
        body = f"""
import ctypes, os, time
if os.fork() == 0:
    os.setsid()
    ctypes.CDLL(None).prctl(15, {marker.encode()!r}, 0, 0, 0)
    time.sleep(25)
else:
    time.sleep(25)
"""
        task = asyncio.create_task(provider(body).complete([]))

        def running():
            for proc in Path("/proc").iterdir():
                if not proc.name.isdecimal():
                    continue
                try:
                    if (proc / "comm").read_text().strip() == marker:
                        if (proc / "stat").read_text().rsplit(")", 1)[1].split()[0] != "Z":
                            return True
                except (FileNotFoundError, ProcessLookupError, PermissionError):
                    pass
            return False

        try:
            async with asyncio.timeout(2):
                while not running():
                    await asyncio.sleep(.01)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            assert not running()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


CALL = {"id": "turn-1", "name": "service_call", "arguments": {}}


@pytest.mark.parametrize("data", [
    b"not-json", b"{} {}", b"{}", b'{"text":"x","finish_reason":[]}',
    json.dumps({"tool_calls": [CALL, CALL]}).encode(),
    json.dumps({"tool_calls": [{**CALL, "name": "not-allowed"}]}).encode(),
    json.dumps({"tool_calls": [{**CALL, "arguments": "not-object"}]}).encode(),
])
def test_bad_script_responses(data):
    with pytest.raises(ProviderFailure, match="provider_invalid_response"):
        _turn(data, [], frozenset({"service_call"}), "dummy", "")


@pytest.mark.parametrize("options", [
    {"command": ["python3"]}, {"command": ["/usr/bin/no-such-program-20261207"]},
    {"env": {"CREDENTIALS_DIRECTORY": "/run/credentials"}}, {"env": {"PATH": "/tmp"}},
    {"max_stderr_bytes": 2**20}, {"made_up": True},
])
def test_refuse_invalid_setting(options):
    with pytest.raises(ValueError):
        settings({**config(""), **options}, "dummy")
