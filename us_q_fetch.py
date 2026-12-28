# 2027-01 季度財報（Premium：完整季度三表）→ 2016～2026 因子回測用；依 filingDate 才可用，避免偷看未來
#   data/usq/part_XXX_{is,bs,cf}.parquet、part_XXX_ids.json；全部完成寫 data/usq/DONE
#   額度用完／連續錯誤 → 立刻停止，不把失敗的股票記成完成（上次分析師資料的教訓）
import os, sys, io, time, json, glob, contextlib
import pandas as pd
sys.path.insert(0, '.')
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
    import stock_analyzer_us_poc as U
from concurrent.futures import ThreadPoolExecutor
U.RATE_LIMIT_PER_MIN = int(os.environ.get('FMP_PER_MIN', 600))
tok = os.environ['FMP_API_KEY']
OUT = 'data/usq'; os.makedirs(OUT, exist_ok=True)
log = lambda *a: print(time.strftime('%H:%M:%S'), *a, flush=True)
T0 = time.time(); BUDGET = float(os.environ.get('BUDGET_MIN', 320)) * 60
EP = {'is': '/income-statement', 'bs': '/balance-sheet-statement', 'cf': '/cash-flow-statement'}
ids = json.load(open(f'{OUT}/ids.json'))
done = set()
for f in glob.glob(f'{OUT}/part_*_ids.json'):
    done |= set(json.load(open(f)))
todo = [s for s in ids if s not in done]
log(f'股票 {len(ids)}，已完成 {len(done)}，剩 {len(todo)}')

class Quota(Exception):
    pass

def get(path, sym):
    try:
        j = U.fmp_get(path, dict(symbol=sym, period='quarter', limit=60), tok)
    except Exception as e:  # noqa
        m = str(e)
        if any(k in m for k in ('402', '403', '429', 'Limit', 'limit', 'andwidth', 'Exclusive', 'Special Endpoint', 'upgrade', 'plan')):
            raise Quota(m[:200])
        raise
    if isinstance(j, dict) and any(k in str(j) for k in ('Limit Reach', 'Error Message')):
        raise Quota(str(j)[:200])
    return j if isinstance(j, list) else []

# 先試一筆：額度不夠就直接結束（不動任何進度）
try:
    t = get(EP['is'], 'AAPL')
    if not t:
        raise Quota('AAPL 季度損益表回傳空白')
    log(f'額度檢查 OK：AAPL 季度損益表 {len(t)} 季，最早 {t[-1].get("date")}，欄位含 filingDate={("filingDate" in t[0])}')
except Quota as e:
    log('❌ FMP 額度不足或權限不符，停止：', e); sys.exit(2)

def one(s):
    fs = U.to_fmp_symbol(s); R = {}
    for k, p in EP.items():
        R[k] = [dict(sid=s, **{kk: vv for kk, vv in x.items() if kk not in ('symbol', 'link', 'finalLink')}) for x in get(p, fs)]
    return s, R

CH = 200; k0 = len(glob.glob(f'{OUT}/part_*_ids.json')); bad = 0
for i in range(0, len(todo), CH):
    if time.time() - T0 > BUDGET:
        log('時間到，下次接續'); break
    batch = todo[i:i + CH]; res = []; stop = None
    with ThreadPoolExecutor(8) as ex:
        futs = [ex.submit(one, s) for s in batch]
        for f in futs:
            try:
                res.append(f.result()); bad = 0
            except Quota as e:
                stop = str(e)
            except Exception as e:  # noqa  個別股票失敗：不記完成，下次重抓
                bad += 1
                if bad >= 20:
                    stop = f'連續 {bad} 檔失敗：{str(e)[:120]}'
    k = k0 + i // CH
    ok = [s for s, _ in res]
    for key in EP:
        rows = [r for _, R in res for r in R[key]]
        if rows:
            pd.DataFrame(rows).astype(str).to_parquet(f'{OUT}/part_{k:03d}_{key}.parquet', compression='zstd', index=False)
    json.dump(ok, open(f'{OUT}/part_{k:03d}_ids.json', 'w'))
    log(f'批次 {k}：成功 {len(ok)}/{len(batch)} 檔；損益表 {sum(len(R["is"]) for _, R in res)} 季；{(time.time() - T0) / 60:.0f} 分')
    if stop:
        log('❌ 停止：', stop); sys.exit(3)
else:
    left = [s for s in ids if s not in set().union(*[set(json.load(open(f))) for f in glob.glob(f'{OUT}/part_*_ids.json')])]
    if left:
        log(f'還有 {len(left)} 檔沒成功，下次推送 us_q_queue.txt 會重抓')
    else:
        open(f'{OUT}/DONE', 'w').write('ok'); log('全部完成')
