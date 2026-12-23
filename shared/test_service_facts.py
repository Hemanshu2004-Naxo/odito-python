"""What a service page says about its service (shared/service_facts.py): only text of the page, or nothing.

Run from python_workers/:  python -m unittest shared.test_service_facts -v
"""

import unittest

from api.page_structure import analyze_html
from shared.page_schema_type import classify_page
from shared.service_facts import service_facts

META = 'We help local businesses grow with search engine optimisation work.'


def page(h1, body='', *, title='', meta=META, footer=''):
    head = f'<title>{title or h1} | Any Company</title>' + (f'<meta name="description" content="{meta}">' if meta else '')
    return f'<html><head>{head}</head><body class="page"><header><nav>Web Design Services</nav></header><main><h1>{h1}</h1>{body}</main><footer>{footer}</footer></body></html>'


class ServiceFactsTests(unittest.TestCase):
    def facts(self, *a, **k):
        return service_facts(page(*a, **k))

    def test_name_is_the_heading_as_the_title_or_a_section_completes_it(self):
        for h1, title, name, kind in (
            ('Seo', '7 SEO Services for Business Growth', 'SEO Services', 'SEO'),
            ('Cloud & Devops', '5 Powerful Cloud DevOps services to Grow', 'Cloud DevOps Services', 'Cloud DevOps'),
            ('Blockchain', 'Blockchain & Web3 Development Services', 'Blockchain & Web3 Development Services', 'Blockchain & Web3 Development'),
            ('It Consulting', 'IT Consulting for Technology Decisions', 'IT Consulting', 'IT Consulting'),
            ('AI Applications', 'AI Application Development Services: Best Apps', 'AI Application Development Services', 'AI Application Development'),
        ):
            f = self.facts(h1, f'<p>Our {name} work is planned with you from the first day until the end.</p>', title=title)
            self.assertEqual((f['name'], f['service_type'], f['question']), (name, kind, None))

    def test_heading_and_text_about_different_things_is_a_question(self):
        f = self.facts('Local Seo', '<p>We build custom software and mobile applications for companies of every size.</p>', meta='We build custom software and applications for growing companies.')
        self.assertEqual(f['question'], 'name')
        self.assertEqual(self.facts('Welcome friends')['question'], 'name')

    def test_description_is_the_meta_description_or_the_first_full_paragraph(self):
        self.assertEqual(self.facts('Seo Services')['description'], META)
        para = 'Our team plans, builds and improves search campaigns for local shops.'
        for bad in ('', 'Short.', 'This description was cut off in the middle of a sentence because the', 'Get our complete search package today for only $99 every month, no contract.'):
            self.assertEqual(self.facts('Seo Services', f'<p>{para}</p>', meta=bad)['description'], para)

    def test_no_description_is_never_made_up(self):
        f = self.facts('Seo Services', '<p>Our SEO starts at $499/mo. Rated 5 stars by our many happy customers here.</p>', meta='')
        self.assertEqual((f['description'], f['question']), (None, 'description'))

    def test_area_only_when_the_page_says_who_is_served_where(self):
        said = '<p>We provide marketing services for businesses throughout Houston and across the United States.</p>'
        self.assertEqual(self.facts('Houston Marketing', said)['area_served'], ['Houston', 'United States'])
        for text in ('<p>Our office is at 1 Main St, Houston, TX, United States.</p>', '<p>We help brands grow across Google and Meta.</p>', '<p>Built in Texas.</p>'):
            self.assertEqual(self.facts('Houston Marketing', text)['area_served'], [], text)
        self.assertEqual(self.facts('Marketing Services', footer='Serving businesses across the United States')['area_served'], [], 'the footer is not the page')

    def test_no_prices_ratings_or_phone_numbers_in_any_value(self):
        f = self.facts('Seo Services', '<p>Call +1 346-770-4570. $1/mo plan. 4.9 stars from 200 reviews.</p>')
        self.assertEqual(set(f), {'name', 'service_type', 'description', 'area_served', 'question'})
        self.assertNotRegex(str(f), r'346|\$|4\.9')

    def test_only_service_pages_get_facts(self):
        service = page('Web Development Services', '<p>We design and build websites. Our expert developers help businesses grow. Get a free quote. Why choose us? ' + 'Your project is planned with care. ' * 40 + '</p>')
        self.assertEqual(analyze_html(service, gravatar_checker=None)['service']['name'], 'Web Development Services')
        self.assertIsNone(analyze_html(page('Contact us', '<p>a@b.co</p>'), gravatar_checker=None)['service'])

    def test_an_about_page_with_a_slogan_heading_is_not_a_service_page(self):
        html = '<html><body class="page"><h2>About Us</h2><h1>A Digital Marketing Company Focused on Growth</h1><p>We help businesses grow. Get a free quote. Who we are: our team.</p></body></html>'
        self.assertEqual(classify_page(html)['type'], 'about')


if __name__ == '__main__':
    unittest.main()
