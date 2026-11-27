import sqlite3
import json
import time
from pathlib import Path
from . import paths
from .pep440 import canonicalize_name

def connect():
    paths.ensure_dirs()
    conn = sqlite3.connect(str(paths.db_path()), timeout=30.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA synchronous=NORMAL")
    with conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS packages (
            id TEXT PRIMARY KEY,
            name TEXT,
            version TEXT,
            build TEXT,
            store_path TEXT,
            hash TEXT,
            python_requires TEXT,
            created REAL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS environments (
            id TEXT PRIMARY KEY,
            python TEXT,
            version TEXT,
            prefix TEXT,
            site_packages TEXT,
            registered REAL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS mappings (
            env_id TEXT,
            package TEXT,
            version TEXT,
            build TEXT,
            store_path TEXT)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS env_packages (
            env_id TEXT,
            package TEXT,
            version TEXT,
            build TEXT,
            store_path TEXT)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS package_references (
            env_id TEXT,
            package TEXT,
            version TEXT,
            build TEXT)""")

        # Indexes for fast lookup and integrity
        conn.execute("CREATE INDEX IF NOT EXISTS idx_packages_name ON packages (name)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_packages_nvb ON packages (name, version, build)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_package_refs ON package_references (env_id, package, version, build)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_env_pkgs ON env_packages (env_id, package)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_package_references_pkg ON package_references (package, version, build)")
    return conn

def list_packages(name_filter=None):
    conn = connect()
    try:
        if name_filter:
            cname = canonicalize_name(name_filter)
            rows = conn.execute(
                "SELECT name,version,build,store_path,hash,python_requires,created FROM packages WHERE name=? ORDER BY name,version",
                (cname,)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT name,version,build,store_path,hash,python_requires,created FROM packages ORDER BY name,version"
            ).fetchall()
        return rows
    finally:
        conn.close()

def get_package(name, version, build="default"):
    cname = canonicalize_name(name)
    conn = connect()
    try:
        row = conn.execute(
            "SELECT name,version,build,store_path,hash,python_requires,created FROM packages WHERE name=? AND version=? AND build=?",
            (cname, str(version), build)
        ).fetchone()
        return row
    finally:
        conn.close()

def upsert_package(rec):
    cname = canonicalize_name(rec["name"])
    conn = connect()
    try:
        with conn:
            conn.execute(
                """INSERT INTO packages (id, name, version, build, store_path, hash, python_requires, created)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(name, version, build) DO UPDATE SET
                       store_path=excluded.store_path,
                       hash=excluded.hash,
                       python_requires=excluded.python_requires""",
                (
                    rec["id"],
                    cname,
                    str(rec["version"]),
                    rec.get("build", "default"),
                    rec["store_path"],
                    rec.get("hash"),
                    rec.get("python_requires"),
                    rec.get("created", time.time())
                )
            )
    finally:
        conn.close()

def delete_package(name, version, build="default"):
    cname = canonicalize_name(name)
    conn = connect()
    try:
        with conn:
            conn.execute(
                "DELETE FROM packages WHERE name=? AND version=? AND build=?",
                (cname, str(version), build)
            )
    finally:
        conn.close()

def list_envs():
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT id,python,version,prefix,site_packages,registered FROM environments ORDER BY registered"
        ).fetchall()
        return rows
    finally:
        conn.close()

def upsert_env(rec):
    conn = connect()
    try:
        with conn:
            conn.execute(
                """INSERT OR REPLACE INTO environments (id,python,version,prefix,site_packages,registered)
                   VALUES (?,?,?,?,?,?)""",
                (rec["id"], rec["python"], rec["version"], rec["prefix"], rec["site_packages"], rec.get("registered", time.time()))
            )
    finally:
        conn.close()

def get_env_by_python(python):
    conn = connect()
    try:
        row = conn.execute(
            "SELECT id,python,version,prefix,site_packages,registered FROM environments WHERE python=?",
            (python,)
        ).fetchone()
        return row
    finally:
        conn.close()

def delete_env(env_id):
    conn = connect()
    try:
        with conn:
            conn.execute("DELETE FROM environments WHERE id=?", (env_id,))
            conn.execute("DELETE FROM env_packages WHERE env_id=?", (env_id,))
            conn.execute("DELETE FROM package_references WHERE env_id=?", (env_id,))
    finally:
        conn.close()

def add_reference(env_id, name, version, build="default"):
    cname = canonicalize_name(name)
    conn = connect()
    try:
        with conn:
            conn.execute(
                """INSERT OR IGNORE INTO package_references (env_id, package, version, build)
                   VALUES (?, ?, ?, ?)""",
                (env_id, cname, str(version), build)
            )
    finally:
        conn.close()

def remove_reference(env_id, name, version, build="default"):
    cname = canonicalize_name(name)
    conn = connect()
    try:
        with conn:
            conn.execute(
                "DELETE FROM package_references WHERE env_id=? AND package=? AND version=? AND build=?",
                (env_id, cname, str(version), build)
            )
    finally:
        conn.close()

def reference_count(name, version, build="default"):
    cname = canonicalize_name(name)
    conn = connect()
    try:
        c = conn.execute(
            "SELECT COUNT(*) FROM package_references WHERE package=? AND version=? AND build=?",
            (cname, str(version), build)
        ).fetchone()[0]
        return c
    finally:
        conn.close()

def get_package_references(name, version, build="default"):
    cname = canonicalize_name(name)
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT env_id FROM package_references WHERE package=? AND version=? AND build=?",
            (cname, str(version), build)
        ).fetchall()
        return [r[0] for r in rows]
    finally:
        conn.close()

def remove_all_references_for_package(name, version, build="default"):
    cname = canonicalize_name(name)
    conn = connect()
    try:
        with conn:
            conn.execute(
                "DELETE FROM package_references WHERE package=? AND version=? AND build=?",
                (cname, str(version), build)
            )
    finally:
        conn.close()

def upsert_env_package(env_id, name, version, build, store_path):
    cname = canonicalize_name(name)
    conn = connect()
    try:
        with conn:
            conn.execute(
                """INSERT INTO env_packages (env_id, package, version, build, store_path)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(env_id, package) DO UPDATE SET
                       version=excluded.version,
                       build=excluded.build,
                       store_path=excluded.store_path""",
                (env_id, cname, str(version), build, store_path)
            )
    finally:
        conn.close()

def remove_env_package(env_id, name):
    cname = canonicalize_name(name)
    conn = connect()
    try:
        with conn:
            conn.execute("DELETE FROM env_packages WHERE env_id=? AND package=?", (env_id, cname))
    finally:
        conn.close()

def get_env_packages(env_id):
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT package,version,build,store_path FROM env_packages WHERE env_id=?",
            (env_id,)
        ).fetchall()
        return rows
    finally:
        conn.close()

def get_unreferenced_packages():
    """Returns packages in the store that have 0 active references."""
    conn = connect()
    try:
        rows = conn.execute("""
            SELECT p.name, p.version, p.build, p.store_path
            FROM packages p
            LEFT JOIN package_references r ON p.name=r.package AND p.version=r.version AND p.build=r.build
            WHERE r.env_id IS NULL
        """).fetchall()
        return rows
    finally:
        conn.close()
