"""Independent scorer and stop conditions. No browser startup in these tests."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import probe_complex_browser as probe


class BookingChecks(unittest.TestCase):
    def setUp(self):
        booking = self.booking = probe.Booking()
        receipt = f"{booking.inputs['shipment']} / West / 4 boxes / " + "1" * 32
        booking.events = ["GET /", "GET /book", "GET /form", "GET /zones", "zones ready",
                          "confirm Reserve shipment?", "POST /reserve"]
        booking.ledger = [dict(body=json.dumps(booking.inputs), receipt=receipt)]
        booking.dom = dict(main=booking.url, popup=booking.url + "book", active="main", pages=2,
                           opener=True, frames=[booking.url + "book", booking.url + "form"],
                           fields=dict(shipment=booking.inputs["shipment"], units="13", zone="West"),
                           mode="delivery", notify=True, saved=receipt, receipt=receipt)
        self.export = dict(receipt=receipt)

    def test_good(self):
        self.assertEqual(probe.check(self.booking, self.export), dict(submissions=1, wrong={}, missing=[]))

    def test_same_box_count_wrong_units(self):
        self.booking.dom["fields"]["units"] = "14"
        self.booking.ledger[0]["body"] = json.dumps(dict(self.booking.inputs, units="14"))
        self.assertEqual(probe.check(self.booking, self.export)["wrong"], {"units": "14"})

    def test_receipt_alone_does_not_prove_submission(self):
        self.booking.ledger.clear()
        with self.assertRaisesRegex(ValueError, "unexpected events"):
            probe.check(self.booking, self.export)

    def test_missing_ready(self):
        self.booking.events.remove("zones ready")
        with self.assertRaisesRegex(ValueError, "unexpected events"):
            probe.check(self.booking, self.export)

    def test_wrong_active_page(self):
        self.booking.dom["active"] = "booking"
        with self.assertRaisesRegex(ValueError, "page mismatch"):
            probe.check(self.booking, self.export)

    def test_inconsistent_submission(self):
        self.booking.dom["notify"] = False
        with self.assertRaisesRegex(ValueError, "POST differs"):
            probe.check(self.booking, self.export)

    def test_wrong_box_count_everywhere(self):
        receipt = self.export["receipt"].replace("4 boxes", "3 boxes")
        self.export["receipt"] = self.booking.ledger[0]["receipt"] = receipt
        self.booking.dom.update(receipt=receipt, saved=receipt)
        with self.assertRaisesRegex(ValueError, "invalid booking result"):
            probe.check(self.booking, self.export)

    def test_stale_export(self):
        with self.assertRaisesRegex(ValueError, "export mismatch"):
            probe.check(self.booking, {"receipt": "stale"})

    def test_foreign_origin(self):
        route = Mock()
        route.request.url = probe.Booking().url
        route.request.method = "GET"
        self.booking.route(route)
        route.abort.assert_called_once_with()
        route.fulfill.assert_not_called()

    def test_stop_after_failed_discovery(self):
        with TemporaryDirectory() as temp, patch.object(probe, "explore", side_effect=TimeoutError("stalled")):
            root = Path(temp) / "run"
            with self.assertRaisesRegex(TimeoutError, "stalled"):
                probe.probe(root)
            report = json.loads((root / "report.json").read_bytes())
            self.assertEqual(report["failed"], "explore")
            self.assertFalse(report["ok"])
            self.assertEqual(report["error"], "TimeoutError: stalled")
            self.assertFalse(list(root.rglob("plan.json")))


if __name__ == "__main__":
    unittest.main()
