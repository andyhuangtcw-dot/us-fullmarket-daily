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
    rel60 = None
    try:
        qb = U.fetch_price('QQQ', token, 130)
        qc = [x['close'] for x in qb]
        if len(qc) > 61 and len(closes) > 61:
            rel60 = ((qc[-1] / qc[-61]) / (closes[-1] / closes[-61]) - 1) * 100
    except Exception as ex:  # noqa
        log('QQQ 抓取失敗', ex)
    return dict(tv=tv, reg=reg, reginfo=reginfo, rel60=rel60, last=str(dates[-1])[:10])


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
        _sc = ((_r6[_ok].rank(pct=True) + (-_ac[_ok]).rank(pct=True).fillna(0.5)) / 2 * 100).round(1)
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


def html_report(R):
    css = ('<style>body{font-family:-apple-system,"Noto Sans TC",sans-serif;font-size:14px}'
           'table{border-collapse:collapse;margin:6px 0 14px}td,th{border:1px solid #ccc;padding:3px 8px;font-size:13px}'
           'th{background:#f3f3f3}h3{margin:16px 0 4px}</style>')
    tb = lambda df: df.to_html(index=False, border=0, na_rep='', float_format=lambda x: f'{x:,.2f}') if df is not None and len(df) else '<p>（無）</p>'
    return (css + f"<h2>🧭 {R['head']}</h2><p>" + '<br>'.join(R['facts']) + '</p>'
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
