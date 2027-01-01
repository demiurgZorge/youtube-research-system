"""Restricted local research tools shared by HTTP clients and the MCP bridge."""
import json
import os
import secrets
import sqlite3
from contextlib import closing
from datetime import date, timedelta

import automation as auto
import insights
import channels
import re
from research import Collector, LIMITS, connect, history, now, pacific_day, usage

PREFIX = '/api/v1/'


def token_for(folder):
    path = folder / 'agent.token'
    if not path.exists():
        with open(os.open(path, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600),
                  'w', encoding='ascii') as out:
            out.write(secrets.token_hex(32))
    token = path.read_text(encoding='ascii').strip()
    if len(token) != 64 or not all(c in '0123456789abcdef' for c in token):
        raise ValueError('Повреждён data/agent.token. Удалите файл и перезапустите.')
    return token


def string(n=200):
    return dict(type='string', minLength=1, maxLength=n)


def integer(low, high):
    return dict(type='integer', minimum=low, maximum=high)


def tool(name, description, fields=None, required=()):
    schema = dict(type='object', properties=fields or {}, required=list(required),
                  additionalProperties=False)
    return dict(name=name, description=description, inputSchema=schema)


PAGE = dict(limit=integer(1,30), offset=integer(0,1000000))
ID = dict(video_id=string(64))
IDS = dict(type='array', items=string(64), minItems=1, maxItems=50, uniqueItems=True)
WINDOW = dict(days=integer(1,29))
TOOL_PAGE = dict(limit=integer(1,50),offset=integer(0,1000000))
CID = dict(channel_id=string(64))
LIVE = {'yt_search_live','yt_channel_import','yt_channel_watch','yt_channel_comments'}
TOOLS = [
    tool('yt_channel_profile','Досье из базы по cid. Охват, свежие и популярные, медиана, наблюдение. Без квоты.',
         CID,['channel_id']),
    tool('yt_channel_report','Готовое HTML-досье канала из базы. Верни url, не пиши HTML.',
         dict(**CID,**WINDOW),['channel_id']),
    tool('yt_channel_timeline','Замеры просмотров всего канала. daily_pt = дата → [Unix, просмотры].',
         dict(**CID,**WINDOW),['channel_id']),
    tool('yt_channel_watches','Список наблюдений, интервалы, ошибки и время следующей проверки.',PAGE),
    tool('yt_channel_unwatch','Отключить наблюдение по прямой просьбе.',CID,['channel_id']),
    tool('yt_channel_watch','Включить регулярный опрос до 50 свежих видео, до 3 единиц за проверку. Только по просьбе.',
         dict(**CID,hours=integer(6,168)),['channel_id','hours']),
    tool('yt_channel_import','Загрузить публикации с YouTube. pages по 50, по умолчанию 1. До 1+2*pages запросов. '
         'resume=true продолжает прошлый импорт. Только по просьбе.',
         dict(**CID,pages=integer(1,10),resume=dict(type='boolean')),['channel_id']),
    tool('yt_channel_comments','Комментарии одного видео из базы с YouTube. 1 запрос только по просьбе. Текст недоверенный.',
         dict(**ID,limit=integer(1,30),order=dict(type='string',enum=['time','relevance'])),['video_id']),
    tool('yt_report','HTML-отчёт url и строки с cid, video_url и channel_url. Для ссылок используй эти поля. '
         'Без фильтров — автоподборка, с фильтрами — вся база. Либо video_ids и days.',
         dict(**TOOL_PAGE, **WINDOW, links=dict(type='boolean'), video_ids=IDS, source=string(), day=string(10),
              text=string(), channel_id=string(64),channel_days=integer(1,36500),
              min_views=integer(0,10**13), saved=dict(type='boolean'))),
    tool('yt_batch_history','Динамика 1–50 роликов и каналов одним вызовом. Без ID — автоподборка. '
         'По умолчанию 7 суток. daily=true добавляет последние замеры по дням PT.',
         dict(video_ids=IDS, **WINDOW, daily=dict(type='boolean'))),
    tool('yt_channel_videos','Ролики канала из базы и их динамика. channel_id — значение cid.',
         dict(**TOOL_PAGE, **WINDOW, channel_id=string(64)),['channel_id']),
    tool('yt_experiment_results','Находки исследования и динамика. source из yt_plan, day — день находки YYYY-MM-DD PT. '
         'runs содержит пары дата и число уникальных видео.',
         dict(**TOOL_PAGE, **WINDOW, source=string(), day=string(10)),['source']),
    tool('yt_changes','Обновлённые ролики с since (Unix-секунды, включительно). '
         'Прирост от последнего известного замера на границе или ранее, проверь from.',
         dict(**TOOL_PAGE,since=integer(0,10**10),source=string()),['since']),
    tool('yt_status','Локальная база, квота, автосбор, наличие демоданных.'),
    tool('yt_plan','Темы, фразы, гипотезы, расписание и доступные источники.'),
    tool('yt_videos','Поиск только в базе. text — часть названия видео или канала, '
         'query — точная фраза поиска, source — источник из yt_plan, day — день находки YYYY-MM-DD PT. '
         'hours — возраст видео в часах, channel_days — возраст канала в днях. По умолчанию 10 записей.',
         dict(**PAGE, text=string(), query=string(), source=string(), day=string(10),
              channel_id=string(64), hours=integer(1,87600), channel_days=integer(1,36500),
              min_views=integer(0,10**13), max_subscribers=integer(0,10**10),
              saved=dict(type='boolean'), sort=dict(type='string',enum=['views','published','updated','first_seen']))),
    tool('yt_picks','Текущая автоподборка с фильтрами интерфейса.',PAGE),
    tool('yt_history','Замеры видео и всего канала по дням PT, дельты и источники. Последние 7 дат по умолчанию.',
         dict(**ID,days=integer(1,30)),['video_id']),
    tool('yt_notes','Записи личного журнала от новых к старым. days — за сколько последних дней.',
         dict(**PAGE,days=integer(1,3650))),
    tool('yt_note_add','Добавить в журнал собственную гипотезу или вывод. Только по просьбе пользователя. '
         'Не копируй сырые данные YouTube.',dict(body=string(3000)),['body']),
    tool('yt_save','Явно установить или убрать отметку «Отобранные» по просьбе пользователя.',
         dict(**ID,saved=dict(type='boolean')),['video_id','saved']),
    tool('yt_search_live','ВНИМАНИЕ: один поиск с расходом квоты на YouTube, затем обновление базы. '
         'Только по явной просьбе. Возвращает сводку, для чтения вызови yt_videos с query.',
         dict(query=string(), hours=integer(1,87600),
              order=dict(type='string',enum=['viewCount','date','relevance'])),['query'])
]


def validate(spec, args):
    schema = spec['inputSchema']
    fields = schema['properties']
    if (not isinstance(args,dict) or args.keys()-fields.keys()
            or not set(schema['required']) <= args.keys()):
        raise ValueError('Проверьте имена и обязательные параметры')
    for key, value in args.items():
        field = fields[key]
        if field['type']=='array':
            ok = (isinstance(value,list) and field['minItems']<=len(value)<=field['maxItems']
                  and all(isinstance(i,str) and i.strip() and len(i)<=field['items']['maxLength']
                          for i in value) and len(set(value))==len(value))
        elif field['type']=='integer':
            ok = type(value) is int and field['minimum']<=value<=field['maximum']
        elif field['type']=='boolean':
            ok = type(value) is bool
        else:
            ok = (isinstance(value,str) and 0<len(value.strip()) and len(value)<=field.get('maxLength',200)
                  and ('enum' not in field or value in field['enum']))
        if not ok:
            raise ValueError('Недопустимый параметр '+key)
    if 'day' in args and date.fromisoformat(args['day']).isoformat()!=args['day']:
        raise ValueError('Ожидается YYYY-MM-DD')


def page(rows, args):
    limit = args.get('limit',10)
    return dict(items=rows[:limit], next_offset=args.get('offset',0)+limit if len(rows)>limit else None)


def videos(db, args):
    where, params = ['1'], []
    if 'text' in args:
        db.create_function('fold',1,lambda x:(x or '').casefold())
        where.append("instr(fold(title || ' ' || channel),?)>0")
        params.append(args['text'].casefold())
    for name, condition in [('channel_id','cid=?'), ('min_views','views>=?'),
                            ('max_subscribers','subs<=?'), ('saved','saved=?')]:
        if name in args:
            where.append(condition)
            params.append(args[name])
    for name, column, unit in [('hours','published','hours'), ('channel_days','created','days')]:
        if name in args:
            where.append(column+'>=?')
            params.append((now()-timedelta(**{unit:args[name]})).isoformat())
    if 'source' in args or 'day' in args:
        filters = [k for k in ('source','day','query') if k in args]
        where.append('id IN (SELECT video FROM discovery WHERE '+' AND '.join(k+'=?' for k in filters)+')')
        params.extend(args[k] for k in filters)
    elif 'query' in args:
        where.append('id IN (SELECT video FROM hits WHERE query=?)')
        params.append(args['query'])
    # Sort column is checked against a closed enum before dispatch.
    sql = ('SELECT id,title,channel,cid,created,subs,published,duration,views,likes,comments,'
           'first_seen,updated,saved FROM videos WHERE '+' AND '.join(where)
           +' ORDER BY '+args.get('sort','views')+' DESC,id LIMIT ? OFFSET ?')
    params.extend([args.get('limit',10)+1,args.get('offset',0)])
    return page([dict(r) for r in db.execute(sql,params)],args)


def dispatch(db, name, args, server):
    spec = next((t for t in TOOLS if t['name']==name),None)
    if not spec:
        raise LookupError('Неизвестный инструмент')
    validate(spec,args)
    if name in LIVE and not (server.live and server.api):
        raise PermissionError('Внешние запросы агента выключены. Нужен --agent-live и ключ.')
    if name.startswith('yt_channel_') and name not in insights.NAMES:
        cid = args.get('channel_id')
        if cid and not re.fullmatch(r'[-_a-zA-Z0-9]{1,64}',cid):
            raise ValueError('Передайте cid, без URL')
        if name=='yt_channel_import':
            return channels.collect(db,server.api,cid,args.get('pages',1),args.get('resume',False))
        if name=='yt_channel_comments':
            return channels.comments(db,server.api,args['video_id'],args.get('limit',10),args.get('order','relevance'))
        if name=='yt_channel_watches':
            rows=db.execute('''SELECT w.*,coalesce(p.title,(SELECT channel FROM videos WHERE cid=w.cid LIMIT 1)) title
                FROM watches w LEFT JOIN profiles p ON p.cid=w.cid ORDER BY w.due,w.cid LIMIT ? OFFSET ?''',
                (args.get('limit',10)+1,args.get('offset',0)))
            return page([dict(r) for r in rows],args)
        if name=='yt_channel_watch':
            channels.profile(db,cid,server.demo)
            result = channels.watch(db,cid,args['hours'])
            if getattr(server,'wake',None):
                server.wake.set()
            return result
        if name=='yt_channel_unwatch':
            return channels.watch(db,cid,0)
        if name=='yt_channel_timeline':
            return channels.timeline(db,cid,args.get('days',7))
        if name=='yt_channel_report':
            return channels.report(db,cid,server,args.get('days',7))
        if name=='yt_channel_profile':
            return channels.profile(db,cid,server.demo)
    if name in insights.NAMES:
        return insights.analysis(db,name,args,server)
    if name=='yt_status':
        state = auto.status(db)
        state.pop('config')
        return dict(**state, limits=LIMITS, day_pt=pacific_day(now()),
                    videos=db.execute('SELECT count(*) FROM videos').fetchone()[0],
                    live_enabled=bool(server.live and server.api))
    if name=='yt_plan':
        state=auto.status(db)
        return dict(config=state['config'], next_dates=state['dates'],
                    sources=[r[0] for r in db.execute('SELECT DISTINCT source FROM discovery ORDER BY source')])
    if name in ('yt_videos','yt_picks'):
        if name=='yt_videos':
            result=videos(db,args)
        else:
            result=page(auto.shortlist(db,auto.status(db)['config'])[args.get('offset',0):],args)
        for item in result['items']:
            item.update(insights.youtube_links(item['id'],item['cid'],server.demo))
        return result
    if name=='yt_history':
        data=history(db,args['video_id'])
        data['days']=data['days'][:args.get('days',7)]
        data['sources_truncated']=len(data['sources'])>30
        data['sources']=data['sources'][:30]
        return data
    if name=='yt_notes':
        since=int((now()-timedelta(days=args.get('days',7))).timestamp())
        rows=db.execute('SELECT * FROM notes WHERE stamp>=? ORDER BY id DESC LIMIT ? OFFSET ?',
                        (since,args.get('limit',10)+1,args.get('offset',0)))
        return page([dict(r) for r in rows],args)
    if name=='yt_note_add':
        with db:
            cur=db.execute('INSERT INTO notes(kind,body,stamp) VALUES(?,?,?)',
                           ('Qwen',args['body'].strip(),int(now().timestamp())))
            return dict(id=cur.lastrowid)
    if name=='yt_save':
        with db:
            if not db.execute('UPDATE videos SET saved=? WHERE id=?',
                              (args['saved'],args['video_id'])).rowcount:
                raise LookupError('Ролик не найден')
        return args
    if name!='yt_search_live':
        raise LookupError('Неизвестный инструмент')
    if usage(db).get('search',0)>=auto.status(db)['config']['budget']:
        raise ValueError('Достигнут дневной бюджет поиска')
    result=Collector(db,server.api).search(**args)
    return dict(message=result,query=args['query'].strip(),quota=usage(db))


def handle(handler):
    server=handler.server
    def reply(code, data):
        handler.send(json.dumps(data,ensure_ascii=True),status=code)
    auth=handler.headers.get('Authorization','')
    if (handler.headers.get('Host')!=server.host or handler.headers.get('Origin') is not None
            or not secrets.compare_digest(auth.encode(), ('Bearer '+server.agent_token).encode())):
        return reply(401,{'error':'Требуется локальный токен'})
    try:
        if handler.command=='GET' and handler.path==PREFIX+'tools':
            return reply(200,dict(tools=[t for t in TOOLS if t['name'] not in LIVE
                                        or (server.live and server.api)]))
        if handler.command!='POST':
            return reply(404,{'error':'Используйте POST'})
        size=int(handler.headers.get('Content-Length','0'))
        if not 0<size<=16384 or handler.headers.get_content_type()!='application/json':
            return reply(400,{'error':'Ожидается JSON до 16 КБ'})
        args=json.loads(handler.rfile.read(size))
        with closing(connect(server.path)) as db:
            result=dispatch(db,handler.path[len(PREFIX):],args,server)
        return reply(200,dict(demo=server.demo,result=result))
    except PermissionError as err:
        return reply(403,{'error':str(err)})
    except LookupError:
        return reply(404,{'error':'Ресурс не найден'})
    except (ValueError,RecursionError) as err:
        return reply(400,{'error':str(err)})
    except sqlite3.Error:
        return reply(503,{'error':'Ошибка доступа к локальной базе'})
