"""
Хранение состояния пайплайна: что уже опубликовано (дедуп по id), очередь
рутинных новостей на ближайший дайджест, и недавние посты (для смысловой
проверки на дубли/апдейты между разными источниками).

Формат state/posted.json:
{
  "ids": ["<hash1>", "<hash2>", ...],   // последние MAX_STATE_IDS id
  "bootstrapped": true                   // false/отсутствует — значит,
                                          // это первый запуск и постить пока
                                          // ничего не надо, только запомнить
                                          // текущие заголовки
}
"""

import hashlib
import json
import os
from datetime import datetime, timedelta, timezone

from . import config


def compute_id(source_name: str, link: str) -> str:
    raw = f"{source_name}::{link}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def load_state() -> dict:
    if not os.path.exists(config.STATE_PATH):
        return {"ids": [], "bootstrapped": False}
    with open(config.STATE_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)
    data.setdefault("ids", [])
    data.setdefault("bootstrapped", False)
    return data


def save_state(state: dict) -> None:
    # обрезаем до последних MAX_STATE_IDS, чтобы файл не рос бесконечно
    state["ids"] = state["ids"][-config.MAX_STATE_IDS:]
    os.makedirs(os.path.dirname(config.STATE_PATH), exist_ok=True)
    with open(config.STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
        f.write("\n")


def filter_new_items(state: dict, items: list) -> list:
    """items — список dict с ключами source/title/link/summary.
    Возвращает только те, чей id ещё не встречался."""
    seen = set(state["ids"])
    new_items = []
    for item in items:
        item_id = compute_id(item["source"], item["link"])
        item["id"] = item_id
        if item_id not in seen:
            new_items.append(item)
            # 05.12.2026: одна статья может прийти из двух лент одного издания
            # (FT Global Economy и FT Chinese economy) в одном запуске.
            seen.add(item_id)
    return new_items


def mark_posted(state: dict, items: list) -> None:
    for item in items:
        item_id = item.get("id") or compute_id(item["source"], item["link"])
        state["ids"].append(item_id)


# --- Очередь рутинных новостей (для ближайшего дайджеста) --------------------
# Отдельный файл (не posted.json) — так дедуп по id и содержимое дайджеста не
# смешиваются, и очередь можно спокойно очистить, не трогая историю id.


def load_digest_queue() -> list:
    if not os.path.exists(config.DIGEST_QUEUE_PATH):
        return []
    with open(config.DIGEST_QUEUE_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def save_digest_queue(queue: list) -> None:
    os.makedirs(os.path.dirname(config.DIGEST_QUEUE_PATH), exist_ok=True)
    with open(config.DIGEST_QUEUE_PATH, "w", encoding="utf-8") as f:
        json.dump(queue, f, ensure_ascii=False, indent=2)
        f.write("\n")


def append_to_digest_queue(
    source: str, headline_ru: str, comment_ru: str, link: str,
    topic_tag: str | None = None, comment_digest_ru: str | None = None,
    importance: int | None = None,
    ru_relevance: int | None = None, story: str | None = None,
) -> None:
    # topic_tag — 30.09.2026, формат дайджеста (п.3, решение автора):
    # необязательный параметр с дефолтом None, чтобы старые вызовы (если
    # где-то остались) не падали; рендеринг в src/telegram_bot.py сам
    # подставляет безопасный эмодзи по умолчанию, если тега нет — сюда
    # заходит и случай "элемент был поставлен в очередь до этого деплоя,
    # в state/digest_queue.json у него нет этого ключа вообще".
    # comment_digest_ru/importance — 03.10.2026 (решение автора, см. llm.py
    # правила 4 и 12): та же логика "необязательно с дефолтом None" —
    # src/telegram_bot.py сам подставляет comment_ru целиком и importance=3,
    # если этих полей нет/пусто. deferred_count — НЕ параметр, всегда 0 для
    # новой записи: это счётчик того, сколько раз новость уже откладывалась
    # build_digest_message из-за переполнения дайджеста (см. его докстринг,
    # механизм "aging" против голодания низкоприоритетных новостей) —
    # увеличивается только там, никогда при первой постановке в очередь.
    queue = load_digest_queue()
    queue.append({
        "source": source,
        "headline_ru": headline_ru,
        "comment_ru": comment_ru,
        "link": link,
        "topic_tag": topic_tag,
        "comment_digest_ru": comment_digest_ru,
        "importance": importance,
        # 30.11.2026: связь с Россией (0-3, фильтр) — второй ключ сортировки
        # дайджеста; story — ключ истории для потолка DIGEST_MAX_PER_STORY
        "ru_relevance": ru_relevance,
        "story": story,
        "deferred_count": 0,
        # 25.10.2026: момент постановки в очередь — для срока жизни (см.
        # config.DIGEST_TTL_HOURS_*, src/digest_queue.py)
        "queued_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    })
    save_digest_queue(queue)


# --- Метаданные дайджеста (когда флашили в последний раз) --------------------
# Нужно, чтобы за один и тот же час (например, 12:00-12:59, за который пайплайн
# успеет отработать 3-4 раза) дайджест ушёл ровно один раз, а не при каждом
# запуске внутри этого часа.


def load_digest_meta() -> dict:
    if not os.path.exists(config.DIGEST_META_PATH):
        return {"last_flush_key": None}
    with open(config.DIGEST_META_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)
    data.setdefault("last_flush_key", None)
    return data


def save_digest_meta(meta: dict) -> None:
    os.makedirs(os.path.dirname(config.DIGEST_META_PATH), exist_ok=True)
    with open(config.DIGEST_META_PATH, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
        f.write("\n")


# --- Недавние посты (контекст для проверки на дубли/апдейты) -----------------
# Не только заголовок+ссылка, но и уже написанный комментарий — в нём уже
# сжаты ключевые факты (см. системный промпт llm.py), этого достаточно модели,
# чтобы понять, действительно ли новая новость добавляет что-то новое, или это
# то же самое, что уже публиковали (пусть и с другого источника).


def load_recent_posts() -> list:
    if not os.path.exists(config.RECENT_POSTS_PATH):
        return []
    with open(config.RECENT_POSTS_PATH, "r", encoding="utf-8") as f:
        posts = json.load(f)

    cutoff = datetime.now(timezone.utc) - timedelta(hours=config.RECENT_POSTS_MAX_AGE_HOURS)
    fresh = [p for p in posts if datetime.fromisoformat(p["posted_at"]) >= cutoff]
    return fresh[-config.RECENT_POSTS_MAX_COUNT:]


def save_recent_posts(posts: list) -> None:
    posts = posts[-config.RECENT_POSTS_MAX_COUNT:]
    os.makedirs(os.path.dirname(config.RECENT_POSTS_PATH), exist_ok=True)
    with open(config.RECENT_POSTS_PATH, "w", encoding="utf-8") as f:
        json.dump(posts, f, ensure_ascii=False, indent=2)
        f.write("\n")


def append_recent_post(posts: list, source: str, headline_ru: str, comment_ru: str,
                       urgency: str | None = None, story: str | None = None,
                       digest_check: dict | None = None, extra: dict | None = None) -> list:
    """Добавляет запись в переданный в память список (не перечитывает файл —
    вызывающий код сам ведёт posts в течение всего прогона, чтобы более ранние
    новости этого же запуска тоже участвовали в сравнении для более поздних)
    и сразу сохраняет на диск. Возвращает обновлённый список."""
    entry = {
        "source": source,
        "headline_ru": headline_ru,
        "comment_ru": comment_ru,
        "posted_at": datetime.now(timezone.utc).isoformat(),
    }
    # 14.11.2026: "breaking" / "routine" — чтобы считать, сколько отдельных
    # срочных постов уже вышло по одной истории (config.V1_BREAKING_MAX_PER_STORY_24H).
    if urgency:
        entry["urgency"] = urgency
    if story:
        entry["story"] = story
    # 05.12.2026: след проверки строки дайджеста (llm.verify_and_fix_digest_line)
    # — исход и, если строку правили, что было и что вышло. Журналы запусков
    # снаружи не читаются, а этот файл лежит в репозитории: по его истории
    # видно, как часто и насколько по делу срабатывает проверка.
    if digest_check:
        entry["digest_check"] = digest_check
    # 09.12.2026: прочие служебные поля (story_at — когда началась история;
    # flash — пост вышел «молнией»; breaking_demoted — почему срочная новость
    # не вышла отдельным постом). Пустые значения не пишем.
    for _k, _v in (extra or {}).items():
        if _v:
            entry[_k] = _v
    posts = posts + [entry]
    save_recent_posts(posts)
    return posts


def forget_recent_posts(dropped_items: list) -> int:
    """30.11.2026: новости, которые удалены из очереди дайджеста по сроку
    жизни и в канал не вышли, убираем из памяти «опубликованного» — иначе
    следующая заметка о том же событии отбрасывалась как дубль того, чего
    читатель не видел. Сопоставление — по источнику и русскому заголовку.
    Возвращает число удалённых записей."""
    keys = {(it.get("source"), it.get("headline_ru")) for it in dropped_items}
    if not keys:
        return 0
    posts = load_recent_posts()
    kept = [p for p in posts if (p.get("source"), p.get("headline_ru")) not in keys]
    if len(kept) != len(posts):
        save_recent_posts(kept)
    return len(posts) - len(kept)


# --- Журнал пограничных случаев дедупа (19.09.2026) ---------------------------
# См. config.DEDUP_ESCALATIONS_PATH. Копится каждый вызов llm.confirm_same_event
# из main.py — не влияет на публикацию, только для последующего ручного
# разбора точности этой проверки (scripts/review_escalations.py).


def load_dedup_escalations() -> list:
    if not os.path.exists(config.DEDUP_ESCALATIONS_PATH):
        return []
    with open(config.DEDUP_ESCALATIONS_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def save_dedup_escalations(entries: list) -> None:
    entries = entries[-config.DEDUP_ESCALATIONS_MAX_COUNT:]
    os.makedirs(os.path.dirname(config.DEDUP_ESCALATIONS_PATH), exist_ok=True)
    with open(config.DEDUP_ESCALATIONS_PATH, "w", encoding="utf-8") as f:
        json.dump(entries, f, ensure_ascii=False, indent=2)
        f.write("\n")


def append_dedup_escalation(
    jaccard: float,
    salient_overlap: int,
    same_event: bool | None,
    new_source: str,
    new_headline_ru: str,
    new_comment_ru: str,
    old_source: str,
    old_headline_ru: str,
    old_comment_ru: str,
) -> None:
    """Не возвращает список и не держит его в памяти между новостями одного
    прогона (в отличие от append_recent_post) — пограничные случаи редки, и
    внутри одного запуска почти никогда не бывает больше одного-двух, так что
    накладные расходы на перечитывание файла перед каждой записью не важны, а
    код проще."""
    entries = load_dedup_escalations()
    entries.append({
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "jaccard": round(jaccard, 3),
        "salient_overlap": salient_overlap,
        "same_event": same_event,
        "new_source": new_source,
        "new_headline_ru": new_headline_ru,
        "new_comment_ru": new_comment_ru,
        "old_source": old_source,
        "old_headline_ru": old_headline_ru,
        "old_comment_ru": old_comment_ru,
    })
    save_dedup_escalations(entries)
