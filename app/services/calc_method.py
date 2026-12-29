"""The calculation methods a factor can state, and the one way to read what one stored.

GHG Protocol Scope 3 names four, best data first. Each was a literal compared where it was
needed, and a loader stored the text it was given, so a factor published as 'Spend_Based'
was none of the four to the engine. Measured on 4588278c, for 1,000 USD of 2025 spend on a
factor of 0.5 kg/USD in 2020 money, with no price index to align the two:

    spend_based         refused, naming the missing index
    Spend_Based         500 kg, priced with no inflation or exchange rate at all
    Supplier_Specific   500 kg, but data quality 2.4 where supplier_specific scores 1.6,
                        and none of it counted as primary data

A load now stores the engine's own spelling and refuses a method that is none of the four
(ef_catalog/loaders/base). Rows stored before that keep the text they have: a factor row is
part of what a filed run's evidence register prints, so a migration rewriting it would edit
the evidence. Every rule reads a stored method through `method_of`, or `method_sql` in a
query, and is right for those rows too.
"""
from typing import Optional

from sqlalchemy import case, func

from ..models import EmissionFactor

SUPPLIER_SPECIFIC, HYBRID = "supplier_specific", "hybrid"
AVERAGE_DATA, SPEND_BASED = "average_data", "spend_based"
METHODS = (SUPPLIER_SPECIFIC, HYBRID, AVERAGE_DATA, SPEND_BASED)        # best data first

# Methods that state one supplier's or one contract's rate rather than the grid's
# (resolver_rules), and whose emissions count as primary data (pact_quality).
CONTRACTUAL_METHODS = PRIMARY_METHODS = (SUPPLIER_SPECIFIC, HYBRID)


def method_of(stored: Optional[str]) -> str:
    """The method `stored` names: any case, and the Standard's own spelling ('Spend-based')
    beside this one. No method is average data, the column's default. A text that is none
    of METHODS comes back as it reads: the resolver offers no such factor and the run
    refuses the line (resolver_rules.method_refusal), and quality scores it as unknown."""
    text = (stored or "").strip().lower().replace("-", "_").replace(" ", "_")
    return text or AVERAGE_DATA


def method_sql():
    """SQL: `method_of` the factor's stored method."""
    text = func.lower(func.trim(func.coalesce(EmissionFactor.method_type, "")))
    text = func.replace(func.replace(text, "-", "_"), " ", "_")
    return case((text == "", AVERAGE_DATA), else_=text)


def is_contractual(stored: Optional[str]) -> bool:
    return method_of(stored) in CONTRACTUAL_METHODS


def reread(frozen: Optional[str]) -> bool:
    """Whether a method a run FROZE counts in its primary-data or spend-based share only
    because it is read through `method_of`. Until then the line was in neither, so a filed
    run's shares differ from those it was filed with, and the summary and the evidence pack
    say which spelling moved them."""
    return (frozen or AVERAGE_DATA) not in METHODS and method_of(frozen) != AVERAGE_DATA \
        and method_of(frozen) in METHODS
