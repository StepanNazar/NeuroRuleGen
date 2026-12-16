import asyncio
from types import SimpleNamespace

from neurorulegen.common.enums import RunStatus
from neurorulegen.rule_management.generation_services import RuleGenerationService
from neurorulegen.rule_management.models import GenerationMode


class GenerationRepository:
    def __init__(self, source):
        self.source = source

    async def get_by_project_and_id(self, project_id, generation_id):
        return self.source

    async def create(self, **kwargs):
        self.created = kwargs
        return SimpleNamespace(id=88, **kwargs)

    async def commit(self):
        pass


class RuleRepository:
    async def get_by_project_and_name(self, _project_id, _name):
        return None


class ProjectRepository:
    async def get_project_by_id(self, project_id):
        return SimpleNamespace(
            id=project_id,
            additional_system_prompt="Current project instruction",
        )

    async def is_user_project_member(self, _project_id, _user_id):
        return True


class AIConfigurationRepository:
    async def get_project_credentials(self, _project_id):
        return [
            SimpleNamespace(
                provider_id=7,
                provider=SimpleNamespace(name="google_gemini"),
            )
        ]

    async def get_models_for_provider(self, _provider_id):
        return [SimpleNamespace(id=11, model_identifier="model")]

    async def get_agent_skills(self, _project_id):
        return [SimpleNamespace(name="current-skill", content="current", enabled=True)]


def test_generation_fork_creates_new_rule_name_and_uses_current_skills():
    source = SimpleNamespace(
        id=3,
        project_id=1,
        model_id=11,
        rule_name="Original",
        initial_instruction="Original task",
        mode=GenerationMode.MULTI_AGENT,
        iteration_count=8,
        langgraph_thread_id="shared-thread",
        source_checkpoint_id=None,
        repo_commit_sha="commit-sha",
        skills_config_hash=b"old-skills",
        status=RunStatus.COMPLETED,
    )
    repository = GenerationRepository(source)
    service = RuleGenerationService(
        generation_repository=repository,
        rule_repository=RuleRepository(),
        project_repository=ProjectRepository(),
        ai_configuration_repository=AIConfigurationRepository(),
    )

    fork, skills_changed = asyncio.run(
        service.create_fork(
            project_id=1,
            generation_id=3,
            user_id=2,
            checkpoint_id="checkpoint",
            checkpoint_ns="",
            instruction="Check the alternative case",
        )
    )

    assert fork.id == 88
    assert fork.rule_name == "Original (Fork 88)"
    assert fork.source_generation_id == 3
    assert fork.source_checkpoint_id == "checkpoint"
    assert fork.continuation_instruction == "Check the alternative case"
    assert fork.repo_commit_sha == "commit-sha"
    assert fork.iteration_count == 8
    assert skills_changed is True
