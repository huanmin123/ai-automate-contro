"""Local Chromium only. No model or external business systems."""
import unittest

from playwright.sync_api import sync_playwright

from blind_cases import CASES, site


class BlindCases(unittest.TestCase):
    def test_purchase_click_before_fill_resets_result(self):
        case = next(c for c in CASES if c.slug == "purchase")
        with site(case) as url, sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                page = browser.new_page()
                for early in (True, False):
                    page.goto(url)
                    button = page.locator("button").nth(case.target)
                    if early:
                        button.click()
                    for i, value in enumerate(case.inputs):
                        page.locator("input").nth(i).fill(value)
                    if not early:
                        button.click()
                    observed = page.evaluate("window.snapshot()")
                    self.assertEqual(observed["operations"], 3)
                    self.assertEqual(observed["text"], "等待查询" if early else "452.00")
                    self.assertEqual(case.verify(observed, observed["text"], observed["text"]), not early)
            finally:
                browser.close()

    def test_twenty_business_results(self):
        self.assertEqual(len(CASES), 20)
        self.assertEqual(len({case.slug for case in CASES}), 20)
        self.assertEqual(len({case.request for case in CASES}), 20)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                page = browser.new_page()
                for case in CASES:
                    with self.subTest(case=case.slug), site(case) as url:
                        self.assertEqual(page.goto(url).status, 200)
                        expected = case.expected
                        self.assertFalse(case.verify(page.evaluate("window.snapshot()"), expected, expected))
                        for i, value in enumerate(case.inputs):
                            page.locator("input").nth(i).fill(value)
                        if case.target is not None:
                            page.locator("button").nth(case.target).click()
                        observed = page.evaluate("window.snapshot()")
                        self.assertTrue(case.verify(observed, expected), observed)
                        self.assertTrue(case.verify(observed, expected + "\n", expected))
                        self.assertFalse(case.verify(observed, "错误文件", expected))
                        self.assertFalse(case.verify(observed, expected, "错误回复"))
                        if case.target is not None:
                            page.locator("button").nth(case.target).click()
                            self.assertFalse(case.verify(page.evaluate("window.snapshot()"), expected, expected))
                        if case.slug == "stock":
                            page.locator("h2").evaluate("el => el.textContent = Number(el.textContent)+1")
                            wrong = page.evaluate("window.snapshot()")
                            self.assertEqual(wrong["text"], "108")
                            self.assertFalse(case.verify(wrong, "108"))
                            self.assertFalse(case.verify(wrong, "108", "108"))
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
