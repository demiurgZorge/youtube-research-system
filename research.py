"""Local YouTube research cache. All times except quota day are UTC."""
import json
import sqlite3
from datetime import date, datetime, timedelta, timezone
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

UTC = timezone.utc
LIMITS = {'search': 100, 'other': 10000}


def now():
    return datetime.now(UTC)


def pacific_day(t):
    # US Pacific DST since 2007. Works on Windows without an IANA database.
    def sunday(month, day, hour):
        start = datetime(t.year, month, day, hour, tzinfo=UTC)
        return start + timedelta(days=(6 - start.weekday()) % 7)
    summer = sunday(3, 8, 10) <= t < sunday(11, 1, 9)
    return (t - timedelta(hours=7 if summer else 8)).date().isoformat()


def connect(path):
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    db.executescript("""
    PRAGMA foreign_keys=ON;
    PRAGMA secure_delete=ON;
    CREATE TABLE IF NOT EXISTS quota(day, bucket, used INTEGER, PRIMARY KEY(day,bucket));
    CREATE TABLE IF NOT EXISTS videos(
        id TEXT PRIMARY KEY, title, channel, cid, created, subs, published, duration,
        views INTEGER, likes, comments, first_seen, updated, saved DEFAULT 0);
    CREATE TABLE IF NOT EXISTS hits(
        video REFERENCES videos(id) ON DELETE CASCADE, query, stamp, PRIMARY KEY(video,query));
    CREATE TABLE IF NOT EXISTS samples(
        video REFERENCES videos(id) ON DELETE CASCADE, stamp, views, PRIMARY KEY(video,stamp));
    CREATE INDEX IF NOT EXISTS sample_time ON samples(stamp);
    CREATE TABLE IF NOT EXISTS notes(id INTEGER PRIMARY KEY, kind, body, stamp);
    """)
    db.executescript("""
    CREATE TABLE IF NOT EXISTS channel_samples(
        cid TEXT, stamp INTEGER, views INTEGER, PRIMARY KEY(cid,stamp));
    CREATE INDEX IF NOT EXISTS channel_time ON channel_samples(stamp);
    CREATE TABLE IF NOT EXISTS discovery(
        video REFERENCES videos(id) ON DELETE CASCADE, source TEXT, day TEXT, query TEXT,
        stamp INTEGER, PRIMARY KEY(video,source,day,query));
    CREATE INDEX IF NOT EXISTS discovery_filter ON discovery(source,day,video);
    CREATE INDEX IF NOT EXISTS discovery_stamp ON discovery(stamp);
    CREATE INDEX IF NOT EXISTS video_channel ON videos(cid,published);
    CREATE TABLE IF NOT EXISTS profiles(
        cid TEXT PRIMARY KEY, title, created, subs, public_count, description, country, stamp INTEGER);
    CREATE TABLE IF NOT EXISTS imports(
        cid TEXT PRIMARY KEY, token TEXT, stamp INTEGER);
    CREATE TABLE IF NOT EXISTS watches(
        cid TEXT PRIMARY KEY, hours INTEGER, due INTEGER, last_ok INTEGER, error TEXT);
    CREATE INDEX IF NOT EXISTS video_updated ON videos(updated);
    CREATE INDEX IF NOT EXISTS hits_stamp ON hits(stamp);
    """)
    purge(db)
    return db


def purge(db):
    cutoff = int((now() - timedelta(days=29)).timestamp())
    with db:
        db.execute('DELETE FROM profiles WHERE stamp<=?', (cutoff,))
        db.execute('DELETE FROM imports WHERE stamp<=?', (cutoff,))
        db.execute('DELETE FROM discovery WHERE stamp<=?', (cutoff,))
        db.execute('DELETE FROM channel_samples WHERE stamp<=?', (cutoff,))
        db.execute('DELETE FROM samples WHERE stamp<=?', (cutoff,))
        db.execute('DELETE FROM hits WHERE stamp<=?', (cutoff,))
        db.execute('DELETE FROM videos WHERE updated<=?', (cutoff,))
        db.execute('UPDATE videos SET first_seen=updated WHERE first_seen<=?', (cutoff,))


def usage(db):
    return dict(db.execute('SELECT bucket,used FROM quota WHERE day=?', (pacific_day(now()),)))


def reserve(db, bucket):
    with db:
        db.execute('BEGIN IMMEDIATE')
        day = pacific_day(now())
        db.execute('INSERT OR IGNORE INTO quota VALUES (?,?,0)', (day, bucket))
        if not db.execute('UPDATE quota SET used=used+1 WHERE day=? AND bucket=? AND used<?',
                          (day, bucket, LIMITS[bucket])).rowcount:
            raise ValueError('Достигнут локальный лимит ' + bucket)


class Page(list):
    def __init__(self, data):
        super().__init__(data['items'])
        self.next_page = data.get('nextPageToken')


def fetch(key, method, **params):
    if not key:
        raise ValueError('Для поиска перезапустите с ключом YouTube Data API.')
    url = 'https://www.googleapis.com/youtube/v3/' + method + '?' + urlencode(params)
    try:
        with urlopen(Request(url, headers={'X-Goog-Api-Key': key}), timeout=20) as response:
            return Page(json.load(response))
    except HTTPError as err:
        try:
            reason = json.load(err)['error']['errors'][0]['reason']
        except (ValueError, KeyError, IndexError, TypeError):
            reason = ''
        if reason not in ('quotaExceeded','dailyLimitExceeded','rateLimitExceeded',
                          'commentsDisabled','videoNotFound','playlistNotFound','keyInvalid','accessNotConfigured','forbidden','badRequest'):
            reason = 'Проверьте ключ, ограничения и квоты в Google Cloud'
        raise ValueError(f'YouTube HTTP {err.code} · {reason}') from None
    except (OSError, KeyError, ValueError):
        raise ValueError('Не удалось получить ответ YouTube. Проверьте сеть.') from None


def number(stats, key):
    return int(stats[key]) if key in stats else None


class Collector:
    source = "Вручную"

    def __init__(self, db, api):
        self.db, self.api = db, api

    def call(self, method, **params):
        reserve(self.db, 'search' if method == 'search' else 'other')
        return self.api(method, **params)

    def search(self, query, hours=168, order='viewCount', language=''):
        query = query.strip()
        if not 0 < len(query) <= 200 or not 1 <= hours <= 87600:
            raise ValueError('Укажите запрос и окно от 1 до 87600 часов.')
        if order not in ('viewCount', 'date', 'relevance'):
            raise ValueError('Неверная сортировка')
        since = now() - timedelta(hours=hours)
        options = {'relevanceLanguage': language} if language else {}
        found = self.call('search', part='snippet', q=query, type='video', maxResults=50,
                          order=order, publishedAfter=since.strftime('%Y-%m-%dT%H:%M:%SZ'), **options)
        return self.refresh([v['id']['videoId'] for v in found], query)

    def refresh(self, ids, query=None, owner=None):
        ids = list(dict.fromkeys(ids))
        total = new = 0
        for offset in range(0, len(ids), 50):
            batch = ids[offset:offset+50]
            items = self.call('videos', part='snippet,contentDetails,statistics', id=','.join(batch))
            if owner:
                items = [v for v in items if v['snippet']['channelId']==owner['id']]
            cids = sorted({v['snippet']['channelId'] for v in items})
            channels = {owner['id']:owner} if owner else {c['id']: c for c in self.call('channels', part='snippet,statistics',
                                                     id=','.join(cids))} if cids else {}
            stamp = int(now().timestamp())
            with self.db as db:
                for cid, channel in ([] if owner else channels.items()):
                    count = number(channel.get('statistics', {}), 'viewCount')
                    if count is not None:
                        db.execute('INSERT OR REPLACE INTO channel_samples VALUES(?,?,?)',
                                   (cid,stamp,count))
                for missing in set(batch) - {v['id'] for v in items}:
                    db.execute('DELETE FROM videos WHERE id=? AND (? IS NULL OR cid=?)',
                               (missing, owner and owner['id'], owner and owner['id']))
                for v in items:
                    vid, info, stats = v['id'], v['snippet'], v.get('statistics', {})
                    cid = info['channelId']
                    c = channels.get(cid, {})
                    cs = c.get('statistics', {})
                    subs = None if cs.get('hiddenSubscriberCount') else number(cs, 'subscriberCount')
                    views = number(stats, 'viewCount')
                    new += db.execute('INSERT OR IGNORE INTO videos(id,first_seen) VALUES(?,?)',
                                      (vid, stamp)).rowcount
                    db.execute("""UPDATE videos SET title=?,channel=?,cid=?,created=?,subs=?,
                        published=?,duration=?,views=?,likes=?,comments=?,updated=? WHERE id=?""",
                        (info['title'], info['channelTitle'], cid, c.get('snippet', {}).get('publishedAt'),
                         subs, info['publishedAt'], v['contentDetails']['duration'], views,
                         number(stats,'likeCount'), number(stats,'commentCount'), stamp, vid))
                    db.execute('INSERT OR REPLACE INTO samples VALUES(?,?,?)', (vid, stamp, views))
                    if query:
                        db.execute('INSERT OR REPLACE INTO discovery VALUES(?,?,?,?,?)',
                                   (vid,self.source,pacific_day(datetime.fromtimestamp(stamp,UTC)),query,stamp))
                        db.execute('INSERT OR REPLACE INTO hits VALUES(?,?,?)', (vid, query, stamp))
                    total += 1
        if owner:
            return total, new
        return f'Получено {total} · впервые в базе {new}'


def results(db, query='', days=0, saved=False, sort='views', page=0, source='', day=''):
    order = {'views':'views','date':'published','recent':'first_seen','young':'created'}[sort]
    cutoff = (now() - timedelta(days=days)).isoformat() if days else ''
    sql = f"""SELECT v.*, (SELECT views FROM samples WHERE video=v.id AND stamp<v.updated
                ORDER BY stamp DESC LIMIT 1) previous,
                (SELECT max(stamp) FROM samples WHERE video=v.id AND stamp<v.updated) previous_at
              FROM videos v WHERE (?='' OR id IN (SELECT video FROM hits WHERE query=?))
              AND (?='' OR created>=?) AND saved>=?
              AND ((?='' AND ?='') OR id IN (SELECT video FROM discovery
                   WHERE (?='' OR source=?) AND (?='' OR day=?) AND (?='' OR query=?)))
              ORDER BY {order} DESC,id LIMIT 51 OFFSET ?"""
    return [dict(r) for r in db.execute(sql,(query,query,cutoff,cutoff,int(saved),source,day,source,source,day,day,query,query,page*50))]


def history(db, vid):
    record = db.execute('SELECT cid FROM videos WHERE id=?', (vid,)).fetchone()
    if not record:
        raise ValueError('Ролик больше не в базе')
    timeline = {}
    for kind, table, field, key in [('video','samples','video',vid),
                                    ('channel','channel_samples','cid',record['cid'])]:
        for stamp, views in db.execute(
                f'SELECT stamp, views FROM {table} WHERE {field}=? AND views IS NOT NULL ORDER BY stamp',
                (key,)):
            day = pacific_day(datetime.fromtimestamp(stamp, UTC))
            timeline.setdefault(day, {'day':day})[kind] = dict(stamp=stamp, views=views)
    previous = {}
    for day, row in sorted(timeline.items()):
        for kind in ('video','channel'):
            if kind in row:
                before = previous.get(kind)
                if before and (date.fromisoformat(day)-date.fromisoformat(before[0])).days == 1:
                    row[kind]['delta'] = row[kind]['views'] - before[1]
                previous[kind] = day, row[kind]['views']
    found = db.execute('SELECT DISTINCT source,day,query FROM discovery WHERE video=? ORDER BY day DESC',(vid,))
    return dict(days=[timeline[d] for d in sorted(timeline, reverse=True)],
                sources=[dict(r) for r in found])
