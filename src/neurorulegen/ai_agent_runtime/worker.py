"""Background Analysis Worker process: polls pending analyses, fetches PR from GitHub, runs agent, and tracks tokens."""

import asyncio
import hashlib
import json
import logging
import multiprocessing
import re
import traceback
from pathlib import Path
from typing import Any

from langchain_core.callbacks import UsageMetadataCallbackHandler
from langchain_core.messages import HumanMessage
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from neurorulegen.ai_agent_runtime.agent import build_pr_analysis_agent
from neurorulegen.ai_configuration.providers import AIProviderRegistry
from neurorulegen.ai_configuration.repository import (
    SQLAlchemyAIConfigurationRepository,
)
from neurorulegen.analysis_management.models import AIAnalysis, RunStatus
from neurorulegen.analysis_management.repository import (
    SQLAlchemyAIAnalysisRepository,
    SQLAlchemyAIFindingRepository,
)
from neurorulegen.analysis_management.run_history import (
    get_checkpoint_bounds,
)
from neurorulegen.common.config import get_settings
from neurorulegen.common.db import create_database
from neurorulegen.github_integration.services import GitHubClient
from neurorulegen.authentication_authorization.repository import (
    SQLAlchemyAuthRepository,
)
from neurorulegen.authentication_authorization.services import GitHubOAuthService
from neurorulegen.ai_agent_runtime.repo_source import GitHubCommitRepoSource
from neurorulegen.ai_agent_runtime.sandbox.modal_session import ModalSandboxSession
from neurorulegen.ai_agent_runtime.scan_runner import DeterministicScanRunner, RulePayload
from neurorulegen.ai_agent_runtime.rule_generation import (
    generate_iterative_rule,
    generate_multi_agent_rule,
    generate_simple_rule,
    load_sdk_files,
)
from neurorulegen.rule_management.models import (
    GenerationMode,
    RepositoryRuleAnalysis,
    RuleGeneration,
    RuleState,
)
from neurorulegen.rule_management.repository import (
    SQLAlchemyRuleAnalysisRepository,
    SQLAlchemyRuleGenerationRepository,
    SQLAlchemyRuleRepository,
)

logger = logging.getLogger("ai_analysis_worker")


def _diff_files_at_commits(
    diff: str,
    base_sha: str,
    head_sha: str,
) -> list[tuple[str, str]]:
    files: list[tuple[str, str]] = []
    for section in re.split(r"(?m)(?=^diff --git )", diff):
        header = section.splitlines()[0] if section else ""
        match = re.match(r"^diff --git a/(.*?) b/(.*)$", header)
        if match is None:
            continue
        deleted = re.search(r"(?m)^\+\+\+ /dev/null$", section) is not None
        filename = match.group(1) if deleted else match.group(2)
        if filename:
            files.append((filename, base_sha if deleted else head_sha))
    return list(dict.fromkeys(files))


class AnalysisWorker:
    def __init__(self, stop_event) -> None:
        self.stop_event = stop_event
        self.settings = get_settings()

    async def run(self) -> None:
        engine, sessionmaker = create_database()
        logger.info("Background Analysis Worker starting...")

        try:
            try:
                async with sessionmaker() as session:
                    recovered_scans = await SQLAlchemyRuleAnalysisRepository(
                        session
                    ).recover_running()
                    if recovered_scans:
                        logger.info("Recovered %s interrupted rule scans.", recovered_scans)
            except Exception:
                logger.exception("Could not recover interrupted rule scans.")

            try:
                async with sessionmaker() as session:
                    recovered_generations = await SQLAlchemyRuleGenerationRepository(
                        session
                    ).recover_running()
                    if recovered_generations:
                        logger.info(
                            "Recovered %s interrupted rule generations.",
                            recovered_generations,
                        )
            except Exception:
                logger.exception("Could not recover interrupted rule generations.")

            # Recover any tasks left RUNNING from a prior crash/restart
            try:
                async with sessionmaker() as session:
                    repo = SQLAlchemyAIAnalysisRepository(session)
                    recovered = await repo.recover_stale_running()
                    if recovered > 0:
                        logger.info(f"Recovered {recovered} stale RUNNING tasks.")
            except Exception as e:
                logger.error(f"Error recovering stale tasks: {e}")

            async with AsyncPostgresSaver.from_conn_string(self.settings.postgres_dsn) as checkpointer:
                await checkpointer.setup()
                prefer_rule_scan = False
                prefer_generation = False

                while not self.stop_event.is_set():
                    try:
                        task: AIAnalysis | None = None
                        rule_task: RepositoryRuleAnalysis | None = None
                        generation_task: RuleGeneration | None = None
                        if prefer_generation:
                            async with sessionmaker() as session:
                                generation_task = await SQLAlchemyRuleGenerationRepository(
                                    session
                                ).claim_next_pending()
                        if generation_task is None and prefer_rule_scan:
                            async with sessionmaker() as session:
                                rule_task = await SQLAlchemyRuleAnalysisRepository(
                                    session
                                ).claim_next_pending()
                        if generation_task is None and rule_task is None:
                            async with sessionmaker() as session:
                                task = await SQLAlchemyAIAnalysisRepository(
                                    session
                                ).claim_next_pending()
                        if (
                            generation_task is None
                            and task is None
                            and rule_task is None
                            and not prefer_rule_scan
                        ):
                            async with sessionmaker() as session:
                                rule_task = await SQLAlchemyRuleAnalysisRepository(
                                    session
                                ).claim_next_pending()
                        if (
                            generation_task is None
                            and task is None
                            and rule_task is None
                        ):
                            async with sessionmaker() as session:
                                generation_task = await SQLAlchemyRuleGenerationRepository(
                                    session
                                ).claim_next_pending()
                        prefer_rule_scan = not prefer_rule_scan
                        prefer_generation = not prefer_generation
                        if generation_task is not None:
                            await self.process_rule_generation(
                                generation_task, sessionmaker, checkpointer
                            )
                        elif task is not None:
                            await self.process_analysis(
                                task=task,
                                sessionmaker=sessionmaker,
                                checkpointer=checkpointer,
                            )
                        elif rule_task is not None:
                            await self.process_rule_analysis(rule_task, sessionmaker)
                    except Exception as e:
                        logger.error(f"Error in analysis worker poll loop: {e}\n{traceback.format_exc()}")

                    # Sleep 1 second checking stop_event
                    for _ in range(10):
                        if self.stop_event.is_set():
                            break
                        await asyncio.sleep(0.1)

        finally:
            await engine.dispose()
            logger.info("Background Analysis Worker gracefully stopped.")

    async def process_rule_generation(
        self,
        task: RuleGeneration,
        sessionmaker: Any,
        checkpointer: AsyncPostgresSaver,
    ) -> None:
        usage_handler = None
        generated_code = None
        failure = None
        repo_commit_sha = getattr(task, "repo_commit_sha", None)
        try:
            project_system_prompt = task.project.additional_system_prompt
            skills_files: dict[str, str] = {}
            async with sessionmaker() as session:
                ai_configuration_repository = SQLAlchemyAIConfigurationRepository(
                    session
                )
                credential = await ai_configuration_repository.get_credential(
                    task.project_id,
                    task.model.provider_id,
                )
                if credential is None:
                    raise ValueError(
                        f"Provider credentials are missing for provider "
                        f"#{task.model.provider_id}."
                    )
                if task.mode in {
                    GenerationMode.ITERATIVE,
                    GenerationMode.MULTI_AGENT,
                }:
                    enabled_skills = await ai_configuration_repository.get_agent_skills(
                        task.project_id
                    )
                    skills_files = {
                        skill.name: skill.content
                        for skill in enabled_skills
                        if skill.enabled
                    }
                api_key = credential.api_key_encrypted.decode("utf-8")
                provider_config = {}
                if credential.config_encrypted:
                    try:
                        provider_config = json.loads(
                            credential.config_encrypted.decode("utf-8")
                        )
                    except (UnicodeDecodeError, json.JSONDecodeError) as error:
                        raise ValueError(
                            f"Provider credentials #{credential.id} have invalid "
                            "encrypted configuration."
                        ) from error
                    if not isinstance(provider_config, dict):
                        raise ValueError(
                            f"Provider credentials #{credential.id} have invalid "
                            "configuration."
                        )

            model = AIProviderRegistry.create_chat_model(
                provider_name=task.model.provider.name,
                model_identifier=task.model.model_identifier,
                api_key=api_key,
                config=provider_config,
            )
            usage_handler = UsageMetadataCallbackHandler()

            if task.mode == GenerationMode.SIMPLE:
                generated_code = await generate_simple_rule(
                    model,
                    task.initial_instruction,
                    usage_handler,
                    project_system_prompt,
                    checkpointer,
                    task.langgraph_thread_id,
                )
            else:
                repo_url = task.project.github_repo_url
                if not repo_url:
                    raise ValueError(
                        "A connected GitHub repository is required for "
                        f"{task.mode.value} generation."
                    )
                repo_owner, repo_name = GitHubClient.parse_repo_string(repo_url)
                async with sessionmaker() as session:
                    github_client = GitHubClient(
                        oauth_service=GitHubOAuthService(
                            client_id=self.settings.github_client_id,
                            client_secret=self.settings.github_client_secret,
                            redirect_uri=self.settings.github_redirect_uri,
                            auth_repository=SQLAlchemyAuthRepository(session),
                            app_slug=self.settings.github_app_slug,
                        )
                    )
                    repo_details = await github_client.get_repository_details(
                        repo_url,
                        user_id=task.started_by_user_id,
                    )
                    default_branch = repo_details.get("default_branch")
                    if not isinstance(default_branch, str) or not default_branch:
                        raise ValueError(
                            "GitHub did not return a default branch for the project."
                        )
                    commit_sha = repo_commit_sha or await github_client.resolve_commit(
                        repo_owner, repo_name, default_branch,
                        user_id=task.started_by_user_id,
                    )
                    repo_commit_sha = commit_sha
                    repo_files = await GitHubCommitRepoSource(
                        github_client=github_client,
                        repo_owner=repo_owner,
                        repo_name=repo_name,
                        commit_sha=commit_sha,
                        user_id=task.started_by_user_id,
                    ).fetch_files()

                sdk_files = load_sdk_files()
                async with ModalSandboxSession(
                    app_name=self.settings.modal_app_name,
                    sandbox_timeout=self.settings.modal_sandbox_timeout_seconds,
                    idle_timeout=self.settings.modal_sandbox_idle_timeout_seconds,
                    token_id=(
                        self.settings.modal_token_id.get_secret_value()
                        if self.settings.modal_token_id
                        else None
                    ),
                    token_secret=(
                        self.settings.modal_token_secret.get_secret_value()
                        if self.settings.modal_token_secret
                        else None
                    ),
                ) as sandbox:
                    await sandbox.write_files(repo_files, "/workspace/repo_real")
                    await sandbox.write_files(sdk_files, "/workspace/rule_sdk")
                    await sandbox.write_files(
                        {".gitkeep": ""},
                        "/workspace/test_repo",
                    )
                    if task.mode == GenerationMode.ITERATIVE:
                        generated_code = await generate_iterative_rule(
                            model=model,
                            description=task.initial_instruction,
                            sandbox=sandbox,
                            max_model_calls=task.iteration_count,
                            usage_handler=usage_handler,
                            checkpointer=checkpointer,
                            thread_id=task.langgraph_thread_id,
                            project_system_prompt=project_system_prompt,
                            skills_files=skills_files,
                            resume_checkpoint_id=task.source_checkpoint_id,
                            resume_checkpoint_ns=task.source_checkpoint_ns or "",
                            continuation_instruction=task.continuation_instruction,
                        )
                    elif task.mode == GenerationMode.MULTI_AGENT:
                        generated_code = await generate_multi_agent_rule(
                            model=model,
                            description=task.initial_instruction,
                            sandbox=sandbox,
                            max_model_calls=task.iteration_count,
                            usage_handler=usage_handler,
                            checkpointer=checkpointer,
                            thread_id=task.langgraph_thread_id,
                            project_system_prompt=project_system_prompt,
                            skills_files=skills_files,
                            resume_checkpoint_id=task.source_checkpoint_id,
                            resume_checkpoint_ns=task.source_checkpoint_ns or "",
                            continuation_instruction=task.continuation_instruction,
                        )
                    else:
                        raise ValueError(f"Unsupported generation mode: {task.mode}.")
        except Exception as error:
            logger.exception("Rule generation #%s failed.", task.id)
            failure = str(error)

        usage = self._rule_generation_usage(task, usage_handler)
        try:
            async with sessionmaker() as session:
                generation_repository = SQLAlchemyRuleGenerationRepository(session)
                generation = await generation_repository.get_by_project_and_id(
                    task.project_id, task.id
                )
                if generation is None:
                    raise ValueError(f"Rule generation #{task.id} no longer exists.")
                generation.input_tokens = usage["input_tokens"]
                generation.output_tokens = usage["output_tokens"]
                generation.cached_input_tokens = usage["cached_input_tokens"]
                generation.cache_write_input_tokens = usage[
                    "cache_write_input_tokens"
                ]
                generation.cache_write_input_tokens_long_ttl = usage[
                    "cache_write_input_tokens_long_ttl"
                ]
                generation.repo_commit_sha = repo_commit_sha
                if task.mode != GenerationMode.SIMPLE:
                    generation.skills_config_hash = hashlib.sha256(
                        json.dumps(
                            [
                                {"name": name, "content": content}
                                for name, content in sorted(skills_files.items())
                            ],
                            sort_keys=True,
                        ).encode()
                    ).digest()
                if hasattr(checkpointer, "alist"):
                    generation.head_checkpoint_id = await get_checkpoint_bounds(
                        checkpointer, task.langgraph_thread_id
                    )
                if failure is not None:
                    generation.status = RunStatus.FAILED
                    generation.error_message = failure
                else:
                    rule = await SQLAlchemyRuleRepository(session).create(
                        project_id=task.project_id,
                        name=task.rule_name,
                        code=generated_code,
                        state=RuleState.DRAFT,
                    )
                    generation.generated_rule_id = rule.id
                    generation.status = RunStatus.COMPLETED
                    generation.error_message = None
                await generation_repository.commit()
        except Exception as persistence_error:
            logger.exception("Could not persist final status for rule generation #%s.", task.id)
            try:
                async with sessionmaker() as session:
                    generation_repository = SQLAlchemyRuleGenerationRepository(session)
                    generation = await generation_repository.get_by_project_and_id(
                        task.project_id, task.id
                    )
                    if generation is not None:
                        generation.status = RunStatus.FAILED
                        generation.error_message = str(persistence_error)
                        generation.input_tokens = usage["input_tokens"]
                        generation.output_tokens = usage["output_tokens"]
                        generation.cached_input_tokens = usage["cached_input_tokens"]
                        generation.cache_write_input_tokens = usage[
                            "cache_write_input_tokens"
                        ]
                        generation.cache_write_input_tokens_long_ttl = usage[
                            "cache_write_input_tokens_long_ttl"
                        ]
                        await generation_repository.commit()
            except Exception:
                logger.exception(
                    "Could not record persistence failure for rule generation #%s.",
                    task.id,
                )

    @staticmethod
    def _rule_generation_usage(task: RuleGeneration, usage_handler) -> dict[str, int]:
        totals = {
            "input_tokens": 0,
            "output_tokens": 0,
            "cached_input_tokens": 0,
            "cache_write_input_tokens": 0,
            "cache_write_input_tokens_long_ttl": 0,
        }
        if usage_handler is None:
            return totals
        adapter = AIProviderRegistry.get_adapter(task.model.provider.name)
        for usage in (usage_handler.usage_metadata or {}).values():
            normalized = adapter.normalize_usage_metadata(usage)
            totals["input_tokens"] += normalized.input_tokens
            totals["output_tokens"] += normalized.output_tokens
            totals["cached_input_tokens"] += normalized.cached_input_tokens
            totals["cache_write_input_tokens"] += normalized.cache_write_input_tokens
            totals["cache_write_input_tokens_long_ttl"] += (
                normalized.cache_write_input_tokens_long_ttl
            )
        return totals

    async def process_analysis(
        self,
        task: AIAnalysis,
        sessionmaker: Any,
        checkpointer: AsyncPostgresSaver,
    ) -> None:
        project_id = task.pull_request.project_id
        pr_number = task.pull_request.github_pr_number
        repo_url = task.pull_request.project.github_repo_url

        mcp_client = None
        checkpoint_head_id = None
        try:
            if not repo_url:
                raise ValueError(
                    f"GitHub repository URL is missing for project #{project_id}."
                )

            # 1. Fetch PR details and changed file content in a short session.
            async with sessionmaker() as session:
                github_client = GitHubClient(
                    oauth_service=GitHubOAuthService(
                        client_id=self.settings.github_client_id,
                        client_secret=self.settings.github_client_secret,
                        redirect_uri=self.settings.github_redirect_uri,
                        auth_repository=SQLAlchemyAuthRepository(session),
                        app_slug=self.settings.github_app_slug,
                    )
                )
                user_id = task.started_by_user_id
                if task.source_checkpoint_id:
                    base_sha = task.base_commit_hash
                    head_sha = task.head_commit_hash
                    diff_text = task.diff or ""
                    if not base_sha or not head_sha or not diff_text:
                        raise ValueError(
                            "The source analysis has no complete PR snapshot."
                        )
                else:
                    pr_data = await github_client.get_pull_request(
                        repo_url, pr_number, user_id=user_id
                    )
                    base_sha = pr_data.get("base", {}).get("sha", "")
                    head_sha = pr_data.get("head", {}).get("sha", "")
                    diff_text = task.diff or ""
                if not diff_text and not task.source_checkpoint_id:
                    diff_text = await github_client.get_pull_request_diff(
                        repo_url, pr_number, user_id=user_id
                    )

                # 2. Fetch changed files content (skipping deleted files)
                project_files: dict[str, str] = {}
                if task.source_checkpoint_id:
                    changed_files = _diff_files_at_commits(diff_text, base_sha, head_sha)
                else:
                    pr_files = await github_client.get_pull_request_files(
                        repo_url, pr_number, user_id=user_id
                    )
                    changed_files = [
                        (
                            file.get("filename"),
                            base_sha if file.get("status") == "deleted" else head_sha,
                        )
                        for file in pr_files
                        if file.get("filename") and file.get("status") != "removed"
                    ]
                for filename, ref in changed_files:
                    try:
                        content = await github_client.get_file_content(
                            repo_url, filename, ref=ref, user_id=user_id
                        )
                        project_files[filename] = content
                    except Exception as ex:
                        logger.warning(f"Could not fetch file {filename} at ref: {ex}")

            # 3. Short session 2: Load credentials, MCP, and Skills
            async with sessionmaker() as session:
                ai_config_repo = SQLAlchemyAIConfigurationRepository(session)
                cred = await ai_config_repo.get_credential(project_id, task.model.provider_id)
                if not cred:
                    raise ValueError(f"Provider credentials missing for provider #{task.model.provider_id}.")

                all_mcps = await ai_config_repo.get_mcp_servers(project_id)
                mcp_config = {}
                for server in all_mcps:
                    if not server.enabled:
                        continue
                    connection_config = {}
                    if server.connection_config_encrypted:
                        try:
                            connection_config = json.loads(
                                server.connection_config_encrypted.decode("utf-8")
                            )
                        except (UnicodeDecodeError, json.JSONDecodeError) as ex:
                            raise ValueError(
                                f"MCP server '{server.name}' has invalid encrypted connection configuration."
                            ) from ex
                        if not isinstance(connection_config, dict):
                            raise ValueError(
                                f"MCP server '{server.name}' has invalid connection configuration."
                            )
                    mcp_config[server.name] = {
                        "transport": server.transport.value,
                        "url": server.url,
                        "headers": connection_config.get("headers", {}),
                    }
                all_skills = await ai_config_repo.get_agent_skills(project_id)
                skills_files = {s.name: s.content for s in all_skills if s.enabled}

                api_key = cred.api_key_encrypted.decode("utf-8")
                prov_config = {}
                if cred.config_encrypted:
                    try:
                        prov_config = json.loads(
                            cred.config_encrypted.decode("utf-8")
                        )
                    except (UnicodeDecodeError, json.JSONDecodeError) as ex:
                        raise ValueError(
                            f"Provider credentials #{cred.id} have invalid encrypted configuration."
                        ) from ex
                    if not isinstance(prov_config, dict):
                        raise ValueError(
                            f"Provider credentials #{cred.id} have invalid configuration."
                        )

            # Callback for saving findings immediately to database in isolated sessions
            async def on_finding(finding_dict: dict[str, Any]) -> None:
                try:
                    async with sessionmaker() as f_session:
                        f_repo = SQLAlchemyAIFindingRepository(f_session)
                        await f_repo.create(
                            ai_analysis_id=task.id,
                            description=finding_dict["description"],
                            file_path=finding_dict["file_path"],
                            diff_side=finding_dict["diff_side"],
                            start_line=finding_dict["start_line"],
                            end_line=finding_dict["end_line"],
                        )
                        await f_session.commit()
                except Exception as f_err:
                    logger.error(f"Failed to persist finding in DB: {f_err}")

            agent, token_handler, mcp_client = await build_pr_analysis_agent(
                model_name=task.model.model_identifier,
                provider_name=task.model.provider.name,
                api_key=api_key,
                provider_config=prov_config,
                system_prompt=task.system_prompt,
                mcp_servers_config=mcp_config,
                skills_files=skills_files,
                project_files=project_files,
                checkpointer=checkpointer,
                on_finding=on_finding,
            )

            # 4. Invoke agent (handling US-24 forking if source checkpoint is provided)
            if task.source_checkpoint_id:
                input_message = (task.continuation_instruction or "").strip()
                if not input_message:
                    raise ValueError("A continuation instruction is required.")
                source_config = {
                    "configurable": {
                        "thread_id": task.langgraph_thread_id,
                        "checkpoint_id": task.source_checkpoint_id,
                    },
                    "callbacks": [token_handler],
                }
                if task.source_checkpoint_ns is not None:
                    source_config["configurable"]["checkpoint_ns"] = task.source_checkpoint_ns

                fork_config = await agent.aupdate_state(
                    source_config,
                    {"messages": [HumanMessage(content=input_message)]},
                    as_node="tools",
                )
                await agent.ainvoke(None, fork_config)
            else:
                input_message = (
                    "Analyze the following Pull Request code diff for Python "
                    f"quality issues and security:\n\n{diff_text}"
                )
                if task.continuation_instruction:
                    input_message += (
                        f"\n\nAdditional instruction: {task.continuation_instruction}"
                    )
                config = {
                    "configurable": {
                        "thread_id": task.langgraph_thread_id,
                    },
                    "callbacks": [token_handler],
                }
                await agent.ainvoke({"messages": [HumanMessage(content=input_message)]}, config=config)

            if hasattr(checkpointer, "alist"):
                checkpoint_head_id = await get_checkpoint_bounds(
                    checkpointer,
                    task.langgraph_thread_id,
                    task.source_checkpoint_ns or "",
                )
            run_status = RunStatus.COMPLETED
            error_msg = None

        except Exception as ex:
            logger.error(f"Analysis task #{task.id} execution failed: {ex}\n{traceback.format_exc()}")
            run_status = RunStatus.FAILED
            error_msg = str(ex)

        finally:
            if mcp_client and hasattr(mcp_client, "close"):
                try:
                    await mcp_client.close()
                except Exception:
                    pass

        # 5. Short session 3: Safely persist token metrics, metadata, and status
        try:
            usage_by_model = token_handler.usage_metadata or {}
            usage_adapter = AIProviderRegistry.get_adapter(
                task.model.provider.name
            )
            normalized_usage = [
                usage_adapter.normalize_usage_metadata(usage)
                for usage in usage_by_model.values()
            ]
            input_tokens = sum(usage.input_tokens for usage in normalized_usage)
            output_tokens = sum(usage.output_tokens for usage in normalized_usage)
            cached_tokens = sum(
                usage.cached_input_tokens for usage in normalized_usage
            )
            cache_write_tokens = sum(
                usage.cache_write_input_tokens for usage in normalized_usage
            )
            cache_write_tokens_long_ttl = sum(
                usage.cache_write_input_tokens_long_ttl
                for usage in normalized_usage
            )

            async with sessionmaker() as session:
                analysis_repo = SQLAlchemyAIAnalysisRepository(session)
                analysis = (
                    await analysis_repo.get_by_id(task.id)
                    if hasattr(analysis_repo, "get_by_id")
                    else None
                )
                if analysis is not None:
                    analysis.head_checkpoint_id = checkpoint_head_id
                await analysis_repo.update_token_usage(
                    analysis_id=task.id,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cached_input_tokens=cached_tokens,
                    cache_write_input_tokens=cache_write_tokens,
                    cache_write_input_tokens_long_ttl=cache_write_tokens_long_ttl,
                )
                await analysis_repo.update_status_and_metadata(
                    analysis_id=task.id,
                    status=run_status,
                    error_message=error_msg,
                    diff=diff_text if "diff_text" in locals() else None,
                    base_commit_hash=base_sha if "base_sha" in locals() else None,
                    head_commit_hash=head_sha if "head_sha" in locals() else None,
                )
        except Exception as fin_err:
            logger.error(f"Failed to record final status for task #{task.id}: {fin_err}")

    async def process_rule_analysis(
        self, task: RepositoryRuleAnalysis, sessionmaker: Any
    ) -> None:
        log_lines: list[str] = []
        try:
            async with sessionmaker() as session:
                analysis_repo = SQLAlchemyRuleAnalysisRepository(session)
                task = await analysis_repo.get_by_id(task.id)
                if task is None:
                    raise ValueError(f"Rule analysis #{task.id} no longer exists.")
                if not task.project.github_repo_url:
                    raise ValueError("Project has no connected GitHub repository.")
                owner, repo_name = GitHubClient.parse_repo_string(
                    task.project.github_repo_url
                )
                github_client = GitHubClient(
                    oauth_service=GitHubOAuthService(
                        client_id=self.settings.github_client_id,
                        client_secret=self.settings.github_client_secret,
                        redirect_uri=self.settings.github_redirect_uri,
                        auth_repository=SQLAlchemyAuthRepository(session),
                        app_slug=self.settings.github_app_slug,
                    )
                )
                rules = await SQLAlchemyRuleRepository(session).list_by_project(
                    task.project_id, state=RuleState.ENABLED, limit=100000
                )
                if not rules:
                    log_lines.append("No enabled deterministic rules for this project.")
                else:
                    runner = DeterministicScanRunner(
                        sandbox_factory=lambda: ModalSandboxSession(
                            app_name=self.settings.modal_app_name,
                            sandbox_timeout=self.settings.modal_sandbox_timeout_seconds,
                            idle_timeout=self.settings.modal_sandbox_idle_timeout_seconds,
                            token_id=(
                                self.settings.modal_token_id.get_secret_value()
                                if self.settings.modal_token_id
                                else None
                            ),
                            token_secret=(
                                self.settings.modal_token_secret.get_secret_value()
                                if self.settings.modal_token_secret
                                else None
                            ),
                        ),
                        sdk_source_dir=(
                            Path(__file__).parent / "rule_analysis_engine"
                        ),
                        command_timeout_seconds=self.settings.rule_execution_timeout_seconds,
                    )
                    results = await runner.run_scan(
                        GitHubCommitRepoSource(
                            github_client=github_client,
                            repo_owner=owner,
                            repo_name=repo_name,
                            commit_sha=task.repository_commit_hash,
                            user_id=task.started_by_user_id,
                        ),
                        [
                            RulePayload(rule.id, rule.name, rule.code)
                            for rule in rules
                        ],
                    )
                    for result in results:
                        if result.error:
                            log_lines.append(
                                f"[{result.rule_name}] FAILED: {result.error}"
                            )
                        else:
                            for finding in result.findings:
                                log_lines.append(
                                    f"[{result.rule_name}] "
                                    f"{finding.get('file', '?')}:"
                                    f"{finding.get('line', '?')} — "
                                    f"{finding.get('message', '')}"
                                )
                            log_lines.append(
                                f"[{result.rule_name}] "
                                f"{len(result.findings)} finding(s)"
                            )
                failed = any(" FAILED:" in line for line in log_lines)
                await analysis_repo.update_result(
                    task.id,
                    RunStatus.FAILED if failed else RunStatus.COMPLETED,
                    "\n".join(log_lines),
                    "One or more rules failed to execute." if failed else None,
                )
        except Exception as error:
            logger.exception("Deterministic analysis #%s failed.", task.id)
            async with sessionmaker() as session:
                analysis_repo = SQLAlchemyRuleAnalysisRepository(session)
                await analysis_repo.update_result(
                    task.id,
                    RunStatus.FAILED,
                    "\n".join(log_lines),
                    "Unexpected error",
                )


def worker_process_main(stop_event) -> None:
    """Entry point for the separate OS worker process."""
    worker = AnalysisWorker(stop_event=stop_event)
    asyncio.run(worker.run())
