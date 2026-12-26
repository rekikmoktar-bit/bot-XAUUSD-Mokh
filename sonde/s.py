import sys,json,datetime
sys.path.insert(0,'.');import bot
cfg=json.load(open('config.json'));st={};bot.contexte(cfg,st)
print('== debut (lecture seule)',datetime.datetime.now(datetime.timezone.utc))
for c in('demo','ftmo','live'):
    with bot.compte_env(c):
        a=bot.bs_call('GET','') or {};print(c,{k:a.get(k) for k in('server','currency','trade_mode','trade_allowed','connected','status')},{k:v for k,v in a.items() if 'trade' in k or 'expert' in k or 'invest' in k or 'read' in k})
print('== fin')
