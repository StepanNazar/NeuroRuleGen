from datetime import datetime, timezone

from neurorulegen.authentication_authorization.models import User

DEVELOPER_ID = 102
OWNER_ID = 101
PROJECT_ID = 201
REPOSITORY_URL = "https://github.com/example/repository"
TARGET_ID = 103


def test_projects_page_shows_github_repository_link(project_client):
    client, _, _, _ = project_client

    response = client.get("/projects")

    assert response.status_code == 200
    assert f'href="{REPOSITORY_URL}"' in response.text
    assert "GitHub repository" in response.text


def test_project_pages_show_github_repository_link(project_client):
    client, _, _, _ = project_client

    overview = client.get(f"/projects/{PROJECT_ID}")
    settings = client.get(f"/projects/{PROJECT_ID}/settings")

    assert overview.status_code == 200
    assert settings.status_code == 200
    assert f'href="{REPOSITORY_URL}"' in overview.text
    assert f'href="{REPOSITORY_URL}"' in settings.text


def test_owner_adds_existing_developer_and_membership_is_persisted(project_client):
    client, _, authenticated_user, _ = project_client
    authenticated_user["user"] = User(
        id=OWNER_ID,
        email="owner@example.com",
        password_hash="test-hash",
        activated_at=datetime.now(timezone.utc),
    )
    headers = {"sec-fetch-site": "same-origin"}

    response = client.post(
        f"/projects/{PROJECT_ID}/developers",
        data={"email": "target@example.com"},
        headers=headers,
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "notice_type=success" in response.headers["location"]

    removal = client.delete(
        f"/api/projects/{PROJECT_ID}/developers/{TARGET_ID}",
        headers=headers,
    )
    assert removal.status_code == 200
    assert removal.json() == {"removed": TARGET_ID}


def test_owner_invites_unknown_email_and_invitation_is_persisted(project_client):
    client, email_service, authenticated_user, _ = project_client
    authenticated_user["user"] = User(
        id=OWNER_ID,
        email="owner@example.com",
        password_hash="test-hash",
        activated_at=datetime.now(timezone.utc),
    )
    headers = {"sec-fetch-site": "same-origin"}
    invited_email = "new-developer@example.com"

    response = client.post(
        f"/projects/{PROJECT_ID}/developers",
        data={"email": invited_email},
        headers=headers,
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "notice_type=success" in response.headers["location"]
    assert len(email_service.sent) == 1
    assert email_service.sent[0]["to_email"] == invited_email

    removal = client.delete(
        f"/api/projects/{PROJECT_ID}/invitations",
        params={"email": invited_email},
        headers=headers,
    )
    assert removal.status_code == 200
    assert removal.json() == {"removed": invited_email}


def test_developer_cannot_add_another_project_member(project_client):
    client, _, authenticated_user, _ = project_client
    authenticated_user["user"] = User(
        id=DEVELOPER_ID,
        email="developer@example.com",
        password_hash="test-hash",
        activated_at=datetime.now(timezone.utc),
    )
    headers = {"sec-fetch-site": "same-origin"}

    response = client.post(
        f"/projects/{PROJECT_ID}/developers",
        data={"email": "target@example.com"},
        headers=headers,
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "notice_type=danger" in response.headers["location"]
