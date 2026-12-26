import sys,json,urllib.parse
sys.path.insert(0,'.');import bot
cfg=json.load(open('config.json'));st=json.load(open('state.json'));bot.DEMO.update(cfg=cfg,state=st)
print('== debut (lecture seule)')
for c in('demo','ftmo'):
    with bot.nas_env(c):
        a=bot.bs_call('GET','') or {}
        print(c,'COMPTE',{k:v for k,v in a.items() if k not in('login','name','id','account','number','balance','equity')})
        names=[(x.get('name') or x.get('symbol')) if isinstance(x,dict) else x for x in (bot.bs_call('GET','/symbols') or [])]
        print(c,'symboles',len(names),[n for n in names if str(n).upper().startswith(('XAUUSD','NAS100','US100','USTEC'))])
        su=[bot.demo_symbol(cfg,{'demo':{}})[0],bot.nas_symbol({'symboles':{}},c)]
        for s in su:
            q=urllib.parse.quote(s);print(c,s,'SPEC',bot.bs_call('GET',f'/symbols/{q}'));print(c,s,'TICK',bot.bs_call('GET',f'/symbols/{q}/tick'))
            for tf in('M5','M15','M30','H1','H4','D1'):
                for n in(1000,1500,3000):
                    try:
                        r=bot.bs_call('GET',f'/symbols/{q}/bars?timeframe={tf}&count={n}') or [];print(c,s,tf,n,len(r),bot.pd.to_datetime(int(r[0]['time']),unit='s'),bot.pd.to_datetime(int(r[-1]['time']),unit='s'),r[-1] if n==1000 else '')
                    except Exception as e: print(c,s,tf,n,'ERR',str(e)[:120])
        try: print(c,'POS',len(bot._positions()))
        except Exception as e: print('pos',e)
print('== fin')
