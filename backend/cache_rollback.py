"""Start a rollback target with an explicit disabled-cache child environment.

No DB imports/migration and no parent environment mutation. The stdlib probe
implements the old reader's flag-only semantics, not a real old binary rollout.
An arbitrary target can still deliberately overwrite its own environment;
supported deployment is direct Python/uvicorn, not a shell launcher resetting it.
"""

import argparse
import json
import os
import subprocess
import sys

FLAG = "KB_CACHE_ENABLED"
PROBE_CODE = """import json,os
flag=os.getenv('KB_CACHE_ENABLED','true').strip().lower()
print(json.dumps({'cache_enabled':flag in {'true','1'},'valid':flag in {'true','false','1','0'}}))
"""


class RollbackError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def child_environment(parent=None):
    # Windows native environ normalizes key case; Linux may retain many aliases.
    # Filtering a COPIED mapping removes ALL aliases on either platform. Never
    # unset/set the actual parent, never rely on inherited same-name precedence.
    source = os.environ if parent is None else parent
    try:
        environment = {key: value for key, value in source.items() if key.upper() != FLAG}
        environment[FLAG] = "false"
        verify_environment(environment)
        return environment
    except (AttributeError, TypeError, ValueError):
        raise RollbackError("cache_injection_failed") from None


def verify_environment(environment):
    try:
        aliases = [key for key in environment if key.upper() == FLAG]
        valid = aliases == [FLAG] and environment[FLAG] == "false"
        valid = valid and all(isinstance(key, str) and isinstance(value, str) for key, value in environment.items())
    except (AttributeError, TypeError, KeyError):
        valid = False
    if not valid:
        raise RollbackError("cache_injection_failed")


def check_child(environment):
    """Independent child, same explicit env. A failure NEVER starts target service."""
    try:
        result = subprocess.run([sys.executable, "-c", PROBE_CODE], env=environment, shell=False,
                                capture_output=True, text=True, timeout=10)
        report = json.loads(result.stdout)
        if (result.returncode != 0 or report != {"cache_enabled": False, "valid": True}
                or not isinstance(report.get("cache_enabled"), bool) or not isinstance(report.get("valid"), bool)):
            raise RollbackError("cache_check_failed")
    except (OSError, subprocess.SubprocessError, TypeError, ValueError, AttributeError):
        raise RollbackError("cache_check_failed") from None


def run_target(target_argv):
    if (not isinstance(target_argv, (list, tuple)) or not target_argv or not target_argv[0]
            or any(not isinstance(part, str) for part in target_argv)):
        raise RollbackError("invalid_target")
    environment = child_environment()
    verify_environment(environment)
    check_child(environment)
    verify_environment(environment)  # Reject mutation even between probe and launch.
    try:
        # No string building/splitting. Quotes/spaces/metacharacters remain argv.
        process = subprocess.Popen(list(target_argv), env=environment, shell=False)
        return process.wait()
    except (OSError, ValueError, TypeError):
        raise RollbackError("target_start_failed") from None


def parser():
    cli = argparse.ArgumentParser(description="Rollback launcher: force KB_CACHE_ENABLED=false in explicit child env.",
        epilog="--target 必须是最后一个包装参数；其后所有内容原样传给目标。包装脚本自身参数必须放在 --target 之前。"
               "例如 --target python --verbose 将 --verbose 传给 python，不是本包装器。"
               "--help 放在 --target 之前正常显示帮助；放在之后则传给目标。"
               "只声明一次 --target；第二个 --target 会成为第一个 target argv 的普通参数，不重新解析或报重复错误。"
               "直接启动解释器/服务，不使用会重设环境的 shell 启动脚本。")
    cli.add_argument("--target", required=True, nargs=argparse.REMAINDER, metavar="ARGV",
                     help="Required nonempty target argv, e.g. --target python -m uvicorn main:app --app-dir backend")
    return cli


def main(argv=None):
    cli = parser()
    args = cli.parse_args(argv)
    if not args.target or not args.target[0]:
        cli.error("target_required")
    try:
        return run_target(args.target)
    except RollbackError as error:
        print(json.dumps({"ok": False, "error": error.code}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
