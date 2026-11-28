import unittest

from pipeline.sharding import build_shards


class ShardTests(unittest.TestCase):
    def test_whole_documents_and_exact_separator_cost(self):
        docs = {"b": "beta", "a": "alpha"}
        whole = '[source "a"]\nalpha\n\n[source "b"]\nbeta'
        self.assertEqual(build_shards(docs, len(whole), len), [(whole, ["a", "b"])])
        parts = build_shards(docs, len(whole) - 1, len)
        self.assertEqual([sources for _, sources in parts], [["a"], ["b"]])

    def test_split_reassembles_unicode_input_exactly(self):
        body = "α📖漢 é\r\n" * 18
        count = lambda s: len(s.encode("utf-8"))
        shards = build_shards({"text": body}, 35, count)
        self.assertGreater(len(shards), 1)
        self.assertEqual("".join(s.removeprefix('[source "text"]\n') for s, _ in shards), body)
        self.assertTrue(all(count(s) <= 35 and ids == ["text"] for s, ids in shards))

    def test_continuations_keep_their_page_marker(self):
        body = "[p. 1]\n" + "a" * 39 + "\n[p. 2]\n" + "b" * 38
        for budget in range(24, 48):
            with self.subTest(budget=budget):
                shards = build_shards({"pdf": body}, budget, len)
                reconstructed = []
                for text, _ in shards:
                    self.assertLessEqual(len(text), budget)
                    chunk = text.split("\n", 1)[1]
                    self.assertTrue(chunk.startswith(("[p. 1]\n", "[p. 2]\n")))
                    if "b" in chunk:
                        self.assertIn("[p. 2]\n", chunk)
                    reconstructed.append(chunk.replace("[p. 1]\n", "").replace("[p. 2]\n", ""))
                self.assertEqual("".join(reconstructed), "a" * 39 + "\n" + "b" * 38)

    def test_abstract_and_contents_are_repeated(self):
        body = "# Abstract\nFinding.\n\n# Contents\n1. Study\n2. Results\n\n" + "Methods. " * 80
        chunks = build_shards({"paper": body}, 130, len)
        self.assertGreater(len(chunks), 1)
        for text, _ in chunks:
            self.assertIn("# Abstract\nFinding.", text)
            self.assertIn("# Contents\n1. Study\n2. Results", text)
            self.assertLessEqual(len(text), 130)

    def test_infeasible_inputs_are_explicit(self):
        with self.assertRaisesRegex(ValueError, "budget"):
            build_shards({}, 0, len)
        with self.assertRaisesRegex(ValueError, "budget"):
            build_shards({"paper": "# Abstract\n" + "word " * 50}, 80, len)
        with self.assertRaisesRegex(ValueError, "budget"):
            build_shards({"paper": "[p. 100000]\nabc"}, 21, len)
        self.assertEqual(build_shards({}, 200, len), [])
