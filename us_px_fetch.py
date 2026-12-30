# 2026-12-30 一次性：ETF 還原權值（含息）日線，X2 回測用（空頭一半放 IEF、QQQ/SPY 含息）
import os, sys, io, json, contextlib, pandas as pd
sys.path.insert(0, '.')
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
    import stock_analyzer_us_poc as U
tok = os.environ['FMP_API_KEY']; OUT = 'data/uspx'; os.makedirs(OUT, exist_ok=True)
for s in ['IEF', 'QQQ', 'SPY', 'TQQQ', 'SHY', 'TLT', 'BIL']:
    for ep in ('/historical-price-eod/dividend-adjusted', '/historical-price-eod/full'):
        try:
            j = U.fmp_get(ep, {'symbol': s, 'from': '2007-01-01', 'to': '2026-12-31'}, tok)
            rows = j if isinstance(j, list) else (j or {}).get('historical') or []
            d = pd.DataFrame(rows)
            print(s, ep, len(d), (d.columns.tolist() if len(d) else ''), (d['date'].min() if len(d) else ''), flush=True)
            if len(d): d.to_csv(f"{OUT}/{s}_{ep.split('/')[-1]}.csv.gz", index=False)
        except Exception as e:
            print(s, ep, 'err', str(e)[:150], flush=True)
open(f'{OUT}/DONE', 'w').write('1')
