import sys,json
sys.path.insert(0,'.');import bot
cfg=json.load(open('config.json'));st=json.load(open('state.json'));bot.DEMO.update(cfg=cfg,state=st)
print('== debut');print(bot.res_bilan(cfg))
for c in('ftmo','demo'):
    with bot.nas_env(c): d=bot.res_deals(cfg,c)
    x={}
    for i in d:
        if i['kind']!='main': x.setdefault(i['tid'],[0,0]);x[i['tid']][0]+=i['net'];x[i['tid']][1]+=i['r'] if i['r'] is not None else 1e9
    print(c,{k:(round(a,2),round(b,3)) for k,(a,b) in x.items()})
print('== fin')
