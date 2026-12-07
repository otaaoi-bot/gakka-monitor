#!/usr/bin/env python3
"""警視庁 学科試験 空き枠モニター

- 府中/鮫洲/江東 × 免許証のみ(11)/マイナ・両方(61) の空き枠を巡回して確認
- 空きを見つけたら ntfy でスマホに通知し、AUTO_BOOK=true なら予約まで行う
- 新しい月の予約枠が初めて公開された時刻を state/release_log.md に記録する

標準ライブラリのみで動く(pip install 不要)。
個人情報は環境変数(GitHub Secrets)からのみ読み、ログには出さない。
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

JST = timezone(timedelta(hours=9))
API = "https://license-test-tokyo-prd-police-pref-api.tokyo-madoguchi-yoyaku.com"
SITE = "https://license-test.tokyo-madoguchi-yoyaku.com"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

PLACE_NAMES = {"270": "府中", "280": "鮫洲", "250": "江東"}
COURSE_NAMES = {"11": "免許証のみ", "61": "マイナ免許証/両方"}

STATE_DIR = Path(__file__).parent / "state"
STATE_FILE = STATE_DIR / "state.json"
RELEASE_LOG = STATE_DIR / "release_log.md"


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


# ---- 設定 ---------------------------------------------------------------
PLACES = [p for p in env("PLACES", "270,280,250").split(",") if p]
COURSES = [c for c in env("COURSES", "11,61").split(",") if c]
REQUEST_INTERVAL = float(env("REQUEST_INTERVAL", "30"))  # 1リクエストごとの間隔(秒)
MAX_BACKOFF_SEC = float(env("MAX_BACKOFF_SEC", "1800"))  # 失敗時の待機の上限(秒)
PROBE = ("270", "11")  # 未公開の月は、この1組だけで公開を確認する
MAX_RUNTIME_MIN = float(env("MAX_RUNTIME_MIN", "340"))   # 1回の実行で回し続ける時間
MIN_LEAD_HOURS = float(env("MIN_LEAD_HOURS", "12"))      # これより直前の枠は対象外
EARLIEST_DATE = env("EARLIEST_DATE")                     # 例 20261210(空なら制限なし)
LATEST_DATE = env("LATEST_DATE")                         # 例 20270228(空なら制限なし)
AUTO_BOOK = env("AUTO_BOOK", "false").lower() == "true"
DRY_RUN = "--dry-run" in sys.argv
ONCE = "--once" in sys.argv

NTFY_TOPIC = env("NTFY_TOPIC")
NTFY_SERVER = env("NTFY_SERVER", "https://ntfy.sh")

# 予約者情報(Secrets)
NAME_KANA = env("NAME_KANA")          # 例 メンキョハナコ
BIRTHDAY = env("BIRTHDAY")            # 例 19830801
PHONE = env("PHONE")                  # 例 090xxxxxxxx
GRAD_NO = env("GRAD_NO")              # 卒業証明書番号


def log(msg: str) -> None:
    print(f"[{datetime.now(JST):%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


# ---- 通知 ---------------------------------------------------------------
def notify(title: str, message: str, priority: int = 4, tags: list[str] | None = None) -> None:
    if not NTFY_TOPIC:
        log(f"(通知先未設定) {title}: {message}")
        return
    body = json.dumps({"topic": NTFY_TOPIC, "title": title, "message": message,
                       "priority": priority, "tags": tags or [],
                       "click": f"{SITE}/police-pref-tokyo/index.html?lang=ja"}).encode()
    req = urllib.request.Request(NTFY_SERVER, data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=20).read()
    except Exception as e:  # 通知失敗で監視は止めない
        log(f"通知に失敗: {e}")


# ---- 状態 ---------------------------------------------------------------
def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:
        return {"opened_months": {}, "booked": False, "notified_slots": {}}


def save_state(state: dict) -> None:
    STATE_DIR.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n")


def record_release(state: dict, ym: str, place: str, course: str, n: int) -> None:
    key = f"{ym}/{place}/{course}"
    if key in state["opened_months"]:
        return
    now = datetime.now(JST).strftime("%Y-%m-%d %H:%M")
    state["opened_months"][key] = now
    save_state(state)
    line = (f"| {now} | {ym[:4]}年{int(ym[4:])}月 | {PLACE_NAMES.get(place, place)} | "
            f"{COURSE_NAMES.get(course, course)} | {n}枠 |\n")
    if not RELEASE_LOG.exists():
        RELEASE_LOG.write_text("# 予約枠の公開を検知した時刻\n\n"
                               "| 検知時刻(JST) | 対象月 | 試験場 | 種別 | 枠数 |\n|---|---|---|---|---|\n")
    with RELEASE_LOG.open("a") as f:
        f.write(line)
    log(f"新しい月の枠を検知: {key}")
    notify(f"{ym[:4]}年{int(ym[4:])}月の予約枠が公開されました",
           f"{PLACE_NAMES.get(place)}・{COURSE_NAMES.get(course)}で{n}枠を検知({now})",
           priority=4, tags=["calendar"])


# ---- API ----------------------------------------------------------------
class ApiError(Exception):
    pass


def http(method: str, url: str, payload: dict | None = None) -> dict:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "User-Agent": UA,
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Content-Type": "application/json; charset=UTF-8",
        "Origin": SITE,
        "Referer": f"{SITE}/",
    })
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read().decode("utf-8", "replace")
            status = r.status
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        status = e.code
    except Exception as e:
        raise ApiError(f"通信エラー {type(e).__name__}: {e}")
    try:
        j = json.loads(raw)
    except Exception:
        raise ApiError(f"HTTP {status} 非JSON: {raw[:150]!r}")
    if status >= 400 and not (isinstance(j, dict) and "code" in j):
        raise ApiError(f"HTTP {status}: {raw[:150]}")
    return j


def month_slots(ym: str, place: str, course: str) -> list[dict]:
    url = f"{API}/calgetres?date={ym}&coursecode={course}&placecode={place}&user=pub"
    j = http("GET", url)
    if not isinstance(j, dict) or j.get("code") != "A0001":
        raise ApiError(f"想定外の応答: {json.dumps(j, ensure_ascii=False)[:150]}")
    return j.get("body") or []


def to_fullwidth_digits(s: str) -> str:
    return s.translate(str.maketrans("0123456789", "０１２３４５６７８９"))


def put_reservation(slot: dict, place: str, course: str) -> dict:
    payload = {
        "date": slot["date"],
        "coursecode": course,
        "placecode": place,
        "starttime": slot["starttime"],
        "endtime": slot.get("endtime", ""),
        "license": "",
        "phone": PHONE,
        "birthday": BIRTHDAY,
        "name": NAME_KANA,
        # 公式画面は卒業証明書番号を全角に変換して送っているので合わせる
        "gracer_no": to_fullwidth_digits(GRAD_NO),
    }
    return http("POST", f"{API}/putres", payload)


# ---- 判定 ---------------------------------------------------------------
def target_months(now: datetime) -> list[str]:
    months, d = [], now.replace(day=1)
    end = now + timedelta(days=95)
    while d <= end:
        months.append(f"{d.year}{d.month:02d}")
        d = (d.replace(day=28) + timedelta(days=5)).replace(day=1)
    return months


def usable(slot: dict, now: datetime) -> bool:
    try:
        if int(slot["capacity"]) - int(slot["reservation"]) <= 0:
            return False
        start = datetime.strptime(slot["date"] + slot["starttime"], "%Y%m%d%H%M").replace(tzinfo=JST)
    except Exception:
        return False
    if start < now + timedelta(hours=MIN_LEAD_HOURS):
        return False
    if EARLIEST_DATE and slot["date"] < EARLIEST_DATE:
        return False
    if LATEST_DATE and slot["date"] > LATEST_DATE:
        return False
    return True


def describe(slot: dict, place: str, course: str) -> str:
    d = datetime.strptime(slot["date"], "%Y%m%d")
    wd = "月火水木金土日"[d.weekday()]
    rest = int(slot["capacity"]) - int(slot["reservation"])
    t = slot.get("displaytime") or f"{slot['starttime'][:2]}:{slot['starttime'][2:]}"
    return f"{d.month}/{d.day}({wd}) {PLACE_NAMES.get(place)} {COURSE_NAMES.get(course)} {t} 残り{rest}"


def can_book() -> bool:
    return AUTO_BOOK and all([NAME_KANA, BIRTHDAY, PHONE, GRAD_NO])


def handle_available(state: dict, slots: list[dict], place: str, course: str) -> bool:
    """空き枠を処理。予約が完了したら True。"""
    slots = sorted(slots, key=lambda s: (s["date"], s["starttime"]))
    if can_book() and not state.get("booked"):
        for slot in slots:
            desc = describe(slot, place, course)
            if DRY_RUN:
                log(f"[dry-run] 予約するはずの枠: {desc}")
                return False
            log(f"予約を試行: {desc}")
            try:
                res = put_reservation(slot, place, course)
            except ApiError as e:
                log(f"予約リクエスト失敗: {e}")
                continue
            if res.get("status") == "OK":
                state["booked"] = True
                # 公開リポジトリに残るので受付番号は保存しない(通知でのみ送る)
                state["booking"] = {"slot": desc,
                                    "at": datetime.now(JST).strftime("%Y-%m-%d %H:%M")}
                save_state(state)
                notify("学科試験の予約が完了しました",
                       f"{desc}\n受付番号: {res.get('res_no')}\n"
                       "予約サイトの「予約状況確認」からQRコードを表示して保存してください。",
                       priority=5, tags=["tada"])
                return True
            code = res.get("code")
            if code == "B4002":  # 満席(直前に埋まった)
                log("直前に埋まりました。次の枠へ")
                continue
            # 既に予約あり・入力内容不正などは自動予約を止めて知らせる
            state["auto_book_error"] = code or "unknown"
            save_state(state)
            notify("自動予約できませんでした",
                   f"{desc}\nエラーコード: {code}\n既に予約がある、または入力情報が違う可能性があります。"
                   "自動予約を止めたので、サイトで確認してください。", priority=5, tags=["warning"])
            return True  # これ以上自動予約しない
        return False

    # 通知のみモード(同じ枠は6時間に1回だけ通知)
    now_ts = time.time()
    fresh = []
    for s in slots:
        key = f"{place}/{course}/{s['date']}/{s['starttime']}"
        if now_ts - state["notified_slots"].get(key, 0) > 6 * 3600:
            state["notified_slots"][key] = now_ts
            fresh.append(describe(s, place, course))
    if fresh:
        save_state(state)
        notify("学科試験に空きが出ました", "\n".join(fresh[:8]), priority=5, tags=["rotating_light"])
    return False


# ---- メイン -------------------------------------------------------------
def month_opened(state: dict, ym: str) -> bool:
    return any(k.startswith(ym + "/") for k in state["opened_months"])


def build_plan(state: dict, now: datetime) -> list[tuple[str, str, str]]:
    """1周で問い合わせる (月, 試験場, 種別) の一覧。
    公開済みの月は全組み合わせ、未公開の月は代表1組だけ確認してアクセス数を抑える。"""
    plan = []
    for ym in target_months(now):
        if ym < f"{now.year}{now.month:02d}":
            continue
        if month_opened(state, ym):
            plan += [(ym, p, c) for p in PLACES for c in COURSES]
        else:
            plan.append((ym, *PROBE))
    return plan


def main() -> int:
    state = load_state()
    state.setdefault("opened_months", {})
    state.setdefault("notified_slots", {})
    if state.get("booked") or state.get("auto_book_error"):
        log("予約済み、または自動予約でエラーが出たため監視を停止中です(state/state.json を確認)")
        return 0

    log(f"監視開始 places={PLACES} courses={COURSES} auto_book={can_book()} "
        f"dry_run={DRY_RUN} interval={REQUEST_INTERVAL}s")
    deadline = time.time() + MAX_RUNTIME_MIN * 60
    fail_streak = 0

    def nap(sec: float) -> bool:
        """deadline を超えない範囲で待つ。時間切れなら False。"""
        left = deadline - time.time()
        if left <= 0:
            return False
        time.sleep(min(sec, left))
        return time.time() < deadline

    running = True
    while running:
        now = datetime.now(JST)
        plan = build_plan(state, now)
        log(f"巡回開始: {len(plan)}件")
        for ym, place, course in plan:
            try:
                body = month_slots(ym, place, course)
            except ApiError as e:
                fail_streak += 1
                log(f"取得失敗 {ym}/{place}/{course}: {e} (連続{fail_streak}回)")
                if fail_streak == 5 and not state.get("blocked_since"):
                    state["blocked_since"] = now.strftime("%Y-%m-%d %H:%M")
                    save_state(state)
                    notify("監視が一時停止しています",
                           f"空き状況の取得が続けて失敗しています({e})。"
                           "間隔を空けて自動で再試行し、復旧したら知らせます。",
                           priority=3, tags=["warning"])
                backoff = 5 if ONCE else min(MAX_BACKOFF_SEC, 60 * 2 ** min(fail_streak - 1, 6))
                if not nap(backoff):
                    running = False
                    break
                continue
            if fail_streak or state.get("blocked_since"):
                if state.get("blocked_since"):
                    notify("監視が復旧しました",
                           f"{state['blocked_since']} から続いていた取得失敗が直りました。",
                           priority=3, tags=["white_check_mark"])
                    state.pop("blocked_since", None)
                    save_state(state)
                fail_streak = 0
            if body:
                record_release(state, ym, place, course, len(body))
            avail = [s for s in body if usable(s, now)]
            log(f"{ym} {PLACE_NAMES.get(place)} {COURSE_NAMES.get(course)}: 枠{len(body)} 空き{len(avail)}")
            if avail and handle_available(state, avail, place, course):
                return 0
            if not nap(REQUEST_INTERVAL):
                running = False
                break
        if ONCE:
            break
    # 古い通知履歴を掃除
    cutoff = time.time() - 86400
    state["notified_slots"] = {k: v for k, v in state["notified_slots"].items() if v > cutoff}
    save_state(state)
    log("今回の実行を終了")
    return 0


if __name__ == "__main__":
    sys.exit(main())
