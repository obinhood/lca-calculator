"""What a reviewer's binding decision leaves in ``mapping_basis``.

POST /mappings/{id}/approve and /override read the line under the lock their write takes
(main._get_own_activity(to_decide=True), mapping_pass.read_to_decide), so a decision
another request commits meanwhile is one this request waits for and then reads: the
decision is made on the line as it is, never written over one it did not see. What is
left to decide is the basis: ``override_basis`` is what an override leaves in it.
"""
from typing import Optional

from ..models import ActivityRecord
from .pact_withdrawal import WITHDRAWN_BASES

#: Marks the basis of a suggestion an override set aside (``override_basis``).
REJECTED = "rejected:"


def override_basis(a: ActivityRecord, factor_id: int) -> Optional[str]:
    """The ``mapping_basis`` an override binding ``factor_id`` leaves on ``a``.

    A basis says how the factor it was written for matched: the suggestion while the line
    awaits review, the bound factor once bound, and the suggestion again once an override
    has set it aside as 'rejected:<basis>'. It describes the new binding only when the
    reviewer binds that very factor, which then scores as approving it (or, for a line
    already on it, as before). Bound away from the suggestion, it is kept only as the
    record of what was rejected, which dq scores as a human decision and which an override
    back to that suggestion restores: a detour through another factor cannot score the
    suggestion better than approving it. Any other basis describes a factor the line has
    left, and none is kept. A withdrawn footprint's basis (either of WITHDRAWN_BASES) says
    why the line was queued, not how any factor matched.
    """
    basis = a.mapping_basis
    if not basis or basis in WITHDRAWN_BASES:
        return None
    if basis.startswith(REJECTED):
        basis, described = basis[len(REJECTED):], a.suggested_factor_id
    elif a.mapping_status == "needs_review":
        described = a.suggested_factor_id
    else:
        described = a.factor_id
    if described is None:
        return None
    if described == factor_id:
        return basis
    return REJECTED + basis if described == a.suggested_factor_id else None
