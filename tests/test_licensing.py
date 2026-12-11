import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import licensing, workflow
from service.errors import ServiceError


def entry(entity, revision, cells='⠙', scope='reprint-book'):
    return {'id': entity, 'revision': revision, 'scope': scope, 'context': 'pitch',
            'language': 'es', 'cells': cells, 'label': f'nota {entity}',
            'music': f'pitch-{entity}', 'table': 'reading room sheet'}


class LicensingCase(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.app = Application(Path(folder.name) / 'licensing.db',
                               workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        self.holders = [folder]

    def stage(self, edition, library, entries):
        self.app.dispatch('stage-music-crosswalk',
                          {'edition': edition, 'source': library, 'entries': entries})

    def publish(self, edition, expected):
        return self.app.dispatch('publish-music-notation',
                                 {'edition': edition, 'expected_generation': expected})[0]

    def package(self, order_id, package_id, library, edition, pages,
                buyout, deposit, final, incompatible=None):
        payload = {'order_id': order_id, 'package_id': package_id, 'library': library,
                   'edition': edition, 'pages': pages, 'buyout_price': buyout,
                   'deposit_price': deposit, 'final_price': final}
        if incompatible is not None:
            payload['incompatible'] = incompatible
        return self.app.dispatch('register-license-package', payload)[0]

    def test_worked_example_prefers_two_retainers_over_the_expensive_buyout(self):
        pages = [f'p{slot}' for slot in range(1, 9)]
        self.stage('north-batch', 'North library', [entry(page, 1) for page in pages])
        self.publish('north-batch', 0)
        self.stage('south-batch', 'South library', [entry(page, 2) for page in pages])
        self.publish('south-batch', 1)
        self.app.dispatch('register-reprint-order', {'order_id': 'book-run', 'generation': 2,
                          'pages': pages, 'cash_limit': 6, 'spend_limit': 9})
        self.package('book-run', 'north-pack', 'North library', 'north-batch', pages, 6, 1, 5)
        self.package('book-run', 'south-pack', 'South library', 'south-batch', pages, 12, 1, 7)
        signed = self.app.dispatch('sign-reprint-contract', {'order_id': 'book-run'})[0]
        modes = {item['package_id']: item['mode'] for item in signed['contracts']}
        self.assertEqual(modes, {'north-pack': 'retainer', 'south-pack': 'retainer'})
        self.assertEqual(signed['upfront_total'], 2)
        self.assertEqual(signed['worst_total'], 9)
        # Every withdrawal scenario still prints all eight pages, one library per page.
        self.assertEqual(len(signed['scenarios']), 3)
        for scenario in signed['scenarios']:
            self.assertEqual(len(scenario['assignment']), 8)
            self.assertEqual(len({item['page'] for item in scenario['assignment']}), 8)
            self.assertLessEqual(scenario['total_spend'], 9)
        # The dominated North-only buyout is still reported as an alternative.
        self.assertEqual(signed['pareto_alternatives'], [
            {'upfront': 6, 'worst_total': 6,
             'contracts': [{'package_id': 'north-pack', 'library': 'North library',
                            'edition': 'north-batch', 'mode': 'buyout', 'upfront': 6,
                            'final_price': 5}]}])

    def test_dominated_expensive_contract_is_never_signed(self):
        pages = [f'p{slot}' for slot in range(1, 9)]
        self.stage('only-batch', 'Sole library', [entry(page, 1) for page in pages])
        self.publish('only-batch', 0)
        self.app.dispatch('register-reprint-order', {'order_id': 'one-pack', 'generation': 1,
                          'pages': pages, 'cash_limit': 100, 'spend_limit': 100})
        # retainer 1+2 survives only when the single library does not withdraw;
        # the buyout at 4 must be chosen because every withdrawal scenario must print.
        self.package('one-pack', 'sole-pack', 'Sole library', 'only-batch', pages, 4, 1, 2)
        signed = self.app.dispatch('sign-reprint-contract', {'order_id': 'one-pack'})[0]
        self.assertEqual(signed['contracts'][0]['mode'], 'buyout')
        self.assertEqual(signed['upfront_total'], 4)
        self.assertEqual(signed['worst_total'], 4)
        self.assertEqual(signed['pareto_alternatives'], [])

    def test_only_identical_published_text_can_be_credited(self):
        pages = [f'p{slot}' for slot in range(1, 5)]
        self.stage('north-batch', 'North library', [entry(page, 1) for page in pages])
        self.publish('north-batch', 0)
        # South changes the reading (cells) of p1 and re-delivers p2-p4 unchanged.
        south_lines = [entry('p1', 2, cells='⠑')] + [entry(page, 2) for page in pages[1:]]
        self.stage('south-batch', 'South library', south_lines)
        self.publish('south-batch', 1)
        # The order prints the older North text, so South's mismatched p1 is ineligible,
        # while its identical p2-p4 lines were genuinely published and remain usable.
        self.app.dispatch('register-reprint-order', {'order_id': 'old-text', 'generation': 1,
                          'pages': pages, 'cash_limit': 100, 'spend_limit': 1000})
        self.package('old-text', 'south-pack', 'South library', 'south-batch', pages, 10, 2, 3)
        self.package('old-text', 'north-pack', 'North library', 'north-batch', pages, 40, 4, 10)
        with self.app.storage.connection() as db:
            order = db.execute('SELECT * FROM reprint_order').fetchone()
            eligibility = {pkg['package_id']: licensing._eligible_pages(db, pkg, order)
                           for pkg in licensing._packages(db, 'old-text')}
        self.assertEqual(eligibility, {'south-pack': ['p2', 'p3', 'p4'],
                                       'north-pack': ['p1', 'p2', 'p3', 'p4']})
        signed = self.app.dispatch('sign-reprint-contract', {'order_id': 'old-text'})[0]
        for scenario in signed['scenarios']:
            p1 = next(item['package'] for item in scenario['assignment'] if item['page'] == 'p1')
            self.assertEqual(p1, 'north-pack')

    def test_retainer_dies_on_withdrawal_but_buyout_keeps_printing(self):
        pages = [f'p{slot}' for slot in range(1, 9)]
        # Both libraries genuinely published the identical full book, so either
        # one can fall back for pages the other can no longer supply.
        self.stage('alpha-batch', 'Alpha', [entry(page, 1) for page in pages])
        self.publish('alpha-batch', 0)
        self.stage('beta-batch', 'Beta', [entry(page, 2) for page in pages])
        self.publish('beta-batch', 1)
        self.app.dispatch('register-reprint-order', {'order_id': 'split-run', 'generation': 2,
                          'pages': pages, 'cash_limit': 50, 'spend_limit': 50})
        self.package('split-run', 'alpha-retainer', 'Alpha', 'alpha-batch', pages, 20, 2, 6)
        self.package('split-run', 'beta-retainer', 'Beta', 'beta-batch', pages, 20, 2, 6)
        self.package('split-run', 'alpha-buyout', 'Alpha', 'alpha-batch', pages, 16, 5, 6)
        self.package('split-run', 'beta-buyout', 'Beta', 'beta-batch', pages, 16, 5, 6)
        signed = self.app.dispatch('sign-reprint-contract', {'order_id': 'split-run'})[0]
        self.assertEqual({c['mode'] for c in signed['contracts']}, {'retainer'})
        run = self.app.dispatch('start-press-run',
                                {'order_id': 'split-run', 'withdrawn_library': 'Alpha'})[0]
        credited = {item['library'] for item in run['pages']}
        self.assertEqual(credited, {'Beta'})
        # Alpha's retainer dies with the withdrawal: its deposit is kept, no
        # final installment; only Beta's retainer final is now paid.
        self.assertEqual(run['final_payments'],
                         [{'package_id': 'beta-retainer', 'library': 'Beta',
                           'amount': 6, 'phase': 'final'}])
        payment = self.app.dispatch('read-reprint-payment', {'order_id': 'split-run'})[0]
        self.assertEqual(payment['paid_total'], 10)
        self.assertEqual(payment['stage_totals'],
                         [{'stage': 'press', 'amount': 6}, {'stage': 'signing', 'amount': 4}])
        # When the only package's buyout price breaches the spend limit, its
        # retainer cannot be signed either: that library's withdrawal would
        # leave the whole book without a printable authorization.
        self.app.dispatch('register-reprint-order', {'order_id': 'lone-run', 'generation': 2,
                          'pages': pages[:4], 'cash_limit': 50, 'spend_limit': 10})
        self.package('lone-run', 'lone-retainer', 'Alpha', 'alpha-batch', pages[:4], 99, 2, 6)
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch('sign-reprint-contract', {'order_id': 'lone-run'})
        self.assertEqual(caught.exception.code, 'no_feasible_contract')

    def test_incompatible_packages_cannot_share_the_book_and_tight_budget_rejects(self):
        pages = [f'q{slot}' for slot in range(1, 9)]
        self.stage('north-half', 'North library', [entry(page, 1) for page in pages[:4]])
        self.publish('north-half', 0)
        self.stage('east-half', 'East library', [entry(page, 1) for page in pages[4:]])
        self.publish('east-half', 1)
        self.app.dispatch('register-reprint-order', {'order_id': 'blocked', 'generation': 2,
                          'pages': pages, 'cash_limit': 100, 'spend_limit': 1000})
        self.package('blocked', 'n', 'North library', 'north-half', pages[:4],
                     10, 1, 2, incompatible=['e'])
        self.package('blocked', 'e', 'East library', 'east-half', pages[4:],
                     10, 1, 2, incompatible=['n'])
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch('sign-reprint-contract', {'order_id': 'blocked'})
        self.assertEqual(caught.exception.code, 'no_feasible_contract')
        self.app.dispatch('register-reprint-order', {'order_id': 'broke', 'generation': 2,
                          'pages': pages, 'cash_limit': 0, 'spend_limit': 1000})
        self.package('broke', 'n2', 'North library', 'north-half', pages[:4], 10, 1, 2)
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch('sign-reprint-contract', {'order_id': 'broke'})
        self.assertEqual(caught.exception.code, 'no_feasible_contract')

    def test_partial_package_use_charges_the_full_price(self):
        pages = [f'r{slot}' for slot in range(1, 5)]
        self.stage('north-batch', 'North library', [entry(page, 1) for page in pages])
        self.publish('north-batch', 0)
        self.app.dispatch('register-reprint-order', {'order_id': 'partial', 'generation': 1,
                          'pages': ['r1', 'r2'], 'cash_limit': 50, 'spend_limit': 50})
        with self.assertRaises(ServiceError) as caught:
            self.package('partial', 'bad', 'North library', 'north-batch',
                         ['r1', 'r9'], 10, 1, 2)
        self.assertEqual(caught.exception.code, 'invalid_action_input')
        self.package('partial', 'north-pack', 'North library', 'north-batch',
                     ['r1', 'r2'], 10, 1, 2)
        signed = self.app.dispatch('sign-reprint-contract', {'order_id': 'partial'})[0]
        self.assertEqual(signed['upfront_total'], 10)
        run = self.app.dispatch('start-press-run', {'order_id': 'partial'})[0]
        self.assertEqual([item['page'] for item in run['pages']], ['r1', 'r2'])
        self.assertTrue(all(item['library'] == 'North library' for item in run['pages']))

    def test_capacity_limits_and_immutable_signed_order(self):
        pages = [f'c{slot}' for slot in range(1, 3)]
        self.stage('batch-1', 'Library one', [entry(page, 1) for page in pages])
        self.publish('batch-1', 0)
        self.app.dispatch('register-reprint-order', {'order_id': 'capped', 'generation': 1,
                          'pages': pages, 'cash_limit': 1000, 'spend_limit': 1000})
        for index in range(licensing.MAX_PACKAGES):
            self.package('capped', f'pack-{index}', 'Library one', 'batch-1', pages,
                         100, 10, 10)
        with self.assertRaises(ServiceError) as caught:
            self.package('capped', 'pack-extra', 'Library one', 'batch-1', pages, 100, 10, 10)
        self.assertEqual(caught.exception.code, 'package_capacity')
        self.app.dispatch('sign-reprint-contract', {'order_id': 'capped'})
        with self.assertRaises(ServiceError) as caught:
            self.package('capped', 'late', 'Library one', 'batch-1', pages, 100, 10, 10)
        self.assertEqual(caught.exception.code, 'order_already_signed')

    def test_retry_does_not_charge_twice_and_press_is_idempotent(self):
        pages = [f't{slot}' for slot in range(1, 9)]
        self.stage('batch', 'North library', [entry(page, 1) for page in pages])
        self.publish('batch', 0)
        self.app.dispatch('register-reprint-order', {'order_id': 'idem', 'generation': 1,
                          'pages': pages, 'cash_limit': 50, 'spend_limit': 50})
        self.package('idem', 'pack', 'North library', 'batch', pages, 8, 1, 2)
        first, replayed = self.app.dispatch('sign-reprint-contract',
                                            {'order_id': 'idem'}, 'sign-key')
        self.assertFalse(replayed)
        second, replayed = self.app.dispatch('sign-reprint-contract',
                                             {'order_id': 'idem'}, 'sign-key')
        self.assertTrue(replayed)
        self.assertEqual(second, first)
        run_one, replayed = self.app.dispatch('start-press-run',
                                              {'order_id': 'idem', 'withdrawn_library': 'North library'},
                                              'press-key')
        self.assertFalse(replayed)
        run_two, replayed = self.app.dispatch('start-press-run',
                                              {'order_id': 'idem', 'withdrawn_library': 'North library'},
                                              'press-key')
        self.assertTrue(replayed)
        self.assertEqual(run_two, run_one)
        # Reusing the key with different input is a conflict, not a second charge.
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch('start-press-run', {'order_id': 'idem'}, 'press-key')
        self.assertEqual(caught.exception.code, 'request_conflict')
        with self.app.storage.connection() as db:
            payments = db.execute('SELECT COUNT(*) AS n FROM reprint_payment').fetchone()['n']
            runs = db.execute('SELECT COUNT(*) AS n FROM reprint_press_run').fetchone()['n']
        self.assertEqual(payments, 1)
        self.assertEqual(runs, 1)

    def test_three_library_limit_is_enforced(self):
        pages = [f'w{slot}' for slot in range(1, 3)]
        for index, library in enumerate(['Library one', 'Library two', 'Library three', 'Library four']):
            edition = f'batch-{index}'
            self.stage(edition, library, [entry(page, 1) for page in pages])
            self.publish(edition, index)
        self.app.dispatch('register-reprint-order', {'order_id': 'libs', 'generation': 4,
                          'pages': pages, 'cash_limit': 1000, 'spend_limit': 1000})
        for index in range(3):
            self.package('libs', f'pack-{index}', f'Library {["one", "two", "three"][index]}',
                         f'batch-{index}', pages, 100, 10, 10)
        with self.assertRaises(ServiceError) as caught:
            self.package('libs', 'pack-3', 'Library four', 'batch-3', pages, 100, 10, 10)
        self.assertEqual(caught.exception.code, 'library_capacity')

    def test_concurrent_signing_and_press_reads_stay_consistent(self):
        pages = [f'u{slot}' for slot in range(1, 9)]
        self.stage('batch-a', 'Alpha', [entry(page, 1) for page in pages])
        self.publish('batch-a', 0)
        self.stage('batch-b', 'Beta', [entry(page, 2) for page in pages])
        self.publish('batch-b', 1)
        self.app.dispatch('register-reprint-order', {'order_id': 'concurrent', 'generation': 2,
                          'pages': pages, 'cash_limit': 50, 'spend_limit': 50})
        self.package('concurrent', 'alpha', 'Alpha', 'batch-a', pages, 20, 2, 5)
        self.package('concurrent', 'beta', 'Beta', 'batch-b', pages, 20, 2, 5)
        self.app.dispatch('sign-reprint-contract', {'order_id': 'concurrent'}, 'the-signing')
        run = self.app.dispatch('start-press-run', {'order_id': 'concurrent'}, 'the-press')[0]
        expected_paid = 4 + sum(item['amount'] for item in run['final_payments'])

        def lookup(_):
            payment = self.app.dispatch('read-reprint-payment', {'order_id': 'concurrent'})[0]
            order = self.app.dispatch('read-reprint-order', {'order_id': 'concurrent'})[0]
            return payment['paid_total'], len(order['contracts'])

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lookup, range(40)))
        self.assertEqual(set(results), {(expected_paid, 2)})

    def test_full_narrative_eight_pages_twelve_credentials_three_libraries(self):
        from service.domain import projection
        pages = [f'p{slot}' for slot in range(1, 9)]
        # Eight North credentials followed by four South re-deliveries: twelve total.
        self.stage('north-batch', 'North library', [entry(page, 1) for page in pages])
        gen_one = self.publish('north-batch', 0)['generation']
        self.stage('south-batch', 'South library', [entry(page, 2) for page in pages[:4]])
        gen_two = self.publish('south-batch', gen_one)['generation']
        with self.app.storage.connection() as db:
            credentials = db.execute('SELECT COUNT(*) AS n FROM feed_line').fetchone()['n']
        self.assertEqual(credentials, 12)
        # Restore the North-only edition and confirm the source column follows it.
        self.app.dispatch('restore-publication',
                          {'expected_generation': gen_two, 'generation': gen_one,
                           'reason': 'return to the North-only edition'})
        with self.app.storage.connection() as db:
            restored = projection.provenance(db, {'generation': 3, 'scope': 'reprint-book'})
        self.assertEqual(restored['library_page_counts'],
                         [{'library': 'North library', 'pages': 8}])
        # Late low-number corrections stay behind the revision fence.
        self.stage('late-batch', 'North library', [entry('p1', 1), entry('p2', 1)])
        late = self.publish('late-batch', 3)
        self.assertEqual(late['applied'], 0)
        # A later identical-text East delivery remains genuinely published even
        # though the restored edition's source column still names North.
        self.stage('east-batch', 'East library', [entry(page, 3) for page in pages])
        self.publish('east-batch', 4)
        with self.app.storage.connection() as db:
            self.assertEqual(
                projection.provenance(db, {'generation': 3, 'scope': 'reprint-book'})['library_page_counts'],
                [{'library': 'North library', 'pages': 8}])
        # Six packages across three libraries; one sign, one press.
        self.app.dispatch('register-reprint-order', {'order_id': 'story-run', 'generation': 3,
                          'pages': pages, 'cash_limit': 6, 'spend_limit': 12})
        self.package('story-run', 'n-retain', 'North library', 'north-batch', pages, 6, 1, 5)
        self.package('story-run', 'n-buy', 'North library', 'north-batch', pages, 6, 1, 5)
        self.package('story-run', 's-retain', 'South library', 'south-batch', pages[:4],
                     12, 1, 7, incompatible=['e-retain'])
        self.package('story-run', 's-buy', 'South library', 'south-batch', pages[:4], 12, 1, 7)
        self.package('story-run', 'e-retain', 'East library', 'east-batch', pages, 10, 2, 4)
        self.package('story-run', 'e-buy', 'East library', 'east-batch', pages, 10, 2, 4)
        signed = self.app.dispatch('sign-reprint-contract', {'order_id': 'story-run'})[0]
        self.assertLessEqual(signed['upfront_total'], 6)
        self.assertLessEqual(signed['worst_total'], 12)
        # One library withdraws; the book still prints all eight pages without it.
        run = self.app.dispatch('start-press-run',
                                {'order_id': 'story-run', 'withdrawn_library': 'North library'})[0]
        self.assertEqual(len(run['pages']), 8)
        self.assertNotIn('North library', {item['library'] for item in run['pages']})
        payment = self.app.dispatch('read-reprint-payment', {'order_id': 'story-run'})[0]
        self.assertLessEqual(payment['paid_total'], 12)
        # The finance readback reconciles with the printer's per-page readback.
        order = self.app.dispatch('read-reprint-order', {'order_id': 'story-run'})[0]
        self.assertEqual(len(order['contracts']), len(signed['contracts']))
        credited_packages = {item['package'] for item in run['pages']}
        self.assertTrue(credited_packages.issubset(
            {item['package_id'] for item in order['contracts']}))

    def test_forty_lookups_meet_the_latency_budget(self):
        pages = [f'v{slot}' for slot in range(1, 9)]
        self.stage('batch-a', 'Alpha', [entry(page, 1) for page in pages])
        self.publish('batch-a', 0)
        self.stage('batch-b', 'Beta', [entry(page, 2) for page in pages])
        self.publish('batch-b', 1)
        self.app.dispatch('register-reprint-order', {'order_id': 'fast', 'generation': 2,
                          'pages': pages, 'cash_limit': 50, 'spend_limit': 50})
        self.package('fast', 'alpha', 'Alpha', 'batch-a', pages, 20, 2, 5)
        self.package('fast', 'beta', 'Beta', 'batch-b', pages, 20, 2, 5)
        self.app.dispatch('sign-reprint-contract', {'order_id': 'fast'})
        self.app.dispatch('start-press-run', {'order_id': 'fast'})

        # Two librarians each perform twenty order lookups; the 38th lookup
        # ordered from fastest to slowest must answer within 100 milliseconds.
        def librarian_lookup(_):
            started = time.perf_counter()
            self.app.dispatch('read-reprint-order', {'order_id': 'fast'})
            return time.perf_counter() - started

        with ThreadPoolExecutor(max_workers=2) as pool:
            durations = list(pool.map(librarian_lookup, range(40)))
        durations.sort()
        self.assertLessEqual(durations[37] * 1000, 100)
