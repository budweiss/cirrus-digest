"""Ordinary USD cash-dividend evidence and bounded on-host reconciliation.

Uses issuer publications plus the independently observed provider ex-date/amount.
Special distributions, splits, uncertain dates and conflicts remain held.
"""
import hashlib
import json
import re
import time
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit, urljoin, parse_qs
from html.parser import HTMLParser

MONTH = r'(?:January|February|March|April|May|June|July|August|September|October|November|December|Jan\.?|Feb\.?|Mar\.?|Apr\.?|Jun\.?|Jul\.?|Aug\.?|Sep\.?|Sept\.?|Oct\.?|Nov\.?|Dec\.?)'
DATE = MONTH + r'\s+\d{1,2}(?:st|nd|rd|th)?\s*,?\s+20\d{2}'


def date_value(text):
    text = re.sub(r'(\d)(st|nd|rd|th)\b', r'\1', text)
    text = re.sub(r'\s+', ' ', text.replace(',', '').replace('.', '')).strip().replace('Sept ', 'Sep ')
    for fmt in ('%B %d %Y', '%b %d %Y', '%m/%d/%Y', '%Y-%m-%d'):
        try: return datetime.strptime(text, fmt).date().isoformat()
        except ValueError: pass
    raise ValueError('dividend_date_unparsed')


class DividendTables(HTMLParser):
    def __init__(self, html):
        super().__init__();self.tables=[];self.stack=[];self.cell=None;self.feed(html)
    def handle_starttag(self,tag,attrs):
        if tag=='table':self.stack.append([])
        elif tag=='tr' and self.stack:self.stack[-1].append([])
        elif tag in ('td','th') and self.stack and self.stack[-1]:self.cell=[]
    def handle_data(self,text):
        if self.cell is not None:self.cell.append(text)
    def handle_endtag(self,tag):
        if tag in ('td','th') and self.cell is not None:
            self.stack[-1][-1].append(re.sub(r'\s+',' ',' '.join(self.cell)).strip());self.cell=None
        elif tag=='table' and self.stack:self.tables.append(self.stack.pop())


def table_terms(event, document):
    from stock_paper_ledger import _ny_date
    expected=Decimal(event['source_action']['amount']);ex_date=_ny_date(event['source_action']['at']).isoformat()
    matches=[]
    for table in DividendTables(document.get('html','')).tables:
        if re.search(r'preferred|special|return of capital|stock dividend',json.dumps(table),re.I):continue
        headers=None
        for row in table:
            labels=[x.lower() for x in row]
            record=[i for i,x in enumerate(labels) if 'record' in x]
            pay=[i for i,x in enumerate(labels) if re.search(r'(?:pay|paid).*date|date.*(?:pay|paid)',x)]
            amount=[i for i,x in enumerate(labels) if 'per share' in x]
            if not amount:amount=[i for i,x in enumerate(labels) if x.strip() in ('amount','rate','dividend rate')]
            if len(record)==len(pay)==len(amount)==1:
                headers=(record[0],pay[0],amount[0]);continue
            if not headers or max(headers)>=len(row):continue
            try:
                record_date=date_value(row[headers[0]]);pay_date=date_value(row[headers[1]])
                amount_text=re.sub(r'^(?:USD|US)?\s*\$?\s*','',row[headers[2]]).strip()
                if not re.fullmatch(r'\d+(?:\.\d+)?',amount_text):continue
                if record_date!=ex_date or Decimal(amount_text)!=expected:continue
                if not 0<=(datetime.fromisoformat(pay_date)-datetime.fromisoformat(ex_date)).days<=90:continue
                matches.append({'ex_date':ex_date,'payment_date':pay_date,'amount_per_share':str(expected),
                                'source_excerpt':json.dumps(row)})
            except (ValueError,IndexError):continue
    return matches


def extract(event, document, allowed_hosts):
    """Deterministic sentence relationships, not a model's assertion of verification."""
    source = document['text']
    url = document['url']
    from stock_research import safe_url
    safe_url(url, allowed_hosts, resolve=False)
    if urlsplit(url).hostname not in allowed_hosts:
        raise ValueError('dividend_primary_host_not_exact')
    action = event.get('source_action', {})
    if action.get('kind') != 'dividend': raise ValueError('dividend_only')
    expected = Decimal(action['amount'])
    from stock_paper_ledger import _ny_date
    ex_date = _ny_date(action['at']).isoformat()
    normalized = re.sub(r'\s+', ' ', source)
    matches = table_terms(event,document)
    # An announcement must explicitly describe a regular/quarterly cash dividend.
    for m in re.finditer(r'(?:regular|quarterly)(?:\s+cash)?\s+dividend|cash dividend', normalized, re.I):
        passage = normalized[max(0, m.start()-180):m.start()+1200]
        if re.search(r'\bspecial\b|return of capital|stock dividend|liquidat|due.bill', passage, re.I): continue
        amounts = re.findall(r'(?:US\s*\$|USD\s*|\$)\s*(\d+(?:\.\d+)?)\s*(?:per|a)\s+(?:common\s+)?share', passage, re.I)
        if not amounts or any(Decimal(x) != expected for x in amounts): continue
        pays = re.findall(r'(?:payable|paid|payment date)[^.;]{0,65}?('+DATE+')', passage, re.I)
        records = re.findall(r'(?:record|record date)[^.;]{0,65}?('+DATE+')', passage, re.I)
        if not pays or not records: continue
        pay_dates = {date_value(x) for x in pays}; record_dates = {date_value(x) for x in records}
        # Ordinary distributions under current T+1: primary record date must
        # exactly match the provider's ex-date; no weekend/special inference.
        if record_dates != {ex_date} or len(pay_dates) != 1: continue
        pay_date = next(iter(pay_dates))
        if pay_date < ex_date or (datetime.fromisoformat(pay_date)-datetime.fromisoformat(ex_date)).days > 90: continue
        matches.append({'ex_date':ex_date,'payment_date':pay_date,'amount_per_share':str(expected),
                        'source_url':url,'source_sha256':hashlib.sha256(source.encode()).hexdigest(),
                        'source_published':document.get('published'),'source_excerpt':passage})
    unique = {(m['ex_date'],m['payment_date'],m['amount_per_share']) for m in matches}
    if len(unique) != 1: raise ValueError('dividend_primary_evidence_missing_or_conflicting')
    return dict(matches[0],source_url=url,source_sha256=hashlib.sha256((document.get('html') or source).encode()).hexdigest(),source_published=document.get('published'))


def sec_exhibits(page, directory):
    """Unwrap SEC's inline viewer without permitting another issuer/destination."""
    links=[]
    for link in page.links:
        url=urljoin(directory,link).split('#')[0]
        parsed=urlsplit(url)
        if parsed.hostname=='www.sec.gov' and parsed.path in ('/ix','/ixviewer/doc/action'):
            wrapped=parse_qs(parsed.query).get('doc',[])
            if wrapped:url=urljoin('https://www.sec.gov',wrapped[0])
        if url.startswith(directory) and re.search(r'\.html?$',url,re.I) and not url.endswith('-index.html'):
            links.append(url)
    return list(dict.fromkeys(links))


def collect_evidence(home, event, company, fetcher=None):
    import stock_research as r
    fetcher = fetcher or r.fetch
    primary_hosts=company['hosts']+['www.sec.gov']
    conn = r.database(home/'research')
    try:
        docs = [dict(x) for x in conn.execute("SELECT * FROM documents WHERE ticker=? AND kind='company_publication' ORDER BY id DESC", (company['ticker'],))]
        candidates = [x[0] for x in conn.execute("SELECT url FROM source_candidates WHERE ticker=? ORDER BY discovered_at DESC", (company['ticker'],))]
        # Primary archived publications first. Fetch only relevant known issuer
        # links; no search service receives a portfolio or private packet.
        def accepted():
            found=[]
            for doc in docs:
                if doc.get('raw_path'):
                    archive=(home/'research'/doc['raw_path']).resolve()
                    if (home/'research/archive').resolve() in archive.parents and archive.is_file():
                        doc['html']=archive.read_text(errors='replace')
            for doc in docs:
                try: found.append((extract(event,doc,primary_hosts),doc))
                except (ValueError,KeyError,TypeError): pass
            terms={(x['ex_date'],x['payment_date'],x['amount_per_share']) for x,d in found}
            if len(terms)>1: raise ValueError('conflicting_dividend_primary_sources')
            return found[0] if found else None
        value=accepted()
        if value: return value
        # SEC-hosted issuer filings are a primary source even when its IR site
        # blocks the collector. Verify CIK/ticker, restrict exhibits to the exact
        # issuer accession directory, and retain the filing date and raw content.
        try:
            raw,_=fetcher('https://data.sec.gov/submissions/CIK'+str(company['cik']).zfill(10)+'.json',['data.sec.gov'])
            identity=json.loads(raw);r.verify_identity(company,identity)
            recent=identity['filings']['recent']
            from stock_paper_ledger import _ny_date
            ex_day=_ny_date(event['source_action']['at'])
            earliest=(ex_day-timedelta(days=120)).isoformat()
            indexes=[i for i,form in enumerate(recent['form']) if form in ('8-K','10-Q','10-K')
                     and earliest<=recent['filingDate'][i]<=r.now()[:10]][:6]
            for i in indexes:
                directory='https://www.sec.gov/Archives/edgar/data/'+str(int(company['cik']))+'/'+recent['accessionNumber'][i].replace('-','')+'/'
                url=directory+recent['primaryDocument'][i]
                try:
                    raw,_=fetcher(url,['www.sec.gov']);page=r.Page(raw.decode('utf-8',errors='replace'))
                    doc=r.save_document(conn,home/'research',company['ticker'],url,'company_publication',
                        'Issuer SEC filing',recent['filingDate'][i],page.text,raw,r.now());docs.append(doc)
                    value=accepted()
                    if value:return value
                    links=sec_exhibits(page,directory)
                    index_raw,_=fetcher(directory+recent['accessionNumber'][i]+'-index.html',['www.sec.gov'])
                    links+=sec_exhibits(r.Page(index_raw.decode('utf-8',errors='replace')),directory)
                    for link in list(dict.fromkeys(u for u in links if u!=url))[:6]:
                        b,_=fetcher(link,['www.sec.gov']);p=r.Page(b.decode('utf-8',errors='replace'))
                        docs.append(r.save_document(conn,home/'research',company['ticker'],link,'company_publication',
                            'Issuer SEC exhibit',recent['filingDate'][i],p.text,b,r.now()))
                    conn.commit()
                    value=accepted()
                    if value:return value
                except (ValueError,OSError,KeyError):continue
        except (ValueError,OSError,KeyError):pass
        seeds=[s['url'] for s in company['seeds'] if s['kind']=='index']
        for url in seeds[:2]:
            try:
                raw,_=fetcher(url,company['hosts']);page=r.Page(raw.decode('utf-8',errors='replace'))
                candidates += r.discover(conn,company,page,url,r.now())
                for link in page.links:
                    absolute=urljoin(url,link).split('#')[0]
                    try: r.safe_url(absolute,company['hosts'],resolve=False)
                    except ValueError: continue
                    if re.search('dividend|stock-information|quarter|earnings|financial-results',absolute,re.I): candidates.append(absolute)
            except Exception: pass
        year=event['source_action']['at'][:4]
        urls=list(dict.fromkeys(u for u in candidates if re.search('dividend|distribution|'+year+'.*(?:result|quarter)|(?:result|quarter).*'+year,u,re.I)))
        urls.sort(key=lambda u: ('dividend' not in u.lower(), year not in u))
        for url in urls[:8]:
            try:
                raw,_=fetcher(url,company['hosts']);page=r.Page(raw.decode('utf-8',errors='replace'))
                if not page.published or len(page.text)<300: continue
                doc=r.save_document(conn,home/'research',company['ticker'],url,'company_publication',page.title,page.published,page.text,raw,r.now())
                docs.append(doc)
            except Exception: continue
        conn.commit()
        value=accepted()
        if not value: raise ValueError('dividend_primary_evidence_unavailable')
        return value
    finally: conn.close()


def reconcile_pending(home, ledger):
    import stock_research as r
    manifest_path=home/'research/universe.json'
    if not manifest_path.exists(): return {'resolved':0,'held':0,'errors':['research_manifest_missing']}
    companies={x['ticker']:x for x in r.validate_manifest(json.loads(manifest_path.read_text()))['companies']}
    deadline=time.monotonic()+120
    pending=ledger.snapshot()['corporate_action_holds'];result={'resolved':0,'held':0,'errors':[]}
    for event in pending[:8]:
        try:
            if event.get('source_action',{}).get('kind')!='dividend': raise ValueError('non_dividend_action_requires_review')
            company=companies.get(event['ticker'])
            if not company: raise ValueError('dividend_company_identity_missing')
            remaining=deadline-time.monotonic()
            if remaining<=0: raise r.ResearchDeadline()
            with r.research_deadline(remaining):
                evidence,doc=collect_evidence(home,event,company)
            ledger.reconcile_dividend({'event_id':event['event_id'],'document':doc},company['hosts']+['www.sec.gov'],issuer_cik=company['cik'])
            result['resolved']+=1
        except r.ResearchDeadline:
            result['held']+=1;result['errors'].append('dividend_evidence_deadline');break
        except Exception as exc:
            result['held']+=1;result['errors'].append(r.error_code(exc))
    return result
