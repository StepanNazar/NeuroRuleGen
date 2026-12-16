"""Web controllers for AI analysis, fork sessions, results, and token monitoring."""

from typing import Annotated, Any
from urllib.parse import quote_plus

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from neurorulegen.ai_configuration.repository import (
    SQLAlchemyAIConfigurationRepository,
)
from neurorulegen.analysis_management.repository import (
    SQLAlchemyAIAnalysisRepository,
    SQLAlchemyAIFindingRepository,
    SQLAlchemyPullRequestRepository,
)
from neurorulegen.analysis_management.services import (
    AnalysisError,
    AnalysisManagementService,
    AnalysisNotFoundError,
    AnalysisPermissionDeniedError,
    AnalysisValidationError,
    ModelNotConfiguredError,
)
from neurorulegen.authentication_authorization.models import User
from neurorulegen.common.db import get_db_session
from neurorulegen.common.enums import RunStatus
from neurorulegen.project_management.repository import (
    SQLAlchemyProjectRepository,
)
from neurorulegen.rule_management.analysis_services import (
    RuleAnalysisError,
    RuleAnalysisNotFoundError,
    RuleAnalysisPermissionError,
    RuleAnalysisService,
)
from neurorulegen.rule_management.generation_services import (
    RuleGenerationModelError,
    RuleGenerationNameConflictError,
    RuleGenerationNotFoundError,
    RuleGenerationPermissionError,
    RuleGenerationService,
    RuleGenerationValidationError,
)
from neurorulegen.user_interface.rendering import render
from neurorulegen.web_controllers.authentication_authorization import (
    get_current_activated_user,
)
from neurorulegen.web_controllers.project_management import (
    get_rule_analysis_service,
    get_project_service,
    get_rule_generation_service,
    project_context,
)

router = APIRouter()


def get_analysis_service(
    db: AsyncSession = Depends(get_db_session),  # noqa: B008
) -> AnalysisManagementService:
    return AnalysisManagementService(
        analysis_repo=SQLAlchemyAIAnalysisRepository(db),
        pr_repo=SQLAlchemyPullRequestRepository(db),
        finding_repo=SQLAlchemyAIFindingRepository(db),
        project_repo=SQLAlchemyProjectRepository(db),
        ai_config_repo=SQLAlchemyAIConfigurationRepository(db),
    )


@router.get("/projects/{project_id}/analyses/new")
async def new_analysis(
    request: Request,
    project_id: int,
    pr: int | None = None,
    current_user: User = Depends(get_current_activated_user),  # noqa: B008
    project_service=Depends(get_project_service),  # noqa: B008
    analysis_service: AnalysisManagementService = Depends(get_analysis_service),  # noqa: B008
):
    project = await project_service.get_project_details(project_id, current_user.id)
    available_models = await analysis_service.get_available_models(project_id)

    return render(
        request,
        "pages/analysis_management/new.html",
        "New AI PR analysis",
        pr=pr,
        models=available_models,
        **project_context(project_id, project, current_user),
    )


@router.post("/projects/{project_id}/analyses/new")
async def start_analysis(
    project_id: int,
    pr: Annotated[int, Form()],
    model_id: Annotated[int, Form()],
    instruction: Annotated[str, Form()] = "",
    current_user: User = Depends(get_current_activated_user),  # noqa: B008
    analysis_service: AnalysisManagementService = Depends(get_analysis_service),  # noqa: B008
):
    try:
        analysis = await analysis_service.request_pr_analysis(
            project_id=project_id,
            user_id=current_user.id,
            pr_number=pr,
            model_id=model_id,
            additional_instruction=instruction,
        )
        return RedirectResponse(
            f"/projects/{project_id}/analyses/{analysis.id}/log", status_code=303
        )
    except ModelNotConfiguredError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except AnalysisPermissionDeniedError as e:
        raise HTTPException(status_code=403, detail=str(e))


@router.get("/projects/{project_id}/analyses/{run_id}")
async def result(
    request: Request,
    project_id: int,
    run_id: int,
    current_user: User = Depends(get_current_activated_user),  # noqa: B008
    project_service=Depends(get_project_service),  # noqa: B008
    analysis_service: AnalysisManagementService = Depends(get_analysis_service),  # noqa: B008
):
    project = await project_service.get_project_details(project_id, current_user.id)
    analysis, findings_list = await analysis_service.get_analysis_result(
        project_id=project_id, user_id=current_user.id, analysis_id=run_id
    )

    findings_json = [
        {
            "file": f.file_path,
            "side": "new" if f.diff_side.value == "RIGHT" else "old",
            "start": f.start_line,
            "end": f.end_line,
            "description": f.description,
        }
        for f in findings_list
    ]

    run_dict = {
        "id": analysis.id,
        "title": f"Analysis #{analysis.id}",
        "status": analysis.status.value.capitalize(),
        "pr": analysis.pull_request.github_pr_number if analysis.pull_request else None,
        "provider": analysis.model.provider.name if analysis.model else "",
        "model": analysis.model.model_identifier if analysis.model else "",
    }

    return render(
        request,
        "pages/analysis_management/result.html",
        f"Analysis #{run_id}",
        run=run_dict,
        run_id=run_id,
        diff=analysis.diff or "",
        findings=findings_json,
        **project_context(project_id, project, current_user),
    )


@router.post("/projects/{project_id}/rule-analyses")
async def run_rules(
    project_id: int,
    repository_ref: Annotated[str, Form()],
    current_user: User = Depends(get_current_activated_user),  # noqa: B008
    rule_analysis_service: RuleAnalysisService = Depends(get_rule_analysis_service),  # noqa: B008
):
    try:
        analysis = await rule_analysis_service.request_scan(
            project_id, current_user.id, repository_ref
        )
    except RuleAnalysisPermissionError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    except RuleAnalysisNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except RuleAnalysisError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return RedirectResponse(
        f"/projects/{project_id}/rule-analyses/{analysis.id}", status_code=303
    )


@router.get("/projects/{project_id}/rule-analyses/{run_id}")
async def rule_output(
    request: Request,
    project_id: int,
    run_id: int,
    current_user: User = Depends(get_current_activated_user),  # noqa: B008
    rule_analysis_service: RuleAnalysisService = Depends(get_rule_analysis_service),  # noqa: B008
    project_service=Depends(get_project_service),  # noqa: B008
):
    try:
        analysis = await rule_analysis_service.get_scan(
            project_id, current_user.id, run_id
        )
    except RuleAnalysisPermissionError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    except RuleAnalysisNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    project = await project_service.get_project_details(project_id, current_user.id)
    run = {
        "id": analysis.id,
        "title": f"Rule-based analysis #{analysis.id}",
        "status": analysis.status.value.capitalize(),
        "commit": analysis.repository_commit_hash,
        "error": analysis.error_message,
    }
    return render(
        request,
        "pages/analysis_management/rule_output.html",
        f"Rule-based analysis #{run_id}",
        run=run,
        output=analysis.execution_log,
        **project_context(project_id, project, current_user),
    )


@router.get("/projects/{project_id}/generations/new")
async def generation_form(
    request: Request,
    project_id: int,
    description: str = "",
    current_user: User = Depends(get_current_activated_user),  # noqa: B008
    project_service=Depends(get_project_service),  # noqa: B008
    generation_service: RuleGenerationService = Depends(
        get_rule_generation_service
    ),  # noqa: B008
):
    project = await project_service.get_project_details(project_id, current_user.id)
    models = await generation_service.get_available_models(project_id)
    return render(
        request,
        "pages/analysis_management/generation.html",
        "Generate a rule",
        rule_name="",
        description=description,
        models=models,
        **project_context(project_id, project, current_user),
    )


@router.post("/projects/{project_id}/generations/new")
async def start_generation(
    project_id: int,
    rule_name: Annotated[str, Form()],
    description: Annotated[str, Form()],
    model_id: Annotated[int, Form()],
    mode: Annotated[str, Form()],
    iteration_count: Annotated[int | None, Form()] = None,
    current_user: User = Depends(get_current_activated_user),  # noqa: B008
    generation_service: RuleGenerationService = Depends(
        get_rule_generation_service
    ),  # noqa: B008
):
    try:
        generation = await generation_service.request_generation(
            project_id=project_id,
            user_id=current_user.id,
            rule_name=rule_name,
            description=description,
            model_id=model_id,
            mode=mode,
            iteration_count=iteration_count,
        )
    except RuleGenerationNameConflictError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except RuleGenerationModelError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except RuleGenerationNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except RuleGenerationPermissionError as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    except RuleGenerationValidationError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return RedirectResponse(
        f"/projects/{project_id}/generations/{generation.id}/log", status_code=303
    )


@router.get("/projects/{project_id}/analyses/{run_id}/log")
@router.get("/projects/{project_id}/generations/{run_id}/log")
async def run_log(
    request: Request,
    project_id: int,
    run_id: int,
    current_user: User = Depends(get_current_activated_user),  # noqa: B008
    project_service=Depends(get_project_service),  # noqa: B008
    analysis_service: AnalysisManagementService = Depends(get_analysis_service),  # noqa: B008
    generation_service: RuleGenerationService = Depends(
        get_rule_generation_service
    ),  # noqa: B008
):
    generation = "/generations/" in request.url.path
    project = await project_service.get_project_details(project_id, current_user.id)

    if not generation:
        analysis, findings_list = await analysis_service.get_analysis_result(
            project_id=project_id, user_id=current_user.id, analysis_id=run_id
        )
        run_dict = {
            "id": analysis.id,
            "title": f"Analysis #{analysis.id}",
            "status": analysis.status.value.capitalize(),
            "provider": analysis.model.provider.name if analysis.model else "",
            "model": analysis.model.model_identifier if analysis.model else "",
            "author": analysis.started_by_user.email if analysis.started_by_user else "",
            "input_tokens": analysis.input_tokens,
            "output_tokens": analysis.output_tokens,
            "total_tokens": analysis.input_tokens + analysis.output_tokens,
            "base_commit": analysis.base_commit_hash,
            "head_commit": analysis.head_commit_hash,
            "system_prompt": analysis.system_prompt,
            "instruction": analysis.continuation_instruction or "",
            "original": analysis.source_analysis_id,
            "tools_changed": (
                await analysis_service.tools_changed(analysis)
                or request.query_params.get("tools_changed") == "1"
            ),
        }
        events = (
            await analysis_service.get_checkpoint_timeline(
                analysis.langgraph_thread_id,
                analysis.head_checkpoint_id,
                analysis.system_prompt,
            )
            if analysis.head_checkpoint_id
            else []
        )
        for event in events:
            event["branches"] = [
                fork.id
                for fork in analysis.forks
                if fork.source_checkpoint_id == event["checkpoint_id"]
            ]
    else:
        try:
            rule_generation = await generation_service.get_generation(
                project_id=project_id,
                generation_id=run_id,
                user_id=current_user.id,
            )
        except RuleGenerationNotFoundError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        except RuleGenerationPermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error
        mode_labels = {
            "simple": "Simple",
            "iterative": "Iterative",
            "multi_agent": "Multi-agent",
        }
        run_dict = {
            "id": run_id,
            "title": f"Rule generation #{run_id}",
            "status": rule_generation.status.value.capitalize(),
            "provider": rule_generation.model.provider.name,
            "model": rule_generation.model.model_identifier,
            "author": rule_generation.started_by_user.email,
            "mode": mode_labels[rule_generation.mode.value],
            "iterations": rule_generation.iteration_count,
            "instruction": rule_generation.initial_instruction,
            "rule_name": rule_generation.rule_name,
            "rule_id": rule_generation.generated_rule_id,
            "error": rule_generation.error_message,
            "rule_code": (
                rule_generation.generated_rule.code
                if rule_generation.generated_rule
                else None
            ),
            "input_tokens": rule_generation.input_tokens,
            "output_tokens": rule_generation.output_tokens,
            "total_tokens": (
                rule_generation.input_tokens + rule_generation.output_tokens
            ),
            "original": rule_generation.source_generation_id,
            "tools_changed": (
                await generation_service.skills_changed(rule_generation)
                or request.query_params.get("tools_changed") == "1"
            ),
        }
        events = (
            await analysis_service.get_checkpoint_timeline(
                rule_generation.langgraph_thread_id,
                rule_generation.head_checkpoint_id,
            )
            if rule_generation.head_checkpoint_id
            else []
        )
        for event in events:
            event["branches"] = [
                fork.id
                for fork in rule_generation.forks
                if fork.source_checkpoint_id == event["checkpoint_id"]
            ]

    return render(
        request,
        "pages/analysis_management/log.html",
        f"{'Rule generation' if generation else 'AI analysis'} log #{run_id}",
        generation=generation,
        run=run_dict,
        run_id=run_id,
        events=events,
        instruction=run_dict.get("instruction", ""),
        original=run_dict.get("original"),
        original_event=request.query_params.get("event"),
        **project_context(project_id, project, current_user),
    )


@router.post("/projects/{project_id}/runs/{run_id}/fork")
async def fork(
    request: Request,
    project_id: int,
    run_id: int,
    current_user: User = Depends(get_current_activated_user),  # noqa: B008
    analysis_service: AnalysisManagementService = Depends(get_analysis_service),  # noqa: B008
    generation_service: RuleGenerationService = Depends(
        get_rule_generation_service
    ),  # noqa: B008
):
    data = await request.form()
    generation = data.get("generation") == "1"
    event_id = str(data.get("event", "1"))
    checkpoint_id = str(data.get("checkpoint_id", "") or event_id)
    checkpoint_ns = str(data.get("checkpoint_ns", ""))
    instruction = str(data.get("instruction", ""))

    if generation:
        try:
            source_generation = await generation_service.get_generation(
                project_id=project_id,
                generation_id=run_id,
                user_id=current_user.id,
            )
            timeline = await analysis_service.get_checkpoint_timeline(
                source_generation.langgraph_thread_id,
                source_generation.head_checkpoint_id,
            )
            selected = next(
                (
                    event
                    for event in timeline
                    if event["checkpoint_id"] == checkpoint_id
                    and event["checkpoint_ns"] == checkpoint_ns
                    and event["can_fork"]
                ),
                None,
            )
            if selected is None:
                raise HTTPException(
                    status_code=400,
                    detail="Choose a resumable message checkpoint from this generation.",
                )
            fork_run, drifted = await generation_service.create_fork(
                project_id=project_id,
                generation_id=run_id,
                user_id=current_user.id,
                checkpoint_id=checkpoint_id,
                checkpoint_ns=checkpoint_ns,
                instruction=instruction,
            )
        except RuleGenerationNotFoundError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        except RuleGenerationPermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error
        except RuleGenerationValidationError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        url = f"/projects/{project_id}/generations/{fork_run.id}/log?original={run_id}&tools_changed={int(drifted)}"
    else:
        try:
            source_analysis, _ = await analysis_service.get_analysis_result(
                project_id=project_id,
                user_id=current_user.id,
                analysis_id=run_id,
            )
            timeline = await analysis_service.get_checkpoint_timeline(
                source_analysis.langgraph_thread_id,
                source_analysis.head_checkpoint_id,
                source_analysis.system_prompt,
            )
            selected = next(
                (
                    event
                    for event in timeline
                    if event["checkpoint_id"] == checkpoint_id
                    and event["checkpoint_ns"] == checkpoint_ns
                    and event["can_fork"]
                ),
                None,
            )
            if selected is None:
                raise HTTPException(
                    status_code=400,
                    detail="Choose a resumable message checkpoint from this analysis.",
                )
            fork_run, drifted = await analysis_service.create_fork(
                project_id=project_id,
                user_id=current_user.id,
                source_analysis_id=run_id,
                checkpoint_id=checkpoint_id,
                checkpoint_ns=selected["checkpoint_ns"],
                instruction=instruction,
            )
        except AnalysisNotFoundError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        except AnalysisPermissionDeniedError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error
        except AnalysisValidationError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        url = f"/projects/{project_id}/analyses/{fork_run.id}/log?original={run_id}&tools_changed={int(drifted)}"
    return RedirectResponse(
        f"{url}&event={event_id}",
        status_code=303,
    )


@router.get("/projects/{project_id}/usage")
async def usage(  # noqa: PLR0913 -- independent GET filters
    request: Request,
    project_id: int,
    *,
    model: str = "",
    user: str = "",
    start: str = "",
    end: str = "",
    group: str = "",
    current_user: User = Depends(get_current_activated_user),  # noqa: B008
    project_service=Depends(get_project_service),  # noqa: B008
    analysis_service: AnalysisManagementService = Depends(get_analysis_service),  # noqa: B008
):
    project = await project_service.get_project_details(project_id, current_user.id)
    if project.created_by_user_id != current_user.id:
        raise HTTPException(
            status_code=403,
            detail="Only the Quality/Security Engineer can view token usage reports.",
        )

    available_models = await analysis_service.get_available_models(project_id)
    project_users: list[str] = []
    if project.creator and project.creator.email:
        project_users.append(project.creator.email)
    for developer in project.developers:
        if developer.user and developer.user.email:
            project_users.append(developer.user.email)
    project_users = list(dict.fromkeys(project_users))

    if not model:
        return render(
            request,
            "pages/analysis_management/usage.html",
            "Token usage",
            models=available_models,
            project_users=project_users,
            model="",
            user="",
            start="",
            end="",
            group="",
            metrics=[],
            grouped={},
            **project_context(project_id, project, current_user),
        )

    report = await analysis_service.get_token_usage_report(
        project_id=project_id,
        user_id=current_user.id,
        model_name=model,
        user_email=user or None,
        start_date=start or None,
        end_date=end or None,
        group_by=group or None,
    )

    return render(
        request,
        "pages/analysis_management/usage.html",
        "Token usage",
        models=available_models,
        project_users=project_users,
        model=report["model"],
        user=report["user"],
        start=report["start"],
        end=report["end"],
        group=report["group"],
        metrics=report["metrics"],
        grouped=report["grouped"],
        **project_context(project_id, project, current_user),
    )
