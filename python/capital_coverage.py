"""Dataset dates are independent of upload time and research filters."""
import calendar
import json
from datetime import date, timedelta

from capital_fx import beijing_today


def workbook_dates(rows):
    from ingestion import day_of

    events, declared = [], set()
    for _, _, raw, _ in rows:
        record = json.loads(raw)
        for key in ('融资时间', '数据截至日', '覆盖截至日', '数据截止日期', '统计截止日'):
            try:
                value = day_of(record.get(key))
                value = date.fromisoformat(value).isoformat()
            except (ValueError, TypeError, AttributeError):
                continue
            if key == '融资时间':
                events.append(value)
            else:
                declared.add(value)
    latest = max(events, default=None)
    explicit = next(iter(declared)) if len(declared) == 1 else None
    return dict(latest_event=latest, suggested_end=explicit or latest,
                basis='文件截止日期' if explicit else '文件最新融资日期（待确认）')


def coverage_status(db):
    today = beijing_today().isoformat()
    batch = db.execute("""SELECT MAX(coverage_end) FROM batches
        WHERE status='applied' AND data_scope='research' AND coverage_end<=?""", (today,)).fetchone()[0]
    collected = db.execute("""SELECT MAX(end) FROM collection_jobs
        WHERE status='complete' AND source='https://vc.pedaily.cn/invest/f2844' AND end<=?""", (today,)).fetchone()[0]
    latest = db.execute('SELECT MAX(day) FROM research_events WHERE day<=?', (today,)).fetchone()[0]
    confirmed = max(filter(None, (batch, collected)), default=None)
    return dict(as_of=confirmed or latest, latest_event=latest, confirmed=bool(confirmed),
                basis='已确认导入截止日' if batch and batch == confirmed else '已完成采集区间' if collected and collected == confirmed else '最新已录事件日（覆盖待确认）')


def completed_periods(anchor, kind):
    """Most recent complete calendar period and its preceding calendar period."""
    month = (anchor.month - 1) // 3 * 3 + 1 if kind == 'quarter' else anchor.month
    first = date(anchor.year, month, 1)
    end_month = month + 2 if kind == 'quarter' else month
    last = date(anchor.year, end_month, calendar.monthrange(anchor.year, end_month)[1])
    if last > anchor:
        anchor = first - timedelta(days=1)
        month = (anchor.month - 1) // 3 * 3 + 1 if kind == 'quarter' else anchor.month
        first = date(anchor.year, month, 1)
        last = anchor
    previous_end = first - timedelta(days=1)
    previous_month = (previous_end.month - 1) // 3 * 3 + 1 if kind == 'quarter' else previous_end.month
    return first, last, date(previous_end.year, previous_month, 1), previous_end
