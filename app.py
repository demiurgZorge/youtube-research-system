import argparse
import getpass
import json
import os
import secrets
import sqlite3
import webbrowser
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from datetime import date, timedelta

from research import Collector, connect, fetch, now, pacific_day, results, usage, LIMITS

ROOT = Path(__file__).resolve().parent
DATA = ROOT / 'data'
PLAN = json.loads((ROOT / 'plan.json').read_text(encoding='utf-8-sig'))
TOKEN = secrets.token_hex(24)


def demo(method, **args):
    ids = ['example' + str(i) for i in range(1, 5)]
    titles = ['Ночью через Анды', 'Загадка старого моста', 'Как работает шлюз', 'Два дня на товарном поезде']
    if method == 'search':
        return [{'id': {'videoId': i}} for i in ids]
    items = []
    for vid in args['id'].split(','):
        i = ids.index(vid)
        stamp = (now() - timedelta(days=(i+1)*(1 if method=='videos' else 45))).isoformat()
        items.append(dict(id=vid, snippet=dict(title=titles[i], channelTitle='Пример '+str(i+1),
                          channelId=vid,publishedAt=stamp), contentDetails=dict(duration='PT3M20S'),
                          statistics=dict(viewCount=1000*(i+1),subscriberCount=500+i,likeCount=15)))
    return items


def action(db, api, name, arg):
    collector = Collector(db, api)
    message = ''
    if name in ('search','refresh') and api is None:
        raise ValueError('Для поиска перезапустите с ключом YouTube Data API.')
    if name == 'search':
        message = collector.search(**arg)
    elif name == 'refresh':
        message = collector.refresh([r[0] for r in db.execute('SELECT id FROM videos WHERE saved=1 ORDER BY updated LIMIT 50')])
    elif name == 'save':
        with db:
            db.execute('UPDATE videos SET saved=1-saved WHERE id=?', (arg['id'],))
    elif name == 'note':
        body = arg['body'].strip()
        if not 0 < len(body) <= 3000:
            raise ValueError('Запишите наблюдение до 3000 символов.')
        with db:
            db.execute('INSERT INTO notes(kind,body,stamp) VALUES(?,?,?)',
                       (arg['kind'],body,int(now().timestamp())))
    elif name == 'remove':
        with db:
            db.execute('DELETE FROM notes WHERE id=?',(arg['id'],))
    elif name == 'list':
        return dict(rows=results(db, **arg), quota=usage(db), limits=LIMITS, demo=api is demo,
                    plan=PLAN, queries=[r[0] for r in db.execute('SELECT DISTINCT query FROM hits ORDER BY query')],
                    notes=[dict(r) for r in db.execute('SELECT * FROM notes ORDER BY id DESC')],
                    count=db.execute('SELECT count(*) FROM videos').fetchone()[0],
                    saved=db.execute('SELECT count(*) FROM videos WHERE saved=1').fetchone()[0])
    else:
        raise ValueError('Неизвестная операция')
    return dict(message=message)


class Handler(BaseHTTPRequestHandler):
    def send(self, body, mime='application/json'):
        self.send_response(200)
        self.send_header('Content-Type', mime+'; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Frame-Options','DENY')
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self):
        if self.path != '/' or self.headers.get('Host') != self.server.host:
            return self.send_error(404)
        self.send((ROOT/'index.html').read_text(encoding='utf8').replace('__TOKEN__',TOKEN),'text/html')

    def do_POST(self):
        if (self.headers.get('Host') != self.server.host or self.headers.get('X-Local') != TOKEN
                or self.headers.get('Origin') != 'http://' + self.server.host):
            return self.send_error(403)
        try:
            size = int(self.headers['Content-Length'])
            if not 0 < size <= 32000:
                return self.send_error(400)
            arg = json.loads(self.rfile.read(size))
            with closing(connect(self.server.path)) as db:
                result = action(db, self.server.api, self.path[1:], arg)
        except (ValueError, TypeError, KeyError, OverflowError, sqlite3.Error) as e:
            result = {'error':str(e)}
        self.send(json.dumps(result))


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--demo', action='store_true')
    p.add_argument('--no-browser', action='store_true')
    p.add_argument('--port', type=int, default=8791)
    cmd = p.add_mutually_exclusive_group()
    cmd.add_argument('--daily', action='store_true')
    cmd.add_argument('--purge', action='store_true')
    cmd.add_argument('--weekly', action='store_true')
    args = p.parse_args()
    DATA.mkdir(exist_ok=True)
    path = DATA / ('demo.db' if args.demo else 'research.db')
    with closing(connect(path)) as db:
        if args.purge:
            return
        if args.weekly:
            since = int((now() - timedelta(days=7)).timestamp())
            for r in db.execute('SELECT * FROM notes WHERE stamp>=? ORDER BY kind, stamp',(since,)):
                print(f"[{r['kind']}] {r['body']}")
            return
        key = os.getenv('YOUTUBE_API_KEY','').strip()
        if not args.demo and not key and not args.daily:
            key = getpass.getpass('YouTube API key (Enter для чтения базы): ').strip()
        api = demo if args.demo else lambda method, **kw: fetch(key,method,**kw)
        if args.daily:
            if not args.demo and not key:
                p.error('Задайте YOUTUBE_API_KEY для автоматического запуска')
            day = date.fromisoformat(pacific_day(now())).toordinal()
            collector = Collector(db, api)
            try:
                started = int(now().timestamp())
                for i,(topic,query) in enumerate(PLAN):
                    hours,order = [(24,'date'),(72,'viewCount'),(168,'viewCount')][(day+i)%3]
                    print(topic,query,collector.search(query,hours,order))
                print('Отобранные',collector.refresh([r[0] for r in db.execute(
                    'SELECT id FROM videos WHERE saved=1 AND updated<? ORDER BY updated LIMIT 500',(started,))]))
            except ValueError as e:
                raise SystemExit(str(e))
            return

    with HTTPServer(('127.0.0.1',args.port),Handler) as server:
        server.host = '127.0.0.1:' + str(server.server_port)
        server.path, server.api = path, (api if args.demo or key else None)
        url = 'http://' + server.host
        print(url, '· Ctrl+C для выхода', flush=True)
        if not args.no_browser:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    main()
