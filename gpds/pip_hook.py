import os, sys, subprocess, shlex

def _gpds_home():
    return os.environ.get("GPDS_HOME") or (os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "GPDS"))

def patch(pip_module):
    try:
        from pip._internal.commands.install import InstallCommand
    except Exception:
        return False
    original_run = InstallCommand.run

    def run(self, options, args):
        # Collect requirement specs from args
        specs = []
        i = 0
        # handle -r/--requirement
        req_files = []
        filtered = list(args)
        # simple parse
        new_args = []
        i = 0
        while i < len(filtered):
            a = filtered[i]
            if a in ("-r", "--requirement"):
                if i + 1 < len(filtered):
                    req_files.append(filtered[i+1])
                    i += 2
                    continue
            if a.startswith("-r") and len(a) > 2:
                req_files.append(a[2:])
                i += 1
                continue
            if a.startswith("--requirement="):
                req_files.append(a.split("=",1)[1])
                i += 1
                continue
            if a.startswith("-"):
                new_args.append(a)
                i += 1
                continue
            specs.append(a)
            new_args.append(a)
            i += 1

        # read req files
        for rf in req_files:
            try:
                with open(rf) as f:
                    for line in f:
                        line = line.strip()
                        if line and not line.startswith("#") and not line.startswith("-"):
                            specs.append(line)
            except Exception:
                pass

        if not specs:
            return original_run(self, options, args)

        # Use python module invocation
        installed = []
        for spec in specs:
            try:
                subprocess.run([sys.executable, "-m", "gpds.cli", "install", spec, "--build", "default"],
                               check=False)
                installed.append(spec)
            except Exception as e:
                sys.stderr.write(f"GPDS install error: {e}\n")
        # register environment + references
        try:
            import uuid
            sys.path.insert(0, _gpds_home())
            import gpds.db as _db
            env_id = str(uuid.uuid5(uuid.NAMESPACE_URL, sys.executable))
            _db.upsert_env({"id": env_id, "python": sys.executable, "version": sys.version.split()[0],
                            "prefix": os.path.dirname(sys.executable), "site_packages": ""})
            for spec in installed:
                name = spec.split("==")[0].split(">=")[0].split("<=")[0].split(">")[0].split("<")[0].split("!")[0].split("[")[0].split(";")[0].strip()
                # find version from store
                for r in _db.list_packages():
                    if r[0].lower() == name.lower():
                        _db.add_reference(env_id, r[0], r[1], r[2])
                        _db.upsert_env_package(env_id, r[0], r[1], r[2], r[3])
        except Exception:
            pass
        return 0

    InstallCommand.run = run
    return True