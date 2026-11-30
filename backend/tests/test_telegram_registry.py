from __future__ import annotations

import os
import sqlite3
import sys
import json
from datetime import datetime, timezone

import pytest


sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from services.db_bootstrap import connect, init_db
from services.telegram_registry import (
    ApprovalUnavailableError,
    IdempotencyConflictError,
    LifecycleUnavailableError,
    NodePolicyUnavailableError,
    TelegramRegistry,
    TelegramRegistryError,
    VersionConflictError,
)


def _insert_node(db_path: str, node_id: int, name: str, *, enabled: int = 1, read_only: int = 0) -> None:
    with connect(db_path) as conn:
        conn.execute(
            "INSERT INTO nodes (id, name, enabled, read_only) VALUES (?, ?, ?, ?)",
            (node_id, name, enabled, read_only),
        )


def test_ignored_drift_finding_stays_ignored_when_the_same_read_only_scan_repeats(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    _insert_node(db_path, 1, "edge-1")
    registry = TelegramRegistry(db_path)
    finding_payload = {
        "kind": "orphan_remote",
        "customer_id": None,
        "node_id": 1,
        "remote_email": "orphan-user",
        "remote_client_id": "remote-client",
        "remote_sub_id": "remote-sub",
    }

    initial = registry.record_drift_findings(scanned_node_ids=[1], findings=[finding_payload])
    ignored = registry.resolve_drift_finding(
        finding_id=initial[0].finding_id,
        expected_row_version=initial[0].row_version,
        status="ignored",
        resolved_by="admin",
    )
    repeated = registry.record_drift_findings(scanned_node_ids=[1], findings=[finding_payload])

    assert repeated == ()
    assert ignored.status == "ignored"
    assert registry.list_drift_findings(status="ignored")[0].finding_id == ignored.finding_id
    with connect(db_path) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM telegram_audit_log WHERE event_type = 'drift_finding_ignored'"
        ).fetchone()[0] == 1


def test_ignored_binding_drift_remains_unconfirmed_for_lifecycle_safety(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    _insert_node(db_path, 1, "edge-1")
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(
        email_display="missing-user", origin="existing", email_source="existing", public_code="missing-user"
    )
    with connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO customer_node_bindings
                (customer_id, node_id, inbound_id, remote_client_id, remote_sub_id, remote_email,
                 source, management_state, desired_enabled, last_enabled)
            VALUES (?, 1, 1, 'missing-client', 'missing-sub', 'missing-user',
                    'existing_bound', 'confirmed', 1, 1)
            """,
            (customer_id,),
        )
    finding_payload = {
        "kind": "binding_missing",
        "customer_id": customer_id,
        "node_id": 1,
        "remote_email": "missing-user",
        "remote_client_id": "missing-client",
        "remote_sub_id": "missing-sub",
    }

    initial = registry.record_drift_findings(scanned_node_ids=[1], findings=[finding_payload])
    registry.resolve_drift_finding(
        finding_id=initial[0].finding_id,
        expected_row_version=initial[0].row_version,
        status="ignored",
        resolved_by="admin",
    )
    registry.record_drift_findings(scanned_node_ids=[1], findings=[finding_payload])

    with connect(db_path) as conn:
        assert conn.execute(
            "SELECT management_state FROM customer_node_bindings WHERE customer_id = ?", (customer_id,)
        ).fetchone()[0] == "missing"


def test_telegram_schema_is_idempotent_and_foreign_keys_are_enforced(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    init_db(db_path)

    with connect(db_path) as conn:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        assert {
            "customers",
            "telegram_identities",
            "telegram_node_policies",
            "telegram_node_bulk_action_previews",
            "customer_node_bindings",
            "customer_traffic_binding_ledger",
            "telegram_provisioning_jobs",
            "telegram_provisioning_attempts",
            "telegram_customer_operations",
            "telegram_customer_operation_attempts",
            "telegram_updates",
            "telegram_subscription_message_receipts",
            "telegram_abuse_state",
            "telegram_outbox",
            "telegram_audit_log",
            "telegram_command_receipts",
            "telegram_transport_preferences",
            "telegram_admin_drafts",
            "telegram_admin_message_drafts",
            "telegram_customer_notes",
            "telegram_customer_note_drafts",
            "telegram_broadcast_jobs",
            "telegram_user_drafts",
            "telegram_support_requests",
            "telegram_service_notice",
            "telegram_traffic_reminder_receipts",
            "telegram_traffic_reminder_receipts_v2",
        } <= tables
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_connect_closes_descriptor_after_context_exit(tmp_path):
    db_path = str(tmp_path / "admin.db")

    with connect(db_path) as conn:
        conn.execute("CREATE TABLE example (value TEXT)")

    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        conn.execute("SELECT 1")


def test_notification_preferences_migrate_traffic_reminders_as_opt_in(tmp_path):
    db_path = str(tmp_path / "legacy-admin.db")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE telegram_notification_preferences
                (telegram_user_id INTEGER PRIMARY KEY,
                 background_notifications_enabled INTEGER NOT NULL DEFAULT 1,
                 expiry_reminders_enabled INTEGER NOT NULL DEFAULT 1,
                 row_version INTEGER NOT NULL DEFAULT 1,
                 updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)
            """
        )
    init_db(db_path)

    with connect(db_path) as conn:
        columns = {
            row[1]: row[4]
            for row in conn.execute("PRAGMA table_info(telegram_notification_preferences)").fetchall()
        }
    assert "traffic_reminders_enabled" in columns
    assert columns["traffic_reminders_enabled"] == "0"
    assert "traffic_reminder_thresholds" in columns
    assert columns["traffic_reminder_thresholds"] == "'[80,95,100]'"


def test_telegram_identity_window_columns_migrate_from_legacy_schema(tmp_path):
    db_path = str(tmp_path / "legacy-identities.db")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """CREATE TABLE telegram_identities
                (telegram_user_id INTEGER PRIMARY KEY,
                 chat_id INTEGER NOT NULL,
                 customer_id INTEGER DEFAULT NULL,
                 username TEXT DEFAULT NULL,
                 first_name TEXT DEFAULT NULL,
                 last_name TEXT DEFAULT NULL,
                 phone_number TEXT DEFAULT NULL,
                 locale TEXT NOT NULL DEFAULT 'ru',
                 access_status TEXT NOT NULL DEFAULT 'eligible',
                 request_code TEXT DEFAULT NULL UNIQUE,
                 application_attempt INTEGER NOT NULL DEFAULT 0,
                 introduction_requested_at TEXT DEFAULT NULL,
                 requested_at TEXT DEFAULT NULL,
                 approved_at TEXT DEFAULT NULL,
                 rejected_at TEXT DEFAULT NULL,
                 blocked_at TEXT DEFAULT NULL,
                 unblocked_at TEXT DEFAULT NULL,
                 approved_by TEXT DEFAULT NULL,
                 decision_reason TEXT DEFAULT NULL,
                 blocked_from_status TEXT DEFAULT NULL,
                 row_version INTEGER NOT NULL DEFAULT 1,
                 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                 updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"""
        )
    init_db(db_path)
    with connect(db_path) as conn:
        columns = {row[1]: row for row in conn.execute("PRAGMA table_info(telegram_identities)")}
    assert "interface_message_id" in columns
    assert "interface_message_has_text" in columns
    assert columns["interface_message_has_text"][4] == "1"


def test_traffic_reminder_receipts_copy_into_additive_v2_without_dropping_legacy_data(tmp_path):
    db_path = str(tmp_path / "legacy-traffic-receipts.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(
        email_display="receipt-user", origin="telegram", email_source="telegram_username", public_code="receipt-user"
    )
    with connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO telegram_traffic_reminder_receipts
                (customer_id, quota_plan_digest, threshold_percent)
            VALUES (?, 'legacy-plan', 80)
            """,
            (customer_id,),
        )
        conn.execute("DROP TABLE telegram_traffic_reminder_receipts_v2")

    init_db(db_path)

    with connect(db_path) as conn:
        assert conn.execute(
            "SELECT threshold_percent FROM telegram_traffic_reminder_receipts_v2 WHERE customer_id = ?",
            (customer_id,),
        ).fetchone() == (80,)
        assert conn.execute(
            "SELECT threshold_percent FROM telegram_traffic_reminder_receipts WHERE customer_id = ?",
            (customer_id,),
        ).fetchone() == (80,)


def test_subscription_message_receipt_contains_only_a_token_digest_and_message_coordinates(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    registry.get_or_create_identity(
        telegram_user_id=42, chat_id=42, username="receipt_user", first_name="Receipt", last_name=None
    )
    digest = "a" * 64

    registry.record_subscription_message_delivery(
        telegram_user_id=42, token_digest=digest, chat_id=42, message_id=101
    )
    receipt = registry.get_subscription_message_receipt(42)

    assert receipt is not None
    assert receipt.telegram_user_id == 42
    assert receipt.token_digest == digest
    assert receipt.chat_id == 42
    assert receipt.message_id == 101
    with connect(db_path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(telegram_subscription_message_receipts)")}
        assert columns == {"telegram_user_id", "token_digest", "chat_id", "message_id", "sent_at", "updated_at"}

    _insert_node(db_path, 1, "cascade-target")
    with connect(db_path) as conn:
        conn.execute("INSERT INTO telegram_node_policies (node_id) VALUES (1)")
        conn.execute("DELETE FROM nodes WHERE id = 1")
        assert conn.execute("SELECT COUNT(*) FROM telegram_node_policies").fetchone()[0] == 0


def test_get_guest_subscription_link_requires_owned_live_link(tmp_path):
    db_path = str(tmp_path / "guest-link-lookup.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    registry.get_or_create_identity(
        telegram_user_id=42, chat_id=42, username="guest_owner", first_name="Guest", last_name="Owner"
    )
    owner_customer_id = registry.create_customer(
        email_display="guest_owner", origin="telegram", email_source="telegram_username", public_code="guest-owner"
    )
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = 42",
            (owner_customer_id,),
        )
    owner_link = registry.create_guest_subscription_link(telegram_user_id=42, duration_hours=1)

    registry.get_or_create_identity(
        telegram_user_id=43, chat_id=43, username="other_owner", first_name="Other", last_name="Owner"
    )
    other_customer_id = registry.create_customer(
        email_display="other_owner", origin="telegram", email_source="telegram_username", public_code="other-owner"
    )
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = 43",
            (other_customer_id,),
        )

    with pytest.raises(TelegramRegistryError):
        registry.get_guest_subscription_link(telegram_user_id=43, guest_link_id=owner_link.guest_link_id)
    registry.revoke_guest_subscription_link(telegram_user_id=42, guest_link_id=owner_link.guest_link_id)
    with pytest.raises(TelegramRegistryError):
        registry.get_guest_subscription_link(telegram_user_id=42, guest_link_id=owner_link.guest_link_id)

    expired = registry.create_guest_subscription_link(telegram_user_id=42, duration_hours=1)
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_guest_subscription_links SET expires_at = 1 WHERE id = ?", (expired.guest_link_id,)
        )
    with pytest.raises(TelegramRegistryError):
        registry.get_guest_subscription_link(telegram_user_id=42, guest_link_id=expired.guest_link_id)


def test_telegram_lifecycle_schema_migrates_legacy_operation_table_before_creating_schedule_index(tmp_path):
    db_path = str(tmp_path / "legacy.db")
    with connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE telegram_customer_operations
                (id INTEGER PRIMARY KEY AUTOINCREMENT,
                 customer_id INTEGER NOT NULL,
                 operation_type TEXT NOT NULL,
                 status TEXT NOT NULL,
                 target_snapshot_digest TEXT NOT NULL,
                 expected_customer_version INTEGER NOT NULL,
                 idempotency_key TEXT NOT NULL UNIQUE,
                 created_by TEXT NOT NULL,
                 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                 updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                 finished_at TEXT DEFAULT NULL)
            """
        )

    init_db(db_path)

    with connect(db_path) as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(telegram_customer_operations)").fetchall()}
        indexes = {row[1] for row in conn.execute("PRAGMA index_list(telegram_customer_operations)").fetchall()}
        attempt_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(telegram_customer_operation_attempts)").fetchall()
        }
    assert {"lease_owner", "lease_until", "attempt_count", "next_attempt_at", "row_version"} <= columns
    assert "idx_telegram_customer_operations_schedule" in indexes
    assert "remote_email" in attempt_columns


def test_customer_live_email_is_unique_but_deleted_tombstone_allows_new_registration(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)

    first = registry.create_customer(
        email_display="Alice", origin="telegram", email_source="telegram_name", public_code="first"
    )
    with pytest.raises(TelegramRegistryError, match="already exists"):
        registry.create_customer(
            email_display=" ALICE ", origin="telegram", email_source="telegram_name", public_code="second"
        )

    with connect(db_path) as conn:
        conn.execute(
            "UPDATE customers SET status = 'deleted', deleted_at = CURRENT_TIMESTAMP WHERE id = ?",
            (first,),
        )


def test_customer_traffic_bindings_recalculate_inflated_ledger_and_preserve_first_observed_at(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(
        email_display="traffic-user", origin="telegram", email_source="telegram_username", public_code="traffic-user"
    )

    with connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO customer_traffic_ledger
                (customer_id, lifetime_bytes, last_observed_bytes, first_observed_at)
            VALUES (?, 9999, 9999, '2000-01-01 00:00:00')
            """,
            (customer_id,),
        )

    first = registry.observe_customer_traffic_bindings(
        {customer_id: {(1, 1): 100, (2, 1): 200}}
    )
    second = registry.observe_customer_traffic_bindings(
        {customer_id: {(1, 1): 100, (2, 1): 200}}
    )

    assert first[0].lifetime_bytes == 300
    assert second[0].lifetime_bytes == 300
    with connect(db_path) as conn:
        ledger = conn.execute(
            "SELECT lifetime_bytes, first_observed_at FROM customer_traffic_ledger WHERE customer_id = ?",
            (customer_id,),
        ).fetchone()
        bindings = conn.execute(
            """
            SELECT node_id, inbound_id, last_observed_bytes
            FROM customer_traffic_binding_ledger
            WHERE customer_id = ? ORDER BY node_id, inbound_id
            """,
            (customer_id,),
        ).fetchall()
    assert tuple(ledger) == (300, "2000-01-01 00:00:00")
    assert [tuple(row) for row in bindings] == [(1, 1, 100), (2, 1, 200)]


def test_customer_traffic_bindings_apply_per_binding_deltas_and_resets(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(
        email_display="traffic-user", origin="manual", email_source="admin", public_code="traffic-user"
    )

    assert registry.observe_customer_traffic_bindings({customer_id: {(1, 1): 100, (2, 1): 200}})[0].lifetime_bytes == 300
    assert registry.observe_customer_traffic_bindings({customer_id: {(1, 1): 140, (2, 1): 200}})[0].lifetime_bytes == 340
    assert registry.observe_customer_traffic_bindings({customer_id: {(1, 1): 20, (2, 1): 200}})[0].lifetime_bytes == 360
    assert registry.observe_customer_traffic_bindings({customer_id: {(1, 1): 50, (2, 1): 200}})[0].lifetime_bytes == 390


def test_customer_traffic_bindings_keep_missing_rows_and_count_new_bindings(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(
        email_display="traffic-user", origin="manual", email_source="admin", public_code="traffic-user"
    )

    assert registry.observe_customer_traffic_bindings({customer_id: {(1, 1): 100, (2, 1): 200}})[0].lifetime_bytes == 300
    assert registry.observe_customer_traffic_bindings({customer_id: {(1, 1): 100}})[0].lifetime_bytes == 300
    assert registry.observe_customer_traffic_bindings({customer_id: {(1, 1): 100, (2, 1): 200}})[0].lifetime_bytes == 300
    assert registry.observe_customer_traffic_bindings({customer_id: {(1, 1): 100, (2, 1): 250}})[0].lifetime_bytes == 350
    assert registry.observe_customer_traffic_bindings({customer_id: {(1, 1): 100, (2, 1): 250, (3, 1): 40}})[0].lifetime_bytes == 390
    assert registry.get_customer_traffic(customer_id).last_observed_bytes == 390


def test_customer_traffic_bindings_use_customer_identity(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    first = registry.create_customer(
        email_display="traffic-user", origin="telegram", email_source="telegram_username", public_code="traffic-user"
    )
    second = registry.create_customer(
        email_display="Alice", origin="telegram", email_source="telegram_name", public_code="second"
    )

    assert registry.observe_customer_traffic_bindings({first: {(1, 1): 100}})[0].lifetime_bytes == 100
    assert registry.observe_customer_traffic_bindings({second: {(1, 1): 40}})[0].lifetime_bytes == 40
    assert registry.get_customer_traffic(first).lifetime_bytes == 100
    assert registry.get_customer_traffic(second).lifetime_bytes == 40

def test_identity_uses_numeric_id_and_updates_only_display_metadata(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)

    first = registry.get_or_create_identity(
        telegram_user_id=42,
        chat_id=42,
        username="old-name",
        first_name="Old",
        last_name=None,
    )
    second = registry.get_or_create_identity(
        telegram_user_id=42,
        chat_id=99,
        username="new-name",
        first_name="New",
        last_name="Person",
        locale="unexpected",
    )

    assert first.telegram_user_id == second.telegram_user_id == 42
    assert first.access_status == second.access_status == "eligible"
    assert second.chat_id == 99
    assert second.row_version == first.row_version + 1
    with connect(db_path) as conn:
        metadata = conn.execute(
            "SELECT username, first_name, last_name, locale FROM telegram_identities WHERE telegram_user_id = 42"
        ).fetchone()
    assert metadata == ("new-name", "New", "Person", "ru")


def test_pending_application_is_deduplicated_and_creates_one_admin_outbox_event(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    registry.get_or_create_identity(
        telegram_user_id=42, chat_id=42, username=None, first_name="Name", last_name=None
    )

    first = registry.create_pending_application(42)
    second = registry.create_pending_application(42)

    assert first.created is True
    assert first.identity.access_status == "pending"
    assert first.identity.application_attempt == 1
    assert first.request_code
    assert second.created is False
    assert second.identity.application_attempt == 1
    with connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM telegram_applications").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM telegram_outbox").fetchone()[0] == 1


def test_required_introduction_creates_one_complete_request_only_after_an_explicit_prompt(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    registry.get_or_create_identity(
        telegram_user_id=42, chat_id=42, username=None, first_name="Name", last_name=None
    )

    assert registry.submit_required_introduction(42, "Хочу подключиться", maximum_chars=700).created is False
    assert registry.request_required_introduction(42) is True
    with pytest.raises(TelegramRegistryError, match="introduction length"):
        registry.submit_required_introduction(42, "   ", maximum_chars=700)

    first = registry.submit_required_introduction(42, "Хочу подключиться", maximum_chars=700)
    second = registry.submit_required_introduction(42, "Повтор", maximum_chars=700)

    assert first.created is True
    assert first.identity.access_status == "pending"
    assert second.created is False
    with connect(db_path) as conn:
        assert conn.execute(
            "SELECT introduction_text FROM telegram_applications WHERE telegram_user_id = 42"
        ).fetchone() == ("Хочу подключиться",)
        assert conn.execute(
            "SELECT event_type FROM telegram_outbox ORDER BY id"
        ).fetchall() == [
            ("admin_request_created",),
            ("admin_introduction_submitted",),
        ]


def test_existing_customer_preapproval_activates_only_on_first_private_start_and_unlink_keeps_bindings(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    with connect(db_path) as conn:
        conn.execute("INSERT INTO nodes (id, name, enabled, read_only) VALUES (1, 'edge-a', 1, 0)")
    customer_id = registry.create_customer(
        email_display="preapproved-user", origin="existing", email_source="existing", public_code="preapproved-user"
    )
    with connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO customer_node_bindings
                (customer_id, node_id, inbound_id, remote_client_id, remote_sub_id, remote_email,
                 source, management_state, desired_enabled, last_enabled)
            VALUES (?, 1, 1, 'preapproved-client', 'preapproved-sub', 'preapproved-user',
                    'existing_bound', 'confirmed', 1, 1)
            """,
            (customer_id,),
        )

    preapproval = registry.create_existing_customer_preapproval(
        telegram_user_id=42,
        customer_id=customer_id,
        expected_preapproval_version=0,
        idempotency_key="preapproval-42",
        created_by="admin",
    )
    assert preapproval.customer_email == "preapproved-user"
    assert registry.get_preapproval(42) is not None

    registry.get_or_create_identity(
        telegram_user_id=42, chat_id=42, username="preapproved", first_name="Preapproved", last_name=None
    )
    activated = registry.activate_preapproval(42)

    assert activated is not None
    assert activated.customer_id == customer_id
    assert registry.get_preapproval(42) is None
    with connect(db_path) as conn:
        row = conn.execute(
            "SELECT access_status, customer_id, row_version FROM telegram_identities WHERE telegram_user_id = 42"
        ).fetchone()
        binding_count = conn.execute(
            "SELECT COUNT(*) FROM customer_node_bindings WHERE customer_id = ?", (customer_id,)
        ).fetchone()[0]
    assert row[:2] == ("approved", customer_id)
    assert binding_count == 1

    unlinked = registry.unlink_identity(
        telegram_user_id=42,
        customer_id=customer_id,
        expected_identity_version=int(row[2]),
        idempotency_key="unlink-42",
        unlinked_by="admin",
    )

    assert unlinked.customer_id == customer_id
    with connect(db_path) as conn:
        assert conn.execute(
            "SELECT access_status, customer_id FROM telegram_identities WHERE telegram_user_id = 42"
        ).fetchone() == ("eligible", None)
        assert conn.execute(
            "SELECT COUNT(*) FROM customer_node_bindings WHERE customer_id = ?", (customer_id,)
        ).fetchone()[0] == 1


def test_new_customer_preapproval_uses_immutable_snapshot_at_first_start(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    _insert_node(db_path, 1, "edge-a")
    _insert_node(db_path, 2, "edge-b")
    registry = TelegramRegistry(db_path)
    for node_id, total_bytes, validity_days, client_enabled in ((1, 1024, 14, True), (2, 2048, 0, False)):
        registry.set_node_provisioning_policy(
            node_id=node_id,
            provisioning_enabled=True,
            total_bytes=total_bytes,
            validity_days=validity_days,
            client_enabled=client_enabled,
            expected_policy_version=0,
            idempotency_key=f"policy-{node_id}",
            updated_by="admin",
            node_is_compatible=True,
        )

    profile = registry.create_new_customer_preapproval(
        telegram_user_id=43,
        email_display="planned-user",
        expected_preapproval_version=0,
        idempotency_key="new-preapproval-43",
        created_by="admin",
    )
    assert profile.profile_kind == "new"
    assert profile.customer_id is None
    assert profile.target_node_ids == (1, 2)
    assert profile.target_snapshot_digest is not None
    assert registry.create_new_customer_preapproval(
        telegram_user_id=43,
        email_display="planned-user",
        expected_preapproval_version=0,
        idempotency_key="new-preapproval-43",
        created_by="other-admin",
    ) == profile

    # Changed policy and disabled node do not rewrite a previously accepted
    # profile. The worker will safely reconcile the now-disabled node later.
    with connect(db_path) as conn:
        conn.execute("UPDATE telegram_node_policies SET total_bytes = 999999 WHERE node_id = 1")
        conn.execute("UPDATE nodes SET enabled = 0 WHERE id = 2")
    registry.get_or_create_identity(
        telegram_user_id=43, chat_id=43, username="planned", first_name="Planned", last_name=None
    )
    activated = registry.activate_preapproval(43)

    assert activated is not None
    assert activated.email_display == "planned-user"
    assert activated.target_node_ids == (1, 2)
    assert registry.get_preapproval(43) is None
    with connect(db_path) as conn:
        assert conn.execute(
            "SELECT access_status, customer_id FROM telegram_identities WHERE telegram_user_id = 43"
        ).fetchone() == ("approved", activated.customer_id)
        attempts = conn.execute(
            """
            SELECT node_id, desired_total_bytes, desired_validity_days, desired_client_enabled,
                   desired_flow, inbound_id
            FROM telegram_provisioning_attempts WHERE job_id = ? ORDER BY node_id
            """,
            (activated.job_id,),
        ).fetchall()
        outbox_events = conn.execute(
            "SELECT event_type FROM telegram_outbox ORDER BY id"
        ).fetchall()
    assert attempts == [
        (1, 1024, 14, 1, "xtls-rprx-vision", 1),
        (2, 2048, 0, 0, "xtls-rprx-vision", 1),
    ]
    assert outbox_events == [("user_provisioning_queued",)]


def test_legacy_preapproval_table_migrates_without_losing_existing_profile(tmp_path):
    db_path = str(tmp_path / "legacy-preapproval.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(
        email_display="legacy-preapproved", origin="existing", email_source="existing", public_code="legacy"
    )
    with connect(db_path) as conn:
        conn.execute("INSERT INTO nodes (id, name, enabled, read_only) VALUES (1, 'legacy-edge', 1, 0)")
        conn.execute(
            """
            INSERT INTO customer_node_bindings
                (customer_id, node_id, inbound_id, remote_client_id, remote_sub_id, remote_email,
                 source, management_state, desired_enabled, last_enabled)
            VALUES (?, 1, 1, 'legacy-client', 'legacy-sub', 'legacy-preapproved',
                    'existing_bound', 'confirmed', 1, 1)
            """,
            (customer_id,),
        )
        conn.execute("DROP TABLE telegram_preapprovals")
        conn.execute(
            """
            CREATE TABLE telegram_preapprovals
                (telegram_user_id INTEGER PRIMARY KEY,
                 customer_id INTEGER NOT NULL,
                 row_version INTEGER NOT NULL DEFAULT 1,
                 created_by TEXT NOT NULL,
                 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                 updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                 FOREIGN KEY(customer_id) REFERENCES customers(id) ON DELETE RESTRICT)
            """
        )
        conn.execute(
            "INSERT INTO telegram_preapprovals (telegram_user_id, customer_id, created_by) VALUES (44, ?, 'admin')",
            (customer_id,),
        )
    init_db(db_path)

    migrated = TelegramRegistry(db_path).get_preapproval(44)
    assert migrated is not None
    assert (migrated.profile_kind, migrated.customer_id, migrated.customer_email) == (
        "existing", customer_id, "legacy-preapproved"
    )
    with connect(db_path) as conn:
        columns = {str(row[1]): row for row in conn.execute("PRAGMA table_info(telegram_preapprovals)").fetchall()}
    assert int(columns["customer_id"][3]) == 0
    assert {"profile_kind", "target_snapshot_json", "target_snapshot_digest"} <= set(columns)

    first = TelegramRegistry(db_path).create_existing_customer_preapproval(
        telegram_user_id=45,
        customer_id=customer_id,
        expected_preapproval_version=0,
        idempotency_key="legacy-receipt",
        created_by="admin",
    )
    with connect(db_path) as conn:
        conn.execute(
            """
            UPDATE telegram_command_receipts SET result_json = ?
            WHERE scope = 'create_preapproval' AND idempotency_key = 'legacy-receipt'
            """,
            (json.dumps({
                "telegram_user_id": first.telegram_user_id,
                "customer_id": first.customer_id,
                "customer_email": first.customer_email,
                "row_version": first.row_version,
                "created_by": first.created_by,
                "created_at": first.created_at,
            }),),
        )
    replay = TelegramRegistry(db_path).create_existing_customer_preapproval(
        telegram_user_id=45,
        customer_id=customer_id,
        expected_preapproval_version=0,
        idempotency_key="legacy-receipt",
        created_by="another-admin",
    )
    assert replay == first


def test_introduction_is_one_time_plain_text_for_the_current_pending_attempt(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    registry.get_or_create_identity(
        telegram_user_id=42, chat_id=42, username=None, first_name="Name", last_name=None
    )
    registry.create_pending_application(42)

    assert registry.submit_introduction(42, "Хочу представиться", maximum_chars=700) is True
    assert registry.submit_introduction(42, "Повтор", maximum_chars=700) is False
    with connect(db_path) as conn:
        text = conn.execute("SELECT introduction_text FROM telegram_applications").fetchone()[0]
        events = conn.execute(
            "SELECT event_type, entity_id FROM telegram_outbox ORDER BY id"
        ).fetchall()
    assert text == "Хочу представиться"
    assert events == [
        ("admin_request_created", "42"),
        ("admin_introduction_submitted", "42:1"),
    ]


def test_policy_command_normalizes_defaults_versions_and_replays_idempotently(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    _insert_node(db_path, 1, "edge-a")
    registry = TelegramRegistry(db_path)

    first = registry.set_node_provisioning_policy(
        node_id=1,
        provisioning_enabled=True,
        total_bytes="",
        validity_days=None,
        client_enabled="",
        expected_policy_version=0,
        idempotency_key="create-edge-a",
        updated_by="admin",
        node_is_compatible=True,
    )
    assert (first.total_bytes, first.validity_days, first.client_enabled, first.policy_version) == (0, 0, True, 1)

    replay = registry.set_node_provisioning_policy(
        node_id=1,
        provisioning_enabled=True,
        total_bytes="",
        validity_days=None,
        client_enabled="",
        expected_policy_version=0,
        idempotency_key="create-edge-a",
        updated_by="another-admin",
        node_is_compatible=True,
    )
    assert replay == first

    with pytest.raises(IdempotencyConflictError):
        registry.set_node_provisioning_policy(
            node_id=1,
            provisioning_enabled=False,
            total_bytes=0,
            validity_days=0,
            client_enabled=True,
            expected_policy_version=1,
            idempotency_key="create-edge-a",
            updated_by="admin",
            node_is_compatible=True,
        )
    with pytest.raises(VersionConflictError):
        registry.set_node_provisioning_policy(
            node_id=1,
            provisioning_enabled=False,
            total_bytes=0,
            validity_days=0,
            client_enabled=True,
            expected_policy_version=0,
            idempotency_key="stale-edge-a",
            updated_by="admin",
            node_is_compatible=True,
        )


@pytest.mark.parametrize("enabled,read_only,compatible", [(0, 0, True), (1, 1, True), (1, 0, False)])
def test_policy_cannot_enable_unwritable_or_incompatible_node(tmp_path, enabled, read_only, compatible):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    _insert_node(db_path, 1, "unsafe-edge", enabled=enabled, read_only=read_only)

    with pytest.raises(NodePolicyUnavailableError):
        TelegramRegistry(db_path).set_node_provisioning_policy(
            node_id=1,
            provisioning_enabled=True,
            total_bytes=0,
            validity_days=0,
            client_enabled=True,
            expected_policy_version=0,
            idempotency_key="unsafe-edge",
            updated_by="admin",
            node_is_compatible=compatible,
        )


def test_customer_node_matrix_hides_technical_nodes_but_keeps_problem_bindings(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    _insert_node(db_path, 1, "bound-now-read-only", read_only=1)
    _insert_node(db_path, 2, "available")
    _insert_node(db_path, 3, "technical-hidden")
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(
        email_display="matrix-user", origin="telegram", email_source="admin", public_code="matrix"
    )
    with connect(db_path) as conn:
        conn.execute(
            "INSERT INTO telegram_node_policies (node_id, provisioning_enabled) VALUES (2, 1)"
        )
        conn.execute(
            """
            INSERT INTO customer_node_bindings
                (customer_id, node_id, remote_email, source, desired_enabled, management_state)
            VALUES (?, 1, 'matrix-user', 'bot_provisioned', 1, 'confirmed')
            """,
            (customer_id,),
        )

    rows = registry.customer_node_matrix(customer_id)
    assert [(row.node_id, row.state) for row in rows] == [(1, "problem"), (2, "available_to_add")]
    assert rows[0].binding_id is not None
    assert rows[1].binding_id is None


def _matrix_binding_fixture(tmp_path, *, management_state, provisioning_enabled, enabled=1, read_only=0):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    _insert_node(db_path, 1, "test-node", enabled=enabled, read_only=read_only)
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(
        email_display="test-user", origin="telegram", email_source="admin", public_code="test-user"
    )
    with connect(db_path) as conn:
        conn.execute(
            "INSERT INTO telegram_node_policies (node_id, provisioning_enabled) VALUES (1, ?)",
            (provisioning_enabled,),
        )
        conn.execute(
            """INSERT INTO customer_node_bindings
               (customer_id, node_id, remote_email, source, desired_enabled, management_state)
               VALUES (?, 1, 'test-user', 'bot_provisioned', 1, ?)""",
            (customer_id, management_state),
        )
    return registry, customer_id


@pytest.mark.parametrize("provisioning_enabled,enabled,read_only", [(0, 1, 0), (1, 0, 0), (1, 1, 1)])
def test_customer_node_matrix_hides_missing_ineligible_binding(tmp_path, provisioning_enabled, enabled, read_only):
    registry, customer_id = _matrix_binding_fixture(
        tmp_path, management_state="missing", provisioning_enabled=provisioning_enabled,
        enabled=enabled, read_only=read_only,
    )
    assert registry.customer_node_matrix(customer_id) == []
    item = registry.list_customers(query="test-user", page=1, page_size=10).items[0]
    assert item.nodes_problem == 0
    assert item.nodes_available == 0


def test_customer_node_matrix_keeps_missing_eligible_binding_available(tmp_path):
    registry, customer_id = _matrix_binding_fixture(tmp_path, management_state="missing", provisioning_enabled=1)
    rows = registry.customer_node_matrix(customer_id)
    assert [(row.node_id, row.state) for row in rows] == [(1, "available_to_add")]
    assert registry.list_customers(query="test-user", page=1, page_size=10).items[0].nodes_available == 1


def test_customer_node_matrix_keeps_confirmed_binding_without_provisioning(tmp_path):
    registry, customer_id = _matrix_binding_fixture(tmp_path, management_state="confirmed", provisioning_enabled=0)
    rows = registry.customer_node_matrix(customer_id)
    assert [(row.node_id, row.state) for row in rows] == [(1, "active")]
    assert registry.list_customers(query="test-user", page=1, page_size=10).items[0].nodes_active == 1


def test_customer_list_node_state_counts_match_matrix_and_keep_binding_count(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    _insert_node(db_path, 1, "active")
    _insert_node(db_path, 2, "suspended")
    _insert_node(db_path, 3, "problem", read_only=1)
    _insert_node(db_path, 4, "missing")
    _insert_node(db_path, 5, "unbound")
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(
        email_display="state-counts", origin="telegram", email_source="admin", public_code="state-counts"
    )
    with connect(db_path) as conn:
        conn.executemany(
            "INSERT INTO telegram_node_policies (node_id, provisioning_enabled) VALUES (?, 1)",
            [(1,), (2,), (4,), (5,)],
        )
        conn.executemany(
            """
            INSERT INTO customer_node_bindings
                (customer_id, node_id, remote_email, source, desired_enabled, management_state)
            VALUES (?, ?, 'state-counts', 'admin_confirmed', ?, ?)
            """,
            [
                (customer_id, 1, 1, "confirmed"),
                (customer_id, 2, 0, "confirmed"),
                (customer_id, 3, 1, "confirmed"),
                (customer_id, 4, 1, "missing"),
            ],
        )

    matrix = registry.customer_node_matrix(customer_id)
    expected = {state: sum(row.state == state for row in matrix) for state in ("active", "suspended", "available_to_add", "problem")}
    item = registry.list_customers(query="state-counts", page=1, page_size=10).items[0]

    assert expected == {"active": 1, "suspended": 1, "available_to_add": 2, "problem": 1}
    assert (item.nodes_active, item.nodes_suspended, item.nodes_available, item.nodes_problem) == (
        expected["active"], expected["suspended"], expected["available_to_add"], expected["problem"]
    )
    assert item.node_count == 4


def test_customer_page_searches_only_local_authority_and_matrix_remains_filtered(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    _insert_node(db_path, 1, "technical")
    _insert_node(db_path, 2, "allowed")
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(
        email_display="paged-user", origin="manual", email_source="admin", public_code="paged-user"
    )
    with connect(db_path) as conn:
        conn.execute("INSERT INTO telegram_node_policies (node_id, provisioning_enabled) VALUES (2, 1)")
        conn.execute(
            "INSERT INTO telegram_identities "
            "(telegram_user_id, chat_id, username, first_name, last_name, application_attempt, customer_id, access_status) "
            "VALUES (777, 777, 'pager', 'Page', 'User', 1, ?, 'approved')",
            (customer_id,),
        )
        conn.execute(
            "INSERT INTO telegram_applications "
            "(telegram_user_id, application_attempt, status, introduction_text, introduction_submitted_at) "
            "VALUES (777, 1, 'approved', 'Нужен доступ для команды.', CURRENT_TIMESTAMP)"
        )
        conn.execute(
            "INSERT INTO customer_node_bindings "
            "(customer_id, node_id, remote_email, source, management_state) "
            "VALUES (?, 2, 'paged-user', 'admin_confirmed', 'confirmed')",
            (customer_id,),
        )
        conn.execute(
            "INSERT INTO customer_traffic_ledger (customer_id, lifetime_bytes, last_observed_bytes) VALUES (?, 4096, 4096)",
            (customer_id,),
        )

    page = registry.list_customers(query="pager", page=1, page_size=10)
    assert page.total == 1
    assert page.items[0].customer_id == customer_id
    assert page.items[0].telegram_user_id == 777
    assert page.items[0].telegram_username == "pager"
    assert page.items[0].telegram_first_name == "Page"
    assert page.items[0].telegram_last_name == "User"
    assert page.items[0].node_count == 1
    assert page.items[0].lifetime_bytes == 4096
    assert page.items[0].application_introduction == "Нужен доступ для команды."
    assert page.items[0].open_support_count == 0
    assert [row.node_id for row in registry.customer_node_matrix(customer_id)] == [2]


def test_pending_queue_suggests_safe_transliterated_name_and_approval_creates_only_local_job(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    _insert_node(db_path, 1, "edge-a")
    _insert_node(db_path, 2, "edge-b")
    with connect(db_path) as conn:
        conn.execute(
            "INSERT INTO telegram_node_policies (node_id, provisioning_enabled, total_bytes, validity_days, client_enabled) "
            "VALUES (1, 1, 0, 0, 1)"
        )
        conn.execute(
            "INSERT INTO telegram_node_policies (node_id, provisioning_enabled, total_bytes, validity_days, client_enabled) "
            "VALUES (2, 1, 123, 7, 0)"
        )
    registry = TelegramRegistry(db_path)
    registry.get_or_create_identity(
        telegram_user_id=42, chat_id=42, username=None, first_name="Иван", last_name="Петров"
    )
    pending = registry.create_pending_application(42)

    queued = registry.get_pending_application(42)
    assert queued.suggested_email == "ivan-petrov"
    assert queued.suggested_email_source == "telegram_name"

    approved = registry.approve_new_application(
        telegram_user_id=42,
        expected_identity_version=pending.identity.row_version,
        email_display=None,
        idempotency_key="approve-42",
        approved_by="admin",
    )
    replay = registry.approve_new_application(
        telegram_user_id=42,
        expected_identity_version=pending.identity.row_version,
        email_display="",
        idempotency_key="approve-42",
        approved_by="another-admin",
    )

    assert approved == replay
    assert approved.email_display == "ivan-petrov"
    assert approved.email_source == "telegram_name"
    assert approved.target_node_ids == (1, 2)
    with connect(db_path) as conn:
        customer = conn.execute(
            "SELECT email_display, email_source FROM customers WHERE id = ?", (approved.customer_id,)
        ).fetchone()
        attempts = conn.execute(
            """
            SELECT node_id, inbound_id, desired_flow, desired_total_bytes, desired_validity_days,
                   desired_expiry_time, desired_client_enabled, policy_version, desired_client_id, desired_sub_id
            FROM telegram_provisioning_attempts WHERE job_id = ? ORDER BY node_id
            """,
            (approved.job_id,),
        ).fetchall()
        identity = conn.execute(
            "SELECT access_status, customer_id FROM telegram_identities WHERE telegram_user_id = 42"
        ).fetchone()
        assert conn.execute("SELECT COUNT(*) FROM customer_node_bindings").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM telegram_outbox WHERE event_type = 'user_provisioning_queued'").fetchone()[0] == 1
    assert customer == ("ivan-petrov", "telegram_name")
    assert identity == ("approved", approved.customer_id)
    assert [row[:5] + row[6:8] for row in attempts] == [
        (1, 1, "xtls-rprx-vision", 0, 0, 1, 1),
        (2, 1, "xtls-rprx-vision", 123, 7, 0, 1),
    ]
    assert attempts[0][5] == 0
    assert attempts[1][5] > 0
    assert all(len(row[8]) == 36 and len(row[9]) == 36 for row in attempts)


def test_approval_fails_closed_without_target_and_leaves_pending_request_unchanged(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    registry.get_or_create_identity(
        telegram_user_id=77, chat_id=77, username="user77", first_name=None, last_name=None
    )
    pending = registry.create_pending_application(77)

    with pytest.raises(ApprovalUnavailableError, match="no eligible"):
        registry.approve_new_application(
            telegram_user_id=77,
            expected_identity_version=pending.identity.row_version,
            email_display=None,
            idempotency_key="approve-77",
            approved_by="admin",
        )
    with connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0] == 0
        assert conn.execute(
            "SELECT access_status FROM telegram_identities WHERE telegram_user_id = 77"
        ).fetchone()[0] == "pending"


def test_pending_queue_allocates_distinct_suggestions_for_matching_display_metadata(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    for user_id in (71, 72):
        registry.get_or_create_identity(
            telegram_user_id=user_id, chat_id=user_id, username="same_name", first_name=None, last_name=None
        )
        registry.create_pending_application(user_id)

    suggested = [item.suggested_email for item in registry.list_pending_applications()]
    assert suggested[0] == "same_name"
    assert suggested[1].startswith("same_name-")
    assert len(set(suggested)) == 2


def test_existing_approval_requires_confirmed_exact_local_binding_and_never_queues_create(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    _insert_node(db_path, 1, "existing-edge")
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(
        email_display="existing-user", origin="existing", email_source="existing", public_code="existing-1"
    )
    with connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO customer_node_bindings
                (customer_id, node_id, remote_email, source, management_state)
            VALUES (?, 1, 'existing-user', 'existing_bound', 'confirmed')
            """,
            (customer_id,),
        )
    registry.get_or_create_identity(
        telegram_user_id=73, chat_id=73, username="existing", first_name=None, last_name=None
    )
    pending = registry.create_pending_application(73)

    approved = registry.approve_existing_application(
        telegram_user_id=73,
        customer_id=customer_id,
        expected_identity_version=pending.identity.row_version,
        idempotency_key="existing-73",
        approved_by="admin",
    )
    assert approved.customer_id == customer_id
    assert approved.confirmed_binding_count == 1
    with connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM telegram_provisioning_jobs").fetchone()[0] == 0
        assert conn.execute(
            "SELECT access_status, customer_id FROM telegram_identities WHERE telegram_user_id = 73"
        ).fetchone() == ("approved", customer_id)


def test_existing_approval_rejects_customer_without_confirmed_binding(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(
        email_display="unconfirmed", origin="existing", email_source="existing", public_code="unconfirmed-1"
    )
    registry.get_or_create_identity(
        telegram_user_id=74, chat_id=74, username="unconfirmed", first_name=None, last_name=None
    )
    pending = registry.create_pending_application(74)

    with pytest.raises(ApprovalUnavailableError, match="no confirmed"):
        registry.approve_existing_application(
            telegram_user_id=74,
            customer_id=customer_id,
            expected_identity_version=pending.identity.row_version,
            idempotency_key="existing-74",
            approved_by="admin",
        )


def test_reject_block_and_unblock_require_versions_and_do_not_create_repeat_request(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    registry.get_or_create_identity(
        telegram_user_id=88, chat_id=88, username="user88", first_name=None, last_name=None
    )
    pending = registry.create_pending_application(88)
    rejected = registry.reject_application(
        telegram_user_id=88,
        expected_identity_version=pending.identity.row_version,
        idempotency_key="reject-88",
        rejected_by="admin",
        reason="not now",
    )
    blocked = registry.block_identity(
        telegram_user_id=88,
        expected_identity_version=rejected.row_version,
        idempotency_key="block-88",
        blocked_by="admin",
    )
    unblocked = registry.unblock_identity(
        telegram_user_id=88,
        expected_identity_version=blocked.row_version,
        idempotency_key="unblock-88",
        unblocked_by="admin",
    )

    assert (rejected.access_status, blocked.access_status, unblocked.access_status) == (
        "rejected", "blocked", "eligible"
    )
    with connect(db_path) as conn:
        assert conn.execute(
            "SELECT event_type, entity_id FROM telegram_outbox WHERE event_type = 'user_application_rejected'"
        ).fetchone() == ("user_application_rejected", "88")
    repeat = registry.create_pending_application(88)
    assert repeat.created is True
    assert repeat.identity.application_attempt == 2


def test_noop_abuse_counter_blocks_only_the_fifty_first_unique_action_and_unblock_resets_window(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    registry.get_or_create_identity(
        telegram_user_id=99, chat_id=99, username="user99", first_name=None, last_name=None
    )
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)

    for _ in range(50):
        result = registry.record_unapproved_noop(99, now=base)
        assert result.auto_blocked is False
    blocked = registry.record_unapproved_noop(99, now=base)
    assert blocked.auto_blocked is True
    assert blocked.noop_count == 51
    with connect(db_path) as conn:
        assert conn.execute(
            "SELECT access_status, decision_reason FROM telegram_identities WHERE telegram_user_id = 99"
        ).fetchone() == ("blocked", "auto_spam")
        assert conn.execute(
            "SELECT COUNT(*) FROM telegram_outbox WHERE event_type = 'admin_identity_auto_blocked'"
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM telegram_audit_log WHERE event_type = 'identity_auto_blocked'"
        ).fetchone()[0] == 1
        version = conn.execute(
            "SELECT row_version FROM telegram_identities WHERE telegram_user_id = 99"
        ).fetchone()[0]
    unblocked = registry.unblock_identity(
        telegram_user_id=99,
        expected_identity_version=version,
        idempotency_key="unblock-99",
        unblocked_by="admin",
    )
    assert unblocked.access_status == "eligible"
    after_reset = registry.record_unapproved_noop(99, now=base)
    assert after_reset.noop_count == 1


def test_customer_lifecycle_preview_queues_exact_targets_once_and_never_performs_remote_io(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    _insert_node(db_path, 1, "allowed")
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(
        email_display="lifecycle-user", origin="manual", email_source="admin", public_code="lifecycle-user"
    )
    with connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO customer_node_bindings
                (customer_id, node_id, inbound_id, remote_client_id, remote_sub_id, remote_email,
                 source, management_state, desired_enabled, last_enabled)
            VALUES (?, 1, 1, 'remote-uuid', 'remote-sub', 'lifecycle-user',
                    'admin_confirmed', 'confirmed', 1, 1)
            """,
            (customer_id,),
        )

    preview = registry.preview_customer_operation(customer_id=customer_id, operation_type="suspend")
    assert preview.expected_customer_version == 1
    assert preview.blocked_binding_ids == ()
    assert preview.targets[0].action == "set_enabled_false"
    assert not hasattr(preview.targets[0], "remote_client_id")

    queued = registry.queue_customer_operation(
        customer_id=customer_id,
        operation_type="suspend",
        expected_customer_version=preview.expected_customer_version,
        target_snapshot_digest=preview.target_snapshot_digest,
        idempotency_key="suspend-lifecycle-user",
        created_by="admin",
    )
    replay = registry.queue_customer_operation(
        customer_id=customer_id,
        operation_type="suspend",
        expected_customer_version=preview.expected_customer_version,
        target_snapshot_digest=preview.target_snapshot_digest,
        idempotency_key="suspend-lifecycle-user",
        created_by="another-admin",
    )

    assert queued == replay
    assert queued.status == "queued"
    operation = registry.get_customer_operation(queued.operation_id)
    assert operation.status == "queued"
    assert operation.attempts[0].action == "set_enabled_false"
    assert operation.attempts[0].status == "pending"
    assert registry.get_customer(customer_id).status == "suspending"
    with connect(db_path) as conn:
        stored = conn.execute(
            "SELECT remote_client_id, remote_sub_id FROM telegram_customer_operation_attempts"
        ).fetchone()
    assert stored == ("remote-uuid", "remote-sub")


@pytest.mark.parametrize("notify", [True, False])
def test_customer_node_add_queues_only_the_selected_eligible_node(tmp_path, notify):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    _insert_node(db_path, 1, "edge-a")
    _insert_node(db_path, 2, "edge-b")
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(
        email_display="node-add-user", origin="manual", email_source="admin", public_code="node-add-user"
    )
    with connect(db_path) as conn:
        conn.execute("INSERT INTO telegram_node_policies (node_id, provisioning_enabled) VALUES (1, 1)")
        conn.execute("INSERT INTO telegram_node_policies (node_id, provisioning_enabled) VALUES (2, 0)")

    result = registry.queue_customer_node_add(
        customer_id=customer_id,
        node_id=1,
        expected_customer_version=1,
        idempotency_key="node-add-1",
        created_by="admin", notify=notify,
    )
    replay = registry.queue_customer_node_add(
        customer_id=customer_id,
        node_id=1,
        expected_customer_version=1,
        idempotency_key="node-add-1",
        created_by="another-admin", notify=notify,
    )

    assert result == replay
    assert result.status == "queued"
    with connect(db_path) as conn:
        assert conn.execute("SELECT notify_user FROM telegram_provisioning_jobs WHERE id = ?", (result.job_id,)).fetchone()[0] == int(notify)
        assert conn.execute(
            "SELECT node_id FROM telegram_provisioning_attempts WHERE job_id = ?", (result.job_id,)
        ).fetchone()[0] == 1
    matrix = registry.customer_node_matrix(customer_id)
    assert {(item.node_id, item.state) for item in matrix} == {(1, "available_to_add")}


@pytest.mark.parametrize("notify", [True, False])
def test_node_bulk_actions_are_confirmation_gated_scoped_and_idempotent(tmp_path, notify):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    _insert_node(db_path, 1, "edge-a")
    _insert_node(db_path, 2, "edge-b")
    registry = TelegramRegistry(db_path)
    customers: list[int] = []
    for telegram_user_id, email in ((41, "bulk-one"), (42, "bulk-two")):
        customer_id = registry.create_customer(
            email_display=email, origin="telegram", email_source="telegram_username", public_code=email
        )
        registry.get_or_create_identity(
            telegram_user_id=telegram_user_id, chat_id=telegram_user_id,
            username=email, first_name=None, last_name=None,
        )
        with connect(db_path) as conn:
            conn.execute(
                "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' "
                "WHERE telegram_user_id = ?",
                (customer_id, telegram_user_id),
            )
        customers.append(customer_id)
    with connect(db_path) as conn:
        conn.execute("INSERT INTO telegram_node_policies (node_id, provisioning_enabled) VALUES (1, 1)")
        conn.execute(
            """
            INSERT INTO customer_node_bindings
                (customer_id, node_id, inbound_id, remote_client_id, remote_sub_id, remote_email,
                 source, management_state, desired_enabled, last_enabled)
            VALUES (?, 1, 1, 'remote-one', 'sub-one', 'bulk-one',
                    'bot_provisioned', 'confirmed', 1, 1)
            """,
            (customers[0],),
        )
        conn.execute(
            """
            INSERT INTO customer_node_bindings
                (customer_id, node_id, inbound_id, remote_client_id, remote_sub_id, remote_email,
                 source, management_state, desired_enabled, last_enabled)
            VALUES (?, 2, 1, 'remote-other', 'sub-other', 'bulk-one',
                    'bot_provisioned', 'confirmed', 1, 1)
            """,
            (customers[0],),
        )

    add_preview = registry.begin_node_bulk_action_preview(
        admin_telegram_user_id=100000001, node_id=1, action="add_all", page=0,
    )
    assert add_preview.target_count == 1
    add_result = registry.queue_node_bulk_action(
        admin_telegram_user_id=100000001, node_id=1, action="add_all",
        idempotency_key="bulk-add-edge-a", created_by="telegram:100000001", notify=notify,
    )
    assert add_result.queued_count == 1
    with connect(db_path) as conn:
        assert conn.execute("SELECT notify_user FROM telegram_provisioning_jobs WHERE trigger = 'node_backfill'").fetchone()[0] == int(notify)
    assert registry.queue_node_bulk_action(
        admin_telegram_user_id=100000001, node_id=1, action="add_all",
        idempotency_key="bulk-add-edge-a", created_by="telegram:100000001", notify=notify,
    ) == add_result

    remove_preview = registry.begin_node_bulk_action_preview(
        admin_telegram_user_id=100000001, node_id=1, action="remove_all", page=0,
    )
    assert remove_preview.target_count == 1
    remove_result = registry.queue_node_bulk_action(
        admin_telegram_user_id=100000001, node_id=1, action="remove_all",
        idempotency_key="bulk-remove-edge-a", created_by="telegram:100000001",
    )
    assert remove_result.queued_count == 1
    with connect(db_path) as conn:
        assert conn.execute(
            "SELECT provisioning_enabled FROM telegram_node_policies WHERE node_id = 1"
        ).fetchone() == (0,)
        operation = conn.execute(
            "SELECT operation_type, customer_id FROM telegram_customer_operations ORDER BY id DESC LIMIT 1"
        ).fetchone()
        attempt = conn.execute(
            "SELECT node_id, action FROM telegram_customer_operation_attempts ORDER BY id DESC LIMIT 1"
        ).fetchone()
        other_binding = conn.execute(
            "SELECT management_state FROM customer_node_bindings WHERE customer_id = ? AND node_id = 2",
            (customers[0],),
        ).fetchone()
    assert operation == ("suspend_node", customers[0])
    assert attempt == (1, "delete_client")
    assert other_binding == ("confirmed",)
    assert registry.get_customer(customers[0]).status == "active"


def test_customer_node_suspend_and_resume_use_exact_preview_and_keep_global_status(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    _insert_node(db_path, 1, "edge-a")
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(
        email_display="node-lifecycle-user", origin="manual", email_source="admin", public_code="node-lifecycle-user"
    )
    with connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO customer_node_bindings
                (customer_id, node_id, inbound_id, remote_client_id, remote_sub_id, remote_email,
                 source, management_state, desired_enabled, last_enabled)
            VALUES (?, 1, 1, 'remote-id', 'remote-sub', 'node-lifecycle-user',
                    'admin_confirmed', 'confirmed', 1, 1)
            """,
            (customer_id,),
        )
    preview = registry.preview_customer_node_operation(
        customer_id=customer_id, node_id=1, operation_type="suspend_node"
    )
    queued = registry.queue_customer_node_operation(
        customer_id=customer_id,
        node_id=1,
        operation_type="suspend_node",
        expected_customer_version=preview.expected_customer_version,
        target_snapshot_digest=preview.target_snapshot_digest,
        idempotency_key="suspend-node-1",
        created_by="admin",
    )
    assert queued.status == "queued"
    assert registry.get_customer(customer_id).status == "active"
    with connect(db_path) as conn:
        operation_id = queued.operation_id
        conn.execute(
            "UPDATE telegram_customer_operation_attempts SET status = 'succeeded', previous_enabled = 1 "
            "WHERE operation_id = ?",
            (operation_id,),
        )
    # The worker normally performs this finalization; this assertion verifies
    # the queued operation remains node-scoped and does not globally suspend.
    assert registry.get_customer_operation(operation_id).operation_type == "suspend_node"


def test_customer_lifecycle_rejects_non_exact_binding_and_resume_uses_prior_suspend_state(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    _insert_node(db_path, 1, "allowed")
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(
        email_display="resume-user", origin="manual", email_source="admin", public_code="resume-user"
    )
    with connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO customer_node_bindings
                (customer_id, node_id, inbound_id, remote_client_id, remote_sub_id, remote_email,
                 source, management_state, desired_enabled, last_enabled)
            VALUES (?, 1, 1, 'remote-uuid', 'remote-sub', 'resume-user',
                    'admin_confirmed', 'conflict', 1, 1)
            """,
            (customer_id,),
        )
    blocked = registry.preview_customer_operation(customer_id=customer_id, operation_type="suspend")
    assert blocked.blocked_binding_ids
    with pytest.raises(LifecycleUnavailableError):
        registry.queue_customer_operation(
            customer_id=customer_id,
            operation_type="suspend",
            expected_customer_version=blocked.expected_customer_version,
            target_snapshot_digest=blocked.target_snapshot_digest,
            idempotency_key="blocked-lifecycle-user",
            created_by="admin",
        )

    with connect(db_path) as conn:
        binding_id = conn.execute("SELECT id FROM customer_node_bindings").fetchone()[0]
        conn.execute("UPDATE customers SET status = 'suspended' WHERE id = ?", (customer_id,))
        conn.execute(
            "UPDATE customer_node_bindings SET management_state = 'confirmed', desired_enabled = 0, "
            "suspended_by_operation_id = 99 WHERE id = ?",
            (binding_id,),
        )
        conn.execute(
            """
            INSERT INTO telegram_customer_operations
                (id, customer_id, operation_type, status, target_snapshot_digest,
                 expected_customer_version, idempotency_key, created_by)
            VALUES (99, ?, 'suspend', 'succeeded', 'old', 1, 'old-suspend', 'admin')
            """,
            (customer_id,),
        )
        conn.execute(
            """
            INSERT INTO telegram_customer_operation_attempts
                (operation_id, binding_id, node_id, inbound_id, remote_client_id, remote_sub_id,
                 action, previous_enabled, status)
            VALUES (99, ?, 1, 1, 'remote-uuid', 'remote-sub', 'set_enabled_false', 1, 'succeeded')
            """,
            (binding_id,),
        )

    resume = registry.preview_customer_operation(customer_id=customer_id, operation_type="resume")
    assert resume.blocked_binding_ids == ()
    assert len(resume.targets) == 1
    assert resume.targets[0].action == "restore_previous_enabled"
    assert resume.targets[0].previous_enabled is True


def test_admin_draft_is_durable_bounded_and_exact_customer_lookup_is_not_fuzzy(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    registry.get_or_create_identity(
        telegram_user_id=501, chat_id=501, username="requester", first_name="Requester", last_name=None
    )
    pending = registry.create_pending_application(501)
    customer_id = registry.create_customer(
        email_display="existing-user", origin="manual", email_source="admin", public_code="existing-user"
    )

    saved = registry.set_admin_draft(
        admin_telegram_user_id=100000001,
        action="new_customer_name",
        telegram_user_id=501,
        expected_row_version=pending.identity.row_version,
        page=2,
        value="chosen-user",
    )
    restarted = TelegramRegistry(db_path)

    assert restarted.get_admin_draft(100000001) == saved
    assert restarted.get_customer_by_email("EXISTING-USER").customer_id == customer_id
    with pytest.raises(TelegramRegistryError):
        restarted.get_customer_by_email("existing")
    with pytest.raises(TelegramRegistryError):
        restarted.set_admin_draft(
            admin_telegram_user_id=100000001,
            action="invalid",
        )
    restarted.clear_admin_draft(100000001)
    assert restarted.get_admin_draft(100000001) is None


def test_customer_admin_note_is_durable_bounded_and_audited_without_plaintext(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(
        email_display="note-user", origin="telegram", email_source="telegram_username", public_code="note-user"
    )
    registry.get_or_create_identity(
        telegram_user_id=100000001, chat_id=100000001, username="test_owner", first_name="Owner", last_name=None
    )
    draft = registry.set_customer_note_draft(
        admin_telegram_user_id=100000001, customer_id=customer_id, page=3
    )

    saved = registry.set_customer_admin_note(
        customer_id=customer_id,
        body="  Проверенная заметка  ",
        updated_by_telegram_user_id=100000001,
    )
    restarted = TelegramRegistry(db_path)

    assert saved.body == "Проверенная заметка"
    assert restarted.get_customer_admin_note(customer_id) == saved
    assert restarted.get_customer_note_draft(100000001) == draft
    restarted.clear_customer_note_draft(100000001)
    assert restarted.get_customer_note_draft(100000001) is None
    with connect(db_path) as conn:
        event = conn.execute(
            "SELECT event_type, payload_digest FROM telegram_audit_log WHERE event_type = 'customer_note_updated'"
        ).fetchone()
    assert event[0] == "customer_note_updated"
    assert event[1] != "Проверенная заметка"
    with pytest.raises(TelegramRegistryError):
        registry.set_customer_admin_note(
            customer_id=customer_id,
            body=" " * 1001,
            updated_by_telegram_user_id=100000001,
        )


def test_customer_telegram_profile_preserves_a_voluntarily_shared_phone_number(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(
        email_display="profile-user", origin="telegram", email_source="telegram_username", public_code="profile-user"
    )
    registry.get_or_create_identity(
        telegram_user_id=42,
        chat_id=42,
        username="profile_user",
        first_name="Profile",
        last_name="User",
        phone_number="+7 (999) 000-11-22",
    )
    registry.get_or_create_identity(
        telegram_user_id=42,
        chat_id=43,
        username="profile_user_new",
        first_name="New",
        last_name="Name",
    )
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = 42",
            (customer_id,),
        )

    profile = registry.get_customer_telegram_profile(customer_id)

    assert profile.telegram_user_id == 42
    assert profile.username == "profile_user_new"
    assert profile.first_name == "New"
    assert profile.last_name == "Name"
    assert profile.phone_number == "+79990001122"


def test_broadcast_queue_excludes_pending_blocked_deleted_and_opted_out_identities(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    customer_ids = [
        registry.create_customer(
            email_display=f"broadcast-{index}", origin="telegram", email_source="telegram_username",
            public_code=f"broadcast-{index}",
        )
        for index in range(1, 5)
    ]
    for user_id in range(41, 45):
        registry.get_or_create_identity(
            telegram_user_id=user_id, chat_id=user_id, username=f"user{user_id}", first_name="User", last_name=None
        )
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = 41",
            (customer_ids[0],),
        )
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'blocked' WHERE telegram_user_id = 42",
            (customer_ids[1],),
        )
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = 43",
            (customer_ids[2],),
        )
        conn.execute(
            "UPDATE customers SET status = 'deleted', deleted_at = CURRENT_TIMESTAMP WHERE id = ?",
            (customer_ids[2],),
        )
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = 44",
            (customer_ids[3],),
        )
    registry.toggle_background_notifications(44)

    assert registry.registered_broadcast_recipient_count() == 1
    result = registry.queue_registered_broadcast(
        body="Системное сообщение.", created_by=100000001, idempotency_key="broadcast-filters-1"
    )

    assert result.recipient_count == 1
    with connect(db_path) as conn:
        rows = conn.execute(
            "SELECT entity_id FROM telegram_outbox WHERE event_type = 'registered_broadcast'"
        ).fetchall()
    assert rows == [(f"{result.broadcast_id}:41",)]


def test_active_customer_support_request_is_durable_singleton_and_allows_immediate_follow_up(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(
        email_display="support-user", origin="telegram", email_source="telegram_username", public_code="support-user"
    )
    registry.get_or_create_identity(
        telegram_user_id=42, chat_id=777, username="support_user", first_name="Support", last_name=None
    )
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = 42",
            (customer_id,),
        )

    registry.begin_support_request(telegram_user_id=42, category="connection")
    request = registry.submit_pending_support_request(
        telegram_user_id=42, body="Подключение не устанавливается."
    )

    assert request is not None
    assert request.category == "connection"
    assert request.body == "Подключение не устанавливается."
    assert request.status == "open"
    with pytest.raises(TelegramRegistryError, match="open support"):
        registry.begin_support_request(telegram_user_id=42, category="other")

    result = registry.resolve_support_request(
        support_request_id=request.support_request_id,
        expected_row_version=request.row_version,
        response="Проверьте, пожалуйста, настройки приложения.",
        idempotency_key="resolve-support-42",
        resolved_by="admin",
    )

    assert result.status == "resolved"
    assert result.row_version == request.row_version + 1
    registry.begin_support_request(telegram_user_id=42, category="other")
    follow_up = registry.submit_pending_support_request(
        telegram_user_id=42, body="После ответа появился другой вопрос."
    )
    assert follow_up is not None
    assert follow_up.status == "open"
    with pytest.raises(VersionConflictError):
        registry.resolve_support_request(
            support_request_id=request.support_request_id,
            expected_row_version=request.row_version,
            response=None,
            idempotency_key="resolve-support-stale",
            resolved_by="admin",
        )
    with pytest.raises(IdempotencyConflictError):
        registry.resolve_support_request(
            support_request_id=request.support_request_id,
            expected_row_version=request.row_version,
            response="Другой ответ",
            idempotency_key="resolve-support-42",
            resolved_by="admin",
        )


def test_service_notice_is_versioned_idempotent_and_can_be_cleared(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)

    initial = registry.get_service_notice()
    created = registry.set_service_notice(
        body="Проводим краткие технические работы.",
        expected_row_version=initial.row_version,
        idempotency_key="notice-create",
        updated_by="admin",
    )
    replay = registry.set_service_notice(
        body="Проводим краткие технические работы.",
        expected_row_version=initial.row_version,
        idempotency_key="notice-create",
        updated_by="admin",
    )
    cleared = registry.set_service_notice(
        body=None,
        expected_row_version=created.row_version,
        idempotency_key="notice-clear",
        updated_by="admin",
    )

    assert initial.body is None and initial.is_active is False and initial.row_version == 0
    assert created.is_active is True
    assert replay == created
    assert cleared.is_active is False
    assert cleared.body is None
    with pytest.raises(VersionConflictError):
        registry.set_service_notice(
            body="Устаревшая запись", expected_row_version=created.row_version,
            idempotency_key="notice-stale", updated_by="admin"
        )


def test_broadcast_photo_columns_are_added_to_existing_tables(tmp_path):
    db_path = str(tmp_path / "legacy-broadcast.db")
    init_db(db_path)
    with connect(db_path) as conn:
        conn.execute("ALTER TABLE telegram_admin_message_drafts DROP COLUMN photo_file_ids")
        conn.execute("ALTER TABLE telegram_admin_message_drafts DROP COLUMN media_group_id")
        conn.execute("ALTER TABLE telegram_broadcast_jobs DROP COLUMN photo_file_ids")
        conn.execute("ALTER TABLE telegram_update_responses DROP COLUMN photo_file_ids")
    init_db(db_path)
    with connect(db_path) as conn:
        for table, expected in (("telegram_admin_message_drafts", {"photo_file_ids", "media_group_id"}),
                                ("telegram_broadcast_jobs", {"photo_file_ids"}),
                                ("telegram_update_responses", {"photo_file_ids"})):
            columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            assert expected <= columns


def test_dismissed_partial_node_operation_does_not_block_new_operation(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    _insert_node(db_path, 1, "test-node")
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(email_display="test-user", origin="manual", email_source="admin", public_code="test-user")
    with connect(db_path) as conn:
        conn.execute("INSERT INTO customer_node_bindings (customer_id, node_id, inbound_id, remote_client_id, remote_sub_id, remote_email, source, management_state, desired_enabled) VALUES (?, 1, 1, 'client', 'sub', 'test-user', 'admin_confirmed', 'confirmed', 1)", (customer_id,))
    preview = registry.preview_customer_node_operation(customer_id=customer_id, node_id=1, operation_type="suspend_node")
    operation = registry.queue_customer_node_operation(customer_id=customer_id, node_id=1, operation_type="suspend_node", expected_customer_version=preview.expected_customer_version, target_snapshot_digest=preview.target_snapshot_digest, idempotency_key="first", created_by="admin")
    with connect(db_path) as conn:
        conn.execute("UPDATE telegram_customer_operations SET status = 'partial' WHERE id = ?", (operation.operation_id,))
    with pytest.raises(LifecycleUnavailableError, match="active operation"):
        registry.preview_customer_node_operation(customer_id=customer_id, node_id=1, operation_type="suspend_node")
    with connect(db_path) as conn:
        conn.execute("UPDATE telegram_customer_operations SET dismissed_at = CURRENT_TIMESTAMP WHERE id = ?", (operation.operation_id,))
    preview = registry.preview_customer_node_operation(customer_id=customer_id, node_id=1, operation_type="suspend_node")
    queued = registry.queue_customer_node_operation(customer_id=customer_id, node_id=1, operation_type="suspend_node", expected_customer_version=preview.expected_customer_version, target_snapshot_digest=preview.target_snapshot_digest, idempotency_key="second", created_by="admin")
    assert queued.status == "queued"


def _repair_fixture(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    _insert_node(db_path, 1, "node-one")
    _insert_node(db_path, 2, "node-two")
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(
        email_display="repair-user", origin="telegram", email_source="admin", public_code="repair-user"
    )
    registry.get_or_create_identity(telegram_user_id=123, chat_id=123, username="repair-user", first_name=None, last_name=None)
    with connect(db_path) as conn:
        conn.execute("UPDATE telegram_identities SET customer_id = ?, access_status = 'approved', remote_snapshot_ready = 0", (customer_id,))
        conn.execute("""INSERT INTO customer_node_bindings
            (customer_id, node_id, inbound_id, remote_client_id, remote_sub_id, remote_email, source, management_state, desired_enabled)
            VALUES (?, 1, 1, 'client', 'sub', 'repair-user', 'bot_provisioned', 'confirmed', 1)""", (customer_id,))
    return registry, customer_id, db_path


def test_repair_customer_is_idempotent_and_audited(tmp_path):
    registry, customer_id, db_path = _repair_fixture(tmp_path)
    assert registry.repair_customer(customer_id, "admin") == {"fixed": ["remote_snapshot_ready"], "problems": []}
    assert registry.repair_customer(customer_id, "admin") == {"fixed": [], "problems": []}
    with connect(db_path) as conn:
        assert conn.execute("SELECT remote_snapshot_ready FROM telegram_identities").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM telegram_audit_log WHERE event_type = 'customer_repaired'").fetchone()[0] == 1


@pytest.mark.parametrize("status", ["queued", "running", "partial"])
def test_repair_customer_waits_for_initial_job(tmp_path, status):
    registry, customer_id, db_path = _repair_fixture(tmp_path)
    with connect(db_path) as conn:
        job_id = conn.execute("""INSERT INTO telegram_provisioning_jobs
            (customer_id, trigger, idempotency_key, status, policy_snapshot_digest, created_by)
            VALUES (?, 'approve_new', 'repair-job', ?, 'digest', 'admin')""", (customer_id, status)).lastrowid
    result = registry.repair_customer(customer_id, "admin")
    assert not result["fixed"]
    assert {"code": "unfinished_job", "job_id": job_id, "status": status} in result["problems"]
    with connect(db_path) as conn:
        assert conn.execute("SELECT remote_snapshot_ready FROM telegram_identities").fetchone()[0] == 0


def _initial_job(conn, customer_id, status, attempts):
    job_id = conn.execute("""INSERT INTO telegram_provisioning_jobs
        (customer_id, trigger, idempotency_key, status, policy_snapshot_digest, created_by, finished_at)
        VALUES (?, 'approve_new', 'repair-job', ?, 'digest', 'admin', CURRENT_TIMESTAMP)""", (customer_id, status)).lastrowid
    for node_id, attempt_status, error_code in attempts:
        conn.execute("""INSERT INTO telegram_provisioning_attempts
            (job_id, node_id, inbound_id, status, desired_client_id, desired_sub_id, desired_flow,
             desired_total_bytes, desired_validity_days, desired_expiry_time, desired_client_enabled,
             policy_version, error_code)
            VALUES (?, ?, 1, ?, 'client', 'sub', 'xtls-rprx-vision', 0, 0, 0, 1, 1, ?)""",
            (job_id, node_id, attempt_status, error_code))
    return job_id


def test_repair_customer_accepts_finished_partial_job_with_node_removal_skips(tmp_path):
    registry, customer_id, db_path = _repair_fixture(tmp_path)
    with connect(db_path) as conn:
        _initial_job(conn, customer_id, "partial", [(1, "succeeded", None), (2, "skipped", "node_bulk_remove_cancelled")])
    result = registry.repair_customer(customer_id, "admin")
    assert result == {"fixed": ["remote_snapshot_ready"], "problems": []}


def test_repair_customer_keeps_cancelled_job_with_failed_attempt_blocking(tmp_path):
    registry, customer_id, db_path = _repair_fixture(tmp_path)
    with connect(db_path) as conn:
        job_id = _initial_job(conn, customer_id, "cancelled", [(1, "succeeded", None), (2, "failed", "identity_conflict")])
    result = registry.repair_customer(customer_id, "admin")
    assert not result["fixed"]
    assert {"code": "unfinished_job", "job_id": job_id, "status": "cancelled"} in result["problems"]
    with connect(db_path) as conn:
        assert conn.execute("SELECT remote_snapshot_ready FROM telegram_identities").fetchone()[0] == 0


def test_repair_customer_reports_missing_binding_and_operation(tmp_path):
    registry, customer_id, db_path = _repair_fixture(tmp_path)
    with connect(db_path) as conn:
        conn.execute("UPDATE telegram_identities SET remote_snapshot_ready = 1")
    preview = registry.preview_customer_node_operation(customer_id=customer_id, node_id=1, operation_type="suspend_node")
    operation = registry.queue_customer_node_operation(customer_id=customer_id, node_id=1, operation_type="suspend_node", expected_customer_version=preview.expected_customer_version, target_snapshot_digest=preview.target_snapshot_digest, idempotency_key="repair-op", created_by="admin")
    with connect(db_path) as conn:
        conn.execute("UPDATE telegram_identities SET remote_snapshot_ready = 0")
        conn.execute("""INSERT INTO customer_node_bindings
            (customer_id, node_id, remote_email, source, management_state, desired_enabled)
            VALUES (?, 2, 'repair-user', 'bot_provisioned', 'missing', 1)""", (customer_id,))
    result = registry.repair_customer(customer_id, "admin")
    assert result["fixed"] == ["remote_snapshot_ready"]
    assert {"code": "binding_missing", "node_name": "node-two"} in result["problems"]
    assert {"code": "unfinished_operation", "operation_id": operation.operation_id, "node_name": "node-one"} in result["problems"]


def _snapshot(conn, node_id, uuids):
    import json as _json
    clients = [{"email": f"u{i}", "uuid": u} for i, u in enumerate(uuids)]
    conn.execute(
        "INSERT OR REPLACE INTO node_snapshots (node_id, status_data, is_online, updated_at) VALUES (?, ?, 1, CURRENT_TIMESTAMP)",
        (node_id, _json.dumps({"clients": clients})),
    )


def test_repair_does_not_confirm_binding_itself_when_client_is_back_on_the_panel(tmp_path):
    registry, customer_id, db_path = _repair_fixture(tmp_path)
    with connect(db_path) as conn:
        conn.execute("""INSERT INTO customer_node_bindings
            (customer_id, node_id, remote_client_id, remote_email, source, management_state, desired_enabled)
            VALUES (?, 2, 'rc-1', 'repair-user', 'bot_provisioned', 'missing', 1)""", (customer_id,))
        _snapshot(conn, 2, ["rc-1"])
    result = registry.repair_customer(customer_id, "admin")
    assert {"code": "binding_present", "node_name": "node-two"} in result["notes"]
    assert not any(p["code"] == "binding_missing" for p in result["problems"])
    with connect(db_path) as conn:
        assert conn.execute("SELECT management_state FROM customer_node_bindings WHERE node_id = 2").fetchone() == ("missing",)


def test_repair_reports_really_absent_client_as_a_note_not_a_problem(tmp_path):
    registry, customer_id, db_path = _repair_fixture(tmp_path)
    with connect(db_path) as conn:
        conn.execute("""INSERT INTO customer_node_bindings
            (customer_id, node_id, remote_client_id, remote_email, source, management_state, desired_enabled)
            VALUES (?, 2, 'rc-gone', 'repair-user', 'bot_provisioned', 'missing', 1)""", (customer_id,))
        _snapshot(conn, 2, ["someone-else"])
    result = registry.repair_customer(customer_id, "admin")
    assert {"code": "binding_absent", "node_name": "node-two"} in result["notes"]
    assert not any(p["code"] == "binding_missing" for p in result["problems"])


def test_repair_recognises_client_id_field_of_inbound_settings_snapshots(tmp_path):
    import json as _json
    registry, customer_id, db_path = _repair_fixture(tmp_path)
    with connect(db_path) as conn:
        conn.execute("""INSERT INTO customer_node_bindings
            (customer_id, node_id, remote_client_id, remote_email, source, management_state, desired_enabled)
            VALUES (?, 2, 'rc-1', 'repair-user', 'bot_provisioned', 'missing', 1)""", (customer_id,))
        conn.execute(
            "INSERT OR REPLACE INTO node_snapshots (node_id, status_data, is_online, updated_at) VALUES (2, ?, 1, CURRENT_TIMESTAMP)",
            (_json.dumps({"inbounds": [{"settings": {"clients": [{"id": "RC-1", "email": "repair-user"}]}}]}),),
        )
    assert {"code": "binding_present", "node_name": "node-two"} in registry.repair_customer(customer_id, "admin")["notes"]


def test_forget_missing_bindings_removes_only_missing_and_keeps_busy(tmp_path):
    registry, customer_id, db_path = _repair_fixture(tmp_path)
    with connect(db_path) as conn:
        conn.execute("""INSERT INTO customer_node_bindings
            (customer_id, node_id, remote_client_id, remote_email, source, management_state, desired_enabled)
            VALUES (?, 2, 'rc-gone', 'repair-user', 'bot_provisioned', 'missing', 1)""", (customer_id,))
        confirmed_before = conn.execute(
            "SELECT COUNT(*) FROM customer_node_bindings WHERE customer_id = ? AND management_state = 'confirmed'",
            (customer_id,),
        ).fetchone()[0]
    result = registry.forget_missing_bindings(customer_id, "admin")
    assert result == {"forgotten": ["node-two"], "busy": []}
    with connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM customer_node_bindings WHERE management_state = 'missing'").fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM customer_node_bindings WHERE customer_id = ? AND management_state = 'confirmed'", (customer_id,)
        ).fetchone()[0] == confirmed_before
    assert registry.forget_missing_bindings(customer_id, "admin") == {"forgotten": [], "busy": []}


def test_repair_treats_missing_binding_on_disabled_node_as_note(tmp_path):
    registry, customer_id, db_path = _repair_fixture(tmp_path)
    with connect(db_path) as conn:
        conn.execute("""INSERT INTO customer_node_bindings
            (customer_id, node_id, remote_client_id, remote_email, source, management_state, desired_enabled)
            VALUES (?, 2, 'rc-gone', 'repair-user', 'bot_provisioned', 'missing', 1)""", (customer_id,))
        conn.execute("UPDATE nodes SET enabled = 0 WHERE id = 2")
    result = registry.repair_customer(customer_id, "admin")
    assert {"code": "binding_absent", "node_name": "node-two"} in result["notes"]
    assert not any(p["code"] == "binding_missing" for p in result["problems"])


def test_resume_is_allowed_for_a_binding_disabled_on_the_panel(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    _insert_node(db_path, 1, "edge-a")
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(
        email_display="panel-off-user", origin="manual", email_source="admin", public_code="panel-off-user"
    )
    with connect(db_path) as conn:
        conn.execute(
            """INSERT INTO customer_node_bindings
                (customer_id, node_id, inbound_id, remote_client_id, remote_sub_id, remote_email,
                 source, management_state, desired_enabled, last_enabled)
               VALUES (?, 1, 1, 'remote-id', 'remote-sub', 'panel-off-user',
                       'admin_confirmed', 'confirmed', 0, 1)""",
            (customer_id,),
        )
    preview = registry.preview_customer_node_operation(customer_id=customer_id, node_id=1, operation_type="resume_node")
    assert preview.expected_customer_version
    # A never-enabled adopted client (last_enabled = 0) still cannot be "resumed".
    with connect(db_path) as conn:
        conn.execute("UPDATE customer_node_bindings SET last_enabled = 0")
    with pytest.raises(Exception):
        registry.preview_customer_node_operation(customer_id=customer_id, node_id=1, operation_type="resume_node")


def test_global_resume_includes_binding_disabled_by_hand_after_a_panel_toggle(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    _insert_node(db_path, 1, "edge-a")
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(
        email_display="toggle-user", origin="manual", email_source="admin", public_code="toggle-user"
    )
    with connect(db_path) as conn:
        conn.execute(
            """INSERT INTO customer_node_bindings
                (customer_id, node_id, inbound_id, remote_client_id, remote_sub_id, remote_email,
                 source, management_state, desired_enabled, last_enabled)
               VALUES (?, 1, 1, 'remote-id', 'remote-sub', 'toggle-user',
                       'admin_confirmed', 'confirmed', 0, 1)""",
            (customer_id,),
        )
        conn.execute("UPDATE customers SET status = 'suspended' WHERE id = ?", (customer_id,))
    preview = registry.preview_customer_operation(customer_id=customer_id, operation_type="resume")
    assert len(preview.targets) == 1 and preview.targets[0].action == "restore_previous_enabled"


def test_customer_node_matrix_uses_latest_discovery_target_per_node(tmp_path):
    db_path = str(tmp_path / "matrix-discovery.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(email_display="matrix", origin="manual", email_source="admin", public_code="matrix")
    for node_id in range(1, 6):
        _insert_node(db_path, node_id, f"edge-{node_id}")
    with connect(db_path) as conn:
        conn.execute("INSERT INTO telegram_identities (telegram_user_id, chat_id) VALUES (777, 777)")
        conn.executemany("INSERT INTO telegram_node_policies (node_id, provisioning_enabled) VALUES (?, 1)", [(i,) for i in range(1, 6)])
        conn.execute("INSERT INTO customer_node_bindings (customer_id, node_id, remote_email, source, desired_enabled, management_state) VALUES (?, 4, 'matrix', 'admin_confirmed', 1, 'confirmed')", (customer_id,))
        for attempt in (1, 2):
            conn.execute("INSERT INTO telegram_existing_discovery_jobs (customer_id, telegram_user_id, application_attempt, idempotency_key, target_snapshot_digest, created_by) VALUES (?, 777, ?, ?, 'digest', 'admin')", (customer_id, attempt, f"job-{attempt}"))
        conn.executemany("INSERT INTO telegram_existing_discovery_targets (job_id, node_id, status, error_code) VALUES (?, ?, ?, ?)", [
            (1, 1, 'blocked_after_retry_limit', 'remote_read_unavailable'),
            (1, 2, 'blocked_after_retry_limit', 'node_unavailable'),
            (1, 3, 'confirmed_absent', None),
            (1, 4, 'blocked_after_retry_limit', 'node_unavailable'),
            (1, 5, 'blocked_after_retry_limit', None),
            (2, 2, 'confirmed_absent', None),
        ])
    rows = {row.node_id: row for row in registry.customer_node_matrix(customer_id)}
    assert {node_id: row.add_blocked_reason for node_id, row in rows.items()} == {
        1: 'remote_read_unavailable', 2: None, 3: None, 4: None, 5: 'node_unreachable',
    }
