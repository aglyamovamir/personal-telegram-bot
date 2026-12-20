"""Only temporary SQLite databases, fake Telegram and in-memory PNGs."""
import asyncio
import sqlite3
from contextlib import closing
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from io import BytesIO
from tempfile import TemporaryDirectory
from unittest.mock import patch

from aiogram.methods import SendMessage, SendPhoto, DeleteMessage, EditMessageMedia
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
import chat
from database import db, programs, sessions
from database import analytics as facts
from workouts import analytics_presentation as view
from workouts.charts import render_chart
from test_database import TemporaryDatabaseTestCase
from test_handlers import TelegramTestCase
from program_fixtures import seed_catalog, import_legacy_program


class AnalyticsDatabaseTests(TemporaryDatabaseTestCase):
    def setUp(self):
        super().setUp()
        seed_catalog()
        import_legacy_program(self.user_id)
        self.friend = db.get_or_create_user(222, 222)['id']

    def workout(self, day='A', sets=((50, 10, False),), *, user=None,
                exercise='bench-press', started='2026-11-01T12:00:00+03:00', completed=True):
        user = user or self.user_id
        wid = db.create_workout(user, day)
        for i, (weight, reps, warmup) in enumerate(sets, 1):
            db.save_set(user, wid, 'Recorded name', i, weight, reps, warmup, exercise)
        if completed:
            db.finish_workout(user, wid)
        with db._connection(True) as c:
            c.execute('UPDATE workouts SET started_at=?,finished_at=? WHERE id=? AND user_id=?',
                      (started, '2026-11-01T13:00:00+03:00' if completed else None, wid, user))
        return wid

    def test_calculations_ignore_warmup_keep_zero_fractional_and_never_double(self):
        wid = self.workout(sets=((100, 20, True), (16, 10, False), (16, 10, False),
                                 (16, 10, False), (0, 8, False), (16.5, 4, False)))
        m = facts.load(self.user_id)['records'][wid]['metrics']
        self.assertEqual(m['sets'], 5)
        self.assertEqual(m['volume'], Decimal(546))
        self.assertEqual(m['reps'], 42)
        self.assertEqual(m['maximum'], Decimal('16.5'))
        self.assertEqual(m['maximum_reps'], [4])

    def test_history_deletion_keeps_backup_and_only_removes_selected_workout(self):
        first = self.workout()
        second = self.workout()
        foreign = self.workout(user=self.friend)
        active = self.workout(completed=False)
        with db._connection() as c:
            before = c.iterdump()
            before = list(before)
        history = db.get_history_workout(self.user_id, first)
        _, backup_path = db.backup_history_workout(self.user_id, first, db.history_fingerprint(history))
        db.delete_history_workout(self.user_id, first, db.history_fingerprint(history))
        with closing(sqlite3.connect(backup_path)) as backup:
            self.assertEqual(list(backup.iterdump()), before)
        self.assertEqual(set(facts.load(self.user_id)['records']), {second})
        self.assertEqual(db.get_active_workout(self.user_id)[0], active)
        self.assertIsNotNone(db.get_workout(self.friend, foreign)[3])
        with db._connection() as c:
            self.assertFalse(c.execute('SELECT 1 FROM workout_sets WHERE workout_id=?', (first,)).fetchone())
            self.assertEqual(c.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_history_deletion_refuses_foreign_active_and_changed_facts(self):
        own = self.workout()
        other = self.workout(user=self.friend)
        active = self.workout(completed=False)
        history = db.get_history_workout(self.user_id, own)
        with db._connection(True) as c:
            c.execute('UPDATE workout_sets SET weight=51 WHERE workout_id=?', (own,))
        for wid in (own, other, active, 99999):
            with self.subTest(wid=wid), self.assertRaises(db.WorkoutAccessError):
                db.delete_history_workout(self.user_id, wid, db.history_fingerprint(history))
        self.assertEqual(list(self.db_path.parent.glob('*.backup')), [])
        self.assertEqual(len(db.get_workout_sets(self.user_id, own)), 1)

    def test_history_deletion_rolls_back_sets_if_workout_delete_fails(self):
        wid = self.workout()
        history = db.get_history_workout(self.user_id, wid)
        with db._connection(True) as c:
            c.execute("CREATE TRIGGER refuse_delete BEFORE DELETE ON workouts BEGIN SELECT RAISE(ABORT, 'blocked'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            db.delete_history_workout(self.user_id, wid, db.history_fingerprint(history))
        self.assertEqual(db.get_history_workout(self.user_id, wid), history)

    def test_history_deletion_cascades_snapshot_without_rewinding_program(self):
        session = sessions.start_day(self.user_id)
        wid = session['workout_id']
        sessions.complete_exercise(self.user_id, wid, session['revision'],
                                   [dict(weight=50, reps=8, is_warmup=False)])
        db.finish_workout(self.user_id, wid)
        program = programs.get_active_program(self.user_id)
        history = db.get_history_workout(self.user_id, wid)
        db.delete_history_workout(self.user_id, wid, db.history_fingerprint(history))
        self.assertEqual(programs.get_active_program(self.user_id), program)
        with db._connection() as c:
            for table in ('workout_sessions', 'workout_set_occurrences'):
                self.assertIsNone(c.execute(f'SELECT 1 FROM {table} WHERE workout_id=?', (wid,)).fetchone())

    def test_backup_failure_leaves_history_intact(self):
        wid = self.workout()
        history = db.get_history_workout(self.user_id, wid)
        connect = sqlite3.connect
        def full_disk(path, *args, **kwargs):
            if str(path).endswith('.backup'):
                raise sqlite3.OperationalError('disk full')
            return connect(path, *args, **kwargs)
        with patch('database.db.sqlite3.connect', side_effect=full_disk):
            with self.assertRaises(sqlite3.Error):
                db.backup_history_workout(self.user_id, wid, db.history_fingerprint(history))
        self.assertEqual(db.get_history_workout(self.user_id, wid), history)

    def test_all_maximum_weight_repetitions_remain_visible(self):
        wid = self.workout(sets=((60, 10, False), (70, 8, False), (70, 7, False), (70, 6, False)))
        m = facts.load(self.user_id)['records'][wid]['metrics']
        self.assertEqual(m['maximum_reps'], [8, 7, 6])

    def test_invalid_numbers_not_counted_and_warned_without_modifying_facts(self):
        occurrences = [dict(sets=[dict(weight='NaN', reps=8, is_warmup=False),
                                 dict(weight=-5, reps=8, is_warmup=False),
                                 dict(weight=10, reps=0, is_warmup=False),
                                 dict(weight=0, reps=12, is_warmup=False)])]
        metrics = facts.measures(occurrences)
        self.assertEqual(metrics['invalid'], 3)
        self.assertEqual(metrics['sets'], 1)
        self.assertEqual(metrics['reps'], 12)
        self.assertEqual(metrics['volume'], 0)

    def test_period_all_keeps_large_history_and_labels_do_not_change_values(self):
        wid = self.workout()
        data = facts.load(self.user_id)
        record = data['records'][wid]
        records = [{**record, 'id': i} for i in range(250)]
        self.assertEqual(len(facts.period_records(records)), 250)
        exercise = facts.available_exercises(data)[0]
        summary = view.exercise_summary({**exercise, 'equipment': 'dumbbell'}, records)
        self.assertIn('Вес одной гантели', summary)
        self.assertIn('Тренировок: 250', summary)
        self.assertEqual(record['metrics']['volume'], 500)

    def test_zero_baseline_never_divides_by_zero_or_calls_work_absent(self):
        old = self.workout(sets=((0, 12, False),))
        wid = self.workout(sets=((10, 10, False),), started='2026-11-08T12:00:00+03:00')
        data = facts.load(self.user_id)
        current, previous = facts.breakdown(data, wid)
        self.assertEqual(previous['id'], old)
        self.assertIn('раньше было 0', view.summary(current, previous))
        self.assertEqual(previous['metrics']['sets'], 1)
        self.assertNotIn('100%', view.summary(current, previous))

    def test_latest_same_day_by_date_not_id_or_another_day(self):
        first = self.workout(started='2026-10-01T12:00:00+03:00')
        latest = self.workout(started='2026-11-08T12:00:00+03:00')
        backdated = self.workout(started='2026-10-20T12:00:00+03:00')
        self.workout('C', started='2026-11-09T12:00:00+03:00')
        current, previous = facts.breakdown(facts.load(self.user_id), latest)
        self.assertEqual((current['id'], previous['id']), (latest, backdated))
        self.assertNotEqual(previous['id'], first)

    def test_isolation_active_foreign_ids_and_null_legacy_ids(self):
        own = self.workout(exercise=None)
        other = self.workout(user=self.friend, exercise='squat')
        active = self.workout(completed=False)
        data = facts.load(self.user_id)
        self.assertEqual(set(data['records']), {own})
        self.assertEqual(facts.available_exercises(data), [])
        for wid in (other, active, 99999):
            with self.assertRaises(db.WorkoutAccessError):
                facts.breakdown(data, wid)
        self.assertEqual(data['records'][own]['metrics']['sets'], 1)

    def test_same_day_name_other_program_is_separate_and_snapshot_stays(self):
        old = self.workout()
        pid = programs.create_program(self.user_id, 'Another', [dict(name='A', exercises=[dict(exercise_id='bench-press')])], activate=True)
        session = sessions.start_day(self.user_id)
        sessions.complete_exercise(self.user_id, session['workout_id'], session['revision'],
                                   [dict(weight=80, reps=8, is_warmup=False)])
        data = facts.load(self.user_id)
        self.assertNotEqual(facts.group_for(data, old)['key'], facts.group_for(data, session['workout_id'])['key'])
        self.assertIsNone(facts.breakdown(data, session['workout_id'])[1])
        programs.delete_program(self.user_id, pid)
        data = facts.load(self.user_id)
        self.assertIn(session['workout_id'], data['records'])

    def test_repeated_occurrences_separate_in_report_one_point_per_session(self):
        wid = self.workout()
        with db._connection(True) as c:
            c.execute('INSERT INTO workout_sets(workout_id,exercise,exercise_id,set_number,is_warmup,weight,reps,created_at) VALUES (?,?,?,?,?,?,?,?)',
                      (wid, 'Recorded name', 'bench-press', 1, 0, 60, 8, '2026-11-01'))
        data = facts.load(self.user_id)
        current, _ = facts.breakdown(data, wid)
        self.assertEqual(len(current['occurrences']), 2)
        self.assertIn('включение 2', view.comparison(current, None))
        exercise = facts.available_exercises(data)[0]
        records = facts.exercise_records(data, exercise)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['metrics']['volume'], 980)

    def test_changed_composition_and_maximum_does_not_claim_strength(self):
        self.workout()
        wid = self.workout(exercise='squat', sets=((70, 3, False),), started='2026-11-08T12:00:00+03:00')
        current, previous = facts.breakdown(facts.load(self.user_id), wid)
        self.assertIn('Состав тренировки изменился', view.summary(current, previous))
        comparison = view.comparison(current, previous)
        self.assertIn('Новая запись', comparison)
        self.assertIn('не записано', comparison)
        self.assertNotIn('стал сильнее', comparison)

    def test_calendar_periods_timezone_boundary_and_invalid_dates(self):
        boundary = self.workout(started='2026-08-08T22:00:00+00:00')
        before = self.workout(started='2026-08-08T20:00:00+00:00')
        invalid = self.workout(started='bad-date')
        records = list(facts.load(self.user_id)['records'].values())
        filtered = facts.period_records(records, 3, now=datetime(2026, 11, 9, tzinfo=timezone.utc), timezone_name='Europe/Moscow')
        self.assertEqual([r['id'] for r in filtered], [boundary])
        self.assertEqual(len(facts.period_records(records)), 3)
        with self.assertRaises(ValueError):
            facts.period_records(records, 7)
        current, previous = facts.breakdown(facts.load(self.user_id), invalid)
        self.assertIsNone(previous)
        self.assertIsNone(view.elapsed(current))

    def test_weight_labels_and_readonly_original_records(self):
        wid = self.workout()
        with db._connection() as c:
            before = c.execute('SELECT * FROM workout_sets').fetchall()
        data = facts.load(self.user_id)
        exercise = facts.available_exercises(data)[0]
        self.assertEqual(facts.weight_label({**exercise, 'equipment': 'dumbbell'}), 'Вес одной гантели')
        self.assertEqual(facts.weight_label({**exercise, 'external': 'weighted-dips'}), 'Дополнительный вес')
        facts.breakdown(data, wid)
        with db._connection() as c:
            self.assertEqual(c.execute('SELECT * FROM workout_sets').fetchall(), before)

    def test_chart_png_all_points_and_missing_dates(self):
        from PIL import Image
        self.workout()
        self.workout(started='2026-11-08T12:00:00+03:00', sets=((55, 8, False),))
        self.workout(started='bad')
        data = facts.load(self.user_id)
        records = list(data['records'].values())
        with TemporaryDirectory() as directory, patch.dict('os.environ', {'MPLCONFIGDIR': directory, 'MPLBACKEND': 'Agg'}):
            picture = render_chart(records, 'Условные данные', exercise_label='Вес одной гантели')
            self.assertTrue(picture.startswith(b'\x89PNG\r\n\x1a\n'))
            with Image.open(BytesIO(picture)) as image:
                self.assertGreater(image.height, 800)  # weight first, volume second
                self.assertGreater(image.width, 1000)
            self.assertIsNone(render_chart([r for r in records if r['date'] is None], 'Нет дат'))

    def test_custom_period_is_inclusive_and_uses_user_local_dates(self):
        on_day = self.workout(started='2026-11-08T22:00:00+00:00')
        before = self.workout(started='2026-11-08T20:00:00+00:00')
        missing = self.workout(started='bad-date')
        records = list(facts.load(self.user_id)['records'].values())
        self.assertEqual([r['id'] for r in facts.period_records(records, '20261109_20261109')], [on_day])
        for value in ('20261131_20261205', '20261205_20261101', '202601_20261205', '7'):
            with self.assertRaises(ValueError):
                facts.period_records(records, value)

    def test_chart_dates_are_proportional_and_labels_do_not_overlap(self):
        from matplotlib.figure import Figure
        record = dict(date=datetime(2026, 11, 1, tzinfo=timezone.utc), metrics=dict(volume=100, reps=10, maximum=10))
        records = [{**record, 'id': i, 'date': record['date'] + timedelta(days=day)}
                   for i, day in enumerate((0, 1, 11))]
        captured = []
        save = Figure.savefig
        def capture(figure, *args, **kwargs):
            result = save(figure, *args, **kwargs)
            ax = figure.axes[0]
            boxes = [label.get_window_extent(figure.canvas.get_renderer()) for label in ax.get_xticklabels()]
            captured.append((ax.lines[0].get_xdata(orig=False).copy(), boxes, figure.bbox.width))
            return result
        with patch.object(Figure, 'savefig', capture):
            render_chart(records, 'Условные данные')
        xs, boxes, width = captured[0]
        self.assertAlmostEqual((xs[2] - xs[1]) / (xs[1] - xs[0]), 10)
        self.assertTrue(all(a.x1 + 4 < b.x0 for a, b in zip(boxes, boxes[1:])))
        self.assertTrue(all(b.x0 >= 0 and b.x1 <= width for b in boxes))

    def test_long_chart_retains_every_point_and_displays_calendar_years(self):
        from matplotlib.figure import Figure
        record = dict(date=datetime(2025, 1, 1, tzinfo=timezone.utc), metrics=dict(volume=100, reps=10, maximum=10))
        records = [{**record, 'id': i, 'date': record['date'] + timedelta(days=i * 3)} for i in range(160)]
        figures = []
        save = Figure.savefig
        def capture(figure, *args, **kwargs):
            result = save(figure, *args, **kwargs)
            ax = figure.axes[0]
            figures.append((len(ax.lines[0].get_xdata()), '\n'.join(label.get_text() for label in ax.get_xticklabels())))
            return result
        with patch.object(Figure, 'savefig', capture):
            render_chart(records, 'Длинный период')
        count, labels = figures[0]
        self.assertEqual(count, 160)
        self.assertIn('2025', labels)
        self.assertIn('2026', labels)


class AnalyticsHandlerTests(TelegramTestCase):
    def workout(self, day='A', *, user=None, exercise='bench-press', weight=50):
        uid = user or self.uid
        wid = db.create_workout(uid, day)
        db.save_set(uid, wid, 'Personal recorded exercise', 1, weight, 8, False, exercise)
        db.finish_workout(uid, wid)
        return wid

    def texts(self):
        return '\n'.join((r.text if isinstance(r, SendMessage) else r.caption or '')
                         for r in self.session.requests if isinstance(r, (SendMessage, SendPhoto)))

    def current_buttons(self):
        message = next(r for r in reversed(self.session.requests) if isinstance(r, SendMessage) and r.reply_markup)
        return [button for row in message.reply_markup.inline_keyboard for button in row]

    async def test_exercise_button_shows_text_before_slow_chart(self):
        import threading
        self.workout()
        await self.click(111, 'an:list:0')
        selected = next(b.callback_data for b in self.current_buttons() if b.callback_data.startswith('an:ex:'))
        began = threading.Event()
        release = threading.Event()
        def delayed(*args, **kwargs):
            began.set()
            release.wait(5)
            return b'png'
        self.session.requests.clear()
        with patch('handlers.analytics.render_chart', side_effect=delayed):
            click = asyncio.create_task(self.click(111, selected))
            try:
                await asyncio.wait_for(asyncio.to_thread(began.wait, 2), timeout=3)
                self.assertTrue(began.is_set())
                self.assertIn('Лучший день', self.texts())
                self.assertIn('Все подходы', {b.text for b in self.current_buttons()})
                self.assertFalse(click.done())
            finally:
                release.set()
                await click
        self.assertTrue(any(isinstance(r, SendPhoto) for r in self.session.requests))

    async def test_exercise_render_failure_keeps_facts_and_workout_links(self):
        self.workout()
        eid = facts.available_exercises(facts.load(self.uid))[0]['id']
        with patch('handlers.analytics.render_chart', side_effect=RuntimeError('renderer failed')):
            await self.click(111, f'an:ex:{eid}:0')
        self.assertIn('График сейчас недоступен', self.texts())
        sets = next(b.callback_data for b in self.current_buttons() if b.text == 'Все подходы')
        await self.click(111, sets)
        self.assertIn('Рабочий: 50 кг × 8', self.texts())

    async def test_unexpected_exercise_error_returns_message_and_logs_cause(self):
        self.workout()
        eid = facts.available_exercises(facts.load(self.uid))[0]['id']
        with patch('handlers.analytics.view.exercise_summary', side_effect=TypeError('bad data')):
            with self.assertLogs('handlers.analytics', level='ERROR'):
                await self.click(111, f'an:ex:{eid}:0')
        self.assertIn('Не удалось открыть аналитику', self.texts())

    async def test_delete_dated_history_cancel_confirm_and_double_press(self):
        first, second = self.workout(), self.workout()
        group = db.get_history_days(self.uid)[0]
        local, _ = view.local_datetime(db.get_workout(self.uid, first)[2], 'Europe/Moscow')
        await self.click(111, f'hdates:{group["key"]}:{local:%Y-%m}:0')
        choices = [b.callback_data for b in self.current_buttons() if b.callback_data.startswith('history:')]
        self.assertEqual(set(choices), {f'history:{first}', f'history:{second}'})
        await self.click(111, f'history:{first}')
        await self.click(111, self.last_control(111, 'hdelete'))
        await self.click(111, self.last_control(111, 'hkeep'))
        self.assertEqual(len(facts.load(self.uid)['records']), 2)
        await self.click(111, f'hdelete:{first}')
        confirm = self.last_control(111, 'hconfirm')
        await self.click(111, confirm)
        self.assertEqual(set(facts.load(self.uid)['records']), {second})
        await self.click(111, confirm)
        self.assertEqual(set(facts.load(self.uid)['records']), {second})

    async def test_history_delete_preserves_active_input_and_rejects_wrong_user(self):
        wid = self.workout()
        await self.click(111, 'nextday')
        data = await self.context(111).get_data()
        current = await self.context(111).get_state()
        await self.click(111, f'hdelete:{wid}')
        confirm = self.last_control(111, 'hconfirm')
        await self.click(222, confirm)
        self.assertIsNotNone(db.get_workout(self.uid, wid)[3])
        await self.click(222, f'hdelete:{wid}')
        self.assertFalse(any(b.callback_data.startswith('hconfirm:') for r in self.session.requests
                             if isinstance(r, SendMessage) and r.chat_id == 222 and r.reply_markup
                             for row in r.reply_markup.inline_keyboard for b in row))
        await self.click(111, confirm)
        self.assertEqual(await self.context(111).get_data(), data)
        self.assertEqual(await self.context(111).get_state(), current)

    async def test_history_delete_rejects_old_confirmation_and_changed_workout(self):
        first, second = self.workout(), self.workout()
        await self.click(111, f'hdelete:{first}')
        old = self.last_control(111, 'hconfirm')
        await self.click(111, f'hdelete:{second}')
        await self.click(111, old)
        current = self.last_control(111, 'hconfirm')
        with db._connection(True) as c:
            c.execute('UPDATE workout_sets SET reps=9 WHERE workout_id=?', (second,))
        await self.click(111, current)
        self.assertEqual(set(facts.load(self.uid)['records']), {first, second})

    async def test_history_reopens_at_bottom_and_browses_one_card(self):
        first = self.workout()
        last = self.workout()
        await self.send(111, '/analytics')
        await self.click(111, 'an:history')
        choose = next(b.callback_data for b in self.current_buttons() if b.callback_data.startswith('hday:'))
        await self.click(111, choose)
        old = chat.card(self.uid, 'analytics-browser')[1]
        await self.click(111, f'history:{first}')
        await self.click(111, f'history:{last}')
        self.assertEqual(chat.card(self.uid, 'analytics-browser')[1], old)
        await self.send(111, '/analytics')
        new = chat.card(self.uid, 'analytics-browser')[1]
        self.assertNotEqual(old, new)
        deleted = [r.message_id for r in self.session.requests if isinstance(r, DeleteMessage)]
        self.assertTrue(set(old) <= set(deleted))
        await self.click(111, 'an:history')
        self.assertEqual(chat.card(self.uid, 'analytics-browser')[1], new)

    async def test_period_picker_collapses_and_reuses_graph(self):
        self.workout()
        eid = facts.available_exercises(facts.load(self.uid))[0]['id']
        await self.click(111, f'an:ex:{eid}:3')
        original = chat.card(self.uid, 'analytics-browser')[1]
        self.assertEqual(sum(b.text.startswith('Период:') for b in self.current_buttons()), 1)
        await self.click(111, f'an:periods:ex:{eid}:3')
        self.assertTrue({'✓ 3 месяца', '6 месяцев', 'Вся история', 'Другой период'} <= {b.text for b in self.current_buttons()})
        await self.click(111, f'an:ex:{eid}:6')
        self.assertEqual(chat.card(self.uid, 'analytics-browser')[1], original)
        self.assertIn('Период: 6 месяцев', {b.text for b in self.current_buttons()})
        self.assertEqual(sum(isinstance(r, SendPhoto) for r in self.session.requests), 1)
        self.assertEqual(sum(isinstance(r, EditMessageMedia) for r in self.session.requests), 1)

    async def test_custom_period_validation_cancellation_and_empty_range(self):
        self.workout()
        eid = facts.available_exercises(facts.load(self.uid))[0]['id']
        await self.click(111, f'an:ex:{eid}:3')
        await self.click(111, f'an:custom:ex:{eid}:3')
        await self.send(111, '05.12.2026 01.09.2026')
        self.assertIn('Дата начала', self.texts())
        self.assertEqual(await self.context(111).get_state(), 'AnalyticsState:period')
        await self.send(111, '31.11.2026 05.12.2026')
        self.assertIn('Проверь даты', self.texts())
        await self.send(111, '01.01.2020 31.01.2020')
        self.assertIsNone(await self.context(111).get_state())
        self.assertIsNone(chat.card(self.uid, 'analytics-prompt'))
        self.assertIsNone(chat.card(self.uid, 'analytics-chart'))
        self.assertIn('За выбранный период записей нет', self.texts())
        self.assertIn('Период: 01.01.2020 — 31.01.2020', {b.text for b in self.current_buttons()})
        await self.click(111, f'an:custom:ex:{eid}:3')
        await self.click(111, f'an:ex:{eid}:3')
        self.assertIsNone(await self.context(111).get_state())
        self.assertIn('Период: 3 месяца', {b.text for b in self.current_buttons()})

    async def test_close_removes_navigation_but_keeps_completion_and_active_workout(self):
        await self.click(222, 'nextday')
        await self.send(222, '40 8')
        await self.send(222, '60 8')
        summary = next(m for m in self.session.delivered if m.caption and 'Братка' in m.caption)
        await self.click(222, 'nextday')
        before = await self.context(222).get_data()
        current = await self.context(222).get_state()
        await self.send(222, '/analytics')
        wid = db.get_recent_workouts(self.friend)[0][0]
        await self.click(222, f'an:day:{wid}:0')
        await self.click(222, f'an:report:{wid}')
        self.session.requests.clear()
        await self.click(222, 'an:close')
        self.assertEqual(await self.context(222).get_data(), before)
        self.assertEqual(await self.context(222).get_state(), current)
        self.assertFalse(any(isinstance(r, SendMessage) for r in self.session.requests))
        deleted = [r.message_id for r in self.session.requests if isinstance(r, DeleteMessage)]
        self.assertNotIn(summary.message_id, deleted)
        self.assertIsNone(chat.card(self.friend, 'analytics-browser'))
        self.assertIsNone(chat.card(self.friend, 'analytics-chart'))
        self.assertIsNone(chat.card(self.friend, f'report:{wid}'))
        self.assertIsNotNone(db.get_workout(self.friend, wid)[3])
        with db._connection() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM chat_messages WHERE user_id=? AND scope IN ('analytics','analytics-input')", (self.friend,)).fetchone()[0], 0)

    async def test_close_forgets_messages_already_deleted_by_user(self):
        self.workout()
        await self.send(111, '/analytics')
        real = self.session.make_request
        async def already_deleted(bot, method, timeout=None):
            if isinstance(method, DeleteMessage):
                raise TelegramBadRequest(method=method, message='message to delete not found')
            return await real(bot, method, timeout)
        with patch.object(self.session, 'make_request', side_effect=already_deleted):
            await self.click(111, 'an:close')
        self.assertIsNone(chat.card(self.uid, 'analytics-browser'))
        with db._connection() as c:
            self.assertIsNone(c.execute("SELECT 1 FROM chat_messages WHERE user_id=? AND scope='analytics'", (self.uid,)).fetchone())

    async def test_failed_cleanup_can_be_retried_without_losing_facts(self):
        wid = self.workout()
        await self.send(111, '/analytics')
        real = self.session.make_request
        async def offline(bot, method, timeout=None):
            if isinstance(method, DeleteMessage):
                raise TelegramNetworkError(method=method, message='offline')
            return await real(bot, method, timeout)
        with patch.object(self.session, 'make_request', side_effect=offline):
            await self.click(111, 'an:close')
        self.assertIsNotNone(chat.card(self.uid, 'analytics-browser'))
        self.assertIsNotNone(db.get_workout(self.uid, wid)[3])
        await self.click(111, 'an:close')
        self.assertIsNone(chat.card(self.uid, 'analytics-browser'))

    async def test_empty_finish_paths_delete_without_export_or_cycle_change(self):
        for way in ('button', 'exit', 'card', 'legacy'):
            for warmup in (False, True):
                with self.subTest(way=way, warmup=warmup):
                    context = self.context(222)
                    program = programs.get_active_program(self.friend)
                    before = program['next_day_position']
                    if way == 'legacy':
                        wid = db.create_workout(self.friend, 'Legacy')
                        if warmup:
                            db.save_set(self.friend, wid, 'Жим', 1, 20, 10, True)
                    else:
                        await self.click(222, 'nextday')
                        wid = db.get_active_workout(self.friend)[0]
                        if warmup:
                            # Старые/восстановленные записи могут содержать одну разминку.
                            session = sessions.get_session(self.friend, wid)
                            sessions.complete_exercise(self.friend, wid, session['revision'],
                                [dict(weight=20, reps=10, is_warmup=True)])
                            await self.send(222, '/resume')
                    with patch('handlers.start.safe_sync_workout') as export:
                        if way == 'button':
                            await self.click(222, self.last_control(222, 'finish'))
                        elif way == 'exit':
                            await self.send(222, '/exit')
                        elif way == 'legacy':
                            await self.click(222, f'legacyfinish:{wid}')
                        else:
                            await self.send(222, '🏋️ Тренировка')
                            token = (await context.get_data())['unfinished']['token']
                            await self.click(222, f'uf:{token}:finish:')
                        export.assert_not_called()
                    with self.assertRaises(db.WorkoutAccessError):
                        db.get_workout(self.friend, wid)
                    self.assertEqual(programs.get_active_program(self.friend)['next_day_position'], before)
                    self.assertIsNone(db.get_active_workout(self.friend))
                    with db._connection() as c:
                        self.assertEqual(c.execute('SELECT COUNT(*) FROM workout_sets WHERE workout_id=?', (wid,)).fetchone()[0], 0)
        self.assertFalse(any(isinstance(r, SendPhoto) for r in self.session.requests))

    async def test_zero_weight_working_sets_remain_a_real_workout(self):
        await self.click(222, 'nextday')
        wid = db.get_active_workout(self.friend)[0]
        await self.send(222, '0 8')
        await self.click(222, self.last_control(222, 'finish'))
        self.assertIsNotNone(db.get_workout(self.friend, wid)[3])
        self.assertEqual(len(db.get_workout_sets(self.friend, wid)), 1)

    async def test_slow_google_does_not_block_summary_or_handler(self):
        import threading
        from handlers.start import finish_exports
        release = threading.Event()
        began = threading.Event()
        def slow_export(*args):
            began.set()
            release.wait(5)
        try:
            with patch('handlers.start.safe_sync_workout', side_effect=slow_export):
                await self.click(222, 'nextday')
                await self.send(222, '40 8')
                await asyncio.wait_for(self.send(222, '60 8'), timeout=2)
                await asyncio.wait_for(asyncio.to_thread(began.wait, 2), timeout=3)
                self.assertTrue(any(isinstance(r, SendPhoto) for r in self.session.requests))
                self.assertTrue(any(isinstance(r, DeleteMessage) for r in self.session.requests))
                await asyncio.wait_for(self.send(222, '/analytics'), timeout=2)
                release.set()
                await finish_exports()
        finally:
            release.set()

    async def test_background_exports_do_not_write_sheet_concurrently(self):
        import threading
        from handlers.start import finish_exports
        release = threading.Event()
        began = threading.Event()
        started = []
        def export(uid, wid):
            started.append(wid)
            if len(started) == 1:
                began.set()
                release.wait(5)
        try:
            with patch('handlers.start.safe_sync_workout', side_effect=export):
                for _ in range(2):
                    await self.click(222, 'nextday')
                    await self.send(222, '40 8')
                    await self.send(222, '60 8')
                await asyncio.wait_for(asyncio.to_thread(began.wait, 2), timeout=3)
                self.assertEqual(len(started), 1)
                self.assertEqual(sum(isinstance(r, SendPhoto) for r in self.session.requests), 2)
                release.set()
                await finish_exports()
                self.assertEqual(len(started), 2)
        finally:
            release.set()

    async def test_failed_report_calculation_still_confirms_and_cleans(self):
        await self.click(222, 'nextday')
        await self.send(222, '40 8')
        with patch('handlers.analytics.facts.load', side_effect=ValueError('broken analytics')):
            await self.send(222, '60 8')
        self.assertIn('Тренировка завершена, подходы сохранены', self.texts())
        self.assertTrue(any(isinstance(r, DeleteMessage) for r in self.session.requests))
        self.assertEqual(len(db.get_recent_workouts(self.friend)), 1)

    async def test_start_hints_resume_only_for_active_workout(self):
        await self.send(111, '/start')
        self.assertNotIn('/resume', self.session.requests[-1].text)
        await self.click(111, 'nextday')
        await self.send(111, '/start')
        self.assertIn('/resume', self.session.requests[-1].text)

    async def test_custom_period_cannot_replace_workout_input_and_menu_can_leave_it(self):
        self.workout()
        eid = facts.available_exercises(facts.load(self.uid))[0]['id']
        await self.click(111, 'nextday')
        before = await self.context(111).get_data()
        current = await self.context(111).get_state()
        await self.click(111, f'an:custom:ex:{eid}:3')
        self.assertEqual(await self.context(111).get_data(), before)
        self.assertEqual(await self.context(111).get_state(), current)
        await self.send(111, '/cancel')
        await self.click(111, self.last_control(111, 'deleteworkout'))
        await self.click(111, f'an:custom:ex:{eid}:3')
        await self.send(111, '/morning')
        self.assertEqual(await self.context(111).get_state(), 'DailySurveyState:answer')
        self.assertIsNone(chat.card(self.uid, 'analytics-prompt'))
        self.assertIsNone(chat.card(self.uid, 'analytics-browser'))

    async def test_menu_aliases_and_active_fsm_unchanged(self):
        await self.click(111, 'nextday')
        before = await self.context(111).get_data()
        current = await self.context(111).get_state()
        for command in ('/analytics', '/today', '📊 Аналитика', '📊 Сегодня'):
            await self.send(111, command)
            self.assertIn('Прогресс по упражнениям', str(self.session.requests[-1].reply_markup))
            self.assertEqual(await self.context(111).get_data(), before)
            self.assertEqual(await self.context(111).get_state(), current)
        await self.click(111, 'an:search')
        self.assertEqual(await self.context(111).get_state(), current)
        await self.send(111, '50 8')
        self.assertEqual(len(db.get_workout_sets(self.uid, before['workout_id'])), 1)

    async def test_breakdown_has_exactly_two_buttons_foreign_id_denied(self):
        wid = self.workout()
        await self.click(111, f'an:report:{wid}')
        message = next(r for r in reversed(self.session.requests) if isinstance(r, SendMessage))
        buttons = [b.text for row in message.reply_markup.inline_keyboard for b in row]
        self.assertEqual(buttons, ['График тренировок A', 'Скрыть разбор'])
        self.session.requests.clear()
        await self.click(222, f'an:report:{wid}')
        self.assertNotIn('Personal recorded exercise', self.texts())
        self.assertIn('недоступна', self.texts())

    async def test_exercises_only_owned_history_search_and_foreign_catalog_id(self):
        self.workout()
        self.workout(user=self.friend, exercise='squat')
        await self.click(111, 'an:list:0')
        controls = next(r for r in reversed(self.session.requests) if isinstance(r, SendMessage)).reply_markup
        self.assertIn('Жим', str(controls))
        self.assertNotIn('Присед', str(controls))
        with db._connection() as c:
            foreign_eid = c.execute("SELECT id FROM exercises WHERE external_id='squat'").fetchone()[0]
        await self.click(111, f'an:ex:{foreign_eid}:0')
        self.assertIn('нет записанных', self.texts())
        await self.click(111, 'an:search')
        await self.send(111, 'жим')
        self.assertIn('Поиск: жим', self.texts())
        self.assertIsNone(await self.context(111).get_state())

    async def test_completion_automatic_photo_and_single_report_link(self):
        await self.click(222, 'nextday')
        await self.send(222, '50 8')
        await self.send(222, '60 8')
        self.assertIsNone(db.get_active_workout(self.friend))
        photos = [r for r in self.session.requests if isinstance(r, SendPhoto)]
        self.assertEqual(len(photos), 1)
        controls = [r.reply_markup for r in self.session.requests if isinstance(r, (SendMessage, SendPhoto)) and r.reply_markup]
        self.assertTrue(any('Подробный разбор' in str(markup) for markup in controls))

    async def test_deleted_workout_does_not_send_chart_and_report_fails_safely(self):
        await self.click(222, 'nextday')
        await self.send(222, '/cancel')
        await self.click(222, self.last_control(222, 'deleteworkout'))
        self.assertFalse(any(isinstance(r, SendPhoto) for r in self.session.requests))
        wid = self.workout()
        from handlers.analytics import send_completion_report
        with patch('handlers.analytics.render_chart', side_effect=RuntimeError('chart failed')):
            await send_completion_report(self.message(111).as_(self.bot), self.uid, wid)
        self.assertIn('Объём 400 кг·повт.', self.texts())
        self.assertIn('Подробный разбор', str(self.session.requests[-1].reply_markup))
        self.assertIsNotNone(db.get_workout(self.uid, wid)[3])

    async def test_empty_stale_malformed_callbacks_and_invalid_period(self):
        for callback in ('an:days:r:0', 'an:ex:999:0', 'an:day:999:0', 'an:sets', 'an:days:r:-1'):
            await self.click(111, callback)
        self.assertIn('Завершённых тренировок пока нет', self.texts())
        wid = self.workout()
        await self.click(111, f'an:day:{wid}:7')
        self.assertIn('Неверный период', self.texts())

    async def test_exit_and_legacy_completion_also_emit_chart(self):
        wid = self.workout()
        active = db.create_workout(self.uid, 'A')
        db.save_set(self.uid, active, 'Жим', 1, 40, 8, False, 'bench-press')
        await self.send(111, '/exit')
        self.assertTrue(any(isinstance(r, SendPhoto) for r in self.session.requests))
        self.assertIsNotNone(db.get_workout(self.uid, active)[3])

    async def test_search_can_leave_by_menu_and_empty_period_has_no_sets_button(self):
        wid = self.workout()
        with db._connection(True) as c:
            c.execute("UPDATE workouts SET started_at='2020-01-01T12:00:00' WHERE id=?", (wid,))
            eid = c.execute("SELECT id FROM exercises WHERE external_id='bench-press'").fetchone()[0]
        await self.click(111, 'an:search')
        await self.send(111, '📚 История')
        self.assertIsNone(await self.context(111).get_state())
        await self.click(111, f'an:ex:{eid}:3')
        self.assertIn('За выбранный период записей нет', self.texts())
        message = next(r for r in reversed(self.session.requests) if isinstance(r, SendMessage))
        self.assertNotIn('Все подходы', str(message.reply_markup))

    async def test_period_and_all_sets_navigation_preserve_workout_state(self):
        wid = self.workout()
        with db._connection() as c:
            eid = c.execute("SELECT id FROM exercises WHERE external_id='bench-press'").fetchone()[0]
        await self.click(111, 'nextday')
        before = await self.context(111).get_data()
        for callback in (f'an:ex:{eid}:0', f'an:sets:{eid}:0:0', f'an:day:{wid}:0'):
            await self.click(111, callback)
            self.assertEqual(await self.context(111).get_data(), before)
        self.assertIn('Рабочий: 50 кг × 8', self.texts())

    async def test_finish_button_and_stale_double_press_send_one_report(self):
        await self.click(222, 'nextday')
        await self.send(222, '50 8')
        control = self.last_control(222, 'finish')
        await self.click(222, control)
        await self.click(222, control)
        self.assertEqual(len([r for r in self.session.requests if isinstance(r, SendPhoto)]), 1)

    async def test_google_network_guard_remains_effective_for_friend_report(self):
        # Export guard is part of the fixture and asserts no gspread authorization.
        with patch.dict('os.environ', {'GOOGLE_SHEETS_OWNER_TELEGRAM_ID': '111'}):
            await self.click(222, 'nextday')
            await self.send(222, '40 8')
            await self.send(222, '60 8')
        self.authorize.assert_not_called()

    async def test_all_finish_paths_export_saved_facts_once_and_preserve_other_context(self):
        for way in ('button', 'exit', 'card', 'legacy', 'automatic'):
            with self.subTest(way=way):
                context = self.context(222)
                await context.update_data(unrelated_context={'keep': True})
                if way == 'legacy':
                    wid = db.create_workout(self.friend, 'Legacy')
                    db.save_set(self.friend, wid, 'Жим', 1, 40, 8, False, 'bench-press')
                    await context.update_data(workout_id=wid)
                else:
                    await self.click(222, 'nextday')
                    wid = db.get_active_workout(self.friend)[0]
                    if way != 'automatic':
                        await self.send(222, '40 8')
                events = []

                def export(user_id, workout_id):
                    self.assertEqual((user_id, workout_id), (self.friend, wid))
                    self.assertIsNotNone(db.get_workout(user_id, workout_id)[3])
                    events.append('export')

                async def report(message, user_id, workout_id):
                    self.assertEqual((user_id, workout_id), (self.friend, wid))
                    self.assertNotIn('workout_id', await context.get_data())
                    events.append('report')

                with patch('handlers.start.safe_sync_workout', side_effect=export), \
                     patch('handlers.start.send_completion_report', side_effect=report):
                    if way == 'button':
                        await self.click(222, self.last_control(222, 'finish'))
                    elif way == 'exit':
                        await self.send(222, '/exit')
                    elif way == 'card':
                        await self.send(222, '🏋️ Тренировка')
                        token = (await context.get_data())['unfinished']['token']
                        await self.click(222, f'uf:{token}:finish:')
                    elif way == 'legacy':
                        await self.click(222, f'legacyfinish:{wid}')
                    else:
                        await self.send(222, '40 8')
                        await self.send(222, '60 8')
                    from handlers.start import finish_exports
                    await finish_exports()

                self.assertEqual(events, ['report', 'export'])
                self.assertIsNone(db.get_active_workout(self.friend))
                self.assertEqual((await context.get_data())['unrelated_context'], {'keep': True})
