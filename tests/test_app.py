import pytest
from src.hotstar_service.app import app

@pytest.fixture
def client():
    with app.test_client() as client:
        yield client

def test_root(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "Hello, Hotstar!" in response.json["message"]