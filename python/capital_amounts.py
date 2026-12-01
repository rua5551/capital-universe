"""Traceable capital-analysis amounts; original source records stay intact."""
import bisect
import json
import re
import unicodedata
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RULES_PATH = ROOT / 'data' / 'capital_amount_rules.json'
FX_PATH = ROOT / 'data' / 'capital_fx_rates.json'
CURRENCIES = {'人民币': 'CNY', '美元': 'USD', '美金': 'USD', '港元': 'HKD',
              '港币': 'HKD', '欧元': 'EUR', '韩元': 'KRW', '日元': 'JPY'}


def load_rules():
    return json.loads(RULES_PATH.read_text(encoding='utf-8'))


def number_value(text):
    """Read Arabic amounts and Chinese magnitudes, including 一千亿."""
    units = {'十': 10, '百': 100, '千': 1000, '万': 10000, '亿': 100000000}
    match = re.fullmatch(r'(\d+(?:\.\d+)?)(十亿|千万|百万|十万|亿|万|千|百|十)?', text)
    if match:
        scale = {'十亿': 10**9, '千万': 10**7, '百万': 10**6, '十万': 10**5}
        return Decimal(match[1]) * scale.get(match[2], units.get(match[2], 1))
    digits = dict(zip('零一二三四五六七八九两', [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 2]))
    if not text or any(c not in digits and c not in units for c in text):
        return None
    total = section = number = 0
    for char in text:
        if char in digits:
            number = digits[char]
        elif units[char] < 10000:
            section += (number or 1) * units[char]
            number = 0
        else:
            section = (section + number or 1) * units[char]
            number = 0
            if char == '亿':
                total += section
                section = 0
    return Decimal(total + section + number)


def parse_amount(text, currency_hint=None, rules=None):
    rules = rules or load_rules()
    value = re.sub(r'[\s,，]', '', unicodedata.normalize('NFKC', text or ''))
    if not value or any(word in value for word in ['未披露', '不详', '未知', '暂无']):
        return {'kind': 'unknown', 'currency': None}
    currency = currency_hint
    for label, code in CURRENCIES.items():
        if label in value:
            currency = code
            value = value.replace(label, '')
    for code in ['CNY', 'USD', 'HKD', 'EUR', 'KRW', 'JPY']:
        if code in value.upper():
            currency = code
            value = re.sub(code, '', value, flags=re.I)
    if not currency and '元' in value:
        currency = 'CNY'
    value = value.replace('元', '')
    if not currency:
        return {'kind': 'currency_missing', 'currency': None}
    kind = 'exact'
    for prefix, candidate in [('数', 'several'), ('近', 'near'), ('约', 'about'),
                              ('超过', 'above'), ('超', 'above'), ('过', 'above')]:
        if value.startswith(prefix):
            kind = candidate
            value = value[len(prefix):]
            break
    if value.endswith('以上'):
        kind, value = 'above', value[:-2]
    if value.endswith('级'):
        kind, value = 'order', value[:-1]
    if kind == 'exact' and re.fullmatch(r'[十百千万亿]+', value):
        kind = 'order'
    number = number_value(value)
    if number is None or number <= 0:
        return {'kind': 'unparsed', 'currency': currency}
    if kind == 'exact':
        return dict(kind=kind, currency=currency, low=number, base=number, high=number, upper=number)
    factors = rules['estimates'][kind]['factors']
    low, base, high = [number * Decimal(str(factor)) for factor in factors]
    return dict(kind=kind, currency=currency, low=low, base=base, high=high,
                upper=None if kind == 'above' else high,
                assumption=rules['estimates'][kind]['label'])


class ExchangeRates:
    def __init__(self, payload=None):
        if payload is None:
            try:
                payload = json.loads(FX_PATH.read_text(encoding='utf-8')) if FX_PATH.exists() else {}
            except (OSError, ValueError):
                payload = {'refresh_error': '本地汇率缓存暂不可读，需重新获取官方历史汇率'}
        self.payload = payload
        self.rates = payload.get('rates', {})
        self.days = sorted(self.rates)

    def lookup(self, currency, day):
        if currency == 'CNY':
            return Decimal(1), None
        index = bisect.bisect_right(self.days, day) - 1
        if index < 0:
            return None, None
        rate_day = self.days[index]
        if (date.fromisoformat(day) - date.fromisoformat(rate_day)).days > 10:
            return None, None
        value = self.rates[rate_day].get(currency)
        return (Decimal(str(value)), rate_day) if value is not None else (None, None)

    def summary(self):
        return {key: value for key, value in self.payload.items() if key != 'rates'}


def resolve_amount(sources, day, fx, rules=None):
    rules = rules or load_rules()
    parsed, exact = [], {}
    for source in sources:
        override = rules['currency_confirmations'].get(str(source['event']), {})
        if override.get('company') != source.get('company_name'):
            override = {}
        amount = parse_amount(source.get('amount'), override.get('currency') or source.get('currency'), rules)
        if source.get('exact') and source.get('currency'):
            try:
                value = Decimal(source['exact'])
                if value.is_finite() and value > 0:
                    amount = dict(kind='exact', currency=source['currency'], low=value,
                                  base=value, high=value, upper=value)
            except InvalidOperation:
                pass
        if 'base' in amount:
            parsed.append(amount)
            if amount['kind'] == 'exact':
                exact[(amount['currency'], amount['base'])] = amount
    empty = dict(kind='unknown', exact=None, low=None, base=None, high=None, upper=None, fx=[])
    if len(exact) > 1:
        return dict(empty, kind='conflict')
    choices = list(exact.values()) or parsed
    if not choices:
        kinds = [parse_amount(s.get('amount'), s.get('currency'), rules)['kind'] for s in sources]
        kind = 'unknown' if all(k == 'unknown' for k in kinds) else 'unparsed'
        return dict(empty, kind=kind)
    if len({item['currency'] for item in choices}) > 1:
        return dict(empty, kind='conflict')
    rate, rate_day = fx.lookup(choices[0]['currency'], day)
    if rate is None:
        return dict(empty, kind='fx_missing')
    # Intersect estimated ranges; an explicit exact source has priority over estimated wording.
    low = max(item['low'] for item in choices)
    uppers = [item['upper'] for item in choices if item['upper'] is not None]
    upper = min(uppers) if uppers else None
    if upper is not None and low > upper:
        return dict(empty, kind='conflict')
    chosen = choices[0]
    base = max(low, chosen['base'])
    high = max(low, chosen['high'])
    if upper is not None:
        base, high = min(base, upper), min(high, upper)
    scale = rate / Decimal(10000)
    precise = bool(exact)
    result = dict(kind='exact' if precise else 'estimated',
                  exact=float(base * scale) if precise else None,
                  low=float(low * scale), base=float(base * scale), high=float(high * scale),
                  upper=float(upper * scale) if upper is not None else None,
                  assumption=chosen.get('assumption'), fx=[])
    if rate_day:
        result['fx'] = [dict(currency=chosen['currency'], day=rate_day, rate=str(rate))]
    return result
