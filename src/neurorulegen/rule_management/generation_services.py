"""Business logic for asynchronous deterministic rule generation."""

import uuid
from collections.abc import Sequence
import hashlib
import json

from neurorulegen.ai_configuration.providers import AIProviderRegistry
from neurorulegen.ai_configuration.repository import AIConfigurationRepository
from neurorulegen.common.enums import RunStatus
from neurorulegen.project_management.repository import ProjectRepository
from neurorulegen.rule_management.models import GenerationMode, RuleGeneration
from neurorulegen.rule_management.repository import (
    RuleGenerationRepository,
    RuleRepository,
)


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
        ):
            raise RuleGenerationValidationError(
                f"Iteration count must be >= 1."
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
        generation.skills_config_hash = await self.compute_skills_hash(project_id)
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

    async def create_fork(
        self,
        project_id: int,
        generation_id: int,
        user_id: int,
        checkpoint_id: str,
        checkpoint_ns: str,
        instruction: str,
    ) -> tuple[RuleGeneration, bool]:
        source = await self.get_generation(project_id, generation_id, user_id)
        if source.mode == GenerationMode.SIMPLE:
            raise RuleGenerationValidationError(
                "Simple rule generations cannot be continued from a checkpoint."
            )
        if not instruction.strip():
            raise RuleGenerationValidationError("A continuation instruction is required.")
        if not source.repo_commit_sha:
            raise RuleGenerationValidationError(
                "The source generation has no repository commit snapshot."
            )

        models = await self.get_available_models(project_id)
        if not any(model["id"] == source.model_id for model in models):
            raise RuleGenerationModelError(
                "The source model is no longer configured for this project."
            )

        skills_hash = await self.compute_skills_hash(project_id)
        fork = await self.generation_repository.create(
            project_id=project_id,
            started_by_user_id=user_id,
            model_id=source.model_id,
            rule_name=f"{source.rule_name} (Fork)",
            initial_instruction=source.initial_instruction,
            mode=source.mode,
            iteration_count=source.iteration_count,
            langgraph_thread_id=source.langgraph_thread_id,
        )
        fork_name = f"{source.rule_name} (Fork {fork.id})"
        suffix = 1
        while await self.rule_repository.get_by_project_and_name(project_id, fork_name):
            suffix += 1
            fork_name = f"{source.rule_name} (Fork {fork.id}-{suffix})"
        fork.rule_name = fork_name
        fork.source_generation_id = source.id
        fork.source_checkpoint_ns = checkpoint_ns
        fork.source_checkpoint_id = checkpoint_id
        fork.continuation_instruction = instruction.strip()
        fork.repo_commit_sha = source.repo_commit_sha
        fork.skills_config_hash = skills_hash
        await self.generation_repository.commit()
        return fork, source.skills_config_hash != skills_hash

    async def skills_changed(self, generation: RuleGeneration) -> bool:
        if (
            generation.mode == GenerationMode.SIMPLE
            or generation.skills_config_hash is None
        ):
            return False
        current_hash = await self.compute_skills_hash(generation.project_id)
        return generation.skills_config_hash != current_hash

    async def compute_skills_hash(self, project_id: int) -> bytes:
        skills = await self.ai_configuration_repository.get_agent_skills(
            project_id
        )
        current = sorted(
            [{"name": skill.name, "content": skill.content} for skill in skills if skill.enabled],
            key=lambda skill: skill["name"],
        )
        return hashlib.sha256(
            json.dumps(current, sort_keys=True).encode()
        ).digest()

    async def _verify_project_member(self, project_id: int, user_id: int) -> None:
        project = await self.project_repository.get_project_by_id(project_id)
        if project is None:
            raise RuleGenerationNotFoundError("Project not found.")
        if not await self.project_repository.is_user_project_member(project_id, user_id):
            raise RuleGenerationPermissionError(
                "You do not have access to this project."
            )
