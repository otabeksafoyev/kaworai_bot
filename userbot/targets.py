"""Nishon botlar. Har bir nishon o'z qoidasi bo'yicha: bor-yo'qligini tekshiradi, yangi anime yoki
faqat yangi qismlarni qo'shadi va tegishli news kanallarga e'lon yuboradi.

  KaworaiTarget — Kaworai bazasi + maxfiy kanal ("ID/Qism"), news: tur bo'yicha guruh (Anime/Dorama/Serial/Kino)
  YumoraTarget  — Yumora bazasi (asyncpg) + yuklash kanali ("id/qism"), faqat anime, news: barcha news kanallar
"""
from __future__ import annotations

import asyncio
import html
import logging
import os
import re

from telethon.errors import FloodWaitError

from . import storage
from .parsers import title_token
from .runtime import rt

logger = logging.getLogger("userbot")

YUMORA_GAP = float(os.environ.get("UB_YUMORA_GAP", "0.4"))   # Yumora qismni raqami bilan yozadi (poyga yo'q) — tez yuborsa bo'ladi

DEFAULT_KAWORAI = {"id": "kaworai", "kind": "kaworai", "name": "Kaworai", "min_percent": 70, "enabled": True}


def norm_title(t: str) -> str:
    """Nomlarni solishtirish uchun: kichik harf, yil/qavs, belgilar va ortiqcha bo'shliqlarsiz."""
    t = re.sub(r"[\(\[]\s*(?:19|20)\d{2}\s*[\)\]]", " ", (t or "").lower())
    t = re.sub(r"[ʻ’‘`']", "", t)                       # tutuq belgisi yo'qoladi: "O'lgan" == "Olgan"
    t = re.sub(r"[^\w\s]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def range_text(eps: list[int]) -> str:
    eps = sorted(eps)
    if len(eps) == 1:
        return f"{eps[0]}-qism"
    if eps == list(range(eps[0], eps[-1] + 1)):
        return f"{eps[0]}–{eps[-1]}-qismlar"
    return ", ".join(map(str, eps)) + "-qismlar"


def new_episodes(episodes: dict, last: int) -> dict:
    """Manbadagi qismlardan faqat bazadagi oxirgisidan keyingilari."""
    return {n: m for n, m in episodes.items() if n > last}


async def _send_file_retry(client, chan: int, media, caption: str) -> bool:
    for _ in range(3):
        try:
            await client.send_file(chan, media, caption=caption)
            return True
        except FloodWaitError as e:
            if e.seconds > 20:
                await rt.notify(f"◌ Telegram {e.seconds}s kutishni so'radi (yuklash kanali) — kutyapman...")
            await asyncio.sleep(e.seconds + 1)
        except Exception:
            logger.warning("yuborilmadi: %s", caption.replace("\n", " | "), exc_info=True)
            await asyncio.sleep(3)
    return False


class Target:
    kind = ""

    def __init__(self, cfg: dict):
        self.cfg = cfg

    @property
    def name(self) -> str:
        return self.cfg.get("name") or self.kind

    @property
    def min_percent(self) -> int:
        return int(self.cfg.get("min_percent", 70))

    def accepts(self, ctype: str) -> bool:
        return True

    async def find_existing(self, title: str) -> int | None:
        raise NotImplementedError

    async def max_episode(self, aid: int) -> int:
        raise NotImplementedError

    async def episode_numbers(self, aid: int) -> set[int]:
        """Bazada bor qism raqamlari (orada tushib qolganlarini topish uchun)."""
        raise NotImplementedError

    async def set_total(self, aid: int, n: int) -> None:
        """Anime kartasidagi jami qismlar sonini yangilaydi (kerak bo'lmasa — hech narsa qilmaydi)."""
        return None

    @property
    def news_on(self) -> bool:
        return bool(self.cfg.get("news", True))          # /targets da e'lonni o'chirish mumkin

    async def create(self, title: str, ctype: str, info: dict, ep_count: int, poster: bytes | None) -> int:
        raise NotImplementedError

    async def upload(self, client, aid: int, ctype: str, episodes: dict) -> tuple[int, int]:
        """(yuborildi, bazada paydo bo'ldi)"""
        raise NotImplementedError

    async def news(self, aid: int, ctype: str, eps: list[int], is_new: bool, skip: set | None = None) -> int:
        """skip — oldin boshqa nishon e'lon qilgan kanal ID lari: ularga qayta yuborilmaydi (va yuborilganlari shu yerga qo'shiladi)."""
        raise NotImplementedError


# ═══════════════════════ Kaworai ═══════════════════════
_NEWS_GROUPS = {
    "anime": {"anime", "animelar"},
    "dorama": {"dorama", "doramalar"},
    "serial": {"serial", "seriallar"},
    "movie": {"kino", "kinolar", "movie", "film", "filmlar"},
}
_TYPE_LABEL = {"anime": "Anime", "movie": "Kino", "serial": "Serial", "dorama": "Dorama"}
_kaworai_username: str | None = None


async def _kaworai_bot_username() -> str:
    global _kaworai_username
    if not _kaworai_username:
        _kaworai_username = (await rt.kaworai_bot.get_me()).username
    return _kaworai_username


def _kaworai_caption(anime, eps: list[int], is_new: bool, total: int | None = None) -> str:
    from utils.security import esc
    from utils.ui import DIV1

    year = f" ({anime.year})" if anime.year else ""
    if not is_new:
        lines = ["◈ <b>Yangi qism qo'shildi!</b>", DIV1, f"๏ <b>{esc(anime.title)}</b>{year}",
                 f"➤ ᐅ Qism: <b>{range_text(eps)}</b> tayyor"]
        if total:
            lines.append(f"➤ ๏ Jami qismlar: {total}")
        if anime.genres:
            lines.append(f"➤ ๏ Janri: {esc(', '.join(anime.genres[:3]))}")
        lines += [f"➤ № Kode: {anime.id}", DIV1, "ᐅ Pastdagi tugma orqali hoziroq tomosha qiling"]
        return "\n".join(lines)
    lines = [f"๏ <b>{esc(anime.title)}</b>{year}", DIV1,
             f"➤ ๏ Tur: {_TYPE_LABEL.get(anime.content_type or 'anime', '—')}",
             f"➤ № Kode: {anime.id}"]
    if anime.episodes_count:
        lines.append(f"➤ ๏ Qismlar: {anime.episodes_count}")
    if anime.genres:
        lines.append(f"➤ ๏ Janri: {esc(', '.join(anime.genres[:3]))}")
    if anime.rating:
        lines.append(f"➤ ★ Reyting: {anime.rating}")
    lines.append(DIV1)
    if anime.description:
        lines.append(f"<blockquote expandable>{esc(anime.description[:500])}</blockquote>")
    return "\n".join(lines)


class KaworaiTarget(Target):
    kind = "kaworai"

    async def find_existing(self, title: str) -> int | None:
        from sqlalchemy import func, select
        from database.engine import AsyncSessionLocal
        from database.models import Anime

        async with AsyncSessionLocal() as s:
            row = (await s.execute(select(Anime.id).where(func.lower(Anime.title) == title.lower()))).first()
            if row:
                return row[0]
            key = norm_title(title)
            first = title_token(title) or (key.split(" ")[0] if key else "")
            if len(first) < 3:
                return None
            cands = (await s.execute(select(Anime.id, Anime.title).where(Anime.title.ilike(f"%{first}%")).limit(200))).all()
        return next((i for i, t in cands if norm_title(t) == key), None)

    async def content_type_of(self, aid: int) -> str:
        from database.engine import AsyncSessionLocal
        from database.models import Anime

        async with AsyncSessionLocal() as s:
            a = await s.get(Anime, aid)
        return (a.content_type if a else None) or "anime"

    async def max_episode(self, aid: int) -> int:
        from sqlalchemy import func, select
        from database.engine import AsyncSessionLocal
        from database.models import Series

        async with AsyncSessionLocal() as s:
            return (await s.execute(select(func.max(Series.episode)).where(Series.anime_id == aid))).scalar() or 0

    async def episode_numbers(self, aid: int) -> set[int]:
        from sqlalchemy import select
        from database.engine import AsyncSessionLocal
        from database.models import Series

        async with AsyncSessionLocal() as s:
            rows = (await s.execute(select(Series.episode).where(Series.anime_id == aid))).all()
        return {int(r[0]) for r in rows if r[0] is not None}

    async def set_total(self, aid: int, n: int) -> None:
        from database.engine import AsyncSessionLocal
        from database.models import Anime

        async with AsyncSessionLocal() as s:
            a = await s.get(Anime, aid)
            if a and (a.episodes_count or 0) != n:
                a.episodes_count = n
                await s.commit()

    async def create(self, title, ctype, info, ep_count, poster) -> int:
        from . import pipeline as p

        fid = await p._poster_file_id(poster) if poster else None
        return await p._save_anime(title, ctype, info, ep_count, fid, poster)

    async def upload(self, client, aid, ctype, episodes) -> tuple[int, int]:
        from . import pipeline as p

        before = await self.count_episodes(aid)
        sent = await p._upload_episodes(client, aid, ctype, episodes)
        saved = 0
        for _ in range(40):             # Kaworai bot maxfiy kanaldan qabul qilguncha kutamiz (~1 daqiqagacha)
            saved = await self.count_episodes(aid) - before
            if saved >= len(episodes):
                break
            await asyncio.sleep(1.5)
        return sent, saved

    async def count_episodes(self, aid: int) -> int:
        from sqlalchemy import func, select
        from database.engine import AsyncSessionLocal
        from database.models import Series

        async with AsyncSessionLocal() as s:
            return (await s.execute(select(func.count(Series.id)).where(Series.anime_id == aid))).scalar() or 0

    async def news(self, aid, ctype, eps, is_new, skip: set | None = None) -> int:
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
        from database.engine import AsyncSessionLocal
        from database.models import Anime
        from database.queries import get_news_channels

        async with AsyncSessionLocal() as s:
            anime = await s.get(Anime, aid)
            chans = await get_news_channels(s)
        names = _NEWS_GROUPS.get(ctype, {ctype})
        chans = [c for c in chans if (c.news_group or "").strip().lower() in names and c.channel_id]
        if skip is not None:
            chans = [c for c in chans if int(c.channel_id) not in skip]
        if not (anime and chans):
            return 0
        username = await _kaworai_bot_username()
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="ᐅ Tomosha qilish" if is_new or len(eps) != 1 else f"ᐅ {eps[0]}-qismni ko'rish",
                                 url=f"https://t.me/{username}?start=anime_{aid}")]])
        total = await self.count_episodes(aid)
        caption = _kaworai_caption(anime, eps, is_new, total)
        sent = 0
        for ch in chans:
            try:
                if anime.poster_file_id:
                    await rt.kaworai_bot.send_photo(ch.channel_id, anime.poster_file_id, caption=caption,
                                                    reply_markup=kb, parse_mode="HTML")
                else:
                    await rt.kaworai_bot.send_message(ch.channel_id, caption, reply_markup=kb, parse_mode="HTML")
                sent += 1
                if skip is not None:
                    skip.add(int(ch.channel_id))
            except Exception:
                logger.warning("Kaworai news xato (%s)", ch.channel_name, exc_info=True)
            await asyncio.sleep(0.5)
        return sent


# ═══════════════════════ Yumora ═══════════════════════
_pools: dict = {}
_bots: dict = {}
_DIV = "✨━━━━━━━━━━━━✨"


def _dsn(url: str) -> str:
    url = url.strip()
    if url.startswith("postgresql+asyncpg://"):
        url = "postgresql://" + url[len("postgresql+asyncpg://"):]
    return url


class YumoraTarget(Target):
    kind = "yumora"

    def accepts(self, ctype: str) -> bool:
        return ctype == "anime"          # Yumora faqat anime uchun

    def _secret(self) -> dict:
        return storage.unseal(self.cfg["secret"])

    async def _pool(self):
        import asyncpg

        tid = self.cfg["id"]
        if tid not in _pools:
            _pools[tid] = await asyncpg.create_pool(_dsn(self._secret()["database_url"]), min_size=1, max_size=3,
                                                    command_timeout=20, max_inactive_connection_lifetime=300)
        return _pools[tid]

    def _bot(self):
        from aiogram import Bot

        tid = self.cfg["id"]
        if tid not in _bots:
            _bots[tid] = Bot(self._secret()["bot_token"])
        return _bots[tid]

    def _chan(self) -> int:
        return int(self._secret()["upload_channel_id"])

    async def find_existing(self, title: str) -> int | None:
        pool = await self._pool()
        aid = await pool.fetchval("SELECT id FROM animes WHERE lower(title) = lower($1) LIMIT 1", title)
        if aid:
            return aid
        key = norm_title(title)
        first = title_token(title) or (key.split(" ")[0] if key else "")
        if len(first) < 3:
            return None
        rows = await pool.fetch("SELECT id, title FROM animes WHERE title ILIKE $1 LIMIT 200", f"%{first}%")
        return next((r["id"] for r in rows if norm_title(r["title"]) == key), None)

    async def content_type_of(self, aid: int) -> str:
        return "anime"

    async def max_episode(self, aid: int) -> int:
        pool = await self._pool()
        return await pool.fetchval("SELECT COALESCE(MAX(number), 0) FROM episodes WHERE anime_id = $1", aid)

    async def episode_numbers(self, aid: int) -> set[int]:
        pool = await self._pool()
        return {int(r["number"]) for r in await pool.fetch("SELECT number FROM episodes WHERE anime_id = $1", aid)}

    async def _poster_fid(self, poster: bytes) -> str | None:
        """Poster Yumora bot file_id si bo'lishi kerak: yuklash kanaliga yuborib file_id olamiz, so'ng o'chiramiz."""
        from aiogram.types import BufferedInputFile

        try:
            m = await self._bot().send_photo(self._chan(), BufferedInputFile(poster, "poster.jpg"),
                                             disable_notification=True)
            fid = m.photo[-1].file_id
            try:
                await m.delete()
            except Exception:
                pass
            return fid
        except Exception:
            logger.warning("Yumora poster file_id olinmadi", exc_info=True)
            return None

    async def create(self, title, ctype, info, ep_count, poster) -> int:
        import asyncpg

        pool = await self._pool()
        fid = await self._poster_fid(poster) if poster else None
        thumb = None
        if poster:
            try:
                from data import config
                if getattr(config, "IMGBB_API_KEY", ""):
                    from utils.imgbb import upload_to_imgbb
                    thumb = await upload_to_imgbb(config.IMGBB_API_KEY, poster, name="poster")
            except Exception:
                logger.warning("Yumora ImgBB xato", exc_info=True)
        genres = list(info.get("genres") or [])
        for _ in range(5):
            code = str(await pool.fetchval(
                "SELECT COALESCE(MAX(CASE WHEN code ~ '^[0-9]{1,9}$' THEN code::int END), 0) + 1 FROM animes"))
            try:
                return await pool.fetchval(
                    "INSERT INTO animes (code, title, genres, poster_file_id, thumb_url) "
                    "VALUES ($1, $2, $3, $4, $5) RETURNING id", code, title, genres, fid, thumb)
            except asyncpg.UniqueViolationError:
                await asyncio.sleep(0.2)
        raise RuntimeError("Yumora: bo'sh kod topilmadi")

    async def upload(self, client, aid, ctype, episodes) -> tuple[int, int]:
        pool = await self._pool()
        code = await pool.fetchval("SELECT code FROM animes WHERE id = $1", aid)
        sent = 0
        for n, m in episodes.items():
            if await _send_file_retry(client, self._chan(), m.media, f"id: {code}\nqism: {n}"):
                sent += 1
            await asyncio.sleep(YUMORA_GAP)
        want = list(episodes)
        saved = 0
        for _ in range(40):             # Yumora bot kanaldan qabul qilguncha kutamiz (~1 daqiqagacha)
            saved = await pool.fetchval("SELECT COUNT(*) FROM episodes WHERE anime_id = $1 AND number = ANY($2::int[])",
                                        aid, want)
            if saved >= len(want):
                break
            await asyncio.sleep(1.5)
        return sent, saved

    async def news(self, aid, ctype, eps, is_new, skip: set | None = None) -> int:
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

        pool = await self._pool()
        a = await pool.fetchrow("SELECT * FROM animes WHERE id = $1", aid)
        chans = [r["chat_id"] for r in await pool.fetch("SELECT DISTINCT chat_id FROM channels WHERE kind = 'news'")]
        if skip is not None:
            chans = [c for c in chans if int(c) not in skip]
        if not (a and chans):
            return 0
        title = html.escape(a["title"])
        cnt = await pool.fetchval("SELECT COUNT(*) FROM episodes WHERE anime_id = $1", aid)
        genres = html.escape(", ".join(a["genres"]) or "—")
        if is_new:
            text = (f"🎬 <b>{title}</b>\n{_DIV}\n🎭 <b>Janr:</b> {genres}\n"
                    f"📺 <b>Qismlar:</b> {cnt}\n🆔 <code>{a['code']}</code>")
        else:
            text = (f"🆕 <b>Yangi qism qo'shildi!</b>\n{_DIV}\n🎬 <b>{title}</b>\n"
                    f"📺 <b>{range_text(eps)}</b> tayyor\n🎭 <b>Janr:</b> {genres}\n📚 <b>Jami qismlar:</b> {cnt}\n"
                    f"🆔 <code>{a['code']}</code>\n{_DIV}\n👇 Pastdagi tugma orqali hoziroq tomosha qiling")
        poster = a["poster_file_id"]
        if not poster:
            poster = await pool.fetchval("SELECT value FROM settings WHERE key = 'default_poster'")
        markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="▶️ Tomosha qilish" if is_new or len(eps) != 1 else f"▶️ {eps[0]}-qismni ko'rish",
            url=f"https://t.me/{self.cfg.get('bot_username', '')}?start={a['code']}")]])
        bot, sent = self._bot(), 0
        for chat_id in chans:
            try:
                if poster:
                    await bot.send_photo(chat_id, poster, caption=text, reply_markup=markup, parse_mode="HTML")
                else:
                    await bot.send_message(chat_id, text, reply_markup=markup, parse_mode="HTML")
                sent += 1
                if skip is not None:
                    skip.add(int(chat_id))
            except Exception:
                logger.warning("Yumora news xato (%s)", chat_id, exc_info=True)
            await asyncio.sleep(0.5)
        return sent


# ═══════════════════════ ro'yxat ═══════════════════════
_KINDS = {"kaworai": KaworaiTarget, "yumora": YumoraTarget}


def make(cfg: dict) -> Target:
    return _KINDS[cfg["kind"]](cfg)


async def load_targets() -> list[dict]:
    """Saqlangan nishonlar; bo'sh bo'lsa [] (eski rejim). Kaworai doim ro'yxat boshida bo'ladi."""
    items = await storage.load_targets()
    if items and not any(t["kind"] == "kaworai" for t in items):
        items.insert(0, dict(DEFAULT_KAWORAI))
    return items


async def forget(target_id: str) -> None:
    """Nishon o'chirilganda ochiq pool va bot sessiyasini yopamiz."""
    pool = _pools.pop(target_id, None)
    if pool:
        await pool.close()
    bot = _bots.pop(target_id, None)
    if bot:
        await bot.session.close()
