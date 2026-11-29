import random
import unittest
from dataclasses import replace

from q_bounce_gui import CODE_FIELDS, CODE_STEPS, animation_plan, decode_settings, encode_settings, parse_settings


class ParameterCodeTests(unittest.TestCase):
    def setUp(self):
        self.defaults = parse_settings(dict(CODE_FIELDS))

    def test_published_codes_remain_readable(self):
        for code, changes in [
            ("0", {}),
            ("2", {"base_width_px": 301}),
            ("2yjvwn5", {"base_width_px": 320, "pressed_width_ratio": 1.75}),
            ("a3s3v", {"pressed_width_ratio": 1.234}),
        ]:
            expected = replace(self.defaults, **changes)
            self.assertEqual(decode_settings(code), expected)
            self.assertEqual(encode_settings(expected), code)

    def test_nearby_combinations(self):
        rng = random.Random(42)
        for radius, max_length in [(1, 5), (2, 6)]:
            for _ in range(100):
                values = {key: baseline + step * rng.randint(-radius, radius)
                          for (key, baseline), step in zip(CODE_FIELDS, CODE_STEPS)}
                settings = parse_settings(values)
                code = encode_settings(settings)
                self.assertLessEqual(len(code), max_length)
                self.assertEqual(decode_settings(code), settings)

    def test_manual_precision_and_limits(self):
        settings = replace(self.defaults, pressed_width_ratio=1.0000000000000002,
                           ease_start_percent=5e-324, press_ms=10000, transition_frames=120)
        self.assertEqual(decode_settings(encode_settings(settings)), settings)

    def test_reject_malformed_codes(self):
        for code in ("", "00", "!", "z", "_Q_0", "x" * 129):
            with self.assertRaises(ValueError):
                decode_settings(code)

    def test_relaxed_height(self):
        for height, unit, expected in [(100, "%", 200), (125.25, "%", 250), (145, "px", 145)]:
            settings = replace(self.defaults, base_height=height, base_height_unit=unit)
            self.assertEqual(decode_settings(encode_settings(settings)), settings)
            size, frames = animation_plan((600, 400), settings)
            self.assertEqual(size, (600, expected))
            self.assertEqual(frames[0].height, expected)
            self.assertEqual(min(frame.height for frame in frames), round(expected * 0.49))

    def test_height_validation(self):
        for height, unit in [(0, "%"), (10.5, "px"), (100, "倍")]:
            with self.assertRaises(ValueError):
                parse_settings(dict(CODE_FIELDS, base_height=height, base_height_unit=unit))
