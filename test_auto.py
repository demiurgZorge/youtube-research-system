from copy import deepcopy
from unittest import TestCase

import automation as auto
from app import action, demo
from research import connect, usage


class AutoTest(TestCase):
    def setUp(self):
        self.db = connect(':memory:')
        self.addCleanup(self.db.close)
        auto.init(self.db)
        self.cfg = deepcopy(auto.DEFAULT)
        self.cfg['enabled'] = True

    def start(self):
        auto.validate(self.cfg)
        auto.put(self.db,'config',self.cfg)
        auto.execute(self.db,demo)

    def test_plan(self):
        self.cfg['reserve'] = 0
        today = auto.schedule(self.cfg,'2027-01-01')
        self.assertEqual(len(set(today)),100)
        self.assertNotEqual(today,auto.schedule(self.cfg,'2027-01-02'))
        self.cfg['topics'][0]['budget'] = 0
        self.assertEqual(len(auto.schedule(self.cfg,'2027-01-01')),85)

    def test_disabled(self):
        auto.execute(self.db,demo)
        self.assertEqual(usage(self.db),{})

    def test_budget_and_repeat(self):
        self.cfg['budget']=5
        action(self.db,demo,'search',{'query':'test'})
        self.start()
        self.start()
        self.assertEqual(usage(self.db),{'search':5,'other':10})
        self.assertEqual(auto.status(self.db)['done'],4)

    def test_followup_without_search(self):
        self.cfg['budget']=1
        self.start()
        with self.db:
            self.db.execute('UPDATE videos SET updated=updated-22000')
            self.db.execute('UPDATE samples SET stamp=stamp-22000, views=views-500')
        self.cfg['gain']=499
        self.start()
        self.assertEqual(usage(self.db),{'search':1,'other':4})
        self.assertEqual(len(auto.shortlist(self.db,self.cfg)),2)
        self.cfg['gain']=501
        self.assertFalse(auto.shortlist(self.db,self.cfg))

    def test_filters(self):
        self.cfg['budget']=1
        self.start()
        self.assertEqual(len(auto.shortlist(self.db,self.cfg)),2)
        self.cfg['subs']=500
        self.assertEqual(len(auto.shortlist(self.db,self.cfg)),1)
        self.cfg['views']=1001
        self.assertEqual(len(auto.shortlist(self.db,self.cfg)),0)
        self.cfg.update(age=0,subs=0)
        self.db.execute("UPDATE videos SET cid='shared'")
        self.assertEqual(auto.shortlist(self.db,self.cfg)[0]['views'],4000)
        self.assertEqual(len(auto.shortlist(self.db,self.cfg)),1)

    def test_bad_plan(self):
        self.cfg['budget']=101
        with self.assertRaises(ValueError):
            self.start()

    def test_restart_after_failure(self):
        self.cfg['budget']=2
        auto.put(self.db,'config',self.cfg)
        def fail(*a,**kw):
            raise ValueError('network')
        with self.assertRaises(ValueError):
            auto.execute(self.db,fail)
        self.start()
        self.assertEqual(usage(self.db),{'search':2,'other':2})
