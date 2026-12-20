"""Полные диалоги через Dispatcher, с подставным Telegram и временной SQLite."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import SendMessage, EditMessageText, DeleteMessage
from database import db, metrics, sessions
from handlers.start import INSTRUCTIONS
from states.daily import DailySurveyState
from states.workout import WorkoutState
from test_handlers import TelegramTestCase
import chat


class MetricFlowTests(TelegramTestCase):
    def keep(self, period, codes):
        for q in metrics.questions(self.uid,period):
            if q['code'] not in codes:
                metrics.configure(self.uid,period,q['id'],'remove')

    def code(self, qid):
        return metrics.question(self.uid,qid)['code']

    async def current(self):
        return await self.context(111).get_data()

    def sends(self):
        return [r for r in self.session.requests if isinstance(r,SendMessage)]

    def deletions(self):
        return [(r.chat_id,r.message_id) for r in self.session.requests if isinstance(r,DeleteMessage)]

    async def answer_button(self, value):
        data = await self.current()
        await self.click(111,f'mt:answer:{data["metric_run"]}:{data["metric_question"]}:{data["metric_token"]}:{value}')

    async def test_each_answer_is_saved_and_resume_survives_lost_fsm(self):
        await self.send(111,'/morning')
        await self.send(111,'23:15')
        day = db.user_today(self.uid)
        qid = next(q['id'] for q in metrics.questions(self.uid) if q['code']=='sleep_start')
        self.assertEqual(metrics.answers(self.uid,day,'morning')[qid],'23:15')
        await self.context(111).clear()  # Имитируем перезапуск, SQLite остаётся.
        await self.send(111,'/morning')
        self.assertEqual(self.code((await self.current())['metric_question']),'wake_time')

    async def test_yesterdays_answers_keep_original_date(self):
        self.keep('morning',{'sleep_start','wake_time'})
        today = db.user_today(self.uid)
        yesterday = (datetime.fromisoformat(today)-timedelta(days=1)).date().isoformat()
        saved = metrics.run(self.uid,yesterday,'morning')
        metrics.save_answer(self.uid,yesterday,'morning',saved['questions'][0]['id'],'23:30')
        await self.send(111,'/morning')
        self.assertIn('незавершённый опрос',self.sends()[-1].text)
        await self.click(111,f'mt:resume:morning:{yesterday}')
        await self.send(111,'07:30')
        self.assertTrue(metrics.answers(self.uid,yesterday,'morning'))
        self.assertFalse(metrics.answers(self.uid,today,'morning'))
        self.assertIn(datetime.fromisoformat(yesterday).strftime('%d.%m.%Y'),self.sends()[-1].text)

    async def test_selecting_today_does_not_keep_nagging_about_older_run(self):
        self.keep('morning',{'sleep_score'})
        today = db.user_today(self.uid)
        yesterday = (datetime.fromisoformat(today)-timedelta(days=1)).date().isoformat()
        metrics.run(self.uid,yesterday,'morning')
        await self.send(111,'/morning')
        await self.click(111,f'mt:resume:morning:{today}')
        await self.send(111,'85')
        await self.send(111,'/morning')
        self.assertNotIn('Остался незавершённый',self.sends()[-1].text)
        with db._connection() as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM metric_runs WHERE user_id=?',(self.uid,)).fetchone()[0],2)

    async def test_small_scales_use_buttons_and_required_questions_have_no_skip(self):
        await self.send(111,'/evening')
        choices = [b for row in self.sends()[-1].reply_markup.inline_keyboard for b in row]
        self.assertEqual([b.text for b in choices],[str(i) for i in range(1,11)])
        await self.answer_button('skip')
        self.assertEqual(metrics.answers(self.uid,db.user_today(self.uid),'evening'),{})
        await self.answer_button('7')
        self.assertEqual(self.code((await self.current())['metric_question']),'stress')

    async def test_optional_skip_zero_and_stale_button_are_distinct(self):
        self.keep('evening',{'steps','screen_time_minutes'})
        await self.send(111,'/evening')
        old = await self.current()
        await self.answer_button('0')
        await self.click(111,f'mt:answer:{old["metric_run"]}:{old["metric_question"]}:999')
        await self.answer_button('skip')
        values = metrics.answers(self.uid,db.user_today(self.uid),'evening')
        self.assertEqual(values[old['metric_question']],0)
        qid = next(q['id'] for q in metrics.questions(self.uid) if q['code']=='screen_time_minutes')
        self.assertIsNone(values[qid])

    async def test_profile_changes_do_not_replace_active_snapshot(self):
        self.keep('morning',{'sleep_score'})
        await self.send(111,'/morning')
        score_id = (await self.current())['metric_question']
        weight = next(q for q in metrics.questions(self.uid) if q['code']=='weight_kg')
        metrics.configure(self.uid,'morning',score_id,'remove')
        metrics.configure(self.uid,'morning',weight['id'],'add')
        await self.send(111,'85')
        day = db.user_today(self.uid)
        old_card = chat.card(self.uid,f'daily:{day}:morning')[1]
        await self.click(111,f'mt:extra:morning:{day}')
        self.assertEqual((await self.current())['metric_question'],weight['id'])
        await self.send(111,'67,5')
        self.assertEqual(chat.card(self.uid,f'daily:{day}:morning')[1],old_card)
        self.assertTrue(all((111,mid) not in self.deletions() for mid in old_card))

    async def test_edit_updates_same_summary_and_cleans_selection(self):
        self.keep('morning',{'sleep_score'})
        await self.send(111,'/morning')
        qid = (await self.current())['metric_question']
        await self.send(111,'80')
        day = db.user_today(self.uid)
        original = chat.card(self.uid,f'daily:{day}:morning')[1]
        await self.click(111,f'mt:edit:morning:{day}')
        await self.click(111,f'mt:question:morning:{day}:{qid}')
        await self.send(111,'90')
        self.assertEqual(metrics.answers(self.uid,day,'morning')[qid],90)
        self.assertEqual(chat.card(self.uid,f'daily:{day}:morning')[1],original)
        self.assertIsNone(chat.card(self.uid,'daily-editor'))
        self.assertTrue(all((111,mid) not in self.deletions() for mid in original))
        self.assertTrue(any('90/100' in edit.text for edit in self.session.edits))

    async def test_survey_pauses_and_resumes_same_workout_step(self):
        self.keep('morning',{'sleep_score'})
        await self.click(111,'workout_A')
        await self.send(111,'50 8')
        wid = db.get_active_workout(self.uid)[0]
        before = sessions.get_session(self.uid,wid)
        with db._connection() as c:
            tracked = c.execute('SELECT message_id FROM chat_messages WHERE user_id=? AND scope=?',(self.uid,f'workout:{wid}')).fetchall()
        await self.send(111,'/morning')
        await self.send(111,'85')
        self.assertEqual(sessions.get_session(self.uid,wid)['progress'],before['progress'])
        self.assertTrue(all((111,mid) not in self.deletions() for (mid,) in tracked))
        self.assertIn('Продолжить тренировку',str(self.sends()[-1].reply_markup))
        await self.click(111,'resumetraining')
        self.assertEqual(await self.context(111).get_state(),WorkoutState.waiting_for_exercise_input.state)
        self.assertEqual((await self.current())['workout_id'],wid)

    async def test_failed_summary_delivery_retains_answers_and_messages(self):
        self.keep('morning',{'sleep_score'})
        await self.send(111,'/morning')
        qid = (await self.current())['metric_question']
        real = self.session.make_request
        async def fail_summary(bot, method, timeout=None):
            if isinstance(method,SendMessage) and 'Утро ·' in method.text:
                raise TelegramNetworkError(method=method,message='offline')
            return await real(bot,method,timeout)
        with patch.object(self.session,'make_request',side_effect=fail_summary):
            with self.assertRaises(TelegramNetworkError):
                await self.send(111,'85')
        self.assertEqual(metrics.answers(self.uid,db.user_today(self.uid),'morning')[qid],85)
        self.assertEqual(self.deletions(),[])
        await self.send(111,'/morning')
        self.assertTrue(self.deletions())

    async def test_create_rename_and_reuse_question_with_type_change_before_answers(self):
        await self.send(111,'/metrics')
        await self.click(111,'mx:new:morning')
        await self.send(111,'Энергия')
        await self.send(111,'Как оценишь энергию?')
        await self.click(111,'mx:kind:morning:scale')
        await self.send(111,'1 5')
        await self.send(111,'-')
        q = next(q for q in metrics.questions(self.uid) if q['name']=='Энергия')
        self.assertEqual((q['kind'],q['minimum'],q['maximum']),('scale',1,5))
        await self.click(111,f'mx:edit:morning:{q["id"]}:kind')
        await self.click(111,'mx:setkind:morning:boolean')
        self.assertEqual(metrics.question(self.uid,q['id'])['kind'],'boolean')
        await self.click(111,f'mx:use:evening:{q["id"]}')
        self.assertIn(q['id'],{q['id'] for q in metrics.questions(self.uid,'evening')})
        await self.click(111,f'mx:edit:morning:{q["id"]}:name')
        await self.send(111,'Зарядка')
        self.assertEqual(metrics.question(self.uid,q['id'])['name'],'Зарядка')

    async def test_history_navigation_updates_one_card_and_calendar_is_scoped(self):
        ids = []
        for day in (1,8):
            wid = db.create_workout(self.uid,'A')
            db.save_set(self.uid,wid,'Bench',1,40,8,False,'bench-press')
            db.finish_workout(self.uid,wid)
            with db._connection(True) as c:
                c.execute('UPDATE workouts SET started_at=? WHERE id=?',(f'2026-11-{day:02d}T12:00:00+03:00',wid))
            ids.append(wid)
        await self.click(111,f'history:{ids[-1]}')
        original = chat.card(self.uid,'analytics-browser')[1]
        count = len(self.sends()) - len(self.session.edits)
        await self.click(111,f'history:{ids[0]}')
        # FakeSession добавляет edit и в общий список текстов ради прежних проверок.
        self.assertEqual(len(self.sends())-len(self.session.edits),count)
        self.assertEqual(chat.card(self.uid,'analytics-browser')[1],original)
        key = next(g['key'] for g in db.get_history_days(self.uid) if g['workouts'])
        await self.click(111,f'hmonths:{key}:0')
        self.assertIn('Ноябрь 2026',str(self.sends()[-1].reply_markup))
        await self.click(222,f'history:{ids[0]}')
        self.assertIsNone(chat.card(self.friend,'analytics-browser'))

    async def test_report_does_not_duplicate_and_can_be_hidden_without_losing_facts(self):
        wid = db.create_workout(self.uid,'A')
        db.save_set(self.uid,wid,'Bench',1,40,8,False,'bench-press')
        db.finish_workout(self.uid,wid)
        await self.click(111,f'an:report:{wid}')
        saved = chat.card(self.uid,f'report:{wid}')
        self.assertTrue(saved)
        count = len(self.sends())
        await self.click(111,f'an:report:{wid}')
        self.assertEqual(len(self.sends()),count)
        await self.click(111,f'an:hide:{wid}')
        self.assertIsNone(chat.card(self.uid,f'report:{wid}'))
        self.assertEqual(len(db.get_workout_sets(self.uid,wid)),1)

    async def test_cleanup_is_scoped_and_old_messages_are_left(self):
        first = self.message(111,'first').as_(self.bot)
        second = self.message(111,'other').as_(self.bot)
        old = self.message(111,'old').model_copy(update={'date':datetime.now(timezone.utc)-timedelta(days=3)}).as_(self.bot)
        chat.remember(self.uid,'one',first)
        chat.remember(self.uid,'two',second)
        chat.remember(self.uid,'one',old)
        await chat.cleanup(self.bot,self.uid,'one')
        self.assertIn((111,first.message_id),self.deletions())
        self.assertNotIn((111,second.message_id),self.deletions())
        self.assertNotIn((111,old.message_id),self.deletions())
        with self.assertRaises(ValueError):
            chat.save_card(self.uid,'foreign',222,[123])

    async def test_instruction_is_exact_and_main_menu_has_four_buttons(self):
        from keyboards.main_menu import main_menu
        await self.send(111,'/instructions')
        self.assertEqual(self.sends()[-1].text,INSTRUCTIONS)
        labels = [b.text for row in main_menu.keyboard for b in row]
        self.assertEqual(labels,['🌅 Утро','🌙 Вечер','🏋️ Тренировка','📊 Аналитика'])


    async def test_old_button_cannot_overwrite_same_question_during_later_edit(self):
        self.keep('morning',{'sleep_score'})
        await self.send(111,'/morning')
        old = await self.current()
        await self.send(111,'80')
        day = db.user_today(self.uid)
        await self.click(111,f'mt:question:morning:{day}:{old["metric_question"]}')
        await self.click(111,f'mt:answer:{old["metric_run"]}:{old["metric_question"]}:{old["metric_token"]}:skip')
        self.assertEqual(metrics.answers(self.uid,day,'morning')[old['metric_question']],80)
        await self.send(111,'90')
        self.assertEqual(metrics.answers(self.uid,day,'morning')[old['metric_question']],90)

    async def test_unanswered_format_changes_on_next_open_without_changing_list(self):
        self.keep('morning',set())
        qid = metrics.create_question(self.uid,'Энергия','Как энергия?','scale',minimum=1,maximum=5)
        metrics.configure(self.uid,'morning',qid,'add')
        await self.send(111,'/morning')
        await self.send(111,'/metrics')
        metrics.edit_question(self.uid,qid,'kind','boolean')
        await self.send(111,'/morning')
        self.assertEqual([b.text for row in self.sends()[-1].reply_markup.inline_keyboard for b in row],
                         ['Да','Нет','Нет данных'])
        await self.answer_button('1')
        self.assertEqual(metrics.answers(self.uid,db.user_today(self.uid),'morning')[qid],1)

    async def test_partial_long_card_retries_without_duplicating_first_part(self):
        message = self.message(111).as_(self.bot)
        real = self.session.make_request
        count = [0]
        async def fail_second(bot, method, timeout=None):
            if isinstance(method,SendMessage):
                count[0] += 1
                if count[0] == 2:
                    raise TelegramNetworkError(method=method,message='second part failed')
            return await real(bot,method,timeout)
        text = 'A'*7500
        with patch.object(self.session,'make_request',side_effect=fail_second):
            with self.assertRaises(TelegramNetworkError):
                await chat.send_card(message,self.uid,'partial',text)
        first = chat.card(self.uid,'partial')
        self.assertEqual(len(first[1]),1)
        self.assertFalse(first[2])
        await chat.send_card(message,self.uid,'partial',text)
        saved = chat.card(self.uid,'partial')
        self.assertEqual(saved[1][0],first[1][0])
        self.assertTrue(saved[2])
        self.assertEqual(len(self.sends())-len(self.session.edits),2)

    async def test_finishing_cleans_workout_messages_and_keeps_delivered_photo(self):
        await self.click(111,'workout_A')
        await self.send(111,'50 8')
        wid = db.get_active_workout(self.uid)[0]
        with db._connection() as c:
            before = c.execute('SELECT message_id FROM chat_messages WHERE user_id=? AND scope=?',
                               (self.uid,f'workout:{wid}')).fetchall()
        await self.send(111,'/exit')
        self.assertIsNotNone(db.get_workout(self.uid,wid)[3])
        self.assertTrue(all((111,mid) in self.deletions() for (mid,) in before))
        final = next(m for m in reversed(self.session.delivered) if m.caption)
        self.assertIn('Братка',final.caption)
        self.assertNotIn((111,final.message_id),self.deletions())
        self.assertIn('Подробный разбор',str(final.reply_markup))

    async def test_weekly_goal_is_configured_from_programs_for_owner_only(self):
        from database import analytics as facts
        await self.send(111,'/programs')
        goal = next(b for row in self.sends()[-1].reply_markup.inline_keyboard for b in row if b.text=='Недельная цель')
        await self.click(111,goal.callback_data)
        self.assertEqual(await self.context(111).get_state(),'WeeklyGoalState:target')
        await self.send(111,'3')
        self.assertEqual(facts.weekly_progress(self.uid)['target'],3)
        self.assertIsNone(facts.weekly_progress(self.friend))


class DayEditorTests(TelegramTestCase):
    def control(self, suffix):
        message = self.session.delivered[-1]
        return next(b.callback_data for row in message.reply_markup.inline_keyboard
                    for b in row if b.callback_data.endswith(':' + suffix))

    async def test_empty_day_batch_and_one_final_card(self):
        day = '2025-03-12'
        await self.send(111, '/edit_day')
        await self.send(111, '12.03.2025')
        self.assertIsNone(db.get_daily_metrics(self.uid, day))
        await self.send(111, '4 88\n8 -1')
        self.assertIsNone(db.get_daily_metrics(self.uid, day))
        self.assertFalse(metrics.answers(self.uid, day, 'morning'))
        await self.send(111, '4 88\n8 4900\n3 7:01')
        old = self.control('pick:5')
        await self.click(111, old)
        choose = self.control('set:8')
        await self.click(111, choose)
        await self.click(111, choose)
        self.assertEqual(db.get_daily_metrics(self.uid, day)[3:6], (421, 88, 8))
        self.assertEqual(db.get_daily_metrics(self.uid, day)[8], 4900)
        self.assertIsNone(db.get_daily_metrics(self.friend, day))
        with patch('handlers.daily.export_enabled', return_value=True), patch('handlers.daily.safe_sync_daily_metrics') as sync:
            await self.click(111, self.control('done'))
            sync.assert_called_once_with(self.uid, day)
        final = self.session.delivered[-1]
        self.assertIn('Шаги · — → 4900', final.text)
        self.assertIn('Продуктивность', final.text)
        self.assertIsNone(await self.context(111).get_state())
        deleted = {r.message_id for r in self.session.requests if isinstance(r, DeleteMessage)}
        self.assertTrue({1,2,3,4}.issubset(deleted))
        self.assertNotIn(final.message_id, deleted)
        self.assertIsNone(chat.card(self.uid, 'day-editor'))
        await self.click(111, old)
        self.assertIsNone(await self.context(111).get_state())

    async def test_fill_only_gaps_and_keep_other_users_answers(self):
        day = '2025-04-01'
        db.save_morning_metrics(self.uid, day, '23:42','08:10',485,90)
        metrics.run(self.uid, day, 'evening')
        await self.send(111, '/edit_day 01.04.2025')
        await self.click(111, self.control('fill'))
        for rating in (8, 3, 6):
            await self.click(111, self.control(f'set:{rating}'))
        await self.send(111, '0')
        await self.send(111, '1:20')
        self.assertEqual(db.get_daily_metrics(self.uid, day)[1:], ('23:42','08:10',485,90,8,3,6,0,80))
        self.assertIsNone(metrics.unfinished(self.uid, 'evening'))
        await self.click(111, self.control('done'))
        self.assertNotIn('Заснул', self.session.delivered[-1].text)

    async def test_custom_question_separate_periods_and_stale_button(self):
        qid = metrics.create_question(self.uid,'Силы','Сколько сил?', 'number')
        for period in metrics.PERIODS:
            metrics.configure(self.uid,period,qid,'add')
        await self.send(111,'/edit_day')
        today = self.control('today')
        await self.click(111, today)
        await self.send(111, '10 3,5\n11 8')
        day = db.user_today(self.uid)
        self.assertEqual(metrics.answers(self.uid,day,'morning')[qid],3.5)
        self.assertEqual(metrics.answers(self.uid,day,'evening')[qid],8)
        await self.click(111, self.control('pick:10'))
        await self.click(111, self.control('set:skip'))
        self.assertIsNone(metrics.answers(self.uid,day,'morning')[qid])
        self.assertEqual(metrics.answers(self.uid,day,'evening')[qid],8)
        await self.send(111,'/cancel')
        await self.send(111,'/edit_day')
        await self.click(111, today)
        self.assertNotIn('selected_date', await self.context(111).get_data())
        await self.click(111,self.control('done'))
        self.assertIsNone(await self.context(111).get_state())
