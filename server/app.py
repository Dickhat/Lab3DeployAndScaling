from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from email.utils import format_datetime
from hashlib import pbkdf2_hmac, sha256
from pathlib import Path
import hmac
import json
import os
import re
import secrets
import sqlite3
import ssl
import uuid

import jwt
from flask import Flask, jsonify, make_response, render_template, request, send_from_directory
from flask_sock import Sock
from simple_websocket import ConnectionClosed
from werkzeug.exceptions import HTTPException

ROOT = Path(__file__).resolve().parent
DB_PATH = Path(os.getenv("TASKS_DB_PATH", str(ROOT / "data" / "tasks.sqlite3")))
def load_jwt_secret() -> str:
    value = os.getenv("TASKS_JWT_SECRET")

    if value: return value
    
    secret_file = ROOT / "data" / "local_jwt_secret.txt"
    secret_file.parent.mkdir(parents=True, exist_ok=True)
    
    if not secret_file.exists():
        try:
            with secret_file.open("x", encoding="ascii") as out:
                out.write(secrets.token_hex(32))
        except FileExistsError:
            pass
        try:
            secret_file.chmod(0o600)
        except OSError:
            pass
    
    value = secret_file.read_text(encoding="ascii").strip()
    
    if not value: raise RuntimeError("Empty JWT secret")
    return value

JWT_SECRET = load_jwt_secret()
JWT_LIFETIME_H = 24
SWAGGER_UI_VERSION = os.getenv("SWAGGER_UI_VERSION", "5.17.14")
SWAGGER_VERSION_RE = re.compile(r"^[0-9]+(?:\.[0-9]+){0,2}$")
VALID_STATUSES = {"new", "in_progress", "done"}
VALID_SORT = {"id_asc", "id_desc", "due_asc", "due_desc"}

app = Flask(__name__, static_folder=None, template_folder="public")
app.json.ensure_ascii = False
app.json.sort_keys = False
app.config["SOCK_SERVER_OPTIONS"] = {"ping_interval": 20, "max_message_size": 2048}
sock = Sock(app)

class ApiError(Exception):
    def __init__(self, status: int, detail: str, headers: dict | None = None):
        super().__init__(detail)
        self.status, self.detail, self.headers = status, detail, headers or {}
@app.errorhandler(ApiError)
def api_error(exc: ApiError):
    response = jsonify(detail=exc.detail)
    response.status_code = exc.status
    response.headers.update(exc.headers)
    return response

@app.errorhandler(sqlite3.Error)
def database_error(exc: sqlite3.Error):
    app.logger.exception("Database error")
    return jsonify(detail="Ошибка базы данных"), 500

@app.errorhandler(HTTPException)
def http_error(exc: HTTPException):
    response = exc.get_response()
    response.set_data(app.json.dumps({"detail": exc.description}))
    response.mimetype = "application/json"
    return response

@app.errorhandler(Exception)
def internal_error(exc: Exception):
    app.logger.exception("Unhandled error")
    return jsonify(detail="Внутренняя ошибка сервера"), 500

def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")

@contextmanager
def database():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    
    con = sqlite3.connect(str(DB_PATH), timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=10000")
    con.execute("PRAGMA foreign_keys=ON")
    
    try:
        yield con
        con.commit()
    except BaseException:
        con.rollback()
        raise
    finally:
        con.close()

def encode_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 310000)
    return f"{salt.hex()}:{digest.hex()}"

def verify_password(password: str, stored: str) -> bool:
    try:
        salt_hex, digest_hex = stored.split(":", 1)
        actual = pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), 310000)
        return hmac.compare_digest(actual, bytes.fromhex(digest_hex))
    except (ValueError, TypeError):
        return False

def init_db():
    with database() as con:
        con.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id INTEGER NOT NULL REFERENCES users(id),
                client_uid TEXT NOT NULL,
                title TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'new',
                due_date TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(owner_id, client_uid)
            );
            CREATE INDEX IF NOT EXISTS idx_tasks_owner ON tasks(owner_id);
            CREATE TABLE IF NOT EXISTS task_changes (
                owner_id INTEGER PRIMARY KEY REFERENCES users(id),
                changed_at TEXT NOT NULL
            );
            INSERT OR IGNORE INTO task_changes(owner_id,changed_at)
                SELECT owner_id,MAX(updated_at) FROM tasks GROUP BY owner_id;
        """)
        if os.getenv("TASKS_DEMO_USERS", "1") == "1":
            for username, password in (("student", "student123"), ("guest", "guest123")):
                con.execute("INSERT OR IGNORE INTO users(username,password_hash) VALUES(?,?)",
                            (username, encode_password(password)))

def json_body() -> dict:
    if not request.is_json:
        raise ApiError(400, "Нужен Content-Type: application/json")
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ApiError(400, "Ожидается JSON-объект")
    return data

def valid_date(value):
    if value is None: return None

    if not isinstance(value, str): raise ApiError(400, "due_date должен быть строкой YYYY-MM-DD или null")
    
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ApiError(400, "Неверный формат due_date (ожидается YYYY-MM-DD)")
    
    if parsed.isoformat() != value:
        raise ApiError(400, "due_date должен иметь формат YYYY-MM-DD")
    
    return value

def validate_task(data: dict, *, partial: bool = False) -> dict:
    """Same defaulting and validation as original Pydantic TaskInput/TaskPatch."""
    if partial and not any(k in data for k in ("title", "description", "status", "due_date")):
        raise ApiError(400, "Укажите хотя бы одно поле для изменения")
    
    result = {}
    
    if "title" in data or not partial:
        title = data.get("title")
        if not isinstance(title, str) or not title.strip() or len(title) > 120:
            raise ApiError(400, "Заголовок обязателен (1–120 символов)")
        result["title"] = title.strip()
    
    if "description" in data or not partial:
        description = data.get("description", "")
        if not isinstance(description, str) or len(description) > 1000:
            raise ApiError(400, "Описание должно быть строкой (до 1000 символов)")
        result["description"] = description
    
    if "status" in data or not partial:
        status = data.get("status", "new")
        if not isinstance(status, str) or status not in VALID_STATUSES:
            raise ApiError(400, "Статус должен быть new, in_progress или done")
        result["status"] = status
    
    if "due_date" in data or not partial:
        result["due_date"] = valid_date(data.get("due_date"))
    
    return result

def require_user() -> int:
    raw = request.headers.get("Authorization", "")
    scheme, sep, token = raw.partition(" ")
    if sep != " " or scheme.lower() != "bearer" or not token.strip():
        raise ApiError(401, "Требуется Bearer-токен", {"WWW-Authenticate": "Bearer"})
    return authenticate_token(token.strip())


def authenticate_token(token: str) -> int:
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"], options={"require": ["sub", "exp"]})
        uid = int(payload["sub"])
    except (jwt.PyJWTError, ValueError, TypeError, KeyError):
        raise ApiError(401, "Неверный или истекший токен", {"WWW-Authenticate": "Bearer"})
    
    with database() as con:
        if con.execute("SELECT id FROM users WHERE id=?", (uid,)).fetchone() is None:
            raise ApiError(401, "Пользователь не найден", {"WWW-Authenticate": "Bearer"})
    return uid

def task_dict(row: sqlite3.Row) -> dict:
    keys = ("id", "client_uid", "title", "description", "status", "due_date", "created_at", "updated_at")
    return {key: row[key] for key in keys}

def task_or_error(con, task_id: int, owner: int):
    row = con.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if row is None:
        raise ApiError(404, "Задача не найдена")
    if row["owner_id"] != owner:
        raise ApiError(403, "Доступ к чужой задаче запрещён")
    return row

def cache_headers(payload, updated_at=None):
    # Это не полноценный ETag, а просто хэш JSON-представления. Он меняется при любом изменении задачи.
    body = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    etag = '"' + sha256(body).hexdigest() + '"'
    stamp = datetime.fromisoformat(updated_at) if updated_at else datetime(1970, 1, 1, tzinfo=timezone.utc)

    # Если клиент прислал If-None-Match или If-Modified-Since, проверяем их и возвращаем 304 Not Modified, если совпадает.
    return {"ETag": etag, "Cache-Control": "private, max-age=0, must-revalidate",
            "Last-Modified": format_datetime(stamp, usegmt=True), "Vary": "Authorization, Accept"}

def cached_json(payload, updated_at=None):
    response = jsonify(payload)
    response.headers.update(cache_headers(payload, updated_at)) # Добавляем ETag и Last-Modified
    return response.make_conditional(request)

def load_tasks(owner):
    with database() as con:
        con.execute("BEGIN")
        rows = con.execute("SELECT * FROM tasks WHERE owner_id=? ORDER BY id", (owner,)).fetchall()
        revision = con.execute("SELECT changed_at FROM task_changes WHERE owner_id=?", (owner,)).fetchone()
    return [task_dict(row) for row in rows], revision["changed_at"] if revision else None

def record_task_change(con, owner, stamp):
    con.execute("INSERT INTO task_changes(owner_id,changed_at) VALUES(?,?) "
                "ON CONFLICT(owner_id) DO UPDATE SET changed_at=excluded.changed_at", (owner, stamp))

def task_json(payload, status=200):
    response = jsonify(payload)
    response.status_code = status
    response.headers.update(cache_headers(payload, payload["updated_at"]))
    return response

@app.post("/api/v1/auth/login")
@app.post("/api/v2/auth/login")
def login():
    body = json_body()
    username, password = body.get("username"), body.get("password")

    if not isinstance(username, str) or not username or not isinstance(password, str) or not password:
        raise ApiError(400, "Укажите логин и пароль")
    
    with database() as con:
        row = con.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
    
    if row is None or not verify_password(password, row["password_hash"]):
        raise ApiError(401, "Неверный логин или пароль", {"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"})
    
    token = jwt.encode({"sub": str(row["id"]),
                        "exp": datetime.now(timezone.utc) + timedelta(hours=JWT_LIFETIME_H)},
                       JWT_SECRET, algorithm="HS256")
    
    response = jsonify(access_token=token, token_type="bearer", expires_in=JWT_LIFETIME_H * 3600)
    response.headers["Cache-Control"] = "no-store" # Предотвращает кэширование токена в браузере/прокси
    return response

@app.get("/api/v1/tasks")
def list_tasks_v1():
    tasks, updated_at = load_tasks(require_user())
    return cached_json(tasks, updated_at)

@app.get("/api/v2/tasks")
def list_tasks_v2():
    owner = require_user()
    status = request.args.get("status")
    query = request.args.get("q")
    sort = request.args.get("sort", "id_asc")

    if status is not None and status not in VALID_STATUSES: raise ApiError(400, "Недопустимый статус фильтра")
    if sort not in VALID_SORT:                              raise ApiError(400, "Недопустимая сортировка")
    if query is not None and len(query) > 120:              raise ApiError(400, "Слишком длинный поисковый запрос")
    
    tasks, updated_at = load_tasks(owner)

    if status is not None:
        tasks = [t for t in tasks if t["status"] == status]
    
    if query:
        needle = query.casefold()
        tasks = [t for t in tasks if needle in (t["title"] + " " + t["description"]).casefold()]
    
    if sort == "id_desc":
        tasks.sort(key=lambda t: t["id"], reverse=True)
    elif sort.startswith("due_"):
        tasks.sort(key=lambda t: (t["due_date"] is None, t["due_date"] or "", t["id"]))
        if sort == "due_desc":
            dated = [t for t in tasks if t["due_date"] is not None]
            undated = [t for t in tasks if t["due_date"] is None]
            tasks = list(reversed(dated)) + undated
    
    return cached_json(tasks, updated_at)

@app.get("/api/v2/tasks/summary")
def task_summary():
    tasks, updated_at = load_tasks(require_user())
    today = date.today()
    summary = {"total": len(tasks), "new": 0, "in_progress": 0, "done": 0, "overdue": 0}
    
    for row in tasks:
        summary[row["status"]] += 1
        if row["status"] != "done" and row["due_date"] is not None and row["due_date"] < today.isoformat():
            summary["overdue"] += 1
    
    midnight = datetime.combine(today, datetime.min.time()).astimezone(timezone.utc).isoformat()
    return cached_json(summary, max(midnight, updated_at or midnight))

@app.get("/api/v1/tasks/<int:task_id>")
@app.get("/api/v2/tasks/<int:task_id>")
def get_task(task_id):
    owner = require_user()
    with database() as con:
        task = task_dict(task_or_error(con, task_id, owner))
    return cached_json(task, task["updated_at"])

@app.post("/api/v1/tasks")
@app.post("/api/v2/tasks")
def create_task():
    owner = require_user()
    body = json_body()
    data = validate_task(body)

    try:
        uid = str(uuid.UUID(str(body["client_uid"]))) if body.get("client_uid") is not None else str(uuid.uuid4())
    except (ValueError, TypeError, AttributeError):
        raise ApiError(400, "client_uid должен быть UUID")
    
    with database() as con:
        con.execute("BEGIN IMMEDIATE")
        old = con.execute("SELECT * FROM tasks WHERE owner_id=? AND client_uid=?", (owner, uid)).fetchone()
        
        if old is not None: return task_json(task_dict(old))
        
        now = utc_now()
        cur = con.execute("INSERT INTO tasks(owner_id,client_uid,title,description,status,due_date,created_at,updated_at) "
                          "VALUES(?,?,?,?,?,?,?,?)",
                          (owner, uid, data["title"], data["description"], data["status"], data["due_date"], now, now))

        row = con.execute("SELECT * FROM tasks WHERE id=?", (cur.lastrowid,)).fetchone()
        task = task_dict(row)
        record_task_change(con, owner, now)
    
    response = task_json(task, 201)
    response.headers["Location"] = f"{request.path}/{task['id']}"
    return response

@app.put("/api/v1/tasks/<int:task_id>")
@app.put("/api/v2/tasks/<int:task_id>")
def update_task(task_id):
    owner = require_user()
    data = validate_task(json_body())

    # Используем транзакцию с BEGIN IMMEDIATE, чтобы избежать гонки при обновлении и записи task_changes
    with database() as con:
        con.execute("BEGIN IMMEDIATE")
        task_or_error(con, task_id, owner) # Проверяем существование и владельца задачи
        now = utc_now()
        con.execute("UPDATE tasks SET title=?,description=?,status=?,due_date=?,updated_at=? WHERE id=?",
                    (data["title"], data["description"], data["status"], data["due_date"], now, task_id))
        record_task_change(con, owner, now)
        row = con.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        task = task_dict(row)
    return task_json(task)

@app.patch("/api/v2/tasks/<int:task_id>")
def patch_task(task_id):
    owner = require_user()
    data = validate_task(json_body(), partial=True)

    with database() as con:
        con.execute("BEGIN IMMEDIATE")
        task_or_error(con, task_id, owner)
        now = utc_now()
        columns = [key + "=?" for key in data] + ["updated_at=?"]
        params = list(data.values()) + [now, task_id]
        con.execute("UPDATE tasks SET " + ",".join(columns) + " WHERE id=?", params)
        record_task_change(con, owner, now)
        row = con.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        task = task_dict(row)
    return task_json(task)

@app.delete("/api/v1/tasks/<int:task_id>")
@app.delete("/api/v2/tasks/<int:task_id>")
def delete_task(task_id):
    owner = require_user()

    with database() as con:
        con.execute("BEGIN IMMEDIATE")
        task_or_error(con, task_id, owner)
        con.execute("DELETE FROM tasks WHERE id=?", (task_id,))
        record_task_change(con, owner, utc_now())
    return "", 204

@app.get("/api/v1/debug/error")
@app.get("/api/v2/debug/error")
def show_server_error():
    require_user()
    if os.getenv("TASKS_DEMO_ERRORS", "0") != "1":
        raise ApiError(403, "Демонстрация 500 отключена")
    return jsonify(detail="Учебная ошибка 500 (TASKS_DEMO_ERRORS=1)"), 500

@app.get("/healthz")
def health_check():
    with database() as con:
        con.execute("SELECT 1 FROM task_changes LIMIT 1").fetchone()
    response = jsonify(status="ok", instance=os.getenv("TASKS_INSTANCE_ID", "local"),
                       release=os.getenv("TASKS_RELEASE", "dev"))
    response.headers["Cache-Control"] = "no-store"
    return response

def stream_task_changes(ws, owner):
    try:
        with database() as con:
            row = con.execute("SELECT changed_at FROM task_changes WHERE owner_id=?", (owner,)).fetchone()
        last_change = row["changed_at"] if row else None
        ws.send(json.dumps({"type": "ready"}))
        while True:
            ws.receive(timeout=1)
            with database() as con:
                row = con.execute("SELECT changed_at FROM task_changes WHERE owner_id=?", (owner,)).fetchone()
            changed_at = row["changed_at"] if row else None
            if changed_at != last_change:
                event = {"type": "tasks_changed", "changed_at": changed_at}
                release = os.getenv("TASKS_RELEASE", "dev")
                if release not in {"1.0.0", "dev"}:
                    event["release"] = release
                ws.send(json.dumps(event))
                last_change = changed_at
    except ConnectionClosed:
        return

@sock.route("/ws/notifications")
def task_notifications(ws):
    # The client verifies the TLS fingerprint before sending credentials.
    try:
        message = json.loads(ws.receive(timeout=5) or "null")
        if not isinstance(message, dict) or message.get("type") != "authenticate":
            raise ValueError("Missing WebSocket authentication frame")
        token = message.get("token")
        if not isinstance(token, str) or not token:
            raise ValueError("Missing WebSocket token")
        owner = authenticate_token(token)
    except ConnectionClosed:
        return
    except (ValueError, ApiError):
        ws.close(reason=1008, message="Authentication required")
        return
    stream_task_changes(ws, owner)

@app.get("/")
def index():
    return send_from_directory(ROOT / "public", "index.html")

@app.get("/static/<path:filename>")
def static_asset(filename):
    if filename not in {"app.js", "http.js", "docs.js", "style.css"}:
        raise ApiError(404, "Файл не найден")
    return send_from_directory(ROOT / "public", filename)

def openapi_spec(only_version=None):
    """OpenAPI 3.0 schema for one or both REST API versions."""
    spec = {
        "openapi": "3.0.3",
        "info": {"title": "Aurora Tasks Lab 2", "version": "2.0.0",
                 "description": "Список задач: JSON, JWT (Bearer), HTTPS, ETag, offline-синхронизация"},
        "servers": [{"url": "/", "description": "Этот HTTPS-сервер"}],
        "tags": [{"name": "v1 — Авторизация"}, {"name": "v1 — Задачи"},
                 {"name": "v2 — Авторизация"}, {"name": "v2 — Задачи"}],
        "components": {
            "securitySchemes": {"BearerAuth": {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"}},
            "schemas": {
                "Login": {"type": "object", "required": ["username", "password"],
                          "example": {"username": "student", "password": "student123"},
                          "properties": {"username": {"type": "string", "example": "student"},
                                         "password": {"type": "string", "format": "password", "example": "student123"}}},
                "Token": {"type": "object", "properties": {
                    "access_token": {"type": "string"}, "token_type": {"type": "string", "example": "bearer"},
                    "expires_in": {"type": "integer", "example": 86400}}},
                "TaskInput": {"type": "object", "required": ["title"],
                              "example": {"title": "Подготовить отчёт", "description": "Лабораторная работа",
                                          "status": "new", "due_date": None},
                              "properties": {"title": {"type": "string", "minLength": 1, "maxLength": 120},
                                             "description": {"type": "string", "maxLength": 1000, "default": ""},
                                             "status": {"type": "string", "enum": ["new", "in_progress", "done"], "default": "new"},
                                             "due_date": {"type": "string", "format": "date", "nullable": True}}},
                "TaskCreate": {"allOf": [{"$ref": "#/components/schemas/TaskInput"},
                                         {"type": "object", "properties": {"client_uid": {"type": "string", "format": "uuid", "nullable": True,
                                                                                  "description": "UUID, повторный POST с ним идемпотентен"}}}]},
                "TaskPatch": {"type": "object", "minProperties": 1, "example": {"status": "done"}, "properties": {
                    "title": {"type": "string", "minLength": 1, "maxLength": 120},
                    "description": {"type": "string", "maxLength": 1000},
                    "status": {"type": "string", "enum": ["new", "in_progress", "done"]},
                    "due_date": {"type": "string", "format": "date", "nullable": True}}},
                "Task": {"type": "object", "required": ["id", "client_uid", "title", "description", "status", "created_at", "updated_at"],
                         "properties": {"id": {"type": "integer"}, "client_uid": {"type": "string", "format": "uuid"},
                                        "title": {"type": "string"}, "description": {"type": "string"},
                                        "status": {"type": "string", "enum": ["new", "in_progress", "done"]},
                                        "due_date": {"type": "string", "format": "date", "nullable": True},
                                        "created_at": {"type": "string", "format": "date-time"},
                                        "updated_at": {"type": "string", "format": "date-time"}}},
                "Summary": {"type": "object", "properties": {
                    "total": {"type": "integer"}, "new": {"type": "integer"}, "in_progress": {"type": "integer"},
                    "done": {"type": "integer"}, "overdue": {"type": "integer"}}},
                "Error": {"type": "object", "properties": {"detail": {"type": "string"}}}
            }
        },
        "paths": {}
    }
    schema = lambda name: {"$ref": "#/components/schemas/" + name}
    json_response = lambda code, desc, name: {str(code): {"description": desc,
        "content": {"application/json": {"schema": schema(name)}}}}
    item_parameter = {"name": "task_id", "in": "path", "required": True,
                      "schema": {"type": "integer", "minimum": 1}}
    post_body = lambda name: {"required": True, "content": {"application/json": {"schema": schema(name)}}}
    security = [{"BearerAuth": []}]
    cache_parameters = [{"name": name, "in": "header", "schema": {"type": "string"}}
                        for name in ("If-None-Match", "If-Modified-Since")]
    validators = {name: {"schema": {"type": "string"}} for name in ("ETag", "Last-Modified", "Cache-Control")}
    not_modified = {"description": "Представление не изменилось"}
    common_errors = {str(code): {"description": label, "content": {"application/json": {"schema": schema("Error")}}}
                     for code, label in ((400, "Неверный запрос"), (401, "Нет/неверный JWT"),
                                         (403, "Нет доступа"), (404, "Не найдено"), (500, "Ошибка сервера"))}
    versions = [only_version] if only_version else ["v1", "v2"]
    for version in versions:
        base = f"/api/{version}"
        auth_tag = f"{version} — Авторизация"
        task_tag = f"{version} — Задачи"
        login_responses = dict(json_response(200, "JWT", "Token"), **common_errors)
        spec["paths"][base + "/auth/login"] = {
            "post": {"tags": [auth_tag], "summary": "Получить JWT", "requestBody": post_body("Login"),
                     "responses": login_responses}
        }
        list_parameters = []
        if version == "v2":
            list_parameters = [
                {"name": "status", "in": "query", "schema": {"type": "string", "enum": ["new", "in_progress", "done"]}},
                {"name": "q", "in": "query", "schema": {"type": "string", "maxLength": 120}},
                {"name": "sort", "in": "query", "schema": {"type": "string", "enum": sorted(VALID_SORT), "default": "id_asc"}}
            ]
        list_resp = {"200": {"description": "Массив задач", "headers": validators,
            "content": {"application/json": {"schema": {"type": "array", "items": schema("Task")}}}},
            "304": not_modified, **common_errors}
        created = json_response(201, "Создано", "Task")["201"]
        created["headers"] = {"Location": {"description": "Путь к новой задаче", "schema": {"type": "string"}}}
        spec["paths"][base + "/tasks"] = {
            "get": {"tags": [task_tag], "summary": "Список задач", "security": security,
                    "parameters": list_parameters + cache_parameters,
                    "responses": list_resp},
            "post": {"tags": [task_tag], "summary": "Создать задачу (идемпотентный client_uid)",
                     "security": security, "requestBody": post_body("TaskCreate"),
                     "responses": {"201": created,
                                   **json_response(200, "Повтор client_uid", "Task"), **common_errors}}
        }
        item_methods = {
            "get": {"tags": [task_tag], "summary": "Получить задачу", "security": security,
                    "parameters": [item_parameter] + cache_parameters,
                    "responses": {**json_response(200, "Задача", "Task"), "304": not_modified, **common_errors}},
            "put": {"tags": [task_tag], "summary": "Заменить поля задачи", "security": security,
                    "parameters": [item_parameter], "requestBody": post_body("TaskInput"),
                    "responses": {**json_response(200, "Обновлено", "Task"), **common_errors}},
            "delete": {"tags": [task_tag], "summary": "Удалить задачу", "security": security,
                       "parameters": [item_parameter],
                       "responses": {"204": {"description": "Удалено без тела"}, **common_errors}}
        }
        item_methods["get"]["responses"]["200"]["headers"] = validators
        if version == "v2":
            item_methods["patch"] = {"tags": [task_tag], "summary": "Частично изменить задачу",
                                     "security": security, "parameters": [item_parameter],
                                     "requestBody": post_body("TaskPatch"),
                                     "responses": {**json_response(200, "Обновлено", "Task"), **common_errors}}
            spec["paths"][base + "/tasks/summary"] = {
                "get": {"tags": [task_tag], "summary": "Статистика задач", "security": security,
                        "parameters": cache_parameters,
                        "responses": {**json_response(200, "Статистика", "Summary"),
                                      "304": not_modified, **common_errors}}
            }
            spec["paths"][base + "/tasks/summary"]["get"]["responses"]["200"]["headers"] = validators
        spec["paths"][base + "/tasks/{task_id}"] = item_methods
        spec["paths"][base + "/debug/error"] = {
            "get": {"tags": [task_tag], "summary": "Демонстрация 403/500", "security": security,
                    "responses": {code: common_errors[code] for code in ("401", "403", "500")}}}
    return spec

@app.get("/openapi.json")
def openapi_all():
    return jsonify(openapi_spec())

@app.get("/openapi/v1.json")
def openapi_v1():
    return jsonify(openapi_spec("v1"))

@app.get("/openapi/v2.json")
def openapi_v2():
    return jsonify(openapi_spec("v2"))

@app.get("/swagger-assets/<version>/<asset>")
def swagger_local_asset(version, asset):
    if not SWAGGER_VERSION_RE.fullmatch(version) or asset not in {
        "swagger-ui-bundle.js", "swagger-ui-standalone-preset.js", "swagger-ui.css"}:
        raise ApiError(404, "Файл не найден")
    return send_from_directory(ROOT / "swagger_assets" / version, asset)

@app.get("/docs")
def swagger_docs():
    ui = request.args.get("ui", "legacy")
    
    if ui == "legacy":
        version = request.args.get("api", "v1")
        
        if version not in {"v1", "v2"}: raise ApiError(400, "Версия API должна быть v1 или v2")
        
        spec = openapi_spec(version)
        html = render_template("docs.html", spec=spec, version=version)
    else:
        version = SWAGGER_UI_VERSION if ui == "modern" else ui
        
        if not SWAGGER_VERSION_RE.fullmatch(version): raise ApiError(400, "Неверная версия Swagger UI (пример: 5.17.14)")
        
        local = ROOT / "swagger_assets" / version
        files = ("swagger-ui-bundle.js", "swagger-ui-standalone-preset.js", "swagger-ui.css")
        assets = (f"/swagger-assets/{version}" if all((local / name).is_file() for name in files)
                  else f"https://cdn.jsdelivr.net/npm/swagger-ui-dist@{version}")
        html = render_template("swagger.html", version=version, assets=assets)
    
    response = make_response(html)
    response.headers["Content-Type"] = "text/html; charset=utf-8"
    response.headers["Cache-Control"] = "no-store"
    return response

if __name__ == "__main__":
    init_db()
    cert = Path(os.getenv("TASKS_TLS_CERT", str(ROOT / "certs" / "local-server.crt")))
    key = Path(os.getenv("TASKS_TLS_KEY", str(ROOT / "certs" / "local-server.key")))
    
    if not cert.is_file() or not key.is_file():
        raise SystemExit("Создайте сертификат: python generate_cert.py --ip IP_ВАШЕГО_ПК")
    
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key)
    port = int(os.getenv("TASKS_PORT", "8443"))
    
    print(f"Flask HTTPS: https://localhost:{port}/docs")
    
    app.run(host="0.0.0.0", port=port, ssl_context=context, debug=False, threaded=True)
