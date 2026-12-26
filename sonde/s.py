import os,sys,json,urllib.parse
sys.path.insert(0,'.');import bot,calendar
T=lambda d,h=0:calendar.timegm((2026,12,d,h,0,0,0,0,0))
for s in('NAS100.s','XAUUSD.s'):
    q=urllib.parse.quote(s)
    for tf,rg in(('D1',[(None,None)]),('M5',[(T(13),T(16)),(T(16),T(19)),(T(20),T(23)),(T(23),T(26))])):
        for a,b in rg:
            u=f'/symbols/{q}/bars?timeframe={tf}&count={300 if tf=="D1" else 1000}'+(f'&from={a}&to={b}' if a else '')
            r=bot.bs_call('GET',u) or []
            for i in range(0,len(r),40): print('@@',s,tf,';'.join(f"{z['time']},{z['open']},{z['high']},{z['low']},{z['close']}" for z in r[i:i+40]))
