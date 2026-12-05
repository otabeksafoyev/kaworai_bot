"""Manba bot bilan suhbat: deep link (yoki kod) yuboradi, nom va qismlarni yig'adi.

Oqim:
  1) Postdagi tugmadan  t.me/<bot>?start=<payload>  topilsa — botga `/start <payload>` yuboriladi
     (aks holda `/start <kod>`, javob kelmasa — oddiy `<kod>`).
  2) Majburiy obuna so'ralsa (t.me havolali tugmalar) — akkaunt o'sha kanallarga a'zo bo'ladi (bot ❌ bilan belgilaganlariga),
     "tekshirish" bosiladi, karta qayta o'qiladi. Telegram FloodWait bersa (UB_MAX_FLOOD soniyagacha) kutib, qayta uriniladi.
  3) Raqamli tugmalar (qism raqamlari) birma-bir bosiladi; sifat tanlovi chiqsa (UB_QUALITY, standart 720) tanlanadi;
     "keyingi" tugmasi bo'lsa sahifalar o'tiladi. Kelgan videolar bosilgan qism raqamiga bog'lanadi.
Tugma bosilganda bot callback'ga javob bermasa ham (timeout) kelgan videolar yig'iladi."""
from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import time

from telethon import errors, events, functions

from .parsers import episode_no

logger = logging.getLogger("userbot")

QUALITY_PREF = os.environ.get("UB_QUALITY", "720")
MAX_JOIN = 10          # bitta obuna so'rovida eng ko'pi bilan nechta kanalga a'zo bo'ladi
MAX_GATE_ROUNDS = 4
MAX_RESTART = 3        # obunadan keyin bosh menyu chiqsa /start <kod> ni eng ko'pi bilan necha marta qayta yuboradi
MAX_RECHECK = 3        # a'zolik so'rovi yuborilgan kanallar uchun "tekshirish"ni qayta bosish soni
MAX_FLOOD = int(os.environ.get("UB_MAX_FLOOD", "300"))   # shu soniyagacha FloodWait'ni kutamiz
_JOINED: set[str] = set()                                # shu jarayonda a'zo bo'lingan havolalar (keyingi postlarda qayta urinmaslik uchun)
_PENDING: set[str] = set()                               # a'zolik so'rovi yuborilgan (tasdiq kutilayotgan) havolalar
_PENDING_INFO: dict[str, str] = {}                       # havola -> kanal nomi (adminga ko'rsatish uchun)


class _BotChat:
    """Manba bot bilan suhbat. Xabarlarni o'zimiz yig'amiz: Telethon `conversation.get_response()` kutish vaqti
    tugagandan keyin kelgan xabarni yo'qotadi (InvalidStateError), bizning kutish tsiklimiz esa doim timeout bilan tugaydi."""

    def __init__(self, client, bot: str):
        self.client, self.bot = client, bot
        self.q: asyncio.Queue = asyncio.Queue()

    async def __aenter__(self):
        self.entity = await self.client.get_input_entity(self.bot)

        async def on_new(event):
            self.q.put_nowait(event.message)
        self._cb = on_new
        self._ev = events.NewMessage(chats=[self.entity], incoming=True)
        self.client.add_event_handler(self._cb, self._ev)
        return self

    async def __aexit__(self, *exc):
        self.client.remove_event_handler(self._cb, self._ev)
        return False

    async def send_message(self, text: str):
        return await asyncio.wait_for(self.client.send_message(self.entity, text), IO_TIMEOUT)

    async def get_response(self):
        return await self.q.get()


class SourceBlocked(Exception):
    """Manba bot majburiy obuna tugallanmagani sababli qismlarni bermayapti (keyinroq qayta urinish mumkin)."""
MAX_STEPS = 80
PARALLEL = int(os.environ.get("UB_SOURCE_PARALLEL", "4"))   # bir vaqtda nechta qism so'raladi (sarlavhada qism raqami bo'lsa)
EP_TOTAL = float(os.environ.get("UB_EP_TOTAL", "120"))   # bitta qism/guruh videosini eng ko'pi bilan shuncha soniya kutamiz
EP_IDLE = float(os.environ.get("UB_EP_IDLE", "30"))       # yangi video kelmasa shuncha soniyadan keyin kutishni to'xtatamiz
CLICK_TIMEOUT = int(os.environ.get("UB_CLICK_TIMEOUT", "40"))   # tugma bosilganda botning callback javobini eng ko'pi bilan shuncha kutamiz
IO_TIMEOUT = 30                                                    # Telegram'ga bitta so'rov uchun
MAX_CLICKS_PER_EP = 2     # bir qism raqami uchun eng ko'pi bilan nechta tugma bosiladi

_QUALITY_RE = re.compile(r"(?i)(?<!\d)(2160|1440|1080|720|576|480|360|240)\s*p\b|\b(4k|2k|fhd|uhd)\b")
_EP_BTN_RE = re.compile(r"^\D{0,3}(\d{1,4})\D{0,3}$")
_NEXT_RE = re.compile(r"(?i)(keyingi|oldinga|next|далее|вперед|»|›|▶|➡|→)")
_CHECK_RE = re.compile(r"(?i)(tekshir|obuna\s*bo['ʻ’`]?ldim|a['ʻ’`]?zo\s*bo['ʻ’`]?ldim|check|подтверд|проверить|✅|✔)")
_GATE_TEXT_RE = re.compile(r"(?i)(obuna|a['ʻ’`]?zo\s*bo|subscribe|подпиш)")
_SKIP_BTN_RE = re.compile(r"(?i)(menyu|menu|baholash|ko['ʻ’`]?rmoqchiman|orqaga|back|bosh sahifa)")
_NOT_CHANNEL_RE = re.compile(r"(?i)(vip|sotib|premium|reklama|aloqa|admin|to['ʻ’`]?lov|narx)")   # kanal emas, a'zo bo'lmaymiz
_START_URL_RE = re.compile(r"(?i)^https?://(?:t|telegram)\.me/([A-Za-z0-9_]{4,})\?start=([\w\-]+)")
_TME_RE = re.compile(r"(?i)^(?:https?://)?(?:t|telegram)\.me/([^?\s]+)")


def is_video(m) -> bool:
    if getattr(m, "video", None):
        return True
    doc = getattr(m, "document", None)
    return bool(doc and (doc.mime_type or "").startswith("video"))


def flat_buttons(m) -> list:
    return [b for row in (getattr(m, "buttons", None) or []) for b in row]


def deep_links(post, source_bot: str) -> list[tuple[str, str]]:
    """Postdagi tugmalardan manba botning deep linklari: [(bot, payload)]."""
    want = (source_bot or "").lstrip("@").lower()
    out = []
    for b in flat_buttons(post):
        m = _START_URL_RE.match(getattr(b, "url", None) or "")
        if m and m.group(1).lower() == want:
            out.append((m.group(1), m.group(2)))
    return out


def source_from_post(post) -> tuple[str, str] | None:
    """Postdagi tugmalardan manba bot va deep link payload'i: (bot, payload). "Tomosha qilish" kabi tugma ustun."""
    first = None
    for b in flat_buttons(post):
        m = _START_URL_RE.match(getattr(b, "url", None) or "")
        if not m:
            continue
        cand = (m.group(1), m.group(2))
        if re.search(r"(?i)(tomosha|ko['ʻ’`]?r|watch|смотр|play|▶)", b.text or ""):
            return cand
        first = first or cand
    return first


def _quality_value(text: str) -> int | None:
    m = _QUALITY_RE.search(text or "")
    if not m:
        return None
    if m.group(1):
        return int(m.group(1))
    return {"4k": 2160, "uhd": 2160, "2k": 1440, "fhd": 1080}[m.group(2).lower()]


def _pick_quality(buttons: list):
    """Afzal sifat (UB_QUALITY) — bo'lmasa eng yuqorisi."""
    opts = [(b, _quality_value(b.text)) for b in buttons]
    for b, q in opts:
        if str(q) == str(QUALITY_PREF).rstrip("p"):
            return b
    return max(opts, key=lambda x: x[1])[0]


def _is_gate(m) -> bool:
    links = [b for b in flat_buttons(m) if getattr(b, "url", None) and _TME_RE.match(b.url)
             and not _START_URL_RE.match(b.url)]
    if not links:
        return False
    has_check = any(getattr(b, "data", None) and _CHECK_RE.search(b.text or "") for b in flat_buttons(m))
    return bool(_GATE_TEXT_RE.search(m.message or "") or has_check)


async def _invite_title(client, path: str) -> str:
    """Taklif havolasi (+xxxx) ortidagi kanal nomi; bilib bo'lmasa havolaning o'zi."""
    try:
        if path.startswith("+") or path.lower().startswith("joinchat/"):
            h = path.lstrip("+") if path.startswith("+") else path.split("/", 1)[1]
            r = await asyncio.wait_for(client(functions.messages.CheckChatInviteRequest(h)), 15)
            title = getattr(r, "title", None) or getattr(getattr(r, "chat", None), "title", None)
            if title:
                return str(title)
    except Exception:
        pass
    return path


async def _join(client, url: str, notify=None) -> tuple[str, str | None]:
    """Kanalga a'zo bo'ladi. (holat, matn): holat — ok | pending | failed | skip."""
    m = _TME_RE.match(url.strip())
    if not m:
        return "skip", None
    path = m.group(1).rstrip("/")
    if url in _JOINED:
        return "ok", None
    for attempt in range(2):
        try:
            if path.startswith("+") or path.lower().startswith("joinchat/"):
                h = path.lstrip("+") if path.startswith("+") else path.split("/", 1)[1]
                await client(functions.messages.ImportChatInviteRequest(h))
            else:
                username = path.split("/")[0]
                if username.lower().endswith("bot"):
                    return "skip", None
                ent = await client.get_input_entity(username)
                if type(ent).__name__ != "InputPeerChannel":      # foydalanuvchi/guruh — kanal emas
                    return "skip", None
                await client(functions.channels.JoinChannelRequest(ent))
            _JOINED.add(url)
            return "ok", f"✓ a'zo bo'ldim: {path}"
        except errors.UserAlreadyParticipantError:
            _JOINED.add(url)
            return "ok", None
        except errors.InviteRequestSentError:
            name = await _invite_title(client, path)
            _PENDING_INFO[url] = name
            return "pending", f"! {html.escape(name)}: a'zolik so'rovi yuborildi — kanal admini tasdiqlashi kerak ({html.escape(url)})"
        except errors.FloodWaitError as e:
            if attempt == 0 and e.seconds <= MAX_FLOOD:
                logger.warning("a'zo bo'lishda FloodWait %ss (%s) — kutaman", e.seconds, path)
                if notify:
                    await notify(f"◌ Telegram {e.seconds}s kutishni so'radi ({path}) — kutib, qayta uriniladi.")
                await asyncio.sleep(e.seconds + 1)
                continue
            return "failed", f"✕ {path}: Telegram {e.seconds}s kutishni so'radi (UB_MAX_FLOOD={MAX_FLOOD}s dan ko'p)"
        except Exception as e:
            logger.warning("a'zo bo'linmadi %s: %s", path, e)
            return "failed", f"✕ {path}: {type(e).__name__}"
    return "failed", f"✕ {path}: qayta urinish o'tmadi"


async def _join_many(client, urls: list[str], notify=None) -> list[tuple[str, str, str | None]]:
    """Bir nechta kanalga bir vaqtda (3 tadan) a'zo bo'ladi: [(url, holat, matn)]."""
    sem = asyncio.Semaphore(3)

    async def one(u):
        async with sem:
            st, txt = await _join(client, u, notify)
            await asyncio.sleep(0.4)
            return u, st, txt
    return list(await asyncio.gather(*(one(u) for u in urls)))


async def _drain(conv, first: float, settle: float, sink: list) -> None:
    """Birinchi xabarni `first` soniyagacha kutadi, keyingilarini `settle` soniyalik tanaffus bilan yig'adi."""
    wait = first
    while True:
        try:
            m = await asyncio.wait_for(conv.get_response(), wait)
        except asyncio.TimeoutError:
            return
        sink.append(m)
        wait = settle


async def _refresh(client, m):
    """Tahrirlangan xabarning (tugmalari o'zgargan) yangi holatini oladi."""
    try:
        fresh = await asyncio.wait_for(client.get_messages(m.chat_id, ids=m.id), IO_TIMEOUT)
        return fresh or m
    except Exception:
        return m


def _key(m, b, extra=None) -> tuple:
    """Tugma kaliti: xabar + matn + xabardagi tugmalar to'plami (+ joriy qism). Tugmalar o'zgarsa (yangi sahifa,
    qayta chiqqan sifat tanlovi) — yangi kalit, ya'ni qayta bosish mumkin; aynan o'sha holat takrorlanmaydi."""
    return (m.id, b.text, tuple(x.text for x in flat_buttons(m)), extra)


def _next_action(cards: dict, done: set, pages: int, cur_ep=None, have: set | None = None, clicks: dict | None = None,
                 min_ep: int = 0, only_eps: set | None = None):
    """('quality'|'episode'|'next', xabar, tugma[, boshqa_sifatlar]) yoki None."""
    msgs = [cards[k] for k in sorted(cards, reverse=True)]
    for m in msgs:                                        # 1) sifat tanlovi (har bir qism uchun alohida)
        q = [b for b in flat_buttons(m) if getattr(b, "data", None) and _quality_value(b.text) and _key(m, b, cur_ep) not in done]
        if q:
            return "quality", m, _pick_quality(q), q
    have, clicks = have or set(), clicks or {}
    eps = []
    for m in msgs:                                        # 2) qism raqamlari (video xabaridagi "▶️ 1" kabi takror tugmalar emas)
        for b in flat_buttons(m):
            mm = _EP_BTN_RE.match(b.text or "")
            if (mm and getattr(b, "data", None) and not _SKIP_BTN_RE.search(b.text) and not _quality_value(b.text)
                    and _key(m, b) not in done
                    and int(mm.group(1)) not in have                      # bu qism allaqachon olingan
                    and int(mm.group(1)) > min_ep                         # faqat yangi qismlar (min_ep dan keyingilar)
                    and (only_eps is None or int(mm.group(1)) in only_eps)   # yoki faqat so'ralgan (tushib qolgan) qismlar
                    and clicks.get(int(mm.group(1)), 0) < MAX_CLICKS_PER_EP):
                eps.append((int(mm.group(1)), m, b))
    if eps:
        n, m, b = min(eps, key=lambda x: x[0])
        return "episode", m, b, n
    if pages < 10:                                        # 3) keyingi sahifa
        for m in msgs:
            for b in flat_buttons(m):
                if (getattr(b, "data", None) and _NEXT_RE.search(b.text or "") and not re.search(r"\d", b.text or "")
                        and _key(m, b) not in done):                  # raqamli tugma ("▶️ 1") sahifa tugmasi emas
                    return "next", m, b, None
    return None


def _episode_batch(m, done: set, have: set, clicks: dict, min_ep: int, limit: int, only_eps: set | None = None) -> list:
    """Bir xabardagi bosilmagan qism tugmalari (raqam bo'yicha), parallel so'rash uchun."""
    out = []
    for b in flat_buttons(m):
        mm = _EP_BTN_RE.match(b.text or "")
        if (mm and getattr(b, "data", None) and not _SKIP_BTN_RE.search(b.text) and not _quality_value(b.text)
                and _key(m, b) not in done and int(mm.group(1)) not in have and int(mm.group(1)) > min_ep
                and (only_eps is None or int(mm.group(1)) in only_eps)
                and clicks.get(int(mm.group(1)), 0) < MAX_CLICKS_PER_EP):
            out.append((int(mm.group(1)), b))
    return sorted(out, key=lambda x: x[0])[:limit]


async def fetch_from_source(client, source_bot: str, code: str, post=None, notify=None,
                            idle: float = 12.0, click_idle: float = 15.0, settle: float = 1.5, progress=None, only_after: int = 0,
                            ep_limit: int = 0, soft_deadline: float = 0.0, stats: dict | None = None,
                            only_eps: set | None = None):
    """(info_text, {qism_raqami: telethon_message}, debug_matn) qaytaradi.
    ep_limit — shuncha qism olingach to'xtaydi (ko'p qismli animelarni bo'laklab olish uchun, 0 = cheksiz);
    soft_deadline — shuncha soniyadan keyin yangi qism so'ramaydi va olinganini qaytaradi (0 = o'chiq);
    stats["more"] = True — ep_limit/soft_deadline sababli to'xtadik, manbada yana qism bo'lishi mumkin;
    only_eps — faqat shu raqamdagi qismlar olinadi (bazada orada tushib qolganlarini to'ldirish uchun)."""
    t_start = time.monotonic()
    async def say(text: str, replace: bool = False) -> None:
        if progress:
            await progress(text, replace)

    links = deep_links(post, source_bot) if post is not None else []
    payload = links[0][1] if links else code

    got: list = []
    cards: dict = {}                 # id -> xabar (tugmali), tahrirlansa yangilanadi
    ep_msgs: dict[int, object] = {}
    loose: list = []
    done: set = set()
    cur_ep = None
    joined: list[str] = []
    alerts: list[str] = []           # bot callback'ga bergan ogohlantirish matnlari (masalan "obuna bo'ling")
    gate_rounds = 0
    gate_done = False
    rechecks = 0
    restarts = 0                     # obunadan keyin bot bosh menyuga qaytsa — /start <kod> qayta yuboriladi
    pending: set[str] = set(_PENDING)
    ep_clicks: dict[int, int] = {}
    pages = 0
    parallel_ok = PARALLEL > 1       # sarlavhada qism raqami ishonchli bo'lsa True (birinchi videodan keyin aniqlanadi)
    captions_ok = False

    async def click(b):
        try:
            ans = await asyncio.wait_for(b.click(), CLICK_TIMEOUT)
        except Exception as e:                        # callback'ga javob bo'lmasligi mumkin — baribir video kelishi mumkin
            logger.info("tugma '%s' bosildi (callback javobsiz: %s)", b.text, type(e).__name__)
            return
        txt = (getattr(ans, "message", None) or "").strip()
        if txt:
            logger.info("tugma '%s' -> bot ogohlantirishi: %s", b.text, txt)
            alerts.append(txt)

    async with _BotChat(client, source_bot) as conv:

        async def pull(wait: float) -> None:
            nonlocal cur_ep, captions_ok, parallel_ok
            new: list = []
            await _drain(conv, wait, settle, new)
            for m in new:
                got.append(m)
                if flat_buttons(m):
                    cards[m.id] = m
                if is_video(m):
                    cap = episode_no(m.message)
                    n = cap if cap is not None else cur_ep           # sarlavhadagi raqam ustun (video kech kelsa adashmaslik uchun)
                    if cur_ep is not None:
                        if cap == cur_ep:
                            captions_ok = True
                        else:
                            parallel_ok = False                      # sarlavhada raqam yo'q/mos emas — parallel xavfli
                    elif cap is None:
                        parallel_ok = False
                    await say(f"✓ Video keldi{f' ({n}-qism)' if n is not None else ''}", True)
                    if n is not None:
                        ep_msgs.setdefault(n, m)
                    else:
                        loose.append(m)

        async def wait_eps(wanted: set, card, alerts_before: int) -> None:
            """So'ralgan qismlar videosini kutadi: hammasi kelsa, sifat tanlovi chiqsa, bot ogohlantirsa yoki uzoq jim qolsa to'xtaydi."""
            t0 = last = time.monotonic()
            while wanted - set(ep_msgs):
                n0 = len(got)
                await pull(3.0)
                now = time.monotonic()
                if len(got) > n0:
                    last = now
                if len(alerts) > alerts_before:
                    return
                cards[card.id] = await _refresh(client, card)
                if any(getattr(b, "data", None) and _quality_value(b.text) for b in flat_buttons(cards[card.id])):
                    return
                if now - last > EP_IDLE or now - t0 > EP_TOTAL:
                    return

        await say(f"◌ Manba bot: /start {payload} yuborildi, javob kutyapman...", True)
        await conv.send_message(f"/start {payload}")
        await pull(idle)
        if not got:                                   # deep link javobsiz — oddiy kod
            await say("◌ Manba bot /start ga javob bermadi, oddiy kod yuboryapman...", True)
            await conv.send_message(code)
            await pull(idle)
        await say(f"◌ Manba bot javob berdi ({len(got)} xabar), tugmalarni ko'ryapman...", True)

        for _ in range(MAX_STEPS):
            if ep_limit and len(ep_msgs) + len(loose) >= ep_limit:
                if stats is not None:
                    stats["more"] = True
                break
            if only_eps is not None and only_eps <= set(ep_msgs):
                break                                   # so'ralgan hamma qism olindi
            if soft_deadline and time.monotonic() - t_start > soft_deadline:
                if stats is not None:
                    stats["more"] = True
                break
            latest = cards[max(cards)] if cards else None
            gate = latest if (latest is not None and _is_gate(latest)) else None
            if gate and not gate_done and gate_rounds < MAX_GATE_ROUNDS:
                gate_rounds += 1
                url_btns = [b for b in flat_buttons(gate) if getattr(b, "url", None) and _TME_RE.match(b.url)
                            and not _START_URL_RE.match(b.url) and not _NOT_CHANNEL_RE.search(b.text or "")]
                marked = [b for b in url_btns if "❌" in (b.text or "")]      # bot a'zo emas deb belgilaganlari
                todo = [b.url for b in (marked or url_btns) if b.url not in _JOINED and b.url not in pending][:MAX_JOIN]
                chk = next((b for b in flat_buttons(gate) if getattr(b, "data", None) and _CHECK_RE.search(b.text or "")), None)
                if todo:
                    for u, st, txt in await _join_many(client, todo, notify):
                        if txt:
                            joined.append(txt)
                        if st == "pending":
                            pending.add(u)
                            _PENDING.add(u)
                elif pending and rechecks < MAX_RECHECK:       # a'zolik so'rovi bor — bot avto-tasdiqlashi mumkin, biroz kutamiz
                    rechecks += 1
                    await asyncio.sleep(6)
                else:
                    gate_done = True                           # yangi qiladigan ish yo'q — davom etamiz
                    continue
                if chk:
                    await click(chk)
                else:
                    await conv.send_message(f"/start {payload}")
                await pull(click_idle)
                cards[gate.id] = await _refresh(client, gate)
                continue

            act = _next_action(cards, done, pages, cur_ep, set(ep_msgs), ep_clicks, only_after, only_eps)
            if not act:
                if gate_rounds and not ep_msgs and not loose and restarts < MAX_RESTART:
                    # Obuna/"Tekshirish"dan keyin bot kodni unutib bosh menyuni ko'rsatadi — so'rovni qayta yuboramiz
                    restarts += 1
                    await say(f"◌ Obunadan keyin bot bosh menyuga qaytdi — /start {payload} qayta yuborilyapti ({restarts}/{MAX_RESTART})...", True)
                    await asyncio.sleep(2 * restarts)
                    await conv.send_message(f"/start {payload}")
                    await pull(idle)
                    continue
                break
            kind, m, b = act[0], act[1], act[2]
            if kind == "episode" and parallel_ok and captions_ok:
                room = PARALLEL if not ep_limit else max(1, min(PARALLEL, ep_limit - len(ep_msgs) - len(loose)))
                batch = _episode_batch(m, done, set(ep_msgs), ep_clicks, only_after, room, only_eps)
                if len(batch) > 1:                      # bir nechta qismni bir vaqtda so'raymiz — bot kechikishi bir marta to'lanadi
                    nums = [n for n, _ in batch]
                    await say(f"◌ {len(batch)} ta qism bir vaqtda so'ralyapti ({nums[0]}–{nums[-1]})...", True)
                    for n, bb in batch:
                        done.add(_key(m, bb))
                        ep_clicks[n] = ep_clicks.get(n, 0) + 1
                    cur_ep = None
                    a0 = len(alerts)

                    async def delayed(i, bb):
                        await asyncio.sleep(0.25 * i)
                        await click(bb)
                    await asyncio.gather(*(delayed(i, bb) for i, (_, bb) in enumerate(batch)))
                    await wait_eps(set(nums), m, a0)
                    cards[m.id] = await _refresh(client, m)
                    continue
            await say(f"◌ '{b.text}' tugmasi bosildi, natijani kutyapman...", True)
            if kind == "quality":
                done.update(_key(m, x, cur_ep) for x in act[3])
            else:
                done.add(_key(m, b))
            if kind == "episode":
                cur_ep = act[3]
                ep_clicks[cur_ep] = ep_clicks.get(cur_ep, 0) + 1
            elif kind == "next":
                pages += 1
            if kind == "quality":
                parallel_ok = False                       # sifat tanlovi bor — qismlarni birma-bir olamiz
            a0 = len(alerts)
            await click(b)
            if kind == "episode":
                await wait_eps({cur_ep}, m, a0)
            else:
                await pull(click_idle)
            cards[m.id] = await _refresh(client, m)
        await pull(settle)                                # kechikib kelgan videolar

    if joined and notify:
        await notify("◈ Majburiy obuna:\n" + "\n".join(joined))

    episodes = dict(ep_msgs)
    used = set(episodes)
    seq = 0
    for m in loose:
        n = episode_no(m.message)
        if n is None or n in used:
            seq += 1
            while seq in used:
                seq += 1
            n = seq
        used.add(n)
        episodes.setdefault(n, m)

    missing = [b.text for k in sorted(cards) for b in flat_buttons(cards[k])
               if getattr(b, "url", None) and "❌" in (b.text or "")]
    gate_alert = any(_GATE_TEXT_RE.search(a) for a in alerts)
    if not episodes and (missing or gate_alert):
        lines = ["Majburiy obuna to'liq emas."]
        if missing:
            lines.append("Bot a'zo emas deb ko'rsatayotgan kanallar: " + ", ".join(missing))
        if pending:
            lines.append(f"A'zolik so'rovi tasdiqlanishini kutyapman: {len(pending)} ta (kanal adminlari tasdiqlashi kerak):")
            lines += [f"  • {_PENDING_INFO.get(u) or u} — {u}" for u in sorted(pending)]
        if alerts:
            lines.append("Bot ogohlantirishi: " + alerts[-1][:150])
        raise SourceBlocked("\n".join(lines))

    info_parts = [m.message for m in got if m.message]
    btn_txt = " | ".join(b.text for k in sorted(cards) for b in flat_buttons(cards[k]) if b.text)
    debug = (f"javoblar: {len(got)} ta, videolar: {sum(1 for m in got if is_video(m))} ta\n"
             f"kirish: /start {payload}\ntugmalar: {btn_txt or '—'}\n"
             f"bot ogohlantirishi: {alerts[-1][:150] if alerts else '—'}\n"
             f"oxirgi matn: {(info_parts[-1] if info_parts else '—')[:200]}")
    return "\n".join(info_parts), dict(sorted(episodes.items())), debug
