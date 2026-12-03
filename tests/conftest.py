import asyncio
import os
import sqlite3
import uuid

import pytest
from sqlalchemy import BigInteger
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import NullPool

from neurorulegen.common import models as _models  # noqa: F401
from neurorulegen.common.config import Settings
from neurorulegen.common.db import Base, get_db_session
from neurorulegen.web_controllers.app import create_app


@compiles(BigInteger, "sqlite")
def compile_big_integer_for_sqlite(type_, compiler, **kwargs):
    return "INTEGER"


_TEST_SETTINGS = {
    "POSTGRES_PASSWORD": "test",
    "SECRET_KEY": "test-secret",
    "PASSWORD_PEPPER": "test-pepper",
    "HCAPTCHA_SITEKEY": "test-sitekey",
    "HCAPTCHA_SECRET": "test-secret",
    "BREVO_API_KEY": "test-api-key",
    "BREVO_SENDER_NAME": "Test Sender",
    "BREVO_SENDER_EMAIL": "test@example.com",
    "ACTIVATION_TOKEN_EXPIRATION_MINUTES": "60",
    "PASSWORD_RESET_TOKEN_EXPIRATION_MINUTES": "60",
    "EMAIL_JWT_SECRET": "test-email-secret",
    "BASE_URL": "http://testserver",
    "FERNET_KEY": "MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA=",
    "MAX_LOGIN_ATTEMPTS_PER_IP": "5",
    "MAX_LOGIN_ATTEMPTS_PER_EMAIL": "5",
    "MAX_LOGIN_ATTEMPTS_TIME_WINDOW_MINUTES": "15",
}
os.environ.update(_TEST_SETTINGS)


@pytest.fixture(scope="session")
def test_settings() -> Settings:
    return Settings(_env_file=None)


@pytest.fixture(scope="session")
def database():
    database_name = f"neurorulegen_test_{uuid.uuid4().hex}"
    sqlite_uri = f"file:{database_name}?mode=memory&cache=shared"
    anchor_connection = sqlite3.connect(sqlite_uri, uri=True)
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{sqlite_uri}&uri=true",
        poolclass=NullPool,
    )
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    yield engine, session_factory
    asyncio.run(engine.dispose())
    anchor_connection.close()


@pytest.fixture
def app(test_settings, database):
    _, session_factory = database
    app_settings = test_settings.model_copy(
        update={"enable_background_worker": False}
    )
    application = create_app(app_settings)

    async def override_db_session():
        async with session_factory() as session:
            yield session

    application.dependency_overrides[get_db_session] = override_db_session
    return application


@pytest.fixture
def client(app, database):
    from fastapi.testclient import TestClient

    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def db(client, database):
    engine, _ = database

    async def create_tables():
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

    async def drop_tables():
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.drop_all)

    client.portal.call(create_tables)
    yield
    client.portal.call(drop_tables)
