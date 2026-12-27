"""
GPDS Advanced Dependency Resolver & Runtime Isolation Validator.
Handles PEP 440/508 resolution, environment markers, extras propagation,
constraint files, hardware/CUDA build ranking, cycle detection, and
runtime sys.modules / multi-project isolation diagnostics.
"""
from dataclasses import dataclass, field
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from . import hardware
from .pep440 import (
    SimpleSpecifierSet,
    canonicalize_name,
    evaluate_marker,
    is_wheel_tag_compatible,
    parse_requirement,
    parse_version,
)


@dataclass
class ResolutionResult:
    resolved_paths: List[str] = field(default_factory=list)
    conflicts: List[str] = field(default_factory=list)
    missing: List[str] = field(default_factory=list)
    cycles: List[List[str]] = field(default_factory=list)
    selected: Dict[str, Tuple[Any, str, str]] = field(default_factory=dict)
    edges: Dict[str, List[str]] = field(default_factory=dict)
    runtime_warnings: List[str] = field(default_factory=list)


def _read_requires_from_disk(store_path: str) -> List[str]:
    sp = Path(store_path)
    reqs: List[str] = []
    if not sp.exists():
        return reqs
    for dist in sp.glob("*.dist-info"):
        meta = dist / "METADATA"
        if meta.exists():
            try:
                for line in meta.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if not line.strip():
                        break
                    if line.startswith("Requires-Dist:"):
                        req = line.split(":", 1)[1].strip()
                        if req:
                            reqs.append(req)
            except Exception:
                pass
    return reqs


def _wheel_tags_from_disk(store_path: str) -> List[str]:
    sp = Path(store_path)
    tags: List[str] = []
    if not sp.exists():
        return tags
    for dist in sp.glob("*.dist-info"):
        wf = dist / "WHEEL"
        if wf.exists():
            try:
                for line in wf.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if line.startswith("Tag:"):
                        t = line.split(":", 1)[1].strip().lower()
                        if t:
                            tags.append(t)
            except Exception:
                pass
    return tags


def is_build_compatible(
    build: str,
    store_path: Optional[str] = None,
    python_requires: Optional[str] = None,
    wheel_tags: Optional[List[str]] = None,
    check_cuda: bool = True,
) -> bool:
    """Verifies whether a stored package build, WHEEL tags, CUDA variant, and Requires-Python match."""
    if python_requires:
        py_ver = ".".join(str(x) for x in sys.version_info[:3])
        if not SimpleSpecifierSet(python_requires).contains(py_ver):
            return False

    current_abi = f"cp{sys.version_info.major}{sys.version_info.minor}"
    b_low = (build or "default").lower()
    # Check legacy cpXY build tags and compound tags (e.g., cp312-win_amd64)
    if b_low.startswith("cp") and "abi3" not in b_low:
        prefix = b_low.split("-", 1)[0]
        if prefix != current_abi:
            return False

    if check_cuda:
        cuda_var = hardware.extract_cuda_variant(b_low)
        if cuda_var and cuda_var.startswith("cu"):
            ok, _ = hardware.validate_cuda_build_compatibility(cuda_var)
            if not ok:
                return False

    tags = wheel_tags
    if tags is None and store_path:
        tags = _wheel_tags_from_disk(store_path)
    if tags:
        if not any(is_wheel_tag_compatible(t) for t in tags):
            return False

    return True


def _build_rank(build: str, current_abi: str, preferred_cuda: Optional[str]) -> Tuple[int, int]:
    b_low = (build or "default").lower()
    cuda_var = hardware.extract_cuda_variant(b_low)
    if preferred_cuda and preferred_cuda.startswith("cu"):
        if cuda_var == preferred_cuda:
            cuda_rank = 3
        elif cuda_var and cuda_var.startswith("cu"):
            cuda_rank = 2
        elif cuda_var == "cpu":
            cuda_rank = 0
        else:
            cuda_rank = 1
    else:
        cuda_rank = 1 if (not cuda_var or cuda_var == "cpu") else 0

    if b_low.startswith(current_abi):
        abi_rank = 3
    elif "abi3" in b_low:
        abi_rank = 2
    elif b_low != "default":
        abi_rank = 1
    else:
        abi_rank = 0
    return cuda_rank, abi_rank


def _detect_cycles(edges: Dict[str, List[str]]) -> List[List[str]]:
    cycles: List[List[str]] = []
    state: Dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done
    stack: List[str] = []

    def dfs(node: str):
        state[node] = 1
        stack.append(node)
        for dep in edges.get(node, []):
            dep_name = dep.split("==", 1)[0]
            st = state.get(dep_name, 0)
            if st == 1:
                idx = stack.index(dep_name)
                cyc = stack[idx:] + [dep_name]
                if cyc not in cycles:
                    cycles.append(cyc)
            elif st == 0 and dep_name in edges:
                dfs(dep_name)
        stack.pop()
        state[node] = 2

    for n in list(edges.keys()):
        if state.get(n, 0) == 0:
            dfs(n)
    return cycles


def validate_runtime_environment(selected: Dict[str, Tuple[Any, str, str]]) -> List[str]:
    """Detects if already-imported modules in sys.modules conflict with resolved store paths."""
    warnings: List[str] = []
    for pkg_name, (_ver, _bld, store_path) in selected.items():
        mod_name = pkg_name.replace("-", "_")
        mod = sys.modules.get(mod_name)
        if mod is None:
            continue
        mod_file = getattr(mod, "__file__", None)
        if not mod_file:
            continue
        try:
            mod_p = Path(mod_file).resolve()
            sp_p = Path(store_path).resolve()
            if not mod_p.is_relative_to(sp_p):
                warnings.append(
                    f"Package '{pkg_name}' is already imported from '{mod_p}' "
                    f"instead of '{sp_p}'. A separate Python process is required to isolate versions."
                )
        except Exception:
            pass
    return warnings


def resolve(
    initial_specs: List[str],
    store_packages: List[Tuple],
    fallback_specs: Optional[List[str]] = None,
    constraint_specs: Optional[List[str]] = None,
    build_preference: Optional[str] = None,
) -> ResolutionResult:
    """
    Full PEP 440/508 dependency graph resolver with backtracking, extras propagation,
    constraints, hardware/CUDA ranking, missing-dependency reporting, and cycle detection.
    """
    current_abi = f"cp{sys.version_info.major}{sys.version_info.minor}"
    has_cuda_candidates = any(
        (hardware.extract_cuda_variant(str(row[2])) or "").startswith("cu")
        for row in store_packages
        if len(row) > 2
    )
    preferred_cuda = build_preference
    if preferred_cuda is None and has_cuda_candidates:
        try:
            prof = hardware.get_hardware_profile()
            preferred_cuda = prof.get("recommended_build")
        except Exception:
            preferred_cuda = None

    # Normalize store tuples: supports 4, 5, or 11-column resolver rows from db
    by_name: Dict[str, List[Tuple[Any, Tuple[int, int], str, str, Optional[List[str]]]]] = {}
    for row in store_packages:
        name = canonicalize_name(row[0])
        ver_str = str(row[1])
        bld = row[2]
        spath = row[3]
        py_req = row[4] if len(row) > 4 else None
        wtags = None
        rdist = None
        if len(row) > 5 and row[5] is not None:
            try:
                wtags = json.loads(row[5]) if isinstance(row[5], str) else list(row[5])
            except Exception:
                wtags = None
        if len(row) > 6 and row[6] is not None:
            try:
                rdist = json.loads(row[6]) if isinstance(row[6], str) else list(row[6])
            except Exception:
                rdist = None

        if not Path(spath).exists():
            continue
        if not is_build_compatible(bld, store_path=spath, python_requires=py_req, wheel_tags=wtags):
            continue
        v = parse_version(ver_str)
        rank = _build_rank(bld, current_abi, preferred_cuda)
        by_name.setdefault(name, []).append((v, rank, bld, spath, rdist))

    for name in by_name:
        by_name[name].sort(key=lambda item: (item[0], item[1]), reverse=True)

    # Parse constraints (restrict versions without adding to install queue)
    global_constraints: Dict[str, List[Tuple[SimpleSpecifierSet, str]]] = {}
    for raw in (constraint_specs or []):
        parsed = parse_requirement(raw)
        if not parsed or not parsed[0]:
            continue
        c_name, _c_ex, c_spec, c_marker = parsed
        if c_marker and not evaluate_marker(c_marker):
            continue
        global_constraints.setdefault(c_name, []).append((c_spec, "constraint"))

    direct_constraints: Dict[str, List[Tuple[SimpleSpecifierSet, str]]] = {
        k: list(v) for k, v in global_constraints.items()
    }
    direct_extras: Dict[str, Set[str]] = {}
    direct_order: List[str] = []
    missing_direct: List[str] = []

    for raw in initial_specs:
        parsed = parse_requirement(raw)
        if not parsed or not parsed[0]:
            continue
        name, extras, spec_set, marker = parsed
        if marker and not evaluate_marker(marker):
            continue
        if name not in by_name:
            missing_direct.append(raw)
            continue
        if name not in direct_order:
            direct_order.append(name)
        direct_constraints.setdefault(name, []).append((spec_set, "project"))
        direct_extras.setdefault(name, set()).update(extras)

    for raw in (fallback_specs or []):
        parsed = parse_requirement(raw)
        if not parsed or not parsed[0]:
            continue
        name, extras, spec_set, marker = parsed
        if any(src == "project" for _, src in direct_constraints.get(name, [])):
            continue
        if marker and not evaluate_marker(marker):
            continue
        if name not in by_name:
            continue
        if name not in direct_order:
            direct_order.append(name)
        direct_constraints.setdefault(name, []).append((spec_set, "env"))
        direct_extras.setdefault(name, set()).update(extras)

    best_conflicts: List[str] = []
    req_cache: Dict[str, List[str]] = {}
    steps = 0
    MAX_STEPS = 6000

    def _get_requires(spath: str, cached_rdist: Optional[List[str]]) -> List[str]:
        if cached_rdist is not None:
            return cached_rdist
        if spath not in req_cache:
            req_cache[spath] = _read_requires_from_disk(spath)
        return req_cache[spath]

    def _satisfies_all(ver: Any, c_list: List[Tuple[SimpleSpecifierSet, str]]) -> bool:
        return all(sp.contains(ver) for sp, _ in c_list)

    def _solve(
        queue: List[str],
        chosen: Dict[str, Tuple[Any, str, str]],
        constraints: Dict[str, List[Tuple[SimpleSpecifierSet, str]]],
        extras_map: Dict[str, Set[str]],
        processed_extras: Dict[str, Set[str]],
        edges: Dict[str, List[str]],
        rdist_map: Dict[str, Optional[List[str]]],
        branch_missing: Set[str],
        require_complete: bool,
    ) -> Optional[Tuple[Dict[str, Tuple[Any, str, str]], Dict[str, List[str]], Set[str]]]:
        nonlocal steps
        steps += 1
        if steps > MAX_STEPS:
            return None

        while queue:
            pkg = queue[0]
            if pkg in chosen:
                chosen_ver, _cbld, cpath = chosen[pkg]
                pkg_cons = constraints.get(pkg, [])
                if not _satisfies_all(chosen_ver, pkg_cons):
                    details = "; ".join(f"{str(sp) or '*'} ({src})" for sp, src in pkg_cons)
                    best_conflicts.append(f"Conflict for '{pkg}': selected {chosen_ver} violates [{details}]")
                    return None
                # Re-evaluate Requires-Dist if new extras were added after pkg was chosen
                cur_ex = extras_map.get(pkg, set())
                prev_ex = processed_extras.get(pkg, set())
                if not cur_ex.issubset(prev_ex):
                    new_ex = set(cur_ex)
                    processed_extras = dict(processed_extras)
                    processed_extras[pkg] = new_ex
                    for dep_spec in _get_requires(cpath, rdist_map.get(pkg)):
                        d_parsed = parse_requirement(dep_spec)
                        if not d_parsed or not d_parsed[0]:
                            continue
                        d_name, d_extras, d_spec_set, d_marker = d_parsed
                        if d_marker and not evaluate_marker(d_marker, extras=new_ex):
                            continue
                        if d_name not in by_name:
                            if require_complete:
                                return None
                            branch_missing.add(f"{d_name}{d_spec_set} (required by {pkg}=={chosen_ver})")
                            continue
                        constraints.setdefault(d_name, []).append((d_spec_set, f"{pkg}=={chosen_ver}"))
                        extras_map.setdefault(d_name, set()).update(d_extras)
                        if d_name not in queue:
                            queue.append(d_name)
                queue = queue[1:]
                continue
            break

        if not queue:
            for pkg, info in chosen.items():
                if not _satisfies_all(info[0], constraints.get(pkg, [])):
                    details = "; ".join(f"{str(sp) or '*'} ({src})" for sp, src in constraints.get(pkg, []))
                    best_conflicts.append(f"Conflict for '{pkg}': version {info[0]} fails [{details}]")
                    return None
            return chosen, edges, branch_missing

        pkg = queue[0]
        rest_queue = queue[1:]
        c_list = constraints.get(pkg, [])
        matching = [c for c in by_name.get(pkg, []) if _satisfies_all(c[0], c_list)]

        if not matching:
            details = "; ".join(f"{str(sp) or '*'} ({src})" for sp, src in c_list)
            best_conflicts.append(f"No stored version of '{pkg}' satisfies [{details}]")
            return None

        for ver, _rank, bld, spath, rdist in matching:
            new_chosen = dict(chosen)
            new_chosen[pkg] = (ver, bld, spath)

            new_constraints = {k: list(v) for k, v in constraints.items()}
            new_extras = {k: set(v) for k, v in extras_map.items()}
            new_processed = {k: set(v) for k, v in processed_extras.items()}
            new_edges = {k: list(v) for k, v in edges.items()}
            new_rdist = dict(rdist_map)
            new_rdist[pkg] = rdist
            new_branch_missing = set(branch_missing)
            new_queue = list(rest_queue)

            parent_extras = set(new_extras.get(pkg, set()))
            new_processed[pkg] = parent_extras
            pkg_edges: List[str] = []
            conflict_found = False

            for dep_spec in _get_requires(spath, rdist):
                d_parsed = parse_requirement(dep_spec)
                if not d_parsed or not d_parsed[0]:
                    continue
                d_name, d_extras, d_spec_set, d_marker = d_parsed
                if d_marker and not evaluate_marker(d_marker, extras=parent_extras):
                    continue
                if d_name not in by_name:
                    if require_complete:
                        conflict_found = True
                        break
                    new_branch_missing.add(f"{d_name}{d_spec_set} (required by {pkg}=={ver})")
                    continue

                pkg_edges.append(f"{d_name}{d_spec_set}")
                new_constraints.setdefault(d_name, []).append((d_spec_set, f"{pkg}=={ver}"))
                new_extras.setdefault(d_name, set()).update(d_extras)

                if d_name in new_chosen:
                    if not d_spec_set.contains(new_chosen[d_name][0]):
                        best_conflicts.append(
                            f"Conflict on '{d_name}': {pkg}=={ver} requires '{d_spec_set}' "
                            f"but selected '{new_chosen[d_name][0]}'"
                        )
                        conflict_found = True
                        break
                    if not new_extras[d_name].issubset(new_processed.get(d_name, set())):
                        if d_name not in new_queue:
                            new_queue.append(d_name)
                elif d_name not in new_queue:
                    new_queue.append(d_name)

            if conflict_found:
                continue

            new_edges[pkg] = pkg_edges
            sol = _solve(
                new_queue,
                new_chosen,
                new_constraints,
                new_extras,
                new_processed,
                new_edges,
                new_rdist,
                new_branch_missing,
                require_complete,
            )
            if sol is not None:
                return sol

        return None

    # Pass 1: prefer a complete resolution with zero missing transitive dependencies
    solved = _solve(direct_order, {}, direct_constraints, direct_extras, {}, {}, {}, set(), True)
    if solved is None:
        steps = 0
        best_conflicts.clear()
        # Pass 2: allow partial resolution to report exact missing transitive deps of best branch
        solved = _solve(direct_order, {}, direct_constraints, direct_extras, {}, {}, {}, set(), False)

    if solved is None:
        return ResolutionResult(
            resolved_paths=[],
            conflicts=best_conflicts[:10],
            missing=missing_direct,
        )

    solution, raw_edges, winning_missing = solved
    all_missing = missing_direct + sorted(winning_missing)
    resolved_edges: Dict[str, List[str]] = {}
    for parent, deps in raw_edges.items():
        resolved_edges[parent] = [
            f"{d.split('==', 1)[0].split('>', 1)[0].split('<', 1)[0].split('!', 1)[0].split('~', 1)[0]}=={solution[d_name][0]}"
            if (d_name := parse_requirement(d)[0]) in solution else d
            for d in deps
        ]

    resolved_paths: List[str] = []
    for info in solution.values():
        sp = info[2]
        if sp not in resolved_paths and Path(sp).exists():
            resolved_paths.append(sp)

    return ResolutionResult(
        resolved_paths=resolved_paths,
        conflicts=[],
        missing=all_missing,
        cycles=_detect_cycles(resolved_edges),
        selected=solution,
        edges=resolved_edges,
        runtime_warnings=validate_runtime_environment(solution),
    )


def format_graph_tree(result: ResolutionResult, root_names: Optional[List[str]] = None) -> str:
    """Formats a ResolutionResult dependency graph as an ASCII tree."""
    if not result.selected:
        return "(empty dependency graph)"
    roots = root_names or list(result.selected.keys())
    lines: List[str] = []
    seen_global: Set[str] = set()

    def _walk(node: str, prefix: str, is_last: bool, path_stack: Set[str]):
        ver, bld, _ = result.selected[node]
        connector = "└── " if is_last else "├── "
        if node in path_stack:
            lines.append(f"{prefix}{connector}{node}=={ver} [{bld}] (cycle)")
            return
        lines.append(f"{prefix}{connector}{node}=={ver} [{bld}]")
        if node in seen_global:
            return
        seen_global.add(node)
        deps = result.edges.get(node, [])
        child_prefix = prefix + ("    " if is_last else "│   ")
        new_stack = path_stack | {node}
        for idx, dep in enumerate(deps):
            dep_name = dep.split("==", 1)[0]
            if dep_name in result.selected:
                _walk(dep_name, child_prefix, idx == len(deps) - 1, new_stack)

    for i, r in enumerate(roots):
        if r in result.selected:
            _walk(r, "", i == len(roots) - 1, set())
    return "\n".join(lines)
