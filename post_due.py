#!/usr/bin/env python3
"""
One-shot Telegram poster (GitHub Actions ke liye).
Ek baar chalta hai: schedule.json padhta hai, jo items due hain unhe post karta hai,
posted_state.json update karta hai, phir exit.

Env vars: BOT_TOKEN, CHANNEL_ID, TIMEZONE (optional, default Asia/Kolkata)
"""

import asyncio
import hashlib
import json
import logging
import os
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from telegram import Bot
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
CHANNEL_ID = os.environ.get("CHANNEL_ID", "")
SCHEDULE_FILE = Path(os.environ.get("SCHEDULE_FILE", "schedule.json")).resolve()
STATE_FILE = Path(os.environ.get("STATE_FILE", "posted_state.json")).resolve()
TZ = ZoneInfo(os.environ.get("TIMEZONE", "Asia/Kolkata"))

MAX_ATTEMPTS = 3
MISSED_GRACE_MINUTES = 180   # GitHub cron late chalta hai, isliye zyada grace
UPLOAD_TIMEOUT = 180

logging.basicConfig(format="%(asctime)s | %(levelname)s | %(message)s", level=logging.INFO)
log = logging.getLogger("poster")
logging.getLogger("httpx").setLevel(logging.WARNING)


def parse_time(value: str) -> datetime:
    dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=TZ)


def item_id(item: dict) -> str:
    if item.get("id"):
        return str(item["id"])
    raw = f"{item.get('send_at')}|{item.get('type')}|{item.get('text')}|{item.get('file')}"
    return hashlib.sha1(raw.encode()).hexdigest()[:12]


def load_schedule() -> list:
    try:
        data = json.loads(SCHEDULE_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        log.warning("schedule.json nahi mili")
        return []
    except json.JSONDecodeError as e:
        log.error("schedule.json me JSON error: %s", e)
        raise SystemExit(1)  # run fail dikhe taaki GitHub se notification aaye
    items = data.get("items", data) if isinstance(data, dict) else data
    return items if isinstance(items, list) else []


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


def resolve_file(ref: str):
    if ref.lower().startswith(("http://", "https://")):
        return ref
    path = Path(ref)
    if not path.is_absolute():
        path = SCHEDULE_FILE.parent / path
    if not path.exists():
        raise FileNotFoundError(f"File nahi mili: {path}")
    return path


async def send_item(bot: Bot, item: dict) -> None:
    kind = str(item.get("type", "text")).lower()
    parse_mode = item.get("parse_mode")
    common = {"chat_id": CHANNEL_ID, "disable_notification": bool(item.get("silent", False))}

    if kind == "text":
        if not item.get("text"):
            raise ValueError("text item me 'text' chahiye")
        await bot.send_message(
            text=item["text"],
            parse_mode=parse_mode,
            disable_web_page_preview=bool(item.get("disable_preview", False)),
            **common,
        )
        return

    if kind not in {"image", "audio", "voice"}:
        raise ValueError(f"Unknown type: {kind}")
    if not item.get("file"):
        raise ValueError(f"{kind} item me 'file' chahiye")

    media = resolve_file(item["file"])
    caption = item.get("caption") or item.get("text")
    send = {"image": bot.send_photo, "audio": bot.send_audio, "voice": bot.send_voice}[kind]
    arg = {"image": "photo", "audio": "audio", "voice": "voice"}[kind]

    extra = {}
    if kind == "audio":
        if item.get("title"):
            extra["title"] = item["title"]
        if item.get("performer"):
            extra["performer"] = item["performer"]

    timeouts = dict(read_timeout=UPLOAD_TIMEOUT, write_timeout=UPLOAD_TIMEOUT, connect_timeout=30)

    if isinstance(media, Path):
        with media.open("rb") as fh:
            await send(**{arg: fh}, caption=caption, parse_mode=parse_mode, **extra, **common, **timeouts)
    else:
        await send(**{arg: media}, caption=caption, parse_mode=parse_mode, **extra, **common, **timeouts)


async def try_send(bot: Bot, item: dict):
    """Returns (success, permanent_failure, error)."""
    try:
        await send_item(bot, item)
        return True, False, ""
    except RetryAfter as e:
        await asyncio.sleep(float(e.retry_after) + 1)
        return False, False, f"RetryAfter {e.retry_after}"
    except (FileNotFoundError, ValueError) as e:
        return False, True, str(e)
    except (Forbidden, BadRequest) as e:
        return False, True, f"{type(e).__name__}: {e}"
    except (TelegramError, OSError) as e:
        return False, False, f"{type(e).__name__}: {e}"


async def main() -> None:
    if not BOT_TOKEN or not CHANNEL_ID:
        raise SystemExit("BOT_TOKEN aur CHANNEL_ID secrets set karo.")

    now = datetime.now(TZ)
    state = load_state()
    due = []

    for item in load_schedule():
        iid = item_id(item)
        if state.get(iid, {}).get("status") in {"sent", "failed", "missed"}:
            continue
        try:
            when = parse_time(str(item["send_at"]))
        except (KeyError, ValueError) as e:
            log.error("Item %s ka send_at galat: %s", iid, e)
            state[iid] = {"status": "failed", "error": f"bad send_at: {e}"}
            continue
        if when <= now:
            due.append((when, iid, item))

    due.sort(key=lambda x: x[0])
    log.info("Due items: %d", len(due))

    async with Bot(BOT_TOKEN) as bot:
        for when, iid, item in due:
            if now - when > timedelta(minutes=MISSED_GRACE_MINUTES):
                log.warning("MISSED: %s", iid)
                state[iid] = {"status": "missed", "scheduled": when.isoformat()}
                continue

            entry = state.get(iid, {"attempts": 0})
            ok, permanent, err = await try_send(bot, item)
            entry["attempts"] = entry.get("attempts", 0) + 1

            if ok:
                entry.update(status="sent", sent_at=datetime.now(TZ).isoformat())
                log.info("SENT: %s", iid)
            elif permanent or entry["attempts"] >= MAX_ATTEMPTS:
                entry.update(status="failed", error=err)
                log.error("FAILED: %s -> %s", iid, err)
            else:
                entry.update(status="retry", error=err)
                log.warning("Retry %s/%s: %s -> %s", entry["attempts"], MAX_ATTEMPTS, iid, err)

            state[iid] = entry
            await asyncio.sleep(1)

    save_state(state)


if __name__ == "__main__":
    asyncio.run(main())
