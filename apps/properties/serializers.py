from auctions.models import Auction
from django.utils.translation import gettext_lazy as _
from helpers.file_tokens import build_property_image_url
from rest_framework import serializers

from .models import Property, PropertyImage


class PropertyImageSerializer(serializers.ModelSerializer):
    url = serializers.SerializerMethodField()

    class Meta:
        model = PropertyImage
        fields = ["id", "url", "external_url", "sort_order", "is_primary", "created_at"]

    def get_url(self, obj):
        if obj.external_url:
            return obj.external_url
        if not obj.image:
            return None
        request = self.context.get("request")
        return build_property_image_url(request, image_id=obj.id)


class PropertyListSerializer(serializers.ModelSerializer):
    developer = serializers.IntegerField(source="owner_id", read_only=True)
    images = PropertyImageSerializer(many=True, read_only=True)
    moderation_status = serializers.CharField(read_only=True)
    moderation_rejection_reason = serializers.CharField(
        read_only=True,
        allow_null=True,
    )
    is_editable = serializers.SerializerMethodField()

    class Meta:
        model = Property
        fields = [
            "id",
            "reference_id",
            "developer",
            "type",
            "project",
            "project_comment",
            "rooms",
            "purpose",
            "commercial_subtype",
            "address",
            "area",
            "property_class",
            "price",
            "show_price_to_brokers",
            "commission_rate",
            "deadline",
            "delivery_date",
            "developer_name",
            "floor",
            "land_number",
            "house_number",
            "status",
            "images",
            "created_at",
            "updated_at",
            "moderation_status",
            "moderation_rejection_reason",
            "is_editable",
        ]

    def _is_broker_request(self) -> bool:
        request = self.context.get("request")
        user = getattr(request, "user", None)
        return bool(
            user and user.is_authenticated and getattr(user, "is_broker", False)
        )

    def _has_live_price_private_auction(self, instance) -> bool:
        """
        True when the property is referenced by a currently-running auction
        (scheduled or active) that the developer marked as price-private.

        Without this cascade the per-property catalog leaks the price the
        developer just hid on the auction page: the broker simply opens the
        property card and reads the very number the auction was hiding. Once
        the auction ends or is cancelled, the price reappears automatically.
        """
        live = {Auction.Status.SCHEDULED, Auction.Status.ACTIVE}

        # Prefer prefetched lists when the view supplied them — avoids N+1.
        for attr in ("prefetched_open_auctions", "prefetched_lot_auctions"):
            cached = getattr(instance, attr, None)
            if cached is not None:
                if any(
                    a.status in live and a.show_price_to_brokers is False
                    for a in cached
                ):
                    return True
                continue
            # Fallback to a query if the view forgot to prefetch.
            related_manager = getattr(
                instance,
                "open_auctions" if attr == "prefetched_open_auctions" else "lot_auctions",
            )
            if related_manager.filter(
                status__in=live, show_price_to_brokers=False
            ).exists():
                return True
        return False

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # Hide price from brokers in two cases:
        #   1) the property itself is marked price-private (manual override
        #      on the developer side);
        #   2) the property is in a live auction whose developer hid the
        #      starting/current price — without this the catalog would leak
        #      the very number the auction was redacting.
        if self._is_broker_request() and (
            instance.show_price_to_brokers is False
            or self._has_live_price_private_auction(instance)
        ):
            data["price"] = None
        return data

    def get_is_editable(self, obj):
        open_auctions = getattr(obj, "prefetched_open_auctions", None)
        if open_auctions is None:
            has_blocking_open_auction = obj.open_auctions.filter(
                status__in=[
                    Auction.Status.SCHEDULED,
                    Auction.Status.ACTIVE,
                    Auction.Status.FINISHED,
                ]
            ).exists()
        else:
            has_blocking_open_auction = any(
                a.status
                in {
                    Auction.Status.SCHEDULED,
                    Auction.Status.ACTIVE,
                    Auction.Status.FINISHED,
                }
                for a in open_auctions
            )

        lot_auctions = getattr(obj, "prefetched_lot_auctions", None)
        if lot_auctions is None:
            has_blocking_lot_auction = obj.lot_auctions.filter(
                status__in=[
                    Auction.Status.SCHEDULED,
                    Auction.Status.ACTIVE,
                    Auction.Status.FINISHED,
                ]
            ).exists()
        else:
            has_blocking_lot_auction = any(
                a.status
                in {
                    Auction.Status.SCHEDULED,
                    Auction.Status.ACTIVE,
                    Auction.Status.FINISHED,
                }
                for a in lot_auctions
            )

        return not (has_blocking_open_auction or has_blocking_lot_auction)


class PropertyCreateSerializer(serializers.ModelSerializer):
    property_class = serializers.ChoiceField(
        # legacy `economy` is kept on the model for already-published rows
        # but is hidden from the create/update form.
        choices=Property.PROPERTY_CLASS_FORM_CHOICES,
        required=False,
        allow_null=True,
    )
    project = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    project_comment = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True,
        default="",
    )
    rooms = serializers.IntegerField(required=False, allow_null=True, min_value=0)
    purpose = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    commercial_subtype = serializers.ChoiceField(
        choices=Property.CommercialSubtypes.choices,
        required=False,
        allow_null=True,
    )
    delivery_date = serializers.DateField(required=False, allow_null=True)
    developer_name = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, default=""
    )
    floor = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    land_number = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, default=""
    )
    house_number = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, default=""
    )

    class Meta:
        model = Property
        fields = [
            "id",
            "reference_id",
            "type",
            "project",
            "project_comment",
            "rooms",
            "purpose",
            "commercial_subtype",
            "address",
            "area",
            "property_class",
            "price",
            "show_price_to_brokers",
            "commission_rate",
            "deadline",
            "delivery_date",
            "developer_name",
            "floor",
            "land_number",
            "house_number",
            "status",
        ]
        read_only_fields = ["id", "reference_id"]

    def validate(self, attrs):
        property_type = attrs.get("type")
        property_class = attrs.get("property_class", None)

        if property_type != Property.PropertyTypes.LAND and not property_class:
            raise serializers.ValidationError(
                {"property_class": _("Это поле обязательно, если тип не land.")}
            )

        if property_type == Property.PropertyTypes.LAND:
            attrs["property_class"] = None

        commercial_subtype = attrs.get("commercial_subtype", None)
        if property_type == Property.PropertyTypes.COMMERCIAL and not commercial_subtype:
            raise serializers.ValidationError(
                {
                    "commercial_subtype": _(
                        "Это поле обязательно для коммерческих объектов."
                    )
                }
            )
        if property_type != Property.PropertyTypes.COMMERCIAL:
            attrs["commercial_subtype"] = None

        # Convert null to empty string for CharField fields
        for field in (
            "project_comment",
            "developer_name",
            "land_number",
            "house_number",
        ):
            if field in attrs and attrs[field] is None:
                attrs[field] = ""

        return attrs


class PropertyUpdateSerializer(serializers.ModelSerializer):
    property_class = serializers.ChoiceField(
        choices=Property.PROPERTY_CLASS_FORM_CHOICES,
        required=False,
        allow_null=True,
    )
    project = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    project_comment = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True,
    )
    rooms = serializers.IntegerField(required=False, allow_null=True, min_value=0)
    purpose = serializers.CharField(required=False, allow_null=True, allow_blank=True)
    commercial_subtype = serializers.ChoiceField(
        choices=Property.CommercialSubtypes.choices,
        required=False,
        allow_null=True,
    )
    delivery_date = serializers.DateField(required=False, allow_null=True)
    developer_name = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    floor = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    land_number = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    house_number = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )

    RESET_MODERATION_FIELDS = {
        "type",
        "project",
        "project_comment",
        "rooms",
        "purpose",
        "commercial_subtype",
        "address",
        "area",
        "property_class",
        "price",
        "deadline",
        "delivery_date",
        "developer_name",
        "floor",
        "land_number",
        "house_number",
        "status",
    }

    class Meta:
        model = Property
        fields = [
            "type",
            "project",
            "project_comment",
            "rooms",
            "purpose",
            "commercial_subtype",
            "address",
            "area",
            "property_class",
            "price",
            "show_price_to_brokers",
            "commission_rate",
            "deadline",
            "delivery_date",
            "developer_name",
            "floor",
            "land_number",
            "house_number",
            "status",
        ]

    def validate(self, attrs):
        property_type = attrs.get("type", self.instance.type)
        property_class = attrs.get("property_class", self.instance.property_class)

        if property_type != Property.PropertyTypes.LAND and not property_class:
            raise serializers.ValidationError(
                {"property_class": _("Это поле обязательно, если тип не land.")}
            )

        if property_type == Property.PropertyTypes.LAND:
            attrs["property_class"] = None

        if "type" in attrs or "commercial_subtype" in attrs:
            commercial_subtype = attrs.get(
                "commercial_subtype", self.instance.commercial_subtype
            )
            if (
                property_type == Property.PropertyTypes.COMMERCIAL
                and not commercial_subtype
            ):
                raise serializers.ValidationError(
                    {
                        "commercial_subtype": _(
                            "Это поле обязательно для коммерческих объектов."
                        )
                    }
                )

        if property_type != Property.PropertyTypes.COMMERCIAL:
            attrs["commercial_subtype"] = None

        # Convert null to empty string for CharField fields
        for field in (
            "project_comment",
            "developer_name",
            "land_number",
            "house_number",
        ):
            if field in attrs and attrs[field] is None:
                attrs[field] = ""

        return attrs

    def update(self, instance, validated_data):
        has_changes = any(
            field in validated_data
            and getattr(instance, field) != validated_data[field]
            for field in self.RESET_MODERATION_FIELDS
        )

        instance = super().update(instance, validated_data)

        if has_changes:
            fields_to_update = []

            if instance.moderation_status != Property.ModerationStatuses.PENDING:
                instance.moderation_status = Property.ModerationStatuses.PENDING
                fields_to_update.append("moderation_status")

            if instance.moderation_rejection_reason is not None:
                instance.moderation_rejection_reason = None
                fields_to_update.append("moderation_rejection_reason")

            if fields_to_update:
                fields_to_update.append("updated_at")
                instance.save(update_fields=fields_to_update)

        return instance


class PropertyImageCreateSerializer(serializers.ModelSerializer):
    class Meta:
        model = PropertyImage
        fields = ["image", "external_url", "sort_order", "is_primary"]

    def validate(self, attrs):
        if not attrs.get("image") and not attrs.get("external_url"):
            raise serializers.ValidationError(
                {
                    "non_field_errors": [
                        _("Требуется либо изображение, либо внешний URL.")
                    ]
                }
            )
        return attrs


class PropertyImageUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = PropertyImage
        fields = ["is_primary", "sort_order"]

    def validate(self, attrs):
        if not attrs:
            raise serializers.ValidationError(
                {"error": _("Хотя бы одно поле должно быть передано.")}
            )
        return attrs


class MyAvailablePropertySerializer(serializers.ModelSerializer):
    class Meta:
        model = Property
        fields = [
            "id",
            "reference_id",
            "type",
            "address",
            "area",
            "price",
            "property_class",
        ]
