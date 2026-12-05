"""The app reaches Kiro Crew only through public surfaces.

An app outside Kiro Crew cannot rely on a private gateway name: it moves with the
wheel, and the pinned tree then breaks silently on the first release that moves it.
So the backend reaches the gateway through two public surfaces only:

* the App Kit context its hooks are handed (``ctx``), bound once in
  ``backend/_host.py``;
* the backend SDK, ``kiro_crew.apps.backend_sdk``, which ``backend/_host.py`` names
  by its one spelling and looks up by name (``sdk`` / ``require_sdk`` and the
  ``_SdkFunction`` / ``_SdkNamespace`` spellings built on them).

So: no module has an ``import kiro_crew`` / ``from kiro_crew ...`` statement or an
``import_module("kiro_crew...")`` call outside the resolver; the only ``kiro_crew``
string in code is the SDK package name in the resolver; every SDK name the backend
takes is one the SDK publishes at or below the level the app requires; the dashboard
state is reached only through ``_host.dashboard_state`` and only handed back to
``ctx.chat_slots``; and nothing reads a private attribute of the state or of a slot.
"""

from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[1]
BACKEND = APP_ROOT / "backend"
_RESOLVER = BACKEND / "_host.py"
_SDK = "kiro_crew.apps.backend_sdk"
_HOST_NAME = re.compile(r"kiro_crew(\.[A-Za-z_]+)*")

#: What the built-in read off the dashboard state and its slots by private name. The
#: app hands the state to ``ctx.chat_slots`` and reads a slot's state through
#: ``ctx.chat_slots.status``; ``slot.key`` and ``slot.title`` are the slot's public
#: name and title, which that seam documents.
_PRIVATE = re.compile(
    r"\.get_slot\b|get_or_create_slot|\._slots\b|\.sessions\b|\.notify\(|notification_bus"
    r"|notification_rate_limiter|last_notification_persist|run_background_turn|push_slot"
    r"|conversation_log|_background_tasks|\._trust\b|_trust_scope|\._titled|\._dirty"
    r"|\._queue\b|_model_pick_gen|_pending_model_pick|\.model_withheld\b"
    r"|getattr\(\s*\w+\s*,\s*'model_withheld'|_model_runtime_pick_gen|enqueue_or_run_prompt"
    r"|\bslot\.append\(|\bslot\.model\s*="
    r"|(?:\bapp|http_app|request\.app)\s*(?:\.get\(|\[)\s*[\"']state[\"']"
)

#: The one module that imports other modules by a computed name: the facades' mirror,
#: which imports only the owner modules a facade hands it (``_OWNERS``, below).
_MIRROR = BACKEND / "_facade_mirror.py"


def _files() -> list[Path]:
    return sorted(BACKEND.rglob("*.py"))


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _package_owners(tree: ast.Module) -> bool:
    """Whether *tree* binds ``_OWNERS`` to a tuple of ``f"{__package__}.<module>"`` names."""
    for node in tree.body:
        if not (isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(node.value, ast.Tuple)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if not any(isinstance(t, ast.Name) and t.id == "_OWNERS" for t in targets):
            continue
        return all(
            isinstance(e, ast.JoinedStr)
            and len(e.values) == 2
            and isinstance(e.values[0], ast.FormattedValue)
            and isinstance(e.values[0].value, ast.Name)
            and e.values[0].value.id == "__package__"
            and isinstance(e.values[1], ast.Constant)
            and str(e.values[1].value).startswith(".")
            for e in node.value.elts
        )
    return False


def _imports(tree: ast.Module, *, mirror: bool = False) -> list[str]:
    """Every ``kiro_crew`` module *tree* imports, and every computed import it cannot prove.

    A computed ``import_module`` is proved package-relative in a facade that imports its
    ``_owner`` loop variable over its own ``_OWNERS`` table of ``{__package__}`` names,
    and in the facades' mirror (*mirror*), which only imports what a facade hands it.
    """
    owners = _package_owners(tree)
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [a.name for a in node.names if a.name.split(".")[0] == "kiro_crew"]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module.split(".")[0] == "kiro_crew":
                found.append(node.module)
        elif isinstance(node, ast.Call):
            name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
            if name in {"import_module", "__import__"} and node.args:
                arg = node.args[0]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    if arg.value.split(".")[0] == "kiro_crew":
                        found.append(arg.value)
                elif mirror or (owners and isinstance(arg, ast.Name) and arg.id == "_owner"):
                    continue
                else:
                    found.append(f"<computed import at line {node.lineno}>")
    return found


def _docstrings(tree: ast.Module) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                ids.add(id(body[0].value))
    return ids


def _code(tree: ast.Module) -> str:
    """The module's source with every docstring left out."""
    docs = _docstrings(tree)

    class _Strip(ast.NodeTransformer):
        def generic_visit(self, node: ast.AST) -> ast.AST:
            body = getattr(node, "body", None)
            if isinstance(body, list):
                node.body = [  # type: ignore[attr-defined]
                    n
                    for n in body
                    if not (isinstance(n, ast.Expr) and id(getattr(n, "value", None)) in docs)
                ] or [ast.Pass()]
            return super().generic_visit(node)

    return ast.unparse(_Strip().visit(tree))


def _sdk_names(tree: ast.Module) -> list[str]:
    """Every literal SDK name *tree* takes: ``sdk``/``require_sdk`` calls, the
    ``_SdkFunction`` spellings and the values of each ``_SdkNamespace`` table."""
    names: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        called = getattr(func, "attr", None) or getattr(func, "id", None)
        if called in {"sdk", "require_sdk", "_SdkFunction"}:
            if node.args and isinstance(node.args[0], ast.Constant):
                names.append(str(node.args[0].value))
        elif called == "_SdkNamespace" and len(node.args) > 1:
            table = node.args[1]
            if isinstance(table, ast.Dict):
                names += [str(v.value) for v in table.values if isinstance(v, ast.Constant)]
    return names


class TestNoHostImports(unittest.TestCase):
    def test_no_module_imports_kiro_crew(self) -> None:
        files = _files()
        self.assertGreater(len(files), 40, "the scan found too few modules")
        for path in files:
            found = _imports(_tree(path), mirror=path == _MIRROR)
            if path == _RESOLVER:
                # The resolver's one call is `importlib.import_module(SDK)`, on a name
                # this scan cannot see through.
                found = [f for f in found if not f.startswith("<computed import")]
            with self.subTest(module=path.relative_to(APP_ROOT).as_posix()):
                self.assertEqual(found, [])

    def test_the_only_host_name_is_the_backend_sdk_in_the_resolver(self) -> None:
        for path in _files():
            tree = _tree(path)
            allowed = _docstrings(tree)
            stray = [
                node.value
                for node in ast.walk(tree)
                if isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and _HOST_NAME.fullmatch(node.value)
                and id(node) not in allowed
            ]
            expected = [_SDK] if path == _RESOLVER else []
            with self.subTest(module=path.relative_to(APP_ROOT).as_posix()):
                self.assertEqual(stray, expected)

    def test_every_sdk_name_is_published_at_the_level_the_app_requires(self) -> None:
        from kiro_crew.apps import backend_sdk

        from backend import _host

        published = set(backend_sdk.__all__)
        levels = getattr(backend_sdk, "_EXPORT_LEVELS", {})
        seen: set[str] = set(_host.REQUIRED_SDK_NAMES)
        for path in _files():
            seen.update(_sdk_names(_tree(path)))
        self.assertGreater(len(seen), 15, "the scan found too few SDK names")
        for name in sorted(seen):
            with self.subTest(name=name):
                self.assertIn(name, published)
                self.assertLessEqual(
                    levels.get(name, backend_sdk.BACKEND_SDK_LEVEL), _host.REQUIRED_SDK_LEVEL
                )

    def test_every_name_health_requires_is_one_the_backend_takes(self) -> None:
        """``capability_issues`` names no SDK name the code does not use, and misses none."""
        from backend import _host

        taken: set[str] = set()
        for path in _files():
            taken.update(_sdk_names(_tree(path)))
        required = list(_host.REQUIRED_SDK_NAMES)
        self.assertEqual(len(required), len(set(required)))
        self.assertLessEqual(set(required), taken)
        self.assertLessEqual(taken - {"IS_WINDOWS"}, set(required))

    def test_the_resolver_has_no_host_import_of_its_own(self) -> None:
        tree = _tree(_RESOLVER)
        names: list[str] = []
        for node in tree.body:
            if isinstance(node, ast.Import):
                names += [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names.append(node.module or "")
        self.assertEqual(
            sorted(names),
            [
                "__future__",
                "aiohttp",
                "dataclasses",
                "importlib",
                "logging",
                "pathlib",
                "re",
                "threading",
                "typing",
            ],
        )

    def test_the_resolver_offers_no_lookup_of_an_arbitrary_module(self) -> None:
        from backend import _host

        for name in ("_host_attr", "_host_module", "HOST_SURFACE", "attr", "module"):
            self.assertFalse(hasattr(_host, name), name)

    def test_nothing_reads_the_dashboard_state_or_a_private_attribute_of_it(self) -> None:
        for path in _files():
            code = _code(_tree(path))
            with self.subTest(module=path.relative_to(APP_ROOT).as_posix()):
                match = _PRIVATE.search(code)
                self.assertIsNone(match, match.group(0) if match else "")

    def test_the_mirror_is_only_handed_a_facades_own_owners(self) -> None:
        """What makes the mirror's computed imports package-relative."""
        calls = 0
        for path in _files():
            for node in ast.walk(_tree(path)):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "install"
                    and ast.unparse(node.func.value) == "_facade_mirror"
                ):
                    calls += 1
                    with self.subTest(module=path.relative_to(APP_ROOT).as_posix()):
                        self.assertTrue(_package_owners(_tree(path)))
                        self.assertEqual(ast.unparse(node.args[1]), "_OWNERS")
        self.assertGreater(calls, 0)

    def test_only_the_resolver_reads_the_gateway_application(self) -> None:
        for path in _files():
            if path == _RESOLVER:
                continue
            with self.subTest(module=path.relative_to(APP_ROOT).as_posix()):
                self.assertNotIn("http_app", _code(_tree(path)))

    def test_nothing_names_the_builtin_package(self) -> None:
        for path in _files():
            text = path.read_text(encoding="utf-8")
            with self.subTest(module=path.relative_to(APP_ROOT).as_posix()):
                self.assertNotIn("apps.builtins", text)


if __name__ == "__main__":
    unittest.main()
