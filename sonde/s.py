import sys,json,datetime
sys.path.insert(0,'.');import bot
cfg=json.load(open('config.json'));st={};bot.contexte(cfg,st)
print('== debut (lecture seule)',datetime.datetime.now(datetime.timezone.utc))
for c in('demo','ftmo','live'):
    with bot.compte_env(c):
        a=bot.bs_call('GET','') or {};print(c,{k:a.get(k) for k in('server','currency','trade_mode','trade_allowed','connected','status')},{k:v for k,v in a.items() if 'trade' in k or 'expert' in k or 'invest' in k or 'read' in k})
with bot.compte_env('live'):
    i=bot.lire_compte('live');print('LIVE solde',i['solde'],i['devise'],'bonus',i['bonus'],'levier',i['levier'])
    for m,l in(('or',(("C3",26),("T1",32))),('nas',(("R4",200),))):
        s,x=bot.fiche(st,'live',m);print(s,{k:x.get(k) for k in('contract_size','tick_value','volume_min','trading')},[(c,d,bot.taille(cfg,st,'live',c,d,m,x,i,0.,4)) for c,d in l])
print('== fin')
