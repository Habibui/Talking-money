"""
Точка входа пайплайна. Запускается каждые ~15 минут через внешний
Cloudflare Worker (workflow_dispatch), с резервным редким schedule: в самом
GitHub Actions (см. .github/workflows/publish.yml).

Логика:
1. Собрать свежие заголовки со всех источников.
2. Если это самый первый запуск (state пустой) — просто запомнить текущие
   заголовки как "уже виденные" и ничего не постить (иначе в канал сразу
   улетит вся история фидов).
3. Если сейчас "час флаша" (см. config.DIGEST_FLUSH_HOURS_MSK) и с прошлого
   раза накопилась очередь рутинных новостей — сначала отправить её одним
   дайджестом.
4. Для каждого нового (ещё не опубликованного) заголовка получить перевод +
   комментарий от Claude (модель заодно решает: подходит ли новость каналу,
   это дубль/апдейт уже известной истории или нет, и насколько она "громкая").
   Громкое публикуется сразу; рутина копится в очередь до ближайшего дайджеста.

Переменная окружения DRY_RUN=1 — прогон без реальной отправки в Telegram
(текст постов печатается в лог), удобно для проверки перед боевым запуском.
"""

import logging
import os
import sys
import time
from datetime import datetime, timezone

from src import config, dedup, llm, sources, state, telegram_bot, timeutil
from src import digest_queue as digest_queue_policy

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger(__name__)

DRY_RUN = os.environ.get("DRY_RUN", "") == "1"

SEND_DELAY_SECONDS = 3  # пауза между постами, чтобы не упереться в лимиты Telegram


def check_config() -> bool:
    missing = []
    if not config.TELEGRAM_BOT_TOKEN:
        missing.append("TELEGRAM_BOT_TOKEN")
    if not config.TELEGRAM_CHAT_ID:
        missing.append("TELEGRAM_CHAT_ID")
    if not config.ANTHROPIC_API_KEY:
        missing.append("ANTHROPIC_API_KEY")
    if missing:
        logger.error("Не заданы переменные окружения: %s", ", ".join(missing))
        return False
    return True


def maybe_flush_digest() -> None:
    """Если сейчас час из config.DIGEST_FLUSH_HOURS_MSK и в этот час ещё не
    флашили — отправляет накопленную очередь рутинных новостей одним
    дайджестом (если она не пуста), и в любом случае отмечает этот час как
    обработанный, чтобы не пытаться флашить повторно на каждом из нескольких
    запусков внутри одного и того же часа.

    03.10.2026, решение автора: дайджест теперь ВСЕГДА ровно одно сообщение
    (см. telegram_bot.build_digest_message, докстринг — там же разбор
    отклонённых вариантов, включая сортировку по importance с aging).
    Новости, которые не влезли в лимит Telegram, остаются в очереди и уходят
    со следующим флашем (с приоритетом выше, чем у свежих новостей), а не
    отдельным "продолжением" — поэтому ниже очередь не всегда очищается
    полностью."""
    current_hour = timeutil.hour_msk()
    flush_key = timeutil.flush_key_msk()
    is_flush_hour = current_hour in config.DIGEST_FLUSH_HOURS_MSK

    meta = state.load_digest_meta()
    if not is_flush_hour or meta.get("last_flush_key") == flush_key:
        return

    digest_queue = state.load_digest_queue()
    if digest_queue:
        # 25.10.2026: срок жизни + схлопывание повторов (src/digest_queue.py)
        # 30.11.2026: просроченное и не вышедшее убираем и из памяти
        # «опубликованного» (state.forget_recent_posts)
        _now = datetime.now(timezone.utc)
        _expired = [
            it for it in digest_queue
            if digest_queue_policy.is_expired(digest_queue_policy.stamp_queued_at(it, _now), _now)
        ]
        digest_queue, _prune_stats = digest_queue_policy.prune_queue(digest_queue)
        if _expired:
            forgotten = state.forget_recent_posts(_expired)
            logger.info("Из очереди по сроку жизни удалено %d новостей, из памяти постов — %d", len(_expired), forgotten)
        if not digest_queue:
            state.save_digest_queue([])
    if not digest_queue:
        # нечего слать, но час всё равно отмечаем — иначе следующий запуск
        # в этом же часе (через 15 минут) будет проверять это же условие снова
        meta["last_flush_key"] = flush_key
        state.save_digest_meta(meta)
        return

    # 19.11.2026: интро пишется только по тем новостям, что войдут в пост,
    # а не по всей очереди (см. telegram_bot.plan_digest).
    if config.DIGEST_INTRO_LLM:
        intro_ru = llm.summarize_digest(telegram_bot.plan_digest(digest_queue))
    else:
        intro_ru = timeutil.digest_label_msk()
    digest_message, leftover = telegram_bot.build_digest_message(digest_queue, intro_ru)
    sent_count = len(digest_queue) - len(leftover)

    if DRY_RUN:
        logger.info("[DRY_RUN] Дайджест (%d из %d новостей):\n%s\n", sent_count, len(digest_queue), digest_message)
        if leftover:
            logger.info(
                "[DRY_RUN] %d новостей не влезли в лимит сообщения — "
                "остаются в очереди до следующего дайджеста (если не истечёт "
                "срок жизни, см. src/digest_queue.py).", len(leftover),
            )
        state.save_digest_queue(leftover)
        meta["last_flush_key"] = flush_key
        state.save_digest_meta(meta)
        logger.info("[DRY_RUN] Дайджест 'отправлен'.")
        return

    silent = timeutil.is_night_msk()
    # disable_preview=True — 24.09.2026, см. docstring send_message: в
    # дайджесте несколько ссылок в одном сообщении, Telegram-превью
    # рендерится только для первой из них и вводит в заблуждение (будто
    # весь дайджест про одну новость).
    if telegram_bot.send_message(digest_message, silent=silent, disable_preview=True):
        state.save_digest_queue(leftover)
        meta["last_flush_key"] = flush_key
        state.save_digest_meta(meta)
        if leftover:
            logger.warning(
                "Дайджест отправлен (%d новостей), но %d наименее значимых "
                "не влезли в одно сообщение и перенесены на следующий "
                "дайджест (до истечения срока жизни) — если это происходит "
                "систематически (не в единичный 'горячий' день), см. "
                "telegram_bot.build_digest_message, докстринг, про "
                "возможные следующие шаги.",
                sent_count, len(leftover),
            )
        else:
            logger.info("Дайджест отправлен: %d новостей, уместились в одно сообщение.", sent_count)
    else:
        logger.warning(
            "Не удалось отправить дайджест — очередь и час флаша оставляем "
            "как есть, попробуем снова следующим запуском."
        )


def _queued_twin(post: dict | None) -> dict | None:
    """09.12.2026: запись очереди дайджеста, которая соответствует записи
    памяти постов (по источнику и русскому заголовку), если она ещё не вышла
    в канал. None — если запись уже опубликована или её нет."""
    if not post or post.get("urgency") == "breaking":
        return None
    key = (post.get("source"), post.get("headline_ru"))
    for it in state.load_digest_queue():
        if (it.get("source"), it.get("headline_ru")) == key:
            return it
    return None


def _supersedes_queued(translated: dict, old_post: dict, old_queued: dict) -> bool:
    """09.12.2026: новая новость сильнее записи, которая только ждёт дайджеста
    (см. config.V1_DEDUP_UPGRADE_QUEUED): выходит отдельным постом; либо фильтр
    счёл её срочной, а старую — нет; либо её важность выше."""
    if translated.get("urgency") == "breaking":
        return True
    if translated.get("breaking_demoted") and not old_post.get("breaking_demoted"):
        return True
    return (translated.get("importance") or 3) > (old_queued.get("importance") or 3)


def _drop_superseded(old: dict, recent_posts: list) -> list:
    """Убирает заменённую запись из очереди дайджеста и из памяти постов.
    Вызывается только после того, как новая новость реально вышла или встала
    в очередь. Возвращает обновлённый список памяти постов."""
    key = (old.get("source"), old.get("headline_ru"))
    queue = state.load_digest_queue()
    kept = [it for it in queue if (it.get("source"), it.get("headline_ru")) != key]
    if len(kept) != len(queue):
        state.save_digest_queue(kept)
    recent = [p for p in recent_posts if (p.get("source"), p.get("headline_ru")) != key]
    if len(recent) != len(recent_posts):
        state.save_recent_posts(recent)
    return recent


def _is_stale(item: dict) -> bool:
    """True, если у заметки есть дата публикации и она старше
    config.V1_MAX_ITEM_AGE_HOURS. Нет даты или она не читается — False."""
    published = item.get("published_at")
    if not published:
        return False
    try:
        dt = datetime.fromisoformat(published)
    except (TypeError, ValueError):
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    age_hours = (datetime.now(timezone.utc) - dt).total_seconds() / 3600
    return age_hours > config.V1_MAX_ITEM_AGE_HOURS


def main() -> int:
    # 26.09.2026, вечер — аварийный выключатель на момент запуска v2 (см.
    # config.V1_DISABLED и комментарий там же). Возвращаем 0 (не 1) —
    # это осознанный, штатный пропуск запуска, а не сбой: шаг "Уведомить о
    # сбое" в publish.yml не должен срабатывать на каждый час просто
    # потому, что v1 сознательно выключен.
    if config.V1_DISABLED:
        logger.info("V1_DISABLED=1 — v1 отключён (см. src/config.py), выходим без публикации")
        return 0

    if not DRY_RUN and not check_config():
        return 1

    st = state.load_state()
    logger.info("Загружено состояние: %d известных id, bootstrapped=%s", len(st["ids"]), st["bootstrapped"])

    logger.info("Забираем заголовки из источников: %s", ", ".join(s["name"] for s in config.sources_for("v1")))
    items = sources.fetch_all(pipeline="v1")
    logger.info("Всего получено %d заголовков из всех источников", len(items))

    if not st["bootstrapped"]:
        # первый запуск — не постим историю, просто запоминаем всё как виденное
        state.mark_posted(st, items)
        st["bootstrapped"] = True
        state.save_state(st)
        logger.info(
            "Первый запуск: запомнили %d заголовков без публикации. "
            "Со следующего запуска будут публиковаться только новые.",
            len(items),
        )
        return 0

    maybe_flush_digest()

    new_items = state.filter_new_items(st, items)
    logger.info("Новых (ещё не опубликованных) заголовков: %d", len(new_items))

    # 05.12.2026 — отсечка по возрасту. Новый источник при первом чтении отдаёт
    # до 10 заметок за прошлые дни; без отсечки вчерашняя новость могла выйти
    # в дайджесте или отдельным постом как свежая. Заметки без даты (лента её
    # не отдала) пропускаем дальше, как раньше.
    stale = [it for it in new_items if _is_stale(it)]
    if stale:
        state.mark_posted(st, stale)
        state.save_state(st)
        new_items = [it for it in new_items if not _is_stale(it)]
        logger.info(
            "Пропущено как устаревшие (старше %d ч): %d",
            config.V1_MAX_ITEM_AGE_HOURS, len(stale),
        )

    if not new_items:
        logger.info("Публиковать нечего.")
        return 0

    recent_posts = state.load_recent_posts()

    posted_count = 0
    skipped_duplicates = 0
    skipped_near_duplicates = 0
    translate_failures = 0
    rejected_by_verify = 0
    digest_check = {"ok": 0, "unchecked": 0, "fixed": 0, "headline": 0}
    for item in new_items:
        # пробуем прочитать саму статью (полный текст через trafilatura,
        # либо og:description как запасной вариант) — это даёт модели больше
        # материала для собственной выжимки, чем голый RSS/телеграм-summary;
        # если не получилось — работаем с тем summary, что уже есть, пайплайн
        # из-за этого не должен падать
        richer_lead = sources.fetch_article_lead(item["link"])
        if richer_lead:
            item["summary"] = richer_lead

        # логируем, что именно уходит модели на вход — иначе при подозрении
        # на выдумку факта нет способа проверить, что реально было в основе
        # перевода/комментария; урезаем до 500 символов, чтобы не раздувать
        # лог, но с указанием полной длины текста
        preview = item["summary"][:500]
        if len(item["summary"]) > 500:
            preview += "…"
        logger.info(
            "Вход для %s (%d символов): %s",
            item["source"],
            len(item["summary"]),
            preview,
        )

        translated = llm.translate_and_comment(item, recent_posts=recent_posts)
        if translated is None:
            logger.warning("Пропускаем (не удалось перевести): %s — %s", item["source"], item["title"])
            translate_failures += 1
            continue

        if translated.get("skip_reason"):
            # 14.11.2026: отброшено правилом пайплайна (например, источник не
            # отдал текст статьи, а важность ниже порога) — не «не по теме»
            logger.info("Пропускаем (%s): %s — %s", translated["skip_reason"], item["source"], item["title"])
            state.mark_posted(st, [item])
            state.save_state(st)
            continue

        if not translated.get("relevant", True):
            # не подходит по теме (лайфстайл/спорт-как-бизнес/политика без
            # экономической связки и т.п.) — считаем обработанным, чтобы не
            # пытаться снова, но в канал не публикуем
            logger.info("Пропускаем (не по теме канала): %s — %s", item["source"], item["title"])
            state.mark_posted(st, [item])
            state.save_state(st)
            continue

        story_status = translated.get("story_status", "new")
        if story_status == "duplicate":
            # та же история, что уже публиковали (с другого источника), и без
            # ничего нового по сути — не публикуем, но помечаем обработанным
            logger.info("Пропускаем (дубль уже опубликованной истории): %s — %s", item["source"], item["title"])
            state.mark_posted(st, [item])
            state.save_state(st)
            skipped_duplicates += 1
            continue

        # Модель уже сверяла эту новость со списком recent_posts и сама решила,
        # что это не дубль (иначе story_status был бы "duplicate" выше). Но
        # 16.09.2026 обнаружилось, что модель систематически пропускает именно
        # дубли между СВЕЖИМИ заметками об одном и том же событии — типично от
        # одного источника-агрегатора с разницей в секунды-минуты (решение +
        # реакция рынка + прогноз, всё про одно и то же) — и каждая уходила с
        # story_status="new", раздувая дайджест копиями (см.
        # claude/pipeline-v1-setup.md, инцидент 16.09.2026). Поэтому —
        # независимая от LLM подстраховка на простом текстовом сходстве (см.
        # src/dedup.py), применяется КО ВСЕМ новостям, а не только к
        # "breaking", как было раньше (раньше здесь было только мягкое
        # понижение breaking → routine — этого оказалось недостаточно, т.к.
        # подавляющее большинство обнаруженных 16.09 дублей изначально шли
        # как "routine", и та версия фильтра их вообще не проверяла). При
        # срабатывании обрабатываем точно так же, как LLM-дубль выше — не
        # публикуем и не копим в дайджест.
        is_near_dup, dup_score, dup_match = dedup.is_near_duplicate(
            translated["headline_ru"], translated["comment_ru"], recent_posts
        )

        # 18.09.2026: "определённые" дубли (условия 1/2 в dedup.py) решаются
        # формулой прямо выше. Но есть отдельный пограничный случай (условие
        # 3 — 2+ общих значимых токена при слабом остальном сходстве текста),
        # для которого доказано (см. claude/pipeline-v1-setup.md, инцидент
        # 18.09.2026), что формула/порог принципиально не могут отличить
        # настоящий дубль (например, три источника про один и тот же хайк
        # ставки Банка Японии) от случайного совпадения фоновых слов
        # (например, "ФРС"+"нефть $100" у двух не связанных новостей). Такие
        # случаи не решаем формулой — отдаём на решение той же модели, что и
        # переводит новости, но отдельным узким вопросом (см.
        # llm.confirm_same_event) вместо ещё одного порога.
        if not is_near_dup:
            ambiguous_candidates = dedup.find_ambiguous_match(
                translated["headline_ru"], translated["comment_ru"], recent_posts
            )
            # 23.09.2026: кандидатов может быть НЕСКОЛЬКО в одном окне
            # recent_posts — инцидент с доходностью гособлигаций >5%
            # (CNBC/Investing.com) показал, что старая версия
            # find_ambiguous_match отдавала только ОДНОГО кандидата с
            # максимальным jaccard, и настоящий дубль иногда оказывается не
            # им (см. claude/pipeline-v1-setup.md). Проверяем по очереди, по
            # убыванию jaccard, и останавливаемся на первом same_event=True —
            # на практике кандидат почти всегда один, так что лишних вызовов
            # модели это почти никогда не добавляет.
            new_text = f"{translated['headline_ru']} {translated['comment_ru']}"
            for amb_jaccard, amb_salient, amb_match in ambiguous_candidates:
                old_text = f"{amb_match.get('headline_ru', '')} {amb_match.get('comment_ru', '')}"
                same_event = llm.confirm_same_event(new_text, old_text)
                logger.info(
                    "Пограничный случай дедупа (jaccard=%.2f, значимых токенов=%d) "
                    "с [%s] %r — точечная проверка модели вернула %r: %s — %s",
                    amb_jaccard, amb_salient, amb_match["source"], amb_match["headline_ru"],
                    same_event, item["source"], item["title"],
                )
                # 19.09.2026: тот же случай — отдельной записью в постоянный
                # журнал (state/dedup_escalations.json), а не только в лог
                # запуска — логи GitHub Actions хранятся ограниченное время и
                # искать по многим запускам вручную неудобно; журнал
                # переживает запуски и разбирается одним скриптом (см.
                # scripts/review_escalations.py). Не влияет на публикацию —
                # чисто накопление данных для будущей оценки точности
                # confirm_same_event на практике.
                state.append_dedup_escalation(
                    jaccard=amb_jaccard,
                    salient_overlap=amb_salient,
                    same_event=same_event,
                    new_source=item["source"],
                    new_headline_ru=translated["headline_ru"],
                    new_comment_ru=translated["comment_ru"],
                    old_source=amb_match["source"],
                    old_headline_ru=amb_match["headline_ru"],
                    old_comment_ru=amb_match.get("comment_ru", ""),
                )
                if same_event:
                    is_near_dup, dup_score, dup_match = True, amb_jaccard, amb_match
                    break
                # same_event is False или None (сбой проверки) — переходим к
                # следующему кандидату (если есть); см. docstring
                # confirm_same_event, почему сбой одной проверки не должен
                # блокировать публикацию.

        # 09.12.2026: повтор записи, которая только ждёт дайджеста, не
        # отбрасываем, если новая новость сильнее, — она займёт место старой
        # (см. config.V1_DEDUP_UPGRADE_QUEUED). Старая убирается позже, когда
        # новая реально вышла или встала в очередь.
        superseded = None
        if is_near_dup and config.V1_DEDUP_UPGRADE_QUEUED:
            _old_queued = _queued_twin(dup_match)
            if _old_queued is not None and _supersedes_queued(translated, dup_match, _old_queued):
                logger.info(
                    "Повтор записи из очереди дайджеста [%s] %r, но новая сильнее — заменит её: %s — %s",
                    dup_match["source"], dup_match["headline_ru"], item["source"], item["title"],
                )
                superseded = _old_queued
                is_near_dup = False

        if is_near_dup:
            logger.warning(
                "Пропускаем (текстовое сходство %.2f с уже опубликованным "
                "[%s] %r, story_status от модели был %r): %s — %s",
                dup_score, dup_match["source"], dup_match["headline_ru"],
                story_status, item["source"], item["title"],
            )
            state.mark_posted(st, [item])
            state.save_state(st)
            skipped_near_duplicates += 1
            continue

        urgency = translated.get("urgency", "routine")

        # 14.11.2026: срочный пост перед публикацией проверяется на
        # противоречия с источником (см. llm.verify_and_fix; разбор поста про
        # Хуанга от 13.11 — заголовок «он уходит», комментарий «остаётся
        # главой»). Стоит ПОСЛЕ проверок на дубли (не тратить вызов на то, что
        # не выйдет) и ДО правки сокращений (текст может быть переписан).
        # 09.12.2026: «молния» (источник отдал только заголовок) — публикуется
        # одна строка, поэтому сверяется именно она, а не полный пост.
        # Отдельным постом молния выходит, только если строка прошла сверку
        # или была точечно исправлена; если сверка не отработала или годного
        # исправления нет — новость идёт в дайджест, как раньше.
        is_flash = urgency == "breaking" and bool(translated.get("flash"))
        if is_flash:
            _flash_check = llm.verify_and_fix_digest_line(item, translated)
            if _flash_check not in ("ok", "fixed"):
                logger.info(
                    "Молния не прошла сверку с источником (%s) — в дайджест: %s — %s",
                    _flash_check, item["source"], item["title"],
                )
                urgency = "routine"
                translated["urgency"] = "routine"
                translated["breaking_demoted"] = "flash_unverified" if _flash_check == "unchecked" else "flash_rejected"
                is_flash = False
            digest_check[_flash_check] += 1
            translated["_line_checked"] = True
        elif urgency == "breaking" and config.V1_VERIFY_BREAKING:
            if not llm.verify_and_fix(item, translated):
                logger.warning(
                    "Пропускаем (пост дважды не прошёл проверку фактов): %s — %s",
                    item["source"], item["title"],
                )
                state.mark_posted(st, [item])
                state.save_state(st)
                rejected_by_verify += 1
                continue

        # 23.09.2026: страховка после перевода — усиление SYSTEM_PROMPT
        # (коммит 6746f7d, 22.09.2026) само по себе не удержало модель от
        # того, чтобы иногда оставлять известные сокращения как есть (BofA,
        # OECD и т.п.), причём проблема повторилась уже на следующий день
        # после деплоя фикса, не из старой очереди (см.
        # claude/pipeline-v1-setup.md, инцидент 22-23.09.2026). Проверяем
        # ТОЛЬКО тексты, которые реально дойдут до публикации (после проверок
        # на дубли выше) — основной объём текстов вообще не содержит
        # известных сокращений и лишнего вызова не получает.
        found_abbrevs = llm.find_known_abbreviations(
            translated["headline_ru"], translated["comment_ru"]
        )
        if found_abbrevs:
            fixed = llm.fix_abbreviations(
                translated["headline_ru"], translated["comment_ru"], found_abbrevs
            )
            if fixed:
                translated["headline_ru"], translated["comment_ru"] = fixed
                logger.info(
                    "Заменены сокращения (%s): %s — %s",
                    ", ".join(found_abbrevs), item["source"], item["title"],
                )
            else:
                # сбой точечной правки — публикуем оригинал с сокращением как
                # есть, не блокируем публикацию из-за необязательного шага
                logger.warning(
                    "Не удалось точечно поправить сокращения (%s), публикуем "
                    "как есть: %s — %s",
                    ", ".join(found_abbrevs), item["source"], item["title"],
                )

        if urgency == "breaking":
            if is_flash:
                text = telegram_bot.build_flash_message(item, translated)
            else:
                text = telegram_bot.build_message(item, translated)

            if DRY_RUN:
                logger.info("[DRY_RUN] Пост из %s:\n%s\n", item["source"], text)
                ok = True
            else:
                # 03.10.2026, решение автора: превью ссылки у одиночных
                # "громких" постов вернули как было (01.10.2026 было
                # disable_preview=True и здесь тоже — см.
                # telegram_bot.send_message, docstring, причина отключения
                # у дайджеста сюда никогда не относилась, у одиночного поста
                # всего одна ссылка).
                ok = telegram_bot.send_message(text, silent=timeutil.is_night_msk())

            if ok:
                state.mark_posted(st, [item])
                state.save_state(st)  # сохраняем сразу, чтобы при сбое не задвоить пост
                if superseded:
                    recent_posts = _drop_superseded(superseded, recent_posts)
                recent_posts = state.append_recent_post(
                    recent_posts, item["source"], translated["headline_ru"], translated["comment_ru"],
                    urgency="breaking",
                    story=translated.get("story_key") or translated["headline_ru"],
                    digest_check=translated.get("_digest_check") if is_flash else None,
                    extra={
                        "story_at": translated.get("story_at"), "flash": is_flash,
                        "replaced": (superseded or {}).get("headline_ru"),
                    },
                )
                posted_count += 1
                # story_status пишем в лог явно (не только для "duplicate", как
                # раньше) — иначе при подозрении на дубль между источниками
                # (модель сочла его не дублем, а "new"/"update") нет способа
                # проверить постфактум, что именно вернула модель и было ли у
                # неё вообще на входе достаточно recent_posts для сравнения.
                logger.info(
                    "Опубликовано (breaking, story_status=%s, recent_posts=%d): %s — %s",
                    story_status, len(recent_posts) - 1, item["source"], item["title"],
                )
                if not DRY_RUN:
                    time.sleep(SEND_DELAY_SECONDS)
            else:
                logger.warning("Пропускаем (не удалось отправить в Telegram): %s — %s", item["source"], item["title"])
            continue

        # routine — не публикуем сразу, копим в очередь дайджеста. Порядок —
        # сначала очередь и recent_posts, потом отметка "опубликовано" в
        # основном state: если пайплайн упадёт между этими шагами, лучше
        # повторно обработать заголовок (дубль в очереди не страшнее дубля
        # поста), чем молча потерять уже переведённую новость.
        # 05.12.2026: строка дайджеста сверяется с источником (см.
        # llm.verify_and_fix_digest_line). Новость при этом не теряется:
        # строка либо проходит, либо правится, либо заменяется заголовком.
        if config.V1_VERIFY_DIGEST and not translated.get("_line_checked"):
            digest_check[llm.verify_and_fix_digest_line(item, translated)] += 1
        if superseded:
            recent_posts = _drop_superseded(superseded, recent_posts)
        state.append_to_digest_queue(
            item["source"], translated["headline_ru"], translated["comment_ru"], item["link"],
            topic_tag=translated.get("topic_tag"),
            comment_digest_ru=translated.get("comment_digest_ru"),
            importance=translated.get("importance"),
            ru_relevance=translated.get("ru_relevance"),
            story=translated.get("story_key") or translated["headline_ru"],
        )
        recent_posts = state.append_recent_post(
            recent_posts, item["source"], translated["headline_ru"], translated["comment_ru"],
            urgency="routine",
            story=translated.get("story_key") or translated["headline_ru"],
            digest_check=translated.get("_digest_check"),
            extra={
                "story_at": translated.get("story_at"),
                "breaking_demoted": translated.get("breaking_demoted"),
                "replaced": (superseded or {}).get("headline_ru"),
            },
        )
        state.mark_posted(st, [item])
        state.save_state(st)
        posted_count += 1
        logger.info(
            "В очередь дайджеста (story_status=%s, recent_posts=%d): %s — %s",
            story_status, len(recent_posts) - 1, item["source"], item["title"],
        )

    if config.V1_VERIFY_DIGEST and any(digest_check.values()):
        logger.info(
            "Проверка строк дайджеста: прошло %d, исправлено %d, заменено "
            "заголовком %d, без проверки %d.",
            digest_check["ok"], digest_check["fixed"], digest_check["headline"], digest_check["unchecked"],
        )
    logger.info(
        "Готово. Обработано постов: %d из %d новых (пропущено дублей по мнению "
        "модели: %d, пропущено по текстовому сходству: %d).",
        posted_count, len(new_items), skipped_duplicates, skipped_near_duplicates,
    )

    if translate_failures > 0 and translate_failures == len(new_items):
        # ни одна новость не перевелась — это не "модели не повезло на одном
        # заголовке", а похоже на системный сбой (например, не оплачен/истёк
        # ключ Anthropic). Сам перевод ошибку проглатывает и возвращает None,
        # поэтому явно проваливаем запуск, чтобы сработало уведомление о
        # сбое (см. .github/workflows/publish.yml, шаг "Уведомить о сбое") —
        # иначе публикации молча прекратятся, а мы об этом не узнаем.
        logger.error(
            "Все %d новых заголовков не удалось перевести — похоже на системный сбой "
            "(например, не оплачен/истёк ключ Anthropic), а не на единичную ошибку.",
            translate_failures,
        )
        return 1

    # 14.11.2026: тихая остановка публикаций. Проверка выше срабатывает,
    # только если не перевелись ВСЕ новые заголовки. Но если сломался только
    # автор (например, недоступна его модель), а фильтр работает и часть
    # новостей отсеивает как «не по теме», запуск считался успешным, хотя в
    # канал не уходило ничего. Считаем запуски подряд, где сбои были, а
    # текстов не написано ни одного; на третьем — падаем с уведомлением и
    # потом напоминаем раз в ~4 часа, пока не починится.
    meta = state.load_digest_meta()
    streak = int(meta.get("writer_fail_streak") or 0)
    if translate_failures > 0 and posted_count == 0:
        streak += 1
    elif posted_count > 0:
        streak = 0
    if streak != int(meta.get("writer_fail_streak") or 0):
        meta["writer_fail_streak"] = streak
        state.save_digest_meta(meta)
    if translate_failures > 0 and posted_count == 0 and (
        streak == config.V1_WRITER_FAIL_STREAK_ALERT
        or (streak > config.V1_WRITER_FAIL_STREAK_ALERT and streak % 16 == 0)
    ):
        logger.error(
            "Уже %d запусков подряд новости не удаётся написать (сбоев в этом "
            "запуске: %d, написано: 0) — публикации фактически стоят. Проверь "
            "баланс и доступность моделей Anthropic (особенно модель автора, "
            "config.LLM_MODEL_WRITER).", streak, translate_failures,
        )
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
