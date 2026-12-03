from fastapi import FastAPI
from fastapi.testclient import TestClient

from neurorulegen.web_controllers.middlewares import CSRFHeaderProtectionMiddleware


def create_test_app():
    app = FastAPI()
    app.add_middleware(CSRFHeaderProtectionMiddleware)

    @app.get("/resource")
    async def get_resource():
        return {"ok": True}

    @app.post("/resource")
    async def update_resource():
        return {"updated": True}

    return app


def test_safe_request_does_not_require_fetch_site_header():
    with TestClient(create_test_app()) as client:
        response = client.get("/resource")

    assert response.status_code == 200
    assert response.json() == {"ok": True}


def test_unsafe_request_without_fetch_site_header_is_rejected():
    with TestClient(create_test_app()) as client:
        response = client.post("/resource")

    assert response.status_code == 403
    assert response.json() == {
        "detail": "CSRF validation failed: untrusted origin or fetch site"
    }


def test_same_origin_unsafe_request_is_allowed():
    with TestClient(create_test_app()) as client:
        response = client.post(
            "/resource",
            headers={"sec-fetch-site": "same-origin"},
        )

    assert response.status_code == 200
    assert response.json() == {"updated": True}


def test_cross_origin_unsafe_request_is_rejected():
    with TestClient(create_test_app()) as client:
        response = client.post(
            "/resource",
            headers={"sec-fetch-site": "cross-site"},
        )

    assert response.status_code == 403
