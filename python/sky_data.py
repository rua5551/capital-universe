"""Read-only projections of the existing research views for the star atlas."""
from collections import defaultdict
from decimal import Decimal, InvalidOperation
import hashlib
import json


def event_amount(sources):
    """Resolve one event once, preserving unknown and conflicting source amounts."""
    exact = set()
    cny = set()
    for source in sources:
        if source['currency'] and source['exact'] is not None:
            try:
                exact.add((source['currency'], Decimal(source['exact'])))
                if source['cny_wan'] is not None:
                    cny.add(Decimal(source['cny_wan']))
            except InvalidOperation:
                return None, '待核验'
    if len(exact) > 1 or len(cny) > 1:
        return None, '金额冲突待核验'
    if len(exact) == 1 and len(cny) == 1:
        return next(iter(cny)), '可汇总'
    if any(s['kind'] != '未披露' for s in sources):
        return None, '待量化或折算'
    return None, '未披露'


def read_graph(db, start, end):
    return graph_from_data(load_graph_data(db, start, end), start, end)


def load_graph_data(db, start, end):
    sectors = [dict(r) for r in db.execute('SELECT * FROM sectors ORDER BY id')]
    rows = db.execute('''
        SELECT e.id,e.company,e.day,e.round,e.status,c.name,c.legal,c.region,c.sector
        FROM research_events e JOIN companies c ON c.id=e.company
        WHERE c.status='included' AND c.deleted_at IS NULL AND e.status<>'excluded'
        AND e.day BETWEEN ? AND ? ORDER BY e.day,e.id
    ''', (start, end)).fetchall()
    sources = defaultdict(list)
    for r in db.execute('''SELECT s.event,s.currency,s.exact,s.cny_wan,s.kind,s.amount
                           FROM research_sources s JOIN research_events e ON e.id=s.event
                           WHERE e.day BETWEEN ? AND ?''', (start, end)):
        sources[r['event']].append(dict(r))
    investors = defaultdict(list)
    for r in db.execute('''SELECT x.event,i.name FROM research_event_investors x
        JOIN investors i ON i.id=x.investor JOIN research_events e ON e.id=x.event
        WHERE e.day BETWEEN ? AND ? ORDER BY x.event,i.name''', (start, end)):
        investors[r['event']].append(r['name'])
    tags = {r['id']: dict(r) for r in db.execute("SELECT id,name FROM tags WHERE state='active'")}
    company_tags = defaultdict(list)
    for r in db.execute('SELECT * FROM effective_company_tags ORDER BY company,tag'):
        company_tags[r['company']].append(r['tag'])
    return dict(sectors=sectors, rows=[dict(r) for r in rows], sources=sources,
                investors=investors, tags=tags, company_tags=company_tags)


def graph_from_data(data, start, end):
    sectors = [s.copy() for s in data['sectors']]
    rows = [r for r in data['rows'] if start <= r['day'] <= end]
    sources, investors = data['sources'], data['investors']
    tags, company_tags = data['tags'], data['company_tags']
    companies = {}
    company_investors = defaultdict(set)
    summaries = {s['id']: dict(events=0, companies=0, amount=Decimal(0), disclosed=0) for s in sectors}
    summaries[None] = dict(events=0, companies=0, amount=Decimal(0), disclosed=0)
    total = Decimal(0)
    disclosed = 0
    pending = 0
    for r in rows:
        event_sources = sources.get(r['id'], [])
        event_investors = investors.get(r['id'], [])
        amount, state = event_amount(event_sources)
        item = companies.setdefault(r['company'], dict(
            id=r['company'], name=r['name'], legal=r['legal'], region=r['region'], sector=r['sector'],
            tags=company_tags.get(r['company'], []), events=0, amount=None, disclosed=0,
            latest_day=r['day'], latest_round=r['round'], latest_amount=[], amount_state=state))
        item['events'] += 1
        company_investors[r['company']].update(event_investors)
        item.update(latest_day=r['day'], latest_round=r['round'],
                    latest_investors=event_investors,
                    latest_amount=list(dict.fromkeys(s['amount'] or '未披露' for s in event_sources)),
                    amount_state=state)
        summary = summaries[r['sector']]
        summary['events'] += 1
        pending += r['status'] != 'verified'
        if amount is not None:
            item['amount'] = (item['amount'] or Decimal(0)) + amount
            item['disclosed'] += 1
            summary['amount'] += amount
            summary['disclosed'] += 1
            total += amount
            disclosed += 1
    for item in companies.values():
        item['investors'] = sorted(company_investors[item['id']])
        summaries[item['sector']]['companies'] += 1
        if item['amount'] is not None:
            item['amount'] = str(item['amount'])
    for s in sectors:
        summary = summaries[s['id']]
        s.update(summary, amount=str(summary['amount']) if summary['disclosed'] else None)
    used = {t for item in companies.values() for t in item['tags']}
    payload = dict(start=start, end=end, sectors=sectors, companies=list(companies.values()),
                   tags=[t for i,t in tags.items() if i in used],
                   tag_catalog=list(tags.values()),
                   summary=dict(events=len(rows), companies=len(companies), disclosed=disclosed,
                                amount=str(total) if disclosed else None, pending=pending,
                                unassigned=summaries[None]['companies']),
                   latest_event=max((r['day'] for r in rows), default=None))
    payload['revision'] = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]
    return payload


def read_detail(db, company):
    row = db.execute("SELECT id,name,legal,sector FROM companies WHERE id=? AND status='included' AND deleted_at IS NULL", (company,)).fetchone()
    if row is None:
        return None
    result = dict(row)
    result['tags'] = [dict(r) for r in db.execute('''SELECT t.id,t.name FROM effective_company_tags x
        JOIN tags t ON t.id=x.tag WHERE x.company=? ORDER BY t.id''', (company,))]
    result['events'] = []
    for row in db.execute("SELECT * FROM research_events WHERE company=? AND status<>'excluded' ORDER BY day DESC,id DESC", (company,)):
        event = dict(id=row['id'],day=row['day'],round=row['round'])
        event['sources'] = []
        raw_sources = db.execute('''SELECT s.*,r.raw AS original,b.source_kind
            FROM research_sources s JOIN raw_rows r ON r.id=s.raw JOIN batches b ON b.id=r.batch
            WHERE s.event=?''', (row['id'],)).fetchall()
        amount, state = event_amount([dict(s) for s in raw_sources])
        event.update(amount=str(amount) if amount is not None else None, amount_state=state)
        for source in raw_sources:
            raw = json.loads(source['original'])
            is_excel = source['source_kind'] == 'excel'
            event['sources'].append(dict(amount=source['amount'] or '未披露',
                                         url=None if is_excel else raw.get('来源URL'),
                                         label='同花顺iFinD数据' if is_excel else '投资界'))
        event['investors'] = [r[0] for r in db.execute('''SELECT i.name FROM investors i
            JOIN research_event_investors x ON x.investor=i.id WHERE x.event=? ORDER BY i.name''', (row['id'],))]
        result['events'].append(event)
    return result
