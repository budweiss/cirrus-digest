"""Deterministic, dated annual earnings valuation. No recommendations or network."""
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json


def at(value):
    d = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    return d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d.astimezone(timezone.utc)


def annual_eps(company, facts, observed):
    if int(facts.get('cik', -1)) != int(company['cik']):
        raise ValueError('valuation_identity_mismatch')
    today = at(observed).date()
    rows = facts.get('facts', {}).get('us-gaap', {}).get('EarningsPerShareDiluted', {}).get('units', {}).get('USD/shares', [])
    eligible = []
    for r in rows:
        try:
            start, end, filed = (at(r[k]).date() for k in ('start', 'end', 'filed'))
            value = Decimal(str(r['val']))
            if (r.get('form') not in ('10-K', '10-K/A', '20-F', '20-F/A') or
                    not 330 <= (end-start).days+1 <= 380 or not end <= filed <= today or
                    (today-end).days > 450 or not value.is_finite() or isinstance(r['val'], bool) or
                    not r.get('accn')):
                continue
            eligible.append((end, filed, r))
        except (ValueError, KeyError, InvalidOperation):
            continue
    if not eligible:
        raise ValueError('recent_annual_diluted_eps_unavailable')
    end, filed, row = max(eligible, key=lambda x: (x[0], x[1]))
    peers = [x[2] for x in eligible if x[:2] == (end, filed)]
    if len({str(Decimal(str(x['val']))) for x in peers}) != 1:
        raise ValueError('conflicting_annual_eps')
    if Decimal(str(row['val'])) <= 0:
        raise ValueError('positive_annual_eps_unavailable')
    return {k: row[k] for k in ('start', 'end', 'filed', 'accn', 'form')} | {
        'eps': str(Decimal(str(row['val']))), 'tag': 'EarningsPerShareDiluted',
        'url': 'https://data.sec.gov/api/xbrl/companyfacts/CIK'+str(company['cik']).zfill(10)+'.json'}


def calculate(inputs, quote, observed):
    now = at(observed)
    if (not quote or quote.get('currency') != 'USD' or not quote.get('fresh_for_research') or
            not quote.get('split_history_verified')):
        raise ValueError('valuation_quote_or_split_history_unavailable')
    stamp = at(quote['quoted_at'])
    if not -5 <= (now-stamp).total_seconds() <= 4*86400:
        raise ValueError('valuation_quote_stale')
    if (now.date()-at(inputs['end']).date()).days > 450 or at(inputs['filed']) > now:
        raise ValueError('valuation_earnings_stale_or_future')
    if any(at(x) >= at(inputs['filed']) for x in quote.get('split_dates', [])):
        raise ValueError('valuation_split_basis_unresolved')
    price, eps = Decimal(str(quote['price'])), Decimal(inputs['eps'])
    if not price.is_finite() or not eps.is_finite() or price <= 0 or eps <= 0:
        raise ValueError('valuation_positive_inputs_required')
    return dict(inputs, price=str(price), quote_at=quote['quoted_at'], quote_url=quote['url'],
                observed_at=observed, annual_pe=str((price/eps).quantize(Decimal('.01'))),
                annual_earnings_yield_percent=str((eps/price*100).quantize(Decimal('.01'))),
                basis='price divided by last reported annual GAAP diluted EPS; not trailing-twelve-month or forward earnings')


def text(value):
    return ('Calculated valuation evidence, not a fair-value estimate or buy recommendation. '
            'Annual GAAP diluted EPS for '+value['start']+' through '+value['end']+' was USD '+value['eps']+
            ' per share; filed '+value['filed']+' in '+value['form']+' accession '+value['accn']+'. '
            'Source: '+value['url']+'. '
            'Price observation USD '+value['price']+' at '+value['quote_at']+'; source '+value['quote_url']+'. '
            'Price / annual EPS = '+value['annual_pe']+'; annual EPS / price = '+value['annual_earnings_yield_percent']+
            ' percent. These are last-reported-year multiples, not TTM, forecasts, peer comparisons or proof of cheapness. '
            'Review subsequent business changes before deciding; execution requires a separate fresh quote.')


def from_documents(docs, quote, observed):
    for doc in docs:
        if doc.get('kind') == 'valuation_analysis':
            try:
                value = calculate(doc['valuation_inputs'], quote, observed)
                return value
            except (ValueError, KeyError, TypeError, InvalidOperation):
                continue
    return None
