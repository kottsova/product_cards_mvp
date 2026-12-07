"""LG commercial, support and dealer evidence travel through the production worker."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from product_tool import discovery_trace, jobs, lg_batch, lg_discovery_pipeline, readiness, storage, worker
from product_tool.adapters.common import ProductDocument, RawAttribute, SourceDocument
from product_tool.adapters.lg_global import LGGlobalAdapter, official_product_url
from product_tool.adapters.lg_support import LGSupportAdapter
from product_tool.lg_sitemap_discovery import LGOfficialSitemapDiscovery, ROBOTS_URL
from tests.test_stage54_4_lg_sitemap import Response, xml


ROOT = 'https://www.lg.com/sitemap.xml'
UK = 'https://www.lg.com/uk/sitemap.xml'
CANADA = 'https://www.lg.com/ca_en/sitemap.xml'
UK_PDP = 'https://www.lg.com/uk/microwaves/zx123/'
GLOBAL_PDP = 'https://www.lg.com/ca_en/microwaves/zx123/'
SUPPORT = 'https://www.lg.com/ca_en/support/product-support/cs-ZX123.ABC/'
MANUAL = 'https://gscs-b2c.lge.com/open/downloadFile?fileId=fixture'


class CatalogHTTP:
    def __init__(self, pages=None, *, leaves=None):
        self.calls = []
        self.pages = {
            ROBOTS_URL: ('Sitemap: ' + ROOT).encode(),
            ROOT: xml('sitemapindex', [UK, CANADA]),
            UK: xml('urlset', []),
            CANADA: xml('urlset', []),
        }
        for url, links in (leaves or {}).items():
            self.pages[url] = xml('urlset', links)
        self.pages.update(pages or {})

    def get(self, url, timeout):
        self.calls.append(url)
        response = Response(self.pages[url])
        response.url = url
        response.raise_for_status = lambda: None
        return response


def product_html(code):
    return f'<div class="GPC0009" data-adobe-salesmodelcode="{code}"></div>'.encode()


class Source:
    def __init__(self, document):
        self.document = document
        self.source_key = document.source_key
        self.site_name = document.site_name
        self.document_urls = {}

    def find_source(self, *args, **kwargs):
        return self.document

    def find_documents(self, *args, **kwargs):
        return [], ''


class LGAvailabilityTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / 'batch.sqlite3'
        jobs.initialize(self.db)
        with storage._connection(self.db) as db:
            db.execute("INSERT INTO batches VALUES ('b','sample.xlsx','Items','{}','2026-01-01')")
            self.pid = db.execute('''INSERT INTO products
              (batch_id,row_number,name,brand,search_code,alternate_code,category,needs_confirmation,issues_json,original_values_json)
              VALUES ('b',2,'LG ZX123','LG','ZX123.ABC','','Microwave',0,'[]','{}')''').lastrowid

    def run_job(self, http, *, regional=None, dealer=None, support_adapter=None):
        jid = jobs.enqueue(self.db, self.pid, [1, 3, 4, 6])
        finder = LGOfficialSitemapDiscovery(http, self.root / 'cache', clock=lambda: 0,
            trace_callback=lambda event: discovery_trace.record(self.db, jid, self.pid, event))
        kz = Source(regional or SourceDocument('lg_kz', 'LG KZ', '', match_level='mismatch'))
        sulpak = Source(dealer or SourceDocument('sulpak', 'Sulpak', '', match_level='unknown'))
        dns = Source(SourceDocument('dns', 'DNS', '', match_level='dealer_url_needed'))
        self.assertTrue(worker.run_once(
            self.db, adapter_factory=lambda: (kz, sulpak), dns_adapter_factory=lambda: dns,
            lg_sitemap_discovery_factory=lambda: finder,
            lg_global_adapter_factory=lambda: LGGlobalAdapter(http, clock=lambda: 0),
            lg_support_adapter_factory=(lambda: support_adapter) if support_adapter else None,
            clock=lambda: 0,
        ))
        job = next(item for item in jobs.list_jobs(self.db, self.pid) if item['id'] == jid)
        self.assertNotEqual(job['status'], 'error', job['message'])
        return job, readiness.card_readiness(self.db, self.pid)

    def test_regional_exact_skips_sitemap_and_external_search(self):
        http = CatalogHTTP()
        with patch.object(lg_discovery_pipeline, 'run_web_fallback') as web:
            job, card = self.run_job(http, regional=SourceDocument(
                'lg_kz', 'LG KZ', 'https://www.lg.com/kz/microwaves/zx123/', match_level='full_sku'))
        self.assertEqual((job['status'], card['official_pdp_status']), ('done', 'exact_official_pdp'))
        self.assertEqual(http.calls, [])
        web.assert_not_called()

    def test_exact_pdp_in_other_region_after_wrong_official_candidate(self):
        http = CatalogHTTP({UK_PDP: product_html('ZX123.XYZ'), GLOBAL_PDP: product_html('ZX123.ABC')},
                           leaves={UK: [UK_PDP], CANADA: [GLOBAL_PDP]})
        job, card = self.run_job(http)
        self.assertEqual(card['official_exact_regions'], ['lg_global'])
        self.assertLess(http.calls.index(UK_PDP), http.calls.index(GLOBAL_PDP))
        decisions = [item for item in discovery_trace.for_job(self.db, job['id'])
                     if item['event'] == 'sitemap_validation']
        self.assertEqual([(d['region'], d['decision']) for d in decisions],
                         [('uk', 'rejected'), ('ca_en', 'accepted')])

    def test_wrong_model_and_non_product_h1_are_rejected(self):
        for markup in (product_html('ZX129.ABC'), b'<h1>LG ZX123</h1>'):
            with self.subTest(markup=markup):
                http = CatalogHTTP({GLOBAL_PDP: markup})
                doc = LGGlobalAdapter(http, clock=lambda: 0).fetch_candidate(GLOBAL_PDP, 'ZX123', deadline=10)
                self.assertNotEqual(doc.match_level, 'full_sku')

    def test_support_and_manual_classification_and_continuation(self):
        self.assertFalse(official_product_url(SUPPORT))
        self.assertFalse(official_product_url('https://www.lg.com/ca_en/microwaves/zx123.pdf'))
        http = CatalogHTTP({SUPPORT: b'<div data-product-id="ZX123.ABC"></div>'},
                           leaves={CANADA: [SUPPORT]})
        support = LGSupportAdapter(http=http, clock=lambda: 0)
        verified = ProductDocument('Руководство', 'Русский', '', '', MANUAL, SUPPORT, 'ZX123', 'ZX123.ABC', SUPPORT, True)
        with patch.object(support, 'find_documents', return_value=([verified], {'outcome': 'verified', 'files': []})):
            job, card = self.run_job(http, support_adapter=support)
        self.assertEqual(card['official_exact_regions'], [])
        self.assertEqual(card['official_pdp_status'], 'official_pdp_unavailable')
        self.assertTrue(card['identity_confirmed'])
        self.assertTrue(card['instruction']['russian'])
        self.assertEqual(job['status'], 'needs_review')
        self.assertEqual(set(card['blocking_gaps']), {'no_verified_specifications', 'no_verified_gallery_photo'})
        reasons = lg_batch.card_summary(self.db, self.pid, job)['reasons']
        self.assertIn('Нет подтверждённых характеристик полного артикула.', reasons)
        self.assertIn('Нет выбранного подтверждённого фото полного артикула.', reasons)

    def test_dealer_facts_and_selected_photos_can_make_card_ready(self):
        http = CatalogHTTP()
        dealer = SourceDocument('sulpak', 'Sulpak', 'https://www.sulpak.kz/g/fixture', match_level='full_sku',
                                attributes=[RawAttribute('Мощность', '750 Вт')],
                                photos=['https://www.sulpak.kz/img/fixture.jpg'])
        job, card = self.run_job(http, dealer=dealer)
        self.assertEqual((job['status'], card['official_pdp_status']), ('done', 'official_pdp_unavailable'))
        self.assertIn('no_verified_gallery_photo', card['blocking_gaps'])
        jobs.set_photo_selection(self.db, self.pid, [], mode='source', source_key='sulpak')
        self.assertEqual(readiness.card_readiness(self.db, self.pid, manuals_required=False)['verdict'], 'export_ready')
        self.assertEqual(jobs.get_resolved(self.db, self.pid)[0]['selected_source'], 'sulpak')

    def test_variant_conflict_does_not_get_unavailable_status(self):
        http = CatalogHTTP({GLOBAL_PDP: product_html('ZX123.XYZ')}, leaves={CANADA: [GLOBAL_PDP]})
        job, card = self.run_job(http)
        self.assertEqual((job['status'], card['official_pdp_status']), ('needs_review', 'official_pdp_unverified'))
        self.assertIn('no_confirmed_identity', card['blocking_gaps'])

    def test_stops_on_first_validated_candidate(self):
        http = CatalogHTTP({UK_PDP: product_html('ZX123.ABC')}, leaves={UK: [UK_PDP], CANADA: [GLOBAL_PDP]})
        self.run_job(http)
        self.assertEqual(http.calls, [ROBOTS_URL, ROOT, UK, UK_PDP])

    def test_not_found_requires_a_successful_official_index_check(self):
        http = CatalogHTTP({ROOT: b'<invalid sitemap'})
        dealer = SourceDocument('sulpak', 'Sulpak', 'https://www.sulpak.kz/g/fixture', match_level='full_sku')
        _, card = self.run_job(http, dealer=dealer)
        self.assertEqual(card['official_pdp_status'], 'official_pdp_unverified')
        self.assertEqual(http.calls, [ROBOTS_URL, ROOT])
