import pytest

from neurorulegen.authentication_authorization.repository import (
    SQLAlchemyAuthRepository,
)
from neurorulegen.authentication_authorization.services import (
    AuthService,
    PasswordPolicyError,
    UserAlreadyExistsError,
)


class AllowingRateLimiter:
    async def is_allowed(self, email, ip_address):
        return True

    async def record_attempt(self, email, ip_address):
        return None


def create_auth_service(session):
    repository = SQLAlchemyAuthRepository(session)
    return AuthService(repository, AllowingRateLimiter()), repository


def test_registration_persists_a_user_retrievable_by_email(client, db, database):
    _, session_factory = database

    async def register_and_reload():
        async with session_factory() as session:
            service, repository = create_auth_service(session)
            created = await service.register_user(
                "  registered@example.com ",
                "Abcdef1!",
                "  Riley  ",
            )
            retrieved = await repository.get_user_by_email("registered@example.com")

            assert retrieved.id == created.id
            assert retrieved.display_name == "Riley"
            assert retrieved.password_hash != "Abcdef1!"
            assert service.verify_password("Abcdef1!", retrieved.password_hash)

    client.portal.call(register_and_reload)


def test_registration_rejects_an_email_already_in_the_database(
    client, db, database
):
    _, session_factory = database

    async def register_twice():
        async with session_factory() as session:
            service, _ = create_auth_service(session)
            await service.register_user("registered@example.com", "Abcdef1!")

        async with session_factory() as session:
            service, repository = create_auth_service(session)
            with pytest.raises(UserAlreadyExistsError):
                await service.register_user("registered@example.com", "Abcdef1!")
            assert await repository.get_user_by_email("registered@example.com")

    client.portal.call(register_twice)


def test_registration_rejects_weak_password_without_persisting_user(
    client, db, database
):
    _, session_factory = database

    async def reject_weak_password():
        async with session_factory() as session:
            service, repository = create_auth_service(session)
            with pytest.raises(PasswordPolicyError) as error:
                await service.register_user("weak@example.com", "weak")

            assert error.value.reason == "Password must be at least 8 characters long."
            assert await repository.get_user_by_email("weak@example.com") is None

    client.portal.call(reject_weak_password)


def test_failed_login_is_recorded_for_the_submitted_email(client, db, database):
    _, session_factory = database

    async def failed_login():
        async with session_factory() as session:
            service, repository = create_auth_service(session)
            await service.register_user("login@example.com", "Abcdef1!")
            result = await service.login_user(
                " login@example.com ",
                "Wrongpass1!",
                "192.0.2.10",
                "integration-test",
            )

            attempts = await repository.get_failed_login_attempts_for_email(
                "login@example.com"
            )

            assert result is None
            assert len(attempts) == 1
            assert attempts[0].ip_address == "192.0.2.10"
            assert attempts[0].user_agent == "integration-test"

    client.portal.call(failed_login)
