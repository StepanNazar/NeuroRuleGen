"""Business logic for project-scoped deterministic rules."""

from collections.abc import Sequence

from neurorulegen.project_management.models import Project
from neurorulegen.project_management.repository import ProjectRepository
from neurorulegen.rule_management.models import DeterministicRule, RuleState
from neurorulegen.rule_management.repository import RuleRepository


class RuleManagementError(Exception):
    """Base exception for rule-management errors."""


class RuleProjectNotFoundError(RuleManagementError):
    """Raised when the requested project does not exist."""


class RuleNotFoundError(RuleManagementError):
    """Raised when the requested rule does not exist in the project."""


class RulePermissionDeniedError(RuleManagementError):
    """Raised when the user cannot perform the requested rule action."""


class RuleValidationError(RuleManagementError):
    """Raised when rule input is invalid."""


class RuleNameConflictError(RuleValidationError):
    """Raised when a project already has a rule with the requested name."""


class RuleManagementService:
    def __init__(
        self,
        rule_repository: RuleRepository,
        project_repository: ProjectRepository,
    ) -> None:
        self.rule_repository = rule_repository
        self.project_repository = project_repository

    async def list_rules(
        self,
        project_id: int,
        user_id: int,
        state: RuleState | None = None,
        offset: int = 0,
        limit: int = 10,
    ) -> tuple[Project, Sequence[DeterministicRule]]:
        project = await self._get_project_for_member(project_id, user_id)
        rules = await self.rule_repository.list_by_project(
            project_id, state=state, offset=offset, limit=limit
        )
        return project, rules

    async def count_rules(
        self, project_id: int, user_id: int, state: RuleState | None = None
    ) -> int:
        await self._get_project_for_member(project_id, user_id)
        return await self.rule_repository.count_by_project(project_id, state=state)

    async def get_rule(
        self, project_id: int, rule_id: int, user_id: int
    ) -> tuple[Project, DeterministicRule]:
        project = await self._get_project_for_member(project_id, user_id)
        rule = await self.rule_repository.get_by_project_and_id(project_id, rule_id)
        if rule is None:
            raise RuleNotFoundError("Rule not found.")
        return project, rule

    async def get_project_for_new_rule(
        self, project_id: int, user_id: int
    ) -> Project:
        return await self._get_project_for_member(project_id, user_id)

    async def create_rule(
        self, project_id: int, user_id: int, name: str, code: str
    ) -> DeterministicRule:
        await self._get_project_for_member(project_id, user_id)
        clean_name, clean_code = self._validate_rule_details(name, code)
        await self._ensure_name_available(project_id, clean_name)
        rule = await self.rule_repository.create(
            project_id=project_id,
            name=clean_name,
            code=clean_code,
            state=RuleState.DRAFT,
        )
        await self.rule_repository.commit()
        return rule

    async def update_rule(
        self,
        project_id: int,
        rule_id: int,
        user_id: int,
        name: str,
        code: str,
    ) -> DeterministicRule:
        project = await self._get_project_for_member(project_id, user_id)
        self._require_quality_security_engineer(project, user_id)
        rule = await self.rule_repository.get_by_project_and_id(project_id, rule_id)
        if rule is None:
            raise RuleNotFoundError("Rule not found.")

        clean_name, clean_code = self._validate_rule_details(name, code)
        await self._ensure_name_available(project_id, clean_name, except_rule_id=rule_id)
        self.rule_repository.update_details(rule, clean_name, clean_code)
        await self.rule_repository.commit()
        return rule

    async def advance_rule_state(
        self, project_id: int, rule_id: int, user_id: int
    ) -> DeterministicRule:
        project = await self._get_project_for_member(project_id, user_id)
        self._require_quality_security_engineer(project, user_id)
        rule = await self.rule_repository.get_by_project_and_id(project_id, rule_id)
        if rule is None:
            raise RuleNotFoundError("Rule not found.")

        next_state = {
            RuleState.DRAFT: RuleState.DISABLED,
            RuleState.DISABLED: RuleState.ENABLED,
            RuleState.ENABLED: RuleState.DISABLED,
        }[rule.state]
        self.rule_repository.update_state(rule, next_state)
        await self.rule_repository.commit()
        return rule

    async def _get_project_for_member(
        self, project_id: int, user_id: int
    ) -> Project:
        project = await self.project_repository.get_project_by_id(project_id)
        if project is None:
            raise RuleProjectNotFoundError("Project not found.")

        if project.created_by_user_id != user_id and not any(
            developer.user_id == user_id for developer in project.developers
        ):
            raise RulePermissionDeniedError(
                "You do not have access to this project."
            )
        return project

    @staticmethod
    def _require_quality_security_engineer(project: Project, user_id: int) -> None:
        if project.created_by_user_id != user_id:
            raise RulePermissionDeniedError(
                "Only the Quality/Security Engineer can edit rules or change their state."
            )

    async def _ensure_name_available(
        self, project_id: int, name: str, except_rule_id: int | None = None
    ) -> None:
        existing = await self.rule_repository.get_by_project_and_name(
            project_id, name
        )
        if existing is not None and existing.id != except_rule_id:
            raise RuleNameConflictError("A rule with this name already exists.")

    @staticmethod
    def _validate_rule_details(name: str, code: str) -> tuple[str, str]:
        clean_name = name.strip()
        if not clean_name:
            raise RuleValidationError("Rule name cannot be empty.")
        if not code.strip():
            raise RuleValidationError("Rule code cannot be empty.")
        return clean_name, code
