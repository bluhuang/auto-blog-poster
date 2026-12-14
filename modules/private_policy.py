"""Fail-closed separation of public output and password-protected source paths."""
import json
import hashlib
import re
import shutil
import os
from pathlib import Path, PurePosixPath


def shared_root(notes_root, config):
    value = config.get('private_space', {}).get('source_dir')
    if not value:
        return None
    path = PurePosixPath(value)
    if path.is_absolute() or not path.parts or any(p.startswith('.') for p in path.parts):
        raise ValueError('Invalid shared private source configuration')
    base = Path(notes_root).resolve()
    source = base / path
    for parent in (source, *source.parents):
        if parent == base:
            break
        if parent.is_symlink():
            raise ValueError('Shared private sources cannot be symlinks')
    source = source.resolve()
    if not source.is_relative_to(base) or not source.is_dir():
        raise ValueError('Shared private source is unavailable')
    return source


def check_shared_tree(root):
    """Reject incomplete cloud downloads, conflict copies and indirect reads."""
    for directory, dirs, files in os.walk(root, followlinks=False):
        for name in dirs + files:
            path = Path(directory) / name
            if path.is_symlink():
                raise ValueError('Shared private sources cannot contain symlinks')
            if name.endswith('.icloud') or getattr(path.stat(), 'st_flags', 0) & 0x40000000:
                raise ValueError('Shared private content is not fully downloaded')
            if re.search(r'conflicted copy|conflict copy|同步冲突|冲突副本', name, re.I):
                raise ValueError('Shared private content contains a sync conflict')
        dirs[:] = [name for name in dirs if not name.startswith('.')]


def private_dirs(config):
    cfg = config.get('private_space', {})
    if not cfg.get('enabled', False):
        return ()
    result = []
    values = list(cfg.get('source_dirs', []))
    if cfg.get('source_dir'):
        values.append(cfg['source_dir'])
    prefix = config.get('source', {}).get('notes_subdir', '2 Notes').strip('/') + '/'
    for value in cfg.get('retired_vault_paths', []):
        path = PurePosixPath(value)
        if path.is_absolute() or not path.parts or any(p in ('.', '..') for p in path.parts):
            raise ValueError('Invalid retired private source configuration')
        if value.startswith(prefix):
            values.append(value[len(prefix):])
    for value in values:
        path = PurePosixPath(value)
        if path.is_absolute() or not path.parts or any(p in ('.', '..') for p in path.parts):
            raise ValueError('Private Space source directories must be relative note paths')
        result.append(path.as_posix().rstrip('/'))
    for item in cfg.get('vault_sources', []):
        value = item['path']
        path = PurePosixPath(value)
        if path.is_absolute() or not path.parts or any(part in ('.', '..') for part in path.parts):
            raise ValueError('Invalid private vault source configuration')
        if value.startswith(prefix):
            result.append(value[len(prefix):])
    if not result and not cfg.get('vault_sources'):
        raise ValueError('Private Space requires source_dirs')
    return tuple(result)


def is_private(rel_path, config):
    rel = str(rel_path).replace('\\', '/').strip('/')
    return any(rel == directory or rel.startswith(directory + '/')
               for directory in private_dirs(config))


def public_paths(root, config):
    root = Path(root)
    result = []
    for directory, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = [name for name in dirs if not name.startswith('.') and not
                   is_private((Path(directory) / name).relative_to(root), config)]
        for name in files:
            path = Path(directory) / name
            rel = path.relative_to(root).as_posix()
            if name.endswith('.md') and not is_private(rel, config):
                if path.is_symlink():
                    raise ValueError('Public notes cannot be symlinks')
                result.append(rel)
    return sorted(result)


def _private_cache_key(key, config):
    if any(key == value or key.startswith(value.rstrip('/') + '/')
           for value in config.get('private_space', {}).get('retired_vault_paths', [])):
        return True
    if any(key == item['path'] or key.startswith(item['path'].rstrip('/') + '/')
           for item in config.get('private_space', {}).get('vault_sources', [])):
        return True
    prefix = config.get('source', {}).get('notes_subdir', '').strip('/')
    value = key[len(prefix) + 1:] if prefix and key.startswith(prefix + '/') else key
    return is_private(value, config)


def collect_private_sources(notes_root, vault, config):
    """Resolve configured sources inside the vault, preserving display groups."""
    notes_root, vault = Path(notes_root).resolve(), Path(vault).resolve()
    result = {}
    private_dirs(config)  # Validate both legacy and vault-relative paths.
    source = shared_root(notes_root, config)
    if source is not None:
        check_shared_tree(source)
        for note in source.rglob('*.md'):
            relative = note.relative_to(source)
            if any(part.startswith('.') for part in relative.parts):
                continue
            folder = relative.parent.as_posix()
            result[note] = '' if folder == '.' else folder
        return result
    sources = [(notes_root / value, None) for value in config.get('private_space', {}).get('source_dirs', [])]
    for item in config.get('private_space', {}).get('vault_sources', []):
        value = PurePosixPath(item['path'])
        label = item.get('folder', value.stem)
        if value.is_absolute() or any(part in ('.', '..') for part in value.parts) or not value.parts or not label:
            raise ValueError('Invalid private vault source configuration')
        sources.append((vault / value, label))
    for source, label in sources:
        source = source.resolve()
        if not source.is_relative_to(vault):
            raise ValueError('Private source escapes vault')
        if label is not None and not source.exists():
            raise ValueError('Configured private vault source is missing')
        candidates = [source] if source.is_file() else source.rglob('*.md')
        for note in candidates:
            note = note.resolve()
            if not note.is_relative_to(vault):
                raise ValueError('Private source escapes vault')
            if note.suffix.lower() != '.md':
                continue
            folder = note.parent.relative_to(notes_root).as_posix() if label is None else label
            if label is not None and source.is_dir() and note.parent != source:
                folder += '/' + note.parent.relative_to(source).as_posix()
            if note in result and result[note] != folder:
                raise ValueError('Overlapping private source configuration')
            result[note] = folder
    return result


def clean_public_outputs(config):
    """Remove previously published private trees and cache entries before any processing."""
    directories = private_dirs(config)
    if not config.get('private_space', {}).get('enabled', False):
        return
    content = Path(config.get('output', {}).get('content_dir', 'content'))
    static = Path(config.get('processing', {}).get('image_handling', {}).get('target_static_dir', 'static'))
    inventory = config.get('_private_asset_paths', set())
    source = config.get('_source_repo_dir')
    if source and config.get('private_space', {}).get('source_dir'):
        shared = shared_root(Path(source) / config.get('source', {}).get('notes_subdir', '2 Notes'), config)
        check_shared_tree(shared)
        inventory = {p for p in shared.rglob('*') if p.is_file() and
                     not any(part.startswith('.') for part in p.relative_to(shared).parts)}
        config['_private_asset_paths'] = inventory
    hashes = {hashlib.sha256(Path(p).read_bytes()).digest() for p in inventory}
    if hashes:
        for file in (static / 'images').rglob('*'):
            if file.is_file() and hashlib.sha256(file.read_bytes()).digest() in hashes:
                file.unlink()
    for directory in directories:
        for root in (content, static / 'images'):
            target = root.joinpath(*PurePosixPath(directory).parts)
            if not target.resolve().is_relative_to(root.resolve()) or target.resolve() == root.resolve():
                raise ValueError('Unsafe private output cleanup path')
            if target.is_dir():
                shutil.rmtree(target)
            elif target.exists():
                target.unlink()
    processing = config.get('processing', {})
    for name in (processing.get('cache_file', '.hash_cache.json'),
                 processing.get('deepseek_cache_file', '.deepseek_cache.json'), '.file_times.json'):
        path = Path(name)
        if not path.is_file():
            continue
        data = json.loads(path.read_text(encoding='utf-8'))
        data = {key: value for key, value in data.items() if not _private_cache_key(key, config)}
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')


def clear_rendered_output(config):
    """Hugo must never retain old private HTML/search/assets from an earlier build."""
    target = Path(config.get('validation', {}).get('public_dir', 'public')).resolve()
    root = Path.cwd().resolve()
    if target == root or not target.is_relative_to(root):
        raise ValueError('Rendered output must be a dedicated project subdirectory')
    if target.is_dir():
        shutil.rmtree(target)


def validate_public_output(config):
    """Fail deployment if a configured private source tree escaped encryption."""
    root = Path(config.get('validation', {}).get('public_dir', 'public'))
    for directory in private_dirs(config):
        if (root / directory.lower()).exists() or (root / 'images' / directory).exists():
            raise RuntimeError('Private Space plaintext output detected')
    processing = config.get('processing', {})
    for cache in (processing.get('cache_file', '.hash_cache.json'),
                  processing.get('deepseek_cache_file', '.deepseek_cache.json'), '.file_times.json'):
        path = Path(cache)
        if path.is_file() and any(_private_cache_key(key, config) for key in json.loads(path.read_text())):
            raise RuntimeError('Private Space metadata detected in public cache')
    for file in root.rglob('*'):
        if file.suffix in ('.html', '.json', '.xml', '.txt') and file.is_file():
            text = file.read_text(encoding='utf-8')
            for directory in private_dirs(config):
                if re.search(r'(?:href|src)=["\'][^"\']*/' + re.escape(directory.lower()) + '/', text, re.I):
                    raise RuntimeError('Public output links to a private source tree')
    # Catch copies of private attachments under an unrelated public filename.
    private_hashes = {hashlib.sha256(Path(p).read_bytes()).digest()
                      for p in config.get('_private_asset_paths', set())}
    if private_hashes:
        for file in root.rglob('*'):
            if file.is_file():
                if hashlib.sha256(file.read_bytes()).digest() in private_hashes:
                    raise RuntimeError('Private attachment plaintext detected in public output')
