"""Set of tools to help writing correction bots in Python for Python."""

from __future__ import annotations

import ast
import gettext
import importlib
import os
import random
import resource
import shlex
import signal
import subprocess
import sys
import types
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager, redirect_stderr, redirect_stdout, suppress
from dataclasses import dataclass
from io import StringIO
from itertools import zip_longest
from pathlib import Path
from textwrap import indent
from types import FrameType
from typing import Any, Optional, Type, cast

import friendly_traceback
from forking import Forking
from friendly_traceback import exclude_file_from_traceback

type PrintCallback = Callable[[str, str], None]

friendly_traceback.set_lang(os.environ.get("LANGUAGE", "en"))

exclude_file_from_traceback(__file__)

_ = gettext.translation("check", Path(__file__).parent, fallback=True).gettext


SEPARATOR = "\x1c" * 80
CFLAGS = (  # For those correcting C code.
    "-std=c99",
    "-O2",  # Helps -fanalyzer
    "-pedantic",
    "-pedantic-errors",
    "-Wall",
    "-Wbad-function-cast",
    "-Wcast-align=strict",
    "-Wcast-qual",
    "-Werror",
    "-Wextra",
    "-Wfloat-equal",
    "-Wformat=2",
    "-Winit-self",
    "-Winline",
    "-Wlogical-op",
    "-Wnested-externs",
    "-Wredundant-decls",
    "-Wshadow",
    "-Wstrict-aliasing",
    "-Wstrict-prototypes",
    "-Wundef",
    "-Wuninitialized",
    "-Wwrite-strings",
    "-fanalyzer",
)


def code(text: str, language: str = "text") -> str:
    """Transform given text as a Markdown code block."""
    return "    :::" + language + "\n" + indent(str(text)[: 2**16], "    ")


def print_stderr(*args: str, sep: str | None = None, end: str | None = None) -> None:
    """`print` wrapper outputing to stderr."""
    print(*args, sep=sep, end=end, file=sys.stderr)


def fail(*args: str | bytes, sep: str = "\n\n") -> None:
    """Print args separated by sep as a Markdown failure admonition.

    By default, if multiple args are given, they are separated by two
    newlines, usefull to build Markdown paragraphs.
    """
    admonition("failure", sep.join(map(to_string, args)))
    sys.exit(1)


def congrats() -> str:
    """Generate a generic congratulation sentence."""
    if os.environ.get("LANGUAGE", "") == "fr":
        begin = ["Joli", "Bravo", "Bon boulot", "Bien joué", "Super", "Génial", "Bien"]
        end = [
            "Belle implémentation",
            "Bonne réponse",
            "C'est juste",
            "C'est bon pour moi",
            "Cette réponse est correcte",
            "C'est correct",
        ]
        sep = " "
    else:
        begin = ["Congrats", "Nice job", "Well done", "Spot on", "Bravo", "Good"]
        end = [
            "Your exercise is OK",
            "Right answer",
            "Looks good to me",
            "Your answer is correct",
            "Correct answer",
        ]
        sep = ""
    return " ".join(
        [
            random.choice(begin) + sep + "!" * random.randint(1, 5),
            random.choice(end) + sep + "!" * random.randint(1, 5),
            random.choice("     🚀🎉🙌🏆🥇🎯💯"),
        ]
    ).strip()


def _handle_student_exception(prefix: Optional[Sequence[str]] = None) -> None:
    """Handle a student exception.

    Can preprend an optional prefix.

    Use friendly to display a friendly explanation.
    """
    if prefix:
        print_stderr(*prefix, sep="\n\n", end="\n\n")
    friendly_traceback.explain_traceback()
    sys.exit(1)


class Run:
    """Representation for a program or function run storing stdout and stderr."""

    def __init__(self, stdout: StringIO, stderr: StringIO) -> None:
        """Create a Run instance from two StringIO (or Twin instances)."""
        self.stdout = stdout
        self.stderr = stderr

    @property
    def out(self) -> str:
        """Give recorded stdout as a string."""
        return self.stdout.getvalue()

    @property
    def err(self) -> str:
        """Give recorded stderr as a string."""
        return self.stderr.getvalue()


@contextmanager
def deadline(timeout: int = 1) -> Iterator[None]:
    """Context manager raising a TimeoutError after a given deadline in seconds."""

    def handler(signum: int, frame: FrameType | None) -> None:
        raise TimeoutError

    signal.signal(signal.SIGALRM, handler)
    signal.alarm(timeout)
    yield
    signal.alarm(0)


def _prepare_message(
    prefix: Iterable[str] | str, message: Iterable[str] | str | None = None
) -> tuple[str, ...]:
    if isinstance(prefix, str):
        prefix = (prefix,)
    else:
        prefix = tuple(prefix)
    if message is None:
        return prefix
    if isinstance(message, str):
        message = (message,)
    else:
        message = tuple(message)
    return prefix + message


@contextmanager
def student_code(  # pylint: disable=too-many-arguments,too-many-branches
    *,
    prefix: Iterable[str] = (),
    print_allowed: bool = True,  # pylint: disable=redefined-outer-name
    print_hook: None | PrintCallback = None,
    print_prefix: str | Iterable[str] = "Your code printed:",
    too_slow_message: (
        str | Iterable[str]
    ) = "Your program looks too slow, looks like an infinite loop.",
    timeout: int = 1,
) -> Iterator[Run]:
    """Execute student code under surveillance.

    It help them spot common errors like:
    - using `input()`
    - using `exit()`
    - raising an exception (pretty printing it in Markdown)

    print_allowed can take 3 values:
    - `True`: Prints are allowed (and displayed).
    - `None`: Prints are allowed (but not displayed).
    - `False`: Prints are disallowed (and displayed).

    print_hook, if given, take precedence over print_allowed:
    print_hook is simply called with what the code printed as arguments, like:

        print_hook(run.out, run.err)

    Typical usage:
        print_hook=print_allowed()
        print_hook=print_denied()
        print_hook=print_to_admonition()

    (Check the optional arguments to print_allowed, print_denied, and
    print_to_admonition to personalize the messages.)

    `prefix`, if given, is always prefixed to `print_prefix`

    Use as:
    with student_code() as run:
        their_value = their_function(your_argument)
    print(run.out, run.err)  # You have access to what they tried to write
                             # to stdout and stderr (both stripped).

    """
    print_prefix = _prepare_message(prefix, print_prefix)
    too_slow_message = _prepare_message(prefix, too_slow_message)

    old_stdin = sys.stdin
    capture = Run(StringIO(), StringIO())
    old_soft, old_hard = resource.getrlimit(resource.RLIMIT_AS)
    resource.setrlimit(  # 1GB should be enough for anybody
        resource.RLIMIT_AS, (1024**3, old_hard)
    )
    try:
        sys.stdin = None
        with redirect_stdout(capture.stdout):
            with redirect_stderr(capture.stderr):
                with deadline(timeout):
                    yield capture
                resource.setrlimit(resource.RLIMIT_AS, (old_soft, old_hard))
    except TimeoutError:
        resource.setrlimit(resource.RLIMIT_AS, (old_soft, old_hard))
        fail(*too_slow_message)
    except SystemExit:
        resource.setrlimit(resource.RLIMIT_AS, (old_soft, old_hard))
        fail("""Your program tried to exit,
remove any `exit()` or `sys.exit()` from your code,
else I won't be able to check it.""")
    except RuntimeError as err:
        resource.setrlimit(resource.RLIMIT_AS, (old_soft, old_hard))
        if "lost sys.stdin" not in str(err):
            _handle_student_exception()
        fail("Don't use the `input` builtin, there's no human to interact with here.")
    except:  # noqa  pylint: disable=bare-except
        resource.setrlimit(resource.RLIMIT_AS, (old_soft, old_hard))
        _handle_student_exception()
    finally:
        resource.setrlimit(resource.RLIMIT_AS, (old_soft, old_hard))
        sys.stdin = old_stdin
    if capture.err or capture.out:
        if print_hook:
            print_hook(capture.out, capture.err)
        elif print_allowed is not None:
            print(*print_prefix, sep="\n\n", end="\n\n")
            if capture.err:
                print(code(capture.err, language="text"))
            if capture.out:
                print(code(capture.out, language="text"))
            if print_allowed is False:
                sys.exit(1)


def print_denied(message: str | Iterable[str] = "Your code printed:") -> PrintCallback:
    """To be used as print_hook to deny prints.

    >>> with student_code(print_hook=print_denied("Your function printed:")):
    ...     print(42)
    Your function printed:

        :::text
        42

    (Then exit with an error code of 1 if the student has printed.)
    """
    message = _prepare_message(message)

    def print_cb(out: str, err: str) -> None:
        if err or out:
            print(*message, sep="\n\n", end="\n\n")
            if err:
                print(code(err))
            if out:
                print(code(out))
            sys.exit(1)

    return print_cb


def print_silent() -> PrintCallback:
    """To be used as print_hook to silence prints.

    >>> with student_code(print_hook=print_allowed("Your function printed:")) as run:
    ...     print(42)
    >>> print(run.out)
    42
    """
    return lambda out, err: None


def print_allowed(message: str | Iterable[str] = "Your code printed:") -> PrintCallback:
    """To be used as print_hook to allow prints.

    >>> with student_code(print_hook=print_allowed("Your function printed:")):
    ...     print(42)
    Your function printed:

        :::text
        42
    """
    message = _prepare_message(message)

    def print_cb(out: str, err: str) -> None:
        if err or out:
            print(*message, sep="\n\n", end="\n\n")
        if err:
            print(code(err))
        if out:
            print(code(out))

    return print_cb


def print_to_admonition(
    header: str | Iterable[str] = "Your code printed:", admonition_type: str = "info"
) -> PrintCallback:
    """To be used as print_hook, renders prints as a Markdown admonition.

    >>> with student_code(print_hook=print_to_admonition("info", "FYI it printed:")):
    ...     print(42)
    !!! info ""

        FYI it printed:

            :::text
            42
    """
    if not isinstance(header, str):
        header = "\n\n".join(header)
    return lambda out, err: admonition(
        admonition_type,
        header,
        code(out + "\n" + err),
    )


def admonition(admonition_type: str, *body: str, title: str = "") -> None:
    """Build a Markdown Admonition.

    >>> admonition("note", "Hello world.")
    !!! note ""
        Hello world.
    """
    print(f'!!! {admonition_type} "{title}"\n')
    for item in body:
        print(indent(item, "    "), sep="\n\n", end="\n\n")


@dataclass
class Section:
    """A section of friendly output."""

    name: str
    prefix: str = ""
    suffix: str = ""
    highlight: str | bool = False


MARKDOWN_ITEMS = [
    Section("header", prefix="## "),
    Section("shortened_traceback", highlight="pytb"),
    Section("suggest"),
    Section("generic"),
    Section("parsing_error"),
    Section("parsing_error_source", highlight="text"),
    Section("cause_header", prefix="### "),
    Section("cause"),
    Section("last_call_header", prefix="### "),
    Section("last_call_source", highlight="text"),
    Section("last_call_variables", highlight=True),
    Section("exception_raised_header", prefix="### "),
    Section("exception_raised_source", highlight="text"),
    Section("exception_raised_variables", highlight=True),
]


def friendly_traceback_markdown(
    info: friendly_traceback.typing_info.Info,
    include: Optional[  # pylint: disable=unused-argument
        friendly_traceback.typing_info.InclusionChoice
    ] = None,
) -> str:
    """Traceback formatted with full information but with markdown syntax."""
    result = []
    for item in MARKDOWN_ITEMS:
        if item.name in info:
            line = info[item.name]  # type: ignore
            if not isinstance(line, str):
                line = "\n".join(line)
            if item.name == "simulated_python_traceback":
                line = line.replace("Simulated Traceback", "Traceback")
            if item.prefix[:1] == "#":
                line = line.rstrip(": ")  # Do not end titles with column
            if item.highlight is True:
                line = indent(line, "    ")
            elif item.highlight:
                line = "    :::" + str(item.highlight) + "\n" + indent(line, "    ")
            result.append(item.prefix + line + item.suffix + "\n\n")
    return "\n".join(result)


friendly_traceback.set_formatter(friendly_traceback_markdown)


def truncate(string: str) -> str:
    """May truncate string if it's too long."""
    if os.environ.get("CORRECTION_HELPER_NO_TRUNCATE"):
        return string
    if len(string) < 4096:
        return string
    return (
        string[:512] + f"\n…({len(string) - 1024} truncated chars)…\n" + string[-512:]
    )


def to_string(value: str | bytes) -> str:
    """Ensure the given value is decoded."""
    if isinstance(value, bytes):
        return value.decode("ASCII", "backslashreplace")
    return value


def _run(  # pylint: disable=too-many-arguments
    file: str,
    *args: str,
    program_exited_message: str = "Your program exited with the error code: {code}",
    encoding: str | None = None,
    stdin: int | None = None,
    errors: str | None = None,
    input: str | None = None,  # pylint: disable=redefined-builtin
) -> bytes | str:  # pylint: disable=too-many-branches
    """subprocess.run wrapper explaining failure cases."""
    if input is None and stdin is None:
        stdin = subprocess.DEVNULL
    start_hint = ""
    if args:
        start_hint = "I started it as:\n\n" + code(
            file + " " + " ".join(shlex.quote(a) for a in args)
        )
    try:
        proc = subprocess.run(
            [file, *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
            encoding=encoding,
            stdin=stdin,
            errors=errors,
            input=input,
        )
    except subprocess.CalledProcessError as err:
        stdout = stderr = ""
        if err.stdout:
            stdout = "Your code printed:\n\n" + code(truncate(to_string(err.stdout)))
        if err.stderr:
            stderr = "Found this on stderr:\n\n" + code(truncate(to_string(err.stderr)))
        if err.returncode == -9:
            fail(
                "I had to halt your program, sorry...",
                "It were either too slow, or consuming too much resources.",
                "Check for an infinite loop maybe?",
                start_hint,
                stdout,
                stderr,
            )
        fail(
            program_exited_message.format(code=err.returncode),
            start_hint,
            stdout,
            stderr,
        )
    except MemoryError:
        fail(
            "Your program is eating up all the memory! Check for infinite loops maybe?",
            start_hint,
        )
    if proc.stderr:
        fail(proc.stderr)
    return cast(bytes | str, proc.stdout.rstrip())


def run(
    file: str,
    *args: str,
    encoding: str | None = None,
    program_exited_message: str = "Your program exited with the error code: {code}",
    input: str | None = None,  # pylint: disable=redefined-builtin
) -> bytes | str:  # pylint: disable=redefined-builtin
    """subprocess.run wrapper, not specialized."""
    return _run(
        file,
        *args,
        encoding=encoding,
        program_exited_message=program_exited_message,
        input=input,
    )


def run_py(
    file: str,
    *args: str,
    input: str | None = None,  # pylint: disable=redefined-builtin
) -> str:
    """subprocess.run wrapper specialized to run Python with friendly."""
    return cast(
        str,
        _run(
            sys.executable,
            "-m",
            "friendly_traceback",
            "--formatter",
            "correction_helper.friendly_traceback_markdown",
            file,
            "--",
            *args,
            input=input,
            encoding="UTF-8",
            errors="backslashreplace",
        ),
    )


def run_c(
    file: str,
    *args: str,
    encoding: str | None = None,
    input: str | None = None,  # pylint: disable=redefined-builtin
) -> bytes | str:
    """subprocess.run wrapper specialized to run C with valgrind."""
    return _run("valgrind", "-q", file, *args, input=input, encoding=encoding)


def code_or_repr(some_string: str) -> str:
    """Display some string for a student.

    If the string is short enough, return it between backticks, else
    return it as a Markdown code block.
    """
    if len(some_string) < 10 and "`" not in some_string:
        return f" `{some_string}`"
    return "\n\n" + code(some_string)


def compare(expected: str, theirs: str, preamble: str = "") -> None:
    """Compare two results.

    expected (the right one) and theirs (student output).

    Both can be multi-lines, and if they differ, a proper message will
    be raised, using correction_helper.fail.
    """
    if expected.strip() == theirs.strip():
        return
    for line, (expected_line, their_line) in enumerate(
        zip_longest(expected.split("\n"), theirs.split("\n")), start=1
    ):
        if expected_line != their_line:
            if expected_line is None:
                fail(
                    preamble,
                    _("Unexpected line {line}, you gave:").format(line=line)
                    + code_or_repr(their_line),
                    _("Just in case it helps, here's your full output:"),
                    code(theirs),
                )
            elif their_line is None:
                fail(
                    preamble,
                    _(
                        "Your output is too short, missing line {line}, I'm expecting:"
                    ).format(line=line)
                    + code_or_repr(expected_line),
                    _("Just in case it helps, here's your full output:"),
                    code(theirs),
                )
            else:
                hint = ""
                trailer = ""
                if their_line != theirs:
                    trailer = (
                        _("Just in case it helps, here's your full output:")
                        + "\n\n"
                        + code(theirs)
                    )
                if expected_line and their_line:
                    if their_line[0] == " " and expected_line[0] != " ":
                        hint = (
                            "\n\n" + "(Notice your line starts with a space, not mine.)"
                        )
                    if their_line[-1] == " " and expected_line[-1] != " ":
                        hint = (
                            "\n\n" + "(Notice your line ends with a space, not mine.)"
                        )
                fail(
                    preamble,
                    _("On line {line} I'm expecting:").format(line=line)
                    + code_or_repr(expected_line),
                    (
                        (_("You gave:") + code_or_repr(their_line))
                        if their_line
                        else _("You gave nothing.")
                    ),
                    hint,
                    trailer,
                )
    fail(
        preamble,
        "Looks like a wrong answer, expected:",
        code(expected),
        "you gave:",
        code(theirs),
    )


@dataclass
class ForkingOutput:
    """Represents a typical call block parsed result.

    with forking:
        from solution import is_prime
        print(SEPARATOR)
        result = is_prime(1)
        print(SEPARATOR)
        print(result)
    """

    stdout: str
    stderr: str
    at_import: str
    during_calls: str
    returned: str
    exit_code: int
    exit_signal: int

    @classmethod
    def from_forking(cls, child: Forking) -> ForkingOutput:
        """Parse the output of a forking instance."""
        stdout = child.stdout.decode("UTF-8", "backslashreplace")
        stderr = child.stderr.decode("UTF-8", "backslashreplace")

        if "ImportError" in stderr:
            fail(
                _("Cannot import your function, is it declared properly?"),
                _("Got:"),
                stderr,
            )
        if stderr:
            fail(stderr)
        try:
            at_import, at_runtime = stdout.split(SEPARATOR + "\n", maxsplit=1)
        except ValueError:
            at_import, at_runtime = stdout, ""
        try:
            during_calls, returned = at_runtime.split(SEPARATOR + "\n", maxsplit=1)
        except ValueError:
            during_calls, returned = at_runtime, ""

        return cls(
            stdout,
            stderr,
            at_import,
            during_calls,
            returned,
            exit_code=child.exit.code,
            exit_signal=child.exit.signal,
        )

    def check_timeout(self, hint: str | None = None) -> None:
        """Fail the correction if the timeout has been reched (got a SIGKILL)."""
        if self.exit_signal != 9:
            return  # All good
        error: list[str] = []
        if hint:
            error.extend((hint, "But I had to halt it, sorry..."))
        else:
            error.append("I had to halt your code, sorry...")
        error.extend(
            (
                "It was either too slow or consuming too much resources.",
                "Check for an infinite loop maybe?",
            )
        )
        if self.at_import:
            error.extend(
                (
                    _("When I imported your module, it printed:"),
                    code(self.at_import),
                )
            )
        if self.during_calls:
            error.extend(
                (
                    _("Your function printed:"),
                    code(self.during_calls),
                )
            )
        if self.stderr:
            error.append(
                "Found this on stderr:\n\n" + code(truncate(to_string(self.stderr)))
            )
        fail(*error)


def ensure_solution_py() -> None:
    """Just rename solution to solution.py if needed."""
    with suppress(FileNotFoundError):
        Path("solution").rename("solution.py")


def exception_hook_wrapper(
    etype: Type[BaseException],
    value: BaseException,
    tb: types.TracebackType,
) -> None:
    """Check for SystemExit and pass to friendly_traceback."""
    if etype.__name__ == "SystemExit":  # pragma: no cover
        raise SystemExit("""Your function tried to exit,
remove any `exit()` or `sys.exit()` from your code,
else I won't be able to check it.""")
    friendly_traceback.config.session.exception_hook(etype, value, tb)


def run_one(fct: str, *args: Any) -> Any:
    """Run fct with args in an isolated process."""
    forking = Forking(timeout=10)
    forking.exception_hook = exception_hook_wrapper  # type: ignore
    ensure_solution_py()
    with forking:
        solution = importlib.import_module("solution")
        try:
            function = getattr(solution, fct)
        except AttributeError:
            print(
                f"ImportError: Cannot import name '{fct}' from your answer.",
                file=sys.stderr,
            )
        else:
            print(SEPARATOR)
            value = function(*args)
            if hasattr(value, "__iter__") and not isinstance(value, str):
                value = list(value)
            print(SEPARATOR)
            print(repr(value), end="")

    output = ForkingOutput.from_forking(forking)
    if output.at_import:
        print(
            _("When I imported your module, it printed:"),
            code(output.at_import),
            sep="\n\n",
        )
    if output.during_calls:
        print(
            _("When I called your function as:"),
            code(f"{fct}({', '.join(repr(x) for x in args)})"),
            "it printed:",
            code(output.during_calls),
            sep="\n\n",
        )
    output.check_timeout(
        hint=_("I called your function as:")
        + "\n\n"
        + code(f"{fct}({', '.join(repr(x) for x in args)})")
    )
    try:
        return ast.literal_eval(output.returned)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        fail(
            "I'm having hard times understanding your function result.",
            _("I called your function as:"),
            code(f"{fct}({', '.join(repr(x) for x in args)})"),
            "And your function returned:",
            code(output.returned),
        )
        return None  # Unreachable


def run_many(fct: str, args: Sequence[Any]) -> list[Any]:
    """Run fct many times with args in an isolated process.

    TODO: Run the checks in a pool of like 2 processes?
    TODO: Yield the result as they come, so the check.py can start checking the results.
    """
    forking = Forking(timeout=10)
    forking.exception_hook = exception_hook_wrapper  # type: ignore
    ensure_solution_py()
    with forking:
        solution = importlib.import_module("solution")
        try:
            function = getattr(solution, fct)
        except AttributeError:
            print(
                f"ImportError: Cannot import name '{fct}' from your answer.",
                file=sys.stderr,
            )
        else:
            print(SEPARATOR)
            values = [function(*arg) for arg in args]
            print(SEPARATOR)
            print("\n".join(map(repr, values)))

    output = ForkingOutput.from_forking(forking)
    output.check_timeout()
    values = []
    for arg, line in zip(args, output.returned.splitlines()):
        try:
            values.append(ast.literal_eval(line))
        except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
            fail(
                "I'm having hard times understanding your function result.",
                _("I called your function as:"),
                code(f"{fct}({', '.join(repr(x) for x in arg)})"),
                "And your function returned:",
                code(line),
            )
            return []  # Unreachable
    if len(args) != len(values):
        fail(
            "You found a bug, please contact julien@palard.fr",
            code(repr(args)),
            code(repr(output)),
            code(repr(values)),
        )
    return values
