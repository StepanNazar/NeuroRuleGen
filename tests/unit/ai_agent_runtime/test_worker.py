import asyncio
from types import SimpleNamespace

from neurorulegen.ai_agent_runtime import worker as worker_module
from neurorulegen.ai_agent_runtime.worker import _diff_files_at_commits
from neurorulegen.ai_agent_runtime.worker import AnalysisWorker
from neurorulegen.common.enums import RunStatus
from neurorulegen.rule_management.models import GenerationMode, RuleState


class FakeSessionFactory:
    def __init__(self):
        self.active_sessions = 0
        self.sessions = []

    def __call__(self):
        factory = self

        class SessionContext:
            async def __aenter__(self):
                self.session = object()
                factory.active_sessions += 1
                factory.sessions.append(self.session)
                return self.session

            async def __aexit__(self, exc_type, exc_value, traceback):
                factory.active_sessions -= 1
                return False

        return SessionContext()


def test_diff_file_snapshot_uses_original_commit_for_deleted_files():
    diff = """diff --git a/src/old.py b/src/old.py
deleted file mode 100644
--- a/src/old.py
+++ /dev/null
diff --git a/src/new.py b/src/new.py
new file mode 100644
--- /dev/null
+++ b/src/new.py
"""
    assert _diff_files_at_commits(diff, "base", "head") == [
        ("src/old.py", "base"),
        ("src/new.py", "head"),
    ]


def test_process_analysis_uses_starter_oauth_and_closes_session_before_agent(
    monkeypatch,
):
    sessionmaker = FakeSessionFactory()
    request_user_ids = []
    project_files = {}
    persisted_usage = {}

    class FakeGitHubClient:
        def __init__(self, oauth_service):
            self.oauth_service = oauth_service
            assert oauth_service.auth_repository._session in sessionmaker.sessions

        def assert_request_session(self, user_id):
            assert sessionmaker.active_sessions == 1
            assert user_id == 42
            request_user_ids.append(user_id)

        async def get_pull_request(self, repo_url, pr_number, user_id=None):
            self.assert_request_session(user_id)
            return {"base": {"sha": "base-sha"}, "head": {"sha": "head-sha"}}

        async def get_pull_request_diff(self, repo_url, pr_number, user_id=None):
            self.assert_request_session(user_id)
            return "diff"

        async def get_pull_request_files(self, repo_url, pr_number, user_id=None):
            self.assert_request_session(user_id)
            return [{"filename": "src/app.py", "status": "modified"}]

        async def get_file_content(
            self, repo_url, filename, ref=None, user_id=None
        ):
            self.assert_request_session(user_id)
            assert ref == "head-sha"
            return "print('private')"

    class FakeConfigurationRepository:
        def __init__(self, session):
            pass

        async def get_credential(self, project_id, provider_id):
            return SimpleNamespace(
                id=3, api_key_encrypted=b"provider-key", config_encrypted=None
            )

        async def get_mcp_servers(self, project_id):
            return []

        async def get_agent_skills(self, project_id):
            return []

    class FakeAnalysisRepository:
        def __init__(self, session):
            pass

        async def update_token_usage(self, **kwargs):
            persisted_usage.update(kwargs)

        async def update_status_and_metadata(self, **kwargs):
            pass

    class FakeAgent:
        async def ainvoke(self, *args, **kwargs):
            assert sessionmaker.active_sessions == 0

    async def build_agent(**kwargs):
        assert sessionmaker.active_sessions == 0
        project_files.update(kwargs["project_files"])
        return FakeAgent(), SimpleNamespace(
            usage_metadata={
                "gemini-model": {
                    "input_tokens": 100,
                    "output_tokens": 20,
                    "input_token_details": {
                        "cache_read": 5,
                        "ephemeral_5m_input_tokens": 3,
                        "ephemeral_1h_input_tokens": 2,
                    },
                }
            }
        ), None

    monkeypatch.setattr(worker_module, "GitHubClient", FakeGitHubClient)
    monkeypatch.setattr(
        worker_module,
        "SQLAlchemyAIConfigurationRepository",
        FakeConfigurationRepository,
    )
    monkeypatch.setattr(
        worker_module, "SQLAlchemyAIAnalysisRepository", FakeAnalysisRepository
    )
    monkeypatch.setattr(worker_module, "build_pr_analysis_agent", build_agent)

    worker = AnalysisWorker.__new__(AnalysisWorker)
    worker.settings = SimpleNamespace(
        github_client_id="client-id",
        github_client_secret="client-secret",
        github_redirect_uri="https://example.com/callback",
        github_app_slug="example-app",
    )
    task = SimpleNamespace(
        id=5,
        started_by_user_id=42,
        pull_request=SimpleNamespace(
            project_id=9,
            github_pr_number=12,
            project=SimpleNamespace(
                github_repo_url="https://github.com/acme/private"
            ),
        ),
        diff=None,
        model=SimpleNamespace(
            provider_id=2,
            provider=SimpleNamespace(name="google_gemini"),
            model_identifier="model",
        ),
        system_prompt="Analyze the diff",
        continuation_instruction=None,
        source_checkpoint_id=None,
        source_checkpoint_ns=None,
        langgraph_thread_id="thread",
    )

    asyncio.run(
        worker.process_analysis(
            task=task,
            sessionmaker=sessionmaker,
            checkpointer=object(),
        )
    )

    assert request_user_ids == [42, 42, 42, 42]
    assert project_files == {"src/app.py": "print('private')"}
    assert sessionmaker.active_sessions == 0
    assert persisted_usage == {
        "analysis_id": 5,
        "input_tokens": 100,
        "output_tokens": 20,
        "cached_input_tokens": 5,
        "cache_write_input_tokens": 3,
        "cache_write_input_tokens_long_ttl": 2,
    }


def test_process_rule_generation_persists_generated_rule_as_draft(monkeypatch):
    class FakeSessionFactory:
        def __call__(self):
            class SessionContext:
                async def __aenter__(self):
                    return object()

                async def __aexit__(self, exc_type, exc_value, traceback):
                    return False

            return SessionContext()

    class FakeConfigurationRepository:
        def __init__(self, session):
            pass

        async def get_credential(self, project_id, provider_id):
            return SimpleNamespace(
                id=3,
                api_key_encrypted=b"provider-key",
                config_encrypted=None,
            )

    class FakeGenerationRepository:
        def __init__(self, session):
            pass

        async def get_by_project_and_id(self, project_id, generation_id):
            return task

        async def commit(self):
            pass

    class FakeRuleRepository:
        def __init__(self, session):
            pass

        async def create(self, **kwargs):
            persisted_rule.update(kwargs)
            return SimpleNamespace(id=91)

    async def generate_rule(
        model,
        description,
        usage_handler,
        project_system_prompt=None,
        checkpointer=None,
        thread_id=None,
    ):
        return "def check(repo):\n    repo.report('app.py', 1, 'Found')\n"

    persisted_rule = {}
    task = SimpleNamespace(
        id=72,
        project_id=9,
        langgraph_thread_id="worker-simple",
        project=SimpleNamespace(additional_system_prompt=None),
        started_by_user_id=42,
        model_id=17,
        model=SimpleNamespace(
            provider_id=2,
            provider=SimpleNamespace(name="google_gemini"),
            model_identifier="fake-model",
        ),
        mode=GenerationMode.SIMPLE,
        iteration_count=None,
        rule_name="Generated rule",
        initial_instruction="Find the issue",
        status=RunStatus.RUNNING,
        generated_rule_id=None,
        error_message=None,
    )
    monkeypatch.setattr(
        worker_module,
        "SQLAlchemyAIConfigurationRepository",
        FakeConfigurationRepository,
    )
    monkeypatch.setattr(
        worker_module,
        "SQLAlchemyRuleGenerationRepository",
        FakeGenerationRepository,
    )
    monkeypatch.setattr(
        worker_module, "SQLAlchemyRuleRepository", FakeRuleRepository
    )
    monkeypatch.setattr(
        worker_module.AIProviderRegistry,
        "create_chat_model",
        lambda **kwargs: object(),
    )
    monkeypatch.setattr(worker_module, "generate_simple_rule", generate_rule)

    worker = AnalysisWorker.__new__(AnalysisWorker)
    asyncio.run(
        worker.process_rule_generation(task, FakeSessionFactory(), object())
    )

    assert persisted_rule == {
        "project_id": 9,
        "name": "Generated rule",
        "code": "def check(repo):\n    repo.report('app.py', 1, 'Found')\n",
        "state": RuleState.DRAFT,
    }
    assert task.generated_rule_id == 91
    assert task.status == RunStatus.COMPLETED
