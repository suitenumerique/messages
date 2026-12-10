"""API ViewSet for Contact model."""

from django.db.models import Q

from drf_spectacular.utils import OpenApiParameter, OpenApiTypes, extend_schema
from rest_framework import mixins, status, viewsets
from rest_framework.response import Response

from core import enums, models

from .. import permissions, serializers


class ContactViewSet(
    viewsets.GenericViewSet,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
):
    """ViewSet for Contact model."""

    serializer_class = serializers.ContactSerializer
    permission_classes = [permissions.IsAuthenticated]
    pagination_class = None

    def get_permissions(self):
        """Hiding or showing a suggestion takes an editor role on the mailbox."""
        if self.action == "partial_update":
            return [permissions.IsAllowedToChangeContactSuggestion()]
        return super().get_permissions()

    def get_selected_mailbox(self):
        """The mailbox given by ``mailbox_id``, among those of the current user."""
        mailbox_id = self.request.query_params.get("mailbox_id")
        if not mailbox_id:
            return None
        return models.Mailbox.objects.filter(
            id=mailbox_id,
            id__in=self.request.user.mailbox_accesses.values_list(
                "mailbox_id", flat=True
            ),
        ).first()

    def get_queryset(self):
        """Restrict results to contacts of mailboxes the current user has access to.

        A suggestion hidden or shown for the mailbox given by ``mailbox_id`` may
        also be an address of its domain, a contact of another mailbox.
        """
        if self.action == "partial_update" and self.request.query_params.get(
            "mailbox_id"
        ):
            mailbox = self.get_selected_mailbox()
            if mailbox is None:
                return models.Contact.objects.none()
            return (
                models.Contact.objects.filter(
                    Q(mailbox=mailbox) | Q(mailboxes__domain_id=mailbox.domain_id)
                )
                .distinct()
                .select_related("mailbox", "mailbox__domain")
            )
        user_mailbox_ids = self.request.user.mailbox_accesses.values_list(
            "mailbox_id", flat=True
        )
        return models.Contact.objects.filter(mailbox_id__in=user_mailbox_ids)

    @extend_schema(
        tags=["contacts"],
        parameters=[
            OpenApiParameter(
                name="mailbox_id",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                description="Filter contacts by mailbox ID.",
                required=False,
            ),
            OpenApiParameter(
                name="q",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description="Search contacts by name or email (case insensitive).",
                required=False,
            ),
        ],
        responses=serializers.ContactSuggestionSerializer(many=True),
    )
    def list(self, request, *args, **kwargs):
        """
        List contacts with optional filtering by mailbox and search query.
        For a mailbox, it returns the contacts the mailbox sent a message to
        and all contacts in the same domain as the mailbox. The contacts hidden
        from the suggestions come with ``is_suggested`` false, so that a search
        can still find them and show them again.

        Query parameters:
        - mailbox_id: Optional UUID to filter contacts by mailbox
        - q: Optional search query for name or email (case insensitive)
        """
        contacts = self.get_queryset()

        # extended_queryset will be used to store contacts from the same domain
        # as the selected mailbox
        extended_queryset = models.Contact.objects.none()
        selected_mailbox = None
        search_query = request.query_params.get("q", "")

        # Filter by mailbox if specified
        if mailbox_id := request.query_params.get("mailbox_id"):
            # check if the current user has access to the selected mailbox
            try:
                mailbox_access = (
                    self.request.user.mailbox_accesses.filter(mailbox_id=mailbox_id)
                    .select_related("mailbox")
                    .get()
                )
            except models.MailboxAccess.DoesNotExist:
                return Response(
                    {"detail": "Invalid mailbox_id or access denied."},
                    status=status.HTTP_403_FORBIDDEN,
                )

            # get all contacts of the selected mailbox
            selected_mailbox = mailbox_access.mailbox
            contacts = contacts.filter(mailbox=selected_mailbox)

            # Every contact listed is hidden or shown for the selected mailbox,
            # one of its domain through a contact of the mailbox's own.
            editable_mailbox_ids = (
                {mailbox_access.mailbox_id}
                if mailbox_access.role in enums.MAILBOX_ROLES_CAN_EDIT
                else set()
            )
        else:
            editable_mailbox_ids = set(
                self.request.user.mailbox_accesses.filter(
                    role__in=enums.MAILBOX_ROLES_CAN_EDIT
                ).values_list("mailbox_id", flat=True)
            )

        # A contact is created for every address a received message carries
        # (spam, newsletters, people in copy), so only the ones the mailbox
        # wrote to are worth suggesting, its auto-replies aside: they answer
        # whoever wrote, spammers included. The hidden ones are listed too, an
        # address of the domain the mailbox never wrote to included.
        # Found from the messages the mailbox sent, their sender being one of
        # its contacts, rather than from the recipients of its contacts: its
        # own address is one of every message it received. An EXISTS per
        # contact, or'ed with the hidden ones, went through the recipients of
        # every mailbox and got the query JIT-compiled on each call.
        written_to = models.MessageRecipient.objects.filter(
            message__sender__in=contacts,
            message__is_sender=True,
            message__is_draft=False,
            message__is_auto_reply=False,
        ).values("contact_id")
        queryset = contacts.filter(Q(id__in=written_to) | Q(is_suggested=False))

        # filter by search query on name and email (multi-word)
        if search_query:
            queryset = self.filter_by_search(queryset, search_query)

        if selected_mailbox:
            # get all contacts with same domain as the selected mailbox
            extended_queryset = models.Contact.objects.filter(
                mailboxes__domain_id=selected_mailbox.domain_id
            )

            # some contacts from the same domain may appear in the contacts
            # of the selected mailbox, so we need to exclude them
            extended_queryset = extended_queryset.exclude(
                email__in=queryset.values_list("email", flat=True)
            )
            # an address hidden by the selected mailbox must not come back
            # through the contact of the mailbox holding it in the same domain
            extended_queryset = extended_queryset.exclude(
                email__in=models.Contact.objects.filter(
                    mailbox=selected_mailbox, is_suggested=False
                ).values_list("email", flat=True)
            )
            # apply search filter to extended queryset
            if search_query:
                extended_queryset = self.filter_by_search(
                    extended_queryset, search_query
                )

        # finally merge base and extended querysets
        queryset = queryset.union(extended_queryset).order_by("name", "email")
        selected_mailbox_id = selected_mailbox.id if selected_mailbox else None
        serializer = serializers.ContactSuggestionSerializer(
            queryset,
            many=True,
            context={
                **self.get_serializer_context(),
                "editable_mailbox_ids": editable_mailbox_ids,
                "selected_mailbox_id": selected_mailbox_id,
            },
        )
        return Response(serializer.data)

    @extend_schema(
        tags=["contacts"],
        parameters=[
            OpenApiParameter(
                name="mailbox_id",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.QUERY,
                description=(
                    "Mailbox the contact is suggested to, as listed with the "
                    "same parameter: needed for an address of its domain."
                ),
                required=False,
            ),
        ],
        request=serializers.ContactSuggestionUpdateSerializer,
        responses=serializers.ContactSuggestionSerializer,
    )
    def partial_update(self, request, *args, **kwargs):
        """
        Hide a contact from the recipient suggestions of a mailbox, or show it
        again. Requires an editor role or above on that mailbox (see
        ``IsAllowedToChangeContactSuggestion``).

        The mailbox is the one owning the contact, or the one given by
        ``mailbox_id``, which also lists the addresses of its domain. These are
        contacts of other mailboxes, so the mailbox gets a contact of its own
        for the address it hides.

        Hiding stands for every user of the mailbox, and a contact cannot be
        deleted instead as the messages it sent or received reference it. It
        is suggested again once a message is sent to it.
        """
        serializer = serializers.ContactSuggestionUpdateSerializer(
            data=request.data, partial=True
        )
        serializer.is_valid(raise_exception=True)

        # Out of the user's reach: 404. Without an editor role on the
        # mailbox: 403, from the permission.
        contact = self.get_object()
        mailbox = self.get_selected_mailbox() or contact.mailbox

        own_contact = contact
        if contact.mailbox_id != mailbox.id:
            if serializer.validated_data.get("is_suggested") is False:
                own_contact, _created = models.Contact.objects.get_or_create(
                    mailbox=mailbox,
                    email=contact.email,
                    defaults={"name": contact.name},
                )
            else:
                # Not hidden by the mailbox, the address is already suggested.
                own_contact = models.Contact.objects.filter(
                    mailbox=mailbox, email=contact.email
                ).first()
        if own_contact:
            serializer.instance = own_contact
            serializer.save()

        output = serializers.ContactSuggestionSerializer(
            own_contact or contact,
            context={
                "editable_mailbox_ids": {mailbox.id},
                "selected_mailbox_id": mailbox.id,
            },
        )
        return Response(output.data)

    def filter_by_search(self, queryset, search_query):
        """Search contacts by name or email (case insensitive)."""
        search_words = search_query.strip().split()
        if search_words:
            search_filters = Q()
            for word in search_words:
                word_filter = Q(name__unaccent__icontains=word) | Q(
                    email__unaccent__icontains=word
                )
                search_filters &= word_filter
            queryset = queryset.filter(search_filters)
        return queryset
