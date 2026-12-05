"""Supplementary index adapters and explicit syndicated-publisher verification.
Discovery timestamps are leads only; source pages must establish publication.
No provider is required for a successful refresh.
"""
from __future__ import annotations
import json
import re
from urllib.parse import urlencode, urlparse, parse_qs
import xml.etree.ElementTree as ET

PORTALS = ('finance.yahoo.com', 'news.yahoo.com', 'yahoo.com', 'aol.com', 'msn.com')
BING_ENDPOINT = 'https://www.bing.com/news/search'
YAHOO_FEEDS = (
    ('Yahoo Finance headline feed', 'https://finance.yahoo.com/news/rssindex'),
    ('Yahoo Finance AI equity headlines', 'https://feeds.finance.yahoo.com/rss/2.0/headline?s=NVDA,MSFT,GOOGL,AMZN,META,AMD,AVGO,TSM&region=US&lang=en-US'),
)
PORTAL_QUERIES = tuple('(AI OR "artificial intelligence" OR "data center" OR semiconductor OR electricity OR productivity) site:' + host
                       for host in ('finance.yahoo.com', 'aol.com', 'msn.com'))
# Only explicitly attributed copies of identifiable approved reporting are
# eligible. These are publisher identities, not portal-wide approvals.
PUBLISHERS = {
    'reuters': ('Reuters', 'https://www.reuters.com'),
    'associated press': ('Associated Press', 'https://apnews.com'),
    'the associated press': ('Associated Press', 'https://apnews.com'),
    'ap': ('Associated Press', 'https://apnews.com'),
    'bloomberg': ('Bloomberg', 'https://www.bloomberg.com'),
    'bloomberg news': ('Bloomberg', 'https://www.bloomberg.com'),
    'cnbc': ('CNBC', 'https://www.cnbc.com'),
    'financial times': ('Financial Times', 'https://www.ft.com'),
    'the wall street journal': ('The Wall Street Journal', 'https://www.wsj.com'),
    'yahoo finance': ('Yahoo Finance', 'https://finance.yahoo.com'),
}


def host(url):
    try:
        return (urlparse(str(url or '')).hostname or '').lower().removeprefix('www.')
    except ValueError:
        return ''


def portal(url):
    h = host(url)
    return any(h == p or h.endswith('.'+p) for p in PORTALS)


def bing_url(query, days):
    # RSS interface is best-effort; actual publication age is checked downstream.
    return BING_ENDPOINT + '?' + urlencode({'q':query, 'format':'rss', 'setlang':'en-US'})


def unwrap_bing(url):
    h=host(url)
    if h == 'bing.com' or h.endswith('.bing.com'):
        target=parse_qs(urlparse(url).query).get('url', [''])[0]
        if target.startswith('https://') and host(target):
            return target
    return url


def feed_items(api, query, *, provider, days, url=None):
    """Parse feeds through the existing acquisition cache and RSS machinery."""
    if provider == 'google_news':
        items,error=api.fetch_google_news(query,days=days)
    else:
        url=url or bing_url(query,days)
        raw,error=api._fetch_bytes(url)
        if error:
            return [],error
        count,error=api._feed_shape(raw)
        if error:
            return [],error
        items=api._generic_rss_items(raw,provider=provider)
        if count and not items:
            return [],'feed contains no readable dated items'
    if error:
        return [],error
    result=[]
    for item in items:
        item=dict(item)
        link=str(item.get('link') or '')
        if provider=='bing_news':
            link=unwrap_bing(link)
            item['link']=link
            # Re-identify a decoded direct publisher, not the index wrapper.
            if host(link) not in ('bing.com',''):
                item['source_name']=api._source_name_for_url(link)
                item['source_url']='https://'+host(link)
        if not api._valid_https_url(link):
            continue
        item.update(provider=provider,discovery_query=query,discovery_date_unverified=True,
                    discovered_via={'google_news':'Google News','bing_news':'Bing News','yahoo_finance':'Yahoo Finance'}[provider],
                    discovery_source_url={'google_news':'https://news.google.com/','bing_news':'https://www.bing.com/news','yahoo_finance':'https://finance.yahoo.com/'}[provider])
        result.append(item)
    return api._dedupe_items(result),''


def _name(value):
    return ' '.join(str(value or '').split()).casefold()


def _json_names(value):
    if isinstance(value,str):
        yield _name(value)
    elif isinstance(value,list):
        for item in value:
            yield from _json_names(item)
    elif isinstance(value,dict):
        if value.get('name'):
            yield _name(value['name'])


def _objects(value):
    if isinstance(value,dict):
        yield value
        for k in ('@graph','mainEntity','mainEntityOfPage'):
            if k in value:
                yield from _objects(value[k])
    elif isinstance(value,list):
        for item in value:
            yield from _objects(item)


def syndicated_identity(html, resolved_url):
    """Return verified original publisher identity for an accessible portal copy.

    Do not trust a feed source-name or a mention of Reuters/AP in unrelated
    article text. Require explicit article-level attribution plus a confirming
    byline/dateline, or matching independent structured attribution fields.
    Publication date and actual body eligibility are checked by the caller.
    """
    if not portal(resolved_url):
        return None
    from bs4 import BeautifulSoup
    soup=BeautifulSoup(html or '', 'lxml')
    author=set(); publisher=set(); provider=set(); visible=set()
    for node in soup.find_all('script',attrs={'type':re.compile(r'ld\+json',re.I)}):
        try: data=json.loads(node.string or node.get_text() or '')
        except (TypeError,ValueError): continue
        for obj in _objects(data):
            types=obj.get('@type',[])
            if isinstance(types,str): types=[types]
            if not any(str(t).endswith('Article') or t=='Report' for t in types):
                continue
            author.update(_json_names(obj.get('author')))
            publisher.update(_json_names(obj.get('publisher')))
            provider.update(_json_names(obj.get('provider')))
            provider.update(_json_names(obj.get('copyrightHolder')))
    for selector in ('meta[name="author"]','meta[property="article:author"]','meta[name="sailthru.author"]', 'meta[name="parsely-author"]'):
        for node in soup.select(selector):
            author.add(_name(node.get('content')))
    for node in soup.select('[rel="author"], [itemprop="author"], [class*="byline"], [class*="Byline"], [data-testid*="byline"]'):
        text=_name(node.get_text(' ',strip=True))
        text=re.sub(r'^by\s+','',text).strip()
        # A provider name must be an isolated byline, not mentioned in prose.
        if text in PUBLISHERS:
            visible.add(text)
        elif re.fullmatch(r'(?:[\w .\-\'’]+[,|]\s*)?(?:reuters|associated press|the associated press|bloomberg news|yahoo finance)',text):
            for n in sorted(PUBLISHERS,key=len,reverse=True):
                if text.endswith(n): visible.add(n); break
    # Wire datelines are additional corroboration only.
    lead=' '.join(node.get_text(' ',strip=True) for node in soup.select('article p, main p')[:3])[:1200]
    if re.search(r'\(Reuters\)\s*[-–—]',lead,re.I): visible.add('reuters')
    if re.search(r'\(AP\)\s*[-–—]',lead,re.I): visible.add('ap')
    def identities(names):
        return {PUBLISHERS[n] for n in names if n in PUBLISHERS}
    a,p,v,pr=map(identities,(author,publisher,visible,provider))
    # The portal host's own publisher metadata does not contradict an explicit
    # syndicated byline. Require two signals pointing to the same organization.
    confirmed=(a & v)|(a & pr)|(p & v)|(pr & v)|(a & p)|(p & pr)
    nonportal={x for x in confirmed if x[0]!='Yahoo Finance'}
    if nonportal: confirmed=nonportal
    if len(confirmed)!=1: return None
    identity=next(iter(confirmed))
    if identity[0]=='Yahoo Finance' and host(resolved_url)!='finance.yahoo.com': return None
    return identity
