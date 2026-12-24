# 一次性：個股外資持股比例、融資融券餘額、股權分散表（千張/400張大戶），2013-09 起
# 第3輪：只剩股權分散表（已存在的檔案會跳過）
import os, time, requests, pandas as pd
tok = os.environ.get('FINMIND_TOKEN', '')
ids = open('data/tw_chip_ids.txt').read().split()
S = requests.Session()
def get(ds, sid):
    for k in range(80):
        try:
            r = S.get('https://api.finmindtrade.com/api/v4/data', params=dict(dataset=ds, data_id=sid, start_date='2013-09-01', end_date='2026-12-31', token=tok), timeout=120)
            j = r.json()
            if r.status_code == 200: return pd.DataFrame(j.get('data', []))
            print(ds, sid, r.status_code, j.get('msg'), flush=True)
            time.sleep(60 if r.status_code == 402 else 5)  # 402：每小時額度用完，最多等約 80 分鐘
        except Exception as e:
            print(ds, sid, 'err', e, flush=True); time.sleep(5)
    return pd.DataFrame()
def hold(d):
    if not len(d): return d
    lv = d.HoldingSharesLevel.astype(str)
    big1000 = lv.str.contains('more than 1,000,001')
    big400 = big1000 | lv.str.match(r'^(400,001|600,001|800,001)')
    g = d.assign(p1000=d.percent.where(big1000, 0), p400=d.percent.where(big400, 0))
    return g.groupby(['date', 'stock_id'], as_index=False)[['p1000', 'p400']].sum()
JOBS = [('TaiwanStockShareholding', ['date', 'stock_id', 'ForeignInvestmentSharesRatio'], None, 'tw_chip_fh'),
        ('TaiwanStockMarginPurchaseShortSale', ['date', 'stock_id', 'MarginPurchaseTodayBalance', 'ShortSaleTodayBalance'], None, 'tw_chip_mg'),
        ('TaiwanStockHoldingSharesPer', None, hold, 'tw_chip_hold')]
t0 = time.time()
ONLY = os.environ.get('JOB', '')
for ds, cols, fn, out in JOBS:
    if ONLY and out != ONLY: continue
    if os.path.exists(f'data/{out}.csv.gz') and not os.environ.get('RETRY_MISSING'): continue
    L, miss = [], []
    for i, sid in enumerate(ids):
        d = get(ds, sid)
        if fn: d = fn(d)
        elif len(d): d = d[[c for c in cols if c in d]]
        (L.append(d) if len(d) else miss.append(sid))
        if i % 200 == 0: print(ds, i, len(ids), f'{time.time()-t0:.0f}s', flush=True)
    D = pd.concat(L, ignore_index=True) if L else pd.DataFrame()
    D.to_csv(f'data/{out}.csv.gz', index=False)
    open(f'data/{out}_missing.txt', 'w').write('\n'.join(miss))
    print(ds, 'done', len(D), 'rows, missing', len(miss), flush=True)
