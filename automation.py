"""Daily discovery and six-hour follow-up. State belongs to one local database."""
import json
from datetime import date, timedelta
from pathlib import Path

from research import Collector, now, pacific_day, usage, LIMITS

DEFAULT = {
    'enabled': False, 'budget': 100, 'views': 1000, 'age': 90, 'hours': 168,
    'subs': 0, 'take': 20, 'per_channel': 1, 'gain': 0,
    'reserve':20, 'start':pacific_day(now()),
    'experiments': json.loads(Path(__file__).with_name('experiments.json').read_text(encoding='utf8')),
    'topics': json.loads(Path(__file__).with_name('plan.json').read_text(encoding='utf-8-sig')),
    'modes': [[24,'date'], [72,'viewCount'], [168,'viewCount'], [168,'relevance']]
}


def init(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS settings(k PRIMARY KEY, v);
    CREATE TABLE IF NOT EXISTS jobs(day, request, PRIMARY KEY(day,request));
    CREATE INDEX IF NOT EXISTS hits_query ON hits(query,video);
    """)


    cfg = setting(db,'config',{})
    if 'experiments' not in cfg:
        put(db,'config',{**DEFAULT,**cfg,'start':pacific_day(now())})


def setting(db, key, default):
    row = db.execute('SELECT v FROM settings WHERE k=?',(key,)).fetchone()
    return json.loads(row[0]) if row else default


def put(db, key, value):
    with db:
        db.execute('INSERT OR REPLACE INTO settings VALUES(?,?)',(key,json.dumps(value)))


def validate(cfg):
    if not isinstance(cfg,dict) or type(cfg.get('enabled')) is not bool:
        raise ValueError('Неверная настройка запуска')
    for k, limit in dict(budget=100,views=10**12,age=36500,hours=87600,subs=10**10,
                         take=50,per_channel=50,gain=10**12).items():
        if type(cfg.get(k)) is not int or not (int(k in ('budget','take','per_channel','hours')) <= cfg[k] <= limit):
            raise ValueError(f'Проверьте поле {k}, максимум {limit}')
    modes = cfg.get('modes')
    if not modes or len(modes)>20:
        raise ValueError('Задайте от 1 до 20 режимов')
    for hours, order in modes:
        if type(hours) is not int or not 1<=hours<=87600 or order not in ('date','viewCount','relevance'):
            raise ValueError('Пример режима: 72 viewCount')
    total = 0
    for topic in cfg['topics']:
        n = topic['budget']
        if type(n) is not int or not 0<=n<=100:
            raise ValueError('Лимит темы от 0 до 100')
        if not topic['phrases'] or any(not 0<len(q.strip())<=200 for q in topic['phrases']):
            raise ValueError('Для каждой темы нужна фраза до 200 символов')
        total += n
    if type(cfg['reserve']) is not int or not 0 <= cfg['reserve'] <= 100:
        raise ValueError('Резерв экспериментов от 0 до 100')
    date.fromisoformat(cfg['start'])
    for exp in cfg['experiments']:
        if type(exp['every']) is not int or not 1<=exp['every']<=365:
            raise ValueError('Интервал от 1 до 365 дней')
        if type(exp['hours']) is not int or not 1<=exp['hours']<=87600:
            raise ValueError('Проверьте окно эксперимента')
        if exp['order'] not in ('date','viewCount','relevance'):
            raise ValueError('Проверьте порядок поиска')
        if not exp['phrases'] or any(not 0<len(q.strip())<=200 for q in exp['phrases']):
            raise ValueError('Проверьте фразы эксперимента')
    if not total and not cfg['reserve']:
        raise ValueError('Включите хотя бы одну тему или эксперимент')


def next_run(cfg, exp, day):
    anchor = date.fromisoformat(cfg['start'])
    today = date.fromisoformat(day)
    return max(anchor, today + timedelta(days=(anchor-today).days % exp['every'])).isoformat()


def schedule(cfg, day):
    """Allocate experiments first, then one pass over phrases before extra modes."""
    validate(cfg)
    offset = date.fromisoformat(day).toordinal()
    reserved = min(cfg['budget'],cfg['reserve'])
    tests, regular, seen = [], [], set()
    for i,exp in enumerate(cfg['experiments']):
        if exp['enabled'] and next_run(cfg,exp,day)==day:
            for j,phrase in enumerate(exp['phrases']):
                tests.append((j,i,exp['name'],(phrase.strip(),exp['hours'],exp['order'])))
    output = []
    for _,_,source,job in sorted(tests):
        if len(output)>=reserved:
            break
        if job not in seen:
            output.append((source,job))
            seen.add(job)
    for i, topic in enumerate(cfg['topics']):
        phrases, modes = topic['phrases'], cfg['modes']
        n = topic['budget']
        used = 0
        for j in range(len(phrases)*len(modes)):
            if used>=n:
                break
            q = phrases[(offset+j)%len(phrases)].strip()
            # First pass covers every phrase. Rotate supplemental windows.
            cycle = j // len(phrases)
            h,order = modes[0 if not cycle else 1+(offset+i+cycle-1)%(len(modes)-1)]
            job = (q,h,order)
            if job not in seen:
                seen.add(job)
                regular.append((j//len(phrases),(used+0.5)/n,i,'Обход · '+topic['name'],job))
                used+=1
    output.extend((source,job) for _,_,_,source,job in sorted(regular))
    return output[:cfg['budget']]


def status(db):
    cfg = setting(db,'config',DEFAULT)
    day = pacific_day(now())
    done = db.execute('SELECT count(*) FROM jobs WHERE day=?',(day,)).fetchone()[0]
    jobs = schedule(cfg,day)
    regular = sum(source.startswith('Обход · ') for source,_ in jobs)
    return dict(config=cfg, done=done, planned=len(jobs), regular=regular,
                dates=[next_run(cfg,exp,day) for exp in cfg['experiments']],
                state=setting(db,'state','Ожидание'), quota=usage(db))


def execute(db, api, manual=False):
    cfg = setting(db,'config',DEFAULT)
    if not manual and not cfg['enabled']:
        return
    day = pacific_day(now())
    with db:
        db.execute('DELETE FROM jobs WHERE day<>?',(day,))
    def active():
        return pacific_day(now()) == day and setting(db,'config',DEFAULT) == cfg

    class Worker(Collector):
        def call(self, method, **args):
            if method == 'search':
                # Claim the job and charge the local budget atomically before HTTP.
                with db:
                    db.execute('BEGIN IMMEDIATE')
                    if not active() or usage(db).get('search',0)>=cfg['budget']:
                        return []
                    if not db.execute('INSERT OR IGNORE INTO jobs VALUES(?,?)',(day,request)).rowcount:
                        return []
                    db.execute("INSERT INTO quota VALUES(?,'search',1) ON CONFLICT(day,bucket) "
                               "DO UPDATE SET used=used+1",(day,))
                return api(method,**args)
            return super().call(method,**args)

    worker = Worker(db,api)
    put(db,'state','Идёт поиск')
    for worker.source, job in schedule(cfg,day):
        if not active():
            return
        spent = usage(db)
        if spent.get('search',0) >= min(cfg['budget'],LIMITS['search']):
            break
        if spent.get('other',0)+2 > LIMITS['other']:
            raise ValueError('Недостаточно квоты на статистику')
        request = json.dumps(job)
        worker.search(*job)
    # Recheck previously found videos even if they disappeared from search.
    put(db,'state','Повторные замеры')
    cutoff = int(now().timestamp()) - 6*3600
    recent = (now()-timedelta(hours=cfg['hours'])).isoformat()
    # Include videos imported from the previous version with only a hits entry.
    ids = [r[0] for r in db.execute("""SELECT id FROM videos WHERE updated<=?
        AND (saved=1 OR published>=? OR
          (updated<=? AND EXISTS(SELECT 1 FROM hits d WHERE d.video=videos.id)))
        ORDER BY saved DESC,updated,id LIMIT 5000""",(cutoff,recent,cutoff-18*3600))]
    for i in range(0,len(ids),50):
        if not active():
            return
        if usage(db).get('other',0)+2>LIMITS['other']:
            raise ValueError('Недостаточно квоты на замеры')
        worker.refresh(ids[i:i+50])
    put(db,'state',f'Проверено {now():%d.%m %H:%M} UTC · повторно {len(ids)}')


def shortlist(db, cfg, query='', days=0, saved=False, source='', day='', **unused):
    # Use the latest sample at least one hour older, avoiding near-duplicate searches.
    age = min(filter(bool,[days,cfg['age']]),default=0)
    created = (now()-timedelta(days=age)).isoformat() if age else ''
    published = (now()-timedelta(hours=cfg['hours'])).isoformat()
    rows = db.execute("""
        WITH pool AS (
          SELECT v.*, s.views AS previous, s.stamp AS previous_at
          FROM videos v LEFT JOIN samples s ON s.video=v.id AND s.stamp=(
             SELECT max(stamp) FROM samples WHERE video=v.id AND stamp<=v.updated-3600)
          WHERE published>=? AND v.views>=? AND (?='' OR created>=?)
          AND (?=0 OR subs<=?) AND saved>=?
          AND (?='' OR id IN (SELECT video FROM hits WHERE query=?))
          AND ((?='' AND ?='') OR id IN (SELECT video FROM discovery
               WHERE (?='' OR source=?) AND (?='' OR day=?) AND (?='' OR query=?)))
        ), chosen AS (
          SELECT *,row_number() OVER (PARTITION BY cid ORDER BY views DESC,id) AS pos
          FROM pool WHERE ?=0 OR views-previous>=?
        ) SELECT * FROM chosen WHERE pos<=? ORDER BY views DESC,id LIMIT ?
    """,(published,cfg['views'],created,created,cfg['subs'],cfg['subs'],int(saved),
         query,query,source,day,source,source,day,day,query,query,cfg['gain'],cfg['gain'],cfg['per_channel'],cfg['take']))
    return [dict(r) for r in rows]
