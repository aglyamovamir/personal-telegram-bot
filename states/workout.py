# Шаги ввода тренировки, исправления и подтверждения удаления.
# Порядок упражнений и прогресс определяет database/sessions.py.
from aiogram.fsm.state import State, StatesGroup


class WorkoutState(StatesGroup):
    waiting_for_exercise_input = State()
    correcting_previous = State()
    confirming_cancel = State()
