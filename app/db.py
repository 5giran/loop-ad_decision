from __future__ import annotations

from typing import Any

import clickhouse_connect
import psycopg
from psycopg_pool import ConnectionPool

from app.config import Settings

# How long a request waits for a pooled connection before it is turned away.
DECISION_POSTGRES_POOL_TIMEOUT_SECONDS = 10.0
# The name the pool's sessions carry in pg_stat_activity, so the connections
# the pool holds can be told from those opened elsewhere (the generation
# coordinator, a psql session).
DECISION_POSTGRES_POOL_APPLICATION_NAME = "loopad-decision-pool"


def _postgres_connection_options(settings: Settings) -> dict[str, Any]:
    return {
        "host": settings.aurora_host,
        "port": settings.aurora_port,
        "dbname": settings.aurora_database,
        "user": settings.aurora_username,
        "password": settings.aurora_password,
        "autocommit": False,
    }


def create_postgres_connection(settings: Settings) -> Any:
    return psycopg.connect(**_postgres_connection_options(settings))


def create_decision_connection_pool(settings: Settings) -> Any:
    """Build the pool of PostgreSQL connections the Decision endpoints share.

    The pool has a fixed size, so the number of connections these endpoints
    use does not depend on how many requests arrive. It is returned closed;
    the application opens it on startup and closes it on shutdown.
    """

    size = settings.decision_postgres_pool_size

    def check_before_use(connection: Any) -> None:
        """Refuse a connection the server has dropped, and look at the rest."""
        try:
            ConnectionPool.check_connection(connection)
        except Exception:
            # A restart or failover drops every session at once. Left alone,
            # the pool finds them one per attempt and sleeps 0, 1, 2, 4 ...
            # seconds in between, so with five dead sessions the request
            # waits out the whole timeout while the database is back. Check
            # the idle ones now: the next attempt gets a new connection.
            pool.check()
            raise

    pool = ConnectionPool(
        kwargs=_postgres_connection_options(settings)
        | {"application_name": DECISION_POSTGRES_POOL_APPLICATION_NAME},
        min_size=size,
        max_size=size,
        timeout=DECISION_POSTGRES_POOL_TIMEOUT_SECONDS,
        # Replace a connection the server has dropped before handing it to
        # a request.
        check=check_before_use,
        name="decision",
        open=False,
    )
    return pool


def create_generation_coordinator_connection(settings: Settings) -> Any:
    """Create a bounded connection for lease claim/heartbeat/recovery work."""

    timeout_seconds = settings.generation_db_operation_timeout_seconds
    timeout_ms = timeout_seconds * 1000
    return psycopg.connect(
        host=settings.aurora_host,
        port=settings.aurora_port,
        dbname=settings.aurora_database,
        user=settings.aurora_username,
        password=settings.aurora_password,
        autocommit=False,
        connect_timeout=timeout_seconds,
        options=(
            f"-c statement_timeout={timeout_ms} "
            f"-c lock_timeout={timeout_ms}"
        ),
    )


def create_clickhouse_client(settings: Settings) -> Any:
    return clickhouse_connect.get_client(
        interface="http",
        dsn=settings.clickhouse_url,
        database=settings.clickhouse_database,
        username=settings.clickhouse_username,
        password=settings.clickhouse_password,
    )
