import unittest

from hermes_muse.kernel.store.migrate import background


class BackgroundDeliveryTests(unittest.TestCase):
    def test_seeded_cron_delivery_turn_is_background(self):
        self.assertTrue(background("[Cron delivery: Muse]\nHeads up: the booking is tomorrow."))

    def test_owner_words_are_not_background(self):
        self.assertFalse(background("Can you draft a reply to Amy?"))


if __name__ == "__main__":
    unittest.main()
