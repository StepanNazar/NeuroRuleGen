"""Sources that provide an immutable repository snapshot to the scan runner."""

import io
import tarfile
from collections.abc import Mapping
from pathlib import PurePosixPath
from typing import Protocol

from neurorulegen.github_integration.services import GitHubClient


class RepoSource(Protocol):
    async def fetch_files(self) -> dict[str, str]: ...


class InMemoryRepoSource:
    def __init__(self, files: Mapping[str, str]) -> None:
        self._files = dict(files)

    async def fetch_files(self) -> dict[str, str]:
        return dict(self._files)


class GitHubCommitRepoSource:
    MAX_ARCHIVE_BYTES = 50_000_000
    MAX_FILE_BYTES = 1_000_000
    MAX_TOTAL_BYTES = 20_000_000
    MAX_FILES = 20_000

    def __init__(
        self,
        github_client: GitHubClient,
        repo_owner: str,
        repo_name: str,
        commit_sha: str,
        user_id: int,
    ) -> None:
        self._github_client = github_client
        self._repo_owner = repo_owner
        self._repo_name = repo_name
        self._commit_sha = commit_sha
        self._user_id = user_id

    async def fetch_files(self) -> dict[str, str]:
        archive = await self._github_client.get_commit_archive(
            self._repo_owner,
            self._repo_name,
            self._commit_sha,
            user_id=self._user_id,
        )
        if len(archive) > self.MAX_ARCHIVE_BYTES:
            raise ValueError("GitHub repository archive exceeds the allowed size.")
        files: dict[str, str] = {}
        total_bytes = 0
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r|gz") as tar:
            for index, member in enumerate(tar):
                if index >= self.MAX_FILES:
                    raise ValueError("GitHub repository archive contains too many files.")
                path = PurePosixPath(member.name)
                if not member.isfile() or ".." in path.parts:
                    continue
                if member.size > self.MAX_FILE_BYTES:
                    raise ValueError(
                        f"Repository file '{member.name}' exceeds the allowed size."
                    )
                if total_bytes + member.size > self.MAX_TOTAL_BYTES:
                    raise ValueError("Repository snapshot exceeds the allowed size.")
                extracted = tar.extractfile(member)
                if extracted is None:
                    continue
                try:
                    data = extracted.read()
                    content = data.decode("utf-8")
                except UnicodeDecodeError:
                    continue
                files[str(PurePosixPath(*path.parts[1:]))] = content
                total_bytes += len(data)
        return files
