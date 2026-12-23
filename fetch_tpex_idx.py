# 一次性：櫃買指數、加權指數日線（2014-01 起）
import os, requests, pandas as pd
tok = os.environ.get('FINMIND_TOKEN', '')
for s in ('TPEx', 'TAIEX'):
    r = requests.get('https://api.finmindtrade.com/api/v4/data', params=dict(dataset='TaiwanStockPrice', data_id=s, start_date='2013-06-01', end_date='2026-12-31', token=tok), timeout=120)
    d = pd.DataFrame(r.json().get('data', []))
    print(s, r.status_code, len(d), d.date.min() if len(d) else '', d.date.max() if len(d) else '')
    if len(d): d[['date', 'open', 'max', 'min', 'close']].to_csv(f'data/idx_{s}.csv', index=False)
