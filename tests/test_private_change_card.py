"""Synthetic UI only: no private user content or credentials in artifacts."""
import base64
import json
from pathlib import Path
import re
import unittest

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from cryptography.hazmat.primitives import hashes
from playwright.sync_api import sync_playwright


class PrivateChangesBrowserTests(unittest.TestCase):
    def test_sidebar_preview_more_links_lock_and_mobile(self):
        note_id = 'a' * 64
        payload = {'renderer': 'hugo', 'assets': {}, 'folders': [
            {'name': '', 'notes': [{'id': note_id, 'title': 'Fixture root note', 'html': '<p>Fixture body</p>'}]}
        ], 'recent_changes': [
            {'title': f'Fixture change {i}', 'time': '2026-12-14T10:00:00+08:00',
             'type': 'modified' if i < 19 else 'deleted', 'commit': f'{i:040x}',
             'message': '<script>window.changeXss=true</script>',
             'note_id': note_id if i < 19 else None} for i in range(20)
        ]}
        secret = 'fixture-only-password'
        salt, iv = b'1234567890abcdef', b'123456789012'
        key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=600000).derive(secret.encode())
        encode = lambda b: base64.b64encode(b).decode()
        envelope = json.dumps({'version': 1, 'kdf': 'PBKDF2-SHA256', 'iterations': 600000,
                               'salt': encode(salt), 'iv': encode(iv),
                               'ciphertext': encode(AESGCM(key).encrypt(iv, json.dumps(payload).encode(), None))})
        template = Path('layouts/_default/private-space.html').read_text()
        shell = re.sub(r'{{.*?}}', '', template, flags=re.S)
        shell = re.sub(r'<script.*?</script>|<link[^>]*>', '', shell, flags=re.S)
        shell = re.sub(r'data-bundle-url="[^"]*"', 'data-bundle-url="/bundle.json"', shell)
        css = '\n'.join(Path(p).read_text() for p in (
            'assets/css/blog-list-redesign.css', 'assets/css/private-space.css'))
        shell = '<style>body{margin:0}button{font:inherit}</style><style>' + css + '</style><button id="mobileMenuButton">目录</button>' + shell + '<script src="/reader.js"></script>'
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            for width in (1440, 390):
                for theme in ('light', 'dark'):
                    context = browser.new_context(viewport={'width': width, 'height': 1000}, color_scheme=theme)
                    def route(request):
                        path = request.request.url.split('private.fixture', 1)[-1]
                        if path == '/bundle.json':
                            request.fulfill(body=envelope, content_type='application/json')
                        elif path == '/reader.js':
                            request.fulfill(body=Path('assets/js/private-space.js').read_text(), content_type='text/javascript')
                        else:
                            request.fulfill(body=shell, content_type='text/html')
                    context.route('**/*', route)
                    page = context.new_page()
                    page.goto('https://private.fixture/')
                    page.locator('[data-private-ready]').wait_for()
                    self.assertEqual(page.locator('[data-private-changes]').inner_text(), '')
                    page.locator('input[type=password]').fill(secret)
                    page.locator('[data-private-submit]').click()
                    page.locator('[data-private-workspace]').wait_for(state='visible')
                    card = page.locator('[data-private-changes-panel]')
                    self.assertTrue(card.is_visible())
                    self.assertEqual(page.locator('.private-space-change:visible').count(), 3)
                    page.locator('[data-private-changes] summary').click()
                    self.assertEqual(page.locator('.private-space-change:visible').count(), 20)
                    self.assertEqual(page.locator('[data-private-changes] script').count(), 0)
                    self.assertIsNone(page.evaluate('window.changeXss'))
                    self.assertEqual(page.locator('[data-change-note-id]').count(), 19)
                    page.locator('[data-change-note-id]').first.click()
                    self.assertEqual(page.locator('[data-private-content]').inner_text(), 'Fixture body')
                    page.locator('[data-private-lock]').click()
                    self.assertFalse(card.is_visible())
                    self.assertEqual(page.locator('[data-private-changes]').inner_text(), '')
                    context.close()
            browser.close()
