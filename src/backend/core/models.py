"""
Declare and configure the models for the messages core application
"""
# pylint: disable=too-many-lines,too-many-instance-attributes

import hashlib
import hmac
import json
import re
import secrets
import uuid
from datetime import datetime as dt
from datetime import time, timedelta
from datetime import timezone as dt_timezone
from functools import cached_property
from logging import getLogger
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo, available_timezones

from django.conf import settings
from django.contrib.auth import models as auth_models
from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.sites.models import Site
from django.core import validators
from django.core.exceptions import ValidationError
from django.db import connection, models, transaction
from django.db.models import Case, Exists, F, Q, Value, When
from django.db.models.fields import BooleanField
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.html import escape
from django.utils.text import slugify

import pyzstd
from encrypted_fields.fields import EncryptedJSONField, EncryptedTextField
from jmap_email import body_part_text, parse_email
from jmap_email.types import EmailHeader, JmapEmail
from timezone_field import TimeZoneField

from core.enums import (
    MAILBOX_ROLES_CAN_EDIT,
    BlobStorageLocationChoices,
    ChannelScopeLevel,
    CompressionTypeChoices,
    CRUDAbilities,
    DKIMAlgorithmChoices,
    InboundOrigin,
    MailboxAbilities,
    MailboxRoleChoices,
    MailDomainAbilities,
    MailDomainAccessRoleChoices,
    MessageDeliveryStatusChoices,
    MessageRecipientTypeChoices,
    MessageTemplateTypeChoices,
    ServiceMessageVariantChoices,
    ThreadAbilities,
    ThreadAccessRoleChoices,
    ThreadEventTypeChoices,
    TrashbinAllowEmpty,
    UserAbilities,
    parse_compression_spec,
    thread_event_type_choices,
    user_event_type_choices,
)
from core.mda.addresses import (
    AddrSpecValidator,
    address_domain,
    ascii_lower,
    normalize_address,
    normalize_domain,
)
from core.mda.signing import generate_dkim_key as _generate_dkim_key
from core.mda.utils import generate_mime_id, message_snippet
from core.services.tiered_storage import TieredStorageService, sha256_advisory_lock
from core.utils import validate_json_schema

logger = getLogger(__name__)


class DuplicateEmailError(Exception):
    """Raised when an email is already associated with a pre-existing user."""

    def __init__(self, message=None, email=None):
        """Set message and email to describe the exception."""
        self.message = message
        self.email = email
        super().__init__(self.message)


class BaseModel(models.Model):
    """
    Serves as an abstract base model for other models, ensuring that records are validated
    before saving as Django doesn't do it by default.

    Includes fields common to all models: a UUID primary key and creation/update timestamps.
    """

    id = models.UUIDField(
        verbose_name="id",
        help_text="primary key for the record as UUID",
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
    )
    created_at = models.DateTimeField(
        verbose_name="created on",
        help_text="date and time at which a record was created",
        auto_now_add=True,
        editable=False,
    )
    updated_at = models.DateTimeField(
        verbose_name="updated on",
        help_text="date and time at which a record was last updated",
        auto_now=True,
        editable=False,
    )

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        """Call `full_clean` before saving."""
        self.full_clean()
        super().save(*args, **kwargs)


class UserManager(auth_models.UserManager):
    """Custom manager for User model with additional methods."""

    def get_by_natural_key(self, username):
        """Look up the admin login by its canonical form.

        ``admin_email`` is stored folded (see ``User.clean_fields``), and this
        is the single funnel Django's auth backend and ``createsuperuser`` use
        to resolve USERNAME_FIELD. Without folding here, an admin created as
        ``Admin@Example.com`` is stored as ``admin@example.com`` and could
        never sign in with what they typed.
        """
        return self.get(
            **{self.model.USERNAME_FIELD: normalize_address(username or "")}
        )

    def get_user_by_sub_or_email(self, sub, email):
        """Fetch existing user by sub or email."""
        try:
            return self.get(sub=sub)
        except self.model.DoesNotExist as err:
            if not email:
                return None

            # Always claim sub-less "stub" users (created via invite/admin) by email,
            # regardless of OIDC_FALLBACK_TO_EMAIL_FOR_IDENTIFICATION: a stub has no
            # other way to ever be linked to its OIDC identity.
            # ``email`` has no unique constraint, so both lookups below can
            # match more than one row: duplicates are legal under
            # OIDC_ALLOW_DUPLICATE_EMAILS, and migration 0035 can create a
            # pair by folding two spellings of one address together. Picking
            # one arbitrarily would hand this login someone else's mailboxes,
            # so it fails closed, as a handled auth error rather than the
            # unhandled MultipleObjectsReturned 500 it would otherwise be.
            try:
                return self.get(email=email, sub__isnull=True)
            except self.model.DoesNotExist:
                pass
            except self.model.MultipleObjectsReturned as exc:
                raise DuplicateEmailError(
                    "Several accounts share this email address and none can be "
                    "claimed safely; they have to be merged.",
                    email=email,
                ) from exc

            if settings.OIDC_FALLBACK_TO_EMAIL_FOR_IDENTIFICATION:
                try:
                    return self.get(email=email)
                except self.model.DoesNotExist:
                    pass
                except self.model.MultipleObjectsReturned as exc:
                    raise DuplicateEmailError(
                        "Several accounts share this email address and none "
                        "can be claimed safely; they have to be merged.",
                        email=email,
                    ) from exc
            elif (
                self.filter(email=email).exists()
                and not settings.OIDC_ALLOW_DUPLICATE_EMAILS
            ):
                raise DuplicateEmailError(
                    "We couldn't find a user with this sub but the email is already "
                    "associated with a registered user."
                ) from err
        return None


class User(AbstractBaseUser, BaseModel, auth_models.PermissionsMixin):
    """User model to work with OIDC only authentication."""

    sub_validator = validators.RegexValidator(
        regex=r"^[\w.@+-:]+\Z",
        message=(
            "Enter a valid sub. This value may contain only letters, "
            "numbers, and @/./+/-/_/: characters."
        ),
    )

    sub = models.CharField(
        "sub",
        help_text=(
            "Required. 255 characters or fewer. Letters, numbers, and @/./+/-/_/: characters only."
        ),
        max_length=255,
        unique=True,
        validators=[sub_validator],
        blank=True,
        null=True,
    )

    full_name = models.CharField("full name", max_length=255, null=True, blank=True)

    email = models.EmailField("identity email address", blank=True, null=True)

    # Unlike the "email" field which stores the email coming from the OIDC token, this field
    # stores the email used by staff users to login to the admin site
    admin_email = models.EmailField(
        "admin email address", unique=True, blank=True, null=True
    )

    language = models.CharField(
        max_length=10,
        choices=settings.LANGUAGES,
        default=settings.LANGUAGE_CODE,
        verbose_name="language",
        help_text="The language in which the user wants to see the interface.",
    )
    timezone = TimeZoneField(
        choices_display="WITH_GMT_OFFSET",
        use_pytz=False,
        default=settings.TIME_ZONE,
        help_text="The timezone in which the user wants to see times.",
    )
    is_staff = models.BooleanField(
        "staff status",
        default=False,
        help_text="Whether the user can log into this admin site.",
    )
    is_active = models.BooleanField(
        "active",
        default=True,
        help_text=(
            "Whether this user should be treated as active. "
            "Unselect this instead of deleting accounts."
        ),
    )

    custom_attributes = models.JSONField(
        "Custom attributes",
        default=dict,
        blank=True,
        help_text="Metadata to sync to the user in the identity provider.",
    )

    objects = UserManager()

    USERNAME_FIELD = "admin_email"
    REQUIRED_FIELDS = []

    class Meta:
        db_table = "messages_user"
        verbose_name = "user"
        verbose_name_plural = "users"

    def __str__(self):
        return self.email or self.admin_email or str(self.id)

    def save(self, *args, **kwargs):
        """Enforce validation before saving."""
        self.full_clean()
        super().save(*args, **kwargs)

    def clean_fields(self, exclude=None):
        """Fold both identity addresses before they are validated or compared.

        Both are looked up by exact match (OIDC sub-less matching, admin
        login), so the stored value has to already be the canonical one.
        """
        if self.email:
            self.email = normalize_address(self.email)
        if self.admin_email:
            self.admin_email = normalize_address(self.admin_email)
        super().clean_fields(exclude=exclude)

    def clean(self):
        """Validate fields values."""
        validate_json_schema(
            self.custom_attributes,
            settings.SCHEMA_CUSTOM_ATTRIBUTES_USER,
            field="custom_attributes",
        )
        super().clean()

    def get_abilities(self):
        """
        Return abilities of the logged-in user.

        - Superuser and maildomain admin can view maildomains
        - Only superuser can create maildomains!
        """
        # if user as access to any maildomain or is superuser, he can view them
        has_access = self.maildomain_accesses.exists()
        is_admin = self.is_superuser

        return {
            UserAbilities.CAN_VIEW_DOMAIN_ADMIN: has_access or is_admin,
            UserAbilities.CAN_CREATE_MAILDOMAINS: is_admin,
            UserAbilities.CAN_MANAGE_MAILDOMAIN_ACCESSES: is_admin,
        }


# Per-domain overrides an operator may set on ``MailDomain.custom_settings``.
#
# Known keys are validated, but unknown keys are accepted: ``save()`` always
# calls full_clean(), so a closed schema would make existing rows with other
# keys fail on any unrelated save.
SCHEMA_MAILDOMAIN_CUSTOM_SETTINGS = {
    "type": "object",
    "properties": {
        "MTA_OUT_MODE": {"type": "string", "enum": ["direct", "relay"]},
        # "host" or "host:port". Also SSRF-checked at send time, see
        # ``send_outbound_email``.
        "MTA_OUT_RELAY_HOST": {
            "type": "string",
            "pattern": r"^[A-Za-z0-9]([A-Za-z0-9.\-]*[A-Za-z0-9])?(:\d{1,5})?$",
            "maxLength": 259,
        },
        "MTA_OUT_RELAY_USERNAME": {"type": "string", "maxLength": 255},
        "MTA_OUT_RELAY_PASSWORD": {"type": "string", "maxLength": 255},
        # Per-domain override of settings.SPAM_CONFIG, see core/mda/spam.py.
        "SPAM_CONFIG": {"type": "object"},
    },
}


class MailDomain(BaseModel):
    """Mail domain model to store mail domain information."""

    # Per-label rules: every label starts and ends alphanumeric and is at
    # most 63 octets (RFC 1035 §2.3.4), matching what ``idna`` enforces for
    # the IDN form. The leading lookahead sets a two-character minimum.
    _DOMAIN_LABEL = r"(?=[a-z0-9-]{1,63}(?:\.|$))[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
    name_validator = validators.RegexValidator(
        regex=rf"^(?=.{{2,253}}$){_DOMAIN_LABEL}(?:\.{_DOMAIN_LABEL})*$",
        message=(
            "Enter a valid domain name. This value may contain only lowercase "
            "letters, numbers, dots and - characters; each label must start "
            "and end with a letter or a number and be at most 63 characters."
        ),
    )

    name = models.CharField(
        "name", max_length=253, unique=True, validators=[name_validator]
    )

    alias_of = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, blank=True
    )

    oidc_autojoin = models.BooleanField(
        "oidc autojoin",
        default=False,
        help_text="Create mailboxes automatically based on OIDC emails.",
    )

    identity_sync = models.BooleanField(
        "Identity sync",
        default=False,
        help_text="Sync mailboxes to an identity provider.",
    )

    custom_settings = models.JSONField(
        "Custom settings",
        default=dict,
        blank=True,
        help_text="Custom settings for the mail domain.",
    )

    custom_attributes = models.JSONField(
        "Custom attributes",
        default=dict,
        blank=True,
        help_text=(
            "Metadata to sync to the maildomain group in the identity provider."
        ),
    )

    class Meta:
        db_table = "messages_maildomain"
        verbose_name = "mail domain"
        verbose_name_plural = "mail domains"

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        """Enforce validation before saving."""
        self.full_clean()
        super().save(*args, **kwargs)

    def clean_fields(self, exclude=None):
        """Canonicalize the domain before ``name_validator`` runs.

        Normalizing here rather than in ``clean()`` means mixed-case and
        IDN input is accepted and stored as the lowercase A-label the
        validator (and every DNS lookup) expects, instead of being rejected.
        """
        if self.name:
            self.name = normalize_domain(self.name)
        super().clean_fields(exclude=exclude)

    def clean(self):
        """Validate custom attributes and settings."""
        validate_json_schema(
            self.custom_attributes,
            settings.SCHEMA_CUSTOM_ATTRIBUTES_MAILDOMAIN,
            field="custom_attributes",
        )
        validate_json_schema(
            self.custom_settings,
            SCHEMA_MAILDOMAIN_CUSTOM_SETTINGS,
            field="custom_settings",
        )
        super().clean()

    def get_spam_config(self) -> Dict[str, Any]:
        """Get spam configuration for this mail domain.

        Returns a merged configuration dict that combines global SPAM_CONFIG settings
        with domain-specific overrides from custom_settings. Domain-specific settings
        override global settings on a key-by-key basis.

        Returns:
            Dict containing spam configuration (e.g., {"rspamd_url": "...", "rspamd_auth": "..."})
        """
        spam_config = settings.SPAM_CONFIG.copy()
        if self.custom_settings and "SPAM_CONFIG" in self.custom_settings:
            # Override with maildomain-specific config (key by key)
            domain_spam_config = self.custom_settings.get("SPAM_CONFIG", {})
            spam_config.update(domain_spam_config)
        return spam_config

    def get_expected_dns_records(self) -> List[str]:
        """Get the list of DNS records we expect to be present for this domain."""

        technical_domain = settings.MESSAGES_TECHNICAL_DOMAIN
        raw = settings.MESSAGES_DNS_RECORDS.replace(
            "{technical_domain}", technical_domain
        )
        records = json.loads(raw)

        # Add DKIM record if we have an active DKIM key
        dkim_key = self.get_active_dkim_key()
        if dkim_key:
            records.append(
                {
                    "target": f"{dkim_key.selector}._domainkey",
                    "type": "txt",
                    "value": dkim_key.get_dns_record_value(),
                }
            )

        return records

    def get_abilities(self, user):
        """
        Compute and return abilities for a given user on the mail domain.
        """
        role = None

        if user.is_authenticated:
            try:
                role = self.user_role
            except AttributeError:
                # Use prefetched accesses if available to avoid additional queries
                if (
                    hasattr(self, "_prefetched_objects_cache")
                    and "accesses" in self._prefetched_objects_cache
                ):
                    # Find the user's access in the prefetched accesses
                    for access in self.accesses.all():
                        if access.user_id == user.id:
                            role = access.role
                            break
                else:
                    try:
                        role = self.accesses.filter(user=user).values("role")[0]["role"]
                    except (MailDomainAccess.DoesNotExist, IndexError):
                        role = None

        is_admin = role == MailDomainAccessRoleChoices.ADMIN or user.is_superuser

        return {
            CRUDAbilities.CAN_READ: bool(role),
            CRUDAbilities.CAN_CREATE: is_admin,
            CRUDAbilities.CAN_UPDATE: is_admin,
            CRUDAbilities.CAN_PARTIALLY_UPDATE: is_admin,
            CRUDAbilities.CAN_DELETE: is_admin,
            MailDomainAbilities.CAN_MANAGE_ACCESSES: is_admin,
            MailDomainAbilities.CAN_MANAGE_MAILBOXES: is_admin,
            MailDomainAbilities.CAN_IMPORT_MESSAGES: (
                is_admin and settings.FEATURE_IMPORT_MESSAGES
            ),
        }

    def generate_dkim_key(
        self,
        selector: str = settings.MESSAGES_DKIM_DEFAULT_SELECTOR,
        algorithm: DKIMAlgorithmChoices = DKIMAlgorithmChoices.RSA,
        key_size: int | None = None,
    ) -> "DKIMKey":
        """
        Generate and create a new DKIM key for this domain.

        Args:
            selector: The DKIM selector (e.g., 'default', 'mail')
            algorithm: The signing algorithm
            key_size: The key size in bits (e.g., 2048, 4096 for RSA).
                Defaults to settings.MESSAGES_DKIM_RSA_KEY_SIZE.

        Returns:
            The created DKIMKey instance
        """
        if key_size is None:
            key_size = settings.MESSAGES_DKIM_RSA_KEY_SIZE
        # Generate private and public keys
        private_key, public_key = _generate_dkim_key(algorithm, key_size=key_size)
        return DKIMKey.objects.create(
            selector=selector,
            private_key=private_key,
            public_key=public_key,
            algorithm=algorithm,
            key_size=key_size,
            is_active=True,
            domain=self,
        )

    def get_active_dkim_key(self):
        """Get the most recent active DKIM key for this domain."""
        # Use prefetched keys if available to avoid a query per domain
        if (
            hasattr(self, "_prefetched_objects_cache")
            and "dkim_keys" in self._prefetched_objects_cache
        ):
            return next((key for key in self.dkim_keys.all() if key.is_active), None)

        return (
            DKIMKey.objects.filter(
                domain=self, is_active=True
            ).first()  # Most recent due to ordering in model
        )


class Channel(BaseModel):
    """Channel model to store channel information for receiving messages from various sources."""

    name = models.CharField(
        "name", max_length=255, help_text="Human-readable name for this channel"
    )

    type = models.CharField("type", max_length=255, help_text="Type of channel")

    scope_level = models.CharField(
        "scope level",
        max_length=16,
        choices=ChannelScopeLevel.choices,
        db_index=True,
        help_text=(
            "Resource scope the channel is bound to: 'global' (instance-wide, "
            "no target — admin/CLI only), 'maildomain', 'mailbox', or 'user' "
            "(personal channel bound to ``user``)."
        ),
    )

    settings = models.JSONField(
        "settings",
        default=dict,
        blank=True,
        help_text="Channel-specific configuration settings",
    )

    mailbox = models.ForeignKey(
        "Mailbox",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="channels",
        help_text="Mailbox that receives messages from this channel",
    )

    encrypted_settings = EncryptedJSONField(
        "encrypted settings",
        default=dict,
        blank=True,
        help_text="Encrypted channel settings (e.g., app-specific passwords)",
    )

    # Dual-purpose FK:
    #  - For ``scope_level=user`` channels, this is the target user the
    #    channel is bound to. The check constraint forces it NOT NULL.
    #  - For every other scope level, this is the creator audit (the user
    #    who created the channel via DRF). May be NULL for channels created
    #    by the CLI / Django admin / data migration.
    # The FK uses SET_NULL rather than CASCADE so a user delete cannot
    # blanket-cascade unrelated channels; user-scope channels are
    # explicitly deleted by the pre_delete signal in core.signals before
    # the User row is removed (otherwise SET_NULL would null user_id on a
    # user-scope row and immediately violate the check constraint).
    user = models.ForeignKey(
        "User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="channels",
        help_text="User who owns (scope_level=user) or created (audit) this channel",
    )

    maildomain = models.ForeignKey(
        "MailDomain",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="channels",
        help_text="Mail domain that owns this channel",
    )

    last_used_at = models.DateTimeField(
        "last used at",
        null=True,
        blank=True,
        help_text=(
            "Operational timestamp updated (throttled) whenever the channel is used."
        ),
    )

    # Pause switch. When False the channel is treated as if it did not
    # exist for message flow — inbound api_key/widget auth is refused,
    # outbound webhooks stop firing, and caldav sync is skipped — without
    # deleting the row (secrets and config are preserved for later resume).
    # Enforced at each Channel lookup on the hot paths; see
    # dispatch_webhooks.find_webhook_channels_for_mailbox, the auth classes
    # and calendar viewset/tasks.
    is_active = models.BooleanField(
        "active",
        default=True,
        help_text="Uncheck to pause this channel without deleting it.",
    )

    # Hash of an external natural key, for indexed find-or-create when a
    # channel's identity is assigned *outside* our system rather than being its
    # own PK. Today only ``push`` uses it: the device token is issued by
    # Apple/Google/the browser, so on reinstall the client has lost any channel
    # id we minted but still holds the same token — we must look up on this hash,
    # not on the PK. Channels identified by their own PK (api_key, client-bridge,
    # webhook) leave it NULL.
    #
    # The ``uniq_channel_lookup_hash`` partial index makes it globally unique
    # whenever set (NULLs are exempt). Uniqueness *scope* is therefore chosen by
    # the caller via the hashed input, not by the index: a type wanting global
    # uniqueness hashes only the natural key (push: ``sha256(f"push:{token}")``);
    # one wanting per-user/per-mailbox uniqueness folds that id in
    # (``sha256(f"{user_id}:{key}")``); and every type MUST namespace its input
    # with a type prefix so two types can never collide on the same raw value.
    lookup_hash = models.CharField(
        "lookup hash",
        max_length=64,
        null=True,
        blank=True,
        help_text="Hash of the channel's external lookup key.",
    )

    class Meta:
        db_table = "messages_channel"
        verbose_name = "channel"
        verbose_name_plural = "channels"
        ordering = ["-created_at"]
        indexes = [
            # The import scheduler scans (type=import, is_active=True) every few
            # minutes; index that predicate so the scan stays cheap as channels
            # accumulate. ``last_used_at`` is deliberately NOT indexed: it is
            # rewritten by every (throttled) heartbeat and API-key auth, and
            # indexing it would defeat HOT updates on that hot write path — for
            # a residual staleness filter the 5-minute scan evaluates over the
            # few rows this index already narrows to.
            models.Index(fields=["type", "is_active"], name="channel_type_active_idx"),
        ]
        constraints = [
            models.CheckConstraint(
                check=(
                    # The constraint enforces the mailbox/maildomain shape
                    # for each scope level. ``user`` is NOT in any of these
                    # clauses on purpose: it can be set on any scope as a
                    # creator-audit FK. The only place ``user`` shows up is
                    # the user-scope clause, where it must be NOT NULL
                    # (it's the target).
                    (
                        Q(scope_level=ChannelScopeLevel.GLOBAL)
                        & Q(mailbox__isnull=True)
                        & Q(maildomain__isnull=True)
                    )
                    | (
                        Q(scope_level=ChannelScopeLevel.MAILDOMAIN)
                        & Q(mailbox__isnull=True)
                        & Q(maildomain__isnull=False)
                    )
                    | (
                        Q(scope_level=ChannelScopeLevel.MAILBOX)
                        & Q(mailbox__isnull=False)
                        & Q(maildomain__isnull=True)
                    )
                    | (
                        Q(scope_level=ChannelScopeLevel.USER)
                        & Q(mailbox__isnull=True)
                        & Q(maildomain__isnull=True)
                        & Q(user__isnull=False)
                    )
                ),
                name="channel_scope_level_targets",
            ),
            # Globally unique external-identity hash (NULLs exempt). The scope
            # of uniqueness is encoded in the hashed input by the caller, not
            # here — see the ``lookup_hash`` field comment.
            models.UniqueConstraint(
                fields=["lookup_hash"],
                condition=Q(lookup_hash__isnull=False),
                name="uniq_channel_lookup_hash",
            ),
        ]

    def __str__(self):
        return self.name

    # The scope_level ↔ target invariant is enforced by the
    # ``channel_scope_level_targets`` CheckConstraint above. BaseModel.save
    # calls full_clean(), which calls validate_constraints(), which evaluates
    # that Q() in Python and raises ValidationError before the row is sent
    # to the DB. No custom clean() override is needed.

    # --- secret rotation --- #

    # Secret storage shapes per channel type — deliberately divergent.
    # ``api_key`` channels store only a SHA-256 hash so a DB read can't
    # yield a working credential (server hashes incoming ``X-API-Key``
    # and compares). ``webhook`` channels store plaintext under the
    # generic ``encrypted_settings["secret"]`` key because the
    # dispatcher needs the raw bytes every fire to sign / send;
    # future channel types that need a plaintext root reuse the same
    # storage key. Forcing one storage shape would either break
    # dispatch (hashing webhooks) or weaken api_key (plaintext at
    # rest), so the divergence is load-bearing.
    #
    # ``settings.auth_method`` ("jwt" or "api_key") on webhook
    # channels picks how the dispatcher presents that one stored
    # secret on each POST. The root never travels on the wire —
    # JWT mode keys an HMAC sig + HS256 JWT, API-key mode sends a
    # *derived* value (see ``get_webhook_api_key``).

    # Context label for the webhook API-key derivation. Versioned so
    # we can roll the KDF without changing the root secret.
    WEBHOOK_API_KEY_KDF_LABEL = b"messages.webhook.api_key.v1"

    def rotate_secret(self, *, save: bool = True) -> str:
        """Mint a fresh plaintext secret appropriate for this channel
        type, persist it according to the type's storage shape, and
        return the plaintext exactly once.

        Single-active rotation: any prior secret is invalidated
        immediately. Dual-active "smooth" rotation is intentionally
        not exposed here — callers that need it must mutate
        ``encrypted_settings`` directly via the Django admin.

        Raises ``ValueError`` for channel types without a rotatable
        secret (``widget``, ``mta``, ``caldav`` — these authenticate
        differently).

        Set ``save=False`` for the DRF create path, where the row is
        being built and ``super().create()`` will persist it shortly
        after.
        """
        from core.enums import ChannelTypes  # pylint: disable=import-outside-toplevel

        if self.type == ChannelTypes.API_KEY:
            plaintext = "msgk_" + secrets.token_urlsafe(32)
            # SHA-256 (not Argon2/bcrypt) is correct: this hashes a 256-bit
            # random token for O(1) lookup, not a low-entropy password — a
            # slow KDF would add nothing. (CodeQL py/weak-sensitive-data-
            # hashing false positive.)
            digest = hashlib.sha256(plaintext.encode("utf-8")).hexdigest()
            self.encrypted_settings = {
                **(self.encrypted_settings or {}),
                "api_key_hashes": [digest],
            }
        elif self.type == ChannelTypes.WEBHOOK:
            plaintext = "whsec_" + secrets.token_urlsafe(32)
            self.encrypted_settings = {
                **(self.encrypted_settings or {}),
                "secret": plaintext,
            }
        else:
            raise ValueError(f"Channel type {self.type!r} has no rotatable secret")

        if save:
            self.save(update_fields=["encrypted_settings", "updated_at"])
        return plaintext

    def get_webhook_api_key(self) -> Optional[str]:
        """Derive the API-key presentation of the root secret.

        ``api_key = "whk_" + HMAC-SHA256(root_secret, label).hex()``. The
        HMAC step is one-way: a receiver-side leak of the API key
        reveals nothing about the root secret, so JWT/HMAC verification
        remains unforgeable. Deterministic — switching ``auth_method``
        between ``jwt`` and ``api_key`` on the same channel doesn't
        require rotating, because both presentations are tied to the
        same root.

        Returns ``None`` if the channel has no root secret yet (a
        misconfigured row that the dispatcher will fail closed on).
        """
        root = (self.encrypted_settings or {}).get("secret")
        if not root:
            return None
        # HMAC-SHA256 key derivation from a 256-bit random root (not password
        # hashing): a deterministic, unsalted PRF is required so the same root
        # always yields the same key. Argon2/bcrypt are slow/salted and would
        # break that. (CodeQL py/weak-sensitive-data-hashing false positive.)
        derived = hmac.new(
            root.encode("utf-8"),
            self.WEBHOOK_API_KEY_KDF_LABEL,
            hashlib.sha256,
        ).hexdigest()
        return "whk_" + derived

    def get_webhook_surfaced_credential(self) -> "Optional[tuple[str, str]]":
        """The credential a webhook receiver actually presents, as
        ``(response_key, value)``:

          - ``auth_method='jwt'`` → ``("secret", <root>)``
          - ``auth_method='api_key'`` → ``("api_key", <whk_… derived>)``

        Returns ``None`` for a non-webhook channel, an unknown/missing
        ``auth_method``, or an absent secret. Single source of truth for
        "which credential is surfaceable", shared by the DRF
        create/regenerate response (``_attach_credential``) and the
        Django-admin regenerate view, so the two can't drift.
        """
        # pylint: disable-next=import-outside-toplevel
        from core.enums import ChannelTypes, WebhookAuthMethod

        if self.type != ChannelTypes.WEBHOOK:
            return None
        auth_method = (self.settings or {}).get("auth_method")
        if auth_method == WebhookAuthMethod.JWT:
            root = (self.encrypted_settings or {}).get("secret")
            return ("secret", root) if root else None
        if auth_method == WebhookAuthMethod.API_KEY:
            derived = self.get_webhook_api_key()
            return ("api_key", derived) if derived else None
        return None

    def api_key_covers(
        self, *, mailbox=None, maildomain=None, mailbox_roles=None
    ) -> bool:
        """Return True if an action on the given resource is within this
        channel's scope, assuming the channel is an api_key and the scope
        check has already passed.

        - Global channels cover everything.
        - Maildomain channels cover any mailbox in their domain.
        - Mailbox channels cover only their mailbox.
        - User channels cover any mailbox the target user has access to via
          ``MailboxAccess`` — and crucially, only if that access carries a
          role in ``mailbox_roles`` when the kwarg is supplied. This is what
          stops a viewer-only user from submitting via a personal api_key:
          /submit/ passes ``MAILBOX_ROLES_CAN_SEND``, so a VIEWER access is
          rejected here. A deactivated target user covers nothing.

        For mailbox / maildomain / global scopes the channel was bound by an
        admin who already had authority over the resource, so the role check
        does not apply — the api_key inherits the binding directly.

        ``mailbox_roles`` is ignored for non-user scopes.
        """
        # Fail closed on ambiguous input: callers must ask about exactly one
        # resource at a time, otherwise branch order below would silently
        # decide which one "wins".
        if mailbox is not None and maildomain is not None:
            return False
        if self.scope_level == ChannelScopeLevel.GLOBAL:
            return True
        if self.scope_level == ChannelScopeLevel.MAILDOMAIN:
            if maildomain is not None:
                return maildomain.id == self.maildomain_id
            if mailbox is not None:
                return mailbox.domain_id == self.maildomain_id
            return False
        if self.scope_level == ChannelScopeLevel.MAILBOX:
            if mailbox is not None:
                return mailbox.id == self.mailbox_id
            return False
        if self.scope_level == ChannelScopeLevel.USER:
            if mailbox is None:
                return False
            qs = MailboxAccess.objects.filter(
                user_id=self.user_id, user__is_active=True, mailbox=mailbox
            )
            if mailbox_roles is not None:
                qs = qs.filter(role__in=mailbox_roles)
            return qs.exists()
        return False

    def mark_used(self, only_if_older_than_seconds: int = 300):
        """Throttled update of last_used_at.

        The throttle predicate is evaluated in the DB, not in Python:
        ``filter(pk=..., Q(last_used_at < cutoff) | Q(last_used_at IS NULL))
        .update(last_used_at=now)``. This means concurrent requests racing
        on the same channel coalesce into a single UPDATE — only the first
        one matches, the others see the freshly written timestamp and
        affect zero rows. Filtering on ``self.last_used_at`` in Python
        would not give that guarantee because each worker would see a
        stale in-memory value and all of them would issue the UPDATE.

        We deliberately go through ``filter().update()`` rather than
        ``self.save()`` to skip full_clean() on global channels and to
        avoid racing with other writers on adjacent fields.
        """
        now = timezone.now()
        cutoff = now - timedelta(seconds=only_if_older_than_seconds)
        rows_affected = (
            Channel.objects.filter(pk=self.pk)
            .filter(Q(last_used_at__lt=cutoff) | Q(last_used_at__isnull=True))
            .update(last_used_at=now)
        )
        if rows_affected:
            self.last_used_at = now


class Mailbox(BaseModel):
    """Mailbox model to store mailbox information."""

    local_part = models.CharField(
        "local part",
        max_length=64,
        validators=[validators.RegexValidator(regex=r"^[a-zA-Z0-9_.-]+$")],
    )
    domain = models.ForeignKey("MailDomain", on_delete=models.CASCADE)
    contact = models.ForeignKey(
        "Contact",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="mailboxes",
    )

    is_identity = models.BooleanField(
        "is identity",
        default=True,
        help_text=(
            "Whether this mailbox identifies a person (i.e. is not an alias or a group)"
        ),
    )

    alias_of = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, blank=True
    )

    class Meta:
        db_table = "messages_mailbox"
        verbose_name = "mailbox"
        verbose_name_plural = "mailboxes"
        unique_together = ("local_part", "domain")
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.local_part}@{self.domain.name}"

    def clean_fields(self, exclude=None):
        """Fold the local part before validation and the uniqueness check.

        ``full_clean`` runs ``clean_fields`` → ``validate_unique``, so the
        ``(local_part, domain)`` constraint is enforced on the folded value:
        ``John`` and ``john`` cannot coexist in the same domain.
        """
        if self.local_part:
            self.local_part = ascii_lower(self.local_part)
        super().clean_fields(exclude=exclude)

    @property
    def can_reset_password(self) -> bool:
        """Return True if the mailbox user's password can be reset."""
        return (
            self.is_identity
            and settings.IDENTITY_PROVIDER == "keycloak"
            and self.domain.identity_sync
        )

    def reset_password(self):
        """Reset the mailbox user's password."""
        if self.can_reset_password is False:
            return None

        email = str(self)
        # Local import to avoid circular dependency with identity services
        from core.services.identity.keycloak import (  # pylint: disable=import-outside-toplevel
            reset_keycloak_user_password,
        )

        return reset_keycloak_user_password(email)

    def set_display_name(self, name):
        """Set the mailbox display name through its linked Contact.

        Ensures a Contact (matching the mailbox email) exists and carries
        ``name``, creating and linking it when the mailbox has none yet. This
        guards against silently dropping the update when ``contact`` is NULL.
        """
        contact, _ = Contact.objects.update_or_create(
            email=str(self), mailbox=self, defaults={"name": name}
        )
        if self.contact_id != contact.id:
            self.contact = contact
            self.save(update_fields=["contact"])
        return contact

    @property
    def threads_viewer(self):
        """Return queryset of threads where the mailbox has at least viewer access."""
        return Thread.objects.filter(
            accesses__mailbox=self,
        )

    @property
    def threads_editor(self):
        """Return queryset of threads where the mailbox has editor access."""
        return Thread.objects.filter(
            accesses__mailbox=self,
            accesses__role=ThreadAccessRoleChoices.EDITOR,
        )

    def get_abilities(self, user):
        """
        Compute and return abilities for a given user on the mailbox.
        """
        role = None

        if user.is_authenticated:
            # Use the annotated user_role field
            try:
                role = self.user_role
            # Fallback to query if not pre-calculated (should not happen with optimized ViewSet)
            except AttributeError:
                if (
                    hasattr(self, "_prefetched_objects_cache")
                    and "accesses" in self._prefetched_objects_cache
                ):
                    # Find the user's access in the prefetched accesses
                    for access in self.accesses.all():
                        if access.user_id == user.id:
                            role = access.role
                            break
                else:
                    try:
                        role = self.accesses.filter(user=user).values("role")[0]["role"]
                    except (MailboxAccess.DoesNotExist, IndexError):
                        role = None

        if role is None:
            return {
                "get": False,
                "patch": False,
                "put": False,
                "post": False,
                "delete": False,
                "manage_accesses": False,
                "view_messages": False,
                "send_messages": False,
                "manage_labels": False,
                "manage_message_templates": False,
                "import_messages": False,
                "empty_trash": False,
            }

        is_admin = role == MailboxRoleChoices.ADMIN
        can_modify = role >= MailboxRoleChoices.EDITOR
        can_delete = role == MailboxRoleChoices.ADMIN
        can_send = role >= MailboxRoleChoices.SENDER
        has_access = bool(role)

        # Who may manually empty the trashbin depends on the deployment policy:
        # "admin" -> ADMIN only, "editor" -> EDITOR and above, "never" -> nobody
        # (the cutoff sweep still deletes). See settings.TRASHBIN_ALLOW_EMPTY.
        trashbin_allow_empty = settings.TRASHBIN_ALLOW_EMPTY
        can_empty_trash = (
            trashbin_allow_empty == TrashbinAllowEmpty.ADMIN and is_admin
        ) or (trashbin_allow_empty == TrashbinAllowEmpty.EDITOR and can_modify)

        return {
            CRUDAbilities.CAN_READ: has_access,
            CRUDAbilities.CAN_CREATE: can_modify,
            CRUDAbilities.CAN_PARTIALLY_UPDATE: can_modify,
            CRUDAbilities.CAN_UPDATE: can_modify,
            CRUDAbilities.CAN_DELETE: can_delete,
            MailboxAbilities.CAN_MANAGE_ACCESSES: is_admin,
            MailboxAbilities.CAN_VIEW_MESSAGES: has_access,
            MailboxAbilities.CAN_SEND_MESSAGES: can_send,
            MailboxAbilities.CAN_MANAGE_LABELS: can_modify,
            MailboxAbilities.CAN_MANAGE_MESSAGE_TEMPLATES: (
                is_admin and settings.FEATURE_MESSAGE_TEMPLATES
            ),
            MailboxAbilities.CAN_IMPORT_MESSAGES: (
                is_admin and settings.FEATURE_IMPORT_MESSAGES
            ),
            MailboxAbilities.CAN_EMPTY_TRASH: can_empty_trash,
        }

    def get_validated_signature(self, signature_id: str):
        """Helper method to validate and retrieve a signature template.

        Args:
            signature_id: ID of the signature template

        Returns:
            MessageTemplate if valid and accessible, None otherwise
        """
        # Check for forced signature with domain having priority over mailbox
        forced_signature = (
            MessageTemplate.objects.filter(
                Q(maildomain=self.domain) | Q(mailbox=self),
                type=MessageTemplateTypeChoices.SIGNATURE,
                is_forced=True,
                is_active=True,
            )
            .order_by(
                # Domain signatures first (maildomain_id not null), then mailbox signatures
                Case(
                    When(maildomain__isnull=False, then=0),
                    default=1,
                )
            )
            .first()
        )

        signature = forced_signature if forced_signature else None
        if not signature and not signature_id:
            return None

        if not signature and signature_id:
            try:
                signature = MessageTemplate.objects.get(
                    id=signature_id,
                    type=MessageTemplateTypeChoices.SIGNATURE,
                    is_active=True,
                )
            except MessageTemplate.DoesNotExist:
                logger.error("Signature template not found with id: %s", signature_id)
                return None

            # Verify signature is in sender scope
            in_sender_scope = (
                signature.mailbox_id and signature.mailbox_id == self.id
            ) or (signature.maildomain_id and signature.maildomain_id == self.domain_id)
            if not in_sender_scope:
                logger.warning(
                    "Signature %s cannot be used in mailbox %s",
                    signature.id,
                    str(self),
                )
                return None

        return signature


class MailboxAccess(BaseModel):
    """Mailbox access model to store mailbox access information."""

    mailbox = models.ForeignKey(
        "Mailbox", on_delete=models.CASCADE, related_name="accesses"
    )
    user = models.ForeignKey(
        "User", on_delete=models.CASCADE, related_name="mailbox_accesses"
    )
    role = models.SmallIntegerField(
        "role",
        choices=MailboxRoleChoices.choices,
        default=MailboxRoleChoices.VIEWER,
    )

    accessed_at = models.DateTimeField(
        "accessed at", null=True, blank=True, db_index=True
    )

    class Meta:
        db_table = "messages_mailboxaccess"
        verbose_name = "mailbox access"
        verbose_name_plural = "mailbox accesses"
        unique_together = ("mailbox", "user")

    def __str__(self):
        return f"Access to {self.mailbox} for {self.user} with {self.role} role"

    def mark_accessed(self, only_if_older_than_minutes: int = 60):
        """
        Update the accessed_at timestamp to now if older than the specified minutes.

        Args:
            only_if_older_than_minutes: Only update if the last access was older than this many minutes.
                Defaults to 60 minutes to avoid excessive updates.
        """
        if self.accessed_at is None or self.accessed_at < timezone.now() - timedelta(
            minutes=only_if_older_than_minutes
        ):
            self.accessed_at = timezone.now()
            self.save(update_fields=["accessed_at"])


class Thread(BaseModel):
    """Thread model to group messages."""

    subject = models.CharField("subject", max_length=255, null=True, blank=True)
    # Denormalized plain-text preview of the latest visible message,
    # maintained exclusively by ``update_stats``. Kept as-is while the
    # thread sits in the trash (no visible message to derive from), so the
    # trash view keeps its preview.
    snippet = models.TextField("snippet", blank=True)
    has_trashed = models.BooleanField("has trashed", default=False)
    is_trashed = models.BooleanField(
        "is trashed",
        default=False,
        help_text="Whether all messages in the thread are trashed",
    )
    has_archived = models.BooleanField("has archived", default=False)
    has_draft = models.BooleanField("has draft", default=False)
    has_sender = models.BooleanField("has sender", default=False)
    has_messages = models.BooleanField("has messages", default=True)
    has_attachments = models.BooleanField("has attachments", default=False)
    is_spam = models.BooleanField("is spam", default=False)
    has_active = models.BooleanField("has active", default=False)
    has_delivery_pending = models.BooleanField(
        "has delivery pending",
        default=False,
        help_text=(
            "True if thread has messages awaiting successful delivery "
            "(sending, retrying, or failed)."
        ),
    )
    has_delivery_failed = models.BooleanField(
        "has delivery failed",
        default=False,
        help_text="True if thread has messages with permanent delivery failure.",
    )
    messaged_at = models.DateTimeField(
        "messaged at", null=True, blank=True, db_index=True
    )
    active_messaged_at = models.DateTimeField(
        "active messaged at",
        null=True,
        blank=True,
        db_index=True,
        help_text="Date of the last active (received, not spam/archived/trashed/draft) message.",
    )
    trashed_messaged_at = models.DateTimeField(
        "trashed messaged at",
        null=True,
        blank=True,
        db_index=True,
        help_text="Date of the last trashed message.",
    )
    draft_messaged_at = models.DateTimeField(
        "draft messaged at",
        null=True,
        blank=True,
        db_index=True,
        help_text="Date of the last draft (non-trashed) message.",
    )
    sender_messaged_at = models.DateTimeField(
        "sender messaged at",
        null=True,
        blank=True,
        db_index=True,
        help_text="Date of the last sent (non-trashed, non-draft) message.",
    )
    archived_messaged_at = models.DateTimeField(
        "archived messaged at",
        null=True,
        blank=True,
        db_index=True,
        help_text="Date of the last archived (non-trashed) message.",
    )
    sender_names = models.JSONField("sender names", null=True, blank=True)
    summary = models.TextField("summary", null=True, blank=True, default=None)

    class Meta:
        db_table = "messages_thread"
        verbose_name = "thread"
        verbose_name_plural = "threads"

    def __str__(self):
        return str(self.subject) if self.subject else "(no subject)"

    def _derive_snippet(
        self, message_id, source_message=None, source_parsed_email=None
    ):
        """Return the plain-text snippet of message ``message_id``.

        Prefers the caller-supplied hints when they describe that very
        message, so paths that just parsed it (inbound delivery, outbound
        send) pay neither a refetch nor a blob read.

        Never raises: the snippet is derived display data, so a corrupt blob
        or a transient object-storage failure degrades it to ``""`` rather
        than aborting the whole stats update.
        """
        is_source = source_message is not None and source_message.id == message_id
        try:
            if is_source and source_parsed_email is not None:
                # Deliberately NOT written to the instance parse cache:
                # callers parse with the library's default ``bodyValues``
                # projection, while ``get_parsed_data`` inlines part content.
                # ``message_snippet`` reads both shapes, other consumers of
                # the cache do not.
                return message_snippet(source_parsed_email)
            message = (
                source_message if is_source else Message.objects.get(id=message_id)
            )
            return message_snippet(message.get_parsed_data())
        except Message.DoesNotExist:
            # The message was hard-deleted between the snapshot and this
            # refetch; the concurrent deletion triggers its own update_stats
            # with fresh data.
            logger.warning(
                "Message %s vanished before snippet derivation for thread %s",
                message_id,
                self.id,
            )
        except Exception:  # pylint: disable=broad-exception-caught
            # get_parsed_data() only shields ValueError: a corrupt blob
            # (InvalidTag, ZstdError) or a transient object storage failure
            # still raises.
            logger.exception(
                "Failed to derive snippet for message %s in thread %s",
                message_id,
                self.id,
            )
        return ""

    def update_stats(
        self, source_message=None, source_parsed_email=None, force_snippet=False
    ):
        """Update the denormalized stats of the thread.

        ``source_message`` is the message whose change triggered this update,
        and ``source_parsed_email`` its parsed JMAP Email, when the caller
        already holds them. Both are pure hints for the snippet derivation:
        they spare a refetch (and a blob read) on the hot paths that just
        created or parsed that message, and are ignored unless it turns out to
        be the thread's latest visible message.

        ``force_snippet`` re-derives the snippet even when ``messaged_at`` did
        not move. Callers must pass it when they changed the visible message
        set in a way the timestamp cannot reflect — removing a message that
        may leave a same-``created_at`` sibling (bulk imports) as the new
        latest, i.e. a hard delete or a thread split.
        """
        # Fetch all message metadata in a single query to avoid multiple DB hits
        message_data = list(
            self.messages.select_related("sender")
            .values(
                "id",
                "is_trashed",
                "is_draft",
                "is_sender",
                "is_spam",
                "is_archived",
                "has_attachments",
                "created_at",
                "sender__name",
            )
            # ``id`` tie-break so messages sharing a ``created_at`` (bulk
            # imports) are ordered deterministically — the snippet derivation
            # picks the same message ``backfill_thread_snippets`` would.
            .order_by("created_at", "id")
        )

        if not message_data:
            # No messages in thread
            self.has_trashed = False
            self.is_trashed = False
            self.has_archived = False
            self.has_draft = False
            self.has_sender = False
            self.has_messages = False
            self.has_attachments = False
            self.is_spam = False
            self.has_active = False
            self.messaged_at = None
            self.active_messaged_at = None
            self.trashed_messaged_at = None
            self.draft_messaged_at = None
            self.sender_messaged_at = None
            self.archived_messaged_at = None
            self.sender_names = None
            self.has_delivery_pending = False
            self.has_delivery_failed = False
            self.snippet = ""
        else:
            # Compute stats in Python
            self.has_trashed = any(msg["is_trashed"] for msg in message_data)
            self.is_trashed = all(msg["is_trashed"] for msg in message_data)
            self.has_archived = any(msg["is_archived"] for msg in message_data)
            self.has_draft = any(
                msg["is_draft"] and not msg["is_trashed"] for msg in message_data
            )
            self.has_sender = any(
                msg["is_sender"] and not msg["is_trashed"] and not msg["is_draft"]
                for msg in message_data
            )
            self.has_attachments = any(
                msg["has_attachments"] and not msg["is_trashed"] for msg in message_data
            )

            # Check if we have any non-trashed, non-spam messages
            active_messages = [
                msg
                for msg in message_data
                if not msg["is_trashed"] and not msg["is_spam"]
            ]
            self.has_messages = len(active_messages) > 0

            # Spam is flagged per message, but the Spam folder lists
            # conversations: one spam message is enough to send the thread
            # there, until it is purged (see core.services.trashbin) or moved
            # to the trash, where it sits alone without holding the thread back.
            self.is_spam = any(
                msg["is_spam"] and not msg["is_trashed"] for msg in message_data
            )

            # Check if thread has active messages (!is_sender && !is_spam && !is_archived && !is_trashed && !is_draft)
            self.has_active = any(
                not msg["is_sender"]
                and not msg["is_spam"]
                and not msg["is_archived"]
                and not msg["is_trashed"]
                and not msg["is_draft"]
                for msg in message_data
            )

            # Fetch recipient delivery statuses for outbox fields
            recipient_statuses = list(
                MessageRecipient.objects.filter(
                    message__thread=self,
                    message__is_sender=True,
                    message__is_draft=False,
                    message__is_trashed=False,
                ).values_list("delivery_status", flat=True)
            )

            self.has_delivery_failed = any(
                s == MessageDeliveryStatusChoices.FAILED for s in recipient_statuses
            )
            # Consider as pending if sending, retrying OR FAILED
            self.has_delivery_pending = any(
                s
                in [
                    None,
                    MessageDeliveryStatusChoices.RETRY,
                    MessageDeliveryStatusChoices.FAILED,
                ]
                for s in recipient_statuses
            )

            # Set messaged_at to the creation time of the most recent
            # non-draft and non-trashed message. The snippet follows the
            # same message: it is re-derived when ``messaged_at`` moves —
            # flag-only updates (read, starred…) cost nothing — and the
            # caller's hints spare the blob read (a GET to object storage
            # once offloaded) on the paths that already hold that message.
            #
            # The timestamp is only a proxy for "the latest visible message
            # changed", blind exactly where the visible set changes without
            # moving it — that is what ``force_snippet`` is for (see the
            # docstring).
            #
            # Thread fully trashed (date → None): nothing visible to derive
            # from, and clearing would strip the preview off the trash view,
            # so the snippet keeps describing the message it came from. The
            # restore (None → date) re-derives like any other move: whether
            # the surfaced latest is the message the kept snippet came from
            # is unknowable here — a partial restore or a purge while
            # trashed may have surfaced another one — so a bulk restore
            # pays one blob read per thread for a snippet that is always
            # right.
            visible_messages = [
                msg
                for msg in message_data
                if not msg["is_draft"] and not msg["is_trashed"]
            ]
            last_visible = visible_messages[-1] if visible_messages else None
            new_messaged_at = last_visible["created_at"] if last_visible else None
            if last_visible is not None and (
                force_snippet or new_messaged_at != self.messaged_at
            ):
                self.snippet = self._derive_snippet(
                    last_visible["id"], source_message, source_parsed_email
                )
            self.messaged_at = new_messaged_at

            # Compute per-view messaged_at timestamps
            active_msgs = [
                msg
                for msg in message_data
                if not msg["is_sender"]
                and not msg["is_spam"]
                and not msg["is_archived"]
                and not msg["is_trashed"]
                and not msg["is_draft"]
            ]
            self.active_messaged_at = (
                max(msg["created_at"] for msg in active_msgs) if active_msgs else None
            )

            trashed_msgs = [msg for msg in message_data if msg["is_trashed"]]
            self.trashed_messaged_at = (
                max(msg["created_at"] for msg in trashed_msgs) if trashed_msgs else None
            )

            draft_msgs = [
                msg for msg in message_data if msg["is_draft"] and not msg["is_trashed"]
            ]
            self.draft_messaged_at = (
                max(msg["created_at"] for msg in draft_msgs) if draft_msgs else None
            )

            sender_msgs = [
                msg
                for msg in message_data
                if msg["is_sender"] and not msg["is_trashed"] and not msg["is_draft"]
            ]
            self.sender_messaged_at = (
                max(msg["created_at"] for msg in sender_msgs) if sender_msgs else None
            )

            archived_msgs = [
                msg
                for msg in message_data
                if msg["is_archived"] and not msg["is_trashed"]
            ]
            self.archived_messaged_at = (
                max(msg["created_at"] for msg in archived_msgs)
                if archived_msgs
                else None
            )

            # Set sender names (first and last sender names)
            sender_names = None
            if len(active_messages) > 0:
                sender_names = [
                    active_messages[0]["sender__name"],
                    active_messages[-1]["sender__name"],
                ]
            elif len(message_data) > 0:
                sender_names = [
                    message_data[0]["sender__name"],
                    message_data[-1]["sender__name"],
                ]

            if sender_names:
                # Get unique sender names from first and last messages
                first_sender = sender_names[0]
                last_sender = sender_names[-1]
                if last_sender is not None and first_sender != last_sender:
                    self.sender_names = [first_sender, last_sender]
                else:
                    self.sender_names = [first_sender]

        self.save(
            update_fields=[
                "has_trashed",
                "is_trashed",
                "has_archived",
                "has_draft",
                "has_sender",
                "has_messages",
                "has_attachments",
                "is_spam",
                "has_active",
                "has_delivery_pending",
                "has_delivery_failed",
                "messaged_at",
                "active_messaged_at",
                "trashed_messaged_at",
                "draft_messaged_at",
                "sender_messaged_at",
                "archived_messaged_at",
                "sender_names",
                "snippet",
            ]
        )

    def get_abilities(self, user, mailbox_id=None):
        """
        Compute and return abilities for a given user on this thread.

        Scoped to an optional mailbox context: when provided, the check
        is restricted to the ThreadAccess of that mailbox. Otherwise the
        check looks across any of the user's mailboxes.
        """
        if not user.is_authenticated:
            return {ThreadAbilities.CAN_EDIT: False}

        can_edit = (
            ThreadAccess.objects.editable_by(user, mailbox_id=mailbox_id)
            .filter(thread=self)
            .exists()
        )

        return {ThreadAbilities.CAN_EDIT: can_edit}


class Label(BaseModel):
    """Label model to organize threads into folders using slash-based naming."""

    name = models.CharField(
        "name",
        max_length=255,
        help_text=(
            "Name of the label/folder (can use slashes for hierarchy, e.g. 'Work/Projects')"
        ),
    )
    slug = models.SlugField(
        "slug",
        max_length=255,
        help_text="URL-friendly version of the name",
    )
    color = models.CharField(
        "color",
        max_length=7,
        default="#E3E3FD",
        help_text="Color of the label in hex format (e.g. #FF0000)",
    )
    mailbox = models.ForeignKey(
        "Mailbox",
        on_delete=models.CASCADE,
        related_name="labels",
        help_text="Mailbox that owns this label",
    )
    threads = models.ManyToManyField(
        "Thread",
        related_name="labels",
        help_text="Threads that have this label",
        blank=True,
    )
    description = models.CharField(
        "description",
        max_length=255,
        blank=True,
        default="",
        help_text="Description of the label, used by AI to understand its purpose",
    )
    is_auto = models.BooleanField(
        "auto labeling",
        default=False,
        help_text="Whether this label should be automatically applied by AI",
    )

    class Meta:
        db_table = "messages_label"
        verbose_name = "label"
        verbose_name_plural = "labels"
        unique_together = ("slug", "mailbox")
        ordering = ["slug"]

    def __str__(self):
        return f"{self.name} ({self.mailbox})"

    def save(self, *args, **kwargs):
        """
        Ensure all parent labels exist before saving this label.
        Also handle renaming of parent labels by updating all children.
        """
        # Check if this is an update and the name is changing
        if self.pk and hasattr(self, "_state") and not self._state.adding:
            try:
                old_instance = Label.objects.get(pk=self.pk)
                old_name = old_instance.name
                new_name = self.name

                # If the name is changing
                if old_name != new_name:
                    # Find all child labels that start with the old name
                    child_labels = Label.objects.filter(
                        mailbox=self.mailbox, name__startswith=f"{old_name}/"
                    )

                    # Update all child labels to use the new parent name
                    for child in child_labels:
                        child.name = child.name.replace(
                            f"{old_name}/", f"{new_name}/", 1
                        )
                        child.slug = slugify(child.name.replace("/", "-"))
                        # Use update to avoid triggering save method again
                        Label.objects.filter(pk=child.pk).update(
                            name=child.name, slug=child.slug
                        )

                    # Clean up orphaned parent labels that are no longer referenced
                    self._cleanup_orphaned_parents(old_name)

            except Label.DoesNotExist:
                # This is a new instance, not an update
                pass

        # Create parent labels if they don't exist
        if self.name and self.mailbox:
            parts = self.name.split("/")
            current_path = []
            for part in parts[:-1]:  # Exclude the last part (the actual label)
                current_path.append(part)
                parent_name = "/".join(current_path)
                Label.objects.get_or_create(
                    name=parent_name,
                    mailbox=self.mailbox,
                    defaults={"color": self.color},
                )
        # Generate slug from name before saving
        if not self.slug:
            self.slug = slugify(self.name.replace("/", "-"))
        super().save(*args, **kwargs)

    def _cleanup_orphaned_parents(self, old_name):
        """Remove parent labels that are no longer referenced by any children."""
        # Get all parts of the old name
        old_parts = old_name.split("/")

        # Check each potential parent level
        for i in range(len(old_parts)):
            potential_parent = "/".join(old_parts[: i + 1])

            # Check if this parent is still referenced by any children
            has_children = Label.objects.filter(
                mailbox=self.mailbox, name__startswith=f"{potential_parent}/"
            ).exists()

            # If no children reference this parent, and it's not the current label being updated
            if not has_children and potential_parent != self.name:
                # Check if this parent label exists
                try:
                    orphaned_parent = Label.objects.get(
                        mailbox=self.mailbox, name=potential_parent
                    )
                    # Only delete if it's not the current label being updated
                    if orphaned_parent.pk != self.pk:
                        orphaned_parent.delete()
                except Label.DoesNotExist:
                    pass

    @property
    def parent_name(self):
        """Get the parent label name if this is a subfolder."""
        if "/" not in self.name:
            return None
        return self.name.rsplit("/", 1)[0]

    @property
    def basename(self):
        """Get the base name of the label without parent path."""
        return self.name.rsplit("/", maxsplit=1)[-1]

    @property
    def depth(self):
        """Get the depth of the label in the hierarchy."""
        return self.name.count("/")

    @classmethod
    def get_children(cls, mailbox, parent_name):
        """Get all direct children of a parent label."""
        if parent_name:
            prefix = f"{parent_name}/"
            # Get all labels that start with the parent prefix
            labels = cls.objects.filter(
                mailbox=mailbox,
                name__startswith=prefix,
            )
            # Filter to only get direct children (one level deeper)
            return [
                label for label in labels if label.depth == parent_name.count("/") + 1
            ]

        # Get root level labels (no slashes)
        return cls.objects.filter(
            mailbox=mailbox,
        ).exclude(name__contains="/")

    def get_display_name(self):
        """Return the display name of the label."""
        if "/" not in self.name:
            return self.name
        return self.name.rsplit("/", maxsplit=1)[-1]

    def delete(self, *args, **kwargs):
        """Delete this label and all its child labels (cascading deletion)."""
        # Find all child labels that start with this label's name followed by a slash
        child_labels = Label.objects.filter(
            mailbox=self.mailbox, name__startswith=f"{self.name}/"
        )

        # Delete all child labels first (to maintain referential integrity)
        child_count = child_labels.count()
        if child_count > 0:
            logger.info(
                "Deleting %d child labels for parent label '%s' (mailbox: %s)",
                child_count,
                self.name,
                self.mailbox,
            )
            child_labels.delete()

        # Delete the parent label
        logger.info("Deleting parent label '%s' (mailbox: %s)", self.name, self.mailbox)
        super().delete(*args, **kwargs)


class ThreadAccessQuerySet(models.QuerySet):
    """Custom queryset exposing reusable access-scoped filters."""

    # Shared ORM conditions that define "editor rights on a thread":
    #   - ThreadAccess.role == EDITOR
    #   - MailboxAccess.role is in `MAILBOX_ROLES_CAN_EDIT`
    _EDITOR_CONDITIONS = {
        "role": ThreadAccessRoleChoices.EDITOR,
        "mailbox__accesses__role__in": MAILBOX_ROLES_CAN_EDIT,
    }

    def editable_by(self, user, mailbox_id=None):
        """Return ThreadAccess rows granting full edit rights to `user`.

        When `mailbox_id` is provided, the result is also scoped to that
        mailbox. Used by the flag, label, thread and thread-event
        endpoints to replace ad-hoc permission checks. `user` may also be
        an ``OuterRef`` to use it as a subquery (e.g. thread users roster).
        """
        qs = self.filter(
            **self._EDITOR_CONDITIONS,
            mailbox__accesses__user=user,
        )
        if mailbox_id is not None:
            qs = qs.filter(mailbox_id=mailbox_id)
        return qs

    def editor_user_ids(self, thread_id, user_ids=None):
        """Return user ids with full edit rights on `thread_id`"""
        filters = {
            "thread_id": thread_id,
            **self._EDITOR_CONDITIONS,
        }
        if user_ids is not None:
            filters["mailbox__accesses__user_id__in"] = user_ids

        return (
            self.filter(**filters)
            .values_list("mailbox__accesses__user_id", flat=True)
            .distinct()
        )

    def viewer_user_ids(self, thread_id, user_ids=None):
        """Return user ids with any access on `thread_id`"""

        filters = {"thread_id": thread_id}
        if user_ids is not None:
            filters["mailbox__accesses__user_id__in"] = user_ids
        return (
            self.filter(**filters)
            .values_list("mailbox__accesses__user_id", flat=True)
            .distinct()
        )


ThreadAccessManager = models.Manager.from_queryset(ThreadAccessQuerySet)


class ThreadAccess(BaseModel):
    """Thread access model to store thread access information for a mailbox."""

    thread = models.ForeignKey(
        "Thread", on_delete=models.CASCADE, related_name="accesses"
    )
    mailbox = models.ForeignKey(
        "Mailbox", on_delete=models.CASCADE, related_name="thread_accesses"
    )
    role = models.SmallIntegerField(
        "role",
        choices=ThreadAccessRoleChoices.choices,
        default=ThreadAccessRoleChoices.VIEWER,
    )
    read_at = models.DateTimeField("read at", null=True, blank=True)
    starred_at = models.DateTimeField("starred at", null=True, blank=True)

    objects = ThreadAccessManager()

    class Meta:
        db_table = "messages_threadaccess"
        verbose_name = "thread access"
        verbose_name_plural = "thread accesses"
        unique_together = ("thread", "mailbox")

    def __str__(self):
        return f"{self.thread} - {self.mailbox} - {self.role}"

    @staticmethod
    def thread_unread_filter(user, mailbox_id=None):
        """Return an expression to annotate `_has_unread` on a Thread queryset.

        Intended for `ThreadViewSet.get_queryset()`. Uses `messaged_at`
        (last non-trashed, non-draft message) so the unread filter works
        across all views (inbox, sent, archive, trash).

        When `mailbox_id` is provided, scopes to that single mailbox (Case expression).
        Otherwise, checks across all the user's mailboxes (Exists subquery).
        """
        if mailbox_id:
            return Case(
                When(
                    accesses__mailbox_id=mailbox_id,
                    accesses__read_at__isnull=True,
                    messaged_at__isnull=False,
                    then=Value(True),
                ),
                When(
                    accesses__mailbox_id=mailbox_id,
                    accesses__read_at__isnull=False,
                    messaged_at__gt=F("accesses__read_at"),
                    then=Value(True),
                ),
                default=Value(False),
                output_field=BooleanField(),
            )
        return Exists(
            ThreadAccess.objects.filter(
                thread=models.OuterRef("pk"),
                mailbox__accesses__user=user,
            ).filter(
                Q(read_at__isnull=True, thread__messaged_at__isnull=False)
                | Q(read_at__lt=F("thread__messaged_at"))
            )
        )

    @staticmethod
    def unread_filter():
        """
        Return a `Q` for filtering a `ThreadAccess` queryset to unread entries.
        """
        return Q(read_at__isnull=True, thread__messaged_at__isnull=False) | Q(
            read_at__lt=F("thread__messaged_at")
        )

    @staticmethod
    def thread_starred_filter(user, mailbox_id=None):
        """Return an expression to annotate `_has_starred` on a Thread queryset.

        Intended for `ThreadViewSet.get_queryset()`. A thread is starred when
        the corresponding ThreadAccess has a non-null `starred_at`.

        When `mailbox_id` is provided, scopes to that single mailbox (Case expression).
        Otherwise, checks across all the user's mailboxes (Exists subquery).
        """
        if mailbox_id:
            return Case(
                When(
                    accesses__mailbox_id=mailbox_id,
                    accesses__starred_at__isnull=False,
                    then=Value(True),
                ),
                default=Value(False),
                output_field=BooleanField(),
            )
        return Exists(
            ThreadAccess.objects.filter(
                thread=models.OuterRef("pk"),
                mailbox__accesses__user=user,
                starred_at__isnull=False,
            )
        )

    @staticmethod
    def starred_filter():
        """Return a `Q` for filtering a `ThreadAccess` queryset to starred entries.

        Used by `_compute_unread_starred_from_accesses()` in the search index.
        """
        return Q(starred_at__isnull=False)


_ASSIGNEES_SCHEMA = {
    "type": "object",
    "properties": {
        "assignees": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "format": "uuid"},
                    "name": {"type": "string"},
                },
                "required": ["id", "name"],
                "additionalProperties": False,
            },
            "minItems": 1,
        },
    },
    "required": ["assignees"],
    "additionalProperties": False,
}

_IM_SCHEMA = {
    "type": "object",
    "properties": {
        "content": {
            "type": "string",
        },
        "mentions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "format": "uuid"},
                    "name": {"type": "string"},
                },
                "required": ["id", "name"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["content"],
    "additionalProperties": False,
}


class ThreadEvent(BaseModel):
    """Thread event model to store events in a thread timeline (internal comments, notifications, etc.)."""

    DATA_SCHEMAS = {
        ThreadEventTypeChoices.IM: _IM_SCHEMA,
        ThreadEventTypeChoices.ASSIGN: _ASSIGNEES_SCHEMA,
        ThreadEventTypeChoices.UNASSIGN: _ASSIGNEES_SCHEMA,
    }

    thread = models.ForeignKey(
        "Thread", on_delete=models.CASCADE, related_name="events"
    )
    type = models.CharField(
        "type",
        max_length=36,
        choices=thread_event_type_choices,
    )
    channel = models.ForeignKey(
        "Channel",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="thread_events",
    )
    message = models.ForeignKey(
        "Message",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="thread_events",
    )
    author = models.ForeignKey(
        "User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="thread_events",
    )
    data = models.JSONField("data", default=dict, blank=True)

    class Meta:
        db_table = "messages_threadevent"
        verbose_name = "thread event"
        verbose_name_plural = "thread events"
        ordering = ["created_at"]
        indexes = [
            models.Index(fields=["thread", "created_at"]),
        ]

    def __str__(self):
        return f"{self.thread} - {self.type} - {self.created_at}"

    @classmethod
    def validate_data(cls, event_type, data):
        """Validate ``data`` against the JSON Schema registered for ``event_type``.

        Raises ``django.core.exceptions.ValidationError`` with the offending
        message keyed as ``data``. No-op when ``event_type`` has no schema
        registered in ``DATA_SCHEMAS``.

        Exposed at the class level so the API serializer can reuse it and
        surface 400 errors before the viewset ever reads the payload.
        """
        schema = cls.DATA_SCHEMAS.get(event_type)
        if schema is None:
            return
        validate_json_schema(data, schema, field="data")

    def clean(self):
        """Validate the data field against the schema for this event type."""
        self.validate_data(self.type, self.data)
        super().clean()

    def is_editable(self):
        """Return whether the event can still be edited.

        The time window is controlled by `settings.MAX_THREAD_EVENT_EDIT_DELAY`
        (in seconds). A value of 0 disables the restriction.
        """
        delay = settings.MAX_THREAD_EVENT_EDIT_DELAY
        if not delay:
            return True
        return timezone.now() - self.created_at <= timedelta(seconds=delay)


class UserEvent(BaseModel):
    """User event model to track user-specific events like mentions and assignments.

    Semantics: a UserEvent is a *global* notification for the (user, thread)
    pair. It is intentionally **not** scoped to a specific mailbox: a user who
    accesses the same thread through multiple mailboxes sees the notification
    in each of them, because the notification targets the user, not a given
    access path. This is why there is no FK to ``Mailbox`` / ``ThreadAccess``.

    Any future ``UserEventTypeChoices`` that would carry a mailbox-specific
    context (e.g. quota or delivery failure on a given BAL) does **not** fit
    this model as-is and should either introduce nullable discriminators keyed
    on ``type``, or live in a separate model.

    Note: ``thread`` is denormalized from ``thread_event.thread`` so that the
    ``Exists(...)`` annotations used by ThreadViewSet.get_queryset() can filter
    on the thread FK directly, avoiding an extra JOIN on every thread list.
    """

    user = models.ForeignKey(
        "User",
        on_delete=models.CASCADE,
        related_name="user_events",
    )
    thread = models.ForeignKey(
        "Thread",
        on_delete=models.CASCADE,
        related_name="user_events",
    )
    thread_event = models.ForeignKey(
        "ThreadEvent",
        on_delete=models.CASCADE,
        related_name="user_events",
    )
    type = models.CharField(
        "type",
        max_length=36,
        choices=user_event_type_choices,
    )
    read_at = models.DateTimeField(
        "read at",
        null=True,
        blank=True,
    )

    class Meta:
        db_table = "messages_userevent"
        verbose_name = "user event"
        verbose_name_plural = "user events"
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "thread_event", "type"],
                name="usrevt_user_event_type_uniq",
            ),
            # Enforce at most one active ASSIGN UserEvent per (user, thread).
            # This is the schema-level guarantee behind the idempotence logic
            # in ThreadEventViewSet.create and absorbs races between concurrent
            # ASSIGN requests. MENTION has no such invariant (one per message).
            models.UniqueConstraint(
                fields=["user", "thread"],
                condition=Q(type="assign"),
                name="usrevt_user_thread_assign_uniq",
            ),
        ]
        indexes = [
            models.Index(
                fields=["user", "type", "read_at"],
                name="usrevt_user_type_read",
            ),
            models.Index(
                fields=["thread", "type"],
                name="usrevt_thread_type",
            ),
        ]

    def __str__(self):
        return f"{self.user} - {self.type} - {self.thread} - {self.created_at}"


class Contact(BaseModel):
    """Contact model to store contact information."""

    name = models.CharField("name", max_length=255, null=True, blank=True)
    # A contact is an address we carry, not one we own, so it holds whatever
    # the sender used — including an RFC 6531 local part. See
    # AddrSpecValidator for why Django's validate_email is not used here.
    # max_length matches the EmailField this replaced, so the column is
    # unchanged.
    email = models.CharField("email", max_length=254, validators=[AddrSpecValidator()])
    mailbox = models.ForeignKey(
        "Mailbox",
        on_delete=models.CASCADE,
        related_name="contacts",
    )
    is_suggested = models.BooleanField("is suggested", default=True, db_default=True)

    class Meta:
        db_table = "messages_contact"
        verbose_name = "contact"
        verbose_name_plural = "contacts"
        unique_together = ("email", "mailbox")

    def __str__(self):
        if self.name:
            return f"{self.name} <{self.email}>"
        return self.email

    def __repr__(self):
        return str(self)


class MessageRecipient(BaseModel):
    """Message recipient model to store message recipient information."""

    message = models.ForeignKey(
        "Message", on_delete=models.CASCADE, related_name="recipients"
    )
    contact = models.ForeignKey(
        "Contact", on_delete=models.CASCADE, related_name="messages"
    )
    type = models.SmallIntegerField(
        "type",
        choices=MessageRecipientTypeChoices.choices,
        default=MessageRecipientTypeChoices.TO,
    )

    delivered_at = models.DateTimeField("delivered at", null=True, blank=True)
    delivery_status = models.SmallIntegerField(
        "delivery status",
        null=True,
        blank=True,
        choices=MessageDeliveryStatusChoices.choices,
    )
    delivery_message = models.TextField("delivery message", null=True, blank=True)
    retry_count = models.IntegerField("retry count", default=0)
    retry_at = models.DateTimeField("retry at", null=True, blank=True)

    class Meta:
        db_table = "messages_messagerecipient"
        verbose_name = "message recipient"
        verbose_name_plural = "message recipients"
        unique_together = ("message", "contact", "type")

    def __str__(self):
        return f"{self.message} - {self.contact} - {self.get_type_display()}"


class MessageQuerySet(models.QuerySet):
    """Custom QuerySet for Message with read-state annotation."""

    def with_read_state(self, mailbox_id):
        """Annotate each message with ``_is_unread`` relative to a mailbox.

        The annotation compares the message ``created_at`` to the
        ``ThreadAccess.read_at`` for the given mailbox:
        - ``read_at IS NULL``          → True  (never read)
        - ``created_at > read_at``     → True  (new message since last read)
        - otherwise                    → False
        """
        access_qs = ThreadAccess.objects.filter(
            thread_id=models.OuterRef("thread_id"),
            mailbox_id=mailbox_id,
        )
        return self.annotate(
            _access_read_at=models.Subquery(access_qs.values("read_at")[:1]),
        ).annotate(
            _is_unread=Case(
                When(_access_read_at__isnull=True, then=Value(True)),
                When(created_at__gt=F("_access_read_at"), then=Value(True)),
                default=Value(False),
                output_field=BooleanField(),
            ),
        )


MessageManager = models.Manager.from_queryset(MessageQuerySet)


class Message(BaseModel):
    """Message model to store received and sent messages."""

    thread = models.ForeignKey(
        Thread, on_delete=models.CASCADE, related_name="messages"
    )
    subject = models.CharField("subject", max_length=255, null=True, blank=True)
    sender = models.ForeignKey("Contact", on_delete=models.CASCADE)
    sender_user = models.ForeignKey(
        "User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sent_messages",
    )
    parent = models.ForeignKey(
        "Message", on_delete=models.SET_NULL, null=True, blank=True
    )

    # Flags
    is_draft = models.BooleanField("is draft", default=False)
    is_sender = models.BooleanField("is sender", default=False)
    is_trashed = models.BooleanField("is trashed", default=False)
    is_spam = models.BooleanField("is spam", default=False)
    is_archived = models.BooleanField("is archived", default=False)
    has_attachments = models.BooleanField("has attachments", default=False)

    trashed_at = models.DateTimeField("trashed at", null=True, blank=True)
    sent_at = models.DateTimeField("sent at", null=True, blank=True)
    archived_at = models.DateTimeField("archived at", null=True, blank=True)

    mime_id = models.CharField(
        "mime id", max_length=998, null=True, blank=True, db_index=True
    )

    channel = models.ForeignKey(
        "Channel",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="messages",
    )

    # Stores the raw MIME message. PROTECT, not SET_NULL: the GC
    # sweep is the only authorised deleter and clears references
    # first under select_for_update + the per-sha advisory lock.
    # PROTECT turns any other code path that tries to delete a
    # referenced Blob into a loud failure rather than silently
    # nulling the FK and leaving the user with a bodyless message.
    # Callers that legitimately want to "release" the blob must
    # null the FK themselves and then schedule_for_gc.
    blob = models.ForeignKey(
        "Blob",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="messages",
    )

    draft_blob = models.ForeignKey(
        "Blob",
        # FK, not OneToOne: sha-based blob dedup means two drafts
        # with identical body content share one Blob row; a
        # uniqueness constraint on ``draft_blob_id`` would reject
        # the second draft's INSERT. ``on_delete=PROTECT`` matches
        # ``Message.blob`` above.
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="drafts",
    )
    signature = models.ForeignKey(
        "MessageTemplate",
        help_text="Signature template for the message",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="messages",
    )
    # Sparse structured record of what our inbound pipeline determined about
    # this delivery — NULL in the happy path. Holds only data that is either
    # computed AFTER the bytes are committed (so baking it would fork the blob)
    # or per-recipient (so baking it would break blob dedup). Flat, short keys:
    #   "auth":       "none" | "fail" | "weak"
    #                                   sender-auth verdict (verified ⇒ absent)
    #   "processing": "fail"            force-delivered past the deferral window
    #   "rcpt_to":    "<addr>"          envelope RCPT TO, only when it diverges
    #                                   from the MIME To/Cc (BCC / alias / catch-all)
    #   "tls":        "none" | "old" | "unknown"
    #                                   received in clear, over TLS below 1.2, or
    #                                   through an MTA that did not say (modern
    #                                   TLS, or not received over SMTP ⇒ absent)
    #   "itip-reply": "verified" | "unverified"  trust result of the sender of
    #                                   an inbound iTIP REPLY that passed the
    #                                   checks; it does not tell that a task
    #                                   applies the reply
    # Immutable ingest-time facts (ip/helo/hostname, MAIL FROM, widget referer)
    # live in headers in the blob instead — see the ingest paths. Keep values
    # small and bounded; large/regenerated data (e.g. AI summaries) belongs in
    # its own field, never here. Surfaced via ``get_stmsg_headers``.
    postmark = models.JSONField(
        "postmark",
        null=True,
        blank=True,
        help_text="Sparse per-delivery pipeline record.",
    )

    objects = MessageManager()

    # Internal cache for parsed data
    _parsed_email_cache: Optional[JmapEmail] = None
    # True once ``get_parsed_data`` has run and the blob failed to load or
    # parse. Distinguishes "no content" from "content we can no longer read",
    # which the empty cache alone cannot express.
    _parse_failed: bool = False

    class Meta:
        db_table = "messages_message"
        verbose_name = "message"
        verbose_name_plural = "messages"
        ordering = ["-created_at"]
        indexes = [
            # Back the trashbin sweep (cleanup_trashbin_task) and "Empty spam"
            # (see core.services.trashbin). PARTIAL on purpose: only trash and
            # spam rows are indexed, so these stay small and cheap to maintain
            # even as the message table grows unbounded.
            #
            # Both expire message by message, aged by
            # Coalesce(trashed_at, created_at): keyed on that exact expression
            # (the only predicate Postgres matches an expression index to), a
            # range scan reads only the expired rows.
            models.Index(
                Coalesce("trashed_at", "created_at"),
                name="msg_trashed_binned_at_idx",
                condition=Q(is_trashed=True),
            ),
            models.Index(
                Coalesce("trashed_at", "created_at"),
                name="msg_spam_binned_at_idx",
                condition=Q(is_spam=True),
            ),
        ]

    def __str__(self):
        return str(self.subject) if self.subject else "(no subject)"

    def save(self, *args, **kwargs):
        """Save, keeping the bin and archive timestamps in lockstep with their
        flags, so that no write path has to repeat the rule.

        ``trashed_at`` dates the entry into the trashbin, which is
        ``is_trashed OR is_spam``: the cutoff sweep ages bin items by it. Like
        ``archived_at``, it is stamped when its flag holds without a date, and
        cleared once it no longer holds. Bulk updates bypass ``save``: they
        go through ``core.services.trashbin.trashbin_timestamp`` instead.
        """
        now = timezone.now()
        stamped_fields = []
        for field, flagged in (
            ("trashed_at", self.is_trashed or self.is_spam),
            ("archived_at", self.is_archived),
        ):
            if flagged == (getattr(self, field) is None):
                setattr(self, field, now if flagged else None)
                stamped_fields.append(field)
        update_fields = kwargs.get("update_fields")
        if update_fields is not None and stamped_fields:
            kwargs["update_fields"] = [*update_fields, *stamped_fields]
        super().save(*args, **kwargs)

    def get_parsed_data(self) -> JmapEmail:
        """Parse the raw MIME message and cache the strict JMAP Email
        object (RFC 8621 §4) produced by ``jmap_email.parse_email``.

        Use the helpers in :mod:`jmap_email` (``first_address``,
        ``first_msgid``, ``find_header``, …) for null-safe access
        patterns over the list-typed fields. Returns ``{}`` when
        there's no blob or parsing fails; the two are told apart by
        ``has_unreadable_content``.
        """
        if self._parsed_email_cache is not None:
            return self._parsed_email_cache

        if self.blob:
            # ``body_values=False`` keeps text-body content inlined on
            # each ``EmailBodyPart`` rather than moving it to a
            # separate ``bodyValues`` map. The library spec-default is
            # the moved form (RFC 8621 §4.2 ``defaultProperties`` for
            # ``Email/get``); this backend's consumers (snippet
            # extraction, search indexing, LLM formatting, the API
            # serializer) all read ``content`` inline, so we project
            # back to that shape at the model boundary.
            try:
                raw = self.blob.get_content()
            except ValueError as exc:
                # ``Blob.get_content`` raises ``ValueError`` on
                # decompression / decryption / integrity-check failure.
                logger.warning(
                    "Failed to load blob content for message %s: %s", self.id, exc
                )
                self._parse_failed = True
                self._parsed_email_cache = {}
                return self._parsed_email_cache
            parsed = parse_email(raw, body_values=False)
            if parsed is None:
                # The bytes are intact but the parser refuses them — a
                # message stored under looser rules than the ones in force
                # now. Rendering it as an empty message would be a silent
                # lie, so flag it for the UI.
                logger.warning(
                    "Stored message %s is no longer parseable (%d bytes)",
                    self.id,
                    len(raw),
                )
                self._parse_failed = True
            self._parsed_email_cache = parsed if parsed is not None else {}
        else:
            self._parsed_email_cache = {}
        return self._parsed_email_cache

    def has_unreadable_content(self) -> bool:
        """True when this message has a blob we cannot turn into content.

        Either the blob failed to load (decompression / decryption /
        integrity check) or the parser refused it. Both leave every parsed
        field empty, so consumers that would otherwise render a blank
        message must show an error instead.
        """
        self.get_parsed_data()
        return self._parse_failed

    def discard_parsed_data(self) -> None:
        """Drop the cached parse so a bulk reader can reclaim its memory.

        ``get_parsed_data`` inlines body content on each part, so a cached
        parse is roughly the size of the decoded message. Code that walks far
        more messages than it can afford to hold at once (backfills, exporters,
        reindexers) calls this once done with a message; the next
        ``get_parsed_data`` simply re-reads and re-parses.
        """
        self._parsed_email_cache = None
        self._parse_failed = False

    def get_parsed_field(self, field_name: str) -> Any:
        """Get a parsed field from the parsed JMAP Email object."""
        return (self.get_parsed_data() or {}).get(field_name)

    def get_mime_headers(self) -> list[EmailHeader]:
        """Return the MIME headers as a JMAP ``EmailHeader[]`` list.

        Each entry is ``{"name": <wire_case>, "value": <decoded>}`` in
        document order. Use :func:`jmap_email.find_header` for
        case-insensitive scalar lookups.
        """
        return self.get_parsed_data().get("headers", [])

    def get_stmsg_headers(self) -> Dict[str, str]:
        """Return the pipeline hint headers as ``{suffix_lower: value}``.

        Two sources, unioned, during the transition away from MIME-baked
        verdicts:

        * **Legacy (bytes):** ``X-StMsg-*`` headers parsed from the stored
          MIME. Serves every message written before ``postmark`` existed
          (never backfilled in bulk), plus ``widget-referer``, which stays a
          header permanently. Sender-supplied copies are stripped at ingest,
          so this namespace is ours; first occurrence wins on duplicates.
        * **Structured (``postmark``):** verdicts computed after the bytes are
          committed now live here. Projected onto the same suffix shape and
          overlaid LAST so the authoritative structured value wins over any
          residual/legacy header.

        A future release drops the legacy branch once ``postmark`` is fully
        backfilled (see the ``backfill_postmark`` management command).
        """
        result: Dict[str, str] = {}
        for h in self.get_parsed_data().get("headers", []):
            name = h.get("name", "")
            if name.lower().startswith("x-stmsg-"):
                result.setdefault(name[len("x-stmsg-") :].lower(), h.get("value", ""))

        postmark = self.postmark or {}
        if postmark.get("auth"):
            # ``sender-auth`` carries the verdict value verbatim ("none",
            # "fail", "weak"), matching the legacy header.
            result["sender-auth"] = postmark["auth"]
        if postmark.get("processing"):
            # ``processing-failed`` is a boolean flag; normalise to the legacy
            # header value ("true") regardless of the structured reason.
            result["processing-failed"] = "true"
        if postmark.get("spam"):
            # rspamd flagged probable spam but below the Junk threshold — the
            # UI renders a "suspected spam" marker while the message stays in
            # the inbox.
            result["spam"] = postmark["spam"]
        if postmark.get("rcpt_to"):
            # The divergent envelope RCPT TO (alias/BCC/catch-all) recorded by
            # ``_record_divergent_rcpt`` — surfaces the recipient's own alias.
            result["rcpt_to"] = postmark["rcpt_to"]
        if postmark.get("tls"):
            # "none" (received in clear), "old" (TLS below 1.2) or "unknown"
            # (the MTA did not say). Absent for a message received over modern
            # TLS, or not over SMTP. Nothing in the frontend reads it yet.
            result["tls"] = postmark["tls"]
        if self._parse_failed:
            # Set by the ``get_parsed_data`` call above. Not a pipeline verdict
            # like the rest, but it rides the same channel because it needs the
            # same banner: every field the UI would render is empty.
            result["unreadable"] = "true"
        if postmark.get("itip-reply"):
            # Trust result of the sender of an inbound iTIP REPLY. It does not
            # tell that a task applies the reply.
            result["itip-reply"] = postmark["itip-reply"]
        return result

    def generate_mime_id(self) -> str:
        """Generate this message's Message-ID in bare JMAP form.

        Delegates to :func:`core.mda.utils.generate_mime_id` so the format
        stays uniform across every Message-ID minting path.
        """
        return generate_mime_id(address_domain(self.sender.email))

    def get_all_recipient_contacts(self) -> Dict[str, List[Contact]]:
        """Get all recipients of the message."""
        recipients_by_type = {
            kind: [] for kind, _ in MessageRecipientTypeChoices.choices
        }
        for mr in self.recipients.select_related("contact").all():
            recipients_by_type[mr.type].append(mr.contact)
        return recipients_by_type

    def get_as_text(self) -> str:
        """Get the message as text, similar to the Message dataclass __str__ in utils.py."""
        # Date
        date_str = self.sent_at.isoformat() if self.sent_at else ""
        # Sender: "Name <email>" or just email
        sender = str(self.sender)
        # Recipients: list of "Name <email>" or just email
        to_contacts = self.recipients.filter(
            type=MessageRecipientTypeChoices.TO
        ).select_related("contact")
        recipients = [str(mr.contact) for mr in to_contacts]
        # CC
        cc_contacts = self.recipients.filter(
            type=MessageRecipientTypeChoices.CC
        ).select_related("contact")
        cc = [str(mr.contact) for mr in cc_contacts]
        # Subject
        subject = self.subject or "No subject"
        # Body: pick the first text/plain text-body part. Transparent to
        # the body_values projection — body_part_text reads inline
        # ``content`` or ``bodyValues[partId]`` depending on which the
        # parser emitted.
        body = ""
        parsed_data = self.get_parsed_data()
        for part in parsed_data.get("textBody", []):
            if part.get("type") == "text/plain":
                body = body_part_text(parsed_data, part)
                break
        # Message ID
        msg_id = str(self.id)
        return (
            f"Message ID: {msg_id}\n"
            f"From: {sender}\n"
            f"To: {', '.join(recipients)}\n"
            f"CC: {', '.join(cc)}\n"
            f"Date: {date_str}\n"
            f"Subject: {subject}\n\n"
            f"Body: {body}"
        )

    def get_tokens_count(self) -> int:
        """Get the number of tokens in the message (subject + body)."""
        # Subject
        subject = self.subject or "No subject"
        # Body: pick the first text/plain text-body part. See
        # ``Message.format_for_llm`` for the body_values rationale.
        body = ""
        parsed_data = self.get_parsed_data()
        for part in parsed_data.get("textBody", []):
            if part.get("type") == "text/plain":
                body = body_part_text(parsed_data, part)
                break
        counted_text = f"{subject} {body}"
        return len(counted_text.split())


class InboundMessage(BaseModel):
    """Temporary queue model for inbound messages waiting to be processed by spam filter."""

    mailbox = models.ForeignKey(
        "Mailbox",
        on_delete=models.CASCADE,
        related_name="inbound_messages",
    )
    # Sole byte source: a content-addressed, encrypted, deduped Blob created
    # at ingest, so a message to N recipients shares ONE blob from the moment
    # it's queued and nothing sits in plaintext. PROTECT mirrors
    # ``Message.blob``: only the GC sweep deletes, and it clears references
    # first; ``is_referenced`` counts this FK. Nullable at the DB level for
    # migration safety, but always set by the ingest paths
    # (``deliver_inbound_message``).
    blob = models.ForeignKey(
        "Blob",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="inbound_messages",
        help_text="Content-addressed blob holding the raw message bytes.",
    )
    # Structured SMTP / provenance envelope for this delivery, carried as data
    # while the message is queued. The per-recipient part (``rcpt_to``) is
    # never written into the message bytes, so the blob stays shared across
    # recipients; the per-delivery part is also in the ``Return-Path`` and
    # ``Received`` headers the MTA endpoint prepends. Shape:
    #   {"origin": "mta"|"internal"|"widget"|"import",
    #    "mail_from": <envelope sender>, "rcpt_to": <envelope recipient>,
    #    "ip": <client ip>, "helo": <HELO>, "hostname": <client rDNS>,
    #    "tls_version": <e.g. TLSv1.3, "" in clear>, "tls_cipher": <cipher suite>}
    # SMTP fields are present only for ``origin="mta"``. Consumed by the spam
    # pipeline (rspamd envelope) and the autoreply bounce check. ``origin`` is
    # the trust discriminator (see ``is_internal``) and is set EXPLICITLY by
    # each ingest path — never inferred from which fields happen to be present
    # (inferring "internal" from missing SMTP data would fail open to trusted).
    envelope = models.JSONField(
        "envelope",
        default=dict,
        blank=True,
        help_text="Structured SMTP/provenance envelope for this delivery.",
    )
    channel = models.ForeignKey(
        "Channel",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="inbound_messages",
    )
    error_message = models.TextField(
        "error message",
        blank=True,
        help_text="Error message if processing failed",
    )
    # Terminal-failure marker. Set when processing is permanently given up
    # after the deferral window (a poison message that can never be
    # parsed/created). The row and its bytes are KEPT — never deleted at
    # abandon time — so the mail stays recoverable; the retry sweep skips
    # rows with this set, so the pipeline (and user webhooks) stop re-firing.
    # Doubles as the audit timestamp ("when did it die") and the cutoff key
    # for ``purge_abandoned_inbound_messages_task``, which reclaims rows once
    # they pass the retention window. NULL = still live (pending or retrying).
    abandoned_at = models.DateTimeField(
        "abandoned at",
        null=True,
        blank=True,
        help_text="When processing was permanently abandoned; NULL while live.",
    )

    class Meta:
        db_table = "messages_inboundmessage"
        verbose_name = "inbound message"
        verbose_name_plural = "inbound messages"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["created_at"]),
            # Partial: only the rare abandoned rows are indexed (the column is
            # NULL for every live/in-flight message), so live INSERTs skip it
            # and the purge/retry sweeps still get a tiny index to scan.
            models.Index(
                fields=["abandoned_at"],
                condition=models.Q(abandoned_at__isnull=False),
                name="messages_in_abandon_partial",
            ),
        ]

    def __str__(self):
        return f"InboundMessage {self.id} - {self.mailbox}"

    @property
    def is_internal(self) -> bool:
        """Whether this is a trusted same-instance mailbox-to-mailbox delivery
        (the spam steps no-op for it while user webhooks still run).

        Derived from the EXPLICIT ``envelope["origin"]`` discriminator set by
        the internal-delivery path — never inferred from the absence of SMTP
        fields, which would fail open to "trusted" for a stripped external
        message.
        """
        return (self.envelope or {}).get("origin") == InboundOrigin.INTERNAL

    def get_raw_bytes(self) -> bytes:
        """Return the raw message bytes from the backing blob.

        ``Blob.get_content()`` transparently decrypts and handles tiered
        storage.
        """
        if self.blob_id is None:
            raise ValueError(f"InboundMessage {self.id} has no blob attached")
        return self.blob.get_content()


class BlobManager(models.Manager):
    """Custom Manager for Blob model."""

    def create_blob(
        self,
        content: bytes,
        content_type: str,
        prefer_offloaded: bool = False,
        **kwargs,
    ) -> "Blob":
        """Hash-first create-or-dedup.

        Computes SHA-256 of ``content`` first; if a Blob with that hash
        already exists, returns it (no new row, no compress, no
        encrypt). Otherwise compresses, encrypts under the active key
        (with sha as AAD), and inserts a fresh row under the per-sha
        advisory lock so concurrent inserts can't produce duplicates.

        With ``prefer_offloaded=True`` the fresh row is written straight
        to the object-storage tier (``raw_content=NULL``), skipping the
        PG hot tier — used by bulk imports so a large archive never
        parks its bytes in Postgres waiting for the offload task. The
        operator's offload policy still applies: nothing is written to
        the object tier when ``MESSAGES_BLOBS_OFFLOAD_ENABLED`` is off
        or the content is under ``MESSAGES_BLOBS_OFFLOAD_MIN_SIZE``.
        Best effort: when object storage is unconfigured or the upload
        fails (transient S3 blip or misconfiguration), the blob falls
        back to the PG tier — exactly today's behavior — and the
        periodic offload moves it later.

        Args:
            content: Raw binary content.
            content_type: MIME type.
            prefer_offloaded: Try to store bytes directly in the
                object-storage tier instead of Postgres.
        Returns:
            A ``Blob`` row (newly created or existing).
        """
        if not content:
            raise ValidationError({"content": "Content cannot be empty"})

        sha256_hash = hashlib.sha256(content).digest()

        # Hot path: hash matches an existing row → return it (no
        # compress, no encrypt, no INSERT).
        #
        # When called inside ``transaction.atomic()`` we take
        # ``select_for_update`` on the matched row so a concurrent
        # ``gc_orphan_blobs_task`` can't ``select_for_update + delete``
        # the same row between our SELECT and the caller's next
        # write (FK insert or MailboxBlob INSERT). Without the
        # lock, GC could race in that window and the caller would
        # end up with a dangling blob_id.
        #
        # If GC already holds the row lock, our SELECT blocks; when
        # GC commits its delete we get back zero rows and fall
        # through to the slow path, which INSERTs a fresh row under
        # the per-sha advisory lock — different blob id, same
        # content. Either branch is correct.
        #
        # Outside an atomic block ``select_for_update`` is illegal
        # (Django raises). Such callers also have no FK race to
        # worry about — no transaction, no cross-statement
        # consistency guarantee anything else can rely on — so the
        # unlocked SELECT is correct there too.
        if connection.in_atomic_block:
            existing = self.select_for_update().filter(sha256=sha256_hash).first()
        else:
            existing = self.filter(sha256=sha256_hash).first()
        if existing is not None:
            return existing

        # Resolve algorithm + level from the configured spec ("zstd:3" etc.).
        try:
            compression, zstd_level = parse_compression_spec(
                settings.MESSAGES_BLOBS_COMPRESS
            )
        except ValueError as exc:
            raise ValidationError({"compression": str(exc)}) from exc

        original_size = len(content)
        if compression == CompressionTypeChoices.ZSTD:
            compressed_content = pyzstd.compress(content, level_or_option=zstd_level)
            logger.debug(
                "Compressed blob from %d bytes to %d bytes (%.1f%% reduction)",
                original_size,
                len(compressed_content),
                (1 - len(compressed_content) / original_size) * 100,
            )
        else:
            compressed_content = content

        # Encrypt content if encryption keys are configured. ``sha256_hash``
        # is bound as AAD so the ciphertext can't be substituted across
        # blobs — a swap onto a different storage path will fail the auth
        # tag at decrypt time.
        service = TieredStorageService()
        encrypted_content, encryption_key_id = service.encrypt(
            compressed_content, sha256_hash
        )

        # Drop any caller-supplied kwargs that would collide with the
        # explicit parameters below — silently overriding sha256 / size /
        # raw_content from kwargs would corrupt the row, and a duplicate
        # would raise TypeError.
        for reserved in (
            "sha256",
            "size",
            "size_compressed",
            "content_type",
            "compression",
            "raw_content",
            "encryption_key_id",
        ):
            kwargs.pop(reserved, None)

        # Re-check under the per-sha advisory lock so two concurrent
        # callers can't both insert. The lock is the same one used by
        # offload / re-store / GC; mutual exclusion across the whole
        # blob lifecycle for a given sha.
        with transaction.atomic(), sha256_advisory_lock(sha256_hash):
            existing = self.filter(sha256=sha256_hash).first()
            if existing is not None:
                return existing

            if (
                prefer_offloaded
                # Respect the operator's offload policy, not just whether S3
                # is configured: with the master switch off (or the blob under
                # the size floor) the periodic offload would never move this
                # blob, so writing it to the object tier directly would bypass
                # the stated policy.
                and service.enabled
                and settings.MESSAGES_BLOBS_OFFLOAD_ENABLED
                and original_size >= settings.MESSAGES_BLOBS_OFFLOAD_MIN_SIZE
            ):
                # Upload under the same lock/ordering as ``offload_one_blob``:
                # the content-addressed object lands first, then the row that
                # points at it commits. A crash in between leaves only an
                # idempotently-overwritable object for ``verify_blobs`` to
                # reconcile. Any upload failure falls back to the PG tier.
                try:
                    staged = self.model(
                        sha256=sha256_hash,
                        raw_content=encrypted_content,
                        encryption_key_id=encryption_key_id,
                        compression=compression,
                    )
                    key_id, compression_used = service.upload_blob(staged)
                    return self.create(
                        sha256=sha256_hash,
                        size=original_size,
                        size_compressed=len(encrypted_content),
                        content_type=content_type,
                        compression=compression_used,
                        raw_content=None,
                        storage_location=BlobStorageLocationChoices.OBJECT_STORAGE,
                        encryption_key_id=key_id,
                        **kwargs,
                    )
                except Exception:  # pylint: disable=broad-exception-caught
                    logger.warning(
                        "Direct-to-object-storage write failed; storing blob "
                        "in the PG tier instead (offload will retry later)",
                        exc_info=True,
                    )

            blob = self.create(
                sha256=sha256_hash,
                size=original_size,
                content_type=content_type,
                compression=compression,
                raw_content=encrypted_content,
                encryption_key_id=encryption_key_id,
                **kwargs,
            )

        logger.debug(
            "Created blob %s: %d bytes, %s compression, %s content type",
            blob.id,
            original_size,
            compression.label,
            content_type,
        )

        return blob

    def is_referenced(self, blob_id) -> bool:
        """True if any row in the schema FKs this blob, OR an active
        upload reservation (``MailboxBlob`` with ``expires_at > now()``)
        is held for it.

        Authoritative answer for "is this blob still alive". The GC
        sweep consults this before deleting; stale ``MailboxBlob``
        rows (past ``expires_at``) are excluded here so the GC can
        reap them along with the blob.
        """
        return (
            MailboxBlob.objects.filter(
                blob_id=blob_id, expires_at__gt=timezone.now()
            ).exists()
            or Message.objects.filter(
                models.Q(blob_id=blob_id) | models.Q(draft_blob_id=blob_id)
            ).exists()
            or Attachment.objects.filter(blob_id=blob_id).exists()
            or MessageTemplate.objects.filter(blob_id=blob_id).exists()
            # Internal mail in flight references the sender's blob from
            # its transient queue row; collecting it here would strip the
            # bytes out from under the recipient pipeline mid-delivery.
            or InboundMessage.objects.filter(blob_id=blob_id).exists()
        )

    def user_can_access(self, user, blob_id) -> bool:
        """Authz: can ``user`` legitimately read this blob's content?

        A user can access a blob if any of:

        - They have an ``Attachment`` mailbox-access for an Attachment
          referencing the blob.
        - They have a ``MessageTemplate`` mailbox-access for a template
          referencing the blob.
        - They have ``ThreadAccess`` to the thread of any Message whose
          ``blob`` or ``draft_blob`` is the blob.
        - The blob has an active upload reservation
          (``MailboxBlob.expires_at > now()``) on a mailbox the user
          can access (covers the JMAP upload-then-attach window).
        """
        if user is None or not getattr(user, "is_authenticated", False):
            return False

        return (
            MailboxBlob.objects.filter(
                blob_id=blob_id,
                mailbox__accesses__user=user,
                expires_at__gt=timezone.now(),
            ).exists()
            or Attachment.objects.filter(
                blob_id=blob_id, mailbox__accesses__user=user
            ).exists()
            or MessageTemplate.objects.filter(
                blob_id=blob_id, mailbox__accesses__user=user
            ).exists()
            or Message.objects.filter(
                models.Q(blob_id=blob_id) | models.Q(draft_blob_id=blob_id),
                thread__accesses__mailbox__accesses__user=user,
            ).exists()
        )


class Blob(BaseModel):
    """
    Blob model to store immutable binary data.

    This model follows the JMAP blob design, storing raw content that can
    be referenced by multiple attachments.

    This will be offloaded to object storage in the future.
    """

    sha256 = models.BinaryField(
        "sha256 hash",
        max_length=32,
        db_index=True,
        help_text="SHA-256 hash of the uncompressed blob content",
    )

    size = models.PositiveIntegerField(
        "file size", help_text="Size of the blob in bytes"
    )

    size_compressed = models.PositiveIntegerField(
        "compressed size", help_text="Size of the compressed blob in bytes"
    )

    content_type = models.CharField(
        "content type", max_length=127, help_text="MIME type of the blob"
    )

    compression = models.SmallIntegerField(
        "compression",
        choices=CompressionTypeChoices.choices,
        default=CompressionTypeChoices.NONE,
    )

    raw_content = models.BinaryField(
        "raw content",
        null=True,
        blank=True,
        help_text="Compressed binary content of the blob (null if in object storage)",
    )

    # Tiered storage fields. No db_index on storage_location — the
    # only access pattern that filters on it is the periodic offload
    # scan, served by the partial index ``blob_offload_scan_idx``
    # below. A standalone btree on a smallint with two distinct
    # values would not be selective enough for the planner anyway.
    storage_location = models.SmallIntegerField(
        "storage location",
        choices=BlobStorageLocationChoices.choices,
        default=BlobStorageLocationChoices.POSTGRES,
        help_text="Where the blob content is stored",
    )
    encryption_key_id = models.SmallIntegerField(
        "encryption key ID",
        default=0,
        help_text=(
            "Encryption key ID (0 = no encryption, >=1 = encrypted with "
            "MESSAGES_BLOBS_ENCRYPT_KEYS[str(key_id)])"
        ),
    )

    objects = BlobManager()

    class Meta:
        db_table = "messages_blob"
        verbose_name = "blob"
        verbose_name_plural = "blobs"
        ordering = ["-created_at"]
        indexes = [
            # Hot-path partial index for the periodic offload scan
            # (storage_location=POSTGRES, created_at < cutoff, size >= min).
            models.Index(
                fields=["created_at"],
                name="blob_offload_scan_idx",
                condition=models.Q(
                    storage_location=BlobStorageLocationChoices.POSTGRES
                ),
            ),
        ]

    def __str__(self):
        return f"Blob {self.id} ({self.size} bytes)"

    def save(self, *args, **kwargs):
        """Compute size_compressed (if raw_content present) and save the blob."""
        if self.raw_content is not None:
            self.size_compressed = len(self.raw_content)
        super().save(*args, **kwargs)

    def get_content(self) -> bytes:
        """
        Get the decompressed content of this blob.

        Transparently handles both PostgreSQL and object storage locations,
        and decrypts if encrypted. When ``MESSAGES_BLOBS_VERIFY_HASH`` is
        True, the decompressed plaintext is re-hashed and compared against
        ``self.sha256`` as a final integrity gate (relevant mainly for
        ``key_id=0`` blobs, since AAD already binds encrypted ones).

        Returns:
            The decompressed content

        Raises:
            ValueError: If the blob compression type is not supported,
                content is unavailable, or (with verify-hash on) the
                content's sha256 doesn't match ``self.sha256``.
        """
        service = TieredStorageService()
        sha256_bytes = bytes(self.sha256)

        if self.storage_location == BlobStorageLocationChoices.POSTGRES:
            if self.raw_content is None:
                raise ValueError(f"Blob {self.id} has no content in PostgreSQL")
            # Pass raw_content (memoryview from psycopg) straight through:
            # decrypt slices via buffer protocol, AESGCM accepts bytes-like,
            # pyzstd.decompress accepts bytes-like. Avoids one full-blob
            # copy on the read path. AAD = sha256.
            compressed = service.decrypt(
                self.raw_content, self.encryption_key_id, sha256_bytes
            )
        else:
            # download_blob already handles decryption
            compressed = service.download_blob(self)

        if self.compression == CompressionTypeChoices.NONE:
            plaintext = compressed
        elif self.compression == CompressionTypeChoices.ZSTD:
            # Bounded streaming decompression: cap output at the
            # recorded ``size``. A correctly-stored blob always
            # decompresses to exactly that many bytes, so anything
            # past it is either corruption or a compression bomb (a
            # tiny zstd frame engineered to expand to gigabytes —
            # ``pyzstd.decompress(...)`` would allocate the full
            # output buffer and OOM the worker before we got a
            # chance to check). With ``ZstdDecompressor`` the
            # decoder caps its allocation at ``max_length``; if the
            # frame still has data buffered after we've read that
            # cap (``not eof``), the input is over-budget and we
            # refuse it.
            dctx = pyzstd.ZstdDecompressor()
            plaintext = dctx.decompress(compressed, max_length=self.size)
            if not dctx.eof:
                raise ValueError(
                    f"Blob {self.id} decompresses past recorded size "
                    f"of {self.size} bytes — possible compression bomb"
                )
        else:
            raise ValueError(f"Unsupported compression type: {self.compression}")

        if settings.MESSAGES_BLOBS_VERIFY_HASH:
            if hashlib.sha256(plaintext).digest() != sha256_bytes:
                raise ValueError(
                    f"Blob {self.id} content hash mismatch (corruption or substitution)"
                )

        return plaintext


class Attachment(BaseModel):
    """Attachment row — bridges a draft Message to a Blob during composition.

    Lifecycle: draft-only. A row exists for the period a Message is
    a draft; once the draft is sent the attachment content is
    embedded in the outgoing MIME blob and the row is deleted.
    Inbound and sent messages serialize their attachments by parsing
    the MIME on demand (see ``DraftMessageSerializer.get_attachments``)
    — they don't carry Attachment rows.

    Strict per-message ownership: the ``message`` FK with
    ``on_delete=CASCADE`` means each Attachment belongs to exactly
    one draft. Deleting a Message deletes its Attachments; each
    Attachment's ``post_delete`` signal then schedules its blob_id
    for the GC sweep.

    Why the row exists at all (rather than denormalising into
    Message): it's the JMAP-protocol bridge between the
    upload-then-attach client flow and the eventual MIME blob, and
    it carries the per-draft ``name`` / optional inline ``cid``
    that are only known at attach time and can differ between two
    drafts sharing the same blob content.
    """

    name = models.CharField(
        "file name",
        max_length=255,
        help_text="Original filename of the attachment",
    )

    blob = models.ForeignKey(
        "Blob",
        # PROTECT, not CASCADE: the GC sweep is the only authorised
        # way to delete a Blob, and it always clears references first
        # under select_for_update + per-sha advisory lock. PROTECT
        # turns any code path that tries to delete a Blob with live
        # attachments into an immediate, loud failure rather than a
        # silent CASCADE that wipes out the customer's attachment
        # row. Combined with select_for_update in ``_gc_one_blob``
        # this gives two independent layers of safety against the
        # is_referenced/delete TOCTOU window.
        on_delete=models.PROTECT,
        related_name="attachments",
        help_text="Reference to the blob containing the attachment data",
    )

    mailbox = models.ForeignKey(
        "Mailbox",
        on_delete=models.CASCADE,
        related_name="attachments",
        help_text="Mailbox that owns this attachment",
    )

    message = models.ForeignKey(
        "Message",
        # CASCADE: an Attachment row exists only for the lifetime of
        # its draft Message. When the Message is deleted, the
        # Attachment is deleted; the post_delete signal then
        # schedules its blob_id for the GC sweep. See the model
        # docstring for the design rationale.
        on_delete=models.CASCADE,
        related_name="attachments",
        help_text="The draft Message this attachment belongs to",
    )

    cid = models.CharField(
        "content ID",
        max_length=255,
        blank=True,
        null=True,
        help_text="Content-ID for inline images",
    )

    class Meta:
        db_table = "messages_attachment"
        verbose_name = "attachment"
        verbose_name_plural = "attachments"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.name} ({self.blob.size} bytes)"

    @property
    def content_type(self):
        """Return the content type of the associated blob."""
        return self.blob.content_type

    @property
    def size(self) -> int:
        """Return the size of the associated blob."""
        return self.blob.size

    @property
    def sha256(self):
        """Return the SHA-256 hash of the associated blob."""
        return self.blob.sha256


# How long an upload reservation stays valid before the GC sweep is
# allowed to consider the blob orphan-able. 1h is the JMAP-style
# "compose, attach, send" window.
UPLOAD_RESERVATION_TTL = timedelta(hours=1)


class MailboxBlob(BaseModel):
    """Marks a Blob as freshly uploaded by a Mailbox, pending attach.

    The JMAP two-step protocol returns a ``blob_id`` to the client and
    only later receives an "attach" call referencing it. Between those
    two HTTP calls the Blob has no FK reference yet — we hold a
    ``MailboxBlob`` row to:

    1. Keep the GC from collecting the Blob (its FK is PROTECT, and
       the row is included in ``Blob.objects.is_referenced`` while
       ``expires_at > now()``).
    2. Prove provenance to the attach-by-id authz check
       (``_get_or_create_attachment_from_blob``): only the mailbox
       that uploaded the blob may attach it before any other FK
       reference exists.
    3. Authorise the upload-window download
       (``BlobManager.user_can_access``): the same mailbox may also
       fetch the bytes back during the window.

    ``expires_at`` is set explicitly per-row (default
    ``now() + UPLOAD_RESERVATION_TTL``) so individual rows can be
    extended (e.g. long-running drafts) or shortened. After
    ``expires_at`` passes, the row stops counting as a reference;
    the GC sweep then deletes both the row and the blob in the same
    atomic block (under the per-sha advisory lock).
    """

    blob = models.ForeignKey(
        "Blob",
        # PROTECT, like every other Blob FK: the GC sweep is the only
        # authorised deleter and clears MailboxBlob rows first under
        # ``select_for_update`` + per-sha advisory lock. Combined with
        # the ``expires_at`` filter in ``is_referenced``, this keeps
        # active uploads safe but lets stale ones be reaped.
        on_delete=models.PROTECT,
        related_name="mailbox_uploads",
        help_text="The blob whose upload reservation this row holds.",
    )
    mailbox = models.ForeignKey(
        "Mailbox",
        on_delete=models.CASCADE,
        related_name="blob_uploads",
        help_text="The mailbox that uploaded the blob.",
    )
    expires_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the reservation stops protecting the blob from GC. Null or past = stale.",
    )

    class Meta:
        db_table = "messages_mailboxblob"
        verbose_name = "mailbox blob"
        verbose_name_plural = "mailbox blobs"
        # One reservation per (blob, mailbox). A re-upload of the same
        # content by the same mailbox should refresh ``expires_at``,
        # not duplicate the row.
        unique_together = [("blob", "mailbox")]
        indexes = [
            # Hot-path filter: ``expires_at > now()`` for is_referenced
            # / user_can_access checks; ``expires_at <= now()`` for the
            # GC stale-row sweep. The single index serves both.
            models.Index(fields=["expires_at"], name="mailboxblob_expires_idx"),
        ]

    def __str__(self):
        return f"MailboxBlob({self.blob_id} for {self.mailbox_id})"


class MailDomainAccess(BaseModel):
    """Mail domain access model to store mail domain access information for a user."""

    maildomain = models.ForeignKey(
        "MailDomain", on_delete=models.CASCADE, related_name="accesses"
    )
    user = models.ForeignKey(
        "User", on_delete=models.CASCADE, related_name="maildomain_accesses"
    )
    role = models.SmallIntegerField(
        "role",
        choices=MailDomainAccessRoleChoices.choices,
        default=MailDomainAccessRoleChoices.ADMIN,
    )

    class Meta:
        db_table = "messages_maildomainaccess"
        verbose_name = "mail domain access"
        verbose_name_plural = "mail domain accesses"
        unique_together = ("maildomain", "user")

    def __str__(self):
        return f"Access to {self.maildomain} for {self.user} with {self.role} role"


class DKIMKey(BaseModel):
    """DKIM Key model to store DKIM signing keys with encrypted private key storage."""

    selector = models.CharField(
        "selector",
        max_length=255,
        help_text="DKIM selector (e.g., 'default', 'mail')",
    )

    private_key = EncryptedTextField(
        "private key",
        help_text="DKIM private key in PEM format (encrypted)",
    )

    public_key = models.TextField(
        "public key",
        help_text="DKIM public key for DNS record generation",
    )

    algorithm = models.SmallIntegerField(
        "algorithm",
        choices=DKIMAlgorithmChoices.choices,
        default=DKIMAlgorithmChoices.RSA,
        help_text="DKIM signing algorithm",
    )

    key_size = models.PositiveIntegerField(
        "key size",
        help_text="Key size in bits (e.g., 2048, 4096 for RSA)",
    )

    is_active = models.BooleanField(
        "is active",
        default=True,
        help_text="Whether this DKIM key is active and should be used for signing",
    )

    domain = models.ForeignKey(
        "MailDomain",
        on_delete=models.CASCADE,
        related_name="dkim_keys",
        help_text="Domain that owns this DKIM key",
    )

    class Meta:
        db_table = "messages_dkimkey"
        verbose_name = "DKIM key"
        verbose_name_plural = "DKIM keys"
        ordering = ["-created_at"]  # Most recent first for picking latest active key

    def __str__(self):
        return f"DKIM Key {self.selector} ({self.algorithm}) - {self.domain}"

    def get_private_key_bytes(self) -> bytes:
        """Get the private key as bytes."""
        return self.private_key.encode("utf-8")

    def get_dns_record_value(self) -> str:
        """Get the DNS TXT record value for this DKIM key."""
        algorithm_enum = DKIMAlgorithmChoices(self.algorithm)
        return f"v=DKIM1; k={algorithm_enum.label}; p={self.public_key}"


# Names of the zoneinfo directory that browsers do not know: the frontend
# reads them as UTC, and "localtime" depends on the server.
_AUTOREPLY_TZ_UNKNOWN_TO_BROWSERS = frozenset({"localtime", "Factory"})


def _autoreply_tz(metadata: dict) -> ZoneInfo:
    """The autoreply's timezone, UTC when absent or invalid."""
    name = metadata.get("timezone")
    if isinstance(name, str) and name in _AUTOREPLY_TZ_UNKNOWN_TO_BROWSERS:
        return ZoneInfo("UTC")
    try:
        return ZoneInfo(name or "UTC")
    except (KeyError, ValueError, TypeError, OSError):
        return ZoneInfo("UTC")


def _autoreply_range_utc(start_at, end_at, tz: ZoneInfo) -> tuple[dt, dt]:
    """Parse a date_range autoreply's bounds as UTC instants.

    Naive bounds are read in ``tz``. Compared in UTC: two datetimes sharing a
    ZoneInfo compare by wall clock, ignoring ``fold``, which is wrong in the
    hour repeated when DST ends. Raises ValueError, TypeError or OverflowError.
    """
    bounds = []
    for value in (start_at, end_at):
        parsed = dt.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=tz)
        bounds.append(parsed.astimezone(dt_timezone.utc))
    return bounds[0], bounds[1]


class MessageTemplate(BaseModel):
    """Message template model to store reusable message templates and signatures."""

    name = models.CharField(
        "name",
        max_length=255,
        help_text=(
            "Name of the template (e.g., 'Standard Reply', 'Out of Office', 'Work Signature')"
        ),
    )

    blob = models.ForeignKey(
        "Blob",
        # PROTECT, not SET_NULL: a template's body silently turning
        # into NULL is indistinguishable from an operator who never
        # set one, and the GC sweep should never be able to wipe a
        # template's body — references are always cleared first
        # (e.g. via ``schedule_for_gc(old_blob_id)`` after the FK is
        # repointed in the serializer's ``update``). PROTECT makes
        # any future regression a loud error rather than data loss.
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="message_templates",
        help_text=(
            "Reference to the blob containing template content as JSON: {html: str, text: str, raw: any}"
        ),
    )

    type = models.SmallIntegerField(
        "type",
        choices=MessageTemplateTypeChoices.choices,
        default=MessageTemplateTypeChoices.MESSAGE,
        help_text="Type of template (message, signature, autoreply)",
    )

    is_active = models.BooleanField(
        "is active",
        default=True,
        help_text="Whether this template is available for use",
    )

    maildomain = models.ForeignKey(
        "MailDomain",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="message_templates",
        help_text="Mail domain that can use this template",
    )

    mailbox = models.ForeignKey(
        "Mailbox",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="message_templates",
        help_text="Mailbox that can use this template",
    )

    is_forced = models.BooleanField(
        "is forced",
        default=False,
        help_text=(
            "Whether this template is forced; no other template of the same type can be used in the same scope"
        ),
    )

    is_default = models.BooleanField(
        "is default",
        default=False,
        help_text=(
            "Whether this template is the default; it will be automatically loaded when composing a new message"
        ),
    )

    metadata = models.JSONField(
        default=dict,
        blank=True,
        help_text="Extra configuration (used for autoreply schedule, etc.)",
    )

    signature = models.ForeignKey(
        "MessageTemplate",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="signed_templates",
        help_text="Signature template to append when sending (only for autoreply type)",
    )

    class Meta:
        db_table = "messages_messagetemplate"
        verbose_name = "message template"
        verbose_name_plural = "message templates"
        ordering = ["-created_at"]
        constraints = [
            models.CheckConstraint(
                check=(
                    models.Q(mailbox__isnull=False) | models.Q(maildomain__isnull=False)
                ),
                name="messagetemplate_has_owner",
            ),
            models.UniqueConstraint(
                fields=("mailbox", "type"),
                condition=models.Q(is_forced=True),
                name="uniq_forced_template_mailbox_type",
            ),
            models.UniqueConstraint(
                fields=("maildomain", "type"),
                condition=models.Q(is_forced=True),
                name="uniq_forced_template_maildomain_type",
            ),
            models.UniqueConstraint(
                fields=("mailbox", "type"),
                condition=models.Q(is_default=True),
                name="uniq_default_template_mailbox_type",
            ),
            models.UniqueConstraint(
                fields=("maildomain", "type"),
                condition=models.Q(is_default=True),
                name="uniq_default_template_maildomain_type",
            ),
            models.UniqueConstraint(
                fields=("mailbox",),
                condition=models.Q(
                    type=MessageTemplateTypeChoices.AUTOREPLY.value, is_active=True
                ),
                name="uniq_active_autoreply_per_mailbox",
            ),
        ]
        indexes = [
            models.Index(fields=("mailbox", "type", "is_active")),
            models.Index(fields=("maildomain", "type", "is_active")),
            models.Index(fields=("mailbox", "type", "is_default")),
            models.Index(fields=("maildomain", "type", "is_default")),
        ]

    def __str__(self):
        return f"{self.name} ({self.get_type_display()})"

    def save(self, *args, **kwargs):
        """If the template is forced or default, unset other templates of the same type
        in the same scope (mailbox or maildomain).
        Only one forced/default template is allowed per type and scope."""
        # Invalidate cached parsed content so it's re-read from the new blob
        self.__dict__.pop("_parsed_content", None)

        with transaction.atomic():
            # Handle is_forced: only one forced template per type and scope
            if self.is_forced:
                qs = (
                    MessageTemplate.objects.select_for_update()
                    .filter(type=self.type, is_forced=True)
                    .exclude(id=self.id)
                )
                if self.mailbox_id:
                    qs = qs.filter(mailbox_id=self.mailbox_id)
                elif self.maildomain_id:
                    qs = qs.filter(maildomain_id=self.maildomain_id)
                qs.update(is_forced=False)

            # Handle autoreply: only one active autoreply per mailbox
            if (
                self.type == MessageTemplateTypeChoices.AUTOREPLY
                and self.is_active
                and self.mailbox_id
            ):
                MessageTemplate.objects.select_for_update().filter(
                    type=MessageTemplateTypeChoices.AUTOREPLY,
                    is_active=True,
                    mailbox_id=self.mailbox_id,
                ).exclude(id=self.id).update(is_active=False)

            # Handle is_default: only one default template per type and scope
            if self.is_default:
                qs = (
                    MessageTemplate.objects.select_for_update()
                    .filter(type=self.type, is_default=True)
                    .exclude(id=self.id)
                )
                if self.mailbox_id:
                    qs = qs.filter(mailbox_id=self.mailbox_id)
                elif self.maildomain_id:
                    qs = qs.filter(maildomain_id=self.maildomain_id)
                qs.update(is_default=False)

            super().save(*args, **kwargs)

    def clean(self):
        if not self.mailbox and not self.maildomain:
            raise ValidationError(
                {"__all__": "MessageTemplate must have a mailbox or maildomain"}
            )
        # it's not possible to link a template to both a mailbox and a maildomain
        if self.mailbox and self.maildomain:
            raise ValidationError(
                {"__all__": "Mailbox and maildomain cannot be linked together"}
            )
        # if user deactivates a template, it should no longer be forced or default
        if not self.is_active:
            self.is_forced = False
            self.is_default = False
        # Autoreply-specific validations
        if self.type == MessageTemplateTypeChoices.AUTOREPLY:
            if not self.mailbox:
                raise ValidationError(
                    {"__all__": "Autoreply templates must be scoped to a mailbox."}
                )
            if self.is_forced or self.is_default:
                raise ValidationError(
                    {"__all__": "Autoreply templates cannot be forced or default."}
                )
            self.validate_autoreply_metadata()
        super().clean()

    def validate_autoreply_metadata(self):
        """Validate autoreply metadata schema."""
        metadata = self.metadata or {}
        schedule_type = metadata.get("schedule_type")
        if not schedule_type:
            raise ValidationError(
                {"metadata": "Autoreply metadata must include 'schedule_type'."}
            )
        if schedule_type not in ("always", "date_range", "recurring_weekly"):
            raise ValidationError(
                {
                    "metadata": "schedule_type must be 'always', 'date_range', or 'recurring_weekly'."
                }
            )
        if schedule_type == "date_range":
            start_at = metadata.get("start_at")
            end_at = metadata.get("end_at")
            if not start_at or not end_at:
                raise ValidationError(
                    {
                        "metadata": "date_range schedule requires 'start_at' and 'end_at'."
                    }
                )
            try:
                start, end = _autoreply_range_utc(
                    start_at, end_at, _autoreply_tz(metadata)
                )
            except (ValueError, TypeError, OverflowError) as exc:
                raise ValidationError(
                    {
                        "metadata": "start_at and end_at must be valid ISO datetime strings."
                    }
                ) from exc
            if start >= end:
                raise ValidationError({"metadata": "start_at must be before end_at."})
        if schedule_type == "recurring_weekly":
            intervals = metadata.get("intervals")
            if not intervals or not isinstance(intervals, list):
                raise ValidationError(
                    {
                        "metadata": "recurring_weekly schedule requires 'intervals' as a list."
                    }
                )
            # Hours 00-23: Python reads "24:00" as 00:00, which would turn
            # "09:00 → 24:00" into a span across the whole week.
            time_re = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
            for interval in intervals:
                if not isinstance(interval, dict):
                    raise ValidationError(
                        {"metadata": "Each interval must be an object."}
                    )
                for key in ("start_day", "start_time", "end_day", "end_time"):
                    if key not in interval:
                        raise ValidationError(
                            {"metadata": f"Each interval must have '{key}'."}
                        )
                for day_key in ("start_day", "end_day"):
                    if not isinstance(interval[day_key], int) or not (
                        1 <= interval[day_key] <= 7
                    ):
                        raise ValidationError(
                            {
                                "metadata": f"'{day_key}' must be an integer between 1 and 7."
                            }
                        )
                for time_key in ("start_time", "end_time"):
                    val = interval[time_key]
                    if not isinstance(val, str) or not time_re.match(val):
                        raise ValidationError(
                            {"metadata": f"'{time_key}' must be a valid HH:MM string."}
                        )
                    try:
                        time.fromisoformat(val)
                    except ValueError as error:
                        raise ValidationError(
                            {"metadata": f"'{time_key}' must be a valid HH:MM string."}
                        ) from error
        # Validate timezone if provided
        # Absent, null or "": UTC (see _autoreply_tz). Anything else must be
        # a zone name.
        tz_name = metadata.get("timezone")
        # A name from the system's time zone list: ZoneInfo also opens other
        # files of the zoneinfo directory ("posixrules"), and raises OSError
        # on a name too long for a path.
        if tz_name not in (None, "") and (
            not isinstance(tz_name, str)
            or tz_name not in available_timezones()
            or tz_name in _AUTOREPLY_TZ_UNKNOWN_TO_BROWSERS
        ):
            raise ValidationError({"metadata": f"Invalid timezone: {tz_name}"})

    def is_active_autoreply(self, now=None):
        """Check if this template is an active autoreply based on schedule.

        Returns True if this template is active, is of type AUTOREPLY,
        and the current time falls within the configured schedule.
        """
        if not self.is_active:
            return False
        if self.type != MessageTemplateTypeChoices.AUTOREPLY:
            return False

        metadata = self.metadata or {}
        schedule_type = metadata.get("schedule_type", "always")

        if schedule_type == "always":
            return True

        tz = _autoreply_tz(metadata)

        if now is None:
            now = timezone.now()
        local_now = now.astimezone(tz)

        if schedule_type == "date_range":
            start_at = metadata.get("start_at")
            end_at = metadata.get("end_at")
            if not start_at or not end_at:
                return False
            try:
                start, end = _autoreply_range_utc(start_at, end_at, tz)
            except (ValueError, TypeError, OverflowError):
                return False
            return start <= now.astimezone(dt_timezone.utc) <= end

        if schedule_type == "recurring_weekly":
            intervals = metadata.get("intervals", [])
            current_day = local_now.isoweekday()
            current_time = local_now.time()
            current = (current_day, current_time)

            for interval in intervals:
                try:
                    sd = interval["start_day"]
                    ed = interval["end_day"]
                    # Stored before validation refused it, "24:00" is the end
                    # of the day, not its 00:00: a start then begins with the
                    # next day, an end ends with this one.
                    if interval["start_time"] == "24:00":
                        sd, st = sd % 7 + 1, time.min
                    else:
                        st = time.fromisoformat(interval["start_time"])
                    et = (
                        time.max
                        if interval["end_time"] == "24:00"
                        else time.fromisoformat(interval["end_time"])
                    )
                except (KeyError, ValueError, TypeError):
                    continue
                start = (sd, st)
                end = (ed, et)
                if start <= end:
                    # Same-week span (e.g., Mon 09:00 → Fri 17:00)
                    if start <= current <= end:
                        return True
                # Cross-week span (e.g., Fri 18:00 → Mon 08:00)
                elif current >= start or current <= end:
                    return True
            return False

        return False

    @cached_property
    def _parsed_content(self):
        """Decompress and parse the blob content once."""
        if not self.blob:
            return {}
        try:
            return json.loads(self.blob.get_content().decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
            logger.warning(
                "Failed to parse blob content for MessageTemplate %s: %s",
                self.id,
                exc,
            )
            return {}

    @property
    def html_body(self):
        """Get HTML body from content blob."""
        return self._parsed_content.get("html", "")

    @property
    def text_body(self):
        """Get text body from content blob."""
        return self._parsed_content.get("text", "")

    @property
    def raw_body(self):
        """Get raw body from content blob."""
        raw_body = self._parsed_content.get("raw")
        return json.dumps(raw_body, separators=(",", ":")) if raw_body else None

    @staticmethod
    def resolve_placeholder_values(mailbox=None, user=None, message=None):
        """
        Resolve placeholder values from mailbox, user, and message context.

        Args:
            mailbox: Mailbox object — provides `name` via its contact
            user: User object — source of `user_name`, fallback for `name`,
                and source of custom attributes
            message: Message object — provides `recipient_name` from TO recipients

        Returns:
            Dictionary mapping placeholder keys to their resolved string values
        """
        context = {}
        # Prefer the mailbox contact name, but fall back to the user's
        # full name when the contact has no (or an empty) name.
        context["name"] = (
            (mailbox.contact.name if mailbox and mailbox.contact else None)
            or (getattr(user, "full_name", None) if user else None)
            or ""
        )
        context["user_name"] = (getattr(user, "full_name", None) or "") if user else ""
        schema = settings.SCHEMA_CUSTOM_ATTRIBUTES_USER
        schema_properties = schema.get("properties", {})

        if user:
            for field_key in schema_properties.keys():
                context[field_key] = user.custom_attributes.get(field_key) or ""

        if message:
            to_recipients = message.recipients.filter(
                type=MessageRecipientTypeChoices.TO
            ).select_related("contact")
            context["recipient_name"] = ", ".join(
                recipient.contact.name
                for recipient in to_recipients
                if recipient.contact.name
            )

        return context

    def render_template(
        self,
        mailbox: Mailbox = None,
        user: User = None,
        message: Message = None,
    ) -> Dict[str, str]:
        """
        Render the template with the given context.

        Args:
            mailbox: Mailbox object
            user: User object
            message: Message object

        Returns:
            Dictionary with 'html_body' and 'text_body' keys containing rendered content
        """
        resolved = self.resolve_placeholder_values(
            mailbox=mailbox, user=user, message=message
        )

        rendered_html_body = self.html_body
        rendered_text_body = self.text_body

        # Simple placeholder substitution
        for key, value in resolved.items():
            placeholder = f"{{{key}}}"
            rendered_html_body = rendered_html_body.replace(
                placeholder, escape(str(value))
            )
            rendered_text_body = rendered_text_body.replace(placeholder, str(value))

        return {
            "html_body": rendered_html_body,
            "text_body": rendered_text_body,
        }


class SiteConfiguration(BaseModel):
    """Site-wide settings editable from the Django admin, extending the
    ``django.contrib.sites`` Site served by this deployment (``SITE_ID``)."""

    site = models.OneToOneField(
        Site,
        on_delete=models.CASCADE,
        related_name="configuration",
        verbose_name="site",
    )
    service_message_enabled = models.BooleanField(
        "service message enabled",
        default=False,
        help_text="Display the service message in a banner on top of the app.",
    )
    service_message_variant = models.CharField(
        "service message variant",
        max_length=16,
        choices=ServiceMessageVariantChoices.choices,
        default=ServiceMessageVariantChoices.BRAND,
    )
    service_message = models.JSONField(
        "service message",
        default=dict,
        blank=True,
        help_text=(
            "Message per language code, e.g. "
            '{"en-us": "Maintenance tonight", "fr-fr": "Maintenance ce soir"}.'
        ),
    )
    service_message_link_url = models.URLField(
        "service message link URL",
        blank=True,
        help_text="Optional link displayed as a call to action in the banner.",
    )
    service_message_link_label = models.JSONField(
        "service message link label",
        default=dict,
        blank=True,
        help_text='Link label per language code, e.g. {"en-us": "Learn more"}.',
    )
    service_message_starts_at = models.DateTimeField(
        "service message start",
        null=True,
        blank=True,
        help_text="In server time. Leave empty to display it as soon as it is enabled.",
    )
    service_message_ends_at = models.DateTimeField(
        "service message end",
        null=True,
        blank=True,
        help_text="In server time. Leave empty to display it until it is disabled.",
    )
    service_message_dismissible = models.BooleanField(
        "service message dismissible",
        default=True,
        help_text=(
            "Users can close the banner, it then stays closed in their browser "
            "until the message changes."
        ),
    )
    service_message_revision = models.UUIDField(
        "service message revision",
        default=uuid.uuid4,
        editable=False,
        help_text="Renewed when the service message changes.",
    )

    # Changing one of these publishes a new revision, displayed again to the
    # users who closed the previous one. The end date is left out so that
    # extending a message does not bring it back.
    SERVICE_MESSAGE_REVISION_FIELDS = (
        "service_message_enabled",
        "service_message_variant",
        "service_message",
        "service_message_link_url",
        "service_message_link_label",
        "service_message_starts_at",
    )

    class Meta:
        db_table = "messages_site_configuration"
        verbose_name = "site configuration"
        verbose_name_plural = "site configurations"

    def __str__(self):
        return f"Configuration of {self.site}"

    def save(self, *args, **kwargs):
        """Renew the service message revision when the message changes."""
        if not self._state.adding:
            previous = (
                SiteConfiguration.objects.filter(pk=self.pk)
                .values(*self.SERVICE_MESSAGE_REVISION_FIELDS)
                .first()
            )
            if previous and any(
                previous[name] != getattr(self, name)
                for name in self.SERVICE_MESSAGE_REVISION_FIELDS
            ):
                self.service_message_revision = uuid.uuid4()
        super().save(*args, **kwargs)

    def clean(self):
        """Validate translations and the consistency of the service message."""
        super().clean()
        self._validate_translations("service_message")
        self._validate_translations("service_message_link_label")

        if self.service_message_enabled and not self._translations(
            self.service_message
        ):
            raise ValidationError(
                {"service_message": "A message is required to enable it."}
            )
        if self.service_message_link_url and not self._translations(
            self.service_message_link_label
        ):
            raise ValidationError(
                {"service_message_link_label": "A label is required for the link."}
            )
        if (
            self.service_message_starts_at
            and self.service_message_ends_at
            and self.service_message_ends_at <= self.service_message_starts_at
        ):
            raise ValidationError(
                {"service_message_ends_at": "The end must be after the start."}
            )

    def _validate_translations(self, field):
        """Ensure ``field`` maps languages from ``settings.LANGUAGES`` to text."""
        validate_json_schema(
            getattr(self, field),
            {
                "type": "object",
                "propertyNames": {"enum": [code for code, _ in settings.LANGUAGES]},
                "additionalProperties": {"type": "string"},
            },
            field=field,
        )

    @staticmethod
    def _translations(value):
        """Drop blank translations so the frontend can fall back on another
        language."""
        return {
            language: text.strip() for language, text in value.items() if text.strip()
        }

    def get_service_message(self, now=None):
        """Return the service message exposed to the frontend, or None when it
        is disabled or over.

        An upcoming message is returned with its dates: the frontend fetches
        the configuration once per page load, so it displays the message
        within its dates itself, including in pages opened before the start.
        """
        now = now or timezone.now()
        if not self.service_message_enabled or (
            self.service_message_ends_at and self.service_message_ends_at <= now
        ):
            return None

        service_message = {
            "id": str(self.service_message_revision),
            "variant": self.service_message_variant,
            "message": self._translations(self.service_message),
            "is_dismissible": self.service_message_dismissible,
        }
        if self.service_message_starts_at:
            service_message["starts_at"] = self.service_message_starts_at
        if self.service_message_ends_at:
            service_message["ends_at"] = self.service_message_ends_at
        if self.service_message_link_url:
            service_message["link"] = {
                "url": self.service_message_link_url,
                "label": self._translations(self.service_message_link_label),
            }
        return service_message
