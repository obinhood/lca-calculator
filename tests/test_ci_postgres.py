"""CI runs the suite's PostgreSQL cases against a real PostgreSQL 16, and none skips there.

The backend job, which runs the suite, had no server: the demo seed's two PostgreSQL cases
skipped there, and the other race tests whose correctness rests on PostgreSQL's locking ran
on SQLite alone, whose one writer makes a row lock redundant. Deleting such a lock left
CI green. The job now runs a postgres:16 service and names it in TEST_POSTGRES_URL on the
step that runs the suite, every PostgreSQL case gets its database from one place
(tests/postgres_util.py), and under CI a case without a server fails instead of skipping.

The workflow is read as text: the suite has no YAML parser, and these are the lines a
change to the workflow would have to touch.
"""
import ast
import os
import pathlib
import re
import subprocess
import sys
from fnmatch import fnmatch
from xml.etree import ElementTree

import pytest
from sqlalchemy.engine import make_url

from tests.postgres_util import require_server

ROOT = pathlib.Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
# A PostgreSQL case present on every tree since the first one: the demo seed's double click.
PG_CASE = ("tests/test_demo_seed_concurrency.py::test_a_load_that_starts_while_another_is_"
           "unfinished_gets_what_it_would_after_it[postgresql-the same organisation]")


def _job(name: str) -> str:
    """One job of the workflow, from its key to the next job's."""
    lines = WORKFLOW.read_text().splitlines()
    start = lines.index(f"  {name}:")
    end = next((i for i in range(start + 1, len(lines)) if re.match(r"  \S", lines[i])),
               len(lines))
    return "\n".join(lines[start:end])


def _step(job: str, run: str) -> str:
    """The step of `job` whose `run:` is `run`, from its `- ` to the next step's."""
    steps = re.split(r"\n(?=      - )", job)
    found = [s for s in steps if re.search(rf"^\s+run: {re.escape(run)}\s*$", s, re.M)]
    assert len(found) == 1, f"{len(found)} steps run {run!r}"
    return found[0]


def test_the_job_that_runs_the_suite_runs_a_postgres_16_service():
    job = _job("backend")
    assert re.search(r"^    services:\n      postgres:\n        image: postgres:16$", job,
                     re.M), "the backend job runs no postgres:16 service"
    assert "--health-cmd pg_isready" in job, "the suite may start before the server is up"


def test_the_suite_s_step_names_that_server_and_the_suite_still_runs_on_sqlite():
    job = _job("backend")
    m = re.search(r"^\s+TEST_POSTGRES_URL: (\S+)$", _step(job, "python -m pytest -q"), re.M)
    assert m, "the step that runs the suite does not set TEST_POSTGRES_URL"
    url = make_url(m.group(1))
    service = dict(re.findall(r"(POSTGRES_USER|POSTGRES_PASSWORD|POSTGRES_DB): (\S+)", job))
    port = re.search(r'ports: \["(\d+):5432"\]', job)
    assert port, "the service publishes no port"
    assert (url.drivername, url.username, url.password, url.host, url.port,
            url.database) == ("postgresql+psycopg2", service.get("POSTGRES_USER"),
                              service.get("POSTGRES_PASSWORD"), "localhost",
                              int(port.group(1)), service.get("POSTGRES_DB")), url
    # The app's own engine, and every case that does not ask for PostgreSQL, stay on
    # SQLite: the job sets no DATABASE_URL, and nothing else names the server.
    assert "DATABASE_URL" not in job
    assert job.count("TEST_POSTGRES_URL") == 1


def _takes_the_server_url(tree) -> bool:
    """Names TEST_POSTGRES_URL as a value (os.getenv, environ.get or [...], `in
    os.environ`, however spelt or split), or takes tests/postgres_util.py's URL."""
    bound = set()                                       # names postgres_util is bound to
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and node.value == "TEST_POSTGRES_URL":
            return True
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if (node.module or "").endswith("postgres_util") \
                        and alias.name in ("URL", "*"):
                    return True
                if alias.name == "postgres_util":
                    bound.add(alias.asname or alias.name)
        elif isinstance(node, ast.Import):
            bound.update(a.asname or a.name for a in node.names
                         if a.name.endswith("postgres_util"))
    return any(isinstance(n, ast.Attribute) and n.attr == "URL"
               and ast.unparse(n.value) in bound for n in ast.walk(tree))


# Where pytest, run from the repository's root as CI runs it, never looks: its default
# norecursedirs. Everywhere else it may load a module, a conftest.py first of all, and
# one at the root is loaded before any test.
_NOT_WALKED = ("*.egg", ".*", "_darcs", "build", "CVS", "dist", "node_modules", "venv",
               "{arch}")


def _readers(root) -> list:
    found = []
    for at, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if not any(fnmatch(d, p) for p in _NOT_WALKED)]
        found += [pathlib.Path(at, f) for f in files if f.endswith(".py")]
    return sorted(p.relative_to(root).as_posix() for p in found
                  if _takes_the_server_url(ast.parse(p.read_text(), str(p))))


def test_one_module_reads_TEST_POSTGRES_URL():
    """Every other module gets PostgreSQL from its fixtures, whose require_server FAILS
    under CI: a skip of a module's own would pass there unseen. This module names the
    variable only to take it out of a child's environment, and in the guard's examples."""
    readers = [m for m in _readers(ROOT) if m != "tests/test_ci_postgres.py"]
    assert readers == ["tests/postgres_util.py"], (
        f"{readers}: only tests/postgres_util.py may read TEST_POSTGRES_URL or hand out "
        f"its URL; ask for the postgres_engine or seeded_postgres_engine fixture")


# Each a module that could take the server's URL without require_server, which fails
# under CI: so each could skip there. Then modules that do not take it.
_GETENV = 'import os\nURL = os.getenv("TEST_POSTGRES_URL")\n'
_TAKES = {
    "tests/test_getenv.py": 'import os\nURL = os.getenv("TEST_POSTGRES_URL")\n',
    "tests/test_bare_getenv.py": 'from os import getenv\nURL = getenv("TEST_POSTGRES_URL")\n',
    "tests/test_get.py": 'import os\nURL = os.environ.get("TEST_POSTGRES_URL")\n',
    "tests/test_index.py": 'import os\nURL = os.environ["TEST_POSTGRES_URL"]\n',
    "tests/test_split.py": 'import os\nURL = os.environ.get(\n    "TEST_POSTGRES_URL")\n',
    "tests/test_membership.py": (
        'import os\nimport pytest\nneeds = pytest.mark.skipif(\n'
        '    "TEST_POSTGRES_URL" not in os.environ, reason="no server")\n'),
    "tests/test_shared_url.py": (
        'import pytest\nfrom tests.postgres_util import URL\n'
        'needs = pytest.mark.skipif(not URL, reason="no server")\n'),
    "tests/test_shared_module.py": (
        'import pytest\nfrom tests import postgres_util as pu\n'
        'needs = pytest.mark.skipif(not pu.URL, reason="no server")\n'),
    "tests/test_dotted_module.py": (
        'import pytest\nimport tests.postgres_util\n'
        'needs = pytest.mark.skipif(not tests.postgres_util.URL, reason="no server")\n'),
    "app/somewhere.py": 'import os\nURL = os.getenv("TEST_POSTGRES_URL")\n',
    "conftest.py": _GETENV,
    "docs/conftest.py": 'import os\nURL = os.environ.get("TEST_POSTGRES_URL")\n',
}
_TAKES_NOT = {
    "tests/test_fixtures.py": (
        'from tests.postgres_util import BACKENDS, InFlight\n'
        'def test_it(postgres_engine):\n    pass\n'),
    "tests/test_prose.py": (
        '"""Runs on PostgreSQL when TEST_POSTGRES_URL names a server: see\n'
        'tests/postgres_util.py."""\n'),
    "tests/test_other_url.py": (
        'from sqlalchemy.engine import URL\nfrom tests import postgres_util\n'
        'u = URL.create("sqlite")\nb = postgres_util.BACKENDS\n'),
    # Where pytest never looks: an installed package may read what it likes.
    ".venv/lib/site-packages/somewhere.py": _GETENV,
    "frontend/node_modules/x/somewhere.py": _GETENV,
}


def test_the_guard_finds_each_way_a_module_could_take_the_server_s_url(tmp_path):
    for rel, src in {**_TAKES, **_TAKES_NOT}.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(src)
    assert _readers(tmp_path) == sorted(_TAKES)


def _run_pg_case(ci: bool):
    env = {k: v for k, v in os.environ.items() if k not in ("TEST_POSTGRES_URL", "CI")}
    if ci:
        env["CI"] = "true"
    run = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                          PG_CASE], cwd=ROOT, env=env, capture_output=True, text=True,
                         timeout=300)
    return run.returncode, run.stdout.strip().splitlines()[-1]


def test_under_ci_a_postgresql_case_with_no_server_fails_rather_than_skips():
    code, summary = _run_pg_case(ci=True)
    assert code != 0 and "skipped" not in summary, summary
    assert re.search(r"\b1 (failed|error)\b", summary), summary


def test_the_control_outside_ci_the_same_case_skips():
    code, summary = _run_pg_case(ci=False)
    assert code == 0 and re.search(r"\b1 skipped\b", summary), summary


# --- a template that fails to build -------------------------------------------------------

_BROKEN = {     # how the migration chain fails, and what each test that asks must be told
    # The words are made as it runs, so they reach a test only through what it said: the
    # command line, which every reason names, does not hold them.
    "exits": ("import sys; sys.exit('the migration chain failed: ' + 'probe'.upper())",
              "the migration chain failed: PROBE"),
    "hangs": ("import time; time.sleep(20)", "did not finish building in 2 s"),
}


@pytest.mark.parametrize("how", sorted(_BROKEN))
def test_a_template_that_failed_to_build_fails_every_test_that_asks_for_it(tmp_path, how):
    """The session builds each template once. A failed build was kept as if built: the
    first test to ask errored with what the build said, and each later one was handed a
    copy of a database nobody had migrated, so a test that writes failed on a missing
    table, far from the cause, and one that does not passed. Each now errors with the
    build's own words, or with how long it ran without finishing."""
    require_server()
    code, told = _BROKEN[how]
    assert told not in code
    (tmp_path / "conftest.py").write_text(
        "import sys\n"
        "from tests import postgres_util\n"
        "from tests.postgres_util import postgres_engine, postgres_templates  # noqa\n"
        f"postgres_util._BUILD['migrated'] = [sys.executable, '-c', {code!r}]\n"
        "postgres_util.BUILD_TIMEOUT_S = 2\n")
    (tmp_path / "test_two.py").write_text(
        "def test_first(postgres_engine):\n    pass\n\n\n"
        "def test_second(postgres_engine):\n    pass\n")
    report = tmp_path / "report.xml"
    subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                    f"--junitxml={report}", "test_two.py"], cwd=tmp_path,
                   env={**os.environ, "PYTHONPATH": str(ROOT)}, capture_output=True,
                   timeout=300)
    told_each = {case.get("name"): [told in (e.get("message", "") + (e.text or ""))
                                    for e in case.iter("error")]
                 for case in ElementTree.parse(report).getroot().iter("testcase")}
    assert told_each == {"test_first": [True], "test_second": [True]}, told_each
