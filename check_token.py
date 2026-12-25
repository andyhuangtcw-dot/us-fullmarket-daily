# 一次性：確認 FINMIND_TOKEN 帳號等級與每小時額度（不印出 token）
import os, requests
j = requests.get('https://api.web.finmindtrade.com/v2/user_info', params={'token': os.environ.get('FINMIND_TOKEN', '')}, timeout=30).json()
print({k: j.get(k) for k in ('status', 'msg', 'level', 'level_title', 'api_request_limit', 'api_request_limit_hour', 'user_count')})
