"""Every call into the branch-scoped services states `force_allowed`.

`force_allowed` is what makes a portal principal's branch list final, even when it is empty. A call that forgets it
(on most of these functions the parameter defaults to `False`) lets a missing list fall back to `branch_company_ids`:
the `portal_branches` rows of every tenant, and every company when that table is empty. Nothing in the types or the
routes notices, so the contract is read off the source: the functions that take the parameter are found by walking the
production code, then each call to them is checked to pass it. A new function with the parameter joins the contract
by itself.

The check is by name, not by type, and reads whether the flag is stated, not its value: an API-key caller states
`force_allowed=False` and passes. A function handed over as a value is counted (see `HANDED_OVER`); `getattr` and
string dispatch are out of its sight.
"""

import ast
import os
import textwrap
from collections import Counter
from pathlib import Path
from typing import NamedTuple

import pytest

ROOT = Path(__file__).resolve().parents[1]
FLAG = 'force_allowed'
# Production code only: tests call these functions without the flag on purpose, and `alembic/versions` is frozen
# history. Every hidden directory is skipped too: checkouts (`.claude`), environments (`.venv`) and tool caches.
SKIPPED_DIRS = {'venv', 'node_modules', '__pycache__', 'tests', 'web'}
SKIPPED_PREFIXES = {('alembic', 'versions')}

# (file, enclosing function, callee) -> why this call may leave the flag out. Empty on purpose: every call in the
# code states it, and a call that cannot (it has no way to say who is asking) is added here with its reason.
FORCE_ALLOWED_EXCEPTIONS: dict[tuple[str, str, str], str] = {}

# (file, name used in the call) -> the function it stands for. The editor routes hand a reader over as a value and
# call it under another name; the walk checks those calls like direct ones. Each name stands for either of the two
# readers: the table only needs the position of the flag, and both take it at the same one.
CALLED_UNDER_OTHER_NAMES = {
    ('dashboard_routes.py', 'fetch_fn'): 'fetch_manual_review_facts',
    ('manual_fact_editor.py', 'fetch_editor'): 'fetch_manual_review_facts',
}
# (file, function) -> how many times it is referenced without being called. A name walk cannot follow such a
# reference to the call, so every one is counted and a new one fails the test: see the message there for what to do.
HANDED_OVER = Counter(
    {
        ('dashboard_routes.py', 'fetch_manual_review_facts'): 1,
        ('dashboard_routes.py', 'fetch_manual_opz_facts'): 1,
        ('manual_fact_editor.py', 'fetch_manual_review_facts'): 1,
        ('manual_fact_editor.py', 'fetch_manual_opz_facts'): 1,
    }
)

# Floors, a little under what the code has today (17 functions, 34 calls): a renamed parameter or a restructured
# walk must not turn the contract into a check of nothing. The anchors are the main branch-scoped services.
MIN_FUNCTIONS = 15
MIN_CALLS = 30
ANCHOR_FUNCTIONS = {'fetch_branches', 'fetch_staff', 'fetch_plan_fact', 'save_plan_settings', 'save_manual_facts'}


class Omission(NamedTuple):
    file: str
    line: int
    enclosing: str
    callee: str

    def __str__(self) -> str:
        return f'{self.file}:{self.line} {self.enclosing}() calls {self.callee}() without {FLAG}'


class Scan(NamedTuple):
    omissions: list[Omission]
    checked: list[tuple[str, int]]  # (file, line) of every call the check looked at
    aliases_used: set[tuple[str, str]]  # keys of `CALLED_UNDER_OTHER_NAMES`-style tables met in a call


class Production(NamedTuple):
    trees: dict[str, ast.Module]
    functions: dict[str, int | None]
    scan: Scan


def _production_trees() -> dict[str, ast.Module]:
    trees: dict[str, ast.Module] = {}
    for directory, subdirectories, names in os.walk(ROOT):
        relative_dir = Path(directory).relative_to(ROOT)
        subdirectories[:] = [
            name for name in subdirectories
            if not name.startswith('.')
            and name not in SKIPPED_DIRS
            and (*relative_dir.parts, name) not in SKIPPED_PREFIXES
        ]
        for name in names:
            if name.endswith('.py'):
                relative = (relative_dir / name).as_posix()
                trees[relative] = ast.parse((ROOT / relative).read_text(encoding='utf-8'), filename=relative)
    return trees


def _flag_functions(trees: dict[str, ast.Module]) -> dict[str, int | None]:
    """Function name -> position of `force_allowed` among its positional parameters; `None` if keyword-only."""
    positions: dict[str, int | None] = {}
    for tree in trees.values():
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            positional = [arg.arg for arg in node.args.posonlyargs + node.args.args]
            if FLAG in positional:
                position = positional.index(FLAG)
                if positional[0] in ('self', 'cls'):
                    position -= 1
            elif any(arg.arg == FLAG for arg in node.args.kwonlyargs):
                position = None
            else:
                continue
            # Calls are matched by name, so two functions of one name could not be told apart.
            assert node.name not in positions, f'{node.name}() takes {FLAG} in more than one place'
            positions[node.name] = position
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


def _renames(
    file: str, tree: ast.Module, functions: dict[str, int | None], aliases: dict[tuple[str, str], str]
) -> dict[str, str]:
    """Name used in a call -> function it stands for: `from x import f as g`, then the listed hand-overs."""
    renames = {
        item.asname: item.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for item in node.names
        if item.asname and item.name in functions
    }
    renames.update({used: stands_for for (path, used), stands_for in aliases.items() if path == file})
    return renames


def _states_the_flag(call: ast.Call, position: int | None) -> bool:
    """`force_allowed=...`, a positional argument at its place, or `*args` / `**kwargs` (their content is not visible
    to a source walk, so they count as stating it; no call into these functions forwards them today)."""
    return (
        any(keyword.arg in (FLAG, None) for keyword in call.keywords)
        or any(isinstance(arg, ast.Starred) for arg in call.args)
        or (position is not None and len(call.args) > position)
    )


def _scan(
    trees: dict[str, ast.Module], functions: dict[str, int | None], aliases: dict[tuple[str, str], str]
) -> Scan:
    scan = Scan([], [], set())
    for file, tree in trees.items():
        renames = _renames(file, tree, functions, aliases)
        walker = _CallWalker()
        walker.visit(tree)
        for enclosing, call in walker.calls:
            func = call.func
            used = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
            callee = renames.get(used, used)
            if callee not in functions:
                continue
            scan.checked.append((file, call.lineno))
            if (file, used) in aliases:
                scan.aliases_used.add((file, used))
            if not _states_the_flag(call, functions[callee]):
                scan.omissions.append(Omission(file, call.lineno, enclosing, callee))
    return scan


def _handed_over(trees: dict[str, ast.Module], functions: dict[str, int | None]) -> Counter:
    """(file, function) -> references to a function with the flag that are not calls."""
    found: Counter = Counter()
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
                found[file, name] += 1
    return found


def _without_exceptions(omissions: list[Omission], exceptions: dict[tuple[str, str, str], str]) -> list[Omission]:
    return [o for o in omissions if (o.file, o.enclosing, o.callee) not in exceptions]


@pytest.fixture(scope='module')
def production() -> Production:
    trees = _production_trees()
    functions = _flag_functions(trees)
    return Production(trees, functions, _scan(trees, functions, CALLED_UNDER_OTHER_NAMES))


def test_every_call_into_a_branch_scoped_service_states_force_allowed(production):
    forgotten = [str(o) for o in _without_exceptions(production.scan.omissions, FORCE_ALLOWED_EXCEPTIONS)]

    assert not forgotten, f'state {FLAG} (a portal principal makes its branch list final with it): {forgotten}'


def test_the_check_sees_what_it_is_meant_to_guard(production):
    assert len(production.functions) >= MIN_FUNCTIONS, sorted(production.functions)
    assert not ANCHOR_FUNCTIONS - set(production.functions), sorted(ANCHOR_FUNCTIONS - set(production.functions))
    assert len(production.scan.checked) >= MIN_CALLS


def test_the_exceptions_are_real_omissions(production):
    omitted = {(o.file, o.enclosing, o.callee) for o in production.scan.omissions}

    assert set(FORCE_ALLOWED_EXCEPTIONS) <= omitted


def test_the_calls_under_other_names_are_still_made(production):
    # A renamed receiving parameter would leave its call unchecked and this table silently stale.
    unknown = set(CALLED_UNDER_OTHER_NAMES.values()) - set(production.functions)
    assert not unknown, f'not functions taking {FLAG}: {sorted(unknown)}'
    unused = set(CALLED_UNDER_OTHER_NAMES) - production.scan.aliases_used
    assert not unused, f'no call under these names any more (renamed? then rename the entry): {sorted(unused)}'


def test_no_function_is_handed_over_without_being_listed(production):
    handed_over = _handed_over(production.trees, production.functions)

    assert handed_over == HANDED_OVER, (
        f'handed over without being listed: {sorted((handed_over - HANDED_OVER).items())}; '
        f'listed but gone: {sorted((HANDED_OVER - handed_over).items())}. '
        'Same receiver as a listed one: raise the count. A receiver that calls it under its own name: add that name to '
        'CALLED_UNDER_OTHER_NAMES so the call is checked. Anything else (to_thread, partial, a dict value): check by '
        'hand that the call states the flag, then raise the count. Gone: lower the count or delete the entry.'
    )


def _source(code: str) -> dict[str, ast.Module]:
    return {'service.py': ast.parse(textwrap.dedent(code))}


def test_an_exception_excuses_only_its_own_call():
    omissions = [Omission('a.py', 3, 'route', 'fetch_branches'), Omission('a.py', 9, 'other_route', 'fetch_branches')]

    left = _without_exceptions(omissions, {('a.py', 'route', 'fetch_branches'): 'no principal to ask'})

    assert left == [omissions[1]]


@pytest.mark.parametrize(
    ('call', 'forgotten'),
    [
        ('fetch_branches(db, ids, force_allowed=True)', False),
        ('fetch_branches(db, ids, force_allowed=False)', False),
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

    scan = _scan(trees, functions, {})

    assert functions == {'fetch_branches': 2}
    assert [o.enclosing for o in scan.omissions] == (['route'] if forgotten else [])


def test_the_check_follows_a_keyword_only_flag_and_a_method():
    trees = _source(
        """
        async def read(db, *args, force_allowed=False): ...

        class Reader:
            async def read_all(self, db, ids, force_allowed=False): ...

        async def route(db, ids, reader):
            await read(db)
            await read(db, 1, 2, 3)
            await reader.read_all(db, ids)
            await reader.read_all(db, ids, True)
            await read(db, force_allowed=True)
        """
    )
    functions = _flag_functions(trees)

    scan = _scan(trees, functions, {})

    assert functions == {'read': None, 'read_all': 2}
    assert [(o.callee, o.line) for o in scan.omissions] == [('read', 8), ('read', 9), ('read_all', 10)]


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
    aliases = {('service.py', 'fetch_fn'): 'read_reviews'}

    scan = _scan(trees, functions, aliases)

    assert [(o.enclosing, o.callee) for o in scan.omissions] == [('route', 'read_reviews')]
    assert scan.aliases_used == set(aliases)
    assert _handed_over(trees, functions) == Counter({('service.py', 'read_reviews'): 1})
