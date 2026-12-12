"""Exercise generation. Every exercise is about ONE studied word; answer positions are shuffled."""
from __future__ import annotations

import random
import re
from html import escape as e
from typing import Any

EX_TYPES = ("translation", "ru_en", "cloze", "context", "definition", "sentence")


def blanked_example(word: dict) -> str | None:
    """The word's example sentence with the word replaced by ___ (only if the base form occurs exactly once)."""
    found = list(re.finditer(rf"\b{re.escape(word['word'])}\b", word["example"], flags=re.IGNORECASE))
    if len(found) != 1:
        return None
    m = found[0]
    return word["example"][:m.start()] + "___" + word["example"][m.end():]


def types_for(word: dict) -> tuple[str, ...]:
    """Exercise types that make sense for this word (definitions are skipped at A1, they are too hard)."""
    return tuple(t for t in EX_TYPES
                 if not (t == "sentence" and blanked_example(word) is None)
                 and not (t == "definition" and word["level"] == "A1"))


def _variant(options: list[str], variant: int | None, rng: random.Random) -> str:
    return options[(variant if variant is not None else rng.randrange(len(options))) % len(options)]


def build_exercise(word: dict, ex_type: str, rng: random.Random, variant: int | None = None) -> dict[str, Any]:
    """Return {'type','prompt','options','answer'(index)} — JSON-serialisable (stored in the DB)."""
    if ex_type == "translation":
        correct, pool = word["ru_short"], word["distractors_ru"]
        prompt = _variant([
            f"🔤 Что означает слово <b>{e(word['word'])}</b>?",
            f"🔤 Что означает слово <b>{e(word['word'])}</b> в таком предложении?\n\n<i>{e(word['example'])}</i>",
        ], variant, rng)
    elif ex_type == "ru_en":
        correct, pool = word["word"], word["distractors_en"]
        prompt = _variant([
            f"🇷🇺➡️🇬🇧 Как будет по-английски «<b>{e(word['ru_short'])}</b>»?",
            f"🇷🇺➡️🇬🇧 Как будет по-английски «<b>{e(word['ru_short'])}</b>»?\n\nНапример: <i>{e(word['example_ru'])}</i>",
        ], variant, rng)
    elif ex_type == "cloze":
        correct, pool = word["word"], word["distractors_en"]
        prompt = f"✏️ Вставь подходящее слово:\n\n<i>{e(_variant(word['clozes'], variant, rng))}</i>"
    elif ex_type == "context":
        correct, pool = word["word"], word["distractors_en"]
        prompt = f"🎯 Какое слово подходит к ситуации?\n\n<i>{e(_variant(word['contexts'], variant, rng))}</i>"
    elif ex_type == "definition":
        correct, pool = word["word"], word["distractors_en"]
        prompt = f"📖 Какое слово подходит к определению?\n\n<i>{e(word['definition'])}</i>"
    elif ex_type == "sentence":
        correct, pool = word["word"], word["distractors_en"]
        prompt = (f"🧩 Вставь пропущенное слово:\n\n<i>{e(blanked_example(word) or '')}</i>\n"
                  f"🇷🇺 <i>{e(word['example_ru'])}</i>")
    else:
        raise ValueError(f"unknown exercise type {ex_type!r}")

    options = [correct] + [d for d in dict.fromkeys(pool) if d != correct][:3]
    rng.shuffle(options)
    return {"type": ex_type, "prompt": prompt, "options": options, "answer": options.index(correct)}


def wrong_answer_text(word: dict, ex_type: str, chosen: str) -> str:
    """Short explanation after a wrong answer. It hints but does not give the answer away."""
    head = f"❌ «{e(chosen)}» — не подходит."
    if ex_type == "translation":
        hint = e(word["explanation"])
    elif ex_type == "ru_en":
        hint = f"Подсказка: нужно слово со значением <i>{e(word['definition'])}</i>"
    elif ex_type == "definition":
        hint = f"Подсказка: нужное слово переводится как «{e(word['ru_short'])}»."
    else:
        hint = f"Подсказка: пропущенное слово означает «{e(word['ru_short'])}»."
    return f"{head}\n{hint}\n\nПопробуй ещё раз 👇"


def choose_type(rng: random.Random, last_type: str | None, used: list[str], word: dict | None = None) -> str:
    """Pick an exercise type: not the one this word had last time, preferably not yet used in this run."""
    allowed = list(types_for(word)) if word else list(EX_TYPES)
    pool = [t for t in allowed if t != last_type] or allowed
    fresh = [t for t in pool if t not in used] or pool
    return rng.choice(fresh)
