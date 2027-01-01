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
from datetime import timedelta
import threading
import automation as auto
import agent_api
import insights
import channels
from types import SimpleNamespace

from research import history, Collector, connect, fetch, now, results, usage, LIMITS

ROOT = Path(__file__).resolve().parent
DATA = ROOT / 'data'
WAKE = threading.Event()
TOKEN = secrets.token_hex(24)


def demo(method, **args):
    ids = ['example' + str(i) for i in range(1, 5)]
    titles = ['Ночью через Анды', 'Загадка старого моста', 'Как работает шлюз', 'Два дня на товарном поезде']
    if method == 'playlistItems':
        return [dict(contentDetails=dict(videoId=args['playlistId']))]
    if method == 'commentThreads':
        return [dict(snippet=dict(topLevelComment=dict(snippet=dict(textDisplay='Демо · Когда продолжение?',likeCount=2))))]
    if method == 'search':
        return [{'id': {'videoId': i}} for i in ids]
    items = []
    for vid in args['id'].split(','):
        i = ids.index(vid)
        stamp = (now() - timedelta(days=(i+1)*(1 if method=='videos' else 44))).isoformat()
        items.append(dict(id=vid, snippet=dict(title=titles[i], channelTitle='Пример '+str(i+1),
                          channelId=vid,publishedAt=stamp), contentDetails=dict(duration='PT3M20S',relatedPlaylists=dict(uploads=vid)),
                          statistics=dict(videoCount=1,viewCount=1000*(i+1),subscriberCount=500+i,likeCount=15)))
    return items


def action(db, api, name, arg):
    collector = Collector(db, api)
    message = ''
    if name in ('search','refresh') and api is None:
        raise ValueError('Для поиска перезапустите с ключом YouTube Data API.')
    if name == 'config':
        auto.validate(arg)
        if arg['enabled'] and api is None:
            raise ValueError('Для автосбора перезапустите с ключом.')
        auto.put(db, 'config', arg)
        auto.put(db, 'state', 'Запуск…' if arg['enabled'] else 'Остановлено')
        WAKE.set()
        message = 'Настройки сохранены'
    elif name == 'history':
        return history(db,arg['id'])
    elif name == 'status':
        return auto.status(db)
    elif name == 'search':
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
        state = auto.status(db)
        if api is None:
            state['state'] = 'Нет ключа · автосбор недоступен'
        cfg = state['config']
        rows = auto.shortlist(db,cfg,**arg) if arg.pop('picks',False) else results(db, **arg)
        sources = [r[0] for r in db.execute('SELECT DISTINCT source FROM discovery ORDER BY source')]
        dates = [r[0] for r in db.execute('SELECT DISTINCT day FROM discovery ORDER BY day DESC')]
        return dict(rows=rows, sources=sources, days=dates, limits=LIMITS, demo=api is demo, **state,
                    plan=[[t['name'],t['phrases'][0]] for t in cfg['topics']], queries=[r[0] for r in db.execute('SELECT DISTINCT query FROM hits ORDER BY query')],
                    notes=[dict(r) for r in db.execute('SELECT * FROM notes ORDER BY id DESC')],
                    count=db.execute('SELECT count(*) FROM videos').fetchone()[0],
                    saved=db.execute('SELECT count(*) FROM videos WHERE saved=1').fetchone()[0])
    else:
        raise ValueError('Неизвестная операция')
    return dict(message=message)


class Handler(BaseHTTPRequestHandler):
    def log_request(self, code='-', size='-'):
        # Do not persist capability links in the access log.
        if not getattr(self,'path','').startswith('/reports/'):
            super().log_request(code,size)

    def send(self, body, mime='application/json', status=200):
        self.send_response(status)
        self.send_header('Content-Type', mime+'; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Frame-Options','DENY')
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self):
        if self.path.startswith('/reports/'):
            return insights.show(self)
        if self.path.startswith(agent_api.PREFIX):
            return agent_api.handle(self)
        if self.path != '/' or self.headers.get('Host') != self.server.host:
            return self.send_error(404)
        self.send((ROOT/'index.html').read_text(encoding='utf8').replace('__TOKEN__',TOKEN),'text/html')

    def do_POST(self):
        if self.path.startswith(agent_api.PREFIX):
            return agent_api.handle(self)
        if (self.headers.get('Host') != self.server.host or self.headers.get('X-Local') != TOKEN
                or self.headers.get('Origin') != 'http://' + self.server.host):
            return self.send_error(403)
        try:
            size = int(self.headers['Content-Length'])
            if not 0 < size <= 128000:
                return self.send_error(400)
            arg = json.loads(self.rfile.read(size))
            with closing(connect(self.server.path)) as db:
                name = self.path[1:]
                if name.startswith('yt_channel_') and name!='yt_channel_report':
                    # Same-origin UI actions are independent of agent permissions.
                    ui = SimpleNamespace(api=self.server.api,live=True,demo=self.server.demo)
                    if name in agent_api.LIVE and not ui.api:
                        raise ValueError('Для запроса нужен ключ YouTube')
                    result = agent_api.dispatch(db,name,arg,ui)
                    if name=='yt_channel_watch':
                        WAKE.set()
                else:
                    result = action(db, self.server.api, name, arg)
        except (ValueError, TypeError, LookupError, OverflowError, sqlite3.Error) as e:
            result = {'error':str(e)}
        self.send(json.dumps(result))


def background(path, api):
    while True:
        WAKE.clear()
        with closing(connect(path)) as db:
            try:
                channels.poll(db,api)
                auto.execute(db,api)
            except (ValueError, OSError, KeyError, sqlite3.Error) as e:
                auto.put(db,'state',f'Пауза до следующей проверки · {e}')
        WAKE.wait(1800)


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--agent-live', action='store_true', help='Разрешить агенту поиск, импорт, комментарии и наблюдение с расходом квоты')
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
        auto.init(db)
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
            try:
                channels.poll(db,api)
                auto.execute(db,api,manual=True)
                print(auto.status(db)['state'], usage(db))
            except ValueError as e:
                raise SystemExit(str(e))
            return

    with HTTPServer(('127.0.0.1',args.port),Handler) as server:
        server.wake = WAKE
        server.agent_token = agent_api.token_for(DATA)
        server.live, server.demo = args.agent_live, args.demo
        server.host = '127.0.0.1:' + str(server.server_port)
        server.path, server.api = path, (api if args.demo or key else None)
        if server.api:
            threading.Thread(target=background, args=(path,api), daemon=True).start()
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
