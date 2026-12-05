# /// script
# requires-python = ">=3.11"
# dependencies = ["telethon==1.45.0", "qrcode==8.2"]
# ///

import argparse
import asyncio
import csv
import getpass
import json
import os
import re
import string
import sys
import unicodedata
from collections import Counter, deque
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from qrcode import QRCode
from telethon import TelegramClient, errors, functions, types, utils

PAGE = 200
ALPHABET = (
    string.ascii_lowercase + string.digits
    + "абвгдеёжзийклмнопрстуфхцчшщъыьэюяіїєґ"
    + "αβγδεζηθικλμνξοπρστυφχψω"
    + "ابتثجحخدذرزسشصضطظعغفقكلمنهويءأإآىةپچژگکی"
    + "אבגדהוזחטיךכלםמןנסעףפץצקרשת"
    + "अआइईउएकखगघचछजझटठडढणतथदधनपफबभमयरलवशषसह"
)
STATE = Path(__file__).resolve().parent / ".telegram-private"
ACTIVE = (
    types.ChannelParticipant, types.ChannelParticipantSelf,
    types.ChannelParticipantAdmin, types.ChannelParticipantCreator,
)


def note(message):
    print(message, flush=True)


def timestamp(value):
    return value.isoformat() if value else ""


def profile(user, participant, source):
    premium = None
    if isinstance(user, types.User) and not user.min and not user.deleted:
        premium = bool(user.premium)
    joined = (
        getattr(participant, "date", None)
        if isinstance(participant, (types.ChannelParticipant, types.ChannelParticipantSelf))
        else None
    )
    return {
        "telegram_id": user.id,
        "first_name": getattr(user, "first_name", None) or "",
        "last_name": getattr(user, "last_name", None) or "",
        "username": getattr(user, "username", None) or "",
        "phone": getattr(user, "phone", None) or "",
        "joined_at": timestamp(joined),
        "premium": premium,
        "bot": getattr(user, "bot", None),
        "deleted": getattr(user, "deleted", None),
        "source": source,
    }


def search_words(row):
    for key in ("first_name", "last_name", "username"):
        value = unicodedata.normalize("NFC", row[key]).lower().strip()
        if value:
            yield value
            yield from re.findall(r"\w+", value)


def neutral_cell(value):
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def seed_rows(path):
    if path.suffix.casefold() == ".jsonl":
        with path.open(encoding="utf-8-sig") as file:
            yield from (json.loads(line) for line in file if line.strip())
    else:
        with path.open(encoding="utf-8-sig", newline="") as file:
            sample = file.read(4096)
            file.seek(0)
            try:
                dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
            except csv.Error:
                dialect = "excel"
            yield from csv.DictReader(file, dialect=dialect)


class Export:
    def __init__(self, client, channel):
        self.client = client
        self.channel = channel
        self.peer = utils.get_input_peer(channel)
        self.rows = {}
        self.rejected = set()
        self.notes = Counter()
        self.started = datetime.now(UTC)
        self.total_start = None
        self.total_end = None
        self.log_checked = False
        self.discussion = None
        self.main_invite = None

    async def request(self, request):
        while True:
            try:
                await asyncio.sleep(0.25)
                return await self.client(request)
            except errors.FloodWaitError as error:
                note(f"Telegram просит подождать {error.seconds} с. Продолжу после паузы.")
                await asyncio.sleep(error.seconds + 1)

    async def count(self):
        response = await self.request(functions.channels.GetFullChannelRequest(self.channel))
        linked_id = response.full_chat.linked_chat_id
        self.discussion = next((chat for chat in response.chats if chat.id == linked_id), None)
        self.main_invite = getattr(response.full_chat.exported_invite, "link", None)
        return response.full_chat.participants_count

    def record(self, user_id, user, participant, source):
        row = profile(user or types.UserEmpty(user_id), participant, source)
        previous = self.rows.get(user_id)
        if previous:
            row["joined_at"] = row["joined_at"] or previous["joined_at"]
            if not isinstance(user, types.User) or user.min:
                for key in ("premium", "first_name", "last_name", "username", "phone", "bot", "deleted"):
                    if row[key] is None or row[key] == "":
                        row[key] = previous[key]
        self.rows[user_id] = row
        self.rejected.discard(user_id)

    async def members(self, participant_filter, source):
        offset, ids, reported = 0, set(), 0
        while True:
            page = await self.request(functions.channels.GetParticipantsRequest(
                self.channel, participant_filter, offset=offset, limit=PAGE, hash=0,
            ))
            if not isinstance(page, types.channels.ChannelParticipants) or not page.participants:
                break
            reported = page.count
            users = {user.id: user for user in page.users}
            page_ids = {row.user_id for row in page.participants if isinstance(row, ACTIVE)}
            if page_ids.issubset(ids):
                break
            ids.update(page_ids)
            for participant in page.participants:
                if isinstance(participant, ACTIVE):
                    user_id = participant.user_id
                    self.record(user_id, users.get(user_id), participant, source)
            offset += len(page.participants)
            if offset >= reported:
                break
        return ids, reported > offset

    async def verify(self, user, *, user_id=None, source, refresh=False):
        if user_id is None:
            user_id = user.id
        if not refresh and (user_id in self.rows or user_id in self.rejected):
            return
        try:
            entity = user_id if user is None or isinstance(user, types.UserEmpty) else user
            peer = await self.client.get_input_entity(entity)
            if isinstance(peer, types.InputPeerSelf):
                peer = await self.client.get_me(input_peer=True)
            if utils.get_peer_id(peer) != user_id:
                self.notes["peer_mismatch"] += 1
                return
            response = await self.request(functions.channels.GetParticipantRequest(self.channel, peer))
        except errors.UserNotParticipantError:
            response = None
        except (TypeError, ValueError, errors.PeerIdInvalidError, errors.UserIdInvalidError):
            self.notes["unresolved_ids"] += 1
            return
        participant = response.participant if response else None
        restricted_member = (
            isinstance(participant, types.ChannelParticipantBanned)
            and not participant.left and not participant.banned_rights.view_messages
        )
        if not isinstance(participant, ACTIVE) and not restricted_member:
            self.rows.pop(user_id, None)
            self.rejected.add(user_id)
            return
        entity = next((item for item in response.users if item.id == user_id), user)
        self.record(user_id, entity, response.participant, source)

    async def links(self):
        found = set()
        if self.main_invite:
            found.add(self.main_invite)
            yield self.main_invite
        admins = await self.request(functions.messages.GetAdminsWithInvitesRequest(self.peer))
        authors = {user.id: user for user in admins.users}
        authors[(await self.client.get_me()).id] = types.InputUserSelf()
        for admin in authors.values():
            for revoked in (False, True):
                cursor = (None, None)
                seen = 0
                try:
                    while True:
                        date, link = cursor
                        page = await self.request(functions.messages.GetExportedChatInvitesRequest(
                            self.peer, utils.get_input_user(admin), PAGE, revoked=revoked,
                            offset_date=date, offset_link=link,
                        ))
                        invites = [item for item in page.invites if isinstance(item, types.ChatInviteExported)]
                        if not invites:
                            break
                        seen += len(page.invites)
                        for invite in invites:
                            if invite.link not in found:
                                found.add(invite.link)
                                yield invite.link
                        next_cursor = (invites[-1].date, invites[-1].link)
                        if next_cursor == cursor or seen >= page.count:
                            break
                        cursor = next_cursor
                except (errors.ChatAdminRequiredError, errors.AdminIdInvalidError, errors.UserIdInvalidError, TypeError):
                    self.notes["invite_lists_unavailable"] += 1
        self.notes["invite_links_examined"] = len(found)

    async def invite_members(self, link):
        cursor = (None, types.InputUserEmpty())
        seen = 0
        while True:
            date, user = cursor
            page = await self.request(functions.messages.GetChatInviteImportersRequest(
                self.peer, date, user, PAGE, link=link,
            ))
            if not page.importers:
                return
            users = {item.id: item for item in page.users}
            for item in page.importers:
                await self.verify(users.get(item.user_id), user_id=item.user_id, source="invite_link")
            seen += len(page.importers)
            if page.count > PAGE:
                note(f"Проверено {seen} из {page.count} записей по приглашению. Найдено {len(self.rows)} подписчиков.")
            if seen >= page.count:
                return
            last = page.importers[-1]
            last_user = await self.client.get_input_entity(users.get(last.user_id) or last.user_id)
            next_cursor = (last.date, utils.get_input_user(last_user))
            if next_cursor == cursor:
                self.notes["invite_pagination_stalled"] += 1
                return
            cursor = next_cursor

    async def collect_invites(self):
        try:
            async for link in self.links():
                try:
                    await self.invite_members(link)
                except (errors.InviteHashExpiredError, errors.ChatAdminRequiredError, ValueError):
                    self.notes["invite_importers_unavailable"] += 1
        except (errors.ChatAdminRequiredError, errors.ChatWriteForbiddenError):
            self.notes["invite_lists_unavailable"] += 1
        note(f"После проверки приглашений: {len(self.rows)} из {self.total_end}.")

    async def recent_actions(self, since, *, refresh):
        event_filter = types.ChannelAdminLogEventsFilter(
            join=True, leave=True, invite=True, ban=True, unban=True, kick=True, unkick=True,
        )
        max_id, checked = 0, set()
        while True:
            page = await self.request(functions.channels.GetAdminLogRequest(
                self.channel, "", max_id=max_id, min_id=0, limit=100, events_filter=event_filter,
            ))
            users = {user.id: user for user in page.users}
            for event in page.events:
                if event.date < since:
                    return True
                action = event.action
                participant = getattr(action, "participant", None) or getattr(action, "new_participant", None)
                peer_id = getattr(participant, "peer", None)
                if isinstance(peer_id, types.PeerChannel):
                    continue
                user_id = (getattr(participant, "user_id", None)
                           or getattr(peer_id, "user_id", None) or event.user_id)
                if user_id in checked:
                    continue
                checked.add(user_id)
                if refresh or not isinstance(action, types.ChannelAdminLogEventActionParticipantLeave):
                    await self.verify(users.get(user_id), user_id=user_id, source="admin_log", refresh=refresh)
            if not page.events:
                return True
            next_id = min(event.id for event in page.events)
            if next_id == max_id:
                self.notes["admin_log_pagination_stalled"] += 1
                return False
            max_id = next_id

    async def seeds(self, paths):
        for path in paths:
            before = len(self.rows)
            for row in seed_rows(path):
                candidate = {key.strip().casefold(): value for key, value in row.items() if key}
                raw_id = candidate.get("telegram_id") or candidate.get("user_id") or candidate.get("id")
                raw_name = candidate.get("username") or candidate.get("юзернейм") or ""
                try:
                    user_id = int(str(raw_id).strip().lstrip("'"))
                except ValueError:
                    self.notes["seed_rows_without_id"] += 1
                    continue
                if user_id <= 0 or user_id in self.rows or user_id in self.rejected:
                    continue
                try:
                    peer = await self.client.get_input_entity(user_id)
                except ValueError:
                    username = utils.parse_username(raw_name.lstrip("'"))[0]
                    if not username:
                        self.notes["seed_unresolved_ids"] += 1
                        continue
                    try:
                        result = await self.request(functions.contacts.ResolveUsernameRequest(username))
                    except (errors.UsernameNotOccupiedError, errors.UsernameInvalidError):
                        self.notes["seed_unresolved_ids"] += 1
                        continue
                    peer = next((user for user in result.users if user.id == user_id), None)
                    if peer is None:
                        self.notes["seed_username_changed"] += 1
                        continue
                await self.verify(peer, user_id=user_id, source="previous_export")
            note(f"Прошлая выгрузка добавила {len(self.rows) - before} подтверждённых подписчиков.")

    async def search(self, depth, extra_queries):
        queries, queued = deque(), set()

        def enqueue(values):
            for query in values:
                if query not in queued:
                    queries.append(query)
                    queued.add(query)

        def observed():
            return {word[0] for row in self.rows.values() for word in search_words(row)}

        enqueue([*extra_queries, *ALPHABET, *sorted(observed())])
        processed = 0
        while queries:
            if self.total_end is not None and len(self.rows) >= self.total_end:
                self.total_end = await self.count()
                if self.total_end is not None and len(self.rows) >= self.total_end:
                    self.notes["search_queries_processed"] = processed
                    return
            query = queries.popleft()
            ids, truncated = await self.members(types.ChannelParticipantsSearch(query), "search")
            saturated = bool(ids) and (len(ids) >= PAGE or truncated)
            if saturated and len(query) < depth:
                queried_words = (
                    word for user_id in ids for word in search_words(self.rows[user_id])
                    if word.startswith(query) and len(word) > len(query)
                )
                enqueue(sorted({word[:len(query) + 1] for word in queried_words}))
                enqueue(query + char for char in ALPHABET)
            if saturated and len(query) >= depth:
                self.notes["search_queries_at_depth_limit"] += 1
            processed += 1
            if processed % 25 == 0:
                enqueue(sorted(observed()))
                note(f"Поиск по профилям: {processed} запросов, найдено {len(self.rows)} из {self.total_end}.")
        self.notes["search_queries_processed"] = processed

    async def discussion_members(self):
        if not self.discussion:
            return
        before = len(self.rows)
        seen = set()
        offset = 0
        while self.total_end is None or len(self.rows) < self.total_end:
            page = await self.request(functions.channels.GetParticipantsRequest(
                self.discussion, types.ChannelParticipantsRecent(), offset=offset, limit=PAGE, hash=0,
            ))
            if not isinstance(page, types.channels.ChannelParticipants) or not page.participants:
                break
            users = {user.id: user for user in page.users}
            ids = {item.user_id for item in page.participants if isinstance(item, ACTIVE)}
            if ids.issubset(seen):
                break
            seen.update(ids)
            for user_id in ids:
                await self.verify(users.get(user_id), user_id=user_id, source="linked_discussion")
            offset += len(page.participants)
            if offset >= page.count:
                break
        note(f"Связанная группа добавила {len(self.rows) - before} подтверждённых подписчиков.")

    async def run(self, args):
        self.total_start = self.total_end = await self.count()
        for filter_type in (types.ChannelParticipantsRecent, types.ChannelParticipantsAdmins,
                            types.ChannelParticipantsBots, types.ChannelParticipantsSearch):
            participant_filter = filter_type("") if filter_type is types.ChannelParticipantsSearch else filter_type()
            await self.members(participant_filter, filter_type.__name__)
        note(f"Базовая выгрузка: {len(self.rows)} из {self.total_start}.")
        if self.total_start is None or len(self.rows) < self.total_start:
            await self.seeds(args.seed)
            try:
                await self.recent_actions(self.started - timedelta(hours=47), refresh=False)
            except errors.ChatAdminRequiredError:
                self.notes["admin_log_unavailable"] += 1
            await self.collect_invites()
            self.total_end = await self.count()
            await self.search(args.depth, args.query)
            try:
                await self.discussion_members()
            except (errors.ChatAdminRequiredError, errors.ChannelPrivateError, errors.ChannelInvalidError):
                self.notes["linked_discussion_unavailable"] += 1
        try:
            self.log_checked = await self.recent_actions(self.started, refresh=True)
        except errors.ChatAdminRequiredError:
            self.notes["admin_log_unavailable"] += 1
        for user_id, row in list(self.rows.items()):
            if row["premium"] is None and not row["deleted"]:
                await self.verify(None, user_id=user_id, source=row["source"], refresh=True)
        self.total_end = await self.count()

    def write(self, folder, *, finished):
        folder.mkdir(parents=True, exist_ok=False)
        order = {True: 0, False: 1, None: 2}
        rows = sorted(self.rows.values(), key=lambda row: (order[row["premium"]], row["telegram_id"]))
        fields = list(profile(types.UserEmpty(0), None, ""))
        with (folder / "subscribers.jsonl").open("w", encoding="utf-8") as file:
            for row in rows:
                file.write(json.dumps(row, ensure_ascii=False) + "\n")
        with (folder / "subscribers.csv").open("w", encoding="utf-8-sig", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=fields)
            writer.writeheader()
            for row in rows:
                values = {key: neutral_cell(value) for key, value in row.items()}
                values["premium"] = {True: "Premium", False: "Без Premium", None: "Неизвестно"}[row["premium"]]
                writer.writerow(values)
        report = {
            "channel_id": self.channel.id,
            "channel_title": self.channel.title,
            "started_utc": timestamp(self.started),
            "finished_utc": timestamp(datetime.now(UTC)),
            "run_finished": finished,
            "telegram_count_start": self.total_start,
            "telegram_count_end": self.total_end,
            "exported_unique": len(rows),
            "counts_match": finished and len(rows) == self.total_end,
            "admin_log_checked": self.log_checked,
            "premium": sum(row["premium"] is True for row in rows),
            "without_premium": sum(row["premium"] is False for row in rows),
            "premium_unknown": sum(row["premium"] is None for row in rows),
            "notes": dict(self.notes),
        }
        (folder / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        note(f"Выгружено {len(rows)} из {self.total_end}. Файлы: {folder}")


def channel_reference(value):
    value = value.strip()
    link = re.match(r"^(?:https?://)?(?:t\.me|telegram\.me)/", value, re.IGNORECASE)
    if not link:
        return value.removeprefix("@"), None
    path = urlsplit(value if "://" in value else "https://" + value).path
    parts = [part for part in path.split("/") if part]
    if not parts:
        raise SystemExit("В ссылке Telegram нет имени канала.")
    if parts[0].startswith("+"):
        return None, parts[0][1:]
    if parts[0] == "joinchat" and len(parts) > 1:
        return None, parts[1]
    if parts[0] == "c" and len(parts) > 1 and parts[1].isdigit():
        return str(utils.get_peer_id(types.PeerChannel(int(parts[1])))), None
    return parts[1] if parts[0] == "s" and len(parts) > 1 else parts[0], None


async def select_channel(client, reference):
    name, invite = channel_reference(reference) if reference else (None, None)
    if invite:
        try:
            result = await client(functions.messages.CheckChatInviteRequest(invite))
        except (errors.InviteHashExpiredError, errors.InviteHashInvalidError):
            raise SystemExit("Ссылка недействительна. Укажи ID канала из --list-channels.") from None
        if not isinstance(result, types.ChatInviteAlready):
            raise SystemExit("Выбери канал, в котором этот аккаунт уже администратор.")
        name = str(utils.get_peer_id(result.chat))
    if reference and not name:
        raise SystemExit("Укажи название, @username, ссылку или ID канала.")
    matches = []
    async for dialog in client.iter_dialogs():
        entity = dialog.entity
        if not isinstance(entity, types.Channel) or not entity.broadcast:
            continue
        if not (entity.creator or entity.admin_rights):
            continue
        if not name:
            note(f"{utils.get_peer_id(entity)}\t{entity.title}\t{entity.username or ''}")
            continue
        identifiers = (
            str(utils.get_peer_id(entity)), str(entity.id), entity.title.casefold(), (entity.username or "").casefold(),
        )
        if name.casefold() in identifiers:
            matches.append(entity)
    if name and len(matches) != 1:
        raise SystemExit("Укажи уникальный @username или числовой ID из списка --list-channels.")
    return matches[0] if matches else None


def sign_in_status(path, status, **details):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps({"status": status, **details}) + "\n", encoding="utf-8")
    temporary.replace(path)


def delivery_label(delivery):
    name = type(delivery).__name__
    if name == "SentCodeTypeApp":
        return "в служебном чате Telegram на устройстве, где уже выполнен вход"
    if name.startswith(("SentCodeTypeSms", "CodeTypeSms")):
        return "в SMS на этот номер"
    if name.endswith(("Call", "MissedCall", "FlashCall")):
        return "через звонок на этот номер"
    if name == "SentCodeTypeEmailCode":
        return "на почте, привязанной для входа в Telegram"
    return "способ доставки показан в Telegram"


async def sign_in_password(client, path):
    sign_in_status(path, "waiting_for_two_step_password")
    password = getpass.getpass("Пароль двухэтапной проверки Telegram: ")
    await client.sign_in(password=password)


async def sign_in_qr(client, path):
    login = await client.qr_login()
    attempts = 6
    for attempt in range(attempts):
        note("На телефоне открой Telegram → Настройки → Устройства → Подключить устройство и отсканируй QR.")
        qr = QRCode(border=4)
        qr.add_data(login.url)
        qr.print_ascii(tty=True)
        sign_in_status(path, "waiting_for_qr_scan", expires_utc=timestamp(login.expires))
        try:
            await login.wait()
            return
        except errors.SessionPasswordNeededError:
            await sign_in_password(client, path)
            return
        except (TimeoutError, errors.AuthTokenExpiredError):
            if attempt + 1 < attempts:
                await login.recreate()
    raise TimeoutError("Истекло время для сканирования QR.")


async def authorize(client, path, *, use_qr=False):
    if not client.is_connected():
        await client.connect()
    if await client.is_user_authorized():
        return
    answer = "qr" if use_qr else getpass.getpass("Номер телефона Telegram или qr для входа по QR: ").strip()
    if answer.casefold() == "qr":
        await sign_in_qr(client, path)
        return
    phone = utils.parse_phone(answer)
    if not phone:
        raise ValueError("Укажи номер Telegram с кодом страны.")
    try:
        sent = await client.send_code_request(phone)
    except errors.SessionPasswordNeededError:
        await sign_in_password(client, path)
        return

    resent = False
    resend_at = asyncio.get_running_loop().time() + (sent.timeout or 0)
    for _ in range(4):
        sign_in_status(path, "waiting_for_code", delivery=type(sent.type).__name__,
                       next_delivery=type(sent.next_type).__name__ if sent.next_type else None)
        note(f"Где искать код: {delivery_label(sent.type)}.")
        if sent.next_type and not resent:
            note(f"Для повторной отправки ({delivery_label(sent.next_type)}) введи r.")
        else:
            note("Telegram не предлагает повторную отправку. Можно ввести qr для входа по QR.")
        code = getpass.getpass("Код Telegram или qr: ").strip()
        if code.casefold() == "qr":
            await sign_in_qr(client, path)
            return
        if code.casefold() == "r":
            if sent.next_type and not resent:
                delay = max(0, resend_at - asyncio.get_running_loop().time())
                if delay:
                    note(f"Повторная отправка будет доступна через {int(delay) + 1} с.")
                    await asyncio.sleep(delay)
                resent = True
                sent = await client(functions.auth.ResendCodeRequest(phone, sent.phone_code_hash))
                if isinstance(sent, types.auth.SentCodeSuccess):
                    return
            continue
        try:
            await client.sign_in(phone=phone, code=code, phone_code_hash=sent.phone_code_hash)
            return
        except errors.SessionPasswordNeededError:
            await sign_in_password(client, path)
            return
        except (errors.PhoneCodeInvalidError, errors.PhoneCodeEmptyError):
            note("Telegram отклонил код. Проверь последнее сообщение для этого входа или введи qr.")
        except errors.PhoneCodeExpiredError:
            note("Срок действия кода истёк. Переключаюсь на вход по QR.")
            await sign_in_qr(client, path)
            return
    raise RuntimeError("Telegram не принял код входа.")


async def main(args):
    os.umask(0o077)
    STATE.mkdir(exist_ok=True)
    authorizing = args.authorize or args.authorize_qr
    credentials_file = STATE / "api.json"
    status_file = STATE / "sign-in-status.json"
    if credentials_file.exists():
        credentials = json.loads(credentials_file.read_text(encoding="utf-8"))
    elif sys.stdin.isatty():
        note("API ID и API Hash доступны на https://my.telegram.org/apps")
        api_id = input("API ID: ").strip()
        api_hash = getpass.getpass("API Hash: ").strip()
        if not api_id.isdecimal() or not re.fullmatch(r"[0-9a-fA-F]{32}", api_hash):
            raise SystemExit("Нужны число App api_id и 32 символа App api_hash, без названий полей.")
        credentials = {"api_id": int(api_id), "api_hash": api_hash}
        credentials_file.write_text(json.dumps(credentials), encoding="utf-8")
    else:
        raise SystemExit("Для первого входа запусти скрипт в интерактивном терминале.")
    client = TelegramClient(str(STATE / "telegram"), **credentials, flood_sleep_threshold=0)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            if not sys.stdin.isatty():
                raise SystemExit("Войди через --authorize в интерактивном терминале.")
            sign_in_status(status_file, "signing_in")
            try:
                await authorize(client, status_file, use_qr=args.authorize_qr)
            except (errors.RPCError, OSError, RuntimeError, ValueError, EOFError) as error:
                sign_in_status(status_file, "failed", error=type(error).__name__)
                if isinstance(error, errors.ApiIdInvalidError):
                    credentials_file.unlink(missing_ok=True)
                raise SystemExit(f"Telegram не завершил вход ({type(error).__name__}).") from None
            if not await client.is_user_authorized():
                sign_in_status(status_file, "failed", error="AuthorizationNotConfirmed")
                raise SystemExit("Telegram не подтвердил авторизацию. Попробуй QR.")
            sign_in_status(status_file, "authorized")
            note("Авторизация сохранена локально.")
        elif authorizing:
            note("Локальная сессия Telegram уже авторизована.")
        if authorizing:
            return
        if args.list_channels:
            await select_channel(client, None)
            return
        channel = await select_channel(client, args.channel)
        export = Export(client, channel)
        folder = args.output.resolve() / f"{channel.id}-{export.started.strftime('%Y%m%d-%H%M%S-%f')}"
        finished = False
        try:
            await export.run(args)
            finished = True
        finally:
            export.write(folder, finished=finished)
    finally:
        await client.disconnect()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Выгрузка подписчиков своего Telegram-канала")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--authorize", action="store_true", help="локальный вход в Telegram")
    mode.add_argument("--authorize-qr", action="store_true", help="сразу показать QR для входа")
    mode.add_argument("--list-channels", action="store_true", help="показать каналы с правами администратора")
    mode.add_argument("--channel", help="ссылка Telegram, @username, точное название или ID канала")
    parser.add_argument("--seed", type=Path, action="append", default=[], help="прошлая выгрузка CSV или JSONL")
    parser.add_argument("--query", action="append", default=[], help="дополнительный поисковый запрос")
    parser.add_argument("--depth", type=int, default=3, help="глубина уточнения запроса, достигшего лимита")
    parser.add_argument("--output", type=Path, default=Path(__file__).resolve().parent / "exports")
    try:
        asyncio.run(main(parser.parse_args()))
    except KeyboardInterrupt:
        sys.exit(130)
