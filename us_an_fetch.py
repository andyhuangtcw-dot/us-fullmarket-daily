# 2026-12-27 X方案（分析師方向）資料：全美股池＋第21～38段下市股，抓 FMP 分析師相關「歷史逐筆」資料，供回測用（只用當時已發布的）
#   grades.parquet    /grades              評等異動（日期、機構、前後評等、升降）
#   pt.parquet        /price-target-news   目標價逐筆（日期、機構、目標價、發布時股價）
#   ghist.parquet     /grades-historical   每月共識評等家數（強買／買／持有／賣／強賣）
#   earn.parquet      /earnings            每季 EPS／營收 預估 vs 實際（財報驚喜）
# 可中斷接續：每 200 檔存一次 data/usan/part_*.parquet；全部完成寫 data/usan/DONE
import os, sys, io, time, json, glob, contextlib
import pandas as pd
sys.path.insert(0, '.')
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
    import stock_analyzer_us_poc as U
from concurrent.futures import ThreadPoolExecutor
U.RATE_LIMIT_PER_MIN = int(os.environ.get('FMP_PER_MIN', 280))
tok = os.environ['FMP_API_KEY']
OUT = 'data/usan'; os.makedirs(OUT, exist_ok=True)
log = lambda *a: print(time.strftime('%H:%M:%S'), *a, flush=True)
T0 = time.time(); BUDGET = float(os.environ.get('BUDGET_MIN', 320)) * 60
uni = [u['id'] for u in json.load(open('data/usbt/universe.json'))]
dl = set()
for f in glob.glob('data/usbt/*_delist.json'):
    dl |= {u['id'] for u in json.load(open(f))}
ids = uni + sorted(dl - set(uni))
done = set()
for f in glob.glob(f'{OUT}/part_*_ids.json'):
    done |= set(json.load(open(f)))
todo = [s for s in ids if s not in done]
log(f'股票 {len(ids)} 檔（池 {len(uni)}＋下市 {len(dl - set(uni))}），已完成 {len(done)}，剩 {len(todo)}')

def get(path, p):
    try:
        j = U.fmp_get(path, p, tok)
        return j if isinstance(j, list) else []
    except Exception as e:
        return [{'_err': str(e)[:120]}]

def one(s):
    fs = U.to_fmp_symbol(s); R = {}
    R['grades'] = [dict(sid=s, date=str(x.get('date'))[:10], firm=x.get('gradingCompany'), prev=x.get('previousGrade'),
                        new=x.get('newGrade'), act=x.get('action')) for x in get('/grades', dict(symbol=fs, limit=5000)) if '_err' not in x]
    pt = []
    for pg in range(60):
        j = get('/price-target-news', dict(symbol=fs, page=pg, limit=100))
        if not j or '_err' in j[0]:
            break
        pt += [dict(sid=s, date=str(x.get('publishedDate'))[:10], firm=x.get('analystCompany') or x.get('newsPublisher'),
                    analyst=x.get('analystName'), pt=x.get('adjPriceTarget') or x.get('priceTarget'), px=x.get('priceWhenPosted')) for x in j]
        if len(j) < 100:
            break
    R['pt'] = pt
    R['ghist'] = [dict(sid=s, **{k: v for k, v in x.items() if k != 'symbol'}) for x in get('/grades-historical', dict(symbol=fs, limit=1000)) if '_err' not in x]
    R['earn'] = [dict(sid=s, **{k: v for k, v in x.items() if k != 'symbol'}) for x in get('/earnings', dict(symbol=fs, limit=1000)) if '_err' not in x]
    return R

# 2026-12-30 額度保護：先試抓 AAPL；每批若全部 0 筆或出現額度錯誤就停止（不把這批記成已完成）
QK = ('limit', 'quota', 'exceed', '429', 'bandwidth', 'upgrade')
pf = get('/earnings', dict(symbol='AAPL', limit=10))
if not pf or '_err' in pf[0]:
    log('預檢失敗（可能額度不足）：', pf[:1]); sys.exit(2)
CH = 200
k0 = len(glob.glob(f'{OUT}/part_*_ids.json'))
for i in range(0, len(todo), CH):
    if time.time() - T0 > BUDGET:
        log('時間到，下次接續'); break
    batch = todo[i:i + CH]
    with ThreadPoolExecutor(8) as ex:
        res = list(ex.map(one, batch))
    k = k0 + i // CH
    n_all = sum(len(x[key]) for x in res for key in ('grades', 'pt', 'ghist', 'earn'))
    if n_all == 0:
        log('這批全部 0 筆，可能額度不足 → 停止，下次接續'); sys.exit(3)
    for key in ('grades', 'pt', 'ghist', 'earn'):
        rows = [r for x in res for r in x[key]]
        if rows:
            pd.DataFrame(rows).astype(str).to_parquet(f'{OUT}/part_{k:03d}_{key}.parquet', compression='zstd', index=False)
    json.dump(batch, open(f'{OUT}/part_{k:03d}_ids.json', 'w'))
    log(f'批次 {k}：{len(batch)} 檔；評等 {sum(len(x["grades"]) for x in res)}、目標價 {sum(len(x["pt"]) for x in res)}、'
        f'月共識 {sum(len(x["ghist"]) for x in res)}、財報 {sum(len(x["earn"]) for x in res)} 筆；{(time.time() - T0) / 60:.0f} 分')
else:
    open(f'{OUT}/DONE', 'w').write('ok'); log('全部完成')
