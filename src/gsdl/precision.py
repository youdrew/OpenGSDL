"""GSDL three-rank precision system (spec section 5).

Ranks (partial order, strongest first):
    measured   - probe-observed, exact.        symbol: (none)
    estimated  - encoder-inferred, uncertain.  symbol: ~
    classified - qualitative judgment/bucket.  symbol: #

Rules implemented here:
  5.2  propagation: a derived quantity carries the WEAKEST input rank
  5.3  inherent ranks live in vocab.py; emitting a value at its predicate's
       inherent rank omits the symbol, anything else marks explicitly
  5.4  one-way valve: any classification step yields `classified`,
       whatever the inputs were
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional


class Rank:
    MEASURED = "measured"
    ESTIMATED = "estimated"
    CLASSIFIED = "classified"

    ORDER = {MEASURED: 0, ESTIMATED: 1, CLASSIFIED: 2}
    SYMBOL = {MEASURED: "", ESTIMATED: "~", CLASSIFIED: "#"}

    @classmethod
    def valid(cls, rank: str) -> bool:
        return rank in cls.ORDER


def weakest(*ranks: str) -> str:
    """Propagation rule (5.2): weakest rank wins. No inputs -> measured."""
    if not ranks:
        return Rank.MEASURED
    return max(ranks, key=lambda r: Rank.ORDER[r])


def classify(*input_ranks: str) -> str:  # noqa: ARG001  (inputs irrelevant by 5.4)
    """One-way valve (5.4): a classification judgment is always `classified`."""
    return Rank.CLASSIFIED


@dataclass
class Q:
    """A quantity with a precision rank.

    `value` is any formattable payload (float, str label, dict, tuple).
    `uncertainty` renders as (+-x) after the value for estimated quantities.
    """

    value: Any
    rank: str = Rank.MEASURED
    uncertainty: Optional[float] = None
    sources: list = field(default_factory=list)  # provenance for on-demand `<-`

    def derived(self, value: Any, *others: "Q") -> "Q":
        """New quantity derived from self (+ others); rank propagates (5.2)."""
        ranks = [self.rank] + [o.rank for o in others]
        return Q(value, weakest(*ranks))

    def classified_as(self, label: Any) -> "Q":
        """Bucket/judge this quantity: rank snaps to classified (5.4)."""
        return Q(label, Rank.CLASSIFIED)

    def mark(self, inherent_rank: str) -> str:
        """Symbol to emit given the predicate's inherent rank (5.3).

        Same rank as inherent -> omit. A rank *stronger* than the inherent one
        cannot be expressed (measured has no symbol), so it degrades to the
        inherent reading - safe direction: never overclaim precision.
        """
        if self.rank == inherent_rank:
            return ""
        if Rank.ORDER[self.rank] < Rank.ORDER[inherent_rank]:
            return ""  # inexpressible stronger rank -> read as inherent
        return Rank.SYMBOL[self.rank]


def measured(value: Any) -> Q:
    return Q(value, Rank.MEASURED)


def estimated(value: Any, uncertainty: Optional[float] = None) -> Q:
    return Q(value, Rank.ESTIMATED, uncertainty)


def classified_q(value: Any) -> Q:
    return Q(value, Rank.CLASSIFIED)
