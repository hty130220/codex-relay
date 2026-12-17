from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from codex_relay.cli import _configure_stdio, _print_final, main
from codex_relay.prompts import build_review_prompt
from codex_relay import runner
from codex_relay.runner import (
    MAX_PROMPT_CHARS,
    WINDOWS_MAX_TIMEOUT,
    PromptTooLongError,
    build_exec_command,
    new_run_dir,
    resolve_executable,
    run_codex,
    slugify,
    validate_timeout,
)


def run_main(args: list[str]) -> tuple[int, str, str]:
    """Run main in-process and capture stdout/stderr, including argparse exits."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = main(args)
        except SystemExit as exc:
            code = int(exc.code) if isinstance(exc.code, int) else 1
    return code, out.getvalue(), err.getvalue()


class PromptTests(unittest.TestCase):
    def test_review_prompt_has_guardrails_and_focus(self) -> None:
        prompt = build_review_prompt(Path("/tmp/demo"), focus="竞态条件", max_findings=7)
        self.assertIn("不要创建、修改或删除任何文件", prompt)
        self.assertIn("竞态条件", prompt)
        self.assertIn("最多 7 条", prompt)
        self.assertIn("文件:行号", prompt)
        self.assertIn("UTF-8", prompt)

    def test_review_prompt_rejects_bad_limit(self) -> None:
        with self.assertRaises(ValueError):
            build_review_prompt(Path("."), max_findings=0)


class RunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.project = self.root / "project"
        self.project.mkdir()
        self.output = self.root / "runs"
        self.codex = self.root / ("codex.exe" if os.name == "nt" else "codex")
        self.codex.write_text("placeholder", encoding="utf-8")
        if os.name != "nt":
            self.codex.chmod(self.codex.stat().st_mode | stat.S_IXUSR)

    def test_slugify_and_unique_run_dirs(self) -> None:
        self.assertEqual(slugify("Review My-Site!"), "review-my-site")
        self.assertEqual(slugify("纯中文"), "run")
        first = new_run_dir(self.root / "runs", "same")
        second = new_run_dir(self.root / "runs", "same")
        self.assertNotEqual(first, second)
        self.assertTrue(first.is_dir() and second.is_dir())

    def test_resolve_explicit_and_missing_executable(self) -> None:
        self.assertEqual(Path(resolve_executable(str(self.codex))), self.codex.resolve())
        with self.assertRaises(FileNotFoundError):
            resolve_executable(str(self.root / "does-not-exist"))

    @unittest.skipIf(os.name == "nt", "POSIX execute-permission check")
    def test_resolve_rejects_non_executable_file_on_posix(self) -> None:
        self.codex.chmod(0o644)
        with self.assertRaises(FileNotFoundError):
            resolve_executable(str(self.codex))

    def test_bare_name_uses_only_absolute_path_entries(self) -> None:
        untrusted = self.root / "untrusted"
        untrusted.mkdir()
        hijack = untrusted / ("codex.exe" if os.name == "nt" else "codex")
        hijack.write_text("placeholder", encoding="utf-8")
        trusted_bin = self.root / "trusted-bin"
        trusted_bin.mkdir()
        real = trusted_bin / hijack.name
        real.write_text("placeholder", encoding="utf-8")
        if os.name != "nt":
            real.chmod(0o755)
        previous = os.getcwd()
        os.chdir(untrusted)
        try:
            with mock.patch.dict(os.environ, {"PATH": str(trusted_bin)}, clear=False):
                os.environ.pop("CODEX_RELAY_CODEX", None)
                self.assertEqual(Path(resolve_executable()), real.resolve())
            with mock.patch.dict(os.environ, {"PATH": str(self.root / "empty")}, clear=False):
                os.environ.pop("CODEX_RELAY_CODEX", None)
                with self.assertRaises(FileNotFoundError):
                    resolve_executable()
        finally:
            os.chdir(previous)

    def test_command_keeps_prompt_as_single_final_argument(self) -> None:
        prompt = "第一行\n第二行 \"引号\" & $变量 --help"
        final = self.root / "final.md"
        command = build_exec_command(
            executable=str(self.codex),
            workdir=self.project,
            prompt=prompt,
            output_file=final,
            sandbox="read-only",
            model="some-model",
            ephemeral=True,
        )
        self.assertEqual(command[-2:], ["--", prompt])
        self.assertEqual(command.count(prompt), 1)
        self.assertEqual(command[command.index("--cd") + 1], str(self.project.resolve()))
        self.assertEqual(command[command.index("--sandbox") + 1], "read-only")
        self.assertEqual(command[command.index("--model") + 1], "some-model")
        self.assertEqual(command[command.index("--output-last-message") + 1], str(final.resolve()))
        self.assertIn("--skip-git-repo-check", command)
        self.assertIn("--ephemeral", command)

    def test_command_rejects_bad_inputs(self) -> None:
        base = dict(
            executable="codex",
            workdir=self.project,
            output_file=self.root / "final.md",
        )
        with self.assertRaises(ValueError):
            build_exec_command(prompt="hi", sandbox="danger-full-access", **base)
        with self.assertRaises(PromptTooLongError):
            build_exec_command(prompt="x" * (MAX_PROMPT_CHARS + 1), **base)
        with self.assertRaises(ValueError):
            build_exec_command(prompt="bad\x00prompt", **base)
        with self.assertRaises(ValueError):
            build_exec_command(prompt="-", **base)

    @unittest.skipUnless(os.name == "nt", "Windows native-executable policy")
    def test_windows_rejects_batch_shims(self) -> None:
        shim = self.root / "codex.cmd"
        shim.write_text("@echo off\r\n", encoding="utf-8")
        with self.assertRaises(FileNotFoundError):
            resolve_executable(str(shim))
        only_shim = self.root / "only-shim"
        only_shim.mkdir()
        (only_shim / "codex.cmd").write_text("@echo off\r\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"PATH": str(only_shim)}, clear=False):
            os.environ.pop("CODEX_RELAY_CODEX", None)
            with self.assertRaises(FileNotFoundError):
                resolve_executable("codex")

    @unittest.skipUnless(os.name == "nt", "Windows native-executable policy")
    def test_windows_rejects_exe_link_to_batch_target(self) -> None:
        target = self.root / "real-target.cmd"
        target.write_text("@echo off\r\n", encoding="utf-8")
        link = self.root / "innocent.exe"
        try:
            os.symlink(target, link)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"file symlinks unavailable: {exc}")
        with self.assertRaises(FileNotFoundError):
            resolve_executable(str(link))

    def test_output_directory_link_is_rejected(self) -> None:
        real = self.root / "real-runs"
        real.mkdir()
        link = self.root / "linked-runs"
        try:
            os.symlink(real, link, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"directory symlinks unavailable: {exc}")
        with self.assertRaises(ValueError):
            new_run_dir(link, "link-test")
        self.assertEqual(list(real.iterdir()), [])

    def test_workspace_write_requires_records_outside_workdir(self) -> None:
        inside = self.project / "runs"
        with mock.patch("codex_relay.runner.subprocess.Popen") as launch:
            with self.assertRaises(ValueError):
                run_codex(
                    prompt="hi",
                    workdir=self.project,
                    executable=str(self.codex),
                    output_dir=inside,
                    sandbox="workspace-write",
                )
        launch.assert_not_called()
        self.assertFalse(inside.exists())

    @unittest.skipUnless(os.name == "nt", "Windows timeout bound")
    def test_windows_timeout_bound(self) -> None:
        validate_timeout(WINDOWS_MAX_TIMEOUT)
        with self.assertRaises(ValueError):
            validate_timeout(WINDOWS_MAX_TIMEOUT + 1)
        with self.assertRaises(ValueError):
            validate_timeout(1e308)

    @unittest.skipUnless(os.name == "nt", "Windows taskkill resolution")
    def test_windows_termination_uses_system_binary(self) -> None:
        fake_process = mock.Mock(pid=4242)
        fake_process.poll.return_value = 0
        with mock.patch("codex_relay.runner.subprocess.run") as launch:
            runner._terminate_process_tree(fake_process)
        command = launch.call_args.args[0]
        expected = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"
        self.assertEqual(Path(command[0]), expected)
        self.assertTrue(Path(command[0]).is_absolute())
        self.assertEqual(command[1:], ["/PID", "4242", "/T", "/F"])

    def test_final_message_preserves_indentation_and_rejects_bad_utf8(self) -> None:
        good = self.root / "good.md"
        good.write_bytes("    indented\n    line\n\n".encode("utf-8"))
        self.assertEqual(runner._read_final_message(good), "    indented\n    line")
        bad = self.root / "bad.md"
        bad.write_bytes(b"\xff\xfe")
        with self.assertRaises(UnicodeError):
            runner._read_final_message(bad)

    def test_final_message_rejects_symlink(self) -> None:
        real = self.root / "real.md"
        real.write_text("secret", encoding="utf-8")
        link = self.root / "link.md"
        try:
            os.symlink(real, link)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"file symlinks unavailable: {exc}")
        with self.assertRaises((OSError, ValueError)):
            runner._read_final_message(link)

    @unittest.skipIf(os.name == "nt", "POSIX FIFO test")
    def test_final_message_rejects_fifo_without_blocking(self) -> None:
        fifo = self.root / "pipe.md"
        os.mkfifo(fifo)
        started = time.monotonic()
        with self.assertRaises(OSError):
            runner._read_final_message(fifo)
        self.assertLess(time.monotonic() - started, 1.0)

    @unittest.skipUnless(os.name == "nt", "Windows command-line length accounting")
    def test_windows_commandline_limit_counts_utf16_escaping(self) -> None:
        with self.assertRaises(PromptTooLongError):
            build_exec_command(
                executable="codex",
                workdir=self.project,
                prompt='\\"' * (MAX_PROMPT_CHARS // 2 - 100),
                output_file=self.root / "final.md",
            )

    def _fake_popen(self, final_text: str | None = "审核结果\nOK\n", returncode: int = 0, timeout_once: bool = False):
        state: dict = {"calls": [], "waits": 0, "process": None}

        class FakeProcess:
            pid = 4242

            def __init__(self) -> None:
                self.returncode = returncode

            def wait(self, timeout=None):
                state["waits"] += 1
                if timeout_once and state["waits"] == 1:
                    raise subprocess.TimeoutExpired(["codex"], timeout)
                if timeout_once:
                    self.returncode = -9
                return self.returncode

            def poll(self):
                if timeout_once and state["waits"] == 1:
                    return None
                return self.returncode

            def kill(self):
                self.returncode = -9

        def fake(command, **kwargs):
            state["calls"].append({"command": command, **kwargs})
            output_file = Path(command[command.index("--output-last-message") + 1])
            if final_text is not None:
                output_file.write_text(final_text, encoding="utf-8")
            kwargs["stdout"].write(b"exec log\n")
            kwargs["stderr"].write(b"progress log\n")
            state["process"] = FakeProcess()
            return state["process"]

        return fake, state

    def test_run_codex_separates_logs_and_final_answer(self) -> None:
        fake, state = self._fake_popen()
        prompt = "请只读审查"
        with mock.patch("codex_relay.runner.subprocess.Popen", side_effect=fake):
            result = run_codex(
                prompt=prompt,
                workdir=self.project,
                executable=str(self.codex),
                output_dir=self.output,
                label="review-demo",
            )
        self.assertEqual(result.returncode, 0)
        self.assertFalse(result.timed_out)
        self.assertEqual(result.final_message, "审核结果\nOK")
        self.assertEqual(result.stdout_log.read_text(encoding="utf-8"), "exec log\n")
        self.assertEqual(result.stderr_log.read_text(encoding="utf-8"), "progress log\n")
        self.assertEqual(result.prompt_path.read_text(encoding="utf-8"), prompt)
        self.assertTrue((result.run_dir / "final.md").is_file())
        meta_text = result.meta_path.read_text(encoding="utf-8")
        meta = json.loads(meta_text)
        self.assertEqual(meta["exit_code"], 0)
        self.assertEqual(meta["sandbox"], "read-only")
        self.assertIsNone(meta["model"])
        self.assertIsNone(meta["final_read_error"])
        self.assertEqual(meta["wrapper_exit_code"], 0)
        self.assertNotIn(prompt, meta_text)
        self.assertEqual(len(state["calls"]), 1)
        self.assertEqual(state["calls"][0]["cwd"], str(self.project.resolve()))
        self.assertEqual(state["calls"][0]["command"][-2:], ["--", prompt])
        self.assertEqual(state["calls"][0]["stdin"], subprocess.DEVNULL)

    def test_run_codex_reports_timeout_and_terminates(self) -> None:
        fake, state = self._fake_popen(final_text="", returncode=0, timeout_once=True)
        with mock.patch("codex_relay.runner.subprocess.Popen", side_effect=fake), mock.patch(
            "codex_relay.runner._terminate_process_tree"
        ) as terminate:
            result = run_codex(
                prompt="慢慢想",
                workdir=self.project,
                executable=str(self.codex),
                output_dir=self.output,
                timeout=1.0,
            )
        terminate.assert_called_once_with(state["process"])
        self.assertTrue(result.timed_out)
        self.assertEqual(result.returncode, 124)
        self.assertEqual(state["waits"], 2)
        meta = json.loads(result.meta_path.read_text(encoding="utf-8"))
        self.assertTrue(meta["timed_out"])
        self.assertEqual(meta["exit_code"], 124)

    def test_run_codex_preserves_nonzero_exit(self) -> None:
        fake, _ = self._fake_popen(final_text="PARTIAL ANSWER", returncode=7)
        with mock.patch("codex_relay.runner.subprocess.Popen", side_effect=fake):
            result = run_codex(
                prompt="fail",
                workdir=self.project,
                executable=str(self.codex),
                output_dir=self.output,
            )
        self.assertEqual(result.returncode, 7)
        self.assertEqual(result.final_message, "")
        self.assertEqual((result.run_dir / "final.md").read_text(encoding="utf-8"), "PARTIAL ANSWER")
        meta = json.loads(result.meta_path.read_text(encoding="utf-8"))
        self.assertIsNone(meta["final_read_error"])

    def test_run_codex_limits_final_answer_size(self) -> None:
        fake, _ = self._fake_popen(final_text="x" * 17)
        with mock.patch("codex_relay.runner.subprocess.Popen", side_effect=fake), mock.patch(
            "codex_relay.runner.MAX_FINAL_BYTES", 16
        ):
            result = run_codex(
                prompt="hi",
                workdir=self.project,
                executable=str(self.codex),
                output_dir=self.output,
            )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.final_message, "")
        meta = json.loads(result.meta_path.read_text(encoding="utf-8"))
        self.assertIn("exceeds", meta["final_read_error"])
        self.assertEqual(meta["wrapper_exit_code"], 1)

    def test_run_codex_records_launch_failure(self) -> None:
        with mock.patch("codex_relay.runner.subprocess.Popen", side_effect=OSError("boom")):
            result = run_codex(
                prompt="hi",
                workdir=self.project,
                executable=str(self.codex),
                output_dir=self.output,
            )
        self.assertEqual(result.returncode, 127)
        meta = json.loads(result.meta_path.read_text(encoding="utf-8"))
        self.assertIn("boom", meta["launch_error"])
        self.assertIn("failed to launch Codex CLI", result.stderr_log.read_text(encoding="utf-8"))

    def test_invalid_inputs_fail_before_creating_run_directory(self) -> None:
        out = self.root / "never-created"
        cases = [
            ("long", {"prompt": "x" * (MAX_PROMPT_CHARS + 1)}),
            ("nul", {"prompt": "bad\x00prompt"}),
            ("nan", {"prompt": "hi", "timeout": float("nan")}),
            ("inf", {"prompt": "hi", "timeout": float("inf")}),
            ("zero", {"prompt": "hi", "timeout": 0}),
            ("dash", {"prompt": "-"}),
            ("sandbox", {"prompt": "hi", "sandbox": "danger-full-access"}),
        ]
        if os.name == "nt":
            cases.append(("windows-max-timeout", {"prompt": "hi", "timeout": WINDOWS_MAX_TIMEOUT + 1}))
        for name, overrides in cases:
            with self.subTest(name=name):
                kwargs = dict(
                    prompt="hi",
                    workdir=self.project,
                    executable=str(self.codex),
                    output_dir=out,
                )
                kwargs.update(overrides)
                with self.assertRaises(ValueError):
                    run_codex(**kwargs)
                self.assertFalse(out.exists())

    def test_missing_workdir_fails_before_running(self) -> None:
        with self.assertRaises(FileNotFoundError):
            run_codex(
                prompt="hi",
                workdir=self.root / "missing",
                executable=str(self.codex),
                output_dir=self.output,
            )


class CliTests(unittest.TestCase):
    def test_dry_run_review_builds_command_without_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "not-created"
            code, stdout, stderr = run_main(
                [
                    "review",
                    temp,
                    "--focus",
                    "回归测试",
                    "--dry-run",
                    "--model",
                    "demo-model",
                    "--output-dir",
                    str(output),
                ]
            )
            self.assertEqual(code, 0, stderr)
            self.assertFalse(output.exists())
            self.assertEqual(stdout.count("<PROMPT>"), 1)
            self.assertIn("--model", stdout)
            self.assertIn("demo-model", stdout)
            self.assertIn("prompt:", stdout)

    def test_dry_run_ask_hides_prompt_text_and_counts_characters(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            code, stdout, stderr = run_main(["ask", "hello world", "--dry-run", "--directory", temp])
            self.assertEqual(code, 0, stderr)
            self.assertEqual(stdout.count("<PROMPT>"), 1)
            self.assertNotIn("hello world", stdout)
            self.assertIn("prompt: 11 characters", stdout)

    def test_dry_run_reports_too_long_prompt_without_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            code, stdout, stderr = run_main(["ask", "x" * (MAX_PROMPT_CHARS + 1), "--dry-run", "--directory", temp])
            self.assertEqual(code, 2)
            self.assertEqual(stdout, "")
            self.assertIn("codex-relay: error:", stderr)
            self.assertNotIn("Traceback", stderr)

    def test_prompt_file_is_read_with_a_limit(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            prompt_file = Path(temp) / "huge.txt"
            prompt_file.write_text("x" * (MAX_PROMPT_CHARS + 50), encoding="utf-8")
            code, stdout, stderr = run_main(
                ["ask", "--prompt-file", str(prompt_file), "--dry-run", "--directory", temp]
            )
            self.assertEqual(code, 2)
            self.assertEqual(stdout, "")
            self.assertIn("limit", stderr)

    def test_ask_requires_exactly_one_prompt_source(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            for args in (
                ["ask", "--directory", temp],
                ["ask", "one", "--prompt-file", "two", "--directory", temp],
            ):
                code, _, _ = run_main(args)
                self.assertEqual(code, 2)

    def test_timeout_rejects_non_finite_values(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            values = ["nan", "inf", "-inf", "0"]
            if os.name == "nt":
                values.append("1e308")
            for value in values:
                with self.subTest(value=value):
                    code, _, _ = run_main(["ask", "hi", "--dry-run", "--directory", temp, "--timeout", value])
                    self.assertEqual(code, 2)

    def test_stdio_is_reconfigured_to_utf8(self) -> None:
        class FakeStream:
            def __init__(self) -> None:
                self.calls = []

            def reconfigure(self, **kwargs) -> None:
                self.calls.append(kwargs)

        out, err, inp = FakeStream(), FakeStream(), FakeStream()
        with mock.patch("codex_relay.cli.sys.stdout", out), mock.patch(
            "codex_relay.cli.sys.stderr", err
        ), mock.patch("codex_relay.cli.sys.stdin", inp):
            _configure_stdio()
        expected = {"encoding": "utf-8", "errors": "replace"}
        self.assertEqual(out.calls, [expected])
        self.assertEqual(err.calls, [expected])
        self.assertEqual(inp.calls, [{"encoding": "utf-8", "errors": "strict"}])

    def test_terminal_output_strips_control_characters(self) -> None:
        class TtyBuffer(io.StringIO):
            def isatty(self) -> bool:
                return True

        out = TtyBuffer()
        with mock.patch("codex_relay.cli.sys.stdout", out):
            _print_final("第一行\x1b[2J\n第二行\x07")
        self.assertEqual(out.getvalue(), "第一行[2J\n第二行\n")

    def test_cli_reports_final_read_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            codex = Path(temp) / ("codex.exe" if os.name == "nt" else "codex")
            codex.write_text("placeholder", encoding="utf-8")
            if os.name != "nt":
                codex.chmod(codex.stat().st_mode | stat.S_IXUSR)
            fake_process = mock.Mock(pid=4242)
            fake_process.wait.return_value = 0

            def fake_popen(command, **kwargs):
                output_file = Path(command[command.index("--output-last-message") + 1])
                output_file.write_text("oversized final answer", encoding="utf-8")
                return fake_process

            with mock.patch("codex_relay.runner.subprocess.Popen", side_effect=fake_popen), mock.patch(
                "codex_relay.runner.MAX_FINAL_BYTES", 8
            ):
                code, stdout, stderr = run_main(
                    [
                        "ask",
                        "hi",
                        "--directory",
                        temp,
                        "--codex",
                        str(codex),
                        "--output-dir",
                        str(Path(temp) / "runs"),
                    ]
                )
            self.assertEqual(code, 1)
            self.assertEqual(stdout, "")
            self.assertIn("could not read", stderr)
            self.assertIn("exceeds", stderr)

    def test_failed_run_keeps_partial_answer_out_of_stdout(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            codex = Path(temp) / ("codex.exe" if os.name == "nt" else "codex")
            codex.write_text("placeholder", encoding="utf-8")
            if os.name != "nt":
                codex.chmod(codex.stat().st_mode | stat.S_IXUSR)
            output = Path(temp) / "runs"
            fake_process = mock.Mock(pid=4242)
            fake_process.wait.return_value = 7

            def fake_popen(command, **kwargs):
                output_file = Path(command[command.index("--output-last-message") + 1])
                output_file.write_text("PARTIAL ANSWER", encoding="utf-8")
                return fake_process

            with mock.patch("codex_relay.runner.subprocess.Popen", side_effect=fake_popen):
                code, stdout, stderr = run_main(
                    [
                        "ask",
                        "hi",
                        "--directory",
                        temp,
                        "--codex",
                        str(codex),
                        "--output-dir",
                        str(output),
                    ]
                )
            self.assertEqual(code, 7)
            self.assertEqual(stdout, "")
            self.assertIn("exited with code 7", stderr)
            self.assertTrue(list(output.glob("*/final.md")), "partial answer should remain on disk")

    def test_module_version_is_exposed(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-m", "codex_relay", "--version"],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("codex-relay 0.1.0", proc.stdout)


if __name__ == "__main__":
    unittest.main()
