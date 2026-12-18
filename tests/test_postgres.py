"""Durability on PostgreSQL (the deployment backend). Set CLAIMFIGHT_TEST_PG to run."""

import os
import uuid

import pytest

from conftest import make_runtime, new_case, run

PG = os.environ.get("CLAIMFIGHT_TEST_PG")
pytestmark = pytest.mark.skipif(not PG, reason="set CLAIMFIGHT_TEST_PG=postgresql://...")


def test_postgres_case_memory_and_pending_approval_survive_restart(tmp_settings):
    tmp_settings.database_url = PG
    user = f"u{uuid.uuid4().hex[:8]}"
    rt = make_runtime(tmp_settings)
    cid = new_case(rt, user=user)
    rid, snap = run(rt, user, cid)
    h = snap["interrupts"][0]["action_hash"]
    rt.pool.shutdown(wait=True)
    rt2 = make_runtime(tmp_settings)
    assert rt2.store.case_phi(rt2.store.get_case(cid))["member_id"] == "GPH123456789"
    assert rt2.snapshot(rid)["interrupts"][0]["action_hash"] == h
    done = rt2.decide(rid, 0, user, "patient", "approve", h, background=False)
    assert done["values"]["action_results"][0]["status"] == "executed"
    assert [e["type"] for e in rt2.store.events(cid)][-1] == "appeal_sent"
