import hashlib
import tempfile
import unittest
from dataclasses import replace
from datetime import date
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook, load_workbook
from openpyxl.comments import Comment

from ledger import DEFAULT_RULES, FACE_VALUE_RULE, LedgerRow, RetailQuote, evaluate, export_statistics, export_workbook, infer_rule, recommend
from prices import PriceRow
from receipt import Receipt, ReceiptItem


def food(name, qty, price, unit="斤", spec=""):
    return ReceiptItem(name=name, unit=unit, quantity=D(qty), price=D(price), spec=spec, line_no=1)


class ComparisonTests(unittest.TestCase):
    def test_retail_price_is_independent_of_bulletin_and_uses_original_unit(self):
        fruit = food("冬枣", "2", "14", "公斤")
        bulletin = PriceRow("冬枣", "", "元/斤", D(999))
        quote = RetailQuote(D("18"), "元/公斤")
        e = evaluate(fruit, "润思达", "润思达水果", DEFAULT_RULES, bulletin, retail_quote=quote)
        self.assertEqual((e.market_price, e.limit, e.quantity, e.price, e.status),
                         (D(9), D("7.11"), D(4), D(7), "√"))
        pending = evaluate(fruit, "润思达", "润思达水果", DEFAULT_RULES, bulletin)
        self.assertEqual((pending.market_price, pending.limit, pending.status), (None, None, "待核"))
        official = evaluate(fruit, "润思达", "蔬菜", DEFAULT_RULES, bulletin, retail_quote=quote)
        self.assertEqual((official.market_price, official.retail_quote), (D(999), None))
        incompatible = evaluate(replace(fruit, unit="箱"), "福汇", "福汇水果", DEFAULT_RULES, retail_quote=quote)
        self.assertEqual((incompatible.market_price, incompatible.status), (None, "待核"))

    def test_fractional_limit_and_no_offset(self):
        items = [food("青椒", "2", "2.93"), food("土豆", "29", "1.80")]
        values = [
            evaluate(i, "润思达", "蔬菜", DEFAULT_RULES, p) for i, p in zip(items, ("4.64", "2.86"))
        ]
        self.assertEqual(values[0].limit, D("2.9232"))
        self.assertEqual([e.status for e in values], ["×", "√"])
        self.assertEqual(sum(e.excess for e in values), D(".01"))
        tiny = evaluate(food("胡萝卜", "1", "1.85"), "润思达", "蔬菜", DEFAULT_RULES, "2.93")
        self.assertEqual((tiny.status, tiny.excess), ("×", D("0.00")))

    def test_kg_fixed_and_missing_price(self):
        item = food("月日源虾仁", "14.5", "64.60", "公斤")
        e = evaluate(item, "月日源", "虾仁", DEFAULT_RULES)
        self.assertEqual(
            (e.unit, e.quantity, e.price, e.total, e.limit),
            ("斤", D("29"), D("32.3"), D("936.70"), D("38")),
        )
        e = evaluate(item, "月日源", "水产", DEFAULT_RULES, PriceRow("虾仁", "", "元/公斤", D("76")))
        self.assertEqual((e.market_price, e.limit), (D(38), D("31.54")))
        e = evaluate(item, "月日源", "水产", DEFAULT_RULES, PriceRow("虾仁", "", "元/袋", D(76)))
        self.assertEqual((e.limit, e.excess, e.status), (None, None, "待核"))

    def test_contract_and_milk(self):
        item = food("鲜牛奶", "180", "2.22", "袋", "200ml")
        self.assertEqual(evaluate(item, "天天", "天天牛奶", DEFAULT_RULES).limit, D("2.22"))
        self.assertIsNone(
            evaluate(food("酸奶", "1", "2", "袋", ""), "月日源", "月日源酸奶", DEFAULT_RULES).limit
        )
        bread = food("面包", "4", "9", "袋", "360g×12")
        self.assertEqual(evaluate(bread, "天天", "约定价", DEFAULT_RULES).status, "待核")
        self.assertEqual(
            evaluate(bread, "天天", "约定价", DEFAULT_RULES, contract_price="8.75").excess, D("1.00")
        )
        self.assertEqual(infer_rule("进口香蕉", "海安润思达食品有限公司"), "润思达水果")

    def test_real_milk_ticket_uses_volume_printed_in_product_name(self):
        item = food("一鸣鲜牛奶200ml/瓶", "181", "2.18", "瓶")
        for supplier in ("南通月日源食品有限公司", "月日源", "日日源食品有限公司", "日源食品有限公司"):
            with self.subTest(supplier=supplier):
                rule = infer_rule(item.name, supplier)
                self.assertEqual(rule, "月日源牛奶")
                e = evaluate(item, supplier, rule, DEFAULT_RULES)
                self.assertEqual((e.limit, e.status, e.total, e.excess), (D("2.18"), "√", D("394.58"), D(0)))
        self.assertEqual(infer_rule("其他品牌鲜牛奶", "日源食品有限公司"), FACE_VALUE_RULE)
        for name, spec in (("一鸣鲜牛奶", ""), ("一鸣鲜牛奶200ml/瓶", "250ml/瓶"),
                           ("一鸣鲜牛奶200ml/袋", ""), ("一鸣鲜牛奶", "180-200ml"),
                           ("一鸣鲜牛奶", "200ml×12瓶")):
            with self.subTest(name=name, spec=spec):
                e = evaluate(replace(item, name=name, spec=spec), "月日源", "月日源牛奶", DEFAULT_RULES)
                self.assertEqual((e.limit, e.excess, e.status), (None, None, "待核"))
        same = replace(item, spec="０．２Ｌ／瓶")
        self.assertEqual(evaluate(same, "月日源", "月日源牛奶", DEFAULT_RULES).limit, D("2.18"))

    def test_default_rules_for_fruit_vegetables_seafood_and_uncontracted_food(self):
        for product, supplier, expected in (
            ("茭白", "福汇", "蔬菜"), ("西兰花", "润思达", "蔬菜"), ("鸡毛菜", "福汇", "蔬菜"),
            ("冬枣", "南通福汇经贸有限公司", "福汇水果"), ("冬枣", "海安润思达食品有限公司", "润思达水果"),
            ("红心柚", "福汇", "福汇水果"), ("白条虾", "月日源", "水产"), ("虾仁", "月日源", "虾仁"),
            ("牛奶面包", "月日源", FACE_VALUE_RULE), ("香蕉味饼干", "润思达", FACE_VALUE_RULE),
            ("未约定的品名", "福汇", FACE_VALUE_RULE), ("冬枣", "另一供应商", FACE_VALUE_RULE),
        ):
            with self.subTest(product=product, supplier=supplier):
                self.assertEqual(infer_rule(product, supplier), expected)

    def test_ceiling_candidate_selection(self):
        banana = [PriceRow("香蕉", "进口一级", "元/500克", D(p)) for p in ("3.00", "3.52", "3.55")]
        banana.append(PriceRow("香蕉", "国产一级", "元/500克", D("3.52")))
        self.assertEqual(recommend("进口香蕉", "", "7.04", banana, reference_unit="公斤")[0], banana[1])
        self.assertEqual(recommend("进口香蕉", "", "3.49", banana)[0], banana[1])
        self.assertEqual(recommend("进口香蕉", "", "5", banana)[0], banana[0])
        self.assertEqual(len(recommend("进口香蕉", "", None, banana)), 3)
        self.assertEqual(recommend("牛腱", "", "50", [PriceRow("牛腩", "", "斤", D(50))]), [])

    def test_meat_and_garlic_candidates_require_compatible_official_specs(self):
        def row(name, spec, unit="元/500克"):
            return PriceRow(name, spec, unit, D(10))

        beef = row("鲜牛肉", "腱子肉")
        garlic = row("蒜头", "干，新鲜一级")
        peeled = row("蒜头", "去皮")
        records = [
            beef, row("鲜牛肉", "牛腩"), row("鲜牛肉", "牛里脊"),
            row("鲜猪肉", "精瘦肉、后腿部位"), row("鲜牛肉", "腱子肉", "元/袋"),
            garlic, peeled, row("蒜头", "剥皮"), row("大蒜", "新鲜一级"),
            row("蒜头", "干，新鲜一级", "元/袋"),
        ]
        self.assertEqual(recommend("牛腱", "", None, records), [beef])
        self.assertEqual(recommend("牛腱", "牛里脊", None, records), [])
        self.assertEqual(recommend("精肉", "", None, records), [])
        self.assertEqual(recommend("带皮蒜头", "", None, records), [garlic])
        self.assertNotIn(garlic, recommend("剥皮蒜头", "", None, records))


class ExportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "template.xlsx"
        book = Workbook()
        book.active.title = "学生"
        book.create_sheet("教职工")
        headers = "序号 日期 供应商 品名 规定下浮率 当日市场价 按要求下浮后价格 送货价 是否符合下浮规定 当日供货量 合计 差价 超出金额 备注".split()
        for sheet in book:
            sheet.merge_cells("A1:N1")
            for col, label in enumerate(headers, 1):
                sheet.cell(3, col, label)
            sheet.append(
                [
                    1,
                    "2026.11.17",
                    "福汇",
                    "草鸡蛋",
                    0.84,
                    8.19,
                    "=F4*E4",
                    6.87,
                    "√",
                    14,
                    None,
                    "=H4-G4",
                    "=J4*L4",
                ]
            )
        for c in book["教职工"][4]:
            c.value = None
        book.save(self.source)
        self.original = hashlib.sha256(self.source.read_bytes()).hexdigest()
        self.receipt = Receipt(date(2026, 11, 17), "福汇经贸", "教职工", "invoice-123")
        item = food("草鸡蛋", "14", "6.87")
        self.row = LedgerRow(self.receipt, item, evaluate(item, "福汇", "蛋类", DEFAULT_RULES, "8.19"))

    def test_builtin_ledger_keeps_all_lines_manual_notes_and_face_settlements(self):
        school = Receipt(date(2026, 12, 3), "食堂供应商", "学生")
        item = replace(food("面包", "3", "2.22", "袋"), amount=D("6.65"))
        row = LedgerRow(school, item, evaluate(item, school.supplier, FACE_VALUE_RULE, DEFAULT_RULES), "=手工备注")
        free = replace(item, amount=D(0), price=D(0))
        free_row = LedgerRow(school, free, evaluate(free, school.supplier, FACE_VALUE_RULE, DEFAULT_RULES))
        out = self.root / "全新统计表.xlsx"
        report = export_statistics(out, [row, row, free_row, self.row])
        self.assertEqual(report.added, 4)
        book = load_workbook(out)
        self.addCleanup(book.close)
        self.assertEqual(book.sheetnames, ["学生", "教职工"])
        students, staff = book.worksheets
        self.assertEqual(students.freeze_panes, "E4")
        self.assertEqual(students.auto_filter.ref, "A3:Q6")
        self.assertEqual([students[f"A{n}"].value for n in range(4, 7)], [1, 2, 3])
        self.assertEqual([students[f"K{n}"].value for n in range(4, 7)], [6.65, 6.65, 0])
        self.assertIn("G6>=0", students["I6"].value)
        self.assertIn("G6>=0", students["M6"].value)
        self.assertIn("H6", students["G6"].value)
        self.assertEqual((students["N4"].value, students["N4"].data_type), ("=手工备注", "s"))
        self.assertIsNone(students["N4"].comment)
        self.assertIsNone(staff["N4"].value)
        self.assertEqual((staff["A4"].value, staff["D4"].value), (1, "草鸡蛋"))
        self.assertIn("E4*F4", staff["G4"].value)
        original = out.read_bytes()
        with self.assertRaises(FileExistsError):
            export_statistics(out, [row])
        with patch.object(Workbook, "save", side_effect=OSError("disk full")), self.assertRaises(OSError):
            export_statistics(out, [row], overwrite=True)
        self.assertEqual(out.read_bytes(), original)

    def test_conflict_confirmed_copy_and_rerun(self):
        out = self.root / "审计.xlsx"
        before = export_workbook(self.source, out, [self.row], dry_run=True)
        self.assertFalse(out.exists())
        self.assertEqual(len(before.conflicts), 1)
        self.assertIn("分表 学生 → 教职工", before.conflicts[0])
        result = export_workbook(self.source, out, [self.row], replace_conflicts=set(before.conflicts))
        self.assertEqual((result.replaced, result.added), (1, 0))
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).hexdigest(), self.original)
        w = load_workbook(out)
        self.assertIsNone(w["学生"]["D4"].value)
        self.assertEqual(w["教职工"]["D4"].value, "草鸡蛋")
        self.assertIn("MAX(0", w["教职工"]["M4"].value)
        self.assertIn("A1:N1", str(w["学生"].merged_cells))
        w.close()
        result = export_workbook(out, self.root / "再次导出.xlsx", [self.row])
        self.assertEqual((result.skipped, result.added, len(result.conflicts)), (1, 0, 0))

    def test_legacy_values_and_notes_stay_safe(self):
        item = food("=包装食品", "1", "12", "包")
        row = LedgerRow(self.receipt, item, evaluate(item, "福汇", "约定价", DEFAULT_RULES), "=1+2")
        out = self.root / "待核.xlsx"
        result = export_workbook(self.source, out, [row])
        self.assertEqual(result.added, 1)
        w = load_workbook(out)
        self.assertIn("MAX(0", w["学生"]["M4"].value)
        self.assertEqual(w["教职工"]["D4"].data_type, "s")
        self.assertEqual(w["教职工"]["N4"].data_type, "s")
        self.assertIsNone(w["教职工"]["G4"].value)
        self.assertIn('"待核"', w["教职工"]["I4"].value)
        w.close()
        with self.assertRaises(FileExistsError):
            export_workbook(self.source, out, [row])
        with self.assertRaises(ValueError):
            export_workbook(self.source, self.source, [row], overwrite=True)

    def test_legacy_total_compared_to_cents_but_limit_at_full_precision(self):
        self.receipt.group = "学生"
        book = load_workbook(self.source)
        sheet = book["学生"]
        out = self.root / "复核.xlsx"
        sheet["K4"] = 96.18000000000002
        book.save(self.source)
        report = export_workbook(self.source, out, [self.row], dry_run=True)
        self.assertEqual((report.skipped, len(report.conflicts)), (1, 0))
        sheet["K4"] = 96.19
        sheet["G4"] = 6.8795
        book.save(self.source)
        book.close()
        report = export_workbook(self.source, out, [self.row], dry_run=True)
        self.assertIn("合计 96.19 → 96.18", report.conflicts[0])
        self.assertIn("价格上限 6.8795 → 6.8796", report.conflicts[0])

    def test_distinct_tickets_can_repeat_same_food_and_quantity(self):
        self.receipt.group = "学生"
        second = Receipt(date(2026, 11, 17), "福汇经贸", "学生", "invoice-456")
        same_food = LedgerRow(second, self.row.item, self.row.evaluation)
        out = self.root / "两份.xlsx"
        report = export_workbook(self.source, out, [self.row, same_food])
        self.assertEqual((report.skipped, report.added), (1, 1))
        report = export_workbook(out, self.root / "再次.xlsx", [self.row, same_food])
        self.assertEqual((report.skipped, report.added), (2, 0))

    def test_corrected_photo_matches_old_and_new_workbook_ids(self):
        from deepseek_compare import apply_differences, differences, match_items
        from review import Draft

        # Recreate the exact cell note emitted before photo IDs were introduced.
        photo = self.root / "original.jpg"
        photo.write_bytes(b"fixture-photo-A")
        original = replace(self.receipt, supplier="旧供应商", number="OCR-24", source=str(photo))
        original_row = replace(self.row, receipt=original)
        legacy_book = self.root / "legacy.xlsx"
        self.assertEqual(export_workbook(self.source, legacy_book, [original_row]).added, 1)
        book = load_workbook(legacy_book)
        comment_cell = book["教职工"]["N4"]
        lines = comment_cell.comment.text.splitlines()
        self.assertIn("receipt-line-id: " + hashlib.sha256("旧供应商|票号|OCR-24|1".encode()).hexdigest(), lines)
        comment_cell.comment = Comment("\n".join(s for s in lines if not s.startswith("receipt-photo-line-id:")), "核查")
        book.save(legacy_book)
        book.close()

        drafts = [Draft(original, self.row.item)]
        ai = replace(original, supplier="新供应商", number="ABC-24", items=[self.row.item])
        pairs = match_items(drafts, ai)
        merged = apply_differences(drafts, ai, differences(drafts, ai, pairs), pairs)
        self.assertEqual(merged[0].receipt.identity_history, (("旧供应商", "OCR-24"),))
        corrected = replace(self.row, receipt=merged[0].receipt)
        out = self.root / "corrected.xlsx"
        preview = export_workbook(legacy_book, out, [corrected], dry_run=True)
        self.assertEqual((preview.added, len(preview.conflicts)), (0, 1))
        self.assertIn("单据编号 OCR-24 → ABC-24", preview.conflicts[0])
        result = export_workbook(legacy_book, out, [corrected], replace_conflicts=set(preview.conflicts))
        self.assertEqual((result.added, result.replaced), (0, 1))
        book = load_workbook(out)
        note = book["教职工"]["N4"].comment.text
        self.assertIn("单据编号：ABC-24", note)
        self.assertIn("receipt-photo-line-id:", note)
        self.assertNotIn(str(photo), note)
        book.close()
        moved = self.root / "renamed.jpg"
        photo.rename(moved)
        # Fresh recognition has no old headers, even if its OCR text changes again.
        fresh = replace(ai, source=str(moved), identity_history=())
        repeat = self.root / "repeat.xlsx"
        repeated = export_workbook(out, repeat, [replace(self.row, receipt=fresh)])
        self.assertEqual((repeated.skipped, repeated.added, len(repeated.conflicts)), (1, 0, 0))
        changed = replace(fresh, number="unreadable")
        check = export_workbook(out, repeat, [replace(self.row, receipt=changed)], dry_run=True)
        self.assertEqual((check.added, len(check.conflicts)), (0, 1))

        # An erroneous old identifier must not claim a line with another known photo.
        another_photo = self.root / "other.jpg"
        another_photo.write_bytes(b"fixture-photo-B")
        other = replace(fresh, source=str(another_photo), number="ABC-25",
                        identity_history=(("新供应商", "ABC-24"),))
        other_report = export_workbook(out, repeat, [replace(self.row, receipt=other)], dry_run=True)
        self.assertEqual((other_report.added, other_report.skipped, len(other_report.conflicts)), (1, 0, 0))

    def test_missing_official_price_is_a_conflict_and_fixed_limit_survives(self):
        self.receipt.group = "学生"
        row = LedgerRow(
            self.receipt, self.row.item, evaluate(self.row.item, "福汇", "蛋类", DEFAULT_RULES)
        )
        w = load_workbook(self.source)
        s = w["教职工"]
        for j, v in enumerate(
            [1, "2026.11.16", "水产", "虾仁", None, None, "=38", 32.3, "√", 1, None, None, -5.7], 1
        ):
            s.cell(4, j).value = v
        w.save(self.source)
        w.close()
        out = self.root / "保留原价.xlsx"
        report = export_workbook(self.source, out, [row])
        self.assertIn("市场价 8.19 → 空/待核", report.conflicts[0])
        w = load_workbook(out)
        self.assertEqual(w["学生"]["F4"].value, 8.19)
        self.assertNotIn("ISNUMBER(F4)", w["教职工"]["M4"].value)
        self.assertIn("MAX(0", w["教职工"]["M4"].value)
        w.close()
