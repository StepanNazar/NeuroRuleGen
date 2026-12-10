from neurorulegen.common.config import Settings
from pydantic import SecretStr


def test_database_url_uses_configured_postgres_connection(test_settings):
    settings = Settings(
        _env_file=None,
        postgres_user="test-user",
        postgres_password="test-password",
        postgres_db="test-db",
        postgres_host="db.example.test",
        postgres_port=5544,
        secret_key=test_settings.secret_key,
        password_pepper=test_settings.password_pepper,
        hcaptcha_sitekey=test_settings.hcaptcha_sitekey,
        hcaptcha_secret=test_settings.hcaptcha_secret,
        brevo_api_key=test_settings.brevo_api_key,
        brevo_sender_name=test_settings.brevo_sender_name,
        brevo_sender_email=test_settings.brevo_sender_email,
        activation_token_expiration_minutes=60,
        password_reset_token_expiration_minutes=60,
        email_jwt_secret=test_settings.email_jwt_secret,
        base_url=test_settings.base_url,
        fernet_key=test_settings.fernet_key,
        max_login_attempts_per_ip=5,
        max_login_attempts_per_email=5,
        max_login_attempts_time_window_minutes=15,
    )

    assert settings.database_url.drivername == "postgresql+psycopg"
    assert settings.database_url.username == "test-user"
    assert settings.database_url.host == "db.example.test"
    assert settings.database_url.port == 5544
    assert settings.database_url.database == "test-db"


def test_postgres_dsn_uses_postgresql_driver_and_database(test_settings):
    dsn = test_settings.postgres_dsn

    assert dsn.startswith("postgresql://")
    assert dsn.endswith("/neurorulegen")


def test_database_url_exposes_configured_password(test_settings):
    assert test_settings.database_url.password == "test"


def test_settings_copy_can_disable_secure_cookies(test_settings):
    settings = test_settings.model_copy(update={"cookies_secure": False})

    assert settings.cookies_secure is False


def test_modal_credentials_are_masked_in_settings_repr(test_settings):
    settings = test_settings.model_copy(
        update={
            "modal_token_id": SecretStr("ak-sensitive"),
            "modal_token_secret": SecretStr("as-sensitive"),
        }
    )

    assert "ak-sensitive" not in repr(settings)
    assert "as-sensitive" not in repr(settings)
