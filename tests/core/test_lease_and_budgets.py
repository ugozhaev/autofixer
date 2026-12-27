from pathlib import Path
import tempfile
import unittest
from uuid import uuid4

from autofixer.core.budgets import (
    BudgetExceeded,
    BudgetManager,
    ConcurrencyLimitReached,
    GlobalLimits,
    KillSwitchActive,
)
from autofixer.core.lease import LeaseError, LocalLease, Superseded
from autofixer.core.models import BudgetPolicy
from autofixer.observability.store import StateStore


class TestLeaseAndBudgets(unittest.TestCase):
    def test_local_lease_excludes_second_worker_and_detects_superseding(self):
        with tempfile.TemporaryDirectory() as tmp:
            lease_dir = Path(tmp) / "leases"
            l1 = LocalLease(lease_dir)
            l2 = LocalLease(lease_dir)
            t1, t2 = str(uuid4()), str(uuid4())
            try:
                e1 = l1.acquire("board1:TASK-7", t1)
                self.assertEqual(e1, 1)
                self.assertTrue(l1.owned("board1:TASK-7"))
                with self.assertRaises(LeaseError):
                    l2.acquire("board1:TASK-7", t2)
                l1.close()

                # Re-acquire with same token and previous epoch succeeds
                e2 = l1.acquire("board1:TASK-7", t1, previous=e1)
                self.assertEqual(e2, 2)
                l1.close()

                # New owner takes over
                e3 = l2.acquire("board1:TASK-7", t2)
                self.assertEqual(e3, 3)
                l2.close()

                # Stale owner trying to resume with old token/epoch is superseded
                with self.assertRaises(Superseded):
                    l1.acquire("board1:TASK-7", t1, previous=e2)
            finally:
                l1.close()
                l2.close()

    def test_budgets_concurrency_and_kill_switch(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.db")
            try:
                mgr = BudgetManager(store, GlobalLimits(max_concurrency=2, daily_tokens=500, daily_cost_usd=5.0))
                policy = BudgetPolicy(max_tokens_per_task=200, max_cost_usd_per_task=1.5, daily_tokens=300, daily_cost_usd=3.0)

                mgr.check_allowed("p1", policy, run_id="r1", estimated_tokens=100, estimated_cost_usd=0.5)
                mgr.record_usage("p1", "r1", tokens=150, cost_usd=1.0)

                # Task limit exceeded
                with self.assertRaises(BudgetExceeded):
                    mgr.check_allowed("p1", policy, run_id="r1", estimated_tokens=60, estimated_cost_usd=0.1)

                # Project daily limit exceeded on new run
                mgr.record_usage("p1", "r2", tokens=140, cost_usd=1.0)
                with self.assertRaises(BudgetExceeded):
                    mgr.check_allowed("p1", policy, run_id="r3", estimated_tokens=20, estimated_cost_usd=0.1)

                # Kill-switch blocks immediately
                mgr.pause("p2", reason="incident")
                with self.assertRaises(KillSwitchActive):
                    mgr.check_allowed("p2", policy)
                mgr.resume("p2")
                mgr.check_allowed("p2", policy)

                # Concurrency caps enforced
                with mgr.acquire_slot("p2", 1):
                    with self.assertRaises(ConcurrencyLimitReached):
                        with mgr.acquire_slot("p2", 1):
                            pass
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
