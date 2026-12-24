"""STDI (Shizuoka Train Delay Information)

静岡県内を通る鉄道6路線の運行情報を取得し、状態が変化したときと
朝夕の定時に LINE 公式アカウントへブロードキャスト通知する。

情報源について:
- JR東海・JR東日本の運行情報ページは JavaScript で描画されるため、
  requests で HTML を取得しても路線名や状態が含まれていない
  (旧版はこれを「平常運転」と誤判定していた)。そのため JR の4路線は
  サーバー側で描画される Yahoo!路線情報の運行情報テーブルを使う。
- 静岡鉄道・伊豆箱根鉄道は公式サイトの本文から取得する。
  判定できない場合は「平常運転」と決めつけず「取得失敗」とする。
"""

import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime
from html.parser import HTMLParser
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import requests

STATE_FILE = "last_status.json"
STATE_VERSION = 2
TIMEZONE = ZoneInfo("Asia/Tokyo")
LINE_BROADCAST_URL = "https://api.line.me/v2/bot/message/broadcast"

# 定時通知の目標時刻と、遅れて実行されても送る猶予。
# GitHub Actions の schedule は数分〜数十分遅れたり欠落したりするため、
# 旧版の「6:48〜6:58 の間に実行された場合だけ」という幅では
# ほとんどの日で定時通知が送られていなかった。
TIME_SIGNALS = [
    ("morning", 6 * 60 + 28, 8 * 60),    # 6:28 目標、8:00 未満まで
    ("evening", 17 * 60 + 28, 19 * 60),  # 17:28 目標、19:00 未満まで
]

TARGET_LINES = {
    "東海道本線": {
        "section": "熱海〜豊橋",
        "source": "Yahoo!路線情報",
        "yahoo_area": 5,
        "yahoo_name": "東海道本線[熱海～豊橋]",
    },
    "身延線": {
        "section": "富士〜西富士宮",
        "source": "Yahoo!路線情報",
        "yahoo_area": 5,
        "yahoo_name": "身延線",
    },
    "御殿場線": {
        "section": "沼津〜国府津",
        "source": "Yahoo!路線情報",
        "yahoo_area": 5,
        "yahoo_name": "御殿場線",
    },
    "静岡鉄道 静岡清水線": {
        "section": "新清水〜新静岡",
        "source": "静岡鉄道",
        "official": "shizutetsu",
    },
    "伊豆箱根鉄道 駿豆線": {
        "section": "三島〜修善寺",
        "source": "伊豆箱根鉄道",
        "official": "izuhakone",
    },
    "伊東線": {
        "section": "熱海〜伊東",
        "source": "Yahoo!路線情報",
        "yahoo_area": 4,
        "yahoo_name": "伊東線",
    },
}

URLS = {
    "yahoo_area_5": "https://transit.yahoo.co.jp/diainfo/area/5",
    "yahoo_area_4": "https://transit.yahoo.co.jp/diainfo/area/4",
    "shizutetsu": "https://train.shizutetsu.co.jp/news/newslist/important",
    "izuhakone": "https://www.izuhakone.co.jp/sunzudaiyu/",
}

STATUS_NORMAL = "平常運転"
STATUS_DELAY = "遅延"
STATUS_SUSPENDED = "運転見合わせ"
STATUS_CANCELLED = "運休"
STATUS_RESUMED = "運転再開"
STATUS_OTHER = "その他"
STATUS_FAILED = "取得失敗"


# ---------------------------------------------------------------------------
# 取得・HTML 解析 (標準ライブラリのみ)
# ---------------------------------------------------------------------------

def fetch_html(url, attempts=2):
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; STDI/2.0; train-status-line-bot)",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
        "Cache-Control": "no-cache",
    }
    last_error = None
    for attempt in range(attempts):
        try:
            res = requests.get(url, headers=headers, timeout=20)
            if res.status_code == 429 or res.status_code >= 500:
                raise requests.HTTPError(
                    f"{res.status_code} {res.reason} for url: {url}", response=res
                )
            res.raise_for_status()
            content_type = res.headers.get("Content-Type", "")
            if "charset=" not in content_type.lower():
                res.encoding = res.apparent_encoding or "utf-8"
            return res.text
        except requests.RequestException as e:
            last_error = e
            status = getattr(getattr(e, "response", None), "status_code", None)
            # 403/404 など再試行しても変わらないものは即座に諦める
            if status is not None and status != 429 and status < 500:
                raise
            if attempt + 1 < attempts:
                time.sleep(2)
    raise last_error


class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self._skip += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip and data.strip():
            self.parts.append(data.strip())


def html_to_text(html):
    parser = _TextExtractor()
    parser.feed(html or "")
    return clean_text(" ".join(parser.parts))


class _TableExtractor(HTMLParser):
    """<tr> ごとに [(セル本文, セル内最初のリンクURL), ...] を集める。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows = []
        self._row = None
        self._cell_parts = None
        self._cell_href = None
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self._skip += 1
        elif tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell_parts = []
            self._cell_href = None
        elif tag == "a" and self._cell_parts is not None and self._cell_href is None:
            self._cell_href = dict(attrs).get("href")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript") and self._skip:
            self._skip -= 1
        elif tag in ("td", "th") and self._row is not None and self._cell_parts is not None:
            self._row.append((clean_text(" ".join(self._cell_parts)), self._cell_href))
            self._cell_parts = None
            self._cell_href = None
        elif tag == "tr" and self._row is not None:
            if self._row:
                self.rows.append(self._row)
            self._row = None

    def handle_data(self, data):
        if not self._skip and self._cell_parts is not None and data.strip():
            self._cell_parts.append(data.strip())


def clean_text(text):
    if not text:
        return ""
    return re.sub(r"\s+", " ", str(text)).strip()


def _normalize_name(name):
    return clean_text(name).replace("〜", "～").replace("~", "～").replace(" ", "")


# ---------------------------------------------------------------------------
# 状態・理由の判定
# ---------------------------------------------------------------------------

def normalize_status(text):
    text = clean_text(text)
    if not text:
        return "不明"

    resumed = any(
        word in text
        for word in [
            "運転を再開しました",
            "運転再開しました",
            "運転を再開しております",
            "運転を再開しています",
            "順次運転を再開",
            "運転を再開し",
        ]
    )
    if resumed:
        # 再開後も遅れ・運休が残っている場合はそちらを状態とする
        if any(word in text for word in ["遅れ", "遅延", "運休"]):
            return STATUS_DELAY
        return STATUS_RESUMED

    if any(
        word in text
        for word in ["運転見合わせ", "運転を見合わせ", "見合わせており", "見合わせています"]
    ):
        return STATUS_SUSPENDED
    if any(word in text for word in ["列車遅延", "ダイヤ乱れ", "遅延", "遅れ"]):
        return STATUS_DELAY
    if "運休" in text:
        return STATUS_CANCELLED
    if any(
        word in text
        for word in [
            "平常運転",
            "平常通り",
            "平常どおり",
            "通常どおり",
            "通常通り",
            "ほぼ平常",
            "情報はありません",
        ]
    ):
        return STATUS_NORMAL
    return STATUS_OTHER


def extract_reason(text, status=None):
    text = clean_text(text)
    text = re.sub(r"（[^）]*掲載）", "", text).strip()
    if status is None:
        status = normalize_status(text)
    if status == STATUS_NORMAL or not text:
        return ""

    for sentence in re.split(r"。", text):
        m = re.search(r"([^、。]{2,60}?(?:の影響|のため|により))", sentence)
        if m:
            reason = m.group(1).strip(" 、")
            # 「駿豆線は大雨の影響」のような主語部分を取り除く
            if "は" in reason and len(reason.rsplit("は", 1)[1]) >= 3:
                reason = reason.rsplit("は", 1)[1]
            return reason

    delays = [int(x) for x in re.findall(r"(\d+)分遅れ", text)]
    if delays:
        return f"一部列車に遅れ（最大{max(delays)}分程度）"

    first = re.split(r"。", text)[0].strip()
    if first and "情報はありません" not in first:
        return first[:60]
    return "詳細は公式情報をご確認ください"


def extract_resume_time(text):
    text = clean_text(text)
    patterns = [
        r"再開見込[み]*[:： ]*(\d{1,2}時(?:\d{2}分)?頃)",
        r"再開予定[:： ]*(\d{1,2}時(?:\d{2}分)?頃)",
        r"運転再開は[:： ]*(\d{1,2}時(?:\d{2}分)?頃)",
        r"(\d{1,2}時(?:\d{2}分)?頃)(?:に|の)?(?:運転)?再開",
        r"再開[^。]{0,16}?(\d{1,2}時(?:\d{2}分)?頃)",
    ]
    for pattern in patterns:
        m = re.search(pattern, text)
        if m:
            return m.group(1)
    return "未定または記載なし"


def make_record(line_name, status, raw_text, detail_text=None):
    info = TARGET_LINES[line_name]
    detail = clean_text(detail_text if detail_text is not None else raw_text)
    return {
        "line": line_name,
        "section": info["section"],
        "source": info["source"],
        "status": status,
        "reason": extract_reason(detail, status),
        "resume_time": extract_resume_time(detail) if status == STATUS_SUSPENDED else "",
        "raw_text": clean_text(raw_text),
    }


def failure_record(line_name):
    info = TARGET_LINES[line_name]
    return {
        "line": line_name,
        "section": info["section"],
        "source": info["source"],
        "status": STATUS_FAILED,
        "reason": "運行情報を取得できませんでした",
        "resume_time": "",
        "raw_text": "",
    }


# ---------------------------------------------------------------------------
# Yahoo!路線情報 (JR 4路線)
# ---------------------------------------------------------------------------

_YAHOO_STATUS_MAP = [
    ("運転見合わせ", STATUS_SUSPENDED),
    ("列車遅延", STATUS_DELAY),
    ("ダイヤ乱れ", STATUS_DELAY),
    ("遅延", STATUS_DELAY),
    ("運休", STATUS_CANCELLED),
    ("平常運転", STATUS_NORMAL),
    ("その他", STATUS_OTHER),
]


def parse_yahoo_area(html, line_names):
    """エリアページの表から対象路線の行を取り出す。

    戻り値: {路線名: {"status_cell": 状況欄, "detail": 詳細欄, "href": 詳細URL}}
    """
    wanted = {
        _normalize_name(TARGET_LINES[name]["yahoo_name"]): name for name in line_names
    }
    parser = _TableExtractor()
    parser.feed(html or "")

    found = {}
    for row in parser.rows:
        if len(row) < 2:
            continue
        line_name = wanted.get(_normalize_name(row[0][0]))
        if not line_name or line_name in found:
            continue
        found[line_name] = {
            "status_cell": row[1][0],
            "detail": row[2][0] if len(row) > 2 else "",
            "href": row[0][1],
        }
    return found


def parse_yahoo_detail(html, status_cell):
    """路線詳細ページから状況の説明文だけを取り出す (つぶやき欄は除く)。"""
    text = html_to_text(html)
    text = text.split("に関するつぶやき")[0]
    # 「○月○日 ○時○分更新」の後にある状況欄から先を読む
    update = re.search(r"更新", text)
    segment = text[update.end():] if update else text
    status_word = re.sub(r"（他\d+件）", "", status_cell or "").strip()
    if status_word and status_word in segment:
        segment = segment.split(status_word, 1)[1]
    segment = segment.replace("路線を登録", " ").replace("迂回ルート検索", " ")
    segment = re.sub(r"（[^）]*掲載）", "", segment)
    return clean_text(segment)[:400]


def get_yahoo_status(area, line_names):
    area_url = URLS[f"yahoo_area_{area}"]
    html = fetch_html(area_url)
    rows = parse_yahoo_area(html, line_names)

    results = {}
    for line_name in line_names:
        row = rows.get(line_name)
        if row is None:
            # 表に路線が無い場合は平常と決めつけず取得失敗にする
            print(f"{line_name}: Yahoo!路線情報の表に路線が見つかりませんでした")
            results[line_name] = failure_record(line_name)
            continue

        status = STATUS_OTHER
        for word, mapped in _YAHOO_STATUS_MAP:
            if word in row["status_cell"]:
                status = mapped
                break
        else:
            status = normalize_status(row["detail"])

        detail = row["detail"]
        if status != STATUS_NORMAL and row["href"]:
            try:
                detail_html = fetch_html(urljoin(area_url, row["href"]))
                full_detail = parse_yahoo_detail(detail_html, row["status_cell"])
                if full_detail:
                    detail = full_detail
            except Exception as e:
                print(f"{line_name}: 詳細ページ取得エラー (一覧の詳細で代替): {e}")

        raw = f"{TARGET_LINES[line_name]['yahoo_name']} {row['status_cell']} {detail}"
        results[line_name] = make_record(line_name, status, raw, detail)
    return results


# ---------------------------------------------------------------------------
# 静岡鉄道・伊豆箱根鉄道 (公式サイト)
# ---------------------------------------------------------------------------

def parse_shizutetsu(html):
    """運行情報欄の文を取り出す。判定できなければ None。"""
    text = html_to_text(html)
    m = re.search(
        r"運行情報\s*\d{4}\.\d{1,2}\.\d{1,2}\s*\d{1,2}:\d{2}\s*現在\s*(.+?)\s*ホーム",
        text,
    )
    if m:
        return clean_text(m.group(1))
    if "通常どおり運行" in text or "通常通り運行" in text:
        return "静鉄電車は通常どおり運行しております。"
    return None


def get_shizutetsu_status():
    line_name = "静岡鉄道 静岡清水線"
    segment = parse_shizutetsu(fetch_html(URLS["shizutetsu"]))
    if not segment:
        return {line_name: failure_record(line_name)}
    return {line_name: make_record(line_name, normalize_status(segment), segment)}


def parse_izuhakone(html):
    """駿豆線の運行状況を述べた文を取り出す。判定できなければ None。

    旧版は「駿豆線」から500字を切り取っていたため、平常運転の文の後に
    続く大雄山線の運休お知らせ等を拾って誤判定していた。ここでは
    「運行状況」欄の中で、駿豆線の状態を述べた1文だけを使う。
    """
    text = html_to_text(html)
    idx = text.find("運行状況")
    segment = text[idx:idx + 1500] if idx != -1 else text
    status_words = ["平常", "見合わせ", "遅れ", "遅延", "運休", "再開", "通常どおり", "通常通り"]
    for m in re.finditer(r"(駿豆線(?:・大雄山線)?(?:は|ともに|では)[^。]*。)", segment):
        sentence = clean_text(m.group(1))
        if any(word in sentence for word in ["お知らせ", "工事", "臨時列車", "改良"]):
            continue
        if any(word in sentence for word in status_words):
            return sentence
    return None


def get_izuhakone_status():
    line_name = "伊豆箱根鉄道 駿豆線"
    segment = parse_izuhakone(fetch_html(URLS["izuhakone"]))
    if not segment:
        return {line_name: failure_record(line_name)}
    return {line_name: make_record(line_name, normalize_status(segment), segment)}


def get_all_status():
    fetchers = [
        (["東海道本線", "身延線", "御殿場線"],
         lambda: get_yahoo_status(5, ["東海道本線", "身延線", "御殿場線"])),
        (["伊東線"], lambda: get_yahoo_status(4, ["伊東線"])),
        (["静岡鉄道 静岡清水線"], get_shizutetsu_status),
        (["伊豆箱根鉄道 駿豆線"], get_izuhakone_status),
    ]

    collected = {}
    for line_names, fetcher in fetchers:
        try:
            collected.update(fetcher())
        except Exception as e:
            print(f"取得エラー ({', '.join(line_names)}): {e}")
            for line_name in line_names:
                collected[line_name] = failure_record(line_name)

    return {name: collected.get(name) or failure_record(name) for name in TARGET_LINES}


# ---------------------------------------------------------------------------
# 状態ファイル
# ---------------------------------------------------------------------------

def default_state():
    return {
        "state_version": STATE_VERSION,
        "initialized": False,
        "lines": {},
        "sent_event_hashes": {},
        "sent_time_signals": [],
    }


def load_state(path=None):
    path = path or STATE_FILE
    if not os.path.exists(path):
        return default_state()
    try:
        with open(path, "r", encoding="utf-8") as f:
            state = json.load(f)
    except Exception as e:
        print(f"状態ファイルを読めなかったため初期化します: {e}")
        return default_state()

    if state.get("state_version") != STATE_VERSION:
        # 旧版の状態は誤判定を含んでいるため引き継がず、次回を初回扱いにする。
        # 定時通知の送信済み枠だけは重複送信を避けるため引き継ぐ。
        migrated = default_state()
        migrated["sent_time_signals"] = list(state.get("sent_time_signals_v2", []))[-60:]
        migrated["migrated"] = True
        return migrated

    state.setdefault("initialized", False)
    state.setdefault("lines", {})
    state.setdefault("sent_event_hashes", {})
    state.setdefault("sent_time_signals", [])
    return state


def save_state(state, path=None):
    path = path or STATE_FILE
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp_path, path)


def message_hash(message):
    return hashlib.sha256(message.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# LINE 送信
# ---------------------------------------------------------------------------

def send_line(message):
    token = os.environ.get("LINE_TOKEN")
    if not token:
        raise RuntimeError("LINE_TOKEN が設定されていません。GitHub Secrets を確認してください。")
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
    payload = {"messages": [{"type": "text", "text": message}]}
    res = requests.post(LINE_BROADCAST_URL, headers=headers, json=payload, timeout=15)
    res.raise_for_status()


# ---------------------------------------------------------------------------
# メッセージ生成
# ---------------------------------------------------------------------------

def get_time_signal_slot(now):
    minutes = now.hour * 60 + now.minute
    for name, start, end in TIME_SIGNALS:
        if start <= minutes < end:
            return now.strftime("%Y-%m-%d") + "_" + name
    return None


def format_time_signal(current_status, now):
    lines = []
    for line_name in TARGET_LINES:
        data = current_status[line_name]
        entry = f"・{line_name}（{data['section']}）\n　状態：{data['status']}"
        if data["status"] != STATUS_NORMAL and data.get("reason"):
            entry += f"\n　理由：{data['reason']}"
        lines.append(entry)
    body = "\n\n".join(lines)
    return f"【 定時運行情報 】（{now.strftime('%H:%M')}現在）\n\n{body}\n\n#STDI"


def format_event_message(current, previous):
    if not previous:
        return None
    status = current["status"]
    prev_status = previous.get("status", "不明")

    # 取得失敗は列車の状態変化ではないので通知しない。
    # 前回が取得失敗の場合も、比較の基準が無いので通知しない。
    if status == STATUS_FAILED or prev_status == STATUS_FAILED:
        return None

    line = current["line"]
    section = current["section"]
    reason = current.get("reason") or "詳細は公式情報をご確認ください"
    source = current["source"]

    if prev_status == status:
        # 見合わせ継続中に再開見込みが変わった場合だけ知らせる
        if (
            status == STATUS_SUSPENDED
            and current.get("resume_time")
            and previous.get("resume_time")
            and current["resume_time"] != previous["resume_time"]
        ):
            return (
                f"⛔ 運転見合わせ（再開見込み変更）\n\n【路線】{line}\n"
                f"【見合わせ区間】{section}\n【理由】{reason}\n"
                f"【再開見込み】{current['resume_time']}\n【情報元】{source}"
            )
        return None

    if status == STATUS_SUSPENDED:
        return (
            f"⛔ 運転見合わせ\n\n【路線】{line}\n【見合わせ区間】{section}\n"
            f"【理由】{reason}\n【再開見込み】{current.get('resume_time') or '未定または記載なし'}\n"
            f"【情報元】{source}"
        )

    if prev_status == STATUS_SUSPENDED and status in (
        STATUS_NORMAL,
        STATUS_DELAY,
        STATUS_RESUMED,
    ):
        return (
            f"✅ 運転再開\n\n【路線】{line}\n【区間】{section}\n【理由】{reason}\n\n"
            f"運転再開しました。\n【情報元】{source}"
        )

    if prev_status == STATUS_NORMAL and status == STATUS_DELAY:
        return (
            f"⚠️ 遅延発生\n\n【路線】{line}\n【区間】{section}\n"
            f"【理由】{reason}\n【情報元】{source}"
        )

    if status == STATUS_NORMAL and prev_status in (
        STATUS_DELAY,
        STATUS_CANCELLED,
        STATUS_OTHER,
    ):
        return (
            f"✅ 遅延・運行障害 解消\n\n【路線】{line}\n【区間】{section}\n\n"
            f"現在は平常運転です。\n【情報元】{source}"
        )

    if status == STATUS_NORMAL:
        # 運転再開 → 平常運転 など、既に知らせ済みの流れは重ねて送らない
        return None

    return (
        f"⚠️ 運行情報に変化があります\n\n【路線】{line}\n【区間】{section}\n"
        f"【状態】{status}\n【理由】{reason}\n【情報元】{source}"
    )


# ---------------------------------------------------------------------------
# メイン
# ---------------------------------------------------------------------------

def main(now=None):
    now = now or datetime.now(TIMEZONE)
    print(f"現在時刻: {now.strftime('%Y-%m-%d %H:%M:%S')} JST")

    state = load_state()
    if state.pop("migrated", False):
        print("旧版の状態ファイルを引き継がず、今回を初回扱いにします。")
    previous_lines = state.get("lines", {})
    initialized = bool(state.get("initialized"))
    current_status = get_all_status()

    for line_name in TARGET_LINES:
        data = current_status[line_name]
        print(f"{line_name}: {data['status']}")

    messages = []  # {"kind": "time"|"event", "line": 路線名 or None, "text": 本文}

    slot = get_time_signal_slot(now)
    if slot and slot not in state.get("sent_time_signals", []):
        messages.append(
            {"kind": "time", "line": None, "text": format_time_signal(current_status, now)}
        )

    if initialized:
        for line_name in TARGET_LINES:
            text = format_event_message(
                current_status[line_name], previous_lines.get(line_name)
            )
            if text:
                messages.append({"kind": "event", "line": line_name, "text": text})
    else:
        print("初回起動のため、変化通知は送らず状態だけ保存します。")

    sent_hashes = {
        name: list(hashes)
        for name, hashes in state.get("sent_event_hashes", {}).items()
    }
    event_succeeded = {}
    time_signal_succeeded = False

    for message in messages:
        if message["kind"] == "event":
            digest = message_hash(message["text"])
            if digest in sent_hashes.get(message["line"], []):
                print(f"{message['line']}: 重複通知をスキップしました。")
                event_succeeded[message["line"]] = True
                continue
        try:
            send_line(message["text"])
        except Exception as e:
            # 送信できなかった変化は状態を進めず、次回実行で再送する
            print(f"LINE送信エラー: {e}")
            if message["kind"] == "event":
                event_succeeded[message["line"]] = False
            continue
        print("LINEへ送信しました。")
        if message["kind"] == "time":
            time_signal_succeeded = True
        else:
            event_succeeded[message["line"]] = True
            sent_hashes.setdefault(message["line"], []).append(
                message_hash(message["text"])
            )

    if not messages:
        print("送信対象のメッセージはありません。")

    next_lines = {}
    for line_name in TARGET_LINES:
        current = current_status[line_name]
        previous = previous_lines.get(line_name)
        if initialized and previous and current["status"] == STATUS_FAILED:
            # 取得失敗で前回の正常な状態を上書きしない
            next_lines[line_name] = previous
        elif event_succeeded.get(line_name) is False and previous:
            next_lines[line_name] = previous
        else:
            next_lines[line_name] = current

        # 平常運転に戻ったら、その路線の送信済み記録をリセットして
        # 同じ文面の障害が再発したときに再び通知できるようにする。
        # 解消通知そのものの記録だけは重複防止のため残す。
        if (
            next_lines[line_name]["status"] == STATUS_NORMAL
            and event_succeeded.get(line_name) is not False
        ):
            kept = []
            for message in messages:
                if message["kind"] == "event" and message["line"] == line_name:
                    kept = [message_hash(message["text"])]
            sent_hashes[line_name] = kept
        elif line_name in sent_hashes:
            sent_hashes[line_name] = sent_hashes[line_name][-20:]

    sent_time_signals = list(state.get("sent_time_signals", []))
    if slot and time_signal_succeeded and slot not in sent_time_signals:
        sent_time_signals.append(slot)

    save_state(
        {
            "state_version": STATE_VERSION,
            "initialized": True,
            "lines": next_lines,
            "sent_event_hashes": {k: v for k, v in sent_hashes.items() if v},
            "sent_time_signals": sent_time_signals[-60:],
        }
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
