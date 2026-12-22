#!/usr/bin/env python3
"""店員通知的共用積木（①地基，2026-12-22）。雲端 line_bot.py 和本機 staff_alert.py 用同一份。

為什麼拆出來：12-22 Mac 睡著，客人 14:28 按候位、店員 14:34 才收到。
改成雲端收到訊息當下就送；本機退成備援，只補雲端沒送成功的。
兩邊要對「哪些要通知、寫什麼、送過沒」講同一種話，所以只寫一次。

這支不讀 .env、不認識租戶檔：金鑰和群組 ID 都由呼叫端給。
⚠️ line_bot_deploy/ 有一份複本，selfcheck 的 MIRRORED 會逐 byte 比對。
"""
from __future__ import annotations

import hashlib
import time
from datetime import datetime, timedelta, timezone

PORTAL = "https://ferryman-portal.pages.dev"
TZ = timezone(timedelta(hours=8))


def kind(rule: "str | None") -> str:
    """seat＝候位／回報人數，cancel＝客人取消候位（系統已回），miss＝系統沒回的，空字串＝不用吵店員。"""
    if rule in ("waitlist", "party"):
        return "seat"
    if rule == "cancel":
        return "cancel"
    return "miss" if not rule or rule == "knowledge" else ""


def summary(seat: int, miss: int, cancel: int = 0) -> str:
    """只講則數，不貼客人名字和原文（12-21 他定）。"""
    parts = ([f"🪑 候位／回報人數 {seat} 則"] if seat else []) + ([f"🚫 取消候位 {cancel} 則"] if cancel else []) + ([f"💬 系統沒回的 {miss} 則"] if miss else [])
    return "【LINE 後台有新訊息】\n" + "\n".join(parts) + f"\n\n到後台看：{PORTAL}"


def mark_key(tid: str, contact_id, text: str) -> str:
    """同一個人同一句話＝同一格（存最後一次送出的時間），表不會一直長。不存原文。"""
    h = hashlib.sha1(f"{contact_id}|{text}".encode("utf-8")).hexdigest()[:16]
    return f"staff_sent:{tid}:{h}"


def mark(tid: str, contact_id, text: str) -> bool:
    import supa
    now = datetime.now(TZ).isoformat(timespec="seconds")
    return supa.upsert("module_status", [{"module_name": mark_key(tid, contact_id, text), "last_run": now,
                                          "status": "sent", "detail": {"at": now}}], "module_name", tenant=tid)


def was_sent(marks: dict, tid: str, contact_id, text: str, created_iso: str) -> bool:
    """marks＝{module_name: 送出時間}。送出時間要晚於這則訊息，才算是「這一則」送過
    （同一個人今天又按一次候位，不能拿昨天的記號抵）。"""
    at = marks.get(mark_key(tid, contact_id, text))
    if not at:
        return False
    p = lambda s: datetime.fromisoformat(s.replace("Z", "+00:00"))
    return p(at) >= p(created_iso) - timedelta(seconds=5)


def send(bot_token: str, chat: str, text: str, tries: int = 3) -> bool:
    """送到 Telegram 群組。失敗重試；錯誤訊息不印網址（網址裡有金鑰）。"""
    import requests
    for i in range(tries):
        try:
            r = requests.post(f"https://api.telegram.org/bot{bot_token}/sendMessage",
                              json={"chat_id": chat, "text": text[:4000], "disable_web_page_preview": True}, timeout=10)
            if r.status_code == 200 and r.json().get("ok"):
                return True
            print(f"[staff_note] Telegram 回 {r.status_code}", flush=True)
            if r.status_code in (400, 401, 403, 404):
                return False
        except Exception as e:
            print(f"[staff_note] Telegram 連不上：{type(e).__name__}", flush=True)
        if i < tries - 1:
            time.sleep(2 * (i + 1))
    return False
