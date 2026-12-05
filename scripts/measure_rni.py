"""Zero-dependency static Refactoring Necessity Index (RNI) measurement CLI."""

from __future__ import annotations

import argparse, ast, fnmatch, json, os, re, sys, warnings
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path
from typing import Any

DEFAULT_ROOT = Path(__file__).resolve().parents[1]
WEIGHTS: dict[str, float] = {"D1": 0.20, "D2": 0.18, "D3": 0.22, "D4": 0.15, "D5": 0.15, "D6": 0.10}
FROZEN_V_ENV = 3
HOTSPOT_FIX_TOTAL = 58.0
CODE_SUBPROJECTS: tuple[str, ...] = ("Taki_Shiina_Bot", "TKS_Bot_Android", "TKS_Bot_Windows", "TKS_Bot_Linux")
FROZEN_HOTSPOTS: tuple[tuple[str, int], ...] = (
    ("Taki_Shiina_Bot/entrypoints/ws_api.py", 22),
    ("TKS_Bot_Android/feature/chat/src/main/java/com/krisslin/androidaiassistant/feature/chat/ChatViewModel.kt", 15),
    ("Taki_Shiina_Bot/entrypoints/http_api.py", 13),
    ("Taki_Shiina_Bot/services/reliable_chat_store.py", 8),
)
_CC_NODES: tuple[type[ast.AST], ...] = (
    ast.If, ast.While, ast.For, ast.AsyncFor, ast.ExceptHandler, ast.With, ast.AsyncWith, ast.IfExp, ast.Assert,
) + ((ast.match_case,) if hasattr(ast, "match_case") else ())
_DEPTH_CTRL: tuple[type[ast.AST], ...] = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.With, ast.AsyncWith)
_DEPTH_SKIP: tuple[type[ast.AST], ...] = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
_PS_BLOCK_RE = re.compile(r"<#.*?#>", re.S)
_XML_BLOCK_RE = re.compile(r"<!--.*?-->", re.S)
FROZEN_RULES: dict[str, Any] = {
    "rule_1_production_scopes": {
        "Taki_Shiina_Bot": {"extensions": [".py", ".ps1", ".sh"], "exclude": [".venv", "__pycache__", "tests"]},
        "TKS_Bot_Android": {"extensions": [".kt", ".kts", ".java"], "exclude": ["build", ".gradle", "test", "androidTest"]},
        "TKS_Bot_Windows": {"extensions": [".cs", ".xaml"], "exclude": ["bin", "obj", "Tests", "scripts"]},
        "TKS_Bot_Linux": {"base": "src/", "extensions": [".ts", ".tsx", ".js", ".mjs", ".cjs", ".css"], "exclude": ["src/selftest", "node_modules", "out", "dist", "release"], "static_style_exempt_extensions": [".css"]},
        "scripts_and_root": {"extensions": [".py", ".ps1", ".sh", ".cmd", ".bat"], "exclude": [".venv", "__pycache__"]},
    },
    "rule_2_line_counting": "UTF-8 physical lines for >=500/>=1000 thresholds; SLOC excludes blank and pure comment lines",
    "rule_3_cross_platform_constants": {"V_env": FROZEN_V_ENV, "clone_window_lines": 6},
    "rule_4_frozen_hotspots": [{"file": p, "fix_count": f} for p, f in FROZEN_HOTSPOTS],
    "rule_5_no_reverse_tuning": "All weights and coefficients are frozen; first run output is authoritative R0",
    "rni_formula": "round(0.20*D1 + 0.18*D2 + 0.22*D3 + 0.15*D4 + 0.15*D5 + 0.10*D6, 2)",
}


def _dim(key: str, score: float, formula: str, inputs: dict[str, Any]) -> dict[str, Any]:
    clamped = max(0, min(100, int(round(score))))
    return {"score": clamped, "weight": WEIGHTS[key], "weighted_score": round(WEIGHTS[key] * clamped, 4), "formula": formula, "inputs": inputs}


def _walk_files(base: Path, exts: set[str], exclude_dirs: set[str], exclude_top: set[str] | None = None) -> list[Path]:
    if not base.is_dir():
        return []
    found: list[Path] = []
    top_ex = exclude_top or set()
    for dirpath, dirnames, filenames in os.walk(base):
        cur = Path(dirpath)
        dirnames[:] = sorted(d for d in dirnames if d not in exclude_dirs and not (cur == base and d in top_ex))
        found.extend(cur / f for f in sorted(filenames) if (cur / f).suffix.lower() in exts)
    return found


def count_physical_lines(path: Path) -> int:
    if not path.is_file():
        return 0
    with path.open(encoding="utf-8", errors="replace") as fh:
        return sum(1 for _ in fh)


def _strip_c_family(lines: list[str], allow_line: bool, allow_bt: bool) -> list[str]:
    out, in_block, quotes = [], False, (('"', "'", "`") if allow_bt else ('"', "'"))
    for raw in lines:
        if not (s := raw.strip()):
            continue
        i, n, has_code, in_str = 0, len(s), False, None
        while i < n:
            if in_block:
                if (end := s.find("*/", i)) == -1:
                    break
                in_block, i = False, end + 2
            elif in_str is not None:
                has_code = True
                if s[i] == "\\" and i + 1 < n:
                    i += 2
                else:
                    in_str, i = (None if s[i] == in_str else in_str), i + 1
            elif s[i].isspace():
                i += 1
            elif allow_line and s[i : i + 2] == "//":
                break
            elif s[i : i + 2] == "/*":
                in_block, i = True, i + 2
            else:
                in_str, has_code, i = (s[i] if s[i] in quotes else None), True, i + 1
        if has_code:
            out.append(s)
    return out


def extract_code_lines(text: str, ext: str) -> list[str]:
    e = ext.lower()
    if e in (".py", ".sh"):
        return [s for line in text.splitlines() if (s := line.strip()) and not s.startswith("#")]
    if e == ".ps1":
        cleaned = _PS_BLOCK_RE.sub(lambda m: "\n" * m.group(0).count("\n"), text)
        return [s for line in cleaned.splitlines() if (s := line.strip()) and not s.startswith("#")]
    if e in (".cmd", ".bat"):
        return [s for line in text.splitlines() if (s := line.strip()) and not (s.lower().startswith("::") or s.lower() in ("rem", "@rem") or s.lower().startswith(("rem ", "rem\t", "@rem ", "@rem\t")))]
    if e == ".xaml":
        cleaned = _XML_BLOCK_RE.sub(lambda m: "\n" * m.group(0).count("\n"), text)
        return [s for line in cleaned.splitlines() if (s := line.strip())]
    return _strip_c_family(text.splitlines(), allow_line=(e != ".css"), allow_bt=(e in {".ts", ".tsx", ".js", ".mjs", ".cjs"}))


def _parse_python(path: Path) -> ast.AST | None:
    try:
        if not path.is_file():
            return None
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            return ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=str(path))
    except (OSError, SyntaxError):
        return None


def _iter_functions(tree: ast.AST) -> list[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    found: list[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]] = []

    def visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                visit(child, f"{prefix}{child.name}.")
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qn = f"{prefix}{child.name}"
                found.append((qn, child))
                visit(child, f"{qn}.")
            else:
                visit(child, prefix)

    visit(tree, "")
    return found


def _calc_cc(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    return 1 + sum(
        1 if isinstance(n, _CC_NODES) else (len(n.values) - 1) if isinstance(n, ast.BoolOp) else (1 + len(n.ifs)) if isinstance(n, ast.comprehension) else 0
        for n in ast.walk(fn)
    )


def _calc_depth(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    def walk(node: ast.AST, d: int) -> int:
        return max((walk(c, d + int(isinstance(c, _DEPTH_CTRL))) for c in ast.iter_child_nodes(node) if not isinstance(c, _DEPTH_SKIP)), default=d)

    return walk(fn, 0)


def measure_d1(root: Path) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    py_files = _walk_files(root / "Taki_Shiina_Bot", {".py"}, {".venv", "__pycache__", "tests", "scripts"})
    c_max = total_funcs = 0
    cc_gt_35, depth_ge_6 = [], []
    for path in py_files:
        if (tree := _parse_python(path)) is None:
            continue
        rel = path.relative_to(root).as_posix()
        for qn, fn in _iter_functions(tree):
            total_funcs += 1
            cc, depth = _calc_cc(fn), _calc_depth(fn)
            c_max = max(c_max, cc)
            if cc > 35:
                cc_gt_35.append({"file": rel, "qualname": qn, "line": fn.lineno, "cc": cc})
            if depth >= 6:
                depth_ge_6.append({"file": rel, "qualname": qn, "line": fn.lineno, "depth": depth})
    cc_gt_35.sort(key=lambda x: (-x["cc"], x["file"], x["line"], x["qualname"]))
    depth_ge_6.sort(key=lambda x: (-x["depth"], x["file"], x["line"], x["qualname"]))
    dim = _dim("D1", 0.35 * c_max + 1.50 * len(cc_gt_35), "min(100, round(0.35 * C_max + 1.50 * N_cc_gt_35))",
               {"C_max": c_max, "N_cc_gt_35": len(cc_gt_35), "files_scanned": len(py_files), "functions_scanned": total_funcs, "depth_ge_6_count": len(depth_ge_6)})
    return dim, cc_gt_35, depth_ge_6


def collect_production_files(root: Path) -> dict[str, list[Path]]:
    root_exts = {".py", ".ps1", ".sh", ".cmd", ".bat"}
    root_files = [p for p in sorted(root.iterdir()) if p.is_file() and p.suffix.lower() in root_exts] if root.is_dir() else []
    return {
        "Taki_Shiina_Bot": _walk_files(root / "Taki_Shiina_Bot", {".py", ".ps1", ".sh"}, {".venv", "__pycache__", "tests"}),
        "TKS_Bot_Android": _walk_files(root / "TKS_Bot_Android", {".kt", ".kts", ".java"}, {"build", ".gradle", "test", "androidTest"}),
        "TKS_Bot_Windows": _walk_files(root / "TKS_Bot_Windows", {".cs", ".xaml"}, {"bin", "obj", "Tests", "scripts"}),
        "TKS_Bot_Linux": _walk_files(root / "TKS_Bot_Linux" / "src", {".ts", ".tsx", ".js", ".mjs", ".cjs", ".css"}, {"node_modules", "out", "dist", "release"}, exclude_top={"selftest"}),
        "scripts_and_root": root_files + _walk_files(root / "scripts", root_exts, {".venv", "__pycache__"}),
    }


def _clone_rate(file_norms: list[list[str]], window: int = 6) -> tuple[float, int, int]:
    counts: Counter[tuple[str, ...]] = Counter(tuple(norm[i : i + window]) for norm in file_norms for i in range(len(norm) - window + 1))
    dup = tot = 0
    for norm in file_norms:
        n, cover = len(norm), -1
        tot += n
        for i in range(n):
            if i <= n - window and counts[tuple(norm[i : i + window])] >= 2:
                cover = max(cover, i + window - 1)
            dup += int(i <= cover)
    return ((100.0 * dup / tot) if tot else 0.0), dup, tot


def measure_d2_and_d4(root: Path) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    total_sloc = ge_500_sloc = 0
    f_ge_1000, exempt_css, subprojects, clone_rates = [], [], {}, {}
    for scope, paths in collect_production_files(root).items():
        s_phys = s_sloc = s_500 = s_1000 = 0
        norms: list[list[str]] = []
        for path in paths:
            phys = count_physical_lines(path)
            norm = extract_code_lines(path.read_text(encoding="utf-8", errors="replace"), path.suffix)
            sloc, is_css = len(norm), (scope == "TKS_Bot_Linux" and path.suffix.lower() == ".css")
            s_phys, s_sloc, total_sloc = s_phys + phys, s_sloc + sloc, total_sloc + sloc
            norms.append(norm)
            entry = {"file": path.relative_to(root).as_posix(), "subproject": scope, "lines": phys, "sloc": sloc, "static_style_exempt": is_css}
            if is_css:
                exempt_css.append(entry)
            if phys >= 500:
                s_500, ge_500_sloc = s_500 + 1, ge_500_sloc + sloc
            if phys >= 1000:
                s_1000 += 1
                f_ge_1000.append(entry)
        info: dict[str, Any] = {"file_count": len(paths), "physical_lines": s_phys, "sloc": s_sloc, "files_ge_500": s_500, "files_ge_1000": s_1000}
        if scope in CODE_SUBPROJECTS:
            rate, dup, tot = _clone_rate(norms)
            clone_rates[scope] = rate
            info.update({"clone_rate_pct": round(rate, 2), "clone_lines": dup, "normalized_lines": tot})
        subprojects[scope] = info

    f_ge_1000.sort(key=lambda x: (-x["lines"], x["file"]))
    exempt_css.sort(key=lambda x: (-x["lines"], x["file"]))
    p_ge_500 = (100.0 * ge_500_sloc / total_sloc) if total_sloc else 0.0
    d2 = _dim("D2", 1.50 * p_ge_500 + 1.50 * len(f_ge_1000), "min(100, round(1.50 * P_ge_500 + 1.50 * F_ge_1000))",
              {"P_ge_500": round(p_ge_500, 2), "F_ge_1000": len(f_ge_1000), "total_sloc": total_sloc, "sloc_ge_500": ge_500_sloc})
    m_sync = 1 if (root / "scripts" / "check_cross_platform_contracts.py").is_file() else 4
    r_dup_mean = sum(clone_rates.get(n, 0.0) for n in CODE_SUBPROJECTS) / float(len(CODE_SUBPROJECTS))
    d4 = _dim("D4", 12 * FROZEN_V_ENV + 6 * m_sync + 2.5 * r_dup_mean, "min(100, round(12 * V_env + 6 * M_sync + 2.5 * R_dup_mean))",
              {"V_env": FROZEN_V_ENV, "M_sync": m_sync, "R_dup_mean": round(r_dup_mean, 2), "subproject_clone_rates": {n: round(clone_rates.get(n, 0.0), 2) for n in CODE_SUBPROJECTS}})
    return d2, d4, subprojects, f_ge_1000, exempt_css


def _internal_fanout(path: Path, internal_tops: set[str]) -> int:
    if (tree := _parse_python(path)) is None:
        return 0
    mods: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods.update(a.name.removeprefix("Taki_Shiina_Bot.") for a in node.names if a.name.split(".")[0] in internal_tops)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level > 0:
                mods.update([mod] if mod else [a.name for a in node.names])
            elif mod and mod.split(".")[0] in internal_tops:
                mods.add(mod.removeprefix("Taki_Shiina_Bot."))
    return len(mods)


def _has_legacy_interaction_send(path: Path) -> bool:
    if (tree := _parse_python(path)) is None:
        return False
    targets = {"append_timeline", "history_store"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "InteractionHandler":
            for m in node.body:
                if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and m.name == "_send":
                    return any(isinstance(c, ast.Call) and any((isinstance(x, ast.Attribute) and x.attr in targets) or (isinstance(x, ast.Name) and x.id in targets) for x in ast.walk(c)) for c in ast.walk(m))
    return False


def _is_windows_selftest_excluded_in_release(csproj: Path) -> bool:
    try:
        root_el = ET.parse(csproj).getroot() if csproj.is_file() else None
    except (OSError, ET.ParseError):
        return False
    if root_el is None:
        return False
    target = "diagnostics/selftesthost.cs"

    def matches(spec: str) -> bool:
        return any(norm and (norm in (target, "selftesthost.cs") or norm.endswith("/selftesthost.cs") or fnmatch.fnmatch(target, norm)) for norm in (p.strip().replace("\\", "/").lstrip("./").lower() for p in spec.split(";")))

    def excl_release(cond: str) -> bool:
        c = re.sub(r"\s+", "", cond).lower()
        return (not c) or any(t in c for t in ("=='release'", '=="release"', "==release", "!='debug'", '!="debug"', "!=debug"))

    removed = included = False
    for grp in (el for el in root_el.iter() if el.tag.endswith("ItemGroup")):
        g_cond = grp.attrib.get("Condition", "")
        for el in (c for c in grp if c.tag.endswith("Compile")):
            cond = f"{g_cond} {el.attrib.get('Condition', '')}".strip()
            removed = removed or bool(el.attrib.get("Remove") and matches(el.attrib["Remove"]) and excl_release(cond))
            included = included or bool(el.attrib.get("Include") and matches(el.attrib["Include"]) and (not cond or excl_release(cond)))
    return removed and not included


def _count_python_sccs(backend: Path) -> tuple[int, list[list[str]]]:
    mod_map = {
        (".".join(parts[:-1]) if parts[-1] == "__init__" and len(parts) > 1 else ".".join(parts)): path
        for path in _walk_files(backend, {".py"}, {".venv", "__pycache__", "tests", "scripts"})
        for parts in [list(path.relative_to(backend).with_suffix("").parts)]
    }
    graph: dict[str, set[str]] = {m: set() for m in mod_map}
    for mod, path in mod_map.items():
        if (tree := _parse_python(path)) is None:
            continue
        pkg = mod.split(".") if path.name == "__init__.py" and mod != "__init__" else mod.split(".")[:-1]
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                targets = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                base = (".".join((pkg[: len(pkg) - (node.level - 1)] if node.level - 1 <= len(pkg) else []) + ([node.module] if node.module else []))) if node.level > 0 else (node.module or "")
                targets = ([base] + [f"{base}.{a.name}" for a in node.names]) if base else [a.name for a in node.names]
            else:
                continue
            graph[mod].update(c for c in (t.removeprefix("Taki_Shiina_Bot.") for t in targets) if c in mod_map)

    idx, indices, lowlink, on_stack, stack, sccs = 0, {}, {}, set(), [], []

    def strongconnect(v: str) -> None:
        nonlocal idx
        indices[v] = lowlink[v] = idx
        idx += 1
        stack.append(v)
        on_stack.add(v)
        for w in sorted(graph[v]):
            if w not in indices:
                strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif w in on_stack:
                lowlink[v] = min(lowlink[v], indices[w])
        if lowlink[v] == indices[v]:
            comp: list[str] = []
            while (w := stack.pop()) != v:
                on_stack.remove(w)
                comp.append(w)
            on_stack.remove(v)
            comp.append(v)
            if len(comp) > 1 or v in graph[v]:
                sccs.append(sorted(comp))

    for v in sorted(graph):
        if v not in indices:
            strongconnect(v)
    return len(sccs), sccs


def _defines_fn(path: Path, name: str) -> bool:
    return (t := _parse_python(path)) is not None and any(
        isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name for n in ast.walk(t)
    )


def measure_d3(root: Path) -> dict[str, Any]:
    backend = root / "Taki_Shiina_Bot"
    tops = {"Taki_Shiina_Bot"} | {
        (it.stem if it.is_file() else it.name)
        for it in (backend.iterdir() if backend.is_dir() else [])
        if it.name not in {".venv", "__pycache__", "tests", "scripts"} and not it.name.startswith(".") and ((it.is_file() and it.suffix == ".py") or (it.is_dir() and any(it.glob("*.py"))))
    }
    ws_fan, http_fan = _internal_fanout(backend / "entrypoints" / "ws_api.py", tops), _internal_fanout(backend / "entrypoints" / "http_api.py", tops)
    e_max = max(ws_fan, http_fan)
    dual = {"http_api_chat_turn": _defines_fn(backend / "entrypoints" / "http_api.py", "_chat_turn"), "ws_api_process_buffered_messages": _defines_fn(backend / "entrypoints" / "ws_api.py", "_process_buffered_messages"), "interaction_handler_legacy_send": _has_legacy_interaction_send(backend / "services" / "gamification" / "interaction_handler.py")}
    l_dual = sum(int(v) for v in dual.values())
    linux_st = (root / "TKS_Bot_Linux" / "src" / "main" / "selftest.ts").is_file()
    win_st = (root / "TKS_Bot_Windows" / "TKSDesktop" / "Diagnostics" / "SelfTestHost.cs").is_file() and not _is_windows_selftest_excluded_in_release(root / "TKS_Bot_Windows" / "TKSDesktop" / "TKSDesktop.csproj")
    s_embed = int(linux_st) + int(win_st)
    n_scc, sccs = _count_python_sccs(backend)
    return _dim("D3", 1.10 * e_max + 8.0 * l_dual + 3.5 * s_embed + 10 * n_scc, "min(100, round(1.10 * E_max + 8.0 * L_dual + 3.5 * S_embed + 10 * N_scc))",
                {"E_max": e_max, "ws_api_fanout": ws_fan, "http_api_fanout": http_fan, "L_dual": l_dual, "dual_paths": dual, "S_embed": s_embed, "embedded_selftests": {"linux": linux_st, "windows": win_st}, "N_scc": n_scc, "sccs": sccs})


def measure_d5(root: Path) -> dict[str, Any]:
    details = [{"file": rel, "fix_count": fix, "lines": (ln := count_physical_lines(root / rel)), "exposure": round(fix * min(1.0, ln / 1000.0), 4)} for rel, fix in FROZEN_HOTSPOTS]
    total = sum(d["fix_count"] * min(1.0, d["lines"] / 1000.0) for d in details)
    return _dim("D5", 78.5 * total / HOTSPOT_FIX_TOTAL, "min(100, round(78.5 * sum(fix * min(1.0, lines / 1000.0)) / 58.0))", {"exposure_sum": round(total, 4), "hotspots": details})


def _is_broad_exc(exc_type: ast.expr | None) -> bool:
    if exc_type is None:
        return True
    if isinstance(exc_type, (ast.Name, ast.Attribute)):
        return (exc_type.id if isinstance(exc_type, ast.Name) else exc_type.attr) in {"Exception", "BaseException"}
    return isinstance(exc_type, ast.Tuple) and any(_is_broad_exc(e) for e in exc_type.elts)


def _has_syntax_warning(path: Path) -> bool:
    try:
        source = path.read_text(encoding="utf-8", errors="replace")
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", SyntaxWarning)
            compile(source, str(path), "exec")
        return any(issubclass(w.category, SyntaxWarning) for w in caught)
    except (OSError, SyntaxError):
        return False


def measure_d6(root: Path) -> dict[str, Any]:
    backend = root / "Taki_Shiina_Bot"
    total_args = untyped_args = total_exc = broad_exc = 0
    for path in _walk_files(backend, {".py"}, {".venv", "__pycache__", "tests"}):
        if (tree := _parse_python(path)) is None:
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                a = node.args
                params = list(a.posonlyargs) + list(a.args) + list(a.kwonlyargs) + ([a.vararg] if a.vararg else []) + ([a.kwarg] if a.kwarg else [])
                for p in params:
                    if p.arg not in {"self", "cls"}:
                        total_args, untyped_args = total_args + 1, untyped_args + int(p.annotation is None)
            elif isinstance(node, ast.ExceptHandler):
                total_exc, broad_exc = total_exc + 1, broad_exc + int(_is_broad_exc(node.type))

    u_arg = (100.0 * untyped_args / total_args) if total_args else 0.0
    typed = (100.0 * (total_args - untyped_args) / total_args) if total_args else 0.0
    b_exc = (100.0 * broad_exc / total_exc) if total_exc else 0.0
    hyg = _walk_files(backend, {".py"}, {".venv", "__pycache__"}) + _walk_files(root / "scripts", {".py"}, {".venv", "__pycache__"})
    warn_files = [p.relative_to(root).as_posix() for p in hyg if _has_syntax_warning(p)]
    install_cmd = (root / "install.cmd").exists()
    w_hyg = len(warn_files) + int(install_cmd)
    return _dim("D6", 0.50 * u_arg + 0.40 * b_exc + 1.5 * w_hyg, "min(100, round(0.50 * U_arg + 0.40 * B_exc + 1.5 * W_hyg))",
                {"U_arg": round(u_arg, 2), "typed_arg_ratio": round(typed, 2), "untyped_args": untyped_args, "total_args": total_args,
                 "B_exc": round(b_exc, 2), "broad_excepts": broad_exc, "total_excepts": total_exc, "W_hyg": w_hyg, "syntax_warning_files": warn_files, "install_cmd_present": install_cmd})


def measure_rni(root: Path) -> dict[str, Any]:
    resolved = root.resolve()
    d1, cc_gt_35, depth_ge_6 = measure_d1(resolved)
    d2, d4, subprojects, f_ge_1000, exempt_css = measure_d2_and_d4(resolved)
    d3, d5, d6 = measure_d3(resolved), measure_d5(resolved), measure_d6(resolved)
    dims = {"D1": d1, "D2": d2, "D3": d3, "D4": d4, "D5": d5, "D6": d6}
    rni = round(sum(WEIGHTS[k] * dims[k]["score"] for k in ("D1", "D2", "D3", "D4", "D5", "D6")), 2)
    backend = resolved / "Taki_Shiina_Bot"
    return {
        "root": str(resolved), "rni": rni, "dimensions": dims,
        "gate_metrics": {
            "c_max": d1["inputs"]["C_max"], "cc_gt_35_count": d1["inputs"]["N_cc_gt_35"], "cc_gt_35_functions": cc_gt_35,
            "depth_ge_6_count": d1["inputs"]["depth_ge_6_count"], "depth_ge_6_functions": depth_ge_6,
            "ws_api_lines": count_physical_lines(backend / "entrypoints" / "ws_api.py"), "ws_api_fanout": d3["inputs"]["ws_api_fanout"],
            "http_api_lines": count_physical_lines(backend / "entrypoints" / "http_api.py"), "http_api_fanout": d3["inputs"]["http_api_fanout"],
            "reliable_chat_store_lines": count_physical_lines(backend / "services" / "reliable_chat_store.py"),
            "typed_arg_ratio": d6["inputs"]["typed_arg_ratio"], "broad_except_ratio": d6["inputs"]["B_exc"],
            "f_ge_1000_files": f_ge_1000, "static_style_exempt_files": exempt_css, "w_hyg": d6["inputs"]["W_hyg"],
        },
        "subprojects": subprojects, "frozen_rules": FROZEN_RULES,
    }


def format_explain(report: dict[str, Any]) -> str:
    dims, gm = report["dimensions"], report["gate_metrics"]
    titles = {"D1": "圈复杂度失控度", "D2": "大文件体积集中度", "D3": "入口耦合与历史双轨度", "D4": "跨端异构与手工同步面", "D5": "高频缺陷热点暴露度", "D6": "类型/异常与卫生脆弱度"}
    lines = [
        "=== RNI (Refactoring Necessity Index) 静态度量报告 ===",
        f"仓库根目录: {report['root']}", f"总 RNI (R0 权威实测值): {report['rni']:.2f}", f"闭式公式: {report['frozen_rules']['rni_formula']}",
        "", "--- 口径冻结规则摘要 ---",
        "1. 生产范围: Taki_Shiina_Bot(.py/.ps1/.sh); TKS_Bot_Android(.kt/.kts/.java); TKS_Bot_Windows(.cs/.xaml); TKS_Bot_Linux/src(.ts/.tsx/.js/.mjs/.cjs/.css, .css 标 static_style_exempt); 根与根 scripts/(.py/.ps1/.sh/.cmd/.bat)。",
        "2. 行数口径: >=500/>=1000 按 UTF-8 物理行数判定; P_ge_500 按 SLOC(去空行与纯注释行)占比计算。",
        "3. 跨端常量: V_env=3(INV-04 冻结); M_sync 随 scripts/check_cross_platform_contracts.py 存在性取 1 或 4; 克隆率为四端 6 行滑窗均值。",
        "4. 热点冻结: ws_api.py(22), ChatViewModel.kt(15), http_api.py(13), reliable_chat_store.py(8)。",
        "5. 严禁反向调参: 全部权重与系数固定，以实测值为权威基线。",
        "", "--- 六维明细 ---",
    ]
    for k in ("D1", "D2", "D3", "D4", "D5", "D6"):
        d = dims[k]
        lines.extend([f"[{k}] {titles[k]} | 维度分={d['score']} | 权重={d['weight']:.2f} | 加权分={d['weighted_score']:.2f}", f"    公式: {d['formula']}", f"    输入: {json.dumps(d['inputs'], ensure_ascii=False)}"])
    lines.extend([
        "", "--- 关键门禁指标摘要 (gate_metrics) ---",
        f"C_max={gm['c_max']}, N_cc>35={gm['cc_gt_35_count']}, depth>=6={gm['depth_ge_6_count']}",
        f"ws_api: {gm['ws_api_lines']} lines (fanout={gm['ws_api_fanout']}) | http_api: {gm['http_api_lines']} lines (fanout={gm['http_api_fanout']}) | reliable_chat_store: {gm['reliable_chat_store_lines']} lines",
        f"typed_arg_ratio={gm['typed_arg_ratio']:.2f}%, broad_except_ratio={gm['broad_except_ratio']:.2f}%, W_hyg={gm['w_hyg']}",
        f"F_ge_1000={len(gm['f_ge_1000_files'])} ({', '.join(f['file'] for f in gm['f_ge_1000_files']) or 'none'})",
        f"static_style_exempt_files={len(gm['static_style_exempt_files'])} ({', '.join(f['file'] for f in gm['static_style_exempt_files']) or 'none'})",
    ])
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Measure repository Refactoring Necessity Index (RNI).")
    p.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="Repository root path.")
    p.add_argument("--explain", action="store_true", help="Output human-readable explanation and breakdown.")
    p.add_argument("--json", dest="as_json", action="store_true", help="Output full structured JSON.")
    p.add_argument("--assert-max-rni", type=float, default=None, help="Fail with exit code 1 if RNI exceeds threshold.")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    report = measure_rni(args.root)
    print(format_explain(report) if (args.explain and not args.as_json) else json.dumps(report, ensure_ascii=False, indent=2))
    if args.assert_max_rni is not None and report["rni"] > args.assert_max_rni:
        print(f"RNI threshold exceeded: actual={report['rni']:.2f} > max={args.assert_max_rni:.2f}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
