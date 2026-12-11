"""Modal-backed sandbox adapter for production rule execution."""

from __future__ import annotations

import asyncio
import io
import logging
import shlex
import tarfile
from functools import lru_cache
from pathlib import PurePosixPath

import modal

from neurorulegen.ai_agent_runtime.sandbox.session import (
    ExecResult,
    SandboxSession,
)

logger = logging.getLogger(__name__)


class ModalSandboxSession(SandboxSession):
    def __init__(
        self,
        app_name: str = "neurorulegen-sandbox",
        python_version: str = "3.12",
        pip_packages: tuple[str, ...] = ("libcst", "networkx", "grimp"),
        sandbox_timeout: int = 300,
        idle_timeout: int = 60,
        token_id: str | None = None,
        token_secret: str | None = None,
    ) -> None:
        self._app_name = app_name
        self._python_version = python_version
        self._pip_packages = pip_packages
        self._sandbox_timeout = sandbox_timeout
        self._idle_timeout = idle_timeout
        self._token_id = token_id or None
        self._token_secret = token_secret or None
        self._client: modal.Client | None = None
        self._sandbox: modal.Sandbox | None = None

    async def start(self) -> None:
        if self._sandbox is not None:
            raise RuntimeError("Sandbox session has already been started.")
        if (self._token_id is None) != (self._token_secret is None):
            raise ValueError(
                "Both Modal token ID and token secret must be configured together."
            )
        if self._token_id is not None and self._token_secret is not None:
            self._client = await modal.Client.from_credentials.aio(
                self._token_id, self._token_secret
            )
        client = self._client
        try:
            app = await modal.App.lookup.aio(
                self._app_name, create_if_missing=True, client=client
            )
            image = self._build_image(self._python_version, self._pip_packages)
            self._sandbox = await modal.Sandbox.create.aio(
                app=app,
                image=image,
                workdir="/workspace",
                timeout=self._sandbox_timeout,
                idle_timeout=self._idle_timeout,
                block_network=True,
                env={"PYTHONPATH": "/workspace", "PYTHONDONTWRITEBYTECODE": "1"},
                client=client,
                memory=(128, 4096), # (request, limit)
            )
            await self._sandbox.wait_until_ready.aio()
        except Exception:
            await self.stop()
            raise

    @staticmethod
    @lru_cache(maxsize=16)
    def _build_image(
        python_version: str, pip_packages: tuple[str, ...]
    ) -> modal.Image:
        return modal.Image.debian_slim(
            python_version=python_version
        ).pip_install(*pip_packages)

    async def write_files(
        self, files: dict[str, str | bytes], base_dir: str
    ) -> None:
        sandbox = self._require_started()
        root = PurePosixPath(base_dir)
        if not root.is_absolute() or ".." in root.parts:
            raise ValueError(f"Invalid sandbox base directory: {base_dir}")
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w:gz") as tar:
            for relative_path, content in files.items():
                member = PurePosixPath(relative_path)
                if member.is_absolute() or ".." in member.parts:
                    raise ValueError(f"Invalid sandbox file path: {relative_path}")
                data = content.encode("utf-8") if isinstance(content, str) else content
                info = tarfile.TarInfo(str(member))
                info.size = len(data)
                info.mode = 0o644 # rw-r--r--
                tar.addfile(info, io.BytesIO(data))
        process = await sandbox.exec.aio(
            "sh",
            "-c",
            f"mkdir -p {shlex.quote(root.as_posix())} && "
            f"tar -xzf - -C {shlex.quote(root.as_posix())}",
            workdir="/workspace",
        )
        process.stdin.write(archive.getvalue())
        process.stdin.write_eof()
        await process.stdin.drain.aio()
        exit_code = await process.wait.aio()
        if exit_code:
            stderr = await process.stderr.read.aio()
            raise RuntimeError(f"Could not upload sandbox files: {stderr}")

    async def read_file(self, path: str) -> str:
        self._validate_absolute_path(path)
        try:
            return await self._require_started().filesystem.read_text.aio(path)
        except modal.exception.NotFoundError as error:
            raise FileNotFoundError(path) from error

    async def execute(
        self,
        command: str,
        workdir: str,
        timeout_seconds: int,
        env: dict[str, str] | None = None,
    ) -> ExecResult:
        self._validate_absolute_path(workdir)
        try:
            process = await self._require_started().exec.aio(
                "sh",
                "-c",
                command,
                workdir=workdir,
                timeout=timeout_seconds,
                env=env,
            )
            stdout, stderr = await asyncio.gather(
                process.stdout.read.aio(),
                process.stderr.read.aio(),
            )
            exit_code = await process.wait.aio()
            return ExecResult(exit_code or 0, stdout or "", stderr or "")
        except modal.exception.SandboxTimeoutError as error:
            return ExecResult(-1, "", str(error), True)

    async def stop(self) -> None:
        sandbox, self._sandbox = self._sandbox, None
        client, self._client = self._client, None
        if sandbox is not None:
            try:
                await sandbox.terminate.aio()
            except Exception:
                logger.warning(
                    "Could not terminate Modal sandbox %s during cleanup.",
                    sandbox.object_id,
                    exc_info=True,
                )
        if client is not None:
            try:
                await client.close.aio()
            except Exception:
                logger.warning("Could not close Modal client during cleanup.", exc_info=True)

    def _require_started(self) -> modal.Sandbox:
        if self._sandbox is None:
            raise RuntimeError("Sandbox session has not been started.")
        return self._sandbox

    @staticmethod
    def _validate_absolute_path(path: str) -> None:
        pure_path = PurePosixPath(path)
        if not pure_path.is_absolute() or ".." in pure_path.parts:
            raise ValueError(f"Invalid sandbox path: {path}")
