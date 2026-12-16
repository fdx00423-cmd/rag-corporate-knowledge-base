import ast
import io
import json
import os
import subprocess
import sys
import unittest
from collections import UserDict
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import cache_rollback as rollback
import semantic_cache


class WindowsMapping(UserDict):
    """Case-normalizing mapping; native Windows subprocess also tested below."""
    def __setitem__(self, key, value):
        super().__setitem__(key.upper(), value)


class CacheRollbackTests(unittest.TestCase):
    def test_filters_case_sensitive_aliases_and_does_not_modify_parent(self):
        parent = {"KB_CACHE_ENABLED": "true", "kb_cache_enabled": "1", "Kb_Cache_Enabled": "true", "OTHER": "retained"}
        before = dict(parent)
        child = rollback.child_environment(parent)
        self.assertEqual(child, {"KB_CACHE_ENABLED": "false", "OTHER": "retained"})
        self.assertEqual(parent, before)

    def test_filters_windows_case_normalized_mapping(self):
        parent = WindowsMapping()
        parent["KB_CACHE_ENABLED"] = "true"
        parent["kb_cache_enabled"] = "1"
        parent["OTHER"] = "retained"
        self.assertEqual(rollback.child_environment(parent), {"KB_CACHE_ENABLED": "false", "OTHER": "retained"})
        self.assertEqual(parent["KB_CACHE_ENABLED"], "1")

    def test_current_settings_read_same_child_env_as_disabled(self):
        child = rollback.child_environment({"KB_CACHE_ENABLED": "true", "KB_CACHE_GATE_ENFORCE": "true"})
        with patch.dict(os.environ, child, clear=True):
            self.assertFalse(semantic_cache.Settings.from_env().enabled)

    def test_real_legacy_semantics_child_only_reads_original_flag(self):
        environment = rollback.child_environment()
        environment["KB_CACHE_GATE_ENFORCE"] = "deliberately_invalid_new_field"
        result = subprocess.run([sys.executable, "-c", rollback.PROBE_CODE], env=environment,
                                shell=False, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout), {"cache_enabled": False, "valid": True})
        calls = [node for node in ast.walk(ast.parse(rollback.PROBE_CODE))
                 if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "getenv"]
        self.assertEqual(len(calls), 1)
        self.assertEqual(ast.literal_eval(calls[0].args[0]), "KB_CACHE_ENABLED")

    def test_actual_wrapper_child_gets_exact_argv_spaces_quotes_and_metacharacters(self):
        # Two real subprocess stages: wrapper probe, then target. No shell or
        # mocked Popen. Quoting is tested through the platform's native API.
        script = "import os,sys,json;print(json.dumps({'enabled':os.getenv('KB_CACHE_ENABLED'),'argv':sys.argv[1:]}))"
        arguments = ["a b", 'say "hello"', "literal'quote", "$(not_a_command)", "&;|>", "--verbose", ""]
        parent = os.environ.copy()
        parent["KB_CACHE_ENABLED"] = "true"
        parent["PYTHONIOENCODING"] = "utf-8"
        result = subprocess.run([sys.executable, str(Path(rollback.__file__)), "--target", sys.executable, "-c", script, *arguments],
                                env=parent, shell=False, capture_output=True, text=True, encoding="utf-8", timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"enabled": "false", "argv": arguments})
        self.assertEqual(parent["KB_CACHE_ENABLED"], "true")

    def test_actual_target_exit_code_propagates(self):
        self.assertEqual(rollback.run_target([sys.executable, "-c", "import sys;sys.exit(7)"]), 7)

    def test_missing_and_empty_target_are_argument_errors_without_start(self):
        for arguments in ([], ["--target"]):
            with self.subTest(arguments=arguments), redirect_stderr(io.StringIO()), patch.object(rollback, "run_target") as start:
                with self.assertRaises(SystemExit) as caught:
                    rollback.main(arguments)
                self.assertEqual(caught.exception.code, 2)
                start.assert_not_called()

    def test_remainder_forwards_verbose_and_second_target_tokens(self):
        self.assertEqual(rollback.parser().parse_args(["--target", "python", "--verbose"]).target, ["python", "--verbose"])
        self.assertEqual(rollback.parser().parse_args(["--target", "python", "--target", "other"]).target, ["python", "--target", "other"])
        self.assertEqual(rollback.parser().parse_args(["--target", "python", "--help"]).target, ["python", "--help"])

    def test_help_precedes_remainder_and_documents_parameter_ownership(self):
        output = io.StringIO()
        with redirect_stdout(output), patch.object(rollback, "run_target") as start:
            with self.assertRaises(SystemExit) as caught:
                rollback.main(["--help"])
            self.assertEqual(caught.exception.code, 0)
            start.assert_not_called()
        for phrase in ("--target", "原样传给目标", "包装脚本自身参数必须放在", "第二个"):
            self.assertIn(phrase, output.getvalue())

    def test_explicit_argv_and_env_and_shell_false_at_launch(self):
        argv = ["python", "-m", "uvicorn", "main:app", "--app-dir", "old project/backend"]
        with patch.object(rollback, "check_child") as check, patch.object(rollback.subprocess, "Popen") as start:
            start.return_value.wait.return_value = 0
            self.assertEqual(rollback.run_target(argv), 0)
        self.assertEqual(start.call_args.args, (argv,))
        self.assertIs(start.call_args.kwargs["shell"], False)
        self.assertEqual(start.call_args.kwargs["env"]["KB_CACHE_ENABLED"], "false")
        self.assertIs(start.call_args.kwargs["env"], check.call_args.args[0])

    def test_injection_failure_never_starts_probe_or_target(self):
        with (patch.object(rollback, "child_environment", return_value={"KB_CACHE_ENABLED": "true"}),
              patch.object(rollback, "check_child") as check, patch.object(rollback.subprocess, "Popen") as start):
            with self.assertRaises(rollback.RollbackError) as caught:
                rollback.run_target(["python"])
            self.assertEqual(caught.exception.code, "cache_injection_failed")
            check.assert_not_called()
            start.assert_not_called()

    def test_check_failures_never_start_target_and_do_not_expose_child_stderr(self):
        for response in (subprocess.CompletedProcess([], 1, '{"cache_enabled":false,"valid":true}', "PRIVATE_ERROR"),
                         subprocess.CompletedProcess([], 0, '{"cache_enabled":true,"valid":true}', ""),
                         subprocess.CompletedProcess([], 0, "not-json", "PRIVATE_ERROR")):
            with self.subTest(stdout=response.stdout), patch.object(rollback.subprocess, "run", return_value=response), patch.object(rollback.subprocess, "Popen") as start:
                error = io.StringIO()
                with redirect_stderr(error):
                    code = rollback.main(["--target", "python"])
                self.assertEqual(code, 1)
                self.assertEqual(json.loads(error.getvalue()), {"ok": False, "error": "cache_check_failed"})
                self.assertNotIn("PRIVATE_ERROR", error.getvalue())
                start.assert_not_called()

    def test_probe_timeout_is_fail_closed(self):
        with patch.object(rollback.subprocess, "run", side_effect=subprocess.TimeoutExpired("probe", 10)), patch.object(rollback.subprocess, "Popen") as start:
            with self.assertRaises(rollback.RollbackError) as caught:
                rollback.run_target(["python"])
            self.assertEqual(caught.exception.code, "cache_check_failed")
            start.assert_not_called()

    def test_environment_mutated_after_probe_still_refuses_target(self):
        def mutate(environment):
            environment["KB_CACHE_ENABLED"] = "true"
        with patch.object(rollback, "check_child", side_effect=mutate), patch.object(rollback.subprocess, "Popen") as start:
            with self.assertRaises(rollback.RollbackError) as caught:
                rollback.run_target(["python"])
            self.assertEqual(caught.exception.code, "cache_injection_failed")
            start.assert_not_called()

    def test_string_target_is_rejected_instead_of_split_or_sent_to_shell(self):
        with patch.object(rollback.subprocess, "Popen") as start:
            with self.assertRaises(rollback.RollbackError) as caught:
                rollback.run_target("python -m uvicorn main:app")
            self.assertEqual(caught.exception.code, "invalid_target")
            start.assert_not_called()


if __name__ == "__main__":
    unittest.main()
