"""Ask a trusted compiler which files a change breaks (ADR 0009, `aerotrace check --compile`).

For each source file the change reaches, in every captured build variant: compile it with the change. If
that fails, compile it as it was before. Errors that are only in the first one are caused by the change.

This step only adds. A new error is a BREAKS with the compiler's own words. A file that compiles does not
remove anything AeroTrace found or could not follow. A file with no compiler answer is named with its reason.
"""

from __future__ import annotations

import os
import re
import sqlite3
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from aerotrace.analysis import diff
from aerotrace.index.build import remembered, unit_files
from aerotrace.toolchain import compiler as cc_mod
from aerotrace.toolchain import git
from aerotrace.toolchain.compdb import SOURCE_EXTS, find_compdb, is_excluded
from aerotrace.toolchain.compiler import Command, Compiler, Diagnostic, Refused
from aerotrace.toolchain.unidiff import FileDiff

BUDGET_SECONDS = 60.0


@dataclass
class Report:
    compilers: list[str] = field(default_factory=list)  # version lines of the compilers that ran
    files: int = 0  # source files the change reaches
    variants: int = 0  # (file, build variant) pairs the change reaches
    answered: int = 0  # variants with an answer from the compiler
    errors: list[tuple[Diagnostic, str, bool]] = field(default_factory=list)  # (error, compiler, sure)
    unanswered: dict[str, list[str]] = field(default_factory=dict)  # reason -> files
    dropped: list[str] = field(default_factory=list)  # flags left out that could change an answer


@dataclass
class _Change:
    """The change as two sets of file texts to show the compiler (the rest is read from disk)."""

    after: dict[str, str]
    before: dict[str, str]
    touched: set[str]
    created: set[str]
    gone: set[str]  # files that no longer exist after the change
    hidden: set[str]  # patch mode: gone, but still on disk, where the compiler would find them


def _read_change(root: Path, diffs: list[FileDiff], mode: str, sha: str | None) -> _Change:
    """Raises Refused when a changed file can't be read: with a part of the change missing, the errors would
    not be about the change."""
    touched = {p for fd in diffs for p in (fd.old_path, fd.new_path) if p}
    created = {fd.new_path for fd in diffs if fd.new_path and fd.old_path is None}
    kept = {fd.new_path for fd in diffs if fd.new_path}
    gone = {fd.old_path for fd in diffs if fd.old_path} - kept
    if mode == "git":  # the change is on disk
        before = {}
        for fd in diffs:  # every changed file, also the ones that are not C or C++ (a .def or .inc)
            if fd.old_path and not fd.binary and sha is not None:
                text = git.show(root, sha, fd.old_path)
                if text is None:
                    raise Refused(f"the old version of {fd.old_path} could not be read")
                before[fd.old_path] = text
        return _Change({}, before, touched, created, gone, set())
    after = {}
    for fd in diffs:
        if fd.new_path is None:
            continue
        text = None if fd.binary else diff.patched_text(root, fd)
        if text is None:
            raise Refused(f"the patch could not be applied to {fd.new_path}")
        after[fd.new_path] = text
    return _Change(after, {}, touched, created, gone, gone)


def _is_source(rel: str) -> bool:
    return Path(rel).suffix.lower() in SOURCE_EXTS


def _reached(
    commands: list[Command], change: _Change, deps: dict[str, frozenset[str] | None], broken: set[str]
) -> list[Command]:
    """The sources the change can reach: edited, including an edited file, or with unknown includes (not
    parsed; or parsed with errors when a file was removed, as its include is then no longer recorded).
    Edited sources come first, so a short budget is spent on them."""
    out = []
    for c in commands:
        if c.rel in change.gone:
            continue
        reads = deps.get(c.rel)
        if (
            reads is None
            or c.rel in change.touched
            or reads & change.touched
            or (change.gone and c.rel in broken)
        ):
            out.append(c)
    return sorted(out, key=lambda c: c.rel not in change.touched)


def _known_includes(
    commands: list[Command], change: _Change, root: Path, excludes: list[str]
) -> dict[str, frozenset[str] | None]:
    """What each source includes, or None when the index can't tell for this change. The index read the first
    build variant only and leaves out excluded files, so when an included file changed, a source with several
    variants (another `#if` may include it), or any source when the file is excluded, is not known."""
    others = [t for t in change.touched if not _is_source(t)]
    if any(is_excluded(t, excludes) for t in others):
        return {}
    variants = Counter(c.rel for c in commands)
    known = unit_files(root)
    return {r: None if others and variants[r] > 1 else f for r, f in known.items()}


_PLACE = re.compile(r":\d+:\d+")


def _same(d: Diagnostic) -> tuple[str, str]:
    """An error without line numbers: some texts name a place (`unnamed struct at a.c:12:3`) that moves."""
    return d.file, _PLACE.sub("", d.text)


def ask(
    conn: sqlite3.Connection,
    root: Path,
    diffs: list[FileDiff],
    *,
    mode: str,
    sha: str | None,
    build_dir: Path | None = None,
    budget: float = BUDGET_SECONDS,
) -> Report:
    """`sha`: git mode, the commit the change is compared with. `budget`: seconds for all files (0 = no limit)."""
    root = Path(os.path.realpath(root))
    rep = Report()
    db = find_compdb(root, build_dir)
    if db is None:
        rep.unanswered["there is no compile_commands.json, so the real build flags are not known"] = []
        return rep
    try:
        change = _read_change(root, diffs, mode, sha)
    except Refused as e:
        rep.unanswered[str(e)] = []
        return rep
    broken = {r["path"] for r in conn.execute("SELECT path FROM files WHERE is_unit = 1 AND error_count > 0")}
    commands = cc_mod.load_commands(db, root, [])
    deps = _known_includes(commands, change, root, remembered(root)[1])
    todo = _reached(commands, change, deps, broken)
    rep.files, rep.variants = len({c.rel for c in todo}), len(todo)
    if not todo:
        rep.unanswered["no source file in compile_commands.json uses the changed files"] = []
        return rep
    rep.dropped = sorted({f for c in todo for f in c.dropped})
    deadline = time.monotonic() + budget if budget > 0 else float("inf")
    new_files = {r for r in change.after if not (root / r).exists()}

    with tempfile.TemporaryDirectory(prefix="aerotrace-") as temp:
        tmp = Path(os.path.realpath(temp))
        env = cc_mod.environment(root, str(tmp))
        overlays = {
            side: cc_mod.write_overlay(root, files, tmp / side) if files else None
            for side, files in (("after", change.after), ("before", change.before))
        }
        found: dict[str, Compiler | Refused] = {}
        for name in sorted({c.driver for c in todo}):
            try:
                found[name] = cc_mod.find_compiler(name, root, str(tmp))
            except Refused as e:
                found[name] = e

        def one(c: Command) -> tuple[list[tuple[Diagnostic, bool]], str | None, bool]:
            """(new errors, why there is no full answer, whether the compiler gave an answer)"""
            cc = found[c.driver]
            if isinstance(cc, Refused):
                return [], str(cc), False
            reads = deps.get(c.rel)
            hidden = {h for h in change.hidden if not _is_source(h) and (reads is None or h in reads)}
            if hidden:
                return [], f"the patch removes {min(hidden)}, which is still on disk", False

            def needed(files: dict[str, str]) -> set[str]:
                known = {f for f in files if reads is None or f in reads or f in new_files}
                return {f for f in known if not _is_source(f) or (reads is not None and f in reads)}

            def compiled(side: str, files: dict[str, str]) -> cc_mod.Compiled:
                return cc_mod.compile_check(cc, c, root, env, files, overlays[side], needed(files), deadline)

            try:
                now = compiled("after", change.after)
            except Refused as e:
                return [], str(e), False
            if now.ok:
                return [], None, True
            if c.rel in change.created:  # a new source file: it had no "before"
                return [(d, True) for d in now.errors], None, True
            try:
                old = compiled("before", change.before)
            except Refused:
                # it does not compile now; whether it did before is not known, so the break is not sure
                return [(d, False) for d in now.errors], None, True
            left = Counter(_same(d) for d in old.errors)
            fresh = []
            for d in now.errors:
                if left[_same(d)] > 0:
                    left[_same(d)] -= 1
                else:
                    fresh.append((d, True))
            why = (
                None
                if old.ok
                else "it did not compile before this change either, so a new error may be hidden"
            )
            return fresh, why, True

        with ThreadPoolExecutor(max_workers=os.cpu_count() or 1) as pool:
            results = list(pool.map(one, todo))

    seen: dict[Diagnostic, tuple[str, bool]] = {}
    for c, (errors, why, answered) in zip(todo, results, strict=True):
        rep.answered += answered
        if why is not None:
            files = rep.unanswered.setdefault(why, [])
            if c.rel not in files:
                files.append(c.rel)
        for d, sure in errors:
            seen[d] = (c.driver, sure or seen.get(d, ("", False))[1])
    rep.errors = [(d, *seen[d]) for d in sorted(seen, key=lambda d: (d.file, d.line, d.text))]
    rep.unanswered = {k: sorted(rep.unanswered[k]) for k in sorted(rep.unanswered)}
    rep.compilers = sorted({f"{v.name}: {v.version}" for v in found.values() if isinstance(v, Compiler)})
    return rep
