from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from properties.models import Property
from properties.services.compatibility import (
    BLOCKING_AUCTION_STATUSES,
    validate_lot_compatibility,
)
from rest_framework import serializers

from .models import Auction, AuctionProperty, Bid
from .tasks import schedule_auction_status_tasks

User = get_user_model()


class AuctionPropertySerializer(serializers.ModelSerializer):
    class Meta:
        model = Property
        fields = ["id", "reference_id", "address"]


class AuctionLotPropertySerializer(serializers.ModelSerializer):
    class Meta:
        model = Property
        fields = [
            "id",
            "reference_id",
            "type",
            "project",
            "rooms",
            "purpose",
            "address",
            "area",
            "property_class",
            "price",
            "commission_rate",
            "deadline",
            "delivery_date",
            "status",
            "moderation_status",
        ]


class BidBrokerShortSerializer(serializers.ModelSerializer):
    fullname = serializers.CharField(source="get_full_name", read_only=True)

    class Meta:
        model = User
        fields = ["id", "fullname"]
        read_only_fields = fields


class WinnerBidShortSerializer(serializers.ModelSerializer):
    broker = BidBrokerShortSerializer(read_only=True)

    class Meta:
        model = Bid
        fields = ["id", "broker", "amount", "is_sealed"]
        read_only_fields = fields


class BidSerializer(serializers.ModelSerializer):
    broker_id = serializers.IntegerField(read_only=True)

    class Meta:
        model = Bid
        fields = ["id", "auction_id", "broker_id", "amount", "created_at", "updated_at"]
        read_only_fields = ["id", "auction_id", "broker_id", "created_at", "updated_at"]


class AuctionListSerializer(serializers.ModelSerializer):
    real_property = AuctionPropertySerializer(read_only=True)
    properties = AuctionLotPropertySerializer(many=True, read_only=True)
    owner_id = serializers.IntegerField(read_only=True)
    highest_bid_id = serializers.IntegerField(read_only=True)
    winner_bid = WinnerBidShortSerializer(read_only=True)
    lot_total_price = serializers.DecimalField(
        max_digits=14,
        decimal_places=2,
        read_only=True,
    )
    deals_created = serializers.SerializerMethodField()
    has_failed_deal = serializers.SerializerMethodField()

    class Meta:
        model = Auction
        fields = [
            "id",
            "real_property",
            "properties",
            "owner_id",
            "mode",
            "show_price_to_brokers",
            "min_price",
            "min_bid_increment",
            "start_date",
            "end_date",
            "status",
            "bids_count",
            "current_price",
            "highest_bid_id",
            "winner_bid",
            "lot_total_price",
            "deals_created",
            "has_failed_deal",
            "owner_decision",
            "owner_rejection_reason",
            "owner_decided_at",
            "created_at",
            "updated_at",
        ]

    def get_deals_created(self, obj):
        from deals.models import Deal

        return Deal.objects.filter(auction_id=obj.id).exists()

    def get_has_failed_deal(self, obj):
        from deals.models import Deal

        return Deal.objects.filter(
            auction_id=obj.id, status=Deal.Status.FAILED
        ).exists()

    def _is_broker_request(self) -> bool:
        request = self.context.get("request")
        user = getattr(request, "user", None)
        return bool(
            user and user.is_authenticated and getattr(user, "is_broker", False)
        )

    def _is_past_end(self, obj: Auction) -> bool:
        """
        True iff the auction has reached its end_date. Drafts and other
        states without a schedule are never considered past-end.
        """
        if obj.end_date is None:
            return False
        return timezone.now() >= obj.end_date

    def _hide_closed_summary_for_broker(self, obj: Auction, data: dict) -> None:
        if obj.mode != Auction.Mode.CLOSED:
            return
        if not self._is_broker_request():
            return

        data["min_price"] = None
        data["current_price"] = None
        data["bids_count"] = None

    def _hide_sealed_winner_before_end(self, obj: Auction, data: dict) -> None:
        """
        Sealed-bid privacy: a broker (and any non-owner/non-admin viewer)
        must not learn the winner of a CLOSED auction until end_date has
        passed. winner_bid is technically null in the DB until
        finish_auction runs, but we add this guard for safety in case
        it gets set early or pre-populated through a different path.
        """
        if obj.mode != Auction.Mode.CLOSED:
            return
        if self._is_past_end(obj):
            return

        request = self.context.get("request")
        user = getattr(request, "user", None)
        is_admin = bool(
            user
            and getattr(user, "is_authenticated", False)
            and (
                getattr(user, "is_staff", False)
                or getattr(user, "is_superuser", False)
                or getattr(user, "is_admin", False)
            )
        )
        is_owner = bool(
            user
            and getattr(user, "is_authenticated", False)
            and obj.owner_id == user.id
        )
        if is_admin or is_owner:
            return

        data["winner_bid"] = None

    def _hide_prices_for_broker(self, obj: Auction, data: dict) -> None:
        # `show_price_to_brokers=False` means the developer doesn't want
        # brokers to see the property's *listing* price (so they don't
        # anchor to the sticker). It does NOT mean hiding the auction's
        # min_price / current_price — those are bid mechanics the broker
        # needs to know what to enter (otherwise the bid form shows
        # "Минимум: 0 ₽"). `lot_total_price` is derived from property
        # prices, so it stays hidden along with them.
        #
        # show_price_to_brokers may default to True; only hide when it is
        # explicitly False. None/missing → reveal.
        if obj.show_price_to_brokers is not False:
            return
        if not self._is_broker_request():
            return

        data["lot_total_price"] = None
        properties = data.get("properties") or []
        for prop in properties:
            if isinstance(prop, dict):
                prop["price"] = None
        if isinstance(data.get("real_property"), dict):
            data["real_property"]["price"] = None

    def to_representation(self, instance):
        data = super().to_representation(instance)
        self._hide_closed_summary_for_broker(instance, data)
        self._hide_prices_for_broker(instance, data)
        self._hide_sealed_winner_before_end(instance, data)
        return data


class AuctionCreateSerializer(serializers.ModelSerializer):
    # new contract
    propertyId = serializers.IntegerField(required=False, write_only=True, min_value=1)
    propertyIds = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        required=False,
        write_only=True,
        allow_empty=False,
    )

    # backward compatibility
    property_id = serializers.IntegerField(required=False, write_only=True, min_value=1)
    property_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        required=False,
        write_only=True,
        allow_empty=False,
    )

    min_bid_increment = serializers.DecimalField(
        max_digits=14,
        decimal_places=2,
        required=False,
        allow_null=True,
    )

    status = serializers.ChoiceField(
        choices=[Auction.Status.DRAFT, Auction.Status.SCHEDULED],
        required=False,
        default=Auction.Status.SCHEDULED,
    )
    start_date = serializers.DateTimeField(required=False, allow_null=True)
    end_date = serializers.DateTimeField(required=False, allow_null=True)

    class Meta:
        model = Auction
        fields = [
            "propertyId",
            "propertyIds",
            "property_id",
            "property_ids",
            "mode",
            "status",
            "min_price",
            "min_bid_increment",
            "show_price_to_brokers",
            "start_date",
            "end_date",
        ]

    def validate(self, attrs):
        start = attrs.get("start_date")
        end = attrs.get("end_date")
        mode = attrs.get("mode")
        min_bid_increment = attrs.get("min_bid_increment")
        target_status = attrs.get("status", Auction.Status.SCHEDULED)
        is_draft = target_status == Auction.Status.DRAFT
        now = timezone.now()

        min_offset = getattr(settings, "AUCTION_MIN_START_OFFSET", timedelta(hours=1))
        min_dur = getattr(settings, "AUCTION_MIN_DURATION", timedelta(hours=12))
        max_dur = getattr(settings, "AUCTION_MAX_DURATION", timedelta(days=30))

        camel_single = attrs.pop("propertyId", None)
        camel_many = attrs.pop("propertyIds", None)
        snake_single = attrs.pop("property_id", None)
        snake_many = attrs.pop("property_ids", None)

        if camel_single is not None and snake_single is not None:
            raise serializers.ValidationError(
                {
                    "detail": "Передайте либо propertyId, "
                    "либо property_id, но не оба поля одновременно."
                }
            )

        if camel_many is not None and snake_many is not None:
            raise serializers.ValidationError(
                {
                    "detail": "Передайте либо propertyIds, "
                    "либо property_ids, но не оба поля одновременно."
                }
            )

        single_property_id = camel_single if camel_single is not None else snake_single
        property_ids = camel_many if camel_many is not None else snake_many

        if single_property_id is not None and property_ids is not None:
            raise serializers.ValidationError(
                {
                    "detail": (
                        "Передайте либо одно поле объекта "
                        "(propertyId/property_id), либо список "
                        "(propertyIds/property_ids), но не оба варианта."
                    )
                }
            )

        if property_ids is None:
            if single_property_id is None:
                if is_draft:
                    property_ids = []
                else:
                    raise serializers.ValidationError(
                        {
                            "propertyIds": [
                                "Передайте propertyIds для нового контракта "
                                "или propertyId/property_id для обратной совместимости."
                            ]
                        }
                    )
            else:
                property_ids = [single_property_id]

        property_ids = list(dict.fromkeys(property_ids))
        if not property_ids and not is_draft:
            raise serializers.ValidationError(
                {"propertyIds": ["Нужно выбрать хотя бы один объект."]}
            )

        if not is_draft:
            if not start:
                raise serializers.ValidationError(
                    {"start_date": ["Дата начала обязательна."]}
                )
            if not end:
                raise serializers.ValidationError(
                    {"end_date": ["Дата окончания обязательна."]}
                )
            if start < now + min_offset:
                raise serializers.ValidationError(
                    {
                        "start_date": [
                            f"Дата начала должна быть не менее чем на {min_offset} "
                            "от текущего момента."
                        ]
                    }
                )
            if end <= start:
                raise serializers.ValidationError(
                    {"end_date": ["Дата окончания должна быть больше даты начала."]}
                )
            dur = end - start
            if dur < min_dur:
                raise serializers.ValidationError(
                    {"end_date": [f"Продолжительность должна быть не менее {min_dur}."]}
                )
            if dur > max_dur:
                raise serializers.ValidationError(
                    {"end_date": [f"Продолжительность должна быть не более {max_dur}."]}
                )
        else:
            # Drafts: still validate ordering if both present.
            if start and end and end <= start:
                raise serializers.ValidationError(
                    {"end_date": ["Дата окончания должна быть больше даты начала."]}
                )

        if mode == Auction.Mode.OPEN:
            if not is_draft:
                if len(property_ids) != 1:
                    raise serializers.ValidationError(
                        {
                            "propertyIds": [
                                "Для открытого аукциона нужно выбрать ровно один объект."
                            ]
                        }
                    )

                if min_bid_increment is None:
                    raise serializers.ValidationError(
                        {
                            "min_bid_increment": [
                                "Для открытого аукциона необходимо указать минимальный шаг ставки."
                            ]
                        }
                    )

                if min_bid_increment < Decimal("1.00"):
                    raise serializers.ValidationError(
                        {
                            "min_bid_increment": [
                                "Минимальный шаг ставки должен быть не меньше 1."
                            ]
                        }
                    )
            elif min_bid_increment is not None and min_bid_increment < Decimal("1.00"):
                raise serializers.ValidationError(
                    {
                        "min_bid_increment": [
                            "Минимальный шаг ставки должен быть не меньше 1."
                        ]
                    }
                )

        elif mode == Auction.Mode.CLOSED:
            attrs["min_bid_increment"] = None

        attrs["property_ids"] = property_ids
        return attrs

    def create(self, validated_data):
        request = self.context["request"]
        property_ids = validated_data.pop("property_ids")
        target_status = validated_data.get("status", Auction.Status.SCHEDULED)
        is_draft = target_status == Auction.Status.DRAFT

        with transaction.atomic():
            properties: list[Property] = []
            if property_ids:
                position_map = {
                    prop_id: index for index, prop_id in enumerate(property_ids)
                }

                # Drafts may include unpublished/pending properties — the
                # author hasn't committed to schedule yet, so let them
                # build the lot with whatever they own.
                prop_filter = {
                    "id__in": property_ids,
                    "owner": request.user,
                }
                if not is_draft:
                    prop_filter["moderation_status"] = (
                        Property.ModerationStatuses.APPROVED
                    )
                    prop_filter["status"] = Property.PropertyStatuses.PUBLISHED

                properties = list(
                    Property.objects.select_for_update()
                    .filter(**prop_filter)
                    .only(
                        "id",
                        "reference_id",
                        "owner_id",
                        "type",
                        "project",
                        "rooms",
                        "purpose",
                        "area",
                        "property_class",
                        "delivery_date",
                        "price",
                        "address",
                    )
                )

                properties.sort(key=lambda prop: position_map[prop.id])

                found_ids = {prop.id for prop in properties}
                missing_ids = [
                    prop_id for prop_id in property_ids if prop_id not in found_ids
                ]
                if missing_ids:
                    raise serializers.ValidationError(
                        {
                            "propertyIds": [
                                "Часть объектов не найдена, не принадлежит текущему девелоперу, "
                                "не одобрена модерацией или не опубликована."
                            ]
                        }
                    )

                # === LOT COMPATIBILITY VALIDATION — DISABLED ===
                # Раскомментить блок ниже чтобы вернуть проверку совместимости
                # объектов в закрытом лоте по полям project / area / rooms /
                # property_class / delivery_date (см. POOL_MATCH_FIELDS в
                # apps/properties/services/compatibility.py).
                #
                # if validated_data["mode"] == Auction.Mode.CLOSED and not is_draft:
                #     validate_lot_compatibility(properties)

                if not is_draft:
                    busy_property_ids = set(
                        Property.objects.filter(id__in=property_ids)
                        .filter(
                            Q(open_auctions__status__in=BLOCKING_AUCTION_STATUSES)
                            | Q(lot_auctions__status__in=BLOCKING_AUCTION_STATUSES)
                        )
                        .values_list("id", flat=True)
                        .distinct()
                    )
                    if busy_property_ids:
                        raise serializers.ValidationError(
                            {
                                "propertyIds": [
                                    "Некоторые объекты уже связаны с аукционом: "
                                    f"{sorted(busy_property_ids)}"
                                ]
                            }
                        )

            create_kwargs = {
                "owner": request.user,
                **validated_data,
            }
            create_kwargs.setdefault("status", Auction.Status.SCHEDULED)

            # важно: для OPEN real_property должен быть установлен до insert
            if (
                validated_data["mode"] == Auction.Mode.OPEN
                and properties
            ):
                create_kwargs["real_property"] = properties[0]

            auction = Auction.objects.create(**create_kwargs)

            if properties:
                AuctionProperty.objects.bulk_create(
                    [
                        AuctionProperty(auction=auction, property=prop)
                        for prop in properties
                    ]
                )

            if not is_draft:
                transaction.on_commit(
                    lambda: schedule_auction_status_tasks(
                        auction_id=auction.id,
                        start_date=auction.start_date,
                        end_date=auction.end_date,
                    )
                )

        return auction


class AuctionDetailSerializer(AuctionListSerializer):
    bids = serializers.SerializerMethodField()
    myBid = serializers.SerializerMethodField()

    class Meta(AuctionListSerializer.Meta):
        fields = AuctionListSerializer.Meta.fields + ["bids", "myBid"]

    def get_bids(self, obj: Auction):
        request = self.context.get("request")
        user = getattr(request, "user", None)

        if obj.mode == Auction.Mode.OPEN:
            # Open auctions are public — every participant sees the
            # live bid history.
            qs = obj.bids.select_related("broker").order_by("-created_at")[:50]
            return BidSerializer(qs, many=True).data

        # CLOSED — sealed-bid privacy rules.
        is_authenticated = bool(user and getattr(user, "is_authenticated", False))
        is_admin = is_authenticated and bool(
            getattr(user, "is_staff", False)
            or getattr(user, "is_superuser", False)
            or getattr(user, "is_admin", False)
        )
        is_owner = is_authenticated and obj.owner_id == user.id

        if is_admin or is_owner:
            qs = obj.bids.select_related("broker").order_by(
                "-amount", "-created_at"
            )
            return BidSerializer(qs, many=True).data

        is_broker = is_authenticated and bool(getattr(user, "is_broker", False))
        if not is_broker:
            return []

        # Broker on a CLOSED auction:
        #   - before end_date: nothing visible (sealed).
        #   - after  end_date: own bid + winner bid (if any, deduplicated).
        if not self._is_past_end(obj):
            return []

        visible_bid_ids: set[int] = set()
        own_bid_id = (
            obj.bids.filter(broker_id=user.id, is_sealed=True)
            .order_by("-created_at")
            .values_list("id", flat=True)
            .first()
        )
        if own_bid_id is not None:
            visible_bid_ids.add(own_bid_id)
        if obj.winner_bid_id:
            visible_bid_ids.add(obj.winner_bid_id)

        if not visible_bid_ids:
            return []

        qs = (
            obj.bids.filter(id__in=visible_bid_ids)
            .select_related("broker")
            .order_by("-amount", "-created_at")
        )
        return BidSerializer(qs, many=True).data

    def get_myBid(self, obj: Auction):
        request = self.context.get("request")
        user = getattr(request, "user", None)

        if not user or not user.is_authenticated:
            return None

        if obj.mode != Auction.Mode.CLOSED:
            return None

        bid = (
            obj.bids.filter(
                broker_id=user.id,
                is_sealed=True,
            )
            .select_related("broker")
            .order_by("-created_at")
            .first()
        )

        if not bid:
            return None

        return BidSerializer(bid).data


class BidCreateSerializer(serializers.Serializer):
    amount = serializers.DecimalField(
        max_digits=14,
        decimal_places=2,
        min_value=Decimal("0.01"),
    )


class BidUpdateSerializer(serializers.Serializer):
    amount = serializers.DecimalField(
        max_digits=14,
        decimal_places=2,
        min_value=Decimal("0.01"),
    )


class ParticipantsListSerializer(serializers.Serializer):
    auction_id = serializers.IntegerField()
    participants = serializers.ListField(child=serializers.IntegerField())


class ClosedShortlistSerializer(serializers.Serializer):
    bidIds = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        allow_empty=False,
    )

    def to_internal_value(self, data):
        normalized = {
            "bidIds": data.get("bidIds", data.get("bid_ids")),
        }
        ret = super().to_internal_value(normalized)
        return {"bid_ids": ret["bidIds"]}


class AuctionSelectWinnerSerializer(serializers.Serializer):
    brokerId = serializers.IntegerField(min_value=1)

    def to_internal_value(self, data):
        normalized = {
            "brokerId": data.get("brokerId", data.get("broker_id")),
        }
        ret = super().to_internal_value(normalized)
        return {"broker_id": ret["brokerId"]}


class ClosedSelectWinnerSerializer(AuctionSelectWinnerSerializer):
    pass
