"""Neutral pre-approval Telegram conversation without transport side effects."""

from __future__ import annotations

import hashlib
import html
import json
import logging
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Callable

from services.subscription_tokens import ensure_tokens, regenerate_token, regenerate_tokens
from services.telegram_access import resolve_effective_access
from services.telegram_qr import TelegramQrError, build_subscription_qr_png
from services.telegram_traffic import TelegramTrafficService
from services.telegram_registry import (
    DiscoveredExistingBinding,
    IdempotencyConflictError,
    LifecycleUnavailableError,
    NodePolicyUnavailableError,
    TelegramRegistry,
    TelegramGuestSubscriptionLink,
    TelegramRegistryError,
    VersionConflictError,
)
from services.telegram_provisioning import ExistingRemoteBinding, ProvisioningRemoteError
from services.telegram_locale import button, normalize_telegram_locale, support_category, tr


logger = logging.getLogger(__name__)


def _admin_error_message(exc: Exception) -> str:
    reason = str(exc).lower()
    if isinstance(exc, VersionConflictError):
        return "Карточка устарела, откройте заново."
    if isinstance(exc, NodePolicyUnavailableError):
        return "Нода не подключена к боту или недоступна."
    if "active operation" in reason or "in-flight remote operation" in reason or "already being added" in reason:
        return "На этой ноде уже идёт операция. Дождитесь её завершения."
    if "not assigned to this node" in reason:
        return "Клиент не назначен на эту ноду."
    if "confirmed remote target" in reason:
        return "Привязка не подтверждена или клиента нет на панели. Запустите «Сверку записей» в админке."
    if "already suspended on this node" in reason:
        return "Клиент уже приостановлен на этой ноде."
    if "not suspended by a node operation" in reason:
        return "Клиент не приостановлен на этой ноде."
    if "remote snapshot" in reason:
        return "Первичная сверка клиента не завершена."
    return "Команда не выполнена: данные устарели или нода не готова."


@dataclass(frozen=True)
class TelegramSubscriptionDelivery:
    """Non-secret receipt data for an interactive subscription message."""

    telegram_user_id: int
    token_digest: str


@dataclass(frozen=True)
class TelegramOutboundMessage:
    chat_id: int
    text: str
    reply_markup: dict[str, Any] | None = None
    parse_mode: str | None = None
    photo_file_ids: tuple[str, ...] | None = None
    photo_png: bytes | None = None
    photo_filename: str | None = None
    edit_message_id: int | None = None
    delete_message_id: int | None = None
    window_user_id: int | None = None
    keep_user_message: bool = False
    best_effort: bool = False
    keep_source_message: bool = False
    subscription_delivery: TelegramSubscriptionDelivery | None = None
    update_response_update_id: int | None = None
    update_response_index: int | None = None


def _private_actor(
    update: dict[str, Any],
) -> tuple[int, int, dict[str, Any], str | None, str | None, str | None, int | None] | None:
    """Return trusted transport fields only for a private Telegram chat."""

    message = update.get("message")
    callback = update.get("callback_query")
    payload = message if isinstance(message, dict) else callback if isinstance(callback, dict) else None
    if not isinstance(payload, dict):
        return None
    sender = payload.get("from")
    callback_message = payload.get("message") if isinstance(payload.get("message"), dict) else None
    chat = payload.get("chat") if isinstance(payload.get("chat"), dict) else callback_message.get("chat") if callback_message else None
    if not isinstance(sender, dict) or not isinstance(chat, dict) or chat.get("type") != "private":
        return None
    user_id = sender.get("id")
    chat_id = chat.get("id")
    if isinstance(user_id, bool) or isinstance(chat_id, bool) or not isinstance(user_id, int) or not isinstance(chat_id, int):
        return None
    text = message.get("text") if isinstance(message, dict) and isinstance(message.get("text"), str) else None
    callback_data = callback.get("data") if isinstance(callback, dict) and isinstance(callback.get("data"), str) else None
    contact = message.get("contact") if isinstance(message, dict) and isinstance(message.get("contact"), dict) else None
    phone_number = (
        contact.get("phone_number")
        if contact and contact.get("user_id") == user_id and isinstance(contact.get("phone_number"), str)
        else None
    )
    source_message = callback_message if callback_message is not None else message
    source_message_id = source_message.get("message_id") if isinstance(source_message, dict) else None
    if isinstance(source_message_id, bool) or not isinstance(source_message_id, int) or source_message_id <= 0:
        source_message_id = None
    return user_id, chat_id, sender, text, callback_data, phone_number, source_message_id


class TelegramRegistrationService:
    """Handles first contact without exposing technical service details."""

    _SETUP_APPLICATIONS: dict[str, tuple[tuple[str, str], ...]] = {
        "android": (
            ("V2RayNG", "https://github.com/2dust/v2rayNG/releases/latest"),
            ("sing-box", "https://sing-box.sagernet.org/clients/"),
            ("V2RayTun", "https://v2raytun.com/"),
            ("NPV Tunnel", "https://play.google.com/store/apps/details?id=com.napsternetlabs.napsternetv"),
            ("Happ", "https://happ.info/"),
            ("Incy", "https://github.com/INCY-DEV/incy-platforms/releases/latest"),
        ),
        "ios": (
            ("Shadowrocket", "https://apps.apple.com/us/app/shadowrocket/id932747118"),
            ("V2Box", "https://apps.apple.com/us/app/v2box-v2ray-client/id6446814690"),
            ("Streisand", "https://apps.apple.com/us/app/streisand/id6450534064"),
            ("V2RayTun", "https://apps.apple.com/en/app/v2raytun/id6476628951"),
            ("NPV Tunnel", "https://apps.apple.com/us/app/npv-tunnel/id1629465476"),
            ("Happ", "https://happ.info/"),
            ("Incy", "https://apps.apple.com/us/app/incy/id6756943388"),
        ),
        "desktop": (
            ("V2RayN", "https://github.com/2dust/v2rayN/releases/latest"),
            ("Happ", "https://happ.info/"),
            ("PrizrakBox", "https://docs.prizrak.app/install/"),
            ("Incy", "https://github.com/INCY-DEV/incy-platforms/releases/latest"),
        ),
    }
    _SUPPORT_CATEGORIES = ("link", "connection", "device", "directions", "other")

    def __init__(
        self,
        registry: TelegramRegistry,
        *,
        introduction_max_chars: int,
        public_base_url: str = "",
        list_nodes: Callable[[], list[dict[str, Any]]] | None = None,
        get_links_filtered: Callable[[list[dict[str, Any]], str, str | None], list[str]] | None = None,
        primary_admin_id: int | None = None,
        get_cached_inbound_options: Callable[[list[dict[str, Any]]], list[dict[str, Any]]] | None = None,
        traffic_projection_loader: Callable[[], dict[str, Any]] | None = None,
        discover_existing: Callable[[str], tuple[ExistingRemoteBinding, ...]] | None = None,
        customer_active_icon_custom_emoji_id: str = "",
        customer_inactive_icon_custom_emoji_id: str = "",
    ):
        self._registry = registry
        self._introduction_max_chars = introduction_max_chars
        self._public_base_url = public_base_url.rstrip("/")
        self._list_nodes = list_nodes
        self._get_links_filtered = get_links_filtered
        self._primary_admin_id = primary_admin_id
        self._get_cached_inbound_options = get_cached_inbound_options
        self._traffic = TelegramTrafficService(registry, traffic_projection_loader)
        self._discover_existing = discover_existing
        self._customer_active_icon_custom_emoji_id = customer_active_icon_custom_emoji_id.strip()
        self._customer_inactive_icon_custom_emoji_id = customer_inactive_icon_custom_emoji_id.strip()

    @staticmethod
    def _format_bytes(value: int, locale: str = "ru") -> str:
        units = ("B", "KB", "MB", "GB", "TB") if locale == "en" else ("Б", "КБ", "МБ", "ГБ", "ТБ")
        amount = float(max(0, value))
        unit = 0
        while amount >= 1024 and unit < len(units) - 1:
            amount /= 1024
            unit += 1
        return f"{amount:.1f} {units[unit]}" if unit else f"{int(amount)} {units[unit]}"

    @staticmethod
    def _format_traffic_updated(value: str, locale: str = "ru") -> str:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            parsed = parsed.astimezone(timezone.utc)
            return parsed.strftime("%d.%m %H:%M UTC")
        except (TypeError, ValueError):
            return "время неизвестно" if locale != "en" else "time unavailable"

    @staticmethod
    def _inbound_one_supports_bot_contract(node_id: int, inbound_options: list[dict[str, Any]]) -> bool:
        return any(
            isinstance(inbound, dict)
            and inbound.get("node_id") == node_id
            and inbound.get("id") == 1
            and bool(inbound.get("enable"))
            and str(inbound.get("protocol") or "").lower() == "vless"
            and bool(inbound.get("tlsFlowCapable"))
            for inbound in inbound_options
        )

    @staticmethod
    def _admin_home_menu() -> dict[str, Any]:
        return {
            "inline_keyboard": [
                [{"text": "Заявки", "callback_data": "admin:requests:0"}],
                [
                    {"text": "Пользователи", "callback_data": "admin:customers:0"},
                    {"text": "TG-ноды", "callback_data": "admin:nodes:0"},
                ],
                [{"text": "Проблемы синхронизации", "callback_data": "admin:issues"}],
                [{"text": "Статус сервиса", "callback_data": "admin:service"}],
                [{"text": "Рассылки", "callback_data": "admin:broadcasts"}],
            ]
        }

    def _admin_nodes_message(self, chat_id: int, page: int) -> TelegramOutboundMessage:
        if not self._list_nodes:
            return TelegramOutboundMessage(chat_id, "Список нод пока недоступен.", self._admin_home_menu())
        try:
            nodes = self._list_nodes()
        except Exception:
            return TelegramOutboundMessage(chat_id, "Список нод пока недоступен.", self._admin_home_menu())
        eligible = [
            node for node in nodes
            if isinstance(node, dict)
            and isinstance(node.get("id"), int)
            and bool(node.get("enabled", True))
            and not bool(node.get("read_only", False))
        ]
        eligible.sort(key=lambda node: (str(node.get("name") or "").casefold(), int(node["id"])))
        page_size = 6
        total_pages = max(1, (len(eligible) + page_size - 1) // page_size)
        current_page = min(max(page, 0), total_pages - 1)
        policies = {policy.node_id: policy for policy in self._registry.list_node_provisioning_policies()}
        buttons: list[list[dict[str, str]]] = []
        for node in eligible[current_page * page_size:(current_page + 1) * page_size]:
            policy = policies.get(int(node["id"]))
            active = bool(policy and policy.provisioning_enabled)
            name = str(node.get("name") or f"node-{node['id']}").replace("\n", " ")[:35]
            buttons.append([{
                "text": f"{'✓' if active else '○'} TG · {name}",
                "callback_data": f"admin:node:{int(node['id'])}:{current_page}",
            }])
        navigation: list[dict[str, str]] = []
        if current_page > 0:
            navigation.append({"text": "‹", "callback_data": f"admin:nodes:{current_page - 1}"})
        navigation.append({"text": f"{current_page + 1}/{total_pages}", "callback_data": "admin:home"})
        if current_page + 1 < total_pages:
            navigation.append({"text": "›", "callback_data": f"admin:nodes:{current_page + 1}"})
        buttons.append(navigation)
        buttons.append([{"text": "← Назад", "callback_data": "admin:home"}])
        return TelegramOutboundMessage(chat_id, "TG-ноды. Нажмите на ноду, чтобы открыть её меню.", {"inline_keyboard": buttons})

    def _admin_node_message(self, chat_id: int, node_id: int, page: int) -> TelegramOutboundMessage:
        if not self._list_nodes:
            return TelegramOutboundMessage(chat_id, "Список нод пока недоступен.", self._admin_home_menu())
        try:
            nodes = self._list_nodes()
        except Exception:
            return TelegramOutboundMessage(chat_id, "Список нод пока недоступен.", self._admin_home_menu())
        node = next(
            (
                item for item in nodes
                if isinstance(item, dict) and item.get("id") == node_id
                and bool(item.get("enabled", True)) and not bool(item.get("read_only", False))
            ),
            None,
        )
        if node is None:
            return TelegramOutboundMessage(chat_id, "Нода больше недоступна для Telegram.", self._admin_nodes_message(chat_id, page).reply_markup)
        policies = {policy.node_id: policy for policy in self._registry.list_node_provisioning_policies()}
        policy = policies.get(node_id)
        enabled = bool(policy and policy.provisioning_enabled)
        node_name = str(node.get("name") or f"node-{node_id}").replace("\n", " ")[:80]
        lines = [
            f"TG-нода: {node_name}",
            f"Доступность в Telegram: {'включена' if enabled else 'выключена'}",
        ]
        buttons: list[list[dict[str, str]]] = [[{
            "text": "Выключить доступность в TG" if enabled else "Включить доступность в TG",
            "callback_data": f"admin:node-toggle:{node_id}:{policy.policy_version if policy else 0}:{page}",
        }]]
        if enabled:
            try:
                add_preview = self._registry.preview_node_bulk_action(node_id=node_id, action="add_all", page=page)
                lines.append(f"Можно добавить: {add_preview.target_count}")
                if add_preview.target_count:
                    buttons.append([{
                        "text": f"＋ Добавить всех пользователей ({add_preview.target_count})",
                        "callback_data": f"admin:node-bulk:add_all:{node_id}:{page}",
                    }])
            except (LifecycleUnavailableError, NodePolicyUnavailableError, TelegramRegistryError):
                lines.append("Добавление пользователей: нода пока не готова")
        try:
            remove_preview = self._registry.preview_node_bulk_action(node_id=node_id, action="remove_all", page=page)
            lines.append(f"Пользователей на ноде: {remove_preview.target_count}")
            if remove_preview.target_count:
                buttons.append([{
                    "text": f"⌫ Удалить всех ({remove_preview.target_count}) и выключить TG",
                    "callback_data": f"admin:node-bulk:remove_all:{node_id}:{page}",
                }])
        except LifecycleUnavailableError:
            lines.append("Удаление пользователей: дождитесь завершения текущей операции")
        buttons.append([{"text": "← Назад", "callback_data": f"admin:nodes:{page}"}])
        return TelegramOutboundMessage(chat_id, "\n".join(lines), {"inline_keyboard": buttons})

    def _admin_requests_message(self, chat_id: int, page: int) -> TelegramOutboundMessage:
        requests = self._registry.list_pending_applications()
        page_size = 5
        total_pages = max(1, (len(requests) + page_size - 1) // page_size)
        current_page = min(max(page, 0), total_pages - 1)
        visible = requests[current_page * page_size:(current_page + 1) * page_size]
        if not visible:
            return TelegramOutboundMessage(
                chat_id,
                "Заявок на рассмотрении нет.",
                {"inline_keyboard": [
                    [{"text": "⊘ Заблокированные", "callback_data": "admin:blocked:0"}],
                    [{"text": "← Назад", "callback_data": "admin:home"}],
                ]},
            )
        buttons: list[list[dict[str, str]]] = []
        lines = ["Заявки. Откройте карточку, чтобы проверить данные и принять решение."]
        for item in visible:
            title = f"@{item.username}" if item.username else (item.first_name or f"#{item.telegram_user_id}")
            lines.append(f"• {title} → {item.suggested_email}")
            buttons.append([{
                "text": f"◎ {title[:28]}",
                "callback_data": f"admin:request:{item.telegram_user_id}:{item.row_version}:{current_page}",
            }])
        navigation: list[dict[str, str]] = []
        if current_page > 0:
            navigation.append({"text": "‹", "callback_data": f"admin:requests:{current_page - 1}"})
        navigation.append({"text": f"{current_page + 1}/{total_pages}", "callback_data": "admin:home"})
        if current_page + 1 < total_pages:
            navigation.append({"text": "›", "callback_data": f"admin:requests:{current_page + 1}"})
        buttons.append(navigation)
        buttons.append([{"text": "⊘ Заблокированные", "callback_data": "admin:blocked:0"}])
        buttons.append([{"text": "← Назад", "callback_data": "admin:home"}])
        return TelegramOutboundMessage(chat_id, "\n".join(lines), {"inline_keyboard": buttons})

    def _admin_request_message(self, chat_id: int, telegram_user_id: int, page: int) -> TelegramOutboundMessage:
        item = self._registry.get_pending_application(telegram_user_id)
        title = f"@{item.username}" if item.username else (item.first_name or f"#{item.telegram_user_id}")
        name = " ".join(part for part in (item.first_name, item.last_name) if part) or "—"
        introduction = item.introduction_text or "не отправлено"
        lines = [
            "Заявка",
            f"Telegram: {title}",
            f"Имя: {name}",
            f"ID: {item.telegram_user_id}",
            f"Предложенное имя/email: {item.suggested_email}",
            "Представление:",
            introduction,
        ]
        return TelegramOutboundMessage(
            chat_id,
            "\n".join(lines),
            {"inline_keyboard": [
                [{"text": "Создать нового", "callback_data": f"admin:new:{item.telegram_user_id}:{item.row_version}:{page}"}],
                [{"text": "Привязать существующего", "callback_data": f"admin:existing:{item.telegram_user_id}:{item.row_version}:{page}"}],
                [{"text": "Отклонить", "callback_data": f"admin:reject:{item.telegram_user_id}:{item.row_version}:{page}"}],
                [{"text": "Заблокировать", "callback_data": f"admin:block:{item.telegram_user_id}:{item.row_version}:{page}"}],
                [{"text": "← Назад", "callback_data": f"admin:requests:{page}"}],
            ]},
        )

    def _admin_new_customer_preview(
        self, chat_id: int, *, telegram_user_id: int, row_version: int, page: int, email_display: str
    ) -> TelegramOutboundMessage:
        node_count = self._registry.eligible_provisioning_node_count()
        return TelegramOutboundMessage(
            chat_id,
            "Проверка нового пользователя\n\n"
            f"Имя/email для нод: {email_display}\n"
            f"Нод для подготовки: {node_count}\n"
            "Параметры: inbound 1, xtls-rprx-vision, без лимита и срока, включён.\n\n"
            "Клиент и задания будут созданы только после отдельного подтверждения.",
            {"inline_keyboard": [
                [{"text": "✓ Одобрить и создать", "callback_data": f"admin:new-confirm:{telegram_user_id}:{row_version}:{page}"}],
                [{"text": "✎ Ввести другое имя", "callback_data": f"admin:new-input:{telegram_user_id}:{row_version}:{page}"}],
                [{"text": "← Назад", "callback_data": f"admin:request:{telegram_user_id}:{row_version}:{page}"}],
            ]},
        )

    def _admin_new_name_choice(
        self, chat_id: int, *, telegram_user_id: int, row_version: int, page: int, suggested_email: str
    ) -> TelegramOutboundMessage:
        return TelegramOutboundMessage(
            chat_id,
            "Новое имя/email для пользователя\n\n"
            f"Предложено: {suggested_email}\n\n"
            "Можно принять предложение или отправить другое имя одним сообщением.",
            {"inline_keyboard": [
                [{"text": f"✓ Использовать {suggested_email[:28]}", "callback_data": f"admin:new-use:{telegram_user_id}:{row_version}:{page}"}],
                [{"text": "✎ Ввести другое имя", "callback_data": f"admin:new-input:{telegram_user_id}:{row_version}:{page}"}],
                [{"text": "← Назад", "callback_data": f"admin:request:{telegram_user_id}:{row_version}:{page}"}],
            ]},
        )

    def _admin_customers_message(self, chat_id: int, page: int) -> TelegramOutboundMessage:
        page_size = 20
        customer_page = self._registry.list_customers(page=max(page, 0) + 1, page_size=page_size)
        total_pages = max(1, (customer_page.total + page_size - 1) // page_size)
        current_page = min(max(page, 0), total_pages - 1)
        if current_page != page:
            customer_page = self._registry.list_customers(page=current_page + 1, page_size=page_size)
        if not customer_page.items:
            return TelegramOutboundMessage(chat_id, "Пользователей пока нет.", self._admin_home_menu())
        buttons: list[list[dict[str, str]]] = []
        customer_buttons = [
            self._admin_customer_button(item, current_page)
            for item in customer_page.items
        ]
        for offset in range(0, len(customer_buttons), 2):
            buttons.append(customer_buttons[offset:offset + 2])
        navigation: list[dict[str, str]] = []
        if current_page > 0:
            navigation.append({"text": "‹", "callback_data": f"admin:customers:{current_page - 1}"})
        navigation.append({"text": f"{current_page + 1}/{total_pages}", "callback_data": "admin:home"})
        if current_page + 1 < total_pages:
            navigation.append({"text": "›", "callback_data": f"admin:customers:{current_page + 1}"})
        buttons.append(navigation)
        buttons.append([{"text": "← Назад", "callback_data": "admin:home"}])
        return TelegramOutboundMessage(
            chat_id,
            f"Пользователи: {customer_page.total}. Страница {current_page + 1}/{total_pages}.",
            {"inline_keyboard": buttons},
        )

    def _admin_customer_button(self, item: Any, page: int) -> dict[str, str]:
        # Telegram does not expose a button-width setting. Figure-space guards give
        # two-column rows a stable, nearly full-width appearance without changing
        # callback data or relying on client-specific styling.
        status_icon = (
            self._customer_active_icon_custom_emoji_id
            if item.status == "active"
            else self._customer_inactive_icon_custom_emoji_id
        )
        support_badge = f"✉ {item.open_support_count}" if item.open_support_count else None
        label_parts = (
            (support_badge, item.email_display[:21])
            if status_icon
            else ("◎", support_badge, item.email_display[:21])
        )
        visible_label = " ".join(part for part in label_parts if part)[:20]
        figure_space = "\u2007"
        guard = figure_space * 2
        label = f"{guard}{visible_label.ljust(20, figure_space)}{guard}"
        customer_button = {
            "text": label,
            "callback_data": f"admin:customer:{item.customer_id}:{page}",
        }
        if status_icon:
            customer_button["icon_custom_emoji_id"] = status_icon
        return customer_button

    def _admin_customer_message(self, chat_id: int, customer_id: int, page: int) -> TelegramOutboundMessage:
        customer = self._registry.get_customer(customer_id)
        profile = self._registry.get_customer_telegram_profile(customer.customer_id)
        traffic = self._registry.get_customer_traffic(customer.customer_id)
        matrix = self._registry.customer_node_matrix(customer.customer_id)
        admin_note = self._registry.get_customer_admin_note(customer.customer_id)
        support_requests = self._registry.list_customer_support_requests(customer.customer_id)
        quality_reports = self._registry.list_customer_quality_reports(customer.customer_id, limit=2)
        unresolved_support_count = sum(item.status in {"open", "read"} for item in support_requests)
        registration_introduction = (
            self._registry.get_customer_registration_introduction(customer.customer_id)
            if admin_note is None
            else None
        )
        full_name = " ".join(part for part in (profile.first_name, profile.last_name) if part) or "не указано"
        lines = [
            f"Пользователь: {customer.email_display}",
            f"Статус: {customer.status}",
            f"Никнейм: @{profile.username}" if profile.username else "Никнейм: не указан",
            f"Telegram: {profile.telegram_user_id}" if profile.telegram_user_id else "Telegram: не привязан",
            f"Имя и фамилия: {full_name}",
            f"Телефон: {profile.phone_number}" if profile.phone_number else "Телефон: не указан",
            f"Трафик за всё время: {self._format_bytes(traffic.lifetime_bytes)}",
        ]
        if quality_reports:
            quality_labels = {
                "ok": "всё хорошо", "slow": "медленно", "connection": "не подключается", "routes": "не везде",
            }
            lines.append("Последний сигнал: " + "; ".join(
                f"{quality_labels.get(item.kind, item.kind)} · {item.platform} · {item.created_at}"
                for item in quality_reports
            ))
        if admin_note is not None:
            lines.extend(("Заметка администратора:", admin_note.body))
        elif registration_introduction is not None:
            lines.extend(("Заметка из заявки:", registration_introduction))
        else:
            lines.append("Заметка: не добавлена")
        lines.append("Ноды:")
        buttons: list[list[dict[str, str]]] = []
        note_button_text = "✎ Изменить заметку" if admin_note is not None or registration_introduction is not None else "+ Добавить заметку"
        buttons.append([{
            "text": note_button_text,
            "callback_data": f"admin:customer-note:{customer.customer_id}:{page}",
        }])
        buttons.append([{
            "text": f"💬 Обращения: {unresolved_support_count} новых / {len(support_requests) - unresolved_support_count} в истории",
            "callback_data": f"admin:support:{customer.customer_id}:{page}",
        }])
        buttons.append([{
            "text": "Ссылки клиента",
            "callback_data": f"admin:customer-links:{customer.customer_id}:{page}",
        }])
        for item in matrix:
            label = item.node_name.replace("\n", " ")[:30]
            state_label = {
                "active": "✓",
                "suspended": "○",
                "available_to_add": "+",
                "problem": "!",
            }.get(item.state, "?")
            display_label = "⚠" if item.state == "available_to_add" and item.add_blocked_reason else state_label
            lines.append(f"{display_label} {label}")
            action = {"active": "suspend", "suspended": "resume", "available_to_add": "add"}.get(item.state)
            if action:
                buttons.append([{
                    "text": f"{state_label} {label}",
                    "callback_data": f"admin:cn:{customer.customer_id}:{item.node_id}:{action}:{customer.row_version}:{page}",
                }])
        if not matrix:
            lines.append("— пока нет назначенных или доступных TG-нод")
        if customer.status == "active":
            buttons.append([{
                "text": "⏸ Приостановить пользователя",
                "callback_data": f"admin:customer-op:{customer.customer_id}:{customer.row_version}:suspend:{page}",
            }])
        elif customer.status == "suspended":
            buttons.append([{
                "text": "▶ Возобновить пользователя",
                "callback_data": f"admin:customer-op:{customer.customer_id}:{customer.row_version}:resume:{page}",
            }])
        if customer.status not in {"deleted", "deleting", "delete_partial"}:
            buttons.append([{
                "text": "Удалить пользователя…",
                "callback_data": f"admin:customer-delete:{customer.customer_id}:{customer.row_version}:{page}",
            }])
        if profile.telegram_user_id is not None:
            buttons.append([{
                "text": "✉ Написать в бот",
                "callback_data": f"admin:message:{customer.customer_id}:{page}",
            }])
        buttons.append([{"text": "🔧 Починить", "callback_data": f"admin:customer-repair:{customer.customer_id}:{page}"}])
        buttons.append([{"text": "← Назад", "callback_data": f"admin:customers:{page}"}])
        return TelegramOutboundMessage(chat_id, "\n".join(lines), {"inline_keyboard": buttons})

    def _admin_customer_links_message(self, chat_id: int, customer_id: int, page: int) -> TelegramOutboundMessage:
        customer = self._registry.get_customer(customer_id)
        subscription_links = self._registry.list_customer_subscription_links(customer.customer_id)
        token_events = self._registry.list_subscription_token_events(customer.customer_id, limit=3)
        lines = [f"Ссылки клиента: {customer.email_display}"]
        if subscription_links:
            status_labels = {"active": "активна", "revoked": "отозвана", "expired": "истекла"}
            kind_prefixes = {"primary": "⊙", "personal": "⊙", "guest": "↗"}
            lines.append("")
            for link in subscription_links:
                details = status_labels.get(link.status, link.status)
                if link.expires_at is not None:
                    expires_at = datetime.fromtimestamp(link.expires_at, tz=timezone.utc).strftime("%d.%m %H:%M UTC")
                    details += f" до {expires_at}" if link.status == "active" else f" (до {expires_at})"
                lines.append(f"{kind_prefixes.get(link.kind, '•')} {link.label} — {details}; выдана {link.created_at}")
        else:
            lines.extend(("", "Ссылки ещё не выдавались."))
        if token_events:
            lines.extend((
                "",
                "Перевыпуски: " + "; ".join(
                    f"{event.created_at} ({event.reason or event.event_type})" for event in token_events
                ),
            ))
        return TelegramOutboundMessage(
            chat_id,
            "\n".join(lines),
            {"inline_keyboard": [[{
                "text": "← Назад",
                "callback_data": f"admin:customer:{customer.customer_id}:{page}",
            }]]},
        )

    @staticmethod
    def _support_preview(value: str | None, maximum: int = 300) -> str:
        normalized = (value or "").strip()
        return normalized if len(normalized) <= maximum else normalized[: maximum - 1].rstrip() + "…"

    def _admin_customer_support_message(self, chat_id: int, customer_id: int, page: int) -> TelegramOutboundMessage:
        customer = self._registry.get_customer(customer_id)
        requests = self._registry.list_customer_support_requests(customer.customer_id)
        unresolved = [item for item in requests if item.status in {"open", "read"}]
        history = [item for item in requests if item.status == "resolved"]
        category_labels = {
            "link": "Ссылка",
            "connection": "Подключение",
            "device": "Смена устройства",
            "directions": "Направления",
            "other": "Другое",
        }
        lines = [f"Обращения: {customer.email_display}", "", "Новые / без ответа:"]
        if unresolved:
            for item in unresolved[:5]:
                lines.extend((
                    f"#{item.support_request_id} · {category_labels.get(item.category, item.category)} · {item.created_at}",
                    self._support_preview(item.body),
                ))
        else:
            lines.append("— нет")
        lines.extend(("", "История:"))
        if history:
            for item in history[:5]:
                lines.extend((
                    f"#{item.support_request_id} · {category_labels.get(item.category, item.category)} · {item.updated_at}",
                    f"Пользователь: {self._support_preview(item.body)}",
                    f"Ответ: {self._support_preview(item.admin_response) or 'без текста'}",
                ))
        else:
            lines.append("— пока нет")
        buttons = [
            [{
                "text": f"↩ Ответить #{item.support_request_id}",
                "callback_data": (
                    f"admin:support-reply:{item.support_request_id}:{item.row_version}:{customer.customer_id}:{page}"
                ),
            }]
            for item in unresolved[:5]
        ]
        buttons.append([{"text": "← Назад", "callback_data": f"admin:customer:{customer.customer_id}:{page}"}])
        return TelegramOutboundMessage(chat_id, "\n".join(lines), {"inline_keyboard": buttons})

    def _admin_broadcasts_message(self, chat_id: int) -> TelegramOutboundMessage:
        recipients = self._registry.registered_broadcast_recipient_count()
        return TelegramOutboundMessage(
            chat_id,
            "Рассылки\n\n"
            f"Получатели сейчас: {recipients}.\n"
            "Войдут только подтверждённые зарегистрированные пользователи с включёнными фоновыми уведомлениями. "
            "Заявки, заблокированные и удалённые пользователи исключены.",
            {"inline_keyboard": [
                [{"text": "✉ Новое объявление", "callback_data": "admin:broadcast:new"}],
                [{"text": "← Назад", "callback_data": "admin:home"}],
            ]},
        )

    def _admin_issues_message(self, chat_id: int) -> TelegramOutboundMessage:
        issues = self._registry.list_attention_items(limit=100)["provisioning"]
        if not issues:
            return TelegramOutboundMessage(
                chat_id,
                "Проблем синхронизации сейчас нет.",
                {"inline_keyboard": [[{"text": "← Назад", "callback_data": "admin:home"}]]},
            )
        lines = [f"Проблемы синхронизации: {len(issues)}."]
        buttons: list[list[dict[str, str]]] = []
        for job in issues[:10]:
            failing = next(
                (attempt for attempt in job.attempts if attempt.status in {"failed", "ambiguous", "skipped"}),
                None,
            )
            detail = f" · {failing.node_name}" if failing is not None else ""
            lines.append(f"#{job.job_id} · {job.customer_email} · {job.status}{detail}")
            buttons.append([{
                "text": f"#{job.job_id} · {job.customer_email[:28]}",
                "callback_data": f"admin:issue:{job.job_id}:{job.row_version}",
            }])
        buttons.append([{"text": "← Назад", "callback_data": "admin:home"}])
        return TelegramOutboundMessage(chat_id, "\n".join(lines), {"inline_keyboard": buttons})

    def _admin_issue_message(self, chat_id: int, job_id: int, expected_version: int) -> TelegramOutboundMessage:
        job = self._registry.get_provisioning_job(job_id)
        if job.row_version != expected_version:
            raise VersionConflictError("provisioning job is stale")
        lines = [
            f"Синхронизация #{job.job_id}",
            f"Пользователь: {job.customer_email}",
            f"Статус: {job.status}",
        ]
        retryable = False
        for attempt in job.attempts:
            suffix = f" · {attempt.error_summary}" if attempt.error_summary else ""
            lines.append(f"{attempt.node_name}: {attempt.status}{suffix}")
            retryable = retryable or attempt.status in {"failed", "ambiguous", "skipped"}
        buttons: list[list[dict[str, str]]] = []
        if retryable:
            buttons.extend((
                [{"text": "↻ Повторить", "callback_data": f"admin:issue-action:retry:{job.job_id}:{job.row_version}"}],
                [{"text": "⌁ Сверить и повторить", "callback_data": f"admin:issue-action:reconcile:{job.job_id}:{job.row_version}"}],
            ))
        buttons.append([{
            "text": "Пользователь",
            "callback_data": f"admin:customer:{job.customer_id}:0",
        }])
        for attempt in job.attempts:
            if attempt.status in {"failed", "ambiguous", "skipped"}:
                buttons.append([{
                    "text": f"TG-нода · {attempt.node_name[:28]}",
                    "callback_data": f"admin:node:{attempt.node_id}:0",
                }])
        buttons.append([{"text": "← Назад", "callback_data": "admin:issues"}])
        return TelegramOutboundMessage(chat_id, "\n".join(lines), {"inline_keyboard": buttons})

    def _admin_service_notice_message(self, chat_id: int) -> TelegramOutboundMessage:
        notice = self._registry.get_service_notice()
        if notice.is_active and notice.body:
            text = f"Статус сервиса: временное сообщение активно.\n\n{notice.body}"
        else:
            text = "Статус сервиса: штатная работа."
        buttons = [[{
            "text": "✎ Изменить сообщение" if notice.is_active else "+ Добавить сообщение",
            "callback_data": f"admin:notice:edit:{notice.row_version}",
        }]]
        if notice.is_active:
            buttons.append([{
                "text": "⌫ Вернуть штатный статус",
                "callback_data": f"admin:notice:disable:{notice.row_version}",
            }])
        buttons.append([{"text": "← Назад", "callback_data": "admin:home"}])
        return TelegramOutboundMessage(chat_id, text, {"inline_keyboard": buttons})

    def _admin_blocked_message(self, chat_id: int, page: int) -> TelegramOutboundMessage:
        page_size = 6
        blocked = self._registry.list_blocked_identities(limit=200)
        total_pages = max(1, (len(blocked) + page_size - 1) // page_size)
        current_page = min(max(page, 0), total_pages - 1)
        visible = blocked[current_page * page_size:(current_page + 1) * page_size]
        if not visible:
            return TelegramOutboundMessage(
                chat_id, "Заблокированных заявок нет.",
                {"inline_keyboard": [[{"text": "← Назад", "callback_data": "admin:requests:0"}]]},
            )
        lines = ["Заблокированные заявки."]
        buttons: list[list[dict[str, str]]] = []
        for item in visible:
            label = f"@{item.username}" if item.username else (item.first_name or f"#{item.telegram_user_id}")
            lines.append(f"• {label}")
            buttons.append([{
                "text": f"Разблокировать {label[:22]}",
                "callback_data": f"admin:unblock:{item.telegram_user_id}:{item.row_version}:{current_page}",
            }])
        navigation: list[dict[str, str]] = []
        if current_page > 0:
            navigation.append({"text": "‹", "callback_data": f"admin:blocked:{current_page - 1}"})
        navigation.append({"text": f"{current_page + 1}/{total_pages}", "callback_data": "admin:requests:0"})
        if current_page + 1 < total_pages:
            navigation.append({"text": "›", "callback_data": f"admin:blocked:{current_page + 1}"})
        buttons.append(navigation)
        buttons.append([{"text": "← Назад", "callback_data": "admin:requests:0"}])
        return TelegramOutboundMessage(chat_id, "\n".join(lines), {"inline_keyboard": buttons})

    def _handle_admin_draft(
        self, *, user_id: int, chat_id: int, text: str | None
    ) -> list[TelegramOutboundMessage] | None:
        if not text or text.strip().startswith("/"):
            return None
        draft = self._registry.get_admin_draft(user_id)
        if draft is None:
            return None
        try:
            if draft.action == "new_customer_name" and draft.telegram_user_id and draft.expected_row_version:
                selected = self._registry.normalize_new_customer_email(text)
                self._registry.set_admin_draft(
                    admin_telegram_user_id=user_id, action=draft.action,
                    telegram_user_id=draft.telegram_user_id, expected_row_version=draft.expected_row_version,
                    page=draft.page, value=selected,
                )
                return [self._admin_new_customer_preview(
                    chat_id, telegram_user_id=draft.telegram_user_id,
                    row_version=draft.expected_row_version, page=draft.page, email_display=selected,
                )]
            if draft.action == "existing_customer_email" and draft.telegram_user_id and draft.expected_row_version:
                try:
                    customer = self._registry.get_customer_by_email(text)
                except TelegramRegistryError:
                    if self._discover_existing is None:
                        raise
                    try:
                        remote_bindings = self._discover_existing(text)
                    except ProvisioningRemoteError:
                        self._registry.set_admin_draft(
                            admin_telegram_user_id=user_id, action=draft.action,
                            telegram_user_id=draft.telegram_user_id,
                            expected_row_version=draft.expected_row_version,
                            page=draft.page, value=text,
                        )
                        return [TelegramOutboundMessage(
                            chat_id,
                            "Не все ноды доступны для проверки. Можно привязать заявку локально и "
                            "поставить безопасную повторную проверку в очередь; ссылка и доступ появятся "
                            "только после полного snapshot.",
                            {"inline_keyboard": [
                                [{"text": "Поставить проверку в очередь", "callback_data": f"admin:existing-deferred-confirm:{draft.telegram_user_id}:{draft.expected_row_version}:{draft.page}"}],
                                [{"text": "← Назад", "callback_data": f"admin:request:{draft.telegram_user_id}:{draft.expected_row_version}:{draft.page}"}],
                            ]},
                        )]
                    if not remote_bindings:
                        raise TelegramRegistryError("existing service username was not found")
                    email_display = remote_bindings[0].remote_email
                    self._registry.set_admin_draft(
                        admin_telegram_user_id=user_id, action=draft.action,
                        telegram_user_id=draft.telegram_user_id, expected_row_version=draft.expected_row_version,
                        page=draft.page, value=email_display,
                    )
                    return [TelegramOutboundMessage(
                        chat_id,
                        f"Найден существующий пользователь: {email_display} на нодах: {len(remote_bindings)}. Привязать заявку без создания новых записей?",
                        {"inline_keyboard": [
                            [{"text": "✓ Привязать", "callback_data": f"admin:existing-discovered-confirm:{draft.telegram_user_id}:{draft.expected_row_version}:{draft.page}"}],
                            [{"text": "← Назад", "callback_data": f"admin:request:{draft.telegram_user_id}:{draft.expected_row_version}:{draft.page}"}],
                        ]},
                    )]
                self._registry.set_admin_draft(
                    admin_telegram_user_id=user_id, action=draft.action,
                    telegram_user_id=draft.telegram_user_id, expected_row_version=draft.expected_row_version,
                    page=draft.page, value=customer.email_display,
                )
                return [TelegramOutboundMessage(
                    chat_id,
                    f"Найден пользователь: {customer.email_display}. Привязать эту заявку?",
                    {"inline_keyboard": [
                        [{"text": "✓ Привязать", "callback_data": f"admin:existing-confirm:{draft.telegram_user_id}:{draft.expected_row_version}:{customer.customer_id}:{draft.page}"}],
                        [{"text": "← Назад", "callback_data": f"admin:request:{draft.telegram_user_id}:{draft.expected_row_version}:{draft.page}"}],
                    ]},
                )]
            if draft.action == "delete_customer_confirmation" and draft.customer_id and draft.expected_row_version:
                customer = self._registry.get_customer(draft.customer_id)
                if customer.row_version != draft.expected_row_version or text.strip() != customer.email_display:
                    return [TelegramOutboundMessage(
                        chat_id, "Значение не совпало. Введите точный service username/email ещё раз.",
                        keep_user_message=True,
                    )]
                preview = self._registry.preview_customer_operation(customer_id=customer.customer_id, operation_type="delete")
                if preview.expected_customer_version != draft.expected_row_version:
                    raise VersionConflictError("customer is stale")
                self._registry.set_admin_draft(
                    admin_telegram_user_id=user_id, action=draft.action, customer_id=customer.customer_id,
                    expected_row_version=draft.expected_row_version, page=draft.page, value=customer.email_display,
                )
                return [TelegramOutboundMessage(
                    chat_id,
                    f"Удаление {customer.email_display}\nБудет затронуто нод: {len(preview.targets)}.\n\nПодтвердить постановку в очередь?",
                    {"inline_keyboard": [
                        [{"text": "✓ Подтвердить удаление", "callback_data": f"admin:customer-delete-confirm:{customer.customer_id}:{draft.expected_row_version}:{draft.page}"}],
                        [{"text": "Отмена", "callback_data": f"admin:customer:{customer.customer_id}:{draft.page}"}],
                    ]},
                )]
        except TelegramRegistryError:
            return [TelegramOutboundMessage(
                chat_id,
                "Не удалось принять значение. Проверьте его и попробуйте ещё раз.",
                keep_user_message=True,
            )]
        return None

    def _handle_customer_note_draft(
        self, *, user_id: int, chat_id: int, text: str | None
    ) -> list[TelegramOutboundMessage] | None:
        if not text or text.strip().startswith("/"):
            return None
        draft = self._registry.get_customer_note_draft(user_id)
        if draft is None:
            return None
        try:
            self._registry.set_customer_admin_note(
                customer_id=draft.customer_id,
                body=text,
                updated_by_telegram_user_id=user_id,
            )
        except TelegramRegistryError:
            return [TelegramOutboundMessage(
                chat_id,
                "Заметка не принята. Допустимо от 1 до 1000 символов.",
                keep_user_message=True,
            )]
        self._registry.clear_customer_note_draft(user_id)
        result = self._admin_customer_message(chat_id, draft.customer_id, draft.page)
        return [replace(result, text=f"{result.text}\n\n«{self._support_preview(text)}»")]

    def _handle_support_reply_draft(
        self, *, user_id: int, chat_id: int, text: str | None
    ) -> list[TelegramOutboundMessage] | None:
        if not text or text.strip().startswith("/"):
            return None
        draft = self._registry.get_support_reply_draft(user_id)
        if draft is None:
            return None
        try:
            saved = self._registry.set_support_reply_draft(
                admin_telegram_user_id=user_id,
                support_request_id=draft.support_request_id,
                customer_id=draft.customer_id,
                expected_row_version=draft.expected_row_version,
                page=draft.page,
                body=text,
            )
        except TelegramRegistryError:
            return [TelegramOutboundMessage(
                chat_id,
                "Ответ не принят. Допустимо от 1 до 1000 символов.",
                keep_user_message=True,
            )]
        assert saved.body is not None
        customer = self._registry.get_customer(saved.customer_id)
        return [TelegramOutboundMessage(
            chat_id,
            f"Отправить ответ пользователю {customer.email_display}?\n\n{saved.body}",
            {"inline_keyboard": [
                [{"text": "✓ Отправить ответ", "callback_data": "admin:support-reply-confirm"}],
                [{"text": "Отмена", "callback_data": f"admin:support-reply-cancel:{saved.customer_id}:{saved.page}"}],
            ]},
        )]

    def _handle_admin_message_draft(
        self, *, user_id: int, chat_id: int, text: str | None, message: dict[str, Any] | None = None
    ) -> list[TelegramOutboundMessage] | None:
        draft = self._registry.get_admin_message_draft(user_id)
        if draft is None:
            return None
        message = message or {}
        photos = draft.photo_file_ids
        group = draft.media_group_id
        photo = message.get("photo")
        if message.get("document"):
            return [self._admin_message_draft_window(chat_id, draft, "Отправьте картинку как фото, а не файлом.")]
        if isinstance(photo, list) and photo and isinstance(photo[-1], dict) and isinstance(photo[-1].get("file_id"), str):
            group_value = message.get("media_group_id")
            new_group = group_value if isinstance(group_value, str) and group_value else None
            if new_group and new_group == group:
                if len(photos or ()) >= 10:
                    return [self._admin_message_draft_window(chat_id, draft, "Можно добавить не больше 10 картинок.")]
                photos = (photos or ()) + (photo[-1]["file_id"],)
            else:
                photos = (photo[-1]["file_id"],)
            group = new_group
            caption = message.get("caption")
            text = caption if isinstance(caption, str) and caption else draft.body
        elif not text or text.strip().startswith("/"):
            return None
        if photos and text and len(text.strip()) > 1024:
            return [self._admin_message_draft_window(chat_id, draft, "С картинками текст может быть до 1024 символов. Сократите его и отправьте ещё раз.")]
        try:
            saved = self._registry.set_admin_message_draft(
                admin_telegram_user_id=user_id,
                mode=draft.mode,
                customer_id=draft.customer_id,
                page=draft.page,
                body=text,
                photo_file_ids=photos,
                media_group_id=group,
            )
        except TelegramRegistryError:
            if draft.mode == "broadcast":
                return [self._broadcast_draft_window(chat_id, draft, "Текст не принят. Допустимо от 1 до 2000 символов.")]
            return [TelegramOutboundMessage(
                chat_id,
                "Текст не принят. Допустимо от 1 до 2000 символов.",
                keep_user_message=True,
            )]
        return [self._admin_message_draft_window(chat_id, saved)]

    def _admin_message_draft_window(self, chat_id: int, draft: Any, notice: str = "") -> TelegramOutboundMessage:
        if draft.mode == "broadcast":
            return self._broadcast_draft_window(chat_id, draft, notice)
        customer = self._registry.get_customer(draft.customer_id)
        photos = draft.photo_file_ids or ()
        rows = []
        if photos and draft.body:
            rows.append([{"text": "👀 Предпросмотр", "callback_data": "admin:message-preview"}])
        if draft.body:
            rows.append([{"text": "✓ Отправить", "callback_data": "admin:message-confirm"}])
        rows.append([{"text": "Отмена", "callback_data": f"admin:message-cancel:{draft.customer_id}:{draft.page}"}])
        body = draft.body or "Текст ещё не добавлен: отправьте его подписью к картинке или отдельным сообщением"
        count = f"Картинок: {len(photos)}\n" if photos else ""
        prefix = f"{notice}\n\n" if notice else ""
        return TelegramOutboundMessage(chat_id, f"{prefix}Отправить сообщение пользователю {customer.email_display}?\n"
            f"{count}\n{body}", {"inline_keyboard": rows})

    def _broadcast_draft_window(self, chat_id: int, draft: Any, notice: str = "") -> TelegramOutboundMessage:
        recipients = self._registry.registered_broadcast_recipient_count()
        photos = draft.photo_file_ids or ()
        rows = []
        if photos and draft.body:
            rows.append([{"text": "👀 Предпросмотр", "callback_data": "admin:broadcast-preview"}])
        if draft.body:
            rows.append([{"text": "✓ Запустить рассылку", "callback_data": "admin:broadcast-confirm"}])
        rows.append([{"text": "Отмена", "callback_data": "admin:broadcasts"}])
        body = draft.body or "Текст ещё не добавлен: отправьте его подписью к картинке или отдельным сообщением"
        count = f"Картинок: {len(photos)}\n" if photos else ""
        prefix = f"{notice}\n\n" if notice else ""
        return TelegramOutboundMessage(chat_id, f"{prefix}Разослать объявление зарегистрированным пользователям?\n"
            f"{count}Получателей: {recipients}.\n\n{body}", {"inline_keyboard": rows})

    def _handle_service_notice_draft(
        self, *, user_id: int, chat_id: int, text: str | None, update_id: int
    ) -> list[TelegramOutboundMessage] | None:
        if not text or text.strip().startswith("/"):
            return None
        draft = self._registry.get_service_notice_draft(user_id)
        if draft is None:
            return None
        try:
            self._registry.set_service_notice(
                body=text,
                expected_row_version=draft.expected_row_version,
                idempotency_key=f"telegram-admin-service-notice:{update_id}",
                updated_by=f"telegram:{user_id}",
            )
        except (TelegramRegistryError, VersionConflictError, IdempotencyConflictError):
            return [TelegramOutboundMessage(
                chat_id,
                "Сообщение не принято: допустимо от 1 до 1000 символов, либо оно уже изменилось.",
                self._admin_home_menu(),
                keep_user_message=True,
            )]
        self._registry.clear_service_notice_draft(user_id)
        return [self._admin_service_notice_message(chat_id)]

    def _admin_node_add_choice(self, chat_id, customer_id, node_id, version, page):
        node = next((item for item in self._registry.customer_node_matrix(customer_id) if item.node_id == node_id and item.state == "available_to_add"), None)
        if node is None:
            raise VersionConflictError("node is no longer available")
        return TelegramOutboundMessage(chat_id, f"Добавить на ноду «{node.node_name}»?", {"inline_keyboard": [
            [{"text": "✓ Добавить и сообщить", "callback_data": f"admin:cn-add:{customer_id}:{node_id}:{version}:{page}:1"}],
            [{"text": "✓ Добавить без уведомления", "callback_data": f"admin:cn-add:{customer_id}:{node_id}:{version}:{page}:0"}],
            [{"text": "Отмена", "callback_data": f"admin:customer:{customer_id}:{page}"}],
        ]})

    def _admin_node_add_queue(self, chat_id, user_id, parts):
        customer_id, node_id, version, page = map(int, parts[2:6])
        if len(parts) == 7 and parts[6] not in ("0", "1"):
            raise ValueError("invalid notification flag")
        self._registry.queue_customer_node_add(customer_id=customer_id, node_id=node_id, expected_customer_version=version, idempotency_key=f"telegram-admin-node-add:{version}:{customer_id}:{node_id}", created_by=f"telegram:{user_id}", notify=len(parts) == 6 or parts[6] == "1")
        return [TelegramOutboundMessage(chat_id, "Добавление на ноду поставлено в очередь.", self._admin_customer_message(chat_id, customer_id, page).reply_markup)]

    def _handle_admin(
        self, *, user_id: int, chat_id: int, update_id: int, text: str | None, callback_data: str | None,
        message: dict[str, Any] | None = None
    ) -> list[TelegramOutboundMessage] | None:
        if user_id != self._primary_admin_id:
            return None
        if text and text.strip().startswith("/admin"):
            self._registry.clear_admin_draft(user_id)
            self._registry.clear_admin_message_draft(user_id)
            self._registry.clear_customer_note_draft(user_id)
            self._registry.clear_support_reply_draft(user_id)
            self._registry.clear_service_notice_draft(user_id)
            self._registry.clear_node_bulk_action_preview(user_id)
            return [TelegramOutboundMessage(chat_id, "Управление доступом.", self._admin_home_menu())]
        if callback_data == "admin:home":
            self._registry.clear_admin_draft(user_id)
            self._registry.clear_admin_message_draft(user_id)
            self._registry.clear_customer_note_draft(user_id)
            self._registry.clear_support_reply_draft(user_id)
            self._registry.clear_service_notice_draft(user_id)
            self._registry.clear_node_bulk_action_preview(user_id)
            return [TelegramOutboundMessage(chat_id, "Управление доступом.", self._admin_home_menu())]
        if callback_data is not None and callback_data != "admin:support-reply-confirm":
            # A navigation click deliberately cancels a pending text entry, so
            # a later unrelated message cannot overwrite an admin input.
            self._registry.clear_customer_note_draft(user_id)
            self._registry.clear_support_reply_draft(user_id)
        if callback_data is not None and not callback_data.startswith("admin:notice:edit:"):
            self._registry.clear_service_notice_draft(user_id)
        support_reply_draft_response = self._handle_support_reply_draft(user_id=user_id, chat_id=chat_id, text=text)
        if support_reply_draft_response is not None:
            return support_reply_draft_response
        message_draft_response = self._handle_admin_message_draft(user_id=user_id, chat_id=chat_id, text=text, message=message)
        if message_draft_response is not None:
            return message_draft_response
        customer_note_draft_response = self._handle_customer_note_draft(user_id=user_id, chat_id=chat_id, text=text)
        if customer_note_draft_response is not None:
            return customer_note_draft_response
        service_notice_draft_response = self._handle_service_notice_draft(
            user_id=user_id, chat_id=chat_id, text=text, update_id=update_id
        )
        if service_notice_draft_response is not None:
            return service_notice_draft_response
        draft_response = self._handle_admin_draft(user_id=user_id, chat_id=chat_id, text=text)
        if draft_response is not None:
            return draft_response
        parts = callback_data.split(":") if callback_data else []
        try:
            if callback_data == "admin:issues":
                return [self._admin_issues_message(chat_id)]
            if len(parts) == 4 and parts[:2] == ["admin", "issue"]:
                return [self._admin_issue_message(chat_id, int(parts[2]), int(parts[3]))]
            if len(parts) == 5 and parts[:2] == ["admin", "issue-action"]:
                action, job_id, version = parts[2], int(parts[3]), int(parts[4])
                result = self._registry.reschedule_provisioning_job(
                    job_id=job_id,
                    expected_job_version=version,
                    idempotency_key=f"telegram-admin-issue-{action}:{version}:{job_id}",
                    requested_by=f"telegram:{user_id}",
                    action=action,
                )
                return [TelegramOutboundMessage(
                    chat_id,
                    f"Задача #{result.job_id} поставлена в очередь.",
                    self._admin_issues_message(chat_id).reply_markup,
                )]
            if callback_data == "admin:service":
                return [self._admin_service_notice_message(chat_id)]
            if len(parts) == 4 and parts[:3] == ["admin", "notice", "edit"]:
                version = int(parts[3])
                self._registry.set_service_notice_draft(
                    admin_telegram_user_id=user_id, expected_row_version=version
                )
                return [TelegramOutboundMessage(
                    chat_id,
                    "Отправьте короткое нейтральное сообщение о текущем статусе. До 1000 символов.",
                    {"inline_keyboard": [[{"text": "Отмена", "callback_data": "admin:service"}]]},
                )]
            if len(parts) == 4 and parts[:3] == ["admin", "notice", "disable"]:
                version = int(parts[3])
                self._registry.set_service_notice(
                    body=None,
                    expected_row_version=version,
                    idempotency_key=f"telegram-admin-notice-disable:{version}",
                    updated_by=f"telegram:{user_id}",
                )
                return [self._admin_service_notice_message(chat_id)]
            if callback_data == "admin:broadcasts":
                self._registry.clear_admin_draft(user_id)
                self._registry.clear_admin_message_draft(user_id)
                return [self._admin_broadcasts_message(chat_id)]
            if callback_data == "admin:broadcast:new":
                self._registry.clear_admin_draft(user_id)
                self._registry.set_admin_message_draft(
                    admin_telegram_user_id=user_id,
                    mode="broadcast",
                )
                return [TelegramOutboundMessage(
                    chat_id,
                    "Отправьте текст, одну картинку или альбом до 10 картинок. Текст можно добавить подписью или отдельным сообщением. До подтверждения ничего не будет отправлено.",
                    {"inline_keyboard": [[{"text": "Отмена", "callback_data": "admin:broadcasts"}]]},
                )]
            if callback_data == "admin:broadcast-preview":
                draft = self._registry.get_admin_message_draft(user_id)
                if draft is None or draft.mode != "broadcast" or not draft.body or not draft.photo_file_ids:
                    raise VersionConflictError("broadcast draft is missing")
                return [TelegramOutboundMessage(chat_id, draft.body, photo_file_ids=draft.photo_file_ids),
                        self._broadcast_draft_window(chat_id, draft)]
            if callback_data == "admin:broadcast-confirm":
                draft = self._registry.get_admin_message_draft(user_id)
                if draft is None or draft.mode != "broadcast" or not draft.body:
                    raise VersionConflictError("broadcast draft is missing")
                result = self._registry.queue_registered_broadcast(
                    body=draft.body,
                    photo_file_ids=draft.photo_file_ids,
                    created_by=user_id,
                    idempotency_key=f"telegram-admin-broadcast:{update_id}",
                )
                self._registry.clear_admin_message_draft(user_id)
                return [TelegramOutboundMessage(
                    chat_id,
                    f"Рассылка поставлена в очередь. Получателей: {result.recipient_count}.",
                    self._admin_broadcasts_message(chat_id).reply_markup,
                )]
            if len(parts) == 4 and parts[:2] == ["admin", "support"]:
                customer_id, page = int(parts[2]), int(parts[3])
                self._registry.clear_admin_draft(user_id)
                self._registry.clear_admin_message_draft(user_id)
                return [self._admin_customer_support_message(chat_id, customer_id, page)]
            if len(parts) == 4 and parts[:2] == ["admin", "customer-links"]:
                customer_id, page = int(parts[2]), int(parts[3])
                self._registry.clear_admin_draft(user_id)
                self._registry.clear_admin_message_draft(user_id)
                return [self._admin_customer_links_message(chat_id, customer_id, page)]
            if len(parts) == 6 and parts[:2] == ["admin", "support-reply"]:
                request_id, version, customer_id, page = (int(parts[2]), int(parts[3]), int(parts[4]), int(parts[5]))
                self._registry.clear_admin_draft(user_id)
                self._registry.clear_admin_message_draft(user_id)
                self._registry.set_support_reply_draft(
                    admin_telegram_user_id=user_id,
                    support_request_id=request_id,
                    customer_id=customer_id,
                    expected_row_version=version,
                    page=page,
                )
                return [TelegramOutboundMessage(
                    chat_id,
                    "Отправьте ответ пользователю одним сообщением. До подтверждения он не будет отправлен.",
                    {"inline_keyboard": [[{
                        "text": "Отмена",
                        "callback_data": f"admin:support:{customer_id}:{page}",
                    }]]},
                )]
            if callback_data == "admin:support-reply-confirm":
                draft = self._registry.get_support_reply_draft(user_id)
                if draft is None or not draft.body:
                    raise VersionConflictError("support reply draft is missing")
                result = self._registry.resolve_support_request(
                    support_request_id=draft.support_request_id,
                    expected_row_version=draft.expected_row_version,
                    response=draft.body,
                    idempotency_key=f"telegram-admin-support-reply:{update_id}:{draft.support_request_id}",
                    resolved_by=f"telegram:{user_id}",
                )
                self._registry.clear_support_reply_draft(user_id)
                history_message = self._admin_customer_support_message(chat_id, draft.customer_id, draft.page)
                return [TelegramOutboundMessage(
                    chat_id,
                    f"Ответ отправлен, обращение #{result.support_request_id} перенесено в историю.\n\n{history_message.text}",
                    history_message.reply_markup,
                )]
            if len(parts) == 4 and parts[:2] == ["admin", "support-reply-cancel"]:
                customer_id, page = int(parts[2]), int(parts[3])
                self._registry.clear_support_reply_draft(user_id)
                return [self._admin_customer_support_message(chat_id, customer_id, page)]
            if len(parts) == 4 and parts[:2] == ["admin", "message"]:
                customer_id, page = int(parts[2]), int(parts[3])
                profile = self._registry.get_customer_telegram_profile(customer_id)
                if profile.telegram_user_id is None:
                    raise TelegramRegistryError("customer has no Telegram identity")
                self._registry.clear_admin_draft(user_id)
                self._registry.set_admin_message_draft(
                    admin_telegram_user_id=user_id,
                    mode="direct",
                    customer_id=customer_id,
                    page=page,
                )
                return [TelegramOutboundMessage(
                    chat_id,
                    "Отправьте текст, одну картинку или альбом до 10 картинок. Текст можно отправить одним сообщением отдельно или добавить подписью. До подтверждения ничего не будет отправлено.",
                    {"inline_keyboard": [[{
                        "text": "Отмена",
                        "callback_data": f"admin:message-cancel:{customer_id}:{page}",
                    }]]},
                )]
            if callback_data == "admin:message-preview":
                draft = self._registry.get_admin_message_draft(user_id)
                if draft is None or draft.mode != "direct" or not draft.body or not draft.photo_file_ids:
                    raise VersionConflictError("direct-message draft is missing")
                return [TelegramOutboundMessage(chat_id, draft.body, photo_file_ids=draft.photo_file_ids),
                        self._admin_message_draft_window(chat_id, draft)]
            if callback_data == "admin:message-confirm":
                draft = self._registry.get_admin_message_draft(user_id)
                if draft is None or draft.mode != "direct" or draft.customer_id is None or not draft.body:
                    raise VersionConflictError("direct-message draft is missing")
                customer_id, page = draft.customer_id, draft.page
                self._registry.queue_admin_direct_message(
                    customer_id=customer_id,
                    body=draft.body,
                    photo_file_ids=draft.photo_file_ids,
                    created_by=user_id,
                    idempotency_key=f"telegram-admin-direct:{update_id}:{customer_id}",
                )
                self._registry.clear_admin_message_draft(user_id)
                return [TelegramOutboundMessage(
                    chat_id,
                    "Сообщение поставлено в очередь на отправку.",
                    self._admin_customer_message(chat_id, customer_id, page).reply_markup,
                )]
            if len(parts) == 5 and parts[:3] == ["admin", "message", "cancel"]:
                customer_id, page = int(parts[3]), int(parts[4])
                self._registry.clear_admin_message_draft(user_id)
                return [self._admin_customer_message(chat_id, customer_id, page)]
            if len(parts) == 3 and parts[:2] == ["admin", "nodes"]:
                self._registry.clear_admin_message_draft(user_id)
                self._registry.clear_node_bulk_action_preview(user_id)
                return [self._admin_nodes_message(chat_id, int(parts[2]))]
            if len(parts) == 3 and parts[:2] == ["admin", "requests"]:
                self._registry.clear_admin_message_draft(user_id)
                return [self._admin_requests_message(chat_id, int(parts[2]))]
            if len(parts) == 3 and parts[:2] == ["admin", "customers"]:
                self._registry.clear_admin_message_draft(user_id)
                return [self._admin_customers_message(chat_id, int(parts[2]))]
            if len(parts) == 4 and parts[:2] == ["admin", "customer"]:
                self._registry.clear_admin_draft(user_id)
                self._registry.clear_admin_message_draft(user_id)
                self._registry.clear_customer_note_draft(user_id)
                return [self._admin_customer_message(chat_id, int(parts[2]), int(parts[3]))]
            if len(parts) == 4 and parts[:2] == ["admin", "customer-repair"]:
                customer_id, page = int(parts[2]), int(parts[3])
                result = self._registry.repair_customer(customer_id, str(user_id))
                lines = ["Первичная настройка отмечена завершённой" if result["fixed"] else (
                    "Нужно внимание" if result["problems"] else "Чинить нечего")]
                for note in result.get("notes", []):
                    node = note.get("node_name") or "неизвестной ноде"
                    if note.get("code") == "binding_present":
                        lines.append(f"На ноде {node} клиент снова виден на панели — статус обновит ближайшая автоматическая сверка.")
                    else:
                        lines.append(
                            f"На ноде {node} клиента нет на панели (по свежим данным ноды) — это не ошибка. "
                            "Нужен там — добавьте на ноду, не нужен — нажмите «Забыть»."
                        )
                for problem in result["problems"]:
                    code = problem["code"]
                    node = problem.get("node_name") or "неизвестной ноде"
                    messages = {
                        "binding_missing": f"На ноде {node} клиента нет на панели, свежих данных ноды для проверки нет — повторите позже или добавьте клиента на ноду.",
                        "binding_conflict": f"На ноде {node} конфликт данных — проверьте клиента на панели.",
                        "unfinished_operation": f"На ноде {node} идёт операция #{problem.get('operation_id')} — дождитесь или закройте её в админке.",
                        "unfinished_job": f"Задание #{problem.get('job_id')} не завершено — дождитесь его или проверьте в админке.",
                        "initial_job_incomplete": "Первичное задание не завершено — проверьте его в админке.",
                        "unfinished_discovery": "Сверка не завершена — проверьте её в админке.",
                        "no_confirmed_binding": "Нет подтверждённых привязок — добавьте клиента на ноду.",
                        "identity_not_approved": "Заявка не одобрена — проверьте её в админке.",
                        "customer_inactive": "Клиент не активен — проверьте его статус в админке.",
                        "snapshot_incomplete": "Первичная настройка не завершена — устраните указанные проблемы.",
                    }
                    lines.append(messages.get(code, "Проверьте состояние клиента в админке."))
                markup = self._admin_customer_message(chat_id, customer_id, page).reply_markup
                if any(n.get("code") == "binding_absent" for n in result.get("notes", [])) or any(p["code"] == "binding_missing" for p in result["problems"]):
                    markup = {"inline_keyboard": [[{
                        "text": "🧹 Забыть «нет на панели»",
                        "callback_data": f"admin:customer-forget:{customer_id}:{page}",
                    }]] + list(markup["inline_keyboard"])}
                return [TelegramOutboundMessage(chat_id, "\n".join(lines), markup)]
            if len(parts) == 4 and parts[:2] == ["admin", "customer-forget"]:
                customer_id, page = int(parts[2]), int(parts[3])
                result = self._registry.forget_missing_bindings(customer_id, str(user_id))
                if result["forgotten"]:
                    text = "Убрал записи «нет на панели»: " + ", ".join(result["forgotten"]) + "."
                else:
                    text = "Записей «нет на панели» нет."
                if result["busy"]:
                    text += " Не тронул (есть незавершённая операция): " + ", ".join(result["busy"]) + "."
                return [TelegramOutboundMessage(
                    chat_id, text, self._admin_customer_message(chat_id, customer_id, page).reply_markup,
                )]
            if len(parts) == 4 and parts[:2] == ["admin", "customer-note"]:
                customer_id, page = int(parts[2]), int(parts[3])
                self._registry.get_customer(customer_id)
                self._registry.clear_admin_message_draft(user_id)
                self._registry.clear_admin_draft(user_id)
                self._registry.set_customer_note_draft(
                    admin_telegram_user_id=user_id,
                    customer_id=customer_id,
                    page=page,
                )
                return [TelegramOutboundMessage(
                    chat_id,
                    "Отправьте одним сообщением заметку о пользователе. До 1000 символов; её видят только администраторы.",
                    {"inline_keyboard": [[{
                        "text": "Отмена",
                        "callback_data": f"admin:customer:{customer_id}:{page}",
                    }]]},
                )]
            if len(parts) == 3 and parts[:2] == ["admin", "blocked"]:
                self._registry.clear_admin_message_draft(user_id)
                return [self._admin_blocked_message(chat_id, int(parts[2]))]
            if len(parts) == 5 and parts[:2] == ["admin", "request"]:
                target_user_id, version, page = int(parts[2]), int(parts[3]), int(parts[4])
                item = self._registry.get_pending_application(target_user_id)
                if item.row_version != version:
                    raise VersionConflictError("application is stale")
                self._registry.clear_admin_draft(user_id)
                return [self._admin_request_message(chat_id, target_user_id, page)]
            if len(parts) == 4 and parts[:2] == ["admin", "node"]:
                node_id, page = int(parts[2]), int(parts[3])
                self._registry.clear_node_bulk_action_preview(user_id)
                return [self._admin_node_message(chat_id, node_id, page)]
            if len(parts) in (4, 5) and parts[:2] == ["admin", "node-toggle"]:
                if len(parts) != 5:
                    raise VersionConflictError("node card has no version")
                node_id, version, page = int(parts[2]), int(parts[3]), int(parts[4])
                policies = {policy.node_id: policy for policy in self._registry.list_node_provisioning_policies()}
                current = policies.get(node_id)
                if (current.policy_version if current else 0) != version:
                    raise VersionConflictError("node card is stale")
                enabled = not bool(current and current.provisioning_enabled)
                compatible = False
                if enabled:
                    if not self._list_nodes or not self._get_cached_inbound_options:
                        raise TelegramRegistryError("inbound validation unavailable")
                    compatible = self._inbound_one_supports_bot_contract(node_id, self._get_cached_inbound_options(self._list_nodes()))
                policy = self._registry.set_node_provisioning_policy(
                    node_id=node_id, provisioning_enabled=enabled,
                    total_bytes=current.total_bytes if current else 0,
                    validity_days=current.validity_days if current else 0,
                    client_enabled=current.client_enabled if current else True,
                    expected_policy_version=current.policy_version if current else 0,
                    idempotency_key=f"telegram-admin-node:{update_id}:{node_id}",
                    updated_by=f"telegram:{user_id}", node_is_compatible=compatible,
                )
                state = "включена" if policy.provisioning_enabled else "выключена"
                detail = self._admin_node_message(chat_id, node_id, page)
                return [TelegramOutboundMessage(chat_id, f"TG-политика ноды {state}.\n\n{detail.text}", detail.reply_markup)]
            if len(parts) == 5 and parts[:2] == ["admin", "node-bulk"]:
                action, node_id, page = parts[2], int(parts[3]), int(parts[4])
                preview = self._registry.begin_node_bulk_action_preview(
                    admin_telegram_user_id=user_id, node_id=node_id, action=action, page=page,
                )
                if action == "add_all":
                    text = (
                        f"Добавить на TG-ноду «{preview.node_name}» всех доступных пользователей: "
                        f"{preview.target_count}?\n\nДобавление будет поставлено в очередь. "
                        f"При выборе уведомления сообщение получат до {preview.target_count} человек."
                    )
                    buttons = [
                        [{"text": "✓ Добавить и сообщить", "callback_data": f"admin:node-bulk-confirm:{action}:{node_id}:{page}:1"}],
                        [{"text": "✓ Добавить без уведомления", "callback_data": f"admin:node-bulk-confirm:{action}:{node_id}:{page}:0"}],
                    ]
                else:
                    text = (
                        f"Удалить с TG-ноды «{preview.node_name}» пользователей: {preview.target_count}?\n\n"
                        "Их записи на других нодах и сами пользователи останутся без изменений. "
                        "TG-доступность этой ноды будет выключена; удаление поставится в очередь."
                    )
                    buttons = [[{"text": "✓ Удалить всех и выключить TG", "callback_data": f"admin:node-bulk-confirm:{action}:{node_id}:{page}"}]]
                buttons.append([{"text": "Отмена", "callback_data": f"admin:node:{node_id}:{page}"}])
                return [TelegramOutboundMessage(chat_id, text, {"inline_keyboard": buttons})]
            if len(parts) in (5, 6) and parts[:2] == ["admin", "node-bulk-confirm"]:
                action, node_id, page = parts[2], int(parts[3]), int(parts[4])
                if len(parts) == 6 and (action != "add_all" or parts[5] not in ("0", "1")):
                    raise ValueError("invalid notification flag")
                result = self._registry.queue_node_bulk_action(
                    admin_telegram_user_id=user_id,
                    node_id=node_id,
                    action=action,
                    notify=len(parts) == 5 or parts[5] == "1",
                    idempotency_key=f"telegram-admin-node-bulk:{update_id}:{action}:{node_id}",
                    created_by=f"telegram:{user_id}",
                )
                detail = self._admin_node_message(chat_id, node_id, page)
                if action == "add_all":
                    outcome = f"Добавление пользователей поставлено в очередь: {result.queued_count}."
                else:
                    outcome = (
                        f"Удаление пользователей поставлено в очередь: {result.queued_count}. "
                        "TG-доступность ноды выключена."
                    )
                    if result.cancelled_attempt_count:
                        outcome += f" Отменено ожидающих добавлений: {result.cancelled_attempt_count}."
                return [TelegramOutboundMessage(chat_id, f"{outcome}\n\n{detail.text}", detail.reply_markup)]
            if len(parts) == 5 and parts[:2] == ["admin", "new"]:
                target_user_id, version, page = int(parts[2]), int(parts[3]), int(parts[4])
                item = self._registry.get_pending_application(target_user_id)
                if item.row_version != version:
                    raise VersionConflictError("application is stale")
                self._registry.set_admin_draft(
                    admin_telegram_user_id=user_id, action="new_customer_name",
                    telegram_user_id=target_user_id, expected_row_version=version, page=page,
                )
                return [self._admin_new_name_choice(chat_id, telegram_user_id=target_user_id, row_version=version, page=page, suggested_email=item.suggested_email)]
            if len(parts) == 5 and parts[:2] == ["admin", "new-use"]:
                target_user_id, version, page = int(parts[2]), int(parts[3]), int(parts[4])
                item = self._registry.get_pending_application(target_user_id)
                if item.row_version != version:
                    raise VersionConflictError("application is stale")
                self._registry.set_admin_draft(
                    admin_telegram_user_id=user_id, action="new_customer_name",
                    telegram_user_id=target_user_id, expected_row_version=version, page=page,
                    value=item.suggested_email,
                )
                return [self._admin_new_customer_preview(chat_id, telegram_user_id=target_user_id, row_version=version, page=page, email_display=item.suggested_email)]
            if len(parts) == 5 and parts[:2] == ["admin", "new-input"]:
                target_user_id, version, page = int(parts[2]), int(parts[3]), int(parts[4])
                self._registry.set_admin_draft(
                    admin_telegram_user_id=user_id, action="new_customer_name",
                    telegram_user_id=target_user_id, expected_row_version=version, page=page,
                )
                return [TelegramOutboundMessage(chat_id, "Отправьте новое имя/email для пользователя одним сообщением.")]
            if len(parts) == 5 and parts[:2] == ["admin", "new-confirm"]:
                target_user_id, version, page = int(parts[2]), int(parts[3]), int(parts[4])
                draft = self._registry.get_admin_draft(user_id)
                if not draft or draft.action != "new_customer_name" or draft.telegram_user_id != target_user_id or draft.expected_row_version != version or not draft.value:
                    raise VersionConflictError("approval draft is missing")
                result = self._registry.approve_new_application(
                    telegram_user_id=target_user_id, expected_identity_version=version, email_display=draft.value,
                    idempotency_key=f"telegram-admin-approve:{update_id}:{target_user_id}", approved_by=f"telegram:{user_id}",
                )
                self._registry.clear_admin_draft(user_id)
                return [TelegramOutboundMessage(chat_id, f"Заявка одобрена: {result.email_display}. Подготовка на {len(result.target_node_ids)} нодах поставлена в очередь.", self._admin_requests_message(chat_id, page).reply_markup)]
            if len(parts) == 5 and parts[:2] == ["admin", "existing"]:
                target_user_id, version, page = int(parts[2]), int(parts[3]), int(parts[4])
                self._registry.set_admin_draft(
                    admin_telegram_user_id=user_id, action="existing_customer_email",
                    telegram_user_id=target_user_id, expected_row_version=version, page=page,
                )
                return [TelegramOutboundMessage(chat_id, "Отправьте точный существующий service username/email одним сообщением.")]
            if len(parts) == 6 and parts[:2] == ["admin", "existing-confirm"]:
                target_user_id, version, customer_id, page = int(parts[2]), int(parts[3]), int(parts[4]), int(parts[5])
                draft = self._registry.get_admin_draft(user_id)
                customer = self._registry.get_customer(customer_id)
                if not draft or draft.action != "existing_customer_email" or draft.telegram_user_id != target_user_id or draft.expected_row_version != version or draft.value != customer.email_display:
                    raise VersionConflictError("existing customer draft is missing")
                result = self._registry.approve_existing_application(
                    telegram_user_id=target_user_id, customer_id=customer_id, expected_identity_version=version,
                    idempotency_key=f"telegram-admin-existing:{update_id}:{target_user_id}", approved_by=f"telegram:{user_id}",
                )
                self._registry.clear_admin_draft(user_id)
                return [TelegramOutboundMessage(chat_id, f"Заявка привязана к {result.email_display}.", self._admin_requests_message(chat_id, page).reply_markup)]
            if len(parts) == 5 and parts[:2] == ["admin", "existing-discovered-confirm"]:
                target_user_id, version, page = int(parts[2]), int(parts[3]), int(parts[4])
                draft = self._registry.get_admin_draft(user_id)
                if (
                    not draft or draft.action != "existing_customer_email"
                    or draft.telegram_user_id != target_user_id or draft.expected_row_version != version
                    or not draft.value or self._discover_existing is None
                ):
                    raise VersionConflictError("existing customer draft is missing")
                try:
                    discovered = self._discover_existing(draft.value)
                except ProvisioningRemoteError:
                    return [TelegramOutboundMessage(
                        chat_id,
                        "Не все ноды доступны для проверки. Можно привязать заявку локально и "
                        "поставить безопасную повторную проверку в очередь; ссылка и доступ появятся "
                        "только после полного snapshot.",
                        {"inline_keyboard": [
                            [{"text": "Поставить проверку в очередь", "callback_data": f"admin:existing-deferred-confirm:{target_user_id}:{version}:{page}"}],
                            [{"text": "← Назад", "callback_data": f"admin:request:{target_user_id}:{version}:{page}"}],
                        ]},
                    )]
                result = self._registry.adopt_discovered_existing_application(
                    telegram_user_id=target_user_id,
                    email_display=draft.value,
                    bindings=tuple(
                        DiscoveredExistingBinding(
                            node_id=item.node_id, inbound_id=item.inbound_id,
                            remote_client_id=item.remote_client_id, remote_sub_id=item.remote_sub_id,
                            remote_email=item.remote_email, enabled=item.enabled,
                        )
                        for item in discovered
                    ),
                    expected_identity_version=version,
                    idempotency_key=f"telegram-admin-adopt-existing:{update_id}:{target_user_id}",
                    approved_by=f"telegram:{user_id}",
                )
                self._registry.clear_admin_draft(user_id)
                return [TelegramOutboundMessage(chat_id, f"Заявка привязана к {result.email_display}. Найдено нод: {result.confirmed_binding_count}.", self._admin_requests_message(chat_id, page).reply_markup)]
            if len(parts) == 5 and parts[:2] == ["admin", "existing-deferred-confirm"]:
                target_user_id, version, page = int(parts[2]), int(parts[3]), int(parts[4])
                draft = self._registry.get_admin_draft(user_id)
                if (
                    not draft or draft.action != "existing_customer_email"
                    or draft.telegram_user_id != target_user_id or draft.expected_row_version != version
                    or not draft.value
                ):
                    raise VersionConflictError("existing customer draft is missing")
                result = self._registry.queue_deferred_existing_discovery(
                    telegram_user_id=target_user_id, email_display=draft.value,
                    expected_identity_version=version,
                    idempotency_key=f"telegram-admin-defer-existing:{update_id}:{target_user_id}",
                    approved_by=f"telegram:{user_id}",
                )
                self._registry.clear_admin_draft(user_id)
                return [TelegramOutboundMessage(
                    chat_id,
                    f"Заявка локально привязана к {result.email_display}. Проверка {len(result.target_node_ids)} нод поставлена в очередь; "
                    "доступ появится после полного snapshot.",
                    self._admin_requests_message(chat_id, page).reply_markup,
                )]
            if len(parts) == 5 and parts[:2] == ["admin", "reject"]:
                target_user_id, version, page = int(parts[2]), int(parts[3]), int(parts[4])
                self._registry.reject_application(telegram_user_id=target_user_id, expected_identity_version=version, idempotency_key=f"telegram-admin-reject:{version}:{target_user_id}", rejected_by=f"telegram:{user_id}")
                return [TelegramOutboundMessage(chat_id, "Заявка отклонена.", self._admin_requests_message(chat_id, page).reply_markup)]
            if len(parts) == 5 and parts[:2] == ["admin", "block"]:
                target_user_id, version, page = int(parts[2]), int(parts[3]), int(parts[4])
                self._registry.block_identity(telegram_user_id=target_user_id, expected_identity_version=version, idempotency_key=f"telegram-admin-block:{version}:{target_user_id}", blocked_by=f"telegram:{user_id}")
                return [TelegramOutboundMessage(chat_id, "Заявка заблокирована.", self._admin_requests_message(chat_id, page).reply_markup)]
            if len(parts) == 5 and parts[:2] == ["admin", "unblock"]:
                target_user_id, version, page = int(parts[2]), int(parts[3]), int(parts[4])
                self._registry.unblock_identity(telegram_user_id=target_user_id, expected_identity_version=version, idempotency_key=f"telegram-admin-unblock:{version}:{target_user_id}", unblocked_by=f"telegram:{user_id}")
                return [TelegramOutboundMessage(chat_id, "Заявка разблокирована. Доступ автоматически не выдан.", self._admin_blocked_message(chat_id, page).reply_markup)]
            if len(parts) == 5 and parts[:2] == ["admin", "customer-delete"]:
                customer_id, version, page = int(parts[2]), int(parts[3]), int(parts[4])
                customer = self._registry.get_customer(customer_id)
                if customer.row_version != version:
                    raise VersionConflictError("customer is stale")
                self._registry.set_admin_draft(admin_telegram_user_id=user_id, action="delete_customer_confirmation", customer_id=customer_id, expected_row_version=version, page=page)
                return [TelegramOutboundMessage(chat_id, f"Чтобы удалить {customer.email_display}, отправьте точный service username/email одним сообщением.")]
            if len(parts) == 5 and parts[:2] == ["admin", "customer-delete-confirm"]:
                customer_id, version, page = int(parts[2]), int(parts[3]), int(parts[4])
                draft = self._registry.get_admin_draft(user_id)
                customer = self._registry.get_customer(customer_id)
                if not draft or draft.action != "delete_customer_confirmation" or draft.customer_id != customer_id or draft.expected_row_version != version or draft.value != customer.email_display:
                    raise VersionConflictError("delete confirmation is missing")
                preview = self._registry.preview_customer_operation(customer_id=customer_id, operation_type="delete")
                if preview.expected_customer_version != version:
                    raise VersionConflictError("customer is stale")
                self._registry.queue_customer_operation(customer_id=customer_id, operation_type="delete", expected_customer_version=preview.expected_customer_version, target_snapshot_digest=preview.target_snapshot_digest, idempotency_key=f"telegram-admin-delete:{update_id}:{customer_id}", created_by=f"telegram:{user_id}")
                self._registry.clear_admin_draft(user_id)
                return [TelegramOutboundMessage(chat_id, "Удаление поставлено в очередь.", self._admin_customers_message(chat_id, page).reply_markup)]
            if len(parts) == 6 and parts[:2] == ["admin", "customer-op"]:
                customer_id, version, operation, page = int(parts[2]), int(parts[3]), parts[4], int(parts[5])
                preview = self._registry.preview_customer_operation(customer_id=customer_id, operation_type=operation)
                if preview.expected_customer_version != version:
                    raise VersionConflictError("customer is stale")
                verb = "Приостановить" if operation == "suspend" else "Возобновить"
                return [TelegramOutboundMessage(chat_id, f"{verb} пользователя? Будет затронуто нод: {len(preview.targets)}.", {"inline_keyboard": [[{"text": f"✓ {verb}", "callback_data": f"admin:customer-op-confirm:{customer_id}:{version}:{operation}:{page}"}], [{"text": "Отмена", "callback_data": f"admin:customer:{customer_id}:{page}"}]]})]
            if len(parts) == 6 and parts[:2] == ["admin", "customer-op-confirm"]:
                customer_id, version, operation, page = int(parts[2]), int(parts[3]), parts[4], int(parts[5])
                preview = self._registry.preview_customer_operation(customer_id=customer_id, operation_type=operation)
                if preview.expected_customer_version != version:
                    raise VersionConflictError("customer is stale")
                self._registry.queue_customer_operation(customer_id=customer_id, operation_type=operation, expected_customer_version=preview.expected_customer_version, target_snapshot_digest=preview.target_snapshot_digest, idempotency_key=f"telegram-admin-customer-{operation}:{version}:{customer_id}", created_by=f"telegram:{user_id}")
                verb = "Приостановка" if operation == "suspend" else "Возобновление"
                return [TelegramOutboundMessage(chat_id, f"{verb} поставлена в очередь.", self._admin_customers_message(chat_id, page).reply_markup)]
            if len(parts) in (6, 7) and parts[:2] == ["admin", "cn"]:
                if len(parts) != 7:
                    raise VersionConflictError("customer card has no version")
                customer_id, node_id, action, version, page = int(parts[2]), int(parts[3]), parts[4], int(parts[5]), int(parts[6])
                customer = self._registry.get_customer(customer_id)
                if customer.row_version != version:
                    raise VersionConflictError("customer is stale")
                if action == "add":
                    return [self._admin_node_add_choice(chat_id, customer_id, node_id, version, page)]
                operation = f"{action}_node"
                preview = self._registry.preview_customer_node_operation(customer_id=customer_id, node_id=node_id, operation_type=operation)
                return [TelegramOutboundMessage(chat_id, f"Подтвердить действие на ноде {preview.targets[0].node_name}?", {"inline_keyboard": [[{"text": "✓ Подтвердить", "callback_data": f"admin:cn-confirm:{customer_id}:{node_id}:{action}:{version}:{page}"}], [{"text": "Отмена", "callback_data": f"admin:customer:{customer_id}:{page}"}]]})]
            if len(parts) in (6, 7) and parts[:2] == ["admin", "cn-add"]:
                return self._admin_node_add_queue(chat_id, user_id, parts)
            if len(parts) in (6, 7) and parts[:2] == ["admin", "cn-confirm"]:
                if len(parts) != 7:
                    raise VersionConflictError("customer card has no version")
                customer_id, node_id, action, version, page = int(parts[2]), int(parts[3]), parts[4], int(parts[5]), int(parts[6])
                if self._registry.get_customer(customer_id).row_version != version:
                    raise VersionConflictError("customer is stale")
                operation = f"{action}_node"
                preview = self._registry.preview_customer_node_operation(customer_id=customer_id, node_id=node_id, operation_type=operation)
                self._registry.queue_customer_node_operation(customer_id=customer_id, node_id=node_id, operation_type=operation, expected_customer_version=preview.expected_customer_version, target_snapshot_digest=preview.target_snapshot_digest, idempotency_key=f"telegram-admin-node-{action}:{version}:{customer_id}:{node_id}", created_by=f"telegram:{user_id}")
                return [TelegramOutboundMessage(chat_id, "Операция на ноде поставлена в очередь.", self._admin_customer_message(chat_id, customer_id, page).reply_markup)]
        except (ValueError, LifecycleUnavailableError, NodePolicyUnavailableError, VersionConflictError, IdempotencyConflictError, TelegramRegistryError) as exc:
            logger.warning("Admin callback %s: %s", ":".join(parts[:2]), str(exc).replace("\n", " ").replace("\r", " "))
            return [TelegramOutboundMessage(chat_id, _admin_error_message(exc), self._admin_home_menu())]
        return [TelegramOutboundMessage(chat_id, "Команда администратора не распознана.", self._admin_home_menu())]

    @staticmethod
    def _approved_menu(
        locale: str = "ru", *, suspended: bool = False, show_readiness: bool = False
    ) -> dict[str, Any]:
        rows = [[{"text": button(locale, "get_access"), "callback_data": "subscription:get"}]]
        if suspended:
            rows.append([{"text": button(locale, "write_admin"), "callback_data": "support:appeal"}])
        else:
            if show_readiness:
                rows.append([{"text": button(locale, "check_ready"), "callback_data": "setup:diagnostics"}])
            rows.extend([
                [{"text": button(locale, "connection"), "callback_data": "setup:menu"}],
                [{"text": button(locale, "devices"), "callback_data": "devices:menu"}],
                [{"text": button(locale, "help"), "callback_data": "help"}],
                [
                    {"text": button(locale, "notifications"), "callback_data": "preferences:menu"},
                    {"text": button(locale, "language"), "callback_data": "language:menu"},
                ],
            ])
        return {"inline_keyboard": rows}

    @staticmethod
    def _access_choice_message(chat_id: int, locale: str) -> TelegramOutboundMessage:
        return TelegramOutboundMessage(
            chat_id,
            tr(locale, "access_choice"),
            {"inline_keyboard": [
                [{"text": button(locale, "get_link"), "callback_data": "subscription:link"}],
                [{"text": button(locale, "show_qr"), "callback_data": "subscription:qr"}],
                [{"text": button(locale, "guest_link"), "callback_data": "subscription:guest"}],
                [{"text": button(locale, "my_links"), "callback_data": "devices:menu"}],
                [{"text": button(locale, "rotate"), "callback_data": "subscription:rotate"}],
                [{"text": button(locale, "menu"), "callback_data": "menu:home"}],
            ]},
        )

    def _subscription_url(
        self,
        *,
        user_id: int,
        chat_id: int,
        subscription_device_id: int | None = None,
        rotate: bool = False,
        rotate_all: bool = False,
        locale: str = "ru",
    ) -> tuple[str | None, TelegramOutboundMessage | None]:
        access = self._registry.get_customer_access(user_id)
        decision = resolve_effective_access(
            access_status=access.access_status,
            customer_id=access.customer_id,
            email_display=access.email_display,
            customer_status=access.customer_status,
            blocked_from_status=access.blocked_from_status,
            initial_provisioning_ready=access.initial_provisioning_ready,
        )
        if decision.state == "suspended":
            return None, TelegramOutboundMessage(
                chat_id,
                tr(locale, "suspended"), self._approved_menu(locale, suspended=True),
            )
        if decision.state == "provisioning":
            return None, TelegramOutboundMessage(
                chat_id,
                tr(locale, "provisioning"), self._approved_menu(locale),
            )
        if not decision.can_receive_subscription:
            return None, TelegramOutboundMessage(chat_id, tr(locale, "not_ready"), self._approved_menu(locale))
        try:
            safe_node_ids = self._registry.safe_subscription_node_ids(access.email_display)
        except Exception:
            return None, TelegramOutboundMessage(chat_id, tr(locale, "link_preparing"), self._approved_menu(locale))
        use_local_link = False
        if safe_node_ids is not None:
            try:
                has_enabled_target = bool(safe_node_ids) and bool(
                    safe_node_ids.intersection(self._registry.enabled_node_ids())
                )
            except Exception:
                has_enabled_target = False
            if not has_enabled_target:
                return None, TelegramOutboundMessage(chat_id, tr(locale, "link_preparing"), self._approved_menu(locale))
            use_local_link = True
        else:
            try:
                use_local_link = self._registry.has_confirmed_enabled_subscription_binding(access.email_display)
            except Exception:
                use_local_link = False
        if not use_local_link:
            if not self._list_nodes or not self._get_links_filtered:
                return None, TelegramOutboundMessage(chat_id, tr(locale, "link_preparing"), self._approved_menu(locale))
            try:
                nodes = self._list_nodes()
                links = self._get_links_filtered(nodes, access.email_display, None)
            except Exception:
                links = []
            if not links:
                return None, TelegramOutboundMessage(chat_id, tr(locale, "link_preparing"), self._approved_menu(locale))
        try:
            if subscription_device_id is None:
                token_kind, token_identifier = "email", access.email_display
            else:
                device = self._registry.get_subscription_device(
                    telegram_user_id=user_id, subscription_device_id=subscription_device_id
                )
                token_kind, token_identifier = "telegram_device", device.token_identifier

            token = None
            if rotate_all:
                targets = [("email", access.email_display)] + [
                    ("telegram_device", item.token_identifier)
                    for item in self._registry.list_subscription_devices(user_id)
                ]
                for kind, identifier in targets:
                    ensure_tokens(self._registry.database_path, kind, [identifier])
                token = regenerate_tokens(
                    self._registry.database_path,
                    targets,
                    actor_type="telegram_user",
                    actor_id=str(user_id),
                    reason="self_service_all",
                )[(token_kind, token_identifier)]
            elif rotate:
                ensure_tokens(self._registry.database_path, token_kind, [token_identifier])
                token = regenerate_token(
                    self._registry.database_path,
                    token_kind,
                    token_identifier,
                    actor_type="telegram_user",
                    actor_id=str(user_id),
                    reason="self_service",
                )
            if not token:
                token = ensure_tokens(
                    self._registry.database_path, token_kind, [token_identifier]
                ).get(token_identifier)
        except Exception:
            token = None
        if not token or not self._public_base_url:
            return None, TelegramOutboundMessage(chat_id, tr(locale, "link_later"), self._approved_menu(locale))
        return f"{self._public_base_url}/api/v1/sub/{token}", None

    def _subscription_message(
        self,
        *,
        user_id: int,
        chat_id: int,
        subscription_device_id: int | None = None,
        rotate: bool = False,
        rotate_all: bool = False,
        locale: str = "ru",
    ) -> TelegramOutboundMessage:
        """Prepare a subscription URL; historical receipts are audit data, not edit targets."""
        url, unavailable = self._subscription_url(
            user_id=user_id,
            chat_id=chat_id,
            subscription_device_id=subscription_device_id,
            rotate=rotate,
            rotate_all=rotate_all,
            locale=locale,
        )
        if unavailable is not None:
            return unavailable
        assert url is not None
        token_digest = hashlib.sha256(url.rsplit("/", 1)[-1].encode("utf-8")).hexdigest()
        delivery = TelegramSubscriptionDelivery(user_id, token_digest)
        callback = "subscription:qr:primary" if subscription_device_id is None else f"subscription:qr:device:{subscription_device_id}"
        markup = self._approved_menu(locale)
        if len(url) <= 256:
            markup["inline_keyboard"].insert(0, [{"text": button(locale, "copy_link"), "copy_text": {"text": url}}])
            qr_row = 1
        else:
            qr_row = 0
        markup["inline_keyboard"].insert(qr_row, [{"text": button(locale, "show_qr"), "callback_data": callback}])
        return TelegramOutboundMessage(
            chat_id,
            f"{tr(locale, 'subscription_prefix')}\n{url}",
            markup,
            subscription_delivery=delivery,
        )

    def fallback_message(self, message: TelegramOutboundMessage) -> TelegramOutboundMessage | None:
        """Retry an uneditable response as a new message."""

        if message.edit_message_id is None:
            return None
        return replace(
            message,
            edit_message_id=None,
        )

    def record_outbound_delivery(self, message: TelegramOutboundMessage, message_id: int | None) -> None:
        """Record delivery coordinates after Telegram confirms the send or edit."""

        if isinstance(message_id, bool) or not isinstance(message_id, int) or message_id <= 0:
            return
        if message.window_user_id is not None:
            self._registry.set_interface_window(
                telegram_user_id=message.window_user_id,
                message_id=message_id,
                has_text=message.photo_png is None,
            )
        delivery = message.subscription_delivery
        if delivery is not None:
            self._registry.record_subscription_message_delivery(
                telegram_user_id=delivery.telegram_user_id,
                token_digest=delivery.token_digest,
                chat_id=message.chat_id,
                message_id=message_id,
            )

    @staticmethod
    def _setup_menu(chat_id: int, locale: str = "ru") -> TelegramOutboundMessage:
        return TelegramOutboundMessage(
            chat_id,
            tr(locale, "setup_menu"),
            {"inline_keyboard": [
                [{"text": "🤖 Android", "callback_data": "setup:android"}, {"text": "🍏 iPhone / iPad", "callback_data": "setup:ios"}],
                [{"text": "💻 Компьютер" if locale == "ru" else "💻 Computer", "callback_data": "setup:desktop"}],
                [{"text": button(locale, "menu"), "callback_data": "menu:home"}],
            ]},
        )

    @classmethod
    def _setup_guide(cls, chat_id: int, platform: str, locale: str = "ru") -> TelegramOutboundMessage:
        if platform not in cls._SETUP_APPLICATIONS:
            return TelegramOutboundMessage(chat_id, tr(locale, "unavailable"), cls._approved_menu(locale))
        apps = cls._SETUP_APPLICATIONS[platform]
        buttons = [[{"text": name, "url": url}] for name, url in apps]
        buttons.extend((
            [{"text": button(locale, "get_access"), "callback_data": "subscription:get"}],
            [{"text": button(locale, "repeat_guide"), "callback_data": f"setup:{platform}"}],
            [{"text": button(locale, "devices"), "callback_data": "devices:menu"}],
            [{"text": button(locale, "menu"), "callback_data": "menu:home"}],
        ))
        return TelegramOutboundMessage(
            chat_id,
            tr(locale, "setup_guide"),
            {"inline_keyboard": buttons},
        )

    def _setup_qr_message(
        self,
        *,
        user_id: int,
        chat_id: int,
        subscription_device_id: int | None = None,
        return_callback: str = "subscription:get",
        locale: str = "ru",
    ) -> TelegramOutboundMessage:
        url, unavailable = self._subscription_url(
            user_id=user_id,
            chat_id=chat_id,
            subscription_device_id=subscription_device_id,
            locale=locale,
        )
        if unavailable is not None:
            return unavailable
        assert url is not None
        return self._qr_message_from_url(
            chat_id=chat_id,
            url=url,
            caption=tr(locale, "qr_caption"),
            return_callback=return_callback,
            locale=locale,
        )

    def _qr_message_from_url(
        self, *, chat_id: int, url: str, caption: str, return_callback: str, locale: str
    ) -> TelegramOutboundMessage:
        try:
            png = build_subscription_qr_png(url)
        except TelegramQrError:
            return TelegramOutboundMessage(chat_id, tr(locale, "qr_failed"), self._approved_menu(locale))
        return TelegramOutboundMessage(
            chat_id,
            caption,
            {"inline_keyboard": [
                [{"text": button(locale, "delete_qr"), "callback_data": "qr:delete"}],
                [{"text": button(locale, "menu"), "callback_data": return_callback}],
            ]},
            photo_png=png,
            photo_filename="access-qr.png",
        )

    def _approved_status(self, user_id: int, chat_id: int, locale: str = "ru") -> TelegramOutboundMessage:
        access = self._registry.get_customer_access(user_id)
        if access.access_status != "approved" or not access.customer_status:
            return TelegramOutboundMessage(chat_id, tr(locale, "status_waiting"))
        lifetime = self._registry.get_customer_traffic(access.customer_id) if access.customer_id is not None else None
        if lifetime is None or not lifetime.last_observed_at:
            traffic_line = tr(locale, "traffic_empty")
        else:
            traffic_line = tr(
                locale,
                "traffic_known",
                traffic=html.escape(self._format_bytes(lifetime.lifetime_bytes, locale)),
                updated=html.escape(self._format_traffic_updated(lifetime.last_observed_at, locale)),
            )
        status_labels = {
            "active": ("✅ <b>Доступ работает</b>", "✅ <b>Access is working</b>"),
            "suspended": ("⏸ <b>Доступ приостановлен</b>", "⏸ <b>Access is suspended</b>"),
            "suspend_partial": ("⏸ <b>Доступ приостановлен частично</b>", "⏸ <b>Access is partially suspended</b>"),
            "provisioning": ("⏳ <b>Доступ готовится</b>", "⏳ <b>Access is being prepared</b>"),
        }
        status_key = access.customer_status if access.customer_status in status_labels else "unknown"
        status_text = status_labels.get(status_key, ("😕 <b>Доступ сейчас недоступен</b>", "😕 <b>Access is unavailable right now</b>"))[0 if locale != "en" else 1]
        hint = ""
        if access.customer_status == "active":
            hint = (
                "\n\n<b>Подключаетесь в первый раз?</b>\n1️⃣ «📖 Как подключить»: поставьте приложение\n2️⃣ «🔑 Мой доступ»: возьмите ссылку\n3️⃣ Добавьте ссылку в приложение и включите его"
                if locale != "en"
                else "\n\n<b>Connecting for the first time?</b>\n1️⃣ “📖 How to connect”: install an app\n2️⃣ “🔑 My access”: get the link\n3️⃣ Add the link in the app and turn it on"
            )
        return TelegramOutboundMessage(
            chat_id,
            tr(
                locale,
                "status_access",
                status=status_text,
                traffic=traffic_line,
                hint=hint,
            ),
            self._approved_menu(
                locale,
                suspended=access.customer_status in {"suspended", "suspend_partial"},
                show_readiness=access.customer_status == "active" and not access.initial_provisioning_ready,
            ),
            parse_mode="HTML",
        )

    def _preferences_message(self, user_id: int, chat_id: int, locale: str = "ru") -> TelegramOutboundMessage:
        preferences = self._registry.get_notification_preferences(user_id)
        on, off = ("enabled", "disabled") if locale == "en" else ("включены", "выключены")
        turn_off, turn_on = ("Disable", "Enable") if locale == "en" else ("Выключить", "Включить")
        background_state = on if preferences.background_notifications_enabled else off
        expiry_state = on if preferences.expiry_reminders_enabled else off
        traffic_state = on if preferences.traffic_reminders_enabled else off
        background_action = turn_off if preferences.background_notifications_enabled else turn_on
        expiry_action = turn_off if preferences.expiry_reminders_enabled else turn_on
        traffic_action = turn_off if preferences.traffic_reminders_enabled else turn_on
        thresholds = ", ".join(f"{value}%" for value in preferences.traffic_reminder_thresholds) or "—"
        return TelegramOutboundMessage(
            chat_id,
            tr(
                locale,
                "preferences",
                background=background_state,
                expiry=expiry_state,
                traffic=traffic_state,
                traffic_thresholds=thresholds,
            ),
            {"inline_keyboard": [
                [{"text": tr(locale, "preference_background_action", action=background_action), "callback_data": "preferences:toggle-background"}],
                [{"text": tr(locale, "preference_expiry_action", action=expiry_action), "callback_data": "preferences:toggle-expiry"}],
                [{"text": tr(locale, "preference_traffic_action", action=traffic_action), "callback_data": "preferences:toggle-traffic"}],
                [{"text": button(locale, "traffic_thresholds"), "callback_data": "preferences:traffic-thresholds"}],
                [{"text": button(locale, "menu"), "callback_data": "menu:home"}],
            ]},
        )

    @staticmethod
    def _required_introduction_message(chat_id: int, locale: str = "ru") -> TelegramOutboundMessage:
        return TelegramOutboundMessage(
            chat_id,
            tr(locale, "required_intro"),
        )

    def _diagnostics_message(self, user_id: int, chat_id: int, locale: str = "ru") -> TelegramOutboundMessage:
        access = self._registry.get_customer_access(user_id)
        decision = resolve_effective_access(
            access_status=access.access_status,
            customer_id=access.customer_id,
            email_display=access.email_display,
            customer_status=access.customer_status,
            blocked_from_status=access.blocked_from_status,
            initial_provisioning_ready=access.initial_provisioning_ready,
        )
        if decision.state == "provisioning":
            text = tr(locale, "diagnostics_provisioning")
        elif decision.can_receive_subscription:
            text = tr(locale, "diagnostics_ready")
        elif decision.state == "suspended":
            text = tr(locale, "diagnostics_suspended")
        else:
            text = tr(locale, "diagnostics_other")
        return TelegramOutboundMessage(
            chat_id,
            text,
            {"inline_keyboard": [[{"text": button(locale, "menu"), "callback_data": "menu:home"}]]},
        )

    @staticmethod
    def _diagnostics_menu(chat_id: int, locale: str) -> TelegramOutboundMessage:
        return TelegramOutboundMessage(
            chat_id,
            tr(locale, "diagnostics_menu"),
            {"inline_keyboard": [
                [{"text": "📲 Приложение не принимает ссылку" if locale == "ru" else "📲 The app does not accept the link", "callback_data": "diagnostics:import"}],
                [{"text": "🔌 Не подключается" if locale == "ru" else "🔌 Will not connect", "callback_data": "diagnostics:connection"}],
                [{"text": "🌐 Работает, но не всё открывается" if locale == "ru" else "🌐 Works, but some things do not open", "callback_data": "diagnostics:routes"}],
                [{"text": button(locale, "back_help"), "callback_data": "help"}],
            ]},
        )

    @staticmethod
    def _diagnostics_guidance(chat_id: int, issue: str, locale: str) -> TelegramOutboundMessage:
        key = {
            "import": "diagnostics_import",
            "connection": "diagnostics_connection",
            "routes": "diagnostics_routes",
        }.get(issue)
        if key is None:
            return TelegramOutboundMessage(chat_id, tr(locale, "unavailable"))
        category = "directions" if issue == "routes" else "connection"
        return TelegramOutboundMessage(
            chat_id,
            tr(locale, key),
            {"inline_keyboard": [
                [{"text": button(locale, "support"), "callback_data": f"support:category:{category}"}],
                [{"text": button(locale, "diagnostics"), "callback_data": "diagnostics:menu"}],
                [{"text": button(locale, "menu"), "callback_data": "menu:home"}],
            ]},
        )

    @staticmethod
    def _guest_link_menu(chat_id: int, locale: str) -> TelegramOutboundMessage:
        return TelegramOutboundMessage(
            chat_id,
            tr(locale, "guest_link_menu"),
            {"inline_keyboard": (
                [[{"text": f"{hours} ч." if locale == "ru" else f"{hours} h", "callback_data": f"subscription:guest:{hours}"}]
                for hours in (1, 3, 6, 12, 24)]
                + [[{"text": button(locale, "menu"), "callback_data": "menu:home"}]]
            )},
        )

    def _guest_link_ready_message(
        self, *, chat_id: int, guest: TelegramGuestSubscriptionLink, locale: str
    ) -> TelegramOutboundMessage:
        assert guest.token is not None
        expires_at = datetime.fromtimestamp(guest.expires_at, tz=timezone.utc).strftime("%d.%m %H:%M UTC")
        url = f"{self._public_base_url}/api/v1/guest-sub/{guest.token}"
        rows: list[list[dict[str, Any]]] = []
        if len(url) <= 256:
            rows.append([{"text": button(locale, "copy_link"), "copy_text": {"text": url}}])
        rows.extend([
            [{"text": button(locale, "show_qr"), "callback_data": f"guest:qr:{guest.guest_link_id}"}],
            [{"text": button(locale, "revoke"), "callback_data": f"guest:revoke:{guest.guest_link_id}"}],
            [{"text": button(locale, "devices"), "callback_data": "devices:menu"}],
            [{"text": button(locale, "menu"), "callback_data": "menu:home"}],
        ])
        return TelegramOutboundMessage(
            chat_id,
            tr(locale, "guest_link_ready", expires_at=expires_at, url=url),
            {"inline_keyboard": rows},
        )

    def _guest_link_message(
        self, *, user_id: int, chat_id: int, duration_hours: int, locale: str
    ) -> TelegramOutboundMessage:
        if not self._public_base_url:
            return TelegramOutboundMessage(chat_id, tr(locale, "link_later"), self._approved_menu(locale))
        guest = self._registry.create_guest_subscription_link(
            telegram_user_id=user_id, duration_hours=duration_hours
        )
        return self._guest_link_ready_message(chat_id=chat_id, guest=guest, locale=locale)

    def _guest_qr_message(
        self, *, user_id: int, chat_id: int, guest_link_id: int, locale: str
    ) -> TelegramOutboundMessage:
        try:
            guest = self._registry.get_guest_subscription_link(
                telegram_user_id=user_id, guest_link_id=guest_link_id
            )
        except (ValueError, TelegramRegistryError):
            return TelegramOutboundMessage(chat_id, tr(locale, "unavailable"), self._approved_menu(locale))
        if not self._public_base_url:
            return TelegramOutboundMessage(chat_id, tr(locale, "link_later"), self._approved_menu(locale))
        assert guest.token is not None
        expires_at = datetime.fromtimestamp(guest.expires_at, tz=timezone.utc).strftime("%d.%m %H:%M UTC")
        url = f"{self._public_base_url}/api/v1/guest-sub/{guest.token}"
        return self._qr_message_from_url(
            chat_id=chat_id,
            url=url,
            caption=tr(locale, "guest_qr_caption", expires_at=expires_at),
            return_callback="devices:menu",
            locale=locale,
        )

    def _subscription_link_choice_message(
        self, *, user_id: int, chat_id: int, locale: str
    ) -> TelegramOutboundMessage:
        devices = self._registry.list_subscription_devices(user_id)
        buttons = [[{"text": "📱 " + ("Основное устройство" if locale == "ru" else "Primary device"), "callback_data": "subscription:link:primary"}]]
        buttons.extend(
            [{"text": f"📱 {item.label[:40]}", "callback_data": f"subscription:link:device:{item.device_id}"}]
            for item in devices
        )
        buttons.extend((
            [{"text": button(locale, "new_device"), "callback_data": "subscription:link:new"}],
            [{"text": button(locale, "menu"), "callback_data": "subscription:get"}],
        ))
        return TelegramOutboundMessage(chat_id, tr(locale, "link_device_choice"), {"inline_keyboard": buttons})

    def _subscription_rotate_choice_message(
        self, *, user_id: int, chat_id: int, locale: str
    ) -> TelegramOutboundMessage:
        devices = self._registry.list_subscription_devices(user_id)
        buttons = [[{"text": "📱 " + ("Основное устройство" if locale == "ru" else "Primary device"), "callback_data": "subscription:rotate:primary"}]]
        buttons.extend(
            [{"text": f"📱 {item.label[:40]}", "callback_data": f"subscription:rotate:device:{item.device_id}"}]
            for item in devices
        )
        buttons.extend((
            [{"text": button(locale, "rotate_all"), "callback_data": "subscription:rotate:all"}],
            [{"text": button(locale, "menu"), "callback_data": "subscription:get"}],
        ))
        return TelegramOutboundMessage(chat_id, tr(locale, "rotate_device_choice"), {"inline_keyboard": buttons})

    @staticmethod
    def _device_label(locale: str) -> str:
        return "Новое устройство" if locale == "ru" else "New device"

    def _devices_message(self, user_id: int, chat_id: int, locale: str) -> TelegramOutboundMessage:
        devices = self._registry.list_logical_devices(user_id, include_inactive=False)
        subscription_devices = self._registry.list_subscription_devices(user_id)
        active_label = "активно" if locale == "ru" else "active"
        lines = [tr(locale, "devices"), ""]
        buttons: list[list[dict[str, str]]] = []
        for item in devices:
            if item.kind == "primary":
                details = active_label
                prefix = "📱"
            elif item.status == "active" and item.expires_at is not None:
                details = (
                    ("активно до " if locale == "ru" else "active until ")
                    + datetime.fromtimestamp(item.expires_at, tz=timezone.utc).strftime("%d.%m %H:%M UTC")
                )
                prefix = "👋"
            else:
                continue
            lines.append(f"{prefix} {item.label} — {details}")
            if item.kind == "primary":
                buttons.append([{
                    "text": f"📱 {item.label[:30]}",
                    "callback_data": "subscription-primary:menu",
                }])
            else:
                buttons.append([{
                    "text": f"{button(locale, 'rename_symbol')} {item.label[:30]}",
                    "callback_data": f"device:rename:{item.device_id}",
                }])
            if item.kind == "guest" and item.status == "active" and item.guest_link_id is not None:
                buttons.append([{
                    "text": f"{button(locale, 'show_link')} · {item.label[:26]}",
                    "callback_data": f"guest:link:{item.guest_link_id}",
                }])
                buttons.append([{
                    "text": f"{button(locale, 'show_qr')} · {item.label[:26]}",
                    "callback_data": f"guest:qr:{item.guest_link_id}",
                }])
                buttons.append([{
                    "text": f"{button(locale, 'revoke')} · {item.label[:26]}",
                    "callback_data": f"guest:revoke:{item.guest_link_id}",
                }])
        for item in subscription_devices:
            lines.append(f"📱 {item.label} — {active_label}")
            buttons.append([{
                "text": f"📱 {item.label[:30]}",
                "callback_data": f"subscription-device:menu:{item.device_id}",
            }])
        buttons.extend((
            [{"text": button(locale, "new_device"), "callback_data": "subscription:link:new"}],
            [{"text": button(locale, "guest_link"), "callback_data": "subscription:guest"}],
            [{"text": button(locale, "menu"), "callback_data": "menu:home"}],
        ))
        return TelegramOutboundMessage(chat_id, "\n".join(lines), {"inline_keyboard": buttons})

    def _primary_subscription_actions_message(
        self, *, user_id: int, chat_id: int, locale: str
    ) -> TelegramOutboundMessage:
        primary = next(
            (item for item in self._registry.list_logical_devices(user_id, include_inactive=False) if item.kind == "primary"),
            None,
        )
        if primary is None:
            raise TelegramRegistryError("primary logical device is missing")
        return TelegramOutboundMessage(
            chat_id,
            tr(locale, "device_actions", label=primary.label),
            {"inline_keyboard": [
                [{"text": button(locale, "show_link"), "callback_data": "subscription:link:primary"}],
                [{"text": button(locale, "show_qr"), "callback_data": "subscription:qr:primary"}],
                [{"text": button(locale, "rename"), "callback_data": f"device:rename:{primary.device_id}"}],
                [{"text": button(locale, "rotate"), "callback_data": "subscription:rotate:primary"}],
                [{"text": button(locale, "menu"), "callback_data": "devices:menu"}],
            ]},
        )

    def _subscription_device_actions_message(
        self, *, user_id: int, chat_id: int, subscription_device_id: int, locale: str
    ) -> TelegramOutboundMessage:
        device = self._registry.get_subscription_device(
            telegram_user_id=user_id, subscription_device_id=subscription_device_id
        )
        return TelegramOutboundMessage(
            chat_id,
            tr(locale, "device_actions", label=device.label),
            {"inline_keyboard": [
                [{"text": button(locale, "show_link"), "callback_data": f"subscription:link:device:{device.device_id}"}],
                [{"text": button(locale, "show_qr"), "callback_data": f"subscription:qr:device:{device.device_id}"}],
                [{"text": button(locale, "rename"), "callback_data": f"subscription-device:rename:{device.device_id}"}],
                [{"text": button(locale, "revoke"), "callback_data": f"subscription-device:revoke:{device.device_id}"}],
                [{"text": button(locale, "menu"), "callback_data": "devices:menu"}],
            ]},
        )

    def _traffic_thresholds_message(self, user_id: int, chat_id: int, locale: str) -> TelegramOutboundMessage:
        preferences = self._registry.get_notification_preferences(user_id)
        selected = set(preferences.traffic_reminder_thresholds)
        rows = [
            [{
                "text": f"{'✓' if threshold in selected else '○'} {threshold}%",
                "callback_data": f"preferences:traffic-threshold:{threshold}",
            }]
            for threshold in (50, 80, 95, 100)
        ]
        rows.append([{"text": button(locale, "menu"), "callback_data": "preferences:menu"}])
        return TelegramOutboundMessage(chat_id, tr(locale, "traffic_thresholds"), {"inline_keyboard": rows})

    def _service_status_message(self, chat_id: int, locale: str) -> TelegramOutboundMessage:
        notice = self._registry.get_service_notice()
        text = (
            tr(locale, "service_status_notice", body=notice.body)
            if notice.is_active and notice.body
            else tr(locale, "service_status_normal")
        )
        return TelegramOutboundMessage(
            chat_id, text,
            {"inline_keyboard": [[{"text": button(locale, "back_help"), "callback_data": "help"}]]},
        )

    @staticmethod
    def _quality_menu(chat_id: int, locale: str) -> TelegramOutboundMessage:
        labels = {
            "ok": "👍 Всё хорошо" if locale == "ru" else "👍 Everything is good",
            "slow": "🐢 Медленно" if locale == "ru" else "🐢 Slow",
            "connection": "🔌 Не подключается" if locale == "ru" else "🔌 Will not connect",
            "routes": "🌐 Работает не везде" if locale == "ru" else "🌐 Does not work everywhere",
        }
        rows = [[{"text": labels[kind], "callback_data": f"quality:kind:{kind}"}] for kind in labels]
        rows.append([{"text": button(locale, "back_help"), "callback_data": "help"}])
        return TelegramOutboundMessage(chat_id, tr(locale, "quality_menu"), {"inline_keyboard": rows})

    @staticmethod
    def _quality_platform_menu(chat_id: int, kind: str, locale: str) -> TelegramOutboundMessage:
        rows = [
            [{"text": "🤖 Android", "callback_data": f"quality:platform:{kind}:android"}],
            [{"text": "🍏 iPhone / iPad", "callback_data": f"quality:platform:{kind}:ios"}],
            [{"text": "💻 Компьютер" if locale == "ru" else "💻 Computer", "callback_data": f"quality:platform:{kind}:desktop"}],
            [{"text": "Другое" if locale == "ru" else "Other", "callback_data": f"quality:platform:{kind}:other"}],
            [{"text": button(locale, "quality"), "callback_data": "quality:menu"}],
        ]
        return TelegramOutboundMessage(chat_id, tr(locale, "quality_platform"), {"inline_keyboard": rows})

    def _help_message(self, chat_id: int, locale: str = "ru") -> TelegramOutboundMessage:
        notice = self._registry.get_service_notice()
        notice_label = "Temporary notice" if locale == "en" else "Временное сообщение"
        notice_text = f"\n\n{notice_label}:\n{notice.body}" if notice.is_active and notice.body else ""
        return TelegramOutboundMessage(
            chat_id,
            tr(locale, "help") + notice_text,
            {"inline_keyboard": [
                [{"text": button(locale, "connection"), "callback_data": "setup:menu"}],
                [{"text": button(locale, "diagnostics"), "callback_data": "diagnostics:menu"}],
                [{"text": button(locale, "quality"), "callback_data": "quality:menu"}],
                [{"text": button(locale, "status"), "callback_data": "service:status"}],
                [{"text": button(locale, "support"), "callback_data": "support:menu"}],
                [{"text": button(locale, "menu"), "callback_data": "menu:home"}],
            ]},
        )

    @classmethod
    def _support_category_message(cls, chat_id: int, locale: str = "ru") -> TelegramOutboundMessage:
        rows = [
            [{"text": support_category(locale, category) or category, "callback_data": f"support:category:{category}"}]
            for category in cls._SUPPORT_CATEGORIES
        ]
        rows.append([{"text": button(locale, "back_help"), "callback_data": "help"}])
        return TelegramOutboundMessage(
            chat_id,
            tr(locale, "support_menu"),
            {"inline_keyboard": rows},
        )

    def _take_over_window(
        self, messages: list[TelegramOutboundMessage], update: dict[str, Any]
    ) -> list[TelegramOutboundMessage]:
        """A retry always arrives as a new message, so it must replace the window."""

        actor = _private_actor(update)
        if actor is None:
            return messages
        target_index = next((i for i, message in enumerate(messages)
                             if message.chat_id == actor[1] and not message.photo_file_ids), None)
        if target_index is None:
            return messages
        messages[target_index] = replace(messages[target_index], window_user_id=actor[0])
        window = self._registry.get_interface_window(actor[0])
        stale = {window[0]} if window is not None else set()
        # A typed message is left alone: its keep_user_message flag is not stored for retries.
        if isinstance(update.get("callback_query"), dict) and actor[6] is not None:
            stale.add(actor[6])
        return messages + [
            TelegramOutboundMessage(actor[1], "", delete_message_id=message_id, best_effort=True)
            for message_id in sorted(stale)
        ]

    def handle_update(self, update: dict[str, Any]) -> list[TelegramOutboundMessage]:
        """Return the durable retry response before handling an update again."""

        update_id = update.get("update_id")
        if isinstance(update_id, bool) or not isinstance(update_id, int) or update_id <= 0:
            return []
        pending = self._registry.pending_update_responses(update_id)
        if pending:
            return self._take_over_window([
                TelegramOutboundMessage(
                    chat_id=chat_id,
                    text=text,
                    reply_markup=markup,
                    photo_file_ids=photos,
                    update_response_update_id=update_id,
                    update_response_index=index,
                )
                for index, chat_id, text, markup, photos in pending
            ], update)

        messages = self._handle_new_update(update)
        if not messages:
            return []
        actor = _private_actor(update)
        language_code = actor[2].get("language_code") if actor is not None else None
        locale = normalize_telegram_locale(language_code) if isinstance(language_code, str) else "ru"
        messages = self._apply_window(messages, update, actor, locale)
        retry_messages = [
            self._retry_safe_message(message, locale)
            for message in messages
            if not message.best_effort
        ]
        if retry_messages:
            self._registry.store_update_responses(
                update_id=update_id,
                responses=[
                    (message.chat_id, message.text, message.reply_markup, message.photo_file_ids)
                    for message in retry_messages
                ],
            )
        result: list[TelegramOutboundMessage] = []
        response_index = 0
        for message in messages:
            if message.best_effort:
                result.append(replace(message, update_response_update_id=None, update_response_index=None))
                continue
            result.append(replace(
                message,
                update_response_update_id=update_id,
                update_response_index=response_index,
            ))
            response_index += 1
        return result

    def _apply_window(
        self,
        messages: list[TelegramOutboundMessage],
        update: dict[str, Any],
        actor: tuple[int, int, dict[str, Any], str | None, str | None, str | None, int | None] | None,
        locale: str,
    ) -> list[TelegramOutboundMessage]:
        if actor is None or not messages:
            return messages
        target_index = next(
            (
                index
                for index, message in enumerate(messages)
                if message.chat_id == actor[1] and message.delete_message_id is None
                and message.photo_file_ids is None
            ),
            None,
        )
        if target_index is None:
            return messages
        user_id, chat_id, _, text, callback_data, _, source_message_id = actor
        window = self._registry.get_interface_window(user_id)
        target = messages[target_index]
        delete_ids = {
            message.delete_message_id
            for message in messages
            if message.chat_id == chat_id and message.delete_message_id is not None
        }

        def append_delete(message_id: int | None) -> None:
            if message_id is None or message_id in delete_ids:
                return
            messages.append(TelegramOutboundMessage(
                chat_id=chat_id,
                text="",
                delete_message_id=message_id,
                best_effort=True,
            ))
            delete_ids.add(message_id)

        callback = update.get("callback_query")
        if isinstance(callback, dict):
            source = callback.get("message") if isinstance(callback.get("message"), dict) else {}
            source_has_text = isinstance(source.get("text"), str) and bool(source.get("text"))
            source_already_deleted = source_message_id is not None and source_message_id in delete_ids
            if source_message_id is not None and not source_already_deleted:
                if callback_data in {"admin:broadcast-preview", "admin:message-preview"}:
                    messages[target_index] = replace(target, edit_message_id=None)
                    append_delete(source_message_id)
                elif source_has_text and target.photo_png is None:
                    messages[target_index] = replace(target, edit_message_id=source_message_id)
                else:
                    messages[target_index] = replace(target, edit_message_id=None)
                    if not target.keep_source_message:
                        append_delete(source_message_id)
            else:
                messages[target_index] = replace(target, edit_message_id=None)
            if window is not None and window[0] != source_message_id:
                append_delete(window[0])
        else:
            command = isinstance(text, str) and text.strip().startswith("/")
            if command or target.keep_user_message:
                messages[target_index] = replace(target, edit_message_id=None)
                if window is not None:
                    append_delete(window[0])
                if source_message_id is not None and not target.keep_user_message:
                    append_delete(source_message_id)
            elif window is not None and window[1] and target.photo_png is None:
                messages[target_index] = replace(target, edit_message_id=window[0])
                append_delete(source_message_id)
            else:
                messages[target_index] = replace(target, edit_message_id=None)
                if window is not None:
                    append_delete(window[0])
                append_delete(source_message_id)

        target = replace(messages[target_index], window_user_id=user_id)
        callback_data = callback_data or ""
        if target.reply_markup is None and target.delete_message_id is None:
            if callback_data.startswith("admin:") or (callback is None and user_id == self._primary_admin_id):
                navigation_markup = {"inline_keyboard": [[{"text": "← Назад", "callback_data": "admin:home"}]]}
            else:
                try:
                    access_status = self._registry.get_customer_access(user_id).access_status
                except TelegramRegistryError:
                    access_status = None
                navigation_markup = (
                    {"inline_keyboard": [[{"text": button(locale, "menu"), "callback_data": "menu:home"}]]}
                    if access_status == "approved" else None
                )
            if navigation_markup is not None:
                target = replace(target, reply_markup=navigation_markup)
        messages[target_index] = target
        return messages

    @staticmethod
    def _retry_safe_message(message: TelegramOutboundMessage, locale: str) -> TelegramOutboundMessage:
        """Never persist subscription URLs, QR bytes or mutable edit targets."""

        has_copy_button = False
        has_subscription_url = "/api/v1/sub/" in message.text or "/api/v1/guest-sub/" in message.text
        markup = message.reply_markup
        if isinstance(markup, dict) and isinstance(markup.get("inline_keyboard"), list):
            has_copy_button = any(
                isinstance(item, dict) and isinstance(item.get("copy_text"), dict)
                for row in markup["inline_keyboard"] if isinstance(row, list)
                for item in row
            )
        if (
            message.subscription_delivery is None
            and message.photo_png is None
            and message.delete_message_id is None
            and not has_copy_button
            and not has_subscription_url
        ):
            if message.edit_message_id is not None:
                return replace(message, edit_message_id=None)
            return message
        text = (
            "We could not deliver that response. Open the menu and request it again."
            if locale == "en"
            else "Не удалось доставить ответ. Откройте меню и запросите его ещё раз."
        )
        return TelegramOutboundMessage(message.chat_id, text)

    def mark_update_response_delivered(self, message: TelegramOutboundMessage) -> None:
        if message.update_response_update_id is None or message.update_response_index is None:
            return
        self._registry.mark_update_response_delivered(
            update_id=message.update_response_update_id,
            response_index=message.update_response_index,
        )

    def retry_update_response(self, message: TelegramOutboundMessage) -> None:
        if message.update_response_update_id is None or message.update_response_index is None:
            return
        self._registry.retry_update_response(
            update_id=message.update_response_update_id,
            response_index=message.update_response_index,
        )

    def _handle_new_update(self, update: dict[str, Any]) -> list[TelegramOutboundMessage]:
        update_id = update.get("update_id")
        if isinstance(update_id, bool) or not isinstance(update_id, int) or update_id <= 0:
            return []
        actor = _private_actor(update)
        if actor is None:
            return []
        user_id, chat_id, sender, text, callback_data, phone_number, source_message_id = actor
        language_code = sender.get("language_code")
        locale_hint = normalize_telegram_locale(language_code) if isinstance(language_code, str) else None
        update_type = "callback_query" if callback_data is not None else "message"
        digest_source = {
            "update_id": update_id,
            "user_id": user_id,
            "chat_id": chat_id,
            "text": text,
            "callback": callback_data,
        }
        digest = hashlib.sha256(
            json.dumps(digest_source, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        # The durable update row has an FK to identity. Upsert the immutable
        # numeric identity first; a duplicate update can only refresh display
        # metadata and still cannot create a second application.
        identity = self._registry.get_or_create_identity(
            telegram_user_id=user_id,
            chat_id=chat_id,
            username=sender.get("username") if isinstance(sender.get("username"), str) else None,
            first_name=sender.get("first_name") if isinstance(sender.get("first_name"), str) else None,
            last_name=sender.get("last_name") if isinstance(sender.get("last_name"), str) else None,
            phone_number=phone_number,
            locale=locale_hint,
        )
        locale = self._registry.get_locale(user_id)
        if not self._registry.claim_update(
            update_id=update_id,
            telegram_user_id=user_id,
            update_type=update_type,
            payload_digest=digest,
        ):
            return []
        # Closing a notice must not alter drafts or be blocked by access checks.
        if callback_data == "notice:close":
            if source_message_id is None:
                return []
            return [TelegramOutboundMessage(
                chat_id, "", delete_message_id=source_message_id, best_effort=True
            )]
        admin_response = self._handle_admin(
            user_id=user_id,
            chat_id=chat_id,
            update_id=update_id,
            text=text,
            callback_data=callback_data,
            message=update.get("message") if isinstance(update.get("message"), dict) else None,
        )
        if admin_response is not None:
            return admin_response
        if identity.access_status == "blocked":
            return [TelegramOutboundMessage(chat_id, tr(locale, "unavailable"))]

        def no_op(message: TelegramOutboundMessage) -> list[TelegramOutboundMessage]:
            outcome = self._registry.record_unapproved_noop(user_id)
            if outcome.auto_blocked:
                return [TelegramOutboundMessage(chat_id, tr(locale, "unavailable"))]
            if outcome.suppress_response:
                return []
            return [message]

        if text and text.strip().startswith("/start"):
            if identity.access_status == "approved":
                return [self._approved_status(user_id, chat_id, locale)]
            activated = self._registry.activate_preapproval(user_id)
            if activated is not None:
                return [self._approved_status(user_id, chat_id, locale)]
            if identity.access_status == "pending":
                return no_op(TelegramOutboundMessage(chat_id, tr(locale, "pending_wait")))
            if self._registry.request_required_introduction(user_id):
                return [self._required_introduction_message(chat_id, locale)]
            return no_op(TelegramOutboundMessage(chat_id, tr(locale, "unavailable")))

        if callback_data == "registration:intro":
            if identity.access_status in {"eligible", "rejected"}:
                self._registry.request_required_introduction(user_id)
                return [self._required_introduction_message(chat_id, locale)]
            if identity.access_status == "pending":
                return [
                    TelegramOutboundMessage(
                        chat_id,
                        tr(locale, "intro_required"),
                    )
                ]
            return no_op(TelegramOutboundMessage(chat_id, tr(locale, "intro_not_required")))

        if identity.access_status == "approved":
            access = self._registry.get_customer_access(user_id)
            device_draft_id = self._registry.get_logical_device_draft(user_id)
            subscription_device_draft_id = self._registry.get_subscription_device_draft(user_id)
            if text and subscription_device_draft_id is not None and not text.strip().startswith("/"):
                try:
                    self._registry.set_subscription_device_label(
                        telegram_user_id=user_id,
                        subscription_device_id=subscription_device_draft_id,
                        label=text,
                    )
                except TelegramRegistryError:
                    return [TelegramOutboundMessage(
                        chat_id, tr(locale, "device_rename_invalid"), keep_user_message=True
                    )]
                self._registry.clear_subscription_device_draft(user_id)
                return [self._devices_message(user_id, chat_id, locale)]
            if text and device_draft_id is not None and not text.strip().startswith("/"):
                try:
                    self._registry.set_logical_device_label(
                        telegram_user_id=user_id, device_id=device_draft_id, label=text
                    )
                except TelegramRegistryError:
                    return [TelegramOutboundMessage(
                        chat_id, tr(locale, "device_rename_invalid"), keep_user_message=True
                    )]
                self._registry.clear_logical_device_draft(user_id)
                return [self._devices_message(user_id, chat_id, locale)]
            if callback_data is not None and callback_data != "device:rename":
                self._registry.clear_logical_device_draft(user_id)
            if callback_data is not None and not callback_data.startswith("subscription-device:rename:"):
                self._registry.clear_subscription_device_draft(user_id)
            if callback_data == "subscription:get":
                return [self._access_choice_message(chat_id, locale)]
            if callback_data == "language:menu":
                return [TelegramOutboundMessage(chat_id, tr(locale, "language_menu"), {"inline_keyboard": [
                    [{"text": "Русский", "callback_data": "language:set:ru"}, {"text": "English", "callback_data": "language:set:en"}],
                    [{"text": button(locale, "menu"), "callback_data": "menu:home"}],
                ]})]
            if callback_data in {"language:set:ru", "language:set:en"}:
                locale = self._registry.set_locale(user_id, callback_data.rsplit(":", 1)[-1])
                return [TelegramOutboundMessage(chat_id, tr(locale, "language_saved"), self._approved_menu(locale))]
            if callback_data == "subscription:link":
                return [self._subscription_link_choice_message(user_id=user_id, chat_id=chat_id, locale=locale)]
            if callback_data == "subscription:link:primary":
                return [self._subscription_message(
                    user_id=user_id, chat_id=chat_id, locale=locale,
                )]
            if callback_data == "subscription:qr:primary":
                return [self._setup_qr_message(
                    user_id=user_id,
                    chat_id=chat_id,
                    return_callback="subscription-primary:menu",
                    locale=locale,
                )]
            if callback_data == "subscription:link:new":
                try:
                    device = self._registry.create_subscription_device(
                        telegram_user_id=user_id, label=self._device_label(locale)
                    )
                except TelegramRegistryError:
                    return [TelegramOutboundMessage(chat_id, tr(locale, "unavailable"), self._approved_menu(locale))]
                return [self._subscription_message(
                    user_id=user_id,
                    chat_id=chat_id,
                    subscription_device_id=device.device_id,
                    locale=locale,
                )]
            if callback_data and callback_data.startswith("subscription:link:device:"):
                try:
                    device_id = int(callback_data.rsplit(":", 1)[-1])
                except ValueError:
                    return [TelegramOutboundMessage(chat_id, tr(locale, "unavailable"), self._approved_menu(locale))]
                return [self._subscription_message(
                    user_id=user_id,
                    chat_id=chat_id,
                    subscription_device_id=device_id,
                    locale=locale,
                )]
            if callback_data and callback_data.startswith("subscription:qr:device:"):
                try:
                    device_id = int(callback_data.rsplit(":", 1)[-1])
                except ValueError:
                    return [TelegramOutboundMessage(chat_id, tr(locale, "unavailable"), self._approved_menu(locale))]
                return [self._setup_qr_message(
                    user_id=user_id,
                    chat_id=chat_id,
                    subscription_device_id=device_id,
                    return_callback=f"subscription-device:menu:{device_id}",
                    locale=locale,
                )]
            if callback_data == "subscription:rotate:confirm":
                return [self._subscription_message(user_id=user_id, chat_id=chat_id, rotate=True, locale=locale)]
            if callback_data == "subscription:rotate:primary":
                return [TelegramOutboundMessage(chat_id, tr(locale, "rotation_device"), {"inline_keyboard": [
                    [{"text": button(locale, "confirm"), "callback_data": "subscription:rotate:primary:confirm"}],
                    [{"text": button(locale, "menu"), "callback_data": "subscription:get"}],
                ]})]
            if callback_data == "subscription:rotate:primary:confirm":
                return [self._subscription_message(user_id=user_id, chat_id=chat_id, rotate=True, locale=locale)]
            if callback_data and callback_data.startswith("subscription:rotate:device:"):
                parts = callback_data.split(":")
                if len(parts) not in {4, 5}:
                    return [TelegramOutboundMessage(chat_id, tr(locale, "unavailable"), self._approved_menu(locale))]
                try:
                    device_id = int(parts[3])
                    self._registry.get_subscription_device(
                        telegram_user_id=user_id, subscription_device_id=device_id
                    )
                except (ValueError, TelegramRegistryError):
                    return [TelegramOutboundMessage(chat_id, tr(locale, "unavailable"), self._approved_menu(locale))]
                if len(parts) == 5 and parts[4] == "confirm":
                    return [self._subscription_message(
                        user_id=user_id, chat_id=chat_id, subscription_device_id=device_id,
                        rotate=True, locale=locale,
                    )]
                return [TelegramOutboundMessage(chat_id, tr(locale, "rotation_device"), {"inline_keyboard": [
                    [{"text": button(locale, "confirm"), "callback_data": f"subscription:rotate:device:{device_id}:confirm"}],
                    [{"text": button(locale, "menu"), "callback_data": "subscription:get"}],
                ]})]
            if callback_data == "subscription:rotate:all":
                return [TelegramOutboundMessage(chat_id, tr(locale, "rotation_all"), {"inline_keyboard": [
                    [{"text": button(locale, "confirm"), "callback_data": "subscription:rotate:all:confirm"}],
                    [{"text": button(locale, "menu"), "callback_data": "subscription:get"}],
                ]})]
            if callback_data == "subscription:rotate:all:confirm":
                return [self._subscription_message(user_id=user_id, chat_id=chat_id, rotate_all=True, locale=locale)]
            if callback_data == "subscription:guest":
                return [self._guest_link_menu(chat_id, locale)]
            if callback_data and callback_data.startswith("subscription:guest:"):
                try:
                    duration_hours = int(callback_data.rsplit(":", 1)[-1])
                    return [self._guest_link_message(
                        user_id=user_id, chat_id=chat_id, duration_hours=duration_hours, locale=locale
                    )]
                except (ValueError, TelegramRegistryError):
                    return [TelegramOutboundMessage(chat_id, tr(locale, "unavailable"), self._approved_menu(locale))]
            if callback_data and callback_data.startswith("guest:link:"):
                try:
                    guest_link_id = int(callback_data.rsplit(":", 1)[-1])
                    guest = self._registry.get_guest_subscription_link(
                        telegram_user_id=user_id, guest_link_id=guest_link_id
                    )
                    if not self._public_base_url:
                        return [TelegramOutboundMessage(chat_id, tr(locale, "link_later"), self._approved_menu(locale))]
                    return [self._guest_link_ready_message(chat_id=chat_id, guest=guest, locale=locale)]
                except (ValueError, TelegramRegistryError):
                    return [TelegramOutboundMessage(chat_id, tr(locale, "unavailable"), self._approved_menu(locale))]
            if callback_data and callback_data.startswith("guest:qr:"):
                try:
                    guest_link_id = int(callback_data.rsplit(":", 1)[-1])
                except ValueError:
                    return [TelegramOutboundMessage(chat_id, tr(locale, "unavailable"), self._approved_menu(locale))]
                return [self._guest_qr_message(
                    user_id=user_id, chat_id=chat_id, guest_link_id=guest_link_id, locale=locale
                )]
            if callback_data == "devices:menu":
                return [self._devices_message(user_id, chat_id, locale)]
            if callback_data == "subscription-primary:menu":
                try:
                    return [self._primary_subscription_actions_message(user_id=user_id, chat_id=chat_id, locale=locale)]
                except TelegramRegistryError:
                    return [TelegramOutboundMessage(chat_id, tr(locale, "unavailable"), self._approved_menu(locale))]
            if callback_data and callback_data.startswith("subscription-device:menu:"):
                try:
                    device_id = int(callback_data.rsplit(":", 1)[-1])
                    return [self._subscription_device_actions_message(
                        user_id=user_id, chat_id=chat_id, subscription_device_id=device_id, locale=locale
                    )]
                except (ValueError, TelegramRegistryError):
                    return [TelegramOutboundMessage(chat_id, tr(locale, "unavailable"), self._approved_menu(locale))]
            if callback_data and callback_data.startswith("device:rename:"):
                try:
                    device_id = int(callback_data.rsplit(":", 1)[-1])
                    self._registry.set_logical_device_draft(telegram_user_id=user_id, device_id=device_id)
                except (ValueError, TelegramRegistryError):
                    return [TelegramOutboundMessage(chat_id, tr(locale, "unavailable"), self._approved_menu(locale))]
                return [TelegramOutboundMessage(
                    chat_id,
                    tr(locale, "device_rename_prompt"),
                    {"inline_keyboard": [[{"text": button(locale, "menu"), "callback_data": "devices:menu"}]]},
                )]
            if callback_data and callback_data.startswith("subscription-device:rename:"):
                try:
                    device_id = int(callback_data.rsplit(":", 1)[-1])
                    self._registry.set_subscription_device_draft(
                        telegram_user_id=user_id, subscription_device_id=device_id
                    )
                except (ValueError, TelegramRegistryError):
                    return [TelegramOutboundMessage(chat_id, tr(locale, "unavailable"), self._approved_menu(locale))]
                return [TelegramOutboundMessage(
                    chat_id,
                    tr(locale, "device_rename_prompt"),
                    {"inline_keyboard": [[{"text": button(locale, "menu"), "callback_data": "devices:menu"}]]},
                )]
            if callback_data and callback_data.startswith("subscription-device:revoke:"):
                parts = callback_data.split(":")
                if len(parts) not in {3, 4}:
                    return [TelegramOutboundMessage(chat_id, tr(locale, "unavailable"), self._approved_menu(locale))]
                try:
                    device_id = int(parts[2])
                    if len(parts) == 3:
                        self._registry.get_subscription_device(
                            telegram_user_id=user_id, subscription_device_id=device_id
                        )
                        return [TelegramOutboundMessage(chat_id, tr(locale, "device_revoke_confirm"), {
                            "inline_keyboard": [
                                [{"text": button(locale, "confirm"), "callback_data": f"subscription-device:revoke:{device_id}:confirm"}],
                                [{"text": button(locale, "menu"), "callback_data": "devices:menu"}],
                            ]
                        })]
                    if parts[3] != "confirm":
                        raise ValueError("invalid subscription device revoke callback")
                    self._registry.revoke_subscription_device(
                        telegram_user_id=user_id, subscription_device_id=device_id
                    )
                except (ValueError, TelegramRegistryError):
                    return [TelegramOutboundMessage(chat_id, tr(locale, "unavailable"), self._approved_menu(locale))]
                return [TelegramOutboundMessage(
                    chat_id, tr(locale, "device_revoked"), self._devices_message(user_id, chat_id, locale).reply_markup
                )]
            if callback_data and callback_data.startswith("guest:revoke:"):
                try:
                    guest_link_id = int(callback_data.rsplit(":", 1)[-1])
                    self._registry.revoke_guest_subscription_link(
                        telegram_user_id=user_id, guest_link_id=guest_link_id
                    )
                except (ValueError, TelegramRegistryError):
                    return [TelegramOutboundMessage(chat_id, tr(locale, "unavailable"), self._approved_menu(locale))]
                return [TelegramOutboundMessage(chat_id, tr(locale, "guest_link_revoked"), self._devices_message(user_id, chat_id, locale).reply_markup)]
            if callback_data == "setup:menu":
                return [self._setup_menu(chat_id, locale)]
            if callback_data in {"setup:android", "setup:ios", "setup:desktop"}:
                return [self._setup_guide(chat_id, callback_data.removeprefix("setup:"), locale)]
            if callback_data == "setup:diagnostics":
                return [self._diagnostics_message(user_id, chat_id, locale)]
            if callback_data == "diagnostics:menu":
                return [self._diagnostics_menu(chat_id, locale)]
            if callback_data and callback_data.startswith("diagnostics:"):
                return [self._diagnostics_guidance(chat_id, callback_data.removeprefix("diagnostics:"), locale)]
            if callback_data == "quality:menu":
                return [self._quality_menu(chat_id, locale)]
            if callback_data and callback_data.startswith("quality:kind:"):
                kind = callback_data.removeprefix("quality:kind:")
                if kind not in {"ok", "slow", "connection", "routes"}:
                    return [TelegramOutboundMessage(chat_id, tr(locale, "unavailable"), self._approved_menu(locale))]
                return [self._quality_platform_menu(chat_id, kind, locale)]
            if callback_data and callback_data.startswith("quality:platform:"):
                parts = callback_data.split(":")
                if len(parts) != 4:
                    return [TelegramOutboundMessage(chat_id, tr(locale, "unavailable"), self._approved_menu(locale))]
                try:
                    self._registry.submit_quality_report(
                        telegram_user_id=user_id, kind=parts[2], platform=parts[3]
                    )
                except TelegramRegistryError:
                    return [TelegramOutboundMessage(chat_id, tr(locale, "unavailable"), self._approved_menu(locale))]
                return [TelegramOutboundMessage(chat_id, tr(locale, "quality_sent"), self._help_message(chat_id, locale).reply_markup)]
            if callback_data == "support:menu":
                return [self._support_category_message(chat_id, locale)]
            if callback_data and callback_data.startswith("support:category:"):
                category = callback_data.removeprefix("support:category:")
                label = support_category(locale, category)
                if label is None:
                    return [TelegramOutboundMessage(chat_id, tr(locale, "unavailable"), self._approved_menu(locale))]
                try:
                    self._registry.begin_support_request(telegram_user_id=user_id, category=category)
                except TelegramRegistryError as exc:
                    message = tr(locale, "support_open") if "open support" in str(exc) else tr(locale, "support_unavailable")
                    return [TelegramOutboundMessage(chat_id, message, self._approved_menu(locale))]
                return [
                    TelegramOutboundMessage(
                        chat_id,
                        tr(locale, "support_prompt", label=label),
                    )
                ]
            if callback_data == "qr:delete":
                if source_message_id is None:
                    return [TelegramOutboundMessage(chat_id, tr(locale, "qr_unknown"), self._approved_menu(locale))]
                callback_message = update.get("callback_query", {}).get("message", {}) if isinstance(update.get("callback_query"), dict) else {}
                message_date = callback_message.get("date")
                if isinstance(message_date, int) and not isinstance(message_date, bool):
                    if datetime.now(timezone.utc).timestamp() - message_date >= 48 * 60 * 60:
                        return [TelegramOutboundMessage(
                            chat_id,
                            tr(locale, "qr_too_old"),
                            self._approved_menu(locale),
                            keep_source_message=True,
                        )]
                return [
                    TelegramOutboundMessage(chat_id, "", delete_message_id=source_message_id),
                    TelegramOutboundMessage(chat_id, tr(locale, "qr_deleted"), self._approved_menu(locale)),
                ]
            if callback_data in {"subscription:qr", "setup:qr"}:
                return [self._setup_qr_message(user_id=user_id, chat_id=chat_id, locale=locale)]
            if callback_data == "subscription:rotate":
                return [self._subscription_rotate_choice_message(user_id=user_id, chat_id=chat_id, locale=locale)]
            if callback_data == "support:appeal":
                return [TelegramOutboundMessage(chat_id, tr(locale, "appeal_prompt"))]
            if callback_data == "preferences:menu" or text and text.strip().startswith("/settings"):
                return [self._preferences_message(user_id, chat_id, locale)]
            if callback_data == "preferences:toggle-background":
                self._registry.toggle_background_notifications(user_id)
                return [self._preferences_message(user_id, chat_id, locale)]
            if callback_data == "preferences:toggle-expiry":
                self._registry.toggle_expiry_reminders(user_id)
                return [self._preferences_message(user_id, chat_id, locale)]
            if callback_data == "preferences:toggle-traffic":
                self._registry.toggle_traffic_reminders(user_id)
                return [self._preferences_message(user_id, chat_id, locale)]
            if callback_data == "preferences:traffic-thresholds":
                return [self._traffic_thresholds_message(user_id, chat_id, locale)]
            if callback_data and callback_data.startswith("preferences:traffic-threshold:"):
                try:
                    threshold = int(callback_data.rsplit(":", 1)[-1])
                    self._registry.toggle_traffic_reminder_threshold(user_id, threshold)
                except (ValueError, TelegramRegistryError):
                    return [TelegramOutboundMessage(chat_id, tr(locale, "unavailable"), self._approved_menu(locale))]
                return [self._traffic_thresholds_message(user_id, chat_id, locale)]
            if callback_data == "menu:home":
                self._registry.clear_support_draft(user_id)
                return [self._approved_status(user_id, chat_id, locale)]
            if callback_data == "help":
                return [self._help_message(chat_id, locale)]
            if callback_data == "service:status":
                return [self._service_status_message(chat_id, locale)]
            if text and text.strip().startswith("/status"):
                return [self._approved_status(user_id, chat_id, locale)]
            if text and text.strip().startswith("/subscription"):
                return [self._subscription_message(user_id=user_id, chat_id=chat_id, locale=locale)]
            if text:
                try:
                    support_request = self._registry.submit_pending_support_request(
                        telegram_user_id=user_id, body=text
                    )
                except TelegramRegistryError:
                    return [
                        TelegramOutboundMessage(
                            chat_id,
                            tr(locale, "support_invalid"),
                            self._approved_menu(locale),
                            keep_user_message=True,
                        )
                    ]
                if support_request is not None:
                    return [
                        TelegramOutboundMessage(
                            chat_id,
                            f"{tr(locale, 'support_sent')}\n\n«{self._support_preview(text)}»",
                            self._approved_menu(locale),
                        )
                    ]
            decision = resolve_effective_access(
                access_status=access.access_status,
                customer_id=access.customer_id,
                email_display=access.email_display,
                customer_status=access.customer_status,
                blocked_from_status=access.blocked_from_status,
                initial_provisioning_ready=access.initial_provisioning_ready,
            )
            if text and decision.can_submit_appeal:
                try:
                    self._registry.submit_suspended_appeal(telegram_user_id=user_id, body=text)
                except TelegramRegistryError:
                    return [TelegramOutboundMessage(
                        chat_id, tr(locale, "appeal_invalid"), keep_user_message=True
                    )]
                return [TelegramOutboundMessage(
                    chat_id,
                    f"{tr(locale, 'appeal_sent')}\n\n«{self._support_preview(text)}»",
                    self._approved_menu(locale, suspended=True),
                )]
            return no_op(self._approved_status(user_id, chat_id))

        if text and identity.access_status == "pending":
            try:
                saved = self._registry.submit_introduction(
                    user_id, text, maximum_chars=self._introduction_max_chars
                )
            except TelegramRegistryError:
                return [TelegramOutboundMessage(
                    chat_id, tr(locale, "introduction_invalid"), keep_user_message=True
                )]
            if saved:
                return [TelegramOutboundMessage(
                    chat_id,
                    f"{tr(locale, 'introduction_saved')}\n\n«{self._support_preview(text)}»",
                )]
            return no_op(TelegramOutboundMessage(
                chat_id, tr(locale, "pending_wait"), keep_user_message=True
            ))

        if text and not text.strip().startswith("/") and identity.access_status in {"eligible", "rejected"}:
            try:
                pending = self._registry.submit_required_introduction(
                    user_id, text, maximum_chars=self._introduction_max_chars
                )
            except TelegramRegistryError:
                return [
                    TelegramOutboundMessage(
                        chat_id,
                        tr(locale, "introduction_invalid"),
                        keep_user_message=True,
                    )
                ]
            if pending.created:
                return [
                    TelegramOutboundMessage(
                        chat_id,
                        f"{tr(locale, 'application_sent')}\n\n«{self._support_preview(text)}»",
                    )
                ]
            return no_op(
                TelegramOutboundMessage(
                    chat_id,
                    tr(locale, "intro_required"),
                    keep_user_message=True,
                )
            )

        return no_op(TelegramOutboundMessage(chat_id, tr(locale, "start_first")))
