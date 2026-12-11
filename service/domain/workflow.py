"""Expose publication, integrity checking, and contextual reading-room actions."""
from . import intake, licensing, locator, projection, semantics, verify


def configure(db):
    intake.setup(db)
    projection.setup(db)
    verify.setup(db)
    locator.setup(db)
    licensing.setup(db)


ACTIONS = {
    'stage-music-crosswalk': intake.stage,
    'publish-music-notation': projection.project,
    'trace-braille-music-symbol': locator.search,
    'check-notation-round-trips': verify.run,
    'record-score-symbol-trace': locator.keep,
    'show-music-contexts': semantics.symbol_controls,
    'translate-localized-score-line': semantics.localized_score_line,
    'source-rejections': intake.rejection_report,
    'read-source-line': intake.line_at,
    'delivery-manifest': intake.manifest,
    'restore-publication': projection.restore,
    'read-publication-provenance': projection.provenance,
    'preview-source-correction': projection.preview,
    'publication-omissions': projection.omissions,
    'source-history': projection.timeline,
    'publication-coverage': projection.coverage_by_edition,
    'browse-source-scope': locator.browse,
    'read-reading-trace': locator.trace_details,
    'replay-reading-trace': locator.replay,
    'review-reading-trace': locator.review,
    'compare-lookup-window': locator.lookup_window,
    'open-reading-traces': locator.open_traces,
    'read-integrity-report': verify.inspect,
    'compare-integrity-reports': verify.compare,
    'list-integrity-reports': verify.listings,
    'open-repair-case': verify.open_case,
    'resolve-repair-case': verify.finish_case,
    'track-recurring-findings': verify.recurring_issues,
    'register-reprint-order': licensing.register_order,
    'register-license-package': licensing.register_package,
    'sign-reprint-contract': licensing.sign,
    'start-press-run': licensing.press,
    'read-reprint-payment': licensing.payment_readback,
    'read-reprint-order': licensing.order_readback,
}

# Idempotent write actions: retries with the same Idempotency-Key return the
# stored receipt and never charge a second time.
REPLAY_ACTIONS = {
    'register-reprint-order',
    'register-license-package',
    'sign-reprint-contract',
    'start-press-run',
}
