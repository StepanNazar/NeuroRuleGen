"""Project pages and real database-backed project management routes."""

from typing import Annotated, Any
from urllib.parse import quote_plus

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from neurorulegen.authentication_authorization.models import User, SystemRole
from neurorulegen.authentication_authorization.repository import (
    AuthRepository,
)
from neurorulegen.authentication_authorization.services import (
    EmailService,
    GitHubOAuthService,
)
from neurorulegen.ai_configuration.repository import (
    SQLAlchemyAIConfigurationRepository,
)
from neurorulegen.analysis_management.repository import (
    SQLAlchemyAIAnalysisRepository,
    SQLAlchemyAIFindingRepository,
    SQLAlchemyPullRequestRepository,
)
from neurorulegen.analysis_management.services import AnalysisManagementService
from neurorulegen.common.config import get_settings
from neurorulegen.common.db import get_db_session
from neurorulegen.github_integration.services import GitHubClient
from neurorulegen.project_management.models import Project
from neurorulegen.project_management.repository import (
    ProjectRepository,
    SQLAlchemyProjectRepository,
)
from neurorulegen.project_management.services import (
    ProjectManagementError,
    ProjectManagementService,
    ProjectNotFoundError,
    ProjectPermissionDeniedError,
    ProjectValidationError,
)
from neurorulegen.rule_management.analysis_services import RuleAnalysisService
from neurorulegen.rule_management.generation_services import RuleGenerationService
from neurorulegen.rule_management.repository import (
    SQLAlchemyRuleAnalysisRepository,
    SQLAlchemyRuleGenerationRepository,
    SQLAlchemyRuleRepository,
)
from neurorulegen.user_interface.rendering import pagination_context, render
from neurorulegen.web_controllers.authentication_authorization import (
    get_auth_repository,
    get_current_activated_user,
    get_current_user,
    get_email_service,
    get_github_oauth_service,
)

router = APIRouter()


def get_project_repository(
    db: AsyncSession = Depends(get_db_session),  # noqa: B008
) -> ProjectRepository:
    return SQLAlchemyProjectRepository(db)


def get_github_client(
    oauth_service: GitHubOAuthService = Depends(get_github_oauth_service),  # noqa: B008
) -> GitHubClient:
    return GitHubClient(oauth_service=oauth_service)


def get_rule_analysis_service(
    db: AsyncSession = Depends(get_db_session),  # noqa: B008
    github_client: GitHubClient = Depends(get_github_client),  # noqa: B008
) -> RuleAnalysisService:
    return RuleAnalysisService(
        analysis_repository=SQLAlchemyRuleAnalysisRepository(db),
        project_repository=SQLAlchemyProjectRepository(db),
        github_client=github_client,
    )


def get_rule_generation_service(
    db: AsyncSession = Depends(get_db_session),  # noqa: B008
) -> RuleGenerationService:
    return RuleGenerationService(
        generation_repository=SQLAlchemyRuleGenerationRepository(db),
        rule_repository=SQLAlchemyRuleRepository(db),
        project_repository=SQLAlchemyProjectRepository(db),
        ai_configuration_repository=SQLAlchemyAIConfigurationRepository(db),
    )


def get_project_service(
    repository: ProjectRepository = Depends(get_project_repository),  # noqa: B008
    auth_repository: AuthRepository = Depends(get_auth_repository),  # noqa: B008
    github_client: GitHubClient = Depends(get_github_client),  # noqa: B008
    email_service: EmailService = Depends(get_email_service),  # noqa: B008
) -> ProjectManagementService:
    settings = get_settings()
    return ProjectManagementService(
        repository=repository,
        auth_repository=auth_repository,
        github_client=github_client,
        email_service=email_service,
        base_url=settings.base_url,
    )

def get_pull_request_repository(
    db: AsyncSession = Depends(get_db_session),  # noqa: B008
) -> SQLAlchemyPullRequestRepository:
    return SQLAlchemyPullRequestRepository(db)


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


def project_context(
    project_id: int,
    project: Project | dict[str, Any] | None = None,
    current_user: User | None = None,
) -> dict[str, Any]:
    """
    Generate a context dictionary for project-related templates.
    The project can be a Project instance, a dictionary, or None."""
    if isinstance(project, Project):
        is_engineer = (
            current_user is not None and project.created_by_user_id == current_user.id
        )
        project_dict = {
            "id": project.id,
            "name": project.name,
            "repository": project.github_repo_url
            or f"https://github.com/repository/{project.github_repository_id}",
            "github_repository_id": project.github_repository_id,
            "engineer": is_engineer,
        }
    elif isinstance(project, dict):
        project_dict = project
        is_engineer = project.get("engineer", False)
    else:
        project_dict = {
            "id": project_id,
            "name": f"Project #{project_id}",
            "repository": "https://github.com/repository",
            "engineer": False,
        }
        is_engineer = False

    return {
        "project": project_dict,
        "is_admin": current_user.system_role == SystemRole.ADMINISTRATOR if current_user else False,
        "is_activated": current_user.activated_at is not None if current_user else True,
        "is_quality_security_engineer": is_engineer,
        "can_leave_project": not is_engineer,
    }


class RenameProjectRequest(BaseModel):
    name: str


@router.get("/projects")
async def project_home(
    request: Request,
    current_user: User = Depends(get_current_activated_user),  # noqa: B008
    project_service: ProjectManagementService = Depends(get_project_service),  # noqa: B008
):
    db_projects = await project_service.get_projects_for_user(current_user.id)
    project_views = [
        {
            "id": p.id,
            "name": p.name,
            "repository": p.github_repo_url
            or f"https://github.com/repository/{p.github_repository_id}",
            "engineer": p.created_by_user_id == current_user.id,
        }
        for p in db_projects
    ]

    return render(
        request,
        "pages/project_management/projects.html",
        "Home: my projects",
        projects=project_views,
        is_admin=current_user.system_role == SystemRole.ADMINISTRATOR if current_user else False,
        is_quality_security_engineer=False,
        is_activated=True,
        notification=request.query_params.get("notice", ""),
        notification_type=request.query_params.get("notice_type", "info"),
    )


@router.get("/projects/new")
def create_page(
    request: Request,
    current_user: User = Depends(get_current_activated_user),  # noqa: B008
):
    return render(
        request,
        "pages/project_management/create.html",
        "Create project",
        is_admin=current_user.system_role == SystemRole.ADMINISTRATOR if current_user else False,
        is_quality_security_engineer=False,
        is_activated=True,
        notification=request.query_params.get("notice", ""),
        notification_type=request.query_params.get("notice_type", "info"),
    )


@router.post("/projects/new")
async def create_project(
    name: Annotated[str, Form()],
    repository: Annotated[str, Form()],
    current_user: User = Depends(get_current_activated_user),  # noqa: B008
    project_service: ProjectManagementService = Depends(get_project_service),  # noqa: B008
):
    try:
        project = await project_service.create_project(
            name=name,
            repo_str=repository,
            creator_user_id=current_user.id,
        )
        return RedirectResponse(f"/projects/{project.id}", status_code=303)
    except ProjectValidationError as e:
        err_msg = quote_plus(str(e))
        return RedirectResponse(
            f"/projects/new?notice={err_msg}&notice_type=danger",
            status_code=303,
        )


@router.get("/projects/{project_id}")
async def overview(
    request: Request,
    project_id: int,
    current_user: User = Depends(get_current_activated_user),  # noqa: B008
    project_service: ProjectManagementService = Depends(get_project_service),  # noqa: B008
    analysis_service: AnalysisManagementService = Depends(get_analysis_service),  # noqa: B008
    rule_analysis_service: RuleAnalysisService = Depends(get_rule_analysis_service),  # noqa: B008
    generation_service: RuleGenerationService = Depends(
        get_rule_generation_service
    ),  # noqa: B008
    pr_repo: SQLAlchemyPullRequestRepository = Depends(get_pull_request_repository),  # noqa: B008
):
    try:
        project = await project_service.get_project_details(project_id, current_user.id)
    except (ProjectNotFoundError, ProjectPermissionDeniedError) as e:
        err_msg = quote_plus(str(e))
        return RedirectResponse(
            f"/projects?notice={err_msg}&notice_type=danger", status_code=303
        )

    ai_count = await analysis_service.count_project_analyses(
        project_id,
        current_user.id,
    )
    ai_page = pagination_context(request, ai_count, "ai_page", page_size=3)
    ai_analyses = await analysis_service.list_project_analyses(
        project_id,
        current_user.id,
        offset=(ai_page["page"] - 1) * ai_page["page_size"],
        limit=ai_page["page_size"],
    )
    ai_rows = [
        {
            "id": analysis.id,
            "title": f"PR #{(await pr_repo.get_by_id(analysis.pull_request_id)).github_pr_number}",
            "status": analysis.status.value.capitalize(),
        }
        for analysis in ai_analyses
    ]
    rule_count = await rule_analysis_service.count_scans(project_id, current_user.id)
    rule_page = pagination_context(request, rule_count, "rule_page", page_size=3)
    rule_analyses = await rule_analysis_service.list_scans(
        project_id,
        current_user.id,
        offset=(rule_page["page"] - 1) * rule_page["page_size"],
        limit=rule_page["page_size"],
    )
    rule_rows = [
        {
            "id": analysis.id,
            "title": f"Commit {analysis.repository_commit_hash[:10]}",
            "status": analysis.status.value.capitalize(),
        }
        for analysis in rule_analyses
    ]

    generation_count = await generation_service.count_project_generations(
        project_id, current_user.id
    )
    generation_page = pagination_context(
        request, generation_count, "generation_page", page_size=3
    )
    generations = await generation_service.list_project_generations(
        project_id,
        current_user.id,
        offset=(generation_page["page"] - 1) * generation_page["page_size"],
        limit=generation_page["page_size"],
    )
    generation_rows = [
        {
            "id": generation.id,
            "title": f"Generation #{generation.id} · {generation.rule_name}",
            "status": generation.status.value.capitalize(),
        }
        for generation in generations
    ]

    rows_by_kind = {
        "ai": ai_rows,
        "rule": rule_rows,
        "generation": generation_rows,
    }
    pagers = {
        "ai": ai_page,
        "rule": rule_page,
        "generation": generation_page,
    }
    lists = []
    for kind, rows in rows_by_kind.items():
        if kind in pagers:
            pager = pagers[kind]
            page_rows = rows
        else:
            pager = pagination_context(request, len(rows), f"{kind}_page", page_size=3)
            page_rows = rows[
                (pager["page"] - 1) * pager["page_size"] : pager["page"]
                * pager["page_size"]
            ]
        lists.append(
            {
                "kind": kind,
                "title": {
                    "ai": "Recent AI PR analyses",
                    "rule": "Recent rule-based analyses",
                    "generation": "Recent rule generations",
                }[kind],
                "rows": page_rows,
                "pager": pager,
            }
        )

    ctx = project_context(project_id, project=project, current_user=current_user)
    return render(
        request,
        "pages/project_management/overview.html",
        "Project overview",
        lists=lists,
        run_status_pagination={
            "ai_offset": (ai_page["page"] - 1) * ai_page["page_size"],
            "ai_limit": ai_page["page_size"],
            "rule_offset": (rule_page["page"] - 1) * rule_page["page_size"],
            "rule_limit": rule_page["page_size"],
            "generation_offset": (
                generation_page["page"] - 1
            )
            * generation_page["page_size"],
            "generation_limit": generation_page["page_size"],
        },
        notification=request.query_params.get("notice", ""),
        notification_type=request.query_params.get("notice_type", "info"),
        **ctx,
    )


@router.get("/projects/{project_id}/settings")
async def settings(
    request: Request,
    project_id: int,
    current_user: User = Depends(get_current_activated_user),  # noqa: B008
    project_service: ProjectManagementService = Depends(get_project_service),  # noqa: B008
):
    try:
        project, dev_list = await project_service.get_developers_and_invitations(
            project_id, current_user.id
        )
    except (ProjectNotFoundError, ProjectPermissionDeniedError) as e:
        err_msg = quote_plus(str(e))
        return RedirectResponse(
            f"/projects?notice={err_msg}&notice_type=danger", status_code=303
        )

    ctx = project_context(project_id, project=project, current_user=current_user)
    return render(
        request,
        "pages/project_management/settings.html",
        "Project settings",
        developers=dev_list,
        notification=request.query_params.get("notice", ""),
        notification_type=request.query_params.get("notice_type", "info"),
        **ctx,
    )


@router.put("/api/projects/{project_id}")
async def rename(
    project_id: int,
    body: RenameProjectRequest,
    current_user: User = Depends(get_current_activated_user),  # noqa: B008
    project_service: ProjectManagementService = Depends(get_project_service),  # noqa: B008
):
    try:
        project = await project_service.rename_project(
            project_id=project_id,
            new_name=body.name,
            user_id=current_user.id,
        )
        ctx = project_context(project_id, project=project, current_user=current_user)
        return ctx["project"]
    except ProjectManagementError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@router.post("/projects/{project_id}/developers")
async def invite(
    project_id: int,
    email: Annotated[str, Form()],
    current_user: User = Depends(get_current_activated_user),  # noqa: B008
    project_service: ProjectManagementService = Depends(get_project_service),  # noqa: B008
):
    try:
        result = await project_service.add_or_invite_developer(
            project_id=project_id,
            email=email,
            requesting_user_id=current_user.id,
        )
        if result["status"] == "added":
            notice = quote_plus(f"Developer {email} added to project.")
        else:
            notice = quote_plus(f"Invitation sent to {email}.")
        return RedirectResponse(
            f"/projects/{project_id}/settings?notice={notice}&notice_type=success",
            status_code=303,
        )
    except ProjectManagementError as e:
        notice = quote_plus(str(e))
        return RedirectResponse(
            f"/projects/{project_id}/settings?notice={notice}&notice_type=danger",
            status_code=303,
        )


@router.delete("/api/projects/{project_id}/developers/{developer_id}")
async def remove_developer(
    project_id: int,
    developer_id: int,
    current_user: User = Depends(get_current_activated_user),  # noqa: B008
    project_service: ProjectManagementService = Depends(get_project_service),  # noqa: B008
):
    try:
        await project_service.remove_developer(
            project_id=project_id,
            developer_user_id=developer_id,
            requesting_user_id=current_user.id,
        )
        return {"removed": developer_id}
    except ProjectManagementError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@router.delete("/api/projects/{project_id}/invitations")
async def remove_invitation(
    project_id: int,
    email: str,
    current_user: User = Depends(get_current_activated_user),  # noqa: B008
    project_service: ProjectManagementService = Depends(get_project_service),  # noqa: B008
):
    try:
        await project_service.remove_invitation(
            project_id=project_id,
            email=email,
            requesting_user_id=current_user.id,
        )
        return {"removed": email}
    except ProjectManagementError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@router.delete("/api/projects/{project_id}/membership")
async def leave(
    project_id: int,
    current_user: User = Depends(get_current_activated_user),  # noqa: B008
    project_service: ProjectManagementService = Depends(get_project_service),  # noqa: B008
):
    try:
        await project_service.leave_project(project_id, current_user.id)
        return {"redirect": "/projects"}
    except ProjectManagementError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@router.get("/api/projects/{project_id}/runs")
async def statuses(
    project_id: int,
    ai_offset: int = Query(default=0, ge=0),
    ai_limit: int = Query(default=3, ge=1, le=100),
    rule_offset: int = Query(default=0, ge=0),
    rule_limit: int = Query(default=3, ge=1, le=100),
    generation_offset: int = Query(default=0, ge=0),
    generation_limit: int = Query(default=3, ge=1, le=100),
    current_user: User = Depends(get_current_activated_user),  # noqa: B008
    analysis_service: AnalysisManagementService = Depends(get_analysis_service),  # noqa: B008
    rule_analysis_service: RuleAnalysisService = Depends(get_rule_analysis_service),  # noqa: B008
    generation_service: RuleGenerationService = Depends(
        get_rule_generation_service
    ),  # noqa: B008
    pr_repo: SQLAlchemyPullRequestRepository = Depends(get_pull_request_repository),  # noqa: B008
):
    ai_analyses = await analysis_service.list_project_analyses(
        project_id,
        current_user.id,
        offset=ai_offset,
        limit=ai_limit,
    )
    return {
        "ai": [
            {
                "id": analysis.id,
                "title": f"PR #{(await pr_repo.get_by_id(analysis.pull_request_id)).github_pr_number}",
                "status": analysis.status.value.capitalize(),
            }
            for analysis in ai_analyses
        ],
        "rule": [
            {
                "id": analysis.id,
                "title": f"Commit {analysis.repository_commit_hash[:10]}",
                "status": analysis.status.value.capitalize(),
            }
            for analysis in await rule_analysis_service.list_scans(
                project_id,
                current_user.id,
                offset=rule_offset,
                limit=rule_limit,
            )
        ],
        "generation": [
            {
                "id": generation.id,
                "title": f"Generation #{generation.id} · {generation.rule_name}",
                "status": generation.status.value.capitalize(),
            }
            for generation in await generation_service.list_project_generations(
                project_id,
                current_user.id,
                offset=generation_offset,
                limit=generation_limit,
            )
        ],
    }
