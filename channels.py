"""Channel research. Imports and subscription polling share the same quota ledger."""
from datetime import datetime, timezone
from html import escape
from statistics import median

import insights
from research import Collector, LIMITS, now, number, usage


def clock():
    return int(now().timestamp())


def collect(db, api, cid, pages=1, resume=False, polling=False):
    token = None
    if resume:
        row = db.execute('SELECT token FROM imports WHERE cid=?', (cid,)).fetchone()
        if not row or not row[0]:
            raise ValueError('Продолжения нет. Начните с первой страницы.')
        token = row[0]
    if usage(db).get('other',0)+1+2*pages > LIMITS['other']:
        raise ValueError('Не хватает остатка общей квоты. Уменьшите число страниц.')
    worker = Collector(db, api)
    owners = worker.call('channels', part='snippet,statistics,contentDetails', id=cid)
    if not owners or owners[0]['id'] != cid:
        raise ValueError('Канал недоступен')
    owner = owners[0]
    uploads = owner.get('contentDetails',{}).get('relatedPlaylists',{}).get('uploads')
    if not uploads:
        raise ValueError('Нет плейлиста публикаций')
    info, stats = owner['snippet'], owner.get('statistics',{})
    stamp = clock()
    subs = None if stats.get('hiddenSubscriberCount') else number(stats,'subscriberCount')
    views = number(stats,'viewCount')
    with db:
        db.execute('INSERT OR REPLACE INTO profiles VALUES(?,?,?,?,?,?,?,?)',
                   (cid,info['title'],info.get('publishedAt'),subs,number(stats,'videoCount'),
                    info.get('description',''),info.get('country'),stamp))
        if views is not None:
            db.execute('INSERT OR REPLACE INTO channel_samples VALUES(?,?,?)',(cid,stamp,views))
    received = added = scanned = 0
    calls = 1
    seen = set()
    for _ in range(pages):
        batch = worker.call('playlistItems',part='contentDetails',playlistId=uploads,
                            maxResults=50,**({'pageToken':token} if token else {}))
        calls += 1
        scanned += len(batch)
        ids = [item.get('contentDetails',{}).get('videoId') for item in batch]
        ids = [v for v in ids if v and v not in seen]
        seen.update(ids)
        if ids:
            count, new = worker.refresh(ids,owner=owner)
            calls += 1
            received += count
            added += new
        token = getattr(batch,'next_page',None)
        if not polling:
            with db:
                db.execute('INSERT OR REPLACE INTO imports VALUES(?,?,?)',(cid,token,clock()))
        if not token:
            break
    return dict(cid=cid, scanned=scanned, fetched=received, added=added, more=bool(token),
                requests=calls,quota=usage(db))


def watch(db,cid,hours):
    with db:
        if hours:
            db.execute("""INSERT INTO watches(cid,hours,due) VALUES(?,?,?)
                       ON CONFLICT(cid) DO UPDATE SET hours=excluded.hours,
                       due=min(watches.due,excluded.due)""",(cid,hours,clock()))
        else:
            db.execute('DELETE FROM watches WHERE cid=?',(cid,))
    return dict(cid=cid,watch_hours=hours)


def poll(db,api):
    for cid,hours,due in db.execute('SELECT cid,hours,due FROM watches WHERE due<=? ORDER BY due',
                                    (clock(),)).fetchall():
        with db:
            if not db.execute('UPDATE watches SET due=? WHERE cid=? AND due=?',
                              (clock()+hours*3600,cid,due)).rowcount:
                continue
        try:
            collect(db,api,cid,polling=True)
        except (ValueError,OSError,KeyError,TypeError) as exc:
            with db:
                db.execute('UPDATE watches SET error=? WHERE cid=?',(str(exc)[:200],cid))
        else:
            with db:
                db.execute('UPDATE watches SET last_ok=?,error=NULL WHERE cid=?',(clock(),cid))


def comments(db,api,vid,limit,order):
    if not db.execute('SELECT 1 FROM videos WHERE id=?',(vid,)).fetchone():
        raise ValueError('Ролик отсутствует в базе')
    batch = Collector(db,api).call('commentThreads',part='snippet',videoId=vid,
                                   maxResults=limit,order=order,textFormat='plainText')
    items = []
    for thread in batch:
        s = thread['snippet']['topLevelComment']['snippet']
        items.append(dict(text=s['textDisplay'][:500], likes=s.get('likeCount'),date=s.get('publishedAt')))
    return dict(video_id=vid,order=order,items=items)


def timeline(db,cid,days):
    end = clock()
    stats = insights.series(db,[cid],end-days*86400,end,channel=True,daily=True).get(cid)
    count,first,last,views,delta,_ = insights.interval(stats)
    return dict(cid=cid,samples=count,first=first,last=last,views=views,delta=delta,
                daily_pt=(stats or {}).get('days',{}))


def profile(db,cid,demo):
    meta = db.execute('SELECT * FROM profiles WHERE cid=?',(cid,)).fetchone()
    rows = db.execute('SELECT id,title,channel,created,subs,published,views,updated FROM videos '
                      'WHERE cid=? ORDER BY published DESC,id',(cid,)).fetchall()
    if not meta and not rows:
        raise ValueError('Нет данных по этому ID. Проверьте cid или выполните импорт.')
    latest = max(rows,key=lambda r:r['updated']) if rows else None
    data = dict(meta) if meta else dict(cid=cid,title=latest['channel'],created=latest['created'],
                                       public_count=None,subs=latest['subs'],stamp=latest['updated'])
    if latest and latest['updated']>data['stamp']:
        data.update(subs=latest['subs'],title=latest['channel'])
    cursor = db.execute('SELECT * FROM imports WHERE cid=?',(cid,)).fetchone()
    sub = db.execute('SELECT * FROM watches WHERE cid=?',(cid,)).fetchone()
    known = [r for r in rows if r['views'] is not None]
    def brief(r):
        return dict(id=r['id'],title=r['title'],published=r['published'],views=r['views'],
                    video_url=insights.youtube_links(r['id'],cid,demo)['video_url'])
    data.update(cached=len(rows),with_views=len(known),median_views=median(r['views'] for r in known) if known else None,
                oldest_cached=rows[-1]['published'] if rows else None,
                top=[brief(r) for r in sorted(known,key=lambda r:-r['views'])[:5]],
                latest=[brief(r) for r in rows[:5]],watch=dict(sub) if sub else None,
                more=bool(cursor['token']) if cursor else None,imported_at=cursor['stamp'] if cursor else None,
                channel_url=insights.youtube_links(None,cid,demo)['channel_url'])
    return data


def report(db,cid,server,days):
    p = profile(db,cid,server.demo)
    t = timeline(db,cid,days)
    def fmt(n):
        return '—' if n is None else f'{n:,}'.replace(',',' ')
    def link(title,url):
        label = escape(title)
        return f'<a href="{escape(url)}" target="_blank" rel="noreferrer">{label}</a>' if url else label
    def video(r):
        return f"<li>{link(r['title'],r['video_url'])} · {escape(r['published'][:10])} · {fmt(r['views'])}</li>"
    def utc(stamp):
        return datetime.fromtimestamp(stamp,timezone.utc).strftime('%d.%m %H:%M') if stamp else '—'
    html = f"""<!doctype html><html lang="ru"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1"><title>Досье канала</title>
    <style>body{{max-width:900px;margin:4vw auto;padding:16px;font:16px/1.6 system-ui;color:#163249}}
    a{{color:#006c64}}li{{margin:.5em 0}}section{{background:#eff6f6;padding:16px;border-radius:12px}}</style>
    <h1>{'Демо · ' if server.demo else ''}{link(p['title'],p['channel_url'])}</h1>
    <p>Канал с {escape((p['created'] or '—')[:10])} · подписчиков {fmt(p['subs'])}</p>
    <section>В базе {p['cached']} · публичных по данным канала {fmt(p['public_count'])}
    · медиана просмотров по {p['with_views']} роликам в базе {fmt(p['median_views'])}<br>
    Выборка может быть неполной. Просмотры накоплены за разное время.</section>
    <h2>Последние публикации в базе</h2><ol>{''.join(map(video,p['latest']))}</ol>
    <h2>Лидеры по просмотрам в базе</h2><ol>{''.join(map(video,p['top']))}</ol>
    <h2>Весь канал · окно {days} дн.</h2>
    <p>Замеров {t['samples']} · {utc(t['first'])} — {utc(t['last'])} UTC · изменение просмотров {fmt(t['delta'])}.
    Для изменения нужны два замера.</p>
    <p>Последний замер за день по Лос-Анджелесу</p>
    {''.join(f'<div>{day} · {fmt(pair[1])}</div>' for day,pair in t['daily_pt'].items())}</html>"""
    return dict(url=insights.publish(server,html),cached=p['cached'],channel_url=p['channel_url'],**t)
