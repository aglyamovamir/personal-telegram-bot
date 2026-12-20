"""Offline dispatcher tests: real routing/FSM, fake Telegram transport."""
import tempfile
import unittest
import asyncio
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiogram import Bot, Dispatcher, Router
from aiogram.client.session.base import BaseSession
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation
from aiogram.methods import SendMessage, SendPhoto, EditMessageText
from aiogram.types import Update, Message, User, Chat, CallbackQuery
from aiogram.exceptions import TelegramNetworkError

from access import PrivateAccessMiddleware
from access import allowed_telegram_ids
from database import db, programs, sessions
from database import metrics as personal_metrics
from database.migrations import migrate
from database.migrations_v2 import migrate_v2
from database.migrations_v3 import migrate_v3
from database.migrations_v4 import migrate_v4
from database.migrations_v5 import migrate_v5
from handlers import start, daily, today, program_editor, analytics
from legacy_schema import create_legacy_database
from scheduler import send_reminder, reschedule_notifications, send_due_reminders
from states.workout import WorkoutState
from states.daily import DailySurveyState, DailyScheduleState, DailyEditState
from program_fixtures import seed_catalog, friend_program, import_legacy_program, WORKOUTS


class FakeSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.requests = []
        self.edits = []
        self.delivered = []

    async def close(self):
        pass

    async def make_request(self, bot, method, timeout=None):
        edited_id = None
        if isinstance(method, EditMessageText):
            edited_id = method.message_id
            self.edits.append(method)
            # Keep the existing screen assertions independent of send vs edit.
            method = SendMessage(chat_id=method.chat_id, text=method.text,
                                 reply_markup=method.reply_markup, parse_mode=method.parse_mode)
        self.requests.append(method)
        if isinstance(method, (SendMessage, SendPhoto)):
            result = Message(message_id=edited_id or 100000+len(self.requests), date=datetime.now(timezone.utc),
                           chat=Chat(id=int(method.chat_id), type='private'),
                           text=method.text if isinstance(method,SendMessage) else None,
                           caption=method.caption if isinstance(method,SendPhoto) else None,
                           from_user=User(id=bot.id, is_bot=True, first_name='Bot'),
                           reply_markup=method.reply_markup if hasattr(method.reply_markup, 'inline_keyboard') else None)
            self.delivered.append(result)
            return result
        return True

    async def stream_content(self, *args, **kwargs):
        raise AssertionError('Network is forbidden in tests')
        yield b''


class TelegramTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix='life-bot-handlers-')
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / 'test.sqlite3'
        create_legacy_database(path)
        migrate(path, 111)
        migrate_v2(path)
        migrate_v3(path)
        migrate_v4(path)
        migrate_v5(path)
        patcher = patch.object(db, 'DB_PATH', str(path))
        patcher.start()
        self.addCleanup(patcher.stop)
        env = patch.dict('os.environ', {'ALLOWED_TELEGRAM_IDS': '111,222', 'GOOGLE_SHEETS_OWNER_TELEGRAM_ID': ''})
        env.start()
        self.addCleanup(env.stop)
        # A second guard catches any accidental attempt to authorize Google.
        google = patch('google_sheets.gspread.authorize', side_effect=AssertionError('Google network forbidden'))
        self.authorize = google.start()
        self.addCleanup(google.stop)
        charts = patch('handlers.analytics.render_chart', side_effect=lambda records, *args, **kwargs:
                       b'fake-png' if any(r.get('date') for r in records) else None)
        charts.start()
        self.addCleanup(charts.stop)
        self.session = FakeSession()
        self.bot = Bot(token='123456:FAKE_TEST_TOKEN', session=self.session)
        from chat import CaptureMessages
        self.bot.session.middleware(CaptureMessages())
        self.dp = Dispatcher(storage=MemoryStorage(), events_isolation=SimpleEventIsolation())
        self.dp.message.outer_middleware(PrivateAccessMiddleware())
        self.dp.callback_query.outer_middleware(PrivateAccessMiddleware())
        # Copy registered handlers to fresh routers (global routers cannot be
        # attached to multiple dispatchers). No production startup is invoked.
        for module in (analytics, start, program_editor, daily, today):
            router = Router()
            router.message.handlers.extend(module.router.message.handlers)
            router.callback_query.handlers.extend(module.router.callback_query.handlers)
            self.dp.include_router(router)
        self.counter = 0
        self.uid = db.get_or_create_user(111, 111)['id']
        self.friend = db.get_or_create_user(222, 222)['id']
        seed_catalog()
        import_legacy_program(self.uid)
        friend_program(self.friend)

    async def asyncTearDown(self):
        await start.finish_exports()
        self.authorize.assert_not_called()
        await self.dp.storage.close()
        await self.bot.session.close()

    def message(self, telegram_id, text=None, *, group=False, bot_author=False):
        self.counter += 1
        return Message(message_id=self.counter, date=datetime.now(timezone.utc),
                       chat=Chat(id=-10 if group else telegram_id, type='group' if group else 'private'),
                       from_user=User(id=self.bot.id if bot_author else telegram_id,
                                      is_bot=bot_author, first_name='Test'), text=text)

    async def send(self, telegram_id, text, **kwargs):
        message = self.message(telegram_id, text, **kwargs)
        await self.dp.feed_update(self.bot, Update(update_id=self.counter, message=message))

    async def click(self, telegram_id, data):
        if data.startswith('workout_') and telegram_id in (111, 222):
            uid = self.uid if telegram_id == 111 else self.friend
            program = programs.get_active_program(uid)
            day = next((d for d in program['days'] if d['name'] == data[8:]), program['days'][0])
            data = f"day:{day['id']}"
        message = self.message(telegram_id, 'bot controls', bot_author=True)
        callback = CallbackQuery(id=str(self.counter), from_user=User(id=telegram_id, is_bot=False, first_name='Test'),
                                 chat_instance='test', message=message, data=data)
        await self.dp.feed_update(self.bot, Update(update_id=self.counter, callback_query=callback))

    def context(self, telegram_id):
        return self.dp.fsm.get_context(bot=self.bot, chat_id=telegram_id, user_id=telegram_id)

    def last_control(self, telegram_id, action):
        for request in reversed(self.session.requests):
            if isinstance(request, SendMessage) and request.chat_id == telegram_id and request.reply_markup:
                for row in request.reply_markup.inline_keyboard:
                    for button in row:
                        if button.callback_data.startswith(action + ':'):
                            return button.callback_data
        self.fail('No workout control was sent')



class HandlerTests(TelegramTestCase):
    async def test_private_allowlist_blocks_before_registration(self):
        await self.send(333, '/start')
        await self.send(444, '/start', group=True)
        c = db.get_connection()
        try:
            self.assertEqual(c.execute('SELECT telegram_user_id FROM users ORDER BY id').fetchall(), [(111,), (222,)])
        finally:
            c.close()
        await self.click(333, 'workout_A')
        self.assertIsNone(db.get_active_workout(self.uid))
        with patch.dict('os.environ', {'ALLOWED_TELEGRAM_IDS': ''}):
            with self.assertRaises(RuntimeError):
                allowed_telegram_ids()

    async def test_full_abc_workouts_keep_parsing_and_auto_completion(self):
        for name in ('A', 'B', 'C'):
            await self.click(111, f'workout_{name}')
            context = self.context(111)
            wid = db.get_active_workout(self.uid)[0]
            count = len(WORKOUTS[name])
            for _ in range(count):
                await self.send(111, '20 10\n\n50 8 3')
            self.assertIsNone(await context.get_state())
            self.assertIsNone(db.get_active_workout(self.uid))
            self.assertEqual(len(db.get_workout_sets(self.uid, wid)), count * 4)
            self.assertIsNotNone(db.get_last_workout_by_type(self.uid, name))

    async def test_daily_date_is_captured_at_start_and_cancel_is_explicit(self):
        with patch('handlers.daily.user_today', return_value='2026-11-08'):
            await self.send(111, '/morning')
        for text in ('23:00', '07:00', '8:00', '80'):
            await self.send(111, text)
        self.assertEqual(db.get_daily_metrics(self.uid, '2026-11-08')[4], 80)
        await self.send(111, '/evening')
        await self.send(111, '/cancel')
        self.assertIsNone(await self.context(111).get_state())

    async def test_callback_identity_is_sender_not_bot_and_workouts_are_isolated(self):
        await self.click(111, 'workout_A')
        await self.click(222, 'workout_A')
        await self.send(111, '20 10')
        await self.send(222, '90 8')
        a, b = db.get_active_workout(self.uid)[0], db.get_active_workout(self.friend)[0]
        self.assertEqual(db.get_workout_sets(self.uid, a)[0][4:], (20, 10))
        self.assertEqual(db.get_workout_sets(self.friend, b)[0][4:], (90, 8))

    async def test_non_survey_commands_and_reminders_preserve_workout_fsm(self):
        await self.click(111, 'workout_A')
        context = self.context(111)
        before = await context.get_data()
        for text in ('/change_time', '/edit_day', '/start', '/today', '/help'):
            await self.send(111, text)
            self.assertEqual(await context.get_state(), WorkoutState.waiting_for_exercise_input.state)
            self.assertEqual(await context.get_data(), before)
        db.save_user_settings(self.uid, '07:00', '22:00')
        await send_reminder(self.bot, self.uid, 'morning')
        self.assertEqual(await context.get_data(), before)
        self.assertEqual(await context.get_state(), WorkoutState.waiting_for_exercise_input.state)

    async def test_postpone_stale_and_foreign_buttons_and_finish(self):
        await self.click(111, 'workout_A')
        stale = self.last_control(111, 'postpone')
        await self.click(111, stale)
        context = self.context(111)
        self.assertEqual((await context.get_data())['exercise_index'], 1)
        await self.click(111, stale)
        self.assertEqual((await context.get_data())['exercise_index'], 1)
        await self.click(222, 'workout_A')
        other_context = self.context(222)
        other_before = await other_context.get_data()
        await self.click(222, self.last_control(111, 'finish'))
        self.assertEqual(await other_context.get_data(), other_before)
        await self.send(111, '50 10')
        self.assertEqual((await context.get_data())['exercise_index'], 0)
        await self.click(111, self.last_control(111, 'finish'))
        self.assertIsNone(await context.get_state())
        self.assertIsNotNone(db.get_last_workout(self.uid))
        self.assertIsNotNone(db.get_active_workout(self.friend))

    async def test_daily_dialogs_editing_and_settings_are_personal(self):
        for telegram_id, score in ((111, '80'), (222, '40')):
            for text in ('/morning', '23:00', '07:00', '8:00', score):
                await self.send(telegram_id, text)
        day = db.user_today(self.uid)
        self.assertEqual(db.get_daily_metrics(self.uid, day)[4], 80)
        self.assertEqual(db.get_daily_metrics(self.friend, day)[4], 40)
        for text in ('/evening', '7', '3', '8', '1234', '2:00'):
            await self.send(222, text)
        self.assertEqual(db.get_daily_metrics(self.friend, day)[8], 1234)
        self.assertIsNone(db.get_daily_metrics(self.uid, day)[8])
        for text in ('/edit_day', datetime.fromisoformat(day).strftime('%d.%m.%Y'), '4', '90'):
            await self.send(111, text)
        self.assertEqual(db.get_daily_metrics(self.uid, day)[4], 90)
        self.assertEqual(db.get_daily_metrics(self.friend, day)[4], 40)
        for text in ('/change_time', '09:00', '23:00'):
            await self.send(222, text)
        self.assertEqual(db.get_user_settings(self.friend)[:2], ('09:00', '23:00'))
        self.assertIsNone(db.get_user_settings(self.uid))

    async def test_morning_distinguishes_clock_time_from_duration(self):
        await self.send(111, '/morning')
        for value in ('24:00', '23:60', '-1:15', 'wrong'):
            await self.send(111, value)
            self.assertEqual(await self.context(111).get_state(), DailySurveyState.answer.state)
            qid = (await self.context(111).get_data())['metric_question']
            self.assertEqual(personal_metrics.question(self.uid,qid)['code'],'sleep_start')
        await self.send(111, ' 7:05 ')
        self.assertEqual(db.get_daily_metrics(self.uid,db.user_today(self.uid))[1], '07:05')
        await self.send(111, '23:59')
        for value in ('2:60', '-1:00'):
            await self.send(111, value)
            self.assertEqual(await self.context(111).get_state(), DailySurveyState.answer.state)
            qid = (await self.context(111).get_data())['metric_question']
            self.assertEqual(personal_metrics.question(self.uid,qid)['code'],'sleep_duration_minutes')
        await self.send(111, '25:05')
        await self.send(111, '88')
        metrics = db.get_daily_metrics(self.uid, db.user_today(self.uid))
        self.assertEqual(metrics[1:5], ('07:05', '23:59', 1505, 88))

    async def test_evening_duration_validation_preserves_morning_fields(self):
        day = db.user_today(self.uid)
        db.save_morning_metrics(self.uid, day, '23:00', '07:00', 480, 80)
        for text in ('/evening', '7', '3', '8', '1234'):
            await self.send(111, text)
        for value in ('-1:00', '2:60'):
            await self.send(111, value)
            self.assertEqual(await self.context(111).get_state(), DailySurveyState.answer.state)
            qid = (await self.context(111).get_data())['metric_question']
            self.assertEqual(personal_metrics.question(self.uid,qid)['code'],'screen_time_minutes')
        await self.send(111, '25:05')
        metrics = db.get_daily_metrics(self.uid, day)
        self.assertEqual(metrics[1:5], ('23:00', '07:00', 480, 80))
        self.assertEqual(metrics[5:], (7, 3, 8, 1234, 1505))

    async def test_schedule_rejects_invalid_clocks_without_reformatting_valid_input(self):
        await self.send(111, '/change_time')
        for value in ('24:00', '12:60'):
            await self.send(111, value)
            self.assertEqual(await self.context(111).get_state(), DailyScheduleState.morning_time.state)
        await self.send(111, ' 7:05 ')
        await self.send(111, '24:00')
        self.assertEqual(await self.context(111).get_state(), DailyScheduleState.evening_time.state)
        await self.send(111, '23:59')
        self.assertEqual(db.get_user_settings(self.uid)[:2], ('7:05', '23:59'))

    async def test_edit_time_and_duration_keep_existing_formats_and_other_fields(self):
        day = db.user_today(self.uid)
        date_text = datetime.fromisoformat(day).strftime('%d.%m.%Y')
        db.save_morning_metrics(self.uid, day, '23:00', '07:00', 480, 80)
        for text in ('/edit_day', date_text, '1', '24:00'):
            await self.send(111, text)
        self.assertEqual(await self.context(111).get_state(), DailyEditState.value.state)
        self.assertEqual(db.get_daily_metrics(self.uid, day)[1], '23:00')
        await self.send(111, '7:05')
        self.assertEqual(db.get_daily_metrics(self.uid, day)[1], '07:05')
        for text in ('/edit_day', date_text, '3', '2:60'):
            await self.send(111, text)
        self.assertEqual(await self.context(111).get_state(), DailyEditState.value.state)
        self.assertEqual(db.get_daily_metrics(self.uid, day)[3], 480)
        await self.send(111, '25:05')
        self.assertEqual(db.get_daily_metrics(self.uid, day)[1:5], ('07:05', '07:00', 1505, 80))

    async def test_restart_orphan_can_be_explicitly_finished_or_cancelled(self):
        wid = db.create_workout(self.uid, 'A')  # No in-memory FSM after restart.
        db.save_set(self.uid, wid, 'Жим', 1, 40, 8)
        await self.click(111, 'workout_B')
        self.assertEqual(db.get_active_workout(self.uid)[0], wid)
        await self.send(111, '/exit')
        self.assertIsNotNone(db.get_workout(self.uid, wid)[3])
        other = db.create_workout(self.uid, 'B')
        await self.send(111, '/cancel')
        await self.click(111, self.last_control(111, 'deleteworkout'))
        with self.assertRaises(db.WorkoutAccessError):
            db.get_workout(self.uid, other)

    async def test_snapshot_workout_resumes_after_memory_loss_and_program_edit(self):
        await self.click(111, 'nextday')
        await self.click(111, self.last_control(111, 'postpone'))
        await self.send(111, '40 8')
        active = db.get_active_workout(self.uid)
        before = sessions.get_session(self.uid, active[0])
        program = programs.get_active_program(self.uid)
        programs.update_program(self.uid, program['id'], name='Edited while training', days=[
            dict(name='New day', exercises=[dict(exercise_id='bench-press', working_sets=1)])
        ])
        await self.context(111).clear()  # Simulate complete loss of MemoryStorage.
        await self.send(111, '/resume')
        cache = await self.context(111).get_data()
        self.assertEqual(cache['exercise_index'], before['progress']['current'])
        self.assertEqual(cache['revision'], before['revision'])
        self.assertEqual(sessions.get_session(self.uid, active[0])['snapshot'], before['snapshot'])
        await self.send(111, '50 10')
        self.assertEqual(len(db.get_workout_sets(self.uid, active[0])), 2)

    async def test_foreign_day_and_new_user_without_program(self):
        day = programs.get_active_program(self.uid)['days'][0]['id']
        await self.click(222, f'day:{day}')
        self.assertIsNone(db.get_active_workout(self.friend))
        with patch.dict('os.environ', {'ALLOWED_TELEGRAM_IDS': '111,222,333'}):
            await self.send(333, '/start')
            await self.send(333, '/resume')
        new = db.get_or_create_user(333, 333)
        self.assertEqual(programs.list_programs(new['id']), [])

    async def test_schedule_uses_one_restart_safe_checker(self):
        db.save_user_settings(self.uid, '07:00', '22:00')
        db.save_user_settings(self.friend, '09:00', '23:00')
        with patch('scheduler.scheduler') as scheduler:
            scheduler.get_job.return_value = None
            reschedule_notifications(self.bot, self.uid)
            reschedule_notifications(self.bot, self.friend)
            ids = [call.kwargs['id'] for call in scheduler.add_job.call_args_list]
            self.assertEqual(set(ids), {'daily-reminders'})
            self.assertTrue(all(call.kwargs['misfire_grace_time'] == 1800 for call in scheduler.add_job.call_args_list))
        with patch('scheduler.allowed_telegram_ids', return_value={111}):
            bot = AsyncMock()
            await send_reminder(bot, self.friend, 'evening')
            bot.send_message.assert_not_called()


class ReminderTests(TelegramTestCase):
    def reminders(self):
        return [r for r in self.session.requests if isinstance(r, SendMessage)]

    async def test_real_scheduler_checks_immediately_after_start(self):
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        from scheduler import schedule_all_notifications
        checked = asyncio.Event()
        async def check(bot):
            checked.set()
        real_scheduler = AsyncIOScheduler(timezone='UTC')
        with patch('scheduler.scheduler', real_scheduler), patch('scheduler.send_due_reminders', check):
            schedule_all_notifications(self.bot)
            real_scheduler.start()
            try:
                await asyncio.wait_for(checked.wait(), timeout=2)
            finally:
                real_scheduler.shutdown(wait=False)
                await asyncio.sleep(0)

    async def test_catchup_is_personal_uses_timezone_and_persists_delivery(self):
        db.save_user_settings(self.uid, '07:00', '22:00')
        db.save_user_settings(self.friend, '09:00', '23:00')
        with db._connection(True) as c:
            c.execute("UPDATE users SET timezone='Asia/Yekaterinburg' WHERE id=?", (self.friend,))
        now = datetime(2026, 11, 9, 4, 10, tzinfo=timezone.utc)
        await send_due_reminders(self.bot, now=now)
        self.assertEqual({r.chat_id for r in self.reminders()}, {111, 222})
        with db._connection() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM chat_messages WHERE scope='reminder:morning:2026-11-09'").fetchone()[0], 2)
        # Повторная проверка читает отметки из SQLite, а не из кеша процесса.
        self.session.requests.clear()
        await send_due_reminders(self.bot, now=now + timedelta(minutes=10))
        self.assertEqual(self.reminders(), [])

    async def test_window_includes_thirty_minutes_but_not_thirty_one(self):
        db.save_user_settings(self.uid, '07:00', '22:00')
        now = datetime(2026, 11, 9, 4, 31, tzinfo=timezone.utc)
        await send_due_reminders(self.bot, now=now)
        self.assertEqual(self.reminders(), [])
        await send_due_reminders(self.bot, now=now - timedelta(minutes=1))
        self.assertEqual(len(self.reminders()), 1)

    async def test_completed_empty_and_disabled_surveys_are_not_reminded(self):
        db.save_user_settings(self.uid, '07:00', '07:00')
        for q in personal_metrics.questions(self.uid, 'morning'):
            personal_metrics.save_answer(self.uid, '2026-11-09', 'morning', q['id'], '', missing=True)
        for q in personal_metrics.questions(self.uid, 'evening'):
            personal_metrics.configure(self.uid, 'evening', q['id'], 'remove')
        await send_due_reminders(self.bot, now=datetime(2026, 11, 9, 4, 10, tzinfo=timezone.utc))
        self.assertEqual(self.reminders(), [])
        db.save_user_settings(self.friend, '07:00', '22:00')
        with db._connection(True) as c:
            c.execute('UPDATE user_settings SET morning_enabled=0 WHERE user_id=?', (self.friend,))
        await send_due_reminders(self.bot, now=datetime(2026, 11, 9, 4, 10, tzinfo=timezone.utc))
        self.assertEqual(self.reminders(), [])

    async def test_partial_survey_offers_to_continue_without_changing_fsm(self):
        db.save_user_settings(self.uid, '07:00', '22:00')
        question = personal_metrics.questions(self.uid, 'morning')[0]
        personal_metrics.save_answer(self.uid, '2026-11-09', 'morning', question['id'], '23:00')
        await self.click(111, 'nextday')
        before = await self.context(111).get_data()
        current = await self.context(111).get_state()
        self.session.requests.clear()
        with patch('scheduler.db.user_today', return_value='2026-11-09'):
            await send_due_reminders(self.bot, now=datetime(2026, 11, 9, 4, 10, tzinfo=timezone.utc))
        self.assertIn('Продолжить утренний опрос', self.reminders()[-1].text)
        self.assertEqual(await self.context(111).get_data(), before)
        self.assertEqual(await self.context(111).get_state(), current)

    async def test_network_failure_retries_next_tick_without_marking_delivery(self):
        db.save_user_settings(self.uid, '07:00', '22:00')
        now = datetime(2026, 11, 9, 4, 10, tzinfo=timezone.utc)
        real = self.session.make_request
        async def fail(bot, method, timeout=None):
            if isinstance(method, SendMessage):
                raise TelegramNetworkError(method=method, message='offline')
            return await real(bot, method, timeout)
        with patch.object(self.session, 'make_request', side_effect=fail):
            await send_due_reminders(self.bot, now=now)
        with db._connection() as c:
            self.assertIsNone(c.execute("SELECT 1 FROM chat_messages WHERE scope LIKE 'reminder:%'").fetchone())
        await send_due_reminders(self.bot, now=now + timedelta(minutes=1))
        self.assertEqual(len(self.reminders()), 1)

    async def test_midnight_catchup_opens_correct_day(self):
        db.save_user_settings(self.uid, '07:00', '23:50')
        now = datetime(2026, 11, 9, 21, 5, tzinfo=timezone.utc)  # Москва: 10 ноября, 00:05.
        with patch('scheduler.db.user_today', return_value='2026-11-10'):
            await send_due_reminders(self.bot, now=now)
        notice = self.reminders()[-1]
        self.assertIn('09.11.2026', notice.text)
        data = notice.reply_markup.inline_keyboard[0][0].callback_data
        self.assertEqual(data, 'mt:resume:evening:2026-11-09')
        await self.click(111, data)
        self.assertEqual((await self.context(111).get_data())['metric_date'], '2026-11-09')

    async def test_bad_timezone_does_not_stop_another_users_notification(self):
        db.save_user_settings(self.uid, '07:00', '22:00')
        db.save_user_settings(self.friend, '07:00', '22:00')
        with db._connection(True) as c:
            c.execute("UPDATE users SET timezone='Unknown/Nowhere' WHERE id=?", (self.uid,))
        await send_due_reminders(self.bot, now=datetime(2026, 11, 9, 4, 10, tzinfo=timezone.utc))
        self.assertEqual([r.chat_id for r in self.reminders()], [222])

    async def test_setting_time_enables_previously_disabled_schedule(self):
        db.save_user_settings(self.uid, '07:00', '22:00')
        with db._connection(True) as c:
            c.execute('UPDATE user_settings SET morning_enabled=0,evening_enabled=0 WHERE user_id=?', (self.uid,))
        db.save_user_settings(self.uid, '08:00', '23:00')
        self.assertEqual(db.get_user_settings(self.uid), ('08:00', '23:00', 1, 1))
        await send_due_reminders(self.bot, now=datetime(2026, 11, 9, 5, 10, tzinfo=timezone.utc))
        self.assertEqual(len(self.reminders()), 1)

    async def test_release_adds_missing_owner_only_once_and_preserves_changes(self):
        self.assertTrue(db.ensure_owner_schedule('08:30', '21:00'))
        self.assertIsNone(db.get_user_settings(self.friend))
        self.assertEqual(len(list(Path(db.DB_PATH).parent.glob('*.before-reminders-*.backup'))), 1)
        db.save_user_settings(self.uid, '10:00', '20:30')
        self.assertFalse(db.ensure_owner_schedule('08:30','21:00'))
        self.assertEqual(db.get_user_settings(self.uid), ('10:00','20:30',1,1))
        await send_due_reminders(self.bot, now=datetime(2026,11,9,7,0,tzinfo=timezone.utc))
        self.assertEqual([m.chat_id for m in self.reminders()], [111])
        await self.send(111, '/change_time')
        self.assertIn('Europe/Moscow', self.reminders()[-1].text)
        self.assertIn('10:00', self.reminders()[-1].text)
        await self.click(111,'schedule:keep')
        self.assertEqual(db.get_user_settings(self.uid)[:2], ('10:00','20:30'))

    async def test_invalid_morning_does_not_block_legacy_evening(self):
        with db._connection(True) as c:
            c.execute('INSERT INTO user_settings VALUES (?,?,?,?,?)', (self.uid,'bad','21:15:00',1,1))
        await send_due_reminders(self.bot, now=datetime(2026,11,9,18,15,tzinfo=timezone.utc))
        self.assertEqual(len(self.reminders()), 1)
        self.assertIn('Вечерний', self.reminders()[-1].text)
