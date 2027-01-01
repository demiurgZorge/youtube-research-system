"""Reproducible payload-size comparison on synthetic local data, no network."""
import json
from contextlib import closing
from datetime import timedelta
from types import SimpleNamespace

from agent_api import dispatch
import automation
from research import connect, now, pacific_day


def measure():
    server=SimpleNamespace(host='127.0.0.1:8791',demo=True)
    today=now()
    stamp=int(today.timestamp())
    with closing(connect(':memory:')) as db:
        automation.init(db)
        with db:
            for i in range(20):
                video,channel=f'example{i:04}',f'channel{i:04}'
                db.execute('INSERT INTO videos VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',(
                    video,f'История путешествия {i}',f'Автор {i}',channel,
                    (today-timedelta(days=45)).isoformat(),1000,
                    (today-timedelta(days=6)).isoformat(),'PT3M',1600+i,45,2,stamp-6*86400,stamp,0))
                db.execute('INSERT INTO discovery VALUES(?,?,?,?,?)',
                           (video,'Анимация',pacific_day(today),'animated travel',stamp))
                for j in range(7):
                    t=stamp-(6-j)*86400
                    db.execute('INSERT INTO samples VALUES(?,?,?)',(video,t,1000+i+j*100))
                    db.execute('INSERT INTO channel_samples VALUES(?,?,?)',(channel,t,3000+i+j*200))

        def call(name,**args):
            with db:
                return dispatch(db,name,args,server)

        def size(response):
            payload=dict(demo=True,result=response)
            return len(json.dumps(payload,ensure_ascii=False,separators=(',',':')).encode())

        picks=call('yt_picks',limit=20)
        old=[picks]+[call('yt_history',video_id=v['id']) for v in picks['items']]
        batch=call('yt_batch_history')
        report=call('yt_report')
        assert len(old)==21 and len(batch['rows'])==report['measured']==20
        assert all(row[11]==600 for row in batch['rows'])
        for label,calls in [('picks + history',old),('batch',[batch]),('report',[report])]:
            print(label,len(calls),'calls',sum(map(size,calls)),'UTF-8 bytes')


if __name__=='__main__':
    measure()
