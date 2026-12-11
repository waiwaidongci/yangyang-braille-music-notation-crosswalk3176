"""License reprint runs from source-library authorization packages.

A reprint order names the score pages of one book and the publication
generation whose score text must be reprinted. Libraries offer authorization
packages over immutable intake batches. A package can only be credited for a
page when that batch really published the exact score text and reading of the
printed page. At press time at most one library withdraws; retainer packages of
a withdrawn library become unusable while buyouts remain printable.
"""
import json

from ..errors import ServiceError
from . import intake, projection

# A book stays small: the story uses eight pages; the envelope allows more.
MAX_PAGES = 64
MAX_PACKAGES = 6
MAX_LIBRARIES = 3
MODES = ('buyout', 'retainer', 'unused')
UNSET = 'unused'


def setup(db):
    db.execute('''CREATE TABLE IF NOT EXISTS reprint_order(
        order_id TEXT PRIMARY KEY, generation INTEGER NOT NULL,
        pages TEXT NOT NULL, page_payloads TEXT NOT NULL,
        cash_limit INTEGER NOT NULL, spend_limit INTEGER NOT NULL,
        signed_generation INTEGER, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS license_package(
        order_id TEXT NOT NULL REFERENCES reprint_order(order_id), package_id TEXT NOT NULL,
        library TEXT NOT NULL, edition TEXT NOT NULL, pages TEXT NOT NULL,
        buyout_price INTEGER NOT NULL, deposit_price INTEGER NOT NULL, final_price INTEGER NOT NULL,
        incompatible TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(order_id,package_id)
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS reprint_contract(
        order_id TEXT NOT NULL REFERENCES reprint_order(order_id), package_id TEXT NOT NULL,
        mode TEXT NOT NULL, upfront INTEGER NOT NULL, eligible_pages TEXT NOT NULL,
        PRIMARY KEY(order_id,package_id)
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS reprint_payment(
        order_id TEXT NOT NULL REFERENCES reprint_order(order_id), stage TEXT NOT NULL,
        package_id TEXT NOT NULL, library TEXT NOT NULL, amount INTEGER NOT NULL, phase TEXT NOT NULL,
        PRIMARY KEY(order_id,stage,package_id,phase)
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS reprint_press_run(
        order_id TEXT NOT NULL PRIMARY KEY REFERENCES reprint_order(order_id),
        withdrawn_library TEXT, assignment TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) WITHOUT ROWID''')
    db.execute('CREATE INDEX IF NOT EXISTS reprint_package_order ON license_package(order_id)')
    db.execute('CREATE INDEX IF NOT EXISTS reprint_payment_order ON reprint_payment(order_id,stage)')


def money(value, field):
    return intake.integer(value, field, 0)


def _load_order(db, order_id):
    order_id = intake.identifier(order_id, 'order_id')
    row = db.execute('SELECT * FROM reprint_order WHERE order_id=?', (order_id,)).fetchone()
    if row is None:
        raise ServiceError(404, 'order_missing', 'Reprint order was not found')
    return row


def _packages(db, order_id):
    rows = db.execute('SELECT * FROM license_package WHERE order_id=? ORDER BY package_id', (order_id,)).fetchall()
    packages = []
    for row in rows:
        item = dict(row)
        item['pages'] = json.loads(item['pages'])
        item['incompatible'] = json.loads(item['incompatible'])
        packages.append(item)
    return packages


def register_order(db, data):
    order_id = intake.identifier(data.get('order_id'), 'order_id')
    if db.execute('SELECT 1 FROM reprint_order WHERE order_id=?', (order_id,)).fetchone():
        raise ServiceError(409, 'order_exists', 'Reprint order already exists')
    number = projection.generation(db, data.get('generation'))
    pages = data.get('pages')
    if not isinstance(pages, list) or not 1 <= len(pages) <= MAX_PAGES:
        raise ValueError(f'pages must contain 1–{MAX_PAGES} page identifiers')
    cleaned = []
    seen = set()
    for page in pages:
        page_id = intake.identifier(page, 'pages')
        if page_id in seen:
            raise ValueError('duplicate page in order')
        seen.add(page_id)
        cleaned.append(page_id)
    current = projection.latest(db, number)
    payloads = {}
    for page_id in cleaned:
        row = current.get(page_id)
        if row is None or row['payload'] is None:
            raise ServiceError(422, 'page_not_published',
                               f'Page {page_id} has no published score at the selected generation')
        payloads[page_id] = row['payload']
    cash_limit = money(data.get('cash_limit'), 'cash_limit')
    spend_limit = money(data.get('spend_limit'), 'spend_limit')
    db.execute('INSERT INTO reprint_order(order_id,generation,pages,page_payloads,cash_limit,spend_limit)'
               ' VALUES(?,?,?,?,?,?)',
               (order_id, number, json.dumps(cleaned), json.dumps(payloads), cash_limit, spend_limit))
    return {'order_id': order_id, 'generation': number, 'pages': cleaned,
            'cash_limit': cash_limit, 'spend_limit': spend_limit, 'packages': []}


def register_package(db, data):
    order_id = intake.identifier(data.get('order_id'), 'order_id')
    order = _load_order(db, order_id)
    if order['signed_generation'] is not None:
        raise ServiceError(409, 'order_already_signed', 'Packages cannot change after the contract is signed')
    package_id = intake.identifier(data.get('package_id'), 'package_id')
    if db.execute('SELECT 1 FROM license_package WHERE order_id=? AND package_id=?',
                  (order_id, package_id)).fetchone():
        raise ServiceError(409, 'package_exists', 'Authorization package already exists')
    library = intake.text(data.get('library'), 'library')
    edition = intake.identifier(data.get('edition'), 'edition')
    intake.lookup(db, edition)
    pages = data.get('pages')
    order_pages = json.loads(order['pages'])
    if not isinstance(pages, list) or not 1 <= len(pages) <= MAX_PAGES:
        raise ValueError(f'pages must contain 1–{MAX_PAGES} page identifiers')
    covered, page_seen = [], set()
    for page in pages:
        page_id = intake.identifier(page, 'pages')
        if page_id not in order_pages:
            raise ValueError('package page is not part of the order')
        if page_id in page_seen:
            raise ValueError('duplicate page in package')
        page_seen.add(page_id)
        covered.append(page_id)
    prices = (money(data.get('buyout_price'), 'buyout_price'),
              money(data.get('deposit_price'), 'deposit_price'),
              money(data.get('final_price'), 'final_price'))
    incompatible = data.get('incompatible', [])
    if not isinstance(incompatible, list) or len(incompatible) > MAX_PACKAGES:
        raise ValueError(f'incompatible must list at most {MAX_PACKAGES} packages')
    rivals = []
    for rival in incompatible:
        rival_id = intake.identifier(rival, 'incompatible')
        if rival_id == package_id:
            raise ValueError('a package cannot be incompatible with itself')
        if rival_id not in rivals:
            rivals.append(rival_id)
    existing = db.execute('SELECT COUNT(*) AS n FROM license_package WHERE order_id=?', (order_id,)).fetchone()['n']
    if existing >= MAX_PACKAGES:
        raise ServiceError(422, 'package_capacity', f'An order accepts at most {MAX_PACKAGES} packages')
    libraries = {row['library'] for row in db.execute(
        'SELECT DISTINCT library FROM license_package WHERE order_id=?', (order_id,)).fetchall()}
    libraries.add(library)
    if len(libraries) > MAX_LIBRARIES:
        raise ServiceError(422, 'library_capacity', f'An order accepts at most {MAX_LIBRARIES} libraries')
    db.execute('''INSERT INTO license_package(order_id,package_id,library,edition,pages,
        buyout_price,deposit_price,final_price,incompatible)
        VALUES(?,?,?,?,?,?,?,?,?)''',
               (order_id, package_id, library, edition, json.dumps(covered), *prices,
                json.dumps(rivals)))
    return {'order_id': order_id, 'package_id': package_id, 'library': library,
            'edition': edition, 'pages': covered, 'buyout_price': prices[0],
            'deposit_price': prices[1], 'final_price': prices[2], 'incompatible': rivals}


def _line_was_projected(db, edition, page_id, revision, payload):
    """True when this exact immutable feed line was once the projected page.

    Restoring an older edition never erases a later, genuinely published
    delivery, so any feed line that appears verbatim in the publication
    history counts, provided its score text and reading match the printed
    page. Lines that never passed the revision fence have no source revision
    and therefore never qualify.
    """
    row = db.execute('''SELECT 1 FROM feed_line fl WHERE fl.edition=? AND fl.entity=?
        AND fl.revision=? AND fl.payload=? AND EXISTS (
            SELECT 1 FROM source_revision sr
            WHERE sr.edition=fl.edition AND sr.entity=fl.entity
              AND sr.evidence_revision=fl.revision AND sr.payload=fl.payload)
        LIMIT 1''',
                     (edition, page_id, revision, payload)).fetchone()
    return row is not None


def _eligible_pages(db, package, order):
    """Pages whose printed text and reading match a genuinely published batch line.

    Only feed lines that were really projected with exactly the printed text
    and reading may be credited; a package may use a subset of its pages, but
    each used page must pass this check independently.
    """
    payloads = json.loads(order['page_payloads'])
    eligible = []
    for page_id in package['pages']:
        line = db.execute('SELECT revision,payload FROM feed_line WHERE edition=? AND entity=?',
                          (package['edition'], page_id)).fetchone()
        if (line is not None and line['payload'] == payloads[page_id]
                and _line_was_projected(db, package['edition'], page_id,
                                        line['revision'], line['payload'])):
            eligible.append(page_id)
    return eligible


def _conflict_block(used_ids, packages_by_id):
    used = set(used_ids)
    for package_id in used:
        if used & set(packages_by_id[package_id]['incompatible']):
            return True
    return False


def _assign(pages, candidates, used_ids, packages_by_id, preferred=None):
    """Give each page to one usable, non-conflicting package.

    Retained packages are preferred over buyouts so a buyout only carries
    pages whose retainer became unusable; ties resolve by package id.
    """
    preferred = set(preferred or ())
    assignment = {}
    ordered = sorted(used_ids, key=lambda package_id: (package_id not in preferred, package_id))
    for page_id in pages:
        for package_id in ordered:
            package = packages_by_id[package_id]
            if page_id in candidates[package_id]:
                assignment[page_id] = package_id
                break
        if page_id not in assignment:
            return None
    return assignment


def _evaluate(choices, packages, pages, eligible, packages_by_id):
    """Build one contract mode vector and verify every allowed press scenario.

    A retainer is only safe when another surviving package covers every page
    that would lose its credit if that library withdraws. With at most one
    withdrawing library, each single-library withdrawal scenario must still
    produce a complete, conflict-free book.
    """
    chosen = [(package, mode) for package, mode in zip(packages, choices) if mode != UNSET]
    used_ids = [package['package_id'] for package, _ in chosen]
    if _conflict_block(used_ids, packages_by_id):
        return None
    upfront = 0
    for package, mode in chosen:
        if mode == 'buyout':
            upfront += package['buyout_price']
        elif mode == 'retainer':
            upfront += package['deposit_price']
    # Only libraries actually bound by a contract can withdraw.
    libraries = sorted({package['library'] for package, _ in chosen})
    scenarios = []
    worst_total = -1
    for withdrawn in [None, *libraries]:
        usable = []
        for package, mode in chosen:
            if mode == 'retainer' and withdrawn == package['library']:
                continue
            usable.append(package['package_id'])
        if _conflict_block(usable, packages_by_id):
            return None
        retained = {package['package_id'] for package, mode in chosen if mode == 'retainer'}
        assignment = _assign(pages, eligible, usable, packages_by_id, retained)
        if assignment is None:
            return None
        final_due = 0
        for package, mode in chosen:
            if mode != 'retainer' or withdrawn == package['library']:
                continue
            if package['package_id'] in set(assignment.values()):
                final_due += package['final_price']
        total = upfront + final_due
        worst_total = max(worst_total, total)
        scenarios.append({'withdrawn_library': withdrawn, 'total_spend': total,
                          'final_payment': final_due,
                          'assignment': [{'page': page, 'package': assignment[page]} for page in pages]})
    return {'modes': {package['package_id']: mode for package, mode in chosen},
            'upfront': upfront, 'worst_total': worst_total, 'scenarios': scenarios}


def _enumerate(packages, pages, eligible, packages_by_id):
    plans = []
    vector = [UNSET] * len(packages)

    def walk(index):
        if index == len(packages):
            plan = _evaluate(vector, packages, pages, eligible, packages_by_id)
            if plan is not None:
                plans.append(plan)
            return
        for mode in MODES:
            vector[index] = mode
            walk(index + 1)

    walk(0)
    return plans


def _dominates(left, right):
    return (left['upfront'] <= right['upfront'] and left['worst_total'] <= right['worst_total']
            and (left['upfront'] < right['upfront'] or left['worst_total'] < right['worst_total']))


def _plan_payload(packages, plan):
    contracts = []
    for package in packages:
        mode = plan['modes'].get(package['package_id'], UNSET)
        if mode == UNSET:
            continue
        contracts.append({'package_id': package['package_id'], 'library': package['library'],
                          'edition': package['edition'], 'mode': mode,
                          'upfront': package['buyout_price'] if mode == 'buyout' else package['deposit_price'],
                          'final_price': package['final_price']})
    return contracts


def sign(db, data):
    order = _load_order(db, data.get('order_id'))
    if order['signed_generation'] is not None:
        raise ServiceError(409, 'order_already_signed', 'This order already has a signed contract')
    packages = _packages(db, order['order_id'])
    if not packages:
        raise ServiceError(422, 'no_feasible_contract', 'No authorization package is available')
    pages = json.loads(order['pages'])
    eligible = {package['package_id']: _eligible_pages(db, package, order) for package in packages}
    if not all(eligible[package['package_id']] for package in packages):
        # A package with no usable page can still be registered, but it can never
        # enter a signable plan, so drop it from the search envelope.
        packages = [package for package in packages if eligible[package['package_id']]]
        if not packages:
            raise ServiceError(422, 'no_feasible_contract',
                               'No package published the exact printed score text')
    packages_by_id = {package['package_id']: package for package in packages}
    plans = _enumerate(packages, pages, eligible, packages_by_id)
    affordable = [plan for plan in plans
                  if plan['upfront'] <= order['cash_limit']
                  and plan['worst_total'] <= order['spend_limit']]
    if not affordable:
        raise ServiceError(422, 'no_feasible_contract',
                           'No signable contract keeps every withdrawal scenario within the money limits')
    efficient = [plan for plan in affordable
                 if not any(_dominates(other, plan) for other in affordable)]
    # The cash-tight printer minimizes the first payment first; the bookstore's
    # most expensive press run is the deterministic tie breaker. Ties after that
    # resolve by the mode vector in the packages' stable registration order.
    def ranking(plan):
        return (plan['upfront'], plan['worst_total'],
                tuple(plan['modes'].get(package['package_id'], UNSET) for package in packages))

    efficient.sort(key=ranking)
    chosen = efficient[0]
    contracts = _plan_payload(packages, chosen)
    for contract in contracts:
        db.execute('''INSERT INTO reprint_contract(order_id,package_id,mode,upfront,eligible_pages)
            VALUES(?,?,?,?,?)''',
                   (order['order_id'], contract['package_id'], contract['mode'],
                    contract['upfront'], json.dumps(eligible[contract['package_id']])))
        db.execute('INSERT INTO reprint_payment(order_id,stage,package_id,library,amount,phase)'
                   ' VALUES(?,?,?,?,?,?)',
                   (order['order_id'], 'signing', contract['package_id'],
                    contract['library'], contract['upfront'],
                    'buyout' if contract['mode'] == 'buyout' else 'deposit'))
    db.execute('UPDATE reprint_order SET signed_generation=? WHERE order_id=?',
               (projection.head(db), order['order_id']))
    alternatives = [{'upfront': plan['upfront'], 'worst_total': plan['worst_total'],
                     'contracts': _plan_payload(packages, plan)} for plan in efficient[1:]]
    return {'order_id': order['order_id'], 'signed': True,
            'upfront_total': chosen['upfront'], 'worst_total': chosen['worst_total'],
            'cash_limit': order['cash_limit'], 'spend_limit': order['spend_limit'],
            'contracts': contracts, 'scenarios': chosen['scenarios'],
            'pareto_alternatives': alternatives}


def _signed_plan(db, order):
    contracts = db.execute('SELECT * FROM reprint_contract WHERE order_id=? ORDER BY package_id',
                           (order['order_id'],)).fetchall()
    packages = {item['package_id']: item for item in _packages(db, order['order_id'])}
    signed = []
    for row in contracts:
        item = dict(row)
        item['eligible_pages'] = json.loads(item['eligible_pages'])
        signed.append(item)
    return signed, packages


def press(db, data):
    order = _load_order(db, data.get('order_id'))
    if order['signed_generation'] is None:
        raise ServiceError(409, 'order_not_signed', 'Sign the contract before starting the press run')
    existing = db.execute('SELECT * FROM reprint_press_run WHERE order_id=?', (order['order_id'],)).fetchone()
    if existing is not None:
        return _press_readback(db, order, existing)
    withdrawn = data.get('withdrawn_library')
    if withdrawn is not None:
        withdrawn = intake.text(withdrawn, 'withdrawn_library')
        known = {row['library'] for row in db.execute(
            'SELECT DISTINCT library FROM license_package WHERE order_id=?', (order['order_id'],)).fetchall()}
        if withdrawn not in known:
            raise ServiceError(422, 'unknown_library', 'The withdrawing library holds no package')
    contracts, packages = _signed_plan(db, order)
    pages = json.loads(order['pages'])
    # Eligibility is frozen at signing: identical-text manuscripts published
    # later never replace the batch named in the contract.
    eligible = {contract['package_id']: contract['eligible_pages'] for contract in contracts}
    usable = []
    for contract in contracts:
        package = packages[contract['package_id']]
        if contract['mode'] == 'retainer' and withdrawn == package['library']:
            continue
        usable.append(contract['package_id'])
    if _conflict_block(usable, packages):
        raise ServiceError(409, 'press_conflict', 'Remaining packages cannot be co-credited in one book')
    retained = {contract['package_id'] for contract in contracts if contract['mode'] == 'retainer'}
    assignment = _assign(pages, eligible, usable, packages, retained)
    if assignment is None:
        raise ServiceError(409, 'press_uncoverable', 'The withdrawal leaves a page without a usable authorization')
    used = set(assignment.values())
    payments = []
    for contract in contracts:
        package = packages[contract['package_id']]
        if contract['mode'] != 'retainer' or withdrawn == package['library']:
            continue
        if contract['package_id'] in used:
            amount = package['final_price']
            db.execute('INSERT INTO reprint_payment(order_id,stage,package_id,library,amount,phase)'
                       ' VALUES(?,?,?,?,?,?)',
                       (order['order_id'], 'press', contract['package_id'],
                        package['library'], amount, 'final'))
            payments.append({'package_id': contract['package_id'], 'library': package['library'],
                             'amount': amount, 'phase': 'final'})
    stored = [{'page': page, 'package': assignment[page]} for page in pages]
    db.execute('INSERT INTO reprint_press_run(order_id,withdrawn_library,assignment)'
               ' VALUES(?,?,?)',
               (order['order_id'], withdrawn, json.dumps(stored)))
    return _press_readback(db, order, db.execute(
        'SELECT * FROM reprint_press_run WHERE order_id=?', (order['order_id'],)).fetchone())


def _press_readback(db, order, run):
    assignment = json.loads(run['assignment'])
    packages = {item['package_id']: item for item in _packages(db, order['order_id'])}
    pages = []
    for item in assignment:
        package = packages[item['package']]
        pages.append({'page': item['page'], 'package': item['package'], 'library': package['library'],
                      'edition': package['edition']})
    return {'order_id': order['order_id'], 'withdrawn_library': run['withdrawn_library'],
            'pages': pages, 'final_payments': [
                {'package_id': row['package_id'], 'library': row['library'],
                 'amount': row['amount'], 'phase': row['phase']}
                for row in db.execute('''SELECT * FROM reprint_payment WHERE order_id=? AND stage='press'
                    ORDER BY package_id''', (order['order_id'],)).fetchall()]}


def payment_readback(db, data):
    order = _load_order(db, data.get('order_id'))
    paid = [{'stage': row['stage'], 'package_id': row['package_id'], 'library': row['library'],
             'amount': row['amount'], 'phase': row['phase']}
            for row in db.execute('SELECT * FROM reprint_payment WHERE order_id=? ORDER BY stage,package_id,phase',
                                  (order['order_id'],)).fetchall()]
    by_stage = {}
    for item in paid:
        by_stage.setdefault(item['stage'], 0)
        by_stage[item['stage']] += item['amount']
    return {'order_id': order['order_id'], 'payments': paid,
            'paid_total': sum(item['amount'] for item in paid),
            'stage_totals': [{'stage': stage, 'amount': amount} for stage, amount in sorted(by_stage.items())]}


def order_readback(db, data):
    order = _load_order(db, data.get('order_id'))
    contracts = [{'package_id': row['package_id'], 'mode': row['mode'], 'upfront': row['upfront']}
                 for row in db.execute('SELECT * FROM reprint_contract WHERE order_id=? ORDER BY package_id',
                                       (order['order_id'],)).fetchall()]
    return {'order_id': order['order_id'], 'generation': order['generation'],
            'pages': json.loads(order['pages']), 'cash_limit': order['cash_limit'],
            'spend_limit': order['spend_limit'], 'signed_generation': order['signed_generation'],
            'packages': [{'package_id': item['package_id'], 'library': item['library'],
                          'edition': item['edition'], 'pages': item['pages'],
                          'buyout_price': item['buyout_price'], 'deposit_price': item['deposit_price'],
                          'final_price': item['final_price'], 'incompatible': item['incompatible']}
                         for item in _packages(db, order['order_id'])],
            'contracts': contracts}
