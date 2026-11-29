# Прежний план A/B/C для разового переноса первоначальному владельцу.
# Личные программы, созданные через бота, хранятся в SQLite.
WORKOUTS = {
    "A": [
        {
            "name": "Жим лежа",
            "exercise_id": "bench-press",
            "warmup": [
                {"weight": 20, "reps": 10},
                {"weight": 50, "reps": 10},
            ],
            "working_sets": 3,
        },
        {
            "name": "Присед со штангой",
            "exercise_id": "squat",
            "warmup": [
                {"weight": 20, "reps": 10},
            ],
            "working_sets": 3,
        },
        {
            "name": "Тяга штанги в наклоне",
            "exercise_id": "barbell-row",
            "warmup": [
                {"weight": 40, "reps": 12},
            ],
            "working_sets": 3,
        },
        {
            "name": "Икры",
            "exercise_id": "machine-calf-raise",
            "warmup": [
                {"weight": 20, "reps": 15},
            ],
            "working_sets": 3,
        },
        {
            "name": "Пресс",
            "exercise_id": "plate-loaded-abdominal-crunch",
            "warmup": [],
            "working_sets": 3,
        },
    ],

    "B": [
        {
            "name": "Подтягивания",
            "exercise_id": "pull-up",
            "warmup": [],
            "working_sets": 3,
        },
        {
            "name": "Румынская тяга",
            "exercise_id": "romanian-deadlift",
            "warmup": [
                {"weight": 20, "reps": 10},
            ],
            "working_sets": 3,
        },
        {
            "name": "Жим гантелей на наклонной скамье",
            "exercise_id": "incline-db-press",
            "warmup": [
                {"weight": 16, "reps": 8},
            ],
            "working_sets": 3,
        },
        {
            "name": "Разведения в стороны",
            "exercise_id": "lateral-raise",
            "warmup": [],
            "working_sets": 3,
        },
        {
            "name": "Бицепс",
            "exercise_id": "bicep-curl",
            "warmup": [],
            "working_sets": 3,
        },
        {
            "name": "Молотковые сгибания поперёк корпуса",
            "exercise_id": "cross-body-hammer-curl",
            "warmup": [],
            "working_sets": 3,
        },
        {
            "name": "Трицепс",
            "exercise_id": "tricep-pushdown",
            "warmup": [
                {"weight": 15.8, "reps": 8},
            ],
            "working_sets": 3,
        },
    ],

    "C": [
        {
            "name": "Верхняя тяга широким хватом",
            "exercise_id": "lat-pulldown",
            "warmup": [
                {"weight": 32, "reps": 8},
            ],
            "working_sets": 3,
        },
        {
            "name": "Жим ногами",
            "exercise_id": "leg-press",
            "warmup": [
                {"weight": 40, "reps": 8},
            ],
            "working_sets": 3,
        },
        {
            "name": "Брусья",
            "exercise_id": "weighted-dips",
            "warmup": [],
            "working_sets": 3,
        },
        {
            "name": "Разведения назад",
            "exercise_id": "rear-delt-fly",
            "warmup": [
                {"weight": 18, "reps": 8},
            ],
            "working_sets": 3,
        },
        {
            "name": "Молотковые сгибания",
            "exercise_id": "hammer-curl",
            "warmup": [
                {"weight": 12, "reps": 12},
            ],
            "working_sets": 3,
        },
        {
            "name": "Предплечья",
            "exercise_id": "wrist-curl",
            "warmup": [],
            "working_sets": 3,
        },
        {
            "name": "Пресс",
            "exercise_id": "plate-loaded-abdominal-crunch",
            "warmup": [],
            "working_sets": 3,
        },
    ],
}