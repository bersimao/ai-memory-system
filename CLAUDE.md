# ai-memory-system — working in this repo

This repo holds the source of a cross-project memory system for Claude Code.
The system is described in `README.md`; this file is about **working on it**.

## The one rule that explains most of the design

An instruction in a prompt is not a guarantee. Every safety property here is
enforced by code that verifies and reverts, never by asking a model nicely:

- `scripts/memory_core.py` — validates revisions and preservation, journals full originals, and recovers interrupted writes.
- `cron/curate.sh` — relocates overflowing indexes verbatim; it does not perform model rewrites.
- the release generator — the maintainer's script that writes this repository
  from a private source repository. It refuses to write anything carrying an
  absolute home path, the user name or a config-surface reference, and refuses
  to overwrite code here that the source never had.

When you add a guarantee, add the check that fails when it breaks. Prose in a
prompt does not count.

## What ships and what doesn't: mechanism vs policy

A live `~/.claude` holds two things. Only one of them is this product.

- **Mechanism (ships)** — code that works on anyone's machine: `hooks/`, `cron/`,
  `scripts/`, `docs/`, `install.sh`. It *operates on* `context/`, `projects/` and
  `data/`: the paths are mechanism, the contents are the user's.
- **Policy (never ships)** — what one machine decides: `CLAUDE.md`, `commands/`,
  `skills/`, `agents/`, `settings.json`.

The boundary is the generator's allowlist, so anything unlisted is private by
default. `MANIFEST` at the root is its installable part: the files
`install-memory.py` copies. Note that shape is not membership: a hook with tests can still be pure
policy (a push-approval gate is a hook, and it is nobody else's business).

**The rule inside a shipped file:** shipped code (`hooks/`, `cron/`, `scripts/`)
may not name the config surface **at all, in any syntax**. The few files that
genuinely operate on it are listed by name in the generator's `CONFIG_OK`, where a
reviewer sees them — currently `cron/check-hooks.sh`, which reads the settings file
to verify the hooks are installed, and `cron/memory-index.sh`. `docs/` and `README.md` are out
of scope: telling the reader to edit their own instructions file is what they are
for.

Deny-by-default, and it took three tries to get there because each earlier version
modelled a **form** instead of suspecting the reference:

| attempt | modelled | what walked through |
|---|---|---|
| syntax | "config may appear in code, never in a comment" | trailing comments (anchored to line start), the docstrings in four shipped `.py` files |
| path shape | `(~\|$HOME)/.claude/<config>` | `${HOME}/…`, `"$HOME"/…`, and `path.join(home, '.claude', …)` — which is how all eight shipped `.js` files build paths, so half the release |
| co-occurrence | a line naming the store AND something on the config surface | *(current)* spelling, quoting and separators stop mattering |

Same lesson as the shell-parsing one: an enumerator has to recognise every form,
and there is always one more. Match on what the leak *is about*, not how it is
written, and let the few legitimate files prove themselves by name.

The current rule has two deliberate limits, both pinned by test cases so they
cannot be lost by accident: a **bare word** (`the store holds no commands`) is not
a reference, and a **bare filename with no store path** (`reads settings.json at
startup`) is not either. The cost is that `# per the user's settings.json` would
be missed — accepted, because the alternative fires on ordinary prose and a guard
that cries wolf gets switched off.

Why it needed its own check at all: the path tripwire models a leak as "text that
identifies a machine or a person". On 2026-09-01 a comment citing a section of the
author's personal instructions file shipped in `cron/backup-push.sh` and scored
**zero** matches — no absolute path, no username, nothing to match. Two classes of
leak, two checks. Neither catches a client name in prose, or policy that names
nothing ("push to main is fine here"); that is still a review question on every
generated release, not only when a file joins the allowlist: grep the incoming diffs,
test files included, for client and project names (one once arrived in a test
comment of a file already in the MANIFEST).

`CONFIG_OK` lists the files that legitimately operate on the config surface —
`cron/check-hooks.sh` (reads the settings file) and `cron/memory-index.sh`
(indexes the skills' knowledge dirs). Keep it short: a list that grows quietly
stops being a guard.

## Layout

```
hooks/    the SessionStart/Stop hooks (installed into ~/.claude/hooks/)
cron/     scheduled maintenance: curate, distill, backfill, tripwires
scripts/  mem (retrieval seam), memory-maintain.py (LLM extraction with quota handling)
docs/     retrieval-interface.md, model-agnostic.md
migration/  one-shot scripts for store layout changes, kept for reference
```

This repository is **generated**. The maintainer edits the code in a private
source repository; the release generator writes `hooks/`, `scripts/`, `cron/`,
`migration/`, the shared `docs/` pages and `MANIFEST` here, through a reviewed
pull request. Do not fix those files here: the next generation refuses to
overwrite a change the source never had, and a local pre-commit check refuses it
earlier. Port the change to the source, then generate.

Written by hand here, edit freely: `README.md`, `CLAUDE.md`, `docs/CHANGELOG.md`,
`docs/memory-instructions.md`, `docs/assets/`, the installer (`install.sh`,
`install-memory.py`, `configure-memory.py`), `release.sh` and
`skills/memory-write/`. The generator scans them for leaks too.

## Tests

Every non-trivial guard has one. Run them before committing:

```bash
bash cron/curate-audit.test.sh          # curator veto
python3 cron/split-memory.test.py       # split safety
python3 cron/jsonl-to-transcript.test.py
node hooks/project-store.test.js        # store anchoring
bash scripts/skill-grep.test.sh         # grep -> mem -> section listing
bash scripts/mem.test.sh                # weak-result retry warning
bash cron/check-caps.test.sh            # per-store cap override + stderr silence
node hooks/daily-log-nudge.test.js      # nudge: link hints, DST, emitted JSON
bash release.test.sh                    # CHANGELOG / tag / GitHub Release drift
```

Prefer mutation-testing a new case: break the guard on purpose and confirm the
test fails. A test that cannot fail is not a test.

### Green is not proof — ask what the assertion cannot see

The `.cap` feature shipped five defects past five green suites in one session
(2026-08-31). In every one the code was fine and the **assertion** was too weak
to observe the failure. The pattern is worth more than the individual bugs:

| The assertion looked at | What it could not see |
|---|---|
| exit code only | a cap of `0` reported as `2600/0`, indistinguishable from the default |
| stdout, stderr discarded | a failed redirection spamming the cron log on every store |
| the string after `$(cat)` | NUL bytes, already spliced away before the regex ran |
| `.sh` files only | versioned prose telling the agent the old number |
| the file as a whole | one *mention* reverted while another still satisfied the check |

So when a guard passes, ask **"what is this assertion structurally unable to
observe?"** — a channel it discards, a transformation upstream of it, a scope it
never enters. Then mutate *that*, not the case you already thought of. Twice
here a mutation "passed" because the test case was vacuous: `.cap=0` flags
everything so the exit code was identical either way, and `25 00` spliced into
exactly the default value it was supposed to prove had not been used.

Assert the *value*, not just pass/fail; capture stderr rather than discarding
it; validate bytes when text handling might transform them; and cover the prose
that instructs the agent, because that is enforcement too.

## Conventions

- Commit messages in pt-BR, semantic emoji prefix (`✨ feat:`, `🐛 fix:`,
  `🔒 security:`, `📚 docs:`). Say *why*, not just what — the reasoning is the
  part that is expensive to recover later.
- Comments explain the failure that motivated the code. Several of these files
  exist because something was silently lost once; keep that context.
- Character caps are measured in **characters, not bytes** — accented text
  inflates byte counts and produces false alarms.

## Releasing

A release is three copies of one thing: a `## vX.Y.Z — YYYY-MM-DD` section in
`docs/CHANGELOG.md`, an annotated git tag, and a GitHub Release. They drifted
once (2026-11-11: the CHANGELOG had dates and no versions, v0.4.0 was tagged with
no Release, the 2026-11-09 entry shipped with no tag), so `./release.sh` is the
only path. Never run `git tag` or `gh release create` by hand.

1. Work merges to `hmg` under `## Unreleased (on \`hmg\`)`.
2. Merge `hmg` into `main`, rename that heading to `## vX.Y.Z — <date it lands on main>`
   (minor for features or removals, patch for fixes only), commit, push `main`.
3. `./release.sh cut vX.Y.Z` — on clean `main` equal to `origin/main`; tags the
   section as an annotated tag. It does not push.
4. `git push origin vX.Y.Z` (prompted, like every push).
5. `./release.sh publish vX.Y.Z` — the Release, notes taken from the tagged
   section, with `--verify-tag` so gh can never create the tag itself. It ends
   with `./release.sh check`.

`./release.sh check` fails on any drift: a heading that is not a release or
`Unreleased`, a section with no tag, a tag with no section (v0.1.0 and v0.2.0
predate the CHANGELOG and are listed as exempt), a tag missing or different on
`origin`, a tag with no Release, or a "latest" Release that is not the highest
tag. `--offline` checks only the CHANGELOG against local tags. Run it whenever
you touch the CHANGELOG or a tag.
