from datetime import datetime, timezone

import pytest

from neurorulegen.authentication_authorization.models import User
from neurorulegen.project_management.models import Project, ProjectDeveloper
from neurorulegen.web_controllers import authentication_authorization

OWNER_ID = 101
DEVELOPER_ID = 102
TARGET_ID = 103
PROJECT_ID = 201
REPOSITORY_URL = "https://github.com/example/repository"


class RecordingEmailService:
    def __init__(self) -> None:
        self.sent: list[dict[str, str]] = []

    async def send_email(
        self,
        to_name: str,
        to_email: str,
        subject: str,
        body: str,
    ) -> None:
        self.sent.append(
            {
                "to_name": to_name,
                "to_email": to_email,
                "subject": subject,
                "body": body,
            }
        )


@pytest.fixture
def project_client(app, client, db, database):
    now = datetime.now(timezone.utc)
    users = {
        OWNER_ID: User(
            id=OWNER_ID,
            email="owner@example.com",
            password_hash="test-hash",
            activated_at=now,
        ),
        DEVELOPER_ID: User(
            id=DEVELOPER_ID,
            email="developer@example.com",
            password_hash="test-hash",
            activated_at=now,
        ),
        TARGET_ID: User(
            id=TARGET_ID,
            email="target@example.com",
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
                        name="Integration test project",
                        github_repository_id=987654,
                        github_repo_url=REPOSITORY_URL,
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
    email_service = RecordingEmailService()
    authenticated_user = {"user": users[OWNER_ID]}
    app.dependency_overrides[
        authentication_authorization.get_current_activated_user
    ] = lambda: authenticated_user["user"]
    app.dependency_overrides[authentication_authorization.get_email_service] = (
        lambda: email_service
    )

    yield client, email_service, authenticated_user, users
