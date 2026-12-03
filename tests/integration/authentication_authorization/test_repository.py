from neurorulegen.authentication_authorization.models import User
from neurorulegen.authentication_authorization.repository import (
    SQLAlchemyAuthRepository,
)


def test_created_user_can_be_retrieved_by_email_id_and_github_id(
    client, db, database
):
    _, session_factory = database

    async def create_and_retrieve():
        async with session_factory() as session:
            repository = SQLAlchemyAuthRepository(session)
            created = await repository.create_user(
                email="repository@example.com",
                password_hash="hashed-password",
                github_user_id=7001,
            )
            await repository.commit()
            user_id = created.id

        async with session_factory() as session:
            repository = SQLAlchemyAuthRepository(session)
            by_email = await repository.get_user_by_email("repository@example.com")
            by_id = await repository.get_user_by_id(user_id)
            by_github_id = await repository.get_user_by_github_id(7001)

            assert by_email.id == user_id
            assert by_id.email == "repository@example.com"
            assert by_github_id.id == user_id

    client.portal.call(create_and_retrieve)


def test_user_lookups_return_none_for_unknown_identifiers(client, db, database):
    _, session_factory = database

    async def lookup_missing_user():
        async with session_factory() as session:
            repository = SQLAlchemyAuthRepository(session)

            assert await repository.get_user_by_email("missing@example.com") is None
            assert await repository.get_user_by_id(999) is None
            assert await repository.get_user_by_github_id(999) is None

    client.portal.call(lookup_missing_user)


def test_user_updates_are_persisted(client, db, database):
    _, session_factory = database

    async def update_and_reload():
        async with session_factory() as session:
            user = User(
                id=1,
                email="update@example.com",
                password_hash="old-hash",
            )
            session.add(user)
            await session.commit()
            repository = SQLAlchemyAuthRepository(session)
            repository.activate_user(user)
            repository.update_user_display_name(user, "Updated name")
            repository.update_user_password(user, "new-hash")
            await repository.commit()

        async with session_factory() as session:
            user = await session.get(User, 1)

            assert user.activated_at is not None
            assert user.display_name == "Updated name"
            assert user.password_hash == "new-hash"

    client.portal.call(update_and_reload)


def test_failed_attempts_are_linked_to_known_users(client, db, database):
    _, session_factory = database

    async def record_attempt():
        async with session_factory() as session:
            user = User(
                id=2,
                email="known@example.com",
                password_hash="hashed-password",
            )
            session.add(user)
            await session.commit()
            repository = SQLAlchemyAuthRepository(session)
            await repository.log_failed_login_attempt(
                "known@example.com",
                "192.0.2.11",
                "repository-test",
            )
            await repository.commit()

        async with session_factory() as session:
            repository = SQLAlchemyAuthRepository(session)
            attempts = await repository.get_failed_login_attempts_for_email(
                "known@example.com"
            )

            assert len(attempts) == 1
            assert attempts[0].user_id == 2
            assert attempts[0].ip_address == "192.0.2.11"
            assert attempts[0].user_agent == "repository-test"

    client.portal.call(record_attempt)
