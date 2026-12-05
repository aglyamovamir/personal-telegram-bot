"""Учёт сообщений сессии: сохраняем итог, затем убираем только её переписку."""
import json
import logging
from contextvars import ContextVar
from datetime import datetime, timezone

from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramBadRequest, TelegramAPIError
from aiogram.types import Message, InlineKeyboardMarkup, BufferedInputFile, InputMediaPhoto

from database import db
from database.metrics import available
from workouts.presentation import html_chunks

logger = logging.getLogger(__name__)
# У каждого входящего события свой контекст. Параллельный ответ другому
# пользователю не попадёт в список удаления этой тренировки.
_context = ContextVar('chat_scope', default=None)


def activate(user_id, scope=None):
    return _context.set((user_id, scope))


def reset(token):
    _context.reset(token)


def remember(user_id, scope, message):
    if not scope or not isinstance(message, Message) or not available():
        return
    if message.chat.id != db.get_user(user_id)['private_chat_id']:
        return
    with db._connection(True) as c:
        c.execute('''INSERT OR IGNORE INTO chat_messages VALUES (?,?,?,?,?)''',
                  (user_id, scope, message.chat.id, message.message_id, message.date.isoformat()))


def track(message, user_id, scope):
    activate(user_id, scope)
    # В callback message — старое сообщение бота, иногда сохранённый итог.
    # Его нельзя добавлять в список удаления нового диалога.
    if not message.from_user or not message.from_user.is_bot:
        remember(user_id, scope, message)


class CaptureMessages(BaseRequestMiddleware):
    async def __call__(self, make_request, bot, method):
        result = await make_request(bot, method)
        context = _context.get()
        if context and context[1] and method.__api_method__ in ('sendMessage', 'sendPhoto', 'sendDocument'):
            remember(context[0], context[1], result)
        return result


def card(user_id, name):
    if not available():
        return None
    with db._connection() as c:
        row = c.execute('SELECT chat_id,message_ids,complete FROM ui_cards WHERE user_id=? AND name=?', (user_id, name)).fetchone()
        if row and row[0] != db._user(c,user_id)['private_chat_id']:
            raise ValueError('Карточка относится к другому чату.')
    return (row[0], json.loads(row[1]), bool(row[2])) if row else None


def save_card(user_id, name, chat_id, ids, *, complete=True):
    with db._connection(True) as c:
        if db._user(c, user_id)['private_chat_id'] != chat_id:
            raise ValueError('Карточка относится к другому чату.')
        c.execute('''INSERT INTO ui_cards VALUES (?,?,?,?,?) ON CONFLICT(user_id,name)
            DO UPDATE SET chat_id=excluded.chat_id,message_ids=excluded.message_ids,complete=excluded.complete''',
                  (user_id, name, chat_id, json.dumps(ids), int(complete)))


async def send_card(message, user_id, name, text, markup=None, *, scope=None):
    """Повторный просмотр обновляет прежнюю карточку вместо новых копий."""
    activate(user_id, scope)
    old = card(user_id, name)
    old_ids = old[1] if old and old[0] == message.chat.id else []
    ids = []
    chunks = html_chunks(text)
    for i, chunk in enumerate(chunks):
        controls = markup if i == len(chunks) - 1 else None
        previous_id = old_ids[i] if i < len(old_ids) else None
        if previous_id:
            try:
                await message.bot.edit_message_text(chunk, chat_id=message.chat.id,
                    message_id=previous_id, parse_mode='HTML', reply_markup=controls or InlineKeyboardMarkup(inline_keyboard=[]))
                ids.append(previous_id)
                save_card(user_id,name,message.chat.id,ids+old_ids[len(ids):],complete=False)
                continue
            except TelegramBadRequest as error:
                if 'message is not modified' in str(error):
                    ids.append(previous_id)
                    save_card(user_id,name,message.chat.id,ids+old_ids[len(ids):],complete=False)
                    continue
        sent = await message.answer(chunk, parse_mode='HTML', reply_markup=controls)
        ids.append(sent.message_id)
        # При сбое следующей части повторная попытка обновит уже отправленные.
        save_card(user_id,name,message.chat.id,ids+old_ids[len(ids):],complete=False)
    for old_id in old_ids[len(ids):]:
        await hide_message(message.bot,message.chat.id,old_id)
    save_card(user_id, name, message.chat.id, ids)
    return ids


async def send_picture_card(message, user_id, name, picture):
    """При смене периода заменяем изображение, не добавляем следующий график."""
    activate(user_id, 'analytics')
    saved = card(user_id, name)
    photo = BufferedInputFile(picture, filename='analytics.png')
    if saved:
        try:
            await message.bot.edit_message_media(InputMediaPhoto(media=photo),
                chat_id=saved[0], message_id=saved[1][0])
            return
        except TelegramBadRequest as error:
            if 'message is not modified' in str(error):
                return
            await hide_card(message.bot, user_id, name)
    sent = await message.answer_photo(photo)
    save_card(user_id, name, message.chat.id, [sent.message_id])


async def hide_message(bot, chat_id, message_id):
    try:
        await bot.delete_message(chat_id,message_id)
        return True
    except TelegramBadRequest as error:
        if 'not found' in str(error).lower():
            return True
        # Сообщение старше 48 часов можно свернуть редактированием.
        try:
            await bot.edit_message_text('Сообщение скрыто.',chat_id=chat_id,message_id=message_id,
                                       reply_markup=InlineKeyboardMarkup(inline_keyboard=[]))
            return True
        except TelegramBadRequest as error:
            if 'message is not modified' in str(error).lower():
                return True
            try:
                await bot.edit_message_caption(chat_id=chat_id, message_id=message_id,
                    caption='Сообщение скрыто.', reply_markup=InlineKeyboardMarkup(inline_keyboard=[]))
                return True
            except TelegramAPIError:
                return False
        except TelegramAPIError:
            return False
    except TelegramAPIError:
        return False


async def hide_card(bot, user_id, name):
    saved = card(user_id, name)
    if not saved:
        return
    pending = []
    removed = []
    for mid in saved[1]:
        if await hide_message(bot,saved[0],mid):
            removed.append((user_id, saved[0], mid))
        else:
            pending.append(mid)
    with db._connection(True) as c:
        c.executemany('DELETE FROM chat_messages WHERE user_id=? AND chat_id=? AND message_id=?', removed)
        if not pending:
            c.execute('DELETE FROM ui_cards WHERE user_id=? AND name=?', (user_id, name))
    if pending:
        save_card(user_id, name, saved[0], pending, complete=False)


async def cleanup(bot, user_id, scope):
    if not available():
        return
    with db._connection() as c:
        messages = c.execute('SELECT chat_id,message_id,sent_at FROM chat_messages WHERE user_id=? AND scope=?',
                             (user_id, scope)).fetchall()
    for chat_id, mid, sent_at in messages:
        sent = datetime.fromisoformat(sent_at)
        if sent.tzinfo is None:
            sent = sent.replace(tzinfo=timezone.utc)
        if (datetime.now(timezone.utc) - sent).total_seconds() < 48*60*60:
            try:
                await bot.delete_message(chat_id, mid)
            except TelegramBadRequest as error:
                if 'not found' not in str(error).lower():
                    continue
            except TelegramAPIError:
                # Ошибка удаления не отменяет сохранённую тренировку или ответ.
                continue
        # Не пытаемся при каждом новом просмотре удалить уже удалённые сообщения.
        with db._connection(True) as c:
            c.execute('DELETE FROM chat_messages WHERE user_id=? AND chat_id=? AND message_id=?',
                      (user_id, chat_id, mid))
