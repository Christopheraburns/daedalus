"""The helios built-in pack, and the pack features it needed: a declared input schema and description.

The Helios tests need helios-serve in this Python (see README "Helios semantic models") and skip
without it; they build Helios's own DuckDB sample, so no warehouse or network is involved.
"""
import json
import os
import subprocess
import sys

import pytest
from starlette.testclient import TestClient

from factory import packs
from factory.compiler import compile_bundle
from factory.contracts import ToolSpec
from factory.executor import build_app
from factory.gateway import KEY_HEADER, candidate, rpc
from factory.providers import server_environment
from factory.settings import Settings

KEY = "k" * 32
TOOLS = ["compile_query", "describe", "describe_model", "list_models", "run_query", "search_semantics"]
QUESTION = {"metrics": ["store_sales_revenue"], "dimensions": ["tpcds.store.s_state"], "filters": [{"column": "tpcds.date_dim.d_year", "op": "=", "value": 2002}], "limit": 3}
gateway = pytest.mark.skipif(not os.path.exists("/opt/mcp-factory/bin/agentgateway"), reason="agentgateway binary required")
SCHEMA = {"type": "object", "properties": {"names": {"type": "array", "items": {"type": "string"}}, "options": {"type": "object"}, "limit": {"type": "integer"}}, "required": ["names"], "additionalProperties": False}
SOURCE = f'''"""A pack whose tool takes a list."""
from factory.packs import ToolContext, pack_tool


@pack_tool(input_schema={SCHEMA!r}, description="Join the names.")
def join(ctx: ToolContext, **arguments) -> dict:
    return {{"joined": ",".join(arguments["names"]), "limit": arguments.get("limit")}}
'''


def helios_tool(name):
    return {"id": name, "revision": 1, "spec": ToolSpec(name=name, description=f"{name} tool", kind="python", pack="helios", function=name).model_dump()}


def bundle_of(names=TOOLS):
    return compile_bundle([helios_tool(n) for n in names], {}, [])


def test_a_pack_tool_can_declare_its_input_schema(tmp_path):
    (tmp_path / "lists.py").write_text(SOURCE)
    module = packs.load("lists", [tmp_path])   # from a file, as the inspection subprocess reads a pack
    described = packs.describe_module(module)["tools"][0]
    assert described["input_schema"] == SCHEMA and described["description"] == "Join the names."
    assert described["parameters"] == [{"name": "names", "type": "array", "required": True}, {"name": "options", "type": "object", "required": False}, {"name": "limit", "type": "integer", "required": False}]
    assert packs.tool_input_schema(described) == SCHEMA
    # A tool that declares nothing keeps the schema built from its scalar parameters.
    echo = packs.builtin_tool_info("demo", "echo")
    assert "input_schema" not in echo and packs.tool_input_schema(echo)["properties"] == {"text": {"type": "string"}}
    tool = {"id": "join", "revision": 1, "spec": ToolSpec(name="join", description="Join names.", kind="python", pack="lists", function="join").model_dump()}
    bundle = compile_bundle([tool], {}, [], resolver=lambda pack, function: packs.find_tool(packs.describe_module(module), pack, function), pack_sources={"lists": SOURCE})
    assert bundle["python_tools"][0]["input_schema"] == SCHEMA
    client = TestClient(build_app(bundle, KEY))
    assert client.post("/tools/join", headers={KEY_HEADER: KEY}, json={"names": ["a", "b"], "limit": 2}).json() == {"joined": "a,b", "limit": 2}
    assert client.post("/tools/join", headers={KEY_HEADER: KEY}, json={"names": "a"}).status_code == 422
    assert client.post("/tools/join", headers={KEY_HEADER: KEY}, json={"names": ["a"], "other": 1}).status_code == 422
    for bad in ({"type": "array"}, {"type": "object", "properties": []}, {"type": "object", "properties": {}, "required": ["missing"]}, {"type": "object", "properties": {"x": {"description": "y" * 21000}}}):
        with pytest.raises(TypeError):
            packs.pack_tool(input_schema=bad)(lambda ctx, **arguments: {})
    with pytest.raises(TypeError, match="str, int, float or bool"):
        packs.pack_tool()(_takes_a_list)


def _takes_a_list(ctx, names: list) -> dict:
    """A list parameter without a declared schema is refused."""
    return {}


def test_pack_settings_reach_a_deployed_server_and_pack_sites_are_added(tmp_path):
    environment = server_environment({"environment": {}}, {"FACTORY_PACK_HELIOS_CONFIG": "/x/helios.toml", "FACTORY_SECRET_A": "s", "FACTORY_ADMINISTRATOR_TOKEN": "no", "HOME": "/h"})
    assert environment["FACTORY_PACK_HELIOS_CONFIG"] == "/x/helios.toml" and environment["FACTORY_SECRET_A"] == "s" and "FACTORY_ADMINISTRATOR_TOKEN" not in environment and "HOME" not in environment
    site = tmp_path / "site"
    site.mkdir()
    try:
        assert packs.add_pack_sites({"FACTORY_PACK_SITE": os.pathsep.join([str(site), str(tmp_path / "missing")])}) == [str(site)]
        assert sys.path[-1] == str(site) and packs.add_pack_sites({"FACTORY_PACK_SITE": str(site)}) == []
        sys.path.remove(str(site))
        # ~ and $HOME are expanded (Workbench passes them through literally), and quotes are dropped.
        os.environ["FACTORY_TEST_HOME"] = str(tmp_path)
        assert packs.add_pack_sites({"FACTORY_PACK_SITE": ' "$FACTORY_TEST_HOME/site" '}) == [str(site)]
    finally:
        os.environ.pop("FACTORY_TEST_HOME", None)
        if str(site) in sys.path:
            sys.path.remove(str(site))


def test_the_helios_pack_is_listed_without_helios(tmp_path):
    # In a Python without Helios the pack imports, offers no tools and says why.
    code = "import sys; sys.modules['helios_serve'] = None\nfrom factory import packs\ninfo = packs.builtin_info('helios')\nprint(len(info['tools']), 'Not available here' in info['description'], 'FACTORY_PACK_SITE' in (info['error'] or ''))"
    env = {k: v for k, v in os.environ.items() if k != "FACTORY_PACK_SITE"}
    assert subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, check=True).stdout.split() == ["0", "True", "True"]


@pytest.fixture(scope="module")
def sample(tmp_path_factory):
    """Helios's sample: a helios.toml, a DuckDB TPC-DS star and its published model `tpcds`."""
    pytest.importorskip("helios_serve", reason="needs helios-serve (README: Helios semantic models)")
    pytest.importorskip("duckdb", reason="Helios's sample needs duckdb")
    directory = tmp_path_factory.mktemp("helios-sample")
    # The helios command runs outside factory.packs, so a pack site (FACTORY_PACK_SITE) is handed to it as PYTHONPATH.
    path = os.pathsep.join(filter(None, [os.environ.get("PYTHONPATH"), os.environ.get("FACTORY_PACK_SITE")]))
    subprocess.run([sys.executable, "-m", "helios_cortex.cli", "init", "--sample"], cwd=directory, check=True, capture_output=True, env={**os.environ, "PYTHONPATH": path})
    return directory / "helios.toml"


@pytest.fixture
def helios(sample, monkeypatch):
    from factory.packs import helios as pack

    monkeypatch.setenv(pack.CONFIG, str(sample))
    monkeypatch.delenv(pack.SERVICE_QUERIES, raising=False)
    monkeypatch.setattr(pack, "_stores", None)
    yield pack
    pack._stores = None


def call(client, name, **arguments):
    response = client.post(f"/tools/{name}", headers={KEY_HEADER: KEY}, json=arguments)
    return response.status_code, response.json()


def test_helios_tools_come_from_helios_registry(helios):
    from helios_serve import load_registry

    registry = load_registry()
    info = packs.builtin_info("helios")
    assert sorted(t["function"] for t in info["tools"]) == sorted(registry) and set(TOOLS) <= set(registry)
    assert info["error"] is None and info["probe"] is None and all(t["effect"] == "read" and not t["requires_connection"] for t in info["tools"])
    run = packs.builtin_tool_info("helios", "run_query")
    assert run["input_schema"] == registry["run_query"].input_schema and run["description"] == registry["run_query"].description
    assert {"name": "metrics", "type": "array", "required": True} in run["parameters"]
    assert next(t for t in bundle_of()["python_tools"] if t["name"] == "run_query")["input_schema"] == registry["run_query"].input_schema


def test_helios_answers_from_the_published_model(helios, monkeypatch):
    client = TestClient(build_app(bundle_of(), KEY))
    assert call(client, "list_models") == (200, {"models": [{"name": "tpcds", "status": "published"}]})
    status, found = call(client, "search_semantics", question="store sales profit", limit=3)
    assert status == 200 and "store_sales_profit" in [m["name"] for m in found["matches"]]
    status, compiled = call(client, "compile_query", **QUESTION)
    assert status == 200 and "2002" in compiled["sql"] and "error" not in compiled
    # The sample's connection is in service mode: without the operator's say-so, Helios runs no caller's query on it.
    assert call(client, "run_query", **QUESTION)[1]["error"] == "data_authorization_denied"
    assert call(client, "run_query", metrics="store_sales_revenue")[0] == 422           # the schema is enforced before Helios is called
    assert call(client, "run_query", metrics=["store_sales_revenue"], sql="select 1")[0] == 422
    monkeypatch.setenv(helios.SERVICE_QUERIES, "allow")
    monkeypatch.setattr(helios, "_stores", None)
    client = TestClient(build_app(bundle_of(), KEY))
    status, answer = call(client, "run_query", **QUESTION)
    assert status == 200 and "error" not in answer and len(answer["rows"]) == 3 and "store_sales" in answer["sql"]
    json.dumps(answer)   # decimals and dates arrive as JSON
    assert call(client, "run_query", metrics=["store_sales_profitt"])[1]["error"] == "invalid_semantic_query"


def test_helios_runs_as_the_verified_caller(helios, monkeypatch):
    seen = []
    from helios_serve import load_registry

    entry = load_registry()["list_models"]
    monkeypatch.setattr(helios, "list_models", helios._tool(type(entry)(entry.name, entry.description, entry.input_schema, entry.effect, lambda caller, stores: seen.append(caller) or {"models": []})))
    client = TestClient(build_app(bundle_of(["list_models"]), KEY, default_user="development"))
    from factory.gateway import TOKEN_HEADER, USER_HEADER

    assert client.post("/tools/list_models", headers={KEY_HEADER: KEY, USER_HEADER: "alice", TOKEN_HEADER: "Bearer t0ken"}, json={}).json() == {"models": []}
    assert client.post("/tools/list_models", headers={KEY_HEADER: KEY}, json={}).status_code == 200
    assert [(c.username, c.token) for c in seen] == [("alice", "t0ken"), ("development", None)]


def test_helios_connection_passwords_come_from_daedalus_secrets(helios, monkeypatch):
    environ = {"FACTORY_SECRET_HELIOS_LAKE_PASSWORD": "pw", "FACTORY_SECRET_HELIOS__PASSWORD": "x", "FACTORY_SECRET_HELIOS_PASSWORD": "x", "FACTORY_SECRET_HELIOS_EMPTY_PASSWORD": "", "FACTORY_SECRET_S3": "k:s"}
    assert helios.connection_secrets(environ) == {"HELIOS_CONNECTIONS__LAKE__PASSWORD": "pw"}
    # Helios's own variable wins; the secret fills it in only when it is unset.
    seen = {}
    monkeypatch.setattr("helios_cortex.settings.load_settings", lambda profile, config: seen.update(a=os.environ.get("HELIOS_CONNECTIONS__A__PASSWORD"), b=os.environ.get("HELIOS_CONNECTIONS__B__PASSWORD")) or 1 / 0)
    monkeypatch.setenv("HELIOS_CONNECTIONS__B__PASSWORD", "helios-own")
    monkeypatch.delenv("HELIOS_CONNECTIONS__A__PASSWORD", raising=False)
    try:
        with pytest.raises(ZeroDivisionError):
            helios.build_stores({"FACTORY_SECRET_HELIOS_A_PASSWORD": "from-daedalus", "FACTORY_SECRET_HELIOS_B_PASSWORD": "ignored"})
        assert seen == {"a": "from-daedalus", "b": "helios-own"}
    finally:
        os.environ.pop("HELIOS_CONNECTIONS__A__PASSWORD", None)


def test_helios_configuration_problems_are_the_tools_error(helios, monkeypatch, tmp_path):
    monkeypatch.setenv(helios.CONFIG, str(tmp_path / "missing.toml"))
    status, body = call(TestClient(build_app(bundle_of(["list_models"]), KEY)), "list_models")
    assert status == 422 and helios.CONFIG in body["error"] and str(tmp_path) not in body["error"]


@gateway
def test_helios_is_served_through_the_gateway(helios, monkeypatch):
    monkeypatch.setenv(helios.SERVICE_QUERIES, "allow")
    with candidate(bundle_of(), Settings()) as (url, token, tools):
        assert [t["name"] for t in tools] == TOOLS
        run = next(t for t in tools if t["name"] == "run_query")
        body = run["inputSchema"]["properties"]["body"]   # agentgateway nests JSON request bodies under "body"
        assert body["required"] == ["metrics"] and body["properties"]["filters"]["type"] == "array" and run["description"] == "run_query tool"
        result = rpc(url, token, "tools/call", {"name": "run_query", "arguments": {"body": QUESTION}})
        answer = result.get("structuredContent") or json.loads(result["content"][0]["text"])
        assert "error" not in answer and len(answer["rows"]) == 3
        listed = rpc(url, token, "tools/call", {"name": "list_models", "arguments": {}})
        assert (listed.get("structuredContent") or json.loads(listed["content"][0]["text"]))["models"][0]["name"] == "tpcds"
