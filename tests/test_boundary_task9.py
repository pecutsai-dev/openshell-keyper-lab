"""Focused boundary regression test (Issue #9, task 9).

Runs in MOCK mode only (temporary SQLite store and synthetic IdentityAdapter;
no real OpenShell runtime, no real Keyper).
"""

import pytest

from approval_lab.approval_service import ApprovalService
from approval_lab.approval_store import ApprovalStore
from approval_lab.identity_adapter import Identity
from approval_lab.mock_policy_update import apply_mock_policy_update
from approval_lab.models import ApprovalError, NetworkChange


class _BlankSubjectIdentityAdapter:
    """Synthetic mock IdentityAdapter returning a blank subject with approver role."""

    def __init__(self, subject: str):
        self._subject = subject

    def authenticate(self, credential: str) -> Identity:
        return Identity(self._subject, frozenset({"network_approver"}))


@pytest.mark.parametrize("subject", ["", "   "])
def test_blank_approver_subject_is_rejected(tmp_path, subject):
    now = [1000.0]
    store = ApprovalStore(tmp_path / "approvals.sqlite3")
    service = ApprovalService(
        store,
        _BlankSubjectIdentityAdapter(subject),
        clock=lambda: now[0],
    )
    change = NetworkChange("sandbox-a", "api.example.com", 443)
    request_id = service.request(change, "Verify approver subject boundary")["request_id"]

    with pytest.raises(ApprovalError, match="approver_not_authorized"):
        service.decide(request_id, "mock-blank-subject-cred", approve=True)

    assert service.status(request_id)["status"] == "pending"
    assert store.events(request_id)[-1]["event"] == "decision_rejected"
    assert apply_mock_policy_update(service, request_id, change)["reason"] == "not_approved"


def test_consume_rejects_whitespace_only_approver_id(tmp_path):
    """The store guard holds on its own, even if a caller bypasses ApprovalService.decide()."""
    now = [1000.0]
    clock = lambda: now[0]
    store = ApprovalStore(tmp_path / "approvals.sqlite3")
    change = NetworkChange("sandbox-a", "api.example.com", 443)
    store.create("req-blank", change, "Store-level guard", now[0], now[0] + 300)
    assert store.decide("req-blank", "   ", True, clock) == "approved"

    assert store.consume("req-blank", change, clock) == "not_approved"
