"""Command-line interface for Codex Relay."""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path
from typing import Optional, Sequence

from . import __version__
from .prompts import build_review_prompt
from .runner import (
    ALLOWED_SANDBOXES,
    DEFAULT_TIMEOUT,
    MAX_PROMPT_CHARS,
    PromptTooLongError,
    build_exec_command,
    resolve_executable,
    run_codex,
    validate_timeout,
)


def _positive_float(value: str) -> float:
    try:
        number = float(value)
        validate_timeout(number)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    return number


def _configure_stdio() -> None:
    """Keep Unicode prompts and answers intact across terminal encodings."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass
    reconfigure = getattr(sys.stdin, "reconfigure", None)
    if reconfigure is not None:
        try:
            reconfigure(encoding="utf-8", errors="strict")
        except (OSError, ValueError):
            pass


def _default_output_dir() -> str:
    """Keep run records outside the project so workspace-write cannot rewrite them."""
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    else:
        base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return str(Path(base) / "codex-relay" / "runs")


_UNSAFE_TERMINAL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def _print_final(message: str) -> None:
    """Strip terminal control characters only when writing to a real terminal."""
    isatty = getattr(sys.stdout, "isatty", lambda: False)
    if isatty():
        message = _UNSAFE_TERMINAL_CHARS.sub("", message)
    print(message)


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def _add_common_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "-C",
        "--directory",
        default=".",
        help="working directory Codex may inspect (default: current directory)",
    )
    parser.add_argument(
        "-m",
        "--model",
        default=os.environ.get("CODEX_RELAY_MODEL"),
        help="model passed to Codex CLI (default: CODEX_RELAY_MODEL or CLI config)",
    )
    parser.add_argument(
        "--sandbox",
        choices=ALLOWED_SANDBOXES,
        default="read-only",
        help="Codex sandbox mode (default: read-only)",
    )
    parser.add_argument(
        "--timeout",
        type=_positive_float,
        default=DEFAULT_TIMEOUT,
        help="seconds before stopping the Codex process (default: 1800)",
    )
    parser.add_argument(
        "--output-dir",
        default=_default_output_dir(),
        help=(
            "directory for prompt, logs, final message and metadata "
            "(default: user state directory / codex-relay / runs)"
        ),
    )
    parser.add_argument(
        "--codex",
        default=None,
        help=(
            "path to the Codex executable (default: CODEX_RELAY_CODEX or codex on PATH; "
            "on Windows use the native codex.exe)"
        ),
    )
    parser.add_argument(
        "--ephemeral",
        action="store_true",
        help="ask Codex not to persist session files",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the command shape without running Codex or creating files",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="codex-relay",
        description="Hand a task to Codex CLI and keep the logs and final answer separate.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    review = subparsers.add_parser(
        "review",
        help="run a read-only, findings-first code review",
        description="Ask Codex for a read-only review with small, verifiable fixes.",
    )
    review.add_argument("path", nargs="?", help="project directory to review (default: -C)")
    review.add_argument("--focus", help="what the review should pay attention to")
    review.add_argument(
        "--max-findings",
        type=_positive_int,
        default=15,
        help="maximum number of findings to request (default: 15)",
    )
    _add_common_options(review)

    ask = subparsers.add_parser(
        "ask",
        help="send one prompt to Codex",
        description="Send one prompt as a single argv item. Use '-' to read it from stdin.",
    )
    ask.add_argument("prompt", nargs="?", help="prompt text, or '-' to read stdin")
    ask.add_argument("--prompt-file", help="UTF-8 file containing the prompt")
    _add_common_options(ask)
    return parser


def _print_dry_run(args: argparse.Namespace, prompt: str, workdir: Path) -> int:
    executable = args.codex or os.environ.get("CODEX_RELAY_CODEX") or "codex"
    command = build_exec_command(
        executable=executable,
        workdir=workdir,
        prompt=prompt,
        output_file=Path(args.output_dir).expanduser().resolve() / "DRY_RUN-final.md",
        sandbox=args.sandbox,
        model=args.model,
        ephemeral=args.ephemeral,
    )
    display = command[:-1] + ["<PROMPT>"]
    print("codex-relay dry run (nothing executed)")
    for item in display:
        print(f"  {item}")
    print(f"  prompt: {len(prompt)} characters")
    return 0


def _execute(args: argparse.Namespace, prompt: str, workdir: Path, label: str) -> int:
    try:
        if args.dry_run:
            return _print_dry_run(args, prompt, workdir)
        executable = resolve_executable(args.codex)
        print(f"[codex-relay] sending task to Codex ({workdir})", file=sys.stderr, flush=True)
        result = run_codex(
            prompt=prompt,
            workdir=workdir,
            executable=executable,
            output_dir=Path(args.output_dir),
            label=label,
            sandbox=args.sandbox,
            model=args.model,
            timeout=args.timeout,
            ephemeral=args.ephemeral,
        )
    except (FileNotFoundError, PromptTooLongError, ValueError, OSError, RuntimeError) as exc:
        print(f"codex-relay: error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("codex-relay: interrupted", file=sys.stderr)
        return 130

    print(f"[codex-relay] run directory: {result.run_dir}", file=sys.stderr)
    if result.timed_out:
        print(f"codex-relay: error: Codex timed out after {args.timeout:g}s", file=sys.stderr)
        return 124
    if result.returncode != 0:
        print(f"codex-relay: error: Codex exited with code {result.returncode}", file=sys.stderr)
        return result.returncode if result.returncode > 0 else 1
    if result.final_read_error:
        print(
            f"codex-relay: error: could not read Codex final message: {result.final_read_error}",
            file=sys.stderr,
        )
        return 1
    if not result.final_message.strip():
        print("codex-relay: error: Codex finished without writing a final message", file=sys.stderr)
        return 1
    _print_final(result.final_message)
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "review":
        try:
            target = Path(args.path if args.path is not None else args.directory).expanduser().resolve()
        except (OSError, RuntimeError) as exc:
            parser.error(f"invalid review target: {exc}")
        if not target.is_dir():
            parser.error(f"review target is not a directory: {target}")
        prompt = build_review_prompt(target, focus=args.focus, max_findings=args.max_findings)
        return _execute(args, prompt, target, f"review-{target.name}")

    if args.command == "ask":
        if args.prompt is not None and args.prompt_file is not None:
            parser.error("use either a prompt argument or --prompt-file, not both")
        if args.prompt_file is not None:
            try:
                prompt_file = Path(args.prompt_file).expanduser()
                with prompt_file.open("r", encoding="utf-8") as handle:
                    prompt = handle.read(MAX_PROMPT_CHARS + 1)
            except (OSError, RuntimeError, UnicodeError) as exc:
                parser.error(f"could not read prompt file: {exc}")
        elif args.prompt == "-":
            try:
                prompt = sys.stdin.read(MAX_PROMPT_CHARS + 1)
            except (OSError, UnicodeError) as exc:
                parser.error(f"could not read prompt from stdin as UTF-8: {exc}")
        elif args.prompt is not None:
            prompt = args.prompt
        else:
            parser.error("a prompt is required (or use --prompt-file or '-')")
        if not prompt.strip():
            parser.error("the prompt is empty")
        try:
            workdir = Path(args.directory).expanduser().resolve()
        except (OSError, RuntimeError) as exc:
            parser.error(f"invalid working directory: {exc}")
        if not workdir.is_dir():
            parser.error(f"working directory does not exist: {workdir}")
        return _execute(args, prompt, workdir, "ask")

    parser.error("unknown command")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
