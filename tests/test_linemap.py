import unittest

from syntax_import import LineMap


class LineMapTests(unittest.TestCase):
    def test_coerce_forms(self):
        self.assertTrue(LineMap.coerce(None).is_identity)
        self.assertEqual(LineMap.coerce([3, None, 5]).to_dict(), {1: 3, 2: None, 3: 5})
        self.assertEqual(LineMap.coerce({2: 7}).get(2), 7)
        with self.assertRaises(TypeError):
            LineMap.coerce("bad") # type: ignore
        with self.assertRaises(TypeError):
            LineMap({0: 1}) # type: ignore
        with self.assertRaises(TypeError):
            LineMap({1: "x"}) # type: ignore

    def test_resolve_falls_back_to_previous_then_next(self):
        m = LineMap({1: None, 2: 10, 3: None, 4: 20})
        self.assertEqual(m.resolve(2), 10)
        self.assertEqual(m.resolve(3), 10)
        self.assertEqual(m.resolve(1), 10)
        self.assertEqual(m.resolve(99), 20)
        self.assertEqual(LineMap({}).resolve(5), 1)

    def test_compose(self):
        c_to_b = LineMap({1: 2, 2: 3, 3: None})
        b_to_a = LineMap({1: 1, 2: 5, 3: 6})
        self.assertEqual(c_to_b.compose(b_to_a).to_dict(), {1: 5, 2: 6, 3: None})
        self.assertIs(LineMap.identity().compose(b_to_a), b_to_a)
        self.assertIs(c_to_b.compose(None), c_to_b)


if __name__ == "__main__":
    unittest.main()
