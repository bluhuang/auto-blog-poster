"""Private Git events, kept inside the encrypted payload only."""
from pathlib import Path
import subprocess


def _git(vault, *args):
    result = subprocess.run(['git', '-C', str(vault), *args], capture_output=True,
                            timeout=30, check=False)
    if result.returncode:
        raise ValueError('Private Git history is unavailable')
    return result.stdout


def recent_changes(vault, root, note_ids, settings):
    vault, root = Path(vault).resolve(), Path(root).resolve()
    prefix = root.relative_to(vault).as_posix() + '/'
    limit = min(20, max(1, int(settings.get('recent_changes_limit', 20))))
    commits = _git(vault, 'log', '-200', '--format=%H', '--', prefix).decode().splitlines()
    result = []

    def relevant(name):
        return name.startswith(prefix) and name.endswith('.md') and not any(
            part.startswith('.') for part in Path(name[len(prefix):]).parts)

    for commit in commits:
        date, message = _git(vault, 'show', '-s', '--format=%cI%n%s', commit).decode().split('\n', 1)
        tokens = _git(vault, 'diff-tree', '--root', '--no-commit-id', '-r', '-M',
                      '--name-status', '-z', commit).decode().split('\0')
        events, index = [], 0
        while index < len(tokens) and tokens[index]:
            status, old = tokens[index:index + 2]
            index += 2
            new = old
            if status[0] in 'RC':
                new = tokens[index]
                index += 1
            if not (relevant(old) or relevant(new)):
                continue
            current = root / new[len(prefix):] if relevant(new) else None
            kind = 'renamed' if status.startswith('R') else {'A': 'added', 'D': 'deleted'}.get(status, 'modified')
            if relevant(old) and not relevant(new):
                kind = 'deleted'
            events.append({
                'time': date, 'title': Path(new if relevant(new) else old).stem,
                'type': kind, 'commit': commit, 'message': message.strip(),
                'note_id': note_ids.get(current.resolve()) if current and current.is_file() else None,
                '_migration': status == 'R100' and not relevant(old) and relevant(new),
            })
        if len(events) > 1 and all(event['_migration'] for event in events):
            events = [{**events[0], 'title': f'目录迁移（{len(events)} 篇笔记）',
                       'note_id': None}]
        for event in events:
            event.pop('_migration', None)
            result.append(event)
            if len(result) == limit:
                return result
    return result
