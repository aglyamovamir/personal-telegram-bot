"""Реальные классы gspread, подставной HTTP: проверяем JSON-типы и адреса записей."""
import copy
from unittest.mock import patch

from database import db, metrics
from database.migrations_v5 import migrate_v5
from test_database import TemporaryDatabaseTestCase
from test_google_sheets import MemorySheetsClient
import google_sheets as sheets


class DailySheetsTests(TemporaryDatabaseTestCase):
    def setUp(self):
        super().setUp()
        migrate_v5(self.db_path)
        self.client = MemorySheetsClient()
        self.worksheets = {name:self.client.worksheet(name,i) for i,name in enumerate(self.client.rows)}
        self.day = '2026-11-09'
        for patcher in [
            patch.dict('os.environ',{'GOOGLE_SHEETS_OWNER_TELEGRAM_ID':'111'}),
            patch.object(sheets,'get_sheet',side_effect=lambda uid,name=None:self.worksheets[name or 'Daily']),
            patch.object(sheets.gspread,'authorize',side_effect=AssertionError('Real Google is forbidden')),
        ]:
            patcher.start()
            self.addCleanup(patcher.stop)

    def q(self, code):
        return next(q for q in metrics.questions(self.user_id) if q['code']==code)

    def custom(self, name='Энергия', kind='number'):
        return metrics.create_question(self.user_id,name,'Введи значение',kind)

    def cell(self, qid, period='morning', component=''):
        with db._connection() as c:
            column = c.execute('''SELECT column_index FROM sheet_columns
                WHERE user_id=? AND period=? AND question_id=? AND component=?''',
                (self.user_id,period,qid,component)).fetchone()[0]
        return self.client.rows['Daily'][1][column-1], column

    def test_base_numbers_dates_and_durations_are_raw_numbers_on_repeated_export(self):
        db.save_morning_metrics(self.user_id,self.day,'23:30','07:30',450,85)
        db.save_evening_metrics(self.user_id,self.day,7,3,8,1234,90)
        sheets.sync_daily_metrics(self.user_id,self.day)
        sheets.sync_daily_metrics(self.user_id,self.day)
        rows = self.client.rows['Daily']
        self.assertEqual(len(rows),2)
        self.assertIsInstance(rows[1][0],int)
        self.assertEqual(rows[1][1],450/1440)
        self.assertEqual(rows[1][2],85)
        self.assertIsInstance(rows[1][2],int)
        self.assertEqual(rows[1][5],1234)
        self.assertTrue(all(params['valueRenderOption']=='UNFORMATTED_VALUE' for _,params in self.client.reads))
        self.assertTrue(all(write[2]['valueInputOption']=='RAW' for write in self.client.writes))

    def test_dot_comma_and_zero_export_as_numbers_without_scaling(self):
        qid = self.q('weight_kg')['id']
        for text,expected in [('3.0',3),('3,0',3),('67,5',67.5),('0',0)]:
            metrics.save_answer(self.user_id,self.day,'morning',qid,text)
            sheets.sync_daily_metrics(self.user_id,self.day)
            value,_ = self.cell(qid)
            self.assertEqual(value,expected)
            self.assertIsInstance(value,(int,float))

    def test_morning_evening_same_question_gets_two_columns(self):
        qid = self.q('weight_kg')['id']
        metrics.save_answer(self.user_id,self.day,'morning',qid,'67.5')
        metrics.save_answer(self.user_id,self.day,'evening',qid,'68.2')
        sheets.sync_daily_metrics(self.user_id,self.day)
        morning, a = self.cell(qid)
        evening, b = self.cell(qid,'evening')
        self.assertEqual((morning,evening),(67.5,68.2))
        self.assertNotEqual(a,b)
        self.assertEqual(self.client.rows['Daily'][0][a-1],'Вес утром')

    def test_no_is_zero_and_missing_is_empty(self):
        qid = self.custom('Зарядка','boolean')
        metrics.save_answer(self.user_id,self.day,'morning',qid,'Нет')
        sheets.sync_daily_metrics(self.user_id,self.day)
        self.assertEqual(self.cell(qid)[0],0)
        metrics.save_answer(self.user_id,self.day,'morning',qid,'',missing=True)
        sheets.sync_daily_metrics(self.user_id,self.day)
        self.assertEqual(self.cell(qid)[0],'')

    def test_nutrition_has_four_numeric_columns_and_clears_old_macros(self):
        qid = self.q('nutrition')['id']
        metrics.save_answer(self.user_id,self.day,'evening',qid,'120 60 400')
        sheets.sync_daily_metrics(self.user_id,self.day)
        values = [self.cell(qid,'evening',part)[0] for part in ('calories','protein','fat','carbs')]
        self.assertEqual(values,[2620,120,60,400])
        self.assertTrue(all(isinstance(v,(int,float)) for v in values))
        metrics.save_answer(self.user_id,self.day,'evening',qid,'2500')
        sheets.sync_daily_metrics(self.user_id,self.day)
        values = [self.cell(qid,'evening',part)[0] for part in ('calories','protein','fat','carbs')]
        self.assertEqual(values,[2500,'','',''])

    def test_rename_changes_header_not_column_or_existing_answers(self):
        qid = self.custom()
        metrics.save_answer(self.user_id,self.day,'morning',qid,'7')
        sheets.sync_daily_metrics(self.user_id,self.day)
        _,column = self.cell(qid)
        rows_count = len(self.client.rows['Daily'])
        metrics.edit_question(self.user_id,qid,'name','Бодрость')
        # Даже без данных за другую дату переименование заголовка должно пройти.
        sheets.sync_daily_metrics(self.user_id,'2026-11-10')
        value,new_column = self.cell(qid)
        self.assertEqual((value,new_column),(7,column))
        self.assertEqual(self.client.rows['Daily'][0][column-1],'Бодрость утром')
        self.assertEqual(len(self.client.rows['Daily']),rows_count)

    def test_duplicate_name_suffix_stays_stable_when_other_question_is_renamed(self):
        first, second = self.custom(), self.custom()
        for qid in (first,second):
            metrics.save_answer(self.user_id,self.day,'morning',qid,'5')
        sheets.sync_daily_metrics(self.user_id,self.day)
        _,column = self.cell(second)
        previous_header = self.client.rows['Daily'][0][column-1]
        metrics.edit_question(self.user_id,first,'name','Бодрость')
        sheets.sync_daily_metrics(self.user_id,self.day)
        self.assertEqual(self.client.rows['Daily'][0][column-1],previous_header)

    def test_other_dates_and_manual_formula_columns_are_untouched(self):
        headers = ['date']+['']*10+['Ручная формула']
        old = ['08.11.2026',1,2,3,4,5,6,7,8,9,10,'=SUM(A1:A2)']
        current = ['09.11.2026']+['']*10+['=SUM(C2:C3)']
        self.client.rows['Daily'] = [headers,copy.deepcopy(old),copy.deepcopy(current)]
        qid = self.custom()
        metrics.save_answer(self.user_id,self.day,'morning',qid,'7')
        sheets.sync_daily_metrics(self.user_id,self.day)
        self.assertEqual(self.client.rows['Daily'][1],old)
        self.assertEqual(self.client.rows['Daily'][2][11],'=SUM(C2:C3)')
        self.assertEqual(len(self.client.rows['Daily']),3)

    def test_foreign_answers_never_reach_owner_sheet(self):
        friend = db.get_or_create_user(222,222)['id']
        qid = metrics.create_question(friend,'Чужой вопрос','Введи ответ','number')
        metrics.save_answer(friend,self.day,'morning',qid,'999')
        db.save_morning_metrics(self.user_id,self.day,'23:30','07:30',450,85)
        sheets.sync_daily_metrics(self.user_id,self.day)
        count = len(self.client.writes)
        self.assertFalse(sheets.sync_daily_metrics(friend,self.day))
        self.assertEqual(len(self.client.writes),count)
        self.assertNotIn('Чужой',str(self.client.rows))

    def test_response_lost_after_write_does_not_duplicate_day(self):
        db.save_morning_metrics(self.user_id,self.day,'23:30','07:30',450,85)
        real = self.client.values_update
        once = [True]
        def lose_response(spreadsheet_id,range_name,params=None,body=None):
            result = real(spreadsheet_id,range_name,params,body)
            if once[0] and 'A2:K2' in range_name:
                once[0] = False
                raise TimeoutError('Response lost')
            return result
        with patch.object(self.client,'values_update',side_effect=lose_response):
            self.assertFalse(sheets.safe_sync_daily_metrics(self.user_id,self.day))
        sheets.sync_daily_metrics(self.user_id,self.day)
        self.assertEqual(len(self.client.rows['Daily']),2)

    def test_unknown_manual_header_change_fails_without_overwriting_column(self):
        qid = self.custom()
        metrics.save_answer(self.user_id,self.day,'morning',qid,'7')
        sheets.sync_daily_metrics(self.user_id,self.day)
        _,column = self.cell(qid)
        self.client.rows['Daily'][0][column-1] = 'Другие данные'
        before = copy.deepcopy(self.client.rows)
        self.assertFalse(sheets.safe_sync_daily_metrics(self.user_id,self.day))
        self.assertEqual(self.client.rows,before)

    def test_text_starting_with_formula_is_sent_as_raw_text(self):
        qid = self.custom('Заметка','text')
        text = '=SUM(1,2)'
        metrics.save_answer(self.user_id,self.day,'morning',qid,text)
        sheets.sync_daily_metrics(self.user_id,self.day)
        self.assertEqual(self.cell(qid)[0],text)
        self.assertTrue(all(write[2]['valueInputOption']=='RAW' for write in self.client.writes))

    def test_assistance_weight_is_not_added_to_exported_work_volume(self):
        with db._connection(True) as c:
            c.execute("INSERT OR IGNORE INTO exercises(external_id,name_en) VALUES ('assisted-pull-up','Assisted pull-up')")
        wid = db.create_workout(self.user_id,'A')
        db.save_set(self.user_id,wid,'Гравитрон',1,25,10,False,'assisted-pull-up')
        db.finish_workout(self.user_id,wid)
        sheets.sync_workout(self.user_id,wid)
        self.assertEqual(self.client.rows['Workouts'][1][-1],0)
        self.assertEqual(self.client.rows['Sets'][1][-1],0)
        self.assertEqual(self.client.rows['Sets'][1][8],25)

    def prepare_restore(self):
        from database import programs, sessions
        from program_fixtures import seed_catalog, import_legacy_program
        seed_catalog()
        import_legacy_program(self.user_id)
        day = programs.get_active_program(self.user_id)['days'][0]
        session = sessions.start_day(self.user_id, day['id'])
        wid = session['workout_id']
        sessions.complete_exercise(self.user_id, wid, 0, [dict(weight=10, reps=5, is_warmup=False)])
        db.finish_workout(self.user_id, wid)
        with db._connection(True) as c:
            c.execute('UPDATE workouts SET started_at=?,finished_at=? WHERE id=?',
                      ('2025-03-03T10:00:00+03:00', '2025-03-03T10:10:00+03:00', wid))
        eid = day['exercises'][1]['exercise_id']
        return wid, ('03.03.2025 0:45 9:01 8:00 77 5 6 7 1234 0:56\n'
                     f'workout 03.03.2025 11:00\n{eid} 10 5 | 20 5 2 ; 15.5 4')

    def test_restore_backup_owner_repeat_and_sheets_after_lost_response(self):
        from database import recovery
        wid, text = self.prepare_restore()
        other = db.get_or_create_user(222,222)['id']
        with self.assertRaises(ValueError):
            recovery.restore(other, text)
        fingerprint, _ = recovery.restore(self.user_id, text)
        self.assertIsNone(db.get_daily_metrics(self.user_id, '2025-03-03'))
        result = recovery.restore(self.user_id, text, confirm=fingerprint)
        self.assertEqual(result, (['2025-03-03'],wid))
        self.assertEqual(db.get_workout(self.user_id,wid)[3],'2025-03-03T11:00:00+03:00')
        self.assertEqual(len(db.get_workout_sets(self.user_id,wid)),5)
        self.assertIsNone(db.get_daily_metrics(other, '2025-03-03'))
        self.client.fail_append_once = 'Sets'
        with self.assertRaises(TimeoutError):
            sheets.sync_restored(self.user_id, *result)
        token, _ = recovery.restore(self.user_id, text)
        self.assertEqual(recovery.restore(self.user_id, text, confirm=token), result)
        sheets.sync_restored(self.user_id, *result)
        sheets.sync_restored(self.user_id, *result)
        self.assertEqual(len(list(self.db_path.parent.glob('*.before-restore-*.backup'))),1)
        self.assertEqual(len(self.client.rows['Sets']),6)
        self.assertEqual(self.client.rows['Workouts'][1][5:], [60,5,4,312.0])
        self.assertEqual(self.client.rows['Daily'][1][5:11],[1234,56/1440,'Да',5,6,7])
        self.assertEqual(len(self.client.rows['Daily']),2)
        with self.assertRaises(ValueError):
            recovery.restore(self.user_id, text.replace('15.5', '19.5'))

    def test_restore_conflict_or_backup_failure_changes_nothing(self):
        from database import recovery
        wid, text = self.prepare_restore()
        token, _ = recovery.restore(self.user_id, text)
        with patch.object(db,'backup_locked',side_effect=OSError('unavailable')), self.assertRaises(OSError):
            recovery.restore(self.user_id,text,confirm=token)
        self.assertIsNone(db.get_daily_metrics(self.user_id,'2025-03-03'))
        db.save_morning_metrics(self.user_id,'2025-03-03','00:45','09:01',480,99)
        with self.assertRaises(ValueError):
            recovery.restore(self.user_id,text,confirm=token)
        self.assertEqual(len(db.get_workout_sets(self.user_id,wid)),1)
        self.assertEqual(db.get_daily_metrics(self.user_id,'2025-03-03')[4],99)
        self.assertFalse(self.client.writes)
