"""The Builder serves a UI built after it started (a blank page before: index.html was found per
request, but /assets was mounted only when the build existed at startup)."""
from fastapi.testclient import TestClient

from factory.api import create_app
from factory.settings import Settings


def test_a_ui_built_after_startup_is_served(registry, tmp_path):
    ui = tmp_path / "dist"
    settings = Settings()
    settings.ui_dir = ui
    with TestClient(create_app(settings)) as client:
        assert client.get("/assets/index.js").status_code == 404 and client.get("/help/").status_code == 404
        (ui / "assets").mkdir(parents=True)
        (ui / "assets" / "index.js").write_text("console.log(1)")
        (ui / "help").mkdir()
        (ui / "help" / "index.html").write_text("<p>help</p>")
        (ui / "index.html").write_text('<script type="module" src="/assets/index.js"></script>')
        assert "/assets/index.js" in client.get("/").text
        assert client.get("/assets/index.js").text == "console.log(1)" and client.get("/help/").status_code == 200
