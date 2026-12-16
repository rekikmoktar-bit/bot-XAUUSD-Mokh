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
def duka(u):
    for k in range(5):
        try:
            b=get(u,raw=True,to=20); return u,(lzma.decompress(b) if b else b'')
        except Exception as e: err=repr(e)[:90]; time.sleep(1.5*(1+k))
    return u,err
B="https://datafeed.dukascopy.com/datafeed/XAUUSD/"
t=dt.date.today()
def dump(name,items,flush=True):
    t0=time.time()
    with ThreadPoolExecutor(4) as ex: res=list(ex.map(lambda x:(x[0],duka(x[1])[1]),items))
    bad=[(d,r) for d,r in res if isinstance(r,str)]; print('duka',name,'ok',len(res)-len(bad),'bad',len(bad),bad[:3],round(time.time()-t0),'s',flush=True)
    with lzma.open(f'out/{name}.csv.xz','wt') as f:
        for base,r in res:
            if isinstance(r,str): continue
            for i in range(0,len(r)//24*24,24):
                s_,o,c,l,h,v=struct.unpack('>5If',r[i:i+24])
                if v>0: f.write(f"{base+s_},{o/1000},{h/1000},{l/1000},{c/1000},{v:.5f}\n")
ep=lambda d:int(dt.datetime(d.year,d.month,d.day,tzinfo=dt.timezone.utc).timestamp())
ms=[dt.date(y,m,1) for y in range(2010,2027) for m in range(1,13) if dt.date(y,m,1)<=t]
dump('duka_h1',[(ep(m),f"{B}{m.year}/{m.month-1:02d}/BID_candles_hour_1.bi5") for m in ms])
days=[t-dt.timedelta(days=i) for i in range(0,80)]; days=[d for d in days if d.weekday()!=5]
dump('duka_m1',[(ep(d),f"{B}{d.year}/{d.month-1:02d}/{d.day:02d}/BID_candles_min_1.bi5") for d in days])
