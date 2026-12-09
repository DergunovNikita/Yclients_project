"""Every call into the branch-scoped services states `force_allowed`.

`force_allowed` is what makes a portal principal's branch list final, even when it is empty. A call that forgets it
(the parameter defaults to `False`) lets a missing list fall back to `branch_company_ids`: the `portal_branches` rows
of every tenant, and every company when that table is empty. Nothing in the types or the routes notices, so the
contract is read off the source: the functions that take the parameter are found by walking the production code, then
each call to them is checked to pass it. A new function with the parameter joins the contract by itself.
"""

import ast
import os
import textwrap
from pathlib import Path
from typing import NamedTuple

import pytest

ROOT = Path(__file__).resolve().parents[1]
FLAG = 'force_allowed'
# Production code only: tests call these functions without the flag on purpose (an API key has none), and
# `alembic/versions` is frozen history. `.claude` holds other checkouts when this one is the main repository.
SKIPPED_DIRS = {'.git', '.claude', '.venv', 'venv', 'node_modules', '__pycache__', 'tests', 'web', 'tech_debt'}
SKIPPED_PREFIXES = {('alembic', 'versions')}

# (file, enclosing function, callee) -> why this call may leave the flag out. Empty on purpose: every call in the
# code today states it, and a call that has a reason not to (an API key with no principal) is added here, not left.
FORCE_ALLOWED_EXCEPTIONS: dict[tuple[str, str, str], str] = {}

# Calls that forward `*args` / `**kwargs` count as stating the flag, because the arguments are not visible to a
# source walk. There are none in the code today; keep this list in step if one appears.

# (file, name used in the call) -> the function it stands for. The editor routes hand a reader over as a value and
# call it under another name; the walk checks those calls like direct ones.
CALLED_UNDER_OTHER_NAMES = {
    ('dashboard_routes.py', 'fetch_fn'): 'fetch_manual_review_facts',
    ('manual_fact_editor.py', 'fetch_editor'): 'fetch_manual_review_facts',
}
# (file, function) pairs referenced without being called. A name walk cannot follow such a reference to the call, so
# every one is listed: a new one fails the test and sends its author to `CALLED_UNDER_OTHER_NAMES` above.
HANDED_OVER = {
    ('dashboard_routes.py', 'fetch_manual_review_facts'),
    ('dashboard_routes.py', 'fetch_manual_opz_facts'),
    ('manual_fact_editor.py', 'fetch_manual_review_facts'),
    ('manual_fact_editor.py', 'fetch_manual_opz_facts'),
}

# Floors, a little under what the code has today (17 functions, 34 calls, 12 of them in the routes): a renamed
# parameter or a restructured walk must not turn the contract into a check of nothing.
MIN_FUNCTIONS = 15
MIN_CALLS = 30
MIN_ROUTE_CALLS = 10


class Omission(NamedTuple):
    file: str
    line: int
    enclosing: str
    callee: str

    def __str__(self) -> str:
        return f'{self.file}:{self.line} {self.enclosing}() calls {self.callee}() without {FLAG}'


def _production_trees() -> dict[str, ast.Module]:
    trees: dict[str, ast.Module] = {}
    for directory, subdirectories, names in os.walk(ROOT):
        relative_dir = Path(directory).relative_to(ROOT)
        subdirectories[:] = [
            name for name in subdirectories
            if name not in SKIPPED_DIRS and (*relative_dir.parts, name) not in SKIPPED_PREFIXES
        ]
        for name in names:
            if name.endswith('.py'):
                relative = (relative_dir / name).as_posix()
                trees[relative] = ast.parse((ROOT / relative).read_text(), filename=relative)
    return trees


def _flag_functions(trees: dict[str, ast.Module]) -> dict[str, int]:
    """Function name -> position of `force_allowed` among its positional parameters (`self` / `cls` not counted)."""
    positions: dict[str, int] = {}
    for tree in trees.values():
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            positional = [arg.arg for arg in node.args.posonlyargs + node.args.args]
            if FLAG not in positional and FLAG not in (arg.arg for arg in node.args.kwonlyargs):
                continue
            position = positional.index(FLAG) if FLAG in positional else len(positional)
            if positional[:1] in (['self'], ['cls']):
                position -= 1
            # Two functions of one name: the later argument is the stricter reading of a call.
            positions[node.name] = max(positions.get(node.name, 0), position)
    return positions


class _CallWalker(ast.NodeVisitor):
    def __init__(self) -> None:
        self.scope: list[str] = []
        self.calls: list[tuple[str, ast.Call]] = []

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Call(self, node: ast.Call) -> None:
        self.calls.append((self.scope[-1] if self.scope else '<module>', node))
        self.generic_visit(node)


def _names_in_file(file: str, tree: ast.Module, functions: dict[str, int], aliases: dict[tuple[str, str], str]):
    """Name used in a call -> function it stands for: `from x import f as g` and the editor routes' hand-overs."""
    names = {used: stands_for for (path, used), stands_for in aliases.items() if path == file}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names.update({item.asname: item.name for item in node.names if item.asname and item.name in functions})
    return names


def _states_the_flag(call: ast.Call, position: int) -> bool:
    return (
        any(keyword.arg in (FLAG, None) for keyword in call.keywords)  # `force_allowed=...` or `**scope`
        or any(isinstance(arg, ast.Starred) for arg in call.args)
        or len(call.args) > position
    )


def _omissions(
    trees: dict[str, ast.Module], functions: dict[str, int], aliases: dict[tuple[str, str], str]
) -> tuple[list[Omission], list[tuple[str, int]]]:
    """Calls that leave the flag out, and every call the check looked at as (file, line)."""
    omissions: list[Omission] = []
    checked: list[tuple[str, int]] = []
    for file, tree in trees.items():
        names = _names_in_file(file, tree, functions, aliases)
        walker = _CallWalker()
        walker.visit(tree)
        for enclosing, call in walker.calls:
            func = call.func
            used = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
            callee = names.get(used, used)
            if callee not in functions:
                continue
            checked.append((file, call.lineno))
            if not _states_the_flag(call, functions[callee]):
                omissions.append(Omission(file, call.lineno, enclosing, callee))
    return omissions, checked


def _handed_over(trees: dict[str, ast.Module], functions: dict[str, int]) -> set[tuple[str, str]]:
    """Functions with the flag that are referenced without being called."""
    found: set[tuple[str, str]] = set()
    for file, tree in trees.items():
        called = {id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                name = node.id
            elif isinstance(node, ast.Attribute):
                name = node.attr
            else:
                continue
            if name in functions and id(node) not in called:
                found.add((file, name))
    return found


@pytest.fixture(scope='module')
def production():
    trees = _production_trees()
    functions = _flag_functions(trees)
    omissions, checked = _omissions(trees, functions, CALLED_UNDER_OTHER_NAMES)
    return trees, functions, omissions, checked


def test_every_call_into_a_branch_scoped_service_states_force_allowed(production):
    _, _, omissions, _ = production

    forgotten = [
        str(omission) for omission in omissions
        if (omission.file, omission.enclosing, omission.callee) not in FORCE_ALLOWED_EXCEPTIONS
    ]

    assert not forgotten, f'pass {FLAG} (a portal principal makes its branch list final with it): {forgotten}'


def test_the_check_sees_what_it_is_meant_to_guard(production):
    _, functions, _, checked = production

    assert len(functions) >= MIN_FUNCTIONS, sorted(functions)
    assert len(checked) >= MIN_CALLS
    assert sum(file == 'dashboard_routes.py' for file, _ in checked) >= MIN_ROUTE_CALLS


def test_the_exceptions_and_hand_overs_are_real(production):
    trees, functions, omissions, _ = production
    handed_over = _handed_over(trees, functions)

    assert set(FORCE_ALLOWED_EXCEPTIONS) <= {(o.file, o.enclosing, o.callee) for o in omissions}
    assert all(callee in functions for callee in CALLED_UNDER_OTHER_NAMES.values())
    assert handed_over == HANDED_OVER, (
        f'handed over without being listed: {sorted(handed_over - HANDED_OVER)}; '
        f'listed but gone: {sorted(HANDED_OVER - handed_over)}'
    )


def _source(code: str) -> dict[str, ast.Module]:
    return {'service.py': ast.parse(textwrap.dedent(code))}


@pytest.mark.parametrize(
    ('call', 'forgotten'),
    [
        ('fetch_branches(db, ids, force_allowed=True)', False),
        ('fetch_branches(db, ids, True)', False),
        ('fetch_branches(db, **scope)', False),
        ('fetch_branches(*args)', False),
        ('fetch_branches(db, ids)', True),
        ('fetch_branches(db)', True),
        ('branches.fetch_branches(db, ids)', True),
        ('fetch_branches(db, ids, allowed_company_ids=ids)', True),
        ('fb(db, ids)', True),
        ('fb(db, ids, force_allowed=True)', False),
        ('other(db, ids)', False),
    ],
)
def test_the_check_tells_a_forgotten_flag_from_a_stated_one(call, forgotten):
    trees = _source(
        f"""
        from branches import fetch_branches as fb

        async def fetch_branches(db, allowed_company_ids=None, force_allowed=False): ...

        async def route(db, ids, scope, args):
            await {call}
        """
    )
    functions = _flag_functions(trees)

    omissions, _ = _omissions(trees, functions, {})

    assert functions == {'fetch_branches': 2}
    assert [o.enclosing for o in omissions] == (['route'] if forgotten else [])


def test_the_check_follows_a_keyword_only_flag_and_a_method():
    trees = _source(
        """
        async def read(db, *, force_allowed=False): ...

        class Reader:
            async def read_all(self, db, ids, force_allowed=False): ...

        async def route(db, ids, reader):
            await read(db)
            await reader.read_all(db, ids)
            await reader.read_all(db, ids, True)
            await read(db, force_allowed=True)
        """
    )
    functions = _flag_functions(trees)

    omissions, _ = _omissions(trees, functions, {})

    assert [(o.callee, o.line) for o in omissions] == [('read', 8), ('read_all', 9)]


def test_the_check_follows_a_function_called_under_another_name():
    trees = _source(
        """
        async def read_reviews(db, force_allowed=False): ...

        async def route(db, fetch_fn):
            await fetch_fn(db)
            await fetch_fn(db, force_allowed=True)

        async def pick(db):
            fetch = read_reviews
            return await fetch(db, True)
        """
    )
    functions = _flag_functions(trees)

    omissions, _ = _omissions(trees, functions, {('service.py', 'fetch_fn'): 'read_reviews'})

    assert [(o.enclosing, o.callee) for o in omissions] == [('route', 'read_reviews')]
    assert _handed_over(trees, functions) == {('service.py', 'read_reviews')}
