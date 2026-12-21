const crypto = require('crypto');
const fs = require('fs');
const path = require('path');

// Stop hook: append this turn's exchange (user prompt + assistant reply) to a
// daily transcript file in the central project context store at
//   ~/.claude/projects/<encoded-repo-anchor>/context/transcripts/
// Auto-created on demand — every project captures by default; no opt-in required.
//
// 2026-08-20: was assistant-only, first 500 chars. Measured against one real
// session: 5,740 of 70,642 chars kept (8%) and 0% of the user side — so the
// nightly distill rebuilt memory from a skeleton containing none of the user's
// own decisions. Both roles now, with a bigger slice.

// Per-message cap. Transcripts feed backfill-daily-logs.sh and the L3 index, so
// they need to be readable, not complete — the raw .jsonl is the complete record,
// until Claude Code prunes it at ~30 days.
// ponytail: flat per-message cap, no per-day budget. A very long day grows the
// file linearly; add a daily cap if the L3 index starts feeling it.
const MAX_CHARS = 1500;

// Harness chatter, not conversation: local-command echoes and injected context.
// Distilling these yields a daily log of "unclear" — learned the same day from
// cron/jsonl-to-transcript.py, whose first extraction was 100% /model noise.
const NOISE = [
  '<system-reminder>', '<command-name>', '<command-message>', '<command-args>',
  '<local-command-stdout>', '<local-command-caveat>', '<user-prompt-submit-hook>',
];

let raw = '';
try { raw = fs.readFileSync(0, 'utf8'); } catch { process.exit(0); }

let input;
try { input = JSON.parse(raw); } catch { process.exit(0); }

const cwd = input.cwd || process.env.CLAUDE_PROJECT_DIR || '.';

// Private sessions use the provider's history. Do not import their turns into
// persistent project memory, even if the final event reports a different cwd.
const { storeDir, LAYOUT, isUnder } = require('./project-store.js');
if (typeof input.session_id === 'string' && input.session_id) {
  const sessionKey = crypto.createHash('sha256').update(input.session_id).digest('hex').slice(0, 24);
  const marker = path.join(LAYOUT.state, 'private-sessions', `${sessionKey}.json`);
  try {
    fs.statSync(marker);
    process.exit(0);
  } catch (e) {
    if (e && e.code !== 'ENOENT') process.exit(0);
  }
}
if (fs.existsSync(LAYOUT.config)) {
  try {
    const cfg = JSON.parse(fs.readFileSync(LAYOUT.config, 'utf8'));
    if (cfg.automatic_private_workspace_root) {
      const root = path.resolve(cfg.automatic_private_workspace_root.replace(/^~\//, require('os').homedir() + '/'));
      const realRoot = fs.existsSync(root) ? fs.realpathSync(root) : root;
      const lexicalCwd = path.resolve(cwd);
      const markers = Object.entries(cfg.automatic_private_environment || {});
      if (markers.some(([key, value]) => process.env[key] === value)
          || isUnder(lexicalCwd, root)
          || isUnder(lexicalCwd, realRoot)
          || isUnder(fs.realpathSync(cwd), realRoot)) process.exit(0);
    }
  } catch { process.exit(0); }
}

const transcriptPath = input.transcript_path;
if (!transcriptPath || !fs.existsSync(transcriptPath)) process.exit(0);

// content is either a plain string or an array of blocks; only `text` blocks are
// conversation (tool_use / tool_result / thinking are not).
const extractText = (content) => {
  if (typeof content === 'string') return content.trim();
  if (!Array.isArray(content)) return '';
  return content
    .filter(c => c && c.type === 'text' && c.text)
    .map(c => c.text)
    .join('\n')
    .trim();
};

const isNoise = (t) => NOISE.some(p => t.startsWith(p));

// Walk backwards: the assistant reply comes first, then the user prompt that
// triggered it — so requiring the assistant before accepting a user message
// pairs each prompt with its own reply.
let lastAssistant = '';
let lastUser = '';
// Which skills this turn actually loaded. The `Skill` tool_use is the only exact
// record of that, and it lives in the raw .jsonl, which Claude Code prunes at
// ~30 days (measured 2026-09-07: oldest .jsonl on disk was exactly 31 days old,
// while curated memory still had July). The transcript is not pruned, so the
// name is carried across. Harvested inside the same backward walk, which stops
// at the prompt that opened the turn — so these are this turn's skills.
// ponytail: names only, no args. Direct reads of skills/<x>/... are NOT captured
// and are the more common route; add them if the usage numbers need that arm.
const skills = [];
try {
  const lines = fs.readFileSync(transcriptPath, 'utf8').split('\n').filter(Boolean);
  for (let i = lines.length - 1; i >= 0 && !(lastAssistant && lastUser); i--) {
    let ev;
    try { ev = JSON.parse(lines[i]); } catch { continue; }
    if (ev.isSidechain || !ev.message) continue;
    if (ev.type === 'assistant' && Array.isArray(ev.message.content)) {
      for (let j = ev.message.content.length - 1; j >= 0; j--) {
        const c = ev.message.content[j];
        if (c && c.type === 'tool_use' && c.name === 'Skill' && c.input && c.input.skill) {
          skills.push(c.input.skill);
        }
      }
    }
    const role = ev.message.role;
    const text = extractText(ev.message.content);
    if (!text || isNoise(text)) continue;
    if (ev.type === 'assistant' && role === 'assistant' && !lastAssistant) lastAssistant = text;
    else if (ev.type === 'user' && role === 'user' && !lastUser && lastAssistant) lastUser = text;
  }
} catch { process.exit(0); }

if (!lastAssistant) process.exit(0);

// Same anchor as the SessionStart snapshot — the repo, not the cwd (see project-store.js).
// Both hooks must land in the same store or the Stop hook writes transcripts the
// next SessionStart will never read.
const { dir: projectDir } = storeDir(cwd, transcriptPath);

const dir = path.join(projectDir, 'context', 'transcripts');
// LOCAL date, like every other component (memory_core snapshot, daily-log-nudge,
// jsonl-to-transcript). toISOString() is UTC: west of Greenwich an evening
// session landed in TOMORROW's transcript, and backfill distilled it into the
// wrong day's log.
const z = (n) => String(n).padStart(2, '0');
const now = new Date();
const today = `${now.getFullYear()}-${z(now.getMonth() + 1)}-${z(now.getDate())}`;
const file = path.join(dir, `${today}.md`);

try {
  fs.mkdirSync(dir, { recursive: true });
  const clip = (s) => s.slice(0, MAX_CHARS).replace(/\n{3,}/g, '\n\n');
  const timestamp = new Date().toTimeString().slice(0, 8);
  let out = `\n## ${timestamp}\n`;
  if (lastUser) out += `**user:** ${clip(lastUser)}\n\n`;
  out += `**assistant:** ${clip(lastAssistant)}\n`;
  // Walked backwards, so reverse for chronological order; dedupe keeps a skill
  // invoked twice in one turn from reading as two distinct uses.
  const used = [...new Set(skills.reverse())];
  if (used.length) out += `\n**skills:** ${used.join(', ')}\n`;
  fs.appendFileSync(file, out);
} catch {
  // Fire and forget — don't break the session.
}
