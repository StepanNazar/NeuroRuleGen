import pytest

from neurorulegen.github_integration.services import GitHubClient


@pytest.mark.parametrize(
    ("repo_string", "expected"),
    [
        ("owner/repo", ("owner", "repo")),
        ("https://github.com/owner/repo", ("owner", "repo")),
        ("https://github.com/owner/repo.git", ("owner", "repo")),
        ("http://github.com/owner/repo/", ("owner", "repo")),
        ("  owner/repo  ", ("owner", "repo")),
    ],
)
def test_parse_github_repository_string(repo_string, expected):
    assert GitHubClient.parse_repo_string(repo_string) == expected


@pytest.mark.parametrize("repo_string", ["", "owner", "owner/repo/extra"])
def test_parse_github_repository_string_rejects_invalid_input(repo_string):
    with pytest.raises(ValueError, match="Invalid GitHub repository format"):
        GitHubClient.parse_repo_string(repo_string)
