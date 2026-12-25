from django.test import SimpleTestCase

from .serializers import ReviewWriteSerializer


# The written review is optional: leaving it out, empty or null must all be accepted.
class OptionalReviewTextTests(SimpleTestCase):
    def test_review_text_is_optional(self):
        for payload in ({}, {'review_text': ''}, {'review_text': None}):
            with self.subTest(payload=payload):
                s = ReviewWriteSerializer(data={'overall_rating': 4, **payload})
                self.assertTrue(s.is_valid(), s.errors)
                self.assertEqual(s.validated_data['review_text'], '')

    def test_review_text_is_kept_when_given(self):
        s = ReviewWriteSerializer(data={'overall_rating': 5, 'review_text': 'Great carrier'})
        self.assertTrue(s.is_valid(), s.errors)
        self.assertEqual(s.validated_data['review_text'], 'Great carrier')
