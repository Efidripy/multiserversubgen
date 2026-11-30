from __future__ import annotations

import json
import os
import socket
import sys

from fastapi import FastAPI
from fastapi.testclient import TestClient


sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from routers.telegram_admin import build_telegram_admin_router
from services.db_bootstrap import connect, init_db
from services.telegram_registry import TelegramRegistry


def _build_client(
    tmp_path, *, username: str = "admin", role: str = "admin", options=None, client_mgr=None, is_owner: bool = False
):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    with connect(db_path) as conn:
        conn.execute("INSERT OR IGNORE INTO nodes (id, name) VALUES (1, 'edge-1')")
    app = FastAPI()
    app.include_router(
        build_telegram_admin_router(
            check_auth=lambda _request: username,
            get_user_role=lambda _username: role,
            db_path=db_path,
            list_nodes=lambda: [{"id": 1, "name": "edge-1", "enabled": 1, "read_only": 0}],
            get_cached_inbound_options=lambda _nodes: options or [],
            client_mgr=client_mgr,
            is_owner=lambda _username: is_owner,
        )
    )
    return TestClient(app)


def _policy_payload(**overrides):
    payload = {
        "provisioning_enabled": True,
        "total_bytes": "",
        "validity_days": None,
        "client_enabled": "",
        "expected_policy_version": 0,
        "idempotency_key": "test-create-policy",
    }
    payload.update(overrides)
    return payload


def test_telegram_policy_routes_are_admin_only(tmp_path):
    client = _build_client(tmp_path, username="viewer", role="viewer")

    assert client.get("/api/v1/telegram/node-policies").status_code == 403
    assert client.put("/api/v1/telegram/node-policies/1", json=_policy_payload()).status_code == 403


def test_transport_routes_keep_direct_default_and_reject_unconfigured_local_mode(tmp_path):
    client = _build_client(tmp_path)

    current = client.get("/api/v1/telegram/transport")
    assert current.status_code == 200
    assert current.json()["transport"] == {
        "mode": "direct",
        "row_version": 1,
        "configured": False,
        "reachable": False,
        "proxy_host": None,
        "proxy_port": None,
        "updated_by": "system",
        "updated_at": current.json()["transport"]["updated_at"],
    }
    rejected = client.put(
        "/api/v1/telegram/transport",
        json={"mode": "local_proxy", "expected_row_version": 1},
    )
    assert rejected.status_code == 409
    assert "loopback" in rejected.json()["detail"]

    viewer = _build_client(tmp_path, username="viewer", role="viewer")
    assert viewer.get("/api/v1/telegram/transport").status_code == 403


def test_transport_route_persists_only_a_reachable_loopback_proxy_endpoint(tmp_path):
    client = _build_client(tmp_path)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(4)
        port = listener.getsockname()[1]
        response = client.put(
            "/api/v1/telegram/transport",
            json={
                "mode": "local_proxy",
                "expected_row_version": 1,
                "proxy_host": "127.0.0.1",
                "proxy_port": port,
            },
        )

    assert response.status_code == 200
    assert response.json()["transport"].get("mode") == "local_proxy"
    assert response.json()["transport"].get("proxy_host") == "127.0.0.1"
    assert response.json()["transport"].get("proxy_port") == port


def test_policy_route_uses_backend_inbound_proof_and_normalizes_defaults(tmp_path):
    client = _build_client(
        tmp_path,
        options=[{"node_id": 1, "id": 1, "enable": True, "protocol": "vless", "tlsFlowCapable": True}],
    )

    response = client.put("/api/v1/telegram/node-policies/1", json=_policy_payload())

    assert response.status_code == 200
    assert response.json() == {
        "policy": {
            "node_id": 1,
            "provisioning_enabled": True,
            "total_bytes": 0,
            "validity_days": 0,
            "client_enabled": True,
            "policy_version": 1,
            "updated_by": "admin",
        },
        "fixed_contract": {"inbound_id": 1, "flow": "xtls-rprx-vision"},
    }
    listed = client.get("/api/v1/telegram/node-policies")
    assert listed.status_code == 200
    assert listed.json()["items"][0]["provisioning_enabled"] is True


def test_policy_route_rejects_inbound_other_than_exact_bot_contract(tmp_path):
    client = _build_client(
        tmp_path,
        options=[{"node_id": 1, "id": 2, "enable": True, "protocol": "vless", "tlsFlowCapable": True}],
    )

    response = client.put("/api/v1/telegram/node-policies/1", json=_policy_payload())

    assert response.status_code == 409
    assert "eligible" in response.json()["detail"]


def test_policy_validate_route_is_read_only_and_uses_exact_inbound_contract(tmp_path):
    client = _build_client(
        tmp_path,
        options=[{"node_id": 1, "id": 1, "enable": True, "protocol": "vless", "tlsFlowCapable": True}],
    )

    response = client.post("/api/v1/telegram/node-policies/1/validate")

    assert response.status_code == 200
    assert response.json() == {
        "eligible": True,
        "reason": None,
        "fixed_contract": {"inbound_id": 1, "flow": "xtls-rprx-vision"},
    }
    with connect(str(tmp_path / "admin.db")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM telegram_node_policies").fetchone()[0] == 0


def test_capability_matrix_keeps_bulk_delete_owner_only(tmp_path):
    body = {"operation_type": "delete", "target_snapshot_digest": "not-used", "items": [], "idempotency_key": "bulk-delete"}

    admin = _build_client(tmp_path, is_owner=False)
    assert admin.post("/api/v1/telegram/bulk-lifecycle", json=body).status_code == 403

    owner = _build_client(tmp_path, is_owner=True)
    # Validation now reaches the domain layer; it may reject the empty
    # selection, but the server-side capability check no longer does.
    assert owner.post("/api/v1/telegram/bulk-lifecycle", json=body).status_code != 403


def test_provisioning_history_is_paged_and_only_owner_can_clear_terminal_records(tmp_path):
    client = _build_client(tmp_path, is_owner=False)
    db_path = str(tmp_path / "admin.db")
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(
        email_display="history-user", origin="existing", email_source="existing", public_code="history-user"
    )
    with connect(db_path) as conn:
        for index, status in enumerate(("succeeded", "failed", "queued", "partial"), start=1):
            conn.execute(
                """
                INSERT INTO telegram_provisioning_jobs
                    (customer_id, trigger, idempotency_key, status, policy_snapshot_digest, created_by)
                VALUES (?, 'manual_sync', ?, ?, ?, 'test')
                """,
                (customer_id, f"history-job-{index}", status, f"snapshot-{index}"),
            )

    first_page = client.get("/api/v1/telegram/jobs", params={"limit": 2, "offset": 0})
    second_page = client.get("/api/v1/telegram/jobs", params={"limit": 2, "offset": 2})
    assert first_page.status_code == 200
    assert first_page.json()["total"] == 4
    assert len(first_page.json()["items"]) == 2
    assert {item["job_id"] for item in first_page.json()["items"]}.isdisjoint(
        {item["job_id"] for item in second_page.json()["items"]}
    )
    assert first_page.json()["can_clear_history"] is False
    assert client.post("/api/v1/telegram/jobs/history/clear", json={"idempotency_key": "clear-history"}).status_code == 403

    owner = _build_client(tmp_path, is_owner=True)
    owner_page = owner.get("/api/v1/telegram/jobs", params={"limit": 15, "offset": 0})
    assert owner_page.json()["can_clear_history"] is True
    cleared = owner.post("/api/v1/telegram/jobs/history/clear", json={"idempotency_key": "clear-history"})
    replay = owner.post("/api/v1/telegram/jobs/history/clear", json={"idempotency_key": "clear-history"})
    assert cleared.status_code == 200
    assert cleared.json()["deleted_count"] == 2
    assert replay.json()["deleted_count"] == 2
    with connect(db_path) as conn:
        assert {
            row[0] for row in conn.execute("SELECT status FROM telegram_provisioning_jobs").fetchall()
        } == {"queued", "partial"}
        assert conn.execute(
            "SELECT COUNT(*) FROM telegram_audit_log WHERE event_type = 'provisioning_history_cleared'"
        ).fetchone()[0] == 1


def test_request_queue_is_admin_only_and_approval_queues_local_work_without_remote_io(tmp_path):
    client = _build_client(tmp_path)
    db_path = str(tmp_path / "admin.db")
    registry = TelegramRegistry(db_path)
    registry.get_or_create_identity(
        telegram_user_id=42, chat_id=42, username="Ivan_Petrov", first_name=None, last_name=None
    )
    pending = registry.create_pending_application(42)
    with connect(db_path) as conn:
        conn.execute("INSERT INTO telegram_node_policies (node_id, provisioning_enabled) VALUES (1, 1)")

    queue = client.get("/api/v1/telegram/requests")
    assert queue.status_code == 200
    assert queue.json()["items"][0]["suggested_email"] == "ivan_petrov"
    response = client.post(
        "/api/v1/telegram/requests/42/approve-new",
        json={
            "expected_identity_version": pending.identity.row_version,
            "email_display": "",
            "idempotency_key": "http-approve-42",
        },
    )
    assert response.status_code == 200
    assert response.json()["remote_io"] == "not_started"
    assert response.json()["approval"]["target_node_ids"] == [1]
    with connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM telegram_provisioning_jobs").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM customer_node_bindings").fetchone()[0] == 0

    jobs = client.get("/api/v1/telegram/jobs")
    assert jobs.status_code == 200
    assert jobs.json()["items"][0]["status"] == "queued"
    assert jobs.json()["items"][0]["attempts"][0]["node_id"] == 1
    assert "desired_client_id" not in str(jobs.json())
    job_id = response.json()["approval"]["job_id"]
    assert client.get(f"/api/v1/telegram/jobs/{job_id}").status_code == 200

    viewer = _build_client(tmp_path, username="viewer", role="viewer")
    assert viewer.get("/api/v1/telegram/requests").status_code == 403
    assert viewer.post(
        "/api/v1/telegram/requests/42/approve-new",
        json={"expected_identity_version": 2, "idempotency_key": "viewer"},
    ).status_code == 403
    assert viewer.get("/api/v1/telegram/jobs").status_code == 403


def test_preapproval_and_unlink_routes_are_admin_only_and_never_start_remote_io(tmp_path):
    client = _build_client(tmp_path)
    db_path = str(tmp_path / "admin.db")
    registry = TelegramRegistry(db_path)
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

    created = client.post(
        "/api/v1/telegram/preapprovals",
        json={
            "telegram_user_id": 42,
            "customer_id": customer_id,
            "expected_preapproval_version": 0,
            "idempotency_key": "http-preapproval-42",
        },
    )

    assert created.status_code == 200
    assert created.json()["remote_io"] == "not_started"
    assert client.get("/api/v1/telegram/preapprovals/42").json()["item"]["customer_id"] == customer_id

    registry.get_or_create_identity(
        telegram_user_id=42, chat_id=42, username="preapproved", first_name="Preapproved", last_name=None
    )
    activated = registry.activate_preapproval(42)
    assert activated is not None
    unlink = client.post(
        "/api/v1/telegram/identities/42/unlink",
        json={
            "customer_id": customer_id,
            "expected_identity_version": activated.identity_row_version,
            "idempotency_key": "http-unlink-42",
        },
    )

    assert unlink.status_code == 200
    assert unlink.json()["remote_io"] == "not_started"
    viewer = _build_client(tmp_path, username="viewer", role="viewer")
    assert viewer.post("/api/v1/telegram/preapprovals", json={}).status_code == 403
    assert viewer.post("/api/v1/telegram/identities/42/unlink", json={}).status_code == 403


def test_new_preapproval_route_validates_profile_shape_and_snapshots_nodes(tmp_path):
    client = _build_client(tmp_path)
    db_path = str(tmp_path / "admin.db")
    registry = TelegramRegistry(db_path)
    registry.set_node_provisioning_policy(
        node_id=1,
        provisioning_enabled=True,
        total_bytes=0,
        validity_days=0,
        client_enabled=True,
        expected_policy_version=0,
        idempotency_key="new-preapproval-policy",
        updated_by="admin",
        node_is_compatible=True,
    )

    response = client.post(
        "/api/v1/telegram/preapprovals",
        json={
            "telegram_user_id": 43,
            "profile_kind": "new",
            "email_display": "planned-user",
            "expected_preapproval_version": 0,
            "idempotency_key": "http-new-preapproval-43",
        },
    )

    assert response.status_code == 200
    assert response.json()["remote_io"] == "not_started"
    assert response.json()["preapproval"] == {
        "telegram_user_id": 43,
        "profile_kind": "new",
        "customer_id": None,
        "customer_email": "planned-user",
        "email_source": "admin",
        "target_node_ids": [1],
        "target_snapshot_digest": response.json()["preapproval"]["target_snapshot_digest"],
        "row_version": 1,
        "created_by": "admin",
        "created_at": response.json()["preapproval"]["created_at"],
    }
    malformed = client.post(
        "/api/v1/telegram/preapprovals",
        json={
            "telegram_user_id": 44,
            "profile_kind": "new",
            "customer_id": 1,
            "expected_preapproval_version": 0,
            "idempotency_key": "bad-new-preapproval",
        },
    )
    assert malformed.status_code == 422
    invalid_version = client.post(
        "/api/v1/telegram/preapprovals",
        json={
            "telegram_user_id": 45,
            "profile_kind": "new",
            "email_display": "strict-user",
            "expected_preapproval_version": True,
            "idempotency_key": "bad-version-preapproval",
        },
    )
    assert invalid_version.status_code == 422


def test_high_risk_telegram_routes_publish_typed_openapi_contracts(tmp_path):
    client = _build_client(tmp_path)

    schema = client.app.openapi()
    preapproval = schema["paths"]["/api/v1/telegram/preapprovals"]["post"]
    node_policy = schema["paths"]["/api/v1/telegram/node-policies/{node_id}"]["put"]
    validation = schema["paths"]["/api/v1/telegram/node-policies/{node_id}/validate"]["post"]

    assert preapproval["requestBody"]["content"]["application/json"]["schema"]["$ref"].endswith("TelegramPreapprovalRequest")
    assert preapproval["responses"]["200"]["content"]["application/json"]["schema"]["$ref"].endswith("TelegramPreapprovalResponse")
    assert node_policy["requestBody"]["content"]["application/json"]["schema"]["$ref"].endswith("NodePolicyMutationRequest")
    assert node_policy["responses"]["200"]["content"]["application/json"]["schema"]["$ref"].endswith("NodePolicyMutationResponse")
    assert validation["responses"]["200"]["content"]["application/json"]["schema"]["$ref"].endswith("NodePolicyValidationResponse")


def test_existing_remote_customer_can_be_discovered_then_adopted_without_node_write(tmp_path):
    class ClientManager:
        @staticmethod
        def get_node_clients_strict(_node):
            return [{
                "id": "legacy-client", "subId": "legacy-sub", "email": "legacy-user",
                "enable": True, "inbound_id": 1, "inbound_ids": [1],
            }]

    client = _build_client(tmp_path, client_mgr=ClientManager())
    db_path = str(tmp_path / "admin.db")
    registry = TelegramRegistry(db_path)
    registry.get_or_create_identity(
        telegram_user_id=45, chat_id=45, username="legacy-applicant", first_name=None, last_name=None
    )
    pending = registry.create_pending_application(45)
    discover = client.post(
        "/api/v1/telegram/requests/45/discover-existing",
        json={"expected_identity_version": pending.identity.row_version, "email_display": "legacy-user"},
    )
    assert discover.status_code == 200
    assert discover.json()["candidate"] == {
        "email_display": "legacy-user", "binding_count": 1, "node_names": ["edge-1"],
    }
    adopted = client.post(
        "/api/v1/telegram/requests/45/adopt-existing",
        json={
            "expected_identity_version": pending.identity.row_version,
            "email_display": "legacy-user",
            "idempotency_key": "adopt-legacy-45",
        },
    )
    assert adopted.status_code == 200
    assert adopted.json()["remote_io"] == "read_only"
    with connect(db_path) as conn:
        assert conn.execute("SELECT email_display, origin FROM customers").fetchone() == ("legacy-user", "existing")
        assert conn.execute("SELECT remote_client_id FROM customer_node_bindings").fetchone()[0] == "legacy-client"
        assert conn.execute("SELECT COUNT(*) FROM telegram_provisioning_jobs").fetchone()[0] == 0


def test_existing_customer_can_be_deferred_without_inline_remote_io(tmp_path):
    class UnavailableManager:
        @staticmethod
        def get_node_clients_strict(_node):
            raise RuntimeError("offline node")

    client = _build_client(tmp_path, client_mgr=UnavailableManager())
    db_path = str(tmp_path / "admin.db")
    registry = TelegramRegistry(db_path)
    with connect(db_path) as conn:
        conn.execute("INSERT INTO telegram_node_policies (node_id, provisioning_enabled) VALUES (1, 1)")
    registry.get_or_create_identity(
        telegram_user_id=46, chat_id=46, username="legacy-applicant", first_name=None, last_name=None
    )
    pending = registry.create_pending_application(46)
    queued = client.post(
        "/api/v1/telegram/requests/46/defer-existing",
        json={
            "expected_identity_version": pending.identity.row_version,
            "email_display": "legacy-user",
            "idempotency_key": "defer-legacy-46",
        },
    )
    assert queued.status_code == 200
    assert queued.json()["remote_io"] == "not_started"
    job_id = queued.json()["approval"]["discovery_job_id"]
    with connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM telegram_existing_discovery_jobs").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM telegram_existing_discovery_targets").fetchone()[0] == 1
        assert conn.execute("SELECT remote_snapshot_ready FROM telegram_identities WHERE telegram_user_id = 46").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM customer_node_bindings").fetchone()[0] == 0
    job = client.get(f"/api/v1/telegram/existing-discovery/jobs/{job_id}")
    assert job.status_code == 200
    assert job.json()["job"]["targets"][0]["status"] == "pending"


def test_job_reconcile_is_admin_only_and_queues_no_remote_work_inline(tmp_path):
    client = _build_client(tmp_path)
    db_path = str(tmp_path / "admin.db")
    registry = TelegramRegistry(db_path)
    registry.get_or_create_identity(
        telegram_user_id=44, chat_id=44, username="retry-user", first_name=None, last_name=None
    )
    pending = registry.create_pending_application(44)
    with connect(db_path) as conn:
        conn.execute("INSERT INTO telegram_node_policies (node_id, provisioning_enabled) VALUES (1, 1)")
    approval = registry.approve_new_application(
        telegram_user_id=44,
        expected_identity_version=pending.identity.row_version,
        email_display=None,
        idempotency_key="queue-retry-job",
        approved_by="admin",
    )
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_provisioning_attempts SET status = 'failed', error_code = 'test' WHERE job_id = ?",
            (approval.job_id,),
        )
        conn.execute("UPDATE telegram_provisioning_jobs SET status = 'failed' WHERE id = ?", (approval.job_id,))
    job = registry.get_provisioning_job(approval.job_id)

    response = client.post(
        f"/api/v1/telegram/jobs/{approval.job_id}/reconcile",
        json={"expected_job_version": job.row_version, "idempotency_key": "http-reconcile"},
    )
    assert response.status_code == 200
    assert response.json()["remote_io"] == "not_started"
    assert response.json()["job"]["status"] == "queued"

    viewer = _build_client(tmp_path, username="viewer", role="viewer")
    assert viewer.post(
        f"/api/v1/telegram/jobs/{approval.job_id}/reconcile",
        json={"expected_job_version": 1, "idempotency_key": "viewer-reconcile"},
    ).status_code == 403


def test_customer_read_endpoints_are_admin_only_and_hide_unrelated_nodes(tmp_path):
    client = _build_client(tmp_path)
    db_path = str(tmp_path / "admin.db")
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(
        email_display="customer-api", origin="manual", email_source="admin", public_code="customer-api"
    )
    with connect(db_path) as conn:
        conn.execute("INSERT INTO telegram_node_policies (node_id, provisioning_enabled) VALUES (1, 1)")

    listing = client.get("/api/v1/telegram/customers", params={"query": "customer-api"})
    assert listing.status_code == 200
    assert listing.json()["total"] == 1
    assert listing.json()["items"][0]["customer_id"] == customer_id
    assert client.get(f"/api/v1/telegram/customers/{customer_id}").status_code == 200
    nodes = client.get(f"/api/v1/telegram/customers/{customer_id}/nodes")
    assert nodes.status_code == 200
    assert nodes.json()["items"] == [{
        "node_id": 1,
        "node_name": "edge-1",
        "state": "available_to_add",
        "binding_id": None,
        "desired_enabled": None,
        "management_state": None,
        "add_blocked_reason": None,
    }]

    with connect(db_path) as conn:
        conn.execute("INSERT INTO telegram_identities (telegram_user_id, chat_id) VALUES (777, 777)")
        job = conn.execute("INSERT INTO telegram_existing_discovery_jobs (customer_id, telegram_user_id, application_attempt, idempotency_key, target_snapshot_digest, created_by) VALUES (?, 777, 1, 'matrix-job', 'digest', 'admin')", (customer_id,))
        conn.execute("INSERT INTO telegram_existing_discovery_targets (job_id, node_id, status, error_code) VALUES (?, 1, 'blocked_after_retry_limit', 'node_unavailable')", (job.lastrowid,))
    assert client.get(f"/api/v1/telegram/customers/{customer_id}/nodes").json()["items"][0]["add_blocked_reason"] == "node_unavailable"

    viewer = _build_client(tmp_path, username="viewer", role="viewer")
    assert viewer.get("/api/v1/telegram/customers").status_code == 403


def test_customer_lifecycle_preview_and_queue_are_admin_only_and_do_not_run_remote_io(tmp_path):
    client = _build_client(tmp_path)
    db_path = str(tmp_path / "admin.db")
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(
        email_display="lifecycle-api", origin="manual", email_source="admin", public_code="lifecycle-api"
    )

    preview = client.post(
        f"/api/v1/telegram/customers/{customer_id}/lifecycle/preview",
        json={"operation_type": "suspend"},
    )
    assert preview.status_code == 200
    preview_payload = preview.json()["preview"]
    assert preview.json()["remote_io"] == "not_started"
    queued = client.post(
        f"/api/v1/telegram/customers/{customer_id}/lifecycle",
        json={
            "operation_type": "suspend",
            "expected_customer_version": preview_payload["expected_customer_version"],
            "target_snapshot_digest": preview_payload["target_snapshot_digest"],
            "idempotency_key": "lifecycle-api-suspend",
        },
    )
    assert queued.status_code == 200
    assert queued.json()["operation"]["status"] == "succeeded"
    assert queued.json()["remote_io"] == "not_started"
    assert client.get(f"/api/v1/telegram/customers/{customer_id}/operations").status_code == 200

    viewer = _build_client(tmp_path, username="viewer", role="viewer")
    assert viewer.post(
        f"/api/v1/telegram/customers/{customer_id}/lifecycle/preview",
        json={"operation_type": "suspend"},
    ).status_code == 403


def test_support_routes_are_admin_only_and_resolution_remains_local(tmp_path):
    client = _build_client(tmp_path)
    db_path = str(tmp_path / "admin.db")
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(
        email_display="support-api", origin="telegram", email_source="telegram_username", public_code="support-api"
    )
    registry.get_or_create_identity(
        telegram_user_id=42, chat_id=42, username="support_api", first_name="Support", last_name=None
    )
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = 42",
            (customer_id,),
        )
    registry.begin_support_request(telegram_user_id=42, category="link")
    request = registry.submit_pending_support_request(telegram_user_id=42, body="Ссылка не открывается.")
    assert request is not None

    listed = client.get("/api/v1/telegram/support")
    assert listed.status_code == 200
    assert listed.json()["items"] == [{
        "support_request_id": request.support_request_id,
        "telegram_user_id": 42,
        "customer_id": customer_id,
        "email_display": "support-api",
        "category": "link",
        "body": "Ссылка не открывается.",
        "status": "open",
        "row_version": 1,
        "created_at": listed.json()["items"][0]["created_at"],
        "updated_at": listed.json()["items"][0]["updated_at"],
        "admin_response": None,
    }]
    resolved = client.post(
        f"/api/v1/telegram/support/{request.support_request_id}/resolve",
        json={
            "expected_row_version": request.row_version,
            "response": "Проверьте, что ссылка скопирована целиком.",
            "idempotency_key": "resolve-support-api",
        },
    )
    assert resolved.status_code == 200
    assert resolved.json()["remote_io"] == "not_started"
    assert resolved.json()["support_request"]["status"] == "resolved"

    direct_message = client.post(
        f"/api/v1/telegram/customers/{customer_id}/message",
        json={"body": "Проверьте Telegram.", "idempotency_key": "direct-message-api"},
    )
    assert direct_message.status_code == 200
    assert direct_message.json()["remote_io"] == "not_started"
    with connect(db_path) as conn:
        event_type, entity_id, payload_json = conn.execute(
            "SELECT event_type, entity_id, payload_json FROM telegram_outbox WHERE id = ?",
            (direct_message.json()["outbox_id"],),
        ).fetchone()
        assert (event_type, entity_id) == ("admin_direct_message", "42")
        assert json.loads(payload_json) == {"body": "Проверьте Telegram."}

    viewer = _build_client(tmp_path, username="viewer", role="viewer")
    assert viewer.get("/api/v1/telegram/support").status_code == 403
    assert viewer.post(f"/api/v1/telegram/support/{request.support_request_id}/resolve", json={}).status_code == 403
    assert viewer.post(f"/api/v1/telegram/customers/{customer_id}/message", json={}).status_code == 403


def test_service_notice_routes_are_admin_only_and_do_not_start_remote_io(tmp_path):
    client = _build_client(tmp_path)

    initial = client.get("/api/v1/telegram/service-notice")
    assert initial.status_code == 200
    assert initial.json()["notice"]["is_active"] is False
    updated = client.put(
        "/api/v1/telegram/service-notice",
        json={
            "body": "Проводим краткие технические работы.",
            "expected_row_version": initial.json()["notice"]["row_version"],
            "idempotency_key": "notice-api-update",
        },
    )
    assert updated.status_code == 200
    assert updated.json()["remote_io"] == "not_started"
    assert updated.json()["notice"]["is_active"] is True

    viewer = _build_client(tmp_path, username="viewer", role="viewer")
    assert viewer.get("/api/v1/telegram/service-notice").status_code == 403
    assert viewer.put("/api/v1/telegram/service-notice", json={}).status_code == 403


def test_customer_repair_route_requires_manage_permission(tmp_path):
    client = _build_client(tmp_path)
    registry = TelegramRegistry(str(tmp_path / "admin.db"))
    customer_id = registry.create_customer(email_display="api-user", origin="manual", email_source="admin", public_code="api-user")
    response = client.post(f"/api/v1/telegram/customers/{customer_id}/repair")
    assert response.status_code == 200
    assert response.json()["fixed"] == []
    assert {"code": "identity_not_approved"} in response.json()["problems"]
    viewer = _build_client(tmp_path, username="viewer", role="viewer")
    assert viewer.post(f"/api/v1/telegram/customers/{customer_id}/repair").status_code == 403


def test_telegram_workers_route_structure(tmp_path):
    from core import worker_health

    worker_health.register("test.admin.worker", 60)
    worker_health.set_operator_note("metrics_db_created_empty", "History is empty")
    response = _build_client(tmp_path).get("/api/v1/telegram/workers")
    assert response.status_code == 200
    assert any(note["name"] == "metrics_db_created_empty" for note in response.json()["operator_notes"])
    record = next(item for item in response.json()["workers"] if item["name"] == "test.admin.worker")
    assert set(record) == {"name", "interval_sec", "last_start_at", "last_success_at",
                           "last_error_code", "consecutive_failures", "healthy"}


def test_telegram_workers_route_requires_capability(tmp_path):
    assert _build_client(tmp_path, role="viewer").get("/api/v1/telegram/workers").status_code == 403


def test_add_customer_node_notify_validation_and_persistence(tmp_path):
    client = _build_client(tmp_path)
    db_path = str(tmp_path / "admin.db")
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(email_display="notify-user", origin="manual", email_source="admin", public_code="notify-user")
    with connect(db_path) as conn:
        conn.execute("INSERT INTO telegram_node_policies (node_id, provisioning_enabled) VALUES (1, 1)")
    url = f"/api/v1/telegram/customers/{customer_id}/nodes/1/add"
    payload = {"expected_customer_version": 1, "idempotency_key": "notify-web"}
    for invalid in (0, 1, "false", None):
        assert client.post(url, json={**payload, "notify": invalid}).status_code == 422
    assert client.post(url, json={**payload, "notify": False}).status_code == 200
    with connect(db_path) as conn:
        assert conn.execute("SELECT notify_user FROM telegram_provisioning_jobs").fetchone()[0] == 0
