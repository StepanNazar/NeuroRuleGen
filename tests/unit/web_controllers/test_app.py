from fastapi.testclient import TestClient

from neurorulegen.web_controllers.app import create_app


def test_create_app_uses_injected_settings_without_starting_worker(test_settings):
    settings = test_settings.model_copy(
        update={"cookies_secure": True, "enable_background_worker": False}
    )
    app = create_app(settings)

    with TestClient(app):
        assert app.state.settings is settings
        assert not hasattr(app.state, "worker_process")

    session_middleware = next(
        middleware
        for middleware in app.user_middleware
        if middleware.cls.__name__ == "SessionMiddleware"
    )
    assert session_middleware.kwargs["secret_key"] == settings.secret_key
    assert session_middleware.kwargs["https_only"] is True
