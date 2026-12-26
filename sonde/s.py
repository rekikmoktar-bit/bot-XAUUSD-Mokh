import sys,time,collections
sys.path.insert(0,'.');import bot
def go(n):
    now=int(time.time())+7200;r=None
    for a in(now-86400*31,):
        try: r=bot.bs_call('GET',f'/history/deals?from={a}&to={now+86400}')
        except Exception as e: print(n,'erreur',e);return
    if isinstance(r,dict): print('dict',list(r));r=r.get('deals') or r.get('items') or r.get('data') or []
    print('==',n,len(r));print('champs',sorted(r[0]) if r else None)
    print(collections.Counter((str(d.get('type')),str(d.get('entry')),str(d.get('symbol'))) for d in r))
    for d in r[:4]+r[-6:]: print({k:v for k,v in d.items() if k not in('login','external_id')})
go('demo')
with bot.ftmo_account_env(): go('FTMO')
