from neurorulegen.authentication_authorization.models import User
from neurorulegen.project_management.models import (
    DeveloperInvitation,
    Project,
    ProjectDeveloper,
)
from neurorulegen.project_management.repository import SQLAlchemyProjectRepository


async def seed_users_and_project(session_factory):
    async with session_factory() as session:
        session.add_all(
            [
                User(
                    id=101,
                    email="owner@example.com",
                    password_hash="owner-hash",
                ),
                User(
                    id=102,
                    email="developer@example.com",
                    password_hash="developer-hash",
                ),
                Project(
                    id=201,
                    name="Repository test project",
                    github_repository_id=9876,
                    github_repo_url="https://github.com/acme/repo",
                    created_by_user_id=101,
                ),
            ]
        )
        await session.commit()


def test_repository_returns_projects_for_creator_and_developer(client, db, database):
    _, session_factory = database

    async def query_projects():
        await seed_users_and_project(session_factory)
        async with session_factory() as session:
            session.add(ProjectDeveloper(project_id=201, user_id=102))
            await session.commit()
            repository = SQLAlchemyProjectRepository(session)

            owner_projects = await repository.get_projects_for_user(101)
            developer_projects = await repository.get_projects_for_user(102)
            unrelated_projects = await repository.get_projects_for_user(103)

            assert [project.id for project in owner_projects] == [201]
            assert [project.id for project in developer_projects] == [201]
            assert unrelated_projects == []

    client.portal.call(query_projects)


def test_repository_adds_and_removes_project_developers(client, db, database):
    _, session_factory = database

    async def add_and_remove_membership():
        await seed_users_and_project(session_factory)
        async with session_factory() as session:
            repository = SQLAlchemyProjectRepository(session)

            first = await repository.add_project_developer(201, 102)
            repeated = await repository.add_project_developer(201, 102)
            await repository.commit()
            members = await repository.get_project_developers(201)

            assert first.project_id == repeated.project_id == 201
            assert len(members) == 1
            assert members[0].user.email == "developer@example.com"

            assert await repository.remove_project_developer(201, 102) is True
            assert await repository.remove_project_developer(201, 102) is False
            await repository.commit()
            assert await repository.get_project_developers(201) == []

    client.portal.call(add_and_remove_membership)


def test_repository_normalizes_and_removes_invitations(client, db, database):
    _, session_factory = database

    async def add_and_remove_invitation():
        await seed_users_and_project(session_factory)
        async with session_factory() as session:
            repository = SQLAlchemyProjectRepository(session)

            first = await repository.add_developer_invitation(
                201,
                "New-Developer@Example.com",
            )
            repeated = await repository.add_developer_invitation(
                201,
                "new-developer@example.com",
            )
            await repository.commit()
            invitations = await repository.get_project_invitations(201)
            by_email = await repository.get_invitations_by_email(
                "NEW-DEVELOPER@example.com"
            )

            assert first.email == "new-developer@example.com"
            assert repeated.email == first.email
            assert len(invitations) == 1
            assert len(by_email) == 1

            assert (
                await repository.remove_developer_invitation(
                    201,
                    "NEW-DEVELOPER@example.com",
                )
                is True
            )
            assert await repository.get_project_invitations(201) == []

    client.portal.call(add_and_remove_invitation)


def test_repository_fetches_project_with_related_entities(client, db, database):
    _, session_factory = database

    async def retrieve_project():
        await seed_users_and_project(session_factory)
        async with session_factory() as session:
            session.add(
                DeveloperInvitation(
                    project_id=201,
                    email="invited@example.com",
                )
            )
            session.add(ProjectDeveloper(project_id=201, user_id=102))
            await session.commit()

            repository = SQLAlchemyProjectRepository(session)
            project = await repository.get_project_by_id(201)

            assert project.creator.email == "owner@example.com"
            assert project.developers[0].user.email == "developer@example.com"
            assert project.invitations[0].email == "invited@example.com"
            assert await repository.is_user_project_member(201, 101) is True
            assert await repository.is_user_project_member(201, 102) is True
            assert await repository.is_user_project_member(201, 103) is False

    client.portal.call(retrieve_project)
