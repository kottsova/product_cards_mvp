import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from product_tool import job_progress, jobs, storage
from product_tool.adapters.common import PhotoCandidate, RawAttribute, SourceDocument
from product_tool.adapters.samsung import parse_product_page
from product_tool.web import create_app
from tests.test_web import workbook_bytes


class AcceptanceRegressions(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.db = root / 'batches.sqlite3'
        self.client = TestClient(create_app(root))
        self.addCleanup(self.client.close)
        workbook = workbook_bytes([['Бренд', 'Артикул', 'Название'], ['LG', 'SC100', 'LG SC100'],
                                   ['LG', 'SC101', 'LG SC101']])
        upload = self.client.post('/upload', files={'file': ('products.xlsx', workbook)}, follow_redirects=False)
        self.batch = upload.headers['location'].rsplit('/', 1)[1]
        confirm = self.client.post(f'/drafts/{self.batch}/confirm', follow_redirects=False)
        self.assertEqual(confirm.status_code, 303)
        self.pid = storage.get_batch(self.db, self.batch)['products'][0]['id']

    def batch_progress(self):
        return self.client.get(f'/batches/{self.batch}/progress').json()

    def finish_one(self):
        jid = jobs.enqueue(self.db, self.pid, [1, 3, 4])
        jobs.claim_next(self.db)
        jobs.finish(self.db, jid, 'done', 'Завершено')
        return jid

    def test_manual_photo_selection_refreshes_readiness_and_keeps_history(self):
        jobs.save_source_document(self.db, self.pid, SourceDocument(
            'lg_kz', 'LG', 'https://www.lg.com/kz/appliances/sc100', match_level='full_sku',
            attributes=[RawAttribute('Мощность', '80 Вт')],
            photo_candidates=[PhotoCandidate('https://www.lg.com/photos/sc100.jpg', 'asset', 'product_gallery')],
        ))
        jid = self.finish_one()
        before = self.batch_progress()['rows'][0]
        self.assertEqual(before['readiness'], 'export_ready_with_gaps')
        edited = self.client.post(f'/products/{self.pid}/photos',
                                  data={'action': 'none', 'photo_view': 'selection'}, follow_redirects=False)
        self.assertEqual(edited.status_code, 303)
        raw_before = hashlib.sha256(self.db.read_bytes()).hexdigest()
        after = self.batch_progress()['rows'][0]
        self.assertEqual(hashlib.sha256(self.db.read_bytes()).hexdigest(), raw_before)
        self.assertEqual(after['readiness'], 'not_ready')
        for key in ('job_id', 'status', 'started_at', 'finished_at', 'final_status', 'current_stage'):
            self.assertEqual(after[key], before[key], key)
        self.assertEqual(after['job_id'], jid)

    def test_idle_partial_batch_heading_matches_progress(self):
        self.assertEqual(self.batch_progress()['heading'], 'Товары партии')
        self.finish_one()
        result = self.batch_progress()
        self.assertFalse(result['active'])
        self.assertEqual((result['summary']['completed'], result['summary']['total']), (1, 2))
        self.assertEqual(result['heading'], 'Результаты обработки')
        html = self.client.get(f'/batches/{self.batch}').text
        self.assertEqual(BeautifulSoup(html, 'html.parser').select_one('#batch-heading').get_text(), result['heading'])

    def test_samsung_parsing_persists_real_identity_and_extraction_phases(self):
        jid = jobs.enqueue(self.db, self.pid, [1, 3, 4])
        jobs.claim_next(self.db)
        token = job_progress.CURRENT.set((self.db, jid))
        try:
            parse_product_page('<h1>Samsung QA0000</h1>', 'https://www.samsung.com/kz/tvs/qa0000/', 'QA0000')
        finally:
            job_progress.CURRENT.reset(token)
        with storage._connection(self.db) as connection:
            phases = [row['phase'] for row in connection.execute(
                'SELECT phase FROM job_phase_events WHERE job_id=? ORDER BY id', (jid,))]
        self.assertEqual(phases[-3:], ['identity', 'extraction_specs', 'extraction_photos'])
