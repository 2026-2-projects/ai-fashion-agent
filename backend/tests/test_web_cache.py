import pytest
from starlette.testclient import TestClient

from app.web import app


@pytest.mark.parametrize("path", ["/js/wardrobe.js", "/css/clomori-v2.css"])
def test_scripts_and_styles_revalidate_when_reopening_the_app(path):
    client = TestClient(app)
    response = client.get(path)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache"

    unchanged = client.get(path, headers={"If-None-Match": response.headers["etag"]})
    assert unchanged.status_code == 304
    assert unchanged.headers["cache-control"] == "no-cache"
