#!/usr/bin/env python3
"""脆代營運 → Telegram「行銷管理中心」通知（2026-12-18）。產線區。

他問：「行事曆、表單完成、訪談預約完成，都會傳訊息到這個群組嗎？」→ 這支就是。
12-22 起主力在雲端：Render 的 /tasks/partner_watch，由 cf_keepalive 每 2 分鐘叫一次（Mac 睡著也照送）。
本機這支退成備援：雲端超過 15 分鐘沒跑才接手。狀態兩邊共用 module_status 的 partner_watch 那一格。
⚠️ line_bot_deploy/ 有一份複本（selfcheck MIRRORED 逐 byte 比對）。
每 2 分鐘用夥伴站的唯讀金鑰（.env HQ_READ）讀業主名單與訪談行事曆，跟上次比：
  📝 業主送出表單
  📅 新約／改約一場（免費諮詢或訪談）
  ⏰ 明天有約（前一天 10 點後發一次，內容同行事曆那行；每場只提醒一次）
第一次跑只記狀態不發（不然會把舊資料全部當新的轟炸群組）。

    python3 partner_watch.py --dry     # 印出這次會發什麼，不發、不記
    python3 partner_watch.py           # 排程用
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
TZ = timezone(timedelta(hours=8))
STATE = "partner_watch"      # module_status 的格子名
TAKEOVER = 15 * 60           # 秒；雲端這麼久沒跑，本機才接手
KIND = {"consult": "免費諮詢", "interview": "訪談"}
PLACE = {"face": "面對面", "video": "視訊"}
WD = "一二三四五六日"
REMIND_HOUR = 10   # 前一天幾點後發「明天提醒」
ATTEND = {"both": "兩個人一起", "stanley": "Stanley 到", "martin": "Martin 到"}


def _env(k: str) -> str:
    if os.environ.get(k):                # 雲端走環境變數
        return os.environ[k].strip()
    p = ROOT / ".env"
    for line in p.read_text(encoding="utf-8").splitlines() if p.exists() else []:
        if line.startswith(k + "="):
            return line.split("=", 1)[1].strip()
    return ""


_BASE = ""


def _base() -> str:
    """夥伴站網址。住在 module_status 那一格的 detail.base——雲端那份程式在公開 repo，不寫死在這裡。"""
    global _BASE
    if not _BASE:
        _BASE = ((_load() or {}).get("base") or "").rstrip("/")
        if not _BASE:
            raise RuntimeError("module_status partner_watch 沒有 base（夥伴站網址）")
    return _BASE


def _get(path: str):
    import requests
    r = requests.get(_base() + path, headers={"x-hq-read": _env("HQ_READ")}, timeout=20)
    if r.status_code == 403:
        return None            # 行事曆那支還沒放行（PR #11 沒合併）——名單照樣通知
    r.raise_for_status()
    return r.json()


def _when(at: str) -> str:
    d = datetime.strptime(at, "%Y-%m-%dT%H:%M")
    return f"{d.month}/{d.day}（{WD[d.weekday()]}）{at[11:]}"


def _load() -> "dict | None":
    """讀不到（連線失敗）會丟例外，不會回空的——把「不知道」當成「第一次跑」會漏通知。"""
    import supa
    rows = supa.select_strict("module_status", f"module_name=eq.{STATE}&select=detail", tenant="*")
    return rows[0]["detail"] if rows else None


def _save(st: dict, by: str) -> bool:
    import supa
    now = datetime.now(TZ).isoformat(timespec="seconds")
    st = dict(st, by=by, ran_at=now, **({"cloud_at": now} if by == "cloud" else {}))
    return supa.upsert("module_status", [{"module_name": STATE, "last_run": now, "status": "ok", "detail": st}], "module_name")


def _age(iso: "str | None") -> float:
    return (datetime.now(TZ) - datetime.fromisoformat(iso)).total_seconds() if iso else 1e9


def _claim(gap: int = 60) -> bool:
    """搶這一趟：資料庫端一次比對＋改寫，同時來兩個只有一個成功。
    12-22 審查抓到：/tasks/partner_watch 誰都叫得到、Render 又有兩個 worker，先讀再寫擋不住重複送。"""
    import requests
    import supa
    now = datetime.now(TZ)
    cut = (now - timedelta(seconds=gap)).isoformat(timespec="seconds").replace("+", "%2B")
    r = requests.patch(f"{supa.URL}/rest/v1/module_status?module_name=eq.{STATE}_lock&last_run=lt.{cut}",
                       headers=supa._headers("return=representation"),
                       data=json.dumps({"last_run": now.isoformat(timespec="seconds")}), timeout=10)
    r.raise_for_status()
    return bool(r.json())


def check(dry: bool, by: str = "mac") -> int:
    import staff_note
    saved = _load()
    if not dry and saved:
        if by == "mac" and _age(saved.get("cloud_at")) < TAKEOVER:
            print("雲端有在跑，本機不用動")
            return 0
    if not dry:
        if not _claim():
            print("一分鐘內跑過了，跳過")
            return 0
        saved = _load()          # 搶到之後再讀一次，拿到的才是上一趟寫完的狀態
    owners = (_get("/api/th/list") or {}).get("list") or []
    cal_j = _get("/api/th/cal")
    cal = (cal_j or {}).get("list") or []
    name = {o["id"]: o.get("name") or "業主" for o in owners}
    first = saved is None
    st = json.loads(json.dumps(saved)) if saved else {"status": {}, "ev": {}, "remind": []}
    msgs = []

    for o in owners:
        if o.get("status") == "submitted" and st["status"].get(o["id"]) != "submitted":
            msgs.append(f"📝 {o.get('name')} 填完表單了（{o.get('pct', 0)}%，見面再聊 {o.get('later', 0)} 題）→ 可以約訪談")
        st["status"][o["id"]] = o.get("status")

    now = datetime.now(TZ)
    tomorrow = (now + timedelta(days=1)).strftime("%Y-%m-%d")
    remind_ok = now.hour >= REMIND_HOUR   # 12-19：原本跨午夜 00:00 就發，沒人看得到 → 改前一天 10 點後才發
    for e in cal:
        who = name.get(e.get("oid")) or e.get("who") or "（沒寫是誰）"
        sig = f"{e['at']}|{e.get('kind')}|{e.get('place')}|{e.get('attend', 'both')}"
        old = st["ev"].get(e["id"])
        line = f"{KIND.get(e.get('kind'), '')}｜{who}｜{_when(e['at'])}｜{PLACE.get(e.get('place'), '')}｜{ATTEND.get(e.get('attend') or 'both')}" + (f"｜{e['note']}" if e.get("note") else "")
        if old is None:
            msgs.append(f"📅 新約：{line}（{e.get('by', '')} 約的）")
        elif old != sig:
            msgs.append(f"📅 改時間：{line}")
        st["ev"][e["id"]] = sig
        if e["at"].startswith(tomorrow) and e["id"] not in st["remind"]:
            if old is None:            # 今天才約明天的：剛剛那則「新約」就是通知，不再重複
                st["remind"].append(e["id"])
            elif remind_ok:
                msgs.append(f"⏰ 明天提醒：{line}\n　今天先看訪談手冊、AI 重點讀好")
                st["remind"].append(e["id"])
    if cal_j is not None:
        live = {e["id"] for e in cal}
        st["ev"] = {k: v for k, v in st["ev"].items() if k in live}
    st["remind"] = st["remind"][-200:]

    if first and not dry:
        _save(st, by)
        print(f"第一次跑：記下 {len(owners)} 家業主、{len(cal)} 場約，不發通知" + ("（行事曆還讀不到，等 PR #11）" if cal_j is None else ""))
        return 0
    if not msgs:
        print("沒有新的")
    else:
        text = "【脆代營運】\n" + "\n".join(msgs) + f"\n\n行事曆：{_base()}/flow#cal"
        if dry:
            print(text)
            return 0
        # 先記再送：反過來的話，記不進去就會每 2 分鐘重發同一則到群組
        if not _save(st, by):
            print("🔴 狀態寫不進去，這次先不送")
            return 1
        tok, chat = _env("TELEGRAM_BOT_TOKEN"), _env("TELEGRAM_MARKETING_CHAT")
        if not (tok and chat and staff_note.send(tok, chat, text)):
            print("🔴 送不到行銷管理中心，狀態退回，下一趟再送")
            _save(saved, by + "_failed")     # 不更新 cloud_at，本機 15 分鐘後會接手
            return 1
        print(f"✅ 行銷管理中心 {len(msgs)} 則")
        return 0
    if not dry:
        _save(st, by)
    return 0


def agenda(days: int = 35) -> str:
    """行程表：從今天起 days 天內所有的約（12-18 他：管理中心要我發行程表）。"""
    owners = (_get("/api/th/list") or {}).get("list") or []
    name = {o["id"]: o.get("name") or "業主" for o in owners}
    now = datetime.now(TZ)
    lo, hi = now.strftime("%Y-%m-%dT00:00"), (now + timedelta(days=days)).strftime("%Y-%m-%dT23:59")
    cal = sorted((e for e in ((_get("/api/th/cal") or {}).get("list") or []) if lo <= e.get("at", "") <= hi),
                 key=lambda e: e["at"])
    out = [f"【脆代營運】🗓 行程表（{now.month}/{now.day} 起一個月）", ""]
    for e in cal:
        who = name.get(e.get("oid")) or e.get("who") or "（沒寫是誰）"
        out.append(f"・{_when(e['at'])}　{KIND.get(e.get('kind'), '')}｜{who}")
        out.append(f"　{PLACE.get(e.get('place'), '')}｜{ATTEND.get(e.get('attend') or 'both')}"
                   + (f"｜{e['note']}" if e.get("note") else ""))
    if not cal:
        out.append("這一個月還沒有約。")
    out += ["", f"行事曆：{_base()}/flow#cal"]
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--agenda", action="store_true", help="把一個月行程表發到行銷管理中心")
    a = ap.parse_args()
    if a.agenda:
        import tg
        txt = agenda()
        print(txt)
        return 0 if a.dry or tg.send_to(_env("TELEGRAM_MARKETING_CHAT"), txt) else 1
    return check(a.dry)


if __name__ == "__main__":
    sys.exit(main())
