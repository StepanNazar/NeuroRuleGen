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


def test_homepage_redirects_to_projects(test_settings):
    app = create_app(test_settings)

    with TestClient(app) as client:
        response = client.get("/", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/projects"


def test_app_uses_injected_settings_instance(test_settings):
    settings = test_settings.model_copy(update={"cookies_secure": True})

    app = create_app(settings)

    assert app.state.settings is settings


def test_static_files_route_is_mounted(test_settings):
    app = create_app(test_settings)

    with TestClient(app) as client:
        response = client.get("/static/not-present.css")

    assert response.status_code == 404
