"""
POST /auctions/<id>/publish/ — promote a draft to scheduled.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from auctions.models import Auction
from django.utils import timezone
from properties.models import Property
from rest_framework import status
from rest_framework.test import APITestCase

from .mixins import AuctionTestMixin


def _publish_url(pk: int) -> str:
    return f"/api/v1/auctions/{pk}/publish/"


class TestAuctionPublish(APITestCase, AuctionTestMixin):
    def setUp(self):
        self.create_users()
        self.prop = self.create_property(self.dev1, address="Dev1 Publish Prop")
        # Publish requires the lot's properties to be APPROVED + PUBLISHED;
        # the mixin defaults moderation_status to PENDING.
        self.prop.moderation_status = Property.ModerationStatuses.APPROVED
        self.prop.status = Property.PropertyStatuses.PUBLISHED
        self.prop.save(update_fields=["moderation_status", "status"])

    def _create_draft(self, *, mode: str = Auction.Mode.OPEN, with_dates: bool = False):
        now = timezone.now()
        kwargs = dict(
            owner=self.dev1,
            prop=self.prop,
            mode=mode,
            status_val=Auction.Status.DRAFT,
        )
        if with_dates:
            kwargs["start"] = now + timedelta(hours=2)
            kwargs["end"] = now + timedelta(days=1)
        else:
            # The mixin's helper requires non-null start/end on create —
            # set them in the past first, then null out so the row truly
            # represents an "unconfigured" draft.
            kwargs["start"] = now + timedelta(hours=2)
            kwargs["end"] = now + timedelta(days=1)
        auction = self.create_auction(**kwargs)
        if not with_dates:
            auction.start_date = None
            auction.end_date = None
            auction.save(update_fields=["start_date", "end_date"])
        return auction

    @patch("auctions.views.publish.schedule_auction_status_tasks")
    @patch("auctions.views.publish.broadcast_auction_status")
    def test_owner_publishes_draft_with_dates_in_body(
        self, broadcast_mock, schedule_mock
    ):
        auction = self._create_draft(mode=Auction.Mode.OPEN, with_dates=False)
        self.client.force_authenticate(user=self.dev1)
        now = timezone.now()

        # `transaction.on_commit` callbacks don't fire under APITestCase's
        # outer rollback unless we capture-and-execute them ourselves.
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.client.post(
                _publish_url(auction.id),
                data={
                    "start_date": (now + timedelta(hours=2)).isoformat(),
                    "end_date": (now + timedelta(days=1)).isoformat(),
                    "min_bid_increment": "150000.00",
                },
                format="json",
            )

        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        auction.refresh_from_db()
        self.assertEqual(auction.status, Auction.Status.SCHEDULED)
        self.assertIsNotNone(auction.start_date)
        self.assertIsNotNone(auction.end_date)
        self.assertEqual(auction.min_bid_increment, Decimal("150000.00"))
        self.assertEqual(schedule_mock.call_count, 1)
        self.assertEqual(broadcast_mock.call_count, 1)

    @patch("auctions.views.publish.schedule_auction_status_tasks")
    @patch("auctions.views.publish.broadcast_auction_status")
    def test_owner_publishes_draft_using_existing_dates(
        self, broadcast_mock, schedule_mock
    ):
        auction = self._create_draft(mode=Auction.Mode.OPEN, with_dates=True)
        # Draft already has dates + increment from the helper — empty
        # publish body should pass.
        self.client.force_authenticate(user=self.dev1)
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.client.post(_publish_url(auction.id), data={}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        auction.refresh_from_db()
        self.assertEqual(auction.status, Auction.Status.SCHEDULED)

    def test_publish_without_dates_is_rejected(self):
        auction = self._create_draft(mode=Auction.Mode.OPEN, with_dates=False)
        self.client.force_authenticate(user=self.dev1)
        resp = self.client.post(_publish_url(auction.id), data={}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("start_date", resp.data)

    def test_publish_open_without_increment_is_rejected(self):
        auction = self._create_draft(mode=Auction.Mode.OPEN, with_dates=True)
        # Mixin auto-fills increment for OPEN — null it back out so we
        # can exercise the "missing increment" branch of the validator.
        auction.min_bid_increment = None
        auction.save(update_fields=["min_bid_increment"])
        self.client.force_authenticate(user=self.dev1)
        resp = self.client.post(_publish_url(auction.id), data={}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("min_bid_increment", resp.data)

    def test_other_developer_cannot_publish(self):
        auction = self._create_draft(mode=Auction.Mode.OPEN, with_dates=True)
        self.client.force_authenticate(user=self.dev2)
        resp = self.client.post(
            _publish_url(auction.id),
            data={"min_bid_increment": "150000.00"},
            format="json",
        )
        # Foreign drafts are 404 (hidden from queryset) or 403 (permission);
        # either is acceptable as long as it's not 200.
        self.assertIn(
            resp.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )

    def test_publish_non_draft_is_rejected(self):
        # Create a SCHEDULED auction directly — not a draft.
        now = timezone.now()
        auction = self.create_auction(
            owner=self.dev1,
            prop=self.prop,
            mode=Auction.Mode.OPEN,
            status_val=Auction.Status.SCHEDULED,
            start=now + timedelta(hours=2),
            end=now + timedelta(days=1),
        )
        self.client.force_authenticate(user=self.dev1)
        resp = self.client.post(
            _publish_url(auction.id),
            data={"min_bid_increment": "150000.00"},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("detail", resp.data)
