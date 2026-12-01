"""Read-only SQL over Trino: the catalogs, schemas and tables a warehouse exposes, a table's columns, row counts, and
one SELECT at a time with a row cap. Trino's client protocol is plain HTTP, so this works against any Trino or
Presto coordinator, including a Cloudera Data Warehouse Trino virtual warehouse (Basic authentication with the
workload user). Ranger stays the security boundary; the statement check here only prevents accidents. Other packs
build on it: `from factory.seedpacks.trino_sql import run` gives a project pack a one-line query path."""
import os
import re
import time
from urllib.parse import urlsplit

from factory.packs import ToolContext, pack_probe, pack_tool

PROTOCOL = "rest"

# Tool configuration (inspector → Configuration JSON), all optional:
#   catalog         default catalog for unqualified names, for example "iceberg"
#   schema          default schema, for example "horus_dev"
#   max_rows        default 200, the most rows one query returns (a LIMIT in the SQL still applies first)
#   timeout_seconds default 60, how long one statement may run before the pack cancels it
#   prefix          path in front of /v1/statement when a gateway fronts the coordinator, default ""
#   user            the X-Trino-User to send; default: the Basic account's user, else the calling user
#   header_prefix   "Trino" (default) or "Presto" for coordinators older than Trino 351
# Authentication is the connection's: basic (a workload or LDAP account over HTTPS), forward-token (a JWT the
# coordinator trusts) or none. Trino runs every statement as that user, and Ranger filters what it may read.
DEFAULTS = {"catalog": "", "schema": "", "max_rows": 200, "timeout_seconds": 60, "prefix": "", "user": "", "header_prefix": "Trino"}
IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")
READ_ONLY = ("SELECT", "WITH", "SHOW", "DESCRIBE", "DESC", "EXPLAIN", "VALUES")
PAGE_RETRIES = 5
ABSOLUTE_MAX_ROWS = 5000


def setting(ctx, key):
    return ctx.config.get(key, DEFAULTS[key])


def identifier(value, what):
    value = (value or "").strip()
    if not IDENTIFIER.match(value):
        raise ValueError(f"{what} must be a plain identifier (letters, digits and underscores)")
    return value


def quoted(value):
    return '"' + value.replace('"', '""') + '"'


def scope(ctx, catalog, schema, need_schema=True):
    catalog = (catalog or "").strip() or str(setting(ctx, "catalog")).strip()
    schema = (schema or "").strip() or str(setting(ctx, "schema")).strip()
    if not catalog:
        raise ValueError("Pass catalog or set it in the tool configuration; list_catalogs shows the names")
    if need_schema and not schema:
        raise ValueError("Pass schema or set it in the tool configuration; list_schemas shows the names")
    return identifier(catalog, "catalog"), (identifier(schema, "schema") if schema else "")


def qualified(ctx, table, schema, catalog):
    parts = [p for p in (table or "").strip().split(".") if p]
    if not parts or len(parts) > 3:
        raise ValueError("table must be a name, schema.name or catalog.schema.name")
    table = parts[-1]
    if len(parts) == 3:
        catalog, schema = parts[0], parts[1]
    elif len(parts) == 2:
        schema = parts[0]
    catalog, schema = scope(ctx, catalog, schema)
    return f"{quoted(catalog)}.{quoted(schema)}.{quoted(identifier(table, 'table'))}", f"{catalog}.{schema}.{table}"


def read_only(sql):
    """One read-only statement: leading comments stripped, a trailing semicolon allowed, nothing after it."""
    text = (sql or "").strip()
    while True:
        if text.startswith("--"):
            text = text.split("\n", 1)[1].strip() if "\n" in text else ""
        elif text.startswith("/*") and "*/" in text:
            text = text.split("*/", 1)[1].strip()
        else:
            break
    text = text.rstrip(";").strip()
    if not text:
        raise ValueError("sql is empty")
    quote = None
    for char in text:
        if quote:
            if char == quote:
                quote = None
        elif char in ("'", '"'):
            quote = char
        elif char == ";":
            raise ValueError("Run one statement at a time")
    first = re.split(r"[\s(]", text, 1)[0].upper()
    if first not in READ_ONLY:
        raise ValueError("Only read-only statements run here: SELECT, WITH, SHOW, DESCRIBE, EXPLAIN or VALUES")
    return text


def trino_user(ctx):
    user = str(setting(ctx, "user")).strip()
    if user:
        return user
    if ctx.connection.get("auth_mode") == "basic":
        value = os.environ.get(ctx.connection.get("secret_ref", ""), "")
        if ":" in value:
            return value.split(":", 1)[0]
    return ctx.caller.username


def cap(ctx, limit):
    configured = int(setting(ctx, "max_rows"))
    wanted = configured if limit is None else int(limit)
    return max(1, min(wanted, configured, ABSOLUTE_MAX_ROWS))


def error_text(payload):
    error = payload.get("error") or {}
    name, message = error.get("errorName") or "error", error.get("message") or "no detail"
    if name == "PERMISSION_DENIED" or "Access Denied" in message:
        return f"Trino refused the statement: {message} (a Ranger policy decides what this user may read)"
    return f"Trino {name}: {message}"


def decode(ctx, response, url):
    is_json = response.headers.get("content-type", "").startswith("application/json")
    body = None
    if is_json and response.content:
        try:
            body = response.json()
        except ValueError:
            body = None
    if response.status_code == 401:
        raise ValueError("Trino rejected the connection's credentials (HTTP 401): check the workload user and password in the FACTORY_SECRET value")
    if response.status_code == 403:
        raise ValueError("Trino refused the request: " + ((body or {}).get("error") or {}).get("message", (body or {}).get("message", "the user may not run statements")) if body else "Trino refused the request (HTTP 403)")
    if response.status_code in (404, 405) and not (isinstance(body, dict) and body.get("error")):
        raise ValueError(f"No Trino statement endpoint at {url}; check the connection's base URL and the prefix in the tool configuration")
    if response.status_code >= 400:
        raise ValueError(f"Trino error {response.status_code}: {(body or {}).get('message') if isinstance(body, dict) else response.text[:200]}")
    if body is None:
        raise ValueError("Trino returned a response that is not JSON; check the connection's base URL and the prefix in the tool configuration")
    if body.get("error"):
        raise ValueError(error_text(body))
    return body


def page_path(next_uri):
    parts = urlsplit(next_uri)
    return parts.path + ("?" + parts.query if parts.query else "")


def run(ctx, sql, limit=None, catalog="", schema=""):
    """Run one read-only statement and return (columns, rows, truncated): columns as [{name, type}], rows as lists.
    Rows stop at the cap and the statement is cancelled, so a runaway SELECT never floods the executor."""
    statement = read_only(sql)
    size = cap(ctx, limit)
    prefix = str(setting(ctx, "header_prefix")).strip() or "Trino"
    headers = {f"X-{prefix}-User": trino_user(ctx), f"X-{prefix}-Source": "daedalus", "Content-Type": "text/plain"}
    catalog = (catalog or "").strip() or str(setting(ctx, "catalog")).strip()
    schema = (schema or "").strip() or str(setting(ctx, "schema")).strip()
    if catalog:
        headers[f"X-{prefix}-Catalog"] = identifier(catalog, "catalog")
    if schema:
        headers[f"X-{prefix}-Schema"] = identifier(schema, "schema")
    url = str(setting(ctx, "prefix")).rstrip("/") + "/v1/statement"
    deadline = time.monotonic() + float(setting(ctx, "timeout_seconds"))
    columns, rows = None, []
    with ctx.client(timeout=30.0) as client:
        body = decode(ctx, client.post(url, content=statement.encode("utf-8"), headers=headers), url)
        while True:
            if columns is None and body.get("columns"):
                columns = [{"name": c.get("name"), "type": c.get("type")} for c in body["columns"]]
            rows.extend(body.get("data") or [])
            next_uri = body.get("nextUri")
            if not next_uri:
                break
            path = page_path(next_uri)
            if len(rows) > size or time.monotonic() > deadline:
                try:
                    client.delete(path, headers=headers)
                finally:
                    if len(rows) <= size:
                        raise ValueError(f"The statement ran longer than {setting(ctx, 'timeout_seconds')} seconds and was cancelled; add a WHERE on the partition column or a LIMIT")
                break
            for attempt in range(PAGE_RETRIES):
                response = client.get(path, headers=headers)
                if response.status_code != 503:
                    break
                time.sleep(0.2 * (attempt + 1))
            body = decode(ctx, response, path)
    return columns or [], rows[:size], len(rows) > size


def records(columns, rows):
    names = [c["name"] for c in columns]
    return [dict(zip(names, row)) for row in rows]


# ---- Probe ---------------------------------------------------------------------------------------------------------

@pack_probe
def probe(ctx: ToolContext) -> dict:
    """Confirm the coordinator answers as this user by listing the catalogs."""
    columns, rows, _ = run(ctx, "SHOW CATALOGS", limit=50)
    names = [row[0] for row in rows]
    return {"ok": True, "message": f"Trino answered as {trino_user(ctx)}: {len(names)} catalogs: " + ", ".join(names[:8])}


# ---- Tools ----------------------------------------------------------------------------------------------------------

@pack_tool(effect="read", requires_connection=True)
def list_catalogs(ctx: ToolContext) -> dict:
    """List the catalogs the warehouse exposes (for example iceberg, hive, system). Start here when the catalog is unknown."""
    _, rows, _ = run(ctx, "SHOW CATALOGS", limit=200)
    names = sorted(row[0] for row in rows)
    return {"catalogs": names, "count": len(names)}


@pack_tool(effect="read", requires_connection=True)
def list_schemas(ctx: ToolContext, catalog: str = "") -> dict:
    """List the schemas (databases) in a catalog."""
    catalog, _ = scope(ctx, catalog, "", need_schema=False)
    _, rows, _ = run(ctx, f"SHOW SCHEMAS FROM {quoted(catalog)}", limit=1000)
    names = sorted(row[0] for row in rows)
    return {"catalog": catalog, "schemas": names, "count": len(names)}


@pack_tool(effect="read", requires_connection=True)
def list_tables(ctx: ToolContext, schema: str = "", catalog: str = "", name_contains: str = "") -> dict:
    """List the tables and views in a schema, optionally filtered by part of the name."""
    catalog, schema = scope(ctx, catalog, schema)
    _, rows, _ = run(ctx, f"SHOW TABLES FROM {quoted(catalog)}.{quoted(schema)}", limit=5000)
    names = sorted(row[0] for row in rows if not name_contains or name_contains.lower() in str(row[0]).lower())
    return {"catalog": catalog, "schema": schema, "tables": names, "count": len(names)}


@pack_tool(effect="read", requires_connection=True)
def describe_table(ctx: ToolContext, table: str, schema: str = "", catalog: str = "") -> dict:
    """Show a table's columns with their types and comments. The table may be given as name, schema.name or catalog.schema.name."""
    fq, display = qualified(ctx, table, schema, catalog)
    _, rows, _ = run(ctx, f"DESCRIBE {fq}", limit=1000)
    columns = [{"name": row[0], "type": row[1], **({"comment": row[3]} if len(row) > 3 and row[3] else {})} for row in rows]
    return {"table": display, "columns": columns, "count": len(columns)}


@pack_tool(effect="read", requires_connection=True)
def count_rows(ctx: ToolContext, table: str, where: str = "", schema: str = "", catalog: str = "") -> dict:
    """Count the rows in a table, optionally those matching a WHERE condition written in Trino SQL (without the word WHERE)."""
    fq, display = qualified(ctx, table, schema, catalog)
    condition = where.strip()
    sql = f"SELECT count(*) FROM {fq}" + (f" WHERE {condition}" if condition else "")
    _, rows, _ = run(ctx, sql, limit=1)
    return {"table": display, "rows": rows[0][0] if rows else 0, **({"where": condition} if condition else {})}


@pack_tool(effect="read", requires_connection=True)
def query(ctx: ToolContext, sql: str, limit: int = 100) -> dict:
    """Run one read-only SQL statement (SELECT, WITH, SHOW, DESCRIBE, EXPLAIN) and return up to limit rows as records. Qualify tables as catalog.schema.table unless the tool configuration sets defaults. Prefer a WHERE on the partition column and a LIMIT; the pack caps rows and cancels the statement past the cap."""
    if limit < 1:
        raise ValueError("limit must be at least 1")
    columns, rows, truncated = run(ctx, sql, limit=limit)
    out = {"columns": columns, "rows": records(columns, rows), "row_count": len(rows), "truncated": truncated}
    if truncated:
        out["note"] = f"Only the first {len(rows)} rows are shown; narrow the query with WHERE or add ORDER BY and LIMIT"
    return out
