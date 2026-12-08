from datetime import datetime, timezone

import pytest

from neurorulegen.authentication_authorization.models import User
from neurorulegen.project_management.models import Project, ProjectDeveloper
from neurorulegen.web_controllers import authentication_authorization

OWNER_ID = 301
DEVELOPER_ID = 302
OUTSIDER_ID = 303
PROJECT_ID = 401


@pytest.fixture
def rule_client(app, client, db, database):
    now = datetime.now(timezone.utc)
    users = {
        OWNER_ID: User(
            id=OWNER_ID,
            email="rule-owner@example.com",
            password_hash="test-hash",
            activated_at=now,
        ),
        DEVELOPER_ID: User(
            id=DEVELOPER_ID,
            email="rule-developer@example.com",
            password_hash="test-hash",
            activated_at=now,
        ),
        OUTSIDER_ID: User(
            id=OUTSIDER_ID,
            email="rule-outsider@example.com",
            password_hash="test-hash",
            activated_at=now,
        ),
    }
    _, session_factory = database

    async def seed_database():
        async with session_factory() as session:
            session.add_all(
                [
                    *users.values(),
                    Project(
                        id=PROJECT_ID,
                        name="Rule integration project",
                        github_repository_id=987655,
                        github_repo_url="https://github.com/example/rules",
                        created_by_user_id=OWNER_ID,
                    ),
                    ProjectDeveloper(
                        project_id=PROJECT_ID,
                        user_id=DEVELOPER_ID,
                    ),
                ]
            )
            await session.commit()

    client.portal.call(seed_database)
    authenticated_user = {"user": users[OWNER_ID]}
    app.dependency_overrides[
        authentication_authorization.get_current_activated_user
    ] = lambda: authenticated_user["user"]
    yield client, authenticated_user, users
