"""Business logic for asynchronous deterministic rule generation."""

import uuid
from collections.abc import Sequence

from neurorulegen.ai_configuration.providers import AIProviderRegistry
from neurorulegen.ai_configuration.repository import AIConfigurationRepository
from neurorulegen.common.enums import RunStatus
from neurorulegen.project_management.repository import ProjectRepository
from neurorulegen.rule_management.models import GenerationMode, RuleGeneration
from neurorulegen.rule_management.repository import (
    RuleGenerationRepository,
    RuleRepository,
)

MAX_GENERATION_ITERATIONS = 20


class RuleGenerationError(Exception):
    """Base exception for rule-generation errors."""


class RuleGenerationNotFoundError(RuleGenerationError):
    """Raised when a requested generation does not exist."""


class RuleGenerationPermissionError(RuleGenerationError):
    """Raised when the user cannot access the project or generation."""


class RuleGenerationValidationError(RuleGenerationError):
    """Raised when generation input is invalid."""


class RuleGenerationNameConflictError(RuleGenerationValidationError):
    """Raised when a project already has a rule with the requested name."""


class RuleGenerationModelError(RuleGenerationValidationError):
    """Raised when the selected model is not configured for the project."""


class RuleGenerationService:
    def __init__(
        self,
        generation_repository: RuleGenerationRepository,
        rule_repository: RuleRepository,
        project_repository: ProjectRepository,
        ai_configuration_repository: AIConfigurationRepository,
    ) -> None:
        self.generation_repository = generation_repository
        self.rule_repository = rule_repository
        self.project_repository = project_repository
        self.ai_configuration_repository = ai_configuration_repository

    async def get_available_models(self, project_id: int) -> list[dict[str, int | str]]:
        adapters = {
            adapter.provider_name: adapter
            for adapter in AIProviderRegistry.get_adapters()
        }
        credentials = await self.ai_configuration_repository.get_project_credentials(
            project_id
        )
        models: list[dict[str, int | str]] = []
        for credential in credentials:
            provider = credential.provider
            adapter = adapters.get(provider.name)
            if adapter is None:
                continue
            for model in await self.ai_configuration_repository.get_models_for_provider(
                credential.provider_id
            ):
                models.append({
                    "id": model.id,
                    "name": model.model_identifier,
                    "provider": adapter.display_name,
                })
        return models

    async def request_generation(
        self,
        project_id: int,
        user_id: int,
        rule_name: str,
        description: str,
        model_id: int,
        mode: str,
        iteration_count: int | None,
    ) -> RuleGeneration:
        await self._verify_project_member(project_id, user_id)
        clean_name = rule_name.strip()
        clean_description = description.strip()
        if not clean_name:
            raise RuleGenerationValidationError("Rule name cannot be empty.")
        if not clean_description:
            raise RuleGenerationValidationError("Problem description cannot be empty.")

        try:
            selected_mode = GenerationMode(mode)
        except ValueError as error:
            raise RuleGenerationValidationError("Invalid generation mode.") from error

        if selected_mode == GenerationMode.SIMPLE:
            iteration_count = None
        elif (
            iteration_count is None
            or iteration_count < 1
            or iteration_count > MAX_GENERATION_ITERATIONS
        ):
            raise RuleGenerationValidationError(
                f"Iteration count must be between 1 and {MAX_GENERATION_ITERATIONS}."
            )

        models = await self.get_available_models(project_id)
        if not any(model["id"] == model_id for model in models):
            raise RuleGenerationModelError(
                f"AI model #{model_id} is not configured for this project."
            )

        if await self.rule_repository.get_by_project_and_name(
            project_id, clean_name
        ):
            raise RuleGenerationNameConflictError(
                "A rule with this name already exists."
            )

        generation = await self.generation_repository.create(
            project_id=project_id,
            started_by_user_id=user_id,
            model_id=model_id,
            rule_name=clean_name,
            initial_instruction=clean_description,
            mode=selected_mode,
            iteration_count=iteration_count,
            langgraph_thread_id=f"rule-generation-{uuid.uuid4().hex}",
        )
        await self.generation_repository.commit()
        return generation

    async def list_project_generations(
        self,
        project_id: int,
        user_id: int,
        offset: int = 0,
        limit: int = 10,
    ) -> Sequence[RuleGeneration]:
        await self._verify_project_member(project_id, user_id)
        return await self.generation_repository.list_by_project(
            project_id, offset=offset, limit=limit
        )

    async def count_project_generations(
        self, project_id: int, user_id: int
    ) -> int:
        await self._verify_project_member(project_id, user_id)
        return await self.generation_repository.count_by_project(project_id)

    async def get_generation(
        self, project_id: int, generation_id: int, user_id: int
    ) -> RuleGeneration:
        await self._verify_project_member(project_id, user_id)
        generation = await self.generation_repository.get_by_project_and_id(
            project_id, generation_id
        )
        if generation is None:
            raise RuleGenerationNotFoundError("Rule generation not found.")
        return generation

    async def _verify_project_member(self, project_id: int, user_id: int) -> None:
        project = await self.project_repository.get_project_by_id(project_id)
        if project is None:
            raise RuleGenerationNotFoundError("Project not found.")
        if not await self.project_repository.is_user_project_member(project_id, user_id):
            raise RuleGenerationPermissionError(
                "You do not have access to this project."
            )
