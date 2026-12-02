"""Initialize a new CLOMORI database. Run once with an explicit DATABASE_URL."""

import os
import sys
from pathlib import Path

import psycopg
from psycopg.conninfo import conninfo_to_dict

from app.core.database_url import postgres_url

MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"
BASELINE = MIGRATIONS / "baseline_003.sql"


def main() -> int:
    raw_url = os.environ.get("DATABASE_URL")
    if not raw_url:
        print("Set DATABASE_URL explicitly to the new database.", file=sys.stderr)
        return 2

    try:
        conninfo = postgres_url(raw_url)
        if not conninfo_to_dict(conninfo).get("dbname"):
            raise ValueError
    except (ValueError, psycopg.Error):
        print("DATABASE_URL must explicitly identify a PostgreSQL database.", file=sys.stderr)
        return 2

    try:
        script = BASELINE.read_text(encoding="utf-8")
        # Keep the historical baseline intact and the entire empty-DB install atomic.
        body, commit, tail = script.rpartition("\nCOMMIT;")
        if not commit or tail.strip():
            raise ValueError("Unexpected baseline transaction boundary")
        increment = (MIGRATIONS / "004_calendar_oauth_states.sql").read_text(encoding="utf-8")
        script = body + "\n" + increment + commit
        with psycopg.connect(conninfo, autocommit=True, connect_timeout=5) as connection:
            with connection.execute(script, prepare=False) as result:
                while result.nextset():
                    pass
    except psycopg.errors.RaiseException:
        print("Initialization refused: existing objects or unsuitable target database. "
              "Inspect its migration history before proceeding.", file=sys.stderr)
        return 1
    except (OSError, ValueError, psycopg.Error) as exc:
        # Raw connection errors may contain credentials, hostnames or SQL parameters.
        code = getattr(exc, "sqlstate", None) or "unavailable"
        print(f"Initialization failed; verify connection, baseline file and permissions "
              f"(SQLSTATE: {code}).", file=sys.stderr)
        return 1

    print("CLOMORI database initialized through migration 004.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
