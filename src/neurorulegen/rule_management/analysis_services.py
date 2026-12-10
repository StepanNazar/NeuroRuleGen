"""Use cases for requesting and viewing deterministic repository scans."""

from collections.abc import Sequence

from neurorulegen.authentication_authorization.services import AuthError
from neurorulegen.github_integration.services import GitHubClient
from neurorulegen.github_integration.services import GitHubServiceError
from neurorulegen.project_management.models import Project
from neurorulegen.project_management.repository import ProjectRepository
from neurorulegen.rule_management.models import RepositoryRuleAnalysis
from neurorulegen.rule_management.repository import RuleAnalysisRepository


class RuleAnalysisError(Exception):
    """Base exception for deterministic scan requests."""


class RuleAnalysisNotFoundError(RuleAnalysisError):
    """The requested scan does not exist in this project."""


class RuleAnalysisPermissionError(RuleAnalysisError):
    """The caller is not a member of the project."""


class RuleAnalysisService:
    def __init__(
        self,
        analysis_repository: RuleAnalysisRepository,
        project_repository: ProjectRepository,
        github_client: GitHubClient,
    ) -> None:
        self._analysis_repository = analysis_repository
        self._project_repository = project_repository
        self._github_client = github_client

    async def request_scan(
        self, project_id: int, user_id: int, repository_ref: str
    ) -> RepositoryRuleAnalysis:
        project = await self._get_project(project_id, user_id)
        if not project.github_repo_url:
            raise RuleAnalysisError("This project has no connected GitHub repository.")
        if not repository_ref.strip():
            raise RuleAnalysisError("Enter a commit SHA or branch name.")
        owner, repo = self._github_client.parse_repo_string(project.github_repo_url)
        try:
            commit_sha = await self._github_client.resolve_commit(
                owner, repo, repository_ref.strip(), user_id
            )
        except (AuthError, GitHubServiceError) as error:
            raise RuleAnalysisError(str(error)) from error
        return await self._analysis_repository.create(
            project_id, user_id, commit_sha
        )

    async def get_scan(
        self, project_id: int, user_id: int, analysis_id: int
    ) -> RepositoryRuleAnalysis:
        await self._get_project(project_id, user_id)
        analysis = await self._analysis_repository.get_by_id(analysis_id)
        if analysis is None or analysis.project_id != project_id:
            raise RuleAnalysisNotFoundError("Rule analysis not found.")
        return analysis

    async def list_scans(
        self, project_id: int, user_id: int, offset: int = 0, limit: int = 10
    ) -> Sequence[RepositoryRuleAnalysis]:
        await self._get_project(project_id, user_id)
        return await self._analysis_repository.list_by_project(
            project_id, offset, limit
        )

    async def count_scans(self, project_id: int, user_id: int) -> int:
        await self._get_project(project_id, user_id)
        return await self._analysis_repository.count_by_project(project_id)

    async def _get_project(self, project_id: int, user_id: int) -> Project:
        project = await self._project_repository.get_project_by_id(project_id)
        if project is None:
            raise RuleAnalysisNotFoundError("Project not found.")
        if project.created_by_user_id != user_id and not any(
            member.user_id == user_id for member in project.developers
        ):
            raise RuleAnalysisPermissionError("You do not have access to this project.")
        return project
