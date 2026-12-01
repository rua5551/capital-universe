"""Official historical RMB middle rates, cached independently of the business DB."""
import io
import json
import os
import re
import threading
import tempfile
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from html import unescape
from pathlib import Path

from capital_amounts import FX_PATH, ExchangeRates

QUERY_URL = 'https://www.safe.gov.cn/AppStructured/hlw/RMBQuery.do'
ARCHIVE_URL = 'https://www.safe.gov.cn/safe/file/file/20260106/0f147e5357eb4c12a6406fc575cc21e8.xlsx'
LOCK = threading.Lock()
LAST_ATTEMPT = None


def beijing_today():
    return datetime.now(timezone(timedelta(hours=8))).date()


def normalize_row(row):
    # SAFE quotes USD/EUR/JPY/HKD as RMB per 100 foreign units; KRW as foreign units per RMB100.
    result = {}
    for currency, column in [('USD', 1), ('EUR', 2), ('JPY', 3), ('HKD', 4)]:
        if row[column]:
            result[currency] = str(Decimal(str(row[column])) / 100)
    if row[15]:
        result['KRW'] = str(Decimal(100) / Decimal(str(row[15])))
    return result


def refresh_fx(force=False):
    import httpx
    from openpyxl import load_workbook

    global LAST_ATTEMPT
    today = beijing_today().isoformat()
    with LOCK:
        current = ExchangeRates()
        if not force and (current.payload.get('checked_on') == today or LAST_ATTEMPT == today):
            return current
        LAST_ATTEMPT = today
        try:
            rates = dict(current.rates)
            with httpx.Client(timeout=12, follow_redirects=True) as client:
                if not any(day.startswith('2025-') for day in rates):
                    response = client.get(ARCHIVE_URL)
                    response.raise_for_status()
                    workbook = load_workbook(io.BytesIO(response.content), read_only=True, data_only=True)
                    try:
                        for row in workbook.active.iter_rows(min_row=2, values_only=True):
                            day = str(row[0])
                            if day >= '2024-12-01' and re.fullmatch(r'\d{4}-\d\d-\d\d', day):
                                rates[day] = normalize_row(row)
                    finally:
                        workbook.close()
                response = client.get(QUERY_URL, params=dict(startDate='2026-01-01', endDate=today, queryYN='true'))
                response.raise_for_status()
                fetched = {}
                for tr in re.findall(r'<tr[^>]*>(.*?)</tr>', response.text, re.S | re.I):
                    cells = [unescape(re.sub('<[^>]+>', '', cell)).strip()
                             for cell in re.findall(r'<td[^>]*>(.*?)</td>', tr, re.S | re.I)]
                    if len(cells) >= 16 and re.fullmatch(r'\d{4}-\d\d-\d\d', cells[0]):
                        fetched[cells[0]] = normalize_row(cells)
                if not fetched:
                    raise ValueError('外汇局查询未返回可识别的历史汇率')
                rates.update(fetched)
            payload = dict(checked_on=today, latest=max(rates), earliest=min(rates),
                           source='国家外汇管理局 / 中国外汇交易中心人民币汇率中间价',
                           urls=[QUERY_URL, ARCHIVE_URL],
                           convention='事件日中间价；非报价日取此前最近报价，最多回溯10天。金额折合人民币万元。',
                           rates=rates)
            FX_PATH.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=FX_PATH.parent,
                                             prefix='capital-fx-', suffix='.tmp', delete=False) as handle:
                temporary = Path(handle.name)
                json.dump(payload, handle, ensure_ascii=False)
            try:
                os.replace(temporary, FX_PATH)
            finally:
                temporary.unlink(missing_ok=True)
            return ExchangeRates(payload)
        except (httpx.HTTPError, OSError, ValueError, ArithmeticError) as exc:
            current.payload['refresh_error'] = str(exc)
            return current


if __name__ == '__main__':
    fx = refresh_fx(force=True)
    print(json.dumps(fx.summary(), ensure_ascii=False, indent=2))
