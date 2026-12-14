# Private Space

`config.yaml` is the canonical configuration. `private_space.source_dir` selects
one shared directory relative to `source.notes_subdir`. Its outer name is omitted
from the reader tree; all subdirectories are discovered recursively. Retired
paths are isolation/cleanup rules only, not additional content sources. These notes never enter
the public Markdown pipeline, AI API, public navigation, search, RSS, sitemap,
homepage, or plaintext processed cache. The library shows only a generic link.

Set the Actions secret named by `private_space.password_env` (by default
`PRIVATE_SPACE_PASSWORD`). Never commit the password. A missing password or
unresolved private reference stops deployment, rather than falling back to
public content. Private Markdown uses the same Hugo markup configuration and
render hooks as public articles. Its temporary source, rendered fragments and
Hugo caches stay in an isolated owner-only temporary directory, which is
removed on success or failure. Only encrypted content is published, as a single
AES-256-GCM authenticated ciphertext with PBKDF2-SHA256 key derivation.

Shared Markdown can embed notes and attachments **inside the shared directory
only**. Resolution follows the note-relative Obsidian attachment setting and
unambiguous basenames within that boundary. Symlinks, hidden metadata,
incomplete iCloud downloads and sync-conflict copies stop the build. Missing
embeds stop publication; unresolved ordinary WikiLinks become plain labels.
Python/Shell fences are rendered, never executed by the private pipeline.

The sidebar change card is populated from real Git commits and encrypted with
the articles. It previews three records, expands to at most 20, and links to
existing notes. Pure bulk directory moves are summarized as a rename event,
not content edits. Commit authors are deliberately not presented as editors.
Locking destroys the card along with decrypted article/attachment data.

Public incremental processing defaults to raw Markdown (`deepseek_enabled:
false`). Existing unchanged article bodies and valid AI caches are preserved.
`--with-deepseek` (or the explicit workflow input) opts changed public notes in;
`--without-deepseek` forces raw processing. `--deepseek-cache-only` remains an
explicit legacy cache-repair mode. Raw publication stores a normal completed
content hash and never schedules an automatic AI rewrite on the next build.

The unlock page reuses the blog's shared layout, header, stylesheet and article
components, while omitting telemetry, third-party scripts and comments. It loads
only same-origin reading scripts. Passwords, keys,
decrypted text, and attachment blobs are not written to browser storage; locking
or leaving the page clears the reader. Unchanged public notes retain their
normal incremental cache. Private notes are not sent to DeepSeek.

Test with `python -m unittest discover -s tests -p 'test_*.py'` and the browser
fixture `node scripts/check_private_space_ui.cjs` (requires Playwright on the
Node module path). `npm ci` and `bash scripts/regenerate-theme.sh` prepare the
local math renderer before Hugo builds.

Previously public copies are not made private merely by adding encryption.
Clean old generated Git history, Actions logs and artifacts separately, and
keep any recovery backup outside public repositories. External forks, saved
copies, search-engine caches and GitHub's retained objects require separate
coordination; rewriting branch history cannot guarantee their deletion.

Password rotation only protects the newly generated bundle. Old encrypted
bundles remain in `gh-pages` history and possibly retained build artifacts;
they remain decryptable with the old password. Rotation does not revoke
previously obtained copies. No history rewriting is performed automatically.
