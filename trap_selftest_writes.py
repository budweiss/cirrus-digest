#!/usr/bin/env python3
"""T32 — a selftest that writes to a REAL file (S78, 2026-08-25).

Buddy: *"I am thinking we have done this many times ... is there any way to
prevent this from occurring?"* Yes, and this is it.

A selftest exists to prove the code works. The moment it writes to a live path
it can also BREAK the thing it is testing around, and it does so in the worst
possible way: silently, at the moment everyone is most convinced the system is
healthy, because a test suite just passed.

The instance that prompted this: `mailer.selftest()` needed an intake allowlist
to resolve a client from a recipient, so its first draft wrote the real
`config/intake_senders.json` and restored it in a `finally`. That file gates
which clients may reach intake at all, is deliberately absent from git, and is
hand-maintained on the box. A crash between write and restore would have left
intake admitting the wrong senders — or none — with no copy to restore from.

**The codebase already has the right pattern.** `entity_kb`, `task_solver` and
`client_watch` all take a `db_path=` / path argument precisely so their tests
point somewhere harmless. The failure is not ignorance, it is that nothing
noticed when a new test skipped it. So: a check, not a reminder.

THE RULE: inside a selftest (or any test_* function), every write or delete
must target a path derived from `tempfile`. Anything else is flagged. Pass a
path in as a parameter, or build one under `TemporaryDirectory()`.

Prints `path:line:reason` per hit. READ-ONLY.
"""
import ast
import sys
from pathlib import Path

# Calls that create, modify or destroy something on disk.
WRITE_METHODS = {"write_text", "write_bytes", "unlink", "mkdir", "touch",
                 "rename", "rmdir", "chmod", "symlink_to"}
WRITE_FUNCS = {"remove", "unlink", "rmtree", "rename", "makedirs",
               "mkdir", "copy", "copy2", "copyfile", "move", "chmod"}
# `replace` is handled separately, by ARITY. Path.replace(target) and
# os.replace(src, dst) move a file; str.replace(old, new) is everywhere and
# means nothing here. Flagging both made the check fire on
# `.replace("credentials.json", "")` in a perfectly safe test -- and a lint that
# cries wolf on the honest code gets muted, which is worse than no lint at all.
# One positional argument is a Path move; two is almost always a string.
ONE_ARG_WRITE = {"replace"}
TEMP_MARKERS = ("tempfile", "TemporaryDirectory", "NamedTemporaryFile",
                "mkdtemp", "mkstemp", "gettempdir")


def _is_test_func(node) -> bool:
    n = node.name
    return n == "selftest" or n.startswith("test_") or n.endswith("_selftest")


def _safe_names(fn, seeds=()) -> set:
    """Variables in this function that hold a tempfile-derived path.

    Deliberately generous: it follows one hop (td = TemporaryDirectory(); p =
    Path(td) / "x") because that is how every honest test in this tree is
    written. Being generous here is the right trade -- a false NEGATIVE costs a
    missed lint, a false POSITIVE costs trust in the whole check, and a lint
    nobody trusts gets muted. The `self` seed (seeded from the test function's
    parameters) makes every self.<attr> reference taint its assignee, which
    covers class-setUp temp roots; S366 adds the same one-hop rule for `for`
    loop targets over an already-tainted iterable (lock files iterated and
    written in test_cowork_deploy).
    """
    names, changed = set(seeds), True
    while changed:
        changed = False
        for node in ast.walk(fn):
            if not isinstance(node, (ast.Assign, ast.withitem, ast.For)):
                continue
            if isinstance(node, ast.withitem):
                targets = [node.optional_vars] if node.optional_vars else []
                value = node.context_expr
            elif isinstance(node, ast.For):
                targets = [node.target]
                value = node.iter
            else:
                targets, value = node.targets, node.value
            src = ast.dump(value) if value is not None else ""
            tainted = (any(m in src for m in TEMP_MARKERS)
                       or any(f"id='{n}'" in src or f"attr='{n}'" in src
                              for n in names))
            if not tainted:
                continue
            for t in targets:
                for sub in ast.walk(t):
                    if isinstance(sub, ast.Name) and sub.id not in names:
                        names.add(sub.id)
                        changed = True
    return names


def _class_temp_attrs(tree) -> set:
    """S246: `self.<attr>` values assigned in setUp() from tempfile.

    unittest-style tests build their temp root once in setUp (self.tmp =
    TemporaryDirectory(); self.root = Path(self.tmp.name)) and every test
    method writes under it. The per-function walk cannot see setUp, so those
    writes read as live -- five false hits on supervisor/test_alert_policy.py
    the day this was added. Attribute names, not variable names, because they
    are reached as self.<name>."""
    attrs = set()
    for cls in ast.walk(tree):
        if not isinstance(cls, ast.ClassDef):
            continue
        for fn in cls.body:
            if isinstance(fn, ast.FunctionDef) and fn.name == "setUp":
                safe = _safe_names(fn)
                for node in ast.walk(fn):
                    if not isinstance(node, ast.Assign):
                        continue
                    src = ast.dump(node.value)
                    tainted = (any(m in src for m in TEMP_MARKERS)
                               or any(f"attr='{a}'" in src for a in attrs)
                               or any(f"id='{n}'" in src for n in safe))
                    if not tainted:
                        continue
                    for t in node.targets:
                        if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) \
                                and t.value.id == "self":
                            attrs.add(t.attr)
    return attrs


def _patches(call) -> list:
    """(target, name, value) for each attribute a patch call replaces.

    Covers patch.object(mod, 'NAME', value) and, since S807,
    patch.multiple(mod, NAME=value, ...)."""
    if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
            and getattr(call.func.value, "id", "") == "patch"):
        return []
    if (call.func.attr == "object" and len(call.args) >= 3
            and isinstance(call.args[1], ast.Constant)
            and isinstance(call.args[1].value, str)):
        return [(call.args[0], call.args[1].value, call.args[2])]
    if call.func.attr == "multiple" and call.args:
        return [(call.args[0], k.arg, k.value) for k in call.keywords if k.arg]
    return []


def _patched_safe_attrs(fn, safe_names, safe_attrs) -> set:
    """S246: `patch.object(mod, 'NAME', <temp-derived>)` makes mod.NAME safe.

    The honest way to redirect a module's path constant in a test is to patch
    it to a temp path for the duration of a `with`; the write then targets
    `mod.NAME`, which is textually a live module attribute. Only the patched
    NAME becomes safe, and only when the replacement value is itself
    temp-derived -- patching to a literal live path still counts as a hit."""
    out = set()
    for node in ast.walk(fn):
        for _, name, value in _patches(node):
            src = ast.dump(value)
            if (any(m in src for m in TEMP_MARKERS)
                    or any(f"id='{n}'" in src for n in safe_names)
                    or any(f"attr='{a}'" in src for a in safe_attrs)):
                out.add(name)
    return out


def _setup_patched_targets(cls) -> set:
    """Started setUp patches apply only to this class and exact module target."""
    out = set()
    attrs = _class_temp_attrs(cls)
    for fn in cls.body:
        if not isinstance(fn, ast.FunctionDef) or fn.name != "setUp":
            continue
        safe = _safe_names(fn)
        assigned = {}
        # Only unconditional setup statements prove a patch is active.
        for stmt in fn.body:
            if isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    assigned[ast.unparse(target)] = stmt.value
            if not isinstance(stmt, ast.Expr):
                continue
            call = stmt.value
            if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                    and call.func.attr == "start"):
                continue
            patch_call = assigned.get(ast.unparse(call.func.value), call.func.value)
            temp_names = _patched_safe_attrs(patch_call, safe, attrs)
            for target, name, _ in _patches(patch_call):
                if name in temp_names:
                    out.add(ast.dump(ast.Attribute(value=target, attr=name,
                                                   ctx=ast.Load())))
    return out


def _target_src(call) -> str:
    if isinstance(call.func, ast.Attribute):
        return ast.dump(call.func.value)
    return ast.dump(call)


def check_file(path: Path) -> list:
    try:
        tree = ast.parse(path.read_text())
    except Exception:
        return []
    hits = []
    temp_attrs = _class_temp_attrs(tree)
    setup_targets = {}
    for cls in ast.walk(tree):
        if isinstance(cls, ast.ClassDef):
            targets = _setup_patched_targets(cls)
            for method in cls.body:
                if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    setup_targets[method] = targets
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not _is_test_func(fn):
            continue
        # A path handed in as a PARAMETER is the caller's problem, not a live
        # write -- `db_path=` injection is exactly the pattern we want people
        # using, so it seeds the safe set and propagates through assignments
        # (p = Path(db_path)) the same way a tempfile-derived name does.
        # Without that propagation this check flagged the very habit it exists
        # to encourage, which would have made it worse than nothing.
        safe = _safe_names(fn, {a.arg for a in fn.args.args + fn.args.kwonlyargs})
        safe_attrs = set(temp_attrs) | _patched_safe_attrs(fn, safe, temp_attrs)
        for node in ast.walk(fn):
            if not isinstance(node, ast.Call):
                continue
            name = (node.func.attr if isinstance(node.func, ast.Attribute)
                    else getattr(node.func, "id", ""))
            is_write = False
            if isinstance(node.func, ast.Attribute) and name in WRITE_METHODS:
                is_write = True
            elif isinstance(node.func, ast.Attribute) and name in WRITE_FUNCS:
                is_write = True
            elif (name in ONE_ARG_WRITE and isinstance(node.func, ast.Attribute)
                  and len(node.args) == 1 and not node.keywords):
                is_write = True
            elif name == "open" and len(node.args) > 1:
                mode = node.args[1]
                if isinstance(mode, ast.Constant) and isinstance(mode.value, str) \
                        and any(c in mode.value for c in "wax+"):
                    is_write = True
            if not is_write:
                continue
            src = _target_src(node) + ast.dump(node)
            if any(target in src for target in setup_targets.get(fn, ())):
                continue
            if any(m in src for m in TEMP_MARKERS):
                continue
            if any(f"id='{n}'" in src for n in safe):
                continue
            if any(f"attr='{a}'" in src for a in safe_attrs):
                continue
            hits.append((node.lineno,
                         f"{name}() inside {fn.name}() writes a path that is not "
                         f"tempfile-derived and was not passed in"))
    return hits


def selftest() -> bool:
    """Each shape with its inverse, on fixtures under a real temp dir (T32)."""
    import tempfile
    ok = True

    def ck(label, cond):
        nonlocal ok
        print("  [%s] %s" % ("OK " if cond else "FAIL", label)); ok = ok and cond

    def hits_for(src):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "t.py"; f.write_text(src)
            return check_file(f)

    ck("a fixed name under /tmp inside selftest() IS a hit",
       hits_for("from pathlib import Path\ndef selftest():\n    p = Path('/tmp/fixed.md')\n    p.write_text('x')\n"))
    ck("a TemporaryDirectory path is not",
       not hits_for("import tempfile\nfrom pathlib import Path\ndef selftest():\n    with tempfile.TemporaryDirectory() as td:\n        (Path(td)/'x').write_text('x')\n"))
    unit = ("import tempfile\nfrom pathlib import Path\nfrom unittest.mock import patch\nimport mod\n"
            "class T:\n    def setUp(self):\n        self.tmp = tempfile.TemporaryDirectory()\n        self.root = Path(self.tmp.name)\n"
            "    def test_a(self):\n        (self.root/'a').write_text('x')\n"
            "    def test_b(self):\n        with patch.object(mod, 'REQUEST_FILE', self.root/'r.json'):\n            mod.REQUEST_FILE.write_text('x')\n"
            "    def test_c(self):\n        with patch.object(mod, 'REQUEST_FILE', Path('/etc/live.json')):\n            mod.REQUEST_FILE.write_text('x')\n"
            "    def test_d(self):\n        mod.OTHER_FILE.write_text('x')\n")
    h = hits_for(unit)
    lines = sorted(x[0] for x in h)
    ck("self.root from a tempfile setUp() is safe in a test method", 10 not in lines)
    ck("mod.NAME patched to a temp path is safe inside the with", 13 not in lines)
    ck("...but patched to a LITERAL live path is still a hit", 16 in lines)
    ck("an unpatched module attribute write is still a hit", 18 in lines)
    h = hits_for(unit + (
        "    def test_e(self):\n        for lock in (self.root/'w'/'index.lock',):\n            lock.write_text('x')\n"
        "    def test_f(self):\n        for live in (Path('/etc/live.lock'),):\n            live.write_text('x')\n"))
    lines = sorted(x[0] for x in h)
    ck("for loop over a temp-derived iterable is safe (S366)", 21 not in lines)
    ck("...but over a live literal is still a hit (S366)", 24 in lines)
    setup_unit = (
        "from pathlib import Path\nimport tempfile\nfrom unittest.mock import patch\n"
        "import mod, other\nclass T:\n    def setUp(self):\n"
        "        self.tmp = tempfile.TemporaryDirectory()\n"
        "        p = patch.object(mod, 'CACHE', Path(self.tmp.name))\n"
        "        p.start()\n"
        "    def test_a(self):\n        mod.CACHE.write_text('x')\n"
        "    def test_b(self):\n        mod.CACHE.write_text('x')\n")
    ck("started setUp temp patch is safe in every class test", not hits_for(setup_unit))
    ck("chained setUp temp patch is safe", not hits_for(setup_unit.replace(
        "p = patch.object(mod, 'CACHE', Path(self.tmp.name))\n        p.start()",
        "patch.object(mod, 'CACHE', Path(self.tmp.name)).start()")))
    ck("setUp literal live patch still hits both writes", len(hits_for(
        setup_unit.replace("Path(self.tmp.name)", "Path('/etc/live')"))) == 2)
    ck("unstarted setUp patch still hits", len(hits_for(
        setup_unit.replace("        p.start()\n", ""))) == 2)
    ck("unpatched attribute still hits", len(hits_for(setup_unit.replace(
        "mod.CACHE.write_text", "mod.OTHER.write_text"))) == 2)
    ck("same attribute on another module still hits", len(hits_for(setup_unit.replace(
        "mod.CACHE.write_text", "other.CACHE.write_text"))) == 2)
    ck("setUp patch does not leak to another class", len(hits_for(setup_unit +
        "class U:\n    def test_a(self):\n        mod.CACHE.write_text('x')\n")) == 1)
    multi = setup_unit.replace(
        "patch.object(mod, 'CACHE', Path(self.tmp.name))",
        "patch.multiple(mod, CACHE=Path(self.tmp.name), OTHER=Path('/etc/live'))")
    ck("started setUp patch.multiple to temp is safe (S807)", not hits_for(multi))
    ck("...but a name it sends to a live path still hits", len(hits_for(
        multi.replace("mod.CACHE.write_text", "mod.OTHER.write_text"))) == 2)
    ck("...and an unstarted patch.multiple still hits", len(hits_for(
        multi.replace("        p.start()\n", ""))) == 2)
    ck("...and the same name on another module still hits", len(hits_for(
        multi.replace("mod.CACHE.write_text", "other.CACHE.write_text"))) == 2)
    print("\n%s" % ("PASS" if ok else "FAIL"))
    return ok


def main() -> int:
    if "--selftest" in sys.argv:
        return 0 if selftest() else 1
    root = Path(sys.argv[1] if len(sys.argv) > 1 else Path.home() / "Documents/Cowork")
    for py in sorted(root.rglob("*.py")):
        p = str(py)
        if any(skip in p for skip in ("/.git/", "__pycache__", "/venv/",
                                      "/.venv/", "site-packages",
                                      "trap_selftest_writes.py")):
            continue
        for line, why in check_file(py):
            print(f"{py.relative_to(root)}:{line}:{why}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
