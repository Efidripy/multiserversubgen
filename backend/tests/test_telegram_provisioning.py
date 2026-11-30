from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone

import pytest


sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from services.db_bootstrap import connect, init_db
from services.telegram_provisioning import (
    ClientManagerLegacyDiscovery,
    ClientManagerProvisioningPort,
    ProvisioningRemoteError,
    RemoteClient,
    TelegramExistingDiscoveryWorker,
    TelegramProvisioningWorker,
)
from services.telegram_registry import TelegramRegistry


class FakeProvisioningPort:
    def __init__(self, *, add_error: Exception | None = None, compatible: bool = True):
        self.clients: list[RemoteClient] = []
        self.add_calls: list[dict] = []
        self.add_error = add_error
        self.compatible = compatible

    def supports_fixed_contract(self, *, node, inbound_id):
        assert inbound_id == 1
        return self.compatible

    def list_clients(self, *, node, inbound_id, email):
        assert inbound_id == 1
        return [client for client in self.clients if client.email == email]

    def add_client(self, *, node, inbound_id, client):
        assert inbound_id == 1
        self.add_calls.append(client)
        if self.add_error:
            raise self.add_error
        self.clients.append(
            RemoteClient(
                client_id=client["id"], email=client["email"], sub_id=client["subId"],
                flow=client["flow"], enabled=client["enable"],
            )
        )

    def set_client_enabled(self, *, node, inbound_id, client_id, enabled):
        self.clients = [RemoteClient(c.client_id, c.email, c.sub_id, c.flow, enabled)
                        if c.client_id == client_id else c for c in self.clients]


def _backfill_job(tmp_path):
    db_path, approval, attempt = _queued_job(tmp_path)
    with connect(db_path) as conn:
        conn.execute("UPDATE telegram_provisioning_jobs SET trigger = 'node_backfill' WHERE id = ?", (approval.job_id,))
    return db_path, approval, attempt


def _add_backfill_binding(db_path, state):
    with connect(db_path) as conn:
        customer_id = conn.execute("SELECT customer_id FROM telegram_provisioning_jobs").fetchone()[0]
        conn.execute(
            """INSERT INTO customer_node_bindings
               (customer_id, node_id, inbound_id, remote_client_id, remote_sub_id, remote_email,
                source, management_state, desired_enabled, last_enabled)
               VALUES (?, 1, 1, 'old-id', 'old-sub', 'worker-user', 'bot_provisioned', ?, 0, 0)""",
            (customer_id, state),
        )


def test_node_offline_bot_worker_preserves_binding(tmp_path):
    db_path, _, _ = _backfill_job(tmp_path)
    _add_backfill_binding(db_path, "confirmed")

    class OfflinePort(FakeProvisioningPort):
        def list_clients(self, **kwargs):
            raise ProvisioningRemoteError("offline")

    with connect(db_path) as conn:
        before = conn.execute("SELECT * FROM customer_node_bindings").fetchall()
    port = OfflinePort()
    assert _worker(db_path, port).run_once().outcome == "ambiguous"
    assert port.add_calls == []
    with connect(db_path) as conn:
        assert conn.execute("SELECT * FROM customer_node_bindings").fetchall() == before


def test_backfill_adopts_over_missing_binding(tmp_path):
    db_path, approval, _ = _backfill_job(tmp_path)
    _add_backfill_binding(db_path, "missing")
    port = FakeProvisioningPort()
    port.clients = [RemoteClient("existing-id", "worker-user", "existing-sub", "xtls-rprx-vision", True)]

    assert _worker(db_path, port).run_once().outcome == "succeeded"
    with connect(db_path) as conn:
        rows = conn.execute(
            "SELECT remote_client_id, remote_sub_id, remote_email, management_state, "
            "desired_enabled, last_enabled, last_confirmed_at FROM customer_node_bindings"
        ).fetchall()
    assert len(rows) == 1
    assert rows[0][:6] == ("existing-id", "existing-sub", "worker-user", "confirmed", 1, 1)
    assert rows[0][6] is not None
    assert TelegramRegistry(db_path).get_provisioning_job(approval.job_id).attempts[0].status == "succeeded"


def test_backfill_enables_disabled_client_with_missing_binding(tmp_path):
    db_path, _, _ = _backfill_job(tmp_path)
    _add_backfill_binding(db_path, "missing")
    port = FakeProvisioningPort()
    port.clients = [RemoteClient("existing-id", "worker-user", "existing-sub", "xtls-rprx-vision", False)]

    assert _worker(db_path, port).run_once().outcome == "succeeded"
    assert port.clients[0].enabled is True
    with connect(db_path) as conn:
        assert conn.execute(
            "SELECT management_state, desired_enabled, last_enabled FROM customer_node_bindings"
        ).fetchone() == ("confirmed", 1, 1)


def test_backfill_rejects_different_confirmed_binding_without_panel_write(tmp_path):
    db_path, approval, _ = _backfill_job(tmp_path)
    _add_backfill_binding(db_path, "confirmed")

    class NoWritesPort(FakeProvisioningPort):
        def set_client_enabled(self, **kwargs):
            pytest.fail("panel must not be modified")

    port = NoWritesPort()
    port.clients = [RemoteClient("existing-id", "worker-user", "existing-sub", "xtls-rprx-vision", False)]
    assert _worker(db_path, port).run_once().outcome == "failed"
    attempt = TelegramRegistry(db_path).get_provisioning_job(approval.job_id).attempts[0]
    assert attempt.error_code == "identity_conflict"
    assert "different remote client" in attempt.error_summary
    assert port.add_calls == []
    with connect(db_path) as conn:
        assert conn.execute("SELECT remote_client_id FROM customer_node_bindings").fetchone()[0] == "old-id"


def test_backfill_local_write_failure_does_not_change_panel(tmp_path):
    db_path, approval, _ = _backfill_job(tmp_path)
    _add_backfill_binding(db_path, "missing")
    with connect(db_path) as conn:
        conn.execute("""CREATE TRIGGER reject_binding_update BEFORE UPDATE ON customer_node_bindings
                        BEGIN SELECT RAISE(ABORT, 'binding update rejected'); END""")
    port = FakeProvisioningPort()
    port.clients = [RemoteClient("existing-id", "worker-user", "existing-sub", "xtls-rprx-vision", False)]

    assert _worker(db_path, port).run_once().outcome == "failed"
    assert port.clients[0].enabled is False
    assert TelegramRegistry(db_path).get_provisioning_job(approval.job_id).attempts[0].error_code == "local_binding_conflict"


def test_backfill_exact_remote_rejects_different_confirmed_binding(tmp_path):
    db_path, approval, desired = _backfill_job(tmp_path)
    _add_backfill_binding(db_path, "confirmed")
    port = FakeProvisioningPort()
    port.clients = [RemoteClient(desired[1], "worker-user", desired[2], "xtls-rprx-vision", False)]

    assert _worker(db_path, port).run_once().outcome == "failed"
    assert port.clients[0].enabled is False
    assert TelegramRegistry(db_path).get_provisioning_job(approval.job_id).attempts[0].error_code == "identity_conflict"


def test_node_backfill_adopts_existing_client_and_subscription_link(tmp_path, monkeypatch):
    from services import subscription_links

    db_path, approval, _ = _backfill_job(tmp_path)
    port = FakeProvisioningPort()
    port.clients.append(RemoteClient("existing-id", "worker-user", "existing-sub", "xtls-rprx-vision", False))
    assert _worker(db_path, port).run_once().outcome == "succeeded"
    assert port.add_calls == []
    assert port.clients[0].enabled is True
    with connect(db_path) as conn:
        assert conn.execute("SELECT remote_client_id, remote_sub_id, source, desired_enabled, last_enabled FROM customer_node_bindings").fetchone() == ("existing-id", "existing-sub", "admin_confirmed", 1, 1)
        assert conn.execute("SELECT event_type FROM telegram_audit_log WHERE event_type = 'drift_binding_adopted'").fetchone()
    assert TelegramRegistry(db_path).get_provisioning_job(approval.job_id).attempts[0].status == "succeeded"
    monkeypatch.setattr(subscription_links, "fetch_inbounds", lambda node: [{
        "protocol": "vless", "port": 443, "settings": {"clients": [{"id": "existing-id", "email": "worker-user", "flow": "xtls-rprx-vision"}]},
        "streamSettings": {"security": "tls"},
    }])
    subscription_links.invalidate_subscription_cache()
    links = subscription_links.get_links_filtered([{"id": 1, "name": "edge-test", "ip": "example.test"}], "worker-user")
    assert any("vless://existing-id@example.test:" in link for link in links)


def test_node_backfill_duplicate_email_reports_count(tmp_path):
    db_path, approval, _ = _backfill_job(tmp_path)
    port = FakeProvisioningPort()
    port.clients = [RemoteClient(str(i), "worker-user", "sub", "xtls-rprx-vision", True) for i in range(2)]
    assert _worker(db_path, port).run_once().outcome == "failed"
    attempt = TelegramRegistry(db_path).get_provisioning_job(approval.job_id).attempts[0]
    assert attempt.error_code == "identity_conflict"
    assert "2 записей" in attempt.error_summary
    assert not port.add_calls


def test_node_backfill_wrong_flow_reports_safe_reason(tmp_path):
    db_path, approval, _ = _backfill_job(tmp_path)
    port = FakeProvisioningPort()
    port.clients = [RemoteClient("id", "worker-user", "sub", "private-value", True)]
    assert _worker(db_path, port).run_once().outcome == "failed"
    attempt = TelegramRegistry(db_path).get_provisioning_job(approval.job_id).attempts[0]
    assert attempt.error_code == "identity_conflict"
    assert "flow" in attempt.error_summary and "private-value" not in attempt.error_summary


def test_node_backfill_creates_missing_client(tmp_path):
    db_path, _, _ = _backfill_job(tmp_path)
    port = FakeProvisioningPort()
    assert _worker(db_path, port).run_once().outcome == "succeeded"
    assert len(port.add_calls) == 1


def test_legacy_discovery_fails_closed_when_any_enabled_node_cannot_be_read():
    class ClientManager:
        def __init__(self):
            self.read_node_ids: list[int] = []

        def get_node_clients_strict(self, node):
            self.read_node_ids.append(node["id"])
            if node["id"] == 2:
                raise RuntimeError("temporary panel error")
            return [{"id": "legacy-client", "email": "legacy-user", "inbound_id": 1, "enable": True}]

    client_manager = ClientManager()
    discovery = ClientManagerLegacyDiscovery(
        client_manager=client_manager,
        list_nodes=lambda: [
            {"id": 1, "name": "edge-a", "enabled": True},
            {"id": 2, "name": "edge-b", "enabled": True},
        ],
    )

    with pytest.raises(ProvisioningRemoteError, match="incomplete"):
        discovery.discover("legacy-user")

    assert client_manager.read_node_ids == [1, 2]


def _queued_job(tmp_path, *, validity_days: int = 0):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    with connect(db_path) as conn:
        conn.execute("INSERT INTO nodes (id, name, enabled, read_only) VALUES (1, 'edge-a', 1, 0)")
        conn.execute(
            """
            INSERT INTO telegram_node_policies
                (node_id, provisioning_enabled, total_bytes, validity_days, client_enabled)
            VALUES (1, 1, 123, ?, 1)
            """,
            (validity_days,),
        )
    registry = TelegramRegistry(db_path)
    registry.get_or_create_identity(
        telegram_user_id=55, chat_id=55, username="worker-user", first_name=None, last_name=None
    )
    pending = registry.create_pending_application(55)
    approval = registry.approve_new_application(
        telegram_user_id=55,
        expected_identity_version=pending.identity.row_version,
        email_display=None,
        idempotency_key="worker-approval",
        approved_by="admin",
    )
    with connect(db_path) as conn:
        attempt = conn.execute(
            """
            SELECT id, desired_client_id, desired_sub_id, desired_expiry_time
            FROM telegram_provisioning_attempts WHERE job_id = ?
            """,
            (approval.job_id,),
        ).fetchone()
    return db_path, approval, attempt


def _worker(db_path, port, *, now=None, node=None):
    return TelegramProvisioningWorker(
        db_path=db_path,
        node_loader=lambda _node_id: node if node is not None else {"id": 1, "enabled": 1, "read_only": 0},
        port=port,
        worker_id="test-worker",
        now=now or (lambda: datetime(2026, 1, 1, tzinfo=timezone.utc)),
    )


def test_unreachable_provisioning_node_retries_with_backoff_without_blocking_other_node(tmp_path):
    db_path, approval, _ = _queued_job(tmp_path)
    with connect(db_path) as conn:
        conn.execute("INSERT INTO nodes (id, name, enabled, read_only) VALUES (2, 'edge-b', 1, 0)")
        conn.execute(
            """INSERT INTO telegram_provisioning_attempts
               (job_id, node_id, desired_client_id, desired_sub_id, policy_version)
               SELECT job_id, 2, desired_client_id, desired_sub_id, policy_version
               FROM telegram_provisioning_attempts WHERE job_id = ?""", (approval.job_id,)
        )

    class Port(FakeProvisioningPort):
        def list_clients(self, *, node, inbound_id, email):
            if node["id"] == 1:
                raise ProvisioningRemoteError("offline")
            return super().list_clients(node=node, inbound_id=inbound_id, email=email)

    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    worker = TelegramProvisioningWorker(
        db_path=db_path, node_loader=lambda node_id: {"id": node_id}, port=Port(),
        worker_id="test", now=lambda: now,
    )
    delays = []
    for index in range(5):
        assert worker.run_once().processed
        with connect(db_path) as conn:
            status, code, next_at = conn.execute(
                "SELECT status, error_code, next_attempt_at FROM telegram_provisioning_attempts WHERE job_id = ? AND node_id = 1",
                (approval.job_id,),
            ).fetchone()
        if index < 4:
            assert status == "ambiguous"
            delays.append((datetime.fromisoformat(next_at) - now.replace(tzinfo=None)).total_seconds())
            if index == 0:
                assert worker.run_once().outcome == "succeeded"
            assert not worker.run_once().processed
            now += timedelta(hours=1)
    assert delays == sorted(delays) and len(set(delays)) == 4
    assert (status, code, next_at) == ("failed", "node_unreachable", None)
    with connect(db_path) as conn:
        assert conn.execute("SELECT status, finished_at IS NOT NULL FROM telegram_provisioning_jobs WHERE id = ?", (approval.job_id,)).fetchone() == ("partial", 1)


def test_second_node_is_processed_after_first_node_exhausts_retries(tmp_path):
    db_path, approval, _ = _queued_job(tmp_path)
    with connect(db_path) as conn:
        conn.execute("INSERT INTO nodes (id, name, enabled, read_only) VALUES (2, 'edge-b', 1, 0)")
        conn.execute(
            """INSERT INTO telegram_provisioning_attempts
               (job_id, node_id, desired_client_id, desired_sub_id, policy_version, next_attempt_at)
               SELECT job_id, 2, desired_client_id, desired_sub_id, policy_version, '2099-01-01 00:00:00'
               FROM telegram_provisioning_attempts WHERE job_id = ?""", (approval.job_id,)
        )

    class Port(FakeProvisioningPort):
        def list_clients(self, *, node, inbound_id, email):
            if node["id"] == 1:
                raise ProvisioningRemoteError("offline")
            return super().list_clients(node=node, inbound_id=inbound_id, email=email)

    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    worker = TelegramProvisioningWorker(
        db_path=db_path, node_loader=lambda node_id: {"id": node_id}, port=Port(),
        worker_id="test", now=lambda: now,
    )
    for _ in range(5):
        assert worker.run_once().processed
        now += timedelta(hours=1)

    with connect(db_path) as conn:
        assert conn.execute(
            "SELECT status, error_code, attempt_count FROM telegram_provisioning_attempts WHERE job_id = ? AND node_id = 1",
            (approval.job_id,),
        ).fetchone() == ("failed", "node_unreachable", 5)
        assert conn.execute(
            "SELECT status FROM telegram_provisioning_jobs WHERE id = ?", (approval.job_id,)
        ).fetchone()[0] != "running"
        conn.execute(
            "UPDATE telegram_provisioning_attempts SET next_attempt_at = NULL WHERE job_id = ? AND node_id = 2",
            (approval.job_id,),
        )

    assert worker.run_once().outcome == "succeeded"
    with connect(db_path) as conn:
        assert conn.execute(
            "SELECT status FROM telegram_provisioning_attempts WHERE job_id = ? AND node_id = 2", (approval.job_id,)
        ).fetchone()[0] == "succeeded"
        assert conn.execute(
            "SELECT status, finished_at IS NOT NULL FROM telegram_provisioning_jobs WHERE id = ?", (approval.job_id,)
        ).fetchone() == ("partial", 1)


def test_cancelled_provisioning_job_is_not_claimed(tmp_path):
    db_path, approval, _ = _queued_job(tmp_path)
    with connect(db_path) as conn:
        conn.execute("UPDATE telegram_provisioning_jobs SET status = 'cancelled' WHERE id = ?", (approval.job_id,))
    port = FakeProvisioningPort()
    assert not _worker(db_path, port).run_once().processed
    assert port.add_calls == []


def _deferred_discovery_worker(db_path, manager, nodes, *, now):
    discovery = ClientManagerLegacyDiscovery(client_manager=manager, list_nodes=lambda: nodes)
    return TelegramExistingDiscoveryWorker(
        db_path=db_path,
        node_loader=lambda node_id: next((node for node in nodes if node["id"] == node_id), None),
        discovery=discovery,
        worker_id="test-existing-discovery",
        now=now,
    )


def test_deferred_existing_discovery_retries_only_offline_target_then_blocks_after_five(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    nodes = [
        {"id": 1, "name": "edge-online", "enabled": 1, "read_only": 0},
        {"id": 2, "name": "edge-offline", "enabled": 1, "read_only": 0},
    ]
    with connect(db_path) as conn:
        conn.executemany("INSERT INTO nodes (id, name, enabled, read_only) VALUES (?, ?, ?, ?)",
                         [(node["id"], node["name"], node["enabled"], node["read_only"]) for node in nodes])
        conn.executemany(
            "INSERT INTO telegram_node_policies (node_id, provisioning_enabled) VALUES (?, 1)",
            [(node["id"],) for node in nodes],
        )
    registry = TelegramRegistry(db_path)
    registry.get_or_create_identity(telegram_user_id=91, chat_id=91, username="legacy-user", first_name=None, last_name=None)
    pending = registry.create_pending_application(91)
    queued = registry.queue_deferred_existing_discovery(
        telegram_user_id=91, email_display="legacy-user", expected_identity_version=pending.identity.row_version,
        idempotency_key="defer-legacy-91", approved_by="admin",
    )

    class Manager:
        calls: list[int] = []
        offline = True

        def get_node_clients_strict(self, node):
            self.calls.append(node["id"])
            if node["id"] == 2 and self.offline:
                raise RuntimeError("offline")
            return [{"id": "legacy-id", "subId": "legacy-sub", "email": "legacy-user", "inbound_id": 1, "enable": True}]

    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    manager = Manager()
    worker = _deferred_discovery_worker(db_path, manager, nodes, now=lambda: now)
    assert worker.run_once().outcome == "confirmed_match"
    assert worker.run_once().outcome == "deferred"
    # The first node never re-enters the queue while the second follows its own retry schedule.
    assert manager.calls == [1, 2]
    for _ in range(4):
        now += timedelta(hours=1)
        assert worker.run_once().outcome == "deferred"
    status = registry.get_existing_discovery_job(queued.discovery_job_id)
    assert status.status == "succeeded"
    assert [(target.node_id, target.status, target.attempt_count) for target in status.targets] == [
        (1, "confirmed_match", 1), (2, "blocked_after_retry_limit", 5),
    ]
    with connect(db_path) as conn:
        assert conn.execute("SELECT remote_snapshot_ready FROM telegram_identities WHERE telegram_user_id = 91").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM customer_node_bindings WHERE node_id = 1").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM customer_node_bindings WHERE node_id = 2").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM telegram_provisioning_jobs").fetchone()[0] == 0
    # A terminal target does not retry itself.  Only an operator can reset the
    # selected target, leaving the already confirmed target untouched.
    manager.offline = False
    recovered = registry.recover_existing_discovery_target(
        job_id=queued.discovery_job_id, node_id=2, expected_job_version=status.row_version,
        idempotency_key="recover-legacy-91-node-2", requested_by="admin",
    )
    assert recovered.targets[0].status == "confirmed_match"
    assert recovered.targets[1].status == "pending"
    now += timedelta(hours=1)
    assert worker.run_once().outcome == "confirmed_match"
    assert registry.get_existing_discovery_job(queued.discovery_job_id).status == "succeeded"
    assert registry.get_customer_access(91).initial_provisioning_ready is True


def test_deferred_existing_discovery_enables_access_only_after_complete_snapshot(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    nodes = [{"id": 1, "name": "edge-a", "enabled": 1, "read_only": 0}, {"id": 2, "name": "edge-b", "enabled": 1, "read_only": 0}]
    with connect(db_path) as conn:
        conn.executemany("INSERT INTO nodes (id, name, enabled, read_only) VALUES (?, ?, ?, ?)",
                         [(node["id"], node["name"], node["enabled"], node["read_only"]) for node in nodes])
        conn.executemany(
            "INSERT INTO telegram_node_policies (node_id, provisioning_enabled) VALUES (?, 1)",
            [(node["id"],) for node in nodes],
        )
    registry = TelegramRegistry(db_path)
    registry.get_or_create_identity(telegram_user_id=92, chat_id=92, username="legacy-user", first_name=None, last_name=None)
    pending = registry.create_pending_application(92)
    queued = registry.queue_deferred_existing_discovery(
        telegram_user_id=92, email_display="legacy-user", expected_identity_version=pending.identity.row_version,
        idempotency_key="defer-legacy-92", approved_by="admin",
    )

    class Manager:
        def get_node_clients_strict(self, node):
            if node["id"] == 1:
                return [{"id": "legacy-id", "subId": "legacy-sub", "email": "legacy-user", "inbound_id": 1, "enable": True}]
            return []

    worker = _deferred_discovery_worker(db_path, Manager(), nodes, now=lambda: datetime(2026, 1, 1, tzinfo=timezone.utc))
    assert worker.run_once().outcome == "confirmed_match"
    assert worker.run_once().outcome == "provisioning_queued"
    # A matching target must not release access while another immutable target
    # is still awaiting its durable provisioning result.
    assert registry.get_customer_access(92).initial_provisioning_ready is False
    port = FakeProvisioningPort()
    assert _worker(db_path, port, node={"id": 2, "enabled": 1, "read_only": 0}).run_once().outcome == "succeeded"
    assert len(port.add_calls) == 1
    status = registry.get_existing_discovery_job(queued.discovery_job_id)
    assert status.status == "succeeded"
    assert registry.get_customer_access(92).initial_provisioning_ready is True
    assert status.targets[1].status == "provisioned"
    with connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM customer_node_bindings WHERE node_id = 2").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM telegram_provisioning_jobs").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM telegram_outbox WHERE event_type = 'user_existing_access_approved'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM telegram_outbox WHERE event_type = 'user_node_added'").fetchone()[0] == 0



@pytest.mark.parametrize("provision_first", [True, False])
@pytest.mark.parametrize("last_target", ["offline", "conflict"])
def test_existing_discovery_partial_completion_and_conflict(tmp_path, provision_first, last_target):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    nodes = [{"id": i, "name": f"edge-{i}", "enabled": 1, "read_only": 0} for i in range(1, 5)]
    with connect(db_path) as conn:
        conn.executemany("INSERT INTO nodes (id, name, enabled, read_only) VALUES (?, ?, 1, 0)",
                         [(n["id"], n["name"]) for n in nodes])
        conn.executemany("INSERT INTO telegram_node_policies (node_id, provisioning_enabled) VALUES (?, 1)",
                         [(n["id"],) for n in nodes])
    registry = TelegramRegistry(db_path)
    registry.get_or_create_identity(telegram_user_id=94, chat_id=94, username="legacy-user", first_name=None, last_name=None)
    pending = registry.create_pending_application(94)
    queued = registry.queue_deferred_existing_discovery(
        telegram_user_id=94, email_display="legacy-user", expected_identity_version=pending.identity.row_version,
        idempotency_key="defer-legacy-94", approved_by="admin",
    )

    class Manager:
        def get_node_clients_strict(self, node):
            if node["id"] == 4:
                if last_target == "offline":
                    raise RuntimeError("offline")
                return [{"id": "one", "subId": "one", "email": "legacy-user", "inbound_id": 1, "enable": True},
                        {"id": "two", "subId": "two", "email": "legacy-user", "inbound_id": 1, "enable": True}]
            if node["id"] == 3:
                return []
            return [{"id": f"id-{node['id']}", "subId": f"sub-{node['id']}",
                     "email": "legacy-user", "inbound_id": 1, "enable": True}]

    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    discovery = _deferred_discovery_worker(db_path, Manager(), nodes, now=lambda: now)
    assert [discovery.run_once().outcome for _ in range(3)] == ["confirmed_match", "confirmed_match", "provisioning_queued"]
    provision = _worker(db_path, FakeProvisioningPort(), now=lambda: now, node=nodes[2])
    if provision_first:
        assert provision.run_once().outcome == "succeeded"
    discovery.run_once()
    if last_target == "offline":
        for _ in range(4):
            now += timedelta(hours=1)
            discovery.run_once()
    if not provision_first:
        assert provision.run_once().outcome == "succeeded"
    expected = "succeeded" if last_target == "offline" else "failed"
    assert registry.get_existing_discovery_job(queued.discovery_job_id).status == expected
    with connect(db_path) as conn:
        assert conn.execute("SELECT remote_snapshot_ready FROM telegram_identities WHERE telegram_user_id = 94").fetchone()[0] == (expected == "succeeded")
        assert conn.execute("SELECT COUNT(*) FROM telegram_outbox WHERE event_type = 'user_existing_access_approved'").fetchone()[0] == (expected == "succeeded")
        assert conn.execute("SELECT COUNT(*) FROM telegram_outbox WHERE event_type = 'user_node_added'").fetchone()[0] == 0


def test_existing_discovery_all_offline_fails(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    node = {"id": 1, "name": "offline", "enabled": 1, "read_only": 0}
    with connect(db_path) as conn:
        conn.execute("INSERT INTO nodes (id, name, enabled, read_only) VALUES (1, 'offline', 1, 0)")
        conn.execute("INSERT INTO telegram_node_policies (node_id, provisioning_enabled) VALUES (1, 1)")
    registry = TelegramRegistry(db_path)
    registry.get_or_create_identity(telegram_user_id=95, chat_id=95, username="legacy-user", first_name=None, last_name=None)
    pending = registry.create_pending_application(95)
    queued = registry.queue_deferred_existing_discovery(
        telegram_user_id=95, email_display="legacy-user", expected_identity_version=pending.identity.row_version,
        idempotency_key="defer-legacy-95", approved_by="admin",
    )

    class Manager:
        def get_node_clients_strict(self, node):
            raise RuntimeError("offline")

    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    discovery = _deferred_discovery_worker(db_path, Manager(), [node], now=lambda: now)
    for _ in range(5):
        discovery.run_once()
        now += timedelta(hours=1)
    assert registry.get_existing_discovery_job(queued.discovery_job_id).status == "failed"
    with connect(db_path) as conn:
        assert conn.execute("SELECT remote_snapshot_ready FROM telegram_identities WHERE telegram_user_id = 95").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM telegram_outbox WHERE event_type = 'user_existing_access_approved'").fetchone()[0] == 0


@pytest.mark.parametrize("with_match", [False, True])
def test_existing_absent_target_stops_durable_provisioning_after_five_failures(tmp_path, with_match):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    node = {"id": 1, "name": "edge-a", "enabled": 1, "read_only": 0}
    with connect(db_path) as conn:
        conn.execute("INSERT INTO nodes (id, name, enabled, read_only) VALUES (1, 'edge-a', 1, 0)")
        conn.execute("INSERT INTO telegram_node_policies (node_id, provisioning_enabled) VALUES (1, 1)")
        if with_match:
            conn.execute("INSERT INTO nodes (id, name, enabled, read_only) VALUES (2, 'edge-b', 1, 0)")
            conn.execute("INSERT INTO telegram_node_policies (node_id, provisioning_enabled) VALUES (2, 1)")
    registry = TelegramRegistry(db_path)
    registry.get_or_create_identity(telegram_user_id=93, chat_id=93, username="legacy-user", first_name=None, last_name=None)
    pending = registry.create_pending_application(93)
    queued = registry.queue_deferred_existing_discovery(
        telegram_user_id=93, email_display="legacy-user", expected_identity_version=pending.identity.row_version,
        idempotency_key="defer-legacy-93", approved_by="admin",
    )

    class EmptyManager:
        @staticmethod
        def get_node_clients_strict(target_node):
            if target_node["id"] == 2:
                return [{"id": "legacy-id", "subId": "legacy-sub", "email": "legacy-user", "inbound_id": 1, "enable": True}]
            return []

    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    nodes = [node] + ([{"id": 2, "name": "edge-b", "enabled": 1, "read_only": 0}] if with_match else [])
    discovery = _deferred_discovery_worker(db_path, EmptyManager(), nodes, now=lambda: now)
    assert discovery.run_once().outcome == "provisioning_queued"
    if with_match:
        assert discovery.run_once().outcome == "confirmed_match"
    assert registry.get_existing_discovery_job(queued.discovery_job_id).status == "partial"
    assert registry.get_customer_access(93).initial_provisioning_ready is False
    port = FakeProvisioningPort(add_error=ProvisioningRemoteError("offline"))
    worker = _worker(db_path, port, now=lambda: now, node=node)
    for _ in range(5):
        assert worker.run_once().outcome == "ambiguous"
        now += timedelta(hours=1)
    status = registry.get_existing_discovery_job(queued.discovery_job_id)
    assert status.targets[0].status == "blocked_after_retry_limit"
    assert status.targets[0].attempt_count == 5
    assert status.status == ("succeeded" if with_match else "failed")
    assert registry.get_customer_access(93).initial_provisioning_ready is with_match
    with connect(db_path) as conn:
        assert conn.execute("SELECT status FROM telegram_provisioning_attempts").fetchone()[0] == "failed"
        assert conn.execute("SELECT COUNT(*) FROM customer_node_bindings").fetchone()[0] == int(with_match)
        assert conn.execute("SELECT COUNT(*) FROM telegram_outbox WHERE event_type = 'user_existing_access_approved'").fetchone()[0] == int(with_match)
        assert conn.execute("SELECT COUNT(*) FROM telegram_outbox WHERE event_type = 'user_node_added'").fetchone()[0] == 0


def test_worker_reads_then_creates_then_confirms_exact_binding_with_fixed_contract(tmp_path):
    db_path, approval, attempt = _queued_job(tmp_path, validity_days=7)
    port = FakeProvisioningPort()

    outcome = _worker(db_path, port).run_once()

    assert outcome.outcome == "succeeded"
    assert len(port.add_calls) == 1
    assert port.add_calls[0] == {
        "id": attempt[1],
        "email": "worker-user",
        "subId": attempt[2],
        "flow": "xtls-rprx-vision",
        "totalGB": 123,
        "expiryTime": attempt[3],
        "enable": True,
    }
    assert attempt[3] > 0
    with connect(db_path) as conn:
        assert conn.execute("SELECT status FROM telegram_provisioning_jobs WHERE id = ?", (approval.job_id,)).fetchone()[0] == "succeeded"
        assert conn.execute(
            "SELECT event_type, entity_id FROM telegram_outbox WHERE event_type = 'user_provisioning_completed'"
        ).fetchone() == ("user_provisioning_completed", "55")
        binding = conn.execute(
            "SELECT remote_client_id, remote_sub_id, remote_email, desired_enabled FROM customer_node_bindings"
        ).fetchone()
    assert binding == (attempt[1], attempt[2], "worker-user", 1)


def test_worker_replaces_a_confirmed_missing_binding_after_explicit_readd(tmp_path):
    db_path, _approval, attempt = _queued_job(tmp_path)
    with connect(db_path) as conn:
        customer_id = conn.execute(
            "SELECT customer_id FROM telegram_identities WHERE telegram_user_id = 55"
        ).fetchone()[0]
        conn.execute(
            """
            INSERT INTO customer_node_bindings
                (customer_id, node_id, inbound_id, remote_client_id, remote_sub_id, remote_email,
                 source, management_state, desired_enabled, last_enabled)
            VALUES (?, 1, 1, 'obsolete-client', 'obsolete-sub', 'worker-user',
                    'bot_provisioned', 'missing', 0, NULL)
            """,
            (customer_id,),
        )

    outcome = _worker(db_path, FakeProvisioningPort()).run_once()

    assert outcome.outcome == "succeeded"
    with connect(db_path) as conn:
        binding = conn.execute(
            "SELECT remote_client_id, remote_sub_id, management_state, desired_enabled "
            "FROM customer_node_bindings"
        ).fetchone()
    assert binding == (attempt[1], attempt[2], "confirmed", 1)


def test_legacy_provisioning_job_notify_migration_defaults_to_enabled(tmp_path):
    db_path, approval, _attempt = _queued_job(tmp_path)
    with connect(db_path) as conn:
        conn.execute("ALTER TABLE telegram_provisioning_jobs DROP COLUMN notify_user")
    init_db(db_path)
    init_db(db_path)
    with connect(db_path) as conn:
        assert conn.execute(
            "SELECT notify_user FROM telegram_provisioning_jobs WHERE id = ?", (approval.job_id,)
        ).fetchone()[0] == 1


@pytest.mark.parametrize("notify", [True, False])
def test_node_backfill_notifies_only_that_another_named_server_was_added(tmp_path, notify):
    db_path = str(tmp_path / "node-backfill.db")
    init_db(db_path)
    with connect(db_path) as conn:
        conn.execute("INSERT INTO nodes (id, name, enabled, read_only) VALUES (1, 'edge-eu', 1, 0)")
        conn.execute("INSERT INTO telegram_node_policies (node_id, provisioning_enabled) VALUES (1, 1)")
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(
        email_display="node-backfill-user", origin="telegram",
        email_source="telegram_username", public_code="node-backfill-user",
    )
    registry.get_or_create_identity(
        telegram_user_id=55, chat_id=55, username="node-backfill-user", first_name=None, last_name=None
    )
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = 55",
            (customer_id,),
        )
    queued = registry.queue_customer_node_add(
        customer_id=customer_id, node_id=1, expected_customer_version=1,
        idempotency_key="single-node-backfill", created_by="admin",
    )
    if not notify:
        with connect(db_path) as conn:
            conn.execute("UPDATE telegram_provisioning_jobs SET notify_user = 0 WHERE id = ?", (queued.job_id,))

    assert _worker(db_path, FakeProvisioningPort()).run_once().outcome == "succeeded"
    with connect(db_path) as conn:
        events = conn.execute(
            "SELECT event_type, entity_id, payload_json FROM telegram_outbox ORDER BY id"
        ).fetchall()
        status = conn.execute("SELECT status FROM telegram_provisioning_jobs WHERE id = ?", (queued.job_id,)).fetchone()[0]
    assert events == ([("user_node_added", "55", '{"node_name":"edge-eu"}')] if notify else [])
    assert status == "succeeded"
    assert queued.status == "queued"


def test_worker_never_adds_when_exact_email_is_already_owned_by_another_remote_client(tmp_path):
    db_path, approval, _attempt = _queued_job(tmp_path)
    port = FakeProvisioningPort()
    port.clients.append(
        RemoteClient("other-id", "worker-user", "other-sub", "xtls-rprx-vision", True)
    )

    outcome = _worker(db_path, port).run_once()

    assert outcome.outcome == "failed"
    assert port.add_calls == []
    with connect(db_path) as conn:
        assert conn.execute("SELECT status FROM telegram_provisioning_jobs WHERE id = ?", (approval.job_id,)).fetchone()[0] == "failed"
        assert conn.execute("SELECT error_code FROM telegram_provisioning_attempts").fetchone()[0] == "identity_conflict"


def test_uncertain_add_is_marked_ambiguous_and_is_not_replayed_immediately(tmp_path):
    db_path, approval, _attempt = _queued_job(tmp_path)
    port = FakeProvisioningPort(add_error=ProvisioningRemoteError("connection reset"))
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    worker = _worker(db_path, port, now=lambda: now)

    first = worker.run_once()
    second = worker.run_once()

    assert first.outcome == "ambiguous"
    assert second.processed is False
    assert len(port.add_calls) == 1
    with connect(db_path) as conn:
        assert conn.execute("SELECT status FROM telegram_provisioning_jobs WHERE id = ?", (approval.job_id,)).fetchone()[0] == "partial"
        row = conn.execute("SELECT status, error_code, next_attempt_at FROM telegram_provisioning_attempts").fetchone()
    assert row[0] == "ambiguous"
    assert row[1] == "remote_add_uncertain"
    assert row[2] is not None


def test_expired_running_lease_is_recovered_by_a_new_worker_without_blind_add(tmp_path):
    db_path, approval, attempt = _queued_job(tmp_path)
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_provisioning_jobs SET status = 'running', lease_owner = 'dead', lease_until = ? WHERE id = ?",
            ((datetime(2026, 1, 1) - timedelta(seconds=1)).isoformat(sep=" "), approval.job_id),
        )
    port = FakeProvisioningPort()
    port.clients.append(RemoteClient(attempt[1], "worker-user", attempt[2], "xtls-rprx-vision", True))

    outcome = _worker(db_path, port).run_once()

    assert outcome.outcome == "succeeded"
    assert port.add_calls == []


def test_expired_creating_attempt_is_reconciled_before_any_retry_write(tmp_path):
    db_path, approval, attempt = _queued_job(tmp_path)
    expired = (datetime(2026, 1, 1) - timedelta(seconds=1)).isoformat(sep=" ")
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_provisioning_jobs SET status = 'running', lease_owner = 'dead', lease_until = ? WHERE id = ?",
            (expired, approval.job_id),
        )
        conn.execute(
            "UPDATE telegram_provisioning_attempts SET status = 'creating' WHERE id = ?",
            (attempt[0],),
        )
    port = FakeProvisioningPort()
    port.clients.append(RemoteClient(attempt[1], "worker-user", attempt[2], "xtls-rprx-vision", True))

    outcome = _worker(db_path, port).run_once()

    assert outcome.outcome == "succeeded"
    assert port.add_calls == []


def test_client_manager_port_uses_strict_read_and_preserves_exact_inbound_filter():
    class StrictManager:
        def __init__(self):
            self.added = None

        def get_node_clients_strict(self, node):
            return [
                {"id": "wrong-inbound", "email": "same", "subId": "a", "flow": "xtls-rprx-vision", "inbound_id": 2},
                {"id": "target", "email": "same", "subId": "b", "flow": "xtls-rprx-vision", "inbound_ids": [1]},
            ]

        def inbound_supports_telegram_contract_strict(self, node, inbound_id):
            return inbound_id == 1

        def add_client(self, node, inbound_id, client):
            self.added = (node, inbound_id, client)
            return True

    manager = StrictManager()
    port = ClientManagerProvisioningPort(manager)
    clients = port.list_clients(node={"id": 1}, inbound_id=1, email="same")
    port.add_client(node={"id": 1}, inbound_id=1, client={"id": "new"})

    assert clients == [RemoteClient("target", "same", "b", "xtls-rprx-vision", True)]
    assert manager.added == ({"id": 1}, 1, {"id": "new"})


def test_worker_skips_attempt_when_current_inbound_no_longer_supports_fixed_contract(tmp_path):
    db_path, approval, _attempt = _queued_job(tmp_path)
    port = FakeProvisioningPort(compatible=False)

    outcome = _worker(db_path, port).run_once()

    assert outcome.outcome == "skipped"
    assert port.add_calls == []
    with connect(db_path) as conn:
        assert conn.execute("SELECT status FROM telegram_provisioning_jobs WHERE id = ?", (approval.job_id,)).fetchone()[0] == "failed"
        assert conn.execute("SELECT error_code FROM telegram_provisioning_attempts").fetchone()[0] == "inbound_contract_incompatible"


def test_admin_reconcile_reschedules_failed_attempt_without_remote_io_and_requires_fresh_version(tmp_path):
    db_path, approval, _attempt = _queued_job(tmp_path)
    port = FakeProvisioningPort(compatible=False)
    assert _worker(db_path, port).run_once().outcome == "skipped"
    registry = TelegramRegistry(db_path)
    failed = registry.get_provisioning_job(approval.job_id)
    assert failed.status == "failed"

    queued = registry.reschedule_provisioning_job(
        job_id=approval.job_id,
        expected_job_version=failed.row_version,
        idempotency_key="reconcile-failed-job",
        requested_by="admin",
        action="reconcile",
    )
    replay = registry.reschedule_provisioning_job(
        job_id=approval.job_id,
        expected_job_version=failed.row_version,
        idempotency_key="reconcile-failed-job",
        requested_by="another-admin",
        action="reconcile",
    )

    assert queued == replay
    assert queued.status == "queued"
    assert port.add_calls == []
    refreshed = registry.get_provisioning_job(approval.job_id)
    assert refreshed.row_version == queued.row_version
    assert refreshed.attempts[0].status == "pending"


def test_admin_dismiss_cancels_failed_job_so_it_leaves_attention_list(tmp_path):
    db_path, approval, _attempt = _queued_job(tmp_path)
    assert _worker(db_path, FakeProvisioningPort(compatible=False)).run_once().outcome == "skipped"
    registry = TelegramRegistry(db_path)
    failed = registry.get_provisioning_job(approval.job_id)

    result = registry.reschedule_provisioning_job(
        job_id=approval.job_id, expected_job_version=failed.row_version,
        idempotency_key="dismiss-failed-job", requested_by="admin", action="dismiss",
    )

    assert result.status == "cancelled"
    assert registry.get_provisioning_job(approval.job_id).status == "cancelled"
    assert registry.list_attention_items()["provisioning"] == []


def test_initial_job_with_removed_node_completes_snapshot_and_access(tmp_path):
    from services.telegram_access import TelegramSubscriptionAccessGate

    db_path, approval, _ = _queued_job(tmp_path)
    with connect(db_path) as conn:
        conn.execute("INSERT INTO nodes (id, name) VALUES (2, 'node-two')")
        conn.execute("UPDATE telegram_provisioning_attempts SET status = 'succeeded' WHERE job_id = ?", (approval.job_id,))
        conn.execute("""INSERT INTO telegram_provisioning_attempts
            (job_id, node_id, status, desired_client_id, desired_sub_id, policy_version, error_code)
            VALUES (?, 2, 'skipped', 'id-two', 'sub-two', 1, 'node_bulk_remove_cancelled')""", (approval.job_id,))
        conn.execute("""INSERT INTO customer_node_bindings
            (customer_id, node_id, remote_client_id, remote_sub_id, remote_email, source, management_state, desired_enabled)
            VALUES (?, 1, 'client', 'sub', 'worker-user', 'bot_provisioned', 'confirmed', 1)""", (approval.customer_id,))
        _worker(db_path, FakeProvisioningPort())._finalize_job(conn, approval.job_id)
        assert conn.execute("SELECT remote_snapshot_ready FROM telegram_identities").fetchone()[0] == 1
    registry = TelegramRegistry(db_path)
    assert registry.get_customer_access(55).initial_provisioning_ready
    assert TelegramSubscriptionAccessGate(db_path).can_serve_email("worker-user")
    assert registry.preview_customer_node_operation(customer_id=approval.customer_id, node_id=1, operation_type="suspend_node").targets


def test_initial_job_with_failed_attempt_does_not_complete_snapshot(tmp_path):
    db_path, approval, _ = _queued_job(tmp_path)
    with connect(db_path) as conn:
        conn.execute("UPDATE telegram_provisioning_attempts SET status = 'failed' WHERE job_id = ?", (approval.job_id,))
        _worker(db_path, FakeProvisioningPort())._finalize_job(conn, approval.job_id)
        conn.execute("UPDATE telegram_provisioning_jobs SET status = 'cancelled' WHERE id = ?", (approval.job_id,))
        assert conn.execute("SELECT remote_snapshot_ready FROM telegram_identities").fetchone()[0] == 0
    assert not TelegramRegistry(db_path).get_customer_access(55).initial_provisioning_ready


def test_fifth_attempt_with_uncertain_write_keeps_reconciling_instead_of_failing(tmp_path):
    db_path, approval, _ = _queued_job(tmp_path)

    class Port(FakeProvisioningPort):
        def __init__(self):
            super().__init__()
            self.reads = 0

        def list_clients(self, *, node, inbound_id, email):
            self.reads += 1
            # Reads 1-4 fail before any write; read 5 finds nothing and the client is added;
            # read 6 (verification after the write) fails.
            if self.reads <= 4 or self.reads == 6:
                raise ProvisioningRemoteError("offline")
            return super().list_clients(node=node, inbound_id=inbound_id, email=email)

    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    worker = TelegramProvisioningWorker(
        db_path=db_path, node_loader=lambda node_id: {"id": node_id}, port=Port(),
        worker_id="test", now=lambda: now,
    )
    for _ in range(5):
        assert worker.run_once().processed
        now += timedelta(hours=1)
    with connect(db_path) as conn:
        status, code = conn.execute(
            "SELECT status, error_code FROM telegram_provisioning_attempts WHERE job_id = ?", (approval.job_id,)
        ).fetchone()
    assert (status, code) == ("ambiguous", "read_after_write_uncertain")
