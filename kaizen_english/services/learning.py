"""Learning logic: daily lesson, review, extra practice, settings, progress.

Everything the user sees is returned as `Response`/`Screen` objects, so this module has no Telegram
dependency and can be tested directly. All state lives in SQLite (table `activities` stores the
exact position inside a lesson), so a restart resumes where the user stopped.
"""
from __future__ import annotations

import random
from datetime import date, datetime, timedelta, timezone
from html import escape as e
from typing import Any

import content
from config import Config
from content import texts
from database.repository import WORD_FIELDS, Repository
from services import exercises, srs
from services.clock import Clock
from services.ui import Btn, Response, Screen

RETURN_NUDGE_DAYS = 3        # days without a finished lesson before we suggest reminders
RETURN_NUDGE_COOLDOWN = 7    # ... and at most once per this many days
REOFFER_AFTER_LESSONS = 3    # second (and last) reminder offer after this many finished lessons
NOTIFY_TIMES = ["08:00", "12:00", "16:00", "18:00", "19:00", "20:00", "21:00"]
LEVEL_HINTS = {
    "A1": "только начинаю", "A2": "знаю основы", "B1": "говорю на простые темы",
    "B2": "уверенно читаю и пишу", "C1": "почти свободно", "C2": "как носитель",
}


def _cb(act_id: int, rev: int, op: str) -> str:
    return f"a:{act_id}:{rev}:{op}"


# (IANA name, label) offered in the time-zone menu. The UTC offset is added automatically.
TIMEZONES = [
    ("Europe/Kaliningrad", "Калининград"), ("Europe/Moscow", "Москва"), ("Europe/Samara", "Самара"),
    ("Asia/Yekaterinburg", "Екатеринбург"), ("Asia/Omsk", "Омск"), ("Asia/Krasnoyarsk", "Красноярск"),
    ("Asia/Irkutsk", "Иркутск"), ("Asia/Yakutsk", "Якутск"), ("Asia/Vladivostok", "Владивосток"),
    ("Asia/Magadan", "Магадан"), ("Asia/Kamchatka", "Камчатка"), ("Europe/Kyiv", "Киев"),
    ("Europe/Minsk", "Минск"), ("Asia/Almaty", "Алматы"), ("Asia/Tashkent", "Ташкент"),
    ("Asia/Baku", "Баку"), ("Asia/Tbilisi", "Тбилиси"), ("Asia/Yerevan", "Ереван"),
    ("Europe/Berlin", "Берлин"), ("Europe/London", "Лондон"), ("America/New_York", "Нью-Йорк"),
]
TZ_LABELS = dict(TIMEZONES)


class Learning:
    def __init__(self, repo: Repository, clock: Clock, config: Config, rng: random.Random | None = None):
        self.repo = repo
        self.clock = clock
        self.cfg = config
        self.rng = rng or random.Random()

    # ====================================================================== users
    def ensure_user(self, user_id: int, username: str | None, first_name: str | None) -> dict[str, Any]:
        user = self.repo.ensure_user(user_id, username, first_name)
        if user["state"] == "new" and user["level"]:
            self.repo.update_user(user_id, state="idle")
        return user

    def _tz_name(self, user_id: int) -> str | None:
        return self.repo.get_settings(user_id).get("timezone")

    def _today(self, user_id: int):
        """The user's LOCAL date (their time zone, else the bot default)."""
        return self.clock.today(self._tz_name(user_id))

    def tz_label(self, tz_name: str | None) -> str:
        """e.g. 'Москва (UTC+3)'; the bot default is shown when the user has not chosen one."""
        name = tz_name or self.clock.default_name
        offset = self.clock.now(name).utcoffset()
        total = int(offset.total_seconds() // 60) if offset else 0
        sign, hours, minutes = ("+" if total >= 0 else "-"), abs(total) // 60, abs(total) % 60
        utc = f"UTC{sign}{hours}" + (f":{minutes:02d}" if minutes else "")
        return f"{TZ_LABELS.get(name, name)} ({utc})"

    def _user(self, user_id: int) -> dict[str, Any]:
        user = self.repo.get_user(user_id)
        if user is None:  # e.g. stale callback after DB loss
            user = self.repo.ensure_user(user_id, None, None)
        return user

    # ====================================================================== home / start
    def start_screen(self, user_id: int) -> Screen:
        user = self._user(user_id)
        if not user["level"] and not self.repo.all_words(user_id):
            return Screen(texts.WELCOME, [[Btn("▶️ Начать", "m:today")]])
        return Screen("С возвращением! 👋 Продолжаем маленькими шагами.", self._home_rows(user_id))

    def home_screen(self, user_id: int, intro: str = "Что делаем дальше?") -> Screen:
        return Screen(intro, self._home_rows(user_id))

    def _home_rows(self, user_id: int) -> list[list[Btn]]:
        """Buttons depend on the saved state, so irrelevant ones never appear."""
        today = self._today(user_id)
        user = self._user(user_id)
        daily = self.repo.get_daily(user_id, today)
        rows: list[list[Btn]] = []
        if daily is None or not user["level"]:
            rows.append([Btn("▶️ Начать", "m:today")])
        elif daily["status"] == "active":
            rows.append([Btn("▶️ Продолжить", "m:today")])
        else:
            rows.append([Btn("🧠 Дополнительные задания", "m:tasks")])
        due = self.repo.count_due(user_id, today)
        if due:
            rows.append([Btn(f"📚 Повторение ({due})", "m:review")])
        rows.append([Btn("📊 Мой прогресс", "m:progress"), Btn("⚙️ Настройки", "m:settings")])
        return rows

    def handle_menu(self, user_id: int, target: str) -> Response:
        """Navigation buttons (callback data `m:<target>`)."""
        if target == "today":
            resp = self.start_daily(user_id)
        elif target == "review":
            resp = self.start_review(user_id)
        elif target == "tasks":
            resp = self.start_practice(user_id)
        elif target == "progress":
            resp = Response(send=[self.progress_screen(user_id)])
        elif target == "settings":
            resp = Response(send=[self.settings_screen(user_id)])
        else:
            resp = Response(send=[self.home_screen(user_id)])
        resp.strip = True
        return resp

    # ====================================================================== daily lesson
    def start_daily(self, user_id: int) -> Response:
        user = self._user(user_id)
        if not user["level"]:
            return Response(send=[self.level_screen(onboarding=True)])
        today = self._today(user_id)
        act = self.repo.get_daily(user_id, today)
        fresh_day = act is None
        if act is None:
            self.repo.abandon_active(user_id, "daily", before_day=today)
            act = self._create_daily(user_id, user, today)
        if act["status"] == "done":
            note = "Сегодняшний урок уже пройден ✅ Новые слова будут завтра — так работает кайдзен: понемногу, но каждый день."
            return Response(send=[Screen(f"{note}\n\n{texts.DAILY_DONE}", [[Btn("🧠 Дополнительные задания", "m:tasks")]])])
        self.repo.update_user(user_id, state="learning")
        screens = [self._render(act)]
        nudge = self.return_nudge(user_id) if fresh_day else None
        if nudge:
            screens.append(nudge)
        return Response(send=screens)

    def _create_daily(self, user_id: int, user: dict, today) -> dict[str, Any]:
        settings = self.repo.get_settings(user_id)
        target = int(settings.get("daily_target") or self.cfg.default_daily_words)
        new_ids = self._pick_new_words(user_id, user, settings, target)
        due = [r for r in self.repo.due_words(user_id, today, self.cfg.review_per_session)
               if content.get_word(r["word_id"])]
        last = {r["word_id"]: r["last_ex_type"] for r in due}

        items: list[dict] = []
        used: list[str] = []
        for wid in new_ids:
            t = exercises.choose_type(self.rng, None, used, content.get_word(wid))
            used.append(t)
            items.append({"kind": "new", "word": wid, "ex_type": t, "v": 0})
        for r in due:
            t = exercises.choose_type(self.rng, last.get(r["word_id"]), used, content.get_word(r["word_id"]))
            used = used[-(len(exercises.EX_TYPES) - 1):] + [t]
            items.append({"kind": "review", "word": r["word_id"], "ex_type": t, "v": self._seen(r)})

        state = self._new_state(items)
        state["vocab_finished"] = len(new_ids) < target
        if not items:
            state["completed_text"] = texts.VOCAB_FINISHED
            act_id = self.repo.create_activity(user_id, "daily", today, state, status="done")
            self.repo.update_user(user_id, last_learning_date=today.isoformat(), state="idle")
        else:
            act_id = self.repo.create_activity(user_id, "daily", today, state)
        return self.repo.get_activity(act_id)  # type: ignore[return-value]

    def _pick_new_words(self, user_id: int, user: dict, settings: dict, n: int) -> list[str]:
        """Unlearned words of the user's track; own level first, then the nearest levels (higher first)."""
        track = settings.get("mode") or "general"
        learned = self.repo.learned_ids(user_id)
        order = content.LEVELS
        base = order.index(user["level"])
        candidates = [(i, w) for i, w in enumerate(content.WORDS)
                      if w.get("track", "general") == track and w["id"] not in learned]

        def key(item: tuple[int, dict]):
            idx, w = item
            diff = order.index(w["level"]) - base
            return (abs(diff), 0 if diff >= 0 else 1, idx)

        return [w["id"] for _, w in sorted(candidates, key=key)[:n]]

    # ====================================================================== manual review
    def start_review(self, user_id: int) -> Response:
        today = self._today(user_id)
        due = [r for r in self.repo.due_words(user_id, today, self.cfg.review_max)
               if content.get_word(r["word_id"])]
        if not due:
            rows = [[Btn("📊 Мой прогресс", "m:progress")]]
            if not self.repo.all_words(user_id):
                return Response(send=[Screen(texts.NO_WORDS_YET, [[Btn("▶️ Начать", "m:today")]])])
            return Response(send=[Screen(texts.REVIEW_NONE, rows)])
        self.repo.abandon_active(user_id, "review")
        items = []
        used: list[str] = []
        for r in due:
            t = exercises.choose_type(self.rng, r["last_ex_type"], used, content.get_word(r["word_id"]))
            used = used[-(len(exercises.EX_TYPES) - 1):] + [t]
            items.append({"kind": "review", "word": r["word_id"], "ex_type": t, "v": self._seen(r)})
        act_id = self.repo.create_activity(user_id, "review", today, self._new_state(items))
        return Response(send=[self._render(self.repo.get_activity(act_id))])  # type: ignore[arg-type]

    # ====================================================================== extra practice
    def start_practice(self, user_id: int) -> Response:
        today = self._today(user_id)
        daily = self.repo.get_daily(user_id, today)
        if daily is None or daily["status"] != "done":
            label = "▶️ Продолжить" if daily else "▶️ Начать"
            return Response(send=[Screen(texts.TASKS_LOCKED, [[Btn(label, "m:today")]])])
        rows = [r for r in self.repo.all_words(user_id) if content.get_word(r["word_id"])]
        if not rows:
            return Response(send=[Screen(texts.NO_WORDS_YET, [[Btn("📊 Мой прогресс", "m:progress")]])])
        items = self._practice_items(rows, today)
        self.repo.abandon_active(user_id, "practice")
        act_id = self.repo.create_activity(user_id, "practice", today, self._new_state(items))
        return Response(send=[self._render(self.repo.get_activity(act_id))])  # type: ignore[arg-type]

    def _practice_items(self, rows: list[dict], today) -> list[dict]:
        """Mix of due / learned-today / older words. Different words first; a word is reused
        (with a different exercise type) only when the vocabulary is too small."""
        size = self.cfg.practice_size
        iso = today.isoformat()
        groups = [
            [r for r in rows if r["next_review"] <= iso],
            [r for r in rows if r["first_learned"] == iso and r["next_review"] > iso],
            [r for r in rows if r["first_learned"] != iso and r["next_review"] > iso],
        ]
        for g in groups:
            self.rng.shuffle(g)
        self.rng.shuffle(groups)
        picked: list[dict] = []
        while len(picked) < size and any(groups):
            for g in groups:                      # round-robin across the three groups
                if g and len(picked) < size:
                    picked.append(g.pop())

        items: list[dict] = []
        used_pairs: set[tuple[str, str]] = set()
        used_types: list[str] = []

        def add(row: dict) -> bool:
            wid = row["word_id"]
            free = [t for t in exercises.types_for(content.get_word(wid)) if (wid, t) not in used_pairs]
            if not free:
                return False
            preferred = [t for t in free if t != row["last_ex_type"]] or free
            fresh = [t for t in preferred if t not in used_types] or preferred
            t = self.rng.choice(fresh)
            used_pairs.add((wid, t))
            used_types[:] = used_types[-(len(exercises.EX_TYPES) - 1):] + [t]
            items.append({"kind": "extra", "word": wid, "ex_type": t, "v": self._seen(row) + len(items)})
            return True

        for row in picked:
            add(row)
        while len(items) < size and picked:       # tiny vocabulary: reuse words, never the same exercise
            if not any(add(r) for r in self.rng.sample(picked, len(picked)) if len(items) < size):
                break
        self.rng.shuffle(items)
        return items

    @staticmethod
    def _seen(row: dict | None) -> int:
        """How many times this user has answered the word: used to rotate sentence variants."""
        return (row["correct_count"] + row["incorrect_count"]) if row else 0

    # ====================================================================== activity engine
    @staticmethod
    def _new_state(items: list[dict]) -> dict[str, Any]:
        state: dict[str, Any] = {"items": items, "pos": 0, "ok": 0, "total": 0}
        Learning._reset_step(state)
        return state

    @staticmethod
    def _reset_step(state: dict) -> None:
        item = state["items"][state["pos"]] if state["pos"] < len(state["items"]) else None
        state.update(
            phase="card" if item and item["kind"] == "new" else "exercise",
            attempts=0, wrong=[], hint=None, feedback=None, ex=None, revealed=False,
        )

    def _prepare_exercise(self, state: dict) -> None:
        item = state["items"][state["pos"]]
        state["ex"] = exercises.build_exercise(content.get_word(item["word"]), item["ex_type"], self.rng,
                                               item.get("v"))

    def _commit(self, act: dict, state: dict, status: str = "active") -> None:
        act["rev"] += 1
        act["state"] = state
        self.repo.save_activity(act["id"], state, act["rev"], status)

    def _header(self, act: dict) -> str:
        st = act["state"]
        item = st["items"][st["pos"]]
        kind = item["kind"]
        if kind == "retry":
            return "🔄 <b>Ещё раз</b> — закрепим слово"
        same = [i for i in st["items"] if i["kind"] == kind]
        idx = sum(1 for i in st["items"][: st["pos"] + 1] if i["kind"] == kind)
        label = {"new": "🌱 Новое слово", "review": "📚 Повторение", "extra": "🧠 Задание"}[kind]
        return f"{label} {idx}/{len(same)}"

    def _render(self, act: dict) -> Screen:
        """Screen for the saved position (used on resume and after every step)."""
        st = act["state"]
        item = st["items"][st["pos"]]
        word = content.get_word(item["word"])
        header = self._header(act)
        a = act["id"]
        rev = act["rev"]
        if st["phase"] == "card":
            return Screen(texts.card(word, header), [[Btn("✍️ К заданию", _cb(a, rev, "go"))]])
        if st["ex"] is None:                      # resumed lesson without a built exercise
            self._prepare_exercise(st)
            self.repo.save_activity(a, st, rev)
        ex = st["ex"]
        if st["phase"] == "answered":
            text = texts.exercise_screen(header, ex["prompt"], st["feedback"])
            return Screen(text, [[Btn("🔁 Повторить слово", _cb(a, rev, "rp")),
                                  Btn("▶️ Продолжить", _cb(a, rev, "nx"))]])
        rows = [[Btn(opt, _cb(a, rev, f"o{i}"))] for i, opt in enumerate(ex["options"]) if i not in st["wrong"]]
        if st["attempts"] >= 1:
            rows.append([Btn("🤷 Не знаю", _cb(a, rev, "dk"))])
        return Screen(texts.exercise_screen(header, ex["prompt"], st["hint"]), rows)

    def handle_action(self, user_id: int, act_id: int, rev: int, op: str) -> Response:
        """One button press inside a lesson. Stale/foreign buttons are rejected safely."""
        act = self.repo.get_activity(act_id)
        if act is None or act["user_id"] != user_id or act["status"] != "active" or act["rev"] != rev:
            return Response(toast=texts.STALE_BUTTON, toast_alert=True)
        st = act["state"]
        item = st["items"][st["pos"]]
        word = content.get_word(item["word"])
        if word is None:                           # word vanished from content: skip it
            return self._advance(user_id, act)

        phase = st["phase"]
        if op == "go" and phase == "card":
            st["phase"] = "exercise"
            self._prepare_exercise(st)
            self._commit(act, st)
            return Response(strip=True, send=[self._render(act)])

        if op == "rp" and phase == "answered":     # show the card again; no state change, not a new word
            return Response(send=[Screen(texts.card(word, "🔁 <b>Повторяем слово</b>"))])

        if op == "nx" and phase == "answered":
            return self._advance(user_id, act)

        if phase == "exercise" and op == "dk":
            if st["attempts"] == 0:
                return Response(toast="Сначала попробуй ответить 🙂")
            return self._reveal(user_id, act, item, word)

        if phase == "exercise" and op.startswith("o") and op[1:].isdigit():
            return self._answer(user_id, act, item, word, int(op[1:]))

        return Response(toast=texts.STALE_BUTTON, toast_alert=True)

    def _answer(self, user_id: int, act: dict, item: dict, word: dict, idx: int) -> Response:
        st = act["state"]
        ex = st["ex"]
        if not 0 <= idx < len(ex["options"]) or idx in st["wrong"]:
            return Response(toast="Этот вариант уже выбран 🙂")
        if idx == ex["answer"]:
            first = st["attempts"] == 0
            if first:
                self._record(user_id, act, item, True)
            st.update(phase="answered", feedback=texts.correct_feedback(word, first))
            self._commit(act, st)
            return Response(edit=self._render(act))
        st["attempts"] += 1
        st["wrong"].append(idx)
        if st["attempts"] == 1:
            self._record(user_id, act, item, False)           # the first try decides the schedule
        if st["attempts"] >= 2:
            return self._reveal(user_id, act, item, word)
        st["hint"] = exercises.wrong_answer_text(word, ex["type"], ex["options"][idx])
        self._commit(act, st)
        return Response(edit=self._render(act))

    def _reveal(self, user_id: int, act: dict, item: dict, word: dict) -> Response:
        st = act["state"]
        ex = st["ex"]
        if st["attempts"] == 0:                    # defensive; «Не знаю» is only offered after a try
            self._record(user_id, act, item, False)
        st.update(phase="answered", revealed=True,
                  feedback=texts.revealed_feedback(word, ex["options"][ex["answer"]]))
        self._commit(act, st)
        return Response(edit=self._render(act))

    def _record(self, user_id: int, act: dict, item: dict, correct: bool) -> None:
        """Persist the outcome of an exercise exactly once (first attempt decides)."""
        st = act["state"]
        today = self._today(user_id)
        wid, kind, ex_type = item["word"], item["kind"], item["ex_type"]
        if kind != "retry":
            st["total"] += 1
            st["ok"] += 1 if correct else 0
        rec = self.repo.get_word(user_id, wid)
        if kind == "new" and rec is None:
            self.repo.insert_word(user_id, wid, **srs.new_word_record(today, correct, ex_type))
        elif rec is not None and kind == "retry":   # second chance: counters only, schedule untouched
            field = "correct_count" if correct else "incorrect_count"
            self.repo.update_word(user_id, wid, **{field: rec[field] + 1, "last_ex_type": ex_type})
        elif rec is not None:
            new = srs.apply_answer(rec, correct, today, ex_type)
            self.repo.update_word(user_id, wid, **{k: new[k] for k in WORD_FIELDS})
            asked = {i["word"] for i in st["items"] if i["kind"] == "retry"}
            if kind == "review" and not correct and wid not in asked:
                st["items"].append({"kind": "retry", "word": wid,
                                    "ex_type": exercises.choose_type(self.rng, ex_type, [], content.get_word(wid)),
                                    "v": self._seen(rec) + 1})

    def _advance(self, user_id: int, act: dict) -> Response:
        st = act["state"]
        while True:
            st["pos"] += 1
            if st["pos"] >= len(st["items"]):
                return self._finish(user_id, act)
            if content.get_word(st["items"][st["pos"]]["word"]):
                break
        self._reset_step(st)
        self._commit(act, st)
        return Response(strip=True, send=[self._render(act)])

    def _finish(self, user_id: int, act: dict) -> Response:
        st = act["state"]
        st["pos"] = len(st["items"])
        self._commit(act, st, status="done")
        today = self._today(user_id)
        if act["kind"] == "daily":
            self.repo.update_user(user_id, last_learning_date=today.isoformat(), state="idle")
            text = texts.DAILY_DONE
            if st.get("vocab_finished"):
                text = f"{texts.VOCAB_FINISHED}\n\n{text}"
            screens = [Screen(text, [[Btn("🧠 Дополнительные задания", "m:tasks")]])]
            settings = self.repo.get_settings(user_id)
            if not settings.get("notify_enabled"):
                prompted = settings.get("notify_prompted") or 0
                if prompted == 0:                                          # first offer: after the first lesson
                    self.repo.update_settings(user_id, notify_prompted=1)
                    screens.append(self.notify_offer_screen(user_id))
                elif prompted == 1 and len(self.repo.completed_days(user_id)) >= REOFFER_AFTER_LESSONS:
                    self.repo.update_settings(user_id, notify_prompted=2)   # second and last offer
                    screens.append(self.notify_offer_screen(user_id, reoffer=True))
            return Response(strip=True, send=screens)
        if act["kind"] == "review":
            text = (f"✅ <b>Повторение завершено!</b>\nС первой попытки верно: {st['ok']} из {st['total']}.\n"
                    "Слова, где были ошибки, вернутся раньше — так память крепнет 🌱")
            return Response(strip=True, send=[Screen(text, [[Btn("📊 Мой прогресс", "m:progress")]])])
        text = f"🧠 <b>Тренировка завершена!</b>\nС первой попытки верно: {st['ok']} из {st['total']}. Отличная работа!"
        return Response(strip=True, send=[Screen(text, [[Btn("🧠 Ещё задания", "m:tasks")],
                                                        [Btn("📊 Мой прогресс", "m:progress")]])])

    # ====================================================================== progress
    def progress_screen(self, user_id: int) -> Screen:
        today = self._today(user_id)
        stats = self.repo.stats(user_id, today, today - timedelta(days=6))
        streak = srs.streak(self.repo.completed_days(user_id), today)
        rows = []
        if stats["due"]:
            rows.append([Btn(f"📚 Повторение ({stats['due']})", "m:review")])
        rows.append([Btn("⬅️ Назад", "m:home")])
        return Screen(texts.progress(stats, streak), rows)

    # ====================================================================== reset
    def reset_prompt(self) -> Screen:
        return Screen(texts.RESET_PROMPT, [[Btn("🗑 Да, сбросить всё", "rst:yes")],
                                           [Btn("↩️ Отмена", "rst:no")]])

    def handle_reset(self, user_id: int, answer: str) -> Response:
        if answer == "yes":
            self.repo.reset_progress(user_id)
            return Response(edit=Screen(texts.RESET_DONE, [[Btn("▶️ Начать", "m:today")]]))
        return Response(edit=Screen(texts.RESET_CANCELLED, self._home_rows(user_id)))

    # ====================================================================== level & settings
    def level_screen(self, onboarding: bool) -> Screen:
        suffix = "o" if onboarding else "s"
        user_text = ("Выбери свой уровень английского — так я подберу слова. "
                     "Позже его можно изменить в настройках, прогресс не потеряется.")
        rows = [[Btn(f"{lv} — {LEVEL_HINTS[lv]}", f"lvl:{lv}:{suffix}")] for lv in content.levels_available()]
        return Screen(f"🎚 <b>Твой уровень</b>\n\n{user_text}", rows)

    def choose_level(self, user_id: int, level: str, onboarding: bool) -> Response:
        if level not in content.levels_available():
            return Response(toast="Такого уровня пока нет", toast_alert=True)
        self.repo.update_user(user_id, level=level)
        if onboarding:
            started = self.start_daily(user_id)
            return Response(edit=Screen(f"Отлично, уровень <b>{level}</b>! Начинаем 🌱"), send=started.send)
        return Response(edit=self.settings_screen(user_id), toast=f"Уровень: {level}")

    def settings_screen(self, user_id: int) -> Screen:
        user = self._user(user_id)
        s = self.repo.get_settings(user_id)
        target = s["daily_target"]
        notify = "включены" if s["notify_enabled"] else "выключены"
        text = ("⚙️ <b>Настройки</b>\n\n"
                f"🎚 Уровень: <b>{e(user['level'] or 'не выбран')}</b>\n"
                f"📅 Слов в день: <b>{target}</b> (изменение вступит в силу со следующего урока)\n"
                f"🌍 Часовой пояс: <b>{e(self.tz_label(s.get('timezone')))}</b>\n"
                f"🔔 Напоминания: <b>{notify}</b>, время <b>{s['notify_time']}</b> (по твоему часовому поясу)")
        rows = [
            [Btn("🎚 Сменить уровень", "set:level:")],
            [Btn(("✅ " if target == n else "") + f"{n} слова в день", f"set:target:{n}") for n in (2, 3)],
            [Btn("🔕 Выключить напоминания" if s["notify_enabled"] else "🔔 Включить напоминания", "set:notif:toggle"),
             Btn("⏰ Время", "set:timemenu:")],
            [Btn("🌍 Часовой пояс", "set:tzmenu:")],
            [Btn("🎓 Режим IELTS (скоро)", "set:ielts:")],
            [Btn("⬅️ Назад", "m:home")],
        ]
        return Screen(text, rows)

    def notify_offer_screen(self, user_id: int | None = None, reoffer: bool = False) -> Screen:
        """Reminder offer: time zone first (skipped if already known), then the time."""
        intro = ("🔔 <b>Ты уже прошёл(а) 3 урока — так держать!</b>\n\nХочешь, буду напоминать об уроке? "
                 "Так проще не пропускать дни. " if reoffer else
                 "🔔 <b>Хочешь напоминания?</b>\n\nЯ буду напоминать об уроке раз в день, и только если он ещё не пройден. ")
        if user_id is not None and self._tz_name(user_id):
            return self._time_screen(user_id, "set:onb:", [Btn("Не нужно", "set:onb:no")], intro)
        return self.timezone_screen("set:onbtz:", intro + "Для начала выбери свой часовой пояс "
                                                          "(в какой стране или городе ты живёшь):", with_no=True)

    def return_nudge(self, user_id: int) -> Screen | None:
        """For someone who came back after a few days without lessons and has reminders off:
        offer them once (at most weekly). Never sends anything by itself — only shown when they open the bot."""
        s = self.repo.get_settings(user_id)
        if s.get("notify_enabled"):
            return None
        days = self.repo.completed_days(user_id)
        if not days:
            return None
        today = self._today(user_id)
        gap = (today - days[0]).days
        if gap < RETURN_NUDGE_DAYS:
            return None
        last = s.get("return_prompted_date")
        if last and (today - date.fromisoformat(last)).days < RETURN_NUDGE_COOLDOWN:
            return None
        self.repo.update_settings(user_id, return_prompted_date=today.isoformat())
        return Screen(f"👋 Ты не занимался(ась) уже {gap} дн. Бывает! Хочешь, я буду напоминать об уроке? "
                      "Напишу только в выбранное тобой время и только если урок не пройден.",
                      [[Btn("🔔 Да, напоминай", "set:remind:")], [Btn("Не сейчас", "set:onb:no")]])

    def timezone_screen(self, callback_prefix: str, text: str, with_no: bool = False) -> Screen:
        btns = [Btn(self.tz_label(name), f"{callback_prefix}{name}") for name, _ in TIMEZONES]
        rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
        rows.append([Btn("Не нужно", "set:onb:no")] if with_no else [Btn("⬅️ Назад", "set:home:")])
        return Screen(text, rows)

    def _time_screen(self, user_id: int, callback_prefix: str, back: list[Btn], intro: str = "") -> Screen:
        label = self.tz_label(self._tz_name(user_id))
        rows = [[Btn(t, f"{callback_prefix}{t}") for t in NOTIFY_TIMES[i:i + 3]] for i in range(0, len(NOTIFY_TIMES), 3)]
        rows.append(back)
        return Screen(f"{intro}⏰ Во сколько напоминать об уроке?\n🌍 Часовой пояс: <b>{e(label)}</b>", rows)

    def handle_setting(self, user_id: int, key: str, value: str) -> Response:
        if key == "remind":                                   # «Да, напоминай» after a break
            return Response(edit=self.notify_offer_screen(user_id))
        if key == "tzmenu":
            return Response(edit=self.timezone_screen("set:tz:", "🌍 Выбери свой часовой пояс — по нему бот считает "
                                                                 "новый день и время напоминаний:"))
        if key == "tz" and value in TZ_LABELS:
            self.repo.update_settings(user_id, timezone=value)
            return Response(edit=self.settings_screen(user_id), toast=f"Часовой пояс: {TZ_LABELS[value]}")
        if key == "onbtz" and value in TZ_LABELS:           # reminder offer, step 2: time
            self.repo.update_settings(user_id, timezone=value)
            return Response(edit=self._time_screen(user_id, "set:onb:", [Btn("Не нужно", "set:onb:no")]))
        if key == "onb":
            if value == "no":
                self.repo.update_settings(user_id, notify_enabled=0)
                return Response(edit=Screen("Хорошо, без напоминаний 👍 Включить их можно в /settings."))
            if value in NOTIFY_TIMES:
                self.repo.update_settings(user_id, notify_time=value, notify_enabled=1)
                return Response(edit=Screen(f"Готово ✅ Буду напоминать каждый день в <b>{value}</b>. "
                                            "Изменить время можно в /settings."))
            return Response(toast=texts.STALE_BUTTON)
        if key == "level":
            return Response(edit=self.level_screen(onboarding=False))
        if key == "target" and value in ("2", "3"):
            self.repo.update_settings(user_id, daily_target=int(value))
            return Response(edit=self.settings_screen(user_id), toast="Сохранено ✅")
        if key == "notif":
            s = self.repo.get_settings(user_id)
            self.repo.update_settings(user_id, notify_enabled=0 if s["notify_enabled"] else 1)
            return Response(edit=self.settings_screen(user_id), toast="Сохранено ✅")
        if key == "timemenu":
            return Response(edit=self._time_screen(user_id, "set:time:", [Btn("⬅️ Назад", "set:home:")]))
        if key == "time" and len(value) == 5 and value in NOTIFY_TIMES:
            self.repo.update_settings(user_id, notify_time=value, notify_enabled=1)
            return Response(edit=self.settings_screen(user_id), toast=f"Напомню в {value} ✅")
        if key == "ielts":
            return Response(toast="Режим IELTS появится позже — твой прогресс при этом сохранится 🎓", toast_alert=True)
        if key == "home":
            return Response(edit=self.settings_screen(user_id))
        return Response(toast=texts.STALE_BUTTON)

    # ====================================================================== notifications
    def users_to_remind(self) -> list[int]:
        """Opted-in users whose reminder time has come in THEIR time zone (within a window),
        whose lesson is not finished and who were not reminded yet today."""
        result = []
        for cand in self.repo.notification_candidates():
            now = self.clock.now(cand["timezone"])
            today = now.date()
            if cand["last_notified_date"] == today.isoformat():
                continue
            try:
                hh, mm = map(int, cand["notify_time"].split(":"))
            except ValueError:
                continue
            scheduled = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if not scheduled <= now <= scheduled + timedelta(hours=self.cfg.notify_window_hours):
                continue
            daily = self.repo.get_daily(cand["user_id"], today)
            if daily and daily["status"] == "done":
                self.mark_reminded(cand["user_id"])    # nothing to remind about today
                continue
            result.append(cand["user_id"])
        return result

    def reminder_screen(self, user_id: int) -> Screen:
        daily = self.repo.get_daily(user_id, self._today(user_id))
        label = "▶️ Продолжить" if daily else "▶️ Начать"
        return Screen("⏰ Время для маленького шага! Твой урок на сегодня ждёт — это всего около 5 минут 🌱",
                      [[Btn(label, "m:today")]])

    def mark_reminded(self, user_id: int) -> None:
        self.repo.update_settings(user_id, last_notified_date=self._today(user_id).isoformat())

    def disable_notifications(self, user_id: int) -> None:
        self.repo.update_settings(user_id, notify_enabled=0)

    # ====================================================================== feedback
    FEEDBACK_TEXT_WINDOW = timedelta(minutes=30)

    def feedback_prompt(self) -> Screen:
        rows = [[Btn("⭐" * n if n < 3 else f"{n} ⭐", f"fb:{n}") for n in range(1, 6)]]
        return Screen("💬 <b>Как тебе Kaizen English?</b>\n\nОцени бота от 1 до 5 — это поможет сделать его лучше. "
                      "Автор бота увидит твою оценку и имя в Telegram; публично отзыв покажут только с твоего разрешения и без имени.", rows)

    def handle_feedback(self, user_id: int, action: str, value: str = "") -> Response:
        """Buttons of the /feedback flow: rating -> optional text -> permission to quote."""
        if action.isdigit() and 1 <= int(action) <= 5:
            self.repo.add_feedback(user_id, int(action))
            screen = Screen(f"Спасибо за оценку {action} ⭐!\n\nНапиши в одном сообщении, что понравилось "
                            "или что стоит улучшить. Можно пропустить 👇",
                            [[Btn("Пропустить", "fb:skip")]])
            return Response(edit=screen)
        row = self.repo.latest_feedback(user_id)
        if row is None:
            return Response(toast=texts.STALE_BUTTON, toast_alert=True)
        if action == "skip":
            self.repo.update_feedback(row["id"], awaiting=0)
            return Response(edit=Screen("Спасибо за оценку! 🙏"))
        if action == "pub" and value in ("0", "1"):
            self.repo.update_feedback(row["id"], public_ok=int(value))
            return Response(edit=Screen("Спасибо! Твой отзыв очень помогает 🙏"))
        return Response(toast=texts.STALE_BUTTON, toast_alert=True)

    def accept_feedback_text(self, user_id: int, text: str) -> Response | None:
        """Called for free text. Returns None unless the user is in the middle of leaving a review."""
        row = self.repo.latest_feedback(user_id)
        if row is None or not row["awaiting"]:
            return None
        created = datetime.fromisoformat(row["created_at"])
        if datetime.now(timezone.utc) - created > self.FEEDBACK_TEXT_WINDOW:
            self.repo.update_feedback(row["id"], awaiting=0)
            return None
        self.repo.update_feedback(row["id"], text=text.strip()[:1000], awaiting=0)
        return Response(send=[Screen(
            "Спасибо, записала! 🙏\n\nМожно ли показывать твой отзыв (без имени) в описании проекта?",
            [[Btn("Да, можно", "fb:pub:1"), Btn("Нет, только автору", "fb:pub:0")]])])

    @staticmethod
    def _author(first_name: str | None, username: str | None) -> str:
        name = e(first_name or "без имени")
        return f"{name} (@{e(username)})" if username else name

    def feedback_admin_notice(self, user_id: int) -> Screen:
        row = self.repo.latest_feedback(user_id)
        user = self.repo.get_user(user_id) or {}
        who = self._author(user.get("first_name"), user.get("username"))
        return Screen(f"📝 <b>Новый отзыв</b> — {row['rating']} ⭐ от {who}\n\n{e(row['text'] or '')}")

    # ====================================================================== owner-only
    def is_admin(self, user_id: int) -> bool:
        return user_id in self.cfg.admin_ids

    def admin_denied_text(self, user_id: int) -> str:
        if self.cfg.admin_ids:
            return "Эта команда доступна только владельцу бота."
        return ("Команда для владельца ещё не настроена. Добавьте в файл .env строку\n"
                f"<code>KAIZEN_ADMIN_IDS={user_id}</code>\nи перезапустите бота.")

    def stats_screen(self) -> Screen:
        today = self.clock.today()
        st = self.repo.overall_stats(today, today - timedelta(days=6))
        lines = [
            "📈 <b>Статистика бота</b> (без личных данных)\n",
            f"👥 Пользователей: <b>{st['users']}</b>",
            f"🚀 Начали урок: <b>{st['started']}</b>",
            f"✅ Прошли хотя бы 1 урок: <b>{st['finished_1']}</b>",
            f"🔁 Прошли 3 урока и больше: <b>{st['finished_3']}</b>",
            f"🔥 Активны за 7 дней: <b>{st['active_week']}</b>",
            f"📖 Уроков пройдено: <b>{st['lessons']}</b>",
            f"🧠 Слов выучено всего: <b>{st['words']}</b>",
        ]
        if st["feedback_n"]:
            lines.append(f"⭐ Отзывов: <b>{st['feedback_n']}</b>, средняя оценка <b>{st['feedback_avg']:.1f}</b>")
        else:
            lines.append("⭐ Отзывов пока нет")
        return Screen("\n".join(lines))

    def feedbacks_screen(self, limit: int = 15) -> Screen:
        """Owner-only list: who left which rating/text, whether the text may be quoted; a button deletes a review."""
        rows = self.repo.recent_feedback(limit)
        if not rows:
            return Screen("Отзывов пока нет.")
        parts = ["📝 <b>Последние отзывы</b> (видно только вам)\n"]
        for r in rows:
            mark = "✅ можно цитировать без имени" if r["public_ok"] else "🔒 не для публикации"
            if r["text"] is None:
                mark = "только оценка"
            body = f"\n{e(r['text'])}" if r["text"] else ""
            parts.append(f"<b>№{r['id']}</b> · {r['rating']} ⭐ · {self._author(r['first_name'], r['username'])} · "
                         f"{r['created_at'][:10]} · {mark}{body}\n")
        parts.append("Чтобы удалить отзыв, нажми кнопку с его номером 👇")
        buttons = [Btn(f"🗑 №{r['id']}", f"fbd:{r['id']}") for r in rows]
        return Screen("\n".join(parts), [buttons[i:i + 3] for i in range(0, len(buttons), 3)])

    def handle_feedback_delete(self, user_id: int, feedback_id: int, confirmed: bool) -> Response:
        """Owner-only: delete one review (asks for confirmation first)."""
        if not self.is_admin(user_id):
            return Response(toast="Это действие доступно только владельцу бота.", toast_alert=True)
        if not confirmed:
            return Response(edit=Screen(f"Удалить отзыв №{feedback_id}? Это нельзя отменить.",
                                        [[Btn("🗑 Да, удалить", f"fbd:{feedback_id}:y"),
                                          Btn("Отмена", "fbd:0:y")]]))
        deleted = self.repo.delete_feedback(feedback_id) if feedback_id else False   # id 0 = «Отмена»: just the list
        screen = self.feedbacks_screen()
        if deleted:
            screen = Screen(f"🗑 Отзыв №{feedback_id} удалён.\n\n{screen.text}", screen.rows)
        return Response(edit=screen)
