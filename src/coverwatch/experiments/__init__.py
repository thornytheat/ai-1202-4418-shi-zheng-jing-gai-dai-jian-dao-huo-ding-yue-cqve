"""Ordering trial (排序试行) adjudication and comparison statistics.

The module answers three business questions for the manhole-cover subscription:

* which ordering rule version a subscription is routed to at a given time
  (``assignment``);
* the routing snapshot carried by every issued arrival notice, so a late
  sign-off is always attributed to the rule that was live when the notice was
  sent (``log_display`` + the receipt routing snapshot);
* notice issuance and sign-off counts cross-tabulated by assignment group and
  rule version (``stats``).

The ``experiments`` stream is an append-only edition like the catalog, lexicon,
restrictions and observations streams.  A new edition is how a trial rule is
changed or stopped; historical decisions keep reading the edition that was
active at their business time.
"""

from .service import (
    ExperimentLedger,
    ExperimentService,
    OrderingExperiment,
    OrderingExperimentService,
    OrderingExperiments,
)

# Conventional aliases for callers/tests that name the service differently.
Experiments = OrderingExperiments
ExperimentDesk = OrderingExperiments

__all__ = [
    'OrderingExperiments',
    'OrderingExperimentService',
    'OrderingExperiment',
    'ExperimentService',
    'ExperimentLedger',
    'Experiments',
    'ExperimentDesk',
]
