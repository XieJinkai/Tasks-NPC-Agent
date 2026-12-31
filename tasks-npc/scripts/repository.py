"""Bounded handoffs from a dedicated checkout; publish only the public projection."""

from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
from urllib.request import getproxies

from publication import collect, render


class SyncError(RuntimeError):
    pass


def check(condition, message):
    if not condition:
        raise SyncError(message)


def replace(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile('w', encoding='utf-8', newline='\n', dir=path.parent, delete=False) as tmp:
        tmp.write(content)
    try:
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


@contextmanager
def exclusive(root):
    # OS locks disappear even if the client exits during a network request.
    with (root / '.git' / 'npc.lock').open('a+b') as handle:
        try:
            if os.name == 'nt':
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise SyncError('sync_busy') from exc
        yield


class Repo:
    def __init__(self, base, config):
        self.root = (base / config['path']).resolve()
        self.url = config['url']
        check((self.root / '.git').is_dir(), 'checkout_missing')
        self.env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        self.env.update(GIT_TERMINAL_PROMPT='0', GCM_INTERACTIVE='Never', GIT_NO_REPLACE_OBJECTS='1')
        if os.name == 'nt' and self.url.startswith('https://'):
            proxy = getproxies().get('https')
            if proxy:
                self.env.setdefault('HTTPS_PROXY', proxy)

    def git(self, *args):
        cmd = ['git', '-c', 'http.followRedirects=false', '-c', 'core.autocrlf=false', *args]
        try:
            job = subprocess.run(cmd, cwd=self.root, env=self.env, stdin=subprocess.DEVNULL,
                                 capture_output=True, timeout=18, check=False)
        except subprocess.TimeoutExpired as exc:
            raise SyncError('git_timeout:' + args[0]) from exc
        check(job.returncode == 0, 'git_failed:' + args[0])
        return job.stdout.decode('utf-8').rstrip('\n')

    def verify(self):
        check(self.git('branch', '--show-current') == 'main', 'not_main')
        for flag in ([], ['--push']):
            check(self.git('remote', 'get-url', *flag, '--all', 'origin') == self.url, 'remote_mismatch')
        check(not self.git('status', '--porcelain', '--untracked-files=normal'), 'dirty_checkout')

    def refresh(self):
        self.git('fetch', '--quiet', '--no-tags', 'origin', 'refs/heads/main:refs/remotes/origin/main')
        self.git('merge', '--ff-only', '--quiet', 'refs/remotes/origin/main')

    def tree(self):
        return self.git('ls-tree', '--format=%(objectname)', 'HEAD', '--', 'learning')

    def handoff(self):
        size = int(self.git('cat-file', '-s', 'HEAD:learning/context.json'))
        check(0 < size <= 12000, 'context_size')
        ctx = json.loads(self.git('show', 'HEAD:learning/context.json'))
        check(ctx.get('schema') == 1 and isinstance(ctx.get('revision'), int), 'context_schema')
        return ctx

    def publish(self, files):
        paths = []
        for name, content in files.items():
            path = self.root / name
            check(path.resolve() == path and path.is_relative_to(self.root / 'learning'), 'unsafe_path')
            if not path.exists() or path.read_text(encoding='utf-8') != content:
                replace(path, content)
                paths.append(name)
        if not paths:
            return
        self.git('add', '--', *paths)
        staged = self.git('diff', '--cached', '--name-only').splitlines()
        check(set(staged) == set(paths), 'unexpected_staged_paths')
        self.git('diff', '--cached', '--no-ext-diff', '--no-textconv', '--', *paths)
        for name in staged:
            check(self.git('show', ':' + name) == files[name].rstrip('\n'), 'staged_content_mismatch')
        self.git('commit', '--quiet', '-m', '记录学习进度与任务反馈', '--', *paths)


def synchronize(repo, ledger, output):
    repo.verify()
    marker = ledger.root / '.published.json'
    state = json.loads(marker.read_text(encoding='utf-8')) if marker.exists() else {}
    offline = None
    try:
        repo.refresh()
    except SyncError as exc:
        if str(exc) not in ('git_failed:fetch', 'git_timeout:fetch'):
            raise
        offline = str(exc)
    head = repo.git('rev-parse', 'HEAD')
    upstream = repo.git('rev-parse', 'refs/remotes/origin/main')
    check(head == upstream or head == state.get('pending'), 'unmanaged_local_commits')
    tree = repo.tree()
    if tree:
        output['context'] = repo.handoff()
        output['source'] = 'repository'
    if repo.git('ls-tree', '--name-only', 'HEAD', '--', 'NEXT.md'):
        check(int(repo.git('cat-file', '-s', 'HEAD:NEXT.md')) <= 4096, 'next_note_size')
        output['repository_note'] = repo.git('show', 'HEAD:NEXT.md')[:400]
    if not ledger.db.is_file():
        raise SyncError('local_database_missing')
    # A different writer may have advanced the published state. Read it, never roll it back.
    check(tree == state.get('tree', ''), 'remote_progress_changed')
    with closing(ledger.connect()) as db:
        revision = db.execute('SELECT MAX(sequence) FROM events').fetchone()[0]
    check(revision >= state.get('revision', 0), 'local_history_behind')
    if not tree or revision != state.get('revision'):
        bundle = collect(ledger)
        revision = bundle[0]['revision']
        output['context'], output['source'] = bundle[0], 'local_pending'
        repo.publish(render(bundle))
        head = repo.git('rev-parse', 'HEAD')
        tree = repo.tree()
        state = {'revision': revision, 'tree': tree, 'pending': head}
        replace(marker, json.dumps(state))
    output['context'], output['source'] = repo.handoff(), 'repository'
    check(output['context']['revision'] == revision, 'revision_mismatch')
    if offline:
        output['source'] = 'repository_cache'
        raise SyncError(offline)
    if head != upstream:
        repo.git('push', '--quiet', 'origin', 'HEAD:refs/heads/main')
        remote = repo.git('ls-remote', 'origin', 'refs/heads/main').split()
        check(remote and remote[0] == head, 'remote_not_confirmed')
    if 'pending' in state:
        state.pop('pending')
        replace(marker, json.dumps(state))
    return {'status': 'synced', 'commit': head, 'revision': revision}


def exchange(ledger, base, config, write=False, next_task=False):
    result = {'mode': 'next' if next_task else 'current'}
    try:
        if config.get('enabled') is True:
            repo = Repo(base, config)
            with exclusive(repo.root):
                result['sync'] = synchronize(repo, ledger, result)
        else:
            result['sync'] = {'status': 'local_only'}
            result['context'], result['source'] = collect(ledger)[0], 'local'
    except (SyncError, OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as exc:
        error = str(exc) if isinstance(exc, SyncError) or str(exc).startswith('unsafe_public_') else type(exc).__name__
        result['sync'] = {'status': 'pending', 'reason': error}
    if not write and ledger.db.is_file():
        # Private hints are kept out of Git. Never include a transcript or entire prior task.
        profile = ledger.records('profile', 'learner')
        if profile:
            p = profile[0]['data']
            result['goal'] = str(p.get('career', {}).get('target', ''))[:100]
        with closing(ledger.connect()) as db:
            result['review_due'] = [v[0] for v in db.execute(
                "SELECT id FROM objects WHERE kind='ability' AND json_extract(payload,'$.review_due') <= ? "
                "ORDER BY json_extract(payload,'$.review_due'),id LIMIT 6", (ledger.now()[:10],))]
            row = db.execute("SELECT id,version,payload FROM objects WHERE kind='task' AND "
                             "json_extract(payload,'$.status') NOT IN ('passed','paused','cancelled') LIMIT 1").fetchone()
            if row:
                data = json.loads(row['payload'])
                result['local_active'] = {'id': row['id'], 'version': row['version'], 'status': data['status']}
                if not next_task:
                    result['local_active'].update(title=data['title'][:100], first_action=data['first_action'][:220],
                                                  due_at=data.get('due_at'), review_id=data.get('review_id'))
    return result
