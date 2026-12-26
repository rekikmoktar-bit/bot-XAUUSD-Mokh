import sys,json,time,os,urllib.request,urllib.parse,collections
sys.path.insert(0,'.');import bot
def j(path):
    r=urllib.request.Request('https://api.brokersocket.com/v1'+path,headers={"Authorization":"Bearer "+os.environ['BROKERSOCKET_API_KEY'].strip(),"Accept":"application/json","User-Agent":"bot-xauusd"})
    try: return json.loads(urllib.request.urlopen(r,timeout=40).read())
    except urllib.error.HTTPError as e: return {'ERR':e.code,'m':e.read().decode()[:300]}
def go(n):
    acc=os.environ['BROKERSOCKET_ACCOUNT_ID'].strip()
    r=j('/journal/trades?per_page=100&account='+acc)
    if 'ERR' in r if isinstance(r,dict) else False: print('== ',n,r);return
    L=r if isinstance(r,list) else r.get('data') or r.get('trades') or r.get('items') or []
    print('==',n,len(L),{k:v for k,v in r.items() if not isinstance(v,list)} if isinstance(r,dict) else '')
    print('== cles',sorted(L[0]) if L else None)
    print('==',collections.Counter((t.get('outcome'),t.get('risk') is not None,t.get('source')) for t in L))
    for t in L[:3]+L[-3:]: print('==',str({k:v for k,v in t.items() if k not in('account','login')}).replace(acc,'ACC')[:900])
    if L:
        o=j('/journal/trades/'+L[0]['id']);print('== un',str(o).replace(acc,'ACC')[:1200])
go('demo')
with bot.ftmo_account_env(): go('FTMO')
print('== fin')
