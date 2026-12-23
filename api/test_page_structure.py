"""POST /api/page-structure-signals: shared extractor on a fetched page (no network: fake fetch).

Run from python_workers/:  python -m unittest api.test_page_structure -v
"""
import asyncio
import os
import unittest

from api.page_structure import PageStructureRequest, collect, router, with_cache_bust, CACHE_BUST_PARAM
from api.safe_fetch import FetchError

FIXTURES = os.path.normpath(os.path.join(os.path.dirname(__file__), '..', '..', 'test-fixtures', 'author-schema-fix'))


def read(name):
    with open(os.path.join(FIXTURES, name), encoding='utf-8') as f:
        return f.read()


class PageStructureTests(unittest.TestCase):
    def test_page_type_status_says_page_types_are_available(self):
        paths = {r.path: r for r in router.routes}
        self.assertIn('/api/page-type-status', paths)
        self.assertEqual(paths['/api/page-type-status'].endpoint(), {'success': True, 'page_types': True})

    def test_cache_bust_replaces_old_param(self):
        u = with_cache_bust('https://a.test/p/?x=1&odito_verify=5', now=2)
        self.assertEqual(u, f'https://a.test/p/?x=1&{CACHE_BUST_PARAM}=2000')

    def test_collect_runs_shared_extractor_and_checks(self):
        pages = {
            'https://example.com/author/jane-smith/': '<html><head><meta name="robots" content="noindex, follow"></head></html>',
        }
        seen = []

        async def fake_fetch(url):
            seen.append(url)
            if url.startswith('https://example.com/how-we-audit/'):
                return read('gutenberg-good-author.html')
            if url in pages:
                return pages[url]
            raise FetchError('http_error', 'The website responded with an error (HTTP 404).')

        req = PageStructureRequest(url='https://example.com/how-we-audit/',
                                   check_urls=['https://example.com/author/jane-smith/', 'https://example.com/missing/'])
        data = asyncio.run(collect(req, fetch=fake_fetch, gravatar_checker=None))
        self.assertIn(CACHE_BUST_PARAM, seen[0])
        sig = data['signals']
        self.assertEqual(sig['schema']['page_level_types'], ['BlogPosting', 'WebPage', 'WebSite'])
        self.assertEqual(sig['author_boxes'][0]['name'], 'Jane Smith')
        self.assertEqual(len(data['graph']), 5)
        self.assertEqual(data['checks'][0], {'url': 'https://example.com/author/jane-smith/', 'ok': True,
                                              'indexable': False, 'robots': 'noindex, follow'})
        self.assertEqual(data['checks'][1]['ok'], False)
        self.assertEqual(data['checks'][1]['error'], 'http_error')


if __name__ == '__main__':
    unittest.main()
