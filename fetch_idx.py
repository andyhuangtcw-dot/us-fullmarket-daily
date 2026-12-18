# 下載 S&P500 相關指數日線（大盤訊號回測用）
import yfinance as yf, os
os.makedirs('data', exist_ok=True)
for s, start, fn in (('SPY', '1993-01-01', 'SPY.csv'), ('^GSPC', '1985-01-01', 'GSPC.csv'), ('^VIX', '1990-01-01', 'VIX.csv')):
    d = yf.download(s, start=start, auto_adjust=False, progress=False)
    if hasattr(d.columns, 'nlevels') and d.columns.nlevels > 1: d.columns = d.columns.get_level_values(0)
    d.to_csv(os.path.join('data', fn)); print(s, len(d), d.index.min(), d.index.max())
