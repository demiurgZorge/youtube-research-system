import unittest
from datetime import datetime
from unittest.mock import patch
from urllib.error import HTTPError
import io

from app import action, demo
from research import Collector, connect, fetch, pacific_day, purge, results, usage


class ResearchTests(unittest.TestCase):
    def setUp(self):
        self.db = connect(':memory:')
        self.addCleanup(self.db.close)
        self.collector = Collector(self.db, demo)

    def test_search(self):
        self.collector.search('андЫ')
        self.assertEqual(usage(self.db), {'search':1, 'other':2})
        action(self.db, demo, 'save', {'id':'example1'})
        self.collector.search('trip')
        self.assertEqual(len(results(self.db)), 4)
        self.assertEqual(len(results(self.db, 'trip',days=90)), 1)
        self.assertEqual(results(self.db, 'андЫ', saved=True)[0]['id'], 'example1')

    def test_empty(self):
        Collector(self.db, lambda *a, **k: []).search('test')
        self.assertEqual(usage(self.db), {'search':1})

    def test_retention(self):
        self.collector.search('trip')
        action(self.db,demo,'note',{'kind':'Проверка','body':'Моя идея'})
        self.db.execute('UPDATE videos SET updated=0')
        purge(self.db)
        for table in ['videos','hits','samples']:
            self.assertEqual(self.db.execute('SELECT count(*) FROM '+table).fetchone()[0],0)
        self.assertEqual(self.db.execute('SELECT body FROM notes').fetchone()[0],'Моя идея')

    def test_batched_refresh_and_missing_fields(self):
        def api(method, **params):
            if method=='channels':
                return []
            return [dict(id=i,snippet=dict(channelId='a',title='x',channelTitle='A',publishedAt='2026'),
                         contentDetails={'duration':'PT1S'}) for i in params['id'].split(',')]
        Collector(self.db, api).refresh(list(map(str,range(51))))
        self.assertEqual(usage(self.db), {'other':4})
        self.assertIsNone(results(self.db)[0]['views'])
        self.assertEqual(len(results(self.db,page=1)),1)

    def test_previous(self):
        self.collector.search('a')
        self.db.execute('UPDATE samples SET stamp=stamp-100, views=12')
        self.db.commit()
        self.collector.refresh(['example1'])
        self.assertEqual(results(self.db)[-1]['previous'],12)

    def test_deleted(self):
        self.collector.search('a')
        Collector(self.db,lambda *a,**k: []).refresh(['example1'])
        self.assertEqual(len(results(self.db)),3)

    def test_quota_and_validation(self):
        with self.assertRaises(ValueError):
            self.collector.search(' ')
        self.assertEqual(usage(self.db),{})
        with patch.dict('research.LIMITS',search=1):
            self.collector.search('ok')
            with self.assertRaises(ValueError):
                self.collector.search('stop')
        self.assertEqual(usage(self.db)['search'],1)

    def test_quota_day(self):
        for date, hour in [('2026-03-09',7),('2026-11-02',8)]:
            stamp=datetime.fromisoformat(date+'T00:00:00+00:00')
            self.assertNotEqual(pacific_day(stamp.replace(hour=hour-1)), date)
            self.assertEqual(pacific_day(stamp.replace(hour=hour)), date)

    def test_no_key_leak(self):
        error=HTTPError('url',403,'secret',{},io.BytesIO(b'{"error":{"message":"secret"}}'))
        with patch('research.urlopen',side_effect=error) as mock:
            with self.assertRaises(ValueError) as raised:
                fetch('secret','search',q='query')
            self.assertNotIn('secret',str(raised.exception))
            self.assertNotIn('secret',mock.call_args.args[0].full_url)


if __name__ == '__main__':
    unittest.main()
