# 美股長期驗證回測（第21～38段 ≈ 2008～2016），全美股2000（A＋B）＋期間已下市股票；評估日固定以 2026-12-26 為「今天」推算
# 段號從 us_bt_queue.txt 第一行讀（例：21-38），依序跑；做完的段存 data/usbt/第N段.parquet，沒跑完的存進度，下次接續
import os, sys, io, time, json, types, datetime as _d, contextlib
import pandas as pd
sys.path.insert(0, '.')
FIX = _d.date(2026, 12, 26)
class FD(_d.date):
    @classmethod
    def today(cls): return FD(FIX.year, FIX.month, FIX.day)
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
    import stock_analyzer_us_poc as U
U.dt = types.SimpleNamespace(**{k: getattr(_d, k) for k in dir(_d) if not k.startswith('__')}); U.dt.date = FD
U._PG_RATE['per_min'] = 0
tok = os.environ['FMP_API_KEY']
OUT = 'data/usbt'; os.makedirs(OUT, exist_ok=True)
log = lambda *a: print(time.strftime('%H:%M:%S'), *a, flush=True)
T0 = time.time(); BUDGET = float(os.environ.get('BUDGET_MIN', 320)) * 60
q = open('us_bt_queue.txt').readline().strip()
a, b = (int(x) for x in q.split('-')) if '-' in q else (int(q), int(q))
# 1) SPY／QQQ 長期日線（🧭 局勢判斷用）
for sym in ('SPY', 'QQQ'):
    f = f'{OUT}/bench_{sym}.csv'
    if not os.path.exists(f):
        try:
            j = U.fmp_get('/historical-price-eod/full', {'symbol': sym, 'from': '2005-01-01', 'to': str(FIX)}, tok)
            pd.DataFrame(j if isinstance(j, list) else j.get('historical', [])).to_csv(f, index=False); log('基準', sym, '完成')
        except Exception as e:
            log('基準', sym, '失敗', e)
# 2) 股票池（全美股2000 A＋B；整個驗證期共用同一份，存檔確保每段一致）
uf = f'{OUT}/universe.json'
if os.path.exists(uf):
    uni = json.load(open(uf))
else:
    uni = U.fetch_market_universe(tok); json.dump(uni, open(uf, 'w'), ensure_ascii=False)
ids0 = [u['id'] for u in uni]; names = {u['id']: u['name'] for u in uni}
log('股票池', len(ids0), '檔；段', a, '～', b)
for SEG in range(a, b + 1):
    FINAL, PROG = f'{OUT}/第{SEG}段.parquet', f'{OUT}/第{SEG}段_prog.csv.gz'
    if os.path.exists(FINAL):
        continue
    if time.time() - T0 > BUDGET - 20 * 60:
        log('時間快到，留給下一輪'); break
    SEGNAME = [o for o in U.BT_SEG_OPTIONS if f'第{SEG}段' in o][0]
    off = (U.BT_SEG_OPTIONS.index(SEGNAME) - 1) * U.BT_SEG_MONTHS; months = U.BT_SEG_MONTHS
    ws = U._ds(FD.today() - _d.timedelta(days=int((off + months) * 30.44))); we = U._ds(FD.today() - _d.timedelta(days=int(off * 30.44)))
    dlf = f'{OUT}/第{SEG}段_delist.json'
    if os.path.exists(dlf):
        dl = json.load(open(dlf))
    else:
        dl = [u for u in U.fetch_delisted(tok, ws, we) if u['id'] not in set(ids0)]; json.dump(dl, open(dlf, 'w'), ensure_ascii=False)
    univ = ids0 + sorted(u['id'] for u in dl); nm = dict(names, **{u['id']: u['name'] for u in dl})
    prior, skip = None, None
    if os.path.exists(PROG):
        prior, m = U.bt_ck_load(PROG); skip = m.get('done_ids')
    meta0 = dict(v=1, mkt='US', seg=SEGNAME, label=f'第{SEG}段', months=months, off=off, univ='全美股2000（A＋B）＋下市', ids=univ, names={}, total=len(univ),
                 date=str(FIX), opts=dict(div=True, sector=True, earn=True, pt=False, ev=False, fq=True, minpx=10.0, liq=1000, mcap=True, delist=True))
    log(f'第{SEG}段 {ws}～{we}：{len(ids0)} 檔＋下市 {len(dl)} 檔' + (f'，接續已完成 {len(skip)} 檔' if skip else ''))
    def save(frames, n, done_ids):
        data = U.bt_ck_bytes(frames, dict(meta0, done=n, done_ids=done_ids))
        if data:
            open(PROG + '.tmp', 'wb').write(data); os.replace(PROG + '.tmp', PROG)
    def on_part(k, parts, n, total, frames, done_ids):
        save(frames, n, done_ids); log(f'  第{SEG}段 進度 {n}/{total}，{(time.time() - T0) / 60:.0f} 分')
    df, stt = U.run_backtest(tok, univ, months, True, True, 1000 * 10000, U.VP_DEFAULTS, include_mcap=True, names=nm, workers=8, min_px=10.0,
                             end_offset_months=off, include_earn=True, include_pt=False, include_ev=False, include_fq=True,
                             skip_ids=skip, prior=prior, on_part=on_part, parts=20, should_stop=lambda: time.time() - T0 > BUDGET)
    log(f'  第{SEG}段 結果', {k: v for k, v in stt.items() if k not in ('done_ids', 'top_fail')})
    n = int(stt.get('done_n') or 0)
    if n >= len(univ):
        df.to_parquet(FINAL, compression='zstd', index=False)
        if os.path.exists(PROG): os.remove(PROG)
        log(f'✅ 第{SEG}段完成 {len(df)} 筆')
    else:
        if len(df): save([U.frame_arrays(df)], n, stt.get('done_ids') or [])
        log(f'⏸ 第{SEG}段停在 {n}/{len(univ)}'); break
    del df
if all(os.path.exists(f'{OUT}/第{s}段.parquet') for s in range(a, b + 1)):
    open(f'{OUT}/DONE', 'w').write(q); log('全部完成')
