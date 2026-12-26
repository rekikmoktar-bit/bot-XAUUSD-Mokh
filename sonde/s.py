import os,sys,json,time,urllib.parse,re
sys.path.insert(0,'.');import bot
P=re.compile(r'^(US100|NAS100|USTEC|NDX|NQ|US_TECH|USATECH|NASDAQ)',re.I)
def go(n):
    names=bot.mapi({},'GET','/symbols') or [];c=[s for s in names if P.match(str(s))];print('==',n,len(names),'symboles, candidats:',c)
    for s in c[:6]:
        q=urllib.parse.quote(s);x=bot.bs_call('GET',f'/symbols/{q}') or {};print(s,{k:x.get(k) for k in('contract_size','volume_min','volume_step','volume_max','digits','trade_mode','currency_profit','swap_long','swap_short','swap_mode','description','trade_stops_level','margin_initial')})
        try: print('  tick',bot.bs_call('GET',f'/symbols/{q}/tick'))
        except Exception as e: print('  tick',e)
        for tf,k in(('D1',300),('H4',500),('H1',1000),('M5',1000)):
            try:
                b=bot.bs_call('GET',f'/symbols/{q}/bars?timeframe={tf}&count={k}') or [];print('  ',tf,len(b),b[0]['time'],b[-1]);
                if tf=='D1': print('   D1',[(time.strftime('%a %d/%m %Hh',time.gmtime(z['time'])),z['open'],z['high'],z['low'],z['close']) for z in b[-5:]])
            except Exception as e: print('  ',tf,'erreur',e)
    print('champs position',[sorted(p) for p in (bot.bs_call('GET','/positions') or [])[:1]]);print('maintenant',int(time.time()))
go('demo')
with bot.ftmo_account_env(): go('FTMO')
