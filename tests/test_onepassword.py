import runpy
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import sys
import tempfile
import unittest


SOURCE = Path(__file__).resolve().parents[1] / "items/skill/secrets/scripts"
REFERENCE = "op://fictional-vault/fictional-item/fictional-field"


class OnePasswordTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        scripts = self.root / "scripts"
        shutil.copytree(SOURCE, scripts)
        config = self.root / "config"
        config.mkdir()
        (config / "python").write_text(sys.executable + "\n")
        self.config = config / "paths.json"
        self.runner = scripts / "secret-run"
        self.op = self.root / "fixture op"
        self.calls = self.root / "calls"
        self.env = {"PATH": os.defpath, "FIXTURE_CALLS": str(self.calls)}
        self.op.write_text(f"#!{sys.executable}\n" + """
import os, subprocess, sys
from pathlib import Path
assert sys.argv[1:3] == ["run", "--"]
with Path(os.environ["FIXTURE_CALLS"]).open("a") as f:
    f.write("run\\n")
refs = [k for k, v in os.environ.items() if "op://" in v.lower()]
assert refs in (["DEMO_KEY"], ["OTHER_KEY"])
selected = refs[0]
if os.environ.get("FIXTURE_FAIL"):
    print("fixture-private-metadata", file=sys.stderr)
    sys.exit(1)
assert os.environ[selected] == """ + repr(REFERENCE) + """
os.environ[selected] = os.environ.get("FIXTURE_RESULT", "fictional first\\nsecond")
print("fixture-private-startup", file=sys.stderr, flush=True)
status = subprocess.call(sys.argv[3:])
print("fixture-private-shutdown", file=sys.stderr, flush=True)
sys.exit(status)
""")
        self.op.chmod(0o700)
        self.paths = {"provider": "1password", "executable": str(self.op),
                      "entries": {"demo": {"env": "DEMO_KEY", "reference": REFERENCE},
                                  "other": {"env": "OTHER_KEY", "reference": REFERENCE}}}
        self.save()

    def save(self):
        self.config.write_text(json.dumps(self.paths))

    def invoke(self, *args, **extra_env):
        return subprocess.run([self.runner, *args], env={**self.env, **extra_env},
                              capture_output=True)

    def test_local_operations_and_collisions_never_call_op(self):
        for args, code, out in [(("--list",), 0, b"demo\nother\n"),
                                (("--check",), 0, b"ok\n"),
                                (("--check", "--stdin"), 2, b""),
                                (("--check", "unknown"), 2, b""),
                                (("--file", "demo"), 3, b""),
                                (("demo", "--", "false"), 2, b"")]:
            with self.subTest(args=args):
                result = self.invoke(*args, DEMO_KEY="")
                self.assertEqual((result.returncode, result.stdout), (code, out))
                self.assertNotIn(REFERENCE.encode(), result.stderr)
        self.op.unlink()
        self.assertEqual(self.invoke("--check").returncode, 1)
        self.assertEqual(self.invoke("--list").returncode, 0)
        self.assertFalse(self.calls.exists())

    def test_check_only_selected_entry_hides_provider_output(self):
        ok = self.invoke("--check", "demo", DEMO_KEY="old")
        self.assertEqual((ok.returncode, ok.stdout, ok.stderr), (0, b"ok\n", b""))
        for env in [{"FIXTURE_FAIL": "1"}, {"FIXTURE_RESULT": ""}]:
            result = self.invoke("--check", "demo", **env)
            self.assertEqual((result.returncode, result.stdout), (1, b""))
            self.assertNotIn(b"fixture-private", result.stderr)
            self.assertNotIn(REFERENCE.encode(), result.stderr)
        self.assertEqual(self.calls.read_text().splitlines(), ["run"] * 3)

    def test_command_receives_one_variable_and_exact_arguments(self):
        args = ["two words", "", "--", "$(false)", "'back\\slash'"]
        child = ("import os, sys; "
                 "assert os.environ['DEMO_KEY'] == 'fictional first\\nsecond'; "
                 "assert os.environ['KEEP'] == 'yes'; "
                 "assert not any(k.startswith('OP_') for k in os.environ); "
                 "assert 'OTHER_KEY' not in os.environ and 'UNMANAGED_REF' not in os.environ; "
                 f"assert sys.argv[1:] == {args!r}; "
                 "print('ordinary output'); sys.exit(23)")
        result = self.invoke("demo", "--", sys.executable, "-I", "-c", child, *args,
                             KEEP="yes", OTHER_KEY="old", UNMANAGED_REF=REFERENCE,
                             OP_SERVICE_ACCOUNT_TOKEN="fictional-auth", OP_DEBUG="true")
        self.assertEqual((result.returncode, result.stdout, result.stderr),
                         (23, b"ordinary output\n", b""))
        self.assertEqual(self.invoke("demo", "--", str(self.root / "missing")).returncode, 127)
        self.assertEqual(self.invoke("demo", "--", str(self.config)).returncode, 126)

    def test_stderr_streams_before_exit_and_provider_diagnostics_stay_private(self):
        failure = self.invoke("demo", "--", "/bin/true", FIXTURE_FAIL="1")
        self.assertNotEqual(failure.returncode, 0)
        self.assertNotIn(b"fixture-private", failure.stdout + failure.stderr)
        child = "import os; os.write(2, b'prompt\\0!'); assert os.read(0, 1) == b'x'"
        with subprocess.Popen([self.runner, "demo", "--", sys.executable, "-I", "-c", child],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=self.env) as process:
            try:
                self.assertTrue(select.select([process.stderr], [], [], 5)[0])
                self.assertEqual(process.stderr.read1(65536), b"prompt\0!")
                out, err = process.communicate(b"x", timeout=5)
                self.assertEqual((process.returncode, out, err), (0, b"", b""))
            finally:
                process.kill()

    def test_trusted_embedded_config_needs_no_generated_files(self):
        script = SOURCE / "secret_run.py"
        api = runpy.run_path(str(script))
        with self.assertRaises(api["Failure"]):
            api["run"](["--list"], paths={"provider": "delegate", "executable": "relative"})
        paths = {"provider": "delegate", "executable": sys.executable, "arguments": [
            "-I", "-c", "import sys; sys.exit(31 if sys.argv[1:] == ['--check', 'demo'] else 1)"]}
        code = ("import json, runpy, sys; "
                "runpy.run_path(sys.argv[1])['run'](['--check', 'demo'], paths=json.loads(sys.argv[2]))")
        result = subprocess.run([sys.executable, "-I", "-c", code, str(script), json.dumps(paths)],
                                capture_output=True, env=self.env)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (31, b"", b""))

    def test_nested_command_only_receives_innermost_selection(self):
        child = ("import os; assert 'DEMO_KEY' not in os.environ; "
                 "assert os.environ['OTHER_KEY'] == 'fictional first\\nsecond'")
        result = self.invoke("demo", "--", str(self.runner), "other", "--",
                             sys.executable, "-I", "-c", child)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b"", b""))
        self.assertEqual(self.calls.read_text().splitlines(), ["run", "run"])

    def test_waystone_installs_and_switches_the_configured_provider(self):
        repo = self.root / "repo"
        shutil.copytree(SOURCE.parent, repo / "items/skill/secrets")
        cli = repo / "script/waystone.py"
        cli.parent.mkdir()
        shutil.copy2(SOURCE.parents[3] / "script/waystone.py", cli)
        target = {"name": "fixture", "root": str(self.root / "live"), "state": str(self.root / "state"),
                  "destinations": {"skill": [{"harness": "codex", "path": str(self.root / "skills")}],
                                   "bin": str(self.root / "bin")},
                  "items": {"skill:secrets": {"python": sys.executable, "paths": self.paths}}}
        config = repo / "target.json"
        config.write_text(json.dumps(target))

        def waystone(action, expected=0):
            result = subprocess.run([sys.executable, "-B", cli, action, "--target", config],
                                    env=self.env, capture_output=True)
            self.assertEqual(result.returncode, expected, result.stderr)
            return json.loads(result.stdout)

        for action in ("plan", "build", "check", "apply", "verify"):
            waystone(action)
        installed = self.root / "bin/secret-run"
        leaf = self.root / "skills/secrets/scripts/secret-run"
        self.assertEqual(installed.resolve(), leaf.resolve())
        self.assertEqual((leaf.parent.parent / "config/paths.json").stat().st_mode & 0o777, 0o600)
        self.runner = installed
        self.assertEqual(self.invoke("--list").stdout, b"demo\nother\n")
        self.assertEqual(self.invoke("--check", "demo").returncode, 0)
        target["items"]["skill:secrets"]["paths"] = {
            "provider": "delegate", "executable": str(self.root / "missing")}
        config.write_text(json.dumps(target))
        self.assertFalse(waystone("check", 1)["ok"])
        target["items"]["skill:secrets"]["paths"] = {
            "provider": "delegate", "executable": sys.executable,
            "arguments": ["-I", "-c", "import sys; assert sys.argv[1:] == ['--list']; print('demo')"]}
        config.write_text(json.dumps(target))
        for action in ("plan", "build", "check", "apply", "verify"):
            waystone(action)
        self.assertEqual(self.invoke("--list").stdout, b"demo\n")
        self.assertEqual(self.calls.read_text().splitlines(), ["run"])

    def test_invalid_config_fails_closed(self):
        for field, value in [("env", "DEMO_KEY"), ("env", "OP_ACCOUNT"), ("env", "bad=name"),
                             ("reference", "unresolved"), ("reference", REFERENCE + "/$VARIABLE")]:
            with self.subTest(field=field, value=value):
                self.paths["entries"]["other"] = {"env": "OTHER_KEY", "reference": REFERENCE, field: value}
                self.save()
                failed = self.invoke("--list")
                self.assertEqual((failed.returncode, failed.stdout), (1, b""))
                self.assertNotIn(REFERENCE.encode(), failed.stderr)
        for provider in ["unknown", "delegate", "1password"]:
            self.paths.update(provider=provider, executable="relative-program")
            self.save()
            self.assertEqual(self.invoke("--list").returncode, 1)
        self.assertFalse(self.calls.exists())

    def test_delegate_preserves_argv_and_exit_code(self):
        delegate = self.root / "fixture delegate.py"
        delegate.write_text("import json, os, sys\n"
                            "print(json.dumps(sys.argv[1:]))\n"
                            "sys.exit(37)\n")
        self.paths = {"provider": "delegate", "executable": sys.executable,
                      "arguments": ["-I", str(delegate), "fixed argument"]}
        self.save()
        for args in [["--list"], ["--check"], ["--check", "demo"],
                     ["demo", "--", "/example/bin/application", "", "two words", '"', "$HOME", "--"]]:
            result = self.invoke(*args)
            self.assertEqual(result.returncode, 37)
            self.assertEqual(json.loads(result.stdout), ["fixed argument", *args])
        self.assertEqual(self.invoke("--check", "--stdin").returncode, 2)
        self.assertEqual(self.invoke("--file", "demo").returncode, 3)
        self.paths["arguments"] = "not an array"
        self.save()
        self.assertEqual(self.invoke("--list").returncode, 1)
        self.assertFalse(self.calls.exists())


if __name__ == "__main__":
    unittest.main()
