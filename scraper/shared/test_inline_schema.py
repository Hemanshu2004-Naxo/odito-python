"""Run from python_workers/:  python -m unittest scraper.shared.test_inline_schema"""
import unittest

from bs4 import BeautifulSoup

from scraper.shared.page_structure_signals import extract_inline_schema, extract_page_structure_signals


class InlineSchemaTests(unittest.TestCase):
    def test_microdata_genesis_astra_style(self):
        html = ('<article itemscope itemtype="https://schema.org/CreativeWork"><header>'
                '<span itemprop="author" itemscope itemtype="http://schema.org/Person">x</span></header></article>'
                '<div itemtype="https://schema.org/BlogPosting https://schema.org/WebPage"></div>')
        self.assertEqual(extract_inline_schema(BeautifulSoup(html, 'lxml')),
                         {'microdata_types': ['BlogPosting', 'CreativeWork', 'Person', 'WebPage'], 'rdfa_types': []})

    def test_rdfa_with_vocab_and_prefix(self):
        html = ('<div vocab="https://schema.org/"><article typeof="BlogPosting"></article></div>'
                '<span typeof="schema:Article"></span><span typeof="foaf:Person"></span>')
        self.assertEqual(extract_inline_schema(BeautifulSoup(html, 'lxml'))['rdfa_types'], ['Article', 'BlogPosting'])

    def test_signals_include_it(self):
        sig = extract_page_structure_signals(BeautifulSoup('<p>plain</p>', 'lxml'), [], gravatar_checker=None)
        self.assertEqual(sig['inline_schema'], {'microdata_types': [], 'rdfa_types': []})



class PostBodyFlagTests(unittest.TestCase):
    def test_block_theme_comments_and_query_loop_are_not_post_body(self):
        html = ('<main><h1 class="wp-block-post-title">T</h1><div class="entry-content wp-block-post-content">'
                '<h2>A</h2><h4>B</h4></div><div class="wp-block-comments"><h2>Comments</h2></div>'
                '<div class="wp-block-query"><h2>More posts</h2></div></main>'
                '<div class="entry-content-wrap"><h3>Not a token match</h3></div>')
        out = extract_page_structure_signals(BeautifulSoup(html, 'lxml'), [], gravatar_checker=None)['heading_outline']
        self.assertEqual([(h['text'], h['region'], h['in_post_content']) for h in out],
                         [('T', 'content', False), ('A', 'content', True), ('B', 'content', True),
                          ('Comments', 'content', False), ('More posts', 'content', False),
                          ('Not a token match', 'content', False)])


if __name__ == '__main__':
    unittest.main()
