#!/usr/bin/env python3
"""Merge the split per-project memory stores under ~/.claude/projects/.

Until the hooks were fixed, memory-inject.js and transcript-capture.js encoded the
project path with [/\\.: ] -> '-', which preserves '_'. Claude Code itself maps
every character outside [A-Za-z0-9-] to '-'. So every project whose path held an
underscore (my_repos/, criacao_nfs, GRUPO_EXEMPLO, ...) ended up with two
stores: the hooks read and wrote one, agents wrote the other.

This moves each mis-encoded store into the directory Claude Code actually uses.

    ./merge-project-stores.py            # dry run, prints the plan
    ./merge-project-stores.py --apply    # perform the moves

Second job (2026-08-21): collapse per-subdirectory stores into their repo store.
Until the hooks anchored the store to the git repo root, a session started in
.../sap-api/3-Queue/AcademicQueue got its own memory, invisible to a session at
the repo root. --collapse finds those and folds them back:

    ./merge-project-stores.py --collapse --anchor ~/repos/app [--anchor ...]   # dry run
    ./merge-project-stores.py --collapse --anchor ~/repos/app --apply
    ./merge-project-stores.py --collisions   # read-only: stores holding 2+ anchors

Anchors are the directories passed with --anchor (repeatable), each taken to its
git root. Subdirectory stores are matched by walking the real
subtree and encoding each directory, so a sibling repo whose name merely starts
with the anchor's name is never swallowed. Stores whose directory no longer
exists fall back to a name-prefix match and are flagged for review.

Files that exist on both sides with identical bytes are dropped from the source.
Files that exist on both sides with *different* bytes are left untouched and
reported as collisions; the script exits non-zero so they get resolved by hand
rather than silently overwritten.

--collisions answers a different question, and it is the one the .anchor marker
in memory-inject.js CANNOT answer for old stores: encode() is many-to-one, so two
different repos can share one store and mix their memory. The marker only records
the anchor from its first session onward, which means damage already on disk stays
invisible — a store created before the marker existed simply adopts whichever
anchor opens it next. This finds those, by reading the `cwd` that Claude Code
records in every .jsonl session file and resolving each one through
project-store.js, the only authority on where a store lives. Many cwds per store
is NORMAL (sessions started in subdirectories all anchor to one repo); two
distinct ANCHORS is the collision.

It only reports. A mixed store cannot be split automatically: transcripts and
daily logs are datable, but MEMORY.md interleaves both projects and only a human
can say which fact belongs to which.

Python rather than bash: these directory names begin with '-', which most shell
tools parse as option flags.
"""

import argparse
import filecmp
import json
import os
import re
import shutil
import subprocess
import sys

PROJECTS = os.path.expanduser("~/.claude/projects")
PROJECT_STORE_JS = os.path.expanduser("~/.claude/hooks/project-store.js")


def encode(name: str) -> str:
    """Claude Code's project-dir encoding, applied to an already-encoded name.

    Idempotent: names it already produced are returned unchanged.
    """
    return re.sub(r"[^a-zA-Z0-9-]", "-", name)


def relfiles(root: str, only: str = ""):
    for dirpath, _, names in os.walk(root):
        for n in names:
            full = os.path.join(dirpath, n)
            rel = os.path.relpath(full, root)
            if only and not rel.startswith(only + os.sep):
                continue
            yield rel, full


def prune_empty(root: str) -> None:
    for dirpath, _, _ in sorted(os.walk(root), reverse=True):
        try:
            os.rmdir(dirpath)
        except OSError:
            pass


def merge(name: str, target: str, apply: bool, note: str = "", only: str = "") -> tuple:
    """Move store `name` into store `target`. Returns (moved, identical, collisions).

    `only` restricts the move to a subtree — collapse passes "context" so Claude
    Code's own <session>.jsonl files stay where the harness put them.
    """
    src = os.path.join(PROJECTS, name)
    dst = os.path.join(PROJECTS, target)
    moved = identical = collisions = 0

    print(f"\n{name}\n  -> {target}"
          f"  [target {'exists' if os.path.isdir(dst) else 'new'}]{note}")

    for rel, srcfile in sorted(relfiles(src, only)):
        dstfile = os.path.join(dst, rel)

        if not os.path.exists(dstfile):
            print(f"  move       {rel}")
            moved += 1
            if apply:
                os.makedirs(os.path.dirname(dstfile), exist_ok=True)
                shutil.move(srcfile, dstfile)
        elif filecmp.cmp(srcfile, dstfile, shallow=False):
            print(f"  identical  {rel}  (drop source)")
            identical += 1
            if apply:
                os.remove(srcfile)
        elif rel.startswith(os.path.join("context", "transcripts") + os.sep):
            # Transcripts are append-only day files: two stores holding the same
            # day means two sessions, not a conflict. Concatenate, don't ask.
            print(f"  append     {rel}  (same day in both stores)")
            moved += 1
            if apply:
                with open(dstfile, "a", encoding="utf-8") as out:
                    out.write(f"\n<!-- merged from {name} -->\n")
                    out.write(open(srcfile, encoding="utf-8").read())
                os.remove(srcfile)
        else:
            print(f"  COLLISION  {rel}  (differs; left in place)")
            collisions += 1

    if apply:
        prune_empty(src)
        if os.path.isdir(src):
            print(f"  source kept: {name} (still has files)")
    return moved, identical, collisions


def git_root(path_: str) -> str:
    try:
        out = subprocess.run(["git", "-C", path_, "rev-parse", "--show-toplevel"],
                             capture_output=True, text=True, timeout=30)
        return out.stdout.strip() if out.returncode == 0 else ""
    except Exception:
        return ""


def anchors_from(dirs) -> dict:
    """{encoded anchor name: real anchor path} — one per --anchor directory."""
    out = {}
    for d in dirs:
        path_ = os.path.abspath(os.path.expanduser(d))
        root = git_root(path_) or path_
        out[encode(root)] = root
    return out


SKIP_DIRS = {".git", "node_modules", "bin", "obj", ".vs", "dist", "__pycache__", ".venv"}


def subdir_names(root: str, max_depth: int = 5):
    """Encoded names of every directory under `root` — the stores that a session
    started there would have created before the anchor fix."""
    base_depth = root.rstrip(os.sep).count(os.sep)
    for dirpath, dirnames, _ in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        if dirpath.count(os.sep) - base_depth >= max_depth:
            dirnames[:] = []
        for d in dirnames:
            yield encode(os.path.join(dirpath, d))


def collapse_plan(dirs) -> list:
    """[(store, anchor_store, note)] for stores that are subdirectories of a repo."""
    anchors = anchors_from(dirs)
    stores = {n for n in os.listdir(PROJECTS) if os.path.isdir(os.path.join(PROJECTS, n))}
    plan, claimed = [], set()

    for enc, root in sorted(anchors.items()):
        for name in subdir_names(root):
            if name in stores and name != enc and name not in claimed:
                claimed.add(name)
                plan.append((name, enc, ""))

    # Stores whose directory is gone can't be walked to; fall back to the name
    # prefix. Flagged, because a sibling repo can share the prefix.
    for name in sorted(stores - claimed):
        best = max((a for a in anchors if name.startswith(a + "-")), key=len, default="")
        if best:
            plan.append((name, best, "  [path gone — matched by name prefix, review]"))
    return plan


def cwds_in(store: str):
    """Distinct `cwd`s in this dir's session files, plus a count of read errors.

    Errors are counted, never swallowed into silence: a directory that could not
    be read is missing evidence, and missing evidence must not read as proof of
    cleanliness.
    """
    out, errors = set(), 0
    try:
        entries = list(os.scandir(store))
    except OSError:
        return out, 1
    for entry in entries:
        try:
            if not (entry.is_file() and entry.name.endswith(".jsonl")):
                continue
            with open(entry.path, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    try:
                        c = json.loads(line).get("cwd")
                    except (json.JSONDecodeError, AttributeError):
                        continue
                    if c:
                        out.add(c)
        except OSError:
            errors += 1
    return out, errors


def anchor_of(cwd: str, cache: dict) -> str:
    """Resolve a cwd to its anchor via project-store.js — the single authority.

    Reimplementing the pin -> git-root -> cwd ladder here would rot apart from it.
    A cwd that no longer exists resolves by today's rules, so a deleted directory
    is reported under its raw path rather than silently folded into something else.
    """
    if cwd in cache:
        return cache[cwd]
    # Always via `node`: project-store.js carries no shebang, so exec'ing it
    # directly raises PermissionError, and an except that swallows it would fall
    # back to the raw cwd — making every SUBDIRECTORY look like its own anchor
    # and reporting a dozen collisions that do not exist. (It did. 2026-09-20.)
    try:
        r = subprocess.run(["node", PROJECT_STORE_JS, "--resolve", cwd, "--json"],
                           capture_output=True, text=True, timeout=10)
        cache[cwd] = json.loads(r.stdout)["anchor"]["dir"]
    except Exception:
        # Unresolvable. Return None rather than guessing: an unresolved cwd is
        # NOT evidence of a second project, and counting it as one is what
        # produced twelve false collisions before.
        cache[cwd] = None
    return cache[cwd]


def report_collisions() -> int:
    """Group every session's ANCHOR by the store its encoding maps to.

    The subtlety that makes the obvious version wrong: a .jsonl file lives in a
    directory named after the session's CWD, but the memory store is named after
    its ANCHOR — storeDir() only takes dirname(transcript_path) when the anchor
    IS the cwd. So a session in a subdirectory keeps its .jsonl under the subdir's
    name while its memory lives under the repo root's. Reading each directory in
    isolation therefore answers the wrong question, and a mid-session `cd` (which
    Claude Code records as a new cwd) makes it answer it loudly: it reported
    the home directory and its .claude subfolder as a collision although
    the two encode differently and never shared a store.

    So: collect anchors from every .jsonl anywhere, map each through encode(),
    and a store holding two distinct anchors is the real thing.
    """
    cache, by_store, unresolved = {}, {}, []
    scanned = errors = 0
    have_memory, session_evidence = set(), set()
    for name in sorted(os.listdir(PROJECTS)):
        store = os.path.join(PROJECTS, name)
        if not os.path.isdir(store):
            continue
        scanned += 1
        if os.path.isdir(os.path.join(store, "context")):
            have_memory.add(name)
        cwds, errs = cwds_in(store)
        errors += errs
        for c in sorted(cwds):
            a = anchor_of(c, cache)
            if a is None:
                unresolved.append(c)
            else:
                by_store.setdefault(encode(a), {}).setdefault(a, c)
                # Only SESSION data proves we enumerated a store's anchors. A
                # marker cannot: two colliding projects share ONE store dir and so
                # ONE .anchor, meaning a marker alone can never reveal the second
                # anchor. Counting it as coverage would mark such a store "checked"
                # while half of it is unknown — the false-clean bug again. Every
                # resolved anchor counts: a session that changed cwd across repos
                # is evidence for each store it touched.
                session_evidence.add(encode(a))
        # The .anchor marker is evidence too, and it outlives the .jsonl files
        # that Claude Code prunes at ~30 days.
        try:
            with open(os.path.join(store, "context", ".anchor"), encoding="utf-8") as fh:
                rec = fh.read().rstrip("\n")
            if rec:
                by_store.setdefault(encode(rec), {}).setdefault(rec, "(.anchor)")
        except FileNotFoundError:
            pass
        except OSError:
            errors += 1  # an unreadable marker is missing evidence, not a clean store

    hits = 0
    for store_name, anchors in sorted(by_store.items()):
        if len(anchors) < 2:
            continue
        hits += 1
        print(f"\nCOLLISION  {store_name}")
        mark_path = os.path.join(PROJECTS, store_name, "context", ".anchor")
        recorded = ""
        try:
            with open(mark_path, encoding="utf-8") as fh:
                recorded = fh.read().rstrip("\n")
        except OSError:
            pass
        for a in sorted(anchors):
            tag = "   <- recorded in .anchor" if a == recorded else ""
            print(f"  anchor   {a}{tag}")
        print("  Their memory is mixed. Pin them if they are one project, or rename")
        print("  one directory so the encodings differ. Do not split the store by hand")
        print("  without deciding which facts in MEMORY.md belong to which project.")

    if unresolved:
        print(f"\n{len(unresolved)} cwd(s) could not be resolved and were not counted:")
        for c in sorted(set(unresolved))[:10]:
            print(f"  {c}")

    # A store with memory but no evidence is UNCHECKED, not clean. Claude Code
    # prunes .jsonl at ~30 days, so an old store contributes nothing to the scan
    # and would otherwise be counted as proof of cleanliness (Codex stop-review,
    # 2026-09-20). Say what was actually established, and nothing more.
    unchecked = sorted(have_memory - session_evidence)
    print(f"\n{scanned} session dirs scanned, {len(by_store)} stores with evidence, "
          f"{hits} colliding")
    if unchecked:
        print(f"{len(unchecked)} store(s) with memory but NO session evidence — not checked:")
        for n in unchecked[:10]:
            print(f"  {n}")
        if len(unchecked) > 10:
            print(f"  ... and {len(unchecked) - 10} more")
    if errors:
        print(f"{errors} session file(s) or .anchor marker(s) could not be read.")
    if hits:
        return 1
    if unchecked or unresolved or errors:
        print("No collision found IN WHAT WAS CHECKED. Coverage is incomplete "
              "(see above), so this is not a clean bill of health.")
        return 0
    print("No store holds more than one anchor. Every store had evidence.")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="perform the moves")
    ap.add_argument("--collapse", action="store_true",
                    help="fold per-subdirectory stores into their repo store")
    ap.add_argument("--anchor", action="append", default=[], metavar="DIR",
                    help="with --collapse: a repo whose subdirectory stores are folded (repeatable)")
    ap.add_argument("--collisions", action="store_true",
                    help="read-only: report stores holding more than one anchor")
    args = ap.parse_args()
    if args.collisions and (args.collapse or args.apply):
        ap.error("--collisions is read-only and runs alone")
    if args.collapse != bool(args.anchor):
        ap.error("--collapse needs at least one --anchor DIR, and --anchor only works with it")
    for d in args.anchor:
        if not os.path.isdir(os.path.expanduser(d)):
            ap.error(f"--anchor: not a directory: {d}")

    if args.collisions:
        return report_collisions()

    moved = identical = collisions = 0

    if args.collapse:
        plan = collapse_plan(args.anchor)
        if not plan:
            print("No subdirectory stores found.")
            return 0
        for name, target, note in plan:
            m, i, c = merge(name, target, args.apply, note, only="context")
            moved, identical, collisions = moved + m, identical + i, collisions + c
    else:
        moved, identical, collisions = legacy_pass(args.apply)

    verb = "moved" if args.apply else "to move"
    print(f"\n{moved} {verb}, {identical} identical, {collisions} collisions")
    if collisions:
        print("Resolve collisions by hand, then re-run.", file=sys.stderr)
        return 1
    if not args.apply:
        print("Dry run. Re-run with --apply.")
    return 0


def legacy_pass(apply: bool) -> tuple:
    """The original job: re-encode stores written with the old [/\\.: ] regex."""
    moved = identical = collisions = 0
    for name in sorted(os.listdir(PROJECTS)):
        src = os.path.join(PROJECTS, name)
        target = encode(name)
        if target == name or not os.path.isdir(src):
            continue
        m, i, c = merge(name, target, apply)
        moved, identical, collisions = moved + m, identical + i, collisions + c
    return moved, identical, collisions


if __name__ == "__main__":
    sys.exit(main())
