"""Run a trusted compiler on edited code, in memory (ADR 0009).

This is the only place AeroTrace runs a compiler on the user's code. A repo is untrusted input, so:

- the program is found by its NAME on the user's own PATH, never by the path the database gives, and only
  when the name is a known compiler driver. PATH folders inside the repo are ignored;
- flags pass an allowlist (`safe_flags`). Anything that can load or start another program, or write a file,
  is dropped, and flags that could change the answer are reported;
- the environment is rebuilt from a short list, so no variable picks another program;
- the compiler only checks (`-fsyntax-only`): no objects, no linking, no build scripts;
- edited text is given through an overlay (clang) or stdin (GCC). Nothing is written in the source tree.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import subprocess
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from aerotrace.toolchain.compdb import (
    SOURCE_EXTS,
    WRAPPERS,
    CompileUnit,
    clean_args,
    entry_args,
    expand_response_files,
    is_excluded,
    rel_to,
    unit_language,
)

_DRIVER = re.compile(
    r"^(?:[A-Za-z0-9_]+(?:-[A-Za-z0-9_.]+){1,3}-)?(?:cc|gcc|g\+\+|c\+\+|clang|clang\+\+)(?:-[0-9.]+)?$"
)
_ENV_KEEP = (
    "HOME", "SDKROOT", "DEVELOPER_DIR", "MACOSX_DEPLOYMENT_TARGET", "CPATH", "C_INCLUDE_PATH",
    "CPLUS_INCLUDE_PATH", "SYSTEMROOT",
)  # fmt: skip


class Refused(Exception):
    """The compiler can't be run on this file; the message says why, in a few words."""


@dataclass(frozen=True)
class Compiler:
    path: str
    name: str  # what the user calls it: "clang", "arm-none-eabi-gcc"
    version: str  # first line of --version
    is_clang: bool


@dataclass(frozen=True)
class Command:
    """One entry of compile_commands.json: a source file in one build variant."""

    rel: str
    file: str  # absolute, real
    directory: str  # absolute, real
    driver: str  # the compiler's name in the database (never its path)
    flags: tuple[str, ...]  # allowed flags only
    dropped: tuple[str, ...]  # flags left out that could change the answer
    language: str  # c | c++


@dataclass(frozen=True)
class Diagnostic:
    file: str  # repo-relative, or only the file name when it is outside the repo
    line: int
    text: str  # the compiler's own words


@dataclass
class Compiled:
    ok: bool
    errors: list[Diagnostic] = field(default_factory=list)


# ---------------------------------------------------------------- which compiler


def clean_path(root: Path) -> str:
    """The user's PATH without relative folders and folders inside the repo."""
    keep = []
    for d in os.environ.get("PATH", os.defpath).split(os.pathsep):
        if d and os.path.isabs(d) and rel_to(d, root) is None:
            keep.append(d)
    return os.pathsep.join(keep)


def environment(root: Path, temp: str) -> dict[str, str]:
    env = {k: os.environ[k] for k in _ENV_KEEP if k in os.environ}
    tools = env.get("DEVELOPER_DIR")
    if tools is not None and (not os.path.isabs(tools) or rel_to(tools, root) is not None):
        del env["DEVELOPER_DIR"]  # it picks which Xcode tools run
    return {**env, "PATH": clean_path(root), "TMPDIR": temp, "LC_ALL": "C", "LANG": "C"}


def find_compiler(driver: str, root: Path, temp: str) -> Compiler:
    """The trusted compiler with this name. Raises Refused."""
    if not _DRIVER.match(driver):
        raise Refused(f"{driver or 'the compiler'} is not a compiler AeroTrace knows, so it was not run")
    for d in clean_path(root).split(os.pathsep):
        path = os.path.join(d, driver)
        if not d or not os.path.isfile(path) or not os.access(path, os.X_OK):
            continue
        real = os.path.realpath(path)
        if rel_to(real, root) is not None or Path(real).name in WRAPPERS:
            continue  # a link into the repo, or a cache wrapper: look further along PATH
        code, out = _run([path, "--version"], str(root), environment(root, temp), None, 30.0)
        if code != 0:
            raise Refused(f"{driver} --version failed")
        first = out.strip().splitlines()[0] if out.strip() else driver
        return Compiler(path, driver, first, "clang" in out.lower())
    raise Refused(f"{driver} is not on your PATH")


# ---------------------------------------------------------------- which flags

# Every switch here takes no separate value: one that does could swallow the next flag. Names are listed one by
# one, never by a pattern such as `-f...`: compilers keep adding switches that load or write files.
_PLAIN = re.compile(
    r"-(?:O[0-3sgz]?|Ofast|ansi|pedantic(?:-errors)?|w|pthread|undef|nostdinc(?:\+\+)?|pg"
    r"|Qunused-arguments|no-canonical-prefixes|std=[A-Za-z0-9+:]+|stdlib=[A-Za-z0-9+]+"
    r"|-target=[A-Za-z0-9_.-]+|-param=[A-Za-z0-9-]+=[0-9]+)"
)
_WARNING = re.compile(r"-W(?![alp],)[A-Za-z0-9+#=_-]*")
_F_NAMES = [
    "exceptions",
    "cxx-exceptions",
    "non-call-exceptions",
    "rtti",
    "char8_t",
    "signed-char",
    "unsigned-char",
    "short-enums",
    "short-wchar",
    "signed-bitfields",
    "unsigned-bitfields",
    "permissive",
    "ms-extensions",
    "ms-compatibility",
    "delayed-template-parsing",
    "gnu-keywords",
    "gnu89-inline",
    "asm",
    "asm-blocks",
    "builtin",
    "freestanding",
    "hosted",
    "strict-aliasing",
    "strict-overflow",
    "wrapv",
    "trapv",
    "concepts",
    "coroutines",
    "coroutines-ts",
    "sized-deallocation",
    "aligned-allocation",
    "aligned-new",
    "threadsafe-statics",
    "PIC",
    "pic",
    "PIE",
    "pie",
    "blocks",
    "openmp",
    "openmp-simd",
    "fast-math",
    "finite-math-only",
    "math-errno",
    "common",
    "lax-vector-conversions",
    "operator-names",
    "dollars-in-identifiers",
    "trigraphs",
    "elide-constructors",
    "relaxed-template-template-args",
    "strict-enums",
    "strict-flex-arrays",
    "access-control",
    "nonansi-builtins",
    "implicit-templates",
    "visibility-inlines-hidden",
    "stack-protector",
    "stack-protector-strong",
    "stack-protector-all",
    "omit-frame-pointer",
    "inline",
    "inline-functions",
    "unroll-loops",
    "function-sections",
    "data-sections",
    "asynchronous-unwind-tables",
    "unwind-tables",
    "merge-constants",
    "rounding-math",
    "tree-vectorize",
    "vectorize",
    "plt",
    "semantic-interposition",
    "stack-clash-protection",
    "stack-check",
    "zero-initialized-in-bss",
    "jump-tables",
    "ident",
    "optimize-sibling-calls",
    "delete-null-pointer-checks",
    "gnu-unique",
    "use-cxa-atexit",
    "new-ttp-matching",
]
_F_VALUES = [
    "visibility",
    "template-depth",
    "constexpr-depth",
    "constexpr-steps",
    "constexpr-ops-limit",
    "constexpr-loop-limit",
    "bracket-depth",
    "sanitize",
    "sanitize-recover",
    "sanitize-trap",
    "cf-protection",
    "lax-vector-conversions",
    "abi-version",
    "strict-flex-arrays",
    "fp-contract",
    "fp-model",
    "input-charset",
    "exec-charset",
    "wide-exec-charset",
    "tls-model",
    "zero-call-used-regs",
    "trivial-auto-var-init",
    "inline-limit",
    "ms-compatibility-version",
    "pack-struct",
    "openmp",
]
_M_NAMES = [
    "32",
    "64",
    "x32",
    "16",
    "thumb",
    "arm",
    "mmx",
    "sse",
    "sse2",
    "sse3",
    "ssse3",
    "sse4",
    "sse4.1",
    "sse4.2",
    "sse4a",
    "avx",
    "avx2",
    "avx512f",
    "avx512bw",
    "avx512cd",
    "avx512dq",
    "avx512vl",
    "avx512vnni",
    "avx512vbmi",
    "fma",
    "fma4",
    "f16c",
    "bmi",
    "bmi2",
    "lzcnt",
    "popcnt",
    "aes",
    "pclmul",
    "sha",
    "adx",
    "rdrnd",
    "rdseed",
    "movbe",
    "crc32",
    "cx16",
    "red-zone",
    "soft-float",
    "hard-float",
    "unaligned-access",
    "outline-atomics",
    "omit-leaf-frame-pointer",
    "stackrealign",
    "general-regs-only",
    "altivec",
    "vsx",
    "relax",
    "ms-bitfields",
]
_M_VALUES = [
    "arch",
    "cpu",
    "tune",
    "fpu",
    "float-abi",
    "abi",
    "cmodel",
    "fpmath",
    "macosx-version-min",
    "macos-version-min",
    "ios-version-min",
    "iphoneos-version-min",
    "mcu",
    "branch-protection",
    "stack-alignment",
    "preferred-stack-boundary",
    "regparm",
    "tls-dialect",
    "tls-size",
    "indirect-branch",
    "function-return",
    "simd",
]


def _names(words: list[str]) -> str:
    return "|".join(re.escape(w) for w in words)


_SWITCH = re.compile(
    rf"-f(?:no-)?(?:{_names(_F_NAMES)})|-f(?:no-)?(?:{_names(_F_VALUES)})=[A-Za-z0-9_.,+-]+"
    rf"|-m(?:no-)?(?:{_names(_M_NAMES)})|-m(?:{_names(_M_VALUES)})=[A-Za-z0-9_.,+-]+"
)
# debug info, messages, profiling and link-time switches: they don't change whether a file compiles, so
# dropping them is not reported
_QUIET_NO = re.compile(
    r"-(?:g(?!cc).*|fdiagnostics.*|f(?:no-)?color-diagnostics|fansi.*|fmax-errors.*|ferror-limit.*|fsyntax-only"
    r"|f(?:no-)?lto.*|fprofile.*|ftime.*|fdump.*|f[a-z]+-prefix-map=.*)"
)
_PATH_FLAGS = ("-isystem", "-iquote", "-idirafter", "-include", "-imacros", "-iframework", "-isysroot",
               "--sysroot", "-I", "-F")  # fmt: skip
_LANGUAGES = {"c", "c++", "c-header", "c++-header"}
# link-only and output flags: they can't change whether a file compiles, so dropping them is not reported
_LINK_VALUE = {"-L", "-l", "-framework", "-Xlinker", "-u", "-z", "-T", "-install_name", "-current_version"}
_LINK = re.compile(
    r"-(?:L.+|l.+|Wl,.*|Wp,-MM?D.*|shared|static|rdynamic|dynamiclib|bundle|s|pipe|v|nostdlib|no-pie|pie)"
)
_OTHER_VALUE = {"-Xclang", "-mllvm", "-Xpreprocessor", "-Xassembler", "-B", "-wrapper", "--config",
                "-iprefix", "-iwithprefix", "-iwithprefixbefore", "-ivfsoverlay", "-dumpbase", "-dumpdir",
                "-aux-info"}  # fmt: skip


def _shown(flag: str) -> str:
    """The flag without its value: a value can be a path on this machine."""
    return re.split(r"[=/ ]", flag, maxsplit=1)[0] or "an extra input file"


def _real(value: str, directory: str) -> str:
    """An absolute, real path, so every file has one spelling and the overlay always matches."""
    return value if value.startswith(("=", "$")) else os.path.realpath(os.path.join(directory, value))


def safe_flags(args: Iterable[str], directory: str) -> tuple[list[str], list[str]]:
    """(flags to pass, flags dropped that could change the answer). An allowlist: unknown means dropped.
    `args` come from `clean_args` (no compiler, source, -c, -o)."""
    rest, keep, dropped = list(args), [], []
    i = 0
    while i < len(rest):
        a = rest[i]
        value = rest[i + 1] if i + 1 < len(rest) else None
        i += 1
        if a.startswith("@"):  # a response file left unread: the compiler would read any flag from it
            dropped.append("@file")
            continue
        if a in ("-D", "-U", "-arch", "-target", "--param", "-x"):
            i += 1
            if value is None or value.startswith(("@", "-")) or (a == "-x" and value not in _LANGUAGES) or (
                a in ("-arch", "-target", "--param") and not re.fullmatch(r"[A-Za-z0-9_.=-]+", value)
            ):  # fmt: skip
                dropped.append(a)
            else:
                keep += [a, value]
            continue
        if a in _PATH_FLAGS:
            i += 1
            if value is None or value.startswith(("@", "-")):
                dropped.append(a)
            elif a in ("-include", "-imacros") and not os.path.exists(os.path.join(directory, value)):
                keep += [a, value]  # then the compiler looks for it in the include folders
            else:
                keep += [a, _real(value, directory)]
            continue
        if a in _LINK_VALUE:
            i += 1
            continue
        if a in _OTHER_VALUE:
            i += 1
            dropped.append(a)
            continue
        if a.startswith(("-D", "-U")) or (a.startswith("-x") and a[2:] in _LANGUAGES):
            keep.append(a)
            continue
        joined = next((p for p in _PATH_FLAGS if a.startswith(p)), None)
        if joined is not None:
            v = a[len(joined) :]
            if joined == "--sysroot":
                v = v.removeprefix("=")
            if v and v != "-":  # `-I-` changed how later flags are read; no compiler we run accepts it
                keep += (
                    [joined, _real(v, directory)]
                    if joined != "--sysroot"
                    else [f"--sysroot={_real(v, directory)}"]
                )
                continue
        elif _LINK.fullmatch(a):
            continue
        elif _PLAIN.fullmatch(a) or _WARNING.fullmatch(a) or _SWITCH.fullmatch(a):
            keep.append(a)
            continue
        elif _QUIET_NO.match(a):
            continue
        dropped.append(_shown(a))
    return keep, dropped


# ---------------------------------------------------------------- the captured build


def load_commands(db: Path, root: Path, excludes: list[str]) -> list[Command]:
    """Every source file in every captured build variant (`load_compdb` keeps only the first one)."""
    allowed = [Path(os.path.realpath(root)), Path(os.path.realpath(db.parent))]
    out: set[Command] = set()
    for entry in json.loads(db.read_text(encoding="utf-8")):
        directory = os.path.realpath(os.path.join(db.parent, entry.get("directory", "")))
        src = os.path.realpath(os.path.join(directory, entry["file"]))
        rel = rel_to(src, root)
        if rel is None or is_excluded(rel, excludes) or Path(src).suffix.lower() not in SOURCE_EXTS:
            continue
        raw, _, skipped = expand_response_files(entry_args(entry), directory, allowed)
        while raw and Path(raw[0]).name in WRAPPERS:
            raw = raw[1:]
        if not raw:
            continue
        args, _ = clean_args(raw, entry["file"], directory)
        keep, dropped = safe_flags(args, directory)
        out.add(
            Command(
                rel,
                src,
                directory,
                Path(raw[0]).name.removesuffix(".exe"),
                tuple(keep),
                tuple(dropped + ["@file"] * bool(skipped)),
                unit_language(CompileUnit(src, directory, keep)),
            )
        )
    return sorted(out, key=lambda c: (c.rel, c.driver, c.flags, c.directory, c.dropped))


# ---------------------------------------------------------------- running it

_ERROR = re.compile(r"^(?P<file>.+?):(?P<line>\d+):(?:\d+:)? (?:fatal )?error: (?P<text>.*)$")


def _run(cmd: list[str], cwd: str, env: dict[str, str], stdin: str | None, timeout: float) -> tuple[int, str]:
    """(exit code, stdout and stderr). Raises Refused. A timeout stops the compiler and what it started."""
    try:
        p = subprocess.Popen(
            cmd,
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    except OSError as e:
        raise Refused(f"{Path(cmd[0]).name} could not be started ({e.strerror})") from e
    try:
        out, _ = p.communicate(
            stdin.encode("utf-8", "surrogateescape") if stdin is not None else None, timeout=timeout
        )
    except subprocess.TimeoutExpired as e:
        with contextlib.suppress(OSError):
            if hasattr(os, "killpg"):
                os.killpg(p.pid, signal.SIGKILL)
            else:
                p.kill()
        p.communicate()
        raise Refused("the time budget ran out") from e
    return p.returncode, out.decode("utf-8", "replace")


def write_overlay(root: Path, files: dict[str, str], folder: Path) -> str:
    """A clang overlay in `folder` (a temp folder) that shows `files` in place of the ones on disk."""
    folder.mkdir()
    roots = []
    for i, (rel, text) in enumerate(sorted(files.items())):
        real = folder / f"{i}.txt"
        real.write_bytes(text.encode("utf-8", "surrogateescape"))
        name = os.path.realpath(root / rel)
        roots.append({"name": name, "type": "file", "external-contents": str(real)})
    path = folder / "overlay.json"
    path.write_text(json.dumps({"version": 0, "use-external-names": False, "roots": roots}), encoding="utf-8")
    return str(path)


def compile_check(
    cc: Compiler,
    c: Command,
    root: Path,
    env: dict[str, str],
    files: dict[str, str],
    overlay: str | None,
    needed: set[str],
    deadline: float,
) -> Compiled:
    """Does `c` compile with `files` in place of the ones on disk? Raises Refused when there is no answer.
    `overlay`: those files as a clang overlay. `needed`: the ones this source may include."""
    left = deadline - time.monotonic()
    if left <= 0:
        raise Refused("the time budget ran out")
    cmd = [cc.path, "-fsyntax-only", *c.flags]  # first, so no flag of the repo can swallow it
    stdin = None
    if cc.is_clang:
        cmd += ["-ferror-limit=0", "-fno-color-diagnostics", "-fno-caret-diagnostics"]
        if overlay is not None:
            cmd += ["-ivfsoverlay", overlay]
        cmd.append(c.file)
    else:
        cmd += ["-fmax-errors=0", "-fdiagnostics-color=never", "-fno-diagnostics-show-caret"]
        if needed - {c.rel}:
            raise Refused("GCC can't read an edited header that is not saved yet; save it and check again")
        if c.rel in files:
            shown = c.file.replace("\\", "\\\\").replace('"', '\\"')
            stdin = f'#line 1 "{shown}"\n{files[c.rel]}'
            cmd += ["-iquote", os.path.dirname(c.file), "-x", c.language, "-"]
        else:
            cmd.append(c.file)
    code, out = _run(cmd, c.directory, env, stdin, left)
    errors = []
    prefix = f"{os.path.realpath(root)}{os.sep}"
    for line in out.splitlines():
        m = _ERROR.match(line)
        if m is None:
            continue
        where = os.path.join(c.directory, m["file"])
        errors.append(
            Diagnostic(rel_to(where, root) or Path(where).name, int(m["line"]), m["text"].replace(prefix, ""))
        )
    if code != 0 and not errors:
        raise Refused(f"{cc.name} stopped without naming a line (a flag it does not accept, or a crash)")
    return Compiled(code == 0, errors)
