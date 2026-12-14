import hashlib
import difflib
import json
import os
import re
import shutil
import subprocess
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from modules.git_ops import (
    get_file_first_commit_time,
    get_obsidian_attachment_config,
    get_attachment_folder,
)
from modules.obsidian_parser import convert_markdown_links, extract_image_links
from modules.section_processor import process_configured_sections
from modules.private_policy import public_paths, is_private
from modules.structured_content import (
    PLACEHOLDER_RE,
    StructuredContentProtector,
    normalize_math_delimiters,
    validate_math_delimiters,
    validate_math_lint,
)

PROCESSING_VERSION = "section-actions-v7"
DEEPSEEK_CACHE_VERSION = "deepseek-v1"


def scan_md_files(root_dir: str) -> List[str]:
    """Return a sorted list of relative paths of all .md files under root_dir.

    Paths are relative to root_dir and use forward slashes.
    """
    print(f"Scanning md files in: {root_dir}")
    root = Path(root_dir)
    md_files: List[str] = []
    for filepath in root.rglob("*.md"):
        rel_path = filepath.relative_to(root).as_posix()
        md_files.append(rel_path)
    print(f"  Found {len(md_files)} .md file(s)")
    return sorted(md_files)


def compute_md5(file_path: str) -> str:
    """Return the MD5 hex-digest of the file at file_path.

    The file is read in 8192-byte chunks to avoid loading large files entirely
    into memory.
    """
    md5 = hashlib.md5()
    with open(file_path, "rb") as f:
        while True:
            chunk = f.read(8192)
            if not chunk:
                break
            md5.update(chunk)
    return md5.hexdigest()


def compute_processing_hash(file_path: str) -> str:
    """Hash source content together with the processing pipeline version."""
    digest = hashlib.sha256()
    digest.update(PROCESSING_VERSION.encode("utf-8"))
    with open(file_path, "rb") as source_file:
        while chunk := source_file.read(8192):
            digest.update(chunk)
    return digest.hexdigest()


def compute_deepseek_cache_key(content_to_send: str, config: dict) -> str:
    """Hash the protected API input and DeepSeek settings that affect output."""
    deepseek_cfg = config.get("processing", {}).get("deepseek_api", {})
    relevant_cfg = {
        "version": DEEPSEEK_CACHE_VERSION,
        "model": deepseek_cfg.get("model", "deepseek-v4-flash"),
        "temperature": deepseek_cfg.get("temperature", 0.3),
        "reasoning_effort": deepseek_cfg.get("reasoning_effort", "medium"),
        "thinking": deepseek_cfg.get("thinking", {"type": "enabled"}),
        "prompt_template": deepseek_cfg.get(
            "prompt_template",
            "请处理以下内容：\n\n{content}",
        ),
        "system_prompt": deepseek_cfg.get(
            "system_prompt",
            "你是一个专业的博客编辑器。"
            "不要修改任何图片链接语法，保持 ![alt](url) 和 ![[filename]] 格式原样。",
        ),
        "content": content_to_send,
    }
    payload = json.dumps(relevant_cfg, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def load_hash_cache(cache_path: str) -> Dict[str, str]:
    """Load the hash cache from a JSON file.

    Supports both the old flat format (``{"path": "hash"}``) and the new
    dict format (``{"path": {"hash": "…", "mtime": "…"}}``).

    Returns an empty dict if the file does not exist or is unreadable.
    The cache maps relative file paths (forward-slash) to their last-known MD5.
    """
    if not os.path.isfile(cache_path):
        print(f"Cache file not found, starting fresh: {cache_path}")
        return {}
    try:
        with open(cache_path, "r", encoding="utf-8") as f:
            raw: Dict[str, Any] = json.load(f)
        cache: Dict[str, str] = {}
        for path, value in raw.items():
            if isinstance(value, str):
                cache[path] = value
            elif isinstance(value, dict):
                h = value.get("hash")
                if h:
                    cache[path] = h
        print(f"Loaded hash cache with {len(cache)} entries from {cache_path}")
        return cache
    except (json.JSONDecodeError, OSError) as e:
        print(f"Warning: failed to load cache file ({e}), starting fresh")
        return {}


def save_hash_cache(
    cache_path: str, cache: Dict[str, str], mtimes: Optional[Dict[str, str]] = None
) -> None:
    """Persist the hash cache (and optional mtimes) to a JSON file on disk.

    The saved format stores each path as ``{"hash": ..., "mtime": ...}``
    to enable both old (str) and new (dict) readers.
    """
    payload: Dict[str, Dict[str, str]] = {}
    for path, h in cache.items():
        entry: Dict[str, str] = {"hash": h}
        if mtimes and path in mtimes:
            entry["mtime"] = mtimes[path]
        payload[path] = entry
    with open(cache_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
    print(f"Saved hash cache with {len(cache)} entries to {cache_path}")


def load_mtime_cache(cache_path: str) -> Dict[str, str]:
    """Load mtime values from the hash cache file.

    Handles both old (str values) and new (dict values) formats.
    """
    if not os.path.isfile(cache_path):
        return {}
    try:
        with open(cache_path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        result: Dict[str, str] = {}
        for path, value in raw.items():
            if isinstance(value, dict):
                mtime = value.get("mtime")
                if mtime:
                    result[path] = mtime
        return result
    except (json.JSONDecodeError, OSError):
        return {}


def load_deepseek_cache(cache_path: str) -> Dict[str, Dict[str, str]]:
    """Load cached DeepSeek responses keyed by relative source path."""
    if not os.path.isfile(cache_path):
        print(f"DeepSeek cache file not found, starting fresh: {cache_path}")
        return {}
    try:
        with open(cache_path, "r", encoding="utf-8") as f:
            raw: Dict[str, Any] = json.load(f)
        cache: Dict[str, Dict[str, str]] = {}
        for path, value in raw.items():
            if not isinstance(value, dict):
                continue
            key = value.get("key")
            response = value.get("response")
            if isinstance(key, str) and isinstance(response, str):
                cache[path] = {"key": key, "response": response}
        print(f"Loaded DeepSeek cache with {len(cache)} entries from {cache_path}")
        return cache
    except (json.JSONDecodeError, OSError) as e:
        print(f"Warning: failed to load DeepSeek cache ({e}), starting fresh")
        return {}


def save_deepseek_cache(
    cache_path: str, cache: Dict[str, Dict[str, str]]
) -> None:
    """Persist cached DeepSeek responses."""
    payload = {
        path: value
        for path, value in sorted(cache.items())
        if isinstance(value.get("key"), str)
        and isinstance(value.get("response"), str)
    }
    with open(cache_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
    print(f"Saved DeepSeek cache with {len(payload)} entries to {cache_path}")


def get_local_file_time(
    config: dict, rel_path: str
) -> Optional[str]:
    """Return the local file creation-time as an ISO-8601 string, or None.

    Reads the vault path from ``OBSIDIAN_VAULT_PATH`` env var first,
    then falls back to ``config.processing.local_vault_path``.
    Returns ``None`` when the vault path is not set or the file does not
    exist (caller should fall back to Git commit time).
    """
    vault = os.getenv("OBSIDIAN_VAULT_PATH") or ""
    if not vault:
        vault = config.get("processing", {}).get("local_vault_path", "")
    if not vault or not os.path.isdir(vault):
        return None

    abs_path = os.path.join(vault, rel_path)
    if not os.path.isfile(abs_path):
        return None

    try:
        ts = os.path.getctime(abs_path)
    except OSError:
        ts = os.path.getmtime(abs_path)
    dt = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone()
    return dt.strftime("%Y-%m-%dT%H:%M:%S%z")


def _strip_title_prefix(title: str, config: dict) -> str:
    """Remove numeric prefix from title if configured."""
    cfg = config.get("processing", {}).get("title_strip_prefix", {})
    if cfg.get("enabled", False):
        pattern = cfg.get("pattern", "^\\d+\\s*[-.]?\\s*")
        title = re.sub(pattern, "", title, count=1)
    kw_cfg = config.get("processing", {}).get("title_strip_keywords", {})
    if kw_cfg.get("enabled", False):
        for pattern in kw_cfg.get("patterns", []):
            title = re.sub(pattern, "", title)
    return title


def _extract_first_h1(content: str) -> Optional[str]:
    """Extract the first ATX heading ``# title`` from *content*.

    Ignores YAML front matter (``--- … ---``) preceding the heading
    and returns ``None`` when no heading is found.
    """
    text = content
    # Strip leading YAML front matter if present
    if text.startswith("---"):
        end = text.find("---", 3)
        if end != -1:
            text = text[end + 3:]
    m = re.search(r"^#\s+(.+)$", text, re.MULTILINE)
    if m:
        return m.group(1).strip()
    return None


def _plain_heading_text(text: str) -> str:
    """Return a readable plain-text label for heading-comparison purposes only.

    The output of this function is **never** written into the final Markdown
    body.  It is used solely to determine whether the first H1 duplicates the
    front-matter title so that it can be removed.
    """
    text = re.sub(r"\$[^\$]+\$", "", text)
    text = re.sub(r"\\\[\s*.*?\s*\\\]", "", text)
    text = re.sub(r"\\\(\s*.*?\s*\\\)", "", text)
    return re.sub(r"\s+", " ", text).strip()


def _normalize_headings(content: str, title: str) -> str:
    """Remove a duplicated first H1 while preserving heading formulas.

    Only the duplicate-first-H1 removal is applied.  All other heading content
    (including inline math like ``$...$`` and ``\\(...\\)``) is passed through
    unchanged so that KaTeX can render it in both the body and the article TOC.
    """
    first_h1 = re.search(r"^(#)\s+(.+?)\s*$", content, re.MULTILINE)
    if first_h1 and _plain_heading_text(first_h1.group(2)) == _plain_heading_text(title):
        content = content[:first_h1.start()] + content[first_h1.end():]
        content = content.lstrip("\n")
    return content


def _remap_cached_placeholders(response: str, protector: StructuredContentProtector) -> Optional[str]:
    """Reuse a cache-only response after protected spans change.

    DeepSeek only sees placeholders.  Formula/image/code edits change their
    digest but not the editorial prose, so cache-only rebuilds can safely map
    old placeholders to the current positions.  Any missing, duplicated, or
    reordered placeholder rejects the cache entry instead of risking content.
    """
    found = PLACEHOLDER_RE.findall(response)
    if len(found) != len(protector.items) or len(set(found)) != len(found):
        return None
    indexed = []
    for placeholder in found:
        match = re.search(r"_(\d{4})@@$", placeholder)
        if not match:
            return None
        indexed.append(int(match.group(1)))
    if sorted(indexed) != list(range(len(protector.items))):
        return None
    remapped = response
    for old, index in zip(found, indexed):
        remapped = remapped.replace(old, protector.items[index].placeholder)
    return remapped


def _protected_kind(item: str) -> str:
    """Return a coarse protected-span type used only for cache alignment."""
    stripped = item.lstrip()
    if stripped.startswith(("```", "~~~")):
        return "fence"
    if stripped.startswith("![[") or stripped.startswith("!["):
        return "image"
    if stripped.startswith(("$$", r"\\[", r"\\(")) or stripped.startswith("$"):
        return "math"
    return "html"


def _strip_front_matter(content: str) -> str:
    if content.startswith("---"):
        end = content.find("---", 3)
        if end != -1:
            return content[end + 3:].lstrip("\n")
    return content


def _remap_cached_response_from_output(
    response: str, current: StructuredContentProtector, content_path: str
) -> Optional[str]:
    """Adapt a cached editorial response when source-only structure changed.

    The last generated Markdown preserves the old protected span sequence.
    Aligning its coarse span types with the current source permits deletions
    (for example, a removed broken image) without guessing or calling the LLM.
    New or ambiguous spans deliberately fail cache-only mode.
    """
    if not os.path.isfile(content_path):
        return None
    old_body = _strip_front_matter(Path(content_path).read_text(encoding="utf-8"))
    old = StructuredContentProtector(old_body)
    old.protect()
    old_tokens = PLACEHOLDER_RE.findall(response)
    if len(old.items) != len(old_tokens) or len(set(old_tokens)) != len(old_tokens):
        return None
    old_kinds = [_protected_kind(item.original) for item in old.items]
    new_kinds = [_protected_kind(item.original) for item in current.items]
    matcher = difflib.SequenceMatcher(None, old_kinds, new_kinds, autojunk=False)
    mapping: Dict[int, int] = {}
    for tag, old_start, old_end, new_start, new_end in matcher.get_opcodes():
        if tag == "equal":
            mapping.update(
                (old_index, new_index)
                for old_index, new_index in zip(
                    range(old_start, old_end), range(new_start, new_end)
                )
            )
        elif tag != "delete":
            return None
    if set(mapping.values()) != set(range(len(current.items))):
        return None
    remapped = response
    for old_index, token in enumerate(old_tokens):
        replacement = current.items[mapping[old_index]].placeholder if old_index in mapping else ""
        remapped = remapped.replace(token, replacement)
    return remapped


def get_files_to_process(
    root_dir: str, cache_path: str, config: Optional[dict] = None
) -> Tuple[List[str], List[str]]:
    """Determine which .md files need processing and which have been deleted.

    Compares the current state of the notes directory against the hash cache
    and returns two lists:

        to_process  : new files, or existing files whose content hash changed
        to_delete   : cached files that no longer exist on disk

    The hash cache is ***not*** updated by this function; the caller decides
    when to persist it via save_hash_cache().
    """
    current_files = set(public_paths(root_dir, config or {}))
    old_cache = load_hash_cache(cache_path)
    old_keys = set(old_cache.keys())

    to_process: List[str] = []
    new_cache: Dict[str, str] = {}
    for rel_path in sorted(current_files):
        abs_path = os.path.join(root_dir, rel_path)
        new_hash = compute_processing_hash(abs_path)
        new_cache[rel_path] = new_hash
        old_hash = old_cache.get(rel_path)
        # Old one-run bypasses were deliberately marked pending AI. They are
        # complete publications under the new raw-default policy, not edits.
        if isinstance(old_hash, str) and old_hash == new_hash + ':without-deepseek':
            old_hash = new_hash
        if old_hash is None or old_hash != new_hash:
            to_process.append(rel_path)

    to_delete: List[str] = sorted(old_keys - current_files)

    if to_process:
        print(f"Files to process ({len(to_process)}):")
        for p in to_process:
            print(f"  + {p}")
    if to_delete:
        print(f"Files to delete ({len(to_delete)}):")
        for p in to_delete:
            print(f"  - {p}")
    if not to_process and not to_delete:
        print("No changes detected.")

    return to_process, to_delete


def _compute_dates(
    config: dict, source_path: str, rel_path: str
) -> Tuple[str, str]:
    """Compute ``date`` (creation) and ``lastmod`` (modification) for a note.

    Priority for ``date``:
        1. git first-commit time (requires source repo dir)
        2. ``.file_times.json`` mtime entry (if present)
        3. local vault file ctime/mtime
        4. current time (fallback)

    Priority for ``lastmod``:
        1. ``.file_times.json`` mtime entry (if present)
        2. local vault file ctime/mtime
        3. same as ``date`` (fallback)

    Returns:
        ``(date_val, lastmod_val)`` as ISO-8601 strings.
    """
    mtime_val = _get_date_from_file_times(config, rel_path)
    if mtime_val is None:
        mtime_val = get_local_file_time(config, rel_path)
    date_val = mtime_val
    try:
        git_root = config.get("_source_repo_dir", "")
        if git_root and os.path.isdir(os.path.join(git_root, ".git")):
            file_rel = os.path.relpath(source_path, git_root)
            git_first = get_file_first_commit_time(git_root, file_rel)
            if git_first:
                date_val = git_first
    except Exception:
        pass
    if date_val is None:
        date_val = datetime.now(tz=timezone.utc).astimezone().strftime(
            "%Y-%m-%dT%H:%M:%S%z"
        )
    if mtime_val is None:
        mtime_val = date_val
    return date_val, mtime_val


def process_single_note(
    source_path: str,
    rel_path: str,
    source_root: str,
    config: dict,
    deepseek_client_func: Callable[[str, dict], str],
    deepseek_cache: Optional[Dict[str, Dict[str, str]]] = None,
) -> bool:
    """Read a source note, process images, call DeepSeek, and write to Hugo
    content directory.

    Processing order:

    1. Read raw content from the source file.
    2. Extract image links (wiki-style and Markdown), copy images to the
       ``static/`` directory, and build a replacement map.
    3. Protect formulas, code, Mermaid, images, and HTML with validated
       placeholders so DeepSeek cannot rewrite structured content.
    4. Send the placeholder-protected content to the DeepSeek API.
    5. Verify and restore every placeholder; normalize display math delimiters.
    6. Write the final content to ``config.output.content_dir``, preserving
       the relative path structure of the original note.

    Args:
        source_path: Absolute path to the source .md file.
        rel_path: Relative path of the note (relative to *source_root*).
        source_root: Root directory of all source notes.
        config: Full application configuration dict.
        deepseek_client_func: Callable ``(content: str, config: dict) -> str``
            that returns the processed text.  Must raise on API failure.

    Returns:
        True on success.

    Raises:
        Exception: If the DeepSeek client returns empty, or on any processing
            failure (image copy, etc.).
    """
    if is_private(rel_path, config):
        raise RuntimeError('Private notes must not enter the public content processor')
    print(f"Processing: {rel_path} ...")

    # 1. Read raw content
    with open(source_path, "r", encoding="utf-8") as f:
        raw_content = f.read()

    # Apply configurable section actions to a publication-only copy. The
    # source note remains untouched.
    raw_content = process_configured_sections(
        raw_content, source_path, source_root, config
    )

    # 2. Extract & copy images
    replacements: Dict[str, str] = {}
    image_handling_cfg = config.get("processing", {}).get(
        "image_handling", {}
    )
    image_handling_enabled = image_handling_cfg.get("enabled", False)
    target_static_dir = image_handling_cfg.get(
        "target_static_dir", "static"
    )

    if image_handling_enabled and raw_content.strip():
        wiki_lookup = config.get("_wiki_image_lookup")
        image_links = extract_image_links(
            raw_content, source_path, source_root, wiki_lookup
        )
        for idx, (source_abs, target_rel, original_syntax) in enumerate(
            image_links
        ):
            dest_path = os.path.join(target_static_dir, target_rel)
            is_remote = source_abs.startswith(("http://", "https://"))
            if not is_remote:
                candidate = Path(source_abs).resolve()
                notes_root = Path(source_root).resolve()
                if candidate.is_relative_to(notes_root) and is_private(candidate.relative_to(notes_root), config):
                    raise RuntimeError('Private attachments must not enter public content')
            needs_copy = not os.path.isfile(dest_path)
            if not is_remote and not needs_copy:
                # Restored cached assets can have the same filename as a
                # newly generated figure. Compare bytes before reusing them.
                needs_copy = compute_md5(source_abs) != compute_md5(dest_path)
            if needs_copy:
                os.makedirs(os.path.dirname(dest_path) or ".", exist_ok=True)
                try:
                    if is_remote:
                        urllib.request.urlretrieve(source_abs, dest_path)
                        print(f"  [image] downloaded: {os.path.basename(dest_path)}")
                    else:
                        shutil.copy2(source_abs, dest_path)
                        print(f"  [image] copied: {os.path.basename(source_abs)}")
                except Exception as e:
                    raise RuntimeError(
                        f"Image copy failed for {source_path}: {source_abs} ({e})"
                    ) from e
            else:
                print(f"  [image] skipped (cached): {os.path.basename(source_abs)}")
            replacements[original_syntax] = (
                f"![](/{urllib.parse.quote(target_rel)})"
            )
    validate_math_delimiters(raw_content)
    validate_math_lint(raw_content)
    protector = StructuredContentProtector(raw_content, replacements)
    content_to_send = protector.protect()
    if protector.items:
        print(f"  [content] protected {len(protector.items)} structured span(s)")
    deepseek_cache_key = compute_deepseek_cache_key(content_to_send, config)
    cached_response = None
    bypass_ai = config.get('_without_deepseek', not config.get('processing', {}).get('deepseek_enabled', False))
    if deepseek_cache is not None and not bypass_ai:
        cache_entry = deepseek_cache.get(rel_path)
        if cache_entry and cache_entry.get("key") == deepseek_cache_key:
            cached_response = cache_entry.get("response", "")
            print("  DeepSeek cache hit")
        elif cache_entry and config.get("_deepseek_cache_only", False):
            cached_response = _remap_cached_placeholders(
                cache_entry.get("response", ""), protector
            )
            if cached_response is None:
                output_path = os.path.join(
                    config.get("output", {}).get("content_dir", "content"), rel_path
                )
                cached_response = _remap_cached_response_from_output(
                    cache_entry.get("response", ""), protector, output_path
                )
            if cached_response is None:
                raise RuntimeError(
                    f"DeepSeek cache-only mode: no compatible cached response for {rel_path}; "
                    "refusing to call the API"
                )
            print("  DeepSeek cache-only structural remap hit")
            deepseek_cache[rel_path] = {
                "key": deepseek_cache_key,
                "response": cached_response,
            }
    if cached_response is None and bypass_ai:
        cached_response = content_to_send
        config.setdefault("_deepseek_bypassed_paths", set()).add(rel_path)
        print("  DeepSeek bypass: publishing current content without AI editing")
    if cached_response is None and config.get("_deepseek_cache_only", False):
        raise RuntimeError(
            f"DeepSeek cache-only mode: cache miss for {rel_path}; refusing to call the API"
        )

    # 3. Call DeepSeek and treat a structurally corrupt successful response as
    # retryable. API-level retries alone cannot recover deleted placeholders.
    max_structure_attempts = int(config.get("error", {}).get("max_retries", 3))
    processed = ""
    for attempt in range(max_structure_attempts):
        if cached_response is not None:
            response = cached_response
        else:
            response = deepseek_client_func(content_to_send, config)
        if not response:
            print(
                f"  WARNING: DeepSeek API returned empty result for {rel_path}, "
                f"using unprocessed content as fallback."
            )
            response = content_to_send
        try:
            processed = protector.restore(response)
            if (
                deepseek_cache is not None
                and cached_response is None
                and response != content_to_send
            ):
                deepseek_cache[rel_path] = {
                    "key": deepseek_cache_key,
                    "response": response,
                }
            break
        except ValueError as exc:
            if cached_response is not None:
                if config.get("_deepseek_cache_only", False):
                    raise RuntimeError(
                        f"DeepSeek cache-only mode: cached response for {rel_path} "
                        f"failed integrity checks: {exc}"
                    ) from exc
                print("  [content] cached DeepSeek response invalid; refreshing")
                deepseek_cache.pop(rel_path, None)
                cached_response = None
                if attempt == max_structure_attempts - 1:
                    raise
                continue
            if attempt == max_structure_attempts - 1:
                raise
            wait_seconds = 2 ** attempt
            print(
                "  [content] structured response invalid "
                f"({exc}); retrying in {wait_seconds}s ..."
            )
            time.sleep(wait_seconds)
    if not processed:
        raise ValueError(f"DeepSeek processing produced empty content for {rel_path}")

    # 4. Normalize restored structures and validate math integrity.
    processed = normalize_math_delimiters(processed)
    validate_math_delimiters(processed)
    validate_math_lint(processed)
    print(f"  [content] restored {len(protector.items)} structured span(s)")

    # 5. Safeguard against Hugo YAML frontmatter mis-parsing
    if processed.startswith("---"):
        processed = "\n" + processed

    # 6. Prepend front matter with title and date
    # 根据配置决定标题来源: "filename" (默认) 或 "h1"
    title = ""
    title_source = config.get("processing", {}).get("title_source", "filename")
    if title_source == "h1":
        title = _extract_first_h1(processed)
    if not title:
        title = os.path.splitext(os.path.basename(rel_path))[0]
        title = _strip_title_prefix(title, config)
    processed = _normalize_headings(processed, title)
    lines = ["---", f"title: \"{title}\""]

    # Image: first extracted image URL
    first_image_url = ""
    if replacements:
        first_url = next(iter(replacements.values()))
        m = re.match(r"!\[.*?\]\((/[^)]+)\)", first_url)
        if m:
            first_image_url = m.group(1)
    if first_image_url:
        lines.append(f"image: \"{first_image_url}\"")

    # Categories: top-level directory from note path
    path_parts = rel_path.split(os.sep)
    if len(path_parts) > 1:
        lines.append(f"categories: {json.dumps([path_parts[0]], ensure_ascii=False)}")

    # Author: config → default
    author = config.get("processing", {}).get("default_author", "BluHuang")
    if author:
        lines.append(f"author: \"{author}\"")

    # Compute date (creation) and lastmod (modification)
    date_val, mtime_val = _compute_dates(config, source_path, rel_path)
    lines.append(f"date: {date_val}")
    lines.append(f"lastmod: {mtime_val}")

    lines.append("---")
    front_matter = "\n".join(lines) + "\n\n"
    processed = front_matter + processed

    # 6. Write to Hugo content directory
    content_dir = config.get("output", {}).get("content_dir", "content")
    dest_path = os.path.join(content_dir, rel_path)
    os.makedirs(os.path.dirname(dest_path) or ".", exist_ok=True)

    with open(dest_path, "w", encoding="utf-8") as f:
        f.write(processed)

    print(f"  -> wrote {dest_path}")
    return True


def _lightweight_date_update(
    content_path: str, config: dict, source_path: str, rel_path: str
) -> bool:
    """Update ``date`` and ``lastmod`` in the front matter of an already
    processed content file, without invoking DeepSeek.

    This is used for files whose content hash has not changed — their
    generated content stays the same but the front matter timestamps
    need to be refreshed from the source (git or vault).

    Returns ``True`` if the file was updated, ``False`` on error.
    """
    if not os.path.isfile(content_path):
        return False
    try:
        date_val, mtime_val = _compute_dates(config, source_path, rel_path)
    except Exception:
        return False

    try:
        with open(content_path, "r", encoding="utf-8") as f:
            content = f.read()
    except OSError:
        return False

    if not content.startswith("---"):
        return False

    end_idx = content.find("---", 3)
    if end_idx == -1:
        return False

    fm = content[3:end_idx]
    body = content[end_idx + 3:]

    fm = re.sub(r"^date:.*$", f"date: {date_val}", fm, flags=re.MULTILINE)
    fm = re.sub(r"^lastmod:.*$", f"lastmod: {mtime_val}", fm, flags=re.MULTILINE)

    new_content = "---" + fm + "---" + body
    try:
        with open(content_path, "w", encoding="utf-8") as f:
            f.write(new_content)
    except OSError:
        return False
    return True


def process_all_notes(
    source_root: str,
    config: dict,
    deepseek_client_func: Callable[[str, dict], str],
    hash_cache_path: str = ".hash_cache.json",
) -> None:
    """Orchestrate the full incremental processing pipeline.

    1. Compare source directory against the hash cache to find changes.
    2. Call ``process_single_note`` for every new or modified file.
    3. Remove output files that correspond to deleted source notes.
    4. Persist the updated hash cache.

    If any DeepSeek API call fails, processing is terminated immediately and
    the exception is re-raised with the offending source path in the message.

    Args:
        source_root: Root directory of the Obsidian notes.
        config: Full application configuration dict.
        deepseek_client_func: Callable ``(content: str, config: dict) -> str``.
        hash_cache_path: Path to the hash cache JSON file.
    """
    # Expose source repo path for Git-timestamp lookups.
    # source_root is the notes subdirectory; walk up to find the actual
    # git repository root (where .git lives).
    git_root = os.path.dirname(os.path.abspath(source_root))
    while git_root and not os.path.isdir(os.path.join(git_root, ".git")):
        parent = os.path.dirname(git_root)
        if parent == git_root:
            git_root = ""
            break
        git_root = parent
    if git_root:
        config["_source_repo_dir"] = git_root
    else:
        config["_source_repo_dir"] = os.path.abspath(source_root)

    # Auto-detect wiki_image_lookup: explicit config takes priority;
    # otherwise generate rules from .obsidian/app.json.
    if "wiki_image_lookup" not in config.get("processing", {}).get("image_handling", {}):
        config.setdefault("_wiki_image_lookup", _build_wiki_lookup(source_root, config))
    else:
        config["_wiki_image_lookup"] = config["processing"]["image_handling"]["wiki_image_lookup"]

    # Generate .file_times.json from local vault (no-op in CI)
    _generate_file_times_cache(config)

    processing_cfg = config.get("processing", {})
    force = processing_cfg.get("force_reprocess_all", False)
    deepseek_cache_path = processing_cfg.get(
        "deepseek_cache_file", ".deepseek_cache.json"
    )
    deepseek_cache = load_deepseek_cache(deepseek_cache_path)

    if force:
        print("force_reprocess_all = true: deleting cache and reprocessing all files")
        # Load old cache before deleting it, to detect files removed from source
        old_cache = load_hash_cache(hash_cache_path)
        current_files = set(public_paths(source_root, config))
        to_delete = sorted(set(old_cache.keys()) - current_files)
        if to_delete:
            print(f"Files to delete ({len(to_delete)}):")
            for p in to_delete:
                print(f"  - {p}")
        if os.path.isfile(hash_cache_path):
            os.remove(hash_cache_path)
            print(f"  removed {hash_cache_path}")
        to_process = sorted(current_files)
    else:
        to_process, to_delete = get_files_to_process(source_root, hash_cache_path, config)

    only_paths = processing_cfg.get("_only_paths") or config.get("_only_paths", [])
    if only_paths:
        available = set(public_paths(source_root, config))
        missing = sorted(set(only_paths) - available)
        if missing:
            raise FileNotFoundError(f"Requested source note(s) not found: {missing}")
        to_process = sorted(set(only_paths))
        to_delete = []
        print(f"Limiting local processing to {len(to_process)} requested note(s)")

    for rel_path in to_process:
        source_path = os.path.join(source_root, rel_path)
        try:
            process_single_note(
                source_path,
                rel_path,
                source_root,
                config,
                deepseek_client_func,
                deepseek_cache,
            )
        except Exception:
            print(f"ERROR: Failed to process {rel_path}, aborting.")
            raise

    content_dir = config.get("output", {}).get("content_dir", "content")
    if to_delete:
        for rel_path in to_delete:
            dest_path = os.path.join(content_dir, rel_path)
            if os.path.isfile(dest_path):
                os.remove(dest_path)
                print(f"Deleted: {dest_path}")

    # Lightweight date update for unchanged files (no DeepSeek cost).
    # Their content stays the same but front matter timestamps are
    # refreshed from the source (git log or vault mtimes).
    all_current = set(public_paths(source_root, config))
    unchanged = sorted(all_current - set(to_process))
    if unchanged:
        print(f"Updating front matter dates for {len(unchanged)} "
              f"unchanged file(s) ...")
        updated = 0
        for rel_path in unchanged:
            source_path = os.path.join(source_root, rel_path)
            dest_path = os.path.join(content_dir, rel_path)
            if _lightweight_date_update(dest_path, config, source_path, rel_path):
                updated += 1
        if updated:
            print(f"  Updated {updated} file(s)")

    # Ensure every content subdirectory has an _index.md so Hugo treats
    # them as proper sections (needed for tree-nav recursion).
    _ensure_section_indexes(content_dir)

    # Remove orphan content files that exist in content/ but not in source
    source_rel_paths = set(public_paths(source_root, config))
    orphan_count = 0
    for filepath in Path(content_dir).rglob("*.md"):
        rel = filepath.relative_to(content_dir).as_posix()
        if filepath.name == "_index.md":
            continue
        if rel in ("about.md", "guestbook.md"):
            continue
        if rel not in source_rel_paths:
            os.remove(str(filepath))
            print(f"Deleted (orphan): {rel}")
            orphan_count += 1
    if orphan_count:
        print(f"  removed {orphan_count} orphan content file(s)")

    # Build new cache and collect mtimes
    new_cache: Dict[str, str] = {}
    mtimes: Dict[str, str] = {}
    for rel_path in public_paths(source_root, config):
        abs_path = os.path.join(source_root, rel_path)
        new_cache[rel_path] = compute_processing_hash(abs_path)
        mtime = get_local_file_time(config, rel_path)
        if mtime:
            mtimes[rel_path] = mtime
    save_hash_cache(hash_cache_path, new_cache, mtimes)
    current_rel_paths = set(new_cache.keys())
    pruned_deepseek_cache = {
        path: value
        for path, value in deepseek_cache.items()
        if path in current_rel_paths
    }
    save_deepseek_cache(deepseek_cache_path, pruned_deepseek_cache)

    # Copy personal images from vault (avatar, body illustration)
    copy_personal_images(config)

    # Reset force_reprocess_all so subsequent runs are incremental
    if force:
        processing_cfg["force_reprocess_all"] = False
        _save_processing_config(config)
        print("force_reprocess_all reset to false")

    print("Processing complete.")


def _ensure_section_indexes(content_dir: str) -> None:
    """Walk the Hugo content directory and create ``_index.md`` for any
    subdirectory that lacks one.

    This ensures Hugo treats nested directories as proper *sections*,
    which is required for the recursive tree-nav partial to work.
    """
    for root, dirs, _files in os.walk(content_dir):
        # Skip the content root itself (it already has _index.md)
        if root == content_dir:
            continue
        indexPath = os.path.join(root, "_index.md")
        if not os.path.isfile(indexPath):
            section_name = os.path.basename(root)
            with open(indexPath, "w", encoding="utf-8") as f:
                f.write(f"---\ntitle: \"{section_name}\"\n---\n")
            print(f"  [section] created _index.md for {os.path.relpath(root, content_dir)}")


_FILE_TIMES_PATH = ".file_times.json"


def _build_wiki_lookup(source_root: str, config: dict) -> List[dict]:
    """Build wiki image lookup rules from an Obsidian vault's attachment
    configuration and project config.

    Priority of lookup rules:

    1. ``same_dir`` — always added first.
    2. From ``.obsidian/app.json`` ``attachmentFolderPath`` (if present):

       - ``./attachments`` (starts with ``./``) → ``global`` strategy at
         ``<vault_root>/attachments/`` (relative to vault root).
       - ``attachments`` (no ``./``) → ``relative_subdir`` subdir
         ``attachments/`` (relative to each note's directory).
       - Also tries ``relative_subdir`` with ``../attachments`` and
         ``../attachments/images`` for notes nested deeper.

    3. Fallback default: ``same_dir`` + ``relative_subdir`` subdir
       ``attachments`` + ``relative_subdir`` subdir ``attachments/images``.

    4. If ``config.image_handling.source_images_dir`` is set, also add a
       ``global`` strategy at ``<repo_root>/<source_images_dir>``.

    Returns:
        Ordered list of lookup-strategy dicts.
    """
    strategies: List[dict] = [{"type": "same_dir"}]

    # The .obsidian/ directory lives in the repo root (one level above the
    # notes subdirectory).  Try the parent first, then fall back to
    # source_root directly in case the notes *are* the repo root.
    repo_root = os.path.dirname(source_root)
    raw = get_attachment_folder(repo_root)
    if raw is None:
        raw = get_obsidian_attachment_config(source_root)
    if raw:
        subdir = raw.lstrip("./")
        if subdir:
            # Always add note-relative lookup (most common actual location)
            strategies.append({"type": "relative_subdir", "subdir": subdir})
            # If the config path was ./xxx, also try vault-root global
            if raw.startswith("./"):
                global_dir = os.path.normpath(os.path.join(repo_root, subdir))
                strategies.append({"type": "global", "dir": global_dir})
        # Also try common parent-relative patterns
        strategies.append(
            {"type": "relative_subdir", "subdir": "../attachments"}
        )
        strategies.append(
            {"type": "relative_subdir", "subdir": "../attachments/images"}
        )
    else:
        strategies.append(
            {"type": "relative_subdir", "subdir": "attachments"}
        )
        strategies.append(
            {"type": "relative_subdir", "subdir": "attachments/images"}
        )
        strategies.append(
            {"type": "relative_subdir", "subdir": "../attachments"}
        )
        strategies.append(
            {"type": "relative_subdir", "subdir": "../attachments/images"}
        )

    # Add repo-level global strategy from source_images_dir config (optional)
    img_dir = config.get("processing", {}).get("image_handling", {}).get("source_images_dir", "")
    if img_dir:
        global_dir = os.path.normpath(os.path.join(repo_root, img_dir))
        if os.path.isdir(global_dir):
            strategies.append({"type": "global", "dir": global_dir})

    return strategies


def _get_date_from_file_times(config: dict, rel_path: str) -> Optional[str]:
    """Read the creation date of a note from the cached ``.file_times.json``."""
    if not os.path.isfile(_FILE_TIMES_PATH):
        return None
    try:
        with open(_FILE_TIMES_PATH, "r", encoding="utf-8") as f:
            times: Dict[str, str] = json.load(f)
        # .file_times.json uses paths relative to the vault root, but
        # rel_path is relative to source_root (e.g. "2 Notes/…").
        # Try with the notes_subdir prefix first.
        notes_subdir = config.get("source", {}).get("notes_subdir", "")
        for candidate in (rel_path, os.path.join(notes_subdir, rel_path)):
            val = times.get(candidate)
            if val:
                return val
        return None
    except (json.JSONDecodeError, OSError):
        return None


def _generate_file_times_cache(config: dict) -> None:
    """Scan the local vault (if accessible) and persist creation times for
    all ``.md`` files as ``.file_times.json``.

    In CI (no local vault), falls back to using ``git log`` on the cloned
    source repository to extract per-file last-modification dates.

    The generated file is synced to the ``processed-cache`` branch so that
    subsequent runs (CI and local) can use the same timestamps.
    """
    vault = os.getenv("OBSIDIAN_VAULT_PATH") or ""
    if not vault:
        vault = config.get("processing", {}).get("local_vault_path", "")

    if vault and os.path.isdir(vault):
        print(f"Generating .file_times.json from vault: {vault}")
        times: Dict[str, str] = {}
        notes_subdir = config.get('source', {}).get('notes_subdir', '')
        notes = Path(vault) / notes_subdir
        for name in public_paths(notes, config):
            filepath = notes / name
            rel = filepath.relative_to(vault).as_posix()
            try:
                ts = filepath.stat().st_mtime
            except OSError:
                ts = filepath.stat().st_ctime
            dt = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone()
            times[rel] = dt.strftime("%Y-%m-%dT%H:%M:%S%z")
        with open(_FILE_TIMES_PATH, "w", encoding="utf-8") as f:
            json.dump(times, f, indent=2, ensure_ascii=False)
        print(f"  Wrote {len(times)} entries to {_FILE_TIMES_PATH}")
        return

    # CI fallback: use git log on the cloned source repository
    source_repo_dir = config.get("_source_repo_dir", "")
    if not source_repo_dir or not os.path.isdir(os.path.join(source_repo_dir, ".git")):
        print("No local vault or source repo (.git not found); "
              "skipping .file_times.json generation")
        return

    notes_subdir = config.get("source", {}).get("notes_subdir", "")
    print(f"Generating .file_times.json from git log (repo: {source_repo_dir}) ...")
    times: Dict[str, str] = {}
    try:
        result = subprocess.run(
            ["git", "-c", "core.quotePath=false", "-C", source_repo_dir, "log",
             "--name-only", "--format=%ai", '--', notes_subdir or '.'],
            capture_output=True, text=True, timeout=60,
        )
        if result.returncode == 0:
            current_date: Optional[str] = None
            for line in result.stdout.splitlines():
                line = line.strip()
                if not line:
                    continue
                # ISO date line: "2026-06-27 14:23:39 +0800"
                if re.match(r"^\d{4}-\d{2}-\d{2}\s", line) and ":" in line:
                    parts = line.split()
                    if len(parts) >= 3:
                        tz = parts[2].replace(":", "")
                        current_date = f"{parts[0]}T{parts[1]}{tz}"
                    else:
                        current_date = line
                    continue
                if current_date and line.endswith(".md"):
                    # Only record the FIRST (most recent) occurrence
                    if notes_subdir and line.startswith(notes_subdir + "/"):
                        rel = line
                    elif notes_subdir:
                        # File not in notes_subdir — skip
                        continue
                    else:
                        rel = line
                    relative_note = rel[len(notes_subdir) + 1:] if notes_subdir else rel
                    if is_private(relative_note, config):
                        continue
                    if rel not in times:
                        times[rel] = current_date
        else:
            print(f"  git log failed (rc={result.returncode}), skipping")
            return
    except (subprocess.SubprocessError, OSError) as e:
        print(f"  git log failed: {e}, skipping")
        return

    if times:
        with open(_FILE_TIMES_PATH, "w", encoding="utf-8") as f:
            json.dump(times, f, indent=2, ensure_ascii=False)
        print(f"  Wrote {len(times)} entries to {_FILE_TIMES_PATH}")
    else:
        print("  No .md files found via git log; .file_times.json not written")


def copy_personal_images(config: dict) -> None:
    """Copy personal images (avatar, body illustration) from vault to static/.

    Reads source paths from ``config.processing.personal_images``,
    resolves them relative to the vault root, and copies them to
    ``static/<target_static_dir>/images/<target>`` so Hugo can serve them.

    If the local vault is inaccessible the copy is skipped; this is
    expected in CI where personal images are already persisted in the
    ``processed-cache`` branch.
    """
    vault = config.get("processing", {}).get("local_vault_path", "")
    if not vault or not os.path.isdir(vault):
        print("Local vault not found; skipping personal image copy")
        return

    personal_images = config.get("processing", {}).get("personal_images", {})
    if not personal_images:
        print("No personal_images configured; skipping")
        return

    target_static_dir = (
        config.get("processing", {})
        .get("image_handling", {})
        .get("target_static_dir", "static")
    )

    for key, img_cfg in personal_images.items():
        source_path = img_cfg.get("source", "")
        target_name = img_cfg.get("target", "")
        if not source_path or not target_name:
            print(f"  [personal_image] skipping {key}: missing source or target")
            continue

        source_abs = os.path.join(vault, source_path)
        target_abs = os.path.join(target_static_dir, "images", target_name)

        if not os.path.isfile(source_abs):
            print(f"  [personal_image] source not found: {source_abs}")
            continue

        os.makedirs(os.path.dirname(target_abs), exist_ok=True)
        shutil.copy2(source_abs, target_abs)
        print(f"  [personal_image] copied: {source_path} -> {target_abs}")


def _save_processing_config(config: dict, config_path: str = "config.yaml") -> None:
    """Persist the in-memory config changes (e.g. force_reprocess_all) back
    to the YAML file on disk. Internal keys (prefixed with ``_``) are
    stripped before serialisation."""
    import yaml as _yaml
    clean = {k: v for k, v in config.items() if not k.startswith("_")}
    with open(config_path, "w", encoding="utf-8") as f:
        _yaml.dump(clean, f, default_flow_style=False, allow_unicode=True)
    print(f"Config written back to {config_path}")


def _to_slug(text: str) -> str:
    text = re.sub(r"[^\w\s\u4e00-\u9fff\-]", "", text)
    text = re.sub(r"[\s_]+", "-", text.strip())
    return text.lower()


def generate_navigation_json(content_dir: str = "content") -> None:
    """Scan the ``content/`` directory and write a tree-structured JSON
    to ``static/navigation.json`` for the sidebar tree navigation.

    The JSON structure:
    ::

        [
          {
            "title": "AI",
            "url": "/ai/",
            "children": [
              {
                "title": "0 基础",
                "children": [
                  { "title": "1 Agent基础必知必会", "url": "/ai/1-agent基础必知必会/" },
                  …
                ]
              },
              { "title": "link", "url": "/ai/link/" }
            ]
          },
          …
        ]
    """
    root = Path(content_dir)
    tree = _build_tree(root)
    nav_path = Path("static/navigation.json")
    nav_path.parent.mkdir(parents=True, exist_ok=True)
    with open(nav_path, "w", encoding="utf-8") as f:
        json.dump(tree, f, indent=2, ensure_ascii=False)
    print(f"Wrote navigation tree ({_count_nodes(tree)} nodes) to {nav_path}")


def _build_tree(dir_path: Path) -> list:
    """Recursively build a navigation tree for *dir_path*."""
    nodes: list = []
    entries = sorted(dir_path.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
    for entry in entries:
        if entry.name.startswith("."):
            continue
        if entry.is_dir():
            children = _build_tree(entry)
            node: dict = {"title": entry.name}
            section = _get_section(entry)
            if section:
                node["url"] = f"/{section}/"
            if children:
                node["children"] = children
            if children or section:
                nodes.append(node)
        elif entry.suffix == ".md" and entry.name not in ("_index.md", "about.md"):
            name = entry.stem
            slug = _to_slug(name)
            section = _get_section(entry)
            url = f"/{section}/{slug}/" if section else f"/{slug}/"
            nodes.append({"title": name, "url": url})
    return nodes


def _get_section(path: Path) -> str:
    """Return the first content-directory segment for *path*, e.g. ``"AI"``
    for ``content/AI/0 基础/…``."""
    parts = path.relative_to("content").parts
    return parts[0] if parts else ""


def _count_nodes(nodes: list) -> int:
    """Count all leaf (url-carrying) nodes recursively."""
    count = 0
    for node in nodes:
        if "url" in node:
            count += 1
        if "children" in node:
            count += _count_nodes(node["children"])
    return count
