"""The trino_sql seed pack against the Trino fake: catalogs, schemas, tables, describe, counts and read-only queries
with paging, truncation and cancellation; the read-only guard; Basic authentication and impersonation; the Presto
header variant; a project pack that imports the pack's run() helper; and a Builder connection check with the probe."""
import os
import textwrap

import httpx
import pytest

from factory import packs, packstore
from factory.compiler import compile_bundle
from factory.contracts import ToolSpec
from factory.gateway import KEY_HEADER, USER_HEADER, start_executor, stop_process

gateway = pytest.mark.skipif(not os.path.exists("/opt/mcp-factory/bin/agentgateway"), reason="agentgateway binary required")
MOCK = "http://mock-api:8080"
PACK = "trino_sql"
SOURCE = packs.seed_source(PACK)
INFO = packstore.described(PACK, "seed", SOURCE, packs.inspect_source(PACK, SOURCE))
FUNCTIONS = [t["function"] for t in INFO["tools"]]
HORUS = {"catalog": "iceberg", "schema": "horus_dev"}
BASE = {"base_url": MOCK, "protocol": "rest", "proxy_principal": "", "keytab_ref": "", "doas_parameter": "doAs"}
CONNECTIONS = {
    "trino": {**BASE, "name": "Trino", "auth_mode": "basic", "secret_ref": "FACTORY_SECRET_TRINO"},
    "anonymous": {**BASE, "name": "Trino open", "auth_mode": "none", "secret_ref": ""},
}
DEMO_PACK = "horus_demo"
DEMO_SOURCE = textwrap.dedent('''
    """A project pack written in the Builder: one purpose-built tool on top of trino_sql."""
    from factory.packs import ToolContext, pack_tool
    from factory.seedpacks.trino_sql import records, run

    PROTOCOL = "rest"

    @pack_tool(effect="read", requires_connection=True)
    def vessels_recent(ctx: ToolContext, minutes: int = 60, limit: int = 50) -> dict:
        """The vessels observed in the last N minutes, newest report per vessel."""
        sql = f"""SELECT asset_id, display_name, asset_subtype, MAX(event_time) AS last_seen, COUNT(*) AS reports
                  FROM events_iceberg WHERE asset_type = 'VESSEL' AND event_time >= now() - interval '{int(minutes)}' minute
                  GROUP BY asset_id, display_name, asset_subtype ORDER BY last_seen DESC"""
        columns, rows, truncated = run(ctx, sql, limit=limit, catalog="iceberg", schema="horus_dev")
        return {"minutes": minutes, "vessels": records(columns, rows), "count": len(rows), "truncated": truncated}
''')
DEMO_INFO = packstore.described(DEMO_PACK, "project", DEMO_SOURCE, packs.inspect_source(DEMO_PACK, DEMO_SOURCE))


def trino_tool(name, function, connection="trino", config=None, pack=PACK):
    spec = ToolSpec(name=name, description=f"{function} on Trino", kind="python", pack=pack, function=function, connection_id=connection, effect="read", config=HORUS if config is None else config).model_dump()
    return {"id": name, "revision": 1, "spec": spec}


@pytest.fixture(scope="module")
def executor(tmp_path_factory):
    os.environ["FACTORY_SECRET_TRINO"] = "horus:horus-secret"
    tools = [trino_tool(f, f) for f in FUNCTIONS]
    tools += [trino_tool("no_scope", "list_tables", config={"catalog": "iceberg"}), trino_tool("tiny", "query", config={**HORUS, "max_rows": 120}), trino_tool("impersonate", "list_catalogs", config={**HORUS, "user": "alice"}),
        trino_tool("presto", "list_catalogs", config={**HORUS, "header_prefix": "Presto"}), trino_tool("unsigned", "list_catalogs", "anonymous"), trino_tool("bad_prefix", "list_catalogs", config={**HORUS, "prefix": "/nowhere"}),
        trino_tool("vessels_recent", "vessels_recent", config={}, pack=DEMO_PACK)]
    bundle = compile_bundle(tools, CONNECTIONS, [MOCK], packstore.lookup({PACK: INFO, DEMO_PACK: DEMO_INFO}), {PACK: SOURCE, DEMO_PACK: DEMO_SOURCE})
    running = start_executor(bundle, tmp_path_factory.mktemp("executor"))
    try:
        yield running
    finally:
        stop_process(running.process)
        os.environ.pop("FACTORY_SECRET_TRINO", None)


def call(executor, tool, **arguments):
    response = httpx.post(f"http://127.0.0.1:{executor.port}/tools/{tool}", headers={KEY_HEADER: executor.key, USER_HEADER: "alice"}, json=arguments, timeout=60)
    return response.status_code, response.json()


def ok(executor, tool, **arguments):
    status, payload = call(executor, tool, **arguments)
    assert status == 200, payload
    return payload


def error(executor, tool, **arguments):
    status, payload = call(executor, tool, **arguments)
    assert status >= 400 and "error" in payload, payload
    return payload["error"]


def test_the_seed_declares_six_read_tools_and_a_project_pack_can_import_it():
    assert INFO["error"] is None and INFO["protocol"] == "rest" and len(INFO["tools"]) == 6
    assert all(t["effect"] == "read" for t in INFO["tools"]) and INFO["probe"]["function"] == "probe"
    assert DEMO_INFO["error"] is None and [t["function"] for t in DEMO_INFO["tools"]] == ["vessels_recent"]


@gateway
def test_catalogue_navigation(executor):
    assert ok(executor, "list_catalogs") == {"catalogs": ["iceberg", "system"], "count": 2}
    assert ok(executor, "list_schemas") == {"catalog": "iceberg", "schemas": ["horus_dev", "information_schema"], "count": 2}
    assert ok(executor, "list_schemas", catalog="system")["schemas"] == ["information_schema", "runtime"]
    assert "not found" in error(executor, "list_schemas", catalog="hive")
    assert ok(executor, "list_tables") == {"catalog": "iceberg", "schema": "horus_dev", "tables": ["alerts_iceberg", "events_iceberg"], "count": 2}
    assert ok(executor, "list_tables", name_contains="event")["tables"] == ["events_iceberg"]
    assert ok(executor, "list_tables", catalog="system", schema="runtime")["tables"] == ["nodes", "queries"]
    assert "does not exist" in error(executor, "list_tables", schema="nope")
    assert "Pass schema" in error(executor, "no_scope")
    assert "plain identifier" in error(executor, "list_tables", schema="a;b")
    described = ok(executor, "describe_table", table="events_iceberg")
    assert described["table"] == "iceberg.horus_dev.events_iceberg" and described["count"] == 19
    assert described["columns"][0] == {"name": "event_id", "type": "varchar", "comment": "feed id, provider-prefixed"} and described["columns"][12] == {"name": "event_time", "type": "timestamp(6)", "comment": "when the source observed it, UTC"}
    assert ok(executor, "describe_table", table="iceberg.horus_dev.alerts_iceberg")["columns"][1] == {"name": "alert_type", "type": "varchar"}
    assert "does not exist" in error(executor, "describe_table", table="missing")
    assert "name, schema.name" in error(executor, "describe_table", table="a.b.c.d")


@gateway
def test_queries_counts_and_the_read_only_guard(executor):
    assert ok(executor, "count_rows", table="events_iceberg") == {"table": "iceberg.horus_dev.events_iceberg", "rows": 135}
    assert ok(executor, "count_rows", table="events_iceberg", where="asset_type = 'VESSEL'") == {"table": "iceberg.horus_dev.events_iceberg", "rows": 78, "where": "asset_type = 'VESSEL'"}
    by_type = ok(executor, "query", sql="SELECT asset_type, count(*) AS n FROM iceberg.horus_dev.events_iceberg GROUP BY asset_type ORDER BY n DESC")
    assert by_type["columns"] == [{"name": "asset_type", "type": "varchar"}, {"name": "n", "type": "bigint"}] and not by_type["truncated"]
    assert by_type["rows"] == [{"asset_type": "VESSEL", "n": 78}, {"asset_type": "FLIGHT", "n": 52}, {"asset_type": "SEISMIC", "n": 3}, {"asset_type": "FIRE", "n": 2}]
    recent = ok(executor, "query", sql="SELECT display_name, lat, lon FROM events_iceberg WHERE asset_type = 'SEISMIC' AND event_time >= now() - interval '1' hour ORDER BY event_time DESC; ")
    assert [r["display_name"] for r in recent["rows"]] == ["M 5.0 - Gulf of Oman", "M 3.1 - Gulf of Oman"] and recent["row_count"] == 2
    paged = ok(executor, "query", sql="-- every vessel report\nSELECT asset_id, event_time FROM events_iceberg WHERE asset_type = 'VESSEL' ORDER BY event_time", limit=200)
    assert paged["row_count"] == 78 and not paged["truncated"]  # two pages of 50 from the fake, stitched together
    runaway = "SELECT a.event_id FROM events_iceberg a, events_iceberg b"  # 135 x 135 rows
    capped = ok(executor, "query", sql=runaway, limit=1000)
    assert capped["row_count"] == 200 and capped["truncated"] and "first 200 rows" in capped["note"]  # the pack's max_rows wins over limit
    tiny = ok(executor, "tiny", sql=runaway, limit=1000)
    assert tiny["row_count"] == 120 and tiny["truncated"]
    cancelled = [q for q in httpx.get(f"{MOCK}/fixture/trino/queries").json() if q["cancelled"]]
    assert len(cancelled) >= 2 and all(q["rows"] == 135 * 135 for q in cancelled)  # the runaway statements were cancelled past the cap
    assert ok(executor, "query", sql="SELECT 1 AS one") == {"columns": [{"name": "one", "type": "bigint"}], "rows": [{"one": 1}], "row_count": 1, "truncated": False}
    assert "SYNTAX_ERROR" in error(executor, "query", sql="SELECT FROM WHERE")
    assert "does not exist" in error(executor, "query", sql="SELECT * FROM missing_table")
    assert "read-only" in error(executor, "query", sql="DELETE FROM events_iceberg")
    assert "read-only" in error(executor, "query", sql="INSERT INTO events_iceberg VALUES (1)")
    assert "one statement" in error(executor, "query", sql="SELECT 1; SELECT 2")
    assert "one statement" not in error(executor, "query", sql="SELECT 'a;b' AS text FROM missing_table")  # a semicolon inside a literal is fine
    assert "empty" in error(executor, "query", sql="-- nothing\n")
    assert "at least 1" in error(executor, "query", sql="SELECT 1", limit=0)
    assert ok(executor, "query", sql="EXPLAIN SELECT 1")["row_count"] >= 1  # EXPLAIN is read-only


@gateway
def test_authentication_variants(executor):
    assert ok(executor, "presto")["catalogs"] == ["iceberg", "system"]
    assert "cannot impersonate user alice" in error(executor, "impersonate")
    assert "credentials" in error(executor, "unsigned")
    assert "No Trino statement endpoint" in error(executor, "bad_prefix")
    assert all(q["user"] == "horus" for q in httpx.get(f"{MOCK}/fixture/trino/queries").json())


@gateway
def test_a_project_pack_builds_on_the_seed(executor):
    vessels = ok(executor, "vessels_recent", minutes=30)
    assert vessels["count"] == 6 and not vessels["truncated"] and vessels["vessels"][0]["reports"] == 4
    assert sorted(v["display_name"] for v in vessels["vessels"]) == ["AL SHAMAL", "ATLANTIC WAVE", "GULF PIONEER", "NORTHERN STAR", "OCEAN HARMONY", "PACIFIC TRADER"]
    assert ok(executor, "vessels_recent", minutes=30, limit=2)["truncated"] is True


@gateway
def test_the_builder_checks_the_connection_with_the_packs_probe(registry, monkeypatch):
    client, _, _ = registry
    monkeypatch.setenv("FACTORY_SECRET_TRINO", "horus:horus-secret")
    assert client.put(f"/api/packs/{PACK}/enabled", json={"enabled": True}).status_code == 200
    assert client.post("/api/policies/origins", json={"origin": MOCK, "description": "Fixture"}).status_code == 201
    connection = client.post("/api/connections", json={"name": "Trino", "base_url": MOCK, "protocol": "rest", "auth_mode": "basic", "secret_ref": "FACTORY_SECRET_TRINO"}).json()
    tool = client.post("/api/tools", json={"name": "lake_query", "description": "Run read-only SQL on the lake.", "kind": "python", "pack": PACK, "function": "query", "connection_id": connection["id"], "config": HORUS})
    assert tool.status_code == 201, tool.text
    connection = next(c for c in client.get("/api/workspace").json()["connections"] if c["id"] == connection["id"])
    checked = client.post(f"/api/connections/{connection['id']}/check", headers={"If-Match": str(connection["revision"])}).json()
    assert checked["probe_summary"]["success"] and checked["probe_summary"]["pack"] == PACK, checked
    assert checked["probe_summary"]["message"] == "Trino answered as horus: 2 catalogs: iceberg, system"
    result = client.post(f"/api/tools/{tool.json()['id']}/test", headers={"If-Match": "1"}, json={"arguments": {"body": {"sql": "SELECT count(*) AS n FROM events_iceberg WHERE asset_type = 'FIRE'"}}}).json()
    assert result["success"], result
    assert result["result"]["structuredContent"]["rows"] == [{"n": 2}]
