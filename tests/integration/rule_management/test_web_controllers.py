from datetime import datetime, timezone

from neurorulegen.ai_configuration.models import (
    AIModel,
    AIProvider,
    ProjectProviderCredential,
)
from neurorulegen.common.enums import RunStatus
from neurorulegen.rule_management.models import RepositoryRuleAnalysis
from neurorulegen.rule_management.repository import SQLAlchemyRuleGenerationRepository

PROJECT_ID = 401
OWNER_ID = 301
DEVELOPER_ID = 302
OUTSIDER_ID = 303


def _same_origin_headers():
    return {"sec-fetch-site": "same-origin"}


def test_project_runs_use_limit_offset_for_rule_list(rule_client, database):
    client, _, _ = rule_client
    _, session_factory = database
    base_time = datetime.now(timezone.utc)
    commit_hashes = [f"{number:010x}{'0' * 30}" for number in range(1, 6)]

    async def seed_scans():
        async with session_factory() as session:
            session.add_all(
                [
                    RepositoryRuleAnalysis(
                        project_id=PROJECT_ID,
                        started_by_user_id=OWNER_ID,
                        repository_commit_hash=commit_hash,
                        status=RunStatus.PENDING,
                        created_at=base_time,
                    )
                    for commit_hash in commit_hashes
                ]
            )
            await session.commit()

    client.portal.call(seed_scans)

    overview = client.get(
        f"/projects/{PROJECT_ID}",
        params={"rule_page": 2, "rule_page_size": 2},
    )
    assert overview.status_code == 200
    assert "Page 2 of 3" in overview.text
    assert f"Commit {commit_hashes[2][:10]}" in overview.text
    assert f"Commit {commit_hashes[1][:10]}" in overview.text
    assert f"Commit {commit_hashes[3][:10]}" not in overview.text
    assert 'data-rule-offset="2"' in overview.text
    assert 'data-rule-limit="2"' in overview.text

    refreshed_statuses = client.get(
        f"/api/projects/{PROJECT_ID}/runs",
        params={"rule_offset": 1, "rule_limit": 2},
    )
    assert refreshed_statuses.status_code == 200
    assert [run["title"] for run in refreshed_statuses.json()["rule"]] == [
        f"Commit {commit_hashes[3][:10]}",
        f"Commit {commit_hashes[2][:10]}",
    ]


def test_developer_creates_draft_visible_to_project_members(rule_client):
    client, authenticated_user, users = rule_client
    authenticated_user["user"] = users[DEVELOPER_ID]

    response = client.post(
        f"/projects/{PROJECT_ID}/rules/new",
        data={
            "name": "  Avoid shell injection  ",
            "description": "Description is not persisted",
            "code": "def analyze(tree):\n    return []\n",
        },
        headers=_same_origin_headers(),
        follow_redirects=False,
    )

    assert response.status_code == 303
    rule_id = response.headers["location"].rsplit("/", maxsplit=1)[1]
    saved_rule = client.get(f"/projects/{PROJECT_ID}/rules/{rule_id}")
    assert saved_rule.status_code == 200
    assert "Avoid shell injection" in saved_rule.text
    assert "Draft" in saved_rule.text

    authenticated_user["user"] = users[OWNER_ID]
    filtered_list = client.get(
        f"/projects/{PROJECT_ID}/rules", params={"status": "Draft"}
    )
    assert filtered_list.status_code == 200
    assert "Avoid shell injection" in filtered_list.text


def test_only_quality_security_engineer_can_edit_or_change_state(rule_client):
    client, authenticated_user, users = rule_client
    authenticated_user["user"] = users[DEVELOPER_ID]
    created = client.post(
        f"/projects/{PROJECT_ID}/rules/new",
        data={"name": "Original rule", "code": "return []"},
        headers=_same_origin_headers(),
        follow_redirects=False,
    )
    rule_id = int(created.headers["location"].rsplit("/", maxsplit=1)[1])

    edit_response = client.post(
        f"/projects/{PROJECT_ID}/rules/{rule_id}",
        data={"name": "Changed rule", "code": "return [1]"},
        headers=_same_origin_headers(),
    )
    state_response = client.put(
        f"/api/projects/{PROJECT_ID}/rules/{rule_id}/status",
        headers=_same_origin_headers(),
    )
    assert edit_response.status_code == 403
    assert state_response.status_code == 403

    authenticated_user["user"] = users[OWNER_ID]
    saved_rule = client.get(f"/projects/{PROJECT_ID}/rules/{rule_id}")
    assert "Original rule" in saved_rule.text
    assert "Changed rule" not in saved_rule.text


def test_quality_security_engineer_advances_and_toggles_rule_state(rule_client):
    client, authenticated_user, users = rule_client
    authenticated_user["user"] = users[DEVELOPER_ID]
    created = client.post(
        f"/projects/{PROJECT_ID}/rules/new",
        data={"name": "Stateful rule", "code": "return []"},
        headers=_same_origin_headers(),
        follow_redirects=False,
    )
    rule_id = int(created.headers["location"].rsplit("/", maxsplit=1)[1])

    authenticated_user["user"] = users[OWNER_ID]
    statuses = []
    for expected in ("Disabled", "Enabled", "Disabled"):
        response = client.put(
            f"/api/projects/{PROJECT_ID}/rules/{rule_id}/status",
            headers=_same_origin_headers(),
        )
        assert response.status_code == 200
        statuses.append(response.json()["status"])
        assert response.json()["status"] == expected

    assert statuses == ["Disabled", "Enabled", "Disabled"]


def test_quality_security_engineer_edits_existing_rule(rule_client):
    client, authenticated_user, users = rule_client
    authenticated_user["user"] = users[DEVELOPER_ID]
    created = client.post(
        f"/projects/{PROJECT_ID}/rules/new",
        data={"name": "Before edit", "code": "return []"},
        headers=_same_origin_headers(),
        follow_redirects=False,
    )
    rule_id = int(created.headers["location"].rsplit("/", maxsplit=1)[1])

    authenticated_user["user"] = users[OWNER_ID]
    response = client.post(
        f"/projects/{PROJECT_ID}/rules/{rule_id}",
        data={"name": "After edit", "code": "return ['finding']"},
        headers=_same_origin_headers(),
        follow_redirects=False,
    )
    assert response.status_code == 303

    saved_rule = client.get(f"/projects/{PROJECT_ID}/rules/{rule_id}")
    assert saved_rule.status_code == 200
    assert "After edit" in saved_rule.text
    assert "Before edit" not in saved_rule.text


def test_rule_names_are_unique_within_a_project(rule_client):
    client, authenticated_user, users = rule_client
    authenticated_user["user"] = users[DEVELOPER_ID]
    form = {"name": "Unique rule", "code": "return []"}
    first = client.post(
        f"/projects/{PROJECT_ID}/rules/new",
        data=form,
        headers=_same_origin_headers(),
        follow_redirects=False,
    )
    duplicate = client.post(
        f"/projects/{PROJECT_ID}/rules/new",
        data=form,
        headers=_same_origin_headers(),
        follow_redirects=False,
    )

    assert first.status_code == 303
    assert duplicate.status_code == 409


def test_rule_creation_rejects_empty_name_or_code(rule_client):
    client, authenticated_user, users = rule_client
    authenticated_user["user"] = users[DEVELOPER_ID]

    empty_name = client.post(
        f"/projects/{PROJECT_ID}/rules/new",
        data={"name": "  ", "code": "return []"},
        headers=_same_origin_headers(),
    )
    empty_code = client.post(
        f"/projects/{PROJECT_ID}/rules/new",
        data={"name": "Named rule", "code": " \n "},
        headers=_same_origin_headers(),
    )

    assert empty_name.status_code == 400
    assert empty_code.status_code == 400


def test_non_member_cannot_list_project_rules(rule_client):
    client, authenticated_user, users = rule_client
    authenticated_user["user"] = users[OUTSIDER_ID]

    response = client.get(f"/projects/{PROJECT_ID}/rules")

    assert response.status_code == 403


def test_generation_form_collects_rule_name_description_mode_and_iteration_count(
    rule_client,
):
    client, _, _ = rule_client

    response = client.get(f"/projects/{PROJECT_ID}/generations/new")

    assert response.status_code == 200
    assert 'name="rule_name"' in response.text
    assert 'name="description"' in response.text
    assert 'value="simple"' in response.text
    assert 'value="iterative"' in response.text
    assert 'value="multi_agent"' in response.text
    assert 'name="iteration_count"' in response.text
    assert 'max="20"' in response.text


def test_generation_form_submission_creates_requested_run(rule_client):
    client, _, _ = rule_client
    submitted = {}

    class FakeGenerationService:
        async def request_generation(self, **kwargs):
            submitted.update(kwargs)
            return type("Generation", (), {"id": 812})()

    from neurorulegen.web_controllers import analysis_management

    client.app.dependency_overrides[
        analysis_management.get_rule_generation_service
    ] = lambda: FakeGenerationService()

    response = client.post(
        f"/projects/{PROJECT_ID}/generations/new",
        data={
            "rule_name": "Detect unsafe shell",
            "description": "Flag shell command construction from user input.",
            "model_id": "11",
            "mode": "iterative",
            "iteration_count": "20",
        },
        headers=_same_origin_headers(),
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == f"/projects/{PROJECT_ID}/generations/812/log"
    assert submitted == {
        "project_id": PROJECT_ID,
        "user_id": OWNER_ID,
        "rule_name": "Detect unsafe shell",
        "description": "Flag shell command construction from user input.",
        "model_id": 11,
        "mode": "iterative",
        "iteration_count": 20,
    }


def test_generation_request_is_persisted_and_claimable(rule_client, database):
    client, _, _ = rule_client
    _, session_factory = database

    async def seed_model():
        async with session_factory() as session:
            provider = AIProvider(name="google_gemini")
            session.add(provider)
            await session.flush()
            model = AIModel(
                provider_id=provider.id,
                model_identifier="generation-test-model",
            )
            session.add(model)
            await session.flush()
            session.add(
                ProjectProviderCredential(
                    project_id=PROJECT_ID,
                    provider_id=provider.id,
                    api_key_encrypted=b"test-api-key",
                )
            )
            await session.commit()
            return model.id

    model_id = client.portal.call(seed_model)
    response = client.post(
        f"/projects/{PROJECT_ID}/generations/new",
        data={
            "rule_name": "Detect unsafe shell",
            "description": "Find shell commands that include untrusted input.",
            "model_id": str(model_id),
            "mode": "iterative",
            "iteration_count": "20",
        },
        headers=_same_origin_headers(),
        follow_redirects=False,
    )

    assert response.status_code == 303
    generation_id = int(response.headers["location"].split("/")[-2])

    async def claim_generation():
        async with session_factory() as session:
            return await SQLAlchemyRuleGenerationRepository(
                session
            ).claim_next_pending()

    generation = client.portal.call(claim_generation)
    assert generation.id == generation_id
    assert generation.rule_name == "Detect unsafe shell"
    assert generation.initial_instruction == "Find shell commands that include untrusted input."
    assert generation.iteration_count == 20
    assert generation.status == RunStatus.RUNNING

    log = client.get(response.headers["location"])
    assert log.status_code == 200
    assert "Rule generation" in log.text
    assert "Detect unsafe shell" in log.text
    assert "Running" in log.text
    assert "generation-test-model" in log.text
