"""Проверки новой модели только на временных базах: рабочая БД не открывается."""
import json
import os
import sqlite3
from pathlib import Path
from unittest.mock import patch

from database import db, metrics
from database.migrations_v5 import migrate_v5, prepare_for_deployment, legacy_fingerprints
from test_database import TemporaryDatabaseTestCase


class PersonalMetricsTests(TemporaryDatabaseTestCase):
    def setUp(self):
        super().setUp()
        db.save_morning_metrics(self.user_id, '2026-11-01', '23:30', '07:30', 450, 85)
        migrate_v5(self.db_path)
        self.friend = db.get_or_create_user(222, 222)['id']
        metrics.ensure(self.friend)

    def q(self, code, uid=None):
        return next(q for q in metrics.questions(uid or self.user_id) if q['code'] == code)

    def test_migration_preserves_legacy_and_is_idempotent(self):
        old = db.get_daily_metrics(self.user_id, '2026-11-01')
        values = metrics.answers(self.user_id, '2026-11-01', 'morning')
        self.assertEqual(values[self.q('sleep_score')['id']], 85)
        self.assertEqual(values[self.q('sleep_duration_minutes')['id']], 450)
        self.assertEqual(old[1:5], ('23:30','07:30',450,85))
        self.assertFalse(migrate_v5(self.db_path))
        self.assertEqual(len(list(self.db_path.parent.glob('*.backup'))), 1)
        db.init_db(required_version=5)

    def test_existing_and_new_users_get_base_lists_only(self):
        self.assertEqual(len(metrics.questions(self.user_id,'morning')),4)
        self.assertEqual(len(metrics.questions(self.friend,'evening')),5)
        self.assertNotIn('weight_kg', {q['code'] for q in metrics.questions(self.user_id,'morning')})

    def test_removing_every_question_does_not_restore_defaults(self):
        for q in metrics.questions(self.user_id,'morning'):
            metrics.configure(self.user_id,'morning',q['id'],'remove')
        self.assertEqual(metrics.questions(self.user_id,'morning'),[])
        self.assertTrue(metrics.answers(self.user_id,'2026-11-01','morning'))

    def test_reorder_and_restore_keep_identity(self):
        q = self.q('sleep_score')
        metrics.configure(self.user_id,'morning',q['id'],'up')
        self.assertEqual(metrics.questions(self.user_id,'morning')[2]['id'],q['id'])
        metrics.configure(self.user_id,'morning',q['id'],'remove')
        metrics.configure(self.user_id,'morning',q['id'],'add')
        self.assertEqual(metrics.questions(self.user_id,'morning')[-1]['id'],q['id'])

    def test_same_question_two_periods_has_separate_values(self):
        q = self.q('weight_kg')
        for period, value in [('morning','67,5'),('evening','68.2')]:
            metrics.configure(self.user_id,period,q['id'],'add')
            metrics.save_answer(self.user_id,'2026-11-02',period,q['id'],value)
        self.assertEqual(metrics.answers(self.user_id,'2026-11-02','morning')[q['id']],67.5)
        self.assertEqual(metrics.answers(self.user_id,'2026-11-02','evening')[q['id']],68.2)

    def test_foreign_question_is_rejected_even_with_known_id(self):
        q = self.q('weight_kg',self.friend)
        for call in [lambda:metrics.question(self.user_id,q['id']),
                     lambda:metrics.configure(self.user_id,'morning',q['id'],'add'),
                     lambda:metrics.save_answer(self.user_id,'2026-11-02','morning',q['id'],'50')]:
            with self.assertRaises(ValueError):
                call()

    def test_snapshot_survives_settings_changes(self):
        saved = metrics.run(self.user_id,'2026-11-02','morning')
        q = self.q('weight_kg')
        metrics.configure(self.user_id,'morning',q['id'],'add')
        current = metrics.run(self.user_id,'2026-11-02','morning')
        self.assertEqual(saved['questions'],current['questions'])
        metrics.complete(self.user_id,'2026-11-02','morning')
        extended = metrics.run(self.user_id,'2026-11-02','morning',extend=True)
        self.assertEqual(extended['questions'][-1]['id'],q['id'])

    def test_missing_zero_and_no_are_distinct(self):
        qid = metrics.create_question(self.user_id,'Зарядка','Сделал зарядку?','boolean')
        metrics.save_answer(self.user_id,'2026-11-02','morning',qid,'Нет')
        self.assertEqual(metrics.answers(self.user_id,'2026-11-02','morning')[qid],0)
        metrics.save_answer(self.user_id,'2026-11-02','morning',qid,'',missing=True)
        self.assertIsNone(metrics.answers(self.user_id,'2026-11-02','morning')[qid])
        self.assertNotIn(qid,metrics.answers(self.user_id,'2026-11-03','morning'))

    def test_required_builtin_cannot_be_skipped_but_can_be_removed(self):
        q = self.q('mood')
        with self.assertRaises(ValueError):
            metrics.save_answer(self.user_id,'2026-11-02','evening',q['id'],'',missing=True)
        metrics.configure(self.user_id,'evening',q['id'],'remove')
        self.assertNotIn(q['id'],{item['id'] for item in metrics.questions(self.user_id,'evening')})

    def test_format_locks_after_answer_but_name_and_prompt_can_change(self):
        qid = metrics.create_question(self.user_id,'Энергия','Как энергия?','scale',minimum=1,maximum=5)
        metrics.save_answer(self.user_id,'2026-11-02','morning',qid,'4')
        for field,value in [('unit','балл'),('kind','text'),('bounds',(0,10))]:
            with self.assertRaises(ValueError):
                metrics.edit_question(self.user_id,qid,field,value)
        metrics.edit_question(self.user_id,qid,'name','Бодрость')
        metrics.edit_question(self.user_id,qid,'prompt','Как бодрость?')
        self.assertEqual(metrics.question(self.user_id,qid)['name'],'Бодрость')

    def test_all_number_inputs_are_numbers_without_locale_multiplication(self):
        q = self.q('weight_kg')
        for text, expected in [('3.0',3),('3,0',3),('67.5',67.5),('0',0)]:
            self.assertEqual(metrics.parse_answer(q,text),expected)
        for text in ['NaN','Infinity','1e100','oops','-1']:
            with self.assertRaises(ValueError):
                metrics.parse_answer(q,text)

    def test_times_and_duration_have_different_limits(self):
        for q,text in [(self.q('sleep_start'),'24:00'),(self.q('screen_time_minutes'),'2:60')]:
            with self.assertRaises(ValueError):
                metrics.parse_answer(q,text)
        self.assertEqual(metrics.parse_answer(self.q('screen_time_minutes'),'25:05'),1505)
        self.assertEqual(metrics.parse_answer(self.q('sleep_start'),'7:05'),'07:05')

    def test_nutrition_variants_and_full_replacement(self):
        q = self.q('nutrition')
        a = metrics.parse_answer(q,'120 60 400')
        self.assertEqual(a['calories'],2620)
        self.assertTrue(a['estimated'])
        self.assertEqual(metrics.parse_answer(q,'2700 120 60 400')['calories'],2700)
        metrics.save_answer(self.user_id,'2026-11-02','evening',q['id'],'2700 120 60 400')
        metrics.save_answer(self.user_id,'2026-11-02','evening',q['id'],'2500')
        a = metrics.answers(self.user_id,'2026-11-02','evening')[q['id']]
        self.assertEqual(a['calories'],2500)
        self.assertIsNone(a['protein'])
        for text in ['120 60','-1','120 -60 400']:
            with self.assertRaises(ValueError):
                metrics.parse_answer(q,text)

    def test_failed_migration_rolls_back_without_touching_legacy(self):
        # Повреждение нового развёртывания не должно оставлять половину таблиц.
        with db._connection(True) as c:
            c.execute('DELETE FROM schema_migrations WHERE version=5')
            for table in ['sheet_columns','metric_lists','metric_answers','metric_runs','metric_questions','weekly_goals',
                          'exercise_priorities','chat_messages','ui_cards']:
                c.execute('DROP TABLE '+table)
        before = db.get_daily_metrics(self.user_id,'2026-11-01')
        with patch('database.migrations_v5.seed',side_effect=RuntimeError('failure')):
            with self.assertRaises(RuntimeError):
                migrate_v5(self.db_path)
        self.assertEqual(db.get_daily_metrics(self.user_id,'2026-11-01'),before)
        self.assertFalse(metrics.available())


class ReleasePreparationTests(TemporaryDatabaseTestCase):
    """Репетиция релиза на временных файлах, без Amvera и Telegram."""

    def setUp(self):
        super().setUp()
        db.save_morning_metrics(self.user_id, '2026-11-01', '23:30', '07:30', 450, 85)

    def fingerprint(self):
        with db._connection() as c:
            return legacy_fingerprints(c)

    def assert_original_v4(self):
        db.init_db()
        self.assertFalse(metrics.available())
        self.assertEqual(db.get_daily_metrics(self.user_id, '2026-11-01')[4], 85)

    def test_release_preserves_history_and_backup_and_restart_does_not_repeat(self):
        workout = db.create_workout(self.user_id, 'A')
        db.save_set(self.user_id, workout, 'Bench press', 1, 60, 10)
        before = self.fingerprint()
        self.assertTrue(prepare_for_deployment(self.db_path))
        db.init_db(required_version=5)
        with db._connection() as c:
            self.assertEqual(legacy_fingerprints(c, before), before)
        backups = list(self.db_path.parent.glob('*.backup'))
        self.assertEqual(len(backups), 1)
        connection = sqlite3.connect(backups[0])
        try:
            self.assertEqual(legacy_fingerprints(connection, before), before)
            self.assertEqual(connection.execute('SELECT MAX(version) FROM schema_migrations').fetchone()[0], 4)
        finally:
            connection.close()
        with patch('database.migrations_v5.tempfile.TemporaryDirectory', side_effect=AssertionError('repeat')):
            self.assertFalse(prepare_for_deployment(self.db_path))
        self.assertEqual(list(self.db_path.parent.glob('*.backup')), backups)
        self.assertFalse(list(self.db_path.parent.glob('.prepare-v5-*')))

    def test_failed_rehearsal_leaves_original_untouched(self):
        with patch('database.migrations_v5.migrate_v5', side_effect=ValueError('trial failed')):
            with self.assertRaises(ValueError):
                prepare_for_deployment(self.db_path)
        self.assert_original_v4()
        self.assertFalse(list(self.db_path.parent.glob('*.backup')))
        self.assertFalse(list(self.db_path.parent.glob('.prepare-v5-*')))

    def test_concurrent_change_aborts_release_and_keeps_new_answer(self):
        def migrate_trial(path):
            result = migrate_v5(path)
            db.save_morning_metrics(self.user_id, '2026-11-01', '23:30', '07:30', 450, 99)
            return result
        with patch('database.migrations_v5.migrate_v5', side_effect=migrate_trial):
            with self.assertRaisesRegex(ValueError, 'менялась'):
                prepare_for_deployment(self.db_path)
        self.assertFalse(metrics.available())
        self.assertEqual(db.get_daily_metrics(self.user_id, '2026-11-01')[4], 99)
        self.assertFalse(list(self.db_path.parent.glob('*.backup')))

    def test_failed_persistent_backup_prevents_changes(self):
        connect = sqlite3.connect
        def deny_backup(path, *args, **kwargs):
            p = Path(str(path))
            if p.suffix == '.backup' and p.parent == self.db_path.parent:
                raise OSError('Disk full')
            return connect(path, *args, **kwargs)
        with patch('database.migrations_v5.sqlite3.connect', side_effect=deny_backup):
            with self.assertRaises(OSError):
                prepare_for_deployment(self.db_path)
        self.assert_original_v4()

    def test_unintended_history_change_rolls_back_actual_migration(self):
        def changed_seed(connection, user_id):
            metrics.seed(connection, user_id)
            filename = connection.execute('PRAGMA database_list').fetchone()[2]
            if Path(filename).resolve() == self.db_path.resolve():
                connection.execute('UPDATE daily_metrics SET sleep_score=1')
        with patch('database.migrations_v5.seed', side_effect=changed_seed):
            with self.assertRaisesRegex(ValueError, 'Прежние записи'):
                prepare_for_deployment(self.db_path)
        self.assert_original_v4()
        self.assertEqual(len(list(self.db_path.parent.glob('*.backup'))), 1)

    def test_already_migrated_database_still_checks_owner(self):
        prepare_for_deployment(self.db_path)
        with db._connection(True) as c:
            c.execute('UPDATE schema_migrations SET owner_telegram_id=222 WHERE version=5')
        with self.assertRaises(ValueError):
            prepare_for_deployment(self.db_path)

    def test_older_schema_requires_separate_review(self):
        with db._connection(True) as c:
            c.execute('DELETE FROM schema_migrations WHERE version=4')
        with self.assertRaises(ValueError):
            prepare_for_deployment(self.db_path)
        self.assertFalse(metrics.available())
        self.assertFalse(list(self.db_path.parent.glob('*.backup')))

    def test_release_entry_rejects_implicit_relative_and_changed_paths(self):
        from main import prepare_release_database
        wrong = self.db_path.parent / 'other.sqlite3'
        for selected in ['', 'database/database.db', str(wrong)]:
            with self.subTest(path=selected), patch.dict(os.environ, {'DB_PATH': selected}):
                with self.assertRaises(RuntimeError):
                    prepare_release_database()
        self.assertFalse(wrong.exists())
        self.assert_original_v4()

    def test_explicit_release_entry_prepares_only_selected_database(self):
        from main import prepare_release_database
        with patch.dict(os.environ, {'DB_PATH': str(self.db_path)}):
            prepare_release_database()
        db.init_db(required_version=5)
        self.assertEqual(db.get_daily_metrics(self.user_id, '2026-11-01')[4], 85)
