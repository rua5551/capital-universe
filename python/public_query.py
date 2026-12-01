"""Serve the public site's read-only queries from an exported dataset."""
from datetime import date
from functools import cache
import json
from pathlib import Path

from capital_analysis import OBSERVATION_START, STAGES, TRADE_TYPES, analyze_events
from capital_fx import beijing_today
from sky_data import graph_from_data


@cache
def dataset(kind):
    data = json.loads(Path(__file__).with_name(f'{kind}.json').read_text(encoding='utf-8'))
    if kind == 'graph':
        for key in ('sources', 'investors', 'tags', 'company_tags'):
            data[key] = {int(identifier): row for identifier, row in data[key].items()}
    else:
        for event in data['events']:
            event['investors'] = {int(identifier): name for identifier, name in event['investors'].items()}
    return data


def query(route, parameters):
    options = json.loads(parameters)
    today = beijing_today()
    try:
        data = dataset(route)
        default_end = data['coverage']['as_of'] if route == 'analysis' else None
        start = date.fromisoformat(options.get('start') or OBSERVATION_START.isoformat())
        end = date.fromisoformat(options.get('end') or default_end or today.isoformat())
        if start > end:
            raise ValueError('开始日期不能晚于结束日期')
        if route == 'graph':
            payload = graph_from_data(data, start.isoformat(), end.isoformat())
        else:
            if start < OBSERVATION_START or start > today:
                raise ValueError('日期需从2025-01-01起，开始日期不得晚于结束日期或今天')
            stage, trade = options.get('stage'), options.get('trade_type')
            if (stage and stage not in STAGES) or (trade and trade not in TRADE_TYPES):
                raise ValueError('融资阶段或交易类型无效')
            tags = sorted({int(value) for value in options.get('tags', '').split(',') if value})
            payload = analyze_events(data, start, end, options.get('sector'), tags,
                                     options.get('tag_mode', 'AND'), options.get('grain', 'quarter'),
                                     trade, stage, options.get('source'), options.get('institution_period', 'range'))
    except ValueError as error:
        return json.dumps(dict(status=422, payload=dict(detail=str(error))), ensure_ascii=False)
    return json.dumps(dict(status=200, payload=payload), ensure_ascii=False)
