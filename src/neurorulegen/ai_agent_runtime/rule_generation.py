"""LangChain workflows for generating deterministic rules."""

from __future__ import annotations

import ast
import math
import re
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, TypedDict

from deepagents.backends import CompositeBackend, StoreBackend
from deepagents.backends.utils import create_file_data
from deepagents.middleware.filesystem import FilesystemMiddleware
from deepagents.middleware.skills import SkillsMiddleware
from langchain.agents import create_agent
from langchain.agents.middleware import (
    AgentMiddleware,
    AgentState,
    ModelCallLimitMiddleware,
    ModelRequest,
)
from langchain_core.callbacks import UsageMetadataCallbackHandler
from langchain_core.messages import (
    AIMessage,
    AnyMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain.tools.tool_node import ToolCallRequest
from langchain_core.tools import InjectedToolCallId, tool
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode
from langgraph.store.memory import InMemoryStore
from langgraph.types import Command

from neurorulegen.ai_agent_runtime.rule_sdk_description import RULE_SDK_DESCRIPTION
from neurorulegen.ai_agent_runtime.sandbox.deepagents_adapter import (
    DeepAgentsSandboxAdapter,
)
from neurorulegen.ai_agent_runtime.sandbox.session import SandboxSession

RULE_TEMPLATE = """from rule_sdk import Repo


def check(repo: Repo) -> None:
    pass
"""

RULE_SYSTEM_PROMPT = f"""You generate deterministic Python rules for a repository-analysis SDK.

{RULE_SDK_DESCRIPTION}

Implement `check(repo: Repo) -> None` and report each confirmed violation with
`repo.report(file=..., line=..., message=..., end_line=..., trace=...)`.
Return only the complete Python source for the rule, without Markdown fences.
Do not invent SDK methods or report a finding without evidence.
"""

ITERATIVE_SYSTEM_PROMPT = f"""{RULE_SYSTEM_PROMPT}

You are an iterative rule author. The repository is mounted at
`/workspace/repo_real`, the SDK at `/workspace/rule_sdk`, your rule at
`/workspace/rule.py`, and synthetic cases at `/workspace/test_repo`.
Inspect relevant repository code, then implement the rule. Use the filesystem
tools to inspect and edit files. Never modify `/workspace/repo_real` or
`/workspace/rule_sdk`.

Plan representative safe examples that should produce no findings (false
positives) and problematic examples that should produce findings (false
negatives). Create or update these examples under `/workspace/test_repo`, run
the rule SDK CLI against them, inspect the findings and command output, and
revise the rule and cases when results disagree with expectations. You may run
additional checks against `/workspace/repo_real`. Keep the final rule in
`/workspace/rule.py` and summarize the checks you performed.

"""

WRITER_SYSTEM_PROMPT = f"""You are the Writer in a rule-generation team.

{RULE_SDK_DESCRIPTION}

The repository is mounted at `/workspace/repo_real`, the SDK at
`/workspace/rule_sdk`, your rule at `/workspace/rule.py`, and synthetic cases
at `/workspace/test_repo`. Read relevant source from the repository and
implement or revise only `/workspace/rule.py` using filesystem tools. Do not
edit test cases or run commands; Critic owns rule verification. Never modify
`/workspace/repo_real` or `/workspace/rule_sdk`.

When Critic supplies feedback, revise the rule. Do not return the
implementation as text; keep the current source in `/workspace/rule.py`.
"""

CRITIC_SYSTEM_PROMPT = f"""You are the Critic in a rule-generation team.

{RULE_SDK_DESCRIPTION}

Review the problem description, current `/workspace/rule.py`, and repository
under `/workspace/repo_real`. Never modify `/workspace/rule.py`,
`/workspace/repo_real`, or `/workspace/rule_sdk`. You may read files throughout
the workspace and create, edit, or delete files only under
`/workspace/test_repo`. You may choose your own approach to review and verification:
inspect the rule and repository, create safe examples for false-positive
coverage and problematic examples for false-negative coverage, run available
checks, or use another relevant method. Do not follow a fixed test sequence.
Base your verdict on the evidence you consider relevant and call
`submit_verdict(passed, feedback)` before finishing. If more work is needed,
give concrete feedback and set `passed=False`.

"""


def validate_rule_code(code: str) -> str:
    clean_code = code.strip()
    if not clean_code:
        raise ValueError("The model returned no rule code.")
    try:
        module = ast.parse(clean_code)
    except SyntaxError as error:
        raise ValueError(
            f"The generated rule has invalid Python syntax: {error}"
        ) from error
    check_function = next(
        (
            node
            for node in module.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "check"
        ),
        None,
    )
    if check_function is None:
        raise ValueError("The generated rule must define check(repo: Repo).")
    if all(
        isinstance(statement, ast.Pass)
        or (
            isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Constant)
            and statement.value.value is Ellipsis
        )
        for statement in check_function.body
    ):
        raise ValueError("The generated rule must implement a detection condition.")
    return clean_code + "\n"


async def generate_simple_rule(
    model: Any,
    description: str,
    usage_handler: UsageMetadataCallbackHandler,
    project_system_prompt: str | None = None,
    checkpointer: BaseCheckpointSaver | None = None,
    thread_id: str | None = None,
) -> str:
    async def invoke_model(state: SimpleRuleState) -> dict[str, list[AnyMessage]]:
        response = await model.ainvoke(state["messages"])
        return {"messages": [response]}

    graph = StateGraph(SimpleRuleState)
    graph.add_node("model", invoke_model)
    graph.add_edge(START, "model")
    graph.add_edge("model", END)
    app = graph.compile(checkpointer=checkpointer)
    config: dict[str, Any] = {"callbacks": [usage_handler]}
    if checkpointer is not None:
        if not thread_id:
            raise ValueError("A thread ID is required when checkpointing generation.")
        config["configurable"] = {"thread_id": thread_id}
    result = await app.ainvoke(
        {
            "messages": [
                SystemMessage(
                    content=_with_project_system_prompt(
                        RULE_SYSTEM_PROMPT,
                        project_system_prompt,
                    )
                ),
                HumanMessage(content=description),
            ]
        },
        config=config,
    )
    response = result["messages"][-1]
    return validate_rule_code(_extract_code(_message_text(response)))


async def generate_iterative_rule(
    model: Any,
    description: str,
    sandbox: SandboxSession,
    max_model_calls: int,
    usage_handler: UsageMetadataCallbackHandler,
    checkpointer: BaseCheckpointSaver | None = None,
    thread_id: str | None = None,
    project_system_prompt: str | None = None,
    skills_files: dict[str, str] | None = None,
    resume_checkpoint_id: str | None = None,
    resume_checkpoint_ns: str = "",
    continuation_instruction: str | None = None,
) -> str:
    backend = DeepAgentsSandboxAdapter(sandbox)
    agent_backend, skills_middleware, skills_store = _build_agent_backend(
        backend,
        skills_files,
    )
    filesystem = FilesystemMiddleware(
        backend=agent_backend,
        tool_token_limit_before_evict=3000,
    )
    guard = WorkspaceToolGuardMiddleware(
        middleware=filesystem,
        sandbox=sandbox,
        role="iterative",
    )
    agent = create_agent(
        model=model,
        tools=[],
        middleware=[
            guard,
            filesystem,
            skills_middleware,
            ModelCallBudgetWarningMiddleware(max_model_calls),
            ModelCallLimitMiddleware(
                run_limit=max_model_calls,
                exit_behavior="end",
            ),
        ],
        state_schema=IterativeRuleState,
        checkpointer=checkpointer,
        store=skills_store,
    )
    config: dict[str, Any] = {"callbacks": [usage_handler]}
    if checkpointer is not None:
        if not thread_id:
            raise ValueError("A thread ID is required when checkpointing generation.")
        config["configurable"] = {"thread_id": thread_id}
    if resume_checkpoint_id:
        source_config = {
            "configurable": {
                **config["configurable"],
                "checkpoint_id": resume_checkpoint_id,
                "checkpoint_ns": resume_checkpoint_ns,
            }
        }
        snapshot = await agent.aget_state(source_config)
        await _restore_workspace(sandbox, snapshot.values)
        fork_config = await agent.aupdate_state(
            source_config,
            {
                "messages": _continued_messages(
                    snapshot.values.get("messages", []),
                    continuation_instruction,
                ),
                "run_model_call_count": 0,
                "budget_warning_sent": False,
            },
            as_node="tools",
        )
        result = await agent.ainvoke(None, {**fork_config, "callbacks": [usage_handler]})
    else:
        result = await agent.ainvoke(
            {
                "messages": [
                    SystemMessage(
                        content=_with_project_system_prompt(
                            ITERATIVE_SYSTEM_PROMPT,
                            project_system_prompt,
                        )
                    ),
                    HumanMessage(content=description),
                ],
                "rule_code": RULE_TEMPLATE,
                "test_files": {},
                "budget_warning_sent": False,
            },
            config=config,
        )
    try:
        rule_code = await sandbox.read_file("/workspace/rule.py")
    except FileNotFoundError:
        rule_code = RULE_TEMPLATE
    if rule_code.strip() == RULE_TEMPLATE.strip():
        response = next(
            (
                message
                for message in reversed(result["messages"])
                if isinstance(message, AIMessage) and not message.tool_calls
            ),
            None,
        )
        if response is not None:
            fallback_code = _extract_code(_message_text(response))
            if "def check" in fallback_code:
                rule_code = validate_rule_code(fallback_code)
                await sandbox.write_files({"rule.py": rule_code}, "/workspace")
    return validate_rule_code(rule_code)


def _replace_value(_current: str, update: str) -> str:
    return update


def _build_agent_backend(
    sandbox_backend,
    skills_files: dict[str, str] | None,
) -> tuple[CompositeBackend, SkillsMiddleware, InMemoryStore]:
    skills_store = InMemoryStore()
    for skill_name, content in (skills_files or {}).items():
        skills_store.put(
            ("files",),
            f"/{skill_name}/SKILL.md",
            create_file_data(content),
        )
    skills_backend = StoreBackend(
        store=skills_store,
        namespace=lambda _: ("files",),
    )
    agent_backend = CompositeBackend(
        default=sandbox_backend,
        routes={"/skills/": skills_backend},
    )
    skills_middleware = SkillsMiddleware(
        backend=agent_backend,
        sources=["/skills/"],
    )
    return agent_backend, skills_middleware, skills_store


class IterativeRuleState(AgentState):
    rule_code: Annotated[str, _replace_value]
    test_files: Annotated[dict[str, str], _merge_test_files]
    budget_warning_sent: bool


class SimpleRuleState(TypedDict):
    messages: Annotated[list[AnyMessage], add_messages]


class MultiAgentRuleState(TypedDict):
    rule_code: Annotated[str, _replace_value]
    test_files: Annotated[dict[str, str], _merge_test_files]
    feedback: str
    writer_error: str
    passed: bool
    verdict_submitted: bool
    model_calls: int
    max_model_calls: int
    writer_messages: Annotated[list[AnyMessage], add_messages]
    critic_messages: Annotated[list[AnyMessage], add_messages]


async def generate_multi_agent_rule(
    model: Any,
    description: str,
    sandbox: SandboxSession,
    max_model_calls: int,
    usage_handler: UsageMetadataCallbackHandler,
    checkpointer: BaseCheckpointSaver,
    thread_id: str,
    project_system_prompt: str | None = None,
    skills_files: dict[str, str] | None = None,
    resume_checkpoint_id: str | None = None,
    resume_checkpoint_ns: str = "",
    continuation_instruction: str | None = None,
) -> str:
    sandbox_backend = DeepAgentsSandboxAdapter(sandbox)
    backend, skills_middleware, _skills_store = _build_agent_backend(
        sandbox_backend,
        skills_files,
    )
    writer_filesystem = FilesystemMiddleware(
        backend=backend,
        tool_token_limit_before_evict=3000,
    )
    critic_filesystem = FilesystemMiddleware(
        backend=backend,
        tool_token_limit_before_evict=3000,
    )

    writer_tools = writer_filesystem.tools
    writer_tools = [
        filesystem_tool
        for filesystem_tool in writer_tools
        if filesystem_tool.name not in {"execute", "delete"}
    ]
    critic_tools = critic_filesystem.tools
    writer_system_prompt = _with_project_system_prompt(
        WRITER_SYSTEM_PROMPT,
        project_system_prompt,
    )
    critic_system_prompt = _with_project_system_prompt(
        CRITIC_SYSTEM_PROMPT,
        project_system_prompt,
    )
    skills_update = await skills_middleware.abefore_agent(
        {"messages": [], "skills_metadata": None},
        runtime=None,
        config={},
    )
    skills_state = {
        "skills_metadata": skills_update.get("skills_metadata", []),
        "skills_load_errors": skills_update.get("skills_load_errors", []),
    }

    async def writer_tool_call(request: ToolCallRequest, handler):
        response = await _execute_filesystem_tool(
            request=request,
            handler=handler,
            middleware=writer_filesystem,
            sandbox=sandbox,
            role="writer",
        )
        return response

    async def critic_tool_call(request: ToolCallRequest, handler):
        response = await _execute_filesystem_tool(
            request=request,
            handler=handler,
            middleware=critic_filesystem,
            sandbox=sandbox,
            role="critic",
        )
        return response

    @tool
    async def submit_verdict(
        passed: bool,
        feedback: str,
        tool_call_id: Annotated[str, InjectedToolCallId],
    ) -> Command:
        """Submit the Critic's verdict and actionable feedback."""
        return Command(
            update={
                "passed": passed,
                "feedback": feedback,
                "verdict_submitted": True,
                "critic_messages": [
                    ToolMessage(
                        content="Verdict submitted.",
                        tool_call_id=tool_call_id,
                    )
                ],
            }
        )

    critic_tools = [*critic_tools, submit_verdict]
    writer_model = model.bind_tools(writer_tools)
    critic_model = model.bind_tools(critic_tools)

    async def call_writer(state: MultiAgentRuleState) -> dict[str, Any]:
        if state["model_calls"] >= state["max_model_calls"]:
            return {}
        response = await _invoke_with_skills(
            model=writer_model,
            messages=state["writer_messages"],
            tools=writer_tools,
            skills_middleware=skills_middleware,
            skills_state=skills_state,
            usage_handler=usage_handler,
            remaining_model_calls=(
                state["max_model_calls"] - state["model_calls"]
            ),
            max_model_calls=state["max_model_calls"],
        )
        updates: dict[str, Any] = {
            "writer_messages": [response],
            "model_calls": state["model_calls"] + 1,
            "writer_error": "",
        }
        if not response.tool_calls:
            rule_code = state["rule_code"]
            if rule_code.strip() == RULE_TEMPLATE.strip():
                updates["writer_error"] = (
                    "You must use write_file or edit_file to implement "
                    "/workspace/rule.py; returning code in chat is not sufficient."
                )
            else:
                try:
                    updates["rule_code"] = validate_rule_code(rule_code)
                except ValueError as error:
                    updates["writer_error"] = str(error)
        return updates

    async def call_critic(state: MultiAgentRuleState) -> dict[str, Any]:
        if state["model_calls"] >= state["max_model_calls"]:
            return {}
        response = await _invoke_with_skills(
            model=critic_model,
            messages=state["critic_messages"],
            tools=critic_tools,
            skills_middleware=skills_middleware,
            skills_state=skills_state,
            usage_handler=usage_handler,
            remaining_model_calls=(
                state["max_model_calls"] - state["model_calls"]
            ),
            max_model_calls=state["max_model_calls"],
        )
        return {
            "critic_messages": [response],
            "model_calls": state["model_calls"] + 1,
            "verdict_submitted": False,
        }

    def prepare_critic(state: MultiAgentRuleState) -> dict[str, Any]:
        return {
            "critic_messages": [
                HumanMessage(
                    content=(
                        f"Review this updated rule:\n```python\n"
                        f"{state['rule_code']}\n```\n\n"
                        "Verify it against the original problem and your previous "
                        "review. Submit your verdict with any remaining concerns."
                    )
                ),
            ],
            "verdict_submitted": False,
        }

    def retry_writer(state: MultiAgentRuleState) -> dict[str, Any]:
        return {
            "writer_messages": [
                HumanMessage(
                    content=(
                        "The previous response was not a valid complete rule: "
                        f"{state['writer_error']} Revise the source in "
                        "/workspace/rule.py using the filesystem tools."
                    )
                )
            ]
        }

    def prepare_writer_revision(state: MultiAgentRuleState) -> dict[str, Any]:
        return {
            "writer_messages": [
                HumanMessage(
                    content=(
                        f"Critic feedback: {state['feedback']}\n"
                        "Revise /workspace/rule.py; Critic will verify the changes."
                    )
                )
            ]
        }

    def retry_critic(state: MultiAgentRuleState) -> dict[str, Any]:
        return {
            "critic_messages": [
                HumanMessage(
                    content=(
                        "You have not submitted a verdict. Call "
                        "`submit_verdict(passed, feedback)` now. If evidence is "
                        "insufficient, set passed=False and state the remaining "
                        "concerns."
                    )
                )
            ]
        }

    def after_writer(state: MultiAgentRuleState) -> str:
        response = state["writer_messages"][-1]
        if isinstance(response, AIMessage) and response.tool_calls:
            return "writer_tools"
        if state["model_calls"] >= state["max_model_calls"]:
            return END
        if state["writer_error"]:
            return "writer_retry"
        return "prepare_critic"

    def after_writer_tools(state: MultiAgentRuleState) -> str:
        if state["model_calls"] >= state["max_model_calls"]:
            return END
        return "writer_model"

    def after_critic(state: MultiAgentRuleState) -> str:
        response = state["critic_messages"][-1]
        if isinstance(response, AIMessage) and response.tool_calls:
            return "critic_tools"
        if state["model_calls"] >= state["max_model_calls"]:
            return END
        return "critic_retry"

    def after_critic_tools(state: MultiAgentRuleState) -> str:
        if state["passed"]:
            return END
        if state["verdict_submitted"]:
            return (
                "writer_revision"
                if state["model_calls"] < state["max_model_calls"]
                else END
            )
        if state["model_calls"] >= state["max_model_calls"]:
            return END
        return "critic_retry"

    def after_writer_retry(state: MultiAgentRuleState) -> str:
        return (
            "writer_model"
            if state["model_calls"] < state["max_model_calls"]
            else END
        )

    def after_critic_retry(state: MultiAgentRuleState) -> str:
        return (
            "critic_model"
            if state["model_calls"] < state["max_model_calls"]
            else END
        )

    graph = StateGraph(MultiAgentRuleState)
    graph.add_node("writer_model", call_writer)
    graph.add_node(
        "writer_tools",
        ToolNode(
            writer_tools,
            messages_key="writer_messages",
            awrap_tool_call=writer_tool_call,
        ),
    )
    graph.add_node("writer_retry", retry_writer)
    graph.add_node("prepare_writer_revision", prepare_writer_revision)
    graph.add_node("prepare_critic", prepare_critic)
    graph.add_node("critic_model", call_critic)
    graph.add_node(
        "critic_tools",
        ToolNode(
            critic_tools,
            messages_key="critic_messages",
            awrap_tool_call=critic_tool_call,
        ),
    )
    graph.add_node("critic_retry", retry_critic)
    graph.add_edge(START, "writer_model")
    graph.add_conditional_edges(
        "writer_model",
        after_writer,
        {
            "writer_tools": "writer_tools",
            "writer_retry": "writer_retry",
            "prepare_critic": "prepare_critic",
            END: END,
        },
    )
    graph.add_conditional_edges(
        "writer_tools",
        after_writer_tools,
        {"writer_model": "writer_model", END: END},
    )
    graph.add_conditional_edges(
        "writer_retry",
        after_writer_retry,
        {"writer_model": "writer_model", END: END},
    )
    graph.add_edge("prepare_critic", "critic_model")
    graph.add_conditional_edges(
        "critic_model",
        after_critic,
        {"critic_tools": "critic_tools", "critic_retry": "critic_retry", END: END},
    )
    graph.add_conditional_edges(
        "critic_tools",
        after_critic_tools,
        {
            "writer_revision": "prepare_writer_revision",
            "critic_retry": "critic_retry",
            END: END,
        },
    )
    graph.add_edge("prepare_writer_revision", "writer_model")
    graph.add_conditional_edges(
        "critic_retry",
        after_critic_retry,
        {"critic_model": "critic_model", END: END},
    )

    compiled_graph = graph.compile(checkpointer=checkpointer)
    initial_state = {
            "rule_code": RULE_TEMPLATE,
            "test_files": {},
            "feedback": "",
            "writer_error": "",
            "passed": False,
            "verdict_submitted": False,
            "model_calls": 0,
            "max_model_calls": max_model_calls,
            "writer_messages": [
                SystemMessage(content=writer_system_prompt),
                HumanMessage(content=description),
            ],
            "critic_messages": [
                SystemMessage(content=critic_system_prompt),
                HumanMessage(content=description),
            ],
        }
    config = {
            "configurable": {
                "thread_id": thread_id,
                "checkpoint_ns": "",
            },
            "callbacks": [usage_handler],
        }
    if resume_checkpoint_id:
        source_config = {
            "configurable": {
                **config["configurable"],
                "checkpoint_id": resume_checkpoint_id,
                "checkpoint_ns": resume_checkpoint_ns,
            }
        }
        snapshot = await compiled_graph.aget_state(source_config)
        values = snapshot.values
        await _restore_workspace(sandbox, values)
        parent = (
            await compiled_graph.aget_state(snapshot.parent_config)
            if snapshot.parent_config
            else None
        )
        parent_values = parent.values if parent else {}
        channel = next(
            (
                key
                for key in ("writer_messages", "critic_messages")
                if values.get(key, []) != parent_values.get(key, [])
            ),
            "writer_messages",
        )
        state_update: dict[str, Any] = {
            channel: _continued_messages(
                values.get(channel, []),
                continuation_instruction,
            ),
            "model_calls": 0,
            "max_model_calls": max_model_calls,
            "passed": False,
            "verdict_submitted": False,
        }
        if channel == "writer_messages":
            state_update["writer_error"] = ""
        fork_config = await compiled_graph.aupdate_state(
            source_config,
            state_update,
            as_node="writer_tools" if channel == "writer_messages" else "critic_tools",
        )
        result = await compiled_graph.ainvoke(
            None,
            {**fork_config, "callbacks": [usage_handler]},
        )
    else:
        result = await compiled_graph.ainvoke(initial_state, config=config)
    return validate_rule_code(result["rule_code"])


async def _restore_workspace(sandbox: SandboxSession, values: dict[str, Any]) -> None:
    rule_code = values.get("rule_code")
    if isinstance(rule_code, str):
        await sandbox.write_files({"rule.py": rule_code}, "/workspace")
    test_files = values.get("test_files", {})
    if isinstance(test_files, dict):
        await sandbox.write_files(
            {
                path: content
                for path, content in test_files.items()
                if isinstance(path, str) and isinstance(content, str)
            },
            "/workspace/test_repo",
        )


def _continued_messages(
    messages: list[Any],
    instruction: str | None,
) -> list[Any]:
    updated = list(messages)
    completed_calls = {
        message.tool_call_id
        for message in updated
        if isinstance(message, ToolMessage)
    }
    for message in updated:
        if isinstance(message, AIMessage):
            for call in message.tool_calls:
                if call["id"] not in completed_calls:
                    updated.append(
                        ToolMessage(
                            content="Interrupted by user instruction.",
                            tool_call_id=call["id"],
                        )
                    )
                    completed_calls.add(call["id"])
    if not instruction or not instruction.strip():
        raise ValueError("A continuation instruction is required.")
    updated.append(HumanMessage(content=instruction.strip()))
    return updated


async def _execute_filesystem_tool(
    request: ToolCallRequest,
    handler,
    middleware: FilesystemMiddleware,
    sandbox: SandboxSession,
    role: str,
    apply_filesystem_middleware: bool = True,
) -> ToolMessage | Command:
    tool_call = request.tool_call
    name = tool_call["name"]
    arguments = tool_call.get("args", {})
    if name in {"write_file", "edit_file"}:
        path = _workspace_path(arguments.get("file_path", ""))
        allowed_roots = {
            "writer": ("/workspace/rule.py",),
            "critic": ("/workspace/test_repo/",),
            "iterative": ("/workspace/rule.py", "/workspace/test_repo/"),
        }[role]
        if not any(
            path == allowed or (allowed.endswith("/") and path.startswith(allowed))
            for allowed in allowed_roots
        ):
            return _tool_error(
                request,
                f"{role.title()} is not allowed to modify {path or 'that path'}.",
            )
    elif name == "delete":
        path = _workspace_path(arguments.get("file_path", ""))
        if role not in {"critic", "iterative"} or not path.startswith(
            "/workspace/test_repo/"
        ):
            return _tool_error(
                request,
                f"{role.title()} is not allowed to delete {path or 'that path'}.",
            )
    elif name == "execute" and role == "writer":
        return _tool_error(
            request,
            "Writer must not execute commands; Critic owns rule verification.",
        )

    result = (
        await middleware.awrap_tool_call(request, handler)
        if apply_filesystem_middleware
        else await handler(request)
    )
    if name not in {"write_file", "edit_file", "delete"} or (
        isinstance(result, ToolMessage) and result.status == "error"
    ):
        return result

    update: dict[str, Any] = {}
    path = _workspace_path(arguments.get("file_path", ""))
    if path == "/workspace/rule.py":
        update["rule_code"] = await sandbox.read_file(path)
    elif path.startswith("/workspace/test_repo/"):
        relative_path = path.removeprefix("/workspace/test_repo/")
        update["test_files"] = {
            relative_path: None if name == "delete" else await sandbox.read_file(path)
        }
    if not update:
        return result
    if isinstance(result, Command):
        merged_update = dict(result.update or {})
        merged_update.update(update)
        return Command(
            graph=result.graph,
            update=merged_update,
            resume=result.resume,
            goto=result.goto,
        )
    channel = {
        "writer": "writer_messages",
        "critic": "critic_messages",
        "iterative": "messages",
    }[role]
    update[channel] = [result]
    return Command(update=update)


def _with_project_system_prompt(
    system_prompt: str,
    project_system_prompt: str | None,
) -> str:
    if not project_system_prompt or not project_system_prompt.strip():
        return system_prompt
    return (
        f"{system_prompt}\n\nProject Additional Instructions:\n"
        f"{project_system_prompt.strip()}"
    )


async def _invoke_with_skills(
    model,
    messages: list[AnyMessage],
    tools,
    skills_middleware: SkillsMiddleware,
    skills_state: dict[str, Any],
    usage_handler: UsageMetadataCallbackHandler,
    remaining_model_calls: int,
    max_model_calls: int,
) -> AIMessage:
    """Use the skills middleware to inject skills metadata into system message."""
    system_message = messages[0]
    conversation = messages[1:]
    request = ModelRequest(
        model=model,
        messages=conversation,
        system_message=system_message,
        tools=tools,
        state={"messages": conversation, **skills_state},
    )
    request = skills_middleware.modify_request(request)
    warning = _model_budget_warning(remaining_model_calls, max_model_calls)
    if warning:
        request = request.override(
            messages=[*request.messages, HumanMessage(content=warning)]
        )
    model_messages = (
        [request.system_message] if request.system_message is not None else []
    ) + request.messages
    return await request.model.ainvoke(
        model_messages,
        config={"callbacks": [usage_handler]},
    )


def _model_budget_warning(
    remaining_model_calls: int,
    max_model_calls: int,
) -> str | None:
    warning_threshold = min(
        max_model_calls,
        max(3, math.ceil(max_model_calls * 0.3)),
    )
    if remaining_model_calls > warning_threshold:
        return None
    return (
        f"[MODEL CALL BUDGET WARNING] {remaining_model_calls} of "
        f"{max_model_calls} model call(s) remain, including this call. "
        "Prioritize completing the rule and any essential verification now."
    )


class ModelCallBudgetWarningMiddleware(AgentMiddleware):
    def __init__(self, max_model_calls: int) -> None:
        self._max_model_calls = max_model_calls

    def before_model(self, state: IterativeRuleState, runtime) -> dict[str, Any] | None:
        if state.get("budget_warning_sent", False):
            return None
        completed_calls = state.get("run_model_call_count", 0)
        remaining_model_calls = self._max_model_calls - completed_calls
        warning = _model_budget_warning(
            remaining_model_calls,
            self._max_model_calls,
        )
        if warning is None:
            return None
        return {
            "messages": [HumanMessage(content=warning)],
            "budget_warning_sent": True,
        }


def _merge_test_files(
    current: dict[str, str],
    update: dict[str, str | None],
) -> dict[str, str]:
    merged = dict(current)
    for path, content in update.items():
        if content is None:
            merged.pop(path, None)
        else:
            merged[path] = content
    return merged


class WorkspaceToolGuardMiddleware(AgentMiddleware):
    def __init__(
        self,
        middleware: FilesystemMiddleware,
        sandbox: SandboxSession,
        role: str,
    ) -> None:
        self._middleware = middleware
        self._sandbox = sandbox
        self._role = role

    async def awrap_tool_call(self, request, handler):
        return await _execute_filesystem_tool(
            request=request,
            handler=handler,
            middleware=self._middleware,
            sandbox=self._sandbox,
            role=self._role,
            apply_filesystem_middleware=False,
        )


def _tool_error(request: ToolCallRequest, message: str) -> ToolMessage:
    return ToolMessage(
        content=f"Error: {message}",
        tool_call_id=request.tool_call["id"],
        status="error",
    )


def _workspace_path(path: str) -> str:
    if not path:
        return ""
    pure_path = PurePosixPath(path)
    if not pure_path.is_absolute() or ".." in pure_path.parts:
        return ""
    return pure_path.as_posix()


def _message_text(message: Any) -> str:
    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            block["text"]
            for block in content
            if isinstance(block, dict) and isinstance(block.get("text"), str)
        )
    return str(content)


def _extract_code(content: str) -> str:
    match = re.search(
        r"```(?:python|py)?\s*(.*?)```",
        content,
        re.DOTALL | re.IGNORECASE,
    )
    return match.group(1) if match else content


def load_sdk_files() -> dict[str, bytes]:
    sdk_dir = Path(__file__).parent / "rule_analysis_engine"
    return {
        file.relative_to(sdk_dir).as_posix(): file.read_bytes()
        for file in sdk_dir.rglob("*.py")
    }
