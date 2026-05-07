"""
POST /auctions/<id>/publish/ — promote a developer's DRAFT auction to
SCHEDULED. Body may contain any subset of the publish-required fields
(start_date, end_date, mode, min_bid_increment, propertyIds, ...) —
missing values fall back to whatever is already on the draft.

Validation mirrors the strict (non-draft) branch of
`AuctionCreateSerializer.validate` but applied to the merged payload,
so a draft saved with relaxed rules still has to satisfy the full set
of constraints before going live.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from auctions.models import Auction, AuctionProperty
from auctions.permissions import IsAuctionOwnerOrAdmin
from auctions.realtime import broadcast_auction_status
from auctions.serializers import AuctionDetailSerializer
from properties.services.compatibility import BLOCKING_AUCTION_STATUSES
from auctions.tasks import schedule_auction_status_tasks
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from properties.models import Property
from rest_framework import serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView


class AuctionPublishSerializer(serializers.Serializer):
    """
    Optional overrides at publish time. Anything missing is taken from
    the existing draft.
    """

    mode = serializers.ChoiceField(
        choices=Auction.Mode.choices, required=False
    )
    min_price = serializers.DecimalField(
        max_digits=14, decimal_places=2, required=False, min_value=Decimal("0")
    )
    min_bid_increment = serializers.DecimalField(
        max_digits=14, decimal_places=2, required=False, allow_null=True
    )
    start_date = serializers.DateTimeField(required=False)
    end_date = serializers.DateTimeField(required=False)
    show_price_to_brokers = serializers.BooleanField(required=False)
    propertyIds = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        required=False,
        allow_empty=False,
    )

    def validate(self, attrs):
        instance: Auction = self.context["auction"]

        # Merge provided overrides on top of the current draft.
        merged_mode = attrs.get("mode", instance.mode)
        merged_min_price = attrs.get("min_price", instance.min_price)
        merged_min_increment = attrs.get(
            "min_bid_increment", instance.min_bid_increment
        )
        merged_start = attrs.get("start_date", instance.start_date)
        merged_end = attrs.get("end_date", instance.end_date)
        merged_show_price = attrs.get(
            "show_price_to_brokers", instance.show_price_to_brokers
        )

        property_ids = attrs.get("propertyIds")
        if property_ids is None:
            property_ids = list(
                instance.properties.values_list("id", flat=True)
            )
        property_ids = list(dict.fromkeys(property_ids))

        # === Strict publish-time checks (same as create's non-draft path) ===
        if not property_ids:
            raise serializers.ValidationError(
                {"propertyIds": ["Нужно выбрать хотя бы один объект."]}
            )

        if merged_mode == Auction.Mode.OPEN and len(property_ids) != 1:
            raise serializers.ValidationError(
                {
                    "propertyIds": [
                        "Для открытого аукциона нужно выбрать ровно один объект."
                    ]
                }
            )

        if not merged_start:
            raise serializers.ValidationError(
                {"start_date": ["Дата начала обязательна."]}
            )
        if not merged_end:
            raise serializers.ValidationError(
                {"end_date": ["Дата окончания обязательна."]}
            )

        now = timezone.now()
        min_offset = getattr(
            settings, "AUCTION_MIN_START_OFFSET", timedelta(hours=1)
        )
        min_dur = getattr(
            settings, "AUCTION_MIN_DURATION", timedelta(hours=12)
        )
        max_dur = getattr(
            settings, "AUCTION_MAX_DURATION", timedelta(days=30)
        )

        if merged_start < now + min_offset:
            raise serializers.ValidationError(
                {
                    "start_date": [
                        f"Дата начала должна быть не менее чем на {min_offset} "
                        "от текущего момента."
                    ]
                }
            )
        if merged_end <= merged_start:
            raise serializers.ValidationError(
                {"end_date": ["Дата окончания должна быть больше даты начала."]}
            )
        dur = merged_end - merged_start
        if dur < min_dur:
            raise serializers.ValidationError(
                {"end_date": [f"Продолжительность должна быть не менее {min_dur}."]}
            )
        if dur > max_dur:
            raise serializers.ValidationError(
                {"end_date": [f"Продолжительность должна быть не более {max_dur}."]}
            )

        if merged_mode == Auction.Mode.OPEN:
            if merged_min_increment is None:
                raise serializers.ValidationError(
                    {
                        "min_bid_increment": [
                            "Для открытого аукциона необходимо указать "
                            "минимальный шаг ставки."
                        ]
                    }
                )
            if merged_min_increment < Decimal("1.00"):
                raise serializers.ValidationError(
                    {
                        "min_bid_increment": [
                            "Минимальный шаг ставки должен быть не меньше 1."
                        ]
                    }
                )
        else:  # CLOSED — increment is meaningless, drop any stale value
            merged_min_increment = None

        attrs["_merged"] = {
            "mode": merged_mode,
            "min_price": merged_min_price,
            "min_bid_increment": merged_min_increment,
            "start_date": merged_start,
            "end_date": merged_end,
            "show_price_to_brokers": merged_show_price,
            "property_ids": property_ids,
        }
        return attrs


class AuctionPublishView(APIView):
    """
    Promote the draft to SCHEDULED, persist any inline overrides, sync
    the lot to whatever propertyIds were chosen at publish time, and
    register Celery tasks for the start/end transitions.
    """

    permission_classes = [IsAuthenticated, IsAuctionOwnerOrAdmin]

    def post(self, request, pk: int):
        auction = self._lock_and_check(pk, request)
        ser = AuctionPublishSerializer(
            data=request.data, context={"auction": auction}
        )
        ser.is_valid(raise_exception=True)
        merged = ser.validated_data["_merged"]

        with transaction.atomic():
            # The draft is already locked from `_lock_and_check`, but
            # we need to verify-and-lock the property rows too so a
            # concurrent auction can't grab the same property between
            # validation and save.
            properties = self._collect_properties(
                merged["property_ids"], owner=auction.owner
            )

            # Sync the M2M lot to exactly the chosen properties.
            instance_property_ids = set(
                auction.properties.values_list("id", flat=True)
            )
            target_ids = set(merged["property_ids"])
            if instance_property_ids != target_ids:
                AuctionProperty.objects.filter(
                    auction=auction, property_id__in=instance_property_ids - target_ids
                ).delete()
                position_map = {
                    pid: idx for idx, pid in enumerate(merged["property_ids"])
                }
                to_add = [
                    AuctionProperty(auction=auction, property=p)
                    for p in sorted(properties, key=lambda x: position_map[x.id])
                    if p.id in (target_ids - instance_property_ids)
                ]
                if to_add:
                    AuctionProperty.objects.bulk_create(to_add)

            # OPEN auctions need the legacy real_property FK — point it
            # at the single lot member.
            if merged["mode"] == Auction.Mode.OPEN and properties:
                auction.real_property = properties[0]
            else:
                # Closed lots use M2M only; null out the legacy FK.
                auction.real_property = None

            auction.mode = merged["mode"]
            auction.min_price = merged["min_price"]
            auction.min_bid_increment = merged["min_bid_increment"]
            auction.start_date = merged["start_date"]
            auction.end_date = merged["end_date"]
            auction.show_price_to_brokers = merged["show_price_to_brokers"]
            auction.status = Auction.Status.SCHEDULED
            auction.save()

            transaction.on_commit(
                lambda: schedule_auction_status_tasks(
                    auction_id=auction.id,
                    start_date=auction.start_date,
                    end_date=auction.end_date,
                )
            )
            transaction.on_commit(
                lambda: broadcast_auction_status(
                    auction_id=auction.id,
                    payload={
                        "auction": {
                            "id": auction.id,
                            "status": auction.status,
                            "updated_at": auction.updated_at.isoformat(),
                        }
                    },
                )
            )

        out = AuctionDetailSerializer(
            auction, context={"request": request}
        ).data
        return Response(out, status=status.HTTP_200_OK)

    def _lock_and_check(self, pk: int, request) -> Auction:
        auction = get_object_or_404(
            Auction.objects.select_for_update(of=("self",)),
            pk=pk,
        )
        self.check_object_permissions(request, auction)
        if auction.status != Auction.Status.DRAFT:
            raise serializers.ValidationError(
                {"detail": "Опубликовать можно только черновик."}
            )
        return auction

    def _collect_properties(self, ids: list[int], owner) -> list[Property]:
        # Strict checks at publish time: properties must be approved,
        # published, owned by the same developer, and free of any
        # blocking auction (matches the create-time constraints).
        qs = (
            Property.objects.select_for_update()
            .filter(
                id__in=ids,
                owner=owner,
                moderation_status=Property.ModerationStatuses.APPROVED,
                status=Property.PropertyStatuses.PUBLISHED,
            )
        )
        properties = list(qs)
        found = {p.id for p in properties}
        missing = [i for i in ids if i not in found]
        if missing:
            raise serializers.ValidationError(
                {
                    "propertyIds": [
                        "Часть объектов не найдена, не принадлежит текущему "
                        "девелоперу, не одобрена модерацией или не опубликована."
                    ]
                }
            )

        busy = set(
            Property.objects.filter(id__in=ids)
            .filter(
                Q(open_auctions__status__in=BLOCKING_AUCTION_STATUSES)
                | Q(lot_auctions__status__in=BLOCKING_AUCTION_STATUSES)
            )
            .exclude(
                # The draft itself is the auction we're publishing —
                # don't flag its own lot as a blocking conflict.
                Q(open_auctions__id=self.kwargs.get("pk"))
                | Q(lot_auctions__id=self.kwargs.get("pk"))
            )
            .values_list("id", flat=True)
            .distinct()
        )
        if busy:
            raise serializers.ValidationError(
                {
                    "propertyIds": [
                        "Некоторые объекты уже связаны с аукционом: "
                        f"{sorted(busy)}"
                    ]
                }
            )

        return properties
