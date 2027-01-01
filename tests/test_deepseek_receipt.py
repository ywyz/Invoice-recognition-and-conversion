import base64
import io
import json
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

import requests
from PIL import Image

from deepseek_receipt import DeepSeekError, recognize_deepseek
from receipt import Receipt


class DeepSeekReceiptTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "private-sample.jpg"
        exif = Image.Exif()
        exif[274] = 6  # Rotate right to display.
        exif[315] = "private-author"
        Image.new("RGB", (90, 50), "white").save(
            self.path, exif=exif, comment=b"private-file-comment"
        )
        self.post = self.enterContext(patch("deepseek_receipt.requests.post"))
        self.post.return_value.status_code = 200
        self.data = {
            "supplier": "样例公司", "date": "2026-01-02", "group": "学生", "number": "TEST-100",
            "total": "27.45",
            "items": [{"line_no": 1, "name": "青椒", "unit": "斤", "spec": None, "quantity": 15,
                       "price": "1.83", "amount": 27.45, "reference": "2.91", "reference_unit": "斤"}],
        }

    def set_content(self, content, finish="stop"):
        self.post.return_value.json.return_value = {
            "choices": [{"finish_reason": finish, "message": {"content": content}}]
        }

    def call(self):
        self.set_content(json.dumps(self.data, ensure_ascii=False))
        return recognize_deepseek(self.path, "unit-test-key")

    def test_year_is_corrected_only_with_a_matching_printed_ticket(self):
        self.path = self.path.rename(self.path.with_name("微信图片_20261203183000_1.jpg"))
        self.data["date"] = "2025-12-03"
        ticket = self.data["number"]
        old, new = date(2025, 12, 3), date(2026, 12, 3)
        with patch("deepseek_receipt.recognize") as local:
            local.return_value = Receipt(new, number=ticket, text="订单日期：2026.12.03")
            self.assertEqual(self.call().date, new)
            local.return_value = Receipt(new, number="DIFFERENT", text="订单日期：2026.12.03")
            self.assertEqual(self.call().date, old)
            local.return_value = Receipt(old, number=ticket, text="订单日期：2025.12.03")
            self.assertEqual(self.call().date, old)
            local.side_effect = OSError("本地重读不可用")
            self.assertEqual(self.call().date, old)

    def test_dining_group_evidence_ignores_school_and_signature(self):
        self.enterContext(patch("deepseek_receipt.recognize", return_value=Receipt()))
        for proof, group, expected in (("幼儿园", "学生", ""), ("教师签字", "教职工", ""),
                                       ("教师", "学生", ""), ("教工", "教职工", "教职工"),
                                       ("幼儿", "学生", "学生"), (None, "学生", "")):
            with self.subTest(proof=proof):
                self.data.update(group=group, group_evidence=proof)
                self.assertEqual(self.call().group, expected)

    def test_local_group_requires_same_ticket_and_every_quantity_and_amount(self):
        from dataclasses import replace
        original = self.call()
        local = replace(original, group="教职工")
        self.data.update(group=None, group_evidence=None)
        with patch("deepseek_receipt.recognize", return_value=local) as ocr:
            recovered = self.call()
            self.assertEqual(recovered.group, "教职工")
            self.assertTrue(any("本机抬头" in w for w in recovered.warnings))
            for other in (replace(local, number="OTHER"), replace(local, date=date(2026, 1, 3)),
                          replace(local, items=[]),
                          replace(local, items=[replace(local.items[0], quantity=Decimal(1))]),
                          replace(local, items=[replace(local.items[0], amount=Decimal(1))])):
                ocr.return_value = other
                self.assertEqual(self.call().group, "")
            ocr.side_effect = OSError("offline OCR unavailable")
            self.assertEqual(self.call().group, "")

    def test_request_and_decimal_fields(self):
        self.data["items"][0].update(name="＊青*椒＊", spec="3*2袋")
        result = self.call()
        self.assertEqual((result.date, result.group, result.supplier, result.source),
                         (date(2026, 1, 2), "学生", "样例公司", str(self.path.resolve())))
        item = result.items[0]
        self.assertEqual((item.price, item.amount, item.reference, item.reference_unit),
                         (Decimal("1.83"), Decimal("27.45"), Decimal("2.91"), "斤"))
        self.assertEqual((item.name, item.spec), ("青椒", "3*2袋"))
        self.assertFalse(result.warnings)
        args, kwargs = self.post.call_args
        self.assertEqual(args, ("https://api.deepseek.com/chat/completions",))
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer unit-test-key")
        self.assertIs(kwargs["allow_redirects"], False)
        body = kwargs["json"]
        self.assertEqual(body["model"], "deepseek-flash")
        self.assertEqual(body["response_format"], {"type": "json_object"})
        self.assertNotIn(self.path.name, json.dumps(body))
        url = body["messages"][1]["content"][1]["image_url"]["url"]
        prefix, encoded = url.split(",", 1)
        self.assertEqual(prefix, "data:image/jpeg;base64")
        with Image.open(io.BytesIO(base64.b64decode(encoded))) as sent:
            self.assertEqual(sent.size, (50, 90))
            self.assertFalse(sent.getexif())
            self.assertNotIn("comment", sent.info)

    def test_unknown_info_remains_unresolved_and_keeps_rows_in_order(self):
        self.data.update(group="教师签字", date="不清楚")
        self.data["items"].append({"name": "精肉", "line_no": 3, "quantity": True, "price": "2,4"})
        result = self.call()
        self.assertIsNone(result.date)
        self.assertEqual(result.group, "")
        item = result.items[1]
        self.assertEqual((item.name, item.line_no, item.unit, item.spec), ("精肉", 2, "", ""))
        self.assertEqual((item.quantity, item.price, item.reference), (None, None, None))
        self.assertTrue(any("缺行" in warning for warning in result.warnings))

    def test_amount_mismatches_are_reported_without_editing_prices(self):
        self.data["items"][0]["price"] = "1.08"
        self.data["total"] = "127.45"
        result = self.call()
        self.assertEqual(result.items[0].price, Decimal("1.08"))
        self.assertTrue(any("数量乘单价" in w for w in result.warnings))
        self.assertTrue(any("整单合计" in w for w in result.warnings))

    def test_partial_and_malformed_responses_do_not_produce_rows(self):
        for content, finish in [
                ("", "stop"), ("{}", "stop"), ("[]", "stop"), ("{", "stop"),
                ('{"items":[]}', "stop"), ('{"items":[{}]}', "stop"), ('{"items":[false]}', "stop"),
                (json.dumps(self.data), "length")]:
            with self.subTest(content=content, finish=finish):
                self.set_content(content, finish)
                with self.assertRaises(DeepSeekError):
                    recognize_deepseek(self.path, "unit-test-key")

    def test_request_errors_do_not_disclose_credentials_or_follow_redirects(self):
        for status in (302, 401, 402, 403, 429, 500):
            with self.subTest(status=status):
                self.post.return_value = Mock(status_code=status, text="Bearer unit-test-key")
                with self.assertRaises(DeepSeekError) as failure:
                    recognize_deepseek(self.path, "unit-test-key")
                self.assertEqual(failure.exception.stop_batch, status in (401, 402, 403, 429))
                self.assertNotIn("unit-test-key", str(failure.exception))
        self.post.side_effect = requests.ConnectionError("Bearer unit-test-key")
        with self.assertRaises(DeepSeekError) as failure:
            recognize_deepseek(self.path, "unit-test-key")
        self.assertNotIn("unit-test-key", str(failure.exception))

    def test_key_required_before_reading_or_sending_a_photo(self):
        for bad_key in ("", "   ", "a\nb"):
            with self.subTest(key=bad_key), self.assertRaises(DeepSeekError) as failure:
                recognize_deepseek(self.path.with_suffix(".missing"), bad_key)
            self.assertTrue(failure.exception.stop_batch)
        self.post.assert_not_called()

    def test_numeric_ticket_number_keeps_the_rows_and_flags_leading_zeros(self):
        self.data["number"] = 271
        receipt = self.call()
        self.assertEqual((receipt.number, len(receipt.items)), ("271", 1))
        self.assertTrue(any("前导零" in w for w in receipt.warnings))
        self.data["number"] = "00271"
        self.assertEqual(self.call().number, "00271")
