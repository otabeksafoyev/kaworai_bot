"""Asosiy oqim: kanal posti → manba bot → tekshiruv → AI ma'lumot → tasdiq → Kaworai bazasi + qismlar."""
from __future__ import annotations

import asyncio
import io
import logging
import os
import time

from sqlalchemy import func, select
from telethon.errors import FloodWaitError

from data import config
from database.engine import AsyncSessionLocal
from database.models import Anime, Series
from utils.ai_anime import build_content_info
from utils.security import esc

from . import storage, targets
from .parsers import ENG_RE, clean_line, parse_post, same_title
from .postinfo import AI_TRUST, merge_info, post_info
from .scoring import breakdown_text, match_percent
from .runtime import rt
from .source import SourceBlocked, fetch_from_source, source_from_post
from .parsers import episode_no, total_eps, with_season

logger = logging.getLogger("userbot")

AUTO_CONFIRM = os.environ.get("USERBOT_AUTO_CONFIRM", "0") == "1"
# AI natijasida bo'sh bo'lsa qayta urinadigan asosiy maydonlar
REQUIRED = ("desc", "genres", "year")
FETCH_TIMEOUT = int(os.environ.get("UB_FETCH_TIMEOUT", "240"))     # manba bot bilan butun suhbat eng ko'pi bilan
POSTER_TIMEOUT = int(os.environ.get("UB_POSTER_TIMEOUT", "45"))    # poster yuklab olish
UPLOAD_TIMEOUT = int(os.environ.get("UB_UPLOAD_TIMEOUT", "900"))   # bitta nishonga yuklash
AI_STEP_TIMEOUT = {"_jikan_search": 12, "_anilist_search": 10, "_tmdb_facts": 10, "_gemini_enrich": 25, "_translate_uz": 12}
AI_TIMEOUT = int(os.environ.get("UB_AI_TIMEOUT", "60"))
AI_POLL = 8          # AI kutilayotganda hisobotdagi sekundlar necha soniyada yangilanadi
AI_GRACE = 30        # AI_TIMEOUT dan keyin yana shuncha kutib, baribir davom etamiz      # AI qidiruvi eng ko'pi bilan necha soniya
AI_ATTEMPTS = int(os.environ.get("UB_AI_ATTEMPTS", "1"))     # AI maydonlari bo'sh bo'lsa necha marta urinish


def _secret_channel(ctype: str) -> int:
    by = {
        "anime": getattr(config, "SECRET_ANIME_CHANNEL_ID", 0),
        "dorama": getattr(config, "SECRET_DORAMA_CHANNEL_ID", 0),
        "serial": getattr(config, "SECRET_SERIAL_CHANNEL_ID", 0),
        "movie": getattr(config, "SECRET_KINO_CHANNEL_ID", 0),
    }
    return by.get(ctype) or config.SECRET_CHANNEL_ID


def _missing(info: dict) -> list[str]:
    return [k for k in REQUIRED if not info.get(k)]


async def _bounded(aw, timeout: float):
    """Vaqt chegarasi: `wait_for` dan farqli, ichki vazifa bekor qilinishiga javob bermasa ham `timeout` da qaytadi."""
    task = asyncio.ensure_future(aw)
    try:
        done, _ = await asyncio.wait({task}, timeout=timeout)
    except asyncio.CancelledError:
        task.cancel()
        raise
    if not done:
        task.cancel()
        task.add_done_callback(lambda t: t.cancelled() or t.exception())   # "exception never retrieved" bo'lmasin
        raise asyncio.TimeoutError()
    return task.result()


_AI_PATCHED = False


def _instrument_ai() -> None:
    """Kaworai AI funksiyalariga (faqat shu jarayonda) log va qadam bo'yicha vaqt chegarasi qo'yadi:
    qaysi manba sekinligi logda ko'rinadi, bitta sekin manba butun qidiruvni cho'zib yubormaydi."""
    global _AI_PATCHED
    if _AI_PATCHED:
        return
    _AI_PATCHED = True
    try:
        from utils import ai_anime as A
    except Exception:
        logger.warning("ai_anime topilmadi — qadamlar o'ralmadi", exc_info=True)
        return

    def make(name: str, orig):
        async def wrapper(*a, **k):
            t = time.monotonic()
            logger.info("AI/%s boshlandi", name)
            try:
                r = await asyncio.wait_for(orig(*a, **k), AI_STEP_TIMEOUT[name])
            except asyncio.TimeoutError:
                logger.warning("AI/%s %ss ichida tugamadi — o'tkazib yuboryapman", name, AI_STEP_TIMEOUT[name])
                errs = next((x for x in a if isinstance(x, list)), None)
                if errs is not None:
                    errs.append(f"{name}: {AI_STEP_TIMEOUT[name]}s ichida javob bermadi")
                return ([], "vaqt tugadi") if name in ("_jikan_search", "_anilist_search") else None
            logger.info("AI/%s tugadi (%.1fs)", name, time.monotonic() - t)
            return r
        return wrapper

    for name in AI_STEP_TIMEOUT:
        if hasattr(A, name):
            setattr(A, name, make(name, getattr(A, name)))


def _ai_in_thread(english: str, ctype: str) -> dict:
    """AI qidiruvi alohida oqimda va o'z hodisalar siklida: ichida nima qotmasin, asosiy jarayonni bloklamaydi."""
    _instrument_ai()
    return asyncio.run(build_content_info(english, ctype))


async def _ai_info(english: str, ctype: str) -> dict:
    """AI ma'lumot yig'adi (qat'iy vaqt chegarasi bilan); asosiy maydonlar bo'sh bo'lsa AI_ATTEMPTS martagacha urinadi."""
    info: dict = {}
    loop = asyncio.get_running_loop()
    for attempt in range(1, max(1, AI_ATTEMPTS) + 1):
        t = time.monotonic()
        try:
            info = await _bounded(loop.run_in_executor(None, _ai_in_thread, english, ctype), AI_TIMEOUT)
            logger.info("AI tugadi (%.1fs): topildi=%s", time.monotonic() - t, bool(info.get("matched_title") or info.get("desc")))
        except asyncio.TimeoutError:
            logger.warning("AI qidiruvi %ss ichida tugamadi (%s)", AI_TIMEOUT, english)
            info = {"errors": [f"AI {AI_TIMEOUT}s ichida javob bermadi"]}
        except Exception:
            logger.exception("build_content_info xato")
            info = {}
        if not _missing(info):
            break
        logger.info("AI maydonlar bo'sh %s (urinish %s)", _missing(info), attempt)
        if attempt < AI_ATTEMPTS:
            await asyncio.sleep(2)
    return info


async def _timed_ai(english: str, ctype: str, timings: dict) -> dict:
    t = time.monotonic()
    try:
        return await _ai_info(english, ctype)
    finally:
        timings["AI"] = round(time.monotonic() - t)


async def _download_poster(client, msg) -> bytes | None:
    buf = io.BytesIO()
    await client.download_media(msg, file=buf)
    return buf.getvalue() or None


def _preview(title: str, english: str, ctype: str, info: dict, ep_count: int, code: str) -> str:
    def v(x):
        return esc(str(x)) if x not in (None, "", [], 0, 0.0) else "—"
    note = f"\n! {esc(info['note'])}" if info.get("note") else ""
    errs = f"\n! {esc('; '.join(info['errors']))}" if info.get("errors") else ""
    return (
        f"◈ <b>AI natijasi</b>  ({esc(' + '.join(info.get('sources') or ['—']))})\n"
        f"↗ Topilgan nom: {v(info.get('matched_title') or english)}{note}{errs}\n\n"
        f"✎ <b>{esc(title)}</b>  •  manba kodi: <code>{esc(code)}</code>\n"
        f"≡ Tur: {v(ctype)}\n"
        f"๏ Janr: {v(', '.join(info.get('genres') or []))}\n"
        f"# Teglar: {v(', '.join(info.get('tags') or []))}\n"
        f"☺ Mood: {v(', '.join(info.get('mood') or []))}\n"
        f"◎ Yil: {v(info.get('year'))}  •  ★ Reyting: {v(info.get('rating'))}\n"
        f"๏ Qismlar: <b>{ep_count}</b> (manba botdan)  •  ◷ {v(info.get('duration'))} daq\n"
        f"◈ Status: {v(info.get('status'))}\n\n"
        f"๏ {esc((info.get('desc') or '—')[:700])}\n\n"
        f"To'g'rimi?"
    )


async def _poster_file_id(poster: bytes) -> str | None:
    """Poster baytlarini Kaworai bot orqali yuborib file_id oladi (file_id bot'ga xos)."""
    from aiogram.types import BufferedInputFile
    try:
        m = await rt.kaworai_bot.send_photo(rt.admin_id, BufferedInputFile(poster, "poster.jpg"), disable_notification=True)
        fid = m.photo[-1].file_id
        try:
            await m.delete()
        except Exception:
            pass
        return fid
    except Exception:
        logger.warning("poster file_id olinmadi", exc_info=True)
        return None


async def _save_anime(title: str, ctype: str, info: dict, ep_count: int, poster_fid: str | None, poster: bytes | None) -> int:
    inline_url = None
    if poster and getattr(config, "IMGBB_API_KEY", ""):
        try:
            from utils.imgbb import upload_to_imgbb
            inline_url = await upload_to_imgbb(config.IMGBB_API_KEY, poster, name="poster")
        except Exception:
            logger.warning("ImgBB xato", exc_info=True)

    async with AsyncSessionLocal() as s:
        new_id = ((await s.execute(select(func.max(Anime.id)))).scalar() or 0) + 1
        s.add(Anime(
            id=new_id, title=title, content_type=ctype,
            description=info.get("desc") or None,
            genres=info.get("genres") or [], tags=info.get("tags") or [], mood=info.get("mood") or [],
            year=info.get("year") or None, rating=info.get("rating") or 0.0,
            episodes_count=ep_count, duration=info.get("duration") or None,
            status=info.get("status") or "ongoing",
            poster_file_id=poster_fid, inline_thumbnail_url=inline_url, season=1,
        ))
        await s.commit()
    return new_id


async def _upload_episodes(client, anime_id: int, ctype: str, episodes: dict) -> int:
    """Qismlarni maxfiy kanalga 'ID/Qism' caption bilan tashlaydi — Kaworai bot o'zi qabul qiladi.
    send_file(msg.media) — fayl qayta yuklanmaydi, Telegram serverida nusxalanadi."""
    chan = _secret_channel(ctype)
    sent = 0
    for n, m in episodes.items():
        for _ in range(3):
            try:
                await client.send_file(chan, m.media, caption=f"ID: {anime_id}\nQism: {n}")
                sent += 1
                break
            except FloodWaitError as e:
                if e.seconds > 20:
                    await rt.notify(f"◌ Telegram {e.seconds}s kutishni so'radi (qism {n}) — kutyapman...")
                await asyncio.sleep(e.seconds + 1)
            except Exception:
                logger.warning("qism %s yuborilmadi", n, exc_info=True)
                await asyncio.sleep(3)
        await asyncio.sleep(2)  # tartib saqlansin (bot navbat bilan qabul qiladi)
    return sent


RETRY_MIN = int(os.environ.get("UB_RETRY_MIN", "10"))     # majburiy obuna tugallanmasa — necha daqiqadan keyin qayta urinish
MAX_RETRY = int(os.environ.get("UB_MAX_RETRY", "6"))
EP_CHUNK = int(os.environ.get("UB_EP_CHUNK", "15"))               # ko'p qismli animeda manba botdan bir bosqichda nechta qism olinadi
MAX_CHUNKS = int(os.environ.get("UB_MAX_CHUNKS", "12"))           # bir urinishda eng ko'pi bilan nechta bosqich
FINISH_BUDGET = int(os.environ.get("UB_FINISH_BUDGET", "1000"))   # qolgan qismlarni olishga bir urinishda ketadigan eng ko'p soniya (POST_TIMEOUT dan kam bo'lsin)
GAP_MAX = int(os.environ.get("UB_GAP_MAX", "30"))                 # orada tushib qolgan qismlardan bir urinishda eng ko'pi bilan nechtasi olinadi
_PARTIAL: dict = {}      # (chat_id, post_id) -> qismlari to'liq qo'shilmagan post holati (keyingi urinishda davom ettirish uchun)
_GAP_TRIED: set = set()  # (nom, so'ralgan qismlar) — bir xil to'ldirishni qayta-qayta urinmaslik uchun


async def _noop(*a, **k) -> None:
    return None


async def _fetch(client, cfg: dict, code: str, msg, prog, only_after: int = 0, ep_limit: int = 0,
                 stats: dict | None = None, only_eps: set | None = None) -> tuple:
    """Manba bot bilan suhbat — vaqt chegarasi bilan (qotib qolsa SourceBlocked: keyinroq qayta uriniladi).
    ep_limit > 0 bo'lsa: shuncha qism olingach (yoki vaqt tugayapti) to'xtaydi va olinganini qaytaradi; stats["more"] — yana bor."""
    try:
        return await _bounded(
            fetch_from_source(client, cfg["source_bot"], code, post=msg, notify=rt.notify, progress=prog.step,
                              only_after=only_after, ep_limit=ep_limit, stats=stats, only_eps=only_eps,
                              soft_deadline=max(60, FETCH_TIMEOUT - 40) if ep_limit else 0),
            FETCH_TIMEOUT)
    except asyncio.TimeoutError:
        raise SourceBlocked(f"Manba bot {FETCH_TIMEOUT}s ichida tugamadi.\nOxirgi bosqich: {rt.stage or '—'}")


async def _retry_later(msg, cfg: dict, attempt: int, title: str, err) -> None:
    if attempt < MAX_RETRY:
        asyncio.get_running_loop().call_later(RETRY_MIN * 60, rt.queue.put_nowait, (msg, cfg, attempt + 1))
        return await rt.notify(f"! <b>{esc(title)}</b>:\n{esc(str(err))}\n◌ {RETRY_MIN} daqiqadan keyin qayta uriniladi ({attempt + 1}/{MAX_RETRY}).")
    return await rt.notify(f"✕ <b>{esc(title)}</b>: urinishlar tugadi — qo'shilmadi.\n{esc(str(err))}")


async def process_post(client, msg, cfg: dict, attempt: int = 0) -> None:
    bag: dict = {}
    prog = rt.progress()
    try:
        await _process_post(client, msg, cfg, attempt, bag, prog)
    finally:
        await prog.flush()
        rt.stage = None                                   # erta qaytilsa — fonda ishlayotgan AI/poster vazifalarini to'xtatamiz
        for t in bag.values():
            if not t.done():
                t.cancel()


async def _process_post(client, msg, cfg: dict, attempt: int, bag: dict, prog) -> None:
    if await storage.is_done(msg.chat_id, msg.id):
        logger.info("O'tkazildi (allaqachon qayta ishlangan): %s/%s", msg.chat_id, msg.id)
        return
    title, code, eng = parse_post(msg.message or "")
    if not (title and code):
        logger.info("O'tkazildi: nom/kod topilmadi (nom=%r, kod=%r) matn=%r", title, code, (msg.message or "")[:200])
        return  # anime posti emas
    post_title = title                              # postdagi nom (manba bot bilan solishtirish va AI qidiruvi uchun)
    title = with_season(title, msg.message)         # "Fasllar: 2" bo'lsa botdagi nom ham "<nom> 2 fasl"
    if cfg.get("mode") == "folder":                 # papka kanali: faqat bazadagi animening yetishmayotgan qismlari
        return await _process_folder_post(client, msg, cfg, attempt, prog, title, code)
    ctype = cfg.get("content_type", "anime")
    ep_total = total_eps(msg.message)              # postdagi "Qismlar: N" — kutilgan qismlar soni
    if attempt and (msg.chat_id, msg.id) in _PARTIAL:   # qismlari to'liq qo'shilmagan post: faqat qolganlarini olamiz
        return await _resume_partial(client, msg, cfg, attempt, prog)
    header = (f"Yangi post • № manba kodi: {code}" if attempt == 0
              else f"Qayta tekshiryapman ({attempt}/{MAX_RETRY}) • № manba kodi: {code}")
    await prog.begin(title, header)

    # Fonda bir vaqtda: AI qidiruvi (avtomatik rejimda) va poster yuklab olish — manba bot bilan parallel
    t0 = time.monotonic()
    timings: dict = {}
    tcfgs = await targets.load_targets()
    if tcfgs:
        bag["ai"] = asyncio.create_task(_timed_ai(eng or post_title, cfg.get("content_type", "anime"), timings))
    if msg.photo:
        bag["poster"] = asyncio.create_task(_download_poster(client, msg))

    # 1) manba bot
    ts0 = time.monotonic()
    stats: dict = {}
    try:
        info_text, episodes, debug = await _fetch(client, cfg, code, msg, prog, ep_limit=EP_CHUNK, stats=stats)
        timings["manba"] = round(time.monotonic() - ts0)
        await prog.step(f"✓ Manba bot: {len(episodes)} ta qism ({timings['manba']}s)")
    except SourceBlocked as e:
        return await _retry_later(msg, cfg, attempt, title, e)
    except Exception as e:
        return await rt.notify(f"✕ Manba bot bilan ishlashda xato: {esc(type(e).__name__)}")
    if not episodes:
        return await rt.notify(f"✕ Manba botdan qismlar topilmadi — qo'shilmadi.\n<code>{esc(debug[:700])}</code>")

    # 2) nom tekshiruvi (post nomi == manba bot nomi)
    if not same_title(post_title, info_text):
        return await rt.notify(
            f"✕ Nom mos kelmadi — qo'shilmadi.\nPost: <b>{esc(post_title)}</b>\nManba bot javobi:\n<code>{esc(info_text[:300])}</code>"
        )

    # 3) inglizcha nom
    if not eng:
        em = ENG_RE.search(info_text)
        eng = clean_line(em.group(1)) if em else None
    if not eng and await targets.load_targets():
        eng = post_title      # avtomatik rejimda admindan so'ramaymiz: AI post nomi bilan qidiradi (topilmasa foiz past chiqadi)
    if not eng:
        eng = await rt.ask_text(f"⌕ <b>{esc(title)}</b> uchun inglizcha nomni yuboring:")
        if not eng:
            return await rt.notify("✕ Inglizcha nom kelmadi — bekor qilindi.")

    poster = None
    if "poster" in bag:
        try:
            poster = await _bounded(bag["poster"], POSTER_TIMEOUT)
            await prog.step(f"✓ Poster yuklandi ({len(poster or b'') // 1024} KB)")
        except asyncio.TimeoutError:
            logger.warning("poster %ss ichida yuklanmadi — manba tugagach qayta urinaman", POSTER_TIMEOUT)
            await prog.step("◌ Poster qotib qoldi, qayta urinyapman...")
            try:
                poster = await _bounded(_download_poster(client, msg), POSTER_TIMEOUT)
                await prog.step(f"✓ Poster yuklandi ({len(poster or b'') // 1024} KB)", True)
            except Exception:
                logger.warning("poster ikkinchi urinishda ham yuklanmadi", exc_info=True)
                await prog.step("! Poster yuklanmadi — posterisiz davom etaman", True)
        except Exception:
            logger.warning("poster yuklanmadi", exc_info=True)
            await prog.step("! Poster yuklanmadi — posterisiz davom etaman")

    # Avtomatik rejim (/targets): bir nechta nishon bot, moslik foizi bo'yicha. Nishon yo'q bo'lsa — eski rejim.
    more = bool(stats.get("more")) or bool(ep_total and max(episodes) < ep_total)   # manbada yoki postda yana qism bor
    news_state: dict = {}                          # nima qo'shildi — e'lon hammasi tugagach bir marta chiqadi
    if tcfgs:
        ok_ts = await _process_multi(client, msg, tcfgs, title, code, eng, ctype, info_text, episodes, poster,
                                     ai_task=bag.get("ai"), timings=timings, t0=t0, prog=prog,
                                     ep_total=ep_total, final=not more, news_state=news_state)
        if ok_ts and more:
            await _finish_rest(client, msg, cfg, attempt, prog, title, code, ctype, ok_ts, ep_total, t0, news_state)
        elif ok_ts:
            try:
                await _fill_gaps(client, cfg, code, msg, prog, title, ctype, ok_ts)
            except Exception:
                logger.warning("[%s] tushib qolgan qismlarni to'ldirishda xato", title, exc_info=True)
        return

    # 4) AI ma'lumot + tasdiq (nom noto'g'ri bo'lsa "boshqa nom bilan" qayta urinadi)
    for _ in range(3):
        info = await _ai_info(eng, ctype)
        decision = "ok" if AUTO_CONFIRM and not _missing(info) else await rt.confirm(
            _preview(title, eng, ctype, info, len(episodes), code), poster)
        if decision == "ok":
            break
        if decision == "retry":
            new = await rt.ask_text("⌕ Yangi inglizcha nomni yuboring:")
            if not new:
                return await rt.notify("✕ Bekor qilindi.")
            eng = new
            continue
        return await rt.notify("✕ Bekor qilindi.")
    else:
        return await rt.notify("✕ Urinishlar tugadi — bekor qilindi.")

    # 5) takror tekshiruvi
    async with AsyncSessionLocal() as s:
        dup = (await s.execute(select(Anime.id).where(func.lower(Anime.title) == title.lower()))).first()
    if dup:
        return await rt.notify(f"! «{esc(title)}» botda allaqachon bor (ID {dup[0]}) — qo'shilmadi.")

    # 6) saqlash + qismlar
    poster_fid = await _poster_file_id(poster) if poster else None
    anime_id = await _save_anime(title, ctype, info, ep_total or len(episodes), poster_fid, poster)
    await rt.notify(f"✓ <b>{esc(title)}</b> qo'shildi!  № <code>{anime_id}</code>\n◌ {len(episodes)} ta qism yuklanyapti...")
    sent = await _upload_episodes(client, anime_id, ctype, episodes)
    if not more:
        await storage.mark_done(msg.chat_id, msg.id)

    async with AsyncSessionLocal() as s:
        saved = (await s.execute(select(func.count(Series.id)).where(Series.anime_id == anime_id))).scalar() or 0
    await rt.notify(f"✓ Tayyor: <b>{esc(title)}</b>\n๏ Yuborildi: {sent}/{len(episodes)}  •  Bazada: {saved}")
    if more:                                       # ko'p qismli anime: qolganini bo'laklab olamiz
        await _finish_rest(client, msg, cfg, attempt, prog, title, code, ctype,
                           [targets.make(dict(targets.DEFAULT_KAWORAI))], ep_total, t0, {}, announce=False)


# ═══════════ Avtomatik rejim: moslik foizi → mos nishon botlarga ═══════════
def _note_news(news_state: dict, t, aid: int, is_new: bool, eps, ctype: str) -> None:
    """E'lonni darrov yubormaymiz: nima qo'shilganini eslab qolamiz (bir necha bo'lakda qo'shilsa ham e'lon BIR marta chiqadi)."""
    st = news_state.setdefault(t.cfg["id"], {"aid": aid, "is_new": bool(is_new), "eps": set(), "ctype": ctype})
    st["eps"].update(eps)


async def _announce(ts: list, news_state: dict, ctype: str) -> dict:
    """Yig'ilgan e'lonlarni yuboradi: har bir kanalga bir marta (ikki bot bir xil kanalga yozmaydi).
    Kaworai birinchi. {nishon_id: yuborilgan kanallar soni}"""
    posted: set = set()
    out: dict = {}
    for t in sorted(ts, key=lambda x: x.kind != "kaworai"):
        st = news_state.get(t.cfg["id"])
        if not st or not st["eps"]:
            continue
        if not t.news_on:                              # /targets da bu botning e'loni o'chirilgan
            logger.info("[%s] e'lon o'chirilgan — yuborilmadi", t.name)
            continue
        try:
            out[t.cfg["id"]] = await t.news(st["aid"], st.get("ctype", ctype), sorted(st["eps"]), st["is_new"], posted)
        except Exception:
            logger.exception("news xato (%s)", t.name)
            out[t.cfg["id"]] = 0
    return out


async def _deliver(t, client, title: str, ctype: str, info: dict, episodes: dict, poster: bytes | None,
                   ep_total: int | None = None, news_state: dict | None = None) -> str:
    """Bitta nishonga: yangi anime yoki faqat yangi qismlar + news. Adminga qisqa natija qatori qaytaradi."""
    try:
        aid = await t.find_existing(title)
        if aid is None:
            is_new, new_eps = True, episodes
            aid = await t.create(title, ctype, info, ep_total or len(episodes), poster)
        else:
            is_new = False
            last = await t.max_episode(aid)
            new_eps = targets.new_episodes(episodes, last)
            if not new_eps:
                return f"= {esc(t.name)}: «{esc(title)}» bor (ID {aid}), yangi qism yo'q ({last}-qismgacha bor)"
        sent, saved = await _bounded(t.upload(client, aid, ctype, new_eps), UPLOAD_TIMEOUT)
        if saved <= 0:
            return f"! {esc(t.name)}: ID {aid} — qismlar qabul qilinmadi (yuborildi {sent}/{len(new_eps)}). Kanal/admin huquqini tekshiring."
        what = "yangi anime" if is_new else f"yangi qism: {targets.range_text(list(new_eps))}"
        if news_state is not None:                     # e'lon keyin, hammasi qo'shilgach, bir marta chiqadi
            _note_news(news_state, t, aid, is_new, new_eps, ctype)
            return f"✓ {esc(t.name)}: {what} • ID {aid} • qabul: {saved}/{len(new_eps)}"
        news = await t.news(aid, ctype, sorted(new_eps), is_new)
        return f"✓ {esc(t.name)}: {what} • ID {aid} • qabul: {saved}/{len(new_eps)} • news: {news} ta kanal"
    except Exception as e:
        logger.exception("nishon %s xato", t.name)
        return f"✕ {esc(t.name)}: xato ({esc(type(e).__name__)})"


async def _deliver_episodes(t, client, aid: int, ctype: str, new_eps: dict, news_state: dict | None = None) -> str:
    """Mavjud animega faqat yangi qismlar + "Yangi qism qo'shildi" e'loni (news_state berilsa — e'lon keyinga qoldiriladi)."""
    try:
        sent, saved = await _bounded(t.upload(client, aid, ctype, new_eps), UPLOAD_TIMEOUT)
        if saved <= 0:
            return f"! {esc(t.name)}: ID {aid} — qismlar qabul qilinmadi (yuborildi {sent}/{len(new_eps)}). Kanal/admin huquqini tekshiring."
        if news_state is not None:
            _note_news(news_state, t, aid, False, new_eps, ctype)
            sent_news = None
        else:
            sent_news = await t.news(aid, ctype, sorted(new_eps), False)
        return (f"✓ {esc(t.name)}: {targets.range_text(list(new_eps))} qo'shildi • ID {aid} • qabul: {saved}/{len(new_eps)}"
                + (f" • news: {sent_news} ta kanal" if sent_news is not None else ""))
    except Exception as e:
        logger.exception("nishon %s xato (papka)", t.name)
        return f"✕ {esc(t.name)}: xato ({esc(type(e).__name__)})"


async def _finish_episodes(client, msg, cfg: dict, title: str, code: str, ctype: str, ts: list, ep_total: int | None,
                           prog, started: float, news_state: dict) -> tuple[bool, str, bool]:
    """Ko'p qismli animeda qolgan qismlarni bo'laklab (EP_CHUNK tadan) oladi va qo'shadi.
    Har bosqich oldidan bazadagi oxirgi qism qayta o'qiladi, shuning uchun qabul qilinmay qolgan qismlar keyingi bosqichda
    qayta olinadi. (tugadimi, sabab, tezroq_qayta_urinsinmi) qaytaradi."""
    prev = None
    for rnd in range(1, MAX_CHUNKS + 1):
        found = []
        for t in ts:
            try:
                aid = await t.find_existing(title)
                if aid:
                    found.append((t, aid, await t.max_episode(aid)))
            except Exception:
                logger.warning("[%s] %s bazasini tekshirib bo'lmadi", title, t.name, exc_info=True)
        if not found:
            return False, "anime bazada topilmadi", False
        last = min(l for _, _, l in found)
        if ep_total and last >= ep_total:
            return True, "", False
        if prev is not None and last <= prev:
            return False, f"{last}-qismdan keyingi qismlar bazaga qabul qilinmadi", False
        if time.monotonic() - started > FINISH_BUDGET:
            return False, f"vaqt tugadi ({last}-qismgacha qo'shildi)", True
        prev = last
        await prog.step(f"◌ Davomi ({rnd}): {last}-qismdan keyingilarini olyapman" + (f" (jami {ep_total})" if ep_total else "") + "...")
        stats: dict = {}
        try:
            _, episodes, _ = await _fetch(client, cfg, code, msg, prog, only_after=last, ep_limit=EP_CHUNK, stats=stats)
        except SourceBlocked as e:
            return False, str(e).splitlines()[0], False
        except Exception as e:
            logger.exception("[%s] manba bot xato (qolgan qismlar)", title)
            return False, f"manba bot bilan xato ({type(e).__name__})", False
        if not episodes:
            if ep_total:
                return False, f"manba botda {last + 1}-qism va undan keyingilari hozircha yo'q", False
            return True, "", False
        jobs = []
        for t, aid, tlast in found:
            new_eps = targets.new_episodes(episodes, tlast)
            if new_eps:
                jobs.append(_deliver_episodes(t, client, aid, await t.content_type_of(aid), new_eps, news_state))
        results = list(await asyncio.gather(*jobs)) if jobs else []
        await rt.notify(f"◈ <b>{esc(title)}</b> — davomi ({rnd}): {min(episodes)}–{max(episodes)}-qismlar\n" + "\n".join(results))
        if not stats.get("more") and not (ep_total and max(episodes) < ep_total):
            return True, "", False
    return False, "bosqichlar chegarasiga yetdi", True


async def _announce_report(ts: list, news_state: dict, ctype: str, title: str) -> None:
    """Hamma qismlar qo'shilgach news kanallarga BIR marta e'lon chiqaradi va adminga qisqa hisobot beradi."""
    sent = await _announce(ts, news_state, ctype)
    if sent:
        by = {t.cfg["id"]: t.name for t in ts}
        await rt.notify(f"📣 <b>{esc(title)}</b> e'loni (bir marta): " + ", ".join(f"{esc(by.get(k, k))} — {n} ta kanal" for k, n in sent.items()))


# ── yarim qolgan postlarni bazada saqlash (Railway qayta ishga tushsa ham davom etadi) ──
def _partials_json() -> dict:
    return {f"{c}:{m}": {**st, "news": {k: {**v, "eps": sorted(v["eps"])} for k, v in st["news"].items()}}
            for (c, m), st in _PARTIAL.items()}


async def _save_partials() -> None:
    try:
        await storage.save_partials(_partials_json())
    except Exception:
        logger.warning("yarim qolgan postlar saqlanmadi", exc_info=True)


async def restore_partials(client) -> int:
    """Ishga tushganda bazadan yarim qolgan postlarni tiklaydi va qolgan qismlarini olishni navbatga qo'yadi."""
    n = 0
    for k, st in (await storage.load_partials()).items():
        try:
            chat_id, mid = (int(x) for x in k.split(":"))
            m = await client.get_messages(chat_id, ids=mid)
        except Exception:
            logger.warning("yarim qolgan post %s tiklanmadi", k, exc_info=True)
            continue
        if not m or not st.get("cfg"):
            continue
        news = {tid: {**v, "eps": set(v.get("eps") or [])} for tid, v in (st.get("news") or {}).items()}
        _PARTIAL[(chat_id, mid)] = {**st, "news": news}
        asyncio.get_running_loop().call_later(30 + 5 * n, rt.queue.put_nowait, (m, st["cfg"], max(1, int(st.get("attempt", 1)))))
        n += 1
    await _save_partials()
    if n:
        await rt.notify(f"◌ Ishga tushganda {n} ta yarim qolgan post topildi — qolgan qismlari olinadi.")
    return n


async def _set_totals(ts: list, title: str, ep_total: int | None) -> None:
    """Hammasi qo'shilgach anime kartasidagi jami qismlar sonini haqiqiy holatga keltiradi."""
    for t in ts:
        try:
            aid = await t.find_existing(title)
            if aid:
                await t.set_total(aid, max(ep_total or 0, await t.max_episode(aid)))
        except Exception:
            logger.warning("[%s] %s: jami qismlar yangilanmadi", title, t.name, exc_info=True)


async def _fill_gaps(client, cfg: dict, code: str, msg, prog, title: str, ctype: str, ts: list) -> int:
    """Bazada orada tushib qolgan qismlarni (masalan 6 yo'q, 7–15 bor) manba botdan BIR marta qayta oladi.
    Qo'shilgan qismlar soni qaytariladi. E'lon qilinmaydi (ular allaqachon e'lon qilingan oraliqda)."""
    found = []
    for t in ts:
        try:
            aid = await t.find_existing(title)
            have = await t.episode_numbers(aid) if aid else set()
        except Exception:
            logger.warning("[%s] %s: qismlar ro'yxati olinmadi", title, t.name, exc_info=True)
            continue
        miss = set(range(1, max(have) + 1)) - have if have else set()
        if miss:
            found.append((t, aid, miss))
    if not found:
        return 0
    wanted = set(sorted(set().union(*(m for _, _, m in found)))[:GAP_MAX])
    key = (title.lower(), tuple(sorted(wanted)))
    if key in _GAP_TRIED:
        return 0
    _GAP_TRIED.add(key)
    await prog.step(f"◌ Orada tushib qolgan qismlar: {targets.range_text(list(wanted))} — manba botdan olyapman...")
    try:
        _, episodes, _ = await _fetch(client, cfg, code, msg, prog, only_eps=wanted, ep_limit=max(EP_CHUNK, len(wanted)))
    except Exception as e:
        logger.warning("[%s] tushib qolgan qismlar olinmadi: %s", title, e)
        return 0
    if not episodes:
        await prog.step("! Manba botda tushib qolgan qismlar topilmadi")
        return 0
    jobs = []
    for t, aid, miss in found:
        eps = {n: m for n, m in episodes.items() if n in miss}
        if eps:
            jobs.append(_deliver_episodes(t, client, aid, await t.content_type_of(aid), eps, {}))
    results = list(await asyncio.gather(*jobs)) if jobs else []
    if results:
        await rt.notify(f"◈ <b>{esc(title)}</b> — tushib qolgan qismlar to'ldirildi:\n" + "\n".join(results))
    return sum(1 for r in results if r.startswith("✓"))


async def _finish_rest(client, msg, cfg: dict, attempt: int, prog, title: str, code: str, ctype: str, ts: list,
                       ep_total: int | None, started: float, news_state: dict, announce: bool = True) -> None:
    """Birinchi bo'lak qo'shilgach qolgan qismlarni oladi; tugamasa (obuna, vaqt, manba) keyinroq qayta uriniladi.
    News e'loni hamma qism qo'shilgandan keyin BIR marta chiqadi (urinishlar tugasa — borlari uchun)."""
    key = (msg.chat_id, msg.id)
    done, why, soon = await _finish_episodes(client, msg, cfg, title, code, ctype, ts, ep_total, prog, started, news_state)
    if done:
        try:
            await _fill_gaps(client, cfg, code, msg, prog, title, ctype, ts)
        except Exception:
            logger.warning("[%s] tushib qolgan qismlarni to'ldirishda xato", title, exc_info=True)
        await _set_totals(ts, title, ep_total)
        _PARTIAL.pop(key, None)
        await _save_partials()
        await storage.mark_done(msg.chat_id, msg.id)
        await rt.notify(f"✓ <b>{esc(title)}</b>: barcha qismlar qo'shildi.")
        if announce:
            await _announce_report(ts, news_state, ctype, title)
        return
    if attempt < MAX_RETRY:
        _PARTIAL[key] = {"title": title, "code": code, "ctype": ctype, "cfgs": [dict(t.cfg) for t in ts], "ep_total": ep_total,
                         "news": news_state, "announce": announce, "cfg": cfg, "attempt": attempt + 1}
        await _save_partials()
        wait = 60 if soon else RETRY_MIN * 60
        asyncio.get_running_loop().call_later(wait, rt.queue.put_nowait, (msg, cfg, attempt + 1))
        return await rt.notify(f"! <b>{esc(title)}</b>: qismlar to'liq emas — {esc(why)}\n"
                               f"◌ {max(1, wait // 60)} daqiqadan keyin qolganlari olinadi ({attempt + 1}/{MAX_RETRY}).\n"
                               + ("◌ News e'loni hamma qism qo'shilgach bir marta chiqadi." if announce else ""))
    _PARTIAL.pop(key, None)
    await _save_partials()
    await _set_totals(ts, title, ep_total)
    await rt.notify(f"✕ <b>{esc(title)}</b>: qolgan qismlar olinmadi — {esc(why)}\nBazada bor qismlar saqlanib qoldi.")
    if announce:
        await _announce_report(ts, news_state, ctype, title)


async def _resume_partial(client, msg, cfg: dict, attempt: int, prog) -> None:
    """Qayta urinish: anime va birinchi qismlar allaqachon qo'shilgan — faqat yetishmaganlarini olamiz."""
    st = _PARTIAL[(msg.chat_id, msg.id)]
    ts = [targets.make(c) for c in st["cfgs"]]
    await prog.begin(st["title"], f"Qolgan qismlar ({attempt}/{MAX_RETRY}) • № manba kodi: {st['code']}")
    await _finish_rest(client, msg, cfg, attempt, prog, st["title"], st["code"], st["ctype"], ts, st["ep_total"],
                       time.monotonic(), st["news"], st["announce"])


async def _process_folder_post(client, msg, cfg: dict, attempt: int, prog, title: str, code: str) -> None:
    """Papka kanalidagi post: postdagi tugmadan manba botga kiradi va Kaworai/Yumora bazasida BOR animening
    faqat YETISHMAYOTGAN qismlarini olib qo'shadi. Bazada yo'q anime yoki yangi qism bo'lmasa — jim o'tkazib yuboriladi."""
    src = source_from_post(msg)
    if not src:
        logger.info("[papka] %s: postda manba bot tugmasi yo'q — o'tkazildi", title)
        return
    bot, payload = src
    tcfgs = await targets.load_targets() or [dict(targets.DEFAULT_KAWORAI)]
    found = []
    for c in tcfgs:
        if not c.get("enabled", True):
            continue
        t = targets.make(c)
        try:
            aid = await t.find_existing(title)
            if aid:
                found.append((t, aid, await t.max_episode(aid)))
        except Exception:
            logger.warning("[papka] %s: %s bazasini tekshirib bo'lmadi", title, c.get("name"), exc_info=True)
    if not found:
        logger.info("[papka] %s: hech qaysi bot bazasida yo'q — o'tkazildi", title)
        return
    need_after = min(last for _, _, last in found)
    n_post = episode_no(msg.message or "")
    if n_post is not None and n_post <= need_after:
        logger.info("[papka] %s: %s-qism hammasida bor (oxirgisi %s) — o'tkazildi", title, n_post, need_after)
        return

    await prog.begin(title, f"Yangi qism rejimi ({cfg.get('title') or 'papka'}) • № manba kodi: {code}")
    await prog.step(f"◌ Bazada bor: {', '.join(t.name for t, _, _ in found)}; {need_after}-qismdan keyingilarini qidiryapman...")
    t0 = time.monotonic()
    try:
        info_text, episodes, debug = await _fetch(client, {"source_bot": "@" + bot}, code, msg, prog, only_after=need_after)
    except SourceBlocked as e:
        return await _retry_later(msg, cfg, attempt, title, e)
    except Exception as e:
        return await rt.notify(f"✕ Manba bot bilan ishlashda xato: {esc(type(e).__name__)}")
    if not episodes:
        logger.info("[papka] %s: manba botda %s-qismdan keyingi qism topilmadi", title, need_after)
        return await prog.step(f"= Manba botda {need_after}-qismdan keyingi qism yo'q — qo'shilmadi")
    await prog.step(f"✓ Manba bot: {len(episodes)} ta yangi qism ({round(time.monotonic() - t0)}s)")

    jobs, lines = [], []
    news_state: dict = {}
    for t, aid, last in found:
        new_eps = targets.new_episodes(episodes, last)
        if not new_eps:
            lines.append(f"= {esc(t.name)}: yangi qism yo'q ({last}-qismgacha bor)")
            continue
        jobs.append(_deliver_episodes(t, client, aid, await t.content_type_of(aid), new_eps, news_state))
    await prog.step("◌ Qo'shilyapti: " + ", ".join(t.name for t, _, _ in found))
    results = list(await asyncio.gather(*jobs)) if jobs else []
    if news_state:                                  # ikki bot bir xil kanalga ikki marta yozmasin
        sent = await _announce([t for t, _, _ in found], news_state, "anime")
        by = {t.cfg["id"]: t.name for t, _, _ in found}
        results.append("📣 e'lon: " + ", ".join(f"{esc(by.get(k, k))} — {n} ta kanal" for k, n in sent.items()))
    if any(r.startswith("✓") for r in results):
        await storage.mark_done(msg.chat_id, msg.id)
    await rt.notify(f"◈ <b>{esc(title)}</b> — yangi qism ({esc(cfg.get('title') or 'papka')}):\n" + "\n".join(results + lines)
                    + f"\n⏱ jami {round(time.monotonic() - t0)}s")


async def _process_multi(client, msg, tcfgs: list[dict], title: str, code: str, eng: str, ctype: str,
                         info_text: str, episodes: dict, poster: bytes | None,
                         ai_task=None, timings: dict | None = None, t0: float | None = None, prog=None,
                         ep_total: int | None = None, final: bool = True, news_state: dict | None = None) -> list | None:
    """Qo'shilgan (✓/=) bo'lsa — mos nishonlar ro'yxatini qaytaradi, aks holda None.
    final=False — manbada hali qism bor: post "bajarildi" deb belgilanmaydi."""
    step = prog.step if prog else _noop
    timings = timings if timings is not None else {}
    t0 = t0 if t0 is not None else time.monotonic()
    ts = [t for t in (targets.make(c) for c in tcfgs if c.get("enabled", True)) if t.accepts(ctype)]
    if not ts:
        return await rt.notify(f"✕ «{esc(title)}» ({esc(ctype)}) uchun yoqilgan nishon bot yo'q — qo'shilmadi.")

    # 0) Qaysi botda bu anime allaqachon bor: to'liq bo'lsa tegmaymiz, yetishmayotgan botga qo'shamiz
    kind: dict = {}
    skipped: list[str] = []
    for t in ts:
        k = ("missing", None, 0)
        try:
            aid = await t.find_existing(title)
            if aid is not None:
                last = await t.max_episode(aid)
                k = ("has_new" if (targets.new_episodes(episodes, last) or not final) else "complete", aid, last)
        except Exception:
            logger.warning("[%s] %s bazasini tekshirib bo'lmadi", title, t.name, exc_info=True)
        kind[t.cfg["id"]] = k
        if k[0] == "complete":
            skipped.append(f"= {esc(t.name)}: «{esc(title)}» allaqachon bor (ID {k[1]}, {k[2]}-qismgacha) — qayta qo'shilmadi")
    ts = [t for t in ts if kind[t.cfg["id"]][0] != "complete"]
    if not ts:
        if final:
            await storage.mark_done(msg.chat_id, msg.id)
        return await rt.notify(f"◈ <b>{esc(title)}</b> — hamma nishon botda allaqachon bor:\n" + "\n".join(skipped))
    need_create = [t for t in ts if kind[t.cfg["id"]][0] == "missing"]
    existing_ts = [t for t in ts if kind[t.cfg["id"]][0] == "has_new"]

    ai, info, pct, parts = {}, {}, None, {}
    ok_create: list = []
    lines = [f"◈ <b>{esc(title)}</b> — botda bor, faqat yangi qismlar qo'shiladi"]
    if need_create:
        await step("◌ AI natijasini kutyapman...")
        ai = {}
        try:
            if ai_task is not None:
                tw = time.monotonic()
                while not ai_task.done():
                    await asyncio.wait({ai_task}, timeout=AI_POLL)
                    if not ai_task.done():
                        if time.monotonic() - tw > AI_TIMEOUT + AI_GRACE:        # zaxira: AI vazifasi o'zi tugamasa ham kutib o'tirmaymiz
                            ai_task.cancel()
                            logger.error("AI vazifasi %ss dan keyin ham tugamadi — post ma'lumoti bilan davom etaman", AI_TIMEOUT + AI_GRACE)
                            break
                        await step(f"◌ AI natijasini kutyapman... {round(time.monotonic() - tw)}s", True)
                if ai_task.done() and not ai_task.cancelled():
                    ai = ai_task.result()
            else:
                ai = await _ai_info(eng, ctype)
        except Exception:
            logger.exception("AI xato")
        ai = ai or {}
        logger.info("[%s] AI natijasi olindi: topildi=%s", title, bool(ai.get("matched_title") or ai.get("desc") or ai.get("genres")))
        post = post_info(msg.message or "")
        ai_found = bool(ai.get("matched_title") or ai.get("desc") or ai.get("genres"))
        if ai_found:
            pct, parts = match_percent(title, eng, f"{msg.message or ''}\n{info_text}", ai)
        info = merge_info(ai, post, pct)
        logger.info("[%s] moslik=%s, nishonlar=%s", title, pct, [t.name for t in ts])
        names = ", ".join(t.name for t in need_create)
        if not any(info.get(k) for k in REQUIRED):
            lines = [f"✕ <b>{esc(title)}</b>: na AI, na postda ma'lumot (tavsif/janr/yil) topilmadi — yangi qo'shilmadi ({esc(names)})"]
        elif pct is None:                         # AI topmadi — postdagi ma'lumot bilan hamma nishonga qo'shamiz
            ok_create = list(need_create)
            lines = [f"◈ <b>{esc(title)}</b> — AI ma'lumot topmadi, postdagi ma'lumot ishlatiladi"]
        else:
            ok_create = [t for t in need_create if pct >= t.min_percent]
            lines = [f"◈ <b>{esc(title)}</b> — moslik <b>{pct}%</b>", f"≡ {esc(breakdown_text(parts))}"]
            if pct < AI_TRUST:
                lines.append("! AI boshqa asarni topgan ko'rinadi — postdagi ma'lumot ishlatiladi")
            lines += [f"✕ {esc(t.name)}: {pct}% < {t.min_percent}% — qo'shilmadi" for t in need_create if t not in ok_create]
        if existing_ts:
            lines.append("= Botda bor (faqat yangi qismlar): " + esc(", ".join(t.name for t in existing_ts)))
        if ai.get("note"):
            lines.append(f"! AI: {esc(ai['note'])}")
    ok_ts = [t for t in ts if t in ok_create or t in existing_ts]
    lines += skipped
    if not ok_ts:
        return await rt.notify("\n".join(lines))
    await rt.notify("\n".join(lines) + "\n◌ Qo'shilyapti...")
    await step("◌ Qo'shilyapti: " + ", ".join(t.name for t in ok_ts))

    td = time.monotonic()
    results = list(await asyncio.gather(*(_deliver(t, client, title, ctype, info, episodes, poster, ep_total, news_state) for t in ok_ts)))
    timings["yuklash"] = round(time.monotonic() - td)
    delivered = any(r.startswith(("✓", "=")) for r in results)
    if delivered and final:
        await storage.mark_done(msg.chat_id, msg.id)
    if news_state is not None:
        if final:                                   # qismlar bitta bo'lakda tugadi — e'lon hozir, har kanalga bir marta
            sent = await _announce(ok_ts, news_state, ctype)
            results = [r + (f" • news: {sent[t.cfg['id']]} ta kanal" if t.cfg["id"] in sent else "") for r, t in zip(results, ok_ts)]
        elif delivered:
            results.append("◌ News e'loni qolgan qismlar qo'shilgach bir marta chiqadi")
    spent = " • ".join(f"{k} {v}s" for k, v in timings.items())
    await rt.notify(f"◈ <b>{esc(title)}</b> — natija:\n" + "\n".join(results + skipped)
                    + f"\n⏱ jami {round(time.monotonic() - t0)}s ({spent})")
    return ok_ts if delivered else None
