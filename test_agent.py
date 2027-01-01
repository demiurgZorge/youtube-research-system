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
        for f in ('agent_api.py','qwen_mcp.py','automation.py','research.py','experiments.json','plan.json'):
            copy(Path(__file__).with_name(f),self.root)
        payload=[('initialize',{'protocolVersion':'2025-06-18'}),('tools/list',{}),
                 ('tools/call',dict(name='yt_status')),('tools/call',dict(name='yt_search_live',arguments={'query':'x'}))]
        lines=[json.dumps(dict(jsonrpc='2.0',id=i,method=m,params=p)) for i,(m,p) in enumerate(payload)]
        lines.insert(1,'{"jsonrpc":"2.0","method":"notifications/initialized"}')
        proc=subprocess.run([sys.executable,'qwen_mcp.py','--port',str(self.server.server_port)],
                            input='\n'.join(lines)+'\n',text=True,capture_output=True,cwd=self.root,timeout=10,check=True)
        init,listing,read,denied=[json.loads(s)['result'] for s in proc.stdout.splitlines()]
        self.assertEqual(init['protocolVersion'],'2025-06-18')
        self.assertEqual(len(listing['tools']),8)
        self.assertTrue(json.loads(read['content'][0]['text'])['demo'])
        self.assertTrue(denied['isError'])
        self.assertNotIn(self.server.agent_token,proc.stdout)
