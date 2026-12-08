"""Tests for library/numberwords: words to numbers and back.

    python3 -m unittest discover -s library/numberwords/tests
"""

import sys
import unittest
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from numberwords import words_to_number, number_to_words, NotANumber  # noqa: E402

# words -> number
READ = [
    ("zero", "0"), ("one", "1"), ("seven", "7"), ("ten", "10"),
    ("eleven", "11"), ("fifteen", "15"), ("nineteen", "19"),
    ("twenty", "20"), ("twenty one", "21"), ("twenty-one", "21"),
    ("Forty-Two", "42"), ("ninety nine", "99"),
    ("one hundred", "100"), ("a hundred", "100"), ("hundred and one", None),
    ("one hundred and one", "101"), ("one hundred one", "101"),
    ("one hundred and fifteen", "115"), ("one hundred fifteen", "115"),
    ("two hundred and twenty-two", "222"), ("nine hundred and ninety nine", "999"),
    ("one thousand", "1000"), ("a thousand", "1000"),
    ("one thousand and seventeen", "1017"), ("one thousand seventeen", "1017"),
    ("one thousand, two hundred and thirty-four", "1234"),
    ("fifteen hundred", "1500"), ("twelve hundred and five", "1205"),
    ("ten thousand", "10000"), ("twenty one thousand", "21000"),
    ("one hundred thousand", "100000"),
    ("nine hundred and ninety nine thousand nine hundred and ninety nine", "999999"),
    ("one million", "1000000"), ("a million", "1000000"),
    ("one million and five", "1000005"),
    ("two million three hundred thousand", "2300000"),
    ("one billion", "1000000000"), ("three trillion", "3000000000000"),
    ("one million one thousand and one", "1001001"),
    ("a thousand a hundred", "1100"),
    ("minus three", "-3"), ("negative twelve", "-12"),
    ("minus one thousand and one", "-1001"),
    ("fifteen point nine", "15.9"), ("fifteen point nine five", "15.95"),
    ("zero point five", "0.5"), ("point five", "0.5"),
    ("three point one four one five nine", "3.14159"),
    ("one point oh five", "1.05"), ("two point nought one", "2.01"),
    ("minus zero point two five", "-0.25"), ("ten dot five", "10.5"),
    ("one hundred point zero", "100.0"),
    ("3", "3"), ("1017", "1017"), ("1,017", "1017"), ("3 million", "3000000"),
    ("2.5 billion", "2500000000"), ("12.75", "12.75"),
    ("  One   THOUSAND  and   seventeen ", "1017"),
    ("one point 5", "1.5"),
]

REFUSED = [
    "", "   ", "minus", "point", "fifteen point", "banana", "one banana",
    "two three", "twenty twenty", "eleven one", "twenty eleven",
    "one hundred two hundred", "thousand", "hundred", "million thousand",
    "one thousand one million", "one thousand thousand",
    "and one", "one and", "a", "a five", "one a hundred",
    "fifteen point nine point five", "one point twenty",
    "five zero", "3 4",
]

# number -> words (British, with "and")
WRITE = [
    (0, "zero"), (1, "one"), (7, "seven"), (13, "thirteen"), (20, "twenty"),
    (21, "twenty-one"), (99, "ninety-nine"), (100, "one hundred"),
    (101, "one hundred and one"), (115, "one hundred and fifteen"),
    (999, "nine hundred and ninety-nine"), (1000, "one thousand"),
    (1017, "one thousand and seventeen"), (1100, "one thousand one hundred"),
    (1234, "one thousand two hundred and thirty-four"),
    (10000, "ten thousand"), (100000, "one hundred thousand"),
    (1000005, "one million and five"),
    (2300000, "two million three hundred thousand"),
    (1001001, "one million one thousand and one"),
    (3000000000000, "three trillion"),
    (-3, "minus three"), (-1001, "minus one thousand and one"),
    (15.9, "fifteen point nine"), (15.95, "fifteen point nine five"),
    (0.5, "zero point five"), (-0.25, "minus zero point two five"),
    (3.14159, "three point one four one five nine"),
    (1.05, "one point zero five"), (100.0, "one hundred"),
    (2.0000001, "two"), (1e6, "one million"),
]

# American: no "and"
WRITE_AMERICAN = [
    (101, "one hundred one"), (1017, "one thousand seventeen"),
    (1234, "one thousand two hundred thirty-four"),
    (1000005, "one million five"),
]


class ReadTest(unittest.TestCase):
    def test_reads(self):
        for text, want in READ:
            with self.subTest(text=text):
                if want is None:
                    with self.assertRaises(NotANumber):
                        words_to_number(text)
                else:
                    self.assertEqual(words_to_number(text), Decimal(want))

    def test_refuses(self):
        for text in REFUSED:
            with self.subTest(text=text):
                with self.assertRaises(NotANumber):
                    words_to_number(text)

    def test_says_which_word(self):
        with self.assertRaises(NotANumber) as cm:
            words_to_number("one banana")
        self.assertIn("'banana'", str(cm.exception))


class WriteTest(unittest.TestCase):
    def test_british(self):
        for n, want in WRITE:
            with self.subTest(n=n):
                self.assertEqual(number_to_words(n), want)

    def test_american(self):
        for n, want in WRITE_AMERICAN:
            with self.subTest(n=n):
                self.assertEqual(number_to_words(n, use_and=False), want)

    def test_places(self):
        self.assertEqual(number_to_words(3.14159, places=2), "three point one four")
        self.assertEqual(number_to_words(2.5, places=0), "two")   # half to even
        self.assertEqual(number_to_words(3.5, places=0), "four")

    def test_too_big(self):
        with self.assertRaises(NotANumber):
            number_to_words(10 ** 15)
        with self.assertRaises(NotANumber):
            number_to_words(float('inf'))


class RoundTripTest(unittest.TestCase):
    def test_round_trip(self):
        for n in [0, 5, 17, 40, 101, 999, 1001, 12345, 700007, 1000001,
                  987654321, 123456789012345, -42, 0.5, 15.95, -3.25]:
            for use_and in (True, False):
                with self.subTest(n=n, use_and=use_and):
                    words = number_to_words(n, use_and)
                    self.assertEqual(words_to_number(words), Decimal(str(n)))


if __name__ == '__main__':
    unittest.main()
