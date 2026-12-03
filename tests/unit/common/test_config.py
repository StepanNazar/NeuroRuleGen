from neurorulegen.common.config import Settings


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
