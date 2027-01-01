"""Bounded read-only analysis for small-context clients. No network calls."""
from datetime import datetime, timezone
from html import escape
import secrets
import time
from urllib.parse import quote

import automation
from research import now, pacific_day

NAMES = {'yt_batch_history', 'yt_channel_videos', 'yt_experiment_results', 'yt_changes', 'yt_report'}


def series(db, ids, start, end, channel=False, baseline=False, daily=False):
    """One indexed range scan per group, including an optional pre-window anchor."""
    if not ids:
        return {}
    table, key = ('channel_samples', 'cid') if channel else ('samples', 'video')
    marks = ','.join('?' for _ in ids)
    params = [*ids, start, end]
    sql = f"""SELECT {key},stamp,views FROM {table}
              WHERE {key} IN ({marks}) AND stamp>=? AND stamp<=? AND views IS NOT NULL"""
    if baseline:
        sql += f""" UNION ALL SELECT {key},stamp,views FROM {table} AS s
                    WHERE {key} IN ({marks}) AND stamp=(
                        SELECT max(t.stamp) FROM {table} AS t
                        WHERE t.{key}=s.{key} AND t.stamp<? AND t.views IS NOT NULL)
                    AND NOT EXISTS (SELECT 1 FROM {table} AS x
                        WHERE x.{key}=s.{key} AND x.stamp=? AND x.views IS NOT NULL)"""
        params.extend([*ids,start,start])
    output = {}
    for identifier, stamp, views in db.execute(sql+' ORDER BY 1,2', params):
        item = output.setdefault(identifier,dict(first=stamp, before=views, count=0))
        item.update(last=stamp, views=views, count=item['count']+1)
        if daily:
            day = pacific_day(datetime.fromtimestamp(stamp,timezone.utc))
            item.setdefault('days',{})[day] = [stamp,views]
    return output


def interval(s):
    if not s:
        return [0,None,None,None,None,None]
    delta = s['views']-s['before'] if s['count']>=2 else None
    rate = round(delta*3600/(s['last']-s['first']),2) if delta is not None else None
    return [s['count'],s['first'],s['last'],s['views'],delta,rate]


def choose(db, name, args, end):
    ids = args.get('video_ids')
    if ids is not None:
        if name=='yt_report' and any(k not in ('video_ids','days','links') for k in args):
            raise ValueError('Для video_ids разрешён только параметр days')
        marks=','.join('?' for _ in ids)
        rows={r['id']:r for r in db.execute(f'SELECT * FROM videos WHERE id IN ({marks})', ids)}
        return [rows[i] for i in ids if i in rows], None, [i for i in ids if i not in rows]
    limit,offset=args.get('limit',50 if name in ('yt_batch_history','yt_report') else 20),args.get('offset',0)
    if name in ('yt_report','yt_batch_history') and not any(
            k in args for k in ('source','channel_id','channel_days','min_views','text','day','saved')):
        picks=automation.shortlist(db,automation.setting(db,'config',automation.DEFAULT))
        rows=picks[offset:offset+limit+1]
    else:
        where,params=[],[]
        if 'source' in args:
            match=['source=?']
            params.append(args['source'])
            if 'day' in args:
                match.append('day=?')
                params.append(args['day'])
            where.append('id IN (SELECT video FROM discovery WHERE '+' AND '.join(match)+')')
        elif 'day' in args:
            raise ValueError('Для day укажите source')
        for field,test in [('channel_id','cid=?'),('min_views','views>=?'),('saved','saved=?')]:
            if field in args:
                where.append(test)
                params.append(args[field])
        if 'text' in args:
            db.create_function('fold',1,lambda x:(x or '').casefold())
            where.append("instr(fold(title || ' ' || channel),?)>0")
            params.append(args['text'].casefold())
        if 'channel_days' in args:
            where.append('julianday(created)>=julianday(?,\'unixepoch\')-?')
            params.extend([end,args['channel_days']])
        if name=='yt_changes':
            where.append('updated>=? AND updated<=?')
            params.extend([args['since'],end])
        order='updated,id' if name=='yt_changes' else 'views DESC,id'
        sql='SELECT * FROM videos WHERE '+' AND '.join(where)+' ORDER BY '+order+' LIMIT ? OFFSET ?'
        rows=db.execute(sql,[*params,limit+1,offset]).fetchall()
    return rows[:limit],offset+limit if len(rows)>limit else None,[]


def channel_age(created,end):
    if not created:
        return None
    created_at=datetime.fromisoformat(created.replace('Z','+00:00'))
    return int((end-created_at.timestamp())//86400)


def analysis(db,name,args,server):
    end=int(now().timestamp())
    start=args.get('since',end-args.get('days',7)*86400)
    if start>end:
        raise ValueError('since в будущем. Передайте Unix-секунды.')
    db.execute('BEGIN')
    rows,next_offset,missing=choose(db,name,args,end)
    channels=list(dict.fromkeys(r['cid'] for r in rows))
    opts=dict(start=start,end=end,baseline=name=='yt_changes',daily=args.get('daily',False))
    stats=series(db,[r['id'] for r in rows],**opts)
    totals=series(db,channels,channel=True,**opts)
    columns=['id','title','cid','channel','channel_days','subs','published',
             'samples','from','to','views','delta','per_hour']
    if name=='yt_changes':
        columns.append('new_in_cache')
    items=[]
    for r in rows:
        row=[r['id'],r['title'],r['cid'],r['channel'],channel_age(r['created'],end),
             r['subs'],r['published'],*interval(stats.get(r['id']))]
        if name=='yt_changes':
            row.append(r['first_seen']>=start)
        items.append(row)
    result=dict(start=start,end=end,columns=columns,rows=items,next_offset=next_offset,
                missing=missing,channel_columns=['cid',*columns[7:13]],
                channels=[[cid,*interval(totals.get(cid))] for cid in channels])
    if opts['daily']:
        result['daily_pt']={kind:{k:s['days'] for k,s in group.items()}
                            for kind,group in [('videos',stats),('channels',totals)]}
    if name=='yt_experiment_results':
        result['source']=args['source']
        result['runs']=[list(r) for r in db.execute(
            'SELECT day,count(DISTINCT video) FROM discovery WHERE source=? GROUP BY day ORDER BY day DESC',
            (args['source'],))]
    if name=='yt_report':
        result['url']=publish(server,render(items,start,end,server.demo))
        result['measured']=sum(row[11] is not None for row in items)
        result['count']=len(items)
        result['columns']=['id','title','channel','channel_days','from','to','views','delta','per_hour','cid']
        result['rows']=[[row[i] for i in (0,1,3,4,8,9,10,11,12,2)] for row in items]
        if args.get('links', True):
            result['columns'].extend(['video_url', 'channel_url'])
            for compact, row in zip(result['rows'], items):
                urls = youtube_links(row[0], row[2], server.demo)
                compact.extend([urls['video_url'], urls['channel_url']])
        del result['channels'],result['channel_columns']
    return result


def youtube_links(vid, cid, demo):
    video = None if demo or not vid else 'https://www.youtube.com/watch?v=' + quote(vid, safe='')
    channel = None if demo or not cid else 'https://www.youtube.com/channel/' + quote(cid, safe='')
    return dict(video_url=video, channel_url=channel)


def render(items,start,end,demo):
    def link(text, url):
        label = escape(text)
        if not url:
            return label
        return f'<a href="{escape(url)}" target="_blank" rel="noopener noreferrer">{label}</a>'


    def fmt(value):
        return '—' if value is None else f'{value:,}'.replace(',',' ')
    def stamp(t):
        return datetime.fromtimestamp(t,timezone.utc).strftime('%Y-%m-%d %H:%M:%S') if t else '—'
    body=[]
    for vid,title,cid,channel,age,subs,published,n,first,last,views,delta,rate in items:
        urls = youtube_links(vid, cid, demo)
        label = link(title, urls['video_url'])
        author = link(channel, urls['channel_url'])
        body.append(f"""<tr><td>{label}<small>{author} · канал {fmt(age)} дн.
            · {fmt(subs)} подп.</small></td><td>{fmt(views)}</td><td>{fmt(delta)}</td>
            <td>{fmt(rate)}</td><td>{n}<small>{stamp(first)}<br>{stamp(last)}</small></td></tr>""")
    return f"""<!doctype html><html lang="ru"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1">
    <title>Наблюдения YouTube</title><style>
    body{{margin:4vw auto;padding:0 4vw;max-width:1100px;font:16px/1.5 system-ui;color:#173148}}
    table{{border-collapse:collapse;width:100%}} td,th{{text-align:right;padding:14px;border-bottom:1px solid #ddd}}
    td:first-child,th:first-child{{text-align:left}}td:not(:first-child){{white-space:nowrap}}
    a{{color:#135f5c;font-weight:bold}}small{{display:block;color:#546678}}section{{overflow:auto}}
    </style><h1>{'Демо · ' if demo else ''}Наблюдения YouTube · {len(items)}</h1>
    <p>{stamp(start)} — {stamp(end)} UTC</p>
    <p>Прирост между первым и последним доступными замерами. Среднее за час рассчитано
    за этот интервал. Прочерк означает недостаточно данных. Заголовки не подтверждают использование ИИ.</p>
    <section><table><tr><th>Ролик</th><th>Просмотры</th><th>Прирост</th><th>В час</th><th>Замеры · UTC</th></tr>
    {''.join(body)}</table></section></html>"""


def publish(server,html):
    # Ephemeral, loopback-only capability links. No API tokens or disk exports.
    active=getattr(server,'reports',{})
    current=time.monotonic()
    server.reports={p:v for p,v in active.items() if v[0]>current}
    if len(server.reports)>=32:
        server.reports.pop(next(iter(server.reports)))
    path='/reports/'+secrets.token_urlsafe(24)
    server.reports[path]=(current+3600,html)
    return 'http://'+server.host+path


def show(handler):
    entry=getattr(handler.server,'reports',{}).get(handler.path)
    if handler.headers.get('Host')!=handler.server.host or not entry or entry[0]<=time.monotonic():
        return handler.send_error(404)
    handler.send(entry[1],'text/html')
