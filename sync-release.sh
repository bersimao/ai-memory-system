#!/usr/bin/env bash
# Sync the memory system from the live install (~/.claude) into this repo.
# cron/ is the exception: the scheduled jobs run from this checkout, so the repo
# is their source and they are listed in REPO_NATIVE, scanned but never copied.
#
# Why a script and not "copy the folder": ~/.claude also holds hundreds of
# files of per-client project memory and domain skills. Neither is part of
# the memory system and neither may reach a public repo. The manifest below is
# the release surface — nothing outside it ships, by construction.
#
# Why sync at all: two copies of the same file with no comparator diverge
# within a day of normal work.
#
#   ./sync-release.sh --check     show what differs (default)
#   ./sync-release.sh --from-home copy live -> repo
set -uo pipefail

DST="$(cd "$(dirname "$0")" && pwd)"

# The live install: CLAUDE_HOME when set, else the deployed code root named by the
# config key `code` (see docs/split-layout.md), else the classic ~/.claude.
# A deployed root is fed from this repo by its installer, so the direction is repo -> install
# and --from-home would copy an older deploy over newer repo commits: only --check runs there.
# The config file is found as memory_core.config_file() finds it; a relative value is
# ignored, like layout() does. An unreadable config aborts unless CLAUDE_HOME
# names the source: guessing could pick a stale one.
code=$(python3 -c '
import json, os, pathlib
p = os.environ.get("AI_MEMORY_CONFIG")
p = pathlib.Path(p).expanduser() if p else \
    pathlib.Path(os.environ.get("XDG_CONFIG_HOME") or pathlib.Path.home() / ".config") / "ai-memory" / "config.json"
c = json.loads(p.read_text()).get("code") if p.exists() or p.is_symlink() else None
c = pathlib.Path(c).expanduser() if isinstance(c, str) and c else None
if c and c.is_absolute(): print(c)
') || { [ -n "${CLAUDE_HOME:-}" ] && code= || {
  echo "sync-release: cannot read the code key of the ai-memory config.json; fix it or set CLAUDE_HOME" >&2; exit 2; }; }
if [ -n "${CLAUDE_HOME:-}" ]; then SRC="$CLAUDE_HOME"
elif [ -n "$code" ]; then SRC="$code"  # even if missing: never fall back to a stale ~/.claude
else SRC="$HOME/.claude"; fi
deployed=0  # by the path, however SRC was chosen
[ -n "$code" ] && { [ "$SRC" = "$code" ] || [ "$SRC" -ef "$code" ]; } && deployed=1

# The release surface copied from $SRC. With REPO_NATIVE and EXTRA_SCAN below, it
# is everything that ships: anything not listed does not.
MANIFEST=(
  hooks/memory-lifecycle.py
  hooks/memory-read.py
  scripts/memory_core.py
  scripts/memory_core.test.py
  scripts/memory-paths.py
  scripts/memory-layout.test.py
  scripts/memory-cli.py
  scripts/memory-maintain.py
  scripts/memory-save.py
  scripts/memory-save.test.py
  scripts/memory-search.py
  scripts/memory-doctor.py
  scripts/memory-import-codex.py
  scripts/memory-index.py
  hooks/transcript-capture.js
  hooks/capture-maintenance.js
  hooks/daily-log-nudge.js
  hooks/daily-log-nudge.test.js
  hooks/project-store.js
  hooks/project-store.test.js
  scripts/mem
  scripts/mem.test.sh
  scripts/skill-grep
  scripts/skill-grep.test.sh
  scripts/memory-semantic-daemon.py
  scripts/memory-semantic-daemon.test.py
  scripts/memory-weekly-check.py
  scripts/memory-weekly-check.test.py
  # The weekly check drives it; its cases and runs stay private (release decision 2026-09-20).
  scripts/mem-bench.py
  scripts/mem-bench.test.py
)

# Scheduled jobs: the timers run them from this checkout, so they are edited here
# and never copied from $SRC. They ship and are scanned like the rest; a leak in
# one is reported, not reverted, because there is no copy to restore it from.
REPO_NATIVE=(
  cron/curate.sh
  cron/curate-audit.test.sh
  cron/curate-gate.test.sh
  cron/split-memory.py
  cron/split-memory.test.py
  cron/distill.sh
  cron/distill.test.sh
  cron/backfill-daily-logs.sh
  cron/jsonl-to-transcript.py
  cron/jsonl-to-transcript.test.py
  cron/memory-index.sh
  cron/memory-index.test.sh
  cron/alert.sh
  cron/check-caps.sh
  cron/check-caps.test.sh
  cron/store-cap.sh
  cron/check-hooks.sh
)

# Repo-native files (they do not come from ~/.claude) the guard also scans.
EXTRA_SCAN=(install-memory.py configure-memory.py install-memory.test.py docs/memory-instructions.md docs/codex-support.md
            skills/memory-write/SKILL.md docs/assets/banner.svg)

mode="${1:---check}"
if [ "$deployed" = 1 ] && [ "$mode" = --from-home ]; then
  echo "sync-release: $SRC is deployed from this repo; --from-home is disabled (use --check)" >&2
  exit 2
fi
rc=0

for rel in "${MANIFEST[@]}"; do
  s="$SRC/$rel"; d="$DST/$rel"
  if [ ! -f "$s" ]; then
    printf 'MISSING at source %s\n' "$rel"; rc=1; continue
  fi
  case "$mode" in
    --check)
      if [ ! -f "$d" ]; then
        printf 'new              %s\n' "$rel"; rc=1
      elif ! cmp -s "$s" "$d"; then
        printf 'differs          %s\n' "$rel"; rc=1
      fi
      ;;
    --from-home)
      mkdir -p "$(dirname "$d")"
      cmp -s "$s" "$d" || { cp -p "$s" "$d"; printf 'copied           %s\n' "$rel"; }
      ;;
    *) echo "usage: $0 [--check|--from-home]" >&2; exit 2 ;;
  esac
done

for rel in "${REPO_NATIVE[@]}"; do
  [ -f "$DST/$rel" ] || { printf 'MISSING in repo   %s\n' "$rel"; rc=1; }
done

# Client data / personal path tripwire: the release must never carry either.
if [ "$mode" = --from-home ]; then
  echo
  # Any literal home path, plus whoever is running this — the tripwire must not
  # be tuned to one machine's username, or it stops catching the next person's.
  #
  # The pattern is assembled from fragments on purpose. Spelled out inline it
  # would contain "<slash>home<slash>" literally, so the guard would match its
  # own source and could never scan itself — and "the leak checker is the one
  # file nobody checks" is exactly how a username shipped here in the first
  # place. Assembled, no fragment is a whole match, so self-scanning is clean.
  me=$(id -un); h='/home'; u='/Users'; m='/mnt'
  pat="${h}/[A-Za-z0-9._-]+|${u}/[A-Za-z0-9._-]+|${m}/[a-z]${u}/[A-Za-z0-9._-]+|\b${me}\b"

  # Scan the ENTIRE release surface, this script included — not just the code
  # dirs. README and the example configs ship too, and can leak just as well.
  scan=()
  for rel in "${MANIFEST[@]}" "${REPO_NATIVE[@]}" "${EXTRA_SCAN[@]}" sync-release.sh sync-release.test.sh release.sh release.test.sh \
             install.sh install.test.sh README.md CLAUDE.md settings.example.json \
             data/memory.env.example .gitignore; do
    [ -f "$DST/$rel" ] && scan+=("$DST/$rel")
  done
  # Strip the legitimate "$HOME" occurrences from the LINE before matching,
  # instead of discarding the whole line containing them: with `grep -v`, a
  # leaking line only had to mention $HOME in passing to escape the guard.
  #
  # ponytail: `\b${me}\b` catches leaks outside a path (author line, e-mail),
  # but anyone with a generic username ("dev", "test") will see false
  # positives. Accepted on purpose: the guard aborts loudly and shows the
  # line, and a leak guard that errs loudly beats one that errs silently.
  bad=""
  for f in "${scan[@]}"; do
    hit=$(sed 's/\$HOME//g; s/${HOME}//g' "$f" | grep -nE "$pat" 2>/dev/null) || true
    [ -n "$hit" ] && bad="${bad}${bad:+$'\n'}$(printf '%s\n' "$hit" | sed "s|^|$f:|")"
  done
  # SECOND RULE, a different class of leak. The pattern above models a leak as
  # "text that identifies a machine or a person". It is blind to the other kind:
  # local POLICY prose. On 2026-09-01 a comment citing a section of the author's
  # personal instructions file shipped inside cron/backup-push.sh and scored ZERO
  # matches here — no absolute path, no username, nothing to match.
  #
  # This rule is DENY-BY-DEFAULT, and that is the whole design. The first attempt
  # keyed on syntax — "the config surface may appear in code, never in a comment" —
  # and was immediately incomplete: it anchored comments to the start of a line, so
  # `CUT_ALERT=30  # per <config>` slipped through, and it knew nothing about the
  # docstrings in the four shipped .py files. Enumerating comment syntaxes is the
  # same losing game as parsing shell to catch a push. So: shipped code may not
  # name the config surface AT ALL, in any syntax, and the few files that genuinely
  # operate on it are listed here by name where a reviewer can see them.
  #
  # docs/ and README.md are out of scope on purpose — telling the reader to edit
  # their own instructions file is what they are FOR.
  # Match by CO-OCCURRENCE on the line, not by path shape. Three misses killed the
  # path-shaped version, all the same mistake — modelling how the reference is
  # SPELLED:
  #   ${HOME}/.claude/CLAUDE.md         the brace form (the path tripwire below
  #                                     already strips both forms; this rule did not)
  #   "$HOME"/.claude/skills/...        quotes between the prefix and the slash
  #   path.join(home, '.claude', ...)   no "/.claude/" substring exists at all, and
  #                                     this is how all 8 shipped .js files build
  #                                     their paths — half the release, uncovered
  # So: a line that mentions the .claude root (or homedir()) AND names something on
  # the config surface. Spelling, quoting and separators stop mattering.
  # `.claude` alone: every config path goes through it, and the shipped .js files
  # name a `home` variable on the join line, not homedir(). An `|homedir`
  # alternative was here briefly and no probe could reach it — dead branch, removed
  # rather than left untested.
  ctx='[.]claude'
  cfgtok="CLAUDE[.]md|settings[.]json|['\"/](commands|skills|agents)['\"/]"
  # Files that genuinely OPERATE on the config surface, named where a reviewer sees
  # them. memory-index.sh was passing only BECAUSE of the quoting gap above —
  # closing the gap without listing it here would have aborted the real sync.
  CONFIG_OK=(cron/check-hooks.sh          # reads the settings file to verify hooks
             cron/memory-index.sh)     # indexes the skills' knowledge/references
  for f in "${scan[@]}"; do
    rel="${f#$DST/}"
    case "$rel" in hooks/*|cron/*|scripts/*) ;; *) continue ;; esac
    # Exact equality, not a grep: substring matching would silently exempt any
    # path that happened to contain an exempted one, and no fixture in the suite
    # would have shown it. Designed out rather than tested for.
    for okf in "${CONFIG_OK[@]}"; do [ "$rel" = "$okf" ] && continue 2; done
    hit=$(grep -nE "$ctx" "$f" 2>/dev/null | grep -E "$cfgtok") || true
    [ -n "$hit" ] && bad="${bad}${bad:+$'\n'}$(printf '%s\n' "$hit" | sed "s|^|$f:|")"
  done

  if [ -n "$bad" ]; then
    echo "ABORT: personal content reached the release:"; echo "$bad"
    # Revert, not just warn. The warning scrolls off screen and a later
    # `git add -A` commits the leak anyway — that is exactly how ephemeral
    # state entered this project's repos before. A contaminated file goes back
    # to its committed state.
    printf '%s\n' "$bad" | cut -d: -f1 | sort -u | while read -r f; do
      rel="${f#$DST/}"
      # The right question is "is this regenerable?", NOT "is this tracked?".
      # Tracked vs untracked was the wrong axis: as soon as README.md and this
      # script are committed they become tracked, and a `git checkout --`
      # would throw away EVERY uncommitted change in the file — not just the
      # leaking line. A MANIFEST file is a copy of $SRC and comes back for
      # free; a hand-written file comes back from nowhere.
      if printf '%s\n' "${MANIFEST[@]}" | grep -qxF "$rel"; then
        if git -C "$DST" ls-files --error-unmatch "$rel" >/dev/null 2>&1; then
          git -C "$DST" checkout -- "$rel" && echo "  reverted       $rel"
        else
          rm -f "$f" && echo "  removed        $rel"
        fi
      else
        echo "  NOT reverted   $rel (hand-written — fix it and run again)"
      fi
    done
    rc=1
  else
    echo "tripwire: no personal path or policy prose in the release ✔"
  fi
fi

[ "$mode" = --check ] && [ $rc -eq 0 ] && echo "repo up to date with $SRC ✔"
exit $rc
