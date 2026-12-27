import contextlib
import json
import os
import shutil
import sqlite3
import time
import uuid
from pathlib import Path
from typing import List
from . import paths
from .pep440 import canonicalize_name

SCHEMA_VERSION = 7

_PACKAGE_EXTRA_COLUMNS = (
    ("abi_tag", "TEXT"),
    ("platform_tag", "TEXT"),
    ("cuda_tag", "TEXT"),
    ("wheel_tags", "TEXT"),
    ("requires_dist", "TEXT"),
    ("provides_extra", "TEXT"),
    ("size_bytes", "INTEGER"),
    ("install_status", "TEXT DEFAULT 'ready'"),
    ("wheel_sha256", "TEXT"),
    ("dedup_bytes", "INTEGER DEFAULT 0"),
)


def _schema_init(conn):
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA synchronous=NORMAL")
    ver = conn.execute("PRAGMA user_version").fetchone()[0]
    if ver >= SCHEMA_VERSION:
        return

    conn.execute("PRAGMA journal_mode=WAL")
    with conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS packages (
            id TEXT PRIMARY KEY,
            name TEXT,
            version TEXT,
            build TEXT,
            store_path TEXT,
            hash TEXT,
            python_requires TEXT,
            created REAL,
            abi_tag TEXT,
            platform_tag TEXT,
            cuda_tag TEXT,
            wheel_tags TEXT,
            requires_dist TEXT,
            provides_extra TEXT,
            size_bytes INTEGER,
            install_status TEXT DEFAULT 'ready',
            wheel_sha256 TEXT,
            dedup_bytes INTEGER DEFAULT 0)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS environments (
            id TEXT PRIMARY KEY,
            python TEXT,
            version TEXT,
            prefix TEXT,
            site_packages TEXT,
            registered REAL)""")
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
        conn.execute("""CREATE TABLE IF NOT EXISTS projects (
            id TEXT PRIMARY KEY,
            root_path TEXT,
            name TEXT,
            manifest_type TEXT,
            updated_at REAL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS project_packages (
            project_id TEXT,
            package TEXT,
            version TEXT,
            build TEXT,
            store_path TEXT)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS project_references (
            project_id TEXT,
            package TEXT,
            version TEXT,
            build TEXT)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS process_leases (
            lease_id TEXT PRIMARY KEY,
            pid INTEGER,
            process_start_time INTEGER DEFAULT 0,
            project_id TEXT,
            package TEXT,
            version TEXT,
            build TEXT,
            started_at REAL,
            heartbeat_at REAL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS install_transactions (
            tx_id TEXT PRIMARY KEY,
            pid INTEGER,
            process_start_time INTEGER DEFAULT 0,
            staging_dir TEXT,
            temp_dir TEXT,
            spec TEXT,
            started_at REAL,
            status TEXT DEFAULT 'active')""")
        conn.execute("""CREATE TABLE IF NOT EXISTS verification_cache (
            package TEXT,
            version TEXT,
            build TEXT,
            fingerprint TEXT,
            verified_hash TEXT,
            verified_at REAL,
            PRIMARY KEY (package, version, build))""")
        conn.execute("""CREATE TABLE IF NOT EXISTS node_packages (
            name TEXT,
            version TEXT,
            integrity TEXT DEFAULT '',
            tarball_url TEXT,
            store_path TEXT,
            created REAL,
            size_bytes INTEGER DEFAULT 0,
            verified_hash TEXT,
            verified_at REAL,
            PRIMARY KEY (name, version, integrity))""")
        conn.execute("""CREATE TABLE IF NOT EXISTS node_project_references (
            project_id TEXT,
            name TEXT,
            version TEXT,
            integrity TEXT DEFAULT '',
            PRIMARY KEY (project_id, name, version, integrity))""")

        # Migrate existing v1/v2/v3 tables cleanly without data loss
        existing_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(packages)").fetchall()
        }
        for col_name, col_type in _PACKAGE_EXTRA_COLUMNS:
            if col_name not in existing_cols:
                conn.execute(f"ALTER TABLE packages ADD COLUMN {col_name} {col_type}")

        lease_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(process_leases)").fetchall()
        }
        if "process_start_time" not in lease_cols:
            conn.execute("ALTER TABLE process_leases ADD COLUMN process_start_time INTEGER DEFAULT 0")

        node_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(node_packages)").fetchall()
        }
        for col_name, col_type in (
            ("size_bytes", "INTEGER DEFAULT 0"),
            ("verified_hash", "TEXT"),
            ("verified_at", "REAL"),
        ):
            if col_name not in node_cols:
                conn.execute(f"ALTER TABLE node_packages ADD COLUMN {col_name} {col_type}")

        conn.execute("CREATE INDEX IF NOT EXISTS idx_node_project_refs_pkg ON node_project_references (name, version, integrity)")

        conn.execute("CREATE INDEX IF NOT EXISTS idx_packages_name ON packages (name)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_packages_nvb ON packages (name, version, build)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_package_refs ON package_references (env_id, package, version, build)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_env_pkgs ON env_packages (env_id, package)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_package_references_pkg ON package_references (package, version, build)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_packages_status ON packages (install_status)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_project_refs ON project_references (project_id, package, version, build)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_project_pkgs ON project_packages (project_id, package)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_project_refs_pkg ON project_references (package, version, build)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_leases_pid ON process_leases (pid)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_leases_pkg ON process_leases (package, version, build)")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_leases_unique "
            "ON process_leases (pid, process_start_time, package, version, build)"
        )
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def connect():
    paths.ensure_dirs()
    conn = sqlite3.connect(str(paths.db_path()), timeout=30.0)
    try:
        _schema_init(conn)
    except Exception:
        conn.close()
        raise
    return conn


@contextlib.contextmanager
def session():
    """Context manager for reusing a single SQLite connection across multiple operations."""
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


def repair_database():
    """Validates or rebuilds a corrupt SQLite database and normalizes canonical package names."""
    db_file = paths.db_path()
    paths.ensure_dirs()
    if db_file.exists():
        needs_reset = False
        conn = None
        try:
            conn = sqlite3.connect(str(db_file), timeout=5.0)
            res = conn.execute("PRAGMA integrity_check").fetchone()
            if not res or res[0] != "ok":
                needs_reset = True
        except Exception:
            needs_reset = True
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

        if needs_reset:
            backup = db_file.with_name(f"gpds.db.corrupt.{int(time.time())}")
            shutil.move(str(db_file), str(backup))
            for suffix in ("-wal", "-shm"):
                side = Path(str(db_file) + suffix)
                if side.exists():
                    side.unlink(missing_ok=True)

    conn = connect()
    try:
        with conn:
            # Normalize any un-canonicalized legacy package names cleanly
            rows = conn.execute("SELECT id, name, version, build FROM packages").fetchall()
            for pid, raw_name, ver, bld in rows:
                cname = canonicalize_name(raw_name)
                if cname != raw_name:
                    exists = conn.execute(
                        "SELECT id FROM packages WHERE name=? AND version=? AND build=?",
                        (cname, ver, bld),
                    ).fetchone()
                    if exists:
                        conn.execute("DELETE FROM packages WHERE id=?", (pid,))
                        conn.execute(
                            "DELETE FROM verification_cache WHERE package=? AND version=? AND build=?",
                            (raw_name, ver, bld),
                        )
                    else:
                        conn.execute("UPDATE packages SET name=? WHERE id=?", (cname, pid))
                        conn.execute(
                            "UPDATE verification_cache SET package=? WHERE package=? AND version=? AND build=?",
                            (cname, raw_name, ver, bld),
                        )
    finally:
        conn.close()


def _normalize_py_path(python: str) -> str:
    return os.path.abspath(python)


def resolve_env_id(python: str) -> str:
    """Returns existing env_id if registered (case-insensitive on Windows), else deterministic UUID5."""
    row = get_env_by_python(python)
    if row:
        return row[0]
    norm = os.path.normcase(_normalize_py_path(python)) if os.name == "nt" else _normalize_py_path(python)
    return str(uuid.uuid5(uuid.NAMESPACE_URL, norm))


def list_packages(name_filter=None):
    conn = connect()
    try:
        if name_filter:
            cname = canonicalize_name(name_filter)
            rows = conn.execute(
                "SELECT name,version,build,store_path,hash,python_requires,created FROM packages WHERE name=? ORDER BY name,version",
                (cname,),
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
        return conn.execute(
            "SELECT name,version,build,store_path,hash,python_requires,created FROM packages WHERE name=? AND version=? AND build=?",
            (cname, str(version), build),
        ).fetchone()
    finally:
        conn.close()


def _json_col(val) -> str:
    if val is None:
        return "[]"
    if isinstance(val, str):
        return val
    return json.dumps(list(val))


def upsert_package(rec):
    cname = canonicalize_name(rec["name"])
    conn = connect()
    try:
        with conn:
            conn.execute(
                """INSERT INTO packages (
                       id, name, version, build, store_path, hash, python_requires, created,
                       abi_tag, platform_tag, cuda_tag, wheel_tags, requires_dist,
                       provides_extra, size_bytes, install_status, wheel_sha256, dedup_bytes
                   )
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(name, version, build) DO UPDATE SET
                       store_path=excluded.store_path,
                       hash=excluded.hash,
                       python_requires=excluded.python_requires,
                       abi_tag=COALESCE(excluded.abi_tag, packages.abi_tag),
                       platform_tag=COALESCE(excluded.platform_tag, packages.platform_tag),
                       cuda_tag=COALESCE(excluded.cuda_tag, packages.cuda_tag),
                       wheel_tags=COALESCE(excluded.wheel_tags, packages.wheel_tags),
                       requires_dist=COALESCE(excluded.requires_dist, packages.requires_dist),
                       provides_extra=COALESCE(excluded.provides_extra, packages.provides_extra),
                       size_bytes=COALESCE(excluded.size_bytes, packages.size_bytes),
                       install_status=COALESCE(excluded.install_status, 'ready'),
                       wheel_sha256=COALESCE(excluded.wheel_sha256, packages.wheel_sha256),
                       dedup_bytes=COALESCE(excluded.dedup_bytes, packages.dedup_bytes)""",
                (
                    rec["id"],
                    cname,
                    str(rec["version"]),
                    rec.get("build", "default"),
                    rec["store_path"],
                    rec.get("hash"),
                    rec.get("python_requires"),
                    rec.get("created", time.time()),
                    rec.get("abi_tag"),
                    rec.get("platform_tag"),
                    rec.get("cuda_tag"),
                    _json_col(rec.get("wheel_tags")) if "wheel_tags" in rec else None,
                    _json_col(rec.get("requires_dist")) if "requires_dist" in rec else None,
                    _json_col(rec.get("provides_extra")) if "provides_extra" in rec else None,
                    rec.get("size_bytes"),
                    rec.get("install_status", "ready"),
                    rec.get("wheel_sha256"),
                    rec.get("dedup_bytes", 0),
                ),
            )
            fingerprint = rec.get("fingerprint")
            if fingerprint:
                conn.execute(
                    """INSERT INTO verification_cache
                       (package, version, build, fingerprint, verified_hash, verified_at)
                       VALUES (?, ?, ?, ?, ?, ?)
                       ON CONFLICT(package, version, build) DO UPDATE SET
                           fingerprint=excluded.fingerprint,
                           verified_hash=excluded.verified_hash,
                           verified_at=excluded.verified_at""",
                    (
                        cname,
                        str(rec["version"]),
                        rec.get("build", "default"),
                        fingerprint,
                        rec.get("hash"),
                        time.time(),
                    ),
                )
    finally:
        conn.close()


def get_packages_for_resolver():
    """Returns full indexed package rows for zero-disk-I/O dependency resolution."""
    conn = connect()
    try:
        return conn.execute(
            """SELECT name, version, build, store_path, python_requires,
                      wheel_tags, requires_dist, provides_extra, cuda_tag,
                      abi_tag, platform_tag
               FROM packages
               WHERE install_status IS NULL OR install_status='ready'"""
        ).fetchall()
    finally:
        conn.close()


def get_package_details(name_filter=None):
    """Returns extended package rows including size_bytes and cuda_tag."""
    conn = connect()
    try:
        if name_filter:
            cname = canonicalize_name(name_filter)
            return conn.execute(
                """SELECT name, version, build, store_path, hash, python_requires, created,
                          abi_tag, platform_tag, cuda_tag, size_bytes
                   FROM packages WHERE name=? ORDER BY name, version""",
                (cname,),
            ).fetchall()
        return conn.execute(
            """SELECT name, version, build, store_path, hash, python_requires, created,
                      abi_tag, platform_tag, cuda_tag, size_bytes
               FROM packages ORDER BY name, version"""
        ).fetchall()
    finally:
        conn.close()


def delete_package(name, version, build="default"):
    cname = canonicalize_name(name)
    conn = connect()
    try:
        with conn:
            conn.execute(
                "DELETE FROM packages WHERE name=? AND version=? AND build=?",
                (cname, str(version), build),
            )
            conn.execute(
                "DELETE FROM verification_cache WHERE package=? AND version=? AND build=?",
                (cname, str(version), build),
            )
    finally:
        conn.close()


def get_verification_map():
    """Returns {(package, version, build): (fingerprint, verified_hash)}."""
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT package, version, build, fingerprint, verified_hash FROM verification_cache"
        ).fetchall()
        return {(r[0], r[1], r[2]): (r[3], r[4]) for r in rows}
    finally:
        conn.close()


def set_verifications(entries):
    """Bulk-updates the incremental verification cache in a single transaction."""
    if not entries:
        return
    now = time.time()
    conn = connect()
    try:
        with conn:
            conn.executemany(
                """INSERT INTO verification_cache
                   (package, version, build, fingerprint, verified_hash, verified_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(package, version, build) DO UPDATE SET
                       fingerprint=excluded.fingerprint,
                       verified_hash=excluded.verified_hash,
                       verified_at=excluded.verified_at""",
                [(name, version, build, fp, digest, now) for name, version, build, fp, digest in entries],
            )
    finally:
        conn.close()


def set_verification(name, version, build, fingerprint, verified_hash):
    set_verifications([(canonicalize_name(name), str(version), build, fingerprint, verified_hash)])


def list_envs():
    conn = connect()
    try:
        return conn.execute(
            "SELECT id,python,version,prefix,site_packages,registered FROM environments ORDER BY registered"
        ).fetchall()
    finally:
        conn.close()


def upsert_env(rec):
    conn = connect()
    try:
        with conn:
            conn.execute(
                """INSERT INTO environments (id,python,version,prefix,site_packages,registered)
                   VALUES (?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                       python=excluded.python,
                       version=excluded.version,
                       prefix=excluded.prefix,
                       site_packages=CASE WHEN excluded.site_packages != '' THEN excluded.site_packages ELSE environments.site_packages END,
                       registered=excluded.registered""",
                (
                    rec["id"],
                    rec["python"],
                    rec["version"],
                    rec["prefix"],
                    rec.get("site_packages", ""),
                    rec.get("registered", time.time()),
                ),
            )
    finally:
        conn.close()


def get_env_by_python(python):
    conn = connect()
    try:
        # Try exact, then case-insensitive normalized match
        row = conn.execute(
            "SELECT id,python,version,prefix,site_packages,registered FROM environments WHERE python=?",
            (python,),
        ).fetchone()
        if row:
            return row
        norm = os.path.abspath(python)
        row = conn.execute(
            "SELECT id,python,version,prefix,site_packages,registered FROM environments WHERE LOWER(python)=LOWER(?)",
            (norm,),
        ).fetchone()
        if row:
            return row
        if os.name == "nt":
            normcase = os.path.normcase(norm)
            for r in conn.execute("SELECT id,python,version,prefix,site_packages,registered FROM environments"):
                if os.path.normcase(os.path.abspath(r[1])) == normcase:
                    return r
        return None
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
                (env_id, cname, str(version), build),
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
                (env_id, cname, str(version), build),
            )
    finally:
        conn.close()


def reference_count(name, version, build="default"):
    cname = canonicalize_name(name)
    reap_dead_leases()
    conn = connect()
    try:
        env_cnt = conn.execute(
            "SELECT COUNT(*) FROM package_references WHERE package=? AND version=? AND build=?",
            (cname, str(version), build),
        ).fetchone()[0]
        proj_cnt = conn.execute(
            "SELECT COUNT(*) FROM project_references WHERE package=? AND version=? AND build=?",
            (cname, str(version), build),
        ).fetchone()[0]
        lease_cnt = conn.execute(
            "SELECT COUNT(DISTINCT pid) FROM process_leases WHERE package=? AND version=? AND build=?",
            (cname, str(version), build),
        ).fetchone()[0]
        return env_cnt + proj_cnt + lease_cnt
    finally:
        conn.close()


def get_package_references(name, version, build="default"):
    cname = canonicalize_name(name)
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT env_id FROM package_references WHERE package=? AND version=? AND build=?",
            (cname, str(version), build),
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
                (cname, str(version), build),
            )
            conn.execute(
                "DELETE FROM project_references WHERE package=? AND version=? AND build=?",
                (cname, str(version), build),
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
                (env_id, cname, str(version), build, store_path),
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
        return conn.execute(
            "SELECT package,version,build,store_path FROM env_packages WHERE env_id=?",
            (env_id,),
        ).fetchall()
    finally:
        conn.close()


def get_unreferenced_packages():
    """Returns packages in the store that have 0 env, project, and live process lease references."""
    reap_dead_leases()
    conn = connect()
    try:
        return conn.execute("""
            SELECT p.name, p.version, p.build, p.store_path
            FROM packages p
            LEFT JOIN package_references r ON p.name=r.package AND p.version=r.version AND p.build=r.build
            LEFT JOIN project_references pr ON p.name=pr.package AND p.version=pr.version AND p.build=pr.build
            LEFT JOIN process_leases l ON p.name=l.package AND p.version=l.version AND p.build=l.build
            WHERE r.env_id IS NULL AND pr.project_id IS NULL AND l.lease_id IS NULL
        """).fetchall()
    finally:
        conn.close()


def upsert_node_package(rec):
    conn = connect()
    try:
        with conn:
            conn.execute(
                """INSERT INTO node_packages (
                       name, version, integrity, tarball_url, store_path, created,
                       size_bytes, verified_hash, verified_at
                   )
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(name, version, integrity) DO UPDATE SET
                       tarball_url=CASE WHEN excluded.tarball_url != '' THEN excluded.tarball_url ELSE node_packages.tarball_url END,
                       store_path=excluded.store_path,
                       size_bytes=COALESCE(NULLIF(excluded.size_bytes, 0), node_packages.size_bytes),
                       verified_hash=COALESCE(excluded.verified_hash, node_packages.verified_hash),
                       verified_at=COALESCE(excluded.verified_at, node_packages.verified_at)""",
                (
                    rec["name"],
                    str(rec["version"]),
                    rec.get("integrity", "") or "",
                    rec.get("tarball_url", "") or "",
                    rec["store_path"],
                    rec.get("created", time.time()),
                    int(rec.get("size_bytes") or 0),
                    rec.get("verified_hash"),
                    rec.get("verified_at"),
                ),
            )
    finally:
        conn.close()


def get_node_package(name, version, integrity=""):
    conn = connect()
    try:
        return conn.execute(
            "SELECT name,version,integrity,tarball_url,store_path,created FROM node_packages WHERE name=? AND version=? AND integrity=?",
            (name, str(version), integrity or ""),
        ).fetchone()
    finally:
        conn.close()


def list_node_packages(name_filter=None):
    conn = connect()
    try:
        if name_filter:
            return conn.execute(
                "SELECT name,version,integrity,tarball_url,store_path,created FROM node_packages WHERE name=? ORDER BY name,version",
                (name_filter,),
            ).fetchall()
        return conn.execute(
            "SELECT name,version,integrity,tarball_url,store_path,created FROM node_packages ORDER BY name,version"
        ).fetchall()
    finally:
        conn.close()


def get_node_package_details(name_filter=None):
    conn = connect()
    try:
        if name_filter:
            return conn.execute(
                """SELECT name,version,integrity,tarball_url,store_path,created,
                          COALESCE(size_bytes,0),verified_hash,verified_at
                   FROM node_packages WHERE name=? ORDER BY name,version""",
                (name_filter,),
            ).fetchall()
        return conn.execute(
            """SELECT name,version,integrity,tarball_url,store_path,created,
                      COALESCE(size_bytes,0),verified_hash,verified_at
               FROM node_packages ORDER BY name,version"""
        ).fetchall()
    finally:
        conn.close()


def set_node_verification(name, version, integrity, verified_hash):
    conn = connect()
    try:
        with conn:
            conn.execute(
                """UPDATE node_packages
                   SET verified_hash=?, verified_at=?
                   WHERE name=? AND version=? AND integrity=?""",
                (verified_hash, time.time(), name, str(version), integrity or ""),
            )
    finally:
        conn.close()


def delete_node_package(name, version, integrity=""):
    conn = connect()
    try:
        with conn:
            conn.execute(
                "DELETE FROM node_packages WHERE name=? AND version=? AND integrity=?",
                (name, str(version), integrity or ""),
            )
    finally:
        conn.close()


def remove_all_node_references_for_package(name, version, integrity=""):
    conn = connect()
    try:
        with conn:
            conn.execute(
                "DELETE FROM node_project_references WHERE name=? AND version=? AND integrity=?",
                (name, str(version), integrity or ""),
            )
    finally:
        conn.close()


def bind_node_project_packages(root_path: str, entries, project_name: str = None) -> str:
    """Atomically replaces a project's Node package references in the DB."""
    abs_root = os.path.abspath(root_path)
    pid = resolve_project_id(abs_root)
    proj_name = project_name or Path(abs_root).name
    conn = connect()
    try:
        with conn:
            existing_proj = conn.execute(
                "SELECT manifest_type FROM projects WHERE id=?", (pid,)
            ).fetchone()
            if existing_proj:
                mtype = existing_proj[0] or "package.json"
                if "npm" not in mtype and "package.json" not in mtype:
                    mtype = f"{mtype}+npm"
            else:
                mtype = "package.json"
            conn.execute(
                """INSERT INTO projects (id, root_path, name, manifest_type, updated_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                       root_path=excluded.root_path,
                       name=excluded.name,
                       manifest_type=excluded.manifest_type,
                       updated_at=excluded.updated_at""",
                (pid, abs_root, proj_name, mtype, time.time()),
            )
            conn.execute("DELETE FROM node_project_references WHERE project_id=?", (pid,))
            rows = []
            seen = set()
            for e in entries or []:
                key = (pid, e["name"], str(e["version"]), e.get("integrity", "") or "")
                if key not in seen:
                    seen.add(key)
                    rows.append(key)
            if rows:
                conn.executemany(
                    """INSERT OR IGNORE INTO node_project_references
                       (project_id, name, version, integrity)
                       VALUES (?, ?, ?, ?)""",
                    rows,
                )
        return pid
    finally:
        conn.close()


def unbind_node_project(root_path: str) -> int:
    pid = resolve_project_id(root_path)
    conn = connect()
    try:
        with conn:
            cur = conn.execute("DELETE FROM node_project_references WHERE project_id=?", (pid,))
            return cur.rowcount
    finally:
        conn.close()


def unbind_node_project_package(root_path: str, name: str):
    pid = resolve_project_id(root_path)
    conn = connect()
    try:
        with conn:
            rows = conn.execute(
                "SELECT version, integrity FROM node_project_references WHERE project_id=? AND name=?",
                (pid, name),
            ).fetchall()
            conn.execute(
                "DELETE FROM node_project_references WHERE project_id=? AND name=?",
                (pid, name),
            )
            return rows
    finally:
        conn.close()


def node_reference_count(name: str, version: str, integrity: str = None) -> int:
    conn = connect()
    try:
        if integrity is None:
            return conn.execute(
                "SELECT COUNT(*) FROM node_project_references WHERE name=? AND version=?",
                (name, str(version)),
            ).fetchone()[0]
        return conn.execute(
            "SELECT COUNT(*) FROM node_project_references WHERE name=? AND version=? AND integrity=?",
            (name, str(version), integrity or ""),
        ).fetchone()[0]
    finally:
        conn.close()


def get_node_reference_counts_map():
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT name, version, integrity, COUNT(*) FROM node_project_references GROUP BY name, version, integrity"
        ).fetchall()
        return {(r[0], r[1], r[2]): r[3] for r in rows}
    finally:
        conn.close()


def get_unreferenced_node_packages():
    conn = connect()
    try:
        return conn.execute(
            """SELECT np.name, np.version, np.integrity, np.store_path, COALESCE(np.size_bytes, 0)
               FROM node_packages np
               LEFT JOIN node_project_references nr
                 ON np.name=nr.name AND np.version=nr.version AND np.integrity=nr.integrity
               WHERE nr.project_id IS NULL"""
        ).fetchall()
    finally:
        conn.close()


def get_node_storage_analytics():
    conn = connect()
    try:
        pkg_rows = conn.execute(
            "SELECT name, version, integrity, store_path, COALESCE(size_bytes, 0) FROM node_packages"
        ).fetchall()
        ref_rows = conn.execute(
            "SELECT name, version, integrity, COUNT(*) FROM node_project_references GROUP BY name, version, integrity"
        ).fetchall()
        proj_rows = conn.execute(
            """SELECT p.id, p.root_path, p.name, COUNT(nr.name)
               FROM projects p
               INNER JOIN node_project_references nr ON p.id = nr.project_id
               GROUP BY p.id"""
        ).fetchall()
    finally:
        conn.close()

    ref_map = {(r[0], r[1], r[2]): r[3] for r in ref_rows}
    total_bytes = 0
    unique_bytes = 0
    shared_bytes = 0
    naive_bytes = 0
    reclaimable_bytes = 0
    unused_packages = []
    by_version = []

    for name, ver, integrity, sp, sz in pkg_rows:
        key = (name, ver, integrity)
        if not sz and sp and Path(sp).exists():
            try:
                sz = sum(f.stat().st_size for f in Path(sp).rglob("*") if f.is_file())
            except OSError:
                sz = 0
        rc = ref_map.get(key, 0)
        total_bytes += sz
        naive_bytes += sz * (rc if rc > 0 else 1)
        if rc >= 2:
            shared_bytes += sz
        elif rc == 1:
            unique_bytes += sz
        else:
            unused_packages.append((name, ver, integrity, sz))
            reclaimable_bytes += sz
        by_version.append({
            "name": name,
            "version": ver,
            "integrity": integrity,
            "size_bytes": sz,
            "project_refs": rc,
        })

    return {
        "package_count": len(pkg_rows),
        "total_bytes": total_bytes,
        "unique_bytes": unique_bytes,
        "shared_bytes": shared_bytes,
        "duplicate_avoided_bytes": max(0, naive_bytes - total_bytes),
        "reclaimable_bytes": reclaimable_bytes,
        "unused_packages": unused_packages,
        "projects": proj_rows,
        "by_version": by_version,
    }


def get_reference_counts_map():
    """Returns {(package, version, build): total_ref_count} across envs, projects, and live leases."""
    reap_dead_leases()
    counts = {}
    conn = connect()
    try:
        for sql in (
            "SELECT package, version, build, COUNT(*) FROM package_references GROUP BY package, version, build",
            "SELECT package, version, build, COUNT(*) FROM project_references GROUP BY package, version, build",
            "SELECT package, version, build, COUNT(DISTINCT pid) FROM process_leases GROUP BY package, version, build",
        ):
            for pkg, ver, bld, cnt in conn.execute(sql).fetchall():
                k = (pkg, ver, bld)
                counts[k] = counts.get(k, 0) + cnt
        return counts
    finally:
        conn.close()


def bind_env_packages_batch(env_id: str, items):
    """Atomically binds multiple (name, version, build, store_path) items to env_id,
    replacing stale references for upgraded packages in a single transaction."""
    if not items:
        return
    conn = connect()
    try:
        with conn:
            existing = {
                canonicalize_name(r[0]): (r[1], r[2])
                for r in conn.execute(
                    "SELECT package, version, build FROM env_packages WHERE env_id=?",
                    (env_id,),
                ).fetchall()
            }
            for item in items:
                cname = canonicalize_name(item["name"])
                ver = str(item["version"])
                bld = item.get("build", "default")
                sp = item["store_path"]
                old = existing.get(cname)
                if old and old != (ver, bld):
                    conn.execute(
                        "DELETE FROM package_references WHERE env_id=? AND package=? AND version=? AND build=?",
                        (env_id, cname, old[0], old[1]),
                    )
                conn.execute(
                    "INSERT OR IGNORE INTO package_references (env_id, package, version, build) VALUES (?, ?, ?, ?)",
                    (env_id, cname, ver, bld),
                )
                conn.execute(
                    """INSERT INTO env_packages (env_id, package, version, build, store_path)
                       VALUES (?, ?, ?, ?, ?)
                       ON CONFLICT(env_id, package) DO UPDATE SET
                           version=excluded.version,
                           build=excluded.build,
                           store_path=excluded.store_path""",
                    (env_id, cname, ver, bld, sp),
                )
                existing[cname] = (ver, bld)
    finally:
        conn.close()


_WIN32_KERNEL32 = None


def _get_win32_kernel32():
    """Returns a kernel32 WinDLL instance with explicit 64-bit-safe argtypes and restype."""
    global _WIN32_KERNEL32
    if _WIN32_KERNEL32 is not None:
        return _WIN32_KERNEL32
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.GetExitCodeProcess.restype = wintypes.BOOL
    k32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    k32.GetProcessTimes.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    _WIN32_KERNEL32 = k32
    return k32


def get_process_start_time(pid: int) -> int:
    """Returns a process creation timestamp token (Windows FILETIME 64-bit int or POSIX /proc starttime)
    to guard against OS PID reuse."""
    if not pid or pid <= 0:
        return 0
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            k32 = _get_win32_kernel32()
            handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle or handle == wintypes.HANDLE(-1).value:
                return 0
            try:
                ct = wintypes.FILETIME()
                et = wintypes.FILETIME()
                kt = wintypes.FILETIME()
                ut = wintypes.FILETIME()
                if k32.GetProcessTimes(handle, ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut)):
                    return (int(ct.dwHighDateTime) << 32) | int(ct.dwLowDateTime)
            finally:
                k32.CloseHandle(handle)
        except Exception:
            return 0
    else:
        try:
            stat_path = Path(f"/proc/{int(pid)}/stat")
            if stat_path.is_file():
                txt = stat_path.read_text(encoding="utf-8", errors="ignore")
                rparen = txt.rfind(")")
                if rparen != -1:
                    fields = txt[rparen + 2:].split()
                    if len(fields) > 19:
                        return int(fields[19])
        except Exception:
            pass
    return 0


def is_pid_alive(pid: int, expected_start_time: int = 0) -> bool:
    """Checks whether a process ID is currently alive and matches expected_start_time (preventing PID reuse)."""
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            ERROR_ACCESS_DENIED = 5
            k32 = _get_win32_kernel32()
            handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle or handle == wintypes.HANDLE(-1).value:
                err = ctypes.get_last_error()
                return err == ERROR_ACCESS_DENIED
            try:
                exit_code = wintypes.DWORD()
                if not k32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return False
                if exit_code.value != STILL_ACTIVE:
                    return False
                if expected_start_time:
                    ct = wintypes.FILETIME()
                    et = wintypes.FILETIME()
                    kt = wintypes.FILETIME()
                    ut = wintypes.FILETIME()
                    if k32.GetProcessTimes(handle, ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut)):
                        actual_st = (int(ct.dwHighDateTime) << 32) | int(ct.dwLowDateTime)
                        if actual_st and actual_st != int(expected_start_time):
                            return False
                return True
            finally:
                k32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(int(pid), 0)
        if expected_start_time:
            actual_st = get_process_start_time(pid)
            if actual_st and actual_st != int(expected_start_time):
                return False
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _reap_dead_leases_in_conn(conn) -> int:
    rows = conn.execute("SELECT DISTINCT pid, COALESCE(process_start_time, 0) FROM process_leases").fetchall()
    dead_pairs = [(r[0], r[1]) for r in rows if not is_pid_alive(r[0], r[1])]
    if not dead_pairs:
        return 0
    total = 0
    for dpid, dst in dead_pairs:
        cur = conn.execute(
            "DELETE FROM process_leases WHERE pid=? AND COALESCE(process_start_time, 0)=?",
            (dpid, dst),
        )
        total += cur.rowcount
    return total


def reap_dead_leases() -> int:
    """Removes process leases whose owning PID has terminated or been reused (crash recovery)."""
    conn = connect()
    try:
        with conn:
            return _reap_dead_leases_in_conn(conn)
    finally:
        conn.close()


def acquire_leases_checked(pid: int, project_id: str, items, require_ready: bool = True):
    """Atomically acquires active process leases inside a BEGIN IMMEDIATE transaction.

    When require_ready=True, verifies that each package exists in 'packages', has
    install_status='ready', and exists on disk before issuing a lease.
    Deduplicates on (pid, process_start_time, package, version, build).
    Returns (lease_ids, unavailable_items).
    """
    if not items:
        return [], []
    now = time.time()
    start_time = get_process_start_time(int(pid))
    conn = connect()
    try:
        conn.isolation_level = None
        conn.execute("BEGIN IMMEDIATE")
        try:
            _reap_dead_leases_in_conn(conn)
            lease_ids = []
            unavailable = []
            rows = []
            for item in items:
                cname = canonicalize_name(item["name"])
                ver = str(item["version"])
                bld = item.get("build", "default")
                pkg_row = conn.execute(
                    "SELECT COALESCE(install_status, 'ready'), store_path FROM packages WHERE name=? AND version=? AND build=?",
                    (cname, ver, bld),
                ).fetchone()
                if require_ready:
                    if pkg_row is None or pkg_row[0] != "ready" or not pkg_row[1] or not Path(pkg_row[1]).exists():
                        unavailable.append((cname, ver, bld))
                        continue
                elif pkg_row is not None and pkg_row[0] == "deleting":
                    unavailable.append((cname, ver, bld))
                    continue

                existing = conn.execute(
                    """SELECT lease_id FROM process_leases
                       WHERE pid=? AND process_start_time=? AND package=? AND version=? AND build=?""",
                    (int(pid), start_time, cname, ver, bld),
                ).fetchone()
                if existing:
                    conn.execute("UPDATE process_leases SET heartbeat_at=? WHERE lease_id=?", (now, existing[0]))
                    lease_ids.append(existing[0])
                else:
                    lid = str(uuid.uuid4())
                    lease_ids.append(lid)
                    rows.append((lid, int(pid), start_time, str(project_id or ""), cname, ver, bld, now, now))
            if rows:
                conn.executemany(
                    """INSERT INTO process_leases
                       (lease_id, pid, process_start_time, project_id, package, version, build, started_at, heartbeat_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    rows,
                )
            conn.execute("COMMIT")
            return lease_ids, unavailable
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def acquire_leases(pid: int, project_id: str, items) -> List[str]:
    """Acquires active process leases for a list of (name, version, build) items."""
    lease_ids, _unavail = acquire_leases_checked(pid, project_id, items, require_ready=False)
    return lease_ids


def try_begin_package_delete(name: str, version: str, build: str = "default") -> bool:
    """Atomically checks all references + live leases and marks package 'deleting' if unreferenced."""
    cname = canonicalize_name(name)
    conn = connect()
    try:
        conn.isolation_level = None
        conn.execute("BEGIN IMMEDIATE")
        try:
            _reap_dead_leases_in_conn(conn)
            env_cnt = conn.execute(
                "SELECT COUNT(*) FROM package_references WHERE package=? AND version=? AND build=?",
                (cname, str(version), build),
            ).fetchone()[0]
            proj_cnt = conn.execute(
                "SELECT COUNT(*) FROM project_references WHERE package=? AND version=? AND build=?",
                (cname, str(version), build),
            ).fetchone()[0]
            lease_cnt = conn.execute(
                "SELECT COUNT(*) FROM process_leases WHERE package=? AND version=? AND build=?",
                (cname, str(version), build),
            ).fetchone()[0]
            if (env_cnt + proj_cnt + lease_cnt) > 0:
                conn.execute("ROLLBACK")
                return False
            conn.execute(
                "UPDATE packages SET install_status='deleting' WHERE name=? AND version=? AND build=?",
                (cname, str(version), build),
            )
            conn.execute("COMMIT")
            return True
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def abort_package_delete(name: str, version: str, build: str = "default") -> None:
    cname = canonicalize_name(name)
    conn = connect()
    try:
        with conn:
            conn.execute(
                "UPDATE packages SET install_status='ready' WHERE name=? AND version=? AND build=? AND install_status='deleting'",
                (cname, str(version), build),
            )
    finally:
        conn.close()


def begin_install_tx(staging_dir: str, spec: str = "") -> str:
    tx_id = str(uuid.uuid4())
    pid = os.getpid()
    st = get_process_start_time(pid)
    conn = connect()
    try:
        with conn:
            conn.execute(
                """INSERT INTO install_transactions
                   (tx_id, pid, process_start_time, staging_dir, temp_dir, spec, started_at, status)
                   VALUES (?, ?, ?, ?, '', ?, ?, 'active')""",
                (tx_id, pid, st, str(staging_dir), str(spec), time.time()),
            )
        return tx_id
    finally:
        conn.close()


def update_install_tx_temp(tx_id: str, temp_dir: str) -> None:
    conn = connect()
    try:
        with conn:
            conn.execute(
                "UPDATE install_transactions SET temp_dir=? WHERE tx_id=?",
                (str(temp_dir), tx_id),
            )
    finally:
        conn.close()


def finish_install_tx(tx_id: str) -> None:
    conn = connect()
    try:
        with conn:
            conn.execute("DELETE FROM install_transactions WHERE tx_id=?", (tx_id,))
    finally:
        conn.close()


def get_active_install_paths() -> set:
    """Reaps dead-PID install transactions and returns paths owned by currently running installers."""
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT tx_id, pid, COALESCE(process_start_time, 0), staging_dir, temp_dir FROM install_transactions"
        ).fetchall()
        active_paths = set()
        dead_tx = []
        for tx_id, pid, st, sdir, tdir in rows:
            if is_pid_alive(pid, st):
                if sdir:
                    active_paths.add(os.path.normcase(os.path.abspath(sdir)))
                if tdir:
                    active_paths.add(os.path.normcase(os.path.abspath(tdir)))
            else:
                dead_tx.append(tx_id)
        if dead_tx:
            with conn:
                placeholders = ",".join("?" for _ in dead_tx)
                conn.execute(f"DELETE FROM install_transactions WHERE tx_id IN ({placeholders})", dead_tx)
        return active_paths
    finally:
        conn.close()


def release_leases(pid: int = None, lease_ids=None) -> int:
    """Releases active leases by PID or explicit lease_ids."""
    conn = connect()
    try:
        with conn:
            if lease_ids:
                placeholders = ",".join("?" for _ in lease_ids)
                cur = conn.execute(
                    f"DELETE FROM process_leases WHERE lease_id IN ({placeholders})",
                    list(lease_ids),
                )
                return cur.rowcount
            if pid is not None:
                cur = conn.execute("DELETE FROM process_leases WHERE pid=?", (int(pid),))
                return cur.rowcount
        return 0
    finally:
        conn.close()


def list_active_leases():
    """Returns live process leases after reaping dead PIDs."""
    reap_dead_leases()
    conn = connect()
    try:
        return conn.execute(
            """SELECT lease_id, pid, project_id, package, version, build, started_at, heartbeat_at
               FROM process_leases ORDER BY started_at DESC"""
        ).fetchall()
    finally:
        conn.close()


def has_active_lease(name: str, version: str, build: str = "default") -> bool:
    reap_dead_leases()
    cname = canonicalize_name(name)
    conn = connect()
    try:
        row = conn.execute(
            "SELECT 1 FROM process_leases WHERE package=? AND version=? AND build=? LIMIT 1",
            (cname, str(version), build),
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def resolve_project_id(root_path: str) -> str:
    norm = os.path.normcase(os.path.abspath(root_path)) if os.name == "nt" else os.path.abspath(root_path)
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"project://{norm}"))


def upsert_project(root_path: str, name: str = None, manifest_type: str = "gpds.toml") -> str:
    abs_root = os.path.abspath(root_path)
    pid = resolve_project_id(abs_root)
    proj_name = name or Path(abs_root).name
    conn = connect()
    try:
        with conn:
            conn.execute(
                """INSERT INTO projects (id, root_path, name, manifest_type, updated_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                       root_path=excluded.root_path,
                       name=excluded.name,
                       manifest_type=excluded.manifest_type,
                       updated_at=excluded.updated_at""",
                (pid, abs_root, proj_name, manifest_type, time.time()),
            )
        return pid
    finally:
        conn.close()


def bind_project_packages_batch(root_path: str, items, project_name: str = None, manifest_type: str = "gpds.toml") -> str:
    """Atomically binds packages to a project in project_references and project_packages."""
    pid = upsert_project(root_path, name=project_name, manifest_type=manifest_type)
    if not items:
        return pid
    conn = connect()
    try:
        with conn:
            existing = {
                canonicalize_name(r[0]): (r[1], r[2])
                for r in conn.execute(
                    "SELECT package, version, build FROM project_packages WHERE project_id=?",
                    (pid,),
                ).fetchall()
            }
            for item in items:
                cname = canonicalize_name(item["name"])
                ver = str(item["version"])
                bld = item.get("build", "default")
                sp = item["store_path"]
                old = existing.get(cname)
                if old and old != (ver, bld):
                    conn.execute(
                        "DELETE FROM project_references WHERE project_id=? AND package=? AND version=? AND build=?",
                        (pid, cname, old[0], old[1]),
                    )
                conn.execute(
                    "INSERT OR IGNORE INTO project_references (project_id, package, version, build) VALUES (?, ?, ?, ?)",
                    (pid, cname, ver, bld),
                )
                conn.execute(
                    """INSERT INTO project_packages (project_id, package, version, build, store_path)
                       VALUES (?, ?, ?, ?, ?)
                       ON CONFLICT(project_id, package) DO UPDATE SET
                           version=excluded.version,
                           build=excluded.build,
                           store_path=excluded.store_path""",
                    (pid, cname, ver, bld, sp),
                )
                existing[cname] = (ver, bld)
        return pid
    finally:
        conn.close()


def unbind_project_package(root_path: str, name: str):
    """Unbinds a package from a single project without affecting other projects or envs."""
    pid = resolve_project_id(root_path)
    cname = canonicalize_name(name)
    conn = connect()
    try:
        with conn:
            rows = conn.execute(
                "SELECT version, build FROM project_packages WHERE project_id=? AND package=?",
                (pid, cname),
            ).fetchall()
            conn.execute("DELETE FROM project_packages WHERE project_id=? AND package=?", (pid, cname))
            conn.execute("DELETE FROM project_references WHERE project_id=? AND package=?", (pid, cname))
            return rows
    finally:
        conn.close()


def get_project_packages(root_path: str):
    pid = resolve_project_id(root_path)
    conn = connect()
    try:
        return conn.execute(
            "SELECT package, version, build, store_path FROM project_packages WHERE project_id=?",
            (pid,),
        ).fetchall()
    finally:
        conn.close()


def list_projects():
    conn = connect()
    try:
        return conn.execute(
            "SELECT id, root_path, name, manifest_type, updated_at FROM projects ORDER BY updated_at DESC"
        ).fetchall()
    finally:
        conn.close()


def get_storage_analytics():
    """Returns detailed storage, deduplication, sharing, and reclaimable metrics."""
    reap_dead_leases()
    conn = connect()
    try:
        pkg_rows = conn.execute(
            "SELECT name, version, build, store_path, COALESCE(size_bytes, 0), COALESCE(dedup_bytes, 0) FROM packages"
        ).fetchall()
        env_ref_rows = conn.execute(
            "SELECT package, version, build, COUNT(*) FROM package_references GROUP BY package, version, build"
        ).fetchall()
        proj_ref_rows = conn.execute(
            "SELECT package, version, build, COUNT(*) FROM project_references GROUP BY package, version, build"
        ).fetchall()
        lease_rows = conn.execute(
            "SELECT package, version, build, COUNT(DISTINCT pid) FROM process_leases GROUP BY package, version, build"
        ).fetchall()
        projects = conn.execute(
            """SELECT p.id, p.root_path, p.name, COUNT(pr.package)
               FROM projects p
               LEFT JOIN project_references pr ON p.id = pr.project_id
               GROUP BY p.id"""
        ).fetchall()
        envs = conn.execute("SELECT COUNT(*) FROM environments").fetchone()[0]
    finally:
        conn.close()

    env_map = {(r[0], r[1], r[2]): r[3] for r in env_ref_rows}
    proj_map = {(r[0], r[1], r[2]): r[3] for r in proj_ref_rows}
    lease_map = {(r[0], r[1], r[2]): r[3] for r in lease_rows}

    total_logical_pkg_bytes = 0
    total_dedup_saved = 0
    shared_bytes = 0
    unique_pkg_bytes = 0
    naive_duplicated_bytes = 0
    unused_packages = []
    reclaimable_bytes = 0
    by_version = []

    for name, ver, bld, sp, sz, dedup in pkg_rows:
        key = (name, ver, bld)
        if not sz and sp and Path(sp).exists():
            try:
                sz = sum(f.stat().st_size for f in Path(sp).rglob("*") if f.is_file())
            except OSError:
                sz = 0
        e_cnt = env_map.get(key, 0)
        p_cnt = proj_map.get(key, 0)
        l_cnt = lease_map.get(key, 0)
        static_refs = e_cnt + p_cnt
        total_refs = static_refs + l_cnt

        total_logical_pkg_bytes += sz
        total_dedup_saved += dedup
        effective_consumers = max(1, static_refs)
        naive_duplicated_bytes += sz * (static_refs if static_refs > 0 else 1)

        if static_refs >= 2:
            shared_bytes += sz
        elif static_refs == 1:
            unique_pkg_bytes += sz

        if total_refs == 0:
            unused_packages.append((name, ver, bld, sz))
            reclaimable_bytes += max(0, sz - dedup)

        by_version.append({
            "name": name,
            "version": ver,
            "build": bld,
            "size_bytes": sz,
            "dedup_bytes": dedup,
            "env_refs": e_cnt,
            "project_refs": p_cnt,
            "active_leases": l_cnt,
        })

    actual_store_bytes = max(0, total_logical_pkg_bytes - total_dedup_saved)
    duplicate_avoided = max(0, naive_duplicated_bytes - actual_store_bytes)

    return {
        "total_logical_bytes": total_logical_pkg_bytes,
        "actual_store_bytes": actual_store_bytes,
        "dedup_saved_bytes": total_dedup_saved,
        "unique_package_bytes": unique_pkg_bytes,
        "shared_package_bytes": shared_bytes,
        "duplicate_avoided_bytes": duplicate_avoided,
        "reclaimable_bytes": reclaimable_bytes,
        "package_count": len(pkg_rows),
        "env_count": envs,
        "project_count": len(projects),
        "projects": projects,
        "unused_packages": unused_packages,
        "by_version": by_version,
    }
