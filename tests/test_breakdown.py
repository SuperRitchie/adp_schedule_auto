import unittest

from team_schedule_parser import build_employee_ics


class BreakdownTests(unittest.TestCase):
    def calendar(self, segments):
        shift = dict(date="2026-12-27", shift_id="1", employee_slug="test",
                     start_time="8:00 AM", end_time="12:00 PM",
                     start_datetime="2026-12-27T08:00", end_datetime="2026-12-27T12:00",
                     hours=4, shift_title="MSD", shift_segments=segments)
        return build_employee_ics(dict(employee_name="Test", employee_slug="test", shifts=[shift]),
                                  tzid="America/Vancouver", location="", alarm_minutes=[])

    def test_other_day_uses_event_time(self):
        result = self.calendar("2:00 PM - 4:30 PM — MSD\n4:30 PM - 4:45 PM — Break\n4:45 PM - 7:00 PM — MSD")
        self.assertIn("DESCRIPTION:Time: 8:00 AM - 12:00 PM", result)
        self.assertNotIn("4:30 PM", result)

    def test_four_hours_without_break(self):
        text = "8:00 AM - 12:00 PM — MSD (4h)"
        self.assertIn(text, self.calendar(text))

    def test_valid_break(self):
        text = "8:00 AM - 10:00 AM — MSD\n10:00 AM - 10:15 AM — Break\n10:15 AM - 12:00 PM — MSD"
        self.assertIn("10:15 AM — Break", self.calendar(text))
