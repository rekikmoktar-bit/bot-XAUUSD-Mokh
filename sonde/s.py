import sys,json,urllib.parse
sys.path.insert(0,'.');import bot
cfg=json.load(open('config.json'));st={};bot.contexte(cfg,st)
print('== debut (lecture seule)','live relié',bot.compte_on(cfg,'live'),'allumé',bot.live_allume(st))
with bot.compte_env('live'):
    a=bot.bs_call('GET','') or {};print('COMPTE',{k:a.get(k) for k in('server','company','currency','trade_mode','trade_allowed','leverage','margin_mode','status','connected','balance','equity','credit','kill_switch')})
    n=[(x.get('name') or x.get('symbol')) if isinstance(x,dict) else x for x in(bot.bs_call('GET','/symbols') or [])];print('SYMBOLES',len(n),[x for x in n if str(x).upper().startswith(('XAU','GOLD','NAS','US100','USTEC'))])
    info=bot.lire_compte('live');print('CENT',bot.est_cent(info))
    for mk in('or','nas'):
        s,x=bot.fiche(st,'live',mk);print('SPEC',{k:x.get(k) for k in('name','contract_size','tick_size','tick_value','volume_min','volume_step','currency_profit','currency_margin','trading','stops_level')},'COTATION',bot.cotation(s))
        for c in(('C3','T1') if mk=='or' else('RP','R4','ST')):
            for d in((26,35) if mk=='or' else(100,250,900)): print('  ',c,'SL à',d,'→',bot.taille(cfg,st,'live',c,d,mk,x,info,0.,4 if mk=='or' else 1))
    print('POSITIONS',len(bot._positions()))
print('== fin', 'v4.1.1')
