import http.client
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from http.server import HTTPServer
from pathlib import Path
from shutil import copy

import agent_api
import automation
from app import Handler, demo
from research import connect


class AgentTest(unittest.TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root=Path(folder.name)
        data=self.root/'data'
        data.mkdir()
        self.server=s=HTTPServer(('127.0.0.1',0),Handler)
        s.host='127.0.0.1:'+str(s.server_port)
        s.path=data/'demo.db'
        s.agent_token=agent_api.token_for(data)
        s.api,s.demo,s.live=demo,True,False
        with closing(connect(s.path)) as db:
            automation.init(db)
        self.addCleanup(s.server_close)
        threading.Thread(target=s.serve_forever,args=(.01,),daemon=True).start()
        self.addCleanup(s.shutdown)

    def call(self,name,args=None,status=200,key=True):
        s=self.server
        headers={'Content-Type':'application/json'}
        if key:
            headers['Authorization']='Bearer '+s.agent_token
        with closing(http.client.HTTPConnection('127.0.0.1',s.server_port,timeout=5)) as c:
            c.request('GET' if args is None else 'POST',agent_api.PREFIX+name,
                      None if args is None else json.dumps(args),headers)
            res=c.getresponse()
            data=json.load(res)
            self.assertEqual(res.status,status,data)
            return data.get('result',data)

    def test_permissions(self):
        self.call('tools',key=False,status=401)
        self.call('yt_search_live',{'query':'cat'},403)
        self.call('config',{},404)
        self.call('yt_videos',{'sort':'views; DROP TABLE videos'},400)
        self.call('yt_videos',{'offset':-1},400)
        self.assertEqual(self.call('yt_status',{})['quota'],{})

    def test_channel_tools(self):
        cid = dict(channel_id='example1')
        for name,extra in [('import',{}),('comments',dict(video_id='example1')),('watch',dict(hours=6))]:
            self.call('yt_channel_'+name,extra if name=='comments' else {**cid,**extra},403)
        self.server.live=True
        self.assertEqual(self.call('yt_channel_import',cid)['requests'],3)
        self.assertEqual(len(self.call('yt_channel_comments',dict(video_id='example1'))['items']),1)
        self.call('yt_channel_watch',dict(**cid,hours=5),400)
        self.call('yt_channel_watch',dict(**cid,hours=12))
        self.server.live=False
        self.assertEqual(self.call('yt_channel_watches',{})['items'][0]['hours'],12)
        self.assertEqual(self.call('yt_channel_profile',cid)['cached'],1)
        self.assertIn('/reports/',self.call('yt_channel_report',cid)['url'])
        self.assertEqual(self.call('yt_channel_timeline',cid)['samples'],1)
        self.call('yt_channel_unwatch',cid)
        self.assertEqual(self.call('yt_channel_watches',{})['items'],[])
        self.assertEqual(self.call('yt_status',{})['quota'],{'other':4})

    def test_database(self):
        self.server.live=True
        self.call('yt_search_live',{'query':'кот'})
        self.server.live=False
        vids=self.call('yt_videos',{'limit':2,'query':'кот'})
        self.assertEqual(vids['next_offset'],2)
        self.assertEqual(len(self.call('yt_videos',{'text':'НОЧЬЮ'})['items']),1)
        self.assertEqual(len(self.call('yt_picks',{})['items']),2)
        self.assertIn('Вручную',self.call('yt_plan',{})['sources'])
        vid={'video_id':'example1'}
        self.assertEqual(len(self.call('yt_history',vid)['days']),1)
        for _ in range(2):
            self.call('yt_save',dict(**vid,saved=True))
        self.assertEqual(len(self.call('yt_videos',{'saved':True})['items']),1)
        self.call('yt_note_add',dict(body='Идея'))
        self.assertEqual(self.call('yt_notes',{})['items'][0]['body'],'Идея')
        self.assertEqual(self.call('yt_status',{})['quota'],{'search':1,'other':2})

    def test_stdio(self):
        for f in ('agent_api.py','channels.py','insights.py','qwen_mcp.py','automation.py','research.py','experiments.json','plan.json'):
            copy(Path(__file__).with_name(f),self.root)
        payload=[('initialize',{'protocolVersion':'2025-06-18'}),('tools/list',{}),
                 ('tools/call',dict(name='yt_report')),('tools/call',dict(name='yt_search_live',arguments={'query':'x'}))]
        lines=[json.dumps(dict(jsonrpc='2.0',id=i,method=m,params=p)) for i,(m,p) in enumerate(payload)]
        lines.insert(1,'{"jsonrpc":"2.0","method":"notifications/initialized"}')
        proc=subprocess.run([sys.executable,'qwen_mcp.py','--port',str(self.server.server_port)],
                            input='\n'.join(lines)+'\n',text=True,capture_output=True,cwd=self.root,timeout=10,check=True)
        init,listing,read,denied=[json.loads(s)['result'] for s in proc.stdout.splitlines()]
        self.assertEqual(init['protocolVersion'],'2025-06-18')
        self.assertEqual(len(listing['tools']),18)
        self.assertTrue(json.loads(read['content'][0]['text'])['demo'])
        self.assertTrue(denied['isError'])
        self.assertNotIn(self.server.agent_token,proc.stdout)

    def seed_metrics(self):
        from research import Collector, now
        stamp=int(now().timestamp())-60
        with closing(connect(self.server.path)) as db, db:
            Collector(db,demo).search('кот')
            db.execute("UPDATE videos SET cid='example1' WHERE id='example2'")
            db.execute("UPDATE videos SET title='<script>bad()</script>' WHERE id='example1'")
            db.execute("UPDATE videos SET updated=?", (stamp,))
            db.execute("DELETE FROM samples")
            db.execute("DELETE FROM channel_samples")
            db.executemany("INSERT INTO samples VALUES (?,?,?)",[
                ('example1',stamp-7200,100),('example1',stamp-3600,200),
                ('example1',stamp,190),('example2',stamp,500)])
            db.executemany("INSERT INTO channel_samples VALUES (?,?,?)",[
                ('example1',stamp-7200,600),('example1',stamp,1000)])
        return stamp

    def test_batch(self):
        self.seed_metrics()
        before=self.call('yt_status',{})['quota']
        batch=self.call('yt_batch_history',dict(video_ids=['example2','example1','absent'],daily=True))
        self.assertEqual(batch['missing'],['absent'])
        self.assertEqual(len(batch['channels']),1)
        self.assertEqual(batch['channels'][0][-2:], [400,200])
        self.assertEqual(batch['rows'][0][-2:], [None,None])
        self.assertEqual(batch['rows'][1][-2:], [90,45])
        self.assertTrue(batch['daily_pt']['videos']['example1'])
        self.assertEqual(before,self.call('yt_status',{})['quota'])
        for bad in [[],[1],['x','x'],['x']*51,'abc']:
            self.call('yt_batch_history',dict(video_ids=bad),400)
        self.call('yt_report',dict(video_ids=['example1'],source='other'),400)

    def test_since(self):
        stamp=self.seed_metrics()
        for seconds in (3600,1800):
            r=self.call('yt_changes',dict(since=stamp-seconds))
            self.assertEqual(r['rows'][0][11:13],[-10,-10])
        self.assertEqual(self.call('yt_changes',dict(since=stamp+1))['rows'],[])
        self.call('yt_changes',dict(since=0,source='absent'))

    def test_sources(self):
        self.seed_metrics()
        by_channel=self.call('yt_channel_videos',dict(channel_id='example1',limit=1))
        self.assertEqual(by_channel['next_offset'],1)
        self.assertEqual(by_channel['rows'][0][0],'example2')
        runs=self.call('yt_experiment_results',dict(source='Вручную'))
        self.assertEqual(runs['runs'][0][1],4)
        self.assertEqual(len(self.call('yt_experiment_results',
                                      dict(source='Вручную',day=runs['runs'][0][0]))['rows']),4)
        self.assertEqual(self.call('yt_experiment_results',dict(source='x'))['rows'],[])

    def test_report(self):
        from urllib.parse import urlsplit
        self.seed_metrics()
        report=self.call('yt_report',dict(channel_days=90,min_views=1000))
        self.assertEqual(report['count'],2)
        self.assertEqual(report['measured'],1)
        path=urlsplit(report['url']).path
        with closing(http.client.HTTPConnection(self.server.host,timeout=5)) as c:
            c.request('GET',path)
            response=c.getresponse()
            self.assertEqual(response.status,200)
            html=response.read().decode()
            self.assertIn('&lt;script&gt;',html)
            self.assertNotIn('<script>',html)
            self.assertNotIn(self.server.agent_token,html)
            self.assertIn('Демо',html)
            self.server.reports[path]=(0,html)
            c.request('GET',path)
            self.assertEqual(c.getresponse().status,404)

    def test_links(self):
        from urllib.parse import urlsplit
        self.seed_metrics()
        args = {'video_ids':['example1']}
        demo_report = self.call('yt_report',args)
        self.assertEqual(demo_report['rows'][0][-2:], [None,None])
        self.server.demo = False
        with closing(connect(self.server.path)) as db, db:
            db.execute("UPDATE videos SET channel='A & B', cid='UC-Test_1' WHERE id='example1'")
        report = self.call('yt_report',args)
        row = dict(zip(report['columns'],report['rows'][0],strict=True))
        self.assertEqual(row['cid'],'UC-Test_1')
        self.assertEqual(row['video_url'],'https://www.youtube.com/watch?v=example1')
        self.assertEqual(row['channel_url'],'https://www.youtube.com/channel/UC-Test_1')
        for tool in ('yt_videos','yt_picks'):
            item = next(v for v in self.call(tool,{})['items'] if v['id']=='example1')
            self.assertEqual(item['channel_url'],row['channel_url'])
            self.assertEqual(item['video_url'],row['video_url'])
        compact = self.call('yt_report',dict(args,links=False))
        self.assertNotIn('video_url',compact['columns'])
        self.assertEqual(compact['rows'][0][-1],'UC-Test_1')
        with closing(http.client.HTTPConnection(self.server.host,timeout=5)) as c:
            c.request('GET',urlsplit(compact['url']).path)
            html = c.getresponse().read().decode()
            for field in ('video_url','channel_url'):
                self.assertIn('href="'+row[field]+'"',html)
            self.assertIn('A &amp; B',html)
            self.assertNotIn('<script>',html)
