"""Synthetic fixtures only: never save decrypted user articles as test artifacts."""
from pathlib import Path
import unittest

from playwright.sync_api import sync_playwright

from modules.private_bundle import _sanitize_rendered_html
from modules.private_hugo_renderer import render_markdown_batch
from modules.private_validation import _ListMetadata
from modules.site_validator import _assert_article_lists


FIXTURE = '''## List fixture

- A top-level item with a long sentence that must wrap correctly on a narrow mobile screen without losing its marker or overlapping the nested content.
  - A second-level item
    - A third-level item
  - Another second-level item
- An ordinary item beside tasks
- [x] Completed task
  - An ordinary child of the task
  - [ ] A nested task
- [ ] Pending task

5. Fifth item
6. Sixth item
   - A mixed unordered child
     1. An ordered grandchild

A paragraph separates the numbered lists.

```python
print("lists inside code are not markup")
```

7. Seventh item
8. Eighth item with $x^2$ and [a link](https://example.com).

- [ ] A loose task

  Its second paragraph belongs to the same task.

  - A regular nested item

- Another loose ordinary item

  Its second paragraph remains in the list.

<details><summary>Collapsed list</summary><ul><li>Intentionally collapsed</li></ul></details>
'''


class ArticleListBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rendered = render_markdown_batch({'lists': FIXTURE}, {})['lists']
        cls.css = '\n'.join(Path(path).read_text() for path in (
            'assets/css/article-reading.css', 'assets/css/article-page.css',
            'node_modules/katex/dist/katex.min.css'))
        script = Path('assets/js/private-space.js').read_text()
        cls.sanitizer = script[script.index('  function safeFragment(html) {'):
                               script.index('\n  function showNote(')]
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def render_page(self, page, html, private=False):
        page.set_content('''<style>
          * { box-sizing: border-box; }
          body { margin: 0; }
          ol, ul { list-style: none; margin: 0; padding: 0; }
        </style><nav><ul id="navigation"><li>Navigation</li></ul></nav>
        <article class="article-page article-page-redesign">
          <div class="article-content" id="article-content"></div>
        </article>''')
        page.add_style_tag(content=self.css)
        if private:
            page.evaluate('''html => {
              const assetUrls = new Map(), assetTypes = new Map(), notes = new Map();
              const showNote = () => {};
            ''' + self.sanitizer + '''
              document.querySelector('.article-content').replaceChildren(safeFragment(html));
            }''', html)
        else:
            page.locator('.article-content').evaluate('(root, html) => {root.innerHTML = html}', html)

    def test_public_and_private_lists_match_in_all_viewports_and_themes(self):
        for width, height in ((1440, 1000), (390, 844)):
            for theme in ('light', 'dark'):
                with self.subTest(width=width, theme=theme):
                    context = self.browser.new_context(viewport={'width': width, 'height': height}, color_scheme=theme)
                    page = context.new_page()
                    results = []
                    for private in (False, True):
                        html = _sanitize_rendered_html(self.rendered) if private else self.rendered
                        self.render_page(page, html, private)
                        page.locator('html').evaluate('(root, dark) => root.classList.toggle("dark", dark)', theme == 'dark')
                        result = _assert_article_lists(page)
                        self.assertEqual(result, _ListMetadata(self.rendered).data)
                        self.assertIn(5, result['starts'])
                        self.assertIn(7, result['starts'])
                        self.assertEqual(result['input'], 4)
                        self.assertEqual(page.locator('#navigation').evaluate('(el) => getComputedStyle(el).listStyleType'), 'none')
                        for selector, style in (('ul', 'disc'), ('ul ul', 'circle'), ('ul ul ul', 'square')):
                            self.assertEqual(page.locator('.article-content ' + selector).first.evaluate('(el) => getComputedStyle(el).listStyleType'), style)
                        self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1'))
                        results.append(result)
                    self.assertEqual(*results)
                    context.close()

    def test_browser_detects_the_original_preflight_marker_regression(self):
        page = self.browser.new_page()
        try:
            self.render_page(page, '<ul><li>Item</li></ul>')
            _assert_article_lists(page)
            page.add_style_tag(content='.article-page-redesign .article-content ul {list-style-type:none}')
            with self.assertRaisesRegex(RuntimeError, 'Article list rendering check failed'):
                _assert_article_lists(page)
        finally:
            page.close()

    def test_browser_rejects_unstyled_native_lists(self):
        page = self.browser.new_page()
        try:
            page.set_content('<div class="article-content"><ul><li>Item</li></ul></div>')
            with self.assertRaisesRegex(RuntimeError, 'Article list rendering check failed'):
                _assert_article_lists(page)
        finally:
            page.close()

    def test_frontend_validates_list_start_without_weakening_sanitization(self):
        page = self.browser.new_page()
        try:
            for value in ('5', '0', '-3', '2147483647', '-2147483648'):
                self.render_page(page, f'<ol start="{value}"><li>Item</li></ol>', private=True)
                self.assertEqual(page.locator('ol').get_attribute('start'), value)
            for value in ('', '1.5', '+5', ' 5', '5\n', '5px', '2147483648', '-2147483649', '9' * 100):
                self.render_page(page, f'<ol start="{value}"><li>Item</li></ol>', private=True)
                self.assertIsNone(page.locator('ol').get_attribute('start'))
            self.render_page(page, '<ul start="5"><li onclick="alert(1)">Item</li></ul>'
                '<script>alert(1)</script><a href="javascript:alert(1)">Bad</a>', private=True)
            self.assertIsNone(page.locator('.article-content ul').get_attribute('start'))
            self.assertEqual(page.locator('script, [onclick], a[href^="javascript:"]').count(), 0)
        finally:
            page.close()


if __name__ == '__main__':
    unittest.main()
