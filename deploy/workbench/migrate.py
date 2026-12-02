"""Run the registry migration from a Workbench session, with the database the applications use.

    /opt/mcp-factory/venv/bin/python deploy/workbench/migrate.py

Applications get DATABASE_URL from workbench_env (an external DATABASE_URL, or the project PostgreSQL's
address in ~/.daedalus/postgres-host with FACTORY_PG_PASSWORD); a terminal session does not, so
`python -m factory.migrate` alone stops with "Set DATABASE_URL". This applies the same translation,
then runs it.
"""
import os
from pathlib import Path
import subprocess
import sys

root = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import workbench_env  # noqa: E402

environment = {**os.environ, **workbench_env.environment(), "PYTHONPATH": str(root / "services")}
if not environment.get("DATABASE_URL"):
    sys.exit("No database: set DATABASE_URL, or FACTORY_PG_PASSWORD with the PostgreSQL application running "
             "(it writes its address to ~/.daedalus/postgres-host)")
python = os.getenv("MCP_FACTORY_PYTHON", "/opt/mcp-factory/venv/bin/python")
sys.exit(subprocess.run([python if Path(python).exists() else sys.executable, "-m", "factory.migrate"], cwd=root, env=environment).returncode)
