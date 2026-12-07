from __future__ import annotations

from importlib import import_module
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from conftest import MockRowndClient
from supertokens_rownd.config import resolve_plugin_config_snapshot
from supertokens_rownd.types import RowndPluginConfig


reconciliation = import_module("supertokens_rownd.reconcile_user")
OWNER = "reconciled-owner"


@pytest.fixture
def republish(monkeypatch):
    monkeypatch.setattr(reconciliation.Supertokens, "get_instance", lambda: SimpleNamespace(supertokens_config=None))
    mocked = AsyncMock(return_value={"status": "UNCHANGED"})
    monkeypatch.setattr(reconciliation, "republish_after_migration", mocked)
    return mocked


@pytest.mark.parametrize(
    "mode,dry_run,result,should_republish",
    [
        ("dual-write", False, {"changed": True, "rownd_user_id": OWNER}, True),
        ("canonical", False, {"changed": True, "rownd_user_id": OWNER}, True),
        ("canonical", True, {"changed": True, "rownd_user_id": OWNER}, False),
        ("dual-write", False, {"changed": None, "rownd_user_id": OWNER}, True),
        ("dual-write", False, {"changed": False, "partialProgress": True, "rownd_user_id": OWNER}, True),
        ("dual-write", False, {"changed": False, "rownd_user_id": OWNER}, False),
        ("dual-write", False, {"changed": True}, False),
        ("dual-write", True, {"changed": True, "rownd_user_id": OWNER}, False),
        ("compatibility", False, {"changed": True, "rownd_user_id": OWNER}, False),
    ],
)
async def test_republish_reconciled_owner(monkeypatch, republish, mode, dry_run, result, should_republish):
    config = RowndPluginConfig(metadata_mode=mode, rownd_client=MockRowndClient())
    monkeypatch.setattr(reconciliation, "get_active_rownd_config", lambda: config)
    monkeypatch.setattr(reconciliation.Reconciliation, "run", AsyncMock(return_value=result))
    outcome = await reconciliation.reconcile_user(rownd_user_id=OWNER, dry_run=dry_run)
    assert outcome is result
    if should_republish:
        republish.assert_awaited_once_with(OWNER, {}, config)
    else:
        republish.assert_not_awaited()


async def test_republish_after_partial_reconciliation_preserves_the_error(monkeypatch, republish):
    resolve = AsyncMock(return_value={"schema": {"custom": {"type": "string"}}})
    config = RowndPluginConfig(
        metadata_mode="dual-write", rownd_client=MockRowndClient(), resolve_config=resolve,
    )
    monkeypatch.setattr(reconciliation, "get_active_rownd_config", lambda: config)

    async def run(self, *args):
        assert await resolve_plugin_config_snapshot(config, self.tenant_id, None, self.context) is self.config
        self.result["rownd_user_id"] = OWNER
        self.mutation_started = True
        raise reconciliation.AdministrativePolicyError("blocked after writing")

    monkeypatch.setattr(reconciliation.Reconciliation, "run", run)
    result = await reconciliation.reconcile_user(rownd_user_id="requested-owner", tenant_id="other")
    assert result["status"] == "BLOCKED"
    assert result["partialProgress"] is True and result["changed"] is None
    republish.assert_awaited_once()
    owner, _, resolved = republish.await_args.args
    assert owner == OWNER
    assert resolved.schema == {"custom": {"type": "string"}}
    resolve.assert_awaited_once()


async def test_reconciliation_failure_before_writing_does_not_republish(monkeypatch, republish):
    config = RowndPluginConfig(metadata_mode="dual-write", rownd_client=MockRowndClient())
    monkeypatch.setattr(reconciliation, "get_active_rownd_config", lambda: config)

    async def run(self, *args):
        self.result["rownd_user_id"] = OWNER
        raise reconciliation.AdministrativePolicyError("blocked before writing")

    monkeypatch.setattr(reconciliation.Reconciliation, "run", run)
    result = await reconciliation.reconcile_user(rownd_user_id=OWNER)
    assert result["status"] == "BLOCKED"
    assert result["changed"] is False and result["partialProgress"] is False
    republish.assert_not_awaited()


async def test_canonical_reconciliation_propagates_republish_failure(monkeypatch, republish):
    config = RowndPluginConfig(metadata_mode="canonical", rownd_client=MockRowndClient())
    monkeypatch.setattr(reconciliation, "get_active_rownd_config", lambda: config)
    monkeypatch.setattr(reconciliation.Reconciliation, "run", AsyncMock(return_value={"rownd_user_id": OWNER}))
    republish.side_effect = RuntimeError("Core write failed")
    with pytest.raises(RuntimeError, match="Core write failed"):
        await reconciliation.reconcile_user(rownd_user_id=OWNER)
