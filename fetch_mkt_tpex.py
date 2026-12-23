# 一次性：上市／上櫃整體融資融券、三大法人（2014 起）
import os, requests, pandas as pd, json
tok = os.environ.get('FINMIND_TOKEN', '')
for ds in ('TaiwanStockTotalMarginPurchaseShortSaleTPEx', 'TaiwanStockTotalInstitutionalInvestorsTPEx',
           'TaiwanStockTotalMarginPurchaseShortSale', 'TaiwanStockTotalInstitutionalInvestors'):
    r = requests.get('https://api.finmindtrade.com/api/v4/data', params=dict(dataset=ds, start_date='2013-06-01', end_date='2026-12-31', token=tok), timeout=180)
    j = r.json(); d = pd.DataFrame(j.get('data', []))
    print(ds, r.status_code, j.get('msg'), len(d), list(d.columns), d.head(4).to_dict('records') if len(d) else '')
    if len(d): d.to_csv(f'data/{ds}.csv.gz', index=False)
