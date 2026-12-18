"""Rules 2026-12-10.1: author_name_bio, author_photo, heading_hierarchy_skipped, invalid_schema_type
on page_structure_signals, driven by the shared fixtures in test-fixtures/author-schema-fix/.

Run from python_workers/:
    python -m unittest scraper.workers.seo.page_analysis.rules.categories.test_structure_rules_v2026_12 -v
"""

import json
import os
import unittest

from bs4 import BeautifulSoup

from scraper.shared.page_structure_signals import extract_page_structure_signals, heading_region
from scraper.workers.seo.page_analysis.rules import structure_checks as sc
from scraper.workers.seo.page_analysis.rules.categories.content_rules import HeadingHierarchySkippedRule
from scraper.workers.seo.page_analysis.rules.categories.eeat_rules import AuthorNameBioRule, AuthorPhotoRule
from scraper.workers.seo.page_analysis.rules.categories.schema_rules import InvalidSchemaTypeRule
from shared.schema_applicability import SCHEMA_APPLICABILITY, UNIVERSAL_SCHEMAS
from shared.seo_rules_version import SEO_RULES_VERSION, SEO_RULES_CHANGES

HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURES = os.path.normpath(os.path.join(HERE, *(['..'] * 7), 'test-fixtures', 'author-schema-fix'))
JOB_ID = "64b7f3a2c9e77a0012345678"
PROJECT_ID = "64b7f3a2c9e77a0012345679"


def load_manifest():
    with open(os.path.join(FIXTURES, 'manifest.json'), encoding='utf-8') as f:
        return json.load(f)['fixtures']


def signals_for(fx):
    with open(os.path.join(FIXTURES, fx['html']), encoding='utf-8') as f:
        soup = BeautifulSoup(f.read(), 'lxml')
    entries = []
    for s in soup.find_all('script', type='application/ld+json'):
        parsed = json.loads(s.string)
        schemas = parsed['@graph'] if isinstance(parsed, dict) and '@graph' in parsed else [parsed]
        entries.append((s.string, schemas, True))
    gravatar = fx.get('gravatar') or {}
    return extract_page_structure_signals(soup, entries, gravatar_checker=lambda h: gravatar.get(h))


class SharedFixtureTests(unittest.TestCase):
    def test_fixture_dir_exists(self):
        self.assertTrue(os.path.isfile(os.path.join(FIXTURES, 'manifest.json')), FIXTURES)

    def test_each_fixture(self):
        for fx in load_manifest():
            with self.subTest(fixture=fx['name']):
                sig = signals_for(fx)
                exp = fx['expected']
                self.assertNotIn('error', sig)
                self.assertEqual(sc.is_article_page(sig, {}), exp['article_page'])
                av = sc.check_author_validation(sig)
                self.assertEqual(av['passed'], exp['author_validation']['passed'])
                self.assertEqual(av['reasons'], exp['author_validation']['reasons'])
                ph = sc.check_author_photo(sig)
                self.assertEqual(ph['passed'], exp['author_photo']['passed'])
                self.assertEqual(ph['reason'], exp['author_photo']['reason'])
                hh = sc.check_heading_hierarchy(sig)
                self.assertEqual(hh['content_errors'], exp['heading']['content_errors'])
                self.assertEqual(hh['template_errors'], exp['heading']['template_errors'])
                self.assertEqual(sig['schema']['page_level_types'], exp['page_level_types'])
                for ptype, invalid in exp['invalid_types_for'].items():
                    na = SCHEMA_APPLICABILITY[ptype]['not_applicable']
                    self.assertEqual(sc.check_invalid_schema_types(sig, na, UNIVERSAL_SCHEMAS), invalid)


class NameTests(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(sc.normalize_person_name('By Dr. Jane Smith, PhD'), 'jane smith')
        self.assertEqual(sc.normalize_person_name('Jane Smith – Editor'), 'jane smith')
        self.assertEqual(sc.normalize_person_name('Mary-Jane Watson'), 'mary-jane watson')

    def test_placeholders(self):
        self.assertEqual(sc.is_placeholder_name('admin'), (True, 'placeholder'))
        self.assertEqual(sc.is_placeholder_name('jane@example.com'), (True, 'email'))
        self.assertEqual(sc.is_placeholder_name('Naxonify', ['Naxonify']), (True, 'site_name'))
        self.assertEqual(sc.is_placeholder_name('Jane Smith', ['Naxonify']), (False, None))


class RegionTests(unittest.TestCase):
    def test_builder_widget_class_is_content(self):
        soup = BeautifulSoup('<main><div class="elementor-widget elementor-widget-heading"><h2>x</h2></div></main>', 'lxml')
        self.assertEqual(heading_region(soup.h2, True), 'content')

    def test_aside_outside_main_is_sidebar(self):
        soup = BeautifulSoup('<main><h1>a</h1></main><aside><h3>b</h3></aside>', 'lxml')
        self.assertEqual(heading_region(soup.h3, True), 'sidebar')

    def test_entry_header_inside_article_is_content(self):
        soup = BeautifulSoup('<article><header class="entry-header"><h1>t</h1></header></article>', 'lxml')
        self.assertEqual(heading_region(soup.h1, True), 'content')


class LevelShiftCase(unittest.TestCase):
    """H1 > H3 > H4 > H3 > H4: the rule reports the one real skip; the Node fix shifts whole levels."""
    def test_one_error(self):
        sig = {'heading_outline': [
            {'index': i, 'level': lv, 'text': f'h{i}', 'region': 'content', 'hidden': False}
            for i, lv in enumerate([1, 3, 4, 3, 4])]}
        self.assertEqual(sc.check_heading_hierarchy(sig)['content_errors'], ['from H1 → H3 (H2 missing)'])

    def test_hero_h1_seeds_content(self):
        sig = {'heading_outline': [
            {'index': 0, 'level': 1, 'text': 'Title', 'region': 'header', 'hidden': False},
            {'index': 1, 'level': 3, 'text': 'First', 'region': 'content', 'hidden': False}]}
        self.assertEqual(sc.check_heading_hierarchy(sig)['content_errors'], ['from H1 → H3 (H2 missing)'])


class RuleWiringTests(unittest.TestCase):
    def _normalized(self, fx):
        return {'url': fx['url'], 'page_structure_signals': signals_for(fx), 'meta_tags': {}, 'content': '',
                'headings': [], 'images': [], 'structured_data': []}

    def test_rules_emit_versioned_issues(self):
        fx = next(f for f in load_manifest() if f['name'] == 'naxonify-technical-seo')
        n = self._normalized(fx)
        a = AuthorNameBioRule().evaluate(n, JOB_ID, PROJECT_ID, fx['url'])
        p = AuthorPhotoRule().evaluate(n, JOB_ID, PROJECT_ID, fx['url'])
        h = HeadingHierarchySkippedRule().evaluate(n, JOB_ID, PROJECT_ID, fx['url'])
        self.assertEqual(len(a), 1)
        self.assertTrue(a[0]['issue_message'].startswith('Author validation failed: Author name not visible'))
        self.assertEqual(a[0]['data_path'], 'author_signals')
        self.assertEqual(p[0]['issue_message'], 'Author section missing real person photo')
        self.assertEqual(p[0]['data_path'], 'images.author_photo')
        self.assertEqual([i['data_path'] for i in h], ['headings.hierarchy'])
        for issue in a + p + h:
            self.assertEqual(issue['context']['rules_version'], SEO_RULES_VERSION)

    def test_good_author_passes(self):
        fx = next(f for f in load_manifest() if f['name'] == 'gutenberg-good-author')
        n = self._normalized(fx)
        self.assertEqual(AuthorNameBioRule().evaluate(n, JOB_ID, PROJECT_ID, fx['url']), [])
        self.assertEqual(AuthorPhotoRule().evaluate(n, JOB_ID, PROJECT_ID, fx['url']), [])

    def test_template_issue_is_separate_and_low(self):
        fx = next(f for f in load_manifest() if f['name'] == 'service-invalid-product')
        h = HeadingHierarchySkippedRule().evaluate(self._normalized(fx), JOB_ID, PROJECT_ID, fx['url'])
        self.assertEqual([(i['data_path'], i['severity']) for i in h], [('headings.hierarchy.template', 'low')])

    def test_invalid_schema_one_issue_listing_types(self):
        fx = next(f for f in load_manifest() if f['name'] == 'service-invalid-product')
        issues = InvalidSchemaTypeRule().evaluate(self._normalized(fx), JOB_ID, PROJECT_ID, fx['url'])
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]['context']['invalid_types'], ['Article', 'Product'])
        self.assertEqual(issues[0]['data_path'], 'structured_data.invalid_type')
        self.assertIn('Article, Product', issues[0]['issue_message'])

    def test_non_article_page_skips_author_rules(self):
        n = {'url': 'https://example.com/contact/', 'meta_tags': {}, 'page_structure_signals': {
            'version': 1, 'heading_outline': [], 'author_boxes': [], 'bylines': [],
            'schema': {'article_count': 0, 'article_authors': [], 'page_level_types': ['ContactPage']}}}
        self.assertEqual(AuthorNameBioRule().evaluate(n, JOB_ID, PROJECT_ID, n['url']), [])
        self.assertEqual(AuthorPhotoRule().evaluate(n, JOB_ID, PROJECT_ID, n['url']), [])

    def test_legacy_path_without_signals(self):
        # Pages crawled before this rules version keep the old behaviour until re-crawled.
        n = {'url': 'https://example.com/p/', 'headings': [
            {'tag': 'h1', 'text': 'a', 'level': 1}, {'tag': 'h3', 'text': 'b', 'level': 3}]}
        issues = HeadingHierarchySkippedRule().evaluate(n, JOB_ID, PROJECT_ID, n['url'])
        self.assertEqual(len(issues), 1)
        self.assertNotIn('rules_version', issues[0].get('context') or {})


class CrawlerPathTests(unittest.TestCase):
    """Real crawler path. JSON-LD is parsed before content analysis strips <script> tags
    (fixed in rules 2026-12-10.2). Fixtures without gravatar = no network."""
    def test_orchestrator_feeds_schema(self):
        from scraper.shared.orchestrator import extract_comprehensive_seo_data
        fx = next(f for f in load_manifest() if f['name'] == 'gutenberg-good-author')
        with open(os.path.join(FIXTURES, fx['html']), encoding='utf-8') as f:
            data = extract_comprehensive_seo_data(f.read(), fx['url'])
        sig = data['page_structure_signals']
        self.assertEqual(sig['schema']['page_level_types'], fx['expected']['page_level_types'])
        self.assertTrue(sc.check_author_validation(sig)['passed'])
        self.assertEqual(sig['version'], 2)

    def test_enhanced_signals_see_json_ld(self):
        """Regression: before 2026-12-10.2 these were always empty on crawled pages."""
        from scraper.shared.orchestrator import extract_comprehensive_seo_data
        for fx in load_manifest():
            with open(os.path.join(FIXTURES, fx['html']), encoding='utf-8') as f:
                html = f.read()
            if 'application/ld+json' not in html:
                continue
            data = extract_comprehensive_seo_data(html, fx['url'])
            fmt = data['schema_format_signals']
            self.assertTrue(fmt['json_ld_present'], fx['name'])
            self.assertGreater(fmt['json_ld_count'], 0, fx['name'])
            if fx['name'] in ('gutenberg-good-author', 'naxonify-technical-seo'):
                self.assertGreater(data['author_signals']['author_schema_count'], 0, fx['name'])


class VersionTests(unittest.TestCase):
    def test_current_version_listed(self):
        self.assertIn(SEO_RULES_VERSION, SEO_RULES_CHANGES)

    def test_engine_summary_carries_version(self):
        with open(os.path.join(HERE, '..', 'seo_rule_engine.py'), encoding='utf-8') as f:
            src = f.read()
        self.assertIn('"rules_version": SEO_RULES_VERSION', src)


if __name__ == '__main__':
    unittest.main()


class ArticlePageDecisionTests(unittest.TestCase):
    """Author checks belong on single posts. Rank Math / Yoast put Article schema + og:type article on every
    page (infiniiteglobal.com 2026-12-11: service, legal, contact and home pages were all checked)."""
    ARTICLE = {'schema': {'article_count': 1}}
    OG = {'meta_tags': {'og:type': ['article']}}

    def decide(self, html='', page_type='', signals=None):
        return sc.article_page_decision(signals if signals is not None else self.ARTICLE,
                                        {**self.OG, 'raw_html': html, 'page_type': page_type})

    def test_wordpress_page_with_article_schema_is_not_an_article(self):
        d = self.decide('<html><body class="page-template-default page page-id-12 wp-custom-logo">', 'Service')
        self.assertFalse(d['is_article'])
        self.assertIn('"page"', d['reason'])

    def test_wordpress_single_post_is_an_article_whatever_the_page_type(self):
        self.assertTrue(self.decide('<body class="post-template-default single single-post postid-9">', 'Service')['is_article'])

    def test_wordpress_home_blog_index_and_shop_are_not(self):
        for cls in ('home page-template', 'blog', 'archive post-type-archive post-type-archive-product woocommerce-shop',
                    'single single-product postid-5'):
            self.assertFalse(self.decide(f'<body class="{cls}">', 'Generic')['is_article'], cls)

    def test_without_wordpress_markers_the_page_type_decides(self):
        for pt in ('Legal', 'Contact', 'Homepage', 'Service', 'Blog', 'Collection'):
            self.assertFalse(self.decide('', pt)['is_article'], pt)
        self.assertTrue(self.decide('', 'Article')['is_article'])

    def test_generic_page_without_markers_keeps_the_schema_signal(self):
        self.assertTrue(self.decide('', 'Generic')['is_article'])
        self.assertFalse(sc.article_page_decision({'schema': {'article_count': 0}}, {'page_type': 'Generic'})['is_article'])

    def test_body_classes_from_signals_win_over_raw_html(self):
        sig = {**self.ARTICLE, 'body_classes': ['single-post']}
        self.assertTrue(self.decide('<body class="page">', 'Service', sig)['is_article'])

    def test_person_rule_skips_pages_that_are_not_articles(self):
        from scraper.workers.seo.page_analysis.rules.categories.eeat_rules import PersonSchemaLinkedRule
        normalized = {'raw_html': '<body class="page page-id-3">', 'page_type': 'Service', **self.OG,
                      'page_structure_signals': self.ARTICLE,
                      'structured_data': [{'@type': 'Person', 'name': 'infiniite'}]}
        self.assertEqual(PersonSchemaLinkedRule().evaluate(normalized, JOB_ID, PROJECT_ID, 'https://x.test/seo-services'), [])
        normalized['raw_html'] = '<body class="single single-post postid-4">'
        self.assertTrue(PersonSchemaLinkedRule().evaluate(normalized, JOB_ID, PROJECT_ID, 'https://x.test/a-post'))
