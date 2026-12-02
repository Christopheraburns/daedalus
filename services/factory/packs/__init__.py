"""Tool packs: curated Python tools served by the executor behind agentgateway.

A pack is a module. Each tool is a function whose first parameter is a
ToolContext; the remaining typed parameters become the MCP input schema and the
docstring becomes the tool description shown to agents. A tool whose arguments are
not all scalars (lists, objects) declares its schema instead: `pack_tool(input_schema=...)`.

Three origins exist. *Built-in* packs live in this package and ship with the
runtime image. *Seed* packs ship in the code too (factory/seedpacks) but are inert
until an administrator enables them. *Project* packs are written from the Builder
and stored in the registry. The last two are read through factory.packstore; this
module only knows how to import, describe and validate pack code. Every release
snapshots the source of the packs it uses, so published servers never change
underneath. Only the executor and the inspection subprocess import non-built-in
code; the Builder process never does.
"""
import hashlib
import importlib
import importlib.util
import inspect
import json
import os
import pkgutil
import re
import subprocess
import sys
import tempfile
import types
from dataclasses import dataclass, field
from pathlib import Path

import httpx

PACK_NAME = re.compile(r"^[a-z][a-z0-9_]{0,29}$")
PARAMETER_TYPES = {str: "string", int: "integer", float: "number", bool: "boolean"}
MAX_SOURCE = 64 * 1024
MAX_INPUT_SCHEMA = 20000   # as for an upstream MCP tool (compiler.validate_mcp_tool)
TEMPLATE = '''"""Describe what this pack is for; it appears in the Builder palette."""
from factory.packs import ToolContext, pack_tool


@pack_tool(effect="read", requires_connection=False)
def hello(ctx: ToolContext, name: str) -> dict:
    """Greet someone by name. Explain here when an agent should use this tool."""
    return {"greeting": f"Hello, {name}", "user": ctx.caller.username}
'''
SEED_DIR = Path(__file__).resolve().parents[1] / "seedpacks"


def add_pack_sites(environ=None):
    """FACTORY_PACK_SITE: directories of extra Python packages for packs (`pip install --target DIR`),
    separated like PATH. They are appended to sys.path, so the runtime's own locked packages win, and
    their entry points are found. This is how a library a pack needs but the runtime image does not
    ship (Helios, before it is in the lock) reaches the Builder and the executor."""
    import site

    added = []
    for entry in ((os.environ if environ is None else environ).get("FACTORY_PACK_SITE") or "").split(os.pathsep):
        # Workbench does not expand ~ or $HOME in a variable's value, so do it here; stray quotes and spaces go too.
        directory = os.path.expandvars(os.path.expanduser(entry.strip().strip("'\""))) if entry.strip() else ""
        if directory and Path(directory).is_dir() and directory not in sys.path:
            site.addsitedir(directory)
            added.append(directory)
    return added


add_pack_sites()


@dataclass(frozen=True)
class Caller:
    """The verified identity a tool acts for. Tools never read headers themselves."""
    username: str
    token: str | None = None


@dataclass
class ToolContext:
    caller: Caller
    connection: dict | None
    config: dict = field(default_factory=dict)

    def client(self, timeout=10.0):
        """An HTTP client bound to the approved connection origin, carrying whatever the
        connection's authentication mode requires for this caller (see factory.auth)."""
        if not self.connection:
            raise ValueError("This tool requires a connection")
        from ..auth import cdp_auth, credentials, s3_auth
        headers, params = credentials(self.connection, self.caller)
        mode = self.connection.get("auth_mode")
        signer = s3_auth(self.connection, self.config.get("region", "us-east-1")) if mode == "s3-sigv4" else cdp_auth(self.connection) if mode == "cdp-apikey" else None
        return httpx.Client(base_url=self.connection["base_url"].rstrip("/"), headers=headers, params=params, auth=signer, timeout=timeout, trust_env=False, follow_redirects=False)


def check_input_schema(name, schema):
    """A declared input schema: a JSON Schema object whose properties are the tool's arguments."""
    if not isinstance(schema, dict) or schema.get("type") != "object" or not isinstance(schema.get("properties", {}), dict):
        raise TypeError(f"{name}: input_schema must be a JSON Schema of type object with properties")
    if not set(schema.get("required", [])) <= set(schema.get("properties", {})):
        raise TypeError(f"{name}: input_schema requires a property it does not define")
    if len(json.dumps(schema)) > MAX_INPUT_SCHEMA:
        raise TypeError(f"{name}: input_schema exceeds {MAX_INPUT_SCHEMA} characters")


def pack_tool(effect="read", requires_connection=False, hidden=False, input_schema=None, description=None):
    """Mark a function as a tool. A hidden tool is not offered in the palette; packs use it for
    `probe(ctx)`, the connection check the Builder runs when a connection is saved.

    By default the input schema comes from the signature, whose parameters must be scalars.
    A tool that takes lists or objects passes `input_schema` (a JSON Schema object; keep to what
    OpenAPI 3.0 also accepts, since the executor publishes it to the gateway as OpenAPI) and
    receives the validated arguments as keyword arguments. `description` replaces the docstring
    as the text agents read, for tools made in a loop."""
    if effect not in {"read", "write"}:
        raise ValueError("effect must be read or write")

    def register(function):
        parameters = list(inspect.signature(function).parameters.values())
        if not parameters or parameters[0].name != "ctx":
            raise TypeError(f"{function.__name__}: the first parameter must be ctx")
        if input_schema is not None:
            check_input_schema(function.__name__, input_schema)
        else:
            for parameter in parameters[1:]:
                if parameter.annotation not in PARAMETER_TYPES or parameter.kind != parameter.POSITIONAL_OR_KEYWORD:
                    raise TypeError(f"{function.__name__}: parameter {parameter.name} must be a str, int, float or bool (or declare input_schema)")
        if not (description or function.__doc__ or "").strip():
            raise TypeError(f"{function.__name__}: add a docstring; it becomes the tool description")
        function.daedalus = {"effect": effect, "requires_connection": requires_connection, "hidden": hidden}
        function.daedalus_schema = input_schema
        function.daedalus_description = inspect.cleandoc(description) if description else None
        return function
    return register


def pack_probe(function):
    """Shorthand for the connection check: a hidden read tool named probe that takes only ctx."""
    if function.__name__ != "probe" or len(inspect.signature(function).parameters) != 1:
        raise TypeError("A probe is a function named probe(ctx) with no other parameters")
    return pack_tool(effect="read", requires_connection=True, hidden=True)(function)


def project_dir():
    return Path(os.getenv("FACTORY_PACKS_DIR") or Path.home() / "daedalus-packs")


def builtin_names():
    return sorted(info.name for info in pkgutil.iter_modules(__path__) if PACK_NAME.match(info.name))


def seed_names():
    return sorted(p.stem for p in SEED_DIR.glob("*.py") if PACK_NAME.match(p.stem) and p.stem not in builtin_names())


def seed_source(name):
    if name not in seed_names():
        raise ValueError(f"Unknown seed pack: {name}")
    return (SEED_DIR / f"{name}.py").read_text()


def digest_of(source):
    return hashlib.sha256(source.encode()).hexdigest()


def load_source(name, source):
    """Import pack code held in memory (a release snapshot); nothing is written to disk."""
    module = types.ModuleType(f"{__name__}.snapshot.{name}")
    module.__file__ = f"<pack {name}>"
    exec(compile(source, f"<pack {name}>", "exec"), module.__dict__)
    return module


def load(name, search=None, sources=None):
    """Import a pack module. `sources` maps pack names to source text (a release's snapshot) and
    `search` lists directories holding pack files; only the executor and the inspection subprocess
    pass either."""
    if not PACK_NAME.match(name or ""):
        raise ValueError("Unknown tool pack")
    if name in builtin_names():
        return importlib.import_module(f"{__name__}.{name}")
    if sources and name in sources:
        return load_source(name, sources[name])
    for directory in search or []:
        path = Path(directory) / f"{name}.py"
        if path.is_file():
            spec = importlib.util.spec_from_file_location(f"{__name__}.project.{name}", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
    raise ValueError(f"Unknown tool pack: {name}")


def tools(module):
    return {name: value for name, value in vars(module).items() if callable(value) and hasattr(value, "daedalus")}


def resolve(pack, function, search=None, sources=None):
    available = tools(load(pack, search, sources))
    if function not in available:
        raise ValueError(f"Pack {pack} has no tool named {function}")
    return available[function]


PROTOCOLS = ("rest", "webhdfs", "s3")


def describe(function, protocol="rest"):
    """What the Builder shows for a tool. `parameters` lists the arguments by name and JSON type;
    `input_schema` is present only when the tool declared one (it then decides, not `parameters`)."""
    declared = getattr(function, "daedalus_schema", None)
    if declared is not None:
        required = set(declared.get("required", []))
        parameters = [{"name": name, "type": schema.get("type", "object") if isinstance(schema, dict) else "object", "required": name in required}
            for name, schema in declared.get("properties", {}).items()]
    else:
        parameters = [{"name": p.name, "type": PARAMETER_TYPES[p.annotation], "required": p.default is p.empty}
            for p in list(inspect.signature(function).parameters.values())[1:]]
    described = {"function": function.__name__, "description": getattr(function, "daedalus_description", None) or inspect.getdoc(function),
        "parameters": parameters, "source": inspect.getsource(function), "protocol": protocol, **function.daedalus}
    if declared is not None:
        described["input_schema"] = declared
    return described


def tool_input_schema(info):
    """The input schema of a described tool: the one it declared, else from its scalar parameters."""
    return info.get("input_schema") or input_schema(info["parameters"])


def describe_module(module):
    """A pack declares the connection protocol its tools need with a module-level PROTOCOL (default rest)."""
    protocol = getattr(module, "PROTOCOL", "rest")
    if protocol not in PROTOCOLS:
        raise ValueError(f"PROTOCOL must be one of {', '.join(PROTOCOLS)}")
    visible = [describe(f, protocol) for f in tools(module).values() if not f.daedalus["hidden"]]
    probe = describe(tools(module)["probe"], protocol) if "probe" in tools(module) else None
    return {"description": inspect.getdoc(module) or "", "protocol": protocol, "tools": visible, "probe": probe}


def input_schema(parameters):
    return {"type": "object", "properties": {p["name"]: {"type": p["type"]} for p in parameters},
        "required": [p["name"] for p in parameters if p["required"]], "additionalProperties": False}


def inspect_source(name, source):
    """Describe pack source by importing it in a short-lived subprocess with no credentials,
    so a broken or hostile pack cannot take the Builder down. Callers cache the result by digest."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("FACTORY_", "DATABASE_", "POSTGRES_"))}
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[2])  # the services directory
    with tempfile.TemporaryDirectory(prefix="factory-pack-") as directory:
        path = Path(directory) / f"{name}.py"
        path.write_text(source)
        try:
            completed = subprocess.run([sys.executable, "-m", "factory.packs", str(path)], capture_output=True, text=True, timeout=15, env=env)
        except subprocess.TimeoutExpired:
            return {"error": "Pack import did not finish within 15 seconds"}
    if completed.returncode:
        return {"error": (completed.stderr.strip().splitlines() or ["Pack import failed"])[-1][:600]}
    return json.loads(completed.stdout)


def check_source(name, source):
    """Validate pack code before it is stored; returns its inspection. Raises ValueError or SyntaxError."""
    if not PACK_NAME.match(name or ""):
        raise ValueError("Pack names use lowercase letters, digits and underscores and start with a letter")
    if name in builtin_names():
        raise ValueError("Built-in packs are read-only; choose another name")
    if len(source.encode()) > MAX_SOURCE:
        raise ValueError("Pack source exceeds 64 KiB")
    compile(source, f"{name}.py", "exec")  # SyntaxError surfaces with line numbers
    inspected = inspect_source(name, source)
    if inspected.get("error"):
        raise ValueError(inspected["error"])
    if not inspected["tools"]:
        raise ValueError("Define at least one function decorated with @pack_tool")
    return inspected


def find_tool(info, pack, function):
    if info.get("error"):
        raise ValueError(f"Pack {pack} cannot be loaded: {info['error']}")
    for tool in [*info["tools"], *([info["probe"]] if info.get("probe") else [])]:
        if tool["function"] == function:
            return tool
    raise ValueError(f"Pack {pack} has no tool named {function}")


def builtin_info(name):
    if name not in builtin_names():
        raise ValueError(f"Unknown tool pack: {name}")
    module = load(name)
    # A built-in pack that cannot work here (helios, without Helios installed) says why in UNAVAILABLE;
    # the Builder shows it as the pack's error instead of hiding a pack with no tools.
    return {"name": name, "origin": "builtin", "editable": False, "error": getattr(module, "UNAVAILABLE", None),
        "source": inspect.getsource(module), **describe_module(module)}


def builtin_tool_info(pack, function):
    """Tool lookup that knows built-in packs only; the Builder uses factory.packstore for the rest."""
    return find_tool(builtin_info(pack), pack, function)


def catalog(include_source=False):
    """The built-in packs. The Builder's full catalog (seeds and project packs) is factory.packstore.catalog."""
    entries = [builtin_info(name) for name in builtin_names()]
    if not include_source:
        for entry in entries:
            entry.pop("source")
            for tool in [*entry["tools"], *([entry["probe"]] if entry.get("probe") else [])]:
                tool.pop("source", None)
    return entries
