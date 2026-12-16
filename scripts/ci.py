"""Run the repository's unit suites and frontend build."""

import argparse
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter


ROOT = Path(__file__).resolve().parents[1]
MINIMUMS = {"backend": 700, "eval": 45, "scripts": 25, "pytest": 13}
SUITES = (
    ("backend", ROOT / "backend", ("-s", "tests")),
    ("eval", ROOT, ("-s", "eval/tests")),
    ("scripts", ROOT, ("-s", "scripts", "-p", "test_*.py")),
)
TEST_SUMMARY = re.compile(r"^Ran (\d+) tests? in \d+(?:\.\d+)?s$")
PYTEST_SUMMARY = re.compile(r"^(\d+) passed(?:, .*?)? in .+$")
APPLICATION_PREFIXES = (
    "KB_", "QDRANT_", "VECTOR_", "CUTOVER_", "RAG_", "OLLAMA_",
    "MODEL_", "CHAT_", "EMBED_", "OPENAI_", "LANGCHAIN_", "LANGSMITH_",
)


def unit_environment(data_dir: str) -> dict[str, str]:
    # The unit fixtures set their own endpoints and SQLite paths where needed.
    # In particular db imports python-dotenv, even during discovery.
    env = {
        key: value for key, value in os.environ.items()
        if not key.upper().startswith(APPLICATION_PREFIXES)
        and key.upper() not in {"JWT_SECRET", "EVAL_PASSWORD", "PREFLIGHT_TOKEN", "PYTHONPATH"}
    }
    env.update(PYTHONUTF8="1", PYTHON_DOTENV_DISABLED="1", KB_DATA_DIR=data_dir)
    return env


def run_step(
    label: str, command: list[str], cwd: Path, *, env: dict[str, str] | None = None, unit: bool = False,
) -> tuple[int, int | None]:
    command_text = subprocess.list2cmdline(command) if os.name == "nt" else shlex.join(command)
    print(f"\n[{label}] cwd={cwd}\n[{label}] $ {command_text}", flush=True)
    start = perf_counter()
    count = None
    try:
        with subprocess.Popen(
            command, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace",
        ) as process:
            assert process.stdout is not None
            for line in process.stdout:
                print(line, end="", flush=True)
                pattern = PYTEST_SUMMARY if label == "pytest" else TEST_SUMMARY
                if unit and (summary := pattern.fullmatch(line.strip())):
                    count = int(summary[1])
            code = process.wait()
    except OSError as error:
        print(f"[{label}] {error}", file=sys.stderr, flush=True)
        code = 1
    tests = count if count is not None else "unknown" if unit else "N/A"
    print(f"[{label}] exit={code} elapsed={perf_counter() - start:.3f}s tests={tests}", flush=True)
    return (1 if code < 0 else code), count


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--strict", action="store_true", help="require the minimum count in each unit suite")
    parser.add_argument("--skip-frontend", action="store_true", help="run only the Python suites")
    parser.add_argument("--local", action="store_true", help="reuse installed frontend dependencies for local checks")
    args = parser.parse_args()

    # Discover function-style tests too, without re-running unittest.TestCase.
    suites = [(label, cwd, ["unittest", "discover", *args]) for label, cwd, args in SUITES]
    suites.append(("pytest", ROOT / "backend", ["pytest", "-q", "--color=no", "-p", "no:unittest",
                                               "-p", "no:cacheprovider", "tests"]))
    for label, cwd, discovery in suites:
        with TemporaryDirectory(prefix=f"kb-ci-{label}-") as data_dir:
            code, count = run_step(
                label, [sys.executable, "-B", "-u", "-m", *discovery],
                cwd, env=unit_environment(data_dir), unit=True,
            )
        if code:
            return code
        if count is None:
            print(f"[{label}] missing unittest test count", file=sys.stderr)
            return 1
        if args.strict and count < MINIMUMS[label]:
            print(f"[{label}] count gate failed: {count} < {MINIMUMS[label]}", file=sys.stderr)
            return 1

    if args.skip_frontend:
        print("[frontend] skipped by --skip-frontend", flush=True)
        return 0

    npm = shutil.which("npm") or "npm"
    steps = [("frontend:test", ["test"]), ("frontend:build", ["run", "build"])]
    if not args.local or not (ROOT / "frontend/node_modules").is_dir():
        steps.insert(0, ("frontend:install", ["ci"]))
    for label, options in steps:
        code, _ = run_step(label, [npm, *options], ROOT / "frontend")
        if code:
            return code
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
