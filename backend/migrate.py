"""Apply every SQL file in migrations/ in name order.

Each migration is written to be safe to run again, so running this script on
an already up-to-date database changes nothing.
"""

from pathlib import Path

import psycopg

from forecast.config import required_env


MIGRATIONS = sorted((Path(__file__).parent / "migrations").glob("*.sql"))

with psycopg.connect(required_env("DATABASE_URL")) as connection:
    for migration in MIGRATIONS:
        connection.execute(migration.read_text(encoding="utf-8"))
        print(f"Migration {migration.name} applied.")
