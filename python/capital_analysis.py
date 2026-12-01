"""Read-only financing research projections from phase-one entities and sources."""
import calendar
import hashlib
import json
import re
import unicodedata
from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal

from capital_amounts import ExchangeRates, load_rules, resolve_amount
from capital_fx import beijing_today
from capital_coverage import coverage_status, completed_periods

OBSERVATION_START = date(2025, 1, 1)
STAGES = ['种子/孵化', '天使', 'A阶段', 'B阶段', 'C阶段', 'D轮及以后', 'Pre-IPO', '阶段未明确', '上市相关', '其他交易']
TRADE_TYPES = ['非上市企业融资', '上市相关', '并购/股权转让', '出资设立']


def canonical_round(value):
    value = unicodedata.normalize('NFKC', value or '').upper()
    value = re.sub(r'[\s‐‑–—－]', '', value).replace('轮', '')
    value = re.sub(r'^PRE(?=[ABC])', 'PRE-', value)
    return {'IPO上市': 'IPO', '基石投资': '基石', 'PREIPO': 'PRE-IPO'}.get(value, value)


def classify_round(value):
    normalized = canonical_round(value)
    if any(word in normalized for word in ['IPO', '基石', '定增', '定向增发', '新三板']) and not normalized.startswith('PRE-IPO'):
        return '上市相关', '上市相关'
    if any(word in normalized for word in ['并购', '收购', '股权转让']):
        return '其他交易', '并购/股权转让'
    if '出资设立' in normalized:
        return '其他交易', '出资设立'
    if normalized.startswith('PRE-IPO'):
        return 'Pre-IPO', '非上市企业融资'
    if any(word in normalized for word in ['种子', '孵化']):
        return '种子/孵化', '非上市企业融资'
    if '天使' in normalized:
        return '天使', '非上市企业融资'
    match = re.fullmatch(r'(?:PRE-?)?([ABCDEF])(?:\d+)?\+*', normalized)
    if match:
        stage = f'{match[1]}阶段' if match[1] in 'ABC' else 'D轮及以后'
        return stage, '非上市企业融资'
    return '阶段未明确', '非上市企业融资'


def load_events(db, end, fx, rules):
    rows = db.execute('''SELECT e.id,e.company,e.day,e.round,e.status,c.name,c.legal,c.sector
        FROM research_events e JOIN companies c ON c.id=e.company
        WHERE c.status='included' AND c.deleted_at IS NULL AND e.status<>'excluded'
        AND e.day BETWEEN ? AND ? ORDER BY e.day,e.id''', (OBSERVATION_START.isoformat(), end)).fetchall()
    events = {r['id']: dict(r, sources=[], investors={}, tags=[]) for r in rows}
    for row in db.execute('''SELECT s.*,r.raw AS original,r.line,r.sheet,b.name AS batch_name,b.source_kind
        FROM research_sources s JOIN raw_rows r ON r.id=s.raw JOIN batches b ON b.id=r.batch
        JOIN research_events e ON e.id=s.event WHERE e.day BETWEEN ? AND ?''',
                          (OBSERVATION_START.isoformat(), end)):
        if row['event'] in events:
            source = dict(row)
            try:
                raw = json.loads(source.pop('original'))
            except (ValueError, TypeError):
                raw = {}
            source['url'] = raw.get('来源URL')
            source['company_name'] = events[row['event']]['name']
            events[row['event']]['sources'].append(source)
    for row in db.execute('''SELECT x.event,i.id,i.name FROM research_event_investors x
        JOIN investors i ON i.id=x.investor'''):
        if row['event'] in events:
            events[row['event']]['investors'][row['id']] = row['name']
    tags = defaultdict(list)
    for row in db.execute('SELECT company,tag FROM effective_company_tags'):
        tags[row['company']].append(row['tag'])
    for event in events.values():
        event['tags'] = sorted(tags[event['company']])
    grouped = defaultdict(list)
    for event in events.values():
        grouped[(event['company'], event['day'])].append(event)
    result, merged, unresolved = [], 0, []
    for same_day in grouped.values():
        canonical = []
        for event in same_day:
            target = next((old for old in canonical if duplicate_evidence(old, event)), None)
            if target is None:
                event['source_ids'] = [event['id']]
                canonical.append(event)
            else:
                target['sources'].extend(event['sources'])
                target['investors'].update(event['investors'])
                target['source_ids'].append(event['id'])
                merged += 1
        if len(canonical) > 1:
            unresolved.append(dict(company=canonical[0]['company'], name=canonical[0]['name'],
                                   day=canonical[0]['day'], events=[e['id'] for e in canonical]))
        for event in canonical:
            event['amount'] = resolve_amount(event['sources'], event['day'], fx, rules)
            event['stage'], event['trade_type'] = classify_round(event['round'])
            event['origin'] = sorted({s['source_kind'] for s in event['sources']})
            event['same_day_review'] = len(canonical) > 1
            result.append(event)
    return sorted(result, key=lambda e: (e['day'], e['id'])), merged, unresolved


def duplicate_evidence(left, right):
    """Distinct rounds stay distinct. Matching dates alone never merge events."""
    if canonical_round(left['round']) != canonical_round(right['round']):
        return False
    if not canonical_round(left['round']):
        return False
    left_urls = {s['url'] for s in left['sources'] if s.get('url')}
    right_urls = {s['url'] for s in right['sources'] if s.get('url')}
    if left_urls & right_urls:
        return True
    left_exact = {(s['currency'], str(s['exact'])) for s in left['sources'] if s.get('exact')}
    right_exact = {(s['currency'], str(s['exact'])) for s in right['sources'] if s.get('exact')}
    # Numeric Decimal equality also handles 1E+8 versus 100000000 representations.
    left_exact = {(currency, Decimal(value)) for currency, value in left_exact}
    right_exact = {(currency, Decimal(value)) for currency, value in right_exact}
    generic_names = {'个人投资者', '自然人', '天使投资人', '未披露', '其他投资者'}
    shared_investors = {investor for investor in set(left['investors']) & set(right['investors'])
                        if left['investors'][investor] not in generic_names}
    return bool(left_exact & right_exact or shared_investors)


def summarize(events):
    amounts = [e['amount'] for e in events]
    exact = [a['exact'] for a in amounts if a['exact'] is not None]
    estimated = [a for a in amounts if a['base'] is not None]
    return dict(events=len(events), companies=len({e['company'] for e in events}),
                investors=len({i for e in events for i in e['investors']}),
                exact=sum(exact) if exact else None, exact_count=len(exact),
                estimated_count=len(estimated),
                low=sum(a['low'] for a in estimated) if estimated else None,
                base=sum(a['base'] for a in estimated) if estimated else None,
                high=sum(a['high'] for a in estimated) if estimated else None,
                open_upper=sum(a['upper'] is None for a in estimated),
                conflicts=sum(a['kind'] == 'conflict' for a in amounts),
                unknown=sum(a['kind'] == 'unknown' for a in amounts),
                unparsed=sum(a['kind'] in ['unparsed', 'fx_missing'] for a in amounts),
                pending=sum(e['status'] != 'verified' for e in events),
                fx_count=sum(bool(a['fx']) for a in amounts),
                source_counts=dict(Counter('+'.join(e['origin']) for e in events)))


def period_ranges(start, end, grain):
    if grain.startswith('rolling'):
        length = int(grain[7:])
        days = list(range(0, (end - start).days + 1, 7))
        if days[-1] != (end - start).days:
            days.append((end - start).days)
        return [(max(OBSERVATION_START, start + timedelta(days=n - length + 1)), start + timedelta(days=n),
                 (start + timedelta(days=n)).isoformat(),
                 start + timedelta(days=n - length + 1) < OBSERVATION_START) for n in days]
    cursor, ranges = start, []
    while cursor <= end:
        if grain == 'day':
            first = last = cursor
            label = cursor.isoformat()
        elif grain == 'week':
            first = cursor - timedelta(days=cursor.weekday())
            last = first + timedelta(days=6)
            label = first.isoformat()
        else:
            month = ((cursor.month - 1) // 3) * 3 + 1 if grain == 'quarter' else cursor.month
            first = date(cursor.year, month, 1)
            last_month = month + 2 if grain == 'quarter' else month
            last = date(cursor.year, last_month, calendar.monthrange(cursor.year, last_month)[1])
            label = f'{cursor.year} Q{(month - 1) // 3 + 1}' if grain == 'quarter' else f'{cursor.year}-{month:02}'
        ranges.append((max(start, first), min(end, last), label,
                       first < start or last > end or last > beijing_today()))
        cursor = last + timedelta(days=1)
    return ranges


def prior_period(first, last, grain, partial, cutoff):
    previous_end = first - timedelta(days=1)
    if grain in ('month', 'quarter'):
        month = (previous_end.month - 1) // 3 * 3 + 1 if grain == 'quarter' else previous_end.month
        previous_start = date(previous_end.year, month, 1)
    else:
        previous_start = first - timedelta(days=(last - first).days + 1)
    return dict(start=previous_start.isoformat(), end=previous_end.isoformat(),
                complete=not partial and previous_start >= OBSERVATION_START and last <= cutoff)


def read_analysis(db, start, end, sector=None, selected_tags=(), tag_mode='AND',
                  grain='quarter', trade_type=None, stage=None, source=None, institution_period='range'):
    today = beijing_today()
    end = min(end, today)
    coverage = coverage_status(db)
    rules, fx = load_rules(), ExchangeRates()
    events, _, unresolved = load_events(db, end.isoformat(), fx, rules)
    sectors = [dict(r) for r in db.execute('SELECT id,name FROM sectors ORDER BY id')]
    tags = [dict(r) for r in db.execute("SELECT id,name,sector FROM tags WHERE state='active' ORDER BY id")]
    data = dict(events=events, unresolved=unresolved, sectors=sectors, tags=tags,
                coverage=coverage, rules=rules, fx=fx.summary())
    return analyze_events(data, start, end, sector, selected_tags, tag_mode, grain,
                          trade_type, stage, source, institution_period)


def analyze_events(data, start, end, sector=None, selected_tags=(), tag_mode='AND',
                   grain='quarter', trade_type=None, stage=None, source=None, institution_period='range'):
    today = beijing_today()
    end = min(end, today)
    limit = end.isoformat()
    coverage = data['coverage']
    cutoff = date.fromisoformat(coverage['as_of']) if coverage['as_of'] else end
    all_events = [event for event in data['events'] if event['day'] <= limit]
    merged = sum(len(event['source_ids']) - 1 for event in all_events)
    unresolved = [group for group in data['unresolved'] if group['day'] <= limit]
    sectors, tags = data['sectors'], data['tags']
    sector_ids = {s['id'] for s in sectors}
    if sector and sector not in sector_ids:
        raise ValueError('主赛道不存在')
    if set(selected_tags) - {t['id'] for t in tags}:
        raise ValueError('技术标签已停用或不存在，请刷新筛选')

    def matches_scope(event):
        matched_tags = set(selected_tags) & set(event['tags'])
        tag_match = not selected_tags or (len(matched_tags) == len(selected_tags) if tag_mode == 'AND' else bool(matched_tags))
        return (not sector or event['sector'] == sector) and tag_match

    def matches_type(event):
        return ((not trade_type or event['trade_type'] == trade_type)
                and (not stage or event['stage'] == stage)
                and (not source or source in event['origin']))

    global_first, scope_first, investor_first, investor_scope_first = {}, {}, {}, {}
    for event in all_events:
        global_first.setdefault(event['company'], event['day'])
        for investor in event['investors']:
            investor_first.setdefault(investor, event['day'])
        if matches_scope(event):
            scope_first.setdefault(event['company'], event['day'])
            for investor in event['investors']:
                investor_scope_first.setdefault(investor, event['day'])
    eligible = [e for e in all_events if matches_type(e)]
    history = [e for e in eligible if matches_scope(e)]
    chosen = [e for e in history if start.isoformat() <= e['day'] <= end.isoformat()]
    length = (end - start).days + 1
    previous_end = start - timedelta(days=1)
    previous_start = start - timedelta(days=max(length, 1))
    previous = [e for e in history if previous_start.isoformat() <= e['day'] <= previous_end.isoformat()]
    summary = summarize(chosen)
    previous_summary = summarize(previous)
    range_comparison_complete = previous_start >= OBSERVATION_START and end <= cutoff
    stage_range = dict(start=start.isoformat(), end=end.isoformat(), label='选定观察日期',
                       partial=end > cutoff, summary=summary,
                       stages={name: summarize([e for e in chosen if e['stage'] == name]) for name in STAGES},
                       previous=dict(start=previous_start.isoformat(), end=previous_end.isoformat(),
                                     complete=range_comparison_complete,
                                     stages={name: summarize([e for e in previous if e['stage'] == name]) if range_comparison_complete else summarize([]) for name in STAGES}))
    denominator = [e for e in eligible if start.isoformat() <= e['day'] <= end.isoformat()]
    previous_denominator = [e for e in eligible if previous_start.isoformat() <= e['day'] <= previous_end.isoformat()]
    # Tags use the selected sector as reference; sector selection itself keeps the industry reference.
    if selected_tags and sector:
        denominator = [e for e in denominator if e['sector'] == sector]
        previous_denominator = [e for e in previous_denominator if e['sector'] == sector]
    summary['denominator'] = len(denominator)
    previous_summary['denominator'] = len(previous_denominator)
    periods = []
    for first, last, label, partial in period_ranges(start, end, grain) if start <= end else []:
        members = [e for e in history if first.isoformat() <= e['day'] <= last.isoformat()]
        reference = [e for e in eligible if first.isoformat() <= e['day'] <= last.isoformat()]
        if selected_tags and sector:
            reference = [e for e in reference if e['sector'] == sector]
        first_companies = {e['company'] for e in members if first.isoformat() <= global_first[e['company']] <= last.isoformat()}
        first_scope = {e['company'] for e in members if first.isoformat() <= scope_first[e['company']] <= last.isoformat()}
        total = summarize(members)
        # Tag matrices compare with the whole selected sector, including when no tags are selected.
        tag_reference = [e for e in reference if e['sector'] == sector] if sector else reference
        reference_total = total if len(tag_reference) == len(members) else summarize(tag_reference)
        prior = prior_period(first, last, grain, partial, cutoff)
        prior_members = [e for e in history if prior['start'] <= e['day'] <= prior['end']] if prior['complete'] else []
        periods.append(dict(start=first.isoformat(), end=last.isoformat(), label=label, partial=partial,
                            summary=total, denominator=len(reference), tag_denominator=len(tag_reference),
                            reference_amounts={key: reference_total[key] for key in ['exact', 'low', 'base', 'high', 'exact_count', 'estimated_count']},
                            sectors={s['id']: summarize([e for e in members if e['sector'] == s['id']]) for s in sectors},
                            stages={name: summarize([e for e in members if e['stage'] == name]) for name in STAGES},
                            previous=dict(**prior,
                                          stages={name: summarize([e for e in prior_members if e['stage'] == name]) for name in STAGES}),
                            tags={str(t['id']): len({e['id'] for e in members if t['id'] in e['tags']}) for t in tags},
                            first_companies=len(first_companies), first_in_scope=len(first_scope)))
    directions = []
    if sector:
        definitions = [t for t in tags if any(t['id'] in e['tags'] for e in chosen + previous)]
        for definition in definitions:
            current = [e for e in chosen if definition['id'] in e['tags']]
            before = [e for e in previous if definition['id'] in e['tags']]
            directions.append(dict(id=definition['id'], name=definition['name'], sector=sector,
                                   current=summarize(current), previous=summarize(before)))
        direction_denominators = (len(chosen), len(previous))
    else:
        for definition in sectors:
            directions.append(dict(**definition, sector=definition['id'],
                                   current=summarize([e for e in chosen if e['sector'] == definition['id']]),
                                   previous=summarize([e for e in previous if e['sector'] == definition['id']])))
        direction_denominators = (len(chosen), len(previous))
    for direction in directions:
        current_count, previous_count = direction_denominators
        direction['share_change'] = (100 * (direction['current']['events'] / current_count - direction['previous']['events'] / previous_count)
                                     if current_count and previous_count else None)
        direction['company_change'] = direction['current']['companies'] - direction['previous']['companies']
    institutions = {}
    for event in history:
        for investor, name in event['investors'].items():
            item = institutions.setdefault(investor, dict(id=investor, name=name, events=[], first=investor_first[investor],
                                                        first_in_scope=investor_scope_first[investor]))
            item['events'].append(event)
    institution_start = start
    institution_length = length
    if grain.startswith('rolling'):
        institution_length = int(grain[7:])
        institution_start = max(OBSERVATION_START, end - timedelta(days=institution_length - 1))
    institution_previous_end = institution_start - timedelta(days=1)
    institution_previous_start = institution_start - timedelta(days=max(1, institution_length))
    institution_end = end
    if institution_period in ('month', 'quarter'):
        anchor = min(end, date.fromisoformat(coverage['as_of'])) if coverage['as_of'] else end
        institution_start, institution_end, institution_previous_start, institution_previous_end = completed_periods(anchor, institution_period)
    institution_available = institution_start <= institution_end <= end and (institution_period == 'range' or start <= institution_start)
    institution_periods = [dict(start=first.isoformat(), end=last.isoformat(), label=label, partial=partial,
                                previous=prior_period(first, last, grain, partial, cutoff))
                          for first, last, label, partial in period_ranges(institution_start, institution_end, grain)] if institution_available else []
    current_window_events = [e for e in history if institution_available and institution_start.isoformat() <= e['day'] <= institution_end.isoformat()]
    previous_window_events = [e for e in history if institution_available and institution_previous_start.isoformat() <= e['day'] <= institution_previous_end.isoformat()]
    institution_window = dict(start=institution_start.isoformat(), end=institution_end.isoformat(),
                              previous_start=institution_previous_start.isoformat(),
                              previous_end=institution_previous_end.isoformat(),
                              available=institution_available, period=institution_period, periods=institution_periods,
                              comparison_complete=institution_available and institution_previous_start >= OBSERVATION_START,
                              summary=summarize(current_window_events), previous=summarize(previous_window_events))
    global_investor_counts = Counter(i for e in eligible if institution_available and institution_start.isoformat() <= e['day'] <= institution_end.isoformat() for i in e['investors'])
    previous_investor_counts = Counter(i for e in eligible if institution_previous_start.isoformat() <= e['day'] <= institution_previous_end.isoformat() for i in e['investors'])
    investor_rows = []
    for investor in institutions.values():
        members = [e for e in investor['events'] if institution_available and institution_start.isoformat() <= e['day'] <= institution_end.isoformat()]
        before = [e for e in investor['events'] if institution_available and institution_previous_start.isoformat() <= e['day'] <= institution_previous_end.isoformat()]
        prior_counts = [sum(p['previous']['start'] <= e['day'] <= p['previous']['end'] for e in investor['events']) if p['previous']['complete'] else None for p in institution_periods]
        if not members and not before and not any(prior_counts):
            continue
        counts = [sum(p['start'] <= e['day'] <= p['end'] for e in investor['events']) for p in periods]
        investor_rows.append(dict(id=investor['id'], name=investor['name'], first=investor['first'],
                                  first_in_scope=investor['first_in_scope'], count=len(members), previous=len(before),
                                  companies=len({e['company'] for e in members}), counts=counts,
                                  institution_counts=[sum(p['start'] <= e['day'] <= p['end'] for e in investor['events']) for p in institution_periods],
                                  institution_previous_counts=prior_counts,
                                  sectors=dict(Counter(e['sector'] or 'unassigned' for e in members)),
                                  stages=dict(Counter(e['stage'] for e in members)),
                                  previous_sectors=dict(Counter(e['sector'] or 'unassigned' for e in before)),
                                  previous_stages=dict(Counter(e['stage'] for e in before)),
                                  global_count=global_investor_counts[investor['id']],
                                  previous_global_count=previous_investor_counts[investor['id']],
                                  status='两期均有收录' if before and members else '仅对照期有收录' if not members else '仅本期有收录'))
    investor_rows.sort(key=lambda i: (-i['count'], -i['previous'], i['name']))
    serialized_events = []
    first_context_day = min(min((p['start'] for p in periods), default=start.isoformat()),
                            max(OBSERVATION_START, previous_start).isoformat() if range_comparison_complete else start.isoformat(),
                            max(OBSERVATION_START, institution_previous_start).isoformat(),
                            min((p['previous']['start'] for p in periods if p['previous']['complete']), default=start.isoformat()),
                            min((p['start'] for p in institution_periods), default=start.isoformat()),
                            min((p['previous']['start'] for p in institution_periods if p['previous']['complete']), default=start.isoformat()))
    context_events = [e for e in history if first_context_day <= e['day'] <= end.isoformat()]
    for event in context_events:
        sources = [dict(amount=s['amount'], origin=s['source_kind'], url=s.get('url'),
                        label=s['label'] if 'label' in s else f"{s['batch_name']} · {s['sheet']} · 第{s['line']}行")
                   for s in event['sources']]
        serialized_events.append(dict(id=event['id'], source_ids=event['source_ids'], company=event['company'],
                                      name=event['name'], day=event['day'], round=event['round'], sector=event['sector'],
                                      stage=event['stage'], trade_type=event['trade_type'], tags=event['tags'],
                                      amount=event['amount'], sources=sources,
                                      investors=[dict(id=i, name=n) for i, n in event['investors'].items()],
                                      first_seen=global_first[event['company']], first_in_scope=scope_first[event['company']],
                                      same_day_review=event['same_day_review'], status=event['status']))
    chosen_ids = {e['id'] for e in chosen}
    chosen_candidates = [group for group in unresolved if chosen_ids.intersection(group['events'])]
    chosen_merged = sum(len(e['source_ids']) - 1 for e in chosen)
    result = dict(start=start.isoformat(), end=end.isoformat(), today=today.isoformat(), coverage=coverage,
                  latest_event=max((e['day'] for e in all_events), default=None),
                  scope=dict(sector=sector, tags=list(selected_tags), tag_mode=tag_mode, grain=grain,
                             trade_type=trade_type, stage=stage, source=source, institution_period=institution_period),
                  sectors=sectors, tags=tags, stages=STAGES, trade_types=TRADE_TYPES,
                  summary=summary, previous=previous_summary,
                  comparison=dict(start=max(OBSERVATION_START, previous_start).isoformat(), end=previous_end.isoformat(),
                                  complete=previous_start >= OBSERVATION_START and end <= today),
                  periods=periods, stage_range=stage_range, directions=directions, institutions=investor_rows, institution_window=institution_window,
                  events=[e for e in serialized_events if e['day'] >= start.isoformat()], window_events=serialized_events,
                  quality=dict(raw_events=len(chosen) + chosen_merged, merged=chosen_merged,
                               same_day_groups=len(chosen_candidates), candidates=chosen_candidates,
                               history_merged=merged,
                               listing_components=sum('基石' in (e['round'] or '') for e in chosen),
                               unassigned=sum(e['sector'] is None for e in chosen),
                               basis='当前有效分类回算历史；自2025-01-01在库首见；事件按发生日期归期'),
                  amount_rules=data['rules'], fx=data['fx'])
    result['revision'] = hashlib.sha256(json.dumps(result, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]
    return result
