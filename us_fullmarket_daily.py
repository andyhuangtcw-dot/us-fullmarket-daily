# -*- coding: utf-8 -*-
"""美股全市場每日自動分析（GitHub Actions 用）

流程：
  1. 判斷今天（紐約日期）是不是交易日、FMP 今天的收盤資料到了沒
  2. 全美股（股價≥10、成交金額≥1000萬美元）分批分析，每批 200 檔存一次進度到 state/
  3. 時間快用完（預設 320 分鐘）就先存檔結束，下一次排程從進度接著跑
  4. 全部跑完 → 算 🧭 依局勢配置（全市場前10、S&P＋NDX 前5 兩版）→ 寄 Email（摘要＋Excel＋進度檔）

本機測試：
  FMP_API_KEY=xxx python us_fullmarket_daily.py --force --no-mail
"""
import argparse
import datetime as dt
import glob
import io
import os
import re
import smtplib
import sys
import time
from email.message import EmailMessage
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

import stock_analyzer_us_poc as U

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, 'state')
NY = ZoneInfo('America/New_York')
TPE = ZoneInfo('Asia/Taipei')


class TimeBudget(BaseException):
    """時間用完：BaseException 才不會被 full_market_analyze 內的 except Exception 吃掉"""


def log(*a):
    print(time.strftime('%H:%M:%S'), *a, flush=True)


def paths(d):
    # 檔名加市場前綴：台股、美股放在同一個 repo 也不會互相覆蓋
    return (os.path.join(STATE, f'us_progress_{d}.json.gz'), os.path.join(STATE, f'us_done_{d}.json.gz'),
            os.path.join(STATE, f'us_mailed_{d}.txt'))


def cleanup(keep_days=10):
    cut = dt.date.today() - dt.timedelta(days=keep_days)
    for f in glob.glob(os.path.join(STATE, '*_20*')):
        try:
            m = re.search(r'(20\d\d-\d\d-\d\d)', os.path.basename(f))
            if m and dt.date.fromisoformat(m.group(1)) < cut:
                os.remove(f)
            continue
            d = dt.date.fromisoformat(os.path.basename(f).split('_')[1][:10])
            if d < cut:
                os.remove(f)
        except Exception:  # noqa
            pass


def market_inputs(token):
    """SPY 趨勢／保險、大盤狀態、QQQ 近 60 日相對 SPY"""
    bm = U.fetch_price(U.BENCHMARK_ID, token, 1250)
    closes, dates = [x['close'] for x in bm], [x['date'] for x in bm]
    tv = U.spy_trend_vol(closes)
    reg, reginfo = U.spy_regime(closes, dates)
    rel60, qcl = None, []
    try:
        qb = U.fetch_price('QQQ', token, 130)
        qc = [x['close'] for x in qb]
        qcl = qc
        if len(qc) > 61 and len(closes) > 61:
            rel60 = ((qc[-1] / qc[-61]) / (closes[-1] / closes[-61]) - 1) * 100
    except Exception as ex:  # noqa
        log('QQQ 抓取失敗', ex)
    smh = {}
    try:   # 2027-01-02 美股配置 X2 80%＋QQQ 20%（原 SMH）：搭配 ETF 收盤價
        smh = {str(x['date'])[:10]: x['close'] for x in U.fetch_price(MIX_ETF, token, 130)}
    except Exception as ex:  # noqa
        log(f'{MIX_ETF} 抓取失敗', ex)
    return dict(tv=tv, reg=reg, reginfo=reginfo, rel60=rel60, last=str(dates[-1])[:10], spy=closes, qqq=qcl, smh=smh)


def analyze(token, d, max_min, chunk):
    prog, done_f, _ = paths(d)
    K = U.CONSTANTS()
    try:   # 成分股名單：有 FMP 權限就用最新的
        U.apply_index_lists(U.fetch_index_lists(token))
        log('成分股名單', U.INDEX_LIST_SRC)
    except Exception as ex:  # noqa
        log('成分股名單沿用內建', ex)
    uni = U.fetch_market_universe(token)
    stocks = [u['id'] for u in uni]
    names = {**K['SP500_NAMES'], **{u['id']: u['name'] for u in uni}}
    resume = None
    if os.path.exists(prog):
        with open(prog, 'rb') as fh:
            resume = U.fm_ckpt_load(fh)
        stocks = list(stocks) + [x for x in resume.get('stocks') or [] if x not in set(stocks)]
        log(f"♻️ 接續：已分析 {len(resume.get('done') or [])}/{len(stocks)} 檔")
    log(f'全美股 {len(stocks)} 檔，開始分析')
    t0 = time.time()

    def on_batch(state, k, nb):
        with open(prog, 'wb') as fh:
            fh.write(U.fm_ckpt_bytes(state))
        el = (time.time() - t0) / 60
        log(f'第 {k}/{nb} 批完成，已分析 {len(state["done"])} 檔，候選 {len(state["cand_ids"])}，耗時 {el:.0f} 分')
        if el > max_min and k < nb:
            raise TimeBudget()

    ex_flags = dict(pe=False, pt=False, ev=False, **{k: True for k in U.FM_REQUIRED_FLAGS})
    cands, pool = U.full_market_analyze(stocks, token, 180, False, ex_flags, U.VP_DEFAULTS, 0.0, K, chunk,
                                        log=lambda m: None, names=names, resume=resume, on_batch=on_batch)
    lc = [dict(stockId=r['stockId'], name=r.get('name'), total=r.get('total'), row=r.get('row') or {}, lite=True, **U.lite_extra(r))
          for r in cands]   # 候選股也存成摘要列（含股價／類股），報告和 App 都用得到
    final = dict(v=1, date=d, stocks=[str(x) for x in stocks], done=[str(x) for x in stocks],
                 cand_ids=[str(r['stockId']) for r in cands], pool=pool + lc, diag={})
    with open(done_f, 'wb') as fh:
        fh.write(U.fm_ckpt_bytes(final))
    if os.path.exists(prog):
        os.remove(prog)
    log(f'✅ 全市場完成：{len(pool) + len(cands)} 檔，候選 {len(cands)} 檔')
    return cands, pool, K


def build_report(cands, pool, K, mk, d):
    dff = U.lite_factor_frame(pool + cands, K)
    reg = mk['reg']
    fp_cur, _ = U.factor_picks(dff, regime=reg, excl_weak=False, univ=U.FACTOR_UNIVS[0])
    fp_n1, _ = U.factor_picks(dff, regime=reg, excl_weak=False, univ=U.FACTOR_UNIVS[1])
    fp_sp, _ = U.factor_picks(dff, regime=reg, excl_weak=False, univ=U.FACTOR_UNIVS[2])
    ins, ins_txt = U.alloc_insurance(mk['tv'])
    vx = pd.to_numeric(dff['_vix'], errors='coerce').dropna() if '_vix' in dff.columns else pd.Series(dtype=float)
    vx = float(vx.median()) if len(vx) else None
    calm = U.alloc_calm(mk['tv'] or {}, vx)
    stt, plan10 = U.alloc_auto(fp_cur, fp_n1, ins, mk['rel60'], None, calm=calm)
    _, plan5 = U.alloc_auto(fp_cur, fp_n1, ins, mk['rel60'], None, calm=calm, fp_sp=fp_sp, core_mode=U.ALLOC_CORE_OPTS[1])
    tv = mk['tv'] or {}
    head = {'空頭': '🔴 空頭：50% 因子股＋50% 現金',
            '科技領漲': '💻 科技領漲：60% 因子股（排除⚠️高風險）＋40% QQQ',
            '科技轉弱': '🟡 科技轉弱：100% 因子股'}[stt]
    facts = [f"資料日：{mk['last']}（紐約）",
             f"SPY 距 200 日線 {tv.get('d200', float('nan')):+.1f}%、200 日線斜率 {tv.get('slope200', float('nan')):+.2f}%",
             (f"QQQ 近 60 日相對 SPY {mk['rel60']:+.1f}%" if U.isnum(mk['rel60']) else 'QQQ 資料抓取失敗（視為科技轉弱）'),
             (f'VIX {vx:.1f}' if U.isnum(vx) else 'VIX 無資料'),
             f"大盤狀態（F≥6 門檻用）：{reg}（{mk['reginfo']}）"]
    warns = []
    if U.isnum(vx) and vx >= 30:
        warns.append('⚠️ 恐慌＋空頭：VIX≥30、保險已啟動 → 維持減半' if ins else '🟢 恐慌加碼時機：VIX≥30、保險未啟動 → 照表持股、不要恐慌賣出')
    if calm:
        warns.append('⚠️ 平靜過熱：SPY 高於 200 日線≥5% 且 VIX<16，因子股優勢可能消失，預期報酬調低（照常持有）')
    show = ['股票', '名稱', '類股', '股價', '因子分數', '半年動能(勝大盤pp)', '⚠️高風險', '🎯回檔飆股']
    if fp_cur is not None and fp_cur.attrs.get('hot_n'):   # 2026-12-18 半年動能過熱排除
        facts.append(f"🔥 因子選股已排除 {fp_cur.attrs['hot_n']} 檔半年動能過熱（勝大盤 >{U.FACTOR_RS6_CAP}pp）的股票、由下一名遞補")
    t20 = (fp_cur[[c for c in show if c in fp_cur.columns]] if fp_cur is not None else pd.DataFrame())
    tsp = (fp_sp[[c for c in show if c in fp_sp.columns]].head(10) if fp_sp is not None else pd.DataFrame())
    cdf = pd.DataFrame([dict(股票=r['stockId'], 名稱=r.get('name'), 多方力道=r.get('total')) for r in cands[:30]])
    try:   # 2026-12-17 多方力道旁加「因子分數／因子排名」（全部分析股票裡的排名，算法同每月因子選股：半年動能＋低應計，各取百分位平均）
        _r6 = pd.to_numeric(dff['_rs6'], errors='coerce')
        _ac = pd.to_numeric(dff['_accr'], errors='coerce').clip(-100, 100) if '_accr' in dff.columns else pd.Series(np.nan, index=dff.index)
        _ok = _r6.notna()
        _sc = ((X2_WM * _r6[_ok].rank(pct=True) + (1 - X2_WM) * (-_ac[_ok]).rank(pct=True).fillna(0.5)) * 100).round(1)   # 2026-12-31 同 X2：動能 80／應計 20
        _ids = dff.loc[_ok, '股票'].astype(str)
        _smap = dict(zip(_ids, _sc))
        _rmap = dict(zip(_ids, _sc.rank(ascending=False, method='min').astype(int)))
        cdf.insert(3, '因子分數', cdf['股票'].astype(str).map(_smap))
        _hot = set(dff.loc[_ok & (_r6 > U.FACTOR_RS6_CAP), '股票'].astype(str))   # 2026-12-18 過熱不列入因子選股
        cdf.insert(4, '因子排名', cdf['股票'].astype(str).map(lambda x: (f"{_rmap[x]}/{len(_sc)}" + (' 🔥過熱' if x in _hot else '')) if x in _rmap else '—'))
    except Exception as ex:  # noqa
        log('⚠️ 因子分數欄位失敗：', str(ex)[:80])
    try:   # 2026-12-13 候選股加「型態確認」（15種進場型態）
        _sf = U.summary_frame(cands[:30], {}, K, None)
        if '型態確認' in _sf.columns:
            cdf['型態確認'] = cdf['股票'].astype(str).map(dict(zip(_sf['股票'].astype(str), _sf['型態確認'])))
        for _c in ('今日K棒', '均線排列', '⚠️K線警示', '🐇等待'):   # 2026-12-15 講義第2章
            if _c in _sf.columns:
                cdf[_c] = cdf['股票'].astype(str).map(dict(zip(_sf['股票'].astype(str), _sf[_c])))
        if '⚡短線' in _sf.columns:   # 2026-12-14
            cdf['⚡短線'] = cdf['股票'].astype(str).map(dict(zip(_sf['股票'].astype(str), _sf['⚡短線'])))
    except Exception as ex:  # noqa
        log('⚠️ 型態確認欄位失敗：', str(ex)[:80])
    return dict(stt=stt, head=head, facts=facts, warns=warns, ins_txt=ins_txt, plan10=plan10, plan5=plan5,
                t20=t20, tsp=tsp, cands=cdf, n_all=len(pool) + len(cands), n_cand=len(cands), d=d)


# ── 2026-12-28 X2 方案（美股）：每週檢查一次 ──
#   QQQ 近60日強於 SPY → 100% 指數部位（槓桿 L＝25%÷QQQ 近20日年化波動，限 1～2.5 倍；2026-12-30 前為 30%、1～3 倍，用 QQQ＋TQQQ 混合：TQQQ (L−1)/2、QQQ (3−L)/2）
#   否則 → 100% 因子選股前 5 檔（半年動能＋低應計 百分位平均；排除追高組合；每類股最多 2 檔；等權；每 4 週換一次；不停損）
#   空頭（SPY 跌破 200 日線且 200 日線比 20 日前低）→ 上面配置減半，另一半放 IEF
#   回測 2008-04～2026-11（每週模擬、TQQQ 以 3 倍 QQQ 合成）：年化約 31%，最大回撤約 −31%；逐年前推驗證 2010～2026 年化 27～34%
X2_MA50X = 15   # 2027-01-02 離 50 日線 >15% 不買、由下一名遞補（回測 2008-09～2026：X2 28.6→29.5%、回撤 −30.6→−29.6%、夏普 1.02→1.05；
#   門檻 10／15／20% 都較好；被排除的交易平均 −0.6%、勝率 47%，漲>30% 的 43 筆只排除 1 筆）
X2_N, X2_SEC, X2_TGT, X2_LMAX, X2_REFRESH = 3, 2, 0.25, 2.5, 4   # 2027-01-02 因子股 5→3 檔（6-1 動能回測：X2 24.5→28.6%、回撤 −30.9→−30.6%、19 年有 15 年較好）   # 2026-12-30 槓桿改「平衡」：波動目標 30%→25%、上限 3→2.5 倍
# 2026-12-30 統計檢驗後加兩項（重建回測 2017–2026：年化 31.7%→33.5%、最大回撤 −37.4%→−34.7%、後半段回撤 −37%→−27%）：
#   ① 因子 5 檔分 4 份，每份錯開一週換股（每週換其中一份 → 降低換股時點的運氣）
#   ② 因子部位波動目標 30%：因子部位近 20 個報告日年化波動 >30% 時，按 30%÷波動 降低持股（其餘現金），比例變動 <10% 不調整
X2_TR, X2_FVT, X2_FBAND = 4, 0.30, 0.10
X2_VSPIKE = 0.35
X2_WM = 0.8   # 2026-12-31 X2 因子分數＝動能百分位×0.8＋低應計百分位×0.2（Fama-MacBeth：低應計 2014 後轉弱、動能轉強；回測 23.9→24.9%、回撤不變）   # 2026-12-31 SPY 近 20 日年化波動超過這個值 → 也算空頭（減半放 IEF）
X2_PAPER = os.path.join(STATE, 'x2_paper.json')
X2B_PAPER = os.path.join(STATE, 'x2big_paper.json')   # 2026-12-28 大型股版（S&P＋NDX）
X2_COST = 0.001   # 每次換倉成交金額的成本（手續費＋滑價約略）


def x2_picks(dff, big=False):
    """同回測：半年動能百分位×0.8＋低應計百分位×0.2（2026-12-31 起）→ 排除追高組合 → 每類股最多 2 檔 → 前 5"""
    d = dff.copy()
    r6 = pd.to_numeric(d['_rs6'], errors='coerce')
    ac = pd.to_numeric(d['_accr'], errors='coerce').clip(-100, 100) if '_accr' in d.columns else pd.Series(np.nan, index=d.index)
    d = d[r6.notna()]
    d['_x2'] = (X2_WM * r6.loc[d.index].rank(pct=True) + (1 - X2_WM) * (-ac.loc[d.index]).rank(pct=True).fillna(0.5)) * 100
    if '_chase' in d.columns:
        d = d[~d['_chase'].fillna(False).astype(bool)]
    if '_ma50d' in d.columns:   # 2027-01-02 短線追太高（離 50 日線 >15%）不買
        d = d[~(pd.to_numeric(d['_ma50d'], errors='coerce') > X2_MA50X)]
    if big:   # 2026-12-28 大型股版：只從 S&P 500＋NASDAQ 100 選（分數仍是全市場百分位，同回測）
        d = d[d['股票'].astype(str).str.upper().isin(set(U.SP500_LIST) | set(U.NASDAQ100_LIST))]
    d = d.sort_values('_x2', ascending=False)
    sec = d['_sec'].fillna('').astype(str) if '_sec' in d.columns else pd.Series('', index=d.index)
    d = d[sec.groupby(sec).cumcount().lt(X2_SEC) | sec.eq('')]
    return d.head(X2_N)


def x2_signal(mk, dff):
    spy = pd.Series(mk.get('spy') or [], dtype=float)
    q = pd.Series(mk.get('qqq') or [], dtype=float)
    ma = spy.rolling(200).mean()
    bear_ma = bool(len(spy) > 221 and spy.iloc[-1] < ma.iloc[-1] and ma.iloc[-1] < ma.iloc[-21])
    # 2026-12-31 空頭濾網加「波動暴增」：SPY 近 20 日年化波動 >35% 也減半放 IEF（原想用 HMM，但每年重訓後狀態定義不穩、2027 模型抓不到 2020 崩盤；
    #   改用透明的波動門檻，效果相同且穩定）。回測 2008-09～2026：年化 23.7→23.9%、最大回撤 −32.2→−29.2%、2020 新冠回撤 −32→−25%，觸發約 4.6% 的日子；
    #   門檻 30～40%、看 10 或 20 日都差不多（穩健）
    sv = float(spy.pct_change().iloc[-20:].std() * np.sqrt(252)) if len(spy) > 21 else float('nan')
    bear_vol = bool(sv == sv and sv > X2_VSPIKE)
    bear = bear_ma or bear_vol
    lead = bool(U.isnum(mk.get('rel60')) and mk['rel60'] > 0)
    vol = float(q.pct_change().iloc[-20:].std() * np.sqrt(252)) if len(q) > 21 else float('nan')
    L = float(min(max(X2_TGT / vol, 1.0), X2_LMAX)) if vol == vol and vol > 0 else 1.0
    pk, pb = x2_picks(dff), x2_picks(dff, big=True)
    return dict(bear=bear, bear_ma=bear_ma, bear_vol=bear_vol, spy_vol=sv, lead=lead, vol=vol, L=L, picks=[str(x) for x in pk['股票']], picks_big=[str(x) for x in pb['股票']],
                names={**dict(zip(pk['股票'].astype(str), pk['名稱'].astype(str))), **dict(zip(pb['股票'].astype(str), pb['名稱'].astype(str)))},
                px={str(k): float(v) for k, v in zip(dff['股票'], pd.to_numeric(dff['股價'], errors='coerce')) if v == v and v > 0})


def x2_weights(sig, tr, fscale=1.0):
    """目標權重 dict；tr＝4 份因子名單（每份 1/4 資金、份內等權），fscale＝因子部位波動目標縮放"""
    w = {}
    if sig['lead']:
        w['QQQ'], w['TQQQ'] = (3 - sig['L']) / 2, (sig['L'] - 1) / 2
    else:
        tr = [t for t in tr if t]
        for t in tr:
            for s_ in t:
                w[s_] = w.get(s_, 0) + fscale / len(tr) / len(t)
    if sig['bear']:
        w = {k: v / 2 for k, v in w.items()}
        w['IEF'] = w.get('IEF', 0) + 0.5
    return {k: v for k, v in w.items() if v > 1e-6}


def x2_paper(d, sig, token, path=None, key='picks'):
    """模擬淨值（不下單）：每週第一個報告日決定目標配置 → 下一個報告日收盤成交；因子分 4 份、每週換其中一份"""
    import json
    path = path or X2_PAPER
    st = json.load(open(path, encoding='utf-8')) if os.path.exists(path) else \
        dict(start=d, cash=100.0, pos={}, pend=None, hist=[], fac=[], age=0, wk='', trades=0)
    if st['hist'] and st['hist'][-1][0] >= d:
        return st
    px = dict(sig['px'])

    def close(sym):
        if sym not in px:
            try:
                b = U.fetch_price(sym, token, 10)
                px[sym] = float(b[-1]['close']) if b and str(b[-1]['date'])[:10] == d else None
            except Exception:  # noqa
                px[sym] = None
        return px[sym]
    for sym, p in st['pos'].items():   # 1) 依今天收盤重算市值（抓不到就沿用）
        c = close(sym)
        if c and 0.4 < c / p['last'] < 1.6:   # 單日漲跌超過 60% 視為價格異常（來源不同／分割），沿用前一天
            p['val'] *= c / p['last']; p['last'] = c
        elif c:
            log(f'⚠️ X2 {sym} 價格異常 {p["last"]}→{c}，沿用前一天')
    nav = st['cash'] + sum(p['val'] for p in st['pos'].values())
    if st['hist'] and st.get('cur_state') and not st['cur_state'][1]:   # 因子部位的每日報酬（波動目標用）
        fx = sum(st['pos'][k]['val'] for k in st['pos'] if k not in ('QQQ', 'TQQQ', 'IEF'))
        fx0 = st.get('_fx0')
        if fx0 and fx0 > 0:
            st.setdefault('fr', []).append(fx / fx0 - 1); st['fr'] = st['fr'][-20:]
    if st.get('pend'):   # 2) 執行上次決定的目標配置
        tgt = st['pend']; turn = 0.0
        for sym in list(st['pos']):
            if sym not in tgt:
                turn += st['pos'][sym]['val']; st['pos'].pop(sym)
        for sym, w in tgt.items():
            c = close(sym)
            if not c:
                continue
            v = nav * w; old = st['pos'].get(sym, {}).get('val', 0.0)
            turn += abs(v - old); st['pos'][sym] = dict(val=v, last=c)
        st['cash'] = nav - sum(p['val'] for p in st['pos'].values()) - turn * X2_COST
        st['trades'] += 1; st['pend'] = None
        nav = st['cash'] + sum(p['val'] for p in st['pos'].values())
    st['_fx0'] = sum(p['val'] for k, p in st['pos'].items() if k not in ('QQQ', 'TQQQ', 'IEF'))
    y, wn, _ = dt.date.fromisoformat(d).isocalendar()
    wk = f'{y}-W{wn:02d}'
    if wk != st.get('wk'):   # 3) 每週第一個報告日：決定下一個報告日的目標配置
        if not st.get('tr'):   # 舊狀態升級：4 份先都用目前名單，之後每週換一份
            st['tr'] = [list(st.get('fac') or sig[key]) for _ in range(X2_TR)]
        j = st['age'] % X2_TR
        st['tr'][j] = list(sig[key])
        st['fac'] = st['tr'][j]
        st['age'] += 1; st['wk'] = wk
        fr = st.get('fr') or []
        if len(fr) >= 10:
            v = float(np.std(fr) * np.sqrt(252)); want = min(1.0, X2_FVT / v) if v > 0 else 1.0
        else:
            v, want = float('nan'), 1.0
        cur = st.get('fscale', 1.0)
        st['fscale'] = want if abs(want - cur) >= X2_FBAND else cur
        st['fvol'] = v
        st['pend'] = x2_weights(sig, st['tr'], st['fscale'])
        st['cur'] = dict(st['pend']); st['cur_d'] = d; st['cur_state'] = [sig['bear'], sig['lead'], round(sig['L'], 2)]
    prev = st['hist'][-1][1] if st['hist'] else 100.0
    st['hist'].append([d, round(nav, 4)])
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(st, f, ensure_ascii=False)
    st['_day'] = (nav / prev - 1) * 100
    return st


def x2_html(sig, st, title='全美股', key='picks', note=''):
    if not sig:
        return ''
    nm = {k: v for k, v in sig['names'].items() if v and v.strip() and v.strip() != k}
    lab = lambda bear, lead: ('🔴 空頭（一半放 IEF）＋' if bear else '') + ('💻 QQQ 領先 → 指數部位' if lead else '📈 漲勢擴散 → 因子選股（4 份×5 檔）')
    fmt = lambda w: '、'.join(f"{k}{('（' + nm[k][:14] + '）') if k in nm else ''} {v * 100:.0f}%" for k, v in sorted(w.items(), key=lambda x: -x[1]))
    st = st or {}
    cur, cs = st.get('cur'), st.get('cur_state')
    h = f"<h3>🅧 X2 方案・{title}（每週檢查）：{lab(*cs[:2]) if cs else lab(sig['bear'], sig['lead'])}</h3><p>{note}"
    sv_ = sig.get('spy_vol')
    h += (f"空頭濾網：200 日線 {'🔴 跌破且下彎' if sig.get('bear_ma') else '✅'}｜SPY 近20日年化波動 "
          + (f"{sv_ * 100:.0f}% {'🔴' if sig.get('bear_vol') else '✅'}" if sv_ == sv_ and sv_ is not None else '—') + f"（>{X2_VSPIKE * 100:.0f}% 算暴增；任一亮紅燈 → 持股減半、一半放 IEF）<br>")
    if cur:
        h += f"本週配置（{st.get('cur_d')} 決定，" + ('下一個報告日收盤調整' if st.get('pend') else '已調整完成') + f"）：{fmt(cur)}<br>"
    today = lab(sig['bear'], sig['lead'])
    h += f"今日訊號：{today}｜槓桿 {sig['L']:.2f} 倍（QQQ 近20日年化波動 {sig['vol'] * 100:.0f}%）"
    if cs and (cs[0] != sig['bear'] or cs[1] != sig['lead']):
        h += '　⚠️ 與本週配置不同，下週第一個報告日才調整'
    lab_ = lambda L: '、'.join(f'{s}' + (f'（{nm[s][:14]}）' if s in nm else '') for s in L)
    trs = st.get('tr') or [st.get('fac') or sig[key]]
    h += '<br>因子 4 份（每週換一份，各佔因子部位 1/4）：' + '｜'.join(f"第{i + 1}份 {lab_(t)}" for i, t in enumerate(trs))
    fv = st.get('fvol')
    h += f"<br>因子部位波動目標 30%：近 20 日年化波動 {('%.0f%%' % (fv * 100)) if fv == fv and fv is not None else '資料不足'} → 因子持股比例 {st.get('fscale', 1.0) * 100:.0f}%（其餘現金）"
    if st.get('hist'):
        nav = st['hist'][-1][1]
        h += f"<br>📒 模擬淨值（{st['start']} 起＝100，不下單、扣約 0.1% 換倉成本）：<b>{nav:.2f}</b>（今天 {st.get('_day', 0):+.2f}%，累計 {nav - 100:+.1f}%）"
        h += monitor_html(st.get('hist'), 'US_X2', 'X2 ')
    return h + ("<br><span style='color:#888'>規則：QQQ 近60日強於 SPY → 100% QQQ＋TQQQ（槓桿＝25%÷波動，1～2.5 倍，TQQQ 佔 (槓桿−1)/2）；"
                "否則 100% 因子前3（分數＝半年動能 80%＋低應計 20%、每類股≤2、分 4 份每週換一份、因子部位波動目標 30%、不停損）；SPY 跌破 200 日線且 200 日線下彎、或近 20 日年化波動 >35% → 一半放 IEF。"
                "回測 2008-09～2026（含息、空頭放 IEF、扣成本、週一決定週二成交）年化約 24.9%、最大回撤約 −29.5%；蒙地卡羅保守中位數約 17%，用模擬淨值驗證中</span></p>")


# ── 2026-12-31 實盤監控（統計學變點偵測）：把模擬淨值跟回測分布比對，及早發現策略失效
#   ① 各天期報酬百分位：近 20／60／120／250 個交易日報酬，低於回測（已保守每年扣幾點）的第 5 百分位 → 🟡、第 1 百分位 → 🔴
#   ② CUSUM：每天累加「(回測日均報酬 − 今天報酬) ÷ 回測日標準差 − 0.1」，低於 0 歸零；累計 >21 → 🟡、>28 → 🔴（模擬校準：策略正常時一年誤報約 5%／1%；持續落後的早期警訊，但日報酬雜訊大、偵測力有限）
#   出現 🔴 不代表一定失效（回測本身有 1% 機率），但連續數週 🔴 就該停下來檢查
MON_TAB = {
    'TW_B3': dict(mu=0.00108, sd=0.0151, h={20: (-11.5, -8.4, 1.4), 60: (-16.0, -11.2, 4.8), 120: (-12.3, -9.0, 10.6), 250: (-11.0, -2.4, 26.3)}),
    'US_X2': dict(mu=0.00099, sd=0.0181, h={20: (-16.3, -9.7, 2.2), 60: (-20.3, -13.6, 5.1), 120: (-23.5, -14.8, 11.0), 250: (-28.5, -16.2, 23.1)}),   # 2027-01-02 因子3檔、6-1動能、離50線>15%不買
    'US_MIX': dict(mu=0.00089, sd=0.0166, h={20: (-14.9, -9.2, 2.0), 60: (-17.9, -13.6, 4.8), 120: (-22.3, -14.8, 9.8), 250: (-25.8, -14.5, 20.7)}),   # 2027-01-02 X2(3檔、離50線>15%不買) 80%＋QQQ 20%
    'US_Y': dict(mu=0.00074, sd=0.0116, h={20: (-12.9, -7.0, 1.5), 60: (-16.7, -9.9, 4.2), 120: (-22.2, -10.7, 7.8), 250: (-25.6, -17.3, 16.0)}),
}


def monitor_html(hist, key, label):
    """hist＝[[日期, 淨值], …]；回傳一行監控結果 HTML（資料不足 20 天只顯示 CUSUM）"""
    T = MON_TAB.get(key)
    if not T or not hist or len(hist) < 2:
        return ''
    nav = [float(x[1]) for x in hist]
    parts, worst = [], 0
    for h, (p1, p5, p50) in T['h'].items():
        if len(nav) <= h:
            continue
        r = (nav[-1] / nav[-1 - h] - 1) * 100
        lv = 2 if r < p1 else (1 if r < p5 else 0)
        worst = max(worst, lv)
        parts.append(f"{h}日 {r:+.1f}%（回測中位 {p50:+.1f}%、5% 底線 {p5:+.1f}%）{'🔴' if lv == 2 else '🟡' if lv == 1 else '✅'}")
    s = 0.0
    for a, b in zip(nav[:-1], nav[1:]):
        s = max(0.0, s + (T['mu'] - (b / a - 1)) / T['sd'] - 0.1)
    lv = 2 if s > 28 else (1 if s > 21 else 0)
    worst = max(worst, lv)
    parts.append(f"CUSUM {s:.1f}{'🔴' if lv == 2 else '🟡' if lv == 1 else '✅'}（>21 黃、>28 紅）")
    icon = '🔴 明顯落後回測，請檢查' if worst == 2 else ('🟡 落後回測，持續觀察' if worst == 1 else '✅ 正常')
    return (f"<br>📡 <b>{label}實盤監控：{icon}</b>｜" + '｜'.join(parts)
            + ("<br><span style='color:#888'>（未滿 20 個交易日，只看 CUSUM）</span>" if len(nav) <= 20 else ''))


# ── 2027-01-01 美股資金配置：X2 60%＋Y方案 40%（兩者相關約 0.67）。回測 2013～2026（每月再平衡）：年化 22.3%、最大回撤 −27.3%、夏普 1.02
#   （X2 單獨 24.4%／−29.5%／0.92）。合計模擬淨值＝兩個模擬淨值的每日報酬按 60/40 加權（等同每天再平衡，跟每月再平衡差異很小）
MIX_ETF = 'QQQ'   # 2027-01-02 晚：X2 加「離50日線>15%不買」後 SMH 已無加分（夏普同 1.05、年化 −1pp），改搭 QQQ：回撤 −29.6→−26.8%、年化 29.5→27.2%
US_MIX = {'X2': 0.8, MIX_ETF: 0.2}   # Y方案修正存活者偏誤後年化只剩約 10～11%，改為只觀察
SMH_HIST = os.path.join(STATE, 'qqq_hist.json')
PICK_TRACK = os.path.join(STATE, 'pick_track.json')   # 2027-01-02 每日名單事後追蹤
TRACK_H = (5, 10, 20)


def track_update(d, lists, px, spy, once=()):
    """每天把各方案選出的名單記下收盤價，之後第 5／10／20 個交易日記錄報酬與 SPY 同期報酬。
    once＝只在名單變動時才記錄的方案（Y方案一年換一次）"""
    import json
    st = json.load(open(PICK_TRACK, encoding='utf-8')) if os.path.exists(PICK_TRACK) else dict(last='', e=[], lastset={})
    if st['last'] >= d:
        return st
    for e in st['e']:
        if len(e['o']) == len(TRACK_H):
            continue
        e['a'] += 1
        for h in TRACK_H:
            if str(h) not in e['o'] and e['a'] >= h:
                c = px.get(e['s'])
                if c and e['p']:
                    e['o'][str(h)] = [round((c / e['p'] - 1) * 100, 2), round((spy / e['b'] - 1) * 100, 2) if spy and e.get('b') else None]
                elif e['a'] >= h + 5:
                    e['o'][str(h)] = [None, None]
    for k, ids in lists.items():
        ids = [str(x) for x in ids or []]
        if k in once:
            if not ids or sorted(ids) == sorted(st['lastset'].get(k, [])):
                continue
            st['lastset'][k] = ids
        for sid in ids:
            if px.get(sid):
                st['e'].append(dict(d=d, k=k, s=sid, p=px[sid], b=spy, a=0, o={}))
    st['e'] = st['e'][-8000:]
    st['last'] = d
    with open(PICK_TRACK, 'w', encoding='utf-8') as f:
        json.dump(st, f, ensure_ascii=False, separators=(',', ':'))
    return st


def track_html(st, bench='SPY'):
    if not st or not st.get('e'):
        return ''
    rows = []
    for k in dict.fromkeys(e['k'] for e in st['e']):
        es = [e for e in st['e'] if e['k'] == k]
        cells = []
        for h in TRACK_H:
            v = [e['o'][str(h)] for e in es if str(h) in e['o'] and e['o'][str(h)][0] is not None]
            if v:
                r = [x[0] for x in v]; ex = [x[0] - x[1] for x in v if x[1] is not None]
                cells.append(f"{sum(r) / len(r):+.1f}%／勝率 {sum(1 for x in r if x > 0) / len(r):.0%}"
                             + (f"／超額 {sum(ex) / len(ex):+.1f}%" if ex else '') + f"（{len(v)}筆）")
            else:
                cells.append('—')
        n_open = sum(1 for e in es if len(e['o']) < len(TRACK_H))
        rows.append(f"<tr><td>{k}</td><td>{len(set(e['d'] for e in es))} 天／{len(es)} 檔次（追蹤中 {n_open}）</td>" + ''.join(f'<td>{c}</td>' for c in cells) + '</tr>')
    return ("<h3>📈 每日名單事後追蹤</h3><p style='color:#888'>每天選出的名單（Y方案只在換股時記一次），之後第 5／10／20 個交易日的平均報酬、勝率、相對" + bench +
            "的超額（不是模擬淨值：同一檔連續被選會重複計算）。用來檢查選股本身有沒有失效。</p>"
            "<table border=1 cellspacing=0 cellpadding=3><tr><th>方案</th><th>樣本</th><th>5日</th><th>10日</th><th>20日</th></tr>" + ''.join(rows) + '</table>')


def mix_html(st_x, smh_new):
    """2027-01-02 美股資金配置：X2 80%＋QQQ 20%。合計模擬淨值＝X2 模擬淨值與 QQQ 每日報酬按 80/20 加權（QQQ 收盤價存 state/qqq_hist.json）"""
    import json
    hs = json.load(open(SMH_HIST, encoding='utf-8')) if os.path.exists(SMH_HIST) else {}
    hs.update({k: v for k, v in (smh_new or {}).items() if v})
    hs = {k: hs[k] for k in sorted(hs)[-800:]}
    with open(SMH_HIST, 'w', encoding='utf-8') as f:
        json.dump(hs, f, separators=(',', ':'))
    hx = {d: v for d, v in (st_x or {}).get('hist') or []}
    ds = sorted(set(hx) & set(hs))
    h = ("<h3>🧮 美股資金配置：X2 80%＋QQQ 20%</h3><p>"
         "實際資金 80% 照 X2、20% 買 QQQ 長抱（不加槓桿）；<b>每月第一個報告日檢查一次，X2 佔比跑出 70%～90% 就調回 80／20</b>。"
         "回測 2008-09～2026（每月再平衡、X2 因子3檔、6-1 個月動能、離50日線>15% 不買）：年化約 27.2%、最大回撤約 −26.8%、夏普 1.05（X2 單獨 29.5%／−29.6%／1.05；QQQ 16.8%／−43.8%）。"
         "<span style='color:#888'>2027-01-02 由 SMH 改 QQQ：X2 不追高後 SMH 已無加分，QQQ 回撤較小。"
         "Y方案修正存活者偏誤後年化只剩約 10～11%（低於 SPY），改為只觀察、不投入資金。</span>")
    if len(ds) >= 2:
        nav, hist = 100.0, [[ds[0], 100.0]]
        for a_, b_ in zip(ds[:-1], ds[1:]):
            nav *= 1 + US_MIX['X2'] * (hx[b_] / hx[a_] - 1) + US_MIX[MIX_ETF] * (hs[b_] / hs[a_] - 1)
            hist.append([b_, round(nav, 4)])
        day = (hist[-1][1] / hist[-2][1] - 1) * 100
        h += f"<br>合計模擬淨值（{ds[0]} 起＝100）：<b>{nav:.2f}</b>（今天 {day:+.2f}%，累計 {nav - 100:+.1f}%）"
        h += monitor_html(hist, 'US_MIX', '美股合計')
    else:
        h += "<br><span style='color:#888'>合計模擬淨值：累積兩天以上資料後開始計算</span>"
    return h + '</p>'


# ── 2026-12-30 Y方案（美股品質股 30 檔）：S&P500＋NASDAQ100 裡「毛利／總資產（GPA）百分位＋低應計百分位」綜合分數前 30 檔，
#   2027-01-02：改用「當時市值前 300～500 大＋獲利為正」修正存活者偏誤後，年化只剩約 9.7～11.2%（低於 SPY 14.3%）→ 只觀察、不投入資金
#   等權、每年第一個報告日換一次（下一個報告日收盤成交）、不停損。回測 2013～2026：年化約 18.3%、最大回撤約 −31.8%（SPY 14.3%／−33.7%，QQQ 18.9%／−35.1%），
#   名單用目前成分股（有存活者偏誤，實際可能低 1～2 點）。跟 X2 相關係數約 0.7，定位是「低維護的長期核心持股」
Y_N, Y_PAPER, Y_COST = 30, os.path.join(STATE, 'y_paper.json'), 0.001


def y_picks(pool):
    big = set(U.SP500_LIST) | set(U.NASDAQ100_LIST)
    rows = []
    for p_ in pool:
        rw = p_.get('row') or {}
        sid = str(p_.get('stockId'))
        g, a = rw.get('gpa'), rw.get('accr')
        if sid.upper() in big and U.isnum(g) and U.isnum(a):
            rows.append(dict(sid=sid, name=p_.get('name') or '', gpa=float(g), accr=float(a)))
    d = pd.DataFrame(rows).drop_duplicates('sid')
    if d.empty:
        return [], {}, 0
    d['sc'] = d.gpa.rank(pct=True) + (1 - d.accr.rank(pct=True))
    d = d.sort_values('sc', ascending=False).head(Y_N)
    return list(d.sid), dict(zip(d.sid, d.name)), len(rows)


def y_paper(d, picks, px, token):
    """模擬淨值：每年第一個報告日決定名單 → 下一個報告日收盤成交；2027 年第一個報告日開始"""
    import json
    st = json.load(open(Y_PAPER, encoding='utf-8')) if os.path.exists(Y_PAPER) else None
    if st is None:
        if d < '2027-01-01':
            return None
        st = dict(start=d, cash=100.0, pos={}, pend=None, hist=[], year=0, picks=[])
    if st['hist'] and st['hist'][-1][0] >= d:
        return st
    px = dict(px)

    def close(sym):
        if sym not in px:
            try:
                b = U.fetch_price(sym, token, 10)
                px[sym] = float(b[-1]['close']) if b and str(b[-1]['date'])[:10] == d else None
            except Exception:  # noqa
                px[sym] = None
        return px[sym]
    for sym, q in st['pos'].items():
        c = close(sym)
        if c and 0.4 < c / q['last'] < 1.6:
            q['val'] *= c / q['last']; q['last'] = c
    nav = st['cash'] + sum(q['val'] for q in st['pos'].values())
    if st.get('pend'):
        tgt = st['pend']; turn = 0.0
        for sym in list(st['pos']):
            if sym not in tgt:
                turn += st['pos'][sym]['val']; st['pos'].pop(sym)
        ok = [x for x in tgt if close(x)]
        for sym in ok:
            v = nav / len(ok); old = st['pos'].get(sym, {}).get('val', 0.0)
            turn += abs(v - old); st['pos'][sym] = dict(val=v, last=close(sym), entry=close(sym))
        st['cash'] = nav - sum(q['val'] for q in st['pos'].values()) - turn * Y_COST
        st['pend'] = None; nav = st['cash'] + sum(q['val'] for q in st['pos'].values())
    y = int(d[:4])
    if st.get('year') != y and picks:   # 每年第一個報告日：決定今年名單
        st['year'] = y; st['picks'] = list(picks); st['pend'] = list(picks); st['pick_d'] = d
    prev = st['hist'][-1][1] if st['hist'] else 100.0
    st['hist'].append([d, round(nav, 4)])
    with open(Y_PAPER, 'w', encoding='utf-8') as f:
        json.dump(st, f, ensure_ascii=False)
    st['_day'] = (nav / prev - 1) * 100
    return st


def y_html(picks, names, n_u, st):
    lab = lambda L: '、'.join(f"{s}" + (f"（{names[s][:12]}）" if names.get(s) and names[s].strip() != s else '') for s in L)
    h = "<h3>🅨 Y方案・美股品質股 30 檔（每年換一次）</h3><p>"
    if st and st.get('picks'):
        h += f"{st['year']} 年名單（{st.get('pick_d')} 決定，{'下一個報告日收盤買進' if st.get('pend') else '持有中'}）：{lab(st['picks'])}<br>"
        nav = st['hist'][-1][1]
        h += f"📒 模擬淨值（{st['start']} 起＝100，等權、扣約 0.1% 換倉成本）：<b>{nav:.2f}</b>（今天 {st.get('_day', 0):+.2f}%，累計 {nav - 100:+.1f}%）<br>"
        h += monitor_html(st.get('hist'), 'US_Y', 'Y方案') + '<br>'
        if picks and set(picks) != set(st['picks']):
            h += f"<span style='color:#888'>今天若重選會換掉 {len(set(st['picks']) - set(picks))} 檔（只供參考，明年第一個報告日才換）</span><br>"
    else:
        h += f"2027 年第一個報告日開始；今天的參考名單（{n_u} 檔大型股中排名）：{lab(picks)}<br>"
    return h + ("<span style='color:#888'>規則：S&amp;P500＋NASDAQ100 成分股，依「毛利／總資產（GPA）」百分位＋「低應計比率」百分位的綜合分數取前 30 檔，等權、每年第一個報告日換一次、不停損。"
                "用目前成分股回測 2013～2026 年化約 18.3%，但有存活者偏誤；<b>2027-01-02 改用當時市值前 300～500 大＋獲利為正重測，年化只剩約 9.7～11.2%、最大回撤 −32%～−39%，低於 SPY（14.3%）</b>。"
                "→ 改為<b>只觀察、不投入資金</b>，模擬淨值照常追蹤，用來驗證品質因子是否回來</span></p>")


# ── 2026-12-28 W 底觀察清單（因子前 5%）：回測 2008～2026 每筆勝率約 70%、比 SPY 多約 1～3%（B版 2 項皆符合：勝率 77～88%）──
WB_TOP, WB_LOG = 0.95, os.path.join(STATE, 'wb_signals.csv')


def wb_detect(cl, vol):
    """同回測：前 60 天內兩個低點（差 ≤5%、間隔 ≥10 天、第二底在後 40 天內），中間反彈 ≥8%，前高到底部跌 ≥15%，今天收盤剛突破頸線"""
    import math
    if len(cl) < 62:
        return None
    lp = [math.log(x) for x in cl]
    if any(abs(lp[i] - lp[i - 1]) > 0.37 for i in range(len(lp) - 61, len(lp))):   # 單日 ±45% → 可能是分割未還原，跳過
        return None
    i = len(lp) - 1; seg = lp[i - 60:i]; H = max(seg)
    l2p = 20 + min(range(40), key=lambda k: seg[20 + k]); L2 = seg[l2p]
    if l2p < 10 + 9:
        return None
    l1p = min(range(l2p - 9), key=lambda k: seg[k]); L1 = seg[l1p]
    if not (l2p - l1p >= 10 and abs(L2 - L1) <= math.log(1.05)):
        return None
    M = max(seg[l1p:l2p]); lo = min(L1, L2)
    if not (M - max(L1, L2) >= math.log(1.08) and lp[i] > M and lp[i - 1] <= M and H - lo >= math.log(1 / 0.85)):
        return None
    v20 = sum(vol[-20:]) / 20 if len(vol) >= 20 and sum(vol[-20:]) > 0 else None
    vr = vol[-1] / v20 if v20 else float('nan')
    v20b = [sum(vol[max(0, k - 19):k + 1]) / len(vol[max(0, k - 19):k + 1]) for k in [len(vol) - 61 + l2p]]
    vr2 = vol[len(vol) - 61 + l2p] / v20b[0] if v20b[0] else float('nan')
    e = math.exp
    neck, low = e(M), e(lo)
    plus = {'第二底較低': L2 < L1, '兩底間隔<20天': l2p - l1p < 20, '距前高≥10%': H - lp[i] >= math.log(1.10),
            '突破量比≥1.5': vr >= 1.5, '第二底爆量': vr2 >= 1.3, '突破前5日漲≥12%': lp[i] - lp[i - 5] >= math.log(1.12)}
    return dict(close=cl[-1], neck=neck, low=low, tgt=neck + (neck - low), tgt5=neck + (neck - low) / 2, high=e(H),
                plus=[k for k, v in plus.items() if v], B=plus['第二底較低'] and plus['兩底間隔<20天'])


def wb_scan(dff, token, d):
    d0 = dff.copy()
    r6 = pd.to_numeric(d0['_rs6'], errors='coerce'); ac = pd.to_numeric(d0.get('_accr'), errors='coerce').clip(-100, 100)
    d0 = d0[r6.notna()]
    d0['_x2'] = (r6.loc[d0.index].rank(pct=True) + (-ac.loc[d0.index]).rank(pct=True).fillna(0.5)) / 2
    d0['_fp'] = d0['_x2'].rank(pct=True)
    c = d0[(d0['_fp'] >= WB_TOP) & ~d0.get('_chase', pd.Series(False, index=d0.index)).fillna(False).astype(bool)]
    out = []
    for _, r in c.iterrows():
        try:
            b = U.fetch_price(str(r['股票']), token, 100)
        except Exception:  # noqa
            continue
        if not b or str(b[-1]['date'])[:10] != d:
            continue
        w = wb_detect([x['close'] for x in b], [x.get('volume', 0) for x in b])
        if w:
            out.append(dict(date=d, stock=str(r['股票']), name=str(r.get('名稱', ''))[:20], fp=round(float(r['_fp']) * 100, 1), **w))
    if out:
        import csv
        new = not os.path.exists(WB_LOG)
        with open(WB_LOG, 'a', newline='', encoding='utf-8') as f:
            wr = csv.writer(f)
            if new:
                wr.writerow(['date', 'stock', 'name', '因子百分位', 'close', 'neck', 'low', '等幅目標', '半幅目標', '前高', '加分項', 'B版'])
            for o in out:
                wr.writerow([o['date'], o['stock'], o['name'], o['fp'], round(o['close'], 2), round(o['neck'], 2), round(o['low'], 2),
                             round(o['tgt'], 2), round(o['tgt5'], 2), round(o['high'], 2), '、'.join(o['plus']), int(o['B'])])
    return out, len(c)


WB_TRADES = os.path.join(STATE, 'wb_trades.json')
WB_CAP = 60


def wb_track(d, token, new):
    """W 底持倉追蹤：新訊號加入；滿 60 個交易日收盤出場（2027-01-01 起不再用等幅目標停利：
    回測 2008～2026 含下市股，目標停利每筆平均 +3.4%、一律抱 60 天 +5.5%——目標停利會砍掉贏家）"""
    import json
    tr = json.load(open(WB_TRADES, encoding='utf-8')) if os.path.exists(WB_TRADES) else []
    seen = {(t['date'], t['stock']) for t in tr}
    for o in new or []:
        if (o['date'], o['stock']) not in seen:
            tr.append(dict(date=o['date'], stock=o['stock'], name=o['name'], entry=round(o['close'], 4), tgt=round(o['tgt'], 4),
                           tgt5=round(o['tgt5'], 4), B=bool(o['B']), days=0, last=round(o['close'], 4), status='持有', last_d=d))
    exits = []
    for t in tr:
        if t['status'] != '持有' or t['date'] == d or t.get('last_d') == d:
            continue
        try:
            b = U.fetch_price(t['stock'], token, 5)
            c = float(b[-1]['close']) if b and str(b[-1]['date'])[:10] == d else None
        except Exception:  # noqa
            c = None
        if not c:
            continue
        if not (0.4 < c / t['last'] < 1.6):   # 價格異常（分割等）→ 標記請人工確認
            t['note'] = f'{d} 價格異常 {t["last"]}→{c}，請人工確認'; continue
        t['days'] += 1; t['last'] = c; t['last_d'] = d
        if t['days'] >= WB_CAP:
            t.update(status='到期', exit_d=d, ret=round((c / t['entry'] - 1) * 100, 2)); exits.append(t)
    with open(WB_TRADES, 'w', encoding='utf-8') as f:
        json.dump(tr, f, ensure_ascii=False, indent=0)
    return tr, exits


def wb_track_html(tr, exits, d):
    if tr is None:
        return ''
    h = ''
    if exits:
        h += "<p><b>🔔 W 底出場訊號（今天收盤賣出）：</b><br>" + '<br>'.join(
            f"{'🔔 停利' if t['status'] == '停利' else '⏰ 到期'}　{t['stock']}（{t['name'][:14]}）{t['date']} 買 {t['entry']:.2f} → 今收 {t['last']:.2f}，"
            f"報酬 {t['ret']:+.1f}%，持有 {t['days']} 天" for t in exits) + "</p>"
    op = [t for t in tr if t['status'] == '持有']
    if op:
        h += ("<p><b>W 底持倉追蹤（模擬，不下單）</b></p><table><tr><th>股票</th><th>進場日</th><th>進場價</th><th>今收</th><th>報酬</th><th>半幅目標（參考）</th>"
              "<th>等幅目標（參考）</th><th>距目標</th><th>已持有／60天</th></tr>" + ''.join(
                  f"<tr><td>{'⭐B ' if t['B'] else ''}{t['stock']}</td><td>{t['date']}</td><td>{t['entry']:.2f}</td><td>{t['last']:.2f}</td>"
                  f"<td>{(t['last'] / t['entry'] - 1) * 100:+.1f}%</td><td>{t['tgt5']:.2f}{' ✅' if t['last'] >= t['tgt5'] else ''}</td><td><b>{t['tgt']:.2f}</b></td>"
                  f"<td>{(t['tgt'] / t['last'] - 1) * 100:+.1f}%</td><td>{t['days']}{' ⚠️' + t['note'] if t.get('note') else ''}</td></tr>" for t in op) + "</table>")
    done = [t for t in tr if t['status'] in ('停利', '到期')]
    if done:
        rs = [t['ret'] for t in done]
        h += (f"<p style='color:#888'>已結束 {len(done)} 筆：平均 {sum(rs) / len(rs):+.1f}%，勝率 {sum(r > 0 for r in rs) / len(rs) * 100:.0f}%"
              f"（停利 {sum(t['status'] == '停利' for t in done)}、到期 {sum(t['status'] == '到期' for t in done)}）</p>")
    return h


def wb_html(res):
    if res is None:
        return ''
    out, n = res
    h = (f"<h3>🅦 W 底突破觀察（因子前 5%、排除追高，今天掃描 {n} 檔）</h3>")
    if not out:
        return h + "<p style='color:#888'>今天沒有訊號（回測平均一年約 10～16 次）</p>"
    rows = ''.join(f"<tr><td>{'⭐B ' if o['B'] else ''}{o['stock']}</td><td>{o['name']}</td><td>{o['fp']:.1f}</td><td>{o['close']:.2f}</td>"
                   f"<td>{o['neck']:.2f}</td><td>{o['tgt5']:.2f}</td><td><b>{o['tgt']:.2f}</b></td><td>{o['low']:.2f}</td><td>{'、'.join(o['plus']).replace('<', '&lt;') or '－'}</td></tr>" for o in out)
    return (h + "<table><tr><th>股票</th><th>名稱</th><th>因子百分位</th><th>收盤</th><th>頸線</th><th>半幅目標</th><th>等幅目標</th><th>兩底低點</th><th>加分項</th></tr>"
            + rows + "</table><p style='color:#888'>規則（2027-01-01 起）：今天收盤買進，<b>一律持有 60 個交易日</b>再賣；不設停損、也不用等幅目標停利（目標價只供參考）。"
              "2027-01-01 重新回測 2008～2026（含下市股）：抱 60 天每筆平均 +5.5%、勝率約 58%；等幅目標停利只有 +3.4%；加停損或跌破月線／季線出場都更差。"
              "⭐B＝第二底較低且兩底間隔 &lt;20 天（每筆 +3.8%，跟全部差不多）。<b>只是觀察清單，不建議投入資金</b>：訊號少、資金平均一半閒置，當成方案年化約 8～14%，低於 X2。</p>")


def html_report(R):
    css = ('<style>body{font-family:-apple-system,"Noto Sans TC",sans-serif;font-size:14px}'
           'table{border-collapse:collapse;margin:6px 0 14px}td,th{border:1px solid #ccc;padding:3px 8px;font-size:13px}'
           'th{background:#f3f3f3}h3{margin:16px 0 4px}</style>')
    tb = lambda df: df.to_html(index=False, border=0, na_rep='', float_format=lambda x: f'{x:,.2f}') if df is not None and len(df) else '<p>（無）</p>'
    return (css + R.get('mixh', '') + R.get('x2h', '') + R.get('yh', '') + R.get('wbh', '') + R.get('trackh', '') + f"<h2>🧭 {R['head']}</h2><p>" + '<br>'.join(R['facts']) + '</p>'
            + ''.join(f'<p><b>{w}</b></p>' for w in R['warns'])
            + f"<p>{R['ins_txt'].replace('**', '')}</p>"
            + '<h3>本月配置（核心：全市場前10，預設）</h3>' + tb(R['plan10'])
            + '<h3>本月配置（核心：S&amp;P＋NDX 前5，資金少／省手續費）</h3>' + tb(R['plan5'])
            + '<h3>📅 因子選股 全市場前20</h3>' + tb(R['t20'])
            + '<h3>S&amp;P＋NDX 因子前10</h3>' + tb(R['tsp'])
            + f"<h3>本月建議候選股（多方力道前30，共 {R['n_cand']} 檔）</h3>" + tb(R['cands'])
            + f"<p style='color:#888'>全市場分析 {R['n_all']:,} 檔。完整結果：把附件「完整進度檔」.json.gz 上傳到 App「📁 從進度檔接續／合併」→ 按開始"
              "（只會重跑候選股，幾分鐘）。規則與回測見 App。</p>")


def send_mail(R, files):
    user, pw = os.environ.get('GMAIL_USER', ''), os.environ.get('GMAIL_APP_PASSWORD', '')
    to = [x.strip() for x in os.environ.get('MAIL_TO', user).split(',') if x.strip()]
    if not (user and pw and to):
        log('❌ 沒設定 GMAIL_USER／GMAIL_APP_PASSWORD／MAIL_TO，不寄信')
        return False
    m = EmailMessage()
    m['Subject'] = f"美股全市場 {R['d']}｜{R['head'].split('：')[0]}"
    m['From'], m['To'] = user, ', '.join(to)
    m.set_content('請用支援 HTML 的信箱閱讀')
    if R.get('partial'):
        m.add_alternative(f"<h3>{R['head']}</h3><p>附件是目前的進度檔。下一次排程會自動接續；如果想先看結果，"
                          "上傳到 App「🌐 全市場分批自動跑 → 📁 從進度檔接續／合併」→ 開始，App 會從斷點接著跑完。</p>", subtype='html')
    else:
        m.add_alternative(html_report(R), subtype='html')
    for name, data, mt in files:
        m.add_attachment(data, maintype=mt[0], subtype=mt[1], filename=name)
    with smtplib.SMTP_SSL('smtp.gmail.com', 465, timeout=60) as s:
        s.login(user, pw)
        s.send_message(m)
    log('📧 已寄出 →', ', '.join(to))
    return True


def mail_partial(d, prog, reason):
    """沒跑完（超時／出錯）也把目前的進度檔寄出：上傳到 App 可以手動接著跑"""
    if not os.path.exists(prog):
        return
    with open(prog, 'rb') as fh:
        b = fh.read()
    try:
        n = len(U.fm_ckpt_load(b).get('done') or [])
    except Exception:  # noqa
        n = 0
    R = dict(d=d, head=f'⏸️ 未完成（{reason}，已分析 {n} 檔）', partial=True)
    try:
        send_mail(R, [(f'全市場進度_全美股_{d.replace("-", "")}_{n}檔_未完成.json.gz', b, ('application', 'gzip'))])
    except Exception as ex:  # noqa
        log('寄送未完成進度失敗', ex)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('--force', action='store_true', help='不檢查交易日／資料是否更新')
    ap.add_argument('--no-mail', action='store_true')
    ap.add_argument('--max-minutes', type=float, default=float(os.environ.get('MAX_MINUTES', 320)))
    ap.add_argument('--chunk', type=int, default=U.FULL_CHUNK)
    ap.add_argument('--rate', type=int, default=int(os.environ.get('FMP_RATE', 280)))
    a = ap.parse_args(argv)
    token = os.environ.get('FMP_API_KEY', '').strip()
    if not token:
        log('❌ 沒有 FMP_API_KEY')
        return 1
    os.makedirs(STATE, exist_ok=True)
    cleanup()
    U.set_rate_limit(a.rate)
    now = dt.datetime.now(NY)
    # 2026-12-15 GitHub 排程常延遲十幾小時：改成「分析 FMP 最新的交易日，還沒寄過就跑」，延遲也不會漏掉前一天
    today = now.date()
    if not a.force and today.weekday() < 5 and dt.time(9, 0) <= now.time() < dt.time(17, 30):
        log(f'美東 {now:%H:%M} 盤中／收盤資料更新中，17:30（美東）後或下一次排程再跑，避免抓到盤中資料')
        return 0
    mk = market_inputs(token)
    if not mk.get('last'):
        log('FMP 沒有大盤資料，等下一次排程')
        return 0
    d = str(mk['last'])[:10]
    prog, done_f, mailed = paths(d)
    if os.path.exists(mailed) and not a.force:
        log(f'{d} 已完成並寄出，不重跑')
        return 0
    log(f'分析交易日：{d}（紐約）')
    if os.path.exists(done_f):
        log('今天已分析完成，直接產生報告')
        with open(done_f, 'rb') as fh:
            st_ = U.fm_ckpt_load(fh)
        K = U.CONSTANTS()
        try:
            U.apply_index_lists(U.fetch_index_lists(token))
        except Exception:  # noqa
            pass
        cid = set(st_.get('cand_ids') or [])
        # 候選股在進度檔只存摘要列；報告的因子選股只需要摘要欄位，所以直接全部當摘要用
        pool = st_.get('pool') or []
        cands = sorted([p for p in pool if str(p.get('stockId')) in cid], key=lambda p: -(p.get('total') or 0))
        pool = [p for p in pool if str(p.get('stockId')) not in cid]
    else:
        try:
            cands, pool, K = analyze(token, d, a.max_minutes, a.chunk)
        except Exception as ex:  # noqa
            log('❌ 分析中斷', ex)
            if not a.no_mail:
                mail_partial(d, prog, f'出錯：{str(ex)[:60]}')
            raise
        except TimeBudget:
            if not a.no_mail:
                mail_partial(d, prog, '時間用完，下次排程接續')
            log(f'⏸️ 時間用完（>{a.max_minutes:.0f} 分），進度已存到 {os.path.basename(prog)}，下次排程接續')
            return 0
    R = build_report(cands, pool, K, mk, d)
    try:   # 2026-12-28 X2 方案訊號＋模擬淨值
        _sig = x2_signal(mk, U.lite_factor_frame(pool + cands, K))
        _st = x2_paper(d, _sig, token)
        _sb = x2_paper(d, _sig, token, X2B_PAPER, 'picks_big')
        R['x2h'] = (x2_html(_sig, _st, '全美股選3檔', 'picks', '回測 2008-09～2026（平衡槓桿、分4份、週一決定週二成交、因子3檔、離50日線>15% 不買改選下一名）年化約 29.5%、最大回撤約 −29.6%（6-1 個月動能；單檔佔因子部位 1/3，個股風險較高）｜')
                    + x2_html(_sig, _sb, 'S&amp;P500＋NASDAQ100 選3檔', 'picks_big', '大型股版（只供參考，用目前成分股有存活者偏誤）｜'))
        log('🅧 X2', '空頭' if _sig['bear'] else '多頭', 'QQQ領先' if _sig['lead'] else '擴散', f"L={_sig['L']:.2f}", _sig['picks'], _sig['picks_big'])
    except Exception as ex:  # noqa
        log('⚠️ X2 失敗：', str(ex)[:120])
    try:   # 2026-12-30 Y方案（品質股 30 檔，每年換）
        _yp, _yn, _yu = y_picks(pool + cands)
        _ys = y_paper(d, _yp, (locals().get('_sig') or {}).get('px', {}), token)
        R['yh'] = y_html(_yp, _yn, _yu, _ys)
        R['mixh'] = mix_html(locals().get('_st'), mk.get('smh'))   # 2027-01-02 X2 80%＋QQQ 20%（原 SMH）
        log('🅨 Y方案', len(_yp), '檔／', _yu, '檔大型股')
    except Exception as ex:  # noqa
        log('⚠️ Y方案失敗：', str(ex)[:120])
    try:   # 2027-01-02 每日名單事後追蹤
        _sg = locals().get('_sig') or {}
        _tk = track_update(d, {'X2 全美股5檔': _sg.get('picks'), 'X2 大型股5檔': _sg.get('picks_big'),
                               'Y方案30檔': (locals().get('_ys') or {}).get('picks')}, _sg.get('px') or {}, float(mk['spy'][-1]) if mk.get('spy') else None, once=('Y方案30檔',))
        R['trackh'] = track_html(_tk)
    except Exception as ex:  # noqa
        log('⚠️ 每日名單追蹤失敗：', str(ex)[:120])
    try:   # 2026-12-28 W 底觀察清單
        _wb = wb_scan(U.lite_factor_frame(pool + cands, K), token, d)
        _tr, _ex = wb_track(d, token, _wb[0])
        R['wbh'] = wb_html(_wb) + wb_track_html(_tr, _ex, d)
        log('🅦 W底', len(_wb[0]), '檔訊號／掃描', _wb[1])
    except Exception as ex:  # noqa
        log('⚠️ W底掃描失敗：', str(ex)[:120])
    log('🧭', R['head'], '｜', '；'.join(R['facts'][1:3]))
    xls = U.sheets_to_xlsx([('🧭配置_全市場前10', R['plan10']), ('🧭配置_SP＋NDX前5', R['plan5']),
                            ('因子前20_全市場', R['t20']), ('SP＋NDX前10', R['tsp']), ('候選股', R['cands'])])
    with open(done_f, 'rb') as fh:
        ck = fh.read()
    files = [(f'美股全市場_{d}.xlsx', xls, ('application', 'vnd.openxmlformats-officedocument.spreadsheetml.sheet')),
             (f'全市場進度_全美股_{d.replace("-", "")}_{R["n_all"]}檔_完整.json.gz', ck, ('application', 'gzip'))]
    os.makedirs(os.path.join(HERE, 'out'), exist_ok=True)
    for n, b, _ in files:
        with open(os.path.join(HERE, 'out', n), 'wb') as fh:
            fh.write(b)
    if a.no_mail:
        return 0
    if send_mail(R, files):
        with open(mailed, 'w') as fh:
            fh.write(dt.datetime.now(TPE).isoformat())
    return 0


if __name__ == '__main__':
    sys.exit(main())
