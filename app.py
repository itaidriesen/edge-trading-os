import os, io, csv, json, time, ssl, hmac, base64, re
import urllib.parse, urllib.request, xml.etree.ElementTree as ET
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from datetime import datetime, timezone

CACHE={}
def now(): return datetime.now(timezone.utc).isoformat()
def get(url, timeout=25):
    req=urllib.request.Request(url,headers={'User-Agent':'EDGE-ReadOnly/1.0','Accept':'application/json,text/xml,text/csv,*/*'})
    with urllib.request.urlopen(req,timeout=timeout) as r:
        return r.read(12000000).decode('utf-8-sig')
def flex_report():
    token=os.getenv('IBKR_FLEX_TOKEN','').strip()
    q=os.getenv('IBKR_FLEX_QUERY_ID','').strip()
    if not token or not re.fullmatch(r'[0-9]{1,25}',q): raise ValueError('Flex Token or numeric Query ID not configured')
    if CACHE.get('flex') and time.time()-CACHE.get('when',0)<900: return CACHE['flex']
    base='https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService/'
    start=ET.fromstring(get(base+'SendRequest?'+urllib.parse.urlencode({'t':token,'q':q,'v':'3'})))
    if start.findtext('.//Status')!='Success': raise ValueError('IBKR declined Flex request (check token/query)')
    ref=start.findtext('.//ReferenceCode')
    if not ref or not ref.isdigit(): raise ValueError('IBKR returned no reference code')
    for n in range(8):
        time.sleep(2 if n<4 else 4)
        data=get(base+'GetStatement?'+urllib.parse.urlencode({'t':token,'q':ref,'v':'3'}))
        if data.lstrip().startswith('<'):
            root=ET.fromstring(data)
            if root.tag=='FlexStatementResponse':
                code=root.findtext('.//ErrorCode') or ''
                if code in ('1018','1019'): continue
                raise ValueError('IBKR report not available: '+code)
            if root.tag not in ('FlexQueryResponse','FlexStatement'):raise ValueError('Unexpected IBKR XML document')
        else:
            if len(next(csv.reader(io.StringIO(data)),[]))<3:raise ValueError('Invalid CSV report')
        CACHE.update(flex=data,when=time.time())
        return data
    raise ValueError('IBKR is still preparing the report')
def fnum(x):
    try:return float(str(x).replace(',',''))
    except:return None
def parse_report(raw):
    out={'source':'IBKR Flex (delayed report)','fetchedAt':now(),'asOf':None,'isLive':False,
         'positions':[],'executions':0,'closedLots':0,'realizedPnl':None,
         'commissionTotal':None,'currency':None,'netLiquidation':None,
         'warning':'Flex is a historical/delayed statement. Not live margin, buying power, prices or orders.'}
    if raw.lstrip().startswith('<'):
        root=ET.fromstring(raw)
        stmts=root.findall('.//FlexStatement')
        if root.tag=='FlexStatement':stmts=[root]
        pnl=0; pnl_found=False; commissions=0; fee_found=False
        for st in stmts:
            out['asOf']=st.get('toDate') or out['asOf']
            out['currency']=st.get('baseCurrency') or out['currency']
            for x in st.findall('.//Trade'):
                out['executions']+=1
                v=fnum(x.get('ibCommission') or x.get('commission'))
                if v is not None:commissions+=abs(v);fee_found=True
            for x in st.findall('.//ClosedLot'):
                out['closedLots']+=1
                v=fnum(x.get('fifoPnlRealized'))
                if v is not None:pnl+=v;pnl_found=True
            for x in st.findall('.//OpenPosition'):
                out['positions'].append({'symbol':x.get('symbol') or '', 'quantity':fnum(x.get('position')), 'value':fnum(x.get('positionValue')), 'avg':fnum(x.get('costBasisPrice'))})
        if pnl_found:out['realizedPnl']=round(pnl,2)
        if fee_found:out['commissionTotal']=round(commissions,2)
    else:
        # Works for single-table Flex CSV exports. Unsupported sections remain unknown.
        lines=list(csv.reader(io.StringIO(raw)))
        header=None; pnl=0; pnl_found=False; fees=0; fees_found=False
        for row in lines:
            if 'LevelOfDetail' in row and 'Symbol' in row:
                header=row;continue
            if not header or len(row)!=len(header):continue
            d=dict(zip(header,row)); lvl=d.get('LevelOfDetail','').upper()
            out['asOf']=d.get('ToDate') or out['asOf']
            if lvl=='EXECUTION':
                out['executions']+=1
                v=fnum(d.get('IBCommission') or d.get('Commission'))
                if v is not None:fees+=abs(v);fees_found=True
            elif lvl=='CLOSED_LOT':
                out['closedLots']+=1
                v=fnum(d.get('FifoPnlRealized'))
                if v is not None:pnl+=v;pnl_found=True
            elif lvl in ('OPEN_POSITION','OPEN_POSITIONS'):
                out['positions'].append({'symbol':d.get('Symbol'),'quantity':fnum(d.get('Position')),'value':fnum(d.get('PositionValue')),'avg':fnum(d.get('CostBasisPrice'))})
        if pnl_found:out['realizedPnl']=round(pnl,2)
        if fees_found:out['commissionTotal']=round(fees,2)
    return out
def prices(symbol):
    s=symbol.upper().strip()
    if not re.fullmatch(r'[A-Z0-9^.-]{1,15}',s):raise ValueError('Invalid ticker')
    k='market:'+s
    if CACHE.get(k) and time.time()-CACHE[k][0]<900:return CACHE[k][1]
    raw=json.loads(get('https://query1.finance.yahoo.com/v8/finance/chart/'+urllib.parse.quote(s,safe='')+'?range=2y&interval=1d',15))
    result=(raw.get('chart',{}).get('result') or [None])[0]
    if not result:raise ValueError('Market provider unavailable')
    q=result['indicators']['quote'][0]; ts=result.get('timestamp',[])
    rows=[(t,float(c),float(h),float(v)) for t,c,h,v in zip(ts,q['close'],q['high'],q['volume']) if c is not None and h is not None and v is not None]
    if len(rows)<201:raise ValueError('Not enough bars for SMA200')
    c=[r[1] for r in rows];v=[r[3] for r in rows]
    d={'symbol':s,'asOf':datetime.fromtimestamp(rows[-1][0],timezone.utc).strftime('%Y-%m-%d'),
       'price':round(c[-1],3),'sma20':round(sum(c[-20:])/20,3),'sma50':round(sum(c[-50:])/50,3),
       'sma150':round(sum(c[-150:])/150,3),'sma200':round(sum(c[-200:])/200,3),
       'sma50rising':sum(c[-50:])/50>sum(c[-75:-25])/50,
       'breakout20':c[-1]>max(r[2] for r in rows[-21:-1]),
       'rvol':round(v[-1]/(sum(v[-21:-1])/20),2) if sum(v[-21:-1]) else None,
       'provider':'Yahoo public chart (unofficial; may be delayed or inaccurate)'}
    CACHE[k]=(time.time(),d)
    return d
class H(BaseHTTPRequestHandler):
    def send(self,code,data,ctype='application/json; charset=utf-8',extra=None):
        b=data if isinstance(data,bytes) else (data.encode() if isinstance(data,str) else json.dumps(data,ensure_ascii=False).encode())
        self.send_response(code)
        self.send_header('Content-Type',ctype);self.send_header('Content-Length',str(len(b)))
        self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('Referrer-Policy','no-referrer');self.send_header('X-Frame-Options','DENY')
        self.send_header('Strict-Transport-Security','max-age=31536000')
        if extra:
            for k,v in extra.items():self.send_header(k,v)
        self.end_headers();self.wfile.write(b)
    def do_GET(self):
        path=urllib.parse.urlsplit(self.path)
        if path.path=='/healthz':return self.send(200,{'ok':True})
        username=os.getenv('EDGE_USERNAME','')
        password=os.getenv('EDGE_PASSWORD','')
        if not username or len(password)<20:return self.send(503,{'error':'Private access not configured'})
        try:
            method,encoded=self.headers.get('Authorization','').split(' ',1)
            raw=base64.b64decode(encoded,validate=True).decode('utf-8')
            usr,pw=raw.split(':',1)
            authorized=method.lower()=='basic' and hmac.compare_digest(usr,username) and hmac.compare_digest(pw,password)
        except Exception:authorized=False
        if not authorized:return self.send(401,b'',extra={'WWW-Authenticate':'Basic realm="EDGE private dashboard"'})
        try:
            if path.path in ('/','/index.html'):
                with open(os.path.join(os.path.dirname(__file__),'index.html'),'rb') as f: return self.send(200,f.read(),'text/html; charset=utf-8')
            if path.path=='/api/status':
                return self.send(200,{'flexConfigured':bool(os.getenv('IBKR_FLEX_TOKEN') and os.getenv('IBKR_FLEX_QUERY_ID')),'lastSync':datetime.fromtimestamp(CACHE['when'],timezone.utc).isoformat() if 'when' in CACHE else None})
            if path.path=='/api/flex':
                return self.send(200,parse_report(flex_report()))
            if path.path=='/api/market':
                return self.send(200,prices(urllib.parse.parse_qs(path.query).get('symbol',[''])[0]))
            return self.send(404,{'error':'Not found'})
        except Exception as exc:
            token=os.getenv('IBKR_FLEX_TOKEN','')
            err=str(exc).replace(token,'[hidden]') if token else str(exc)
            return self.send(503,{'error':err[:180]})
if __name__=='__main__':
    port=int(os.getenv('PORT','10000'))
    ThreadingHTTPServer(('0.0.0.0',port),H).serve_forever()
