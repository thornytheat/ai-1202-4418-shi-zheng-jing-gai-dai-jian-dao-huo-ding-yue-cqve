"""Ordering-trial service: adjudicate routing, log issued notices, tally.

The service is the ``desk.experiments`` seam wired into ``RestockDesk``.  Its
three runtime entry points are the ones the desk calls:

* :meth:`update` publishes a new ``experiments`` edition (start, change or
  stop a trial with optimistic generation checks);
* :meth:`assignment` rules which group/version a subscription uses at the
  decision's business time;
* :meth:`log_display` persists one row per emitted notice line carrying the
  routing snapshot, which is the source of the send statistics and of
  send-time attribution for later sign-offs.

Statistics combine the issuance ledger with the idempotent ``actions``
sign-off ledger.  Sign-off retries (same action id) never create a second
action row, and retries carrying a new action id are de-duplicated by the
distinct notification key when tallied.
"""

from collections import defaultdict

from ..storage import Problem, whole
from .contracts import (
    CURRENT,
    ExperimentProgram,
    select_arm,
    stable_bucket,
)


def baseline_control(stock_request, subscriber, at, principal=None):
    return {
        'enabled': False,
        'campaign': None,
        'name': None,
        'state': None,
        'group': CURRENT,
        'cohort': CURRENT,
        'variant': CURRENT,
        'version': CURRENT,
        'rule_version': CURRENT,
        'strategy': CURRENT,
        'weight': 100,
        'bucket': None,
        'salt': None,
        'subscriber': subscriber,
        'principal': principal,
        'at': at,
        'effective_at': 0,
        'request_id': stock_request.get('request_id') if isinstance(stock_request, dict) else None,
        'hint': stock_request.get('experiment') if isinstance(stock_request, dict) else None,
    }


def control_for(program, arm, bucket, subscriber, stock_request, principal, at):
    return {
        'enabled': True,
        'campaign': program.campaign,
        # ``name``/``variant`` are the keys the feedback ledger copies onto a
        # sign-off action; keep the canonical and legacy spellings in sync.
        'name': program.campaign,
        'state': program.state,
        'group': arm.group,
        'cohort': arm.group,
        'variant': arm.variant,
        'version': arm.version,
        'rule_version': arm.version,
        'strategy': arm.strategy,
        'per_group': arm.per_group,
        'attribute': arm.attribute,
        'weight': arm.weight,
        'bucket': bucket,
        'salt': arm.salt or program.salt,
        'modulus': program.modulus,
        'subscriber': subscriber,
        'principal': principal,
        'at': at,
        'effective_at': arm.opens,
        'request_id': stock_request.get('request_id') if isinstance(stock_request, dict) else None,
        'hint': stock_request.get('experiment') if isinstance(stock_request, dict) else None,
    }


class OrderingExperiments:
    """Adjudicates ordering versions and reports group/version performance."""

    def __init__(self, settings=None):
        self.settings = settings or {}

    # ------------------------------------------------------------------ admin
    def update(self, journal, restock_notice_form):
        program = ExperimentProgram.read(restock_notice_form)
        expected = restock_notice_form.get('expected_generation', 0)
        expected_generation = whole(expected, 'expected_generation', low=0)
        edition = journal.append('experiments', expected_generation, program.effective_at,
                                 program.document())
        return {
            'edition': edition.marker,
            'campaign': program.campaign,
            'state': program.state,
            'groups': [arm.describe() for arm in program.arms],
            'versions': tuple(sorted({arm.version for arm in program.arms})),
            'generation': edition.generation,
        }

    def program_at(self, journal, at):
        edition = journal.edition('experiments', at=at)
        if edition.generation == 0 or not edition.value:
            return None
        return ExperimentProgram.read(edition.value)

    def current(self, journal, at=None):
        """Return the head (or time-visible) program with its edition marker."""
        edition = journal.edition('experiments', at=at) if at is not None else journal.edition('experiments')
        if edition.generation == 0 or not edition.value:
            return None
        program = ExperimentProgram.read(edition.value)
        return {'edition': edition.marker, 'program': program.document()}

    # ------------------------------------------------------------- adjudication
    def assignment(self, journal, stock_request, demand, at, now=None):
        principal = getattr(demand, 'actor', None) or 'reader'
        subject = stock_request.get('subject') if isinstance(stock_request, dict) else None
        subscriber = f'{principal}:{subject or ""}'
        baseline = baseline_control(stock_request, subscriber, at, principal)
        try:
            program = self.program_at(journal, at)
        except Problem:
            # A malformed historical edition must never break the read path;
            # fall back to the production ordering.  Administrative publishes
            # validate strictly before reaching the ledger.
            return baseline
        if program is None or not program.running:
            return baseline
        hint = stock_request.get('experiment') if isinstance(stock_request, dict) else None
        arm, bucket = select_arm(program, subscriber, demand, at, hint)
        if arm is None:
            return baseline
        return control_for(program, arm, bucket, subscriber, stock_request, principal, at)

    # ------------------------------------------------------------- issuance log
    def log_display(self, journal, control, routing, now, principal=None):
        routing = routing or {}
        notices = routing.get('notices') or ()
        actor = principal or control.get('principal') or routing.get('principal') or 'reader'
        request_id = control.get('request_id') or routing.get('request_id')
        campaign = control.get('campaign') or routing.get('campaign')
        group = control.get('group') or routing.get('group') or CURRENT
        variant = control.get('variant') or routing.get('variant') or CURRENT
        version = control.get('version') or routing.get('version') or CURRENT
        strategy = control.get('strategy') or routing.get('strategy') or CURRENT
        subscriber = control.get('subscriber') or routing.get('subscriber')
        bucket = control.get('bucket')
        recorded = 0
        for notice in notices:
            notice_key = notice.get('notice_key')
            identifier = notice.get('identifier')
            if not notice_key or not identifier:
                continue
            journal.sql.execute(
                'INSERT OR IGNORE INTO ordering_notice '
                '(principal,request_id,notice_key,identifier,position,campaign,'
                'assignment_group,variant,rule_version,strategy,subscriber,bucket,'
                'issued_at,as_of) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (actor, request_id, notice_key, identifier, int(notice.get('position', 0)),
                 campaign, group, variant, version, strategy, subscriber, bucket,
                 now, control.get('at')))
            recorded += 1
        return {'recorded': recorded, 'notices': len(notices),
                'campaign': campaign, 'group': group, 'version': version}

    # --------------------------------------------------------------- statistics
    def stats(self, journal, campaign=None, group=None, version=None, variant=None,
              since=None, until=None):
        sent_rows = self._sent_rows(journal, campaign, group, version, since, until)
        signed_rows = self._signed_rows(journal, campaign, group, version, variant, since, until)
        merged = {}
        for row in sent_rows + signed_rows:
            key = (row['campaign'], row['group'], row['version'])
            bucket = merged.setdefault(key, {
                'campaign': row['campaign'], 'group': row['group'],
                'variant': row['variant'], 'version': row['version'],
                'sent': 0, 'distinct_notices': 0, 'signed': 0})
            bucket['sent'] += row.get('sent', 0)
            bucket['distinct_notices'] = max(bucket['distinct_notices'], row.get('distinct_notices', 0))
            bucket['signed'] += row.get('signed', 0)
        rows = []
        for (campaign_name, group_name, version_name), item in sorted(
                merged.items(), key=lambda kv: (kv[0][0] or '', kv[0][1], kv[0][2])):
            sent = item['sent']
            signed = item['signed']
            rate = round(signed / sent, 6) if sent else None
            rows.append(self._row_document(campaign_name, group_name, item['variant'],
                                            version_name, sent, signed, rate,
                                            item['distinct_notices']))
        by_group = defaultdict(lambda: {'sent': 0, 'signed': 0})
        by_version = defaultdict(lambda: {'sent': 0, 'signed': 0})
        for row in rows:
            by_group[row['group']]['sent'] += row['sent']
            by_group[row['group']]['signed'] += row['signed']
            by_version[row['version']]['sent'] += row['sent']
            by_version[row['version']]['signed'] += row['signed']
        totals_sent = sum(row['sent'] for row in rows)
        totals_signed = sum(row['signed'] for row in rows)
        totals = {
            'sent': totals_sent,
            'notices_sent': totals_sent,
            'issued': totals_sent,
            'signed': totals_signed,
            'signoffs': totals_signed,
            'sign_rate': round(totals_signed / totals_sent, 6) if totals_sent else None,
        }
        return {
            'rows': rows,
            'groups': rows,
            'cross_tab': rows,
            'by_group': {name: dict(values, sign_rate=(round(values['signed'] / values['sent'], 6)
                                                      if values['sent'] else None))
                        for name, values in sorted(by_group.items())},
            'by_version': {name: dict(values, sign_rate=(round(values['signed'] / values['sent'], 6)
                                                         if values['sent'] else None))
                           for name, values in sorted(by_version.items())},
            'totals': totals,
            'filters': {'campaign': campaign, 'group': group, 'version': version,
                        'variant': variant, 'since': since, 'until': until},
        }

    statistics = stats
    report = stats
    metrics = stats

    def _sent_rows(self, journal, campaign, group, version, since, until):
        clauses, params = [], []
        if campaign is not None:
            clauses.append('campaign=?')
            params.append(campaign)
        if group is not None:
            clauses.append('assignment_group=?')
            params.append(group)
        if version is not None:
            clauses.append('rule_version=?')
            params.append(version)
        if since is not None:
            clauses.append('issued_at>=?')
            params.append(whole(since, 'since'))
        if until is not None:
            clauses.append('issued_at<=?')
            params.append(whole(until, 'until'))
        where = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''
        result = journal.sql.execute(
            'SELECT COALESCE(campaign, \'\') AS campaign, assignment_group AS grp, variant, '
            'rule_version AS ver, COUNT(*) AS sent, COUNT(DISTINCT notice_key) AS distinct_keys '
            f'FROM ordering_notice{where} GROUP BY campaign, assignment_group, rule_version',
            params).fetchall()
        return [{'campaign': row['campaign'], 'group': row['grp'], 'variant': row['variant'],
                 'version': row['ver'], 'sent': row['sent'], 'distinct_notices': row['distinct_keys'],
                 'signed': 0} for row in result]

    def _signed_rows(self, journal, campaign, group, version, variant, since, until):
        clauses = ["kind='acknowledge'"]
        params = []
        if campaign is not None:
            clauses.append("COALESCE(json_extract(extra,'$.campaign'),'')=?")
            params.append(campaign)
        if group is not None:
            clauses.append("COALESCE(json_extract(extra,'$.group'),'current')=?")
            params.append(group)
        if version is not None:
            clauses.append("COALESCE(json_extract(extra,'$.version'),'current')=?")
            params.append(version)
        if variant is not None:
            clauses.append("COALESCE(json_extract(extra,'$.variant'),'current')=?")
            params.append(variant)
        if since is not None:
            clauses.append('happened>=?')
            params.append(whole(since, 'since'))
        if until is not None:
            clauses.append('happened<=?')
            params.append(whole(until, 'until'))
        result = journal.sql.execute(
            'SELECT COALESCE(json_extract(extra,\'$.campaign\'),\'\') AS campaign, '
            "COALESCE(json_extract(extra,'$.group'),'current') AS grp, "
            "COALESCE(json_extract(extra,'$.variant'),'current') AS variant, "
            "COALESCE(json_extract(extra,'$.version'),'current') AS ver, "
            'COUNT(DISTINCT item_id) AS signed '
            'FROM actions WHERE ' + ' AND '.join(clauses) +
            ' GROUP BY campaign, grp, ver', params).fetchall()
        return [{'campaign': row['campaign'], 'group': row['grp'], 'variant': row['variant'],
                 'version': row['ver'], 'sent': 0, 'distinct_notices': 0,
                 'signed': row['signed']} for row in result]

    @staticmethod
    def _row_document(campaign, group, variant, version, sent, signed, rate, distinct_notices):
        return {
            'campaign': campaign or None,
            'group': group,
            'cohort': group,
            'assignment_group': group,
            'variant': variant,
            'version': version,
            'rule_version': version,
            'sent': sent,
            'notices_sent': sent,
            'issued': sent,
            'notice_count': sent,
            'distinct_notices': distinct_notices or sent,
            'signed': signed,
            'signoffs': signed,
            'signed_count': signed,
            'sign_count': signed,
            'sign_rate': rate,
            'conversion': rate,
        }


# Compatibility aliases for callers that imported the service under a
# different conventional name.
OrderingExperimentService = OrderingExperiments
ExperimentService = OrderingExperiments
ExperimentLedger = OrderingExperiments
OrderingExperiment = OrderingExperiments
