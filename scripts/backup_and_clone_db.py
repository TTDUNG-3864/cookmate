# -*- coding: utf-8 -*-
"""Pre-edit source + SQLite + MySQL backup and isolated DB cloning (cookmate_backup, cookmate_test)."""

from __future__ import annotations

import argparse
from datetime import date, datetime
from decimal import Decimal
import json
from pathlib import Path
import re
import shutil
import sys
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import mysql.connector

from backend.config import Config

SOURCE_ITEMS_TO_COPY = (
    "app.py",
    "main.py",
    "requirements.txt",
    ".env.example",
    "backend",
    "pages",
    "assets",
    "templates",
)


def _ignore_copy(_dir: str, names: list[str]) -> set[str]:
    ignored: set[str] = set()
    for name in names:
        if name in {"venv", ".venv", "__pycache__", "backups", ".git"}:
            ignored.add(name)
        elif name.endswith((".pyc", ".pyo")):
            ignored.add(name)
    return ignored


def _connect_mysql(database: str | None = None):
    kwargs: dict[str, Any] = {
        "host": Config.MYSQL_HOST,
        "port": Config.MYSQL_PORT,
        "user": Config.MYSQL_USER,
        "password": Config.MYSQL_PASSWORD,
        "charset": "utf8mb4",
        "collation": "utf8mb4_unicode_ci",
        "use_unicode": True,
        "autocommit": False,
        "connection_timeout": 10,
    }
    if database:
        kwargs["database"] = database
    return mysql.connector.connect(**kwargs)


def _sql_literal(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, Decimal)):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, (bytes, bytearray)):
        return "X'" + bytes(value).hex() + "'"
    if isinstance(value, (datetime, date)):
        return "'" + value.strftime("%Y-%m-%d %H:%M:%S" if isinstance(value, datetime) else "%Y-%m-%d") + "'"
    text = str(value)
    escaped = (
        text.replace("\\", "\\\\")
        .replace("\x00", "\\0")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\x1a", "\\Z")
        .replace("'", "\\'")
    )
    return f"'{escaped}'"


def _fetch_tables_and_views(cur: Any, schema: str) -> tuple[list[str], list[str]]:
    cur.execute(
        "SELECT TABLE_NAME, TABLE_TYPE FROM information_schema.TABLES "
        "WHERE TABLE_SCHEMA = %s ORDER BY TABLE_TYPE, TABLE_NAME",
        (schema,),
    )
    base_tables: list[str] = []
    views: list[str] = []
    for table_name, table_type in cur.fetchall():
        if table_type == "BASE TABLE":
            base_tables.append(str(table_name))
        elif table_type == "VIEW":
            views.append(str(table_name))
    return base_tables, views


def backup_source_and_sqlite(backup_dir: Path) -> dict[str, Any]:
    source_dest = backup_dir / "source"
    source_dest.mkdir(parents=True, exist_ok=True)
    copied_items: list[str] = []
    for rel in SOURCE_ITEMS_TO_COPY:
        src = PROJECT_ROOT / rel
        if not src.exists():
            continue
        dst = source_dest / rel
        if src.is_dir():
            shutil.copytree(src, dst, ignore=_ignore_copy, dirs_exist_ok=True)
        else:
            shutil.copy2(src, dst)
        copied_items.append(rel)

    sqlite_src = PROJECT_ROOT / "database" / "cookmate.db"
    sqlite_copied = False
    if sqlite_src.is_file():
        shutil.copy2(sqlite_src, backup_dir / "cookmate.db")
        sqlite_copied = True

    return {
        "source_dir": str(source_dest),
        "copied_items": copied_items,
        "sqlite_backup": str(backup_dir / "cookmate.db") if sqlite_copied else None,
    }


def dump_mysql_database(conn: Any, schema: str, dump_path: Path) -> dict[str, Any]:
    cur = conn.cursor()
    try:
        base_tables, views = _fetch_tables_and_views(cur, schema)
        row_counts: dict[str, int] = {}
        with dump_path.open("w", encoding="utf-8", newline="\n") as fp:
            fp.write(f"-- CookMate MySQL Backup Dump ({schema})\n")
            fp.write("SET NAMES utf8mb4 COLLATE utf8mb4_unicode_ci;\n")
            fp.write("SET FOREIGN_KEY_CHECKS = 0;\n")
            fp.write(
                f"CREATE DATABASE IF NOT EXISTS `{schema}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;\n"
                f"USE `{schema}`;\n\n"
            )
            for table in base_tables:
                cur.execute(f"SHOW CREATE TABLE `{schema}`.`{table}`")
                create_ddl = cur.fetchone()[1]
                fp.write(f"DROP TABLE IF EXISTS `{table}`;\n{create_ddl};\n\n")
                cur.execute(f"SELECT * FROM `{schema}`.`{table}`")
                columns = [desc[0] for desc in cur.description]
                col_list = ", ".join(f"`{col}`" for col in columns)
                rows = cur.fetchall()
                row_counts[table] = len(rows)
                if rows:
                    batch_size = 200
                    for start in range(0, len(rows), batch_size):
                        batch = rows[start : start + batch_size]
                        values_sql = ",\n  ".join(
                            "(" + ", ".join(_sql_literal(val) for val in row) + ")"
                            for row in batch
                        )
                        fp.write(f"INSERT INTO `{table}` ({col_list}) VALUES\n  {values_sql};\n")
                    fp.write("\n")
            for view in views:
                cur.execute(f"SHOW CREATE VIEW `{schema}`.`{view}`")
                view_ddl = cur.fetchone()[1]
                view_ddl = re.sub(
                    r"^CREATE\s+.*?\s+VIEW\s+",
                    "CREATE OR REPLACE VIEW ",
                    view_ddl,
                    count=1,
                    flags=re.IGNORECASE,
                )
                fp.write(f"{view_ddl};\n\n")
            fp.write("SET FOREIGN_KEY_CHECKS = 1;\n")
        return {"dump_file": str(dump_path), "base_tables": len(base_tables), "views": len(views), "row_counts": row_counts}
    finally:
        cur.close()


def _rewrite_view_ddl(view_ddl: str, source_schema: str, target_schema: str) -> str:
    rewritten = re.sub(
        r"^CREATE\s+.*?\s+VIEW\s+",
        "CREATE OR REPLACE VIEW ",
        view_ddl,
        count=1,
        flags=re.IGNORECASE,
    )
    rewritten = rewritten.replace(f"`{source_schema}`.", f"`{target_schema}`.")
    rewritten = re.sub(
        rf"(?<![A-Za-z0-9_`]){re.escape(source_schema)}\.",
        f"{target_schema}.",
        rewritten,
    )
    return rewritten


def clone_mysql_database(conn: Any, source_schema: str, target_schema: str) -> dict[str, Any]:
    if source_schema == target_schema:
        raise ValueError("Source and target schema cannot be identical.")
    cur = conn.cursor()
    try:
        base_tables, views = _fetch_tables_and_views(cur, source_schema)
        cur.execute("SET FOREIGN_KEY_CHECKS = 0")
        cur.execute(f"DROP DATABASE IF EXISTS `{target_schema}`")
        cur.execute(
            f"CREATE DATABASE `{target_schema}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
        )
        cur.execute(f"USE `{target_schema}`")

        for table in base_tables:
            cur.execute(f"SHOW CREATE TABLE `{source_schema}`.`{table}`")
            create_ddl = cur.fetchone()[1]
            cur.execute(create_ddl)
            cur.execute(f"INSERT INTO `{target_schema}`.`{table}` SELECT * FROM `{source_schema}`.`{table}`")

        for view in views:
            cur.execute(f"SHOW CREATE VIEW `{source_schema}`.`{view}`")
            view_ddl = _rewrite_view_ddl(cur.fetchone()[1], source_schema, target_schema)
            cur.execute(f"USE `{target_schema}`")
            cur.execute(view_ddl)

        cur.execute("SET FOREIGN_KEY_CHECKS = 1")
        conn.commit()
        return {"target": target_schema, "base_tables": base_tables, "views": views}
    except Exception:
        try:
            cur.execute("SET FOREIGN_KEY_CHECKS = 1")
        except Exception:
            pass
        conn.rollback()
        raise
    finally:
        cur.close()


def verify_schema_integrity(conn: Any, schema: str) -> dict[str, Any]:
    cur = conn.cursor(dictionary=True)
    try:
        cur.execute(
            "SELECT TABLE_NAME, TABLE_TYPE FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA = %s ORDER BY TABLE_TYPE, TABLE_NAME",
            (schema,),
        )
        rows = cur.fetchall()
        base_tables = [r["TABLE_NAME"] for r in rows if r["TABLE_TYPE"] == "BASE TABLE"]
        views = [r["TABLE_NAME"] for r in rows if r["TABLE_TYPE"] == "VIEW"]

        counts: dict[str, int] = {}
        for table in base_tables:
            cur.execute(f"SELECT COUNT(*) AS n FROM `{schema}`.`{table}`")
            counts[table] = int(cur.fetchone()["n"])

        view_counts: dict[str, int] = {}
        for view in views:
            cur.execute(f"SELECT COUNT(*) AS n FROM `{schema}`.`{view}`")
            view_counts[view] = int(cur.fetchone()["n"])

        cur.execute(
            "SELECT TABLE_NAME, COLUMN_NAME, REFERENCED_TABLE_NAME, REFERENCED_COLUMN_NAME "
            "FROM information_schema.KEY_COLUMN_USAGE "
            "WHERE TABLE_SCHEMA = %s AND REFERENCED_TABLE_NAME IS NOT NULL "
            "ORDER BY TABLE_NAME, COLUMN_NAME",
            (schema,),
        )
        fk_checks = cur.fetchall()
        orphan_fks: list[dict[str, Any]] = []
        for fk in fk_checks:
            tbl = fk["TABLE_NAME"]
            col = fk["COLUMN_NAME"]
            ref_tbl = fk["REFERENCED_TABLE_NAME"]
            ref_col = fk["REFERENCED_COLUMN_NAME"]
            cur.execute(
                f"SELECT COUNT(*) AS n FROM `{schema}`.`{tbl}` t "
                f"LEFT JOIN `{schema}`.`{ref_tbl}` r ON r.`{ref_col}` = t.`{col}` "
                f"WHERE t.`{col}` IS NOT NULL AND r.`{ref_col}` IS NULL"
            )
            orphan_cnt = int(cur.fetchone()["n"])
            if orphan_cnt > 0:
                orphan_fks.append({
                    "table": tbl,
                    "column": col,
                    "referenced_table": ref_tbl,
                    "orphans": orphan_cnt,
                })

        return {
            "schema": schema,
            "base_table_count": len(base_tables),
            "row_counts": counts,
            "view_counts": view_counts,
            "orphan_foreign_keys": orphan_fks,
        }
    finally:
        cur.close()


def run_backup_and_clone(*, source_schema: str = "cookmate") -> dict[str, Any]:
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir = PROJECT_ROOT / "backups" / timestamp
    backup_dir.mkdir(parents=True, exist_ok=True)

    source_summary = backup_source_and_sqlite(backup_dir)
    conn = _connect_mysql()
    try:
        dump_summary = dump_mysql_database(conn, source_schema, backup_dir / f"{source_schema}_dump.sql")
        clone_mysql_database(conn, source_schema, "cookmate_backup")
        clone_mysql_database(conn, source_schema, "cookmate_test")

        source_verify = verify_schema_integrity(conn, source_schema)
        backup_verify = verify_schema_integrity(conn, "cookmate_backup")
        test_verify = verify_schema_integrity(conn, "cookmate_test")
    finally:
        conn.close()

    if source_verify["row_counts"] != backup_verify["row_counts"]:
        raise RuntimeError("Row counts mismatch between cookmate and cookmate_backup")
    if source_verify["row_counts"] != test_verify["row_counts"]:
        raise RuntimeError("Row counts mismatch between cookmate and cookmate_test")
    if source_verify["view_counts"] != test_verify["view_counts"]:
        raise RuntimeError("View counts mismatch between cookmate and cookmate_test")
    if source_verify["orphan_foreign_keys"] or backup_verify["orphan_foreign_keys"] or test_verify["orphan_foreign_keys"]:
        raise RuntimeError(
            f"Orphan foreign keys detected: source={source_verify['orphan_foreign_keys']}, "
            f"backup={backup_verify['orphan_foreign_keys']}, test={test_verify['orphan_foreign_keys']}"
        )

    return {
        "ok": True,
        "backup_dir": str(backup_dir),
        "source_backup": source_summary,
        "sql_dump": dump_summary,
        "verified": {
            "cookmate": source_verify,
            "cookmate_backup": backup_verify,
            "cookmate_test": test_verify,
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Back up CookMate source/SQLite/MySQL and clone cookmate_backup + cookmate_test.")
    parser.add_argument("--source-schema", default=Config.MYSQL_DATABASE or "cookmate", help="Source MySQL schema (default: cookmate)")
    args = parser.parse_args()
    result = run_backup_and_clone(source_schema=args.source_schema)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
