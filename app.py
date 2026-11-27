"""网页控制面板 + 定时任务。运行：python app.py（默认端口 8686）；忘记面板密码：python app.py --reset-password"""
import asyncio
import hashlib
import hmac
import json
import logging
import os
import random
import re
import secrets
import sys
import time as _time
from collections import deque
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from aiohttp import web
from telethon import TelegramClient, errors

import config as C
import digest as D

PORT = int(os.getenv("PANEL_PORT", "8686"))
PANEL_FILE = C.DATA / "panel.json"
SESSIONS_FILE = C.DATA / "sessions.json"
STATE_FILE = C.DATA / "state.json"
STATIC = C.BASE / "static"

log = logging.getLogger("panel")
LOGS: deque[str] = deque(maxlen=1000)


class BufferHandler(logging.Handler):
    def emit(self, record):
        LOGS.append(self.format(record))


class UserError(Exception):
    """展示给用户看的错误。"""


class S:
    client: TelegramClient | None = None
    client_key = None
    login: dict = {}
    lock = asyncio.Lock()
    running: dict | None = None
    last_result: dict | None = None
    sessions: dict[str, float] = {}
    tasks: set = set()


def read_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------- 面板密码 ----------

def hash_pw(pw: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 200_000).hex()


def set_password(pw: str):
    salt = secrets.token_hex(16)
    write_json(PANEL_FILE, {"salt": salt, "hash": hash_pw(pw, salt)})
    S.sessions.clear()
    save_sessions()


# 登录状态存盘，容器重启后不用重新登录面板
def save_sessions():
    now = _time.time()
    write_json(SESSIONS_FILE, {t: exp for t, exp in S.sessions.items() if exp > now})


def check_password(pw: str) -> bool:
    p = read_json(PANEL_FILE, None)
    return bool(p) and hmac.compare_digest(p["hash"], hash_pw(pw, p["salt"]))


def new_session(resp: web.Response):
    token = secrets.token_urlsafe(32)
    S.sessions[token] = _time.time() + 30 * 86400
    save_sessions()
    resp.set_cookie("tgd_session", token, max_age=30 * 86400, httponly=True, samesite="Strict")


def authed(request) -> bool:
    exp = S.sessions.get(request.cookies.get("tgd_session", ""))
    return bool(exp and exp > _time.time())


@web.middleware
async def middleware(request, handler):
    path = request.path
    if path.startswith("/api/") and not path.startswith("/api/auth/") and not authed(request):
        return web.json_response({"error": "未登录"}, status=401)
    try:
        return await handler(request)
    except UserError as e:
        return web.json_response({"error": str(e)}, status=400)
    except web.HTTPException:
        raise
    except Exception as e:
        log.exception("请求出错：%s", path)
        return web.json_response({"error": f"{type(e).__name__}: {e}"}, status=500)


# ---------- Telegram 客户端 ----------

async def get_client(cfg: dict, require_auth: bool = True) -> TelegramClient:
    if not cfg["tg_api_id"] or not cfg["tg_api_hash"]:
        raise UserError("请先在“设置”里填写 Telegram API ID 和 API Hash")
    key = (str(cfg["tg_api_id"]), cfg["tg_api_hash"], cfg["proxy"])
    if S.client and S.client_key != key:
        await S.client.disconnect()
        S.client = None
    if S.client is None:
        C.DATA.mkdir(exist_ok=True)
        S.client = TelegramClient(str(C.DATA / "user"), int(cfg["tg_api_id"]), cfg["tg_api_hash"],
                                  proxy=D.telethon_proxy(cfg["proxy"]), receive_updates=False,
                                  # 代理重启时断线约 1–2 分钟，重连要撑得住
                                  connection_retries=12, retry_delay=10)
        S.client_key = key
    if not S.client.is_connected():
        try:
            await asyncio.wait_for(S.client.connect(), 30)
        except Exception as e:
            raise UserError(f"连接 Telegram 失败，请检查代理设置：{e}")
    if require_auth and not await S.client.is_user_authorized():
        raise UserError("Telegram 账号还没登录，请在“概览”页登录")
    return S.client


async def tg_status(cfg: dict) -> dict:
    if not cfg["tg_api_id"] or not cfg["tg_api_hash"]:
        return {"state": "unconfigured"}
    try:
        client = await get_client(cfg, require_auth=False)
        if not await client.is_user_authorized():
            return {"state": "logged_out", "code_sent": bool(S.login)}
        me = await client.get_me()
        remember_me(me.id)
        name = " ".join(x for x in (me.first_name, me.last_name) if x)
        return {"state": "ok", "name": name, "username": me.username}
    except Exception as e:
        return {"state": "error", "error": str(e)}


# ---------- 任务 ----------

def remember_me(user_id: int):
    """记住登录账号的 id：没填推送目标时，失败通知也要能发给自己，即使那时 Telegram 连不上。"""
    state = read_json(STATE_FILE, {})
    if state.get("me_id") != user_id:
        write_json(STATE_FILE, state | {"me_id": user_id})


async def notify(cfg: dict, text: str):
    chat = cfg["target_chat_id"] or read_json(STATE_FILE, {}).get("me_id")
    if not (cfg["bot_token"] and chat):
        return
    try:
        await D.send_bot(cfg, [text], chat)
    except Exception:
        log.warning("失败通知也没发出去", exc_info=True)


async def job(day: date, send: bool, auto: bool = False):
    async with S.lock:
        cfg = C.load_config()
        S.running = {"date": str(day), "send": send, "started": datetime.now(ZoneInfo(cfg["timezone"])).strftime("%H:%M:%S")}
        log.info("开始生成 %s 的日报（%s）", day, "推送" if send else "仅预览")
        try:
            client = await get_client(cfg)
            try:
                remember_me((await client.get_me()).id)
            except Exception:
                pass
            r = await D.run_digest(client, cfg, day, send)
            st = r["stats"]
            S.last_result = {"ok": True, "date": str(day), "sent": send,
                             "msg": f"{day} 完成：原始 {st['total']} 条，筛掉 {st['dropped']} 条，去重后 {st['stories']} 条，"
                                    f"用时 {st['seconds'] // 60} 分 {st['seconds'] % 60} 秒"
                                    + ("，已推送" if send else "（未推送）")}
        except Exception as e:
            log.exception("日报生成失败")
            S.last_result = {"ok": False, "date": str(day), "msg": f"{day} 失败：{e}"}
            if auto:
                await notify(cfg, f"⚠️ {day} 的日报生成失败：{str(e)[:300]}")
        finally:
            S.running = None


def start_job(day: date, send: bool, auto: bool = False):
    if S.lock.locked():
        raise UserError("已有任务在运行，请稍候")
    t = asyncio.create_task(job(day, send, auto))
    S.tasks.add(t)
    t.add_done_callback(S.tasks.discard)


def next_run(cfg: dict) -> str | None:
    if not cfg["schedule_enabled"]:
        return None
    tz = ZoneInfo(cfg["timezone"])
    now = datetime.now(tz)
    hh, mm = map(int, cfg["run_at"].split(":"))
    t = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if t <= now:
        done = read_json(STATE_FILE, {}).get("last_auto") == str(now.date())
        t = t + timedelta(days=1) if done or now >= t + timedelta(hours=6) else now
    return t.strftime("%Y-%m-%d %H:%M")


async def scheduler():
    while True:
        try:
            cfg = C.load_config()
            now = datetime.now(ZoneInfo(cfg["timezone"]))
            hh, mm = map(int, cfg["run_at"].split(":"))
            due = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            state = read_json(STATE_FILE, {})
            # 到点后 6 小时内都会补跑（比如路由刚好在 8 点重启）
            ready = all(cfg[k] for k in ("tg_api_id", "tg_api_hash", "bot_token", "llm_api_key", "channels"))
            # 配置没填完就先跳过、不记为已执行，填完后在补跑窗口内还能跑
            if (cfg["schedule_enabled"] and ready and due <= now < due + timedelta(hours=6)
                    and state.get("last_auto") != str(now.date()) and not S.lock.locked()):
                write_json(STATE_FILE, state | {"last_auto": str(now.date())})
                start_job(now.date() - timedelta(days=1), send=True, auto=True)
        except Exception:
            log.exception("定时任务出错")
        await asyncio.sleep(30)


# ---------- 接口 ----------

routes = web.RouteTableDef()


@routes.get("/")
async def index(request):
    return web.FileResponse(STATIC / "index.html")


@routes.get("/api/auth/state")
async def auth_state(request):
    return web.json_response({"setup_needed": not PANEL_FILE.exists(), "logged_in": authed(request)})


@routes.post("/api/auth/setup")
async def auth_setup(request):
    if PANEL_FILE.exists():
        raise UserError("已经设置过密码")
    pw = (await request.json()).get("password", "")
    if len(pw) < 6:
        raise UserError("密码至少 6 位")
    set_password(pw)
    resp = web.json_response({"ok": True})
    new_session(resp)
    return resp


@routes.post("/api/auth/login")
async def auth_login(request):
    if not check_password((await request.json()).get("password", "")):
        await asyncio.sleep(1)
        raise UserError("密码错误")
    resp = web.json_response({"ok": True})
    new_session(resp)
    return resp


@routes.post("/api/auth/logout")
async def auth_logout(request):
    S.sessions.pop(request.cookies.get("tgd_session", ""), None)
    save_sessions()
    resp =web.json_response({"ok": True})
    resp.del_cookie("tgd_session")
    return resp


@routes.post("/api/panel/password")
async def panel_password(request):
    body = await request.json()
    if not check_password(body.get("old", "")):
        raise UserError("当前密码错误")
    if len(body.get("new", "")) < 6:
        raise UserError("新密码至少 6 位")
    set_password(body["new"])
    resp = web.json_response({"ok": True})
    new_session(resp)
    return resp


@routes.get("/api/status")
async def status(request):
    cfg = C.load_config()
    return web.json_response({
        "tg": await tg_status(cfg),
        "running": S.running,
        "last_result": S.last_result,
        "next_run": next_run(cfg),
        "yesterday": str(datetime.now(ZoneInfo(cfg["timezone"])).date() - timedelta(days=1)),
        "checks": {
            "telegram_api": bool(cfg["tg_api_id"] and cfg["tg_api_hash"]),
            "bot_token": bool(cfg["bot_token"]),
            "llm_key": bool(cfg["llm_api_key"]),
            "channels": len(cfg["channels"]),
        },
    })


def mask(v: str) -> str:
    return f"已设置（…{v[-4:]}）" if v else ""


@routes.get("/api/config")
async def get_config(request):
    cfg = C.load_config()
    out = {k: v for k, v in cfg.items() if k not in C.SECRET_KEYS}
    out["secrets"] = {k: mask(cfg[k]) for k in C.SECRET_KEYS}
    return web.json_response(out)


@routes.post("/api/config")
async def set_config(request):
    patch = await request.json()
    cfg = C.load_config()
    for k, v in patch.items():
        if k not in C.DEFAULTS:
            continue
        default = C.DEFAULTS[k]
        if k in C.SECRET_KEYS:
            if v:  # 留空表示不修改
                cfg[k] = str(v).strip()
        elif isinstance(default, bool):
            cfg[k] = bool(v)
        elif isinstance(default, int):
            try:
                cfg[k] = max(1, int(v))
            except (TypeError, ValueError):
                raise UserError(f"{k} 必须是数字")
        elif isinstance(default, list):
            if isinstance(v, str):  # 设置页的输入框传来的是“a, b, c”这样的文本
                v = re.split(r"[,，\n]", v)
            cfg[k] = [str(x).strip() for x in v if str(x).strip()]
        else:
            cfg[k] = str(v) if k in ("filter_prompt", "keep_prompt") else str(v).strip()
    if not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", cfg["run_at"]):
        raise UserError("推送时间格式应为 HH:MM，例如 08:00")
    try:
        ZoneInfo(cfg["timezone"])
    except Exception:
        raise UserError("时区无效，例如 Asia/Shanghai")
    if cfg["tg_api_id"] and not str(cfg["tg_api_id"]).isdigit():
        raise UserError("API ID 应该是纯数字")
    for k in ("proxy", "llm_proxy"):
        if cfg[k] and not re.match(r"^(socks5h?|socks4|http)://", cfg[k]):
            raise UserError("代理格式应为 socks5://IP:端口 或 http://IP:端口")
    if not cfg["categories"]:
        raise UserError("至少需要一个分类")
    C.save_config(cfg)
    return web.json_response({"ok": True})


@routes.post("/api/tg/send_code")
async def tg_send_code(request):
    phone = re.sub(r"[\s-]", "", (await request.json()).get("phone", ""))
    if not re.fullmatch(r"\+?\d{6,15}", phone):
        raise UserError("手机号格式不对，需要带国家区号，例如 +8613800000000")
    client = await get_client(C.load_config(), require_auth=False)
    try:
        r = await client.send_code_request(phone)
    except errors.FloodWaitError as e:
        raise UserError(f"操作太频繁，请 {e.seconds} 秒后再试")
    except errors.PhoneNumberInvalidError:
        raise UserError("手机号无效")
    S.login = {"phone": phone, "hash": r.phone_code_hash}
    return web.json_response({"ok": True})


@routes.post("/api/tg/sign_in")
async def tg_sign_in(request):
    body = await request.json()
    client = await get_client(C.load_config(), require_auth=False)
    try:
        if body.get("password"):
            await client.sign_in(password=body["password"])
        else:
            if not S.login:
                raise UserError("请先发送验证码")
            await client.sign_in(phone=S.login["phone"], code=str(body.get("code", "")).strip(),
                                 phone_code_hash=S.login["hash"])
    except errors.SessionPasswordNeededError:
        return web.json_response({"need_password": True})
    except (errors.PhoneCodeInvalidError, errors.PhoneCodeExpiredError):
        raise UserError("验证码错误或已过期")
    except errors.PasswordHashInvalidError:
        raise UserError("两步验证密码错误")
    except errors.FloodWaitError as e:
        raise UserError(f"操作太频繁，请 {e.seconds} 秒后再试")
    S.login = {}
    log.info("Telegram 账号登录成功")
    return web.json_response({"ok": True})


@routes.post("/api/tg/logout")
async def tg_logout(request):
    client = await get_client(C.load_config())
    await client.log_out()
    S.client = None
    log.info("Telegram 账号已退出")
    return web.json_response({"ok": True})


@routes.get("/api/channels")
async def channels(request):
    cfg = C.load_config()
    client = await get_client(cfg)
    selected = {str(D.parse_channel(c)).lower() for c in cfg["channels"]}
    out, found = [], set()
    async for d in client.iter_dialogs():
        if not d.is_channel or d.is_group:
            continue
        username = getattr(d.entity, "username", None)
        key = f"@{username}" if username else str(d.id)
        ident = str(D.parse_channel(key)).lower()
        found.add(ident)
        out.append({"key": key, "title": d.name, "username": username, "selected": ident in selected})
    # 已选但不在订阅列表里的（比如手动填的公开频道）也显示出来
    for c in cfg["channels"]:
        if str(D.parse_channel(c)).lower() not in found:
            out.append({"key": c, "title": c, "username": None, "selected": True, "missing": True})
    return web.json_response(out)


@routes.post("/api/debug/peek")
async def peek(request):
    """排查用：列出某频道最近的原始消息，看哪些会被采集、哪些因为太短/没有文字被跳过。"""
    body = await request.json()
    cfg = C.load_config()
    client = await get_client(cfg)
    tz = ZoneInfo(cfg["timezone"])
    start = datetime.combine(date.fromisoformat(body["date"]), datetime.min.time(), tz)
    end = start + timedelta(days=1)
    ch = D.parse_channel(body["channel"])
    if isinstance(ch, int):
        await client.get_dialogs()
    entity = await client.get_entity(ch)
    out = []
    async for m in client.iter_messages(entity, limit=int(body.get("limit", 30))):
        text = D.message_text(m)[0]
        out.append({"time": m.date.astimezone(tz).strftime("%m-%d %H:%M"), "in_day": start <= m.date < end,
                    "len": len(text), "media": type(m.media).__name__ if m.media else None,
                    "fwd": bool(m.fwd_from), "album": m.grouped_id, "text": text[:80],
                    # 没有文字的消息，列出它实际带了哪些字段，方便判断是什么类型
                    "fields": None if text else sorted(k for k, v in m.to_dict().items()
                                                        if v not in (None, False, [], "", 0) and k != "_")})
    return web.json_response({"title": getattr(entity, "title", str(ch)), "messages": out})


@routes.post("/api/run")
async def run(request):
    body = await request.json()
    try:
        day = date.fromisoformat(body.get("date", ""))
    except ValueError:
        raise UserError("日期格式不对")
    start_job(day, bool(body.get("send")))
    return web.json_response({"ok": True})


@routes.get("/api/reports")
async def reports(request):
    out = []
    for p in sorted(C.DATA.glob("digest-*.json"), reverse=True)[:60]:
        r = read_json(p, None)
        if r:
            out.append({k: r.get(k) for k in ("date", "generated_at", "sent", "stats")})
    return web.json_response(out)


@routes.get("/api/reports/{day}")
async def report(request):
    try:
        day = date.fromisoformat(request.match_info["day"])
    except ValueError:
        raise UserError("日期格式不对")
    r = read_json(D.report_path(day), None)
    if r is None:
        raise UserError("没有这天的日报")
    return web.json_response(r)


@routes.post("/api/reports/{day}/send")
async def resend(request):
    cfg = C.load_config()
    r = read_json(D.report_path(date.fromisoformat(request.match_info["day"])), None)
    if r is None:
        raise UserError("没有这天的日报")
    # “查看”统一跳到某个来源频道的原始帖子（旧日报里存的可能是新闻原文链接）
    stories = [D.Story(s["title"], s["category"], random.choice(s["sources"])[1], [tuple(x) for x in s["sources"]],
                       datetime.now()) for s in r["stories"]]
    chunks = D.render(date.fromisoformat(r["date"]), stories, cfg)
    chat = cfg["target_chat_id"] or (await (await get_client(cfg)).get_me()).id
    await D.send_bot(cfg, chunks, chat)
    return web.json_response({"ok": True})


@routes.get("/api/logs")
async def logs(request):
    return web.json_response(list(LOGS)[-400:])


@routes.post("/api/test/llm")
async def test_llm(request):
    cfg = C.load_config()
    if not cfg["llm_api_key"]:
        raise UserError("还没有填写 LLM API Key")
    llm = D.LLM(cfg)
    try:
        reply = await asyncio.wait_for(llm.chat("你是测试助手。", "只回复两个字：正常", False), 60)
    except Exception as e:
        raise UserError(f"LLM 调用失败：{e}")
    finally:
        await llm.close()
    return web.json_response({"ok": True, "reply": reply.strip()[:100]})


@routes.post("/api/llm/models")
async def llm_models(request):
    # 优先用页面上刚填、还没保存的值，没填的用已保存的配置
    body = await request.json()
    cfg = C.load_config()
    cfg |= {k: body[k].strip() for k in ("llm_base_url", "llm_api_key", "llm_proxy") if body.get(k, "").strip()}
    if not cfg["llm_base_url"]:
        raise UserError("请先填写接口地址")
    llm = D.LLM(cfg)
    try:
        page = await asyncio.wait_for(llm.client.models.list(), 30)
        ids = sorted({m.id for m in page.data})
    except Exception as e:
        raise UserError(f"拉取模型列表失败：{e}")
    finally:
        await llm.close()
    if not ids:
        raise UserError("接口没有返回任何模型")
    return web.json_response({"models": ids})


@routes.post("/api/test/bot")
async def test_bot(request):
    cfg = C.load_config()
    chat = cfg["target_chat_id"]
    if not chat:
        chat = (await (await get_client(cfg)).get_me()).id
    try:
        await D.send_bot(cfg, ["✅ 这是一条测试消息，说明 Bot 推送正常。"], chat)
    except Exception as e:
        raise UserError(f"{e}（如果推送给自己，请先给 bot 发一次 /start）")
    return web.json_response({"ok": True})


async def on_startup(app):
    app["scheduler"] = asyncio.create_task(scheduler())


async def on_cleanup(app):
    app["scheduler"].cancel()
    if S.client:
        await S.client.disconnect()


def main():
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%m-%d %H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for h in (logging.StreamHandler(), BufferHandler()):
        h.setFormatter(fmt)
        root.addHandler(h)
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
    logging.getLogger("telethon").setLevel(logging.WARNING)

    C.DATA.mkdir(exist_ok=True)
    if "--reset-password" in sys.argv:
        PANEL_FILE.unlink(missing_ok=True)
        SESSIONS_FILE.unlink(missing_ok=True)
        print("面板密码已清除，重新打开网页即可设置新密码。")
        return
    C.load_config()
    S.sessions = read_json(SESSIONS_FILE, {}) if PANEL_FILE.exists() else {}
    app = web.Application(middlewares=[middleware])
    app.add_routes(routes)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    log.info("控制面板已启动：http://0.0.0.0:%d", PORT)
    web.run_app(app, port=PORT, print=None)


if __name__ == "__main__":
    main()
