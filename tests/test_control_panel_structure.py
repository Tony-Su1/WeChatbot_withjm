import unittest
from pathlib import Path

from bs4 import BeautifulSoup


ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "templates" / "config_editor.html"


class ControlPanelStructureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.content = TEMPLATE.read_text(encoding="utf-8")
        cls.soup = BeautifulSoup(cls.content, "html.parser")

    def test_every_navigation_target_exists(self):
        targets = {
            element.get("data-target")
            for element in self.soup.select("[data-target]")
            if element.get("data-target")
        }
        missing = sorted(target for target in targets if self.soup.find(id=target) is None)
        self.assertEqual([], missing)

    def test_configuration_panels_stay_inside_main_form(self):
        form = self.soup.find("form", id="configForm")
        self.assertIsNotNone(form)
        panels = self.soup.select(".content-area .content-panel")
        self.assertGreater(len(panels), 10)
        for panel in panels:
            self.assertIn(panel, form.descendants, panel.get("id"))

    def test_jm_settings_are_inside_hidden_features_panel(self):
        panel = self.soup.find(id="section-text-commands")
        self.assertIsNotNone(panel)
        self.assertIsNotNone(panel.find(attrs={"name": "ENABLE_JM_DOWNLOAD"}))
        self.assertIsNotNone(panel.find(attrs={"name": "ENABLE_JM_NATURAL_LANGUAGE"}))
        self.assertIsNotNone(panel.find(attrs={"name": "ENABLE_JM_RECOMMENDATION"}))

    def test_removed_one_click_diagnostics_are_not_linked(self):
        self.assertNotIn("run_one_key_detection", self.content)
        self.assertNotIn("一键检测.bat", self.content)


if __name__ == "__main__":
    unittest.main()
