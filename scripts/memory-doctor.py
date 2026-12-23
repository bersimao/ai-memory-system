#!/usr/bin/env python3
"""Read-only installation/corpus health. No network and no model invocation."""
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
from memory_core import Memory, CODE, VERSION, digest, json_read, read


def contexts(root):
    """The real context dirs, found without following links: (links met on the way, dirs).
    Everything below walks only these, so no check reads or lists through a symlink."""
    links, dirs, projects = [], [], root / 'projects'
    candidates = [root / 'context']
    # A linked projects/ puts every project page behind it: read_stored() hides ALL project memory.
    if projects.is_symlink():
        links.append(projects)
    elif projects.is_dir():
        for project in sorted(projects.iterdir()):
            if project.is_symlink():
                links.append(project)
            elif project.is_dir():
                candidates.append(project / 'context')
    for ctx in candidates:
        if ctx.is_symlink():
            links.append(ctx)
        elif ctx.is_dir():
            dirs.append(ctx)
    return links, dirs


def markdown(ctx):
    """Every file under a real context dir; os.walk does not descend into linked dirs."""
    for directory, _, files in os.walk(ctx):
        yield from (Path(directory) / name for name in files)


def symlinks(root):
    """Links inside the store: Memory.read_stored() skips them as if absent, so they surface here."""
    found, dirs = contexts(root)
    # Skill knowledge/ and references/ are search roots too. A linked skill (npx skills add
    # installs them as links) is fine until it carries documents the search would then drop.
    skills = Memory(root).sources / 'skills'
    if skills.is_symlink():
        found.append(skills)
    for skill in sorted(skills.iterdir()) if skills.is_dir() and not skills.is_symlink() else []:
        bases = [skill / kind for kind in ('knowledge', 'references')]
        if skill.is_symlink():
            if any(base.is_dir() for base in bases):  # a stat through the link, never a read
                found.append(skill)
            continue
        for base in bases:
            if base.is_symlink():
                found.append(base)
            elif base.is_dir():
                dirs.append(base)
    for ctx in dirs:
        for directory, subdirs, files in os.walk(ctx):
            found += [p for p in (Path(directory) / n for n in subdirs + files) if p.is_symlink()]
    return sorted(found)


# A page cut down to a "moved to X" note by hand: what a move without `mem move` leaves behind.
MOVED = re.compile(r'\b(?:moved|movido)\b', re.IGNORECASE)


def moved_stub(text):
    """True for a page whose body (headings aside) is at most two lines saying it moved, and where.
    Reported instead of orphan_page: the fix is `mem archive`, not a new index link."""
    body = [line for line in text.splitlines() if line.strip() and not line.lstrip().startswith('#')]
    joined = ' '.join(body)
    # It must also say where to: a path or link. "The database moved to PostgreSQL." is a note, not a stub.
    return 0 < len(body) <= 2 and bool(MOVED.search(joined)) and bool(re.search(r'\.md\b|\]\(|\S/\S|\bstore\b', joined))


def orphans(root):
    """Pages no index reaches: written, but no session will ever be led to them.
    Walks links from the index roots; checkpoints and daily logs don't count as links.
    Only pages Memory.stored() accepts: one behind a symlink is never read, and symlinks() reports it.
    topics/archive/ is unindexed on purpose (still searchable), so it is never an orphan."""
    memory = Memory(root)
    root = memory.root
    pages = set()
    for ctx in contexts(root)[1]:
        for p in markdown(ctx):
            parts = p.relative_to(ctx).parts
            if (p.suffix == '.md' and memory.stored(p) and 'archive' not in parts
                    and (len(parts) == 1 or parts[0] == 'topics')):
                pages.add(p)
    store = lambda p: p.relative_to(root).parts[:2] if p.relative_to(root).parts[0] == 'projects' else ('context',)
    # [[stem]] resolves in the linking page's own store, else global context/ — never another
    # project's, or an orphan there would count as reached and go unreported.
    by_stem = {}
    for page in pages:
        by_stem.setdefault((store(page), page.stem), []).append(page)
    seen = set()
    todo = [p for p in [root / 'context/USER.md', *(ctx / 'MEMORY.md' for ctx in contexts(root)[1])] if p in pages]
    while todo:
        page = todo.pop()
        if page in seen:
            continue
        seen.add(page)
        text = memory.read_stored(page) or ''
        todo += [q for q in ((page.parent / t).resolve() for t in re.findall(r'\]\(([^)#\s]+\.md)', text)) if q in pages]
        for stem in re.findall(r'\[\[([^\]|#]+)', text):
            todo += by_stem.get((store(page), stem.strip())) or by_stem.get((('context',), stem.strip()), [])
    return sorted(pages - seen)


def unadopted_private(memory):
    """(workspace, old store, new store exists) still under the pre-namespace name: private sessions no longer read them."""
    option = memory.config.get('automatic_private_workspace_root')
    parent = Path(option).expanduser() if option else None
    for path in sorted(parent.iterdir()) if parent and parent.is_dir() else []:
        try:
            workspace = memory.private_workspace(path)
        except ValueError:
            continue
        if not workspace or not workspace.is_dir():
            continue
        store = memory.resolve(workspace)
        old = memory.root / 'projects' / re.sub(r'[^a-zA-Z0-9-]', '-', str(workspace))
        # A name over 255 bytes cannot exist, and asking raises ENAMETOOLONG before Python 3.14.
        if store.get('private') and len(old.name) <= 255 and old.is_dir():
            yield workspace, old, store['identity'] != 'new'


def diagnose(memory):
    report = {'schema': VERSION, 'root': str(memory.root), 'runtime': {}, 'files': {}, 'issues': []}
    for executable in ['python3', 'node', 'claude', 'codex']:
        if shutil.which(executable):
            p = subprocess.run([executable, '--version'], text=True, capture_output=True, timeout=10)
            report['runtime'][executable] = p.stdout.strip()
    # Semantic recall is optional: lexical works without it. Say what a fresh machine is missing.
    missing = [m for m in ('onnxruntime', 'tokenizers', 'numpy') if importlib.util.find_spec(m) is None]
    # Same choice as memory-search.py's Embedder: the LAST snapshot, which needs the tokenizer and a model file.
    snaps = sorted((Path.home() / '.cache/huggingface/hub/models--gpahal--bge-m3-onnx-int8/snapshots').glob('*/'))
    usable = snaps and (snaps[-1] / 'tokenizer.json').is_file() and any(
        (snaps[-1] / name).is_file() for name in ('model_quantized.onnx', 'model.onnx'))
    report['runtime']['semantic'] = ('missing modules: ' + ', '.join(missing) if missing else 'ready' if usable else
                                     'embedding model not on disk (`mem search <query> --semantic` prints the fetch command)')
    for path in sorted((CODE / 'scripts').glob('memory*.py')):
        report['files'][str(path.relative_to(CODE))] = 'symlink (not read)' if path.is_symlink() else digest(read(path))
    projects = [ctx for ctx in contexts(memory.root)[1] if ctx.parent != memory.root]
    for path in (ctx / 'MEMORY.md' for ctx in projects):
        text = memory.read_stored(path) or ''
        cap_text = (memory.read_stored(path.parent / '.cap') or '').strip()
        cap = int(cap_text) if re.fullmatch('[0-9]{1,9}', cap_text) and int(cap_text) else 2500
        if len(text) > cap:
            report['issues'].append({'type': 'over_cap', 'path': str(path), 'characters': len(text), 'cap': cap})
    for path in sorted(p for ctx in projects for p in ctx.glob('*.md') if memory.stored(p)):
        text = memory.read_stored(path) or ''
        for target in re.findall(r'\]\((topics/[^)]+)\)', text):
            if not (path.parent / target.split('#')[0]).exists():
                report['issues'].append({'type': 'broken_link', 'path': str(path), 'target': target})
    # Every archive must hang straight off the index. The old split linked each archive to the
    # previous one, and a chain 3 deep hid its oldest context from anyone reading MEMORY.md.
    for ctx in projects:
        direct = set(re.findall(r'\]\((index-[0-9a-f]+\.md)\)', memory.read_stored(ctx / 'MEMORY.md') or ''))
        for path in sorted(ctx.glob('index-*.md')):
            if path.name not in direct and memory.stored(path):
                report['issues'].append({'type': 'archive_not_in_index', 'path': str(path)})
    for path in symlinks(memory.root):
        report['issues'].append({'type': 'symlink_in_store', 'path': str(path)})
    for path in orphans(memory.root):
        report['issues'].append({'type': 'moved_stub' if moved_stub(memory.read_stored(path) or '') else 'orphan_page',
                                 'path': str(path)})
    for path in (memory.state / 'journal').glob('*.json'):
        if json_read(path)['status'] != 'committed':
            report['issues'].append({'type': 'pending_transaction', 'path': str(path)})
    for workspace, old, both in unadopted_private(memory):
        report['issues'].append({'type': 'private_store_not_adopted', 'path': str(old), 'fix':
                                 'the new store exists too: merge by hand, unless the old one is another checkout\'s'
                                 if both else shlex.join(['node', str(CODE / 'hooks/project-store.js'), '--adopt-private', str(workspace)])})
    # Without `sources` it defaults to the code root, so ANY checkout of this code selects the live memory.
    if memory.layout['split'] and not memory.config.get('sources'):
        report['issues'].append({'type': 'sources_not_configured', 'path': str(memory.layout['config'])})
    installed = json_read(memory.layout['config_dir'] / 'installation.json', {})
    for relative, expected in installed.get('files', {}).items():
        # install.sh copies, never links: a link (or a manifest path escaping the root) is drift, not something to follow.
        code = memory.layout['code']
        target = code / relative
        current = None if '..' in Path(relative).parts or any(p.is_symlink() for p in [target, *target.parents] if p != code.parent) else read(target)
        if current is None or digest(current) != expected:
            report['issues'].append({'type': 'installation_drift', 'path': relative})
    return report


if __name__ == '__main__':
    print(json.dumps(diagnose(Memory()), ensure_ascii=False, indent=2))
