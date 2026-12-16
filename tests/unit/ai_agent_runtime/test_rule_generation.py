import asyncio
from typing import Any, ClassVar
from types import SimpleNamespace

import pytest
from langchain_core.callbacks import UsageMetadataCallbackHandler
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, ToolMessage
from deepagents.backends.sandbox import BaseSandbox
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from neurorulegen.ai_agent_runtime.rule_generation import (
    _execute_filesystem_tool,
    _model_budget_warning,
    generate_iterative_rule,
    generate_multi_agent_rule,
    generate_simple_rule,
    validate_rule_code,
)
from neurorulegen.analysis_management.run_history import (
    get_checkpoint_bounds,
    get_checkpoint_timeline,
)
from neurorulegen.ai_agent_runtime.sandbox.session import LocalTempDirSandbox
from neurorulegen.rule_management.generation_services import (
    RuleGenerationNameConflictError,
    RuleGenerationService,
    RuleGenerationValidationError,
)

RULE_CODE = """from rule_sdk import Repo


def check(repo: Repo) -> None:
    repo.report("src/app.py", 1, "Problem detected")
"""


class ToolAwareFakeChatModel(GenericFakeChatModel):
    calls: ClassVar[int] = 0
    seen_messages: ClassVar[list[list[Any]]] = []
    bound_tool_names: ClassVar[list[list[str]]] = []

    def bind_tools(self, tools, **kwargs):
        type(self).bound_tool_names.append([tool.name for tool in tools])
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        type(self).calls += 1
        type(self).seen_messages.append(list(messages))
        return super()._generate(
            messages, stop=stop, run_manager=run_manager, **kwargs
        )


def writer_rule_tool_call(content=RULE_CODE):
    return AIMessage(
        content="",
        tool_calls=[
            {
                "name": "write_file",
                "args": {
                    "file_path": "/workspace/rule.py",
                    "content": content,
                },
                "id": "write-rule",
                "type": "tool_call",
            }
        ],
    )


def test_validate_rule_code_requires_a_detection_implementation():
    assert validate_rule_code(RULE_CODE).endswith("\n")

    with pytest.raises(ValueError, match="detection condition"):
        validate_rule_code("def check(repo):\n    pass")

    with pytest.raises(ValueError, match="invalid Python syntax"):
        validate_rule_code(f"```python\n{RULE_CODE}\n```")


def test_simple_generation_uses_one_model_response():
    ToolAwareFakeChatModel.calls = 0
    model = ToolAwareFakeChatModel(
        messages=iter([AIMessage(content=f"```python\n{RULE_CODE}\n```")])
    )
    result = asyncio.run(
        generate_simple_rule(model, "find the problem", UsageMetadataCallbackHandler())
    )

    assert "def check" in result
    assert ToolAwareFakeChatModel.calls == 1


def test_simple_generation_records_system_human_and_ai_messages():
    model = ToolAwareFakeChatModel(
        messages=iter([AIMessage(content=f"```python\n{RULE_CODE}\n```")])
    )
    checkpointer = InMemorySaver()

    async def generate():
        result = await generate_simple_rule(
            model=model,
            description="find the problem",
            usage_handler=UsageMetadataCallbackHandler(),
            project_system_prompt="Project guidance",
            checkpointer=checkpointer,
            thread_id="simple-history",
        )
        head_id = await get_checkpoint_bounds(checkpointer, "simple-history")
        timeline = await get_checkpoint_timeline(
            checkpointer, "simple-history", head_id
        )
        return result, timeline

    result, timeline = asyncio.run(generate())
    messages = [message for event in timeline for message in event["messages"]]
    assert "def check" in result
    assert [message["role"] for message in messages] == ["System", "User", "AI"]
    assert "Project guidance" in messages[0]["content"]


def test_iterative_generation_includes_project_prompt_and_enabled_skills():
    ToolAwareFakeChatModel.calls = 0
    ToolAwareFakeChatModel.seen_messages = []
    model = ToolAwareFakeChatModel(
        messages=iter([AIMessage(content=f"```python\n{RULE_CODE}\n```")])
    )

    async def generate():
        async with LocalTempDirSandbox() as sandbox:
            await seed_sandbox(sandbox)
            return await generate_iterative_rule(
                model=model,
                description="find the problem",
                sandbox=sandbox,
                max_model_calls=1,
                usage_handler=UsageMetadataCallbackHandler(),
                project_system_prompt="Use the project's finding message style.",
                skills_files={
                    "rule-guidelines": (
                        "---\nname: rule-guidelines\n"
                        "description: Guidance for rules\n---\n"
                        "Avoid broad matches."
                    )
                },
            )

    result = asyncio.run(generate())
    assert "Problem detected" in result
    prompt = "\n".join(
        _message_text_for_test(message)
        for message in ToolAwareFakeChatModel.seen_messages[0]
    )
    assert "Use the project's finding message style." in prompt
    assert "Available Skills" in prompt
    assert "rule-guidelines" in prompt
    assert "Guidance for rules" in prompt


def test_iterative_generation_applies_model_call_limit(monkeypatch):
    ToolAwareFakeChatModel.calls = 0
    ToolAwareFakeChatModel.seen_messages = []
    monkeypatch.setattr(BaseSandbox, "_awrite_preflight", skip_workspace_preflight)
    model = ToolAwareFakeChatModel(
        messages=iter(
            [
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "write_file",
                            "args": {
                                "file_path": "/workspace/rule.py",
                                "content": RULE_CODE,
                            },
                            "id": "write-rule",
                            "type": "tool_call",
                        }
                    ],
                ),
            ]
        )
    )

    async def generate():
        async with LocalTempDirSandbox() as sandbox:
            await seed_sandbox(sandbox)
            result = await generate_iterative_rule(
                model=model,
                description="find the problem",
                sandbox=sandbox,
                max_model_calls=1,
                usage_handler=UsageMetadataCallbackHandler(),
            )
            return result

    result = asyncio.run(generate())
    assert "def check" in result
    assert ToolAwareFakeChatModel.calls == 1
    prompt = "\n".join(
        _message_text_for_test(message)
        for message in ToolAwareFakeChatModel.seen_messages[0]
    )
    assert "1 of 1 model call(s) remain" in prompt
    assert ToolAwareFakeChatModel.seen_messages[0][-1].type == "human"
    monkeypatch.undo()


def test_iterative_warns_when_thirty_percent_of_budget_remains(monkeypatch):
    ToolAwareFakeChatModel.calls = 0
    ToolAwareFakeChatModel.seen_messages = []
    monkeypatch.setattr(BaseSandbox, "_awrite_preflight", skip_workspace_preflight)
    read_sdk_file = lambda call_id: AIMessage(
        content="",
        tool_calls=[
            {
                "name": "read_file",
                "args": {"file_path": "/workspace/rule_sdk/__init__.py"},
                "id": call_id,
                "type": "tool_call",
            }
        ],
    )
    model = ToolAwareFakeChatModel(
        messages=iter(
            [
                *(read_sdk_file(f"read-{index}") for index in range(7)),
                AIMessage(content=f"```python\n{RULE_CODE}\n```"),
            ]
        )
    )

    async def generate():
        async with LocalTempDirSandbox() as sandbox:
            await seed_sandbox(sandbox)
            return await generate_iterative_rule(
                model=model,
                description="find the problem",
                sandbox=sandbox,
                max_model_calls=10,
                usage_handler=UsageMetadataCallbackHandler(),
            )

    result = asyncio.run(generate())
    assert "Problem detected" in result
    assert ToolAwareFakeChatModel.calls == 8
    first_prompt = "\n".join(
        _message_text_for_test(message)
        for message in ToolAwareFakeChatModel.seen_messages[0]
    )
    warning_prompt = "\n".join(
        _message_text_for_test(message)
        for message in ToolAwareFakeChatModel.seen_messages[7]
    )
    assert "MODEL CALL BUDGET WARNING" not in first_prompt
    assert "3 of 10 model call(s) remain" in warning_prompt
    monkeypatch.undo()


def test_iterative_generation_accepts_rule_code_returned_in_final_message():
    ToolAwareFakeChatModel.calls = 0
    model = ToolAwareFakeChatModel(
        messages=iter([AIMessage(content=f"```python\n{RULE_CODE}\n```")])
    )

    async def generate():
        async with LocalTempDirSandbox() as sandbox:
            await seed_sandbox(sandbox)
            result = await generate_iterative_rule(
                model=model,
                description="find the problem",
                sandbox=sandbox,
                max_model_calls=1,
                usage_handler=UsageMetadataCallbackHandler(),
            )
            return result, await sandbox.read_file("/workspace/rule.py")

    result, saved_code = asyncio.run(generate())
    assert "Problem detected" in result
    assert saved_code == RULE_CODE
    assert ToolAwareFakeChatModel.calls == 1


def test_iterative_generation_writes_rule_through_filesystem_tools(monkeypatch):
    ToolAwareFakeChatModel.calls = 0
    monkeypatch.setattr(BaseSandbox, "_awrite_preflight", skip_workspace_preflight)
    saver = InMemorySaver()
    model = ToolAwareFakeChatModel(
        messages=iter(
            [
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "write_file",
                            "args": {
                                "file_path": "/workspace/test_repo/case.py",
                                "content": "safe = True\n",
                            },
                            "id": "write-test",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "write_file",
                            "args": {
                                "file_path": "/workspace/rule.py",
                                "content": RULE_CODE,
                            },
                            "id": "write-rule",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessage(content="Rule written."),
            ]
        )
    )

    async def generate():
        async with LocalTempDirSandbox() as sandbox:
            await seed_sandbox(sandbox)
            result = await generate_iterative_rule(
                model=model,
                description="find the problem",
                sandbox=sandbox,
                max_model_calls=3,
                usage_handler=UsageMetadataCallbackHandler(),
                checkpointer=saver,
                thread_id="iterative-rule-snapshot",
            )
        snapshot = await saver.aget_tuple(
            {
                "configurable": {
                    "thread_id": "iterative-rule-snapshot",
                    "checkpoint_ns": "",
                }
            }
        )
        return result, snapshot

    result, snapshot = asyncio.run(generate())
    assert "Problem detected" in result
    assert ToolAwareFakeChatModel.calls == 3
    assert snapshot.checkpoint["channel_values"]["rule_code"] == RULE_CODE
    monkeypatch.undo()
    assert snapshot.checkpoint["channel_values"]["test_files"] == {
        "case.py": "safe = True\n"
    }


def test_iterative_system_prompt_describes_false_positive_and_false_negative_checks():
    from neurorulegen.ai_agent_runtime.rule_generation import ITERATIVE_SYSTEM_PROMPT

    prompt = " ".join(ITERATIVE_SYSTEM_PROMPT.split()).lower()
    assert "false positives" in prompt
    assert "false negatives" in prompt
    assert "rule sdk cli" in prompt


def test_sandbox_tool_policy_allows_critic_delete_and_execute_but_not_writer():
    class PassthroughMiddleware:
        async def awrap_tool_call(self, request, handler):
            return await handler(request)

    async def invoke():
        executed = []

        async def handler(request):
            executed.append(request.tool_call["name"])
            return ToolMessage(
                content="ok",
                tool_call_id=request.tool_call["id"],
            )

        sandbox = object()
        middleware = PassthroughMiddleware()
        delete_request = SimpleNamespace(
            tool_call={
                "name": "delete",
                "args": {"file_path": "/workspace/test_repo/case.py"},
                "id": "delete-test",
            },
            state={"test_files": {"case.py": "case = True\n"}},
        )
        delete_result = await _execute_filesystem_tool(
            request=delete_request,
            handler=handler,
            middleware=middleware,
            sandbox=sandbox,
            role="critic",
        )
        command_request = SimpleNamespace(
            tool_call={
                "name": "execute",
                "args": {"command": "custom-check --repo /workspace/test_repo"},
                "id": "run-check",
            },
            state={},
        )
        command_result = await _execute_filesystem_tool(
            request=command_request,
            handler=handler,
            middleware=middleware,
            sandbox=sandbox,
            role="critic",
        )
        writer_request = SimpleNamespace(
            tool_call={
                "name": "execute",
                "args": {"command": "custom-check"},
                "id": "writer-command",
            },
            state={},
        )
        writer_result = await _execute_filesystem_tool(
            request=writer_request,
            handler=handler,
            middleware=middleware,
            sandbox=sandbox,
            role="writer",
        )
        return delete_result, command_result, writer_result, executed

    delete_result, command_result, writer_result, executed = asyncio.run(invoke())
    assert isinstance(delete_result, Command)
    assert delete_result.update["test_files"] == {"case.py": None}
    assert isinstance(command_result, ToolMessage)
    assert writer_result.status == "error"
    assert executed == ["delete", "execute"]


def test_multi_agent_merges_parallel_test_file_snapshots(monkeypatch):
    ToolAwareFakeChatModel.calls = 0
    ToolAwareFakeChatModel.seen_messages = []
    ToolAwareFakeChatModel.bound_tool_names = []
    monkeypatch.setattr(BaseSandbox, "_awrite_preflight", skip_workspace_preflight)
    model = ToolAwareFakeChatModel(
        messages=iter(
            [
                writer_rule_tool_call(),
                AIMessage(content="Rule updated."),
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "write_file",
                            "args": {
                                "file_path": "/workspace/test_repo/safe.py",
                                "content": "safe = True\n",
                            },
                            "id": "safe-test",
                            "type": "tool_call",
                        },
                        {
                            "name": "write_file",
                            "args": {
                                "file_path": "/workspace/test_repo/vulnerable.py",
                                "content": "vulnerable = True\n",
                            },
                            "id": "vulnerable-test",
                            "type": "tool_call",
                        },
                        {
                            "name": "submit_verdict",
                            "args": {
                                "passed": True,
                                "feedback": "Both test cases are covered.",
                            },
                            "id": "critic-verdict",
                            "type": "tool_call",
                        },
                    ],
                ),
            ]
        )
    )

    async def generate():
        saver = InMemorySaver()
        async with LocalTempDirSandbox() as sandbox:
            await seed_sandbox(sandbox)
            await generate_multi_agent_rule(
                model=model,
                description="find the problem",
                sandbox=sandbox,
                max_model_calls=4,
                usage_handler=UsageMetadataCallbackHandler(),
                checkpointer=saver,
                thread_id="parallel-test-snapshots",
            )
        return await saver.aget_tuple(
            {
                "configurable": {
                    "thread_id": "parallel-test-snapshots",
                    "checkpoint_ns": "",
                }
            }
        )

    snapshot = asyncio.run(generate())
    assert snapshot.checkpoint["channel_values"]["test_files"] == {
        "safe.py": "safe = True\n",
        "vulnerable.py": "vulnerable = True\n",
    }
    writer_tools, critic_tools = ToolAwareFakeChatModel.bound_tool_names
    assert "execute" not in writer_tools and "delete" not in writer_tools
    assert {"execute", "delete", "edit_file"} <= set(critic_tools)


def test_multi_agent_uses_one_shared_model_call_budget(monkeypatch):
    ToolAwareFakeChatModel.calls = 0
    ToolAwareFakeChatModel.seen_messages = []
    monkeypatch.setattr(BaseSandbox, "_awrite_preflight", skip_workspace_preflight)
    model = ToolAwareFakeChatModel(messages=iter([writer_rule_tool_call()]))

    async def generate():
        async with LocalTempDirSandbox() as sandbox:
            await seed_sandbox(sandbox)
            return await generate_multi_agent_rule(
                model=model,
                description="find the problem",
                sandbox=sandbox,
                max_model_calls=1,
                usage_handler=UsageMetadataCallbackHandler(),
                checkpointer=InMemorySaver(),
                thread_id="one-call-budget",
            )

    result = asyncio.run(generate())
    assert "def check" in result
    assert ToolAwareFakeChatModel.calls == 1
    prompt = "\n".join(
        _message_text_for_test(message)
        for message in ToolAwareFakeChatModel.seen_messages[0]
    )
    assert "1 of 1 model call(s) remain" in prompt
    assert ToolAwareFakeChatModel.seen_messages[0][-1].type == "human"
    assert "MODEL CALL BUDGET WARNING" not in _message_text_for_test(
        ToolAwareFakeChatModel.seen_messages[0][0]
    )


@pytest.mark.parametrize(
    ("max_model_calls", "warning_threshold"),
    [(1, 1), (10, 3), (15, 5), (20, 6)],
)
def test_model_call_warning_threshold(max_model_calls, warning_threshold):
    assert (
        _model_budget_warning(warning_threshold, max_model_calls) is not None
    )
    assert (
        _model_budget_warning(warning_threshold + 1, max_model_calls) is None
    )


def test_multi_agent_budget_is_shared_between_writer_and_critic(monkeypatch):
    ToolAwareFakeChatModel.calls = 0
    ToolAwareFakeChatModel.seen_messages = []
    ToolAwareFakeChatModel.bound_tool_names = []
    monkeypatch.setattr(BaseSandbox, "_awrite_preflight", skip_workspace_preflight)
    model = ToolAwareFakeChatModel(
        messages=iter(
            [
                writer_rule_tool_call(),
                AIMessage(content="Rule updated."),
                AIMessage(content="Review complete."),
            ]
        )
    )

    async def generate():
        async with LocalTempDirSandbox() as sandbox:
            await seed_sandbox(sandbox)
            return await generate_multi_agent_rule(
                model=model,
                description="find the problem",
                sandbox=sandbox,
                max_model_calls=3,
                usage_handler=UsageMetadataCallbackHandler(),
                checkpointer=InMemorySaver(),
                thread_id="shared-budget",
            )

    result = asyncio.run(generate())
    assert "Problem detected" in result
    assert ToolAwareFakeChatModel.calls == 3


def test_multi_agent_runs_writer_tools_then_critic_verdict(monkeypatch):
    ToolAwareFakeChatModel.calls = 0
    ToolAwareFakeChatModel.seen_messages = []
    monkeypatch.setattr(BaseSandbox, "_awrite_preflight", skip_workspace_preflight)
    model = ToolAwareFakeChatModel(
        messages=iter(
            [
                writer_rule_tool_call(),
                AIMessage(content=RULE_CODE),
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "submit_verdict",
                            "args": {"passed": True, "feedback": "The rule is correct."},
                            "id": "critic-verdict",
                            "type": "tool_call",
                        }
                    ],
                ),
            ]
        )
    )

    async def generate():
        saver = InMemorySaver()
        async with LocalTempDirSandbox() as sandbox:
            await seed_sandbox(sandbox)
            result = await generate_multi_agent_rule(
                model=model,
                description="find the problem",
                sandbox=sandbox,
                max_model_calls=3,
                usage_handler=UsageMetadataCallbackHandler(),
                checkpointer=saver,
                thread_id="tool-handoff",
                project_system_prompt="Prefer actionable finding messages.",
                skills_files={
                    "rule-guidelines": (
                        "---\nname: rule-guidelines\n"
                        "description: Rule implementation guide\n---\n"
                        "Do not report unsupported assumptions."
                    )
                },
            )
        snapshot = await saver.aget_tuple(
            {"configurable": {"thread_id": "tool-handoff", "checkpoint_ns": ""}}
        )
        return result, snapshot

    result, snapshot = asyncio.run(generate())
    assert "Problem detected" in result
    assert ToolAwareFakeChatModel.calls == 3
    assert snapshot.checkpoint["channel_values"]["rule_code"] == RULE_CODE
    assert "description" not in snapshot.checkpoint["channel_values"]
    writer_prompt = _message_text_for_test(ToolAwareFakeChatModel.seen_messages[0][0])
    critic_prompt = _message_text_for_test(ToolAwareFakeChatModel.seen_messages[2][0])
    assert "Prefer actionable finding messages." in writer_prompt
    assert "rule-guidelines" in writer_prompt
    assert "Rule implementation guide" in writer_prompt
    assert "Prefer actionable finding messages." in critic_prompt
    assert "rule-guidelines" in critic_prompt
    assert "Rule implementation guide" in critic_prompt
    assert "find the problem" in "\n".join(
        _message_text_for_test(message)
        for message in ToolAwareFakeChatModel.seen_messages[2]
    )


def test_multi_agent_preserves_critic_history_between_review_rounds(monkeypatch):
    ToolAwareFakeChatModel.calls = 0
    ToolAwareFakeChatModel.seen_messages = []
    monkeypatch.setattr(BaseSandbox, "_awrite_preflight", skip_workspace_preflight)
    model = ToolAwareFakeChatModel(
        messages=iter(
            [
                writer_rule_tool_call(),
                AIMessage(content="Rule updated."),
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "submit_verdict",
                            "args": {
                                "passed": False,
                                "feedback": "The rule misses inter-file calls.",
                            },
                            "id": "first-verdict",
                            "type": "tool_call",
                        }
                    ],
                ),
                writer_rule_tool_call(
                    RULE_CODE.replace(
                        "Problem detected", "Problem detected across callers"
                    )
                ),
                AIMessage(content="Rule revised."),
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "submit_verdict",
                            "args": {
                                "passed": True,
                                "feedback": "The revised rule covers the case.",
                            },
                            "id": "second-verdict",
                            "type": "tool_call",
                        }
                    ],
                ),
            ]
        )
    )

    async def generate():
        async with LocalTempDirSandbox() as sandbox:
            await seed_sandbox(sandbox)
            return await generate_multi_agent_rule(
                model=model,
                description="find the problem",
                sandbox=sandbox,
                max_model_calls=6,
                usage_handler=UsageMetadataCallbackHandler(),
                checkpointer=InMemorySaver(),
                thread_id="critic-history",
            )

    result = asyncio.run(generate())
    second_review = ToolAwareFakeChatModel.seen_messages[-1]
    contents = [_message_text_for_test(message) for message in second_review]
    assert "Problem detected across callers" in result
    assert "The rule misses inter-file calls." not in "\n".join(contents)
    assert any(
        call["args"].get("feedback") == "The rule misses inter-file calls."
        for message in second_review
        if isinstance(message, AIMessage)
        for call in message.tool_calls
    )
    assert sum("You are the Critic" in content for content in contents) == 1


def test_critic_without_verdict_is_prompted_to_submit_one(monkeypatch):
    ToolAwareFakeChatModel.calls = 0
    ToolAwareFakeChatModel.seen_messages = []
    monkeypatch.setattr(BaseSandbox, "_awrite_preflight", skip_workspace_preflight)
    model = ToolAwareFakeChatModel(
        messages=iter(
            [
                writer_rule_tool_call(),
                AIMessage(content="Rule updated."),
                AIMessage(content="This looks reasonable."),
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "submit_verdict",
                            "args": {"passed": True, "feedback": "Tests pass."},
                            "id": "submit-verdict",
                            "type": "tool_call",
                        }
                    ],
                ),
            ]
        )
    )

    async def generate():
        async with LocalTempDirSandbox() as sandbox:
            await seed_sandbox(sandbox)
            return await generate_multi_agent_rule(
                model=model,
                description="find the problem",
                sandbox=sandbox,
                max_model_calls=4,
                usage_handler=UsageMetadataCallbackHandler(),
                checkpointer=InMemorySaver(),
                thread_id="critic-reminder",
            )

    result = asyncio.run(generate())
    assert "Problem detected" in result
    assert ToolAwareFakeChatModel.calls == 4
    reminder_turn = ToolAwareFakeChatModel.seen_messages[-1]
    assert any(
        getattr(message, "content", "") == "This looks reasonable."
        for message in reminder_turn
    )


def test_invalid_writer_code_is_reprompted_instead_of_failing_run(monkeypatch):
    ToolAwareFakeChatModel.calls = 0
    monkeypatch.setattr(BaseSandbox, "_awrite_preflight", skip_workspace_preflight)
    model = ToolAwareFakeChatModel(
        messages=iter(
            [
                writer_rule_tool_call("def check(:\n    pass"),
                AIMessage(content="Rule updated."),
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "write_file",
                            "args": {
                                "file_path": "/workspace/rule.py",
                                "content": (
                                    "from rule_sdk import Repo\n\n"
                                    "def check(repo: Repo) -> None:\n"
                                    '    repo.report("src/app.py", 1, "Problem detected")'
                                ),
                            },
                            "id": "fix-rule",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessage(content="Rule fixed."),
            ]
        )
    )

    async def generate():
        async with LocalTempDirSandbox() as sandbox:
            await seed_sandbox(sandbox)
            return await generate_multi_agent_rule(
                model=model,
                description="find the problem",
                sandbox=sandbox,
                max_model_calls=4,
                usage_handler=UsageMetadataCallbackHandler(),
                checkpointer=InMemorySaver(),
                thread_id="invalid-writer-retry",
            )

    result = asyncio.run(generate())
    assert "Problem detected" in result
    assert ToolAwareFakeChatModel.calls == 4


class FakeProjectRepository:
    async def get_project_by_id(self, project_id):
        return SimpleNamespace(id=project_id)

    async def is_user_project_member(self, project_id, user_id):
        return True


class FakeAIConfigurationRepository:
    async def get_project_credentials(self, project_id):
        return [
            SimpleNamespace(
                provider_id=7,
                provider=SimpleNamespace(name="google_gemini"),
            )
        ]

    async def get_models_for_provider(self, provider_id):
        return [SimpleNamespace(id=11, model_identifier="fake-model")]

    async def get_agent_skills(self, project_id):
        return []


class FakeRuleRepository:
    def __init__(self, existing_name=None):
        self.existing_name = existing_name

    async def get_by_project_and_name(self, project_id, name):
        if name == self.existing_name:
            return object()
        return None


class FakeGenerationRepository:
    async def create(self, **kwargs):
        self.created = kwargs
        return SimpleNamespace(id=51, **kwargs)

    async def commit(self):
        pass


def make_generation_service(existing_name=None):
    repository = FakeGenerationRepository()
    service = RuleGenerationService(
        generation_repository=repository,
        rule_repository=FakeRuleRepository(existing_name),
        project_repository=FakeProjectRepository(),
        ai_configuration_repository=FakeAIConfigurationRepository(),
    )
    return service, repository


def test_generation_request_persists_name_description_mode_and_maximum_count():
    service, repository = make_generation_service()
    generation = asyncio.run(
        service.request_generation(
            project_id=1,
            user_id=2,
            rule_name=" Avoid shell execution ",
            description=" Detect unsafe shell execution ",
            model_id=11,
            mode="multi_agent",
            iteration_count=20,
        )
    )

    assert generation.id == 51
    assert repository.created["rule_name"] == "Avoid shell execution"
    assert repository.created["initial_instruction"] == "Detect unsafe shell execution"
    assert repository.created["mode"].value == "multi_agent"
    assert repository.created["iteration_count"] == 20


def test_generation_request_rejects_non_positive_iteration_count():
    service, _ = make_generation_service()

    with pytest.raises(RuleGenerationValidationError, match=">= 1"):
        asyncio.run(
            service.request_generation(
                project_id=1,
                user_id=2,
                rule_name="Rule",
                description="Find issue",
                model_id=11,
                mode="iterative",
                iteration_count=0,
            )
        )


def test_generation_request_rejects_duplicate_rule_name():
    service, _ = make_generation_service(existing_name="Duplicate")

    with pytest.raises(RuleGenerationNameConflictError, match="already exists"):
        asyncio.run(
            service.request_generation(
                project_id=1,
                user_id=2,
                rule_name="Duplicate",
                description="Find issue",
                model_id=11,
                mode="simple",
                iteration_count=None,
            )
        )


async def seed_sandbox(sandbox):
    await sandbox.write_files(
        {"app.py": "problem = True\n"},
        "/workspace/repo_real",
    )
    await sandbox.write_files(
        {"__init__.py": ""},
        "/workspace/rule_sdk",
    )
    await sandbox.write_files({".gitkeep": ""}, "/workspace/test_repo")


def _message_text_for_test(message):
    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    return "\n".join(
        block.get("text", "")
        for block in content
        if isinstance(block, dict)
    )


async def skip_workspace_preflight(_backend, _file_path):
    return None
