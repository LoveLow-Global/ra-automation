"""Tests for the parts that need no KakaoTalk: sheet parsing, program codes,
tagged names, the ledger and the safety rules for room members."""
import sys
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import kakao_room as k  # noqa: E402


def cols(header, **kw):
    return k.detect_columns(header, Namespace(name_col=None, id_col=None, **kw))


class ClassifyId(unittest.TestCase):
    def test_ok_and_normalised(self):
        self.assertEqual(k.classify_id("  @Some.Id_1 ")[1:], ("ok", ""))
        self.assertEqual(k.classify_id("@Some.Id_1")[0], "some.id_1")

    def test_flags(self):
        self.assertEqual(k.classify_id("")[1], "no_id")
        self.assertEqual(k.classify_id("010-1234-5678")[1], "phone_number")
        self.assertEqual(k.classify_id("https://open.kakao.com/o/x")[1], "openchat_link")
        self.assertEqual(k.classify_id("ab")[1], "invalid_format")


class DetectColumns(unittest.TestCase):
    def test_kakao_header(self):
        self.assertEqual(cols(["이름", "카카오톡 아이디"]), (0, 1))

    def test_generic_id_whole_word(self):
        self.assertEqual(cols(["Name", "ID"]), (0, 1))

    def test_residence_is_not_an_id_column(self):
        with self.assertRaises(SystemExit):
            cols(["Name", "Residence"])

    def test_student_id_is_never_trusted(self):
        with self.assertRaises(SystemExit):
            cols(["Name", "Student ID"])


class Tags(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(k.normalize_tag(" math "), "MATH")
        self.assertEqual(k.normalize_tag("gard"), "GARD")

    def test_invalid(self):
        for bad in ["", "ab", "MATHS", "MA1H", "수학과", "M TH"]:
            with self.assertRaises(ValueError):
                k.normalize_tag(bad)

    def test_tagged_name_and_limit(self):
        self.assertEqual(k.tagged_name("MATH", "홍길동"), "MATH 홍길동")
        long = k.tagged_name("MATH", "Muhammad ibn Abdullah al-Rashid")
        self.assertLessEqual(len(long), k.NAME_MAX)
        self.assertTrue(long.startswith("MATH "))


class Ledger(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = k.LEDGER
        k.LEDGER = Path(self.tmp.name) / "ledger.json"

    def tearDown(self):
        k.LEDGER = self.old
        self.tmp.cleanup()

    def test_add_update_roundtrip(self):
        r = k.Row(2, "홍길동", "gildong1")
        r.id, r.nickname = "gildong1", "길동"
        k.ledger_add("MATH", r)
        k.ledger_add("MATH", r)  # no duplicate
        k.ledger_update("MATH", "gildong1", tagged_name="MATH 길동", renamed=True)
        entries = k.load_ledger()
        self.assertEqual(len(entries), 1)
        self.assertTrue(entries[0]["renamed"])
        self.assertEqual(entries[0]["tagged_name"], "MATH 길동")


class RoomMembers(unittest.TestCase):
    def row(self, status, nick, tagged=""):
        r = k.Row(2, "Sheet Name", "someid")
        r.id, r.status, r.nickname, r.tagged = "someid", status, nick, tagged
        return r

    def test_uses_tagged_name_when_renamed(self):
        self.assertEqual(k.members_from_rows([self.row("added", "길동", "MATH 길동")]),
                         [("MATH 길동", "someid")])

    def test_never_falls_back_to_sheet_name(self):
        r = self.row("already_friend", "")
        self.assertEqual(k.members_from_rows([r]), [])
        self.assertEqual(r.status, "no_nickname")

    def test_failed_tag_is_not_invited(self):
        self.assertEqual(k.members_from_rows([self.row("tag_failed", "길동")]), [])


class Nickname(unittest.TestCase):
    def ent(self, v):
        return {"role": "AXStaticText", "value": v, "title": ""}

    def test_name_containing_id_is_kept(self):
        self.assertEqual(k.pick_nickname([self.ent("David")], "dav123"), "David")

    def test_mode_label_is_skipped(self):
        self.assertEqual(k.pick_nickname([self.ent("ID"), self.ent("Davide Long")], "x1234"),
                         "Davide Long")

    def test_long_foreign_name(self):
        name = "Muhammad ibn Abdullah Al-Rashid"
        self.assertEqual(k.pick_nickname([self.ent(name)], "x1234"), name)


if __name__ == "__main__":
    unittest.main()
