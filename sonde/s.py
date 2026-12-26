import sys,json
sys.path.insert(0,'.');import bot
cfg=json.load(open('config.json'));st=json.load(open('state.json'));bot.DEMO.update(cfg=cfg,state=st)
print('== debut');print(bot.res_bilan(cfg))
for c in('ftmo','demo'):
    with bot.nas_env(c): d=bot.res_deals(c)
    print('CTRL',c,len(d),round(sum(x['net'] for x in d),2))
for f in(bot.ftmo_status,bot.balke_status,bot.nas_status): print('-----');print(f(cfg,st))
print('== fin')
