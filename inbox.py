#!/usr/bin/env python3
"""M1 訊息與名單。共用積木第 9 支。

一人公司的第一個水平模組：任何生意都需要「訊息自動接住＋名單自動整理」。
流程六站，這支管前五站：

    接住 → 認人 → 分類 → 回應 → 記錄   （跟進靠排程另外做）

**這支程式不認識任何行業。** 階段名、關鍵字、回覆範本全部來自
租戶設定檔的 inbox 段（行業 preset 打底，見 presets/README.md）。

    import inbox
    r = inbox.handle("line", "U1234", "請問怎麼報名", name="小明")
    # → {"reply": "…", "rule": "challenge", "needs_human": False, ...}

CLI（測試用）：
    python3 inbox.py --dry "請問價格多少"        # 只看分類與回覆，不碰資料庫
    python3 inbox.py --handle "我要報名" --uid test_u1 --name 測試員
    python3 inbox.py --audit                     # 規則體檢：哪幾條是繼承來的、會說出什麼話
    python3 inbox.py --contacts                  # 看名單
    python3 inbox.py --pending                   # 待人工接手的訊息
    TENANT=002 python3 inbox.py --dry "..."      # 換租戶
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    import tenant  # 本機才有；雲端（line_bot_deploy）沒有 tenants/，一律走 cfg 參數
except ImportError:
    tenant = None

TZ = timezone(timedelta(hours=8))


def _now() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


_OPTIONAL = re.compile(r"\{\?(\w+)\}(.*?)\{/\1\}", re.S)


def _render(tpl: str, v: dict) -> str:
    """把 {brand} {link} {name} 換成值。沒有的變數原樣留著，不炸。

    另外支援選擇性區塊 `{?today}今天狀況：{today}。{/today}`——
    那個變數是空的，整段連同標點一起消失。沒有這個，店主哪天沒填
    「今天的狀況」，客人就會收到「今天的狀況：。」這種半句話。
    """
    tpl = _OPTIONAL.sub(
        lambda m: m.group(2) if str(v.get(m.group(1), "")).strip() else "", tpl or "")
    return re.sub(r"\{(\w+)\}", lambda m: str(v.get(m.group(1), m.group(0))), tpl)


def _cfg(tid: str | None, cfg: "dict | None") -> dict:
    """設定來源：呼叫端直接給（雲端從 tenants.config 讀出來傳進來），
    沒給就讀本機租戶檔。雲端沒有 tenants/ 目錄，一定要用 cfg 參數。"""
    if cfg is not None:
        return cfg
    if tenant is None:
        raise RuntimeError("這個環境沒有 tenants/ 目錄，呼叫時必須帶 cfg 參數")
    return tenant.inbox(tid)


# ── 不確定就閉嘴 ────────────────────────────────────────────
# 講錯話比不講貴：客人得到一句自信的錯答案，不會再問第二次，老闆也永遠不知道。
# 以下三種情形一律**不自動回**，改成叫人。判準刻意只用看得到的證據，不猜語意。
FUTURE_WORDS = ("明天", "明日", "後天", "下週", "下星期", "下禮拜", "禮拜", "星期",
                "週一", "週二", "週三", "週四", "週五", "週六", "週日",
                "假日", "連假", "過年", "初一", "初二", "號那天")
# 12-20：「12/25 有公休嗎」被自動回營業時間（等於說那天有開）——日期跟節日也算「問別天」
DATE_RE = re.compile(r"\d{1,2}\s*[/／月]\s*\d{1,2}|聖誕|平安夜|跨年|元旦|除夕|春節|國定假|颱風")
# 回覆裡出現這些字＝那句話講的是「寫死的今天／每天」，客人問別天就會答錯
TIME_FIXED_WORDS = ("今天", "每天", "公休", "營業時間")
UNSURE_REPLY = "訊息收到了，這題我幫你確認一下，馬上回你。"


def _after_ok(after: dict, recent: "dict | set | None") -> bool:
    """規則的 after：這個人 minutes 分鐘內觸發過 rule 才算；unless 那條比它更晚發生就不算
    （12-22：取消之後講「下次我們兩位再來」，不能又回「幫你記下了」）。
    recent＝{規則 id: 幾分鐘前}。分鐘數要逐條比，不能共用最長的那個。"""
    ages = recent if isinstance(recent, dict) else {k: 0 for k in recent or ()}
    age = ages.get(after.get("rule"))
    if age is None or age > int(after.get("minutes", 30)):
        return False
    u = ages.get(after.get("unless")) if after.get("unless") else None
    return u is None or u > age


def _hits(text: str, rules: list, recent: "dict | set | None" = None) -> list:
    """所有命中的規則（不是只有第一條），連同它命中的**所有**關鍵字。

    recent＝{規則 id: 幾分鐘前觸發的}（給 set 就當剛剛）。規則有 "after" 就要先命中過那條才算
    （12-21 不眠：「上次我們5個人來」不該被當成回報人數，只有剛按過候位的才算）。

    原本是「命中第一條就停」，所以「同時像兩件事」的訊息看起來跟
    「明確就是這件事」完全一樣。要判斷有沒有把握，得先知道命中了幾條。
    """
    out = []
    for r in rules:
        if r.get("after") and not _after_ok(r["after"], recent):
            continue
        kws = [kw for kw in (r.get("keywords") or []) if kw and kw in text]
        # 12-18：pattern＝正則（不眠客人回「2位 15分鐘」「C4 1位」，關鍵字列舉不完）
        if not kws and r.get("pattern"):
            m = re.search(r["pattern"], text)
            if m:
                kws = [m.group(0)]
        if kws:
            out.append((r, kws))
    return out


def _same_thing(groups: list) -> bool:
    """這幾條規則是不是在講同一件事：任兩條之間有互為子字串的關鍵字就算。

    ⚠️ 沒有這一關會誤殺：機車行「換機油多少錢」同時命中 quote（多少錢／換機油）
    與 maintain（機油），但那是關鍵字重疊，不是語意模糊——quote 的答案是對的。
    所以要比對**每條命中的全部關鍵字**，不能只挑一個代表。
    """
    for i, a in enumerate(groups):
        for b in groups[i + 1:]:
            if not any(x in y or y in x for x in a for y in b):
                return False
    return True


def _unsure(text: str, hits: list, reply: str) -> str:
    """要不要閉嘴。回傳原因，空字串＝有把握，照常自動回。"""
    # 閉嘴要擋的是「系統講了錯話而沒有人會發現」。要採用的那條本來就會叫人的話，
    # 老闆一定看得到，而它的話術（「留車型和時間」之類）比一句「我確認一下」有用。
    # 這一關刻意放寬——關太緊會讓系統什麼都不敢答，那比答錯更沒價值。
    if hits[0][0].get("notify"):
        return ""
    # wins＝這條自己的 pattern 已經排除模糊講法，同時像別條也照它走
    # （12-22「取消候位」一定同時命中「候位」，不能因此回「我確認一下」）
    if hits[0][0].get("wins"):
        return ""
    if len(hits) > 1 and not _same_thing([kws for _, kws in hits]):
        return "同時命中 " + "／".join(r.get("id", "?") for r, _ in hits[:3])
    kw = max(hits[0][1], key=len)
    if len(kw) < 2 and len(text) > 4:
        return f"只靠單字「{kw}」命中，但客人寫了 {len(text)} 個字"
    if (any(w in text for w in FUTURE_WORDS) or DATE_RE.search(text)) and any(w in reply for w in TIME_FIXED_WORDS):
        return "客人問的是別天，這條回的卻是寫死的今天／每天"
    return ""


def _live_vars(cfg: dict) -> dict:
    """回覆用的變數，扣掉「店主改的值已經過期」的那幾個。

    2026-10-27 不眠深夜咖啡：座位狀態是店員在中樞按的（owner_vars.seat），
    存檔時 portal 一起寫 seat_at。**沒更新的座位狀態比沒有更糟**——
    店員忘了按，三小時前的「還有位子」會一直講下去，客人白跑一趟。
    所以 owner_editable 欄位可以設 ttl_min：超過就當沒填（{?seat}…{/seat} 整段消失），
    沒過期就多給一個 {seat_time}（HH:MM，台北時間）讓回覆講「幾點更新的」。
    沒設 ttl_min 的欄位（例：早餐店的「今天的狀況」）行為不變。"""
    v = dict(cfg.get("vars") or {})
    for f in cfg.get("owner_editable") or []:
        k, ttl = f.get("key"), f.get("ttl_min")
        if not k or not ttl:
            continue
        try:
            at = datetime.fromisoformat(str(v.get(f"{k}_at") or "").replace("Z", "+00:00"))
            if at.tzinfo is None:
                at = at.replace(tzinfo=TZ)
            age = (datetime.now(TZ) - at).total_seconds() / 60
        except ValueError:
            age = None
        if age is None or age > ttl or age < -5:
            v[k] = ""
        else:
            v[f"{k}_time"] = at.astimezone(TZ).strftime("%H:%M")
    return v


def closure(hours: "dict | None", now: "datetime | None" = None) -> "tuple[str, dict]":
    """店休（2026-12-23 不眠 12/25–1/1）。回 (狀態, 那一段)：now＝店休中／soon＝14 天內要休／""＝沒有。
    hours.closed_dates = [{"from":"2026-12-25","to":"2027-01-01","notice":"客人看的那句"}]，頭尾都算休。
    日期過了自動失效，不用記得改回來。座位頁 seats.html、海巡 engage.py 讀同一份。"""
    d = (now or datetime.now(TZ)).astimezone(TZ).date()
    soon: "tuple[str, dict]" = ("", {})
    for c in (hours or {}).get("closed_dates") or []:
        a = datetime.fromisoformat(c["from"]).date()
        b = datetime.fromisoformat(c["to"]).date()
        if a <= d <= b:
            return "now", c
        if d < a <= d + timedelta(days=14) and not soon[0]:
            soon = ("soon", c)
    return soon


_HOLIDAY_MD = (("聖誕", (12, 25)), ("跨年", (12, 31)), ("元旦", (1, 1)))


def _asks_closed_day(text: str, c: dict) -> bool:
    """客人問的日期有沒有落在店休那段（12/28、12月28日、聖誕、跨年、元旦）。"""
    want = {(int(m), int(d)) for m, d in re.findall(r"(\d{1,2})\s*[/／月]\s*(\d{1,2})", text)}
    want |= {md for w, md in _HOLIDAY_MD if w in text}
    d, b = datetime.fromisoformat(c["from"]).date(), datetime.fromisoformat(c["to"]).date()
    while want and d <= b:
        if (d.month, d.day) in want:
            return True
        d += timedelta(days=1)
    return False


def is_open(hours: "dict | None", now: "datetime | None" = None) -> bool:
    """現在是不是營業時間（台北時間）。沒設 hours＝當作一直開著，行為不變。

    格式跟座位表 seats.html 的 openNow() 同一份：{"open":14,"close":24,"closed_weekdays":[0..6]}，
    weekday 0＝週日（JS getDay 的算法）。close 可以超過 24（例 26＝凌晨兩點）。"""
    if not hours or hours.get("open") is None or hours.get("close") is None:
        return True
    n = (now or datetime.now(TZ)).astimezone(TZ)
    if closure(hours, n)[0] == "now":
        return False
    wd = (n.weekday() + 1) % 7                 # Python 週一＝0 → JS 週日＝0
    hr = n.hour + n.minute / 60
    o, c = float(hours["open"]), float(hours["close"])
    if c > 24 and hr < c - 24:                 # 跨午夜：凌晨那段算前一天的營業
        prev = (wd + 6) % 7
        return prev not in (hours.get("closed_weekdays") or [])
    if wd in (hours.get("closed_weekdays") or []):
        return False
    return o <= hr < c


def classify(text: str, tid: str | None = None, cfg: "dict | None" = None,
             now: "datetime | None" = None, recent: "dict | set | None" = None) -> dict:
    """分類＋決定回覆。純函式，不碰資料庫——測試和 --dry 都走這裡。
    recent＝呼叫端查好的「這個人最近觸發過的規則」（見 _recent_rules）。"""
    cfg = _cfg(tid, cfg)
    v = _live_vars(cfg)
    hits = _hits(text, cfg.get("rules") or [], recent)
    if hits:
        hit = hits[0][0]
        # 12-23 店休：規則的 closure＝replace（整句換成店休公告）／append（原句後面補一句）。
        # 收候位的那幾條（有 off_hours_reply）一律 replace。rule 記 <id>_closed，不會叫店員。
        st, c = closure(cfg.get("hours"), now)
        mode = hit.get("closure") or ("replace" if hit.get("off_hours_reply") else "")
        if st and mode:
            if (st == "now" and mode == "replace") or _asks_closed_day(text, c):
                return {"rule": f"{hit.get('id', '')}_closed", "reply": c["notice"],
                        "needs_human": False, "set_stage": "", "add_tags": [], "unsure": ""}
        # 12-20 不眠：休息時間按候位要講「現在沒營業、不收候位」，不能回「幫你排進候位」。
        # 規則有 off_hours_reply 就換那句；rule 記成 <id>_closed，
        # 店員通知（staff_alert 只認 waitlist／party）不會半夜叫人，月報也分得開。
        if hit.get("off_hours_reply") and not is_open(cfg.get("hours"), now):
            return {"rule": f"{hit.get('id', '')}_closed",
                    "reply": _render(hit["off_hours_reply"], v),
                    "needs_human": False, "set_stage": "", "add_tags": [], "unsure": ""}
        reply = _render(hit.get("reply", ""), v)
        why = _unsure(text, hits, reply)
        if why:
            # 沒把握就不冒充有答案：rule 留空，這則會被算進「沒對到你設的問答」，
            # 月報看得到、規則回顧時就知道要補哪一條。階段也不動。
            return {"rule": "", "reply": UNSURE_REPLY, "needs_human": True,
                    "set_stage": "", "add_tags": [], "unsure": why}
        # 店休中：地址、插座照答，後面補店休；快要店休：問營業時間、座位的先提醒
        if reply and (st == "now" and mode == "append"
                      or st == "soon" and hit.get("closure") == "replace"):
            reply = f"{reply}\n\n{c['notice']}"
        return {
            "rule": hit.get("id", ""),
            "reply": reply or None,
            "needs_human": bool(hit.get("notify")),
            "set_stage": hit.get("set_stage", ""),
            "add_tags": list(hit.get("add_tags") or []),
            "drop_tags": list(hit.get("drop_tags") or []),
            "unsure": "",
        }
    fb = cfg.get("fallback") or {}
    return {
        "rule": "",
        "reply": _render(fb.get("reply", ""), v) or None,
        "needs_human": bool(fb.get("notify", True)),
        "set_stage": "",
        "add_tags": [],
        "unsure": "",
    }


# 示範用的假字。開通給真客人之前一句都不准留。
PLACEHOLDERS = ("【示範", "【範例", "TODO", "XXX", "○○", "待填", "佔位", "範例：")


def _fake_words(text: str) -> list:
    """這句話裡有沒有假字或沒填進去的變數。"""
    bad = [f"示範字「{w}」" for w in PLACEHOLDERS if w in text]
    bad += [f"沒填的變數 {m}" for m in re.findall(r"\{[A-Za-z_]\w*\}", text)]
    return bad


# 規則允許出現的欄位。多一個沒見過的鍵＝十之八九是打錯字，而且不會有任何錯誤訊息。
KNOWN_RULE_KEYS = {"id", "keywords", "pattern", "reply", "notify", "set_stage", "add_tags",
                   "drop", "stage", "note", "_note", "off_hours_reply", "after", "drop_tags", "wins", "closure"}


def _recent_rules(channel: str, uid: str, cfg: dict, tid: str | None) -> dict:
    """{規則 id: 這個人最後一次觸發是幾分鐘前}。沒有規則用 after 就不查資料庫。
    查失敗回空的＝寧可不認人數（交給 fallback／店員），也不亂回「幫你記下了」。"""
    need = [r["after"] for r in cfg.get("rules") or [] if r.get("after")]
    if not need:
        return {}
    import supa
    mins = max(int(a.get("minutes", 30)) for a in need)
    try:
        c = supa.select_strict("contacts", f"channel=eq.{channel}&channel_uid=eq.{uid}&select=id",
                               tenant=tid)
        if not c:
            return {}
        since = (datetime.now(TZ) - timedelta(minutes=mins)).isoformat()
        rows = supa.select_strict(
            "conversations",
            f"contact_id=eq.{c[0]['id']}&direction=eq.in&created_at=gte.{since.replace('+', '%2B')}"
            f"&select=matched_rule,created_at", tenant=tid) or []
    except Exception as e:
        print(f"[inbox] 查最近規則失敗：{str(e)[:60]}")
        return {}
    out: dict = {}
    for m in rows:
        if not m.get("matched_rule"):
            continue
        at = datetime.fromisoformat(re.sub(r"\.\d+", "", m["created_at"]).replace("Z", "+00:00"))
        age = max(0.0, (datetime.now(TZ) - at).total_seconds() / 60)
        out[m["matched_rule"]] = min(age, out.get(m["matched_rule"], age))
    return out


def audit(tid: str | None = None, cfg: "dict | None" = None) -> list:
    """開店關卡：把「這個租戶實際會自動說出口的每一句話」攤開來看。

    繼承來的 preset 規則最危險——它會講出這家店根本沒有的東西
    （例：叫沒有圖文選單的店家客人「看選單的購物說明」）。
    開一家新店，這張表要逐條唸過，繼承的不是覆寫就是 drop 掉。
    """
    cfg = _cfg(tid, cfg)
    own = set(cfg.get("_own_ids") or [])
    v = dict(cfg.get("vars") or {})
    out = []
    for r in cfg.get("rules") or []:
        rid = r.get("id", "")
        out.append({
            "id": rid,
            "source": "租戶" if rid in own else "繼承",
            "keywords": list(r.get("keywords") or []),
            "reply": _render(r.get("reply", ""), v),
            "notify": bool(r.get("notify")),
            # 🔴 2026-10-13：寫錯欄位名會**安靜失效**。我自己踩的——規則寫了
            #    `needs_human: true`（那是回傳值的欄位名），程式讀的其實是 `notify`，
            #    結果五條規則看起來有「叫人」，實際上一則都沒進待處理佇列，
            #    而體檢還回報「問題 0 個」。體檢要擋的就是這種假通過。
            "unknown": sorted(set(r) - KNOWN_RULE_KEYS),
        })
    seen: dict = {}
    for row in out:
        warn = []
        for kw in row["keywords"]:
            if len(kw) < 2:
                warn.append(f"「{kw}」太短，會亂命中")
            elif kw in seen:
                warn.append(f"「{kw}」已被上面的 {seen[kw]} 先吃掉")
            else:
                seen[kw] = row["id"]
        row["warn"] = warn
    fb = cfg.get("fallback") or {}
    out.append({
        "id": "(沒命中時)",
        "warn": [],
        "source": "租戶" if (cfg.get("_fallback_own")) else "繼承",
        "keywords": [],
        "reply": _render(fb.get("reply", ""), v),
        "notify": bool(fb.get("notify", True)),
    })
    for row in out:
        row["fake"] = _fake_words(row["reply"])
    return out


def _first_stage(cfg: dict) -> str:
    p = cfg.get("pipeline") or []
    return p[0].get("key", "") if p else ""


def _upsert_contact(channel: str, uid: str, name: str, r: dict,
                    tid: str | None, cfg: dict) -> "int | None":
    """認人。讀→改→寫，所以讀取一律 select_strict（select 失敗回 [] 會做出錯資料）。"""
    import supa
    q = f"channel=eq.{channel}&channel_uid=eq.{uid}"
    rows = supa.select_strict("contacts", q, tenant=tid)
    if rows:
        c = rows[0]
        patch: dict = {"last_seen": _now()}
        if name and not c.get("display_name"):
            patch["display_name"] = name
        if r["set_stage"]:
            patch["stage"] = r["set_stage"]
        tags = list(c.get("tags") or [])
        want = [t for t in tags if t not in (r.get("drop_tags") or [])]
        want += [t for t in r["add_tags"] if t not in want]
        if want != tags:
            patch["tags"] = want
        supa.update("contacts", f"id=eq.{c['id']}", patch, tenant=tid)
        return c["id"]
    supa.insert("contacts", [{
        "channel": channel,
        "channel_uid": uid,
        "display_name": name or "",
        "stage": r["set_stage"] or _first_stage(cfg),
        "tags": r["add_tags"],
        "first_seen": _now(),
        "last_seen": _now(),
    }], tenant=tid)
    rows = supa.select_strict("contacts", q, tenant=tid)
    return rows[0]["id"] if rows else None


def handle(channel: str, uid: str, text: str, name: str = "",
           tid: str | None = None, cfg: "dict | None" = None,
           answerer=None, quiet: bool = False) -> dict:
    """接住一則訊息，跑完認人→分類→回應→記錄，回傳該回什麼。

    呼叫端（LINE webhook、之後的 IG）拿 reply 去回；reply 是 None 就不回。
    quiet=False 且 needs_human=True 時發本機通知；雲端呼叫端傳 quiet=True
    自己用 LINE push 通知（雲端沒有 notify.py）。
    """
    import supa
    cfg = _cfg(tid, cfg)
    r = classify(text, tid, cfg, recent=_recent_rules(channel, uid, cfg, tid))
    # 規則答不出來 → 問知識層。answerer 是呼叫端注入的 `f(question, card) -> str|None`
    # （本機綁 brain.ask、雲端綁 API），這支不認識任何模型。
    # ⚠️ needs_human 保持 True：知識層給的是「有用的資訊」，不是「這題結案了」。
    if answerer and not r["rule"] and r["needs_human"]:
        try:
            a = answerer(text, str(cfg.get("knowledge") or ""))
        except Exception as e:
            print(f"[inbox] 知識層出錯，照原本流程走：{str(e)[:60]}")
            a = None
        if a:
            r = dict(r, reply=a, rule="knowledge")
    cid = _upsert_contact(channel, uid, name, r, tid, cfg)
    supa.insert("conversations", [
        {"contact_id": cid, "direction": "in", "channel": channel,
         "text": text, "matched_rule": r["rule"],
         "needs_human": r["needs_human"], "created_at": _now()},
    ] + ([
        {"contact_id": cid, "direction": "out", "channel": channel,
         "text": r["reply"], "matched_rule": r["rule"],
         "needs_human": False, "created_at": _now()},
    ] if r["reply"] else []), tenant=tid)
    if r["needs_human"] and not quiet:
        try:
            import notify
            who = name or uid
            tname = tenant.resolve(tid) if tenant else (tid or "?")
            why = r.get("unsure") or ""
            reason = f"沒把握（{why}）" if why else f"規則 {r['rule'] or '沒命中'}"
            notify.info("收訊", f"{who}：{text[:60]}",
                        f"租戶 {tname}／{reason}，要人工接手")
        except ImportError:
            pass
    return dict(r, contact_id=cid)


def main() -> int:
    ap = argparse.ArgumentParser(description="M1 訊息與名單")
    ap.add_argument("--dry", metavar="TEXT", help="只分類不落庫")
    ap.add_argument("--handle", metavar="TEXT", help="完整跑一遍（會寫進資料庫）")
    ap.add_argument("--uid", default="test_user", help="測試用的 channel_uid")
    ap.add_argument("--name", default="", help="顯示名稱")
    ap.add_argument("--channel", default="line")
    ap.add_argument("--tenant", default=None, help="租戶（預設看 TENANT 環境變數）")
    ap.add_argument("--after", default="", help="--dry 時假裝這個人最近觸發過的規則，逗號分隔；可寫 waitlist:90＝90 分鐘前")
    ap.add_argument("--audit", action="store_true", help="規則體檢（開店關卡）")
    ap.add_argument("--contacts", action="store_true", help="看名單")
    ap.add_argument("--pending", action="store_true", help="待人工接手的訊息")
    a = ap.parse_args()

    if a.dry:
        print(json.dumps(classify(a.dry, a.tenant, recent={k.split(":")[0]: float((k.split(":") + ["0"])[1]) for k in a.after.split(",") if k}), ensure_ascii=False, indent=2))
        return 0

    if a.handle:
        r = handle(a.channel, a.uid, a.handle, name=a.name, tid=a.tenant, quiet=True)
        print(json.dumps(r, ensure_ascii=False, indent=2))
        return 0

    if a.audit:
        rows = audit(a.tenant)
        inherited = [r for r in rows if r["source"] == "繼承"]
        for r in rows:
            mark = "⚠️ " if r["source"] == "繼承" else "   "
            kw = "、".join(r["keywords"]) or "—"
            print(f"{mark}[{r['source']}] {r['id']:<12} 觸發字：{kw}")
            print(f"        會回：{r['reply'] or '（不回，只通知）'}"
                  f"{'  ＋叫人' if r['notify'] else ''}")
            for w in r.get("warn") or []:
                print(f"        ⚠️ 觸發字 {w}")
            for w in r.get("fake") or []:
                print(f"        ⛔ 這句會對客人說出{w}")
            for k in r.get("unknown") or []:
                print(f"        ⛔ 看不懂的欄位「{k}」——這條規則的這一格**不會生效**，"
                      f"而且不會報錯。可用的只有：{'、'.join(sorted(KNOWN_RULE_KEYS))}")
        bad = sum(len(r.get("warn") or []) for r in rows)
        fake = sum(len(r.get("fake") or []) for r in rows)
        unk = sum(len(r.get("unknown") or []) for r in rows)
        print(f"\n共 {len(rows)} 條，其中 {len(inherited)} 條是行業 preset 繼承來的，"
              f"觸發字問題 {bad} 個，假字 {fake} 句，看不懂的欄位 {unk} 個。")
        if unk:
            print("⛔ 有看不懂的欄位就還不能開通——那格是安靜失效的，改成正確的鍵再跑一次。")
        if fake:
            print("⛔ 有假字就還不能開通——把 vars 換成這家店真的內容再跑一次。")
        if inherited:
            print("繼承的每一條都要唸過：講的是這家店真的有的東西嗎？"
                  "不是就在租戶檔用同 id 覆寫，或加進 drop。")
        return 0

    if a.contacts:
        import supa
        for c in supa.select("contacts", "order=last_seen.desc&limit=30", tenant=a.tenant):
            tags = "、".join(c.get("tags") or [])
            print(f"{c['id']:>4}  {c.get('display_name') or c['channel_uid']:<16} "
                  f"[{c.get('stage','')}]  {tags}")
        return 0

    if a.pending:
        import supa
        for m in supa.select("conversations",
                             "needs_human=eq.true&direction=eq.in&order=created_at.desc&limit=30",
                             tenant=a.tenant):
            print(f"{m['created_at']}  #{m.get('contact_id')}  {m['text'][:60]}")
        return 0

    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
