import requests
uas = ["TrendTerminal/4.1 (namnyange-prog@users.noreply.github.com)",
       "TrendTerminal namnyange-prog@users.noreply.github.com",
       "Trend Terminal admin@example.com",
       "Mozilla/5.0 (compatible; TrendTerminal/4.1; +https://github.com/namnyange-prog/trend-terminal) namnyange-prog@users.noreply.github.com"]
urls = ["https://www.sec.gov/files/company_tickers.json", "https://data.sec.gov/submissions/CIK0000320193.json",
        "https://data.sec.gov/api/xbrl/companyfacts/CIK0000320193.json"]
for ua in uas:
    for u in urls:
        try:
            r = requests.get(u, headers={"User-Agent": ua, "Accept-Encoding": "gzip, deflate"}, timeout=20)
            print(r.status_code, len(r.content), ua[:40], u.split("/")[-1], r.text[:150].replace("\n", " ") if r.status_code != 200 else "")
        except Exception as e:
            print("ERR", ua[:40], u, e)
print(requests.get("https://api.ipify.org").text)
