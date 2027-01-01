from copy import deepcopy
from datetime import datetime, timezone
from unittest import TestCase

import automation as auto
from app import action, demo
from research import Collector, connect, history, results, purge, now, pacific_day


class ScheduleTests(TestCase):
    def setUp(self):
        self.db = connect(':memory:')
        self.addCleanup(self.db.close)
        self.cfg = deepcopy(auto.DEFAULT)
        self.cfg.update(start='2027-01-01', enabled=True)

    def test_separate_search_per_phrase(self):
        for day, count in [(1,20),(2,0),(4,8),(8,8),(15,12)]:
            jobs = auto.schedule(self.cfg,f'2027-01-{day:02}')
            self.assertEqual(len(jobs),100)
            self.assertEqual(len(set(job for _,job in jobs)),100)
            self.assertEqual(sum(not name.startswith('Обход') for name,_ in jobs),count)
            for t in self.cfg['topics']:
                found = {job[0] for name,job in jobs if name=='Обход · '+t['name']}
                self.assertEqual(found,set(t['phrases']))

    def test_limits_and_disabled(self):
        self.cfg.update(reserve=3,budget=15)
        self.cfg['experiments'][0]['enabled']=False
        jobs = auto.schedule(self.cfg,'2027-01-01')
        self.assertEqual(len(jobs),15)
        self.assertEqual(sum(not n.startswith('Обход') for n,_ in jobs),3)
        self.assertNotIn(self.cfg['experiments'][0]['name'],dict(jobs))

    def test_upgrade_preserves_custom_settings(self):
        auto.init(self.db)
        old = self.cfg.copy()
        for k in ('start','reserve','experiments'):
            del old[k]
        old['budget']=33
        auto.put(self.db,'config',old)
        auto.init(self.db)
        new=auto.status(self.db)['config']
        self.assertEqual(new['budget'],33)
        self.assertEqual(len(new['experiments']),5)

    def test_filter_by_run(self):
        auto.init(self.db)
        c=Collector(self.db,demo)
        c.source='First'
        c.search('one')
        c.source='Second'
        c.search('two')
        today=pacific_day(now())
        self.assertEqual(len(results(self.db,source='First',day=today)),4)
        self.assertFalse(results(self.db,source='First',query='two'))
        self.assertFalse(auto.shortlist(self.db,self.cfg,source='First',query='two'))
        self.assertEqual(len(history(self.db,'example1')['sources']),2)
        self.assertEqual(len(action(self.db,demo,'history',dict(id='example1'))['days']),1)

    def test_last_daily_sample_gaps_and_distinct_channel(self):
        Collector(self.db,demo).search('a')
        self.db.execute('DELETE FROM samples')
        self.db.execute('DELETE FROM channel_samples')
        for day,hour,views,channel in [(1,12,1,70),(1,15,3,77),(2,13,10,130),(4,14,30,250)]:
            t=int(datetime(2026,2,day,hour,tzinfo=timezone.utc).timestamp())
            self.db.execute('INSERT INTO samples VALUES(?,?,?)',('example1',t,views))
            self.db.execute('INSERT INTO channel_samples VALUES(?,?,?)',('example1',t,channel))
        rows=history(self.db,'example1')['days']
        self.assertEqual(len(rows),3)
        self.assertNotIn('delta',rows[0]['video'])
        self.assertEqual(rows[1]['video']['delta'],7)
        self.assertEqual(rows[1]['channel']['delta'],53)
        purge(self.db)
        self.assertFalse(history(self.db,'example1')['days'])
