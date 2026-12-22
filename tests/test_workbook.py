"""Regression coverage for the two SATEC inventory layouts."""

from io import BytesIO
import unittest

from openpyxl import Workbook

from custom_components.sw_satec_modbus.workbook import WorkbookImportError, parse_workbook

_CONNECTION_HEADER = ("Gateway", "Subnet Mask", "כתובת IP", "MAC", "סריאלי", "ממיר תקשורת")
_ELECTRICAL_HEADER = (
    "ADD", "ערוץ", "S/N", 'משנ"ז', "מכפיל זרם ", "מס' מפסק", "גודל חיבור",
    "תלת /חד פאזי (1/3)", "קומה", "תא", "שם", "אבות ובנים (ADD של האב)",
    "תאריך בדיקה", "הערות",
)
_HVAC_HEADER = (
    "כתובת", "מספר מונה (S/N)", "סוג מונה (Type)", "מיקום וקומה",
    "שם דייר", "מספר רגיסטר", "מכפיל", "קוד תקלה", "הערות",
)


def _connection(sheet, host):
    sheet.append(_CONNECTION_HEADER)
    sheet.append(("192.0.2.1", "255.255.255.0", host, None, 1111, "ETC II"))


def _electrical_row(unit, channel, serial, phase, name, notes=None):
    return (
        unit, channel, serial, None, None, None, None, phase,
        None, None, name, None, None, notes,
    )


def _workbook_bytes(book):
    stream = BytesIO()
    book.save(stream)
    return stream.getvalue()


class WorkbookTests(unittest.TestCase):
    def test_repeated_meter_sections_preserve_routes_and_channels(self):
        book = Workbook()
        sheet = book.active
        _connection(sheet, "192.0.2.8")
        sheet.append(("COM 4",))
        sheet.merge_cells("A3:N3")
        sheet.append(("סו+10:44ג מונה: PM175  מס' מונה: 8888 מיקום הלוח: קומה א",))
        sheet.merge_cells("A4:H4")
        sheet.append(_ELECTRICAL_HEADER)
        sheet.append(_electrical_row("7", None, "8888", "3", "הזנה ראשית"))
        sheet.append(("COM 5",))
        sheet.merge_cells("A7:N7")
        sheet.append(("סוג מונה: BFM II מיקום הלוח: קומת קרקע",))
        sheet.merge_cells("A8:H8")
        sheet.append(_ELECTRICAL_HEADER)
        sheet.append(_electrical_row("7", 1, "000001", 3, "חנות לדוגמה"))
        sheet.append(_electrical_row(8, "2", "000001", "1", "משרד לדוגמה"))

        result = parse_workbook(_workbook_bytes(book))

        self.assertEqual(result.issues, ())
        main, first, second = result.meters
        self.assertEqual((main.model, main.route, main.unit_id), ("PM175", "COM 4", 7))
        self.assertEqual((first.model, first.route, first.unit_id), ("BFM-II", "COM 5", 7))
        self.assertEqual(first.endpoint, "192.0.2.8")
        self.assertEqual((first.serial, second.serial), ("000001", "000001"))
        self.assertEqual((first.channel, second.channel), (1, 2))
        self.assertEqual((first.phase_count, second.phase_count), (3, 1))
        self.assertEqual((first.source_sheet, first.source_row), (sheet.title, 10))
        self.assertEqual(first.review, ())

    def test_electrical_and_hvac_sheets_have_independent_endpoints(self):
        book = Workbook()
        power = book.active
        power.title = "חשמל"
        _connection(power, "192.0.2.9")
        power.append(("סוג מונה: PM135EH-5 שם לוח: דוגמה",))
        power.append(_ELECTRICAL_HEADER)
        power.append(_electrical_row("7", None, None, "3", "שמור Q3", "לא קיים לוח"))
        hvac = book.create_sheet('מ"א')
        _connection(hvac, "192.0.2.10")
        hvac.append(_HVAC_HEADER)
        hvac.append((7, 2222, "603С619", None, "מיזוג א", None, "אנרגייה 2 פי 10", None, "להגדרה"))
        hvac.append((9, 2223, 403, None, "מיזוג ב", None, None, None, "מורכב ולא מחווט"))
        hvac.append((10,))
        hvac.append((None, None, None, None, "מיזוג ג"))

        result = parse_workbook(_workbook_bytes(book))

        electric, first, second, placeholder = result.meters
        self.assertEqual(electric.model, "PM135EH-5")
        self.assertEqual(electric.review, ("spare", "not_installed"))
        self.assertEqual((electric.endpoint, first.endpoint), ("192.0.2.9", "192.0.2.10"))
        self.assertEqual(first.kind, "hvac")
        self.assertEqual((first.model, second.model), ("603C619", "403"))
        self.assertEqual(first.review, ("missing_register", "unverified"))
        self.assertEqual(second.review, ("missing_register", "not_connected"))
        self.assertIn("missing_name", placeholder.review)
        self.assertEqual(
            [(issue.source_row, issue.code) for issue in result.issues], [(7, "missing_unit_id")]
        )
        self.assertEqual((result.issues[0].name, result.issues[0].unit_id), ("מיזוג ג", None))

    def test_duplicates_and_malformed_slave_ids_are_reported(self):
        book = Workbook()
        sheet = book.active
        sheet.append(("סוג מונה: BFM II",))
        sheet.append(_ELECTRICAL_HEADER)
        sheet.append(_electrical_row("42", "1", "11", "3", "א"))
        sheet.append(_electrical_row(42, "2", "11", "3", "ב"))
        sheet.append(_electrical_row(43, "2", "11", "3", "ג"))
        sheet.append(_electrical_row(248, "3", "11", "3", "ד"))
        sheet.append(_electrical_row("=43", "4", "11", "3", "ה"))

        result = parse_workbook(_workbook_bytes(book))

        self.assertEqual(len(result.meters), 3)
        self.assertEqual(result.meters[0].review, ("duplicate_unit_id",))
        self.assertEqual(result.meters[1].review, ("duplicate_unit_id", "duplicate_channel"))
        self.assertEqual(result.meters[2].review, ("duplicate_channel",))
        self.assertEqual(
            [issue.source_row for issue in result.issues if issue.code == "invalid_unit_id"],
            [6, 7],
        )
        self.assertEqual(
            [(issue.name, issue.unit_id) for issue in result.issues if issue.code == "invalid_unit_id"],
            [("ד", "248"), ("ה", "=43")],
        )

    def test_invalid_workbook(self):
        with self.assertRaisesRegex(WorkbookImportError, "invalid_workbook"):
            parse_workbook(b"plain text")
