"""Shared MySQL connection pool. SQLite is never used by the runtime app."""

from __future__ import annotations

from threading import Lock
from typing import Any

import backend.config as _cfg_mod

_pool: Any = None
_pool_lock = Lock()


def get_pool():
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                try:
                    from mysql.connector.pooling import MySQLConnectionPool
                except ImportError as exc:
                    raise RuntimeError("mysql-connector-python is required; install requirements.txt") from exc
                cfg = _cfg_mod.Config
                _pool = MySQLConnectionPool(
                    pool_name=f"cookmate_{cfg.MYSQL_DATABASE}"[:64],
                    pool_size=max(1, min(cfg.MYSQL_POOL_SIZE, 32)),
                    pool_reset_session=True,
                    host=cfg.MYSQL_HOST,
                    port=cfg.MYSQL_PORT,
                    user=cfg.MYSQL_USER,
                    password=cfg.MYSQL_PASSWORD,
                    database=cfg.MYSQL_DATABASE,
                    charset="utf8mb4",
                    collation="utf8mb4_unicode_ci",
                    use_unicode=True,
                    autocommit=False,
                    connection_timeout=5,
                )
    return _pool


def get_connection():
    try:
        conn = get_pool().get_connection()
        conn.ping(reconnect=True, attempts=1, delay=0)
        return conn
    except Exception:
        # Tự phục hồi pool khi MariaDB khởi động lại hoặc ngắt socket nhàn rỗi
        reset_pool_for_tests()
        conn = get_pool().get_connection()
        conn.ping(reconnect=True, attempts=1, delay=0)
        return conn


def reset_pool_for_tests() -> None:
    global _pool
    with _pool_lock:
        _pool = None

