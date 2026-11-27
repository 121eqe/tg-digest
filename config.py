"""配置：保存在 data/config.json，由网页面板读写；首次启动时从 .env 导入。"""
import json
import os
from pathlib import Path

from dotenv import load_dotenv

BASE = Path(__file__).resolve().parent
DATA = BASE / "data"
CONFIG_FILE = DATA / "config.json"
load_dotenv(BASE / ".env")

DEFAULT_FILTER = """- VPS / 主机促销、优惠码、补货通知、线路测评
- 机场、节点、代理订阅推广
- 加密货币价格行情、币圈喊单
- 明星八卦、娱乐新闻
- 各类“限时免费”“羊毛”“抽奖”
- 只有一句话、没有具体信息的快讯"""

DEFAULTS = {
    "tg_api_id": "",
    "tg_api_hash": "",
    "proxy": "",
    "bot_token": "",
    "target_chat_id": "",
    "llm_base_url": "https://api.deepseek.com",
    "llm_api_key": "",
    "llm_model": "deepseek-chat",
    "llm_fallback_models": [],  # 主模型失败时依次尝试
    "llm_json_mode": True,
    "llm_proxy": "",
    "schedule_enabled": True,
    "run_at": "08:00",
    "timezone": "Asia/Shanghai",
    "digest_title": "科技日报",
    "categories": ["AI", "科技与产品", "软件与开发", "主机与网络", "安全与隐私", "商业与政策", "其他"],
    "channels": [],
    "filter_prompt": DEFAULT_FILTER,
    "keep_prompt": "",
    "batch_size": 40,
    "llm_concurrency": 2,
    "max_chars": 500,
    "min_text_len": 15,
    "max_per_channel": 200,
}
SECRET_KEYS = {"tg_api_hash", "bot_token", "llm_api_key"}


def _from_env() -> dict:
    out = {}
    for k, default in DEFAULTS.items():
        v = os.getenv(k.upper())
        if not v:
            continue
        if isinstance(default, bool):
            out[k] = v.lower() in ("1", "true", "yes")
        elif isinstance(default, int):
            out[k] = int(v)
        elif isinstance(default, list):
            out[k] = [x.strip() for x in v.split(",") if x.strip()]
        else:
            out[k] = v
    return out


def load_config() -> dict:
    if CONFIG_FILE.exists():
        return DEFAULTS | json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    cfg = DEFAULTS | _from_env()
    save_config(cfg)
    return cfg


def save_config(cfg: dict):
    DATA.mkdir(exist_ok=True)
    tmp = CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(CONFIG_FILE)
