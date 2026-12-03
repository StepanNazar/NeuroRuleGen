import pytest
from cryptography.fernet import InvalidToken
from sqlalchemy import text

from neurorulegen.authentication_authorization.models import User


def test_encrypted_types_round_trip_database_values(client, db, database):
    _, session_factory = database

    async def exercise_encrypted_columns():
        async with session_factory() as session:
            session.add(
                User(
                    id=1,
                    email="tokens@example.com",
                    github_user_id=1001,
                    github_access_token_encrypted=b"access-token",
                    github_refresh_token_encrypted=b"refresh-token",
                )
            )
            await session.commit()

        async with session_factory() as session:
            user = await session.get(User, 1)

            assert user.github_access_token_encrypted == b"access-token"
            assert user.github_refresh_token_encrypted == b"refresh-token"

    client.portal.call(exercise_encrypted_columns)


def test_github_token_is_encrypted_in_the_database(client, db, database):
    _, session_factory = database

    async def inspect_storage():
        async with session_factory() as session:
            session.add(
                User(
                    id=2,
                    email="ciphertext@example.com",
                    github_user_id=1002,
                    github_access_token_encrypted=b"access-token",
                )
            )
            await session.commit()

        async with session_factory() as session:
            stored_value = await session.scalar(
                text(
                    "SELECT github_access_token_encrypted "
                    "FROM users WHERE id = 2"
                )
            )

        assert stored_value != b"access-token"

    client.portal.call(inspect_storage)


def test_null_github_tokens_remain_null(client, db, database):
    _, session_factory = database

    async def inspect_null_columns():
        async with session_factory() as session:
            session.add(
                User(
                    id=3,
                    email="no-token@example.com",
                    github_user_id=1003,
                )
            )
            await session.commit()

        async with session_factory() as session:
            user = await session.get(User, 3)

            assert user.github_access_token_encrypted is None
            assert user.github_refresh_token_encrypted is None

    client.portal.call(inspect_null_columns)


def test_invalid_persisted_ciphertext_fails_on_database_reload(
    client, db, database
):
    _, session_factory = database

    async def corrupt_and_read():
        async with session_factory() as session:
            session.add(
                User(
                    id=4,
                    email="corrupt-token@example.com",
                    github_user_id=1004,
                    github_access_token_encrypted=b"valid-token",
                )
            )
            await session.commit()
            await session.execute(
                text(
                    "UPDATE users SET github_access_token_encrypted = :value "
                    "WHERE id = 4"
                ),
                {"value": b"not-a-fernet-token"},
            )
            await session.commit()

        async with session_factory() as session:
            with pytest.raises(InvalidToken):
                await session.get(User, 4)

    client.portal.call(corrupt_and_read)
