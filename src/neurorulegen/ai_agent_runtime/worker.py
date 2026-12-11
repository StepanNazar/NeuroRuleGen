"""Background Analysis Worker process: polls pending analyses, fetches PR from GitHub, runs agent, and tracks tokens."""

import asyncio
import json
import logging
import multiprocessing
import traceback
from pathlib import Path
from typing import Any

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
from neurorulegen.rule_management.models import RepositoryRuleAnalysis, RuleState
from neurorulegen.rule_management.repository import (
    SQLAlchemyRuleAnalysisRepository,
    SQLAlchemyRuleRepository,
)

logger = logging.getLogger("ai_analysis_worker")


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

                while not self.stop_event.is_set():
                    try:
                        task: AIAnalysis | None = None
                        rule_task: RepositoryRuleAnalysis | None = None
                        if prefer_rule_scan:
                            async with sessionmaker() as session:
                                rule_task = await SQLAlchemyRuleAnalysisRepository(
                                    session
                                ).claim_next_pending()
                        if rule_task is None:
                            async with sessionmaker() as session:
                                task = await SQLAlchemyAIAnalysisRepository(
                                    session
                                ).claim_next_pending()
                        if task is None and rule_task is None and not prefer_rule_scan:
                            async with sessionmaker() as session:
                                rule_task = await SQLAlchemyRuleAnalysisRepository(
                                    session
                                ).claim_next_pending()
                        prefer_rule_scan = not prefer_rule_scan
                        if task is not None:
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
                pr_data = await github_client.get_pull_request(
                    repo_url, pr_number, user_id=user_id
                )
                base_sha = pr_data.get("base", {}).get("sha", "")
                head_sha = pr_data.get("head", {}).get("sha", "")

                diff_text = task.diff
                if not diff_text:
                    diff_text = await github_client.get_pull_request_diff(
                        repo_url, pr_number, user_id=user_id
                    )

                # 2. Fetch changed files content (skipping deleted files)
                pr_files = await github_client.get_pull_request_files(
                    repo_url, pr_number, user_id=user_id
                )
                project_files: dict[str, str] = {}
                for f in pr_files:
                    filename = f.get("filename")
                    status = f.get("status", "")
                    if not filename or status == "removed":
                        continue
                    try:
                        ref = base_sha if status == "deleted" else head_sha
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
            input_message = (
                f"Analyze the following Pull Request code diff for Python quality issues and security:\n\n{diff_text}"
            )
            if task.continuation_instruction:
                input_message += f"\n\nAdditional instruction: {task.continuation_instruction}"

            if task.source_checkpoint_id:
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
                )
                await agent.ainvoke(None, fork_config)
            else:
                config = {
                    "configurable": {
                        "thread_id": task.langgraph_thread_id,
                    },
                    "callbacks": [token_handler],
                }
                await agent.ainvoke({"messages": [HumanMessage(content=input_message)]}, config=config)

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
