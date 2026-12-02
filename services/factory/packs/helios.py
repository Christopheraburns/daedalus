"""Governed answers from Helios semantic models: list and describe the published models, find the metrics and fields a question involves, compile them to SQL and run it on the warehouse. No SQL is written by the agent.

Each tool is one entry of Helios's own tool registry (helios-serve's `helios.tools`), offered
with the registry's name, description and input schema, so a tool is described once, in Helios.
A server with `run_query` answers questions; one without it (`list_models`, `describe_model`,
`search_semantics`, `describe`, `compile_query`) serves metadata only and runs no SQL.

The pack needs Helios installed in this Python (helios-serve, and the engine its connections use)
and a Helios configuration:

  FACTORY_PACK_HELIOS_CONFIG           the helios.toml to read (else HELIOS_CONFIG, else Helios's own search)
  FACTORY_PACK_HELIOS_PROFILE          a Helios settings profile, for example `workbench` (helios-cloudera)
  FACTORY_PACK_HELIOS_SERVICE_QUERIES  `allow` lets `run_query` run on a connection in `service` identity mode

Who a query runs as is the connection's identity mode in helios.toml. In `impersonate` and
`token` mode the warehouse runs it as the caller this server verified, and enforces their
permissions. In `service` mode every caller's query would run as one service account, so Helios
refuses it unless FACTORY_PACK_HELIOS_SERVICE_QUERIES=allow says that is intended (a
demonstration, or a server whose every caller may read everything the service account can).
Secrets stay in the environment, never in the file: a connection's password is
FACTORY_SECRET_HELIOS_<NAME>_PASSWORD (a Daedalus secret, so it reaches every Server a provider
deploys) or Helios's own HELIOS_CONNECTIONS__<NAME>__PASSWORD, which wins when both are set.
"""
import json
import logging
import os
import threading

from . import ToolContext, pack_tool

log = logging.getLogger("factory.packs.helios")
CONFIG, PROFILE, SERVICE_QUERIES = "FACTORY_PACK_HELIOS_CONFIG", "FACTORY_PACK_HELIOS_PROFILE", "FACTORY_PACK_HELIOS_SERVICE_QUERIES"
UNAVAILABLE = None   # why the pack offers no tools, when Helios is not installed in this Python

_lock = threading.Lock()
_stores = None


class ServiceIdentityAuthorizer:
    """Helios's platform authorizer when the operator set FACTORY_PACK_HELIOS_SERVICE_QUERIES=allow:
    a query on a `service` connection is allowed although the warehouse sees the service account,
    not the caller. Connections that run as the caller are judged as Helios judges them."""

    def can_access(self, caller, resource, action):
        from helios_cortex.caller import IdentityMode
        from helios_cortex.data_authorization import DataAction, EngineIdentityAuthorizer, PlatformDataDecision

        if resource.identity_mode is IdentityMode.SERVICE and DataAction(action) is DataAction.QUERY_EXECUTE:
            return PlatformDataDecision.allow(f"{SERVICE_QUERIES}=allow: this server's operator runs callers' queries as the service identity")
        return EngineIdentityAuthorizer().can_access(caller, resource, action)


def service_queries_allowed(environ=None):
    return ((os.environ if environ is None else environ).get(SERVICE_QUERIES) or "").strip().lower() == "allow"


SECRET = "FACTORY_SECRET_HELIOS_"


def connection_secrets(environ=None):
    """FACTORY_SECRET_HELIOS_<NAME>_PASSWORD as Helios reads it: HELIOS_CONNECTIONS__<NAME>__PASSWORD."""
    environ = os.environ if environ is None else environ
    return {f"HELIOS_CONNECTIONS__{key[len(SECRET):-len('_PASSWORD')]}__PASSWORD": value for key, value in environ.items()
        if key.startswith(SECRET) and key.endswith("_PASSWORD") and len(key) > len(SECRET) + len("_PASSWORD") and value}


def build_stores(environ=None):
    """Helios's stores (registry, published models, engines) from the environment's configuration."""
    from helios_cortex.settings import load_settings
    from helios_serve import Stores

    environ = os.environ if environ is None else environ
    for name, value in connection_secrets(environ).items():
        os.environ.setdefault(name, value)   # Helios's settings read the process environment
    settings = load_settings(environ.get(PROFILE) or None, environ.get(CONFIG) or None)
    overrides = {}
    if service_queries_allowed(environ):
        from helios_cortex.data_authorization import DataPolicy

        overrides["data_policy"] = DataPolicy(ServiceIdentityAuthorizer())
    return Stores.from_settings(settings, **overrides)


def stores():
    """Built on the first call and kept for the life of the process (the executor)."""
    global _stores
    with _lock:
        if _stores is None:
            try:
                _stores = build_stores()
            except Exception as exc:
                # A ValueError reaches the agent as the tool's error: say what to fix, without internals.
                log.warning("Helios configuration could not be loaded: %s: %s", type(exc).__name__, exc)
                raise ValueError(f"Helios is not configured on this server ({type(exc).__name__}); set {CONFIG} to its helios.toml") from exc
        return _stores


def helios_caller(caller):
    """The verified caller of this request, as Helios takes it."""
    from helios_cortex import Caller

    return Caller(username=caller.username or None, token=caller.token or None)


def _tool(entry):
    def call(ctx: ToolContext, **arguments) -> dict:
        ready = stores()
        try:
            result = entry(helios_caller(ctx.caller), ready, **arguments)
        except Exception as exc:   # Helios logged it; the agent gets no internals
            log.warning("helios %s raised %s", entry.name, type(exc).__name__)
            return {"error": "tool_failed", "message": f"{entry.name} failed; see the server's log", "retryable": True}
        result = result if isinstance(result, dict) else {"result": result}
        return json.loads(json.dumps(result, default=str))   # dates and decimals as text

    call.__name__ = call.__qualname__ = entry.name
    # Helios's effects are read (its own metadata) and query (a SELECT as the caller): neither changes data.
    return pack_tool(effect="read", input_schema=entry.input_schema, description=entry.description)(call)


def _register():
    """One tool per entry of Helios's registry; none, with the reason, when Helios is not installed."""
    global UNAVAILABLE
    try:
        from helios_serve import load_registry
    except ImportError as exc:
        site = os.environ.get("FACTORY_PACK_SITE")
        where = (f"FACTORY_PACK_SITE is {site!r}; is helios-serve installed there, and was this application restarted after setting it?"
            if site else "set FACTORY_PACK_SITE to the directory Helios was installed into (pip install --target), then restart")
        UNAVAILABLE = f"Helios is not installed in this Python ({exc.name or exc}): {where}"
        return
    try:
        registry = load_registry()
    except Exception as exc:
        UNAVAILABLE = f"Helios's tools could not be loaded: {type(exc).__name__}: {exc}"
        return
    for entry in registry.tools():
        globals()[entry.name] = _tool(entry)


_register()
if UNAVAILABLE:
    __doc__ = f"{__doc__}\nNot available here: {UNAVAILABLE}."
