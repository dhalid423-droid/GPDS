import os
import shutil
import sqlite3
import time
import uuid
from pathlib import Path
from . import paths
from .pep440 import canonicalize_name


def _schema_init(conn):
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
        conn.execute("""CREATE TABLE IF NOT EXISTS verification_cache (
            package TEXT,
            version TEXT,
            build TEXT,
            fingerprint TEXT,
            verified_hash TEXT,
            verified_at REAL,
            PRIMARY KEY (package, version, build))""")

        conn.execute("CREATE INDEX IF NOT EXISTS idx_packages_name ON packages (name)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_packages_nvb ON packages (name, version, build)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_package_refs ON package_references (env_id, package, version, build)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_env_pkgs ON env_packages (env_id, package)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_package_references_pkg ON package_references (package, version, build)")


def connect():
    paths.ensure_dirs()
    conn = sqlite3.connect(str(paths.db_path()), timeout=30.0)
    try:
        _schema_init(conn)
    except Exception:
        conn.close()
        raise
    return conn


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
                    rec.get("created", time.time()),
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
    conn = connect()
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM package_references WHERE package=? AND version=? AND build=?",
            (cname, str(version), build),
        ).fetchone()[0]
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
    """Returns packages in the store that have 0 active references."""
    conn = connect()
    try:
        return conn.execute("""
            SELECT p.name, p.version, p.build, p.store_path
            FROM packages p
            LEFT JOIN package_references r ON p.name=r.package AND p.version=r.version AND p.build=r.build
            WHERE r.env_id IS NULL
        """).fetchall()
    finally:
        conn.close()
