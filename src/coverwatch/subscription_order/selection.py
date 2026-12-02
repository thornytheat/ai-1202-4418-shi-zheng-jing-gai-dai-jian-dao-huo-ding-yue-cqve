from collections import Counter
from dataclasses import replace
from itertools import groupby
from math import log1p

from ..experiments.contracts import CURRENT
from .contracts import SubscriptionOrderDecision, SubscriptionOrderLine


def ordered(cover_candidates, penalty):
    return sorted(cover_candidates, key=lambda item: (*penalty(item), -item.match.relevance, item.stock_reference))


def allocate(cover_candidates, limit, amount, reason):
    remaining = amount
    accepted = []
    for cover_candidate in cover_candidates:
        allocated = min(remaining, cover_candidate.entry.in_stock)
        if allocated > 0:
            accepted.append(SubscriptionOrderLine(cover_candidate, allocated, reason))
            remaining -= allocated
        if remaining == 0 or len(accepted) == limit:
            break
    return tuple(accepted), remaining


def placed(borough_records, limit, quantity, why):
    return tuple(SubscriptionOrderLine(item, quantity, why) for item in borough_records[:limit])


def diversify(borough_records, limit, per_group, attribute, penalty):
    remaining = list(borough_records)
    used = Counter()
    restock_notice_issued = []
    while remaining and len(restock_notice_issued) < limit:
        valid = [item for item in remaining if used[getattr(item.entry, attribute)] < per_group]
        if not valid:
            break
        choice = min(valid, key=lambda c: (*penalty(c, used[getattr(c.entry, attribute)]),
                                           -c.match.relevance, c.stock_reference))
        used[getattr(choice.entry, attribute)] += 1
        remaining.remove(choice)
        restock_notice_issued.append(choice)
    return restock_notice_issued, dict(used)


def plan(cover_candidates, view, settings):
    if not cover_candidates:
        return SubscriptionOrderDecision(reasons={'no_candidates': 1})
    return decide(cover_candidates, view, settings)


def current_penalty(item):
    # 现行排序：到货小时数升序（越快越好），再比库存与供应商等级。
    return (item.feature.value, -item.entry.in_stock, -item.entry.supplier_grade)


def quality_penalty(item):
    return (-item.entry.supplier_grade, item.feature.value, -item.entry.in_stock)


def relevance_order(cover_candidates):
    return sorted(cover_candidates,
                  key=lambda item: (-item.match.relevance, item.feature.value,
                                    -item.entry.in_stock, -item.entry.supplier_grade,
                                    item.stock_reference))


def diversified_order(pending, control, limit):
    attribute = control.get('attribute') or 'stock_district'
    per_group = control.get('per_group')
    if type(per_group) is not int or per_group <= 0:
        per_group = 1
    chosen, _used = diversify(pending, limit, per_group, attribute,
                              lambda candidate, _count: current_penalty(candidate))
    return chosen


def rank_candidates(pending, control, limit):
    strategy = str(control.get('strategy') or CURRENT).strip().lower().replace('-', '_').replace(' ', '_')
    if strategy in ('diversified', 'diversify', 'diversity', 'balanced', 'group_diversified',
                    'round_robin', '分组均衡', '分散'):
        return diversified_order(pending, control, limit)
    if strategy in ('quality', 'grade', 'supplier_grade', 'quality_first', '质量优先'):
        return ordered(pending, quality_penalty)[:limit]
    if strategy in ('relevance', 'relevance_first', 'bm25', 'score_first', '相关优先'):
        return relevance_order(pending)[:limit]
    # The default and every unknown/legacy strategy keep the production order,
    # including the relevance and identifier stable tie-breaks.
    return ordered(pending, current_penalty)[:limit]


def routing_snapshot(control, limited, notification_key):
    """Build the immutable routing block stored on the receipt and the log.

    The block is copied onto each later sign-off action, so statistics can
    attribute a late sign-off to the rule version that issued the notice.
    """
    control = control or {}
    version = control.get('version') or control.get('rule_version') or CURRENT
    variant = control.get('variant') or (CURRENT if version == CURRENT else 'trial')
    group = control.get('group') or control.get('cohort') or (
        CURRENT if variant == CURRENT else f'trial-{version}')
    strategy = control.get('strategy') or (CURRENT if variant == CURRENT else 'diversified')
    notices = [{'position': position,
                'identifier': candidate.stock_reference,
                'notice_key': notification_key(candidate)}
               for position, candidate in enumerate(limited)]
    return {
        'name': control.get('name') or control.get('campaign'),
        'campaign': control.get('campaign') or control.get('name'),
        'group': group,
        'cohort': group,
        'variant': variant,
        'version': version,
        'rule_version': version,
        'strategy': strategy,
        'salt': control.get('salt'),
        'bucket': control.get('bucket'),
        'subscriber': control.get('subscriber'),
        'principal': control.get('principal'),
        'request_id': control.get('request_id'),
        'at': control.get('at'),
        'effective_at': control.get('effective_at'),
        'notices': notices,
    }


def decide(cover_candidates, view, settings):
    acknowledged = {stockbook_row['item_id'] for stockbook_row in view.events if stockbook_row['kind'] == 'acknowledge'}
    def notification_key(item):
        return item.stock_reference + '@' + str(item.entry.stocked_since)

    pending = [item for item in cover_candidates if notification_key(item) not in acknowledged]
    control = view.control or {}
    limited = rank_candidates(pending, control, view.limit)
    delivery_keys = {item.stock_reference: notification_key(item) for item in limited}
    routing = routing_snapshot(control, limited, notification_key)
    return SubscriptionOrderDecision(placed(limited, view.limit, 1, 'subscriber_has_not_received_notice'),
                    'arrival_notice_ready' if limited else 'subscriber_up_to_date',
                    reasons={'already_received': len(cover_candidates) - len(pending)},
                    details={'delivery_keys': delivery_keys, 'routing': routing})


def explain(plan, cover_candidates, view):
    arriving = {line.candidate.stock_reference:line.candidate.feature.value for line in plan.lines}
    used = len({item['item_id'] for item in view.events})
    return {'earliest_notice_hours':min(arriving.values(),default=None),'current_arrivals_by_source':arriving,
            'subscription_acknowledgments':used,'eligible_span_mm':view.demand.frame_span_mm}
