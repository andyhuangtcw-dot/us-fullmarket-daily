# 一次性：抓 2016～2026 歷史注意股／處置股（上櫃 TPEx、上市 TWSE、FinMind 處置期間）
import requests, os, json, time, datetime as dt
os.makedirs('data/alerthist', exist_ok=True)
H = {'User-Agent': 'Mozilla/5.0'}
S = requests.Session(); S.headers.update(H)
log = open('data/alerthist/log.txt', 'w')
def L(*a):
    print(*a, flush=True); log.write(' '.join(map(str, a)) + '\n'); log.flush()
def get(u, **k):
    for i in range(3):
        try:
            r = S.get(u, timeout=40, **k)
            if r.status_code == 200: return r
            L('HTTP', r.status_code, u)
        except Exception as e:
            L('ERR', e, u)
        time.sleep(2 + i * 3)
# 1) FinMind 處置期間
tok = os.environ.get('FINMIND_TOKEN', '')
for ds in ['TaiwanStockDispositionSecuritiesPeriod', 'TaiwanStockSuspended']:
    try:
        r = S.get('https://api.finmindtrade.com/api/v4/data', params=dict(dataset=ds, start_date='2015-01-01', end_date='2026-12-31'),
                  headers={'Authorization': f'Bearer {tok}'} if tok else {}, timeout=120)
        j = r.json(); L('finmind', ds, r.status_code, j.get('msg'), len(j.get('data') or []))
        json.dump(j.get('data') or [], open(f'data/alerthist/finmind_{ds}.json', 'w'), ensure_ascii=False)
    except Exception as e:
        L('finmind ERR', ds, e)
# 2) TPEx 處置（每月）
out = []
d = dt.date(2015, 12, 1)
while d <= dt.date(2026, 12, 1):
    e = (d.replace(day=28) + dt.timedelta(days=4)).replace(day=1) - dt.timedelta(days=1)
    r = get(f'https://www.tpex.org.tw/www/zh-tw/bulletin/disposal?startDate={d:%Y/%m/%d}&endDate={e:%Y/%m/%d}&response=json')
    if r:
        try:
            t = r.json()['tables'][0]; out.append(dict(m=str(d), fields=t['fields'], data=t['data']))
        except Exception as ex: L('tpex disposal parse', d, ex)
    d = e + dt.timedelta(days=1); time.sleep(0.4)
json.dump(out, open('data/alerthist/tpex_disposal.json', 'w'), ensure_ascii=False); L('tpex disposal months', len(out), sum(len(x['data']) for x in out))
# 3) TWSE 處置（每月；www 連得到才有）
out = []; ok = True
d = dt.date(2015, 12, 1)
while d <= dt.date(2026, 12, 1) and ok:
    e = (d.replace(day=28) + dt.timedelta(days=4)).replace(day=1) - dt.timedelta(days=1)
    r = get(f'https://www.twse.com.tw/announcement/punish?response=json&startDate={d:%Y%m%d}&endDate={e:%Y%m%d}')
    if r is None and not out: ok = False; L('TWSE www 連不到，跳過'); break
    if r:
        try: out.append(dict(m=str(d), j=r.json()))
        except Exception as ex: L('twse punish parse', d, ex)
    d = e + dt.timedelta(days=1); time.sleep(0.5)
json.dump(out, open('data/alerthist/twse_punish.json', 'w'), ensure_ascii=False); L('twse punish months', len(out))
# 4) 注意股：每個交易日（TPEx attention 單日；TWSE notice 單日）
tp, tw = {}, {}
d = dt.date(2016, 1, 1)
while d <= dt.date(2026, 12, 18):
    if d.weekday() < 5:
        r = get(f'https://www.tpex.org.tw/www/zh-tw/bulletin/attention?startDate={d:%Y/%m/%d}&endDate={d:%Y/%m/%d}&response=json')
        if r:
            try:
                t = r.json()['tables'][0]; f = {k: i for i, k in enumerate(t['fields'])}
                if t['data']: tp[str(d)] = [x[f['證券代號']] for x in t['data']]
            except Exception: pass
        if ok:
            r = get(f'https://www.twse.com.tw/announcement/notice?response=json&startDate={d:%Y%m%d}&endDate={d:%Y%m%d}')
            if r:
                try:
                    j = r.json(); fl = j.get('fields') or []; ix = fl.index('證券代號') if '證券代號' in fl else 1
                    if j.get('data'): tw[str(d)] = [x[ix] for x in j['data']]
                except Exception: pass
        time.sleep(0.25)
    if d.day == 1: L('notice', d, len(tp), len(tw))
    d += dt.timedelta(days=1)
json.dump(dict(tpex=tp, twse=tw), open('data/alerthist/notice.json', 'w'), ensure_ascii=False); L('notice done', len(tp), len(tw))
