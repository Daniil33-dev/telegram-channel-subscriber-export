# /// script
# requires-python = ">=3.11"
# dependencies = ["telethon==1.45.0", "qrcode==8.2"]
# ///

import argparse
import asyncio
import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from telethon import TelegramClient, errors, functions, types, utils

import export_subscribers as mod

EXTRA = (
    '𓂀𓆩𓆪亗么ツッ彡乂꧁꧂ʕʔ♡♥☆★∞※•✦✧❥☾☽⚝𖤐𐙚︎ᥫ᭡ッ☼'
    '🔥❤️💜🖤🤍💙💚💛🩷🩵🩶🤎🥰😍✨⭐🌟🌙☀️🌈💫⚡💥🌺🌸🌷🌹🌻💐🍀🍓🍒🫶🏻'
    '🐱🐈🐈‍⬛🐶🐺🦊🐻🐼🦋🐾👑🎀💎💍💋😎🥷👻💀🦄😈🎮⚽🎵🏴🏳️🚀🧿🪬♠️⚜️'
    '無名删除匿名用户王李张刘陈杨黄赵周吴徐孙日本こんにちはユーザー名無しハングル김이박최정안녕'
    ' ᅠᅟㅤ⠀᠎\u200b‌‍⁠⁣⁡﻿'
)


def note(message):
    print(message, flush=True)


async def imported_ids(export):
    seen = set()
    async for link in export.links():
        date, peer = None, types.InputUserEmpty()
        while True:
            try:
                page = await export.request(functions.messages.GetChatInviteImportersRequest(
                    export.peer, date, peer, mod.PAGE, link=link,
                ))
            except (errors.InviteHashExpiredError, errors.ChatAdminRequiredError):
                break
            if not page.importers:
                break
            seen.update(item.user_id for item in page.importers)
            item = page.importers[-1]
            user = next((user for user in page.users if user.id == item.user_id), None)
            try:
                next_peer = await export.client.get_input_entity(user or item.user_id)
                next_peer = utils.get_input_user(next_peer)
            except (TypeError, ValueError):
                break
            if (item.date, next_peer) == (date, peer):
                break
            date, peer = item.date, next_peer
    return seen


async def author_candidates(export):
    if not export.discussion:
        return
    try:
        async for message in export.client.iter_messages(export.discussion, limit=5000):
            user_id = message.sender_id
            if user_id and user_id > 0 and user_id not in export.rows and user_id not in export.rejected:
                await export.verify(None, user_id=user_id, source='discussion_author')
            if export.total_end is not None and len(export.rows) >= export.total_end:
                break
    except (ValueError, errors.ChannelPrivateError, errors.ChatAdminRequiredError, errors.FloodWaitError):
        export.notes['discussion_authors_unavailable'] += 1


async def run(source, output):
    os.umask(0o077)
    source = source.resolve()
    if not (source / "report.json").is_file() or not (source / "subscribers.jsonl").is_file():
        raise SystemExit("Укажи папку выгрузки с файлами report.json и subscribers.jsonl.")
    previous = json.loads((source / 'report.json').read_text(encoding='utf-8'))
    began = datetime.fromisoformat(previous['started_utc'])
    ended = datetime.fromisoformat(previous['finished_utc'])
    if datetime.now(UTC) - began > timedelta(hours=40):
        raise SystemExit('Предыдущая выгрузка слишком старая для сверки с текущим журналом Telegram.')
    rows = {row['telegram_id']: row for row in mod.seed_rows(source / 'subscribers.jsonl')}
    if len(rows) != previous['exported_unique']:
        raise SystemExit('Предыдущий список не совпадает с отчётом по числу уникальных ID.')
    config = mod.STATE / "api.json"
    if not config.is_file():
        raise SystemExit("Сначала войди через export_subscribers.py в этой копии проекта.")
    credentials = json.loads(config.read_text(encoding='utf-8'))
    client = TelegramClient(str(mod.STATE / 'telegram'), **credentials, flood_sleep_threshold=0)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            raise SystemExit('Локальная сессия требует входа.')
        channel = await mod.select_channel(client, str(previous['channel_id']))
        if channel.id != previous['channel_id']:
            raise SystemExit('У выгрузки и выбранного канала разные ID.')
        export = mod.Export(client, channel)
        folder = output.resolve() / f"{channel.id}-{export.started.strftime('%Y%m%d-%H%M%S-%f')}"
        export.rows = rows
        export.total_start = export.total_end = await export.count()
        reconcile_from = (ended - timedelta(minutes=5)) if previous['admin_log_checked'] else began
        if not await export.recent_actions(reconcile_from, refresh=True):
            raise SystemExit('Не удалось сверить предыдущий список с журналом вступлений и выходов.')
        for item in (types.ChannelParticipantsRecent(), types.ChannelParticipantsAdmins(),
                     types.ChannelParticipantsBots(), types.ChannelParticipantsContacts('')):
            await export.members(item, 'refresh')
        export.total_end = await export.count()
        note(f'После сверки с журналом и контактами: {len(export.rows)} из {export.total_end}.')
        if export.total_end is None:
            raise SystemExit('Telegram не вернул текущий счётчик подписчиков.')
        primary_invite_scan = "invite_links_examined" in previous["notes"]
        if not primary_invite_scan and len(export.rows) < export.total_end:
            await export.collect_invites()
        if len(export.rows) < export.total_end:
            await author_candidates(export)
        if len(export.rows) < export.total_end:
            searched = set(mod.ALPHABET)
            if previous['run_finished']:
                searched.update(word[0] for row in export.rows.values() for word in mod.search_words(row))
            queries = [char for char in dict.fromkeys(EXTRA) if char not in searched]
            for index, query in enumerate(queries, 1):
                await export.members(types.ChannelParticipantsSearch(query), 'extra_name_search')
                if len(export.rows) >= export.total_end:
                    break
                if index % 25 == 0:
                    note(f'Проверено {index} из {len(queries)} дополнительных запросов по именам.')
        if len(export.rows) < export.total_end:
            previously_checked = set()
            notes = previous["notes"]
            if primary_invite_scan and not (notes.get("invite_importers_unavailable") or notes.get("unresolved_ids")):
                try:
                    previously_checked = await imported_ids(export)
                except (errors.ChatAdminRequiredError, errors.ChatWriteForbiddenError):
                    pass
            uri = (mod.STATE / 'telegram.session').resolve().as_uri() + '?mode=ro'
            with sqlite3.connect(uri, uri=True) as db:
                ids = {row[0] for row in db.execute('select id from entities where id > 0')}
            candidates = sorted(ids - export.rows.keys() - export.rejected - previously_checked)
            note(f'Дополнительных известных Telegram ID для проверки: {len(candidates)}.')
            for index, user_id in enumerate(candidates, 1):
                await export.verify(None, user_id=user_id, source='known_profile')
                if len(export.rows) >= export.total_end:
                    break
                if index % 100 == 0:
                    note(f'Проверено {index} из {len(candidates)} дополнительных аккаунтов.')
        export.log_checked = await export.recent_actions(reconcile_from, refresh=True)
        export.total_end = await export.count()
        export.write(folder, finished=True)
    finally:
        await client.disconnect()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Сверка и дополнение свежей выгрузки подписчиков")
    parser.add_argument("export_dir", type=Path, help="папка свежей выгрузки с отчётом")
    parser.add_argument("--output", type=Path, default=mod.STATE.parent / "exports")
    args = parser.parse_args()
    try:
        asyncio.run(run(args.export_dir, args.output))
    except KeyboardInterrupt:
        raise SystemExit(130) from None
