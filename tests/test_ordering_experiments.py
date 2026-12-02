"""M8 排序试行：现行/试行排序裁定、通知版本快照与分组版本统计。

Covers the business contract from the task:

* the subscription service adjudicates which group/ordering-version a
  subscription uses and when (deterministic hash split, explicit hint,
  half-open arm windows, stop falls back to current);
* a notice carries the rule version that emitted it; a late sign-off after a
  rule change is attributed to that send-time version and old receipts stay
  actionable;
* sign-off retries (same action id, or a new action id for the same notice)
  never inflate the sign-off counts;
* issuance and sign-off counts are queryable by group and version through the
  desk API, the HTTP routes and the CLI.
"""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import unittest

from coverwatch.desk import RestockDesk
from coverwatch.fixtures import load_scenario, load_settings, stage_initial
from coverwatch.server import ROOT_ROUTE, Service
from coverwatch.storage import Problem
from coverwatch.stock_notices.contracts import StockNoticesEntry
from coverwatch.road_specs.contracts import RoadSpecsDemand
from coverwatch.cover_aliases.contracts import CoverAliasesInquiry
from coverwatch.cover_aliases.service import token_values
from coverwatch.arrival_feed.contracts import ArrivalFeedFeature
from coverwatch.replacement_search.contracts import ReplacementSearchMatch
from coverwatch.subscription_order.contracts import (
    SubscriptionOrderCandidate,
    SubscriptionOrderDecisionInput,
)
from coverwatch.subscription_order.selection import plan


T0 = 1780001000
T1 = 1780001200
T2_EFF = 1780001900
T2 = 1780002000
T3 = 1780003000


def program_v1():
    return {
        'expected_generation': 0, 'effective_at': T0, 'campaign': 'order-trial',
        'salt': 'order-trial-salt', 'modulus': 100,
        'groups': [
            {'group': 'control', 'variant': 'current', 'version': 'current',
             'strategy': 'current', 'weight': 50, 'opens': T0},
            {'group': 'trial', 'variant': 'trial', 'version': 'trial-v1',
             'strategy': 'quality', 'weight': 50, 'opens': T0},
        ],
    }


def program_v2():
    return {
        'expected_generation': 1, 'effective_at': T2_EFF, 'campaign': 'order-trial',
        'salt': 'order-trial-salt', 'modulus': 100,
        'groups': [
            {'group': 'control', 'variant': 'current', 'version': 'current',
             'strategy': 'current', 'weight': 50, 'opens': T2_EFF},
            {'group': 'trial', 'variant': 'trial', 'version': 'trial-v2',
             'strategy': 'diversified', 'attribute': 'category', 'per_group': 2,
             'weight': 50, 'opens': T2_EFF},
        ],
    }


@contextmanager
def running(desk):
    with Service(('127.0.0.1', 0), desk, 'terminal-operator', {'staff': 'staff-roster-demo'}) as service:
        thread = Thread(target=service.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            yield 'http://127.0.0.1:' + str(service.server_port)
        finally:
            service.shutdown()
            thread.join(timeout=2)


def ask(site, route, body=None, token=None):
    headers = {'Content-Type': 'application/json'}
    if token is not None:
        headers['Authorization'] = 'Bearer ' + token
    data = json.dumps(body).encode() if body is not None else None
    request = Request(site + route, data=data, headers=headers)
    try:
        with urlopen(request, timeout=5) as result:
            return result.status, json.load(result)
    except HTTPError as error:
        with error:
            return error.code, json.load(error)


class ExperimentDeskCase(unittest.TestCase):
    def setUp(self):
        self.sample = load_scenario()
        self.settings = load_settings()
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.db = Path(self.folder.name) / 'ordering-experiment.sqlite3'
        self.now = T1
        self.desk = RestockDesk(self.db, self.settings, lambda: self.now)
        self.assertTrue(stage_initial(self.desk, self.sample))

    def publish(self, document):
        return self.desk.manage('experiment', document)

    def search(self, request_id, at=T1, subject='keeper', hint=None, actor='reader', **overrides):
        self.now = at
        body = dict(self.sample['query'])
        body.update(request_id=request_id, subject=subject, at=at)
        if hint is not None:
            body['experiment'] = hint
        body.update(overrides)
        return self.desk.search(body, actor)

    def feedback(self, request_id, action_id, item_id, kind='acknowledge', note=None, actor='reader'):
        body = {'request_id': request_id, 'action_id': action_id, 'item_id': item_id, 'kind': kind}
        if note is not None:
            body['note'] = note
        self.now = T3 if action_id.startswith('late') else self.now
        return self.desk.feedback(actor, body)

    def stats_row(self, stats, group, version):
        matches = [row for row in stats['rows']
                   if row['group'] == group and row['version'] == version]
        self.assertEqual(len(matches), 1, (group, version, stats['rows']))
        return matches[0]


class TestAdjudication(ExperimentDeskCase):
    def test_without_program_every_subscription_uses_current_ordering(self):
        result = self.search('baseline-look', at=T1, subject='baseline-keeper')
        routing = result['details']['routing']
        self.assertEqual(routing['group'], 'current')
        self.assertEqual(routing['variant'], 'current')
        self.assertEqual(routing['version'], 'current')
        self.assertEqual(routing['strategy'], 'current')
        self.assertIsNone(routing['name'])
        self.assertEqual([n['identifier'] for n in routing['notices']],
                         [line['identifier'] for line in result['arrival_notices']])
        stats = self.desk.experiment_stats()
        row = self.stats_row(stats, 'current', 'current')
        self.assertEqual(row['sent'], len(result['arrival_notices']))
        self.assertEqual(row['signed'], 0)

    def test_hash_adjudication_is_deterministic_and_covers_both_groups(self):
        self.publish(program_v1())
        assignments = {}
        for index in range(60):
            subject = f'hash-keeper-{index}'
            result = self.search(f'hash-{index}', at=T1, subject=subject)
            routing = result['details']['routing']
            assignments[subject] = (routing['group'], routing['version'])
        self.assertEqual({group for group, _ in assignments.values()}, {'control', 'trial'})
        self.assertGreaterEqual(sum(1 for group, _ in assignments.values() if group == 'trial'), 10)
        self.assertGreaterEqual(sum(1 for group, _ in assignments.values() if group == 'control'), 10)
        # Same subscription under the same edition is ruled identically on a
        # fresh request (and the pure adjudicator is stable too).
        for index in range(0, 60, 7):
            subject = f'hash-keeper-{index}'
            repeat = self.search(f'hash-repeat-{index}', at=T1, subject=subject)
            self.assertEqual((repeat['details']['routing']['group'],
                             repeat['details']['routing']['version']), assignments[subject])
        with self.desk.ledger.transaction() as tx:
            program = self.desk.experiments.program_at(tx, T1)
            demand = RoadSpecsDemand.read({'amount': 1}, 'reader')
            from coverwatch.experiments.contracts import select_arm
            for index in range(10):
                subject = f'reader:hash-keeper-{index}'
                first = select_arm(program, subject, demand, T1)
                second = select_arm(program, subject, demand, T1)
                self.assertEqual((first[0].group, first[1]), (second[0].group, second[1]))

    def test_query_hint_selects_a_named_group_or_version(self):
        self.publish(program_v1())
        control = self.search('hint-control', at=T1, hint='control')
        self.assertEqual(control['details']['routing']['version'], 'current')
        trial_by_version = self.search('hint-v1', at=T1, hint='trial-v1')
        self.assertEqual(trial_by_version['details']['routing']['group'], 'trial')
        self.assertEqual(trial_by_version['details']['routing']['version'], 'trial-v1')
        trial_by_group = self.search('hint-group', at=T1, hint='trial')
        self.assertEqual(trial_by_group['details']['routing']['version'], 'trial-v1')

    def test_arm_windows_are_half_open_at_switch_boundary(self):
        document = {
            'expected_generation': 0, 'effective_at': T0, 'campaign': 'window-trial',
            'salt': 'window-salt', 'modulus': 100,
            'groups': [
                {'group': 'old-rule', 'variant': 'trial', 'version': 'trial-v1',
                 'strategy': 'quality', 'weight': 100, 'opens': T1, 'closes': T2},
                {'group': 'new-rule', 'variant': 'trial', 'version': 'trial-v2',
                 'strategy': 'quality', 'weight': 100, 'opens': T2},
            ],
        }
        self.publish(document)
        before = self.search('boundary-before', at=T2 - 1)
        self.assertEqual(before['details']['routing']['version'], 'trial-v1')
        at_boundary = self.search('boundary-at', at=T2)
        self.assertEqual(at_boundary['details']['routing']['version'], 'trial-v2')

    def test_stopping_trial_returns_new_notices_to_current(self):
        self.publish(program_v1())
        trial = self.search('before-stop', at=T1, hint='trial-v1')
        self.assertEqual(trial['details']['routing']['version'], 'trial-v1')
        self.publish({'expected_generation': 1, 'effective_at': T2, 'campaign': 'order-trial',
                      'state': 'stopped'})
        after = self.search('after-stop', at=T2)
        routing = after['details']['routing']
        self.assertEqual(routing['group'], 'current')
        self.assertEqual(routing['version'], 'current')
        self.assertEqual(routing['strategy'], 'current')
        stats = self.desk.experiment_stats()
        self.stats_row(stats, 'trial', 'trial-v1')  # historical sample stays queryable
        stopped_current = self.stats_row(stats, 'current', 'current')
        self.assertGreaterEqual(stopped_current['sent'], len(after['arrival_notices']))

    def test_invalid_program_is_rejected(self):
        with self.assertRaises(Problem) as raised:
            self.publish({'expected_generation': 0, 'effective_at': T0, 'state': 'bogus'})
        self.assertEqual(raised.exception.code, 'invalid_experiment_state')
        with self.assertRaises(Problem) as raised:
            self.publish({'expected_generation': 0, 'effective_at': T0,
                          'groups': [{'group': 'x', 'version': 'v', 'attribute': 'mystery'}]})
        self.assertEqual(raised.exception.code, 'unknown_group_attribute')


class TestSignoffAttributionAndStats(ExperimentDeskCase):
    def test_late_signoff_after_rule_change_keeps_send_time_version_and_dedupes(self):
        self.publish(program_v1())
        old = self.search('notice-old-v1', at=T1, subject='keeper-sign', hint='trial-v1')
        old_routing = old['details']['routing']
        self.assertEqual(old_routing['version'], 'trial-v1')
        self.assertEqual([line['identifier'] for line in old['arrival_notices']],
                         ['restock-north', 'restock-central', 'restock-west'])
        old_item = old['arrival_notices'][0]['identifier']
        old_key = old['details']['delivery_keys'][old_item]
        self.assertEqual(old_key, 'restock-north@1780000000')

        # The trial rule changes mid-flight: a brand-new edition (trial-v2).
        self.publish(program_v2())

        # New notices immediately flow to the new rule; the new rule gets a
        # full sample on its first requests (no ramp or waiting period).
        new = self.search('notice-new-v2', at=T2, subject='keeper-new', hint='trial-v2')
        self.assertEqual(new['details']['routing']['version'], 'trial-v2')
        self.assertEqual([line['identifier'] for line in new['arrival_notices']],
                         ['restock-central', 'restock-north', 'restock-west'])
        new_item = new['arrival_notices'][-1]['identifier']
        self.assertEqual(new_item, 'restock-west')
        self.feedback('notice-new-v2', 'sign-v2', new_item)

        # Warehouse staff still hold the old notice: its receipt is readable and
        # a late sign-off is accepted even though the experiment edition moved.
        self.now = T3
        read_back = self.desk.receipt('reader', 'notice-old-v1')
        self.assertEqual(read_back['details']['routing']['version'], 'trial-v1')
        late = self.feedback('notice-old-v1', 'late-sign-1', old_item)
        self.assertFalse(late['duplicate'])
        # Same sign-off retried with the same action id is an idempotent replay.
        replay = self.feedback('notice-old-v1', 'late-sign-1', old_item)
        self.assertTrue(replay['duplicate'])
        # A retry carrying a fresh action id for the SAME notification is a
        # second action row but must not add a second signed notification.
        retry_new_action = self.feedback('notice-old-v1', 'late-sign-1-retry', old_item)
        self.assertFalse(retry_new_action['duplicate'])

        stats = self.desk.experiment_stats()
        v1 = self.stats_row(stats, 'trial', 'trial-v1')
        v2 = self.stats_row(stats, 'trial', 'trial-v2')
        self.assertEqual(v1['sent'], 3)
        self.assertEqual(v1['signed'], 1)  # distinct notification key, not 3 actions
        self.assertEqual(v2['sent'], 3)
        self.assertEqual(v2['signed'], 1)
        self.assertEqual(stats['totals']['sent'], 6)
        self.assertEqual(stats['totals']['signed'], 2)

        # The action ledger carries the send-time routing snapshot per record.
        with self.desk.ledger.transaction() as tx:
            extra = {row['action_id']: json.loads(row['extra'])
                     for row in tx.sql.execute('SELECT action_id, extra FROM actions')}
        self.assertEqual(extra['late-sign-1']['group'], 'trial')
        self.assertEqual(extra['late-sign-1']['version'], 'trial-v1')
        self.assertEqual(extra['late-sign-1-retry']['version'], 'trial-v1')
        self.assertEqual(extra['sign-v2']['version'], 'trial-v2')
        # The same notification key was signed through three action rows but is
        # counted once inside its version group.
        with self.desk.ledger.transaction() as tx:
            distinct = tx.sql.execute(
                "SELECT COUNT(DISTINCT item_id) AS n FROM actions "
                "WHERE kind='acknowledge' AND json_extract(extra,'$.version')='trial-v1'").fetchone()['n']
        self.assertEqual(distinct, 1)

        # Filters narrow the cross-tab.
        only_v1 = self.desk.experiment_stats(version='trial-v1')
        self.assertEqual([row['version'] for row in only_v1['rows']], ['trial-v1'])
        missing = self.desk.experiment_stats(campaign='never-run')
        self.assertEqual(missing['rows'], [])
        self.assertEqual(missing['totals']['sent'], 0)

    def test_signoff_through_reader_principal_is_scoped_and_counted(self):
        self.publish(program_v1())
        old = self.search('notice-other-actor', at=T1, subject='keeper-actor', hint='trial-v1',
                          actor='staff')
        item = old['arrival_notices'][1]['identifier']
        self.desk.feedback('staff', {'request_id': 'notice-other-actor', 'action_id': 'staff-sign',
                                    'item_id': item, 'kind': 'acknowledge'})
        stats = self.desk.experiment_stats()
        row = self.stats_row(stats, 'trial', 'trial-v1')
        self.assertEqual(row['signed'], 1)
        # Another principal cannot read the staff receipt.
        with self.assertRaises(Problem) as raised:
            self.desk.receipt('reader', 'notice-other-actor')
        self.assertEqual(raised.exception.code, 'receipt_missing')


class TestOrderingStrategies(unittest.TestCase):
    def setUp(self):
        scenario = load_scenario()
        rows = scenario['catalog']['changes'][:3]
        self.candidates = tuple(
            SubscriptionOrderCandidate(
                StockNoticesEntry.read(row), ReplacementSearchMatch(row['identifier'], (), 0.17, 0.85),
                ArrivalFeedFeature(value, 'live', 0, None))
            for row, value in zip(rows, (8, 2, 6)))
        first = scenario['query']
        terms = token_values('检修井盖')
        self.view = SubscriptionOrderDecisionInput(
            CoverAliasesInquiry('检修井盖', terms, (), (), (), (), {}),
            RoadSpecsDemand.read(first, 'reader'), first['at'], first['limit'],
            first['subject'], first['request_id'], (), {})
        self.settings = load_settings()

    def ids(self, control):
        result = plan(self.candidates, self.view.__class__(
            self.view.query, self.view.demand, self.view.at, self.view.limit,
            self.view.subject, self.view.as_of_receipt, self.view.events, control), self.settings)
        return [line.candidate.stock_reference for line in result.lines], result.details['routing']

    def test_current_order_uses_eta_then_stock_then_grade(self):
        ids, routing = self.ids({})
        self.assertEqual(ids, ['restock-central', 'restock-west', 'restock-north'])
        self.assertEqual(routing['version'], 'current')

    def test_trial_quality_order_puts_supplier_grade_first(self):
        ids, routing = self.ids({'strategy': 'quality', 'variant': 'trial', 'version': 'trial-quality'})
        self.assertEqual(ids, ['restock-north', 'restock-central', 'restock-west'])
        self.assertEqual(routing['version'], 'trial-quality')

    def test_trial_diversified_order_caps_groups(self):
        ids, routing = self.ids({'strategy': 'diversified', 'attribute': 'stock_district',
                                 'per_group': 1, 'variant': 'trial', 'version': 'trial-diverse'})
        self.assertEqual(ids, ['restock-central', 'restock-west'])
        districts = [c.entry.stock_district for c in self.candidates
                     if c.stock_reference in ids]
        self.assertEqual(len(districts), len(set(districts)))
        self.assertEqual(routing['strategy'], 'diversified')
        self.assertEqual([n['identifier'] for n in routing['notices']], ids)


class TestExperimentHttpAndCli(ExperimentDeskCase):
    def test_http_admin_publish_stats_and_reader_routes(self):
        with running(self.desk) as site:
            status, _ = ask(site, '/api/admin/experiment', program_v1())
            self.assertEqual(status, 401)
            status, published = ask(site, '/api/admin/experiment', program_v1(),
                                    token='terminal-operator')
            self.assertEqual(status, 200)
            self.assertEqual(published['generation'], 1)
            query = self.sample['query'] | {'request_id': 'http-trial', 'subject': 'http-keeper',
                                            'at': T1, 'experiment': 'trial-v1'}
            status, result = ask(site, ROOT_ROUTE, query)
            self.assertEqual(status, 200)
            self.assertEqual(result['details']['routing']['version'], 'trial-v1')
            item = result['arrival_notices'][0]['identifier']
            status, feedback = ask(site, ROOT_ROUTE + '/feedback',
                                   {'request_id': 'http-trial', 'action_id': 'http-sign',
                                    'item_id': item, 'kind': 'acknowledge'})
            self.assertEqual(status, 200, feedback)
            self.assertFalse(feedback['duplicate'])

            status, admin_stats = ask(site, '/api/admin/experiment/stats',
                                      token='terminal-operator')
            self.assertEqual(status, 200)
            row = self.stats_row(admin_stats, 'trial', 'trial-v1')
            self.assertEqual(row['sent'], len(result['arrival_notices']))
            self.assertEqual(row['signed'], 1)
            status, unauthorized = ask(site, '/api/admin/experiment/stats')
            self.assertEqual(status, 401)

            status, reader_stats = ask(site, ROOT_ROUTE + '/experiment-stats')
            self.assertEqual(status, 200)
            self.assertTrue(any(r['version'] == 'trial-v1' for r in reader_stats['rows']))

            status, alias_stats = ask(site, '/api/experiment/stats?version=trial-v1',
                                      token='staff-roster-demo')
            self.assertEqual(status, 200)
            self.assertTrue(alias_stats['rows'])
            self.assertTrue(all(r['version'] == 'trial-v1' for r in alias_stats['rows']))

            status, routes = ask(site, '/routes')
            self.assertEqual(status, 200)
            self.assertIn('GET /api/admin/experiment/stats', routes['routes'])
            self.assertIn('POST /api/admin/experiment', routes['routes'])
            self.assertIn('GET /api/restock/experiment-stats', routes['routes'])

            status, program = ask(site, '/api/admin/experiment', token='terminal-operator')
            self.assertEqual(status, 200)
            self.assertEqual(program['program']['campaign'], 'order-trial')

    def test_cli_stats_reads_committed_ledger(self):
        self.publish(program_v1())
        result = self.search('cli-lifecycle', at=T1, hint='trial-v1')
        item = result['arrival_notices'][0]['identifier']
        self.feedback('cli-lifecycle', 'cli-sign', item)
        env = {'PYTHONPATH': str(Path(__file__).resolve().parents[1] / 'src'),
               'PATH': os.environ.get('PATH', '')}
        proc = subprocess.run(
            [sys.executable, '-m', 'coverwatch', '--db', str(self.db), 'experiment-stats',
             '--version', 'trial-v1'],
            capture_output=True, text=True, env=env, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(len(payload['rows']), 1)
        self.assertEqual(payload['rows'][0]['version'], 'trial-v1')
        self.assertEqual(payload['rows'][0]['signed'], 1)


if __name__ == '__main__':
    unittest.main()
