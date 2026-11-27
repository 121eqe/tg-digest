"""核心流程：采集某天的频道消息 → LLM 筛选并起标题 → LLM 跨频道去重 → 渲染、Bot 推送。由 app.py 调用。"""
import asyncio
import html
import json
import logging
import random
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import httpx
from openai import AsyncOpenAI
from telethon import TelegramClient
from telethon.tl.types import MessageEntityTextUrl, MessageEntityUrl, MessageMediaWebPage, WebPage

from config import DATA

TG_LIMIT = 4000  # Telegram 单条消息上限 4096 个显示字符，留余量
MAX_ENTITIES = 100  # 单条消息里加粗、链接等格式的上限

log = logging.getLogger("digest")


@dataclass
class Item:
    channel: str
    text: str
    tg_link: str
    url: str | None
    ts: datetime
    title: str = ""
    category: str = ""


@dataclass
class Story:
    title: str
    category: str
    url: str
    sources: list[tuple[str, str]]  # (频道名, 消息链接)
    ts: datetime


# ---------- 采集 ----------

def telethon_proxy(proxy: str):
    if not proxy:
        return None
    u = urlsplit(proxy)
    kind = {"socks5": "socks5", "socks5h": "socks5", "socks4": "socks4", "http": "http"}[u.scheme]
    return {"proxy_type": kind, "addr": u.hostname, "port": u.port,
            "username": u.username, "password": u.password, "rdns": True}


def parse_channel(s: str) -> str | int:
    s = s.strip()
    m = re.match(r"(?:https?://)?t\.me/(?:s/)?([\w\d_]+)", s)
    if m:
        s = m.group(1)
    s = s.lstrip("@")
    return int(s) if re.fullmatch(r"-?\d+", s) else s


def norm_url(url: str) -> str:
    u = urlsplit(url if "://" in url else "https://" + url)
    query = [(k, v) for k, v in parse_qsl(u.query) if not k.lower().startswith("utm_")
             and k.lower() not in {"ref", "from", "source", "spm", "share_source"}]
    host = u.netloc.lower().removeprefix("www.")
    return urlunsplit(("https", host, u.path.rstrip("/"), urlencode(query), ""))


def message_text(m) -> tuple[str, list[str]]:
    """消息正文和富文本里的链接。Telegram 新的富文本消息（rich_message）正文不在 m.message 里，
    而是在一组排版块里，这里递归取出所有文字和链接。"""
    texts, urls = [m.message or ""], []

    def walk(o, key=None):
        if isinstance(o, dict):
            for k, v in o.items():
                walk(v, k)
        elif isinstance(o, list):
            for v in o:
                walk(v, key)
        elif isinstance(o, str):
            if key == "text":
                texts.append(o)
            elif key == "url":
                urls.append(o)

    rich = getattr(m, "rich_message", None)
    if rich:
        walk(rich.to_dict())
    return re.sub(r"\s+", " ", " ".join(texts)).strip(), urls


def extract_urls(m) -> list[str]:
    """按可信度排序：网页预览 > 文本里的链接 > 按钮链接。去掉指向 Telegram 自身的链接。"""
    urls = message_text(m)[1]
    if isinstance(m.media, MessageMediaWebPage) and isinstance(m.media.webpage, WebPage):
        urls.append(m.media.webpage.url)
    for ent, txt in m.get_entities_text():
        if isinstance(ent, MessageEntityTextUrl):
            urls.append(ent.url)
        elif isinstance(ent, MessageEntityUrl):
            urls.append(txt)
    for row in getattr(m.reply_markup, "rows", None) or []:
        for b in row.buttons:
            # 旧版 Telethon 是 KeyboardButtonUrl.url，新版是 KeyboardInlineButton.type.url
            url = getattr(b, "url", None) or getattr(getattr(b, "type", None), "url", None)
            if url:
                urls.append(url)
    out = []
    for u in urls:
        u = u if "://" in u else "https://" + u
        try:
            parts = urlsplit(u)
        except ValueError:
            continue  # 频道文案里粘连中文的“链接”（如 “活动页参与：xx.com”）不是合法地址，跳过
        if parts.scheme not in ("http", "https") or parts.netloc.lower() in {"t.me", "telegram.me", "telegram.dog"}:
            continue
        if u not in out:
            out.append(u)
    return out


async def collect(client: TelegramClient, channels, start: datetime, end: datetime, min_len: int,
                  max_per_channel: int) -> list[Item]:
    items = []
    if any(isinstance(ch, int) for ch in channels):
        # 用数字 id 定位频道前最好先缓存会话列表；Telegram 偶尔对这个请求报“内部错误”，
        # 失败了也继续：之前跑过的频道已经缓存在 session 里，大多数仍能直接定位
        try:
            await client.get_dialogs()
        except Exception as e:
            log.warning("获取会话列表失败，直接按缓存定位频道：%s", e)
    for ch in channels:
        try:
            entity = await client.get_entity(ch)
        except Exception as e:
            log.warning("无法读取频道 %s：%s", ch, e)
            continue
        name = getattr(entity, "title", str(ch))
        username = getattr(entity, "username", None)
        raw = []
        try:
            async for m in client.iter_messages(entity, offset_date=end):
                if m.date < start:
                    break
                text = message_text(m)[0]
                if len(text) < min_len:
                    continue
                link = f"https://t.me/{username}/{m.id}" if username else f"https://t.me/c/{entity.id}/{m.id}"
                raw.append((m, text, link, extract_urls(m)))
                if len(raw) >= max_per_channel:
                    # 论坛转发类频道一天能发上千条，会压垮 LLM；只取最新的一部分
                    log.warning("%s 当天消息超过 %d 条，只处理最新的 %d 条（可在设置里调整，或考虑移除该频道）",
                                name, max_per_channel, max_per_channel)
                    break
        except Exception as e:
            # 单个频道出错不拖垮整份日报，已读到的部分照常使用
            log.warning("读取频道 %s 中途出错（已读到 %d 条）：%s", name, len(raw), e)
        # 频道签名/页脚里反复出现的链接不是新闻原文
        counts = Counter(norm_url(u) for _, _, _, urls in raw for u in set(urls))
        footer = {u for u, c in counts.items() if c >= 3 and c / len(raw) >= 0.3}
        for m, text, link, urls in raw:
            urls = [u for u in urls if norm_url(u) not in footer]
            items.append(Item(name, text, link, urls[0] if urls else None, m.date))
        log.info("%s：%d 条", name, len(raw))
    items.sort(key=lambda it: it.ts)
    return items


# ---------- LLM ----------

class LLM:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.client = AsyncOpenAI(
            base_url=cfg["llm_base_url"], api_key=cfg["llm_api_key"] or "none",
            http_client=httpx.AsyncClient(proxy=cfg["llm_proxy"] or None, timeout=180), timeout=180,
            max_retries=0,  # 重试由 ask_json 统一控制
        )
        self.sem = asyncio.Semaphore(int(cfg["llm_concurrency"]))
        # 主模型在前，备用模型依次在后；上游渠道限流或下线（429/503）时自动换下一个
        self.models = list(dict.fromkeys([cfg["llm_model"], *cfg["llm_fallback_models"]]))

    async def chat(self, system: str, user: str, json_mode: bool, model: str | None = None) -> str:
        extra = {"response_format": {"type": "json_object"}} if json_mode else {}
        r = await self.client.chat.completions.create(
            model=model or self.cfg["llm_model"], temperature=0.2,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}], **extra,
        )
        return r.choices[0].message.content or ""

    async def ask_json(self, system: str, user: str) -> dict:
        # 每一轮把所有模型试一遍；都失败才退避等待。等待时占着并发名额，接口过载时整体自动放慢
        delays = [5, 15, 30, 60]
        async with self.sem:
            for attempt in range(len(delays) + 1):
                for model in self.models:
                    try:
                        s = await self.chat(system, user, self.cfg["llm_json_mode"], model)
                        return json.loads(s[s.find("{"):s.rfind("}") + 1])
                    except Exception as e:
                        log.warning("LLM 调用失败（%s）：%s", model, str(e)[:200])
                if attempt == len(delays):
                    break
                log.warning("所有模型都失败（第 %d 轮），%d 秒后重试", attempt + 1, delays[attempt])
                await asyncio.sleep(delays[attempt])
        raise RuntimeError("LLM 连续失败")

    async def close(self):
        await self.client.close()


SCREEN_PROMPT = """你是科技新闻编辑。用户会给你若干条 Telegram 频道消息，每条以 [编号] 开头。逐条按顺序判断：
1. 命中“用户想保留的内容”的，keep=true，即使它带有促销、广告性质。
2. 明确命中“用户不想看的内容”的，keep=false。只是沾边、拿不准的不算命中。
3. 与资讯无关的，keep=false：频道互推、抽奖、闲聊、表情包、没有实质信息的消息。
4. 其余有信息量的消息一律 keep=true。拿不准时保留。
   不要因为几条消息内容相似或重复而丢弃任何一条，去重由后续步骤专门处理。
对 keep=true 的消息，写一个中文浓缩标题：不超过 30 字，陈述核心事实（谁+做了什么），不加 emoji，不用标题党；并从这些分类中选一个：{categories}。

用户想保留的内容（优先于下面的屏蔽规则）：
<<<
{keep_prompt}
>>>

用户不想看的内容：
<<<
{filter_prompt}
>>>

只输出 JSON，每条输入都要有对应输出：
{{"items":[{{"id":1,"keep":true,"title":"...","category":"..."}},{{"id":2,"keep":false}}]}}"""

DEDUP_PROMPT = """下面是同一天从多个 Telegram 频道收集的新闻标题，每行“编号. 标题”。
请找出报道【同一事件】的条目并归为一组。同一公司/产品的不同事件不算同一事件。
例外：同一商家当天的多条补货、上新、促销通知（比如不同地区的同系列云主机补货）视为同一事件合并为一组，合并标题里列出涉及的地区或型号。
只输出含 2 条及以上的组；每个编号最多出现在一个组里；为每组写一个最准确完整的中文合并标题（不超过 30 字）。
只输出 JSON：{"groups":[{"ids":[3,8,15],"title":"..."}]}，没有重复时输出 {"groups":[]}"""


def fallback_title(it: Item) -> str:
    return it.text[:30] + ("…" if len(it.text) > 30 else "")


async def screen(llm: LLM, items: list[Item], cfg: dict) -> tuple[list[Item], list[Item]]:
    cats = cfg["categories"]
    system = SCREEN_PROMPT.format(categories="、".join(cats), keep_prompt=cfg["keep_prompt"].strip() or "（无）",
                                  filter_prompt=cfg["filter_prompt"].strip() or "（无）")

    failed = 0

    async def one(batch: list[Item]):
        nonlocal failed
        user = "\n".join(f"[{i}] ({it.channel}) {it.text[:int(cfg['max_chars'])]}" for i, it in enumerate(batch, 1))
        try:
            res = {r.get("id"): r for r in (await llm.ask_json(system, user)).get("items", []) if isinstance(r, dict)}
        except Exception:
            failed += 1
            res = {}  # 个别批次失败时宁可多留，不丢新闻
        kept, dropped = [], []
        for i, it in enumerate(batch, 1):
            r = res.get(i) or {}
            if r and str(r.get("keep")).lower() in ("false", "0", "no"):
                dropped.append(it)
                continue
            it.title = r.get("title") or fallback_title(it)
            it.category = r.get("category") if r.get("category") in cats else cats[-1]
            kept.append(it)
        return kept, dropped

    size = int(cfg["batch_size"])
    batches = [items[i:i + size] for i in range(0, len(items), size)]
    kept, dropped = [], []
    for k, d in await asyncio.gather(*(one(b) for b in batches)):
        kept += k
        dropped += d
    # 大面积失败时宁可不推送，也不把没整理过的原始消息发出去
    if failed and failed / len(batches) > 0.2:
        raise RuntimeError(f"LLM 筛选有 {failed}/{len(batches)} 批失败，已取消本次日报，请检查 LLM 接口是否过载")
    return kept, dropped


async def dedup(llm: LLM, items: list[Item]) -> list[Story]:
    parent = list(range(len(items)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(a, b):
        parent[find(a)] = find(b)

    # 第一层：同一原文链接直接合并
    seen = {}
    for i, it in enumerate(items):
        if it.url:
            k = norm_url(it.url)
            if k in seen:
                union(i, seen[k])
            else:
                seen[k] = i

    # 第二层：LLM 按事件语义合并
    group_titles = {}
    if len(items) > 1:
        try:
            res = await llm.ask_json(DEDUP_PROMPT, "\n".join(f"{i}. {it.title}" for i, it in enumerate(items, 1)))
        except Exception:
            raise RuntimeError("LLM 去重失败，已取消本次日报，请检查 LLM 接口")
        used = set()
        for g in res.get("groups", []):
            ids = [i - 1 for i in dict.fromkeys(g.get("ids", []))
                   if isinstance(i, int) and 1 <= i <= len(items) and i not in used]
            used.update(i + 1 for i in ids)
            for i in ids[1:]:
                union(i, ids[0])
            if len(ids) >= 2 and g.get("title"):
                group_titles[ids[0]] = (len(ids), g["title"])

    clusters: dict[int, list[int]] = {}
    for i in range(len(items)):
        clusters.setdefault(find(i), []).append(i)

    stories = []
    for members in clusters.values():
        group = [items[i] for i in members]
        rep = random.choice(group)  # 多个来源时随机保留一个，“查看”跳到它在频道里的原始帖子
        titles = [group_titles[i] for i in members if i in group_titles]
        title = max(titles)[1] if titles else rep.title
        category = Counter(it.category for it in group).most_common(1)[0][0]
        sources, names = [], set()
        for it in group:
            if it.channel not in names:
                names.add(it.channel)
                sources.append((it.channel, it.tg_link))
        stories.append(Story(title, category, rep.tg_link, sources, group[0].ts))
    return stories


# ---------- 输出 ----------

def render(day: date, stories: list[Story], cfg: dict) -> list[str]:
    esc = lambda s: html.escape(s, quote=False)
    lines = [f"<b>📰 {esc(cfg['digest_title'])} · {day:%Y-%m-%d}（周{'一二三四五六日'[day.weekday()]}）</b>"]
    n = 0
    for cat in cfg["categories"]:
        group = sorted((s for s in stories if s.category == cat), key=lambda s: (-len(s.sources), s.ts))
        if not group:
            continue
        lines += ["", f"<b>【{esc(cat)}】</b>"]
        for s in group:
            n += 1
            lines.append(f'{n}. {esc(s.title)}  <a href="{html.escape(s.url)}">查看</a>')
    # Telegram 的 4096 字限制只算显示出来的文字（按 UTF-16 计），不算 HTML 标签和链接地址；
    # 另外一条消息里的加粗、链接等格式超过 100 个后，多出来的会失效，所以两者都要算
    def visible(s: str) -> int:
        return len(html.unescape(re.sub(r"<[^>]+>", "", s)).encode("utf-16-le")) // 2

    def entities(s: str) -> int:
        return len(re.findall(r"<(?:a|b|i)[ >]", s))

    chunks, cur, cur_len, cur_ents = [], [], 0, 0
    for line in lines:
        n, e = visible(line) + 1, entities(line)
        if cur and (cur_len + n > TG_LIMIT or cur_ents + e > MAX_ENTITIES):
            chunks.append("\n".join(cur))
            cur, cur_len, cur_ents = [], 0, 0
        cur.append(line)
        cur_len += n
        cur_ents += e
    chunks.append("\n".join(cur))
    return chunks


async def send_bot(cfg: dict, chunks: list[str], chat_id: str | int):
    if not cfg["bot_token"]:
        raise RuntimeError("还没有填写 Bot Token")
    async with httpx.AsyncClient(proxy=cfg["proxy"] or None, timeout=60) as http:
        for text in chunks:
            for attempt in range(6):
                try:
                    r = await http.post(
                        f"https://api.telegram.org/bot{cfg['bot_token']}/sendMessage",
                        json={"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                              "link_preview_options": {"is_disabled": True}},
                    )
                except httpx.TransportError as e:
                    # 代理重启之类的短暂断网，等一会儿再发（最多约 4 分钟）
                    if attempt == 5:
                        raise RuntimeError(f"连不上 Telegram：{e}")
                    log.warning("推送时连接失败，%d 秒后重试：%s", 15 * (attempt + 1), e)
                    await asyncio.sleep(15 * (attempt + 1))
                    continue
                if r.status_code == 429:
                    await asyncio.sleep(r.json().get("parameters", {}).get("retry_after", 5))
                    continue
                if r.status_code != 200:
                    raise RuntimeError(f"Bot 发送失败：{r.json().get('description', r.text)}")
                break
            await asyncio.sleep(1)


def report_path(day: date):
    return DATA / f"digest-{day}.json"


async def run_digest(client: TelegramClient, cfg: dict, day: date, send: bool) -> dict:
    tz = ZoneInfo(cfg["timezone"])
    start = datetime.combine(day, time.min, tz)
    channels = [parse_channel(c) for c in cfg["channels"] if c.strip()]
    if not channels:
        raise RuntimeError("还没有选择要汇总的频道")
    if not cfg["llm_api_key"]:
        raise RuntimeError("还没有填写 LLM API Key")

    t0 = datetime.now()
    items = await collect(client, channels, start, start + timedelta(days=1), int(cfg["min_text_len"]),
                          int(cfg["max_per_channel"]))
    log.info("共采集 %d 条（用时 %d 秒），开始筛选", len(items), (datetime.now() - t0).seconds)
    llm = LLM(cfg)
    try:
        kept, dropped = await screen(llm, items, cfg)
        log.info("保留 %d 条，筛掉 %d 条，开始去重", len(kept), len(dropped))
        stories = await dedup(llm, kept)
    finally:
        await llm.close()
    log.info("去重后 %d 条（累计用时 %d 秒）", len(stories), (datetime.now() - t0).seconds)

    chunks = render(day, stories, cfg)
    if send:
        me = await client.get_me()
        await send_bot(cfg, chunks, cfg["target_chat_id"] or me.id)
        log.info("已推送 %d 条消息", len(chunks))

    order = {c: i for i, c in enumerate(cfg["categories"])}
    stories.sort(key=lambda s: (order.get(s.category, 99), -len(s.sources), s.ts))
    report = {
        "date": str(day),
        "generated_at": datetime.now(tz).strftime("%Y-%m-%d %H:%M"),
        "sent": send,
        "stats": {"total": len(items), "dropped": len(dropped), "stories": len(stories),
                  "seconds": (datetime.now() - t0).seconds},
        "stories": [{"title": s.title, "category": s.category, "url": s.url, "sources": s.sources} for s in stories],
        # 被筛掉的消息也存下来，方便检查和调整筛选规则
        "dropped": [{"channel": it.channel, "text": it.text[:200], "link": it.tg_link} for it in dropped],
    }
    report_path(day).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report
