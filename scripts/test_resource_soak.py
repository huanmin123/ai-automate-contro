"""Offline boundary checks for the Windows resource soak and its audit."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import probe_resource_soak as soak


class ResourceSoakTests(unittest.TestCase):
    def setUp(self):
        self.baseline = dict(pid=42, active_processes=1, working_set=1024, private=8192, handles=13, threads=4)
        self.entries = [
            dict(start=i * soak.INTERVAL, end=i * soak.INTERVAL + 1, resources=self.baseline.copy(),
                 evidence=dict(index=i + 1, run_ids=[str(i)]))
            for i in range(soak.COUNT)
        ]

    def summary(self, elapsed=soak.WINDOW):
        return soak.summarize(self.entries, self.baseline, elapsed, 2)

    def test_thresholds_apply_even_if_last_batch_recovers(self):
        middle = self.entries[10]["resources"]
        for name, limit in soak.GROWTH.items():
            with self.subTest(name=name):
                middle[name] += limit
                self.assertEqual(self.summary()["peak"][name], middle[name])
                middle[name] += 1
                with self.assertRaisesRegex(RuntimeError, name):
                    self.summary()
                middle[name] = self.baseline[name]

    def test_invalid_sample_or_leftover(self):
        for change in (dict(pid=43), dict(active_processes=2), dict(private=0), dict(threads=None)):
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                soak.validate_sample(self.baseline | change, self.baseline)

    def test_settle_deadline_includes_final_observation(self):
        for at, active in ((4.999, 1), (5, 1), (5, 2), (5.001, 1)):
            with self.subTest(at=at, active=active), patch.object(soak.time, "sleep"), \
                    patch.object(soak.time, "monotonic", side_effect=[0, 4.96, at]):
                count = iter([2, active]).__next__
                if at <= 5 and active == 1:
                    self.assertEqual(soak.settled(count), 1)
                else:
                    with self.assertRaises(RuntimeError):
                        soak.settled(count)

    def test_timing(self):
        self.assertEqual(self.summary()["active"], soak.WINDOW - 2)
        for elapsed in (soak.WINDOW - 1, soak.LIMIT + 1):
            with self.assertRaisesRegex(RuntimeError, "observation window"):
                self.summary(elapsed)
        self.entries[1]["start"] -= .001
        with self.assertRaisesRegex(RuntimeError, "timing"):
            self.summary()

    def test_missing_or_reused_run(self):
        self.entries[-1]["evidence"]["run_ids"] = ["0"]
        with self.assertRaisesRegex(RuntimeError, "duplicate"):
            self.summary()
        self.entries.pop()
        with self.assertRaisesRegex(RuntimeError, "missing batch"):
            self.summary()

    def test_reaudit_rejects_drift(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        entries = self.entries[:2] + self.entries
        names = [*soak.WARMUP, *(f"{n:02}" for n in range(1, soak.COUNT + 1))]
        for name, entry in zip(names, entries):
            (root / name).mkdir()
            soak.ev._save(root / name, "batch", entry)
        with patch.object(soak.base, "audit", side_effect=lambda folder, i: self.entries[i - 1]["evidence"]):
            self.assertEqual(soak.reread(root, entries), self.baseline)
            entries[-1]["end"] += 1
            with self.assertRaisesRegex(RuntimeError, "batch drift"):
                soak.reread(root, entries)
            entries[-1]["end"] -= 1
        with patch.object(soak.base, "audit", return_value={"index": 1, "run_ids": ["changed"]}):
            with self.assertRaisesRegex(RuntimeError, "batch drift"):
                soak.reread(root, entries)


if __name__ == "__main__":
    unittest.main()
