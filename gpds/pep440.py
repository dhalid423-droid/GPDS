"""
Self-contained PEP 440 version, specifier, requirement, and environment marker engine.
Zero external dependencies required so Python startup stays clean and fast.
"""
import os
import platform
import re
import sys
from typing import Iterable, List, Optional, Tuple

try:
    from packaging.markers import Marker as _PkgMarker
    from packaging.requirements import Requirement as _PkgRequirement
    _HAS_PACKAGING = True
except Exception:
    _PkgMarker = None
    _PkgRequirement = None
    _HAS_PACKAGING = False


def canonicalize_name(name: str) -> str:
    """PEP 503 canonical name normalization."""
    return re.sub(r"[-_.]+", "-", name).lower()


class FallbackVersion:
    """Self-contained PEP 440 version parser and comparator."""

    _REGEX = re.compile(
        r"^\s*"
        r"(?:(?P<epoch>\d+)!)?"
        r"(?P<release>\d+(?:\.\d+)*)"
        r"(?P<pre>[-._]?(?P<pre_type>a|b|rc|alpha|beta|c|pre|preview)(?P<pre_num>\d*))?"
        r"(?P<post>[-._]?(?:(?P<post_type>post|rev|r)(?P<post_num>\d*)|-(?P<post_short>\d+)))?"
        r"(?P<dev>[-._]?(?P<dev_type>dev)(?P<dev_num>\d*))?"
        r"(?:\+(?P<local>[a-z0-9]+(?:[-._][a-z0-9]+)*))?"
        r"\s*$",
        re.IGNORECASE,
    )

    def __init__(self, version_str: str):
        self.raw = str(version_str).strip()
        match = self._REGEX.match(self.raw)
        if not match:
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
            pt = pre_type.lower()
            if pt == "alpha":
                pt = "a"
            elif pt == "beta":
                pt = "b"
            elif pt in ("c", "pre", "preview"):
                pt = "rc"
            self.pre = (pt, int(gd["pre_num"]) if gd["pre_num"] else 0)
        else:
            self.pre = None

        if gd.get("post_type"):
            self.post = int(gd["post_num"]) if gd["post_num"] else 0
        elif gd.get("post_short") is not None:
            self.post = int(gd["post_short"])
        else:
            self.post = None

        self.dev = (int(gd["dev_num"]) if gd["dev_num"] else 0) if gd.get("dev") else None
        raw_local = gd.get("local")
        if raw_local:
            segs = re.split(r"[-._]", raw_local)
            self.local = tuple(
                (1, int(s)) if s.isdigit() else (0, s.lower())
                for s in segs if s
            )
        else:
            self.local = None

    def without_local(self) -> "FallbackVersion":
        if self.local is None:
            return self
        v = FallbackVersion.__new__(FallbackVersion)
        v.raw = self.raw.split("+", 1)[0]
        v.epoch = self.epoch
        v.release = self.release
        v.pre = self.pre
        v.post = self.post
        v.dev = self.dev
        v.local = None
        return v

    def _pad_release(self, length: int) -> tuple:
        if len(self.release) >= length:
            return self.release
        return self.release + (0,) * (length - len(self.release))

    def _cmp_key(self, release_len: int) -> tuple:
        rel = self._pad_release(release_len)
        # PEP 440 ordering within same (epoch, release):
        # dev < pre.dev < pre < final < post.dev < post
        if self.pre is None and self.post is None and self.dev is not None:
            suffix = (-1, self.dev, "", 0, 0)
        elif self.pre is not None:
            dev_flag = 0 if self.dev is not None else 1
            post_flag = 1 if self.post is not None else 0
            suffix = (0, self.pre[0], self.pre[1], dev_flag, self.dev or 0, post_flag, self.post or 0)
        elif self.post is not None:
            dev_flag = 0 if self.dev is not None else 1
            suffix = (2, self.post, dev_flag, self.dev or 0, 0)
        else:
            suffix = (1, 0, 0, 0, 0)
        return (self.epoch, rel, suffix, self.local or ())

    def __lt__(self, other):
        if not isinstance(other, FallbackVersion):
            other = FallbackVersion(str(other))
        max_len = max(len(self.release), len(other.release))
        return self._cmp_key(max_len) < other._cmp_key(max_len)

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
        return self._cmp_key(max_len) == other._cmp_key(max_len)

    def __hash__(self):
        trimmed = list(self.release)
        while len(trimmed) > 1 and trimmed[-1] == 0:
            trimmed.pop()
        return hash((self.epoch, tuple(trimmed), self.pre, self.post, self.dev, self.local))

    def __str__(self):
        return self.raw

    def __repr__(self):
        return f"<FallbackVersion({self.raw!r})>"


def parse_version(v_str: str) -> FallbackVersion:
    if isinstance(v_str, FallbackVersion):
        return v_str
    return FallbackVersion(str(v_str).strip())


class SimpleSpecifier:
    """Evaluates a single clause such as >=1.26.4, ==2.2.*, or ~=1.26.0."""

    _REGEX = re.compile(r"^\s*(===|==|!=|<=|>=|~=|<|>)\s*(.+)$")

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
        v = parse_version(version)

        if self.target.endswith(".*"):
            prefix = self.target[:-2].strip()
            target_parts = [int(p) if p.isdigit() else 0 for p in prefix.split(".")]
            v_padded = v._pad_release(len(target_parts))
            is_match = list(v_padded[:len(target_parts)]) == target_parts
            return is_match if self.op == "==" else (not is_match if self.op == "!=" else False)

        t = parse_version(self.target)
        if self.op == "===":
            return str(v) == str(t)
        if self.op == "==":
            # PEP 440: ==1.0 matches 1.0+local when target has no local segment
            if t.local is None and v.local is not None:
                return v.without_local() == t
            return v == t
        if self.op == "!=":
            if t.local is None and v.local is not None:
                return v.without_local() != t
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
            t_rel = t.release
            if len(t_rel) <= 1:
                return v >= t
            prefix_len = len(t_rel) - 1
            if v < t:
                return False
            return v.epoch == t.epoch and v._pad_release(prefix_len)[:prefix_len] == t_rel[:prefix_len]
        return True


class SimpleSpecifierSet:
    """Evaluates comma-separated specifiers: '>=1.26.4, <2.0.0, !=1.27.0'."""

    def __init__(self, spec_str: str = ""):
        self.raw = (spec_str or "").strip()
        self.clauses: List[SimpleSpecifier] = []
        if self.raw:
            for part in self.raw.split(","):
                part = part.strip()
                if part:
                    self.clauses.append(SimpleSpecifier(part))

    def contains(self, version) -> bool:
        v = parse_version(version)
        for clause in self.clauses:
            if not clause.contains(v):
                return False
        return True

    def __contains__(self, version) -> bool:
        return self.contains(version)

    def __bool__(self) -> bool:
        return bool(self.clauses)

    def __str__(self) -> str:
        return self.raw


def _marker_context(extras: Optional[Iterable[str]] = None) -> dict:
    if hasattr(os, "uname"):
        u = os.uname()
        machine = u.machine
        sysname = u.sysname
        release = u.release
        version = u.version
    else:
        machine = platform.machine() or os.environ.get("PROCESSOR_ARCHITECTURE", "AMD64")
        sysname = "Windows" if os.name == "nt" else sys.platform
        release = platform.release()
        version = platform.version()
    return {
        "os_name": os.name,
        "sys_platform": sys.platform,
        "platform_system": sysname,
        "platform_machine": machine,
        "platform_release": release,
        "platform_version": version,
        "python_version": f"{sys.version_info.major}.{sys.version_info.minor}",
        "python_full_version": ".".join(str(x) for x in sys.version_info[:3]),
        "implementation_name": sys.implementation.name,
        "platform_python_implementation": sys.implementation.name.title(),
        "_extras": {canonicalize_name(e) for e in (extras or ()) if e},
    }


_MARKER_TOKEN_RE = re.compile(
    r"""\s*(?:
        (?P<lparen>\()
      | (?P<rparen>\))
      | (?P<op>===|==|!=|<=|>=|~=|<|>|\bnot\s+in\b|\bin\b|\band\b|\bor\b)
      | (?P<str>'[^']*'|"[^"]*")
      | (?P<ident>[A-Za-z_][A-Za-z0-9_.]*)
    )\s*""",
    re.VERBOSE,
)


def _tokenize_marker(marker_str: str) -> List[Tuple[str, str]]:
    tokens = []
    pos = 0
    while pos < len(marker_str):
        m = _MARKER_TOKEN_RE.match(marker_str, pos)
        if not m:
            return []
        kind = m.lastgroup
        val = m.group(kind)
        if kind == "str":
            val = val[1:-1]
        elif kind == "op":
            val = re.sub(r"\s+", " ", val.lower())
        tokens.append((kind, val))
        pos = m.end()
    return tokens


def evaluate_marker(marker_str: str, extras: Optional[Iterable[str]] = None) -> bool:
    """Safely evaluate PEP 508 environment markers including compound expressions and extras."""
    if not marker_str or not marker_str.strip():
        return True

    if _HAS_PACKAGING and _PkgMarker is not None:
        try:
            m = _PkgMarker(marker_str)
            extra_list = [canonicalize_name(e) for e in (extras or ()) if e]
            if not extra_list:
                return bool(m.evaluate())
            # Evaluate for each requested extra (or base environment)
            if m.evaluate({"extra": ""}):
                return True
            return any(m.evaluate({"extra": ex}) for ex in extra_list)
        except Exception:
            pass

    tokens = _tokenize_marker(marker_str)
    if not tokens:
        return False

    ctx = _marker_context(extras)
    idx = 0

    def peek() -> Optional[Tuple[str, str]]:
        return tokens[idx] if idx < len(tokens) else None

    def consume() -> Tuple[str, str]:
        nonlocal idx
        t = tokens[idx]
        idx += 1
        return t

    def resolve_val(tok: Tuple[str, str]) -> Tuple[bool, str]:
        kind, val = tok
        if kind == "str":
            return False, val
        if val == "extra":
            return True, ""
        return False, str(ctx.get(val, ""))

    def eval_cmp(lhs: Tuple[str, str], op: str, rhs: Tuple[str, str]) -> bool:
        lhs_is_extra, lhs_val = resolve_val(lhs)
        rhs_is_extra, rhs_val = resolve_val(rhs)

        if lhs_is_extra or rhs_is_extra:
            target = rhs_val if lhs_is_extra else lhs_val
            req_extras = ctx["_extras"]
            norm_target = canonicalize_name(target) if target else ""
            if op == "==":
                return norm_target in req_extras
            if op == "!=":
                return norm_target not in req_extras
            if op == "in":
                return norm_target in req_extras
            if op == "not in":
                return norm_target not in req_extras
            return False

        if op == "==":
            return lhs_val == rhs_val
        if op == "!=":
            return lhs_val != rhs_val
        if op == "===":
            return lhs_val == rhs_val
        if op == "in":
            return lhs_val in rhs_val
        if op == "not in":
            return lhs_val not in rhs_val
        if op in (">=", "<=", ">", "<", "~="):
            return SimpleSpecifier(f"{op}{rhs_val}").contains(lhs_val)
        return False

    def parse_or() -> bool:
        val = parse_and()
        while peek() == ("op", "or"):
            consume()
            rhs = parse_and()
            val = val or rhs
        return val

    def parse_and() -> bool:
        val = parse_atom()
        while peek() == ("op", "and"):
            consume()
            rhs = parse_atom()
            val = val and rhs
        return val

    def parse_atom() -> bool:
        t = peek()
        if t == ("lparen", "("):
            consume()
            val = parse_or()
            if peek() == ("rparen", ")"):
                consume()
            return val
        lhs = consume()
        op_tok = peek()
        if not op_tok or op_tok[0] != "op":
            return True
        op = consume()[1]
        rhs = consume()
        return eval_cmp(lhs, op, rhs)

    try:
        return parse_or()
    except Exception:
        return False


def current_platform_tags() -> Tuple[str, ...]:
    """Returns acceptable wheel platform tags for the running interpreter."""
    if sys.platform == "win32":
        mach = (platform.machine() or os.environ.get("PROCESSOR_ARCHITECTURE", "AMD64")).lower()
        if "arm" in mach or "aarch64" in mach:
            return ("any", "win_arm64")
        if sys.maxsize > 2**32:
            return ("any", "win_amd64")
        return ("any", "win32")
    if sys.platform == "darwin":
        return ("any", "macosx")
    return ("any", "linux", "manylinux", "musllinux")


def is_wheel_tag_compatible(tag: str) -> bool:
    """Checks a PEP 425 wheel tag (py-abi-plat) against the current interpreter and OS."""
    parts = tag.strip().lower().split("-")
    if len(parts) < 3:
        return True
    py_tag, abi_tag, plat_tag = parts[0], parts[1], parts[2]
    cur_major, cur_minor = sys.version_info.major, sys.version_info.minor
    cur_abi = f"cp{cur_major}{cur_minor}"

    # 1. Platform check
    acceptable_plats = current_platform_tags()
    if plat_tag != "any":
        if sys.platform == "win32":
            if plat_tag not in acceptable_plats:
                return False
        else:
            if not any(plat_tag == p or plat_tag.startswith(p) for p in acceptable_plats):
                return False

    # 2. ABI & Python tag check
    if abi_tag == "none":
        if py_tag.startswith("cp") and len(py_tag) >= 4:
            try:
                req_maj, req_min = int(py_tag[2]), int(py_tag[3:])
                if (cur_major, cur_minor) != (req_maj, req_min):
                    return False
            except ValueError:
                pass
        elif f"py{cur_major}" not in py_tag and "py2.py3" not in py_tag and not py_tag.startswith("py3"):
            return False
        return True

    if abi_tag == cur_abi:
        return True

    if abi_tag == "abi3" and py_tag.startswith("cp") and len(py_tag) >= 4:
        try:
            min_major = int(py_tag[2])
            min_minor = int(py_tag[3:])
            return (cur_major, cur_minor) >= (min_major, min_minor)
        except ValueError:
            return False

    return False


def parse_requirement(req_str: str):
    """
    Parses a PEP 508 requirement string into:
    (name, extras, specifier_set, marker_str)
    Handles extras, parenthesized version specs, direct URLs, and inline comments.
    """
    req_str = (req_str or "").strip().lstrip("\ufeff")
    if not req_str or req_str.startswith("#"):
        return None, [], SimpleSpecifierSet(), ""

    marker_str = ""
    if ";" in req_str:
        req_str, marker_str = req_str.split(";", 1)
        req_str = req_str.strip()
        marker_str = marker_str.strip()
    else:
        # Strip inline comment on non-marker requirement lines
        req_str = re.sub(r"\s+#.*$", "", req_str).strip()

    if not req_str:
        return None, [], SimpleSpecifierSet(), ""

    # Strip direct URL notation (pkg @ https://...)
    if "@" in req_str:
        head, _url = req_str.split("@", 1)
        req_str = head.strip()

    # Extract extras: pkg[extra1,extra2]
    extras: List[str] = []
    if "[" in req_str and "]" in req_str:
        b_idx = req_str.find("[")
        e_idx = req_str.find("]", b_idx)
        extras_raw = req_str[b_idx + 1:e_idx]
        extras = [canonicalize_name(x.strip()) for x in extras_raw.split(",") if x.strip()]
        req_str = (req_str[:b_idx] + req_str[e_idx + 1:]).strip()

    # Separate distribution name from specifiers (including parenthesized forms like 'urllib3 (<3,>=1.21)')
    name_match = re.match(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(.*)$", req_str)
    if not name_match:
        return None, [], SimpleSpecifierSet(), ""

    raw_name = name_match.group(1)
    specs = name_match.group(2).strip()
    if specs.startswith("(") and specs.endswith(")"):
        specs = specs[1:-1].strip()

    return canonicalize_name(raw_name), extras, SimpleSpecifierSet(specs), marker_str
