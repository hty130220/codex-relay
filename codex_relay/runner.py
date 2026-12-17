"""Locate Codex CLI, invoke it safely, and keep a separate record of each run."""

from __future__ import annotations

import json
import math
import os
import re
import signal
import stat
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

DEFAULT_TIMEOUT = 1800.0
ALLOWED_SANDBOXES = ("read-only", "workspace-write")
MAX_PROMPT_CHARS = 24_000
WINDOWS_COMMAND_LIMIT = 32_767
WINDOWS_MAX_TIMEOUT = 0xFFFFFFFE / 1000
MAX_FINAL_BYTES = 4_000_000


class PromptTooLongError(ValueError):
    """Raised when a prompt or command line is too long to pass safely."""


@dataclass(frozen=True)
class RunResult:
    run_dir: Path
    returncode: int
    timed_out: bool
    final_message: str
    stdout_log: Path
    stderr_log: Path
    prompt_path: Path
    meta_path: Path
    final_read_error: Optional[str] = None


def _is_executable_file(path: Path) -> bool:
    try:
        resolved = path.resolve(strict=True)
        if not resolved.is_file():
            return False
    except OSError:
        return False
    if os.name == "nt":
        # Batch and PowerShell shims are interpreted by a shell, which would
        # re-parse our carefully isolated argv prompt. Only native binaries.
        return resolved.suffix.lower() in {".exe", ".com"}
    return os.access(resolved, os.X_OK)


def _has_directory_component(value: str) -> bool:
    return bool(os.path.dirname(value) or os.path.isabs(value))


def resolve_executable(explicit: Optional[str] = None) -> str:
    """Resolve Codex from an option, CODEX_RELAY_CODEX, or an absolute PATH entry.

    Bare names from PATH never resolve against the current directory. This keeps
    a checked-out project from shadowing ``codex`` with a same-named file.
    """
    configured = explicit if explicit is not None else os.environ.get("CODEX_RELAY_CODEX")
    if configured:
        candidate = os.path.expandvars(os.path.expanduser(configured))
        if _has_directory_component(candidate):
            direct = Path(candidate)
            if _is_executable_file(direct):
                return str(direct.resolve())
            raise FileNotFoundError(
                f"Codex CLI executable is missing or not executable: {configured!r}. "
                "Pass --codex /path/to/codex."
            )
        name = candidate
        shown = configured
    else:
        name = "codex"
        shown = "codex (from PATH)"

    path_entries = [
        Path(os.path.expandvars(entry))
        for entry in os.environ.get("PATH", "").split(os.pathsep)
        if entry and Path(entry).is_absolute()
    ]
    if os.name == "nt":
        lower_name = name.lower()
        if lower_name.endswith((".exe", ".com")):
            names = [name]
        else:
            names = [name + ext for ext in (".exe", ".com")]
    else:
        names = [name]

    for directory in path_entries:
        for filename in names:
            candidate_path = directory / filename
            if _is_executable_file(candidate_path):
                return str(candidate_path.resolve())

    raise FileNotFoundError(
        f"Codex CLI executable not found: {shown}. "
        "Install @openai/codex or pass --codex /path/to/codex. "
        "On Windows, pass the native codex.exe (batch/.cmd shims are not launched)."
    )


def slugify(label: str, *, fallback: str = "run", max_length: int = 36) -> str:
    """Turn a label into a small, file-name-safe ASCII slug."""
    slug = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")
    slug = slug[:max_length].rstrip("-")
    return slug or fallback


def new_run_dir(output_dir: Path, label: str) -> Path:
    """Create a fresh, collision-free directory for one run."""
    output_dir = Path(output_dir).expanduser()
    junction_value = getattr(output_dir, "is_junction", False)
    is_junction = junction_value() if callable(junction_value) else bool(junction_value)
    if output_dir.is_symlink() or is_junction:
        raise ValueError(f"output directory must not be a symbolic link or junction: {output_dir}")
    output_dir = output_dir.resolve()
    if output_dir.exists() and not output_dir.is_dir():
        raise NotADirectoryError(f"output path is not a directory: {output_dir}")
    output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    base = f"{stamp}-{slugify(label)}"
    for counter in range(1000):
        name = base if counter == 0 else f"{base}-{counter:02d}"
        candidate = output_dir / name
        try:
            candidate.mkdir(mode=0o700)
        except FileExistsError:
            continue
        return candidate.resolve()
    raise RuntimeError(f"Could not allocate a run directory under {output_dir}")


def _validate_sandbox(sandbox: str) -> None:
    if sandbox not in ALLOWED_SANDBOXES:
        raise ValueError(f"sandbox must be one of: {', '.join(ALLOWED_SANDBOXES)}")


def _validate_prompt(prompt: str) -> None:
    if "\x00" in prompt:
        raise ValueError("prompt must not contain NUL characters")
    if prompt == "-":
        raise ValueError("prompt must not be a lone '-'; that token asks Codex to read stdin")
    if len(prompt) > MAX_PROMPT_CHARS:
        raise PromptTooLongError(
            f"Prompt is {len(prompt)} characters; the limit is {MAX_PROMPT_CHARS}. "
            "Shorten it; for long reference material, put files in the working "
            "directory and mention their paths in the prompt."
        )


def validate_timeout(timeout: Optional[float]) -> None:
    if timeout is None:
        return
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be a finite number greater than zero")
    if os.name == "nt" and timeout > WINDOWS_MAX_TIMEOUT:
        raise ValueError(
            f"timeout is too large for Windows (maximum {WINDOWS_MAX_TIMEOUT:.3f} seconds)"
        )


def build_exec_command(
    *,
    executable: str,
    workdir: Path,
    prompt: str,
    output_file: Path,
    sandbox: str = "read-only",
    model: Optional[str] = None,
    ephemeral: bool = False,
) -> list[str]:
    """Build a Codex exec argv list with the prompt as one final argument.

    Passing the prompt as one argv item after ``--`` avoids the stdin hang seen
    with some Codex CLI builds on Windows, and avoids shell quoting bugs.
    """
    _validate_sandbox(sandbox)
    _validate_prompt(prompt)
    command = [
        str(executable),
        "exec",
        "--cd",
        str(Path(workdir).expanduser().resolve()),
        "--skip-git-repo-check",
        "--sandbox",
        sandbox,
        "--color",
        "never",
        "--output-last-message",
        str(Path(output_file).expanduser().resolve()),
    ]
    if model:
        command.extend(["--model", model])
    if ephemeral:
        command.append("--ephemeral")
    command.extend(["--", prompt])

    if os.name == "nt":
        encoded = subprocess.list2cmdline(command).encode("utf-16-le")
        units = len(encoded) // 2
        if units >= WINDOWS_COMMAND_LIMIT:
            raise PromptTooLongError(
                f"The Windows command line would be {units} UTF-16 units; "
                f"the limit is {WINDOWS_COMMAND_LIMIT - 1}. Shorten the prompt or paths."
            )
    return command


def _terminate_process_tree(process: subprocess.Popen) -> None:
    """Best-effort termination of Codex and processes it started."""
    if os.name == "nt":
        system_root = os.environ.get("SystemRoot", r"C:\Windows")
        taskkill = Path(system_root) / "System32" / "taskkill.exe"
        try:
            subprocess.run(
                [str(taskkill), "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
        if process.poll() is None:
            try:
                process.kill()
            except OSError:
                pass
        return

    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError:
        try:
            process.kill()
        except OSError:
            pass


def _write_text_atomic(path: Path, text: str) -> None:
    """Write via a fresh temp file and replace, so a planted symlink is not followed."""
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _install_sigterm_handler():
    """Turn POSIX SIGTERM into KeyboardInterrupt so the child tree is cleaned up."""
    if os.name == "nt" or not hasattr(signal, "SIGTERM"):
        return None
    if threading.current_thread() is not threading.main_thread():
        return None

    def _raise_interrupt(_signum, _frame):
        raise KeyboardInterrupt

    try:
        previous = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, _raise_interrupt)
    except (OSError, ValueError):
        return None
    return previous


def _restore_sigterm_handler(previous) -> None:
    if previous is None:
        return
    try:
        signal.signal(signal.SIGTERM, previous)
    except (OSError, ValueError):
        pass


def _open_windows_regular_file(path: Path):
    """Open a Windows file handle without following reparse points."""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class FileInformation(ctypes.Structure):
        _fields_ = [
            ("attributes", wintypes.DWORD),
            ("created_low", wintypes.DWORD),
            ("created_high", wintypes.DWORD),
            ("accessed_low", wintypes.DWORD),
            ("accessed_high", wintypes.DWORD),
            ("written_low", wintypes.DWORD),
            ("written_high", wintypes.DWORD),
            ("volume", wintypes.DWORD),
            ("size_high", wintypes.DWORD),
            ("size_low", wintypes.DWORD),
            ("links", wintypes.DWORD),
            ("index_high", wintypes.DWORD),
            ("index_low", wintypes.DWORD),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel.GetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(FileInformation),
    ]
    kernel.GetFileInformationByHandle.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL

    invalid_handle = ctypes.c_void_p(-1).value
    handle = kernel.CreateFileW(
        str(path),
        0x80000000,  # GENERIC_READ
        0x00000007,  # share read/write/delete
        None,
        3,  # OPEN_EXISTING
        0x00200000,  # FILE_FLAG_OPEN_REPARSE_POINT
        None,
    )
    if handle in (None, invalid_handle, -1):
        raise ctypes.WinError(ctypes.get_last_error())
    info = FileInformation()
    if not kernel.GetFileInformationByHandle(handle, ctypes.byref(info)):
        error = ctypes.get_last_error()
        kernel.CloseHandle(handle)
        raise ctypes.WinError(error)
    if info.attributes & 0x0400:  # FILE_ATTRIBUTE_REPARSE_POINT
        kernel.CloseHandle(handle)
        raise OSError("refusing to read final.md through a reparse point")
    if info.attributes & 0x0010:  # FILE_ATTRIBUTE_DIRECTORY
        kernel.CloseHandle(handle)
        raise OSError("final.md is not a regular file")
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    except OSError:
        kernel.CloseHandle(handle)
        raise
    return os.fdopen(descriptor, "rb")


def _read_final_message(path: Path) -> str:
    """Read a bounded, regular UTF-8 final message without following links."""
    if os.name != "nt":
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        descriptor = os.open(str(path), flags)
        try:
            file_stat = os.fstat(descriptor)
            if not stat.S_ISREG(file_stat.st_mode):
                raise OSError("final.md is not a regular file")
            with os.fdopen(descriptor, "rb") as handle:
                descriptor = -1
                data = handle.read(MAX_FINAL_BYTES + 1)
        finally:
            if descriptor != -1:
                os.close(descriptor)
    else:
        with _open_windows_regular_file(path) as handle:
            data = handle.read(MAX_FINAL_BYTES + 1)
    if len(data) > MAX_FINAL_BYTES:
        raise ValueError(f"final.md exceeds {MAX_FINAL_BYTES} bytes")
    try:
        text = data.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise UnicodeError("final.md is not valid UTF-8") from exc
    # Normalize line endings but preserve meaningful leading/trailing spaces.
    return text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")


def run_codex(
    *,
    prompt: str,
    workdir: Path,
    executable: str,
    output_dir: Path,
    label: str = "run",
    sandbox: str = "read-only",
    model: Optional[str] = None,
    timeout: Optional[float] = DEFAULT_TIMEOUT,
    ephemeral: bool = False,
) -> RunResult:
    """Run Codex exec and persist prompt, logs, final message, and metadata."""
    workdir = Path(workdir).expanduser().resolve()
    if not workdir.is_dir():
        raise FileNotFoundError(f"Working directory does not exist: {workdir}")
    _validate_sandbox(sandbox)
    _validate_prompt(prompt)
    validate_timeout(timeout)

    output_root = Path(output_dir).expanduser()
    output_existed = output_root.exists()
    run_dir = new_run_dir(output_root, label)
    if sandbox == "workspace-write" and run_dir.is_relative_to(workdir):
        try:
            run_dir.rmdir()
            if not output_existed:
                output_root.rmdir()
        except OSError:
            pass
        raise ValueError(
            "output directory must be outside the working directory when "
            "--sandbox workspace-write is used; choose another --output-dir"
        )
    prompt_path = run_dir / "prompt.md"
    stdout_log = run_dir / "stdout.log"
    stderr_log = run_dir / "stderr.log"
    final_path = run_dir / "final.md"
    meta_path = run_dir / "result.json"

    try:
        command = build_exec_command(
            executable=executable,
            workdir=workdir,
            prompt=prompt,
            output_file=final_path,
            sandbox=sandbox,
            model=model,
            ephemeral=ephemeral,
        )
    except Exception:
        try:
            run_dir.rmdir()
            if not output_existed:
                output_root.rmdir()
        except OSError:
            pass
        raise

    with prompt_path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(prompt)
    started = datetime.now(timezone.utc)
    start_clock = time.monotonic()
    timed_out = False
    launch_error: Optional[str] = None

    popen_options: dict = {}
    if os.name == "nt":
        popen_options["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_options["start_new_session"] = True

    with stdout_log.open("wb") as out_handle, stderr_log.open("wb") as err_handle:
        try:
            process = subprocess.Popen(
                command,
                cwd=str(workdir),
                stdin=subprocess.DEVNULL,
                stdout=out_handle,
                stderr=err_handle,
                **popen_options,
            )
        except OSError as exc:
            launch_error = f"{type(exc).__name__}: {exc}"
            err_handle.write(("failed to launch Codex CLI: " + launch_error + "\n").encode("utf-8"))
            returncode = 127
        else:
            previous_sigterm = _install_sigterm_handler()
            try:
                try:
                    returncode = int(process.wait(timeout=timeout))
                except subprocess.TimeoutExpired:
                    timed_out = True
                    _terminate_process_tree(process)
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        pass
                    returncode = 124
                except KeyboardInterrupt:
                    _terminate_process_tree(process)
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        pass
                    raise
            finally:
                _restore_sigterm_handler(previous_sigterm)

    final_read_error: Optional[str] = None
    final_message = ""
    if not timed_out and returncode == 0 and final_path.exists():
        try:
            final_message = _read_final_message(final_path)
        except (OSError, UnicodeError, ValueError) as exc:
            final_read_error = f"{type(exc).__name__}: {exc}"

    duration = round(time.monotonic() - start_clock, 3)
    if timed_out:
        wrapper_exit_code = 124
    elif returncode != 0:
        wrapper_exit_code = returncode if returncode > 0 else 1
    elif final_read_error or not final_message.strip():
        wrapper_exit_code = 1
    else:
        wrapper_exit_code = 0
    metadata = {
        "label": label,
        "exit_code": returncode,
        "wrapper_exit_code": wrapper_exit_code,
        "timed_out": timed_out,
        "launch_error": launch_error,
        "final_read_error": final_read_error,
        "sandbox": sandbox,
        "model": model,
        "ephemeral": ephemeral,
        "timeout_seconds": timeout,
        "prompt_chars": len(prompt),
        "started_at": started.isoformat(),
        "duration_seconds": duration,
        "workdir": str(workdir),
        "final_message_path": str(final_path),
        "stdout_log": str(stdout_log),
        "stderr_log": str(stderr_log),
    }
    _write_text_atomic(meta_path, json.dumps(metadata, ensure_ascii=False, indent=2) + "\n")
    return RunResult(
        run_dir=run_dir,
        returncode=returncode,
        timed_out=timed_out,
        final_message=final_message,
        stdout_log=stdout_log,
        stderr_log=stderr_log,
        prompt_path=prompt_path,
        meta_path=meta_path,
        final_read_error=final_read_error,
    )
