"""Run: cd server && python -m pytest -q."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import sys
from pathlib import Path
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as service


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "DB_PATH", tmp_path / "tasks.sqlite3")
    service.init_db()
    with service.app.test_client() as c:
        yield c


def jwt_auth(client, username="student", password="student123", version="v1"):
    reply = client.post(f"/api/{version}/auth/login", json={"username": username, "password": password})
    assert reply.status_code == 200, reply.get_data(as_text=True)
    return {"Authorization": "Bearer " + reply.get_json()["access_token"], "Accept": "application/json"}


def test_v1_crud_auth_cache_errors(client, monkeypatch):
    assert client.get("/api/v1/tasks").status_code == 401
    assert client.get("/api/v1/tasks", headers={"Authorization": "notbearer"}).status_code == 401
    assert client.post("/api/v1/auth/login", json={"username": "student", "password": "bad"}).status_code == 401
    assert client.post("/api/v1/auth/login", data="garbage", headers={"Content-Type": "application/json"}).status_code == 400
    auth = jwt_auth(client)
    assert client.post("/api/v1/tasks", headers=auth, json={"title": " "}).status_code == 400
    assert client.get("/api/v1/tasks/99999", headers=auth).status_code == 404
    payload = {"title": "Отчёт", "description": "Срок", "status": "new", "due_date": "2026-12-01",
               "client_uid": "c20015f1-dae8-4d2f-bc68-6ebfe66034ba"}
    created = client.post("/api/v1/tasks", json=payload, headers=auth)
    assert created.status_code == 201
    task_id = created.get_json()["id"]
    again = client.post("/api/v1/tasks", json=payload, headers=auth)
    assert again.status_code == 200 and again.get_json()["id"] == task_id
    listing = client.get("/api/v1/tasks", headers=auth)
    assert listing.status_code == 200 and len(listing.get_json()) == 1
    assert listing.headers["Content-Type"].startswith("application/json")
    for header in ("ETag", "Last-Modified", "Cache-Control", "Vary"):
        assert header in listing.headers
    assert client.get("/api/v1/tasks", headers={**auth, "If-None-Match": listing.headers["ETag"]}).status_code == 304
    updated = client.put(f"/api/v1/tasks/{task_id}", headers=auth, json={**payload, "status": "done"})
    assert updated.status_code == 200 and updated.get_json()["status"] == "done"
    assert client.get("/api/v1/tasks", headers={**auth, "If-None-Match": listing.headers["ETag"]}).status_code == 200
    guest = jwt_auth(client, username="guest", password="guest123")
    assert client.get(f"/api/v1/tasks/{task_id}", headers=guest).status_code == 403
    assert client.delete(f"/api/v1/tasks/{task_id}", headers=auth).status_code == 204
    assert client.get(f"/api/v1/tasks/{task_id}", headers=auth).status_code == 404
    assert client.get("/api/v1/debug/error", headers=auth).status_code == 403
    monkeypatch.setenv("TASKS_DEMO_ERRORS", "1")
    assert client.get("/api/v1/debug/error", headers=auth).status_code == 500


def test_v2_patch_filters_and_swagger(client):
    auth = jwt_auth(client, version="v2")
    first = client.post("/api/v2/tasks", headers=auth, json={"title": "Отчёт", "description": "Аврора",
                                                                 "status": "new", "due_date": "2026-12-01"})
    assert first.status_code == 201
    id1 = first.get_json()["id"]
    second = client.post("/api/v1/tasks", headers=auth, json={"title": "Сборка", "status": "in_progress"})
    assert second.status_code == 201
    id2 = second.get_json()["id"]
    assert len(client.get("/api/v1/tasks", headers=auth).get_json()) == 2
    status_resp = client.get("/api/v2/tasks?status=new", headers=auth)
    assert [t["id"] for t in status_resp.get_json()] == [id1]
    assert client.get("/api/v2/tasks?status=new", headers={**auth, "If-None-Match": status_resp.headers["ETag"]}).status_code == 304
    assert [t["id"] for t in client.get("/api/v2/tasks?q=авроРА&sort=id_desc", headers=auth).get_json()] == [id1]
    assert client.get("/api/v2/tasks?status=unknown", headers=auth).status_code == 400
    assert client.get("/api/v2/tasks?sort=bad", headers=auth).status_code == 400
    summary = client.get("/api/v2/tasks/summary", headers=auth)
    assert summary.status_code == 200 and summary.get_json()["total"] == 2
    assert client.get("/api/v2/tasks/summary", headers={**auth, "If-None-Match": summary.headers["ETag"]}).status_code == 304
    assert client.patch(f"/api/v2/tasks/{id1}", headers=auth, json={}).status_code == 400
    assert client.patch(f"/api/v2/tasks/{id1}", headers=auth, json={"title": None}).status_code == 400
    edited = client.patch(f"/api/v2/tasks/{id1}", headers=auth, json={"status": "done", "due_date": None})
    assert edited.status_code == 200 and edited.get_json()["due_date"] is None
    assert client.get(f"/api/v1/tasks/{id1}", headers=auth).get_json()["status"] == "done"
    assert client.put(f"/api/v2/tasks/{id2}", headers=auth, json={"title": "Сборка 2", "status": "done"}).status_code == 200
    assert client.get("/api/v2/tasks?sort=due_desc", headers=auth).status_code == 200
    assert client.delete(f"/api/v2/tasks/{id1}", headers=auth).status_code == 204
    assert client.delete(f"/api/v2/tasks/{id2}", headers=auth).status_code == 204
    schema1 = client.get("/openapi/v1.json").get_json()
    schema2 = client.get("/openapi/v2.json").get_json()
    both = client.get("/openapi.json").get_json()
    assert "/api/v1/tasks" in schema1["paths"]
    assert "/api/v2/tasks" not in schema1["paths"]
    assert "/api/v2/tasks" in schema2["paths"]
    assert "/api/v1/tasks" not in schema2["paths"]
    assert "patch" in schema2["paths"]["/api/v2/tasks/{task_id}"]
    assert len(both["paths"]) == len(schema1["paths"]) + len(schema2["paths"])
    assert schema1["components"]["securitySchemes"]["BearerAuth"]["scheme"] == "bearer"
    assert schema2["paths"]["/api/v2/tasks"]["get"]["security"] == [{"BearerAuth": []}]
    html = client.get("/docs?ui=5.17.14").get_data(as_text=True)
    assert "swagger-ui-dist@5.17.14" in html or "/swagger-assets/5.17.14" in html
    assert "REST API v1" in html and "REST API v2" in html
    assert client.get("/docs?ui=%3Cscript%3E").status_code == 400
    assert client.get("/").status_code == 200
    assert client.get("/static/app.js").status_code == 200


def test_conditional_get_after_delete(client, monkeypatch):
    auth = jwt_auth(client)
    monkeypatch.setattr(service, "utc_now", lambda: datetime(2026, 12, 1, tzinfo=timezone.utc).isoformat())
    created = client.post("/api/v1/tasks", headers=auth, json={"title": "Задача"})
    path = created.headers["Location"]
    previous = client.get("/api/v1/tasks", headers=auth)
    cached = {**auth, "If-Modified-Since": previous.headers["Last-Modified"]}
    assert client.get("/api/v1/tasks", headers=cached).status_code == 304
    weak = "W/" + previous.headers["ETag"]
    assert client.get("/api/v1/tasks", headers={**auth, "If-None-Match": '"other", ' + weak}).status_code == 304
    monkeypatch.setattr(service, "utc_now", lambda: datetime(2026, 12, 2, tzinfo=timezone.utc).isoformat())
    assert client.delete(path, headers=auth).status_code == 204
    refreshed = client.get("/api/v1/tasks", headers=cached)
    assert refreshed.status_code == 200 and refreshed.get_json() == []
    assert refreshed.headers["Last-Modified"] != previous.headers["Last-Modified"]


def test_parallel_create_retry(client):
    auth = jwt_auth(client)
    payload = {"title": "Задача", "client_uid": "c20015f1-dae8-4d2f-bc68-6ebfe66034ba"}

    def create(_):
        with service.app.test_client() as concurrent_client:
            reply = concurrent_client.post("/api/v1/tasks", headers=auth, json=payload)
            return reply.status_code, reply.get_json()["id"]

    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(create, range(4)))
    assert sorted(code for code, _ in results) == [200, 200, 200, 201]
    assert len({task_id for _, task_id in results}) == 1


def test_local_docs(client):
    for version in ("v1", "v2"):
        response = client.get(f"/docs?api={version}")
        html = response.get_data(as_text=True)
        assert response.status_code == 200
        assert f'data-path="/api/{version}/auth/login"' in html
        assert f'data-path="/api/{version}/tasks/{{task_id}}"' in html
        assert "cdn.jsdelivr.net" not in html
    assert client.get("/docs").status_code == 200
    assert client.get("/docs?api=v3").status_code == 400
    assert client.get("/static/http.js").status_code == 200
    assert client.get("/static/docs.js").status_code == 200


def test_health_endpoint(client, monkeypatch):
    monkeypatch.setenv("TASKS_INSTANCE_ID", "blue-1")
    monkeypatch.setenv("TASKS_RELEASE", "1.0.0")
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.get_json() == {"status": "ok", "instance": "blue-1", "release": "1.0.0"}


def test_websocket_pushes_task_revision(client):
    auth = jwt_auth(client)
    with service.app.test_request_context(headers=auth):
        owner = service.require_user()

    class FakeSocket:
        def __init__(self):
            self.messages = []

        def receive(self, timeout):
            if len(self.messages) > 1:
                raise service.ConnectionClosed()
            with service.database() as con:
                service.record_task_change(con, owner, "2026-12-06T00:00:00+00:00")
            return None

        def send(self, message):
            self.messages.append(message)

    socket = FakeSocket()
    service.stream_task_changes(socket, owner)
    assert [json.loads(message) for message in socket.messages] == [
        {"type": "ready"},
        {"type": "tasks_changed", "changed_at": "2026-12-06T00:00:00+00:00"}
    ]


def test_parallel_instance_initialization_is_idempotent(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "DB_PATH", tmp_path / "shared.sqlite3")
    monkeypatch.setenv("TASKS_DEMO_USERS", "1")
    with ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(lambda _: service.init_db(), range(4)))

    with service.database() as con:
        users = con.execute("SELECT username FROM users ORDER BY username").fetchall()
    assert [row["username"] for row in users] == ["guest", "student"]
