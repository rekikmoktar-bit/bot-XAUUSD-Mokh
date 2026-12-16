import json,urllib.request,time,os,lzma,struct,datetime as dt
from concurrent.futures import ThreadPoolExecutor
os.makedirs('out',exist_ok=True)
def get(u,body=None,raw=False,to=30):
    r=urllib.request.Request(u,data=json.dumps(body).encode() if body else None,headers={"User-Agent":"Mozilla/5.0","Content-Type":"application/json"})
    b=urllib.request.urlopen(r,timeout=to).read(); return b if raw else json.loads(b)
now=int(time.time()*1000)
def safe(n,f):
    try: json.dump(f(),open(f'out/{n}.json','w')); print('OK',n)
    except Exception as e: print('ERR',n,repr(e)[:200])
for tf,d in (("5m",20),("15m",60),("1h",200),("4h",400),("1d",900)):
    safe('hyper_'+tf,lambda:get("https://api.hyperliquid.xyz/info",{"type":"candleSnapshot","req":{"coin":"xyz:GOLD","interval":tf,"startTime":now-d*86400000,"endTime":now}}))
for tf in ("5m","15m","1h"): safe('kfut_'+tf,lambda:get(f"https://futures.kraken.com/api/charts/v1/trade/PF_XAUUSD/{tf}?from={now//1000-7*86400}&to={now//1000}"))
safe('kfutmark_5m',lambda:get(f"https://futures.kraken.com/api/charts/v1/mark/PF_XAUUSD/5m?from={now//1000-7*86400}&to={now//1000}"))
safe('kfutspot_5m',lambda:get(f"https://futures.kraken.com/api/charts/v1/spot/PF_XAUUSD/5m?from={now//1000-7*86400}&to={now//1000}"))
safe('paxg_5m',lambda:get("https://api.kraken.com/0/public/OHLC?pair=PAXGUSD&interval=5"))
safe('bitget_5m',lambda:get("https://api.bitget.com/api/v2/mix/market/candles?symbol=XAUUSDT&productType=USDT-FUTURES&granularity=5m&limit=1000"))
def duka(day):
    u=f"https://datafeed.dukascopy.com/datafeed/XAUUSD/{day.year}/{day.month-1:02d}/{day.day:02d}/BID_candles_min_1.bi5"
    for k in range(4):
        try:
            b=get(u,raw=True,to=30)
            return day.isoformat(),(lzma.decompress(b) if b else b'')
        except Exception as e: err=repr(e)[:80]; time.sleep(1+k)
    return day.isoformat(),err
t=dt.date.today(); days=[t-dt.timedelta(days=i) for i in range(0,1100)]; days=[d for d in days if d.weekday()!=5]
with ThreadPoolExecutor(6) as ex: res=list(ex.map(duka,days))
bad=[(d,r) for d,r in res if isinstance(r,str)]; print('duka ok',len(res)-len(bad),'bad',len(bad),bad[:5])
with lzma.open('out/duka_m1.csv.xz','wt') as f:
    for d,r in sorted((x for x in res if not isinstance(x[1],str))):
        base=int(dt.datetime.fromisoformat(d).replace(tzinfo=dt.timezone.utc).timestamp())
        for i in range(0,len(r)//24*24,24):
            s,o,c,l,h,v=struct.unpack('>5If',r[i:i+24])
            if v>0: f.write(f"{base+s},{o/1000},{h/1000},{l/1000},{c/1000},{v:.5f}\n")
