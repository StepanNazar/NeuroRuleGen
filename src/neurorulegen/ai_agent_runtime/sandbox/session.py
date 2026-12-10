"""Sandbox lifecycle contract and local test adapter."""

import asyncio
import os
import sys
import signal
import shlex
import shutil
import tempfile
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Self


@dataclass(frozen=True)
class ExecResult:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool = False


class SandboxSession(ABC):
    @abstractmethod
    async def start(self) -> None: ...

    @abstractmethod
    async def write_files(
        self, files: dict[str, str | bytes], base_dir: str
    ) -> None: ...

    @abstractmethod
    async def read_file(self, path: str) -> str: ...

    @abstractmethod
    async def execute(
        self,
        command: str,
        workdir: str,
        timeout_seconds: int,
        env: dict[str, str] | None = None,
    ) -> ExecResult: ...

    @abstractmethod
    async def stop(self) -> None: ...

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc_value, traceback) -> None:
        await self.stop()


class LocalTempDirSandbox(SandboxSession):
    def __init__(self, python_executable: str | None = None) -> None:
        self.python_executable = python_executable or sys.executable
        self._root: Path | None = None

    async def start(self) -> None:
        if self._root is not None:
            raise RuntimeError("Sandbox session has already been started.")
        self._root = Path(tempfile.mkdtemp(prefix="neurorulegen-sandbox-"))

    def _resolve(self, path: str) -> Path:
        if self._root is None:
            raise RuntimeError("Sandbox session has not been started.")
        pure_path = PurePosixPath(path)
        if ".." in pure_path.parts:
            raise ValueError(f"Path escapes the sandbox: {path}")
        parts = pure_path.parts[1:] if pure_path.is_absolute() else pure_path.parts
        candidate = self._root.joinpath(*parts)
        resolved = candidate.resolve()
        if not resolved.is_relative_to(self._root.resolve()):
            raise ValueError(f"Path escapes the sandbox: {path}")
        return resolved

    async def write_files(
        self, files: dict[str, str | bytes], base_dir: str
    ) -> None:
        base = self._resolve(base_dir)
        base.mkdir(parents=True, exist_ok=True)
        for relative_path, content in files.items():
            path = PurePosixPath(relative_path)
            if path.is_absolute() or ".." in path.parts:
                raise ValueError(f"Invalid sandbox file path: {relative_path}")
            destination = self._resolve(str(PurePosixPath(base_dir) / path))
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(
                content.encode("utf-8") if isinstance(content, str) else content
            )

    async def read_file(self, path: str) -> str:
        return self._resolve(path).read_text(encoding="utf-8")

    async def execute(
        self,
        command: str,
        workdir: str,
        timeout_seconds: int,
        env: dict[str, str] | None = None,
    ) -> ExecResult:
        process = await asyncio.create_subprocess_shell(
            command.replace("python3 ", f"{shlex.quote(self.python_executable)} ", 1),
            cwd=self._resolve(workdir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={
                **os.environ,
                "PYTHONDONTWRITEBYTECODE": "1",
                **(env or {}),
            },
            start_new_session=True,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(), timeout=timeout_seconds
            )
        except TimeoutError:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            stdout, stderr = await process.communicate()
            return ExecResult(
                -1, stdout.decode(errors="replace"), stderr.decode(errors="replace"), True
            )
        return ExecResult(
            process.returncode or 0,
            stdout.decode(errors="replace"),
            stderr.decode(errors="replace"),
        )

    async def stop(self) -> None:
        if self._root is not None:
            await asyncio.to_thread(shutil.rmtree, self._root, ignore_errors=False)
            self._root = None
