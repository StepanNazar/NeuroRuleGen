"""Adapt a sandbox lifecycle session to DeepAgents' BaseSandbox protocol."""

from __future__ import annotations

import asyncio
from pathlib import PurePosixPath

from deepagents.backends.protocol import (
    ExecuteResponse,
    FileDownloadResponse,
    FileOperationError,
    FileUploadResponse,
)
from deepagents.backends.sandbox import BaseSandbox

from neurorulegen.ai_agent_runtime.sandbox.session import SandboxSession


class DeepAgentsSandboxAdapter(BaseSandbox):
    """Bridges an async SandboxSession to DeepAgents' sync/async BaseSandbox API."""

    def __init__(
        self,
        session: SandboxSession,
        session_id: str = "sandbox-session",
        workspace_dir: str = "/workspace",
        default_timeout: int = 300,
    ) -> None:
        self._session = session
        self._session_id = session_id
        self._workspace_dir = PurePosixPath(workspace_dir).as_posix()
        self._default_timeout = default_timeout

    @property
    def id(self) -> str:
        return self._session_id

    async def aexecute(
        self, command: str, *, timeout: int | None = None
    ) -> ExecuteResponse:
        effective_timeout = timeout if timeout is not None else self._default_timeout
        result = await self._session.execute(
            command, self._workspace_dir, effective_timeout
        )
        output = result.stdout + result.stderr
        if result.timed_out:
            output = f"{output}\nCommand timed out after {effective_timeout}s.".strip()
        return ExecuteResponse(
            output=output,
            exit_code=result.exit_code,
            truncated=False,
        )

    async def adownload_files(
        self, paths: list[str]
    ) -> list[FileDownloadResponse]:
        responses: list[FileDownloadResponse] = []
        for path in paths:
            try:
                sandbox_path = self._resolve_sandbox_path(path)
                content = await self._session.read_file(sandbox_path)
                responses.append(
                    FileDownloadResponse(
                        path=path,
                        content=content.encode("utf-8"),
                        error=None,
                    )
                )
            except Exception as error:
                responses.append(
                    FileDownloadResponse(
                        path=path,
                        content=None,
                        error=self._map_file_error(error),
                    )
                )
        return responses

    async def aupload_files(
        self, files: list[tuple[str, bytes]]
    ) -> list[FileUploadResponse]:
        valid_files: dict[str, bytes] = {}
        errors: dict[str, FileOperationError] = {}

        for path, content in files:
            try:
                relative_path = self._resolve_relative_to_workspace(path)
                valid_files[relative_path] = content
            except Exception as error:
                errors[path] = self._map_file_error(error)

        if valid_files:
            await self._session.write_files(valid_files, self._workspace_dir)

        return [
            FileUploadResponse(path=path, error=errors.get(path))
            for path, _ in files
        ]

    def execute(
        self, command: str, *, timeout: int | None = None
    ) -> ExecuteResponse:
        return _run_sync(self.aexecute(command, timeout=timeout))

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        return _run_sync(self.adownload_files(paths))

    def upload_files(
        self, files: list[tuple[str, bytes]]
    ) -> list[FileUploadResponse]:
        return _run_sync(self.aupload_files(files))

    def _resolve_sandbox_path(self, path: str) -> str:
        """Resolve a given path to an absolute path within the sandbox workspace."""
        workspace = PurePosixPath(self._workspace_dir)
        pure_path = PurePosixPath(path)
        if ".." in pure_path.parts:
            raise ValueError(f"Invalid path: {path}")
        if pure_path.is_absolute():
            if pure_path == workspace or pure_path.is_relative_to(workspace):
                return pure_path.as_posix()
            return (workspace / pure_path.relative_to("/")).as_posix()
        return (workspace / pure_path).as_posix()

    def _resolve_relative_to_workspace(self, path: str) -> str:
        """Resolve a given path to a relative path within the sandbox workspace."""
        sandbox_path = PurePosixPath(self._resolve_sandbox_path(path))
        workspace = PurePosixPath(self._workspace_dir)
        relative = sandbox_path.relative_to(workspace)
        if relative == PurePosixPath("."):
            raise ValueError(f"Path points to workspace root directory: {path}")
        return relative.as_posix()

    @staticmethod
    def _map_file_error(error: Exception) -> FileOperationError:
        if isinstance(error, FileNotFoundError):
            return "file_not_found"
        if isinstance(error, IsADirectoryError):
            return "is_directory"
        if isinstance(error, PermissionError):
            return "permission_denied"
        return "invalid_path"


def _run_sync(coroutine):
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coroutine)
    raise RuntimeError(
        "Synchronous BaseSandbox methods cannot be called inside an active event loop; "
        "use ainvoke/astream so DeepAgents calls aexecute/aupload_files/adownload_files."
    )