import sqlite3, json, time
from . import paths

def connect():
    paths.ensure_dirs()
    conn = sqlite3.connect(str(paths.db_path()))
    conn.execute("""CREATE TABLE IF NOT EXISTS packages (
        id TEXT PRIMARY KEY, name TEXT, version TEXT, build TEXT, store_path TEXT,
        hash TEXT, python_requires TEXT, created REAL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS environments (
        id TEXT PRIMARY KEY, python TEXT, version TEXT, prefix TEXT, site_packages TEXT, registered REAL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS mappings (
        env_id TEXT, package TEXT, version TEXT, build TEXT, store_path TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS env_packages (
        env_id TEXT, package TEXT, version TEXT, build TEXT, store_path TEXT)""")
    conn.execute('CREATE TABLE IF NOT EXISTS package_references (env_id TEXT, package TEXT, version TEXT, build TEXT)')
    conn.commit()
    return conn

def list_packages():
    conn = connect()
    rows = conn.execute("SELECT name,version,build,store_path,hash,python_requires,created FROM packages ORDER BY name,version").fetchall()
    conn.close()
    return rows

def get_package(name, version, build="default"):
    conn = connect()
    row = conn.execute("SELECT name,version,build,store_path,hash,python_requires,created FROM packages WHERE name=? AND version=? AND build=?", (name,version,build)).fetchone()
    conn.close()
    return row

def upsert_package(rec):
    conn = connect()
    conn.execute("INSERT OR REPLACE INTO packages (id,name,version,build,store_path,hash,python_requires,created) VALUES (?,?,?,?,?,?,?,?)",
        (rec["id"], rec["name"], rec["version"], rec["build"], rec["store_path"], rec.get("hash"), rec.get("python_requires"), time.time()))
    conn.commit(); conn.close()

def delete_package(name, version, build="default"):
    conn = connect()
    conn.execute("DELETE FROM packages WHERE name=? AND version=? AND build=?", (name,version,build))
    conn.commit(); conn.close()

def list_envs():
    conn = connect()
    rows = conn.execute("SELECT id,python,version,prefix,site_packages,registered FROM environments ORDER BY registered").fetchall()
    conn.close()
    return rows

def upsert_env(rec):
    conn = connect()
    conn.execute("INSERT OR REPLACE INTO environments (id,python,version,prefix,site_packages,registered) VALUES (?,?,?,?,?,?)",
        (rec["id"], rec["python"], rec["version"], rec["prefix"], rec["site_packages"], time.time()))
    conn.commit(); conn.close()

def get_env_by_python(python):
    conn = connect()
    row = conn.execute("SELECT id,python,version,prefix,site_packages,registered FROM environments WHERE python=?", (python,)).fetchone()
    conn.close()
    return row

def add_reference(env_id, name, version, build="default"):
    conn = connect()
    exists = conn.execute("SELECT 1 FROM package_references WHERE env_id=? AND package=? AND version=? AND build=?", (env_id,name,version,build)).fetchone()
    if not exists:
        conn.execute("INSERT INTO package_references (env_id,package,version,build) VALUES (?,?,?,?)", (env_id,name,version,build))
    conn.commit(); conn.close()

def upsert_env_package(env_id, name, version, build, store_path):
    conn = connect()
    conn.execute("DELETE FROM env_packages WHERE env_id=? AND package=?", (env_id, name))
    conn.execute("INSERT INTO env_packages (env_id,package,version,build,store_path) VALUES (?,?,?,?,?)", (env_id,name,version,build,store_path))
    conn.commit(); conn.close()

def get_env_packages(env_id):
    conn = connect()
    rows = conn.execute("SELECT package,version,build,store_path FROM env_packages WHERE env_id=?", (env_id,)).fetchall()
    conn.close()
    return rows

def remove_reference(env_id, name, version, build="default"):
    conn = connect()
    conn.execute("DELETE FROM package_references WHERE env_id=? AND package=? AND version=? AND build=?", (env_id,name,version,build))
    conn.commit(); conn.close()

def reference_count(name, version, build="default"):
    conn = connect()
    c = conn.execute("SELECT COUNT(*) FROM package_references WHERE package=? AND version=? AND build=?", (name,version,build)).fetchone()[0]
    conn.close()
    return c

def remove_all_references_for_package(name, version, build="default"):
    conn = connect()
    conn.execute("DELETE FROM package_references WHERE package=? AND version=? AND build=?", (name,version,build))
    conn.commit(); conn.close()