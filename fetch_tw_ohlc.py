# 一次性：下載 B方案買過的台股日K（開高低收）供「隔天掛低價買」回測
import os, time, requests, pandas as pd
tok = os.environ.get('FINMIND_TOKEN', '')
ids = [x.strip() for x in open('data/tw_lim_list.txt') if x.strip()]
out, miss = [], []
for i, s in enumerate(ids):
    for k in range(6):
        try:
            r = requests.get('https://api.finmindtrade.com/api/v4/data',
                             params=dict(dataset='TaiwanStockPrice', data_id=s, start_date='2016-12-01', end_date='2026-11-15', token=tok), timeout=60)
            j = r.json()
            if r.status_code == 200 and j.get('data') is not None:
                d = pd.DataFrame(j['data'])
                if len(d): out.append(d[['date', 'stock_id', 'open', 'max', 'min', 'close']])
                break
            print(s, r.status_code, str(j)[:120], flush=True); time.sleep(70)
        except Exception as e:
            print(s, e, flush=True); time.sleep(20)
    else:
        miss.append(s)
    if i % 50 == 0: print(i, len(out), flush=True)
    time.sleep(1.2)
pd.concat(out).to_csv('data/tw_lim_ohlc.csv.gz', index=False)
open('data/tw_lim_missing.txt', 'w').write('\n'.join(miss))
print('done', len(out), 'missing', len(miss))
