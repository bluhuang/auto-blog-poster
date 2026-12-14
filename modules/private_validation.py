"""Verify the real encrypted site without saving decrypted browser artifacts."""
import functools
import base64
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import threading

from playwright.sync_api import sync_playwright
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from modules.site_validator import _QuietStaticHandler, _StaticServer, _assert_article_lists


class _ListMetadata(HTMLParser):
    """Retain only structural counts from an in-memory decrypted article."""

    def __init__(self, html):
        super().__init__()
        self.data = dict(ul=0, ol=0, li=0, input=0, checked=0, starts=[])
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in ('ul', 'ol', 'li'):
            self.data[tag] += 1
        if tag == 'ol':
            self.data['starts'].append(int(attrs.get('start', 1)))
        if tag == 'input' and attrs.get('type') == 'checkbox':
            self.data['input'] += 1
            self.data['checked'] += 'checked' in attrs


def _expected_list_metadata(config):
    cfg = config['private_space']
    public_dir = Path(config.get('validation', {}).get('public_dir', 'public'))
    envelope = json.loads((public_dir / cfg.get('bundle_path', 'private-space/bundle.json')).read_text())
    key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32,
        salt=base64.b64decode(envelope['salt']), iterations=envelope['iterations']).derive(
            os.environ[cfg.get('password_env', 'PRIVATE_SPACE_PASSWORD')].encode())
    payload = json.loads(AESGCM(key).decrypt(base64.b64decode(envelope['iv']),
        base64.b64decode(envelope['ciphertext']), None))
    return ({note['id']: _ListMetadata(note['html']).data
             for folder in payload['folders'] for note in folder['notes']},
            [{key: change.get(key) for key in ('note_id', 'type', 'commit')}
             for change in payload.get('recent_changes', [])])


def validate_private_space(config):
    cfg = config.get('private_space', {})
    if not cfg.get('enabled', False):
        return
    validation = config.get('validation', {})
    host, port = validation.get('host', '127.0.0.1'), int(validation.get('port', 1314))
    base_path = '/' + validation.get('base_path', '').strip('/')
    handler = functools.partial(
        _QuietStaticHandler,
        directory=str(Path(validation.get('public_dir', 'public')).resolve()),
        mount_path=base_path,
    )
    server = _StaticServer((host, port), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = f'http://{host}:{port}'
    stage = 'starting'
    try:
        stage = 'encrypted list metadata'
        expected_lists, expected_changes = _expected_list_metadata(config)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            for viewport, color_scheme in (
                ({'width': 1440, 'height': 1000}, 'light'),
                ({'width': 1440, 'height': 1000}, 'dark'),
                ({'width': 390, 'height': 844}, 'light'),
                ({'width': 390, 'height': 844}, 'dark'),
            ):
                stage = 'shared framework'
                context = browser.new_context(viewport=viewport, color_scheme=color_scheme)
                external = []
                context.on('request', lambda request: external.append(request.url)
                           if not request.url.startswith((origin + '/', 'blob:', 'data:')) else None)
                page = context.new_page()
                page.goto(origin + base_path + '/' + cfg.get('url', 'private-space/'), wait_until='networkidle')
                assert page.locator('header.site-header').is_visible()
                assert page.locator('footer').count() == 1
                assert page.locator('.library-shell .article-page-redesign .article-content-card .article-content').count() == 1
                tree = page.locator('[data-private-tree]')
                assert tree.inner_text() == ''
                assert not page.locator('[data-private-workspace]').is_visible()
                assert page.locator('[data-private-changes]').inner_text() == ''
                assert not page.locator('[data-private-changes-panel]').is_visible()
                stage = 'wrong password'
                page.locator('input[type=password]').fill('invalid-private-space-test-password')
                page.locator('[data-private-submit]').click()
                page.locator('[data-private-status].is-error').wait_for()
                assert tree.inner_text() == ''
                stage = 'unlock'
                page.locator('input[type=password]').fill(os.environ[cfg.get('password_env', 'PRIVATE_SPACE_PASSWORD')])
                page.locator('[data-private-submit]').click()
                page.locator('[data-private-workspace]').wait_for(state='visible')
                stage = 'encrypted change card'
                assert page.locator('[data-private-changes] .private-space-change').count() == len(expected_changes)
                assert len(expected_changes) <= 20
                if viewport['width'] < 821:
                    assert page.locator('[data-private-changes-panel]').evaluate('(panel) => !!panel.closest("[data-private-mobile-tree-host]")')
                else:
                    assert page.locator('[data-private-changes-panel]').evaluate('(panel) => !!panel.closest("[data-private-desktop-tree-host]")')
                for button in page.locator('[data-change-note-id]').all():
                    button.evaluate('(button) => button.click()')
                    assert page.locator('[data-private-note-title]').inner_text().strip()
                stage = 'article rendering'
                assert tree.locator('[data-note-id]').count() == len(expected_lists)
                if expected_lists:
                    tree.locator('[data-note-id]').first.evaluate('''button => {
                        for (let parent = button.parentElement; parent; parent = parent.parentElement)
                            if (parent.localName === 'details') parent.open = true;
                    }''')
                    tree.locator('[data-note-id]').first.click()
                    stage = 'article body'
                    assert page.locator('[data-private-content]').inner_text().strip()
                stage = 'article math'
                assert page.locator('[data-private-content] .katex-error').count() == 0
                stage = 'article title'
                assert page.locator('.article-title[data-private-note-title]').inner_text().strip()
                note_ids = tree.locator('[data-note-id]').evaluate_all('(nodes) => nodes.map(node => node.dataset.noteId)')
                assert set(note_ids) == set(expected_lists)
                for index, note_id in enumerate(note_ids):
                    stage = f'article lists {index + 1}/{len(note_ids)}'
                    tree.locator(f'[data-note-id="{note_id}"]').evaluate('(button) => button.click()')
                    assert tree.locator('[aria-current="page"]').get_attribute('data-note-id') == note_id
                    assert _assert_article_lists(page) == expected_lists[note_id]
                    assert page.locator('[data-private-content] .katex-error').count() == 0
                stage = 'same-origin resources'
                assert not external
                stage = 'storage and lock'
                assert page.evaluate('Object.keys(localStorage).every(key => key === "theme") && sessionStorage.length === 0')
                page.locator('[data-private-lock]').click()
                assert tree.inner_text() == ''
                assert page.locator('[data-private-content]').inner_text() == ''
                assert page.locator('[data-private-changes]').inner_text() == ''
                assert not page.locator('[data-private-changes-panel]').is_visible()
                assert page.locator('#article-toc-nav').inner_text() == ''
                assert page.locator('#article-toc-drawer-nav').inner_text() == ''
                context.close()
            browser.close()
    except Exception:
        # Playwright call logs may contain fill() arguments. Never propagate
        # them to public Actions logs when the argument is a password.
        raise RuntimeError(f'Private Space browser verification failed ({stage})') from None
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)
    print(f'Private Space browser checks passed ({len(expected_lists)} notes, desktop/mobile, light/dark).')
