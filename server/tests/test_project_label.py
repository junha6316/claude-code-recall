# -*- coding: utf-8 -*-
"""timeline.project_label: home-directory sessions read as "~ (home)"."""
import unittest

from recall_pipeline.timeline import project_label

FALLBACK = "-Users-user-Projects-acme-api"


class ProjectLabelTest(unittest.TestCase):

    def test_home_directories_are_labelled_home(self):
        for cwd in ("/Users/a", "/home/a", "/root",
                    "/Users/a/", "/home/a/", "/root/", "/Users/junha.park//"):
            with self.subTest(cwd=cwd):
                self.assertEqual(project_label(cwd, FALLBACK), "~ (home)")

    def test_project_directories_use_their_basename(self):
        cases = {
            "/Users/a/Projects/x": "x",
            "/Users/a/Projects/x/": "x",
            "/home/a/code/recall": "recall",
            "/root/work": "work",
            "/Users": "Users",
            "/home": "home",
            "/tmp": "tmp",
        }
        for cwd, label in cases.items():
            with self.subTest(cwd=cwd):
                self.assertEqual(project_label(cwd, FALLBACK), label)

    def test_missing_cwd_falls_back_to_dirname(self):
        for cwd in (None, ""):
            with self.subTest(cwd=cwd):
                self.assertEqual(project_label(cwd, FALLBACK), "api")
                self.assertEqual(project_label(cwd, "-Users-a"), "a")

    def test_root_slash_falls_back_to_dirname(self):
        # Unchanged: "/" has no basename, so the dirname decides.
        self.assertEqual(project_label("/", FALLBACK), "api")


if __name__ == "__main__":
    unittest.main()
