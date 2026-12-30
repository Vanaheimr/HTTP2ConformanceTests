import json,glob,re,statistics as st,sys
n=lambda s: float(s.replace('.','').replace(',','.'))
PATS=((r'([\d.,]+) (?:frames|blocks|req)/s','rate'),(r'([\d.,]+) MiB/s','MiB/s'),(r'p50 ([\d.,]+), p90','p50'),(r'p99 ([\d.,]+),','p99'),(r'max ([\d.,]+)','max'),(r'([\d.,]+) µs CPU','cpu'),(r'([\d.,]+) bytes/','bytes'))
B=[];rt=set()
for f in sorted(glob.glob('out3/*.json')):
    d=json.load(open(f)); a={}
    for x in d['runs']:
        rt.add(re.search(r'\.NET \d[\d.]*',x['text'])[0]); m={}
        if x['rc']: print('RC',f,x['arm'],x['rc'])
        for b in re.split(r'\n\s*\n',x['text']):
            h=b.strip().split('\n')[0].strip()
            if re.match(r'(frames|hpack|requests|control|throughput|upload):',h):
                for p,k in PATS:
                    q=re.search(p,b)
                    if q: m[h,k]=n(q[1])
        a[x['arm']]=m
    B.append((d['scen'],d['block'],a,st.mean(x['foreign'] for x in d['runs'])))
print(rt)
for s in ('frames','hpack','requests','control','throughput','upload'):
    L=[b[3] for b in B if b[0]==s]; print(s,len(L),'blocks, other load median %.1f (%.1f-%.1f)'%(st.median(L),min(L),max(L)))
def rat(bl,k,a,b):
    r=[x[2][b][k]/x[2][a][k] for x in bl]; r2=sorted(r)
    return '%.3f [%.3f %.3f] %2d/%d'%(st.median(r),r2[2] if len(r)>6 else r2[0],r2[-3] if len(r)>6 else r2[-1],sum(v>1 for v in r),len(r))
print('%-55s | %-30s | %-30s | %-30s | off->on | base->off | base->on   (median ratio [3rd lowest, 3rd highest] higher)'%('','base','off','on'))
keys=[]
for b in B:
    for k in b[2]['base']:
        if k not in keys: keys.append(k)
for k in keys:
    bl=[b for b in B if k in b[2]['base']]
    c=[]
    for a in ('base','off','on'):
        v=[b[2][a][k] for b in bl]; c.append('%.5g (%.4g - %.4g)'%(st.median(v),min(v),max(v)))
    print('%-55s | %-30s | %-30s | %-30s |'%(' '.join(k),*c),' | '.join(rat(bl,k,a,b) for a,b in (('off','on'),('base','off'),('base','on'))))
print('\nquieter half of the blocks')
for k in keys:
    if k[1] not in('rate','cpu','MiB/s'): continue
    bl=sorted([b for b in B if k in b[2]['base']],key=lambda b:b[3])[:6]
    print('%-55s |'%' '.join(k),' | '.join(rat(bl,k,a,b) for a,b in (('off','on'),('base','off'),('base','on'))))
