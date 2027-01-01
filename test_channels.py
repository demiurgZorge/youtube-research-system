import io
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import channels
from app import demo
from install_skills import install
from research import connect, usage, Page, purge


class ChannelTest(TestCase):
    def setUp(self):
        self.db = connect(':memory:')
        self.addCleanup(self.db.close)
        self.calls = []

    def api(self,method,**args):
        self.calls.append(method)
        if method=='channels':
            return [dict(id='A',snippet=dict(title='<script>'),statistics=dict(viewCount=800,
                    subscriberCount=77,hiddenSubscriberCount=True,videoCount=51),
                    contentDetails=dict(relatedPlaylists=dict(uploads='U')))]
        if method=='playlistItems':
            self.assertEqual(args['playlistId'],'U')
            tail = args.get('pageToken')=='more'
            ids = [50] if tail else range(50)
            return Page(dict(items=[dict(contentDetails=dict(videoId=str(i))) for i in ids],
                             nextPageToken=None if tail else 'more'))
        self.assertEqual(method,'videos')
        return [dict(id=i,snippet=dict(channelId='A',channelTitle='a',title='video '+i,
                     publishedAt='2026-12-20T00:00:00Z'),statistics=dict(viewCount=i),
                     contentDetails=dict(duration='PT1M')) for i in args['id'].split(',')]

    def test_pages_and_dossier(self):
        db=self.db
        r=channels.collect(db,self.api,'A',2)
        self.assertEqual((r['added'],r['requests'],r['more']),(51,5,False))
        self.assertEqual(usage(db),{'other':5})
        self.assertEqual(db.execute('SELECT count(*) FROM hits').fetchone()[0],0)
        p=channels.profile(db,'A',False)
        self.assertEqual((p['cached'],p['median_views'],p['subs']),(51,25,None))
        self.assertTrue(p['top'][0]['video_url'].endswith('=50'))
        server=SimpleNamespace(demo=False,host='localhost')
        t=channels.report(db,'A',server,7)
        self.assertIsNone(t['delta'])
        html=next(iter(server.reports.values()))[1]
        self.assertIn('&lt;script&gt;',html)
        self.assertNotIn('<script>',html)
        self.assertIn('youtube.com/channel/A',html)
        with self.assertRaises(ValueError):
            channels.collect(db,self.api,'A',resume=True)
        self.assertEqual(len(self.calls),5)

    def test_watch_does_not_reset_import(self):
        db=self.db
        self.assertTrue(channels.collect(db,self.api,'A')['more'])
        channels.watch(db,'A',6)
        channels.poll(db,self.api)
        channels.poll(db,self.api)
        self.assertEqual(len(self.calls),6)
        self.assertEqual(channels.collect(db,self.api,'A',resume=True)['added'],1)
        channels.watch(db,'A',0)
        self.assertIsNone(channels.profile(db,'A',False)['watch'])
        db.execute('UPDATE profiles SET stamp=0')
        db.execute('UPDATE imports SET stamp=0')
        purge(db)
        self.assertIsNone(channels.profile(db,'A',False)['imported_at'])
        self.assertEqual(db.execute('SELECT count(*) FROM profiles').fetchone()[0],0)

    def test_missing_and_repeated(self):
        db=self.db
        channels.collect(db,demo,'example1')
        stamp=channels.clock()
        with db:
            db.execute('INSERT INTO channel_samples VALUES(?,?,?)',('example1',stamp-7200,750))
        self.assertEqual(channels.timeline(db,'example1',7)['delta'],250)
        with patch('channels.Collector.call',side_effect=ValueError('commentsDisabled')):
            with self.assertRaisesRegex(ValueError,'commentsDisabled'):
                channels.comments(db,demo,'example1',10,'time')
            channels.watch(db,'example1',24)
            channels.poll(db,demo)
            self.assertTrue(channels.profile(db,'example1',True)['watch']['error'])

    def test_installer(self):
        with TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            root=Path(tmp)
            self.assertFalse(install(root))
            self.assertFalse(install(root))
            self.assertEqual(len(list(root.glob('*/SKILL.md'))),5)
            target=root/'yt-watch'/'SKILL.md'
            target.write_text('edited')
            self.assertEqual(install(root),[str(target)])
            self.assertEqual(target.read_text(),'edited')
