#!/usr/bin/env bash
set -uo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
# The installer puts these scripts inside the memory root, so the script's own
# location IS the root. Without this export, an install at `--root /srv/mem`
# had every Python step fall back to ~/.claude. An explicit env still wins.
eval "$(python3 "$root/scripts/memory-paths.py" --sh)" || exit 1  # memory_core.layout(): one rule for every entry point
log="$AI_MEMORY_STATE/maintenance.log"
mkdir -p "$(dirname "$log")"
. "$root/cron/alert.sh"

BACKUP_PUSH="${AI_BACKUP_PUSH:-$root/cron/backup-push.sh}"
CODEX_GATE_CHECK="${AI_CODEX_GATE_CHECK:-$root/cron/check-codex-gate.sh}"

maintain() {
  date -Iseconds
  # Another PC may have pushed memory since: rebase before editing it (conflict = alert, no edit lost).
  if [ -x "$BACKUP_PUSH" ]; then "$BACKUP_PUSH" --memory-pull || true; fi
  bash "$root/cron/check-hooks.sh" || true
  bash "$root/cron/check-caps.sh" || true
  if [ -x "$CODEX_GATE_CHECK" ]; then "$CODEX_GATE_CHECK" || true; fi
  python3 "$root/cron/jsonl-to-transcript.py" || return 1
  python3 "$root/scripts/memory-maintain.py" backfill "$@" || return 1
  python3 "$root/scripts/memory-maintain.py" distill "$@" || return 1
}

# A failure must be loud and must not cost the backup. Until 2026-09-14 every step
# ended the whole script with `exit 1`, so one extractor parse error skipped
# backup-push silently for two nights. cron/distill.test.sh holds both guarantees.
rc=0
if maintain "$@" >>"$log" 2>&1; then
  alert_ok "MEMORY-MAINTENANCE ALERT" "daily maintenance completed"
else
  rc=1
  alert "MEMORY-MAINTENANCE ALERT" "daily maintenance failed - see $log"
fi

# Optional hook for a user's OWN backup job. The release does not ship one and the
# installer never creates it; it runs only if the user put an executable here.
if [ -x "$BACKUP_PUSH" ]; then "$BACKUP_PUSH" >>"$log" 2>&1 || true; fi
# The backup never masks a maintenance failure: cron/systemd see the real status.
exit "$rc"
