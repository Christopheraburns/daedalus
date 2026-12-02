"""A server can be renamed until its first deployment (providers name its application after it)."""
from sqlalchemy import select

from factory.db import Deployment
from factory.settings import SERVER_ID


def test_a_server_is_renamed_before_its_first_deployment(registry):
    client, sessions, _ = registry
    server = client.get("/api/workspace").json()["server"]
    assert server["id"] == SERVER_ID and server["name"] == "My MCP server"
    assert client.patch(f"/api/servers/{SERVER_ID}", json={"name": "Horus lake"}).status_code == 428          # If-Match required
    assert client.patch(f"/api/servers/{SERVER_ID}", headers={"If-Match": str(server["revision"] + 5)}, json={"name": "Horus lake"}).status_code == 409
    assert client.patch(f"/api/servers/{SERVER_ID}", headers={"If-Match": str(server["revision"])}, json={"name": "   "}).status_code == 422
    renamed = client.patch(f"/api/servers/{SERVER_ID}", headers={"If-Match": str(server["revision"])}, json={"name": " Horus lake "})
    assert renamed.status_code == 200 and renamed.json()["name"] == "Horus lake" and renamed.json()["revision"] == server["revision"] + 1
    assert [s["name"] for s in client.get("/api/servers").json()] == ["Horus lake"]
    assert any(a["action"] == "server.rename" for a in client.get("/api/audit").json())
    assert client.patch("/api/servers/nope", headers={"If-Match": "1"}, json={"name": "x"}).status_code == 404


def test_a_deployed_server_keeps_its_name(registry):
    client, sessions, _ = registry
    # The manual provider's Deploy only writes a manifest: nothing is named yet, so a rename is still allowed.
    with sessions.begin() as session:
        session.scalar(select(Deployment).where(Deployment.server_id == SERVER_ID)).status = "ready_to_deploy"
    revision = client.get("/api/workspace").json()["server"]["revision"]
    assert client.patch(f"/api/servers/{SERVER_ID}", headers={"If-Match": str(revision)}, json={"name": "Manual"}).status_code == 200
    with sessions.begin() as session:
        deployment = session.scalar(select(Deployment).where(Deployment.server_id == SERVER_ID))
        deployment.status, deployment.application_id = "active", "app-1"
    revision = client.get("/api/workspace").json()["server"]["revision"]
    response = client.patch(f"/api/servers/{SERVER_ID}", headers={"If-Match": str(revision)}, json={"name": "Other"})
    assert response.status_code == 409 and "deployed" in response.json()["detail"]


def test_viewers_cannot_rename(registry, monkeypatch):
    import os
    client, _, _ = registry
    client.headers["Authorization"] = "Bearer " + os.environ["FACTORY_VIEWER_TOKEN"]
    assert client.patch(f"/api/servers/{SERVER_ID}", headers={"If-Match": "1"}, json={"name": "x"}).status_code == 403
