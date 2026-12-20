# 一次性：試抓注意股／處置股資料格式（上市 TWSE、上櫃 TPEx）
import requests, os, json, datetime as dt
os.makedirs('data/alert', exist_ok=True)
t = dt.date.today(); a = t - dt.timedelta(days=20)
U = {
 'twse_punish': f'https://www.twse.com.tw/announcement/punish?response=json&startDate={a:%Y%m%d}&endDate={t:%Y%m%d}',
 'twse_notice': f'https://www.twse.com.tw/announcement/notice?response=json&startDate={a:%Y%m%d}&endDate={t:%Y%m%d}',
 'twse_notice_today': 'https://www.twse.com.tw/announcement/notice?response=json',
 'twse_open_punish': 'https://openapi.twse.com.tw/v1/announcement/punish',
 'twse_open_notice': 'https://openapi.twse.com.tw/v1/announcement/notice',
 'tpex_disposal': f'https://www.tpex.org.tw/www/zh-tw/bulletin/disposal?startDate={a:%Y/%m/%d}&endDate={t:%Y/%m/%d}&response=json',
 'tpex_warning': f'https://www.tpex.org.tw/www/zh-tw/bulletin/warning?startDate={a:%Y/%m/%d}&endDate={t:%Y/%m/%d}&response=json',
 'tpex_attention': f'https://www.tpex.org.tw/www/zh-tw/bulletin/attention?startDate={a:%Y/%m/%d}&endDate={t:%Y/%m/%d}&response=json',
 'tpex_open_disposal': 'https://www.tpex.org.tw/openapi/v1/tpex_disposal_information',
 'tpex_open_warning': 'https://www.tpex.org.tw/openapi/v1/tpex_trading_warning_information',
}
for k, u in U.items():
    try:
        r = requests.get(u, timeout=30, headers={'User-Agent': 'Mozilla/5.0'})
        open(f'data/alert/{k}.txt', 'w').write(f'{r.status_code} {u}\n' + r.text[:60000])
        print(k, r.status_code, len(r.text))
    except Exception as e:
        open(f'data/alert/{k}.txt', 'w').write(f'ERR {u}\n{e}'); print(k, 'ERR', e)
