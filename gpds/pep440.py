"""
PEP 440 version and specifier parsing with packaging integration and self-contained fallback.
Zero external dependencies required.
"""
import os
import re
import sys

def canonicalize_name(name: str) -> str:
    """PEP 503 canonical name normalization."""
    return re.sub(r"[-_.]+", "-", name).lower()

try:
    from packaging.version import Version as _PackagingVersion
    from packaging.specifiers import SpecifierSet as _PackagingSpecifierSet
    _HAS_PACKAGING = True
except ImportError:
    _HAS_PACKAGING = False

class FallbackVersion:
    """Self-contained PEP 440 version parser for environments without `packaging`."""
    _REGEX = re.compile(
        r"^\s*"
        r"(?:(?P<epoch>\d+)!)?"
        r"(?P<release>\d+(?:\.\d+)*)"
        r"(?P<pre>[-._]?(?P<pre_type>a|b|rc|alpha|beta|c|pre|preview)(?P<pre_num>\d+))?"
        r"(?P<post>[-._]?(?P<post_type>post|rev|r)(?P<post_num>\d+))?"
        r"(?P<dev>[-._]?(?P<dev_type>dev)(?P<dev_num>\d+))?"
        r"(?:\+(?P<local>[a-z0-9]+(?:[-._][a-z0-9]+)*))?"
        r"\s*$",
        re.IGNORECASE,
    )

    def __init__(self, version_str: str):
        self.raw = str(version_str).strip()
        match = self._REGEX.match(self.raw)
        if not match:
            # Fallback to simple numeric splitting
            parts = re.split(r"[^\d]+", self.raw)
            nums = tuple(int(p) for p in parts if p.isdigit())
            self.epoch = 0
            self.release = nums or (0,)
            self.pre = None
            self.post = None
            self.dev = None
            self.local = None
            return

        gd = match.groupdict()
        self.epoch = int(gd["epoch"]) if gd["epoch"] else 0
        self.release = tuple(int(x) for x in gd["release"].split("."))
        
        pre_type = gd.get("pre_type")
        if pre_type:
            pre_type = pre_type.lower()
            if pre_type in ("alpha",): pre_type = "a"
            elif pre_type in ("beta",): pre_type = "b"
            elif pre_type in ("c", "pre", "preview"): pre_type = "rc"
            self.pre = (pre_type, int(gd["pre_num"]) if gd["pre_num"] else 0)
        else:
            self.pre = None

        post_type = gd.get("post_type")
        if post_type:
            self.post = int(gd["post_num"]) if gd["post_num"] else 0
        else:
            self.post = None

        self.dev = int(gd["dev_num"]) if gd.get("dev") else None
        self.local = gd.get("local")

    def _pad_release(self, length: int) -> tuple:
        if len(self.release) >= length:
            return self.release
        return self.release + (0,) * (length - len(self.release))

    def _key(self):
        # Comparison key: (epoch, release, pre_sort, post_sort, dev_sort)
        # Pre-releases sort BEFORE normal release (pre_sort = 0 for pre, 1 for final)
        pre_sort = (0, self.pre) if self.pre else (1, ())
        post_sort = (1, self.post) if self.post is not None else (0, ())
        dev_sort = (0, self.dev) if self.dev is not None else (1, ())
        return (self.epoch, self.release, pre_sort, post_sort, dev_sort)

    def __lt__(self, other):
        if not isinstance(other, FallbackVersion):
            other = FallbackVersion(str(other))
        max_len = max(len(self.release), len(other.release))
        s_rel = self._pad_release(max_len)
        o_rel = other._pad_release(max_len)
        s_key = (self.epoch, s_rel, (0, self.pre) if self.pre else (1, ()),
                 (1, self.post) if self.post is not None else (0, ()),
                 (0, self.dev) if self.dev is not None else (1, ()))
        o_key = (other.epoch, o_rel, (0, other.pre) if other.pre else (1, ()),
                 (1, other.post) if other.post is not None else (0, ()),
                 (0, other.dev) if other.dev is not None else (1, ()))
        return s_key < o_key

    def __le__(self, other):
        return self == other or self < other

    def __gt__(self, other):
        return not (self <= other)

    def __ge__(self, other):
        return not (self < other)

    def __eq__(self, other):
        if not isinstance(other, FallbackVersion):
            other = FallbackVersion(str(other))
        max_len = max(len(self.release), len(other.release))
        return (self.epoch == other.epoch and
                self._pad_release(max_len) == other._pad_release(max_len) and
                self.pre == other.pre and
                self.post == other.post and
                self.dev == other.dev)

    def __str__(self):
        return self.raw

    def __repr__(self):
        return f"<FallbackVersion({self.raw!r})>"


def parse_version(v_str: str):
    if _HAS_PACKAGING:
        try:
            return _PackagingVersion(str(v_str).strip())
        except Exception:
            pass
    return FallbackVersion(str(v_str).strip())


class SimpleSpecifier:
    """Evaluates a single clause such as >=1.26.4 or ==2.2.* or ~=1.26.0."""
    _REGEX = re.compile(r"^\s*(==|!=|<=|>=|<|>|~=|===)\s*(.+)$")

    def __init__(self, clause: str):
        clause = clause.strip()
        match = self._REGEX.match(clause)
        if match:
            self.op = match.group(1)
            self.target = match.group(2).strip()
        else:
            self.op = "=="
            self.target = clause

    def contains(self, version) -> bool:
        v = parse_version(version) if not hasattr(version, "release") else version
        
        # Handle wildcard ==1.26.*
        if self.target.endswith(".*"):
            prefix = self.target[:-2].strip()
            # compare prefix components
            target_parts = prefix.split(".")
            v_parts = [str(x) for x in v.release[:len(target_parts)]]
            is_match = (v_parts == target_parts)
            return is_match if self.op == "==" else not is_match

        t = parse_version(self.target)
        if self.op == "==" or self.op == "===":
            return v == t
        if self.op == "!=":
            return v != t
        if self.op == "<=":
            return v <= t
        if self.op == "<":
            return v < t
        if self.op == ">=":
            return v >= t
        if self.op == ">":
            return v > t
        if self.op == "~=":
            # Compatible release: ~=X.Y.Z -> >=X.Y.Z, ==X.Y.*
            # ~=X.Y -> >=X.Y, ==X.*
            t_rel = t.release
            if len(t_rel) <= 1:
                return v >= t
            prefix_len = len(t_rel) - 1
            if v < t:
                return False
            return v.release[:prefix_len] == t_rel[:prefix_len]
        return True


class SimpleSpecifierSet:
    """Evaluates comma-separated specifiers: '>=1.26.4, <2.0.0, !=1.27.0'."""
    def __init__(self, spec_str: str = ""):
        self.raw = spec_str or ""
        self.clauses = []
        if _HAS_PACKAGING and self.raw:
            try:
                self._pkg_spec = _PackagingSpecifierSet(self.raw)
            except Exception:
                self._pkg_spec = None
        else:
            self._pkg_spec = None

        if not self._pkg_spec and self.raw:
            for part in self.raw.split(","):
                part = part.strip()
                if part:
                    self.clauses.append(SimpleSpecifier(part))

    def contains(self, version) -> bool:
        if self._pkg_spec:
            try:
                v = _PackagingVersion(str(version)) if not isinstance(version, _PackagingVersion) else version
                return v in self._pkg_spec
            except Exception:
                pass
        v = parse_version(version)
        for clause in self.clauses:
            if not clause.contains(v):
                return False
        return True

    def __contains__(self, version):
        return self.contains(version)

    def __str__(self):
        return self.raw


def evaluate_marker(marker_str: str) -> bool:
    """Safely evaluate environment markers such as:
    sys_platform == 'win32'
    python_version >= '3.8'
    """
    if not marker_str:
        return True
    
    # Environment context
    ctx = {
        "os_name": os.name,
        "sys_platform": sys.platform,
        "platform_machine": getattr(os, "uname", lambda: None)()[4] if hasattr(os, "uname") else "AMD64",
        "python_version": f"{sys.version_info.major}.{sys.version_info.minor}",
        "python_full_version": ".".join(str(x) for x in sys.version_info[:3]),
        "implementation_name": sys.implementation.name,
        "platform_python_implementation": sys.implementation.name.title(),
    }
    
    # Try using packaging.markers if available
    if _HAS_PACKAGING:
        try:
            from packaging.markers import Marker
            m = Marker(marker_str)
            return m.evaluate()
        except Exception:
            pass

    # Basic regex-based evaluation for common simple markers
    # e.g. sys_platform == 'win32'
    m = re.match(r"^\s*([a-zA-Z_]+)\s*(==|!=|>=|<=|>|<)\s*['\"]([^'\"]+)['\"]\s*$", marker_str)
    if m:
        var_name, op, val = m.groups()
        actual = ctx.get(var_name)
        if actual is None:
            return True  # Unknown marker, allow
        if op == "==":
            return actual == val
        if op == "!=":
            return actual != val
        if op in (">=", "<=", ">", "<"):
            try:
                v_act = parse_version(actual)
                v_val = parse_version(val)
                if op == ">=": return v_act >= v_val
                if op == "<=": return v_act <= v_val
                if op == ">": return v_act > v_val
                if op == "<": return v_act < v_val
            except Exception:
                return True
    return True


def parse_requirement(req_str: str):
    """
    Parses a requirement string into:
    (name, extras, specifier_set, marker_str)
    Example:
    'requests[security] >= 2.28.0, < 3.0.0; sys_platform == "win32"'
    -> ('requests', ['security'], SimpleSpecifierSet('>= 2.28.0, < 3.0.0'), 'sys_platform == "win32"')
    """
    # Strip comments and clean
    req_str = req_str.strip().lstrip("\ufeff")
    if not req_str or req_str.startswith("#"):
        return None, [], SimpleSpecifierSet(), ""

    # Split environment marker
    marker_str = ""
    if ";" in req_str:
        req_str, marker_str = req_str.split(";", 1)
        req_str = req_str.strip()
        marker_str = marker_str.strip()

    # Split extras: pkg[extra1,extra2]
    extras = []
    if "[" in req_str and "]" in req_str:
        b_idx = req_str.find("[")
        e_idx = req_str.find("]", b_idx)
        extras_raw = req_str[b_idx + 1:e_idx]
        extras = [x.strip() for x in extras_raw.split(",") if x.strip()]
        req_str = req_str[:b_idx] + req_str[e_idx + 1:]

    # Find where specifiers start
    spec_start = re.search(r"(==|!=|<=|>=|<|>|~=|===)", req_str)
    if spec_start:
        name = req_str[:spec_start.start()].strip()
        specs = req_str[spec_start.start():].strip()
    else:
        name = req_str.strip()
        specs = ""

    norm_name = canonicalize_name(name)
    return norm_name, extras, SimpleSpecifierSet(specs), marker_str
