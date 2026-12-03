from starlette.testclient import TestClient

from app.web import app


def test_scripts_revalidate_when_reopening_the_app():
    client = TestClient(app)
    path = "/js/wardrobe.js"
    script = client.get(path)
    assert script.status_code == 200
    assert script.headers["cache-control"] == "no-cache"

    unchanged = client.get(path, headers={"If-None-Match": script.headers["etag"]})
    assert unchanged.status_code == 304
    assert unchanged.headers["cache-control"] == "no-cache"
