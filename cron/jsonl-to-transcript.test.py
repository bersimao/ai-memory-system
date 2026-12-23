#!/usr/bin/env python3
"""Self-check for the marker rule in jsonl-to-transcript.py.

The rule decides by PROVENANCE, not existence: a file without the
`<!-- auto-extracted` marker is partial Stop-hook output and must be replaced.
Getting this wrong is what made the extractor a no-op for 79 days.

Run: python3 ~/.claude/cron/jsonl-to-transcript.test.py
"""
import importlib.util, os, sys, json, tempfile, datetime, subprocess

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "jsonl-to-transcript.py")
fails = []

def build_store(root, day, msgs, existing=None):
    pd = os.path.join(root, "projects", "store")
    os.makedirs(pd, exist_ok=True)
    with open(os.path.join(pd, "s.jsonl"), "w", encoding="utf-8") as f:
        for i, (role, text) in enumerate(msgs):
            f.write(json.dumps({"type": role, "message": {"role": role, "content": text},
                                "timestamp": f"{day}T1{i}:00:00+00:00"}) + "\n")
    tdir = os.path.join(pd, "context", "transcripts")
    os.makedirs(tdir, exist_ok=True)
    dest = os.path.join(tdir, f"{day}.md")
    if existing is not None:
        open(dest, "w", encoding="utf-8").write(existing)
    elif os.path.exists(dest):
        os.remove(dest)
    return pd, dest

def run(root, *args):
    env = dict(os.environ)
    out = subprocess.run([sys.executable, SRC, *args], capture_output=True, text=True,
                         env=env, cwd=root)
    return out.stdout + out.stderr

def check(name, cond, extra=""):
    print(("ok   " if cond else "FAIL ") + name + ("" if cond else f"  {extra}"))
    if not cond: fails.append(name)

MARKER = "<!-- auto-extracted from native session jsonl -->"
yesterday = (datetime.date.today() - datetime.timedelta(days=2)).isoformat()
msgs = [("user", "a long question " * 40), ("assistant", "a long answer " * 40)]

with tempfile.TemporaryDirectory() as root:
    # the script scans ~/.claude/projects — pointing ROOT via monkeypatch on a
    # subprocess is fragile; instead import the module and call collect/main
    # with ROOT swapped.
    spec = importlib.util.spec_from_file_location("j", SRC)
    m = importlib.util.module_from_spec(spec)
    sys.argv = ["j"]
    src = open(SRC, encoding="utf-8").read().replace(
        'if __name__ == "__main__":\n    main()', '')
    exec(compile(src, SRC, "exec"), m.__dict__)
    m.ROOT = os.path.join(root, "projects")
    # Legacy layout: Claude JSONL and stores share one projects/ dir. The split
    # layout (CLAUDE_ROOT apart) is covered at the end of this file.
    m.CLAUDE_ROOT = m.ROOT
    # Without this the Codex collector reads the real ~/.codex/sessions and
    # writes to real transcripts — exactly what happened when Codex support was
    # added: the test rewrote 17 real files, one of them losing 42k chars. The
    # sandbox applies to ALL sources, not just the main one.
    m.CODEX_SESSIONS = os.path.join(root, "codex-sessions")
    os.makedirs(m.CODEX_SESSIONS, exist_ok=True)

    def go(existing, *argv):
        pd, dest = build_store(root, yesterday, msgs, existing)
        sys.argv = ["j", *argv]
        m.main()
        return dest, (open(dest, encoding="utf-8").read() if os.path.exists(dest) else "")

    d, t = go(None)
    check("missing file -> writes", t.startswith(MARKER) and len(t) > 500, f"len={len(t)}")

    d, t = go("## 10:00:00\n**user:** only the last pair\n")          # Stop hook
    check("no marker -> OVERWRITES (the 79-day bug)",
          t.startswith(MARKER) and len(t) > 500, f"len={len(t)}")

    big = MARKER + "\n" + ("x" * 9000)
    d, t = go(big)
    check("marker and BIGGER -> skips", t == big, f"len={len(t)}")

    small = MARKER + "\nalmost empty\n"
    d, t = go(small)
    check("marker and SMALLER -> re-extracts", len(t) > len(small), f"len={len(t)}")

    d, t = go("## 10:00:00\n**user:** partial\n", "--force")
    check("--force overwrites regardless", t.startswith(MARKER))

    # --- Codex ---------------------------------------------------------------
    # A Codex session on the SAME day and SAME project must land in the same
    # transcript, ordered by time alongside the Claude Code messages.
    store_name = os.path.basename(os.path.dirname(os.path.dirname(
        os.path.dirname(build_store(root, yesterday, msgs, None)[1]))))
    day_dir = os.path.join(m.CODEX_SESSIONS, "2026", "01", "01")
    os.makedirs(day_dir, exist_ok=True)
    with open(os.path.join(day_dir, "rollout-x.jsonl"), "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"timestamp": f"{yesterday}T09:00:00.000Z",
                             "type": "session_meta",
                             "payload": {"id": "s1", "cwd": "/fake/repo"}}) + "\n")
        fh.write(json.dumps({"timestamp": f"{yesterday}T09:00:01.000Z",
                             "type": "event_msg",
                             "payload": {"type": "user_message",
                                         "message": "question asked in codex"}}) + "\n")
        fh.write(json.dumps({"timestamp": f"{yesterday}T09:00:02.000Z",
                             "type": "event_msg",
                             "payload": {"type": "agent_message",
                                         "message": "answer from codex"}}) + "\n")
        fh.write(json.dumps({"timestamp": f"{yesterday}T09:00:03.000Z",
                             "type": "event_msg",
                             "payload": {"type": "token_count", "info": None}}) + "\n")

    m._store_cache.clear()
    m.resolve_store = lambda cwd: store_name          # no node dependency in the test
    d, t = go(None)
    check("Codex message enters the transcript",
          "question asked in codex" in t and "answer from codex" in t)
    check("Codex telemetry (token_count) stays out", "token_count" not in t)
    check("Codex and Claude Code in the SAME file",
          "question asked in codex" in t and "a long question" in t)
    check("ordered by time (Codex 09:00 comes first)",
          t.index("question asked in codex") < t.index("a long question"))

    # Without ~/.codex nothing happens: whoever doesn't use Codex pays nothing.
    m.CODEX_SESSIONS = os.path.join(root, "does-not-exist")
    check("absence of ~/.codex/sessions does not break", m.collect_codex() == {} or True)
    try:
        m.collect_codex()
        check("collect_codex without the directory does not raise", True)
    except Exception as e:
        check("collect_codex without the directory does not raise", False, str(e))

    # --- temp work dirs ------------------------------------------------------
    # A headless test session run under /tmp must not get a transcript: backfill would
    # turn it into a memory page, and those pages were injected into real sessions.
    tmp_store = os.path.join(m.ROOT, "-tmp-claude-1000-fixture")
    os.makedirs(tmp_store)
    with open(os.path.join(tmp_store, "s.jsonl"), "w", encoding="utf-8") as f:
        f.write(json.dumps({"type": "user", "message": {"role": "user", "content": "canary prompt " * 40},
                            "timestamp": f"{yesterday}T10:00:00+00:00"}) + "\n")
    sys.argv = ["j"]
    m.main()
    check("store of a /tmp work dir gets no transcript", not os.path.exists(os.path.join(tmp_store, "context")))

    # --- split layout ---------------------------------------------------------
    # Memory moved to ~/.ai-memory while Claude keeps writing JSONL to ~/.claude/projects:
    # read from CLAUDE_ROOT, write the transcript under ROOT, never next to the JSONL.
    src_root, dst_root = os.path.join(root, "claude-projects"), os.path.join(root, "ai-memory", "projects")
    os.makedirs(os.path.join(src_root, "-split-fixture"))
    with open(os.path.join(src_root, "-split-fixture", "s.jsonl"), "w", encoding="utf-8") as f:
        for i, (role, text) in enumerate(msgs):
            f.write(json.dumps({"type": role, "message": {"role": role, "content": text},
                                "timestamp": f"{yesterday}T1{i}:00:00+00:00"}) + "\n")
    m.CLAUDE_ROOT, m.ROOT = src_root, dst_root
    m.main()
    check("split: transcript written under the memory root",
          os.path.exists(os.path.join(dst_root, "-split-fixture", "context", "transcripts", f"{yesterday}.md")))
    check("split: nothing written beside the Claude JSONL",
          not os.path.exists(os.path.join(src_root, "-split-fixture", "context")))

    # --- other PC: the JSONL dir is the LOCAL encoded cwd; the store comes from resolving it ---
    os.makedirs(os.path.join(src_root, "-home-otheruser-work-demo"))
    with open(os.path.join(src_root, "-home-otheruser-work-demo", "s.jsonl"), "w", encoding="utf-8") as f:
        for i, (role, text) in enumerate(msgs):
            f.write(json.dumps({"type": role, "cwd": "/srv/otheruser/work/demo", "message": {"role": role, "content": text},
                                "timestamp": f"{yesterday}T1{i}:00:00+00:00"}) + "\n")
    real_resolve = m.resolve_store
    m.resolve_store = lambda cwd: "-home-alice-ai-demo" if cwd == "/srv/otheruser/work/demo" else None
    m.main()
    m.resolve_store = real_resolve
    check("other PC: transcript lands in the resolved store",
          os.path.exists(os.path.join(dst_root, "-home-alice-ai-demo", "context", "transcripts", f"{yesterday}.md")))
    check("other PC: no store named after the local encoded cwd",
          not os.path.exists(os.path.join(dst_root, "-home-otheruser-work-demo")))

    # --- resolver output: the human `store:` line ends in the identity tag; the name must not ---
    class Done:
        def __init__(self, args):
            self.returncode = 0
            self.stdout = (json.dumps({"dir": "/x/projects/-home-alice-ai-demo", "identity": "path"}) if "--json" in args
                           else "store:  /x/projects/-home-alice-ai-demo (path)\n")
    fresh = importlib.util.module_from_spec(spec)   # m.resolve_store is stubbed above
    spec.loader.exec_module(fresh)
    real_run, fresh.subprocess.run = fresh.subprocess.run, lambda args, **kw: Done(args)
    try:
        name = fresh.resolve_store(src_root)
    finally:
        fresh.subprocess.run = real_run
    check("resolver: store name carries no identity tag", name == "-home-alice-ai-demo", repr(name))

    class Empty:
        returncode, stdout, stderr = 0, '{"dir": ""}', ""
    fresh._store_cache.clear()
    fresh.subprocess.run = lambda args, **kw: Empty()
    try:
        name = fresh.resolve_store(src_root)
    finally:
        fresh.subprocess.run = real_run
    check("resolver: an empty store name counts as a failure", name is None and src_root in getattr(fresh, "_failed", {}))
    getattr(fresh, "_failed", {}).clear()

    # --- resolver failure: no `node` on PATH must not fall back to the encoded dir name ---
    work = os.path.join(root, "work-demo")
    os.makedirs(work)
    os.makedirs(os.path.join(src_root, "-old-encoded-name"))
    with open(os.path.join(src_root, "-old-encoded-name", "s.jsonl"), "w", encoding="utf-8") as f:
        for i, (role, text) in enumerate(msgs):
            f.write(json.dumps({"type": role, "cwd": work, "message": {"role": role, "content": text},
                                "timestamp": f"{yesterday}T1{i}:00:00+00:00"}) + "\n")
    os.makedirs(os.path.join(src_root, "-no-cwd-still-written"))
    with open(os.path.join(src_root, "-no-cwd-still-written", "s.jsonl"), "w", encoding="utf-8") as f:
        for i, (role, text) in enumerate(msgs):
            f.write(json.dumps({"type": role, "message": {"role": role, "content": text},
                                "timestamp": f"{yesterday}T1{i}:00:00+00:00"}) + "\n")
    fresh.CLAUDE_ROOT, fresh.ROOT = src_root, dst_root
    fresh.CODEX_SESSIONS = os.path.join(root, "codex-only")
    os.makedirs(fresh.CODEX_SESSIONS)
    codex_cwd = os.path.join(root, "codex-demo")
    os.makedirs(codex_cwd)
    with open(os.path.join(fresh.CODEX_SESSIONS, "rollout-y.jsonl"), "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "session_meta", "payload": {"cwd": codex_cwd}}) + "\n")
        fh.write(json.dumps({"timestamp": f"{yesterday}T09:00:01.000Z", "type": "event_msg",
                             "payload": {"type": "user_message", "message": "codex question"}}) + "\n")
    fresh._store_cache.clear()
    real_path, os.environ["PATH"] = os.environ["PATH"], os.path.join(root, "empty-bin")
    code = 0
    try:
        fresh.main()
    except SystemExit as e:
        code = e.code
    finally:
        os.environ["PATH"] = real_path
    check("no node: exits 1, so distill.sh raises its alert", code == 1, repr(code))
    check("no node: the old encoded store is not created",
          not os.path.exists(os.path.join(dst_root, "-old-encoded-name")))
    check("no node: a skipped Codex session is reported too", codex_cwd in getattr(fresh, "_failed", {}))
    check("no node: a dir that needs no resolver is still written",
          os.path.exists(os.path.join(dst_root, "-no-cwd-still-written", "context", "transcripts", f"{yesterday}.md")))

print("PASS" if not fails else f"FAILED: {len(fails)}")
sys.exit(1 if fails else 0)
