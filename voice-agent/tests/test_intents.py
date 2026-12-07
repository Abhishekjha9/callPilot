import unittest
from datetime import date, time

from intents import parse, parse_contact, parse_day, parse_time

MONDAY = date(2026, 12, 7)


class IntentTests(unittest.TestCase):
    def test_capability_cases_that_the_local_model_failed(self):
        cases = [
            ("Hi, what services do you offer?", False, None, None),
            ("Do you have any openings tomorrow?", True, date(2026, 12, 8), None),
            ("Can I book a call on December 10th?", True, date(2026, 12, 10), None),
            ("Please book me for 3 pm on 2026-12-09, my name is Priya.", True, date(2026, 12, 9), time(15)),
            ("How much does a website cost?", False, None, None),
            ("Thanks, that's all for today.", False, MONDAY, None),
            ("Is Wednesday available?", True, date(2026, 12, 9), None),
            ("I'd like the 11:30 slot on December 8.", True, date(2026, 12, 8), time(11, 30)),
            ("My budget is about five thousand dollars.", False, None, None),
            ("What times are free on Friday?", True, date(2026, 12, 11), None),
            ("Yes, that's correct.", False, None, None),
            ("Book 10 am next Monday please.", True, date(2026, 12, 14), time(10)),
        ]
        for text, scheduling, day, at in cases:
            intent = parse(text, MONDAY)
            self.assertEqual((intent.scheduling, intent.day, intent.at), (scheduling, day, at), text)

    def test_dates(self):
        self.assertEqual(parse_day("the day after tomorrow", MONDAY), date(2026, 12, 9))
        self.assertEqual(parse_day("this Monday", MONDAY), MONDAY)
        self.assertEqual(parse_day("Monday", MONDAY), date(2026, 12, 14))
        self.assertEqual(parse_day("on the 3rd", MONDAY), date(2027, 1, 3))
        self.assertEqual(parse_day("10th of January", MONDAY), date(2027, 1, 10))
        self.assertEqual(parse_day("Dec 25", MONDAY), date(2026, 12, 25))
        self.assertIsNone(parse_day("February 30", MONDAY))
        self.assertIsNone(parse_day("sometime soon", MONDAY))

    def test_times(self):
        self.assertEqual(parse_time("at 3:30 p.m."), time(15, 30))
        self.assertEqual(parse_time("12 am"), time(0))
        self.assertEqual(parse_time("noon works"), time(12))
        self.assertEqual(parse_time("around 4"), time(16))
        self.assertEqual(parse_time("at 9 o'clock"), time(9))
        self.assertIsNone(parse_time("13 pm"))
        self.assertIsNone(parse(("Call me on 98450 12345"), MONDAY).at)

    def test_contact(self):
        self.assertEqual(parse_contact("My name is asha rao and my number is 98450 12345"),
                         {"name": "Asha Rao", "phone": "98450 12345"})
        self.assertEqual(parse_contact("email me at asha.rao at example dot com")["email"], "asha.rao@example.com")
        self.assertEqual(parse_contact("It's ravi@example.org."), {"email": "ravi@example.org"})
        self.assertEqual(parse_contact("Book December 9"), {})
        self.assertEqual(parse_contact("Hi, I'm Sam Rivera. Please book tomorrow at three PM."), {"name": "Sam Rivera"})
        self.assertEqual(parse_contact("I am Priya"), {"name": "Priya"})
        for text in ("I'm looking for a checkup", "I'm Free on Tuesday", "i'm not sure", "I am Calling about a visit"):
            self.assertNotIn("name", parse_contact(text), text)
        self.assertEqual(parse_contact("Book on 2026-12-09"), {})


class SpeechTests(unittest.TestCase):
    def test_speakable_times_and_zones(self):
        from toolkit import speakable
        self.assertEqual(speakable("I have 9:00 AM, 9:30 AM or 12:00 PM free, Asia/Kolkata time."),
                         "I have 9 AM, 9:30 AM or 12 PM free, Kolkata time.")
        self.assertEqual(speakable("America/Argentina/Buenos_Aires"), "Buenos Aires")
        self.assertEqual(speakable("December 8 at 10:30 AM IST"), "December 8 at 10:30 AM IST")


if __name__ == "__main__":
    unittest.main()
