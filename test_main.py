import json
import os
import tempfile
import unittest
from datetime import datetime
from unittest import mock

import main


YAHOO_AREA_HTML = """
<html><body><table>
<tr><th>路線</th><th>状況</th><th>詳細</th></tr>
<tr><td><a href="/diainfo/192/192">東海道本線[熱海～豊橋]</a></td>
    <td>平常運転</td><td>事故・遅延情報はありません</td></tr>
<tr><td><a href="/diainfo/196/0">御殿場線</a></td>
    <td>列車遅延</td><td>踏切安全確認の影響で、一部...</td></tr>
<tr><td><a href="/diainfo/195/0">身延線</a></td>
    <td>運転見合わせ</td><td>大雨の影響で、運転を...</td></tr>
</table></body></html>
"""

YAHOO_DETAIL_HTML = """
<html><body>
<div>現在位置： 運行情報 &gt; 中部 &gt; 身延線</div>
<h1>身延線</h1>
<div>12月21日 14時32分更新</div>
<div>路線を登録</div>
<div>運転見合わせ</div>
<div>大雨の影響で、富士～西富士宮駅間で運転を見合わせています。
運転再開は16時30分頃を見込んでいます。（12月21日 14時15分掲載）</div>
<div>迂回ルート検索</div>
<h2>身延線に関するつぶやき</h2>
<div>身延線は運休らしい</div>
</body></html>
"""


def record(line, status, reason="", resume_time=""):
    return {
        "line": line,
        "section": main.TARGET_LINES[line]["section"],
        "source": main.TARGET_LINES[line]["source"],
        "status": status,
        "reason": reason,
        "resume_time": resume_time,
        "raw_text": f"{line} {status}",
    }


def all_normal():
    return {name: record(name, main.STATUS_NORMAL) for name in main.TARGET_LINES}


class ParserTest(unittest.TestCase):
    def test_yahoo_area_rows(self):
        rows = main.parse_yahoo_area(
            YAHOO_AREA_HTML, ["東海道本線", "身延線", "御殿場線"]
        )
        self.assertEqual(rows["東海道本線"]["status_cell"], "平常運転")
        self.assertEqual(rows["御殿場線"]["status_cell"], "列車遅延")
        self.assertEqual(rows["身延線"]["href"], "/diainfo/195/0")

    def test_yahoo_status_and_detail(self):
        def fake_fetch(url):
            return YAHOO_DETAIL_HTML if "/diainfo/195/0" in url else YAHOO_AREA_HTML

        with mock.patch.object(main, "fetch_html", side_effect=fake_fetch):
            result = main.get_yahoo_status(5, ["東海道本線", "身延線", "御殿場線"])
        self.assertEqual(result["東海道本線"]["status"], main.STATUS_NORMAL)
        self.assertEqual(result["御殿場線"]["status"], main.STATUS_DELAY)
        self.assertEqual(result["身延線"]["status"], main.STATUS_SUSPENDED)
        self.assertEqual(result["身延線"]["reason"], "大雨の影響")
        self.assertEqual(result["身延線"]["resume_time"], "16時30分頃")

    def test_yahoo_missing_line_is_failure_not_normal(self):
        with mock.patch.object(main, "fetch_html", return_value="<html></html>"):
            result = main.get_yahoo_status(4, ["伊東線"])
        self.assertEqual(result["伊東線"]["status"], main.STATUS_FAILED)

    def test_shizutetsu_normal_and_abnormal(self):
        normal = (
            "<html><body>運行情報 2026.12.21 14:00 現在 "
            "静鉄電車は通常どおり運行しております。 ホーム 重要なお知らせ</body></html>"
        )
        abnormal = (
            "<html><body>運行情報 2026.12.21 14:00 現在 "
            "静鉄電車は車両故障のため、運転を見合わせております。 ホーム</body></html>"
        )
        self.assertEqual(
            main.normalize_status(main.parse_shizutetsu(normal)), main.STATUS_NORMAL
        )
        segment = main.parse_shizutetsu(abnormal)
        self.assertEqual(main.normalize_status(segment), main.STATUS_SUSPENDED)
        self.assertEqual(main.extract_reason(segment), "車両故障のため")

    def test_izuhakone_normal_ignores_following_notice(self):
        # 旧版が誤判定していた実際の文面パターン
        html = (
            "<html><body>駿豆線・大雄山線は平常どおり運行しております。 "
            "【駿豆線三島駅8番線改良工事のお知らせ】工事を実施いたします。 "
            "大雄山線では車両の定期検査・整備に伴う車両輸送のため、"
            "一部の列車を運休いたします。</body></html>"
        )
        segment = main.parse_izuhakone(html)
        self.assertEqual(main.normalize_status(segment), main.STATUS_NORMAL)

    def test_izuhakone_abnormal(self):
        html = (
            "<html><body>駿豆線は大雨の影響で、運転を見合わせております。 "
            "大雄山線は平常どおり運行しております。</body></html>"
        )
        segment = main.parse_izuhakone(html)
        self.assertEqual(main.normalize_status(segment), main.STATUS_SUSPENDED)
        self.assertEqual(main.extract_reason(segment), "大雨の影響")


    def test_izuhakone_with_navigation_prefix(self):
        html = (
            "<html><body>お問合せ LANGUAGE English 運行状況 鉄道 運行状況 "
            "駿豆線・大雄山線は平常どおり運行しております。 "
            "【駿豆線三島駅8番線改良工事のお知らせ】工事を実施いたします。"
            "</body></html>"
        )
        segment = main.parse_izuhakone(html)
        self.assertEqual(main.normalize_status(segment), main.STATUS_NORMAL)

    def test_resumed_with_delay_is_delay(self):
        text = "運転を見合わせておりましたが、8時52分に運転を再開しました。遅れが発生しています。"
        self.assertEqual(main.normalize_status(text), main.STATUS_DELAY)

    def test_reason_is_not_unbounded(self):
        text = "あ" * 200 + "の影響で遅れています。"
        self.assertLessEqual(len(main.extract_reason(text, main.STATUS_DELAY)), 63)


class TimeSignalTest(unittest.TestCase):
    def slot(self, hour, minute):
        return main.get_time_signal_slot(
            datetime(2026, 12, 21, hour, minute, tzinfo=main.TIMEZONE)
        )

    def test_windows(self):
        self.assertIsNone(self.slot(6, 27))
        self.assertEqual(self.slot(6, 28), "2026-12-21_morning")
        self.assertEqual(self.slot(7, 59), "2026-12-21_morning")
        self.assertIsNone(self.slot(8, 0))
        self.assertEqual(self.slot(17, 28), "2026-12-21_evening")
        self.assertEqual(self.slot(18, 59), "2026-12-21_evening")
        self.assertIsNone(self.slot(19, 0))


class EventMessageTest(unittest.TestCase):
    def test_failure_transitions_are_silent(self):
        normal = record("伊東線", main.STATUS_NORMAL)
        failed = record("伊東線", main.STATUS_FAILED)
        self.assertIsNone(main.format_event_message(failed, normal))
        self.assertIsNone(main.format_event_message(normal, failed))

    def test_resume_time_change_notifies(self):
        before = record("身延線", main.STATUS_SUSPENDED, "大雨の影響", "16時30分頃")
        after = record("身延線", main.STATUS_SUSPENDED, "大雨の影響", "18時頃")
        self.assertIn("再開見込み変更", main.format_event_message(after, before))


class MainFlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_path = os.path.join(self.tmp.name, "last_status.json")
        self._state_file = main.STATE_FILE
        main.STATE_FILE = self.state_path

    def tearDown(self):
        main.STATE_FILE = self._state_file
        self.tmp.cleanup()

    def write_state(self, state):
        with open(self.state_path, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False)

    def read_state(self):
        with open(self.state_path, encoding="utf-8") as f:
            return json.load(f)

    def run_main(self, current, sent, now, fail=False):
        def fake_send(text):
            if fail:
                raise RuntimeError("LINE error")
            sent.append(text)

        with mock.patch.object(main, "get_all_status", return_value=current), \
                mock.patch.object(main, "send_line", side_effect=fake_send):
            main.main(now=now)

    def test_old_state_is_migrated_without_spurious_alert(self):
        self.write_state(
            {
                "initialized": True,
                "lines": {
                    "伊豆箱根鉄道 駿豆線": record(
                        "伊豆箱根鉄道 駿豆線", main.STATUS_CANCELLED
                    )
                },
                "sent_hashes": ["x"],
                "sent_time_signals_v2": ["2026-12-21_morning"],
            }
        )
        sent = []
        self.run_main(
            all_normal(), sent, datetime(2026, 12, 21, 12, 0, tzinfo=main.TIMEZONE)
        )
        self.assertEqual(sent, [])
        state = self.read_state()
        self.assertEqual(state["state_version"], main.STATE_VERSION)
        self.assertEqual(state["sent_time_signals"], ["2026-12-21_morning"])

    def test_time_signal_and_event_are_both_sent(self):
        self.write_state(
            {
                "state_version": main.STATE_VERSION,
                "initialized": True,
                "lines": all_normal(),
                "sent_event_hashes": {},
                "sent_time_signals": [],
            }
        )
        current = all_normal()
        current["東海道本線"] = record(
            "東海道本線", main.STATUS_DELAY, "踏切安全確認の影響"
        )
        sent = []
        self.run_main(
            current, sent, datetime(2026, 12, 21, 6, 28, tzinfo=main.TIMEZONE)
        )
        self.assertEqual(len(sent), 2)
        self.assertIn("定時運行情報", sent[0])
        self.assertIn("遅延発生", sent[1])

    def test_failed_send_keeps_previous_state_for_retry(self):
        self.write_state(
            {
                "state_version": main.STATE_VERSION,
                "initialized": True,
                "lines": all_normal(),
                "sent_event_hashes": {},
                "sent_time_signals": [],
            }
        )
        current = all_normal()
        current["東海道本線"] = record(
            "東海道本線", main.STATUS_DELAY, "踏切安全確認の影響"
        )
        sent = []
        self.run_main(
            current,
            sent,
            datetime(2026, 12, 21, 12, 0, tzinfo=main.TIMEZONE),
            fail=True,
        )
        state = self.read_state()
        self.assertEqual(state["lines"]["東海道本線"]["status"], main.STATUS_NORMAL)

        # LINE が復旧した次回実行で同じ変化が再送される
        self.run_main(
            current, sent, datetime(2026, 12, 21, 12, 5, tzinfo=main.TIMEZONE)
        )
        self.assertEqual(len(sent), 1)
        self.assertIn("遅延発生", sent[0])

    def test_fetch_failure_keeps_previous_state(self):
        previous = all_normal()
        previous["伊東線"] = record("伊東線", main.STATUS_DELAY, "線路内点検の影響")
        self.write_state(
            {
                "state_version": main.STATE_VERSION,
                "initialized": True,
                "lines": previous,
                "sent_event_hashes": {},
                "sent_time_signals": [],
            }
        )
        current = all_normal()
        current["伊東線"] = record("伊東線", main.STATUS_FAILED)
        sent = []
        self.run_main(
            current, sent, datetime(2026, 12, 21, 12, 0, tzinfo=main.TIMEZONE)
        )
        self.assertEqual(sent, [])
        state = self.read_state()
        self.assertEqual(state["lines"]["伊東線"]["status"], main.STATUS_DELAY)


if __name__ == "__main__":
    unittest.main()
