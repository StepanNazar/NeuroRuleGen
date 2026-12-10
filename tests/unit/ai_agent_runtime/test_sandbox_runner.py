import asyncio
import io
import tarfile
from pathlib import Path

import pytest

from neurorulegen.ai_agent_runtime.repo_source import (
    GitHubCommitRepoSource,
    InMemoryRepoSource,
)
from neurorulegen.ai_agent_runtime.sandbox.session import LocalTempDirSandbox
from neurorulegen.ai_agent_runtime.scan_runner import (
    DeterministicScanRunner,
    RulePayload,
)


def test_local_sandbox_confines_files_and_cleans_up_on_error():
    async def run():
        sandbox = LocalTempDirSandbox()
        root = None
        with pytest.raises(RuntimeError):
            async with sandbox as active:
                root = active._root
                await active.write_files({"nested/file.txt": "ok"}, "/workspace")
                assert await active.read_file("/workspace/nested/file.txt") == "ok"
                with pytest.raises(ValueError):
                    await active.write_files({"../outside": "bad"}, "/workspace")
                raise RuntimeError("test cleanup")
        assert root is not None and not root.exists()

    asyncio.run(run())


def test_runner_runs_rules_in_one_fresh_sandbox_and_continues_after_failure():
    async def run():
        sdk_path = (
            Path(__file__).parents[3]
            / "src"
            / "neurorulegen"
            / "ai_agent_runtime"
            / "rule_analysis_engine"
        )
        runner = DeterministicScanRunner(
            sandbox_factory=LocalTempDirSandbox,
            sdk_source_dir=sdk_path,
        )
        results = await runner.run_scan(
            InMemoryRepoSource({"sample.py": "def target():\n    return 1\n"}),
            [
                RulePayload(1, "broken", "def check(repo):\n    raise ValueError('bad')\n"),
                RulePayload(
                    2,
                    "working",
                    "def check(repo):\n"
                    "    repo.report('sample.py', 1, 'ok')\n",
                ),
            ],
        )
        assert results[0].error and results[0].findings == []
        assert results[1].error is None
        assert results[1].findings[0]["message"] == "ok"

    asyncio.run(run())


def test_github_commit_source_reads_text_files_without_extracting_archive_paths():
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as tar:
        for name, content in (
            ("owner-repo-123/src/main.py", "print('ok')"),
            ("owner-repo-123/README.md", "notes"),
            ("owner-repo-123/../outside.py", "unsafe"),
        ):
            payload = content.encode()
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))

    class GithubClientStub:
        async def get_commit_archive(self, owner, repo, commit, user_id):
            assert (owner, repo, commit, user_id) == ("owner", "repo", "abc", 9)
            return archive.getvalue()

    source = GitHubCommitRepoSource(
        GithubClientStub(), "owner", "repo", "abc", user_id=9
    )
    assert asyncio.run(source.fetch_files()) == {
        "src/main.py": "print('ok')",
        "README.md": "notes",
    }
