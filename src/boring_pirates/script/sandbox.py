"""Run one program in a fresh sandbox with no host IPC or network."""
from __future__ import annotations

import asyncio
import os
import subprocess
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path

from boring_worker_kit.settlement import settled

BWRAP = Path("/usr/bin/bwrap")


def sandbox(command: Sequence[str], environment: Mapping[str, str]) -> list[str]:
    program = Path(command[0])
    args = [str(BWRAP), "--unshare-all", "--unshare-user", "--disable-userns",
            "--die-with-parent", "--new-session", "--clearenv", "--cap-drop", "ALL",
            "--ro-bind", "/usr", "/usr"]
    for directory in ("/bin", "/lib", "/lib64"):
        if Path(directory).is_dir():
            args += ["--ro-bind", directory, directory]
    if program.is_relative_to("/opt"):
        args += ["--ro-bind", str(program.parent), str(program.parent)]
    for name, value in {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": "/tmp", **environment}.items():
        args += ["--setenv", name, value]
    return [*args, "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
            "--chdir", "/tmp", "--", *command]


def check_sandbox() -> None:
    try:
        result = subprocess.run(sandbox(["/usr/bin/true"], {}), env={}, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError(f"script sandbox unavailable: {error}") from None
    if result.returncode:
        reason = result.stderr.decode(errors="replace").strip()
        raise ValueError(f"script sandbox unavailable: {reason[:400]}")


class OutputLimit(ValueError):
    """The program sent more stdout than the flavour permits."""


async def _read(pipe: asyncio.StreamReader, limit: int, *, tail: bool) -> bytes:
    data = bytearray()
    while chunk := await pipe.read(8192):
        data.extend(chunk)
        if len(data) > limit:
            if not tail:
                raise OutputLimit("script stdout exceeded its byte limit")
            del data[:-limit]
    return bytes(data)


async def _send(pipe: asyncio.StreamWriter, data: bytes) -> None:
    with suppress(BrokenPipeError, ConnectionResetError):
        pipe.write(data)
        await pipe.drain()
    pipe.close()


async def _reap(process: asyncio.subprocess.Process, readers: Sequence[asyncio.Task[object]]) -> None:
    if process.returncode is None:
        with suppress(ProcessLookupError):
            process.kill()  # bwrap tears down the PID namespace, including detached descendants.
    for reader in readers:
        reader.cancel()
    await asyncio.gather(*readers, return_exceptions=True)
    await process.communicate()


async def exchange(command: Sequence[str], env: Mapping[str, str], payload: bytes,
                   timeout: float, stdout_limit: int, stderr_limit: int) -> tuple[int, bytes, bytes]:
    process = None
    tasks: list[asyncio.Task[object]] = []

    def own(child: asyncio.subprocess.Process) -> None:
        nonlocal process
        process = child

    try:
        async with asyncio.timeout(timeout):
            child = await settled(asyncio.create_subprocess_exec(
                *sandbox(command, env), env={}, cwd="/", stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE), own)
            process = child
            assert child.stdin is not None and child.stdout is not None and child.stderr is not None
            send = asyncio.create_task(_send(child.stdin, payload))
            out = asyncio.create_task(_read(child.stdout, stdout_limit, tail=False))
            err = asyncio.create_task(_read(child.stderr, stderr_limit, tail=True))
            tasks.extend((send, out, err))
            await asyncio.gather(send, out, err)
            return await child.wait(), out.result(), err.result()
    finally:
        if process is not None:
            await settled(_reap(process, tasks))
