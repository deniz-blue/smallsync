import importlib
import json
import sqlite3
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from referencing import Registry, Resource
from starlette.testclient import TestClient

from smallsync_server import log

SPEC = Path(__file__).resolve().parents[1]
OPENAPI = json.loads((SPEC / "openapi.json").read_text())
REGISTRY = Registry().with_resources(
    (f"schemas/{path.name}", Resource.from_contents(json.loads(path.read_text()))) for path in (SPEC / "schemas").glob("*.json")
)
NOTE = "org.example.note#0"


class Server:
    def __init__(self, client: TestClient, database: str):
        self.client = client
        self.database = database

    def answer(self, method: str, path: str, expected: int, token: str | None = "all", **request):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        response = self.client.request(method, path, headers=headers, **request)
        assert response.status_code == expected, response.text
        listed = OPENAPI["paths"][path.split("?")[0]][method.lower()]["responses"]
        documented = listed["default" if expected == 500 else str(expected)]
        if "$ref" in documented:
            documented = OPENAPI["components"]["responses"][documented["$ref"].rsplit("/", 1)[1]]
        schema = documented["content"]["application/json"]["schema"]
        Draft202012Validator(schema, registry=REGISTRY).validate(response.json())
        return response.json()

    def push(self, *entries: dict) -> list[dict]:
        return self.answer("POST", "/push", 200, json={"entries": list(entries)})["results"]

    def compact(self) -> None:
        with log.opened(self.database) as connection:
            log.compact(connection, log.now() + 1, 0)


@pytest.fixture
def server(tmp_path, monkeypatch):
    access = tmp_path / "access.json"
    access.write_text(json.dumps({"tokens": {"all": ["read:*", "write:*"], "reader": ["read:*"]}}))
    database = str(tmp_path / "store.db")
    monkeypatch.setenv("SMALLSYNC_ACCESS", str(access))
    monkeypatch.setenv("SMALLSYNC_DB", database)
    monkeypatch.setenv("SMALLSYNC_MAX_BODY", "2048")
    app = importlib.reload(importlib.import_module("smallsync_server.app"))
    with TestClient(app.app, raise_server_exceptions=False) as client:
        yield Server(client, database)


def entry(op: str, record: str, **rest) -> dict:
    return {"op": op, "type": NOTE, "id": record, **rest}


def test_the_answers_match_the_spec(server):
    server.push(entry("set", "a", value=1), entry("delete", "nothing"))
    server.answer("GET", "/", 200)
    server.answer("GET", "/pull", 200)
    server.answer("GET", "/pull?since=soon", 400)
    server.answer("GET", "/pull", 401, token="unknown")
    server.answer("POST", "/push", 403, token="reader", json={"entries": [entry("set", "a", value=1)]})
    server.answer("POST", "/push", 413, json={"entries": [entry("set", "a", value="x" * 4096)]})


def test_a_record_can_be_set_after_its_compacted_delete(server):
    server.push(entry("set", "a", value=1), entry("delete", "a"))
    server.compact()

    assert server.push(entry("set", "a", value=2)) == [{"seq": 3}]


def test_a_retried_push_is_not_applied_again_after_compaction(server):
    first = entry("set", "a", value=1, key="first")
    server.push(first)
    server.push(entry("set", "a", value=2))
    server.compact()

    assert server.push(first) == [{"seq": 1}]
    assert [pulled["value"] for pulled in server.answer("GET", "/pull", 200)["entries"]] == [2]


def test_a_store_from_before_remembered_keys_keeps_them(tmp_path):
    database = str(tmp_path / "old.db")
    with sqlite3.connect(database) as old:
        old.execute(
            "CREATE TABLE log (seq INTEGER PRIMARY KEY AUTOINCREMENT, op TEXT NOT NULL,"
            " type TEXT NOT NULL, id TEXT NOT NULL, at INTEGER NOT NULL, value TEXT, key TEXT UNIQUE)"
        )
        old.execute("INSERT INTO log VALUES (1, 'set', ?, 'a', 1, '1', 'first')", (NOTE,))
    old.close()

    log.create(database)

    with log.opened(database) as connection:
        assert connection.execute("SELECT key, seq FROM pushed_keys").fetchall() == [("first", 1)]


def test_a_failure_is_answered_as_internal(server):
    with sqlite3.connect(server.database) as broken:
        broken.execute("INSERT INTO log (op, type, id, at, value) VALUES ('set', ?, 'a', 1, 'not json')", (NOTE,))
    broken.close()

    assert server.answer("GET", "/pull", 500)["error"] == "internal"


def test_a_number_too_big_to_be_a_seq_is_invalid(server):
    server.answer("GET", "/pull?since=99999999999999999999", 400)


def test_other_origins_can_read_the_headers(server):
    response = server.client.get("/pull", headers={"Origin": "https://app.example"})

    exposed = response.headers.get("access-control-expose-headers", "").lower()
    assert "www-authenticate" in exposed and "retry-after" in exposed


def test_a_patch_test_compares_values_as_json_patch_does(server):
    def outcome(op: str, value) -> str:
        return server.push(entry(op, "a", value=value))[0].get("error", "appended")

    def test(path: str, value) -> dict:
        return {"op": "test", "path": path, "value": value}

    assert outcome("set", {"n": 1, "list": [1, {"x": 2.0}], "big": 9007199254740993}) == "appended"
    equal = [test("/n", 1.0), test("/list", [1.0, {"x": 2}])]
    assert outcome("patch", equal) == "appended"
    for unequal in [
        test("/n", True),
        test("/n", "1"),
        test("/list", [True, {"x": 2}]),
        test("/list", [1, {"x": 2, "y": 0}]),
        test("/big", 9007199254740992.0),
        test("/nothing", None),
        test("/list/5", 1),
        test("/n/deeper", 1),
    ]:
        assert outcome("patch", [unequal]) == "test-failed", unequal


def test_a_push_of_the_wrong_shape_is_refused(server):
    for body in [
        [[entry("set", "a", value=1)]],
        {"entries": [["k", "set", NOTE, "a", 1]]},
        {"entries": [entry("patch", "a", value=[["add", "/x", 1]])]},
        {"entries": [entry("set", "a", value=1, key=None)]},
        {"entries": [entry({"set": None}, "a", value=1)]},
    ]:
        server.answer("POST", "/push", 400, json=body)
