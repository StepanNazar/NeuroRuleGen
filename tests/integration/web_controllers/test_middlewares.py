def test_application_homepage_passes_through_security_middleware(client, db):
    response = client.get("/", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/projects"


def test_unsafe_request_without_fetch_site_header_is_blocked(client, db):
    response = client.post("/integration-probe")

    assert response.status_code == 403
    assert response.json()["detail"].startswith("CSRF validation failed")


def test_same_origin_unsafe_request_reaches_route_matching(client, db):
    response = client.post(
        "/integration-probe",
        headers={"sec-fetch-site": "same-origin"},
    )

    assert response.status_code == 404


def test_cross_origin_unsafe_request_is_blocked_before_route_matching(client, db):
    response = client.post(
        "/integration-probe",
        headers={"sec-fetch-site": "cross-site"},
    )

    assert response.status_code == 403


def test_none_fetch_site_is_allowed_to_reach_route_matching(client, db):
    response = client.post(
        "/integration-probe",
        headers={"sec-fetch-site": "none"},
    )

    assert response.status_code == 404
