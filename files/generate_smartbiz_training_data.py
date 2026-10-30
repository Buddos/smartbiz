"""
SmartBiz AI: synthetic training data generator.

Usage:  python generate_smartbiz_training_data.py [seed] [output_dir] [businesses_per_type] [customers_and_suggestions]
Defaults give about 1000 rows per file. For about 10,000 rows per file use:
        python generate_smartbiz_training_data.py 42 ./data10k 10 10000
For about 1,000,000 rows per file (about 270 MB), build 4 shards of 250 businesses
per type and 250,000 customers/suggestions, then join them (last argument = shard 0 to 3):
        for k in 0 1 2 3; do python generate_smartbiz_training_data.py 42 shards/s$k 250 250000 $k; done
        (each shard has its own seed and ID range, so joined files have no duplicate IDs)
Each business gets its own size, price level, supplier lead time and cost base.
Change the seed to get a fresh, different sample with the same patterns.
This is SYNTHETIC data for building and testing the pipeline. Replace it with
real (consented, anonymised) business data as soon as you have it.
"""
import os
import sys
from datetime import date, timedelta

import numpy as np
import pandas as pd

SHARD = int(sys.argv[5]) if len(sys.argv) > 5 else 0      # for building very large sets in pieces
SEED = (int(sys.argv[1]) if len(sys.argv) > 1 else 42) + SHARD
OUT = sys.argv[2] if len(sys.argv) > 2 else '.'
BPT = int(sys.argv[3]) if len(sys.argv) > 3 else 1        # businesses per type
NROWS = int(sys.argv[4]) if len(sys.argv) > 4 else 1000   # customers and suggestions
os.makedirs(OUT, exist_ok=True)
rng = np.random.default_rng(SEED)
ID_OFFSET = SHARD * NROWS
BID_OFFSET = SHARD * 7 * BPT

START = date(2026, 3, 1)
DAYS = 143  # rows in daily file = 7 types x businesses per type x 143 days
HOLIDAYS = {date(2026, 4, 3), date(2026, 4, 6), date(2026, 5, 1), date(2026, 6, 1)}

# dow lists run Monday..Sunday
TYPES = {
    'retail':    dict(base=45, price=300,  cost=0.72, lead=3, cons=1.0,  basket=2.5, credit=0.08, staff=2, mins=0,   service=False, fixed=3000, gap=14, dow=[.85, .85, .90, 1.0, 1.15, 1.40, 1.10]),
    'food':      dict(base=90, price=250,  cost=0.38, lead=2, cons=1.0,  basket=1.8, credit=0.03, staff=4, mins=0,   service=False, fixed=6000, gap=7,  dow=[.90, .90, .95, 1.0, 1.20, 1.35, 1.20]),
    'barber':    dict(base=22, price=400,  cost=0.12, lead=7, cons=0.25, basket=1.0, credit=0.02, staff=3, mins=35,  service=True,  fixed=2500, gap=21, dow=[.70, .80, .85, .95, 1.25, 1.60, .90]),
    'salon':     dict(base=14, price=1500, cost=0.20, lead=7, cons=0.40, basket=1.0, credit=0.03, staff=3, mins=75,  service=True,  fixed=4000, gap=35, dow=[.60, .80, .90, 1.0, 1.30, 1.60, .80]),
    'field':     dict(base=5,  price=6000, cost=0.35, lead=5, cons=0.50, basket=1.0, credit=0.35, staff=3, mins=150, service=True,  fixed=3000, gap=60, dow=[1.1, 1.1, 1.1, 1.05, 1.0, .60, .10]),
    'clinic':    dict(base=26, price=1200, cost=0.30, lead=6, cons=1.0,  basket=1.0, credit=0.10, staff=4, mins=20,  service=True,  fixed=5000, gap=60, dow=[1.2, 1.1, 1.05, 1.0, 1.0, .70, .20]),
    'wholesale': dict(base=30, price=1800, cost=0.82, lead=4, cons=1.0,  basket=10,  credit=0.35, staff=3, mins=0,   service=False, fixed=8000, gap=10, dow=[1.1, 1.15, 1.10, 1.05, 1.10, .70, .10]),
}

# ---------------------------------------------------------------- businesses
BUSINESSES = []
for btype, c0 in TYPES.items():
    for k in range(BPT):
        c = dict(c0)
        if BPT > 1:  # make every business different
            c['base'] = max(2.0, c0['base'] * float(rng.lognormal(0, 0.3)))
            c['price'] = c0['price'] * float(rng.lognormal(0, 0.2))
            c['lead'] = int(np.clip(c0['lead'] + rng.integers(-1, 2), 1, 10))
            c['fixed'] = c0['fixed'] * float(rng.lognormal(0, 0.2))
        BUSINESSES.append((btype, c))
BIZ_IDS = {}
for i, (t, _) in enumerate(BUSINESSES, 1):
    BIZ_IDS.setdefault(t, []).append(f'B{BID_OFFSET + i:03d}')

# ---------------------------------------------------------------- daily metrics
CHUNK = 100_000
DAILY_PATH = os.path.join(OUT, 'smartbiz_daily_business_metrics.csv')
CUST_PATH = os.path.join(OUT, 'smartbiz_customer_churn.csv')
SUG_PATH = os.path.join(OUT, 'smartbiz_suggestion_outcomes.csv')
n_daily = 0


def flush_chunk(path, buf, first):
    # Write in pieces so a million rows never has to sit in memory at once.
    pd.DataFrame(buf).to_csv(path, mode='w' if first else 'a', header=first, index=False)


for bi, (btype, c) in enumerate(BUSINESSES, 1):
    bid = f'B{BID_OFFSET + bi:03d}'
    stock = c['base'] * c['cons'] * (c['lead'] + 6)
    pending = []  # list of (arrival_day_index, qty)
    debt = c['base'] * c['price'] * c['credit'] * 10
    trend = rng.uniform(-0.0005, 0.0015)
    promo_left = 0
    biz_rows = []
    for t in range(DAYS):
        d = START + timedelta(days=t)
        dow = d.weekday()
        stock += sum(q for a, q in pending if a <= t)
        pending = [(a, q) for a, q in pending if a > t]

        payday = int(d.day >= 28 or d.day <= 2)
        holiday = int(d in HOLIDAYS)
        if promo_left > 0:
            promo, promo_left = 1, promo_left - 1
        elif rng.random() < 0.04:
            promo, promo_left = 1, 2
        else:
            promo = 0
        rain = float(rng.gamma(0.6, 6)) if rng.random() < 0.30 else 0.0

        hol_mult = 1.15 if (holiday and not c['service'] and btype != 'wholesale') else (0.5 if holiday else 1.0)
        mean = (c['base'] * c['dow'][dow] * (1 + trend * t) * (1 + 0.18 * payday)
                * (1 + 0.25 * promo) * (1 - min(0.3, 0.006 * rain)) * hol_mult)
        demand = int(rng.poisson(mean * rng.gamma(30, 1 / 30)))

        if c['service']:
            bookings = demand
            p_ns = 0.08 + 0.04 * (dow == 0) + 0.002 * min(rain, 20)
            no_shows = int(rng.binomial(bookings, min(p_ns, 0.4)))
            served = bookings - no_shows
        else:
            bookings, no_shows, served = 0, 0, demand

        need = served * c['cons']
        if need > stock:
            units = int(stock / c['cons'])
            stockout = 1
        else:
            units, stockout = served, 0
        lost_units = served - units
        stock = max(0.0, stock - units * c['cons'])

        pending_qty = sum(q for _, q in pending)
        rp = c['base'] * c['cons'] * (c['lead'] + 0.5)
        if stock + pending_qty <= rp and not pending:
            qty = c['base'] * c['cons'] * (c['lead'] + 7)
            delay = int(rng.integers(1, 4)) if rng.random() < 0.25 else 0
            pending.append((t + c['lead'] + delay, qty))

        price_eff = c['price'] * (1 - 0.10 * promo)
        revenue = int(round(units * price_eff * rng.normal(1, 0.03)))
        cogs = int(round(units * c['price'] * c['cost'] * rng.normal(1, 0.02)))
        margin = round((revenue - cogs) / revenue * 100, 1) if revenue > 0 else 0.0

        transactions = max(1, int(round(units / c['basket']))) if units > 0 else 0
        new_c = int(rng.binomial(transactions, 0.12 + 0.10 * promo)) if transactions else 0
        ret_c = transactions - new_c

        credit_sales = int(round(revenue * c['credit'] * rng.uniform(0.6, 1.4)))
        cash_sales = revenue - credit_sales
        collected = int(round(debt * min(0.25, rng.uniform(0.02, 0.08) * (1 + 0.5 * payday))))
        debt = int(round(debt + credit_sales - collected))

        exp = c['fixed'] * rng.normal(1, 0.05)
        anomaly = int(rng.random() < 0.03)
        if anomaly:
            exp *= rng.uniform(2.0, 3.5)
        expenses = int(round(exp))

        cash_expected = cash_sales + collected
        if rng.random() < 0.08:
            diff = int(round(rng.choice([-1, 1], p=[0.7, 0.3]) * rng.uniform(50, 600)))
        else:
            diff = 0
        staff = c['staff'] + int(dow in (4, 5))
        idle = int(max(0, staff * 480 - units * c['mins'] + rng.normal(0, 30))) if c['service'] else 0

        biz_rows.append(dict(
            date=d.isoformat(), business_id=bid, business_type=btype, day_of_week=dow,
            is_payday_window=payday, is_public_holiday=holiday, promo_active=promo,
            rain_mm=round(rain, 1), bookings=bookings, no_shows=no_shows,
            transactions=transactions, units_sold=units, lost_units=lost_units,
            revenue=revenue, cost_of_goods=cogs, gross_margin_pct=margin,
            new_customers=new_c, returning_customers=ret_c,
            credit_sales=credit_sales, debt_collected=collected, debt_outstanding=debt,
            expenses=expenses, expense_anomaly_flag=anomaly,
            cash_expected=cash_expected, cash_counted=cash_expected + diff, cash_diff=diff,
            stock_end=round(stock, 1), supplier_lead_days=c['lead'], stockout_flag=stockout,
            staff_on_duty=staff, idle_staff_minutes=idle,
        ))

    # labels that look forward in time (blank where the future is unknown)
    for i, r in enumerate(biz_rows):
        r['next_day_units'] = biz_rows[i + 1]['units_sold'] if i + 1 < len(biz_rows) else ''
        if i + 7 < len(biz_rows):
            r['stockout_next_7d'] = int(any(x['stockout_flag'] for x in biz_rows[i + 1:i + 8]))
        else:
            r['stockout_next_7d'] = ''
    flush_chunk(DAILY_PATH, biz_rows, bi == 1)
    n_daily += len(biz_rows)

# ---------------------------------------------------------------- customers (churn)
types_list = list(TYPES)
cust, c_first = [], True
for i in range(1, NROWS + 1):
    if len(cust) >= CHUNK:
        flush_chunk(CUST_PATH, cust, c_first)
        cust, c_first = [], False
    btype = str(rng.choice(types_list, p=[.2, .2, .15, .15, .1, .1, .1]))
    c = TYPES[btype]
    gap = max(2.0, float(rng.gamma(6, c['gap'] / 6)))
    tenure = int(rng.integers(20, 900))
    visits = int(rng.poisson(90 / gap))
    since = float(rng.gamma(2, gap / 2 * rng.uniform(0.6, 1.6)))
    avg_spend = float(rng.gamma(4, c['price'] * max(1.0, c['basket']) / 4))
    trend_pct = float(rng.normal(0, 15))
    late = int(rng.poisson(0.4 if c['credit'] < 0.1 else 1.0))
    noshow = int(rng.poisson(0.5)) if c['service'] else 0
    optout = int(rng.random() < 0.08)
    ratio = since / gap
    has_credit = rng.random() < min(0.8, c['credit'] * 2.5)
    balance = int(round(rng.gamma(2, avg_spend * 0.5))) if has_credit else 0
    logit = (-2.6 + 1.2 * min(ratio, 4) + 0.45 * late + 0.35 * noshow
             - 0.025 * trend_pct - 0.0015 * tenure)
    churned = int(rng.random() < 1 / (1 + np.exp(-logit)))
    cust.append(dict(
        customer_id=f'C{ID_OFFSET + i:04d}', business_type=btype, tenure_days=tenure,
        visits_90d=visits, avg_gap_days=round(gap, 1), days_since_last_visit=int(round(since)),
        overdue_ratio=round(ratio, 2), avg_spend=int(round(avg_spend)),
        spend_trend_pct=round(trend_pct, 1), credit_balance=balance,
        late_payments_90d=late, no_shows_90d=noshow, opted_out_sms=optout,
        churned_next_30d=churned,
    ))
flush_chunk(CUST_PATH, cust, c_first)

# ---------------------------------------------------------------- suggestion outcomes
# skill_id: (kind, default_mode, risk, base_approval, applicable business types)
ALL = list(TYPES)
SKILLS = {
    'K2':  ('order',        'Propose', 'medium', .70, ALL),
    'C1':  ('reminder',     'Propose', 'low',    .75, ['retail', 'field', 'wholesale', 'barber', 'salon', 'clinic']),
    'C3':  ('message',      'Propose', 'medium', .55, ['barber', 'salon', 'clinic', 'retail', 'food', 'field']),
    'K4':  ('price_change', 'Propose', 'high',   .45, ['retail', 'food', 'salon', 'wholesale']),
    'K5':  ('price_change', 'Propose', 'high',   .40, ['retail', 'food', 'salon', 'wholesale']),
    'M2':  ('alert',        'Tell',    'low',    .65, ALL),
    'R3':  ('categorize',   'Do',      'low',    .85, ALL),
    'R4':  ('match',        'Do',      'low',    .80, ALL),
    'U2':  ('review',       'Tell',    'low',    .60, ALL),
    'C9':  ('campaign',     'Propose', 'medium', .50, ['barber', 'salon', 'clinic', 'retail', 'food']),
    'P1':  ('roster',       'Propose', 'medium', .50, ['food', 'barber', 'salon', 'clinic']),
    'C6':  ('message',      'Propose', 'medium', .45, ['barber', 'salon', 'clinic', 'food']),
    'K6':  ('count',        'Ask',     'low',    .55, ['retail', 'food', 'salon', 'wholesale']),
    'M6':  ('commission',   'Do',      'low',    .90, ['barber', 'salon', 'retail', 'food']),
}
OUTCOMES = ['approved', 'edited', 'undone', 'dismissed', 'ignored']
skill_ids = list(SKILLS)
sug, s_first = [], True
for i in range(1, NROWS + 1):
    if len(sug) >= CHUNK:
        flush_chunk(SUG_PATH, sug, s_first)
        sug, s_first = [], False
    sid = str(rng.choice(skill_ids))
    kind, mode, risk, base, types_ok = SKILLS[sid]
    btype = str(rng.choice(types_ok))
    trust = int(rng.choice([0, 1, 2, 3], p=[.4, .3, .2, .1]))
    if mode == 'Do' and trust < 2:
        mode = 'Propose'  # the engine does not act alone until trust is earned
    ratio = float(rng.uniform(0.3, 0.9))
    conf = float(np.clip(1 - ratio + rng.normal(0, 0.05), 0.5, 0.95))
    impact = int(round(rng.lognormal(7.5, 0.9)))
    urgency = float(rng.uniform(0.2, 1.0))
    day = START + timedelta(days=int(rng.integers(0, DAYS)))
    hour = int(rng.integers(6, 21))
    a = float(np.clip(base + 0.5 * (conf - 0.7) + 0.03 * trust - (0.10 if hour >= 20 or hour < 7 else 0), 0.05, 0.95))
    p_undone = 0.05 if mode == 'Do' else 0.0
    p_edited = 0.12 * a if mode in ('Propose', 'Ask') else 0.0
    p_app = a - p_edited
    rest = max(0.0, 1 - p_app - p_edited - p_undone)
    probs = np.array([p_app, p_edited, p_undone, rest * 0.45, rest * 0.55])
    outcome = OUTCOMES[int(rng.choice(5, p=probs / probs.sum()))]
    benefit = int(round(impact * rng.uniform(0.3, 1.3))) if outcome in ('approved', 'edited') else 0
    if outcome in ('approved', 'edited'):
        thumbs = 'up' if rng.random() < 0.85 else 'down'
    elif outcome in ('undone', 'dismissed'):
        thumbs = 'down' if rng.random() < 0.6 else ''
    else:
        thumbs = ''
    resp = round(float(rng.exponential(6)), 1) if outcome != 'ignored' else ''
    sug.append(dict(
        suggestion_id=f'S{ID_OFFSET + i:04d}', date=day.isoformat(), hour_sent=hour,
        business_id=str(rng.choice(BIZ_IDS[btype])), business_type=btype, skill_id=sid, kind=kind,
        output_mode=mode, risk=risk, trust_level=trust,
        model_vs_baseline_error_ratio=round(ratio, 2), confidence=round(conf, 2),
        urgency=round(urgency, 2), expected_impact=impact,
        owner_outcome=outcome, realized_benefit=benefit, feedback=thumbs,
        hours_to_respond=resp,
    ))
flush_chunk(SUG_PATH, sug, s_first)

# ---------------------------------------------------------------- data dictionary
D = 'smartbiz_daily_business_metrics.csv'
C = 'smartbiz_customer_churn.csv'
S = 'smartbiz_suggestion_outcomes.csv'
dd = [
    (D, 'date', 'Calendar day (ISO format)'),
    (D, 'business_id', 'Business code; several businesses per type when generated at scale'),
    (D, 'business_type', 'retail, food, barber, salon, field, clinic, wholesale'),
    (D, 'day_of_week', '0 = Monday ... 6 = Sunday'),
    (D, 'is_payday_window', '1 if day of month is 28 or later, or 2 or earlier'),
    (D, 'is_public_holiday', '1 on a public holiday'),
    (D, 'promo_active', '1 if a promotion ran (10% discount, demand up)'),
    (D, 'rain_mm', 'Rainfall that day; heavy rain lowers demand'),
    (D, 'bookings', 'Appointments booked (service types only, else 0)'),
    (D, 'no_shows', 'Booked clients who did not arrive'),
    (D, 'transactions', 'Number of sales or visits'),
    (D, 'units_sold', 'Items sold or services performed'),
    (D, 'lost_units', 'Demand missed because stock ran out'),
    (D, 'revenue', 'Sales value in local currency units'),
    (D, 'cost_of_goods', 'Direct cost of what was sold'),
    (D, 'gross_margin_pct', '(revenue - cost) / revenue x 100'),
    (D, 'new_customers', 'First-time customers'),
    (D, 'returning_customers', 'Repeat customers'),
    (D, 'credit_sales', 'Part of revenue sold on credit'),
    (D, 'debt_collected', 'Customer debt paid that day'),
    (D, 'debt_outstanding', 'Customer debt still owed at day end'),
    (D, 'expenses', 'Operating expenses that day'),
    (D, 'expense_anomaly_flag', 'LABEL: 1 if the day had an unusually large expense'),
    (D, 'cash_expected', 'Cash the books say should be in the till'),
    (D, 'cash_counted', 'Cash actually counted at close'),
    (D, 'cash_diff', 'counted minus expected (LABEL for end-of-day mismatches)'),
    (D, 'stock_end', 'Stock on hand at day end'),
    (D, 'supplier_lead_days', 'Days a supplier order takes to arrive'),
    (D, 'stockout_flag', '1 if demand could not be fully met'),
    (D, 'staff_on_duty', 'Staff working that day'),
    (D, 'idle_staff_minutes', 'Unused staff time (service types only)'),
    (D, 'next_day_units', 'LABEL: units sold the next day (blank on last day)'),
    (D, 'stockout_next_7d', 'LABEL: 1 if any stock-out in the next 7 days (blank on last 7 days)'),
    (C, 'customer_id', 'Anonymous customer code'),
    (C, 'business_type', 'Type of business the customer buys from'),
    (C, 'tenure_days', 'Days since first visit'),
    (C, 'visits_90d', 'Visits in the last 90 days'),
    (C, 'avg_gap_days', 'Usual days between visits'),
    (C, 'days_since_last_visit', 'Days since the most recent visit'),
    (C, 'overdue_ratio', 'days_since_last_visit / avg_gap_days'),
    (C, 'avg_spend', 'Average spend per visit'),
    (C, 'spend_trend_pct', 'Recent spend change vs earlier, percent'),
    (C, 'credit_balance', 'Amount currently owed (0 if none)'),
    (C, 'late_payments_90d', 'Late payments in the last 90 days'),
    (C, 'no_shows_90d', 'Missed bookings in the last 90 days'),
    (C, 'opted_out_sms', '1 if the customer opted out of messages'),
    (C, 'churned_next_30d', 'LABEL: 1 if the customer did not return in the next 30 days'),
    (S, 'suggestion_id', 'Unique suggestion code'),
    (S, 'date', 'Day the suggestion was shown'),
    (S, 'hour_sent', 'Hour of day shown (6 to 20)'),
    (S, 'business_id', 'Business that received it'),
    (S, 'business_type', 'Type of that business'),
    (S, 'skill_id', 'Catalog function ID, e.g. K2 restock drafter'),
    (S, 'kind', 'order, reminder, message, price_change, alert, categorize, match, review, campaign, roster, count, commission'),
    (S, 'output_mode', 'Do, Propose, Tell, or Ask (Do only after trust is earned)'),
    (S, 'risk', 'low, medium, or high'),
    (S, 'trust_level', 'Trust ladder level for that skill, 0 to 3'),
    (S, 'model_vs_baseline_error_ratio', 'Trust gate result; below 1 beats the baseline'),
    (S, 'confidence', 'Confidence score, 0.5 to 0.95'),
    (S, 'urgency', 'Urgency score, 0 to 1'),
    (S, 'expected_impact', 'Estimated money gained or protected'),
    (S, 'owner_outcome', 'LABEL: approved, edited, undone, dismissed, or ignored'),
    (S, 'realized_benefit', 'Benefit after approval or edit (0 otherwise)'),
    (S, 'feedback', 'Thumbs up or down, blank if none'),
    (S, 'hours_to_respond', 'Hours until the owner acted (blank if ignored)'),
]
pd.DataFrame(dd, columns=['file', 'column', 'description']).to_csv(
    os.path.join(OUT, 'smartbiz_data_dictionary.csv'), index=False)

print('daily rows:', n_daily, '| customers:', NROWS, '| suggestions:', NROWS)
