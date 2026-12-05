"""Сравнение, рекорды и недельные цели: только временные данные нескольких пользователей."""
from datetime import datetime, timedelta
from decimal import Decimal

from database import db, analytics as facts
from database.migrations_v5 import migrate_v5
from program_fixtures import seed_catalog, import_legacy_program
from test_database import TemporaryDatabaseTestCase
from workouts import analytics_presentation as view


class WorkoutProgressTests(TemporaryDatabaseTestCase):
    def setUp(self):
        super().setUp()
        seed_catalog()
        with db._connection(True) as c:
            for external in ('pull-up','assisted-pull-up','curl','squat','bench-press'):
                c.execute('INSERT OR IGNORE INTO exercises(external_id,name_en) VALUES (?,?)',(external,external))
        import_legacy_program(self.user_id)
        migrate_v5(self.db_path)
        self.friend = db.get_or_create_user(222,222)['id']

    def workout(self, entries, when='2026-11-02T12:00:00+03:00', day='A', user=None):
        user = user or self.user_id
        wid = db.create_workout(user,day)
        for i,(external,weight,reps,warmup) in enumerate(entries,1):
            db.save_set(user,wid,external,i,weight,reps,warmup,external)
        db.finish_workout(user,wid)
        end = (datetime.fromisoformat(when)+timedelta(hours=1)).isoformat()
        with db._connection(True) as c:
            c.execute('UPDATE workouts SET started_at=?,finished_at=? WHERE id=?',(when,end,wid))
        return wid

    def test_subset_recalculates_past_without_changing_facts(self):
        old = self.workout([('bench-press',50,10,False),('squat',60,10,False),('curl',10,10,False)])
        now = self.workout([('bench-press',55,10,False),('squat',66,10,False)],'2026-11-09T12:00:00+03:00')
        data = facts.load(self.user_id)
        current, previous, records = facts.comparable(data,now)
        self.assertEqual(previous['id'],old)
        self.assertEqual(previous['metrics']['volume'],1100)
        self.assertEqual(current['metrics']['volume'],1210)
        self.assertEqual(data['records'][old]['metrics']['volume'],1200)
        self.assertEqual(len(db.get_workout_sets(self.user_id,old)),3)
        self.assertIn('+10,0%',view.completion(current,previous,[],None))

    def test_skips_incomplete_comparison_and_other_program_day(self):
        old = self.workout([('bench-press',50,10,False),('squat',60,10,False)])
        self.workout([('bench-press',55,10,False)],'2026-11-04T12:00:00+03:00')
        self.workout([('bench-press',55,10,False),('squat',60,10,False)],'2026-11-05T12:00:00+03:00',day='B')
        now = self.workout([('bench-press',55,10,False),('squat',60,10,False)],'2026-11-09T12:00:00+03:00')
        _, previous, records = facts.comparable(facts.load(self.user_id),now)
        self.assertEqual(previous['id'],old)
        self.assertEqual(len(records),2)

    def test_all_actual_sets_count_without_normalizing(self):
        self.workout([('bench-press',50,10,False),('bench-press',50,10,False)])
        now = self.workout([('bench-press',50,10,False)],'2026-11-09T12:00:00+03:00')
        current, previous, _ = facts.comparable(facts.load(self.user_id),now)
        self.assertIn('-50,0%',view.completion(current,previous,[],None))

    def test_warmup_only_exercise_does_not_change_comparison_subset(self):
        self.workout([('bench-press',50,10,False)])
        now = self.workout([('bench-press',55,10,False),('squat',30,10,True)],'2026-11-09T12:00:00+03:00')
        _,previous,_ = facts.comparable(facts.load(self.user_id),now)
        self.assertIsNotNone(previous)

    def test_records_use_all_days_but_exclude_warmups_and_first_entry(self):
        first = self.workout([('bench-press',60,8,False)])
        self.assertEqual(facts.achievements(facts.load(self.user_id),first),[])
        now = self.workout([('bench-press',100,10,True),('bench-press',65,8,False)],
                           '2026-11-04T12:00:00+03:00',day='B')
        achievements = facts.achievements(facts.load(self.user_id),now)
        self.assertEqual([(a['kind'],a['weight']) for a in achievements],[('weight',Decimal(65))])

    def test_no_rep_record_if_higher_weight_already_had_as_many_reps(self):
        self.workout([('bench-press',50,8,False),('bench-press',65,10,False)])
        now = self.workout([('bench-press',50,10,False)],'2026-11-04T12:00:00+03:00')
        self.assertEqual(facts.achievements(facts.load(self.user_id),now),[])

    def test_more_reps_at_used_weight_are_a_record_without_dominating_set(self):
        self.workout([('bench-press',50,8,False),('bench-press',65,8,False)])
        now = self.workout([('bench-press',50,10,False)],'2026-11-04T12:00:00+03:00')
        items = facts.achievements(facts.load(self.user_id),now)
        self.assertEqual(items[0]['kind'],'reps')
        self.assertEqual(items[0]['reps']-items[0]['before'],2)

    def test_later_records_do_not_remove_past_achievement(self):
        self.workout([('bench-press',50,8,False)])
        middle = self.workout([('bench-press',55,8,False)],'2026-11-04T12:00:00+03:00')
        self.workout([('bench-press',60,8,False)],'2026-11-06T12:00:00+03:00')
        self.assertEqual(facts.achievements(facts.load(self.user_id),middle)[0]['weight'],55)

    def test_assistance_direction_and_volume(self):
        self.workout([('assisted-pull-up',30,10,False)])
        now = self.workout([('assisted-pull-up',25,10,False)],'2026-11-04T12:00:00+03:00')
        data = facts.load(self.user_id)
        self.assertEqual(data['records'][now]['metrics']['volume'],0)
        self.assertEqual(data['records'][now]['metrics']['maximum'],25)
        items = facts.achievements(data,now)
        self.assertEqual(items[0]['kind'],'assistance')
        self.assertIn('помощь 25',view.achievement_line(items[0]))
        self.assertEqual(facts.weight_label(dict(external='assisted-pull-up',equipment='machine')),'Помощь тренажёра')
        self.assertIn('Помощь тренажёра',view.comparison(data['records'][now],None))
        easier = self.workout([('assisted-pull-up',35,10,False)],'2026-11-06T12:00:00+03:00')
        self.assertEqual(facts.achievements(facts.load(self.user_id),easier),[])

    def test_bodyweight_uses_rep_count_without_inventing_body_mass(self):
        self.workout([('pull-up',0,8,False)])
        now = self.workout([('pull-up',0,10,False)],'2026-11-04T12:00:00+03:00')
        current, previous, _ = facts.comparable(facts.load(self.user_id),now)
        text = view.completion(current,previous,[],None)
        self.assertIn('Повторения',text)
        self.assertIn('+25,0%',text)
        self.assertNotIn('Объём',text)

    def test_priority_selects_two_distinct_exercises_and_is_personal(self):
        items = [dict(exercise_id=ex,name=ex,kind='weight',weight=10,reps=8,before=5)
                 for ex in ('bench-press','squat','curl')]
        facts.toggle_priority(self.user_id,'curl')
        selected = facts.short_achievements(self.user_id,items)
        self.assertEqual([a['exercise_id'] for a in selected],['curl','bench-press'])
        self.assertEqual(facts.priority_ids(self.friend),set())

    def test_first_goal_counts_current_week_and_change_starts_next_monday(self):
        self.workout([('bench-press',50,8,False)])
        wid = self.workout([('bench-press',50,8,False)],'2026-11-04T12:00:00+03:00')
        self.assertEqual(facts.set_weekly_goal(self.user_id,2,day='2026-11-04'),'2026-11-02')
        self.assertEqual(facts.set_weekly_goal(self.user_id,3,day='2026-11-04'),'2026-11-09')
        data = facts.load(self.user_id)
        result = facts.weekly_progress(self.user_id,data,data['records'][wid])
        self.assertEqual((result['count'],result['target'],result['streak']),(2,2,1))

    def test_three_week_series_with_historical_targets(self):
        facts.set_weekly_goal(self.user_id,2,day='2026-11-02')
        wid = None
        for day in (2,4,9,11,16,18):
            wid = self.workout([('bench-press',50,8,False)],f'2026-11-{day:02d}T12:00:00+03:00')
        data = facts.load(self.user_id)
        result = facts.weekly_progress(self.user_id,data,data['records'][wid])
        self.assertEqual(result['streak'],3)
        self.assertTrue(result['reached'])
        self.assertIn('третью неделю',view.completion(data['records'][wid],None,[],result))

    def test_missed_week_breaks_series_and_foreign_workouts_do_not_count(self):
        facts.set_weekly_goal(self.user_id,1,day='2026-11-02')
        self.workout([('bench-press',50,8,False)])
        self.workout([('bench-press',50,8,False)],'2026-11-09T12:00:00+03:00',user=self.friend)
        wid = self.workout([('bench-press',50,8,False)],'2026-11-16T12:00:00+03:00')
        data = facts.load(self.user_id)
        self.assertEqual(facts.weekly_progress(self.user_id,data,data['records'][wid])['streak'],1)

    def test_sunday_session_finishing_monday_counts_sunday(self):
        facts.set_weekly_goal(self.user_id,1,day='2026-11-02')
        wid = self.workout([('bench-press',50,8,False)],'2026-11-08T23:40:00+03:00')
        data = facts.load(self.user_id)
        self.assertEqual(data['records'][wid]['date'].date().isoformat(),'2026-11-08')
        self.assertEqual(facts.weekly_progress(self.user_id,data,data['records'][wid])['count'],1)

    def test_short_text_has_one_greeting_and_shows_negative_volume_with_goal(self):
        current = dict(metrics=dict(sets=1,volume=Decimal(92),reps=10))
        previous = dict(metrics=dict(sets=1,volume=Decimal(100),reps=10))
        goal = dict(count=3,target=3,streak=3,reached=True)
        text = view.completion(current,previous,[],goal)
        self.assertEqual(text.count('Братка'),1)
        self.assertIn('-8,0%',text)
        self.assertIn('одна тренировка не определяет прогресс',text)
        self.assertIn('третью неделю',text)

    def test_stability_threshold_is_one_percent(self):
        previous = dict(metrics=dict(sets=1,volume=Decimal(100),reps=10))
        for value in (99,100,101):
            current = dict(metrics=dict(sets=1,volume=Decimal(value),reps=10))
            self.assertIn('стабильность',view.completion(current,previous,[],None))
        current = dict(metrics=dict(sets=1,volume=Decimal(102),reps=10))
        self.assertIn('сегодня сделал больше',view.completion(current,previous,[],None))

    def test_best_day_keeps_all_working_sets_and_ties_choose_latest(self):
        self.workout([('bench-press',50,10,False),('bench-press',50,10,False)])
        self.workout([('bench-press',200,30,True),('bench-press',50,10,False),('bench-press',50,10,False)],
                     '2026-11-09T12:00:00+03:00')
        data = facts.load(self.user_id)
        exercise = facts.available_exercises(data)[0]
        text = view.exercise_summary(exercise, facts.exercise_records(data, exercise))
        best = text.split('<b>Лучший день по объёму</b>')[1].split('<b>Максимальный')[0]
        self.assertIn('09.11.2026', best)
        self.assertIn('50 кг × 10 × 2', best)
        self.assertIn('1000', best)
        self.assertNotIn('200', text)
        self.assertNotIn('Братка', text)

    def test_best_day_and_heaviest_set_respect_selected_period(self):
        self.workout([('bench-press',200,10,False)])
        self.workout([('bench-press',50,10,False),('bench-press',50,10,False)], '2026-11-09T12:00:00+03:00')
        self.workout([('bench-press',60,5,False)], '2026-11-16T12:00:00+03:00')
        data = facts.load(self.user_id)
        exercise = facts.available_exercises(data)[0]
        selected = facts.period_records(facts.exercise_records(data, exercise), '20261109_20261116')
        text = view.exercise_summary(exercise, selected)
        self.assertIn('09.11.2026', text.split('<b>Лучший день по объёму</b>')[1])
        self.assertIn('60 кг × 5', text.split('<b>Максимальный рабочий вес:')[1])
        self.assertNotIn('200 кг', text)

    def test_bodyweight_best_day_uses_total_repetitions(self):
        self.workout([('pull-up',0,8,False),('pull-up',0,8,False)])
        self.workout([('pull-up',0,10,False)], '2026-11-09T12:00:00+03:00')
        data = facts.load(self.user_id)
        exercise = facts.available_exercises(data)[0]
        text = view.exercise_summary(exercise, facts.exercise_records(data, exercise))
        self.assertIn('Лучший день по повторениям', text)
        self.assertIn('02.11.2026', text)
        self.assertIn('16</b> повт.', text)
        self.assertNotIn('Лучший день по объёму', text)

    def test_assistance_summary_uses_least_help_not_volume(self):
        self.workout([('assisted-pull-up',30,10,False),('assisted-pull-up',30,10,False)])
        self.workout([('assisted-pull-up',20,8,False)], '2026-11-09T12:00:00+03:00')
        data = facts.load(self.user_id)
        exercise = facts.available_exercises(data)[0]
        text = view.exercise_summary(exercise, facts.exercise_records(data, exercise))
        self.assertIn('Наименьшая помощь', text)
        self.assertIn('20 кг × 8', text)
        self.assertNotIn('Лучший день по объёму', text)

    def test_automatic_warmup_only_finish_is_deleted_without_advancing(self):
        from database import sessions, programs
        pid = programs.create_program(self.user_id, 'Warmup only', [
            dict(name='First', exercises=[dict(exercise_id='bench-press')]),
            dict(name='Second', exercises=[dict(exercise_id='squat')])], activate=True)
        session = sessions.start_day(self.user_id)
        self.assertIsNone(sessions.complete_exercise(self.user_id, session['workout_id'], session['revision'],
                           [dict(weight=20, reps=10, is_warmup=True)]))
        with self.assertRaises(db.WorkoutAccessError):
            db.get_workout(self.user_id, session['workout_id'])
        self.assertEqual(programs.get_program(self.user_id, pid)['next_day_position'], 0)
