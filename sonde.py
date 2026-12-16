import json,urllib.request,time
def g(n,u,body=None):
    try:
        r=urllib.request.Request(u,data=json.dumps(body).encode() if body else None,headers={"User-Agent":"Mozilla/5.0","Content-Type":"application/json"})
        t=urllib.request.urlopen(r,timeout=20).read().decode(); print("OK ",n,len(t),t[:260].replace("\n"," ")," ... ",t[-260:].replace("\n"," "))
        return t
    except Exception as e: print("ERR",n,repr(e)[:200], (e.read()[:150] if hasattr(e,'read') else ''))
now=int(time.time()*1000); print(now)
g("swissquote","https://forex-data-feed.swissquote.com/public-quotes/bboquotes/instrument/XAU/USD")
g("hyper mids","https://api.hyperliquid.xyz/info",{"type":"allMids","dex":"xyz"})
for tf,d in (("5m",20),("15m",60)): g("hyper "+tf,"https://api.hyperliquid.xyz/info",{"type":"candleSnapshot","req":{"coin":"xyz:GOLD","interval":tf,"startTime":now-d*86400000,"endTime":now}})
g("okx","https://www.okx.com/api/v5/market/candles?instId=XAU-USDT-SWAP&bar=5m&limit=300")
g("bybit","https://api.bybit.com/v5/market/kline?category=linear&symbol=XAUUSDT&interval=5&limit=1000")
g("binance","https://fapi.binance.com/fapi/v1/klines?symbol=XAUUSDT&interval=5m&limit=5")
g("gate","https://api.gateio.ws/api/v4/futures/usdt/candlesticks?contract=XAU_USDT&interval=5m&limit=5")
g("mexc","https://contract.mexc.com/api/v1/contract/kline/XAUT_USDT?interval=Min5")
g("bitget","https://api.bitget.com/api/v2/mix/market/candles?symbol=XAUUSDT&productType=USDT-FUTURES&granularity=5m&limit=1000")
t=g("krakenfut","https://futures.kraken.com/derivatives/api/v3/tickers")
if t: print([x['symbol'] for x in json.loads(t)['tickers'] if 'XAU' in x['symbol'].upper() or 'PAXG' in x['symbol'].upper() or 'GOLD' in x['symbol'].upper()])
g("yahoo","https://query1.finance.yahoo.com/v8/finance/chart/GC=F?interval=5m&range=1d")
g("cot","https://publicreporting.cftc.gov/resource/72hh-3qpy.json?$limit=2&commodity_name=GOLD&$order=report_date_as_yyyy_mm_dd%20DESC")
g("fred dfii10","https://fred.stlouisfed.org/graph/fredgraph.csv?id=DFII10&cosd=2026-12-01")
g("fred dxy","https://fred.stlouisfed.org/graph/fredgraph.csv?id=DTWEXBGS&cosd=2026-12-01")
