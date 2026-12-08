"""HTTP routes for project-scoped deterministic rule management."""

from typing import Annotated, NoReturn

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from neurorulegen.authentication_authorization.models import User
from neurorulegen.common.db import get_db_session
from neurorulegen.project_management.repository import SQLAlchemyProjectRepository
from neurorulegen.rule_management.models import DeterministicRule, RuleState
from neurorulegen.rule_management.repository import SQLAlchemyRuleRepository
from neurorulegen.rule_management.services import (
    RuleManagementError,
    RuleManagementService,
    RuleNameConflictError,
    RuleNotFoundError,
    RulePermissionDeniedError,
    RuleProjectNotFoundError,
    RuleValidationError,
)
from neurorulegen.user_interface.rendering import pagination_context, render
from neurorulegen.web_controllers.authentication_authorization import (
    get_current_activated_user,
)
from neurorulegen.web_controllers.project_management import project_context

router = APIRouter()


def get_rule_management_service(
    db: AsyncSession = Depends(get_db_session),  # noqa: B008
) -> RuleManagementService:
    return RuleManagementService(
        rule_repository=SQLAlchemyRuleRepository(db),
        project_repository=SQLAlchemyProjectRepository(db),
    )


def _rule_view(rule: DeterministicRule) -> dict[str, int | str | None]:
    return {
        "id": rule.id,
        "name": rule.name,
        "status": rule.state.value.capitalize(),
        "code": rule.code,
        "generation_id": rule.generation.id if rule.generation else None,
    }


def _raise_http_error(error: RuleManagementError) -> NoReturn:
    if isinstance(error, RuleNameConflictError):
        raise HTTPException(status_code=409, detail=str(error)) from error
    if isinstance(error, RuleProjectNotFoundError | RuleNotFoundError):
        raise HTTPException(status_code=404, detail=str(error)) from error
    if isinstance(error, RulePermissionDeniedError):
        raise HTTPException(status_code=403, detail=str(error)) from error
    if isinstance(error, RuleValidationError):
        raise HTTPException(status_code=400, detail=str(error)) from error
    raise HTTPException(status_code=500, detail="Rule management failed.") from error


@router.get("/projects/{project_id}/rules")
async def rule_list(
    request: Request,
    project_id: int,
    status: str = "",
    current_user: User = Depends(get_current_activated_user),  # noqa: B008
    rule_service: RuleManagementService = Depends(get_rule_management_service),  # noqa: B008
):
    try:
        state = RuleState(status.lower()) if status else None
    except ValueError as error:
        raise HTTPException(status_code=400, detail="Invalid rule status filter.") from error

    try:
        total = await rule_service.count_rules(
            project_id, current_user.id, state=state
        )
        pager = pagination_context(request, total)
        project, rules = await rule_service.list_rules(
            project_id,
            current_user.id,
            state=state,
            offset=(pager["page"] - 1) * pager["page_size"],
            limit=pager["page_size"],
        )
    except RuleManagementError as error:
        _raise_http_error(error)

    return render(
        request,
        "pages/rule_management/list.html",
        "Deterministic rules",
        rules=[_rule_view(rule) for rule in rules],
        status=status,
        pager=pager,
        **project_context(project_id, project, current_user),
    )


@router.get("/projects/{project_id}/rules/new")
async def new_rule_page(
    request: Request,
    project_id: int,
    current_user: User = Depends(get_current_activated_user),  # noqa: B008
    rule_service: RuleManagementService = Depends(get_rule_management_service),  # noqa: B008
):
    try:
        project = await rule_service.get_project_for_new_rule(
            project_id, current_user.id
        )
    except RuleManagementError as error:
        _raise_http_error(error)

    return render(
        request,
        "pages/rule_management/form.html",
        "New rule",
        rule={
            "id": None,
            "name": "",
            "description": "",
            "code": "",
            "status": RuleState.DRAFT.value.capitalize(),
            "generation_id": None,
        },
        is_new_rule=True,
        **project_context(project_id, project, current_user),
    )


@router.get("/projects/{project_id}/rules/{rule_id}")
async def rule_page(
    request: Request,
    project_id: int,
    rule_id: int,
    current_user: User = Depends(get_current_activated_user),  # noqa: B008
    rule_service: RuleManagementService = Depends(get_rule_management_service),  # noqa: B008
):
    try:
        project, rule = await rule_service.get_rule(
            project_id, rule_id, current_user.id
        )
    except RuleManagementError as error:
        _raise_http_error(error)

    return render(
        request,
        "pages/rule_management/form.html",
        f"Rule #{rule_id}",
        rule=_rule_view(rule),
        is_new_rule=False,
        **project_context(project_id, project, current_user),
    )


@router.post("/projects/{project_id}/rules/new")
async def create_rule(
    project_id: int,
    name: Annotated[str, Form()],
    code: Annotated[str, Form()],
    current_user: User = Depends(get_current_activated_user),  # noqa: B008
    rule_service: RuleManagementService = Depends(get_rule_management_service),  # noqa: B008
):
    try:
        rule = await rule_service.create_rule(
            project_id, current_user.id, name=name, code=code
        )
    except RuleManagementError as error:
        _raise_http_error(error)
    return RedirectResponse(
        f"/projects/{project_id}/rules/{rule.id}", status_code=303
    )


@router.post("/projects/{project_id}/rules/{rule_id}")
async def update_rule(
    project_id: int,
    rule_id: int,
    name: Annotated[str, Form()],
    code: Annotated[str, Form()],
    current_user: User = Depends(get_current_activated_user),  # noqa: B008
    rule_service: RuleManagementService = Depends(get_rule_management_service),  # noqa: B008
):
    try:
        await rule_service.update_rule(
            project_id,
            rule_id,
            current_user.id,
            name=name,
            code=code,
        )
    except RuleManagementError as error:
        _raise_http_error(error)
    return RedirectResponse(
        f"/projects/{project_id}/rules/{rule_id}", status_code=303
    )


@router.put("/api/projects/{project_id}/rules/{rule_id}/status")
async def update_status(
    project_id: int,
    rule_id: int,
    current_user: User = Depends(get_current_activated_user),  # noqa: B008
    rule_service: RuleManagementService = Depends(get_rule_management_service),  # noqa: B008
):
    try:
        rule = await rule_service.advance_rule_state(
            project_id, rule_id, current_user.id
        )
    except RuleManagementError as error:
        _raise_http_error(error)
    return {"id": rule.id, "status": rule.state.value.capitalize()}
