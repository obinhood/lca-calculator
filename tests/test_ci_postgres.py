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
import os
import pathlib
import re
import subprocess
import sys

from sqlalchemy.engine import make_url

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


def test_one_module_reads_TEST_POSTGRES_URL():
    reads = re.compile(r"environ(?:\.get\(|\[)\s*[\"']TEST_POSTGRES_URL[\"']")
    readers = sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / "tests").glob("*.py")
                     if reads.search(p.read_text()))
    assert readers == ["tests/postgres_util.py"], readers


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
