import unittest

from ai_team import miniyaml


class MiniYamlTests(unittest.TestCase):
    def test_nested_mapping_and_sequence(self):
        data = miniyaml.load(
            """
defaults:
  temperature: 0.2
  json_mode: false
roles:
  worker:
    model: qwen
    max_iterations: 60
verify:
  - cmd: go build ./...
    expect_exit: 0
  - cmd: test -f x
    expect_exit: 0
"""
        )
        self.assertEqual(data["defaults"]["temperature"], 0.2)
        self.assertIs(data["defaults"]["json_mode"], False)
        self.assertEqual(data["roles"]["worker"]["max_iterations"], 60)
        self.assertEqual(data["verify"][1]["cmd"], "test -f x")

    def test_inline_values_and_comments(self):
        data = miniyaml.load(
            """
depends_on: [p001, p002]
empty: []
mapping: {a: 1, b: two}
title: "a # not a comment"
# full line comment
value: 3  # trailing comment
"""
        )
        self.assertEqual(data["depends_on"], ["p001", "p002"])
        self.assertEqual(data["empty"], [])
        self.assertEqual(data["mapping"], {"a": 1, "b": "two"})
        self.assertEqual(data["title"], "a # not a comment")
        self.assertEqual(data["value"], 3)

    def test_scalars(self):
        data = miniyaml.load("a: true\nb: null\nc: 1.5\nd: 'quoted'\n")
        self.assertIs(data["a"], True)
        self.assertIsNone(data["b"])
        self.assertEqual(data["c"], 1.5)
        self.assertEqual(data["d"], "quoted")

    def test_duplicate_key_rejected(self):
        with self.assertRaises(miniyaml.MiniYamlError):
            miniyaml.load("a: 1\na: 2\n")

    def test_bad_indentation_rejected(self):
        with self.assertRaises(miniyaml.MiniYamlError):
            miniyaml.load("a:\n    b: 1\n  c: 2\n")


if __name__ == "__main__":
    unittest.main()
