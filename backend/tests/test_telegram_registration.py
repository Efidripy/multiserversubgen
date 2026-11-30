from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from routers.telegram_webhook import build_telegram_webhook_router
from services.db_bootstrap import connect, init_db
from services.telegram_access import TelegramSubscriptionAccessGate
from services.telegram_delivery import TelegramMessageEditUnavailableError
from services.subscription_tokens import resolve_token
from services.telegram_registration import (
    TelegramOutboundMessage,
    TelegramRegistrationService,
    TelegramSubscriptionDelivery,
)
from services.telegram_registry import LifecycleUnavailableError, TelegramRegistry
from services.telegram_provisioning import ExistingRemoteBinding, ProvisioningRemoteError
from services.telegram_qr import TelegramQrError


@pytest.mark.parametrize("callback", [
    "admin:issue-action:retry:1:1", "admin:notice:disable:1", "admin:broadcast-confirm",
    "admin:support-reply-confirm", "admin:message-confirm", "admin:customer-repair:1:0",
    "admin:node-toggle:1:0", "admin:node-bulk-confirm:add_all:1:0", "admin:new-confirm:1:1:0",
    "admin:existing-confirm:1:1:1:0", "admin:existing-discovered-confirm:1:1:0",
    "admin:existing-deferred-confirm:1:1:0", "admin:reject:1:1:0", "admin:block:1:1:0",
    "admin:unblock:1:1:0", "admin:customer-delete-confirm:1:1:0",
    "admin:customer-op-confirm:1:1:suspend:0", "admin:cn:1:1:add:0",
    "admin:cn-confirm:1:1:suspend:0", "admin:broadcast:new", "admin:support-reply:1:1:1:0",
    "admin:customer-note:1:0", "admin:node-bulk:add_all:1:0", "admin:new:1:1:0",
    "admin:new-use:1:1:0", "admin:new-input:1:1:0", "admin:existing:1:1:0",
    "admin:customer-delete:1:1:0", "admin:notice:edit:1", "admin:message:1:0",
])
def test_admin_mutating_callbacks_reject_non_admin_before_registry_access(callback):
    service = TelegramRegistrationService(object(), introduction_max_chars=700, primary_admin_id=1)
    assert service._handle_admin(user_id=2, chat_id=2, update_id=1, text=None, callback_data=callback) is None


def _message(update_id: int, text: str) -> dict:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "chat": {"id": 42, "type": "private"},
            "from": {"id": 42, "username": "new_user", "first_name": "New"},
            "text": text,
        },
    }


def _callback(update_id: int, data: str) -> dict:
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"callback-{update_id}",
            "from": {"id": 42, "username": "new_user", "first_name": "New"},
            "message": {"chat": {"id": 42, "type": "private"}},
            "data": data,
        },
    }


def _admin_message(update_id: int, text: str) -> dict:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "chat": {"id": 100000001, "type": "private"},
            "from": {"id": 100000001, "username": "test_owner", "first_name": "Owner"},
            "text": text,
        },
    }


def _admin_callback(update_id: int, data: str) -> dict:
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"admin-{update_id}",
            "from": {"id": 100000001, "username": "test_owner", "first_name": "Owner"},
            "message": {"chat": {"id": 100000001, "type": "private"}},
            "data": data,
        },
    }


def _callback_with_message_id(update_id: int, data: str, message_id: int, *, text: str | None = None) -> dict:
    update = _callback(update_id, data)
    update["callback_query"]["message"]["message_id"] = message_id
    if text is not None:
        update["callback_query"]["message"]["text"] = text
    return update


def _approved_telegram_customer(registry: TelegramRegistry, db_path: str, *, username: str = "setup_user") -> int:
    identity = registry.get_or_create_identity(
        telegram_user_id=42, chat_id=42, username=username, first_name="Setup", last_name=None
    )
    customer_id = registry.create_customer(
        email_display=username, origin="telegram", email_source="telegram_username", public_code=username
    )
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = ?",
            (customer_id, identity.telegram_user_id),
        )
    return customer_id


def test_first_start_requires_an_introduction_before_creating_a_pending_request(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    service = TelegramRegistrationService(TelegramRegistry(db_path), introduction_max_chars=700)

    first = service.handle_update(_message(1, "/start"))
    duplicate = service.handle_update(_message(1, "/start"))
    repeated_start = service.handle_update(_message(2, "/start"))

    assert len(first) == 2
    assert first[1].delete_message_id == 1
    assert first[0].reply_markup is None
    assert "Чтобы получить доступ" in first[0].text
    assert "ответ придёт сюда" in first[0].text
    lowered = first[0].text.lower()
    assert not any(term in lowered for term in ("vpn", "proxy", "подписк", "сервер", "инбаунд"))
    assert duplicate == []
    assert len(repeated_start) == 2
    assert repeated_start[1].best_effort
    with connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM telegram_outbox").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM telegram_applications").fetchone()[0] == 0
        assert conn.execute(
            "SELECT access_status, application_attempt, introduction_requested_at IS NOT NULL FROM telegram_identities"
        ).fetchone() == (
            "eligible",
            0,
            1,
        )


def test_prompted_user_must_submit_nonempty_introduction_before_the_request_is_created(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    service = TelegramRegistrationService(TelegramRegistry(db_path), introduction_max_chars=20)
    service.handle_update(_message(1, "/start"))
    blank = service.handle_update(_message(2, "   "))
    accepted = service.handle_update(_message(3, "Привет"))
    repeated = service.handle_update(_message(4, "Ещё раз"))

    assert "кто вы и зачем вам доступ" in blank[0].text
    assert "не подошло" in blank[0].text.lower()
    assert "отправлена" in accepted[0].text.lower()
    assert "у администратора" in repeated[0].text.lower()
    with connect(db_path) as conn:
        assert conn.execute(
            "SELECT access_status, application_attempt FROM telegram_identities WHERE telegram_user_id = 42"
        ).fetchone() == ("pending", 1)
        assert conn.execute(
            "SELECT introduction_text FROM telegram_applications WHERE telegram_user_id = 42"
        ).fetchone() == ("Привет",)
        assert conn.execute(
            "SELECT event_type FROM telegram_outbox ORDER BY id"
        ).fetchall() == [
            ("admin_request_created",),
            ("admin_introduction_submitted",),
        ]


def test_first_start_activates_existing_customer_preapproval_without_creating_an_application(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    with connect(db_path) as conn:
        conn.execute("INSERT INTO nodes (id, name, enabled, read_only) VALUES (1, 'edge-a', 1, 0)")
    customer_id = registry.create_customer(
        email_display="invited-user", origin="existing", email_source="existing", public_code="invited-user"
    )
    with connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO customer_node_bindings
                (customer_id, node_id, inbound_id, remote_client_id, remote_sub_id, remote_email,
                 source, management_state, desired_enabled, last_enabled)
            VALUES (?, 1, 1, 'invite-client', 'invite-sub', 'invited-user',
                    'existing_bound', 'confirmed', 1, 1)
            """,
            (customer_id,),
        )
    registry.create_existing_customer_preapproval(
        telegram_user_id=42,
        customer_id=customer_id,
        expected_preapproval_version=0,
        idempotency_key="invite-42",
        created_by="admin",
    )
    service = TelegramRegistrationService(registry, introduction_max_chars=700)

    activated = service.handle_update(_message(10, "/start"))

    assert "Доступ работает" in activated[0].text
    with connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM telegram_applications").fetchone()[0] == 0
        assert conn.execute("SELECT customer_id, access_status FROM telegram_identities WHERE telegram_user_id = 42").fetchone() == (
            customer_id,
            "approved",
        )
        assert conn.execute("SELECT COUNT(*) FROM telegram_preapprovals").fetchone()[0] == 0


def test_first_start_activates_new_customer_preapproval_into_a_queued_snapshot_job(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    with connect(db_path) as conn:
        conn.execute("INSERT INTO nodes (id, name, enabled, read_only) VALUES (1, 'edge-a', 1, 0)")
    registry.set_node_provisioning_policy(
        node_id=1,
        provisioning_enabled=True,
        total_bytes=0,
        validity_days=0,
        client_enabled=True,
        expected_policy_version=0,
        idempotency_key="preapproved-new-policy",
        updated_by="admin",
        node_is_compatible=True,
    )
    registry.create_new_customer_preapproval(
        telegram_user_id=42,
        email_display="invited-new-user",
        expected_preapproval_version=0,
        idempotency_key="preapproved-new-user",
        created_by="admin",
    )
    service = TelegramRegistrationService(registry, introduction_max_chars=700)

    activated = service.handle_update(_message(10, "/start"))

    assert activated
    with connect(db_path) as conn:
        identity = conn.execute(
            "SELECT customer_id, access_status FROM telegram_identities WHERE telegram_user_id = 42"
        ).fetchone()
        assert identity is not None
        assert identity[1] == "approved"
        assert conn.execute("SELECT COUNT(*) FROM telegram_applications").fetchone()[0] == 0
        assert conn.execute("SELECT status FROM telegram_provisioning_jobs WHERE customer_id = ?", (identity[0],)).fetchone() == (
            "queued",
        )
        assert conn.execute("SELECT COUNT(*) FROM telegram_preapprovals").fetchone()[0] == 0


def test_bot_persists_only_a_contact_voluntarily_shared_by_the_sender(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    service = TelegramRegistrationService(TelegramRegistry(db_path), introduction_max_chars=700)

    service.handle_update({
        "update_id": 9,
        "message": {
            "message_id": 9,
            "chat": {"id": 42, "type": "private"},
            "from": {"id": 42, "username": "new_user", "first_name": "New"},
            "contact": {"user_id": 42, "phone_number": "+7 999 000-11-22"},
        },
    })

    with connect(db_path) as conn:
        assert conn.execute(
            "SELECT phone_number FROM telegram_identities WHERE telegram_user_id = 42"
        ).fetchone() == ("+79990001122",)


def test_approved_user_gets_opaque_subscription_link_and_rotation_invalidates_previous_token(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    identity = registry.get_or_create_identity(
        telegram_user_id=42, chat_id=42, username="new_user", first_name="New", last_name=None
    )
    customer_id = registry.create_customer(
        email_display="new_user", origin="telegram", email_source="telegram_username", public_code="new-user"
    )
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = ?",
            (customer_id, identity.telegram_user_id),
        )
    service = TelegramRegistrationService(
        registry,
        introduction_max_chars=700,
        public_base_url="https://bot.example.test",
        list_nodes=lambda: [{"id": 1, "name": "edge-a"}],
        get_links_filtered=lambda nodes, email, protocol: ["vless://opaque-link"],
    )

    status = service.handle_update(_message(10, "/start"))
    link = service.handle_update(_message(11, "/subscription"))
    old_token = link[0].text.rsplit("/", 1)[-1]
    rotate_choice = service.handle_update(
        {
            "update_id": 12,
            "callback_query": {
                "id": "rotate-1",
                "from": {"id": 42, "first_name": "New"},
                "message": {"chat": {"id": 42, "type": "private"}},
                "data": "subscription:rotate",
            },
        }
    )
    confirm_prompt = service.handle_update(_callback(13, "subscription:rotate:primary"))
    rotated = service.handle_update(
        {
                "update_id": 14,
            "callback_query": {
                "id": "rotate-3",
                "from": {"id": 42, "first_name": "New"},
                "message": {"chat": {"id": 42, "type": "private"}},
                "data": "subscription:rotate:primary:confirm",
            },
        }
    )
    new_token = rotated[0].text.rsplit("/", 1)[-1]

    assert "Доступ работает" in status[0].text
    assert "🔑 Ваша личная ссылка" in link[0].text
    assert "https://bot.example.test/api/v1/sub/" in link[0].text
    assert old_token != new_token
    assert resolve_token(db_path, "email", old_token) is None
    assert resolve_token(db_path, "email", new_token) == "new_user"
    assert "Какую ссылку заменить?" in rotate_choice[0].text
    assert "🔄 Заменить ссылку?" in confirm_prompt[0].text
    assert "старая ссылка" in confirm_prompt[0].text.lower()


def test_subscription_link_edits_its_own_callback_message_and_never_stores_raw_token(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    identity = registry.get_or_create_identity(
        telegram_user_id=42, chat_id=42, username="repeat_user", first_name="Repeat", last_name=None
    )
    customer_id = registry.create_customer(
        email_display="repeat_user", origin="telegram", email_source="telegram_username", public_code="repeat-user"
    )
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = ?",
            (customer_id, identity.telegram_user_id),
        )
    service = TelegramRegistrationService(
        registry,
        introduction_max_chars=700,
        public_base_url="https://bot.example.test",
        list_nodes=lambda: [{"id": 1, "name": "edge-a"}],
        get_links_filtered=lambda _nodes, _email, _protocol: ["vless://opaque-link"],
    )

    choice = service.handle_update(_callback_with_message_id(11, "subscription:link", 101, text="Меню"))[0]
    assert "Для какого устройства нужна ссылка?" in choice.text
    first = service.handle_update(_callback_with_message_id(12, "subscription:link:primary", 101, text="Меню"))[0]
    service.record_outbound_delivery(first, 101)
    repeated = service.handle_update(_callback_with_message_id(13, "subscription:link:primary", 202, text="Меню"))[0]
    service.record_outbound_delivery(repeated, 202)

    assert first.edit_message_id == 101
    assert repeated.edit_message_id == 202
    assert repeated.subscription_delivery is not None
    assert "🔑 Ваша личная ссылка" in repeated.text
    assert "Скопировать ссылку" in repeated.text
    assert repeated.text.rsplit("/", 1)[-1] == first.text.rsplit("/", 1)[-1]
    with connect(db_path) as conn:
        stored_digest = conn.execute(
            "SELECT token_digest FROM telegram_subscription_message_receipts WHERE telegram_user_id = 42"
        ).fetchone()[0]
        assert stored_digest == repeated.subscription_delivery.token_digest
        assert first.text.rsplit("/", 1)[-1] not in stored_digest


def test_subscription_command_sends_a_new_visible_message_instead_of_editing_a_historical_receipt(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    identity = registry.get_or_create_identity(
        telegram_user_id=42, chat_id=42, username="command_user", first_name="Command", last_name=None
    )
    customer_id = registry.create_customer(
        email_display="command_user", origin="telegram", email_source="telegram_username", public_code="command-user"
    )
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = ?",
            (customer_id, identity.telegram_user_id),
        )
    service = TelegramRegistrationService(
        registry,
        introduction_max_chars=700,
        public_base_url="https://bot.example.test",
        list_nodes=lambda: [{"id": 1, "name": "edge-a"}],
        get_links_filtered=lambda _nodes, _email, _protocol: ["vless://opaque-link"],
    )

    service.handle_update(_callback_with_message_id(11, "subscription:link", 101))
    previous = service.handle_update(_callback_with_message_id(12, "subscription:link:primary", 101))[0]
    service.record_outbound_delivery(previous, 101)
    command = service.handle_update(_message(13, "/subscription"))[0]

    assert command.edit_message_id is None
    assert command.subscription_delivery is not None
    assert command.subscription_delivery.token_digest == previous.subscription_delivery.token_digest


def test_rotated_subscription_edits_callback_message(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    identity = registry.get_or_create_identity(
        telegram_user_id=42, chat_id=42, username="rotate_user", first_name="Rotate", last_name=None
    )
    customer_id = registry.create_customer(
        email_display="rotate_user", origin="telegram", email_source="telegram_username", public_code="rotate-user"
    )
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = ?",
            (customer_id, identity.telegram_user_id),
        )
    service = TelegramRegistrationService(
        registry,
        introduction_max_chars=700,
        public_base_url="https://bot.example.test",
        list_nodes=lambda: [{"id": 1, "name": "edge-a"}],
        get_links_filtered=lambda _nodes, _email, _protocol: ["vless://opaque-link"],
    )

    first = service.handle_update(_message(11, "/subscription"))[0]
    service.record_outbound_delivery(first, 101)
    rotated = service.handle_update(_callback_with_message_id(12, "subscription:rotate:confirm", 101, text="Подтверждение"))[0]

    assert rotated.edit_message_id == 101
    assert rotated.subscription_delivery is not None
    assert rotated.subscription_delivery.token_digest != first.subscription_delivery.token_digest


def test_callback_with_source_text_edits_message_while_plain_text_and_command_do_not(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    identity = registry.get_or_create_identity(
        telegram_user_id=42, chat_id=42, username="card_user", first_name="Card", last_name=None
    )
    customer_id = registry.create_customer(
        email_display="card_user", origin="telegram", email_source="telegram_username", public_code="card-user"
    )
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = ?",
            (customer_id, identity.telegram_user_id),
        )
    service = TelegramRegistrationService(
        registry,
        introduction_max_chars=700,
        public_base_url="https://bot.example.test",
        list_nodes=lambda: [{"id": 1, "name": "edge-a"}],
        get_links_filtered=lambda _nodes, _email, _protocol: ["vless://opaque-link"],
    )

    help_resp = service.handle_update(_callback_with_message_id(1, "help", 101, text="Статус"))
    assert len(help_resp) == 1
    assert help_resp[0].edit_message_id == 101

    devices_resp = service.handle_update(_callback_with_message_id(2, "devices:menu", 102, text="Статус"))
    assert len(devices_resp) == 1
    assert devices_resp[0].edit_message_id == 102

    registry.get_or_create_identity(
        telegram_user_id=55, chat_id=55, username="intro_user", first_name="Intro", last_name=None
    )
    registry.request_required_introduction(55)
    intro_resp = service.handle_update({
        "update_id": 3,
        "message": {
            "message_id": 3,
            "chat": {"id": 55, "type": "private"},
            "from": {"id": 55, "username": "intro_user", "first_name": "Intro"},
            "text": "Заявка на доступ к сервису",
        },
    })
    assert len(intro_resp) == 2
    assert intro_resp[1].delete_message_id == 3
    assert intro_resp[0].edit_message_id is None

    cmd_resp = service.handle_update(_message(4, "/start"))
    assert len(cmd_resp) == 2
    assert cmd_resp[1].best_effort
    assert cmd_resp[0].edit_message_id is None


def test_callback_qr_from_text_message_sends_photo_then_deletes_source(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    identity = registry.get_or_create_identity(
        telegram_user_id=42, chat_id=42, username="qr_user", first_name="QR", last_name=None
    )
    customer_id = registry.create_customer(
        email_display="qr_user", origin="telegram", email_source="telegram_username", public_code="qr-user"
    )
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = ?",
            (customer_id, identity.telegram_user_id),
        )
    service = TelegramRegistrationService(
        registry,
        introduction_max_chars=700,
        public_base_url="https://bot.example.test",
        list_nodes=lambda: [{"id": 1, "name": "edge-a"}],
        get_links_filtered=lambda _nodes, _email, _protocol: ["vless://opaque-link"],
    )

    messages = service.handle_update(
        _callback_with_message_id(20, "subscription:qr:primary", 105, text="Меню доступа")
    )
    assert len(messages) == 2
    assert messages[0].photo_png is not None
    assert messages[0].photo_png.startswith(b"\x89PNG")
    assert messages[0].edit_message_id is None
    assert messages[1].delete_message_id == 105


def test_callback_from_qr_screen_without_text_sends_new_message_then_deletes_source(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    identity = registry.get_or_create_identity(
        telegram_user_id=42, chat_id=42, username="qr_user", first_name="QR", last_name=None
    )
    customer_id = registry.create_customer(
        email_display="qr_user", origin="telegram", email_source="telegram_username", public_code="qr-user"
    )
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = ?",
            (customer_id, identity.telegram_user_id),
        )
    service = TelegramRegistrationService(
        registry,
        introduction_max_chars=700,
        public_base_url="https://bot.example.test",
        list_nodes=lambda: [{"id": 1, "name": "edge-a"}],
        get_links_filtered=lambda _nodes, _email, _protocol: ["vless://opaque-link"],
    )

    messages = service.handle_update(
        _callback_with_message_id(21, "help", 106, text=None)
    )
    assert len(messages) == 2
    assert messages[0].text is not None and len(messages[0].text) > 0
    assert messages[0].edit_message_id is None
    assert messages[0].photo_png is None
    assert messages[1].delete_message_id == 106


def test_callback_qr_delete_deletes_source_first_then_sends_text_without_extra_delete(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    identity = registry.get_or_create_identity(
        telegram_user_id=42, chat_id=42, username="qr_user", first_name="QR", last_name=None
    )
    customer_id = registry.create_customer(
        email_display="qr_user", origin="telegram", email_source="telegram_username", public_code="qr-user"
    )
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = ?",
            (customer_id, identity.telegram_user_id),
        )
    service = TelegramRegistrationService(registry, introduction_max_chars=700)

    messages = service.handle_update(
        _callback_with_message_id(22, "qr:delete", 107)
    )
    assert len(messages) == 2
    assert messages[0].delete_message_id == 107
    assert messages[1].text is not None and len(messages[1].text) > 0
    assert messages[1].edit_message_id is None

    recent = _callback_with_message_id(23, "qr:delete", 108)
    recent["callback_query"]["message"]["date"] = int(datetime.now(timezone.utc).timestamp()) - 3600
    assert service.handle_update(recent)[0].delete_message_id == 108

    # Telegram refuses deletes after 48 hours, so the bot must not claim the QR is gone.
    old = _callback_with_message_id(24, "qr:delete", 109)
    old["callback_query"]["message"]["date"] = int(datetime.now(timezone.utc).timestamp()) - 49 * 3600
    answered = service.handle_update(old)
    assert "48" in answered[0].text
    assert 109 not in {message.delete_message_id for message in answered}


def test_screen_without_keyboard_adds_navigation_markup_according_to_role_and_prefix(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    identity_approved = registry.get_or_create_identity(
        telegram_user_id=42, chat_id=42, username="approved_user", first_name="Approved", last_name=None
    )
    customer_id = registry.create_customer(
        email_display="approved_user", origin="telegram", email_source="telegram_username", public_code="approved-user"
    )
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = ?",
            (customer_id, identity_approved.telegram_user_id),
        )
    registry.get_or_create_identity(
        telegram_user_id=43, chat_id=43, username="pending_user", first_name="Pending", last_name=None
    )
    admin_customer_id = registry.create_customer(
        email_display="admin_user", origin="telegram", email_source="telegram_username", public_code="admin-user"
    )
    admin_identity = registry.get_or_create_identity(
        telegram_user_id=1, chat_id=1, username="admin_user", first_name="Admin", last_name=None
    )
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = ?",
            (admin_customer_id, admin_identity.telegram_user_id),
        )

    service = TelegramRegistrationService(registry, introduction_max_chars=700, primary_admin_id=1)

    # 1. Approved user on client button -> gets menu:home
    actor_approved = (42, 42, {"id": 42}, None, "support:appeal", None, 201)
    update_approved = _callback_with_message_id(51, "support:appeal", 201, text="Меню")
    out_approved = service._apply_window(
        [TelegramOutboundMessage(chat_id=42, text="Обращение", reply_markup=None)],
        update_approved,
        actor_approved,
        "ru",
    )
    assert out_approved[0].reply_markup is not None
    assert out_approved[0].reply_markup["inline_keyboard"][0][0]["callback_data"] == "menu:home"

    # 2. Unapproved user on client button -> reply_markup remains None
    actor_unapproved = (43, 43, {"id": 43}, None, "registration:intro", None, 202)
    update_unapproved = _callback_with_message_id(52, "registration:intro", 202, text="Меню")
    update_unapproved["callback_query"]["from"]["id"] = 43
    update_unapproved["callback_query"]["message"]["chat"]["id"] = 43
    out_unapproved = service._apply_window(
        [TelegramOutboundMessage(chat_id=43, text="Вводный текст", reply_markup=None)],
        update_unapproved,
        actor_unapproved,
        "ru",
    )
    assert out_unapproved[0].reply_markup is None

    # 3. Primary admin with callback_data starting with admin: -> gets admin:home
    actor_admin = (1, 1, {"id": 1}, None, "admin:custom_action", None, 203)
    update_admin = _admin_callback(53, "admin:custom_action")
    update_admin["callback_query"]["message"]["message_id"] = 203
    update_admin["callback_query"]["message"]["text"] = "Панель"
    out_admin = service._apply_window(
        [TelegramOutboundMessage(chat_id=1, text="Инфо", reply_markup=None)],
        update_admin,
        actor_admin,
        "ru",
    )
    assert out_admin[0].reply_markup is not None
    assert out_admin[0].reply_markup["inline_keyboard"][0][0]["callback_data"] == "admin:home"

    # 4. Primary admin on client button -> does NOT get admin:home
    actor_admin_client = (1, 1, {"id": 1}, None, "help", None, 204)
    update_admin_client = _callback_with_message_id(54, "help", 204, text="Меню")
    update_admin_client["callback_query"]["from"]["id"] = 1
    update_admin_client["callback_query"]["message"]["chat"]["id"] = 1
    out_admin_client = service._apply_window(
        [TelegramOutboundMessage(chat_id=1, text="Помощь", reply_markup=None)],
        update_admin_client,
        actor_admin_client,
        "ru",
    )
    assert out_admin_client[0].reply_markup is not None
    callbacks = [btn["callback_data"] for row in out_admin_client[0].reply_markup["inline_keyboard"] for btn in row]
    assert "admin:home" not in callbacks
    assert "menu:home" in callbacks


def test_apply_callback_window_does_not_modify_messages_for_different_chat_id(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    service = TelegramRegistrationService(registry, introduction_max_chars=700)

    actor = (42, 42, {"id": 42}, None, "help", None, 101)
    update = _callback_with_message_id(61, "help", 101, text="Исходный текст")
    other_msg = TelegramOutboundMessage(chat_id=999, text="Уведомление для чата 999", reply_markup=None)
    actor_msg = TelegramOutboundMessage(chat_id=42, text="Ответ для чата 42", reply_markup=None)

    res_only_other = service._apply_window([other_msg], update, actor, "ru")
    assert res_only_other[0].chat_id == 999
    assert res_only_other[0].edit_message_id is None
    assert res_only_other[0].reply_markup is None

    res_mixed = service._apply_window([actor_msg, other_msg], update, actor, "ru")
    assert res_mixed[0].chat_id == 42
    assert res_mixed[0].edit_message_id == 101
    assert res_mixed[1].chat_id == 999
    assert res_mixed[1].edit_message_id is None
    assert res_mixed[1].reply_markup is None


def test_fallback_message_clears_edit_message_id_and_returns_none_when_no_edit_target(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    service = TelegramRegistrationService(registry, introduction_max_chars=700)

    card = TelegramOutboundMessage(
        chat_id=42,
        text="Содержимое карточки",
        reply_markup={"inline_keyboard": [[{"text": "Кнопка", "callback_data": "btn"}]]},
        edit_message_id=101,
    )
    fallback = service.fallback_message(card)
    assert fallback is not None
    assert fallback.chat_id == 42
    assert fallback.text == "Содержимое карточки"
    assert fallback.reply_markup == card.reply_markup
    assert fallback.edit_message_id is None

    no_edit = TelegramOutboundMessage(
        chat_id=42,
        text="Обычное сообщение",
        reply_markup=None,
        edit_message_id=None,
    )
    assert service.fallback_message(no_edit) is None


def test_retry_safe_message_preserves_plain_screen_and_sanitizes_subscription():
    plain = TelegramOutboundMessage(
        chat_id=42,
        text="Меню управления устройствами",
        reply_markup={"inline_keyboard": [[{"text": "Назад", "callback_data": "menu:home"}]]},
        edit_message_id=101,
    )
    safe_plain = TelegramRegistrationService._retry_safe_message(plain, "ru")
    assert safe_plain.text == plain.text
    assert safe_plain.reply_markup == plain.reply_markup
    assert safe_plain.edit_message_id is None

    sub_url = "https://bot.example.test/sub/secret_opaque_token_value"
    sub_msg = TelegramOutboundMessage(
        chat_id=42,
        text=f"Персональная ссылка доступа:\n{sub_url}",
        reply_markup={"inline_keyboard": [[{"text": "Обновить", "callback_data": "subscription:rotate"}]]},
        edit_message_id=101,
        subscription_delivery=TelegramSubscriptionDelivery(telegram_user_id=42, token_digest="sha256_digest"),
    )
    safe_sub = TelegramRegistrationService._retry_safe_message(sub_msg, "ru")
    assert safe_sub.edit_message_id is None
    assert safe_sub.subscription_delivery is None
    assert "https://" not in safe_sub.text
    assert "secret_opaque_token_value" not in safe_sub.text
    assert "Не удалось доставить ответ" in safe_sub.text
    assert safe_sub.text != sub_msg.text
    assert safe_sub.reply_markup is None


def test_menu_home_clears_support_draft_so_subsequent_text_does_not_create_ticket(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    identity = registry.get_or_create_identity(
        telegram_user_id=42, chat_id=42, username="support_user", first_name="Support", last_name=None
    )
    customer_id = registry.create_customer(
        email_display="support_user", origin="telegram", email_source="telegram_username", public_code="support-user"
    )
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = ?",
            (customer_id, identity.telegram_user_id),
        )
    service = TelegramRegistrationService(registry, introduction_max_chars=700)

    service.handle_update(_callback_with_message_id(91, "support:category:connection", 101, text="Поддержка"))
    with connect(db_path) as conn:
        draft = conn.execute(
            "SELECT category FROM telegram_user_drafts WHERE telegram_user_id = 42 AND action = 'support_request'"
        ).fetchone()
        assert draft is not None
        assert draft[0] == "connection"

    service.handle_update(_callback_with_message_id(92, "menu:home", 102, text="Главное меню"))
    with connect(db_path) as conn:
        draft_after = conn.execute(
            "SELECT 1 FROM telegram_user_drafts WHERE telegram_user_id = 42"
        ).fetchone()
        assert draft_after is None

    service.handle_update(_message(93, "У меня пропал интернет!"))
    assert len(registry.list_support_requests(status="all")) == 0


def test_approved_status_shows_customer_lifetime_traffic_independent_of_subscription_token(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    identity = registry.get_or_create_identity(
        telegram_user_id=42, chat_id=42, username="traffic_user", first_name="Traffic", last_name=None
    )
    customer_id = registry.create_customer(
        email_display="traffic_user", origin="telegram", email_source="telegram_username", public_code="traffic-user"
    )
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = ?",
            (customer_id, identity.telegram_user_id),
        )
    projection_calls = 0

    def projection_loader():
        nonlocal projection_calls
        projection_calls += 1
        return {"stats": {"traffic_user": {"total": 4096}}}

    registry.observe_customer_traffic_bindings({customer_id: {(1, 1): 4096}})
    service = TelegramRegistrationService(
        registry,
        introduction_max_chars=700,
        traffic_projection_loader=projection_loader,
    )

    status = service.handle_update(_message(15, "/status"))

    assert "4.0 КБ" in status[0].text
    assert "✅ <b>Доступ работает</b>" in status[0].text
    assert "📊 Использовано за всё время" in status[0].text
    assert "обновлено" in status[0].text
    assert status[0].parse_mode == "HTML"
    assert registry.get_customer_traffic(customer_id).lifetime_bytes == 4096
    assert projection_calls == 0


def test_approved_status_is_honest_when_no_traffic_projection_has_been_observed(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    _approved_telegram_customer(registry, db_path, username="freshness_user")
    service = TelegramRegistrationService(registry, introduction_max_chars=700)

    status = service.handle_update(_message(16, "/status"))

    assert "Данных о трафике пока нет" in status[0].text


def test_approved_user_can_open_connection_assistant_and_receive_local_qr(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    identity = registry.get_or_create_identity(
        telegram_user_id=42, chat_id=42, username="qr_user", first_name="QR", last_name=None
    )
    customer_id = registry.create_customer(
        email_display="qr_user", origin="telegram", email_source="telegram_username", public_code="qr-user"
    )
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = ?",
            (customer_id, identity.telegram_user_id),
        )
    service = TelegramRegistrationService(
        registry,
        introduction_max_chars=700,
        public_base_url="https://bot.example.test",
        list_nodes=lambda: [{"id": 1, "name": "edge-a"}],
        get_links_filtered=lambda _nodes, _email, _protocol: ["vless://opaque-link"],
    )

    home = service.handle_update(_message(20, "/start"))
    assistant = service.handle_update(
        {
            "update_id": 21,
            "callback_query": {
                "id": "setup-menu",
                "from": {"id": 42, "first_name": "QR"},
                "message": {"chat": {"id": 42, "type": "private"}},
                "data": "setup:menu",
            },
        }
    )
    access_choice = service.handle_update(_callback(22, "subscription:get"))
    qr = service.handle_update(_callback(23, "subscription:qr"))

    assert any(button[0]["text"] == "📱 Мои устройства" for button in home[0].reply_markup["inline_keyboard"])
    assert assistant[0].text.startswith("📖 Как подключить")
    assert not assistant[0].text.startswith("Подключение")
    assert access_choice[0].text.startswith("🔑 Мой доступ")
    assert not access_choice[0].text.startswith("Получить доступ")
    assert "каком устройстве" in assistant[0].text.lower()
    assert "здесь ваша ссылка" in access_choice[0].text.lower()
    diagnostics = service.handle_update(_callback(24, "setup:diagnostics"))[0]
    assert diagnostics.text.startswith("✅ Доступ готов")
    assert not diagnostics.text.startswith("Проверка готовности")
    for offset, platform in enumerate(("android", "ios", "desktop"), start=25):
        guide = service.handle_update(_callback(offset, f"setup:{platform}"))[0]
        assert guide.text.startswith("📖 Инструкция")
        assert not guide.text.startswith("Подключение")

    home_actions = {
        button["callback_data"]
        for row in home[0].reply_markup["inline_keyboard"]
        for button in row
    }
    home_action_order = [
        button["callback_data"]
        for row in home[0].reply_markup["inline_keyboard"]
        for button in row
    ]
    access_actions = {
        button["callback_data"]
        for row in access_choice[0].reply_markup["inline_keyboard"]
        for button in row
    }
    guide_actions = {
        button["callback_data"]
        for row in service.handle_update(_callback(28, "setup:android"))[0].reply_markup["inline_keyboard"]
        for button in row
        if "callback_data" in button
    }
    assert {"subscription:rotate", "setup:diagnostics"}.isdisjoint(home_actions)
    assert {"quality:menu", "service:status"}.isdisjoint(home_actions)
    assert home_action_order[:3] == ["subscription:get", "setup:menu", "devices:menu"]
    assert {"subscription:link", "subscription:qr", "subscription:guest", "devices:menu", "subscription:rotate"}.issubset(access_actions)
    assert {"setup:diagnostics", "diagnostics:menu"}.isdisjoint(access_actions)
    assert "setup:diagnostics" not in guide_actions
    assert all(
        button["callback_data"] != "setup:qr"
        for row in assistant[0].reply_markup["inline_keyboard"]
        for button in row
    )
    assert qr[0].photo_png is not None
    assert qr[0].photo_png.startswith(b"\x89PNG\r\n\x1a\n")
    assert "https://" not in qr[0].text
    assert "api/v1/sub" not in qr[0].text
    help_message = service.handle_update(_callback(29, "help"))[0]
    help_actions = {
        button["callback_data"]
        for row in help_message.reply_markup["inline_keyboard"]
        for button in row
    }
    assert {"setup:menu", "diagnostics:menu", "quality:menu", "service:status"}.issubset(help_actions)
    assert "subscription:get" not in help_actions
    access_button_texts = [
        button["text"]
        for row in access_choice[0].reply_markup["inline_keyboard"]
        for button in row
    ]
    assert access_button_texts[:5] == [
        "🔗 Получить ссылку", "🔳 Показать QR-код", "👋 Ссылка для гостя", "📱 Мои устройства", "🔄 Заменить ссылку",
    ]
    assert access_choice[0].reply_markup["inline_keyboard"][-1][0]["text"] == "⬅️ Назад"


def test_approved_menu_uses_my_links_in_english():
    rows = TelegramRegistrationService._approved_menu("en")["inline_keyboard"]

    assert any(row[0]["text"] == "📱 My devices" for row in rows)


def test_suspended_user_cannot_receive_qr(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    identity = registry.get_or_create_identity(
        telegram_user_id=42, chat_id=42, username="suspended_qr", first_name="QR", last_name=None
    )
    customer_id = registry.create_customer(
        email_display="suspended_qr", origin="telegram", email_source="telegram_username", public_code="suspended-qr"
    )
    with connect(db_path) as conn:
        conn.execute("UPDATE customers SET status = 'suspended' WHERE id = ?", (customer_id,))
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = ?",
            (customer_id, identity.telegram_user_id),
        )
    service = TelegramRegistrationService(
        registry,
        introduction_max_chars=700,
        public_base_url="https://bot.example.test",
        list_nodes=lambda: [{"id": 1, "name": "edge-a"}],
        get_links_filtered=lambda _nodes, _email, _protocol: ["vless://opaque-link"],
    )

    qr = service.handle_update(
        {
            "update_id": 23,
            "callback_query": {
                "id": "setup-qr-suspended",
                "from": {"id": 42, "first_name": "QR"},
                "message": {"chat": {"id": 42, "type": "private"}},
                "data": "subscription:qr",
            },
        }
    )

    assert qr[0].photo_png is None
    assert "приостановлен" in qr[0].text.lower()


def test_approved_user_can_toggle_only_background_notification_preference(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    identity = registry.get_or_create_identity(
        telegram_user_id=42, chat_id=42, username="prefs_user", first_name="Prefs", last_name=None
    )
    customer_id = registry.create_customer(
        email_display="prefs_user", origin="telegram", email_source="telegram_username", public_code="prefs-user"
    )
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = ?",
            (customer_id, identity.telegram_user_id),
        )
    service = TelegramRegistrationService(registry, introduction_max_chars=700)

    menu = service.handle_update({
        "update_id": 16,
        "callback_query": {
            "id": "prefs-menu", "from": {"id": 42, "first_name": "Prefs"},
            "message": {"chat": {"id": 42, "type": "private"}}, "data": "preferences:menu",
        },
    })
    toggled = service.handle_update({
        "update_id": 17,
        "callback_query": {
            "id": "prefs-toggle", "from": {"id": 42, "first_name": "Prefs"},
            "message": {"chat": {"id": 42, "type": "private"}}, "data": "preferences:toggle-background",
        },
    })
    expiry_toggled = service.handle_update({
        "update_id": 18,
        "callback_query": {
            "id": "prefs-expiry-toggle", "from": {"id": 42, "first_name": "Prefs"},
            "message": {"chat": {"id": 42, "type": "private"}}, "data": "preferences:toggle-expiry",
        },
    })
    traffic_toggled = service.handle_update({
        "update_id": 19,
        "callback_query": {
            "id": "prefs-traffic-toggle", "from": {"id": 42, "first_name": "Prefs"},
            "message": {"chat": {"id": 42, "type": "private"}}, "data": "preferences:toggle-traffic",
        },
    })

    assert "включены" in menu[0].text
    assert "выключены" in toggled[0].text
    assert "Скоро закончится срок: выключены" in expiry_toggled[0].text
    assert "Использовано много трафика: включены" in traffic_toggled[0].text
    assert registry.get_notification_preferences(42).background_notifications_enabled is False
    assert registry.get_notification_preferences(42).expiry_reminders_enabled is False
    assert registry.get_notification_preferences(42).traffic_reminders_enabled is True


def test_help_is_a_separate_screen_and_can_return_to_the_approved_menu(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    identity = registry.get_or_create_identity(
        telegram_user_id=42, chat_id=42, username="help_user", first_name="Help", last_name=None
    )
    customer_id = registry.create_customer(
        email_display="help_user", origin="telegram", email_source="telegram_username", public_code="help-user"
    )
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = ?",
            (customer_id, identity.telegram_user_id),
        )
    registry.set_service_notice(
        body="Проводим краткие технические работы.", expected_row_version=0,
        idempotency_key="help-notice", updated_by="admin"
    )
    service = TelegramRegistrationService(registry, introduction_max_chars=700)

    help_screen = service.handle_update({
        "update_id": 18,
        "callback_query": {
            "id": "help-screen", "from": {"id": 42, "first_name": "Help"},
            "message": {"chat": {"id": 42, "type": "private"}}, "data": "help",
        },
    })
    home = service.handle_update({
        "update_id": 19,
        "callback_query": {
            "id": "help-home", "from": {"id": 42, "first_name": "Help"},
            "message": {"chat": {"id": 42, "type": "private"}}, "data": "menu:home",
        },
    })

    assert help_screen[0].text.startswith("🆘 Помощь")
    assert not help_screen[0].text.startswith("Помощь")
    assert "Проводим краткие технические работы." in help_screen[0].text
    help_callbacks = {
        button["callback_data"]
        for row in help_screen[0].reply_markup["inline_keyboard"]
        for button in row
    }
    assert {"menu:home", "setup:menu", "diagnostics:menu", "quality:menu", "service:status"} <= help_callbacks
    assert "subscription:get" not in help_callbacks
    assert "Доступ работает" in home[0].text


def test_initial_provisioning_blocks_link_and_qr_until_the_entire_snapshot_succeeds(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    customer_id = _approved_telegram_customer(registry, db_path, username="waiting_user")
    with connect(db_path) as conn:
        job = conn.execute(
            """
            INSERT INTO telegram_provisioning_jobs
                (customer_id, trigger, idempotency_key, status, policy_snapshot_digest, created_by)
            VALUES (?, 'approve_new', 'test-waiting-job', 'partial', 'test-snapshot', 'test')
            """,
            (customer_id,),
        )
        job_id = int(job.lastrowid)
    service = TelegramRegistrationService(
        registry,
        introduction_max_chars=700,
        public_base_url="https://bot.example.test",
        list_nodes=lambda: [{"id": 1, "name": "edge-a"}],
        get_links_filtered=lambda _nodes, _email, _protocol: ["vless://opaque-link"],
    )

    home_while_partial = service.handle_update(_callback(29, "menu:home"))[0]

    link_while_partial = service.handle_update(_message(30, "/subscription"))
    qr_while_partial = service.handle_update(_callback(31, "subscription:qr"))

    assert "готовим ваш доступ" in link_while_partial[0].text.lower()
    assert "https://" not in link_while_partial[0].text
    assert qr_while_partial[0].photo_png is None
    assert "готовим ваш доступ" in qr_while_partial[0].text.lower()
    assert TelegramSubscriptionAccessGate(db_path).can_serve_email("waiting_user") is False
    assert any(
        button.get("callback_data") == "setup:diagnostics"
        for row in home_while_partial.reply_markup["inline_keyboard"]
        for button in row
    )

    with connect(db_path) as conn:
        conn.execute("UPDATE telegram_provisioning_jobs SET status = 'succeeded' WHERE id = ?", (job_id,))
    link_after_success = service.handle_update(_message(32, "/subscription"))
    home_after_success = service.handle_update(_callback(33, "menu:home"))[0]

    assert "https://bot.example.test/api/v1/sub/" in link_after_success[0].text
    assert TelegramSubscriptionAccessGate(db_path).can_serve_email("waiting_user") is True
    assert not any(
        button.get("callback_data") == "setup:diagnostics"
        for row in home_after_success.reply_markup["inline_keyboard"]
        for button in row
    )


def test_setup_application_buttons_use_official_urls_without_rendering_them_in_copy(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    _approved_telegram_customer(registry, db_path)
    service = TelegramRegistrationService(
        registry,
        introduction_max_chars=700,
        public_base_url="https://bot.example.test",
        list_nodes=lambda: [{"id": 1, "name": "edge-a"}],
        get_links_filtered=lambda _nodes, _email, _protocol: ["vless://opaque-link"],
    )
    expected = {
        "android": {"V2RayNG", "sing-box", "V2RayTun", "NPV Tunnel", "Happ", "Incy"},
        "ios": {"Shadowrocket", "V2Box", "Streisand", "V2RayTun", "NPV Tunnel", "Happ", "Incy"},
        "desktop": {"V2RayN", "Happ", "PrizrakBox", "Incy"},
    }

    for offset, (platform, expected_names) in enumerate(expected.items(), start=40):
        message = service.handle_update(_callback(offset, f"setup:{platform}"))[0]
        app_buttons = [
            button
            for row in message.reply_markup["inline_keyboard"]
            for button in row
            if "url" in button
        ]
        assert {button["text"] for button in app_buttons} == expected_names
        assert all(set(button) == {"text", "url"} and button["url"].startswith("https://") for button in app_buttons)
        assert all(button["url"] not in message.text for button in app_buttons)


def test_qr_can_be_explicitly_deleted_from_the_chat(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    _approved_telegram_customer(registry, db_path)
    service = TelegramRegistrationService(
        registry,
        introduction_max_chars=700,
        public_base_url="https://bot.example.test",
        list_nodes=lambda: [{"id": 1, "name": "edge-a"}],
        get_links_filtered=lambda _nodes, _email, _protocol: ["vless://opaque-link"],
    )

    qr = service.handle_update(_callback(50, "subscription:qr"))[0]
    delete_button = qr.reply_markup["inline_keyboard"][0][0]
    deleted = service.handle_update(_callback_with_message_id(51, delete_button["callback_data"], 777))

    assert delete_button["text"] == "🗑 Удалить QR-код"
    assert deleted[0].delete_message_id == 777
    assert deleted[1].delete_message_id is None
    assert deleted[1].text == "✅ QR-код удалён."


def test_readiness_diagnostics_hide_internal_provisioning_details(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    customer_id = _approved_telegram_customer(registry, db_path, username="diagnostics_user")
    with connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO telegram_provisioning_jobs
                (customer_id, trigger, idempotency_key, status, policy_snapshot_digest, created_by)
            VALUES (?, 'approve_new', 'test-diagnostics-job', 'partial', 'secret-snapshot', 'test')
            """,
            (customer_id,),
        )
    service = TelegramRegistrationService(registry, introduction_max_chars=700)

    diagnostics = service.handle_update(_callback(60, "setup:diagnostics"))[0]

    assert "доступ ещё готовится" in diagnostics.text.lower()
    assert not any(value in diagnostics.text for value in ("edge-a", "secret-snapshot", "vless://", "token"))


def test_primary_admin_has_broadcasts_and_customer_profile_details(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(
        email_display="admin-card-user", origin="telegram", email_source="telegram_username", public_code="admin-card-user"
    )
    registry.get_or_create_identity(
        telegram_user_id=42, chat_id=42, username="card_user", first_name="Card", last_name="User",
        phone_number="+79990001122",
    )
    with connect(db_path) as conn:
        conn.execute("UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = 42", (customer_id,))
        conn.execute("INSERT INTO nodes (id, name, enabled, read_only) VALUES (1, 'edge-a', 1, 0)")
        conn.execute("INSERT INTO telegram_node_policies (node_id, provisioning_enabled) VALUES (1, 1)")
    service = TelegramRegistrationService(registry, introduction_max_chars=700, primary_admin_id=100000001)

    home = service.handle_update(_admin_message(40, "/admin"))
    customers = service.handle_update(_admin_callback(41, "admin:customers:0"))
    card = service.handle_update(_admin_callback(42, f"admin:customer:{customer_id}:0"))

    labels = [button["text"] for row in home[0].reply_markup["inline_keyboard"] for button in row]
    assert labels == [
        "Заявки",
        "Пользователи",
        "TG-ноды",
        "Проблемы синхронизации",
        "Статус сервиса",
        "Рассылки",
    ]
    assert home[0].reply_markup["inline_keyboard"][0] == [
        {"text": "Заявки", "callback_data": "admin:requests:0"},
    ]
    assert home[0].reply_markup["inline_keyboard"][1] == [
        {"text": "Пользователи", "callback_data": "admin:customers:0"},
        {"text": "TG-ноды", "callback_data": "admin:nodes:0"},
    ]
    requests = service.handle_update(_admin_callback(43, "admin:requests:0"))
    request_labels = [button["text"] for row in requests[0].reply_markup["inline_keyboard"] for button in row]
    assert "⊘ Заблокированные" in request_labels
    assert any(
        button["text"].replace("\u2007", "") == "◎ admin-card-user" and "style" not in button
        for row in customers[0].reply_markup["inline_keyboard"] for button in row
    )
    assert "Трафик за всё время" in card[0].text
    assert "Никнейм: @card_user" in card[0].text
    assert "Telegram: 42" in card[0].text
    assert "Имя и фамилия: Card User" in card[0].text
    assert "Телефон: +79990001122" in card[0].text
    assert any(
        button["callback_data"] == f"admin:message:{customer_id}:0"
        for row in card[0].reply_markup["inline_keyboard"] for button in row
    )
    assert any(
        button["callback_data"] == f"admin:cn:{customer_id}:1:add:1:0"
        for row in card[0].reply_markup["inline_keyboard"] for button in row
    )


def test_approved_user_can_create_and_revoke_a_guest_link_and_send_quality_feedback(tmp_path):
    db_path = str(tmp_path / "guest-flow.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    _approved_telegram_customer(registry, db_path, username="guest_flow")
    service = TelegramRegistrationService(
        registry,
        introduction_max_chars=700,
        public_base_url="https://bot.example.test",
        list_nodes=lambda: [{"id": 1, "name": "edge-a"}],
        get_links_filtered=lambda _nodes, _email, _protocol: ["vless://opaque-link"],
    )

    choice = service.handle_update(_callback(100, "subscription:guest"))[0]
    created = service.handle_update(_callback(101, "subscription:guest:6"))[0]
    devices = service.handle_update(_callback(102, "devices:menu"))[0]
    quality_kind = service.handle_update(_callback(103, "quality:menu"))[0]
    quality_platform = service.handle_update(_callback(104, "quality:kind:slow"))[0]
    quality_sent = service.handle_update(_callback(105, "quality:platform:slow:ios"))[0]

    assert "👋 Ссылка для гостя" in choice.text
    assert "/api/v1/guest-sub/" in created.text
    assert devices.text.startswith("📱 Мои устройства")
    assert "Гостевая ссылка" in devices.text
    assert "Как сейчас работает связь" in quality_kind.text
    assert "устройстве" in quality_platform.text
    assert "получили вашу оценку" in quality_sent.text
    with connect(db_path) as conn:
        guest_link_id = conn.execute("SELECT id FROM telegram_guest_subscription_links").fetchone()[0]
    revoked = service.handle_update(_callback(106, f"guest:revoke:{guest_link_id}"))[0]

    assert "Ссылка для гостя отключена" in revoked.text


def test_guest_link_can_be_reopened_and_rendered_as_qr_without_issuing_another_link(tmp_path, monkeypatch):
    db_path = str(tmp_path / "guest-qr-flow.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    _approved_telegram_customer(registry, db_path, username="guest_qr_flow")
    service = TelegramRegistrationService(
        registry,
        introduction_max_chars=700,
        public_base_url="https://bot.example.test",
        list_nodes=lambda: [{"id": 1, "name": "edge-a"}],
        get_links_filtered=lambda _nodes, _email, _protocol: ["vless://opaque-link"],
    )

    created = service.handle_update(_callback(110, "subscription:guest:6"))[0]
    with connect(db_path) as conn:
        guest_id = conn.execute("SELECT id FROM telegram_guest_subscription_links").fetchone()[0]
        link_count = conn.execute("SELECT COUNT(*) FROM telegram_guest_subscription_links").fetchone()[0]
    shown = service.handle_update(_callback(111, f"guest:link:{guest_id}"))[0]

    assert shown.text == created.text
    with connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM telegram_guest_subscription_links").fetchone()[0] == link_count == 1
        assert conn.execute(
            "SELECT revoked_at IS NULL FROM telegram_guest_subscription_links WHERE id = ?", (guest_id,)
        ).fetchone() == (1,)

    captured: list[str] = []

    def fake_qr(url: str) -> bytes:
        captured.append(url)
        return b"guest-qr"

    monkeypatch.setattr("services.telegram_registration.build_subscription_qr_png", fake_qr)
    qr = service.handle_update(_callback(112, f"guest:qr:{guest_id}"))[0]

    assert qr.photo_png == b"guest-qr"
    assert captured == [created.text.split("\n")[-1]]
    assert "гостя" in qr.text.lower()
    assert any(
        item["callback_data"] == "devices:menu"
        for row in qr.reply_markup["inline_keyboard"] for item in row
    )


def test_devices_hide_revoked_guest_links_and_keep_compact_rename_controls(tmp_path):
    db_path = str(tmp_path / "devices-hide-revoked.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    _approved_telegram_customer(registry, db_path, username="hide_revoked")
    service = TelegramRegistrationService(
        registry,
        introduction_max_chars=700,
        public_base_url="https://bot.example.test",
        list_nodes=lambda: [{"id": 1, "name": "edge-a"}],
        get_links_filtered=lambda _nodes, _email, _protocol: ["vless://opaque-link"],
    )

    service.handle_update(_callback(1, "subscription:guest:6"))
    with connect(db_path) as conn:
        guest_id = conn.execute("SELECT id FROM telegram_guest_subscription_links").fetchone()[0]
    before = service.handle_update(_callback(2, "devices:menu"))[0]
    revoked = service.handle_update(_callback(3, f"guest:revoke:{guest_id}"))[0]

    button_texts = [
        item["text"] for row in before.reply_markup["inline_keyboard"] for item in row
        if item.get("callback_data", "").startswith("device:rename:")
    ]
    assert "Гостевая ссылка" in before.text
    assert "👋 Гостевая ссылка — активно до " in before.text
    assert button_texts and all(text.startswith("✏️ ") and "Переименовать" not in text for text in button_texts)
    revoked_callbacks = [
        item.get("callback_data", "")
        for row in revoked.reply_markup["inline_keyboard"] for item in row
    ]
    assert not any(callback.startswith("guest:revoke:") for callback in revoked_callbacks)
    with connect(db_path) as conn:
        assert conn.execute(
            "SELECT revoked_at IS NOT NULL FROM telegram_guest_subscription_links WHERE id = ?", (guest_id,)
        ).fetchone() == (1,)


def test_customer_can_issue_rotate_one_or_rotate_all_independent_device_links(tmp_path):
    db_path = str(tmp_path / "device-link-flow.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    _approved_telegram_customer(registry, db_path, username="device_links")
    service = TelegramRegistrationService(
        registry,
        introduction_max_chars=700,
        public_base_url="https://bot.example.test",
        list_nodes=lambda: [{"id": 1, "name": "edge-a"}],
        get_links_filtered=lambda _nodes, _email, _protocol: ["vless://opaque-link"],
    )

    choice = service.handle_update(_callback(1, "subscription:link"))[0]
    primary = service.handle_update(_callback(2, "subscription:link:primary"))[0]
    created = service.handle_update(_callback(3, "subscription:link:new"))[0]
    device = registry.list_subscription_devices(42)[0]
    old_primary = primary.text.rsplit("/", 1)[-1]
    old_device = created.text.rsplit("/", 1)[-1]

    rotate_choice = service.handle_update(_callback(4, "subscription:rotate"))[0]
    confirm_one = service.handle_update(_callback(5, f"subscription:rotate:device:{device.device_id}"))[0]
    rotated_one = service.handle_update(_callback(6, f"subscription:rotate:device:{device.device_id}:confirm"))[0]
    new_device = rotated_one.text.rsplit("/", 1)[-1]

    assert resolve_token(db_path, "email", old_primary) == "device_links"
    assert resolve_token(db_path, "telegram_device", old_device) is None
    assert resolve_token(db_path, "telegram_device", new_device) == device.token_identifier

    all_confirm = service.handle_update(_callback(7, "subscription:rotate:all"))[0]
    rotated_all = service.handle_update(_callback(8, "subscription:rotate:all:confirm"))[0]
    new_primary = rotated_all.text.rsplit("/", 1)[-1]

    actions = {item.get("callback_data") for row in choice.reply_markup["inline_keyboard"] for item in row}
    assert {"subscription:link:primary", "subscription:link:new"}.issubset(actions)
    assert "Какую ссылку заменить?" in rotate_choice.text
    assert "🔄 Заменить ссылку?" in confirm_one.text
    assert "🔄 Заменить все ссылки?" in all_confirm.text
    assert resolve_token(db_path, "email", old_primary) is None
    assert resolve_token(db_path, "email", new_primary) == "device_links"
    assert resolve_token(db_path, "telegram_device", new_device) is None
    with connect(db_path) as conn:
        payloads = conn.execute(
            "SELECT token_digest FROM subscription_token_events WHERE kind = 'telegram_device'"
        ).fetchall()
    assert all(old_device not in digest and new_device not in digest for (digest,) in payloads)


def test_subscription_links_expose_matching_qr_callbacks_and_rotated_qr_uses_current_token(tmp_path, monkeypatch):
    db_path = str(tmp_path / "subscription-qr-buttons.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    _approved_telegram_customer(registry, db_path, username="subscription_qr_buttons")
    service = TelegramRegistrationService(
        registry,
        introduction_max_chars=700,
        public_base_url="https://bot.example.test",
        list_nodes=lambda: [{"id": 1, "name": "edge-a"}],
        get_links_filtered=lambda _nodes, _email, _protocol: ["vless://opaque-link"],
    )

    primary = service.handle_update(_callback(1, "subscription:link:primary"))[0]
    assert primary.reply_markup["inline_keyboard"][1][0]["callback_data"] == "subscription:qr:primary"

    created = service.handle_update(_callback(2, "subscription:link:new"))[0]
    device = registry.list_subscription_devices(42)[0]
    assert created.reply_markup["inline_keyboard"][1][0]["callback_data"] == f"subscription:qr:device:{device.device_id}"

    captured: list[str] = []

    def fake_qr(url: str) -> bytes:
        captured.append(url)
        return b"subscription-qr"

    monkeypatch.setattr("services.telegram_registration.build_subscription_qr_png", fake_qr)

    old_primary = primary.text.rsplit("/", 1)[-1]
    rotated_primary = service.handle_update(_callback(3, "subscription:rotate:primary:confirm"))[0]
    new_primary = rotated_primary.text.rsplit("/", 1)[-1]
    assert rotated_primary.reply_markup["inline_keyboard"][1][0]["callback_data"] == "subscription:qr:primary"
    primary_qr = service.handle_update(_callback(4, "subscription:qr:primary"))[0]
    assert primary_qr.photo_png == b"subscription-qr"
    assert captured[-1] == rotated_primary.text.rsplit("\n", 1)[-1]
    assert old_primary not in captured[-1]

    old_device = created.text.rsplit("/", 1)[-1]
    rotated_device = service.handle_update(
        _callback(5, f"subscription:rotate:device:{device.device_id}:confirm")
    )[0]
    assert rotated_device.reply_markup["inline_keyboard"][1][0]["callback_data"] == f"subscription:qr:device:{device.device_id}"
    device_qr = service.handle_update(_callback(6, f"subscription:qr:device:{device.device_id}"))[0]
    assert device_qr.photo_png == b"subscription-qr"
    assert captured[-1] == rotated_device.text.rsplit("\n", 1)[-1]
    assert old_device not in captured[-1]

    rotated_all = service.handle_update(_callback(7, "subscription:rotate:all:confirm"))[0]
    all_primary = rotated_all.text.rsplit("/", 1)[-1]
    assert all_primary not in {new_primary, old_primary}
    assert rotated_all.reply_markup["inline_keyboard"][1][0]["callback_data"] == "subscription:qr:primary"
    repeated_qr = service.handle_update(_callback(8, "subscription:qr:primary"))[0]
    repeated_qr_again = service.handle_update(_callback(9, "subscription:qr:primary"))[0]
    assert repeated_qr.photo_png == repeated_qr_again.photo_png == b"subscription-qr"
    assert captured[-2:] == [rotated_all.text.rsplit("\n", 1)[-1]] * 2


def test_guest_devices_show_link_and_qr_callbacks_only_while_guest_is_active(tmp_path):
    db_path = str(tmp_path / "guest-device-buttons.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    _approved_telegram_customer(registry, db_path, username="guest_device_buttons")
    service = TelegramRegistrationService(
        registry,
        introduction_max_chars=700,
        public_base_url="https://bot.example.test",
        list_nodes=lambda: [{"id": 1, "name": "edge-a"}],
        get_links_filtered=lambda _nodes, _email, _protocol: ["vless://opaque-link"],
    )

    created = service.handle_update(_callback(1, "subscription:guest:6"))[0]
    with connect(db_path) as conn:
        guest_id = conn.execute("SELECT id FROM telegram_guest_subscription_links").fetchone()[0]
    assert created.reply_markup["inline_keyboard"][1][0]["callback_data"] == f"guest:qr:{guest_id}"

    devices = service.handle_update(_callback(2, "devices:menu"))[0]
    callbacks = {
        item["callback_data"]
        for row in devices.reply_markup["inline_keyboard"]
        for item in row
        if "callback_data" in item
    }
    assert {f"guest:link:{guest_id}", f"guest:qr:{guest_id}", f"guest:revoke:{guest_id}"}.issubset(callbacks)

    revoked = service.handle_update(_callback(3, f"guest:revoke:{guest_id}"))[0]
    revoked_callbacks = {
        item["callback_data"]
        for row in revoked.reply_markup["inline_keyboard"]
        for item in row
        if "callback_data" in item
    }
    assert f"guest:link:{guest_id}" not in revoked_callbacks
    assert f"guest:qr:{guest_id}" not in revoked_callbacks
    assert f"guest:revoke:{guest_id}" not in revoked_callbacks


def test_guest_link_and_qr_reject_invalid_expired_revoked_or_foreign_ids(tmp_path):
    db_path = str(tmp_path / "guest-invalid-callbacks.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    _approved_telegram_customer(registry, db_path, username="guest_invalid_owner")
    service = TelegramRegistrationService(
        registry,
        introduction_max_chars=700,
        public_base_url="https://bot.example.test",
        list_nodes=lambda: [{"id": 1, "name": "edge-a"}],
        get_links_filtered=lambda _nodes, _email, _protocol: ["vless://opaque-link"],
    )

    revoked = registry.create_guest_subscription_link(telegram_user_id=42, duration_hours=1)
    registry.revoke_guest_subscription_link(telegram_user_id=42, guest_link_id=revoked.guest_link_id)
    expired = registry.create_guest_subscription_link(telegram_user_id=42, duration_hours=1)
    with connect(db_path) as conn:
        conn.execute("UPDATE telegram_guest_subscription_links SET expires_at = 1 WHERE id = ?", (expired.guest_link_id,))

    registry.get_or_create_identity(telegram_user_id=43, chat_id=43, username="guest_foreign", first_name="Foreign", last_name=None)
    foreign_customer = registry.create_customer(
        email_display="guest_foreign", origin="telegram", email_source="telegram_username", public_code="guest-foreign"
    )
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = 43",
            (foreign_customer,),
        )
    foreign = registry.create_guest_subscription_link(telegram_user_id=43, duration_hours=1)

    invalid_ids = ["abc", str(revoked.guest_link_id), str(expired.guest_link_id), str(foreign.guest_link_id)]
    for prefix_index, callback_prefix in enumerate(("guest:link:", "guest:qr:")):
        for index, guest_id in enumerate(invalid_ids, start=1):
            response = service.handle_update(_callback(100 + prefix_index * 10 + index, f"{callback_prefix}{guest_id}"))[0]
            assert response.text.startswith("😕 Сейчас это не получилось")
            assert response.photo_png is None
            assert "guest-sub" not in response.text


def test_guest_qr_returns_qr_failed_when_builder_raises(tmp_path, monkeypatch):
    db_path = str(tmp_path / "guest-qr-failure.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    _approved_telegram_customer(registry, db_path, username="guest_qr_failure")
    service = TelegramRegistrationService(
        registry,
        introduction_max_chars=700,
        public_base_url="https://bot.example.test",
        list_nodes=lambda: [{"id": 1, "name": "edge-a"}],
        get_links_filtered=lambda _nodes, _email, _protocol: ["vless://opaque-link"],
    )
    registry_link = registry.create_guest_subscription_link(telegram_user_id=42, duration_hours=1)

    def fail_qr(_url: str) -> bytes:
        raise TelegramQrError("builder failed")

    monkeypatch.setattr("services.telegram_registration.build_subscription_qr_png", fail_qr)
    response = service.handle_update(_callback(1, f"guest:qr:{registry_link.guest_link_id}"))[0]

    assert response.text == "😕 QR-код сейчас не получился. Попробуйте ещё раз через минуту."
    assert response.photo_png is None


def test_subscription_device_actions_show_rename_and_soft_revoke_only_that_link(tmp_path):
    db_path = str(tmp_path / "device-link-actions.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    _approved_telegram_customer(registry, db_path, username="device_actions")
    service = TelegramRegistrationService(
        registry,
        introduction_max_chars=700,
        public_base_url="https://bot.example.test",
        list_nodes=lambda: [{"id": 1, "name": "edge-a"}],
        get_links_filtered=lambda _nodes, _email, _protocol: ["vless://opaque-link"],
    )

    service.handle_update(_callback(1, "subscription:link:new"))
    device = registry.list_subscription_devices(42)[0]
    devices = service.handle_update(_callback(2, "devices:menu"))[0]
    device_callback = next(
        item["callback_data"]
        for row in devices.reply_markup["inline_keyboard"]
        for item in row
        if item.get("callback_data", "").startswith("subscription-device:menu:")
    )
    actions = service.handle_update(_callback(3, device_callback))[0]
    action_callbacks = {
        item.get("callback_data")
        for row in actions.reply_markup["inline_keyboard"]
        for item in row
    }
    action_texts = {
        item.get("text")
        for row in actions.reply_markup["inline_keyboard"]
        for item in row
    }
    shown = service.handle_update(_callback(4, f"subscription:link:device:{device.device_id}"))[0]
    qr = service.handle_update(_callback(5, f"subscription:qr:device:{device.device_id}"))[0]
    confirm = service.handle_update(_callback(6, f"subscription-device:revoke:{device.device_id}"))[0]
    revoked = service.handle_update(_callback(7, f"subscription-device:revoke:{device.device_id}:confirm"))[0]

    assert f"📱 {device.label}" in actions.text
    assert {
        f"subscription:link:device:{device.device_id}",
        f"subscription:qr:device:{device.device_id}",
        f"subscription-device:rename:{device.device_id}",
        f"subscription-device:revoke:{device.device_id}",
    }.issubset(action_callbacks)
    assert {"🔗 Показать ссылку", "🔳 Показать QR-код", "✏️ Переименовать", "🚫 Отключить ссылку", "⬅️ Назад"}.issubset(action_texts)
    assert "/api/v1/sub/" in shown.text
    assert qr.photo_png is not None
    assert qr.reply_markup["inline_keyboard"][1] == [{"text": "⬅️ Назад", "callback_data": f"subscription-device:menu:{device.device_id}"}]
    assert "Отключить ссылку" in confirm.text
    assert "Ссылка отключена" in revoked.text
    assert registry.list_subscription_devices(42) == ()
    assert registry.resolve_subscription_device_email(device.token_identifier) is None
    with connect(db_path) as conn:
        assert conn.execute(
            "SELECT revoked_at IS NOT NULL FROM telegram_subscription_devices WHERE id = ?", (device.device_id,)
        ).fetchone() == (1,)
        assert conn.execute(
            "SELECT event_type FROM telegram_audit_log WHERE entity_id = ? ORDER BY id DESC LIMIT 1",
            (str(device.device_id),),
        ).fetchone() == ("subscription_device_revoked",)


def test_primary_device_actions_show_link_rename_and_primary_only_rotation(tmp_path):
    db_path = str(tmp_path / "primary-device-actions.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    _approved_telegram_customer(registry, db_path, username="primary_actions")
    service = TelegramRegistrationService(
        registry,
        introduction_max_chars=700,
        public_base_url="https://bot.example.test",
        list_nodes=lambda: [{"id": 1, "name": "edge-a"}],
        get_links_filtered=lambda _nodes, _email, _protocol: ["vless://opaque-link"],
    )

    devices = service.handle_update(_callback(1, "devices:menu"))[0]
    primary_callback = next(
        item["callback_data"]
        for row in devices.reply_markup["inline_keyboard"]
        for item in row
        if item.get("callback_data") == "subscription-primary:menu"
    )
    actions = service.handle_update(_callback(2, primary_callback))[0]
    action_callbacks = {
        item.get("callback_data")
        for row in actions.reply_markup["inline_keyboard"]
        for item in row
    }
    action_texts = {
        item.get("text")
        for row in actions.reply_markup["inline_keyboard"]
        for item in row
    }

    assert {"subscription:link:primary", "subscription:qr:primary", "subscription:rotate:primary"}.issubset(action_callbacks)
    assert any(callback.startswith("device:rename:") for callback in action_callbacks)
    assert {"🔗 Показать ссылку", "🔳 Показать QR-код", "✏️ Переименовать", "🔄 Заменить ссылку", "⬅️ Назад"}.issubset(action_texts)
    assert not any(callback.startswith("subscription-device:revoke:") for callback in action_callbacks)


def test_devices_menu_new_device_button_creates_device_and_lists_it(tmp_path):
    db_path = str(tmp_path / "devices-new-button.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    _approved_telegram_customer(registry, db_path, username="devices_new_button")
    service = TelegramRegistrationService(
        registry,
        introduction_max_chars=700,
        public_base_url="https://bot.example.test",
        list_nodes=lambda: [{"id": 1, "name": "edge-a"}],
        get_links_filtered=lambda _nodes, _email, _protocol: ["vless://opaque-link"],
    )

    def callbacks(message):
        return [item.get("callback_data") for row in message.reply_markup["inline_keyboard"] for item in row]

    before = service.handle_update(_callback(1, "devices:menu"))[0]
    assert "subscription:link:new" in callbacks(before)
    assert not any(str(item).startswith("subscription-device:menu:") for item in callbacks(before))

    created = service.handle_update(_callback(2, "subscription:link:new"))[0]
    assert "bot.example.test" in created.text

    after = service.handle_update(_callback(3, "devices:menu"))[0]
    assert "Новое устройство" in after.text
    assert any(str(item).startswith("subscription-device:menu:") for item in callbacks(after))


def test_admin_customer_card_shows_issued_link_metadata_without_bearer_urls(tmp_path):
    db_path = str(tmp_path / "admin-link-metadata.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    customer_id = _approved_telegram_customer(registry, db_path, username="link_metadata")
    service = TelegramRegistrationService(
        registry,
        introduction_max_chars=700,
        primary_admin_id=100000001,
        public_base_url="https://bot.example.test",
        list_nodes=lambda: [{"id": 1, "name": "edge-a"}],
        get_links_filtered=lambda _nodes, _email, _protocol: ["vless://opaque-link"],
    )

    service.handle_update(_callback(1, "subscription:link:primary"))
    service.handle_update(_callback(2, "subscription:link:new"))
    service.handle_update(_callback(3, "subscription:guest:1"))
    card = service.handle_update(_admin_callback(4, f"admin:customer:{customer_id}:0"))[0]
    links = service.handle_update(_admin_callback(5, f"admin:customer-links:{customer_id}:0"))[0]

    assert "Ссылки:" not in card.text
    assert any(
        button["callback_data"] == f"admin:customer-links:{customer_id}:0"
        for row in card.reply_markup["inline_keyboard"] for button in row
    )
    assert "Ссылки клиента:" in links.text
    assert "⊙ Основная ссылка — активна" in links.text
    assert "⊙ Новое устройство — активна" in links.text
    assert "↗ Гостевая ссылка — активна до" in links.text
    assert "api/v1/" not in links.text
    assert "https://" not in links.text


def test_primary_admin_can_view_issue_queue_and_set_or_cancel_a_neutral_service_notice(tmp_path):
    db_path = str(tmp_path / "admin-ops.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    service = TelegramRegistrationService(registry, introduction_max_chars=700, primary_admin_id=100000001)

    no_issues = service.handle_update(_admin_callback(201, "admin:issues"))[0]
    status = service.handle_update(_admin_callback(202, "admin:service"))[0]
    prompt = service.handle_update(_admin_callback(203, "admin:notice:edit:0"))[0]
    saved = service.handle_update(_admin_message(204, "Проводятся краткие технические работы."))[0]
    active = registry.get_service_notice()
    service.handle_update(_admin_callback(205, f"admin:notice:edit:{active.row_version}"))
    service.handle_update(_admin_callback(206, "admin:service"))
    cancelled = service.handle_update(_admin_message(207, "Это не должно стать объявлением."))[0]

    assert "Проблем синхронизации" in no_issues.text
    assert "штатная работа" in status.text
    assert "нейтральное сообщение" in prompt.text
    assert "временное сообщение активно" in saved.text
    assert active.is_active and active.body == "Проводятся краткие технические работы."
    assert "Команда администратора не распознана" in cancelled.text
    assert registry.get_service_notice().body == "Проводятся краткие технические работы."


def test_primary_admin_customers_are_shown_as_twenty_two_column_buttons_per_page(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    for index in range(21):
        customer_id = registry.create_customer(
            email_display=f"grid-user-{index:02d}", origin="manual", email_source="admin", public_code=f"grid-{index:02d}"
        )
        if index == 20:
            with connect(db_path) as conn:
                conn.execute("UPDATE customers SET status = 'suspended' WHERE id = ?", (customer_id,))
    service = TelegramRegistrationService(
        registry,
        introduction_max_chars=700,
        primary_admin_id=100000001,
        customer_active_icon_custom_emoji_id="5368324170671202286",
        customer_inactive_icon_custom_emoji_id="5368324170671202287",
    )

    first = service.handle_update(_admin_callback(80, "admin:customers:0"))[0]
    first_rows = first.reply_markup["inline_keyboard"]
    first_customer_rows = [row for row in first_rows if row[0]["callback_data"].startswith("admin:customer:")]
    first_customer_buttons = [button for row in first_customer_rows for button in row]

    assert first.text == "Пользователи: 21. Страница 1/2."
    assert len(first_customer_rows) == 10
    assert all(len(row) == 2 for row in first_customer_rows)
    assert len(first_customer_buttons) == 20
    assert all(not button["text"].startswith("◎ ") for button in first_customer_buttons)
    assert all(button["text"].startswith("\u2007\u2007") for button in first_customer_buttons)
    assert all(button["text"].endswith("\u2007\u2007") for button in first_customer_buttons)
    assert all(len(button["text"].replace("\u2007", "")) <= 20 for button in first_customer_buttons)
    assert all(
        button["icon_custom_emoji_id"] in {"5368324170671202286", "5368324170671202287"}
        for button in first_customer_buttons
    )
    assert all("style" not in button for button in first_customer_buttons)
    assert any(button["text"] == "1/2" for row in first_rows for button in row)

    second = service.handle_update(_admin_callback(81, "admin:customers:1"))[0]
    second_rows = second.reply_markup["inline_keyboard"]
    second_customer_rows = [row for row in second_rows if row[0]["callback_data"].startswith("admin:customer:")]

    assert second.text == "Пользователи: 21. Страница 2/2."
    assert len(second_customer_rows) == 1
    assert len(second_customer_rows[0]) == 1
    assert not second_customer_rows[0][0]["text"].startswith("◎ ")
    all_customer_buttons = first_customer_buttons + [button for row in second_customer_rows for button in row]
    icons_by_label = {
        button["text"].replace("\u2007", "").strip(): button["icon_custom_emoji_id"]
        for button in all_customer_buttons
    }
    assert icons_by_label["grid-user-20"] == "5368324170671202287"
    assert icons_by_label["grid-user-19"] == "5368324170671202286"
    assert "style" not in second_customer_rows[0][0]
    assert any(button["text"] == "2/2" for row in second_rows for button in row)


def test_primary_admin_confirms_a_direct_bot_message_before_queuing_it(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(
        email_display="message-target", origin="telegram", email_source="telegram_username", public_code="message-target"
    )
    registry.get_or_create_identity(
        telegram_user_id=42, chat_id=4242, username="target", first_name="Target", last_name=None
    )
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = 42",
            (customer_id,),
        )
    service = TelegramRegistrationService(
        registry,
        introduction_max_chars=700,
        primary_admin_id=100000001,
        customer_active_icon_custom_emoji_id="5368324170671202286",
        customer_inactive_icon_custom_emoji_id="5368324170671202287",
    )

    prompt = service.handle_update(_admin_callback(70, f"admin:message:{customer_id}:0"))
    preview = service.handle_update(_admin_message(71, "Проверьте личный кабинет."))
    queued = service.handle_update(_admin_callback(72, "admin:message-confirm"))

    assert "одним сообщением" in prompt[0].text.lower()
    assert "Отправить сообщение пользователю message-target" in preview[0].text
    assert "поставлено в очередь" in queued[0].text.lower()
    assert registry.get_admin_message_draft(100000001) is None
    with connect(db_path) as conn:
        assert conn.execute(
            "SELECT event_type, entity_id FROM telegram_outbox WHERE event_type = 'admin_direct_message'"
        ).fetchone() == ("admin_direct_message", "42")


def test_primary_admin_sees_registration_introduction_and_can_replace_it_with_private_note(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    registry.get_or_create_identity(
        telegram_user_id=42, chat_id=42, username="note_target", first_name="Note", last_name="Target"
    )
    registry.create_pending_application(42)
    registry.submit_introduction(42, "Исходное представление пользователя", maximum_chars=700)
    customer_id = registry.create_customer(
        email_display="note-target", origin="telegram", email_source="telegram_username", public_code="note-target"
    )
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = 42",
            (customer_id,),
        )
        conn.execute("UPDATE telegram_applications SET status = 'approved' WHERE telegram_user_id = 42")
    service = TelegramRegistrationService(registry, introduction_max_chars=700, primary_admin_id=100000001)

    service.handle_update(_callback(69, f"admin:customer-note:{customer_id}:0"))
    assert registry.get_customer_admin_note(customer_id) is None
    original = service.handle_update(_admin_callback(70, f"admin:customer:{customer_id}:0"))[0]
    prompt = service.handle_update(_admin_callback(71, f"admin:customer-note:{customer_id}:0"))[0]
    updated = service.handle_update(_admin_message(72, "  Заметка администратора  "))[0]

    assert "Заметка из заявки:\nИсходное представление пользователя" in original.text
    assert any(
        button["text"] == "✎ Изменить заметку"
        for row in original.reply_markup["inline_keyboard"] for button in row
    )
    assert "видят только администраторы" in prompt.text
    assert "Заметка администратора:\nЗаметка администратора" in updated.text
    assert registry.get_customer_admin_note(customer_id).body == "Заметка администратора"
    with connect(db_path) as conn:
        introduction = conn.execute("SELECT introduction_text FROM telegram_applications").fetchone()[0]
    assert introduction == "Исходное представление пользователя"
    callback_values = [
        button["callback_data"]
        for row in updated.reply_markup["inline_keyboard"] for button in row
    ]
    assert all("Заметка администратора" not in value for value in callback_values)


def test_primary_admin_broadcasts_only_to_registered_opted_in_users(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    active_customer = registry.create_customer(
        email_display="active-recipient", origin="telegram", email_source="telegram_username", public_code="active-recipient"
    )
    muted_customer = registry.create_customer(
        email_display="muted-recipient", origin="telegram", email_source="telegram_username", public_code="muted-recipient"
    )
    registry.get_or_create_identity(
        telegram_user_id=42, chat_id=42, username="active", first_name="Active", last_name=None
    )
    registry.get_or_create_identity(
        telegram_user_id=43, chat_id=43, username="muted", first_name="Muted", last_name=None
    )
    registry.get_or_create_identity(
        telegram_user_id=44, chat_id=44, username="pending", first_name="Pending", last_name=None
    )
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = 42",
            (active_customer,),
        )
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = 43",
            (muted_customer,),
        )
    registry.toggle_background_notifications(43)
    service = TelegramRegistrationService(registry, introduction_max_chars=700, primary_admin_id=100000001)

    menu = service.handle_update(_admin_callback(80, "admin:broadcasts"))
    prompt = service.handle_update(_admin_callback(81, "admin:broadcast:new"))
    preview = service.handle_update(_admin_message(82, "Обновление готово."))
    queued = service.handle_update(_admin_callback(83, "admin:broadcast-confirm"))

    assert "Получатели сейчас: 1" in menu[0].text
    assert "До подтверждения ничего не будет отправлено" in prompt[0].text
    assert "Получателей: 1" in preview[0].text
    assert "Получателей: 1" in queued[0].text
    with connect(db_path) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM telegram_outbox WHERE event_type = 'registered_broadcast'"
        ).fetchone()[0] == 1


def test_primary_admin_confirms_customer_suspend_and_can_unblock_an_applicant(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(
        email_display="lifecycle-card-user", origin="telegram", email_source="telegram_username", public_code="lifecycle-card-user"
    )
    registry.get_or_create_identity(
        telegram_user_id=42, chat_id=42, username="lifecycle_user", first_name="Lifecycle", last_name=None
    )
    registry.get_or_create_identity(
        telegram_user_id=77, chat_id=77, username="blocked_user", first_name="Blocked", last_name=None
    )
    pending = registry.create_pending_application(77)
    blocked = registry.block_identity(
        telegram_user_id=77,
        expected_identity_version=pending.identity.row_version,
        idempotency_key="block-77",
        blocked_by="admin",
    )
    with connect(db_path) as conn:
        conn.execute("UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = 42", (customer_id,))
        conn.execute("INSERT INTO nodes (id, name, enabled, read_only) VALUES (1, 'edge-a', 1, 0)")
        conn.execute(
            """
            INSERT INTO customer_node_bindings
                (customer_id, node_id, inbound_id, remote_client_id, remote_sub_id, remote_email,
                 source, management_state, desired_enabled, last_enabled)
            VALUES (?, 1, 1, 'remote-id', 'remote-sub', 'lifecycle-card-user',
                    'admin_confirmed', 'confirmed', 1, 1)
            """,
            (customer_id,),
        )
    service = TelegramRegistrationService(registry, introduction_max_chars=700, primary_admin_id=100000001)

    preview = service.handle_update(_admin_callback(50, f"admin:customer-op:{customer_id}:1:suspend:0"))
    assert registry.get_customer(customer_id).status == "active"
    suspended = service.handle_update(_admin_callback(51, f"admin:customer-op-confirm:{customer_id}:1:suspend:0"))
    blocked_list = service.handle_update(_admin_callback(52, "admin:blocked:0"))
    unblocked = service.handle_update(_admin_callback(53, f"admin:unblock:77:{blocked.row_version}:0"))

    assert "Приостановить пользователя" in preview[0].text
    assert "Приостановка поставлена в очередь" in suspended[0].text
    assert registry.get_customer(customer_id).status == "suspending"
    assert "@blocked_user" in blocked_list[0].text
    assert "разблокирована" in unblocked[0].text.lower()
    assert registry.create_pending_application(77).created is True


def test_suspending_user_can_send_one_bounded_appeal_without_automatic_resume(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    identity = registry.get_or_create_identity(
        telegram_user_id=42, chat_id=42, username="appeal_user", first_name="Appeal", last_name=None
    )
    customer_id = registry.create_customer(
        email_display="appeal_user", origin="telegram", email_source="telegram_username", public_code="appeal-user"
    )
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = ?",
            (customer_id, identity.telegram_user_id),
        )
        # The bot already presents the suspended menu while node operations
        # are still being applied. The appeal path must remain usable then.
        conn.execute("UPDATE customers SET status = 'suspending' WHERE id = ?", (customer_id,))
    service = TelegramRegistrationService(TelegramRegistry(db_path), introduction_max_chars=700)
    prompt = service.handle_update(
        {
            "update_id": 20,
            "callback_query": {
                "id": "appeal-1",
                "from": {"id": 42, "first_name": "Appeal"},
                "message": {"chat": {"id": 42, "type": "private"}},
                "data": "support:appeal",
            },
        }
    )
    sent = service.handle_update(_message(21, "Я всё понял и больше не буду нарушать."))

    assert "администратор" in prompt[0].text.lower()
    assert "отправлено" in sent[0].text.lower()
    with connect(db_path) as conn:
        assert conn.execute("SELECT status FROM customers WHERE id = ?", (customer_id,)).fetchone()[0] == "suspending"
        assert conn.execute("SELECT COUNT(*) FROM telegram_appeals WHERE customer_id = ?", (customer_id,)).fetchone()[0] == 1


def test_active_user_can_submit_one_categorized_support_request_without_affecting_nodes(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    _approved_telegram_customer(registry, db_path, username="support_user")
    service = TelegramRegistrationService(registry, introduction_max_chars=700)

    help_message = service.handle_update(_callback(1, "help"))
    menu = service.handle_update(_callback(2, "support:menu"))
    prompt = service.handle_update(_callback(3, "support:category:connection"))
    accepted = service.handle_update(_message(4, "Приложение не подключается."))
    duplicate = service.handle_update(_callback(5, "support:category:other"))

    assert any(
        "поддерж" in button["text"].lower()
        for row in help_message[0].reply_markup["inline_keyboard"]
        for button in row
    )
    assert menu[0].reply_markup["inline_keyboard"][1][0] == {
        "text": "Подключение не работает", "callback_data": "support:category:connection"
    }
    assert "до 1000" in prompt[0].text.lower()
    assert "отправлено" in accepted[0].text.lower()
    assert "прошлый вопрос" in duplicate[0].text.lower()
    with connect(db_path) as conn:
        assert conn.execute("SELECT category, body FROM telegram_support_requests").fetchone() == (
            "connection", "Приложение не подключается."
        )
        assert conn.execute("SELECT COUNT(*) FROM customer_node_bindings").fetchone()[0] == 0


def test_primary_admin_can_review_and_reply_to_customer_support_from_the_bot(tmp_path):
    db_path = str(tmp_path / "admin-support.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    customer_id = _approved_telegram_customer(registry, db_path, username="support-user")
    registry.begin_support_request(telegram_user_id=42, category="connection")
    request = registry.submit_pending_support_request(telegram_user_id=42, body="Приложение не подключается.")
    assert request is not None
    service = TelegramRegistrationService(
        registry,
        introduction_max_chars=700,
        primary_admin_id=100000001,
        customer_active_icon_custom_emoji_id="5368324170671202286",
        customer_inactive_icon_custom_emoji_id="5368324170671202287",
    )

    customers = service.handle_update(_admin_callback(9, "admin:customers:0"))[0]
    customer = service.handle_update(_admin_callback(10, f"admin:customer:{customer_id}:0"))[0]
    support = service.handle_update(_admin_callback(11, f"admin:support:{customer_id}:0"))[0]
    prompt = service.handle_update(
        _admin_callback(12, f"admin:support-reply:{request.support_request_id}:{request.row_version}:{customer_id}:0")
    )[0]
    preview = service.handle_update(_admin_message(13, "Проверьте настройки и попробуйте снова."))[0]
    resolved = service.handle_update(_admin_callback(14, "admin:support-reply-confirm"))[0]

    assert any(
        button["text"].replace("\u2007", "") == "✉ 1 support-user"
        and button["icon_custom_emoji_id"] == "5368324170671202286"
        and "style" not in button
        for row in customers.reply_markup["inline_keyboard"] for button in row
    )
    assert any(button["text"].startswith("💬 Обращения: 1") for row in customer.reply_markup["inline_keyboard"] for button in row)
    assert "Новые / без ответа" in support.text
    assert "Приложение не подключается." in support.text
    assert "одним сообщением" in prompt.text
    assert "Отправить ответ пользователю support-user" in preview.text
    assert "перенесено в историю" in resolved.text
    assert registry.list_customer_support_requests(customer_id)[0].status == "resolved"
    next_prompt = service.handle_update(_callback(15, "support:category:other"))[0]
    next_request = service.handle_update(_message(16, "Появился новый вопрос."))[0]
    assert "мы ничего не получим" in next_prompt.text
    assert "отправлено" in next_request.text.lower()
    assert len(registry.list_customer_support_requests(customer_id)) == 2
    with connect(db_path) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM telegram_outbox WHERE event_type = 'user_support_resolved'"
        ).fetchone()[0] == 1


def test_primary_admin_can_toggle_only_a_compatible_node_from_the_bot(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    with connect(db_path) as conn:
        conn.execute("INSERT INTO nodes (id, name, enabled, read_only) VALUES (1, 'edge-a', 1, 0)")
    service = TelegramRegistrationService(
        TelegramRegistry(db_path),
        introduction_max_chars=700,
        primary_admin_id=100000001,
        list_nodes=lambda: [{"id": 1, "name": "edge-a", "enabled": 1, "read_only": 0}],
        get_cached_inbound_options=lambda _nodes: [
            {"node_id": 1, "id": 1, "enable": True, "protocol": "vless", "tlsFlowCapable": True}
        ],
    )

    home = service.handle_update(_admin_message(30, "/admin"))
    nodes = service.handle_update(_admin_callback(31, "admin:nodes:0"))
    detail = service.handle_update(_admin_callback(32, "admin:node:1:0"))
    toggled = service.handle_update(_admin_callback(33, "admin:node-toggle:1:0:0"))
    service.handle_update(_admin_callback(34, "admin:node-toggle:1:0:0"))

    assert "управление" in home[0].text.lower()
    assert "tg-ноды" in nodes[0].text.lower()
    assert "доступность в telegram: выключена" in detail[0].text.lower()
    assert "включена" in toggled[0].text.lower()
    with connect(db_path) as conn:
        assert conn.execute("SELECT provisioning_enabled FROM telegram_node_policies WHERE node_id = 1").fetchone()[0] == 1


def test_request_wizard_requires_final_confirmation_and_keeps_custom_name_after_restart(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    registry.get_or_create_identity(
        telegram_user_id=73, chat_id=73, username="suggested_user", first_name="Suggested", last_name=None
    )
    pending = registry.create_pending_application(73)
    registry.submit_introduction(73, "Короткое представление", maximum_chars=700)
    with connect(db_path) as conn:
        conn.execute("INSERT INTO nodes (id, name, enabled, read_only) VALUES (1, 'edge-a', 1, 0)")
        conn.execute("INSERT INTO telegram_node_policies (node_id, provisioning_enabled) VALUES (1, 1)")
    service = TelegramRegistrationService(registry, introduction_max_chars=700, primary_admin_id=100000001)

    detail = service.handle_update(_admin_callback(60, f"admin:request:73:{pending.identity.row_version}:0"))
    assert "Короткое представление" in detail[0].text
    with connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM telegram_provisioning_jobs").fetchone()[0] == 0

    choice = service.handle_update(_admin_callback(61, f"admin:new:73:{pending.identity.row_version}:0"))
    assert any(
        "Использовать" in button["text"]
        for row in choice[0].reply_markup["inline_keyboard"] for button in row
    )
    suggested_preview = service.handle_update(_admin_callback(62, f"admin:new-use:73:{pending.identity.row_version}:0"))
    assert "suggested_user" in suggested_preview[0].text
    service.handle_update(_admin_callback(63, f"admin:new-input:73:{pending.identity.row_version}:0"))
    preview = service.handle_update(_admin_message(64, "chosen-user"))
    assert "chosen-user" in preview[0].text
    assert any(
        "Одобрить и создать" in button["text"]
        for row in preview[0].reply_markup["inline_keyboard"] for button in row
    )
    with connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0] == 0

    restarted = TelegramRegistrationService(TelegramRegistry(db_path), introduction_max_chars=700, primary_admin_id=100000001)
    approved = restarted.handle_update(_admin_callback(65, f"admin:new-confirm:73:{pending.identity.row_version}:0"))

    assert "одобрена" in approved[0].text.lower()
    with connect(db_path) as conn:
        assert conn.execute("SELECT email_display FROM customers").fetchone()[0] == "chosen-user"
        assert conn.execute("SELECT COUNT(*) FROM telegram_provisioning_jobs").fetchone()[0] == 1


def test_existing_customer_link_requires_exact_input_and_separate_confirmation(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(
        email_display="existing-user", origin="manual", email_source="admin", public_code="existing-user"
    )
    registry.get_or_create_identity(
        telegram_user_id=74, chat_id=74, username="new_person", first_name="New", last_name=None
    )
    pending = registry.create_pending_application(74)
    with connect(db_path) as conn:
        conn.execute("INSERT INTO nodes (id, name, enabled, read_only) VALUES (1, 'edge-a', 1, 0)")
        conn.execute(
            """
            INSERT INTO customer_node_bindings
                (customer_id, node_id, inbound_id, remote_client_id, remote_sub_id, remote_email,
                 source, management_state, desired_enabled, last_enabled)
            VALUES (?, 1, 1, 'remote-id', 'remote-sub', 'existing-user',
                    'admin_confirmed', 'confirmed', 1, 1)
            """,
            (customer_id,),
        )
    service = TelegramRegistrationService(registry, introduction_max_chars=700, primary_admin_id=100000001)

    service.handle_update(_admin_callback(70, f"admin:existing:74:{pending.identity.row_version}:0"))
    candidate = service.handle_update(_admin_message(71, "existing-user"))
    assert "Найден пользователь" in candidate[0].text
    with connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM telegram_provisioning_jobs").fetchone()[0] == 0
        assert conn.execute("SELECT access_status FROM telegram_identities WHERE telegram_user_id = 74").fetchone()[0] == "pending"

    linked = service.handle_update(_admin_callback(72, f"admin:existing-confirm:74:{pending.identity.row_version}:{customer_id}:0"))
    assert "привязана" in linked[0].text.lower()
    with connect(db_path) as conn:
        assert conn.execute("SELECT access_status, customer_id FROM telegram_identities WHERE telegram_user_id = 74").fetchone() == ("approved", customer_id)
        assert conn.execute("SELECT COUNT(*) FROM telegram_provisioning_jobs").fetchone()[0] == 0


def test_existing_remote_customer_is_adopted_only_after_exact_discovery_confirmation(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    with connect(db_path) as conn:
        conn.execute("INSERT INTO nodes (id, name, enabled, read_only) VALUES (1, 'edge-a', 1, 0)")
    registry.get_or_create_identity(
        telegram_user_id=75, chat_id=75, username="legacy-target", first_name=None, last_name=None
    )
    pending = registry.create_pending_application(75)

    def discover(value: str):
        if value.casefold() != "legacy-user":
            return ()
        return (
            ExistingRemoteBinding(
                node_id=1, node_name="edge-a", inbound_id=1, remote_client_id="legacy-id",
                remote_sub_id="legacy-sub", remote_email="legacy-user", enabled=True,
            ),
        )

    service = TelegramRegistrationService(
        registry, introduction_max_chars=700, primary_admin_id=100000001, discover_existing=discover
    )
    service.handle_update(_admin_callback(73, f"admin:existing:75:{pending.identity.row_version}:0"))
    candidate = service.handle_update(_admin_message(74, "legacy-user"))
    assert "Найден существующий пользователь" in candidate[0].text
    with connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0] == 0
    linked = service.handle_update(
        _admin_callback(75, f"admin:existing-discovered-confirm:75:{pending.identity.row_version}:0")
    )
    assert "привязана" in linked[0].text.lower()
    with connect(db_path) as conn:
        assert conn.execute("SELECT email_display, origin FROM customers").fetchone() == ("legacy-user", "existing")
        assert conn.execute("SELECT remote_client_id, remote_email FROM customer_node_bindings").fetchone() == ("legacy-id", "legacy-user")
        assert conn.execute("SELECT COUNT(*) FROM telegram_provisioning_jobs").fetchone()[0] == 0


def test_existing_remote_discovery_failure_offers_deferred_confirmation_without_registry_mutation(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    registry.get_or_create_identity(
        telegram_user_id=76, chat_id=76, username="legacy-target", first_name=None, last_name=None
    )
    pending = registry.create_pending_application(76)

    def unavailable(_value: str):
        raise ProvisioningRemoteError("remote client read is unavailable")

    service = TelegramRegistrationService(
        registry, introduction_max_chars=700, primary_admin_id=100000001, discover_existing=unavailable
    )
    service.handle_update(_admin_callback(76, f"admin:existing:76:{pending.identity.row_version}:0"))
    reply = service.handle_update(_admin_message(77, "existing-user"))

    assert "полного snapshot" in reply[0].text
    assert registry.get_admin_draft(100000001).value == "existing-user"
    with connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM customer_node_bindings").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM telegram_provisioning_jobs").fetchone()[0] == 0


def test_existing_remote_confirmation_failure_offers_deferred_confirmation_without_adopting(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    with connect(db_path) as conn:
        conn.execute("INSERT INTO nodes (id, name, enabled, read_only) VALUES (1, 'edge-a', 1, 0)")
    registry.get_or_create_identity(
        telegram_user_id=77, chat_id=77, username="legacy-target", first_name=None, last_name=None
    )
    pending = registry.create_pending_application(77)
    calls = 0

    def discover(_value: str):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ProvisioningRemoteError("remote client read is unavailable")
        return (
            ExistingRemoteBinding(
                node_id=1, node_name="edge-a", inbound_id=1, remote_client_id="legacy-id",
                remote_sub_id="legacy-sub", remote_email="existing-user", enabled=True,
            ),
        )

    service = TelegramRegistrationService(
        registry, introduction_max_chars=700, primary_admin_id=100000001, discover_existing=discover
    )
    service.handle_update(_admin_callback(78, f"admin:existing:77:{pending.identity.row_version}:0"))
    service.handle_update(_admin_message(79, "existing-user"))
    reply = service.handle_update(
        _admin_callback(80, f"admin:existing-discovered-confirm:77:{pending.identity.row_version}:0")
    )

    assert "полного snapshot" in reply[0].text
    assert registry.get_admin_draft(100000001).value == "existing-user"
    with connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM customer_node_bindings").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM telegram_provisioning_jobs").fetchone()[0] == 0


def test_delete_requires_typed_exact_email_before_final_confirmation(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(
        email_display="delete-user", origin="manual", email_source="admin", public_code="delete-user"
    )
    with connect(db_path) as conn:
        conn.execute("INSERT INTO nodes (id, name, enabled, read_only) VALUES (1, 'edge-a', 1, 0)")
        conn.execute(
            """
            INSERT INTO customer_node_bindings
                (customer_id, node_id, inbound_id, remote_client_id, remote_sub_id, remote_email,
                 source, management_state, desired_enabled, last_enabled)
            VALUES (?, 1, 1, 'remote-id', 'remote-sub', 'delete-user',
                    'admin_confirmed', 'confirmed', 1, 1)
            """,
            (customer_id,),
        )
    service = TelegramRegistrationService(registry, introduction_max_chars=700, primary_admin_id=100000001)

    prompt = service.handle_update(_admin_callback(80, f"admin:customer-delete:{customer_id}:1:0"))
    wrong = service.handle_update(_admin_message(81, "wrong-user"))
    with connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM telegram_customer_operations").fetchone()[0] == 0
    preview = service.handle_update(_admin_message(82, "delete-user"))
    queued = service.handle_update(_admin_callback(83, f"admin:customer-delete-confirm:{customer_id}:1:0"))

    assert "точный service username/email" in prompt[0].text
    assert "не совпало" in wrong[0].text
    assert "Будет затронуто нод: 1" in preview[0].text
    assert "поставлено в очередь" in queued[0].text


class _Sender:
    def __init__(self):
        self.messages: list[TelegramOutboundMessage] = []

    def send(self, message: TelegramOutboundMessage) -> int:
        self.messages.append(message)
        return len(self.messages)


class _EditFallbackSender(_Sender):
    def send(self, message: TelegramOutboundMessage) -> int:
        if message.edit_message_id is not None:
            raise TelegramMessageEditUnavailableError("message deleted")
        return super().send(message)


class _FailOnceSender(_Sender):
    def __init__(self):
        super().__init__()
        self.attempts = 0

    def send(self, message: TelegramOutboundMessage) -> int:
        self.attempts += 1
        if self.attempts == 1:
            raise OSError("Telegram temporarily unavailable")
        return super().send(message)


def test_webhook_requires_exact_suffix_and_secret_then_dispatches_private_update(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    sender = _Sender()
    settings = SimpleNamespace(
        enabled=True,
        bot_token="not-used-by-test-sender",
        webhook_path_suffix="private-path",
        webhook_secret="private-header-secret",
        introduction_max_chars=700,
    )
    app = FastAPI()
    app.include_router(build_telegram_webhook_router(telegram_settings=settings, db_path=db_path, sender=sender))
    client = TestClient(app)

    assert client.post("/telegram/webhook/wrong", json=_message(1, "/start")).status_code == 404
    assert client.post("/telegram/webhook/private-path", json=_message(1, "/start")).status_code == 403
    accepted = client.post(
        "/telegram/webhook/private-path",
        headers={"X-Telegram-Bot-Api-Secret-Token": "private-header-secret"},
        json=_message(1, "/start"),
    )

    assert accepted.status_code == 200
    assert accepted.json() == {"ok": True}
    assert len(sender.messages) == 2


def test_webhook_retries_a_durable_response_without_replaying_the_update(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    sender = _FailOnceSender()
    settings = SimpleNamespace(
        enabled=True,
        bot_token="not-used-by-test-sender",
        webhook_path_suffix="private-path",
        webhook_secret="private-header-secret",
        introduction_max_chars=700,
    )
    app = FastAPI()
    app.include_router(build_telegram_webhook_router(telegram_settings=settings, db_path=db_path, sender=sender))
    client = TestClient(app, raise_server_exceptions=False)
    headers = {"X-Telegram-Bot-Api-Secret-Token": "private-header-secret"}
    update = _message(91, "/start")

    assert client.post("/telegram/webhook/private-path", headers=headers, json=update).status_code == 500
    assert client.post("/telegram/webhook/private-path", headers=headers, json=update).status_code == 200
    assert client.post("/telegram/webhook/private-path", headers=headers, json=update).status_code == 200
    assert sender.attempts == 2
    assert len(sender.messages) == 1
    with connect(db_path) as conn:
        assert conn.execute(
            "SELECT status FROM telegram_update_responses WHERE update_id = 91"
        ).fetchall() == [("sent",)]


def test_crashed_inline_response_is_reclaimed_after_the_delivery_grace_period(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    service = TelegramRegistrationService(TelegramRegistry(db_path), introduction_max_chars=700)

    assert service.handle_update(_message(93, "/start"))
    assert service.handle_update(_message(93, "/start")) == []
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_update_responses "
            "SET created_at = datetime('now', '-2 minutes') WHERE update_id = 93"
        )

    recovered = service.handle_update(_message(93, "/start"))

    assert len(recovered) == 1
    assert recovered[0].update_response_update_id == 93


def test_update_response_storage_never_keeps_a_subscription_link_or_qr_payload(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    registry.claim_update(
        update_id=92,
        telegram_user_id=None,
        update_type="message",
        payload_digest="a" * 64,
    )
    service = TelegramRegistrationService(registry, introduction_max_chars=700)
    original = TelegramOutboundMessage(
        chat_id=42,
        text="Personal link: https://example.test/sub/sensitive-token",
        photo_png=b"png-bytes",
        subscription_delivery=TelegramSubscriptionDelivery(42, "digest"),
    )
    safe = service._retry_safe_message(original, "en")
    registry.store_update_responses(
        update_id=92,
        responses=[(safe.chat_id, safe.text, safe.reply_markup)],
    )

    with connect(db_path) as conn:
        stored = conn.execute(
            "SELECT text, reply_markup_json FROM telegram_update_responses WHERE update_id = 92"
        ).fetchone()
    assert stored is not None
    assert "sensitive-token" not in stored[0]
    assert stored[1] is None


def test_webhook_sender_receives_qr_as_a_photo_message(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    identity = registry.get_or_create_identity(
        telegram_user_id=42, chat_id=42, username="qr_user", first_name="QR", last_name=None
    )
    customer_id = registry.create_customer(
        email_display="qr_user", origin="telegram", email_source="telegram_username", public_code="qr-user"
    )
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = ?",
            (customer_id, identity.telegram_user_id),
        )
    sender = _Sender()
    settings = SimpleNamespace(
        enabled=True,
        bot_token="not-used-by-test-sender",
        webhook_path_suffix="private-path",
        webhook_secret="private-header-secret",
        introduction_max_chars=700,
        public_base_url="https://bot.example.test",
    )
    app = FastAPI()
    app.include_router(
        build_telegram_webhook_router(
            telegram_settings=settings,
            db_path=db_path,
            sender=sender,
            list_nodes=lambda: [{"id": 1, "name": "edge-a"}],
            get_links_filtered=lambda _nodes, _email, _protocol: ["vless://opaque-link"],
        )
    )
    client = TestClient(app)

    response = client.post(
        "/telegram/webhook/private-path",
        headers={"X-Telegram-Bot-Api-Secret-Token": "private-header-secret"},
        json={
            "update_id": 24,
            "callback_query": {
                "id": "webhook-qr",
                "from": {"id": 42, "first_name": "QR"},
                "message": {"chat": {"id": 42, "type": "private"}},
                "data": "subscription:qr",
            },
        },
    )

    assert response.status_code == 200
    assert sender.messages[0].photo_png is not None
    assert sender.messages[0].photo_png.startswith(b"\x89PNG\r\n\x1a\n")


def test_webhook_subscription_link_falls_back_to_a_new_message_if_the_current_card_was_deleted(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    identity = registry.get_or_create_identity(
        telegram_user_id=42, chat_id=42, username="webhook_repeat", first_name="Webhook", last_name=None
    )
    customer_id = registry.create_customer(
        email_display="webhook_repeat", origin="telegram", email_source="telegram_username", public_code="webhook-repeat"
    )
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = ?",
            (customer_id, identity.telegram_user_id),
        )
    sender = _EditFallbackSender()
    settings = SimpleNamespace(
        enabled=True,
        bot_token="not-used-by-test-sender",
        webhook_path_suffix="private-path",
        webhook_secret="private-header-secret",
        introduction_max_chars=700,
        public_base_url="https://bot.example.test",
    )
    app = FastAPI()
    app.include_router(
        build_telegram_webhook_router(
            telegram_settings=settings,
            db_path=db_path,
            sender=sender,
            list_nodes=lambda: [{"id": 1, "name": "edge-a"}],
            get_links_filtered=lambda _nodes, _email, _protocol: ["vless://opaque-link"],
        )
    )
    client = TestClient(app)
    headers = {"X-Telegram-Bot-Api-Secret-Token": "private-header-secret"}

    assert client.post("/telegram/webhook/private-path", headers=headers, json=_message(30, "/subscription")).status_code == 200
    assert client.post(
        "/telegram/webhook/private-path",
        headers=headers,
        json=_callback_with_message_id(31, "subscription:link", 401, text="Ссылка"),
    ).status_code == 200
    assert client.post(
        "/telegram/webhook/private-path",
        headers=headers,
        json=_callback_with_message_id(32, "subscription:link:primary", 401, text="Выбор ссылки"),
    ).status_code == 200

    visible = [message for message in sender.messages if not message.best_effort]
    assert len(visible) == 3
    assert visible[0].edit_message_id is None
    assert visible[1].edit_message_id is None
    assert "Для какого устройства нужна ссылка?" in visible[1].text
    assert "🔑 Ваша личная ссылка" in visible[2].text
    assert visible[2].edit_message_id is None


def test_webhook_admin_can_adopt_a_discovered_legacy_customer_without_remote_write(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    with connect(db_path) as conn:
        conn.execute("INSERT INTO nodes (id, name, enabled, read_only) VALUES (1, 'edge-a', 1, 0)")

    sender = _Sender()
    settings = SimpleNamespace(
        enabled=True,
        bot_token="not-used-by-test-sender",
        webhook_path_suffix="private-path",
        webhook_secret="private-header-secret",
        introduction_max_chars=700,
        primary_admin_id=100000001,
    )

    def discover(value: str):
        if value != "legacy-user":
            return ()
        return (
            ExistingRemoteBinding(
                node_id=1,
                node_name="edge-a",
                inbound_id=1,
                remote_client_id="legacy-client",
                remote_sub_id="legacy-sub",
                remote_email="legacy-user",
                enabled=True,
            ),
        )

    app = FastAPI()
    app.include_router(
        build_telegram_webhook_router(
            telegram_settings=settings,
            db_path=db_path,
            sender=sender,
            discover_existing=discover,
        )
    )
    client = TestClient(app)
    headers = {"X-Telegram-Bot-Api-Secret-Token": "private-header-secret"}

    assert client.post("/telegram/webhook/private-path", headers=headers, json=_message(1, "/start")).status_code == 200
    assert client.post(
        "/telegram/webhook/private-path", headers=headers, json=_message(2, "Хочу представиться")
    ).status_code == 200
    pending = TelegramRegistry(db_path).get_pending_application(42)
    assert client.post(
        "/telegram/webhook/private-path",
        headers=headers,
        json=_admin_callback(3, f"admin:existing:42:{pending.row_version}:0"),
    ).status_code == 200
    assert client.post(
        "/telegram/webhook/private-path", headers=headers, json=_admin_message(4, "legacy-user")
    ).status_code == 200
    assert client.post(
        "/telegram/webhook/private-path",
        headers=headers,
        json=_admin_callback(5, f"admin:existing-discovered-confirm:42:{pending.row_version}:0"),
    ).status_code == 200

    with connect(db_path) as conn:
        assert conn.execute("SELECT email_display, origin FROM customers").fetchone() == ("legacy-user", "existing")
        assert conn.execute("SELECT remote_client_id FROM customer_node_bindings").fetchone()[0] == "legacy-client"
        assert conn.execute("SELECT COUNT(*) FROM telegram_provisioning_jobs").fetchone()[0] == 0


class _WebhookAnswerSender(_Sender):
    def __init__(self):
        super().__init__()
        self.answers: list[str] = []

    def answer_callback_query(self, callback_query_id: str) -> None:
        self.answers.append(callback_query_id)


class _FailingWebhookAnswerSender(_Sender):
    def __init__(self):
        super().__init__()
        self.answers: list[str] = []

    def answer_callback_query(self, callback_query_id: str) -> None:
        self.answers.append(callback_query_id)
        raise OSError("Telegram network error in answerCallbackQuery")


def test_webhook_answers_callback_query_and_handles_failures_and_missing_method(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    identity = registry.get_or_create_identity(
        telegram_user_id=42, chat_id=42, username="wb_user", first_name="WB", last_name=None
    )
    customer_id = registry.create_customer(
        email_display="wb_user", origin="telegram", email_source="telegram_username", public_code="wb-user"
    )
    with connect(db_path) as conn:
        conn.execute(
            "UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = ?",
            (customer_id, identity.telegram_user_id),
        )
    settings = SimpleNamespace(
        enabled=True,
        bot_token="not-used-by-test-sender",
        webhook_path_suffix="private-path",
        webhook_secret="private-header-secret",
        introduction_max_chars=700,
        public_base_url="https://bot.example.test",
    )
    headers = {"X-Telegram-Bot-Api-Secret-Token": "private-header-secret"}

    # 1. Sender with answer_callback_query
    sender_answer = _WebhookAnswerSender()
    app1 = FastAPI()
    app1.include_router(build_telegram_webhook_router(telegram_settings=settings, db_path=db_path, sender=sender_answer))
    client1 = TestClient(app1)
    res1 = client1.post(
        "/telegram/webhook/private-path",
        headers=headers,
        json=_callback_with_message_id(71, "help", 101, text="Меню"),
    )
    assert res1.status_code == 200
    assert sender_answer.answers == ["callback-71"]
    assert len(sender_answer.messages) == 1

    # 2. Sender whose answer_callback_query raises an exception
    sender_failing = _FailingWebhookAnswerSender()
    app2 = FastAPI()
    app2.include_router(build_telegram_webhook_router(telegram_settings=settings, db_path=db_path, sender=sender_failing))
    client2 = TestClient(app2)
    res2 = client2.post(
        "/telegram/webhook/private-path",
        headers=headers,
        json=_callback_with_message_id(72, "help", 102, text="Меню"),
    )
    assert res2.status_code == 200
    assert sender_failing.answers == ["callback-72"]
    assert len(sender_failing.messages) == 2

    # 3. Sender without answer_callback_query method (standard _Sender)
    sender_plain = _Sender()
    assert not hasattr(sender_plain, "answer_callback_query")
    app3 = FastAPI()
    app3.include_router(build_telegram_webhook_router(telegram_settings=settings, db_path=db_path, sender=sender_plain))
    client3 = TestClient(app3)
    res3 = client3.post(
        "/telegram/webhook/private-path",
        headers=headers,
        json=_callback_with_message_id(73, "help", 103, text="Меню"),
    )
    assert res3.status_code == 200
    assert len([message for message in sender_plain.messages if not message.best_effort]) == 1


def test_interface_window_is_recorded_for_text_and_photo_deliveries(tmp_path):
    db_path = str(tmp_path / "window.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    registry.get_or_create_identity(telegram_user_id=42, chat_id=42, username="window", first_name="Window", last_name=None)
    service = TelegramRegistrationService(registry, introduction_max_chars=700)

    service.record_outbound_delivery(TelegramOutboundMessage(42, "card", window_user_id=42), 101)
    assert registry.get_interface_window(42) == (101, True)
    service.record_outbound_delivery(TelegramOutboundMessage(42, "", photo_png=b"png", window_user_id=42), 102)
    assert registry.get_interface_window(42) == (102, False)


def test_text_window_replacement_and_command_deletions_are_ordered(tmp_path):
    db_path = str(tmp_path / "window-flow.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    _approved_telegram_customer(registry, db_path, username="window_flow")
    service = TelegramRegistrationService(registry, introduction_max_chars=700)
    registry.set_interface_window(telegram_user_id=42, message_id=200, has_text=True)
    registry.begin_support_request(telegram_user_id=42, category="other")

    ordinary = service.handle_update(_message(1, "hello"))
    assert ordinary[0].edit_message_id == 200
    assert [m.delete_message_id for m in ordinary[1:]] == [1]
    assert all(m.best_effort for m in ordinary[1:])

    command = service.handle_update(_message(2, "/status"))
    assert command[0].edit_message_id is None
    assert [m.delete_message_id for m in command[1:]] == [200, 2]
    assert all(m.best_effort for m in command[1:])


def test_text_without_window_and_photo_window_use_new_message_and_cleanup(tmp_path):
    db_path = str(tmp_path / "window-fallback.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    _approved_telegram_customer(registry, db_path, username="window_fallback")
    service = TelegramRegistrationService(registry, introduction_max_chars=700)

    registry.begin_support_request(telegram_user_id=42, category="other")
    unknown = service.handle_update(_message(1, "hello"))
    assert unknown[0].edit_message_id is None
    assert [m.delete_message_id for m in unknown[1:]] == [1]

    registry.set_interface_window(telegram_user_id=42, message_id=300, has_text=False)
    with connect(db_path) as conn:
        conn.execute("UPDATE telegram_support_requests SET status = 'resolved'")
    registry.begin_support_request(telegram_user_id=42, category="other")
    photo = service.handle_update(_message(2, "hello again"))
    assert photo[0].edit_message_id is None
    assert [m.delete_message_id for m in photo[1:]] == [300, 2]


def test_callback_replaces_old_window_and_qr_delete_does_not_duplicate_ids(tmp_path):
    db_path = str(tmp_path / "callback-window.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    _approved_telegram_customer(registry, db_path, username="callback_window")
    service = TelegramRegistrationService(registry, introduction_max_chars=700)

    registry.set_interface_window(telegram_user_id=42, message_id=200, has_text=True)
    moved = service.handle_update(_callback_with_message_id(1, "help", 101, text="old card"))
    assert moved[0].edit_message_id == 101
    assert [m.delete_message_id for m in moved[1:]] == [200]

    registry.set_interface_window(telegram_user_id=42, message_id=101, has_text=True)
    same = service.handle_update(_callback_with_message_id(2, "help", 101, text="old card"))
    assert same[0].edit_message_id == 101
    assert not any(m.delete_message_id is not None for m in same[1:])

    registry.set_interface_window(telegram_user_id=42, message_id=200, has_text=False)
    qr = service.handle_update(_callback_with_message_id(3, "qr:delete", 101))
    assert qr[0].delete_message_id == 101
    assert {m.delete_message_id for m in qr[1:]} == {200, None}
    assert len([m for m in qr if m.delete_message_id == 101]) == 1


def test_invalid_user_text_is_kept_while_window_is_replaced(tmp_path):
    db_path = str(tmp_path / "invalid-text.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    _approved_telegram_customer(registry, db_path, username="invalid_text")
    service = TelegramRegistrationService(registry, introduction_max_chars=700)
    registry.set_interface_window(telegram_user_id=42, message_id=500, has_text=True)
    service.handle_update(_callback(1, "support:category:other"))

    invalid = service.handle_update(_message(2, "x" * 1001))
    assert invalid[0].keep_user_message
    assert invalid[0].edit_message_id is None
    assert [m.delete_message_id for m in invalid[1:]] == [500]
    assert 2 not in [m.delete_message_id for m in invalid]

    service.handle_update(_callback(3, "subscription:link:new"))
    device = registry.list_subscription_devices(42)[0]
    service.handle_update(_callback(4, f"subscription-device:rename:{device.device_id}"))
    registry.set_interface_window(telegram_user_id=42, message_id=600, has_text=True)
    rename_invalid = service.handle_update(_message(5, "y" * 300))
    assert rename_invalid[0].keep_user_message
    assert 5 not in [m.delete_message_id for m in rename_invalid]


def test_accepted_support_text_is_shown_in_confirmation(tmp_path):
    db_path = str(tmp_path / "support-preview.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    _approved_telegram_customer(registry, db_path, username="support_preview")
    service = TelegramRegistrationService(registry, introduction_max_chars=700)
    service.handle_update(_callback(1, "support:category:other"))
    text = "a" * 500
    response = service.handle_update(_message(2, text))[0]
    assert f"«{service._support_preview(text)}»" in response.text


def test_suppressed_response_does_not_delete_user_message_or_window(tmp_path):
    db_path = str(tmp_path / "suppressed.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    service = TelegramRegistrationService(registry, introduction_max_chars=700)
    service.handle_update(_message(1, "/start"))
    service.handle_update(_message(2, "intro"))
    from services.telegram_registry import AbuseNoopResult
    registry.record_unapproved_noop = lambda _user_id: AbuseNoopResult(
        auto_blocked=False, suppress_response=True, noop_count=11
    )
    assert service.handle_update(_message(3, "/start")) == []


def test_best_effort_deletions_are_excluded_from_retry_responses(tmp_path):
    db_path = str(tmp_path / "retry-window.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    _approved_telegram_customer(registry, db_path, username="retry_window")
    service = TelegramRegistrationService(registry, introduction_max_chars=700)
    registry.set_interface_window(telegram_user_id=42, message_id=800, has_text=True)
    first = service.handle_update(_message(1, "/status"))
    assert [m.update_response_index for m in first if not m.best_effort] == [0]
    assert all(m.update_response_index is None for m in first if m.best_effort)
    service.retry_update_response(first[0])
    repeated = service.handle_update(_message(1, "/status"))
    assert [m.update_response_index for m in repeated if not m.best_effort] == [0]

    # The retried message takes over the window, and the old window is cleaned up.
    assert [m.delete_message_id for m in repeated if m.best_effort] == [800]
    service.record_outbound_delivery(repeated[0], 900)
    assert registry.get_interface_window(42) == (900, True)


def test_outbound_message_for_another_chat_does_not_become_a_window(tmp_path):
    db_path = str(tmp_path / "other-chat.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    service = TelegramRegistrationService(registry, introduction_max_chars=700)
    update = _message(1, "hello")
    actor = (42, 42, update["message"]["from"], "hello", None, None, 1)
    messages = [TelegramOutboundMessage(99, "other chat")]
    assert service._apply_window(messages, update, actor, "ru") == messages


def test_notice_close_returns_only_best_effort_deletion(tmp_path):
    db_path = str(tmp_path / "notice-close.db")
    init_db(db_path)
    service = TelegramRegistrationService(TelegramRegistry(db_path), introduction_max_chars=700)
    response = service.handle_update(_callback_with_message_id(1, "notice:close", 901))
    assert len(response) == 1
    assert response[0].delete_message_id == 901
    assert response[0].best_effort
    assert response[0].text == ""


def test_notice_close_preserves_support_draft_for_followup_text(tmp_path):
    db_path = str(tmp_path / "notice-support.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    _approved_telegram_customer(registry, db_path, username="notice_support")
    service = TelegramRegistrationService(registry, introduction_max_chars=700)
    service.handle_update(_callback(1, "support:category:other"))
    service.handle_update(_callback_with_message_id(2, "notice:close", 902))
    preview = service.handle_update(_message(3, "После закрытия"))
    assert preview and "После закрытия" in preview[0].text
    assert registry.list_support_requests(status="open")


def test_notice_close_bypasses_block_and_unapproved_noop_accounting(tmp_path):
    db_path = str(tmp_path / "notice-access.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    service = TelegramRegistrationService(registry, introduction_max_chars=700)
    blocked = registry.get_or_create_identity(telegram_user_id=42, chat_id=42, username="blocked", first_name="Blocked", last_name=None)
    registry.block_identity(telegram_user_id=42, expected_identity_version=blocked.row_version, idempotency_key="block-notice", blocked_by="test")
    assert service.handle_update(_callback_with_message_id(1, "notice:close", 903))[0].delete_message_id == 903
    registry.get_or_create_identity(telegram_user_id=43, chat_id=43, username="unapproved", first_name="User", last_name=None)
    unapproved_update = _callback_with_message_id(2, "notice:close", 904)
    unapproved_update["callback_query"]["from"]["id"] = 43
    unapproved_update["callback_query"]["message"]["chat"]["id"] = 43
    assert service.handle_update(unapproved_update)[0].delete_message_id == 904
    with connect(db_path) as conn:
        assert conn.execute("SELECT consecutive_noop_count FROM telegram_abuse_state WHERE telegram_user_id = 43").fetchone() is None


def test_primary_admin_notice_close_preserves_admin_draft(tmp_path):
    db_path = str(tmp_path / "notice-admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(email_display="target", origin="telegram", email_source="telegram_username", public_code="target")
    registry.get_or_create_identity(telegram_user_id=42, chat_id=42, username="target", first_name="Target", last_name=None)
    with connect(db_path) as conn:
        conn.execute("UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = 42", (customer_id,))
    service = TelegramRegistrationService(registry, introduction_max_chars=700, primary_admin_id=100000001)
    service.handle_update(_admin_callback(1, f"admin:message:{customer_id}:0"))
    deleted = _admin_callback(2, "notice:close")
    deleted["callback_query"]["message"]["message_id"] = 905
    deleted = service.handle_update(deleted)
    assert deleted[0].best_effort
    preview = service.handle_update(_admin_message(3, "Черновик сохранился"))
    assert preview and "Черновик сохранился" in preview[0].text


def test_notice_close_does_not_change_interface_window(tmp_path):
    db_path = str(tmp_path / "notice-window.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    _approved_telegram_customer(registry, db_path, username="notice_window")
    registry.set_interface_window(telegram_user_id=42, message_id=777, has_text=True)
    service = TelegramRegistrationService(registry, introduction_max_chars=700)
    response = service.handle_update(_callback_with_message_id(1, "notice:close", 906))
    assert response[0].delete_message_id == 906
    assert registry.get_interface_window(42) == (777, True)


def test_subscription_url_fast_path_uses_local_safe_node_without_panel_calls(tmp_path):
    db_path = str(tmp_path / "fast-link.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    _approved_telegram_customer(registry, db_path, username="fast_link")
    registry.safe_subscription_node_ids = lambda _email: frozenset({1})
    registry.enabled_node_ids = lambda: frozenset({1})
    panel_calls = []
    service = TelegramRegistrationService(
        registry,
        introduction_max_chars=700,
        public_base_url="https://bot.example.test",
        list_nodes=lambda: panel_calls.append("list") or [],
        get_links_filtered=lambda *_args: panel_calls.append("links") or [],
    )

    url, unavailable = service._subscription_url(user_id=42, chat_id=42)

    assert url and unavailable is None
    assert panel_calls == []


def test_subscription_url_empty_safe_nodes_returns_link_preparing_without_panel_calls(tmp_path):
    db_path = str(tmp_path / "empty-safe-link.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    _approved_telegram_customer(registry, db_path, username="empty_safe")
    registry.safe_subscription_node_ids = lambda _email: frozenset()
    registry.enabled_node_ids = lambda: frozenset({1})
    panel_calls = []
    service = TelegramRegistrationService(
        registry,
        introduction_max_chars=700,
        public_base_url="https://bot.example.test",
        list_nodes=lambda: panel_calls.append("list") or [],
        get_links_filtered=lambda *_args: panel_calls.append("links") or [],
    )

    url, unavailable = service._subscription_url(user_id=42, chat_id=42)

    assert url is None
    assert unavailable is not None and "готов" in unavailable.text.lower()
    assert panel_calls == []


def test_subscription_url_safe_node_lookup_failure_returns_link_preparing_without_panel_calls(tmp_path):
    db_path = str(tmp_path / "safe-error-link.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    _approved_telegram_customer(registry, db_path, username="safe_error")

    def fail_safe_lookup(_email):
        raise RuntimeError("lookup failed")

    registry.safe_subscription_node_ids = fail_safe_lookup
    panel_calls = []
    service = TelegramRegistrationService(
        registry,
        introduction_max_chars=700,
        public_base_url="https://bot.example.test",
        list_nodes=lambda: panel_calls.append("list") or [],
        get_links_filtered=lambda *_args: panel_calls.append("links") or [],
    )

    url, unavailable = service._subscription_url(user_id=42, chat_id=42)

    assert url is None
    assert unavailable is not None and "готов" in unavailable.text.lower()
    assert panel_calls == []


def test_subscription_url_legacy_customer_with_local_binding_skips_panel_calls(tmp_path):
    db_path = str(tmp_path / "legacy-bound-link.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    customer_id = _approved_telegram_customer(registry, db_path, username="legacy_bound")
    with connect(db_path) as conn:
        conn.execute("INSERT INTO nodes (id, name, enabled, read_only) VALUES (1, 'edge-a', 1, 0)")
        conn.execute(
            """
            INSERT INTO customer_node_bindings
                (customer_id, node_id, inbound_id, remote_client_id, remote_sub_id, remote_email,
                 source, management_state, desired_enabled, last_enabled)
            VALUES (?, 1, 1, 'client-1', 'sub-1', 'legacy_bound',
                    'existing_bound', 'confirmed', 1, 1)
            """,
            (customer_id,),
        )
    registry.safe_subscription_node_ids = lambda _email: None
    panel_calls = []
    service = TelegramRegistrationService(
        registry,
        introduction_max_chars=700,
        public_base_url="https://bot.example.test",
        list_nodes=lambda: panel_calls.append("list") or [],
        get_links_filtered=lambda *_args: panel_calls.append("links") or [],
    )

    url, unavailable = service._subscription_url(user_id=42, chat_id=42)

    assert url and unavailable is None
    assert panel_calls == []


def test_subscription_url_legacy_customer_without_binding_uses_panels(tmp_path):
    db_path = str(tmp_path / "legacy-unbound-link.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    _approved_telegram_customer(registry, db_path, username="legacy_unbound")
    registry.safe_subscription_node_ids = lambda _email: None
    panel_calls = []
    service = TelegramRegistrationService(
        registry,
        introduction_max_chars=700,
        public_base_url="https://bot.example.test",
        list_nodes=lambda: panel_calls.append("list") or [{"id": 1}],
        get_links_filtered=lambda *_args: panel_calls.append("links") or ["vless://opaque-link"],
    )

    url, unavailable = service._subscription_url(user_id=42, chat_id=42)

    assert url and unavailable is None
    assert panel_calls == ["list", "links"]


def test_broadcast_album_composition_and_preview(tmp_path):
    db_path = str(tmp_path / "album.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    service = TelegramRegistrationService(registry, introduction_max_chars=700, primary_admin_id=100000001)
    service.handle_update(_admin_callback(500, "admin:broadcast:new"))
    registry.set_interface_window(telegram_user_id=100000001, message_id=123, has_text=True)

    def photo(update_id, file_id, group=None, caption=None):
        update = _admin_message(update_id, "")
        message = update["message"]
        message.pop("text")
        message["photo"] = [{"file_id": "small"}, {"file_id": file_id}]
        if group:
            message["media_group_id"] = group
        if caption:
            message["caption"] = caption
        return service.handle_update(update)

    for i in range(3):
        result = photo(501 + i, f"photo-{i}", "album", "Announcement" if i == 1 else None)
        assert result[0].edit_message_id == 123
    draft = registry.get_admin_message_draft(100000001)
    assert draft.photo_file_ids == ("photo-0", "photo-1", "photo-2")
    assert draft.body == "Announcement"
    preview = service.handle_update(_admin_callback(504, "admin:broadcast-preview"))
    assert preview[0].photo_file_ids == draft.photo_file_ids
    assert "Картинок: 3" in preview[1].text
    service.retry_update_response(preview[0])
    repeated = service.handle_update(_admin_callback(504, "admin:broadcast-preview"))
    assert repeated[0].photo_file_ids == draft.photo_file_ids
    photo(505, "replacement")
    assert registry.get_admin_message_draft(100000001).photo_file_ids == ("replacement",)
    for i in range(11):
        result = photo(506 + i, f"new-{i}", "new-group")
    assert len(registry.get_admin_message_draft(100000001).photo_file_ids) == 10
    assert "10 картинок" in result[0].text
    before = registry.get_admin_message_draft(100000001)
    rejected = service.handle_update(_admin_message(520, "x" * 1025))
    assert "до 1024 символов" in rejected[0].text
    doc = _admin_message(521, "")
    doc["message"]["document"] = {"file_id": "document"}
    assert "как фото" in service.handle_update(doc)[0].text
    assert registry.get_admin_message_draft(100000001) == before
    service.handle_update(_admin_callback(522, "admin:broadcast:new"))
    photo(523, "bare")
    draft = registry.get_admin_message_draft(100000001)
    assert draft.body is None and draft.photo_file_ids == ("bare",)
    result = service.handle_update(_admin_message(524, "Separate text"))
    draft = registry.get_admin_message_draft(100000001)
    assert draft.body == "Separate text" and draft.photo_file_ids == ("bare",)
    assert any(button["callback_data"] == "admin:broadcast-confirm"
               for row in result[0].reply_markup["inline_keyboard"] for button in row)


def _broadcast_photo_update(update_id, file_id, *, group=None, caption=None, admin=True):
    update = _admin_message(update_id, "") if admin else _message(update_id, "")
    message = update["message"]
    message.pop("text")
    message["photo"] = [{"file_id": "small"}, {"file_id": file_id}]
    if group is not None:
        message["media_group_id"] = group
    if caption is not None:
        message["caption"] = caption
    return update


def _broadcast_photo_setup(tmp_path):
    db_path = str(tmp_path / "broadcast-acceptance.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    service = TelegramRegistrationService(registry, introduction_max_chars=700, primary_admin_id=100000001)
    service.handle_update(_admin_callback(1, "admin:broadcast:new"))
    registry.set_interface_window(telegram_user_id=100000001, message_id=123, has_text=True)
    return registry, service


def test_broadcast_document_is_rejected_without_changing_draft(tmp_path):
    registry, service = _broadcast_photo_setup(tmp_path)
    service.handle_update(_broadcast_photo_update(2, "saved", caption="News"))
    before = registry.get_admin_message_draft(100000001)
    update = _admin_message(3, "")
    update["message"].pop("text")
    update["message"]["document"] = {"file_id": "file", "mime_type": "image/jpeg"}
    response = service.handle_update(update)
    assert "Отправьте картинку как фото, а не файлом." in response[0].text
    assert registry.get_admin_message_draft(100000001) == before


def test_broadcast_long_separate_text_preserves_photo_draft(tmp_path):
    registry, service = _broadcast_photo_setup(tmp_path)
    service.handle_update(_broadcast_photo_update(2, "saved", caption="News"))
    before = registry.get_admin_message_draft(100000001)
    response = service.handle_update(_admin_message(3, "x" * 1025))
    assert "С картинками текст может быть до 1024 символов. Сократите его и отправьте ещё раз." in response[0].text
    assert registry.get_admin_message_draft(100000001) == before


def test_broadcast_photos_then_separate_text_enables_launch(tmp_path):
    registry, service = _broadcast_photo_setup(tmp_path)
    response = service.handle_update(_broadcast_photo_update(2, "first", group="album"))
    response = service.handle_update(_broadcast_photo_update(3, "second", group="album"))
    assert all(button["text"] != "✓ Запустить рассылку" for row in response[0].reply_markup["inline_keyboard"] for button in row)
    response = service.handle_update(_admin_message(4, "News"))
    draft = registry.get_admin_message_draft(100000001)
    assert draft.body == "News" and draft.photo_file_ids == ("first", "second")
    assert any(button["text"] == "✓ Запустить рассылку" for row in response[0].reply_markup["inline_keyboard"] for button in row)


def test_broadcast_single_photo_replaces_album(tmp_path):
    registry, service = _broadcast_photo_setup(tmp_path)
    service.handle_update(_broadcast_photo_update(2, "first", group="album", caption="News"))
    service.handle_update(_broadcast_photo_update(3, "second", group="album"))
    service.handle_update(_broadcast_photo_update(4, "replacement"))
    draft = registry.get_admin_message_draft(100000001)
    assert draft.photo_file_ids == ("replacement",) and draft.body == "News"
    assert draft.media_group_id is None


def test_photos_outside_broadcast_keep_direct_draft_and_user_response(tmp_path):
    db_path = str(tmp_path / "direct-photo.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    customer_id = _approved_telegram_customer(registry, db_path)
    service = TelegramRegistrationService(registry, introduction_max_chars=700, primary_admin_id=100000001)
    service.handle_update(_admin_callback(1, f"admin:message:{customer_id}:0"))
    direct_response = service.handle_update(_broadcast_photo_update(2, "admin-photo"))
    before = registry.get_admin_message_draft(100000001)
    assert before.mode == "direct" and before.photo_file_ids == ("admin-photo",)
    assert "Картинок: 1" in direct_response[0].text
    user_response = service.handle_update(_broadcast_photo_update(3, "user-photo", admin=False))
    assert registry.get_admin_message_draft(42) is None
    assert registry.get_admin_message_draft(100000001) == before
    user_baseline = service.handle_update(_message(5, ""))
    assert [(m.text, m.reply_markup) for m in user_response] == [(m.text, m.reply_markup) for m in user_baseline]


def test_broadcast_each_album_photo_returns_one_window_message(tmp_path):
    registry, service = _broadcast_photo_setup(tmp_path)
    for i in range(3):
        response = service.handle_update(_broadcast_photo_update(2 + i, f"photo-{i}", group="album", caption="News" if i == 1 else None))
        windows = [message for message in response if message.delete_message_id is None]
        assert len(windows) == 1
        assert windows[0].edit_message_id == 123
        assert windows[0].window_user_id == 100000001
        assert windows[0].photo_file_ids is None
        assert all(message.delete_message_id == 2 + i for message in response if message.delete_message_id is not None)
    assert registry.get_admin_message_draft(100000001).photo_file_ids == ("photo-0", "photo-1", "photo-2")



def _direct_photo_setup(tmp_path):
    db_path = str(tmp_path / "direct-acceptance.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    customer_id = _approved_telegram_customer(registry, db_path)
    service = TelegramRegistrationService(registry, introduction_max_chars=700, primary_admin_id=100000001)
    service.handle_update(_admin_callback(1, f"admin:message:{customer_id}:0"))
    registry.set_interface_window(telegram_user_id=100000001, message_id=123, has_text=True)
    return db_path, registry, service, customer_id


def _direct_transport(db_path):
    import json
    from services.telegram_outbox import TelegramApiOutboxPort, TelegramOutboxWorker

    class Transport:
        status = 200
        def __init__(self):
            self.requests = []
        def open(self, request, *, timeout):
            self.requests.append(request)
            return self
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass

    transport = Transport()
    worker = TelegramOutboxWorker(db_path=db_path, primary_admin_id=100000001,
        port=TelegramApiOutboxPort("token", transport=transport), worker_id="direct-test")
    assert worker.run_once().outcome == "sent"
    request = transport.requests[0]
    return request.full_url, json.loads(request.data)


def test_direct_album_each_photo_updates_window_and_preview_sends_album(tmp_path):
    import json
    from services.telegram_delivery import TelegramApiSender

    _, registry, service, _ = _direct_photo_setup(tmp_path)
    for i in range(3):
        response = service.handle_update(_broadcast_photo_update(2 + i, f"photo-{i}", group="group", caption="News" if i == 0 else None))
        windows = [m for m in response if m.delete_message_id is None]
        assert len(windows) == 1 and windows[0].edit_message_id == 123
    draft = registry.get_admin_message_draft(100000001)
    assert draft.photo_file_ids == ("photo-0", "photo-1", "photo-2")
    preview = service.handle_update(_admin_callback(5, "admin:message-preview"))
    assert preview[0].photo_file_ids == draft.photo_file_ids and "Картинок: 3" in preview[1].text

    class Transport:
        def open(self, request, *, timeout):
            self.request = request
            return self
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def read(self):
            return json.dumps({"ok": True, "result": [{"message_id": 1}]}).encode()
        status = 200
    transport = Transport()
    TelegramApiSender("token", transport=transport).send(preview[0])
    assert transport.request.full_url.endswith("/sendMediaGroup")
    assert json.loads(transport.request.data)["media"][0]["caption"] == "News"


def test_direct_single_photo_confirm_and_delivery(tmp_path):
    import json
    db_path, _, service, _ = _direct_photo_setup(tmp_path)
    service.handle_update(_broadcast_photo_update(2, "photo", caption="News"))
    service.handle_update(_admin_callback(3, "admin:message-confirm"))
    with connect(db_path) as conn:
        payload = json.loads(conn.execute("SELECT payload_json FROM telegram_outbox WHERE event_type = 'admin_direct_message'").fetchone()[0])
    assert payload == {"body": "News", "photo_file_ids": ["photo"]}
    url, payload = _direct_transport(db_path)
    assert url.endswith("/sendPhoto") and payload["photo"] == "photo" and payload["caption"] == "News"


def test_direct_album_delivery_caption_on_first_photo(tmp_path):
    db_path, _, service, _ = _direct_photo_setup(tmp_path)
    for i in range(3):
        service.handle_update(_broadcast_photo_update(2 + i, f"photo-{i}", group="group", caption="News" if i == 0 else None))
    service.handle_update(_admin_callback(5, "admin:message-confirm"))
    url, payload = _direct_transport(db_path)
    assert url.endswith("/sendMediaGroup")
    assert payload["media"] == [{"type": "photo", "media": "photo-0", "caption": "News"},
                                {"type": "photo", "media": "photo-1"}, {"type": "photo", "media": "photo-2"}]


def test_direct_photos_then_separate_text_enables_send(tmp_path):
    _, registry, service, _ = _direct_photo_setup(tmp_path)
    response = service.handle_update(_broadcast_photo_update(2, "photo", group="group"))
    assert all(b["callback_data"] != "admin:message-confirm" for row in response[0].reply_markup["inline_keyboard"] for b in row)
    response = service.handle_update(_admin_message(3, "News"))
    assert registry.get_admin_message_draft(100000001).photo_file_ids == ("photo",)
    assert any(b["callback_data"] == "admin:message-confirm" for row in response[0].reply_markup["inline_keyboard"] for b in row)


def test_direct_long_text_and_document_leave_draft_unchanged(tmp_path):
    _, registry, service, _ = _direct_photo_setup(tmp_path)
    service.handle_update(_broadcast_photo_update(2, "photo", caption="News"))
    before = registry.get_admin_message_draft(100000001)
    assert "до 1024 символов" in service.handle_update(_admin_message(3, "x" * 1025))[0].text
    doc = _admin_message(4, "")
    doc["message"]["document"] = {"file_id": "document"}
    assert "как фото" in service.handle_update(doc)[0].text
    assert registry.get_admin_message_draft(100000001) == before


def test_direct_text_and_legacy_event_use_send_message(tmp_path):
    db_path, _, service, _ = _direct_photo_setup(tmp_path)
    service.handle_update(_admin_message(2, "News"))
    service.handle_update(_admin_callback(3, "admin:message-confirm"))
    url, payload = _direct_transport(db_path)
    assert url.endswith("/sendMessage") and payload["text"] == "News"
    with connect(db_path) as conn:
        conn.execute("INSERT INTO telegram_outbox (event_type, entity_id, dedupe_key, payload_json) VALUES (?, ?, ?, ?)",
                     ("admin_direct_message", "42", "legacy", '{"body":"Legacy"}'))
    url, payload = _direct_transport(db_path)
    assert url.endswith("/sendMessage") and payload["text"] == "Legacy"


def test_direct_and_broadcast_drafts_do_not_share_photos(tmp_path):
    _, registry, service, customer_id = _direct_photo_setup(tmp_path)
    service.handle_update(_broadcast_photo_update(2, "direct"))
    service.handle_update(_admin_callback(3, "admin:broadcast:new"))
    assert registry.get_admin_message_draft(100000001).photo_file_ids is None
    service.handle_update(_broadcast_photo_update(4, "broadcast"))
    service.handle_update(_admin_callback(5, f"admin:message:{customer_id}:0"))
    assert registry.get_admin_message_draft(100000001).photo_file_ids is None


def test_admin_issues_excludes_cancelled_jobs_with_failed_attempts(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(email_display="test-user", origin="manual", email_source="admin", public_code="test-user")
    with connect(db_path) as conn:
        conn.execute("INSERT INTO nodes (id, name) VALUES (1, 'test-node')")
        for status in ("cancelled", "partial"):
            cursor = conn.execute("INSERT INTO telegram_provisioning_jobs (customer_id, trigger, idempotency_key, status, policy_snapshot_digest, created_by) VALUES (?, 'approve_new', ?, ?, 'snapshot', 'test')", (customer_id, status, status))
            conn.execute("INSERT INTO telegram_provisioning_attempts (job_id, node_id, status, desired_client_id, desired_sub_id, policy_version) VALUES (?, 1, 'failed', 'client', 'sub', 1)", (cursor.lastrowid,))
    service = TelegramRegistrationService(registry, introduction_max_chars=700, primary_admin_id=100000001)
    message = service.handle_update(_admin_callback(301, "admin:issues"))[0]
    assert "#2" in message.text
    assert "#1" not in message.text


def test_admin_node_errors_are_explained_and_logged(tmp_path, monkeypatch, caplog):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(email_display="test-user", origin="manual", email_source="admin", public_code="test-user")
    service = TelegramRegistrationService(registry, introduction_max_chars=700, primary_admin_id=100000001)
    def reject(**kwargs):
        raise LifecycleUnavailableError(reject.reason)
    monkeypatch.setattr(registry, "preview_customer_node_operation", reject)
    reject.reason = "this node already has an active operation"
    first = service.handle_update(_admin_callback(302, f"admin:cn:{customer_id}:1:suspend:1:0"))[0]
    reject.reason = "node binding has no exact confirmed remote target"
    second = service.handle_update(_admin_callback(303, f"admin:cn:{customer_id}:1:suspend:1:0"))[0]
    assert "уже идёт операция" in first.text
    assert "Сверку записей" in second.text
    assert "active operation" in caplog.text and "confirmed remote target" in caplog.text
    assert "admin:cn" in caplog.text and "100000001" not in caplog.text


def test_admin_customer_repair_button_reports_fixed_and_remaining(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    customer_id = _approved_telegram_customer(registry, db_path)
    with connect(db_path) as conn:
        conn.execute("UPDATE telegram_identities SET remote_snapshot_ready = 0")
        conn.execute("INSERT INTO nodes (id, name) VALUES (1, 'node-one'), (2, 'node-two')")
        conn.execute("""INSERT INTO customer_node_bindings
            (customer_id, node_id, remote_email, source, management_state, desired_enabled)
            VALUES (?, 1, 'setup_user', 'bot_provisioned', 'confirmed', 1),
                   (?, 2, 'setup_user', 'bot_provisioned', 'missing', 1)""", (customer_id, customer_id))
    service = TelegramRegistrationService(registry, introduction_max_chars=700, primary_admin_id=100000001)
    card = service.handle_update(_admin_callback(900, f"admin:customer:{customer_id}:0"))[0]
    button = next(button for row in card.reply_markup["inline_keyboard"] for button in row if button["text"] == "🔧 Починить")
    assert len(button["callback_data"].encode()) <= 64
    result = service.handle_update(_admin_callback(901, button["callback_data"]))[0]
    assert "Первичная настройка отмечена завершённой" in result.text
    assert "node-two" in result.text and "запустите сверку" not in result.text


@pytest.mark.parametrize("callback", [
    "admin:cn:1:1:add:1:0", "admin:cn:1:1:suspend:1:0",
    "admin:cn-confirm:1:1:suspend:1:0", "admin:customer-delete:1:1:0",
    "admin:customer-op:1:1:suspend:0", "admin:customer-op-confirm:1:1:suspend:0",
])
def test_stale_customer_card_does_not_queue_operation(tmp_path, monkeypatch, callback):
    db_path = str(tmp_path / "stale.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(email_display="test-user", origin="manual", email_source="admin", public_code="test-user")
    assert customer_id == 1
    with connect(db_path) as conn:
        conn.execute("UPDATE customers SET row_version = 2 WHERE id = 1")
    monkeypatch.setattr(registry, "preview_customer_operation", lambda **kwargs: SimpleNamespace(expected_customer_version=2))
    service = TelegramRegistrationService(registry, introduction_max_chars=700, primary_admin_id=100000001)
    result = service._handle_admin(user_id=100000001, chat_id=100000001, update_id=1, text=None, callback_data=callback)
    assert result[0].text == "\u041a\u0430\u0440\u0442\u043e\u0447\u043a\u0430 \u0443\u0441\u0442\u0430\u0440\u0435\u043b\u0430, \u043e\u0442\u043a\u0440\u043e\u0439\u0442\u0435 \u0437\u0430\u043d\u043e\u0432\u043e."
    with connect(db_path) as conn:
        assert conn.execute("SELECT row_version FROM customers WHERE id = 1").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM telegram_customer_operations").fetchone()[0] == 0


def test_admin_forget_button_removes_missing_bindings(tmp_path):
    db_path = str(tmp_path / "admin.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    customer_id = _approved_telegram_customer(registry, db_path)
    with connect(db_path) as conn:
        conn.execute("INSERT INTO nodes (id, name) VALUES (1, 'node-one'), (2, 'node-two')")
        conn.execute("""INSERT INTO customer_node_bindings
            (customer_id, node_id, remote_email, source, management_state, desired_enabled)
            VALUES (?, 1, 'setup_user', 'bot_provisioned', 'confirmed', 1),
                   (?, 2, 'setup_user', 'bot_provisioned', 'missing', 1)""", (customer_id, customer_id))
    service = TelegramRegistrationService(registry, introduction_max_chars=700, primary_admin_id=100000001)
    card = service.handle_update(_admin_callback(900, f"admin:customer:{customer_id}:0"))[0]
    repair = next(b for row in card.reply_markup["inline_keyboard"] for b in row if b["text"] == "🔧 Починить")
    result = service.handle_update(_admin_callback(901, repair["callback_data"]))[0]
    forget = next(b for row in result.reply_markup["inline_keyboard"] for b in row if "Забыть" in b["text"])
    assert len(forget["callback_data"].encode()) <= 64
    done = service.handle_update(_admin_callback(902, forget["callback_data"]))[0]
    assert "node-two" in done.text
    with connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM customer_node_bindings WHERE management_state = 'missing'").fetchone()[0] == 0


@pytest.mark.parametrize("bulk,notify", [(False, True), (False, False), (True, True), (True, False)])
def test_admin_node_add_notification_choices(tmp_path, bulk, notify):
    db_path = str(tmp_path / "notify.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(email_display="notify-user", origin="telegram", email_source="telegram_username", public_code="notify-user")
    registry.get_or_create_identity(telegram_user_id=42, chat_id=42, username="notify_user", first_name=None, last_name=None)
    with connect(db_path) as conn:
        conn.execute("UPDATE telegram_identities SET customer_id = ?, access_status = 'approved' WHERE telegram_user_id = 42", (customer_id,))
        conn.execute("INSERT INTO nodes (id, name, enabled, read_only) VALUES (1, 'edge-a', 1, 0)")
        conn.execute("INSERT INTO telegram_node_policies (node_id, provisioning_enabled) VALUES (1, 1)")
    service = TelegramRegistrationService(registry, introduction_max_chars=700, primary_admin_id=100000001)
    callback = "admin:node-bulk:add_all:1:0" if bulk else f"admin:cn:{customer_id}:1:add:1:0"
    message = service.handle_update(_admin_callback(801, callback))[0]
    buttons = [button for row in message.reply_markup["inline_keyboard"] for button in row]
    assert len(buttons) == 3
    assert all(len(button["callback_data"].encode()) <= 64 for button in buttons)
    selected = buttons[0 if notify else 1]["callback_data"]
    service.handle_update(_admin_callback(802, selected))
    with connect(db_path) as conn:
        assert conn.execute("SELECT notify_user FROM telegram_provisioning_jobs").fetchone()[0] == int(notify)


def test_admin_customer_card_marks_node_unavailable_during_linking(tmp_path, monkeypatch):
    db_path = str(tmp_path / "card.db")
    init_db(db_path)
    registry = TelegramRegistry(db_path)
    customer_id = registry.create_customer(email_display="card", origin="manual", email_source="admin", public_code="card")
    monkeypatch.setattr(registry, "customer_node_matrix", lambda _: [
        SimpleNamespace(node_id=1, node_name="blocked", state="available_to_add", add_blocked_reason="node_unreachable"),
        SimpleNamespace(node_id=2, node_name="available", state="available_to_add", add_blocked_reason=None),
    ])
    service = TelegramRegistrationService(registry, introduction_max_chars=700, primary_admin_id=100000001)
    card = service._admin_customer_message(100000001, customer_id, 0)
    assert "⚠ blocked" in card.text
    assert "+ available" in card.text
    assert any(button["text"] == "+ blocked" for row in card.reply_markup["inline_keyboard"] for button in row)
