import sys,json,time
sys.path.insert(0,'.');import bot
now=int(time.time())
def go(n):
    for p in(f'/journal/trades?from={now-86400*31}&to={now+86400}','/journal/trades','/journal/trades?limit=100'):
        try:
            r=bot.bs_call('GET',p);print('==',n,p.split('?')[0],str(type(r)),str(r)[:1500]);break
        except Exception as e: print(n,p[:40],'erreur',e)
go('demo')
with bot.ftmo_account_env(): go('FTMO')
print('== fin')
