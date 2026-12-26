from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def test_health_returns_ok() -> None:
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_unknown_route_uses_standard_error_shape() -> None:
    response = client.get("/missing")

    assert response.status_code == 404
    assert response.json() == {"error": {"message": "Not Found"}}
