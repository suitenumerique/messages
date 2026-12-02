"""Test suite of AdminMailDomainMailboxViewSet."""
# pylint: disable=unused-argument, too-many-lines

import uuid
from datetime import datetime, timezone
from unittest.mock import patch

from django.test import override_settings
from django.urls import reverse

import pytest
from rest_framework import status

from core import factories, models
from core.enums import MailboxRoleChoices, MailDomainAccessRoleChoices

pytestmark = pytest.mark.django_db


@pytest.fixture(name="domain_admin_user")
def fixture_domain_admin_user():
    """Create a user for domain administration testing."""
    return factories.UserFactory()


@pytest.fixture(name="other_user")
def fixture_other_user():
    """Create another user without admin privileges."""
    return factories.UserFactory()


@pytest.fixture(name="mail_domain1")
def fixture_mail_domain1():
    """Create the first mail domain for testing."""
    return factories.MailDomainFactory(name="admin-domain1.com", identity_sync=True)


@pytest.fixture(name="mail_domain2")
def fixture_mail_domain2():
    """Create the second mail domain for testing."""
    return factories.MailDomainFactory(name="admin-domain2.com")


@pytest.fixture(name="unmanaged_domain")
def fixture_unmanaged_domain():
    """Create a mail domain that has no admin access set up."""
    return factories.MailDomainFactory(name="unmanaged-domain.com")


@pytest.fixture(name="domain_admin_access1")
def fixture_domain_admin_access1(domain_admin_user, mail_domain1):
    """Create admin access for domain_admin_user to mail_domain1."""
    return factories.MailDomainAccessFactory(
        user=domain_admin_user,
        maildomain=mail_domain1,
        role=MailDomainAccessRoleChoices.ADMIN,
    )


@pytest.fixture(name="domain_admin_access2")
def fixture_domain_admin_access2(domain_admin_user, mail_domain2):
    """Create admin access for domain_admin_user to mail_domain2."""
    return factories.MailDomainAccessFactory(
        user=domain_admin_user,
        maildomain=mail_domain2,
        role=MailDomainAccessRoleChoices.ADMIN,
    )


@pytest.fixture(name="mailbox1_domain1")
def fixture_mailbox1_domain1(mail_domain1):
    """Create the first mailbox (personal) in mail_domain1."""
    return factories.MailboxFactory(
        domain=mail_domain1,
        local_part="box1",
        is_identity=True,
        contact=factories.ContactFactory(
            email=f"box1@{mail_domain1.name}", name="Box 1"
        ),
        users_admin=[factories.UserFactory(email=f"box1@{mail_domain1.name}")],
    )


@pytest.fixture(name="mailbox2_domain1")
def fixture_mailbox2_domain1(mail_domain1):
    """Create the second mailbox (shared) in mail_domain1."""
    return factories.MailboxFactory(
        domain=mail_domain1,
        local_part="box2",
        is_identity=False,
        contact=factories.ContactFactory(
            email=f"box2@{mail_domain1.name}", name="Box 2"
        ),
    )


@pytest.fixture(name="mailbox1_domain2")
def fixture_mailbox1_domain2(mail_domain2):
    """Create a mailbox in mail_domain2."""
    return factories.MailboxFactory(
        domain=mail_domain2,
        local_part="boxA",
        contact=factories.ContactFactory(
            email=f"boxA@{mail_domain2.name}", name="Box A"
        ),
    )


@pytest.fixture(name="user_for_access1")
def fixture_user_for_access1():
    """Create a user for mailbox access testing."""
    return factories.UserFactory(email="access.user1@example.com")


@pytest.fixture(name="user_for_access2")
def fixture_user_for_access2():
    """Create another user for mailbox access testing."""
    return factories.UserFactory(email="access.user2@example.com")


@pytest.fixture(name="access_mailbox1_user1")
def fixture_access_mailbox1_user1(mailbox1_domain1, user_for_access1):
    """Create EDITOR access for user_for_access1 to mailbox1_domain1."""
    return factories.MailboxAccessFactory(
        mailbox=mailbox1_domain1, user=user_for_access1, role=MailboxRoleChoices.EDITOR
    )


@pytest.fixture(name="access_mailbox1_user2")
def fixture_access_mailbox1_user2(mailbox1_domain1, user_for_access2):
    """Create VIEWER access for user_for_access2 to mailbox1_domain1."""
    return factories.MailboxAccessFactory(
        mailbox=mailbox1_domain1, user=user_for_access2, role=MailboxRoleChoices.VIEWER
    )


# pylint: disable=too-many-public-methods
class TestAdminMailDomainMailboxViewSet:
    """Tests for the AdminMailDomainMailboxViewSet."""

    # Fixtures are inherited or can be passed directly to test methods
    def mailboxes_url(self, maildomain_pk):
        """Generate URL for listing mailboxes in a specific domain."""
        return reverse(
            "admin-maildomains-mailbox-list", kwargs={"maildomain_pk": maildomain_pk}
        )

    def mailbox_detail_url(self, maildomain_pk, mailbox_pk):
        """Generate URL for mailbox detail in a specific domain."""
        return reverse(
            "admin-maildomains-mailbox-detail",
            kwargs={"maildomain_pk": maildomain_pk, "pk": mailbox_pk},
        )

    def reset_password_url(self, maildomain_pk, mailbox_pk):
        """Generate URL for reset-password action on a mailbox in a specific domain."""
        return reverse(
            "admin-maildomains-mailbox-reset-password",
            kwargs={"maildomain_pk": maildomain_pk, "pk": mailbox_pk},
        )

    def mandatory_totp_url(self, maildomain_pk, mailbox_pk):
        """Generate URL for set-mandatory-totp action on a mailbox in a specific domain."""
        return reverse(
            "admin-maildomains-mailbox-set-mandatory-totp",
            kwargs={"maildomain_pk": maildomain_pk, "pk": mailbox_pk},
        )

    def reset_totp_url(self, maildomain_pk, mailbox_pk):
        """Generate URL for reset-totp action on a mailbox in a specific domain."""
        return reverse(
            "admin-maildomains-mailbox-reset-totp",
            kwargs={"maildomain_pk": maildomain_pk, "pk": mailbox_pk},
        )

    def export_url(self, maildomain_pk, mailbox_pk):
        """Generate URL for the export action on a mailbox in a specific domain."""
        return reverse(
            "admin-maildomains-mailbox-export",
            kwargs={"maildomain_pk": maildomain_pk, "pk": mailbox_pk},
        )

    # pylint: disable=too-many-arguments
    def test_admin_maildomains_mailbox_list_for_domain_success(
        self,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
        mailbox1_domain1,
        mailbox2_domain1,
        access_mailbox1_user1,
        access_mailbox1_user2,
        user_for_access1,
        user_for_access2,
    ):
        """Test that a domain admin can list mailboxes in a domain they administer."""
        api_client.force_authenticate(user=domain_admin_user)
        url = self.mailboxes_url(mail_domain1.pk)
        response = api_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        assert response.data["count"] == 2
        results = response.data["results"]

        # Find data for mailbox1_domain1 for detailed check
        mb1_data = next(
            (item for item in results if item["id"] == str(mailbox1_domain1.pk)), None
        )
        assert mb1_data is not None
        assert mb1_data["local_part"] == mailbox1_domain1.local_part
        assert mb1_data["domain_name"] == mail_domain1.name
        assert len(mb1_data["accesses"]) == 3

        user1_access_data = next(
            (
                acc
                for acc in mb1_data["accesses"]
                if acc["user"]["id"] == str(user_for_access1.pk)
            ),
            None,
        )
        assert user1_access_data is not None
        assert user1_access_data["role"] == "editor"
        assert user1_access_data["user"]["email"] == user_for_access1.email

        user2_access_data = next(
            (
                acc
                for acc in mb1_data["accesses"]
                if acc["user"]["id"] == str(user_for_access2.pk)
            ),
            None,
        )
        assert user2_access_data is not None
        assert user2_access_data["role"] == "viewer"

        # Check that mailbox2_domain1 is also present
        mb2_data = next(
            (item for item in results if item["id"] == str(mailbox2_domain1.pk)), None
        )
        assert mb2_data is not None
        assert (
            len(mb2_data["accesses"]) == 0
        )  # No accesses created for mailbox2 in this test

    def test_admin_maildomains_mailbox_list_for_domain_forbidden_not_admin(
        self, api_client, other_user, mail_domain1
    ):
        """Test that users without domain admin access cannot list mailboxes."""
        api_client.force_authenticate(user=other_user)
        url = self.mailboxes_url(mail_domain1.pk)
        response = api_client.get(url)
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_admin_maildomains_mailbox_list_for_domain_unauthenticated(
        self, api_client, mail_domain1
    ):
        """Test that unauthenticated requests to list mailboxes are rejected."""
        url = self.mailboxes_url(mail_domain1.pk)
        response = api_client.get(url)
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_admin_maildomains_mailbox_list_default_alphabetical_order(
        self,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
    ):
        """Mailboxes are returned ordered alphabetically by local_part."""
        for local_part in ("zeta", "alpha", "mango", "beta"):
            factories.MailboxFactory(domain=mail_domain1, local_part=local_part)

        api_client.force_authenticate(user=domain_admin_user)
        url = self.mailboxes_url(mail_domain1.pk)
        response = api_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        local_parts = [item["local_part"] for item in response.data["results"]]
        assert local_parts == sorted(local_parts)
        assert local_parts == ["alpha", "beta", "mango", "zeta"]

    def test_admin_maildomains_mailbox_list_search_by_local_part(
        self,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
        mail_domain2,
        domain_admin_access2,
    ):
        """`?q=` filters mailboxes by case-insensitive local_part substring,
        scoped to the requested domain."""
        factories.MailboxFactory(domain=mail_domain1, local_part="john.doe")
        factories.MailboxFactory(domain=mail_domain1, local_part="jane.doe")
        factories.MailboxFactory(domain=mail_domain1, local_part="bob")
        # Different domain: should never appear when querying mail_domain1
        factories.MailboxFactory(domain=mail_domain2, local_part="john.smith")

        api_client.force_authenticate(user=domain_admin_user)
        url = self.mailboxes_url(mail_domain1.pk)

        response = api_client.get(f"{url}?q=doe")
        assert response.status_code == status.HTTP_200_OK
        local_parts = sorted(item["local_part"] for item in response.data["results"])
        assert local_parts == ["jane.doe", "john.doe"]

        # Case-insensitive
        response = api_client.get(f"{url}?q=JOHN")
        assert response.status_code == status.HTTP_200_OK
        local_parts = [item["local_part"] for item in response.data["results"]]
        assert local_parts == ["john.doe"]

        # Whitespace-only query is treated as no filter
        response = api_client.get(f"{url}?q=   ")
        assert response.status_code == status.HTTP_200_OK
        assert response.data["count"] == 3

        # No match
        response = api_client.get(f"{url}?q=nope")
        assert response.status_code == status.HTTP_200_OK
        assert response.data["count"] == 0

    def test_admin_maildomains_mailbox_list_search_by_contact_name(
        self,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
    ):
        """`?q=` also matches against the linked contact's name."""
        mb_alice = factories.MailboxFactory(
            domain=mail_domain1,
            local_part="aaa",
            contact=factories.ContactFactory(
                email=f"aaa@{mail_domain1.name}", name="Alice Wonderland"
            ),
        )
        mb_bob = factories.MailboxFactory(
            domain=mail_domain1,
            local_part="bbb",
            contact=factories.ContactFactory(
                email=f"bbb@{mail_domain1.name}", name="Bob Builder"
            ),
        )
        factories.MailboxFactory(
            domain=mail_domain1,
            local_part="ccc",
            contact=factories.ContactFactory(
                email=f"ccc@{mail_domain1.name}", name="Charlie Chaplin"
            ),
        )

        api_client.force_authenticate(user=domain_admin_user)
        url = self.mailboxes_url(mail_domain1.pk)

        # Match by contact name (case-insensitive)
        response = api_client.get(f"{url}?q=wonderland")
        assert response.status_code == status.HTTP_200_OK
        ids = {item["id"] for item in response.data["results"]}
        assert ids == {str(mb_alice.id)}

        # Match local_part OR contact name, deduped
        response = api_client.get(
            f"{url}?q=b"
        )  # 'b' in bbb local_part AND in "Builder"/"Bob"
        assert response.status_code == status.HTTP_200_OK
        ids = [item["id"] for item in response.data["results"]]
        assert sorted(ids) == sorted({str(mb_bob.id)})

    def test_admin_maildomains_mailbox_list_search_by_address(
        self,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
    ):
        """`?q=` holding an `@` matches the whole address, while a piece of
        the domain name alone, shared by every mailbox, matches none."""
        factories.MailboxFactory(domain=mail_domain1, local_part="compta")
        factories.MailboxFactory(domain=mail_domain1, local_part="rh")

        api_client.force_authenticate(user=domain_admin_user)
        url = self.mailboxes_url(mail_domain1.pk)

        response = api_client.get(url, {"q": f"COMPTA@{mail_domain1.name}"})
        assert response.status_code == status.HTTP_200_OK
        local_parts = [item["local_part"] for item in response.data["results"]]
        assert local_parts == ["compta"]

        response = api_client.get(url, {"q": mail_domain1.name})
        assert response.status_code == status.HTTP_200_OK
        assert response.data["count"] == 0

    def test_admin_maildomains_mailbox_list_includes_last_accessed_at(
        self,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
        user_for_access1,
        user_for_access2,
    ):
        """Each mailbox payload exposes `last_accessed_at` (max accessed_at
        across its accesses), null when no access has ever been recorded."""
        mb = factories.MailboxFactory(domain=mail_domain1, local_part="mb1")
        never_accessed = factories.MailboxFactory(domain=mail_domain1, local_part="mb0")

        older = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        newer = datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)
        factories.MailboxAccessFactory(
            mailbox=mb,
            user=user_for_access1,
            role=MailboxRoleChoices.EDITOR,
            accessed_at=older,
        )
        factories.MailboxAccessFactory(
            mailbox=mb,
            user=user_for_access2,
            role=MailboxRoleChoices.VIEWER,
            accessed_at=newer,
        )

        api_client.force_authenticate(user=domain_admin_user)
        url = self.mailboxes_url(mail_domain1.pk)
        response = api_client.get(url)
        assert response.status_code == status.HTTP_200_OK

        by_id = {item["id"]: item for item in response.data["results"]}
        assert "last_accessed_at" in by_id[str(mb.id)]
        # The annotation returns the most recent access timestamp.
        assert by_id[str(mb.id)]["last_accessed_at"] == newer
        assert by_id[str(never_accessed.id)]["last_accessed_at"] is None

    # --- EXCLUDE ABILITIES Tests ---
    def test_admin_maildomains_mailbox_list_excludes_abilities_from_nested_users(
        self,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
        mailbox1_domain1,
        mailbox2_domain1,
        access_mailbox1_user1,
        access_mailbox1_user2,
        user_for_access1,
        user_for_access2,
    ):
        """Test that mailbox admin list endpoint excludes abilities from nested users."""
        api_client.force_authenticate(user=domain_admin_user)
        url = self.mailboxes_url(mail_domain1.pk)
        response = api_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        assert "results" in response.data
        assert len(response.data["results"]) == 2

        # Find mailbox1_domain1 data for detailed check
        mb1_data = next(
            (
                item
                for item in response.data["results"]
                if item["id"] == str(mailbox1_domain1.pk)
            ),
            None,
        )
        assert mb1_data is not None
        assert "accesses" in mb1_data
        assert len(mb1_data["accesses"]) == 3

        # Verify that all nested users do NOT contain abilities
        for access_data in mb1_data["accesses"]:
            assert "user" in access_data
            user_data = access_data["user"]
            assert "abilities" not in user_data
            assert "id" in user_data
            assert "email" in user_data
            assert "full_name" in user_data
            assert "custom_attributes" in user_data

        # Also check mailbox2_domain1 (should have 0 accesses)
        mb2_data = next(
            (
                item
                for item in response.data["results"]
                if item["id"] == str(mailbox2_domain1.pk)
            ),
            None,
        )
        assert mb2_data is not None
        assert "accesses" in mb2_data
        assert len(mb2_data["accesses"]) == 0

    def test_admin_maildomains_mailbox_retrieve_excludes_abilities_from_nested_users(
        self,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
        mailbox1_domain1,
        access_mailbox1_user1,
        access_mailbox1_user2,
        user_for_access1,
        user_for_access2,
    ):
        """Test that mailbox admin retrieve endpoint excludes abilities from nested users."""
        api_client.force_authenticate(user=domain_admin_user)
        url = self.mailbox_detail_url(mail_domain1.pk, mailbox1_domain1.pk)
        response = api_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        assert "accesses" in response.data
        assert len(response.data["accesses"]) == 3

        # Verify that all nested users do NOT contain abilities
        for access_data in response.data["accesses"]:
            assert "user" in access_data
            user_data = access_data["user"]
            assert "abilities" not in user_data
            assert "id" in user_data
            assert "email" in user_data
            assert "full_name" in user_data
            assert "custom_attributes" in user_data

    def test_admin_maildomains_mailbox_excludes_abilities_with_superuser(
        self,
        api_client,
        mail_domain1,
        mailbox1_domain1,
        mailbox2_domain1,
        access_mailbox1_user1,
        user_for_access1,
    ):
        """Test that mailbox admin excludes abilities even when accessed by superuser."""
        # Create a superuser and give them access to the maildomain
        superuser = factories.UserFactory(is_superuser=True, is_staff=True)

        # Give superuser access to the maildomain
        models.MailDomainAccess.objects.create(
            maildomain=mail_domain1,
            user=superuser,
            role=models.MailDomainAccessRoleChoices.ADMIN,
        )

        api_client.force_authenticate(user=superuser)

        url = self.mailboxes_url(mail_domain1.pk)
        response = api_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        assert "results" in response.data
        assert len(response.data["results"]) == 2  # Both mailboxes in the domain

        # Find mailbox1_domain1 data for detailed check
        mb1_data = next(
            (
                item
                for item in response.data["results"]
                if item["id"] == str(mailbox1_domain1.pk)
            ),
            None,
        )
        assert mb1_data is not None
        assert "accesses" in mb1_data
        assert len(mb1_data["accesses"]) == 2

        # Verify that nested users do NOT contain abilities, even for superuser
        access_data = mb1_data["accesses"][0]
        assert "user" in access_data
        user_data = access_data["user"]
        assert "abilities" not in user_data

    def test_admin_maildomains_mailbox_delete_success(
        self,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
        mailbox1_domain1,
        access_mailbox1_user1,
        access_mailbox1_user2,
    ):
        """Delete endpoint should return 204 if user is a maildomain admin."""
        api_client.force_authenticate(user=domain_admin_user)

        url = self.mailbox_detail_url(mail_domain1.pk, mailbox1_domain1.pk)
        response = api_client.delete(url)

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert models.Mailbox.objects.filter(pk=mailbox1_domain1.pk).exists() is False
        # Related accesses must be deleted by cascade
        assert (
            models.MailboxAccess.objects.filter(mailbox_id=mailbox1_domain1.pk).count()
            == 0
        )

    def test_admin_maildomains_mailbox_delete_unauthenticated(
        self, api_client, mail_domain1, mailbox1_domain1
    ):
        """Delete endpoint should return 401 if user is not authenticated."""
        url = self.mailbox_detail_url(mail_domain1.pk, mailbox1_domain1.pk)
        response = api_client.delete(url)
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_admin_maildomains_mailbox_delete_forbidden_not_admin(
        self, api_client, other_user, mail_domain1, mailbox1_domain1
    ):
        """Delete endpoint should return 403 if user is not a maildomain admin."""
        api_client.force_authenticate(user=other_user)
        url = self.mailbox_detail_url(mail_domain1.pk, mailbox1_domain1.pk)
        response = api_client.delete(url)
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_admin_maildomains_mailbox_delete_not_found_in_other_domain(
        self,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
        mail_domain2,
        mailbox1_domain2,
    ):
        """Delete endpoint should return 404 if mailbox is not in the domain."""
        api_client.force_authenticate(user=domain_admin_user)
        url = self.mailbox_detail_url(mail_domain1.pk, mailbox1_domain2.pk)
        response = api_client.delete(url)
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_admin_maildomains_mailbox_delete_not_found_unknown_mailbox(
        self, api_client, domain_admin_user, domain_admin_access1, mail_domain1
    ):
        """Delete endpoint should return 404 if mailbox does not exist."""
        api_client.force_authenticate(user=domain_admin_user)
        random_pk = uuid.uuid4()
        url = self.mailbox_detail_url(mail_domain1.pk, random_pk)
        response = api_client.delete(url)
        assert response.status_code == status.HTTP_404_NOT_FOUND

    @override_settings(
        SCHEMA_CUSTOM_ATTRIBUTES_USER={
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "$id": "https://github.com/suitenumerique/messages/schemas/custom-fields/user",
            "type": "object",
            "title": "User custom fields",
            "additionalProperties": False,
            "properties": {},
            "required": [],
        }
    )
    def test_admin_maildomains_mailbox_create_is_atomic(
        self, api_client, domain_admin_user, domain_admin_access1, mail_domain1
    ):
        """
        Test that domain admins create method is atomic.
        Once method raises an exception, no data should be persisted.
        """
        api_client.force_authenticate(user=domain_admin_user)
        url = self.mailboxes_url(mail_domain1.pk)
        data = {
            "local_part": "john.doe",
            "metadata": {
                "type": "personal",
                "custom_attributes": {"job_title": "test"},
            },
        }
        response = api_client.post(url, data=data, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == {
            "custom_attributes": [
                "Additional properties are not allowed ('job_title' was unexpected)"
            ]
        }
        assert models.Mailbox.objects.count() == 0
        assert models.User.objects.count() == 1
        assert models.Contact.objects.count() == 0
        assert models.MailboxAccess.objects.count() == 0

    @pytest.mark.parametrize("valid_local_part", ["valid", "valid-pa_rt09.xx"])
    def test_admin_maildomains_mailbox_create_success(
        self,
        valid_local_part,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
        mailbox1_domain1,
    ):
        """Test that domain admins can create mailboxes in domains they administer."""
        api_client.force_authenticate(user=domain_admin_user)
        url = self.mailboxes_url(mail_domain1.pk)
        data = {"local_part": valid_local_part}
        response = api_client.post(url, data=data)

        assert response.status_code == status.HTTP_201_CREATED
        assert response.data["local_part"] == valid_local_part
        new_mailbox = models.Mailbox.objects.get(id=response.data["id"])
        assert new_mailbox.domain == mail_domain1
        assert new_mailbox.local_part == valid_local_part

    def test_admin_maildomains_mailbox_create_duplicate_local_part(
        self,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
        mailbox1_domain1,
    ):
        """Test that creating a mailbox with a duplicate local_part fails."""
        api_client.force_authenticate(user=domain_admin_user)
        url = self.mailboxes_url(mail_domain1.pk)
        data = {"local_part": mailbox1_domain1.local_part}  # Duplicate
        response = api_client.post(url, data=data)
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        # Model unique_together should enforce this, serializer might catch it too.

    @pytest.mark.parametrize(
        "invalid_local_part",
        ["invalid@example.com", "invalid part", "invalidé", "", " "],
    )
    def test_admin_maildomains_mailbox_create_invalid_local_part(
        self,
        invalid_local_part,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
    ):
        """Test that creating a mailbox with an invalid local_part fails."""
        api_client.force_authenticate(user=domain_admin_user)
        url = self.mailboxes_url(mail_domain1.pk)
        data = {"local_part": invalid_local_part}
        response = api_client.post(url, data=data)
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "local_part" in response.data

    @override_settings(
        MESSAGES_MAILBOX_LOCALPART_DENYLIST_PERSONAL=["admin", "postmaster"]
    )
    def test_admin_maildomains_mailbox_create_personal_denied_localpart(
        self,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
    ):
        """Test that creating a personal mailbox with a denied local_part fails."""
        api_client.force_authenticate(user=domain_admin_user)
        url = self.mailboxes_url(mail_domain1.pk)
        data = {
            "local_part": "admin",
            "metadata": {
                "type": "personal",
                "first_name": "Admin",
                "last_name": "Test",
            },
        }
        response = api_client.post(url, data=data, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "local_part_denied" in response.data

    @override_settings(
        MESSAGES_MAILBOX_LOCALPART_DENYLIST_PERSONAL=["admin", "postmaster"]
    )
    def test_admin_maildomains_mailbox_create_personal_denied_localpart_not_prefix(
        self,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
    ):
        """Test that the denylist matches exact local_parts, not prefixes."""
        api_client.force_authenticate(user=domain_admin_user)
        url = self.mailboxes_url(mail_domain1.pk)
        data = {
            "local_part": "admin.test",
            "metadata": {
                "type": "personal",
                "first_name": "Admin",
                "last_name": "Test",
            },
        }
        response = api_client.post(url, data=data, format="json")
        assert response.status_code == status.HTTP_201_CREATED

    @override_settings(
        MESSAGES_MAILBOX_LOCALPART_DENYLIST_PERSONAL=["admin", "postmaster"]
    )
    def test_admin_maildomains_mailbox_create_personal_denied_prefix_case_insensitive(
        self,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
    ):
        """Test that the denylist check is case-insensitive."""
        api_client.force_authenticate(user=domain_admin_user)
        url = self.mailboxes_url(mail_domain1.pk)
        data = {
            "local_part": "POSTMASTER",
            "metadata": {
                "type": "personal",
                "first_name": "Post",
                "last_name": "Master",
            },
        }
        response = api_client.post(url, data=data, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "local_part_denied" in response.data

    @override_settings(
        MESSAGES_MAILBOX_LOCALPART_DENYLIST_PERSONAL=["admin", "postmaster"]
    )
    def test_admin_maildomains_mailbox_create_shared_denied_prefix_allowed(
        self,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
    ):
        """Test that the denylist does not apply to shared mailboxes."""
        api_client.force_authenticate(user=domain_admin_user)
        url = self.mailboxes_url(mail_domain1.pk)
        data = {
            "local_part": "admin",
            "metadata": {
                "type": "shared",
                "name": "Admin Shared",
            },
        }
        response = api_client.post(url, data=data, format="json")
        assert response.status_code == status.HTTP_201_CREATED

    @override_settings(
        MESSAGES_MAILBOX_LOCALPART_DENYLIST_PERSONAL=["admin", "postmaster"]
    )
    def test_admin_maildomains_mailbox_create_personal_allowed_prefix(
        self,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
    ):
        """Test that a personal mailbox with a non-denied prefix succeeds."""
        api_client.force_authenticate(user=domain_admin_user)
        url = self.mailboxes_url(mail_domain1.pk)
        data = {
            "local_part": "john.doe",
            "metadata": {
                "type": "personal",
                "first_name": "John",
                "last_name": "Doe",
            },
        }
        response = api_client.post(url, data=data, format="json")
        assert response.status_code == status.HTTP_201_CREATED

    @override_settings(IDENTITY_PROVIDER=None)
    def test_admin_maildomains_mailbox_create_personal_allowed_when_no_identity_sync(
        self,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
    ):
        """Creating a personal mailbox should succeed when identity_sync is disabled,
        even when no identity provider (e.g. Keycloak) is configured at all.

        This lets admins pre-create mailboxes for users who connect through a
        third-party (non-synced) identity provider. No one-time password is
        provisioned, but the mailbox and its identity user are created.
        """
        mail_domain1.identity_sync = False
        mail_domain1.save()

        api_client.force_authenticate(user=domain_admin_user)
        url = self.mailboxes_url(mail_domain1.pk)
        data = {
            "local_part": "john.doe",
            "metadata": {
                "type": "personal",
                "first_name": "John",
                "last_name": "Doe",
            },
        }
        response = api_client.post(url, data=data, format="json")
        assert response.status_code == status.HTTP_201_CREATED
        assert response.data["is_identity"] is True
        # No password is provisioned when identity sync is disabled.
        assert "one_time_password" not in response.data

        mailbox = models.Mailbox.objects.get(local_part="john.doe", domain=mail_domain1)
        assert mailbox.is_identity is True
        # No password can be provisioned without a configured identity provider.
        assert mailbox.can_reset_password is False
        # The identity user and its access were created.
        user = models.User.objects.get(email=str(mailbox))
        assert mailbox.accesses.filter(
            user=user, role=models.MailboxRoleChoices.ADMIN
        ).exists()

    def test_admin_maildomains_mailbox_create_shared_allowed_when_no_identity_sync(
        self,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
    ):
        """Creating a shared mailbox should succeed even when identity_sync is disabled."""
        mail_domain1.identity_sync = False
        mail_domain1.save()

        api_client.force_authenticate(user=domain_admin_user)
        url = self.mailboxes_url(mail_domain1.pk)
        data = {
            "local_part": "shared-box",
            "metadata": {
                "type": "shared",
                "name": "Shared Box",
            },
        }
        response = api_client.post(url, data=data, format="json")
        assert response.status_code == status.HTTP_201_CREATED

    def test_admin_maildomains_mailbox_create_personal_allowed_when_identity_sync(
        self,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
    ):
        """Creating a personal mailbox should succeed when identity_sync is enabled."""
        mail_domain1.identity_sync = True
        mail_domain1.save()

        api_client.force_authenticate(user=domain_admin_user)
        url = self.mailboxes_url(mail_domain1.pk)
        data = {
            "local_part": "jane.doe",
            "metadata": {
                "type": "personal",
                "first_name": "Jane",
                "last_name": "Doe",
            },
        }
        response = api_client.post(url, data=data, format="json")
        assert response.status_code == status.HTTP_201_CREATED

    def test_admin_maildomains_mailbox_create_personal_empty_denylist(
        self,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
    ):
        """Test that with an empty denylist (default), all prefixes are allowed."""
        api_client.force_authenticate(user=domain_admin_user)
        url = self.mailboxes_url(mail_domain1.pk)
        data = {
            "local_part": "admin",
            "metadata": {
                "type": "personal",
                "first_name": "Admin",
                "last_name": "User",
            },
        }
        response = api_client.post(url, data=data, format="json")
        assert response.status_code == status.HTTP_201_CREATED

    @patch("core.services.identity.keycloak.reset_keycloak_user_password")
    @patch("core.signals.sync_mailbox_to_keycloak_user")
    @override_settings(IDENTITY_PROVIDER="keycloak")
    def test_admin_maildomains_mailbox_create_personal_without_maildomain_identity_sync(
        self,
        mock_sync_mailbox,
        mock_reset_password,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
    ):
        """Personal mailbox creation succeeds without a password and without
        Keycloak sync when the maildomain has identity_sync disabled, even with
        Keycloak configured as the identity provider."""
        api_client.force_authenticate(user=domain_admin_user)
        url = self.mailboxes_url(mail_domain1.pk)

        mail_domain1.identity_sync = False
        mail_domain1.save()

        data = {
            "local_part": "testuser",
            "metadata": {"type": "personal", "first_name": "Test", "last_name": "User"},
        }

        response = api_client.post(url, data, format="json")

        assert response.status_code == status.HTTP_201_CREATED
        assert response.data["local_part"] == "testuser"
        # No password is provisioned and no Keycloak sync happens when
        # identity_sync is disabled, regardless of the identity provider.
        assert "one_time_password" not in response.data
        mock_reset_password.assert_not_called()
        mock_sync_mailbox.assert_not_called()

    @patch("core.services.identity.keycloak.reset_keycloak_user_password")
    @override_settings(IDENTITY_PROVIDER="other_provider")
    def test_admin_maildomains_mailbox_create_personal_without_keycloak_identity_provider(
        self,
        mock_reset_password,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
    ):
        """Test that personal mailbox creation doesn't trigger password reset when IDENTITY_PROVIDER is not keycloak."""
        api_client.force_authenticate(user=domain_admin_user)
        url = self.mailboxes_url(mail_domain1.pk)

        mail_domain1.identity_sync = True
        mail_domain1.save()

        data = {
            "local_part": "testuser",
            "metadata": {"type": "personal", "first_name": "Test", "last_name": "User"},
        }

        response = api_client.post(url, data, format="json")

        assert response.status_code == status.HTTP_201_CREATED
        assert response.data["local_part"] == "testuser"
        assert "one_time_password" not in response.data

        # Verify Keycloak password reset was not called
        mock_reset_password.assert_not_called()

    @patch("core.signals.sync_maildomain_to_keycloak_group")
    @override_settings(IDENTITY_PROVIDER="keycloak")
    def test_admin_maildomains_mailbox_create_non_personal_no_keycloak_integration(
        self,
        mock_sync_maildomain_to_keycloak_group,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
    ):
        """Test that non-personal mailbox creation doesn't involve Keycloak."""
        api_client.force_authenticate(user=domain_admin_user)
        url = self.mailboxes_url(mail_domain1.pk)

        mail_domain1.identity_sync = True
        mail_domain1.save()

        data = {"local_part": "sharedmailbox", "metadata": {"type": "shared"}}

        response = api_client.post(url, data, format="json")

        assert response.status_code == status.HTTP_201_CREATED
        assert response.data["local_part"] == "sharedmailbox"
        assert "one_time_password" not in response.data

    @patch("core.signals.sync_mailbox_to_keycloak_user")
    @patch("core.signals.sync_maildomain_to_keycloak_group")
    @patch("core.services.identity.keycloak.reset_keycloak_user_password")
    @override_settings(IDENTITY_PROVIDER="keycloak")
    def test_admin_maildomains_mailbox_create_personal_user_creation_and_access(
        self,
        mock_reset_password,
        mock_sync_maildomain_to_keycloak_group,
        mock_sync_mailbox_to_keycloak_user,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
    ):
        """Test that personal mailbox creation creates user and mailbox access correctly."""
        mock_reset_password.return_value = "temporary-password-123"

        api_client.force_authenticate(user=domain_admin_user)
        url = self.mailboxes_url(mail_domain1.pk)

        mail_domain1.identity_sync = True
        mail_domain1.save()

        data = {
            "local_part": "newuser",
            "metadata": {"type": "personal", "first_name": "John", "last_name": "Doe"},
        }

        response = api_client.post(url, data, format="json")

        assert mock_sync_maildomain_to_keycloak_group.call_count > 0
        assert mock_sync_mailbox_to_keycloak_user.call_count > 0

        assert response.status_code == status.HTTP_201_CREATED
        assert response.data["one_time_password"] == "temporary-password-123"

        # Verify Keycloak password reset was called with correct email
        mock_reset_password.assert_called_once_with("newuser@admin-domain1.com")

        # Verify user was created with correct details
        user = models.User.objects.get(email="newuser@admin-domain1.com")
        assert user.full_name == "John Doe"
        assert user.password == "?"

        # Verify mailbox access was created
        mailbox = models.Mailbox.objects.get(local_part="newuser", domain=mail_domain1)
        mailbox_access = models.MailboxAccess.objects.get(mailbox=mailbox, user=user)
        assert mailbox_access.role == MailboxRoleChoices.ADMIN

    def test_admin_maildomains_mailbox_create_personal_user_already_exists_no_update(
        self,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
    ):
        """Test that personal mailbox creation doesn't update existing user details."""
        # Create user first with different details
        factories.UserFactory(
            email="existinguser@admin-domain1.com",
            full_name="Existing User",
            password="existing-password",
        )

        mail_domain1.identity_sync = True
        mail_domain1.save()

        api_client.force_authenticate(user=domain_admin_user)
        url = self.mailboxes_url(mail_domain1.pk)

        data = {
            "local_part": "existinguser",
            "metadata": {"type": "personal", "first_name": "New", "last_name": "Name"},
        }

        response = api_client.post(url, data, format="json")

        assert response.status_code == status.HTTP_201_CREATED

        # Verify user details were not updated
        user = models.User.objects.get(email="existinguser@admin-domain1.com")
        assert user.full_name == "Existing User"  # Should not be updated
        assert user.password == "existing-password"  # Should not be updated

        # Verify mailbox access was created
        mailbox = models.Mailbox.objects.get(
            local_part="existinguser", domain=mail_domain1
        )
        mailbox_access = models.MailboxAccess.objects.get(mailbox=mailbox, user=user)
        assert mailbox_access.role == MailboxRoleChoices.ADMIN

    def test_admin_maildomains_mailbox_put_not_allowed(
        self,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
        mailbox1_domain1,
    ):
        """The PUT method should not be allowed to update a mailbox"""
        api_client.force_authenticate(user=domain_admin_user)
        url = self.mailbox_detail_url(mail_domain1.pk, mailbox1_domain1.pk)
        response = api_client.put(url, data={"local_part": "newuser"})
        assert response.status_code == status.HTTP_405_METHOD_NOT_ALLOWED

    def test_admin_maildomains_mailbox_partial_update_personal_success(
        self,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
        mailbox1_domain1,
    ):
        """PATCH should update personal mailbox owner and contact names/custom attributes."""

        api_client.force_authenticate(user=domain_admin_user)
        patch_url = self.mailbox_detail_url(mail_domain1.pk, mailbox1_domain1.pk)

        patch_payload = {
            "metadata": {
                "full_name": "Jane D.",
                "custom_attributes": {"department": "IT"},
            }
        }
        patch_response = api_client.patch(patch_url, data=patch_payload, format="json")
        assert patch_response.status_code == status.HTTP_200_OK

        # Verify DB changes (Owner user and contact should be updated)
        user = models.User.objects.get(email=str(mailbox1_domain1))
        assert user.full_name == "Jane D."
        assert user.custom_attributes == {"department": "IT"}

        mailbox1_domain1.refresh_from_db()
        assert mailbox1_domain1.contact is not None
        assert mailbox1_domain1.contact.name == "Jane D."

    def test_admin_maildomains_mailbox_partial_update_protected_fields(
        self,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
        mailbox1_domain1,
        mailbox2_domain1,
    ):
        """
        Partial update should not update mailbox protected fields
        (mainly local_part, alias_of, is_identity).
        """

        api_client.force_authenticate(user=domain_admin_user)
        url = self.mailbox_detail_url(mail_domain1.pk, mailbox1_domain1.pk)

        data = {
            "local_part": "newuser",
            "alias_of": str(mailbox2_domain1.id),
            "is_identity": False,
        }
        response = api_client.patch(url, data=data, format="json")
        assert response.status_code == status.HTTP_200_OK

        mailbox1_domain1.refresh_from_db()
        # Protected fields should not have been updated
        assert mailbox1_domain1.local_part == "box1"
        assert mailbox1_domain1.alias_of is None
        assert mailbox1_domain1.is_identity is True

    def test_admin_maildomains_mailbox_partial_update_shared_success(
        self,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
        mailbox1_domain1,
        mailbox2_domain1,
    ):
        """PATCH should update shared mailbox contact name only."""
        api_client.force_authenticate(user=domain_admin_user)

        patch_url = self.mailbox_detail_url(mail_domain1.pk, mailbox2_domain1.pk)

        patch_payload = {"metadata": {"name": "Helpdesk"}}
        patch_response = api_client.patch(patch_url, data=patch_payload, format="json")
        assert patch_response.status_code == status.HTTP_200_OK

        mailbox2_domain1.refresh_from_db()
        assert mailbox2_domain1.contact.name == "Helpdesk"

    def test_admin_maildomains_mailbox_partial_update_shared_creates_missing_contact(
        self,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
    ):
        """Renaming a shared mailbox that has no contact yet should create and
        link one, instead of silently dropping the update."""
        api_client.force_authenticate(user=domain_admin_user)

        mailbox = factories.MailboxFactory(
            domain=mail_domain1,
            local_part="orphan-shared",
            is_identity=False,
            contact=None,
        )
        assert mailbox.contact_id is None

        patch_url = self.mailbox_detail_url(mail_domain1.pk, mailbox.pk)
        patch_response = api_client.patch(
            patch_url, data={"metadata": {"name": "Helpdesk"}}, format="json"
        )
        assert patch_response.status_code == status.HTTP_200_OK

        mailbox.refresh_from_db()
        assert mailbox.contact is not None
        assert mailbox.contact.name == "Helpdesk"
        assert mailbox.contact.email == str(mailbox)

    def test_admin_maildomains_mailbox_partial_update_personal_creates_missing_contact(
        self,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
    ):
        """Renaming a personal mailbox that has no contact yet should create and
        link one, and still update the owner full name."""
        api_client.force_authenticate(user=domain_admin_user)

        mailbox = factories.MailboxFactory(
            domain=mail_domain1,
            local_part="orphan-personal",
            is_identity=True,
            contact=None,
            users_admin=[
                factories.UserFactory(email=f"orphan-personal@{mail_domain1.name}")
            ],
        )
        assert mailbox.contact_id is None

        patch_url = self.mailbox_detail_url(mail_domain1.pk, mailbox.pk)
        patch_response = api_client.patch(
            patch_url, data={"metadata": {"full_name": "Jane D."}}, format="json"
        )
        assert patch_response.status_code == status.HTTP_200_OK

        mailbox.refresh_from_db()
        assert mailbox.contact is not None
        assert mailbox.contact.name == "Jane D."

        user = models.User.objects.get(email=str(mailbox))
        assert user.full_name == "Jane D."

    def test_admin_maildomains_mailbox_partial_update_forbidden_not_admin(
        self,
        api_client,
        other_user,
        mail_domain1,
        mailbox1_domain1,
    ):
        """PATCH should return 403 if user is not a maildomain admin."""
        api_client.force_authenticate(user=other_user)
        url = self.mailbox_detail_url(mail_domain1.pk, mailbox1_domain1.pk)
        response = api_client.patch(
            url, data={"metadata": {"name": "New"}}, format="json"
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_admin_maildomains_mailbox_partial_update_unauthenticated(
        self,
        api_client,
        mail_domain1,
        mailbox1_domain1,
    ):
        """PATCH should return 401 if unauthenticated."""
        url = self.mailbox_detail_url(mail_domain1.pk, mailbox1_domain1.pk)
        response = api_client.patch(
            url, data={"metadata": {"name": "New"}}, format="json"
        )
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_admin_maildomains_mailbox_partial_update_not_found(
        self,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
        mail_domain2,
        mailbox1_domain2,
    ):
        """PATCH should return 404 if mailbox does not exist."""
        api_client.force_authenticate(user=domain_admin_user)
        url = self.mailbox_detail_url(mail_domain1.pk, uuid.uuid4())
        response = api_client.patch(
            url, data={"metadata": {"name": "New"}}, format="json"
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_admin_maildomains_mailbox_partial_update_not_found_in_other_domain(
        self,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
        mail_domain2,
        mailbox1_domain2,
    ):
        """PATCH should return 404 if mailbox belongs to another domain."""
        api_client.force_authenticate(user=domain_admin_user)
        url = self.mailbox_detail_url(mail_domain1.pk, mailbox1_domain2.pk)
        response = api_client.patch(
            url, data={"metadata": {"name": "New"}}, format="json"
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    @pytest.mark.parametrize("identity_provider", ["other", None, ""])
    def test_admin_maildomains_mailbox_reset_password_returns_404_when_identity_provider_is_not_keycloak(
        self,
        identity_provider,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
        mailbox1_domain1,
    ):
        """
        If no identity provider is not configured or different than keycloak,
        reset password endpoint should return 404.
        """
        api_client.force_authenticate(user=domain_admin_user)

        url = self.reset_password_url(mail_domain1.pk, mailbox1_domain1.pk)

        with override_settings(IDENTITY_PROVIDER=identity_provider):
            response = api_client.patch(url)

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert response.data["error"] == "Identity provider is not Keycloak."

    def test_admin_maildomains_mailbox_reset_password_returns_400_when_mailbox_not_eligible(
        self,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
        mailbox1_domain1,
    ):
        """
        If identity provider is keycloak but mailbox password is not allowed,
        reset password endpoint should return 400.
        """
        api_client.force_authenticate(user=domain_admin_user)

        # IDP is keycloak but domain identity sync disabled -> cannot reset
        mail_domain1.identity_sync = False
        mail_domain1.save()

        url = self.reset_password_url(mail_domain1.pk, mailbox1_domain1.pk)

        with override_settings(IDENTITY_PROVIDER="keycloak"):
            response = api_client.patch(url)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Cannot reset password for this mailbox" in response.data["error"]

    @patch("core.models.Mailbox.reset_password")
    def test_admin_maildomains_mailbox_reset_password_success(
        self,
        mock_reset,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
        mailbox1_domain1,
    ):
        """
        If mailbox password reset is allowed,
        reset password endpoint should return 200 response with the new password.
        """
        api_client.force_authenticate(user=domain_admin_user)

        # Make the mailbox eligible
        mail_domain1.identity_sync = True
        mail_domain1.save()
        mock_reset.return_value = "temporary-password-xyz"

        url = self.reset_password_url(mail_domain1.pk, mailbox1_domain1.pk)

        with override_settings(IDENTITY_PROVIDER="keycloak"):
            response = api_client.patch(url)

        assert response.status_code == status.HTTP_200_OK
        assert response.data == {"one_time_password": "temporary-password-xyz"}
        mock_reset.assert_called_once()

    @patch("core.models.Mailbox.reset_password", side_effect=Exception("boom"))
    def test_admin_maildomains_mailbox_reset_password_internal_error(
        self,
        _mock_reset,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
        mailbox1_domain1,
    ):
        """
        If mailbox password reset fails,
        reset password endpoint should return 500 response with the error.
        """
        api_client.force_authenticate(user=domain_admin_user)

        mail_domain1.identity_sync = True
        mail_domain1.save()

        url = self.reset_password_url(mail_domain1.pk, mailbox1_domain1.pk)

        with override_settings(IDENTITY_PROVIDER="keycloak"):
            response = api_client.patch(url)

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert response.data["error"] == "boom"

    def test_admin_maildomains_mailbox_reset_password_forbidden_when_not_domain_admin(
        self,
        api_client,
        other_user,
        mail_domain1,
        mailbox1_domain1,
    ):
        """
        If user is not a domain admin, reset password endpoint should return 403.
        """
        api_client.force_authenticate(user=other_user)

        url = self.reset_password_url(mail_domain1.pk, mailbox1_domain1.pk)
        with override_settings(IDENTITY_PROVIDER="keycloak"):
            response = api_client.patch(url)

        assert response.status_code == status.HTTP_403_FORBIDDEN

    # --- Mandatory TOTP tests ------------------------------------------------

    @patch("core.services.identity.keycloak.set_realm_role")
    def test_admin_maildomains_mailbox_mandatory_totp_assigns_role(
        self,
        mock_set_role,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
        mailbox1_domain1,
    ):
        """Setting `enabled=true` calls set_realm_role with assigned=True."""
        api_client.force_authenticate(user=domain_admin_user)
        url = self.mandatory_totp_url(mail_domain1.pk, mailbox1_domain1.pk)

        with override_settings(
            IDENTITY_PROVIDER="keycloak",
            FEATURE_MAILDOMAIN_MANAGE_TOTP=True,
            KEYCLOAK_TOTP_ROLE_ID="role-id-123",
        ):
            response = api_client.post(url, data={"enabled": True}, format="json")

        username = f"{mailbox1_domain1.local_part}@{mail_domain1.name}"
        assert response.status_code == status.HTTP_200_OK
        assert response.data == {"enabled": True}
        mock_set_role.assert_called_once_with(username, "role-id-123", assigned=True)

    @patch("core.services.identity.keycloak.set_realm_role")
    def test_admin_maildomains_mailbox_mandatory_totp_removes_role(
        self,
        mock_set_role,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
        mailbox1_domain1,
    ):
        """Disabling mandatory TOTP removes the Keycloak role from the user."""
        api_client.force_authenticate(user=domain_admin_user)
        url = self.mandatory_totp_url(mail_domain1.pk, mailbox1_domain1.pk)

        with override_settings(
            IDENTITY_PROVIDER="keycloak",
            FEATURE_MAILDOMAIN_MANAGE_TOTP=True,
            KEYCLOAK_TOTP_ROLE_ID="role-id-123",
        ):
            response = api_client.post(url, data={"enabled": False}, format="json")

        username = f"{mailbox1_domain1.local_part}@{mail_domain1.name}"
        assert response.status_code == status.HTTP_200_OK
        assert response.data == {"enabled": False}
        mock_set_role.assert_called_once_with(username, "role-id-123", assigned=False)

    @patch("core.services.identity.keycloak.set_realm_role")
    def test_admin_maildomains_mailbox_mandatory_totp_rejects_invalid_payload(
        self,
        mock_set_role,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
        mailbox1_domain1,
    ):
        """Garbage payloads (string ``"false"``, missing key) are rejected.

        Without strict validation the previous ``bool(request.data.get(...))``
        would have treated the truthy string ``"false"`` as enable-TOTP.
        """
        api_client.force_authenticate(user=domain_admin_user)
        url = self.mandatory_totp_url(mail_domain1.pk, mailbox1_domain1.pk)

        with override_settings(
            IDENTITY_PROVIDER="keycloak",
            FEATURE_MAILDOMAIN_MANAGE_TOTP=True,
            KEYCLOAK_TOTP_ROLE_ID="role-id-123",
        ):
            # Missing required field
            response = api_client.post(url, data={}, format="json")
            assert response.status_code == status.HTTP_400_BAD_REQUEST

            # Garbage string accepted by DRF (it parses "true"/"false")
            # so we instead test something that's actually invalid:
            response = api_client.post(
                url, data={"enabled": "not-a-bool"}, format="json"
            )
            assert response.status_code == status.HTTP_400_BAD_REQUEST

        mock_set_role.assert_not_called()

    def test_admin_maildomains_mailbox_mandatory_totp_500_does_not_leak_exception(
        self,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
        mailbox1_domain1,
    ):
        """On a Keycloak failure the response carries a generic error string."""
        api_client.force_authenticate(user=domain_admin_user)
        url = self.mandatory_totp_url(mail_domain1.pk, mailbox1_domain1.pk)

        with (
            patch(
                "core.services.identity.keycloak.set_realm_role",
                side_effect=Exception("Sensitive internal trace at /app/foo.py:42"),
            ),
            override_settings(
                IDENTITY_PROVIDER="keycloak",
                FEATURE_MAILDOMAIN_MANAGE_TOTP=True,
                KEYCLOAK_TOTP_ROLE_ID="role-id-123",
            ),
        ):
            response = api_client.post(url, data={"enabled": True}, format="json")

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert "Sensitive internal trace" not in response.data["error"]
        assert response.data["error"] == "Could not update mandatory TOTP."

    @patch(
        "core.services.identity.keycloak.set_realm_role",
        side_effect=ValueError('User with username "x@y" not found.'),
    )
    def test_admin_maildomains_mailbox_mandatory_totp_404_when_keycloak_user_missing(
        self,
        _mock_set_role,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
        mailbox1_domain1,
    ):
        """Missing Keycloak user/role surfaces as 404, not a generic 500."""
        api_client.force_authenticate(user=domain_admin_user)
        url = self.mandatory_totp_url(mail_domain1.pk, mailbox1_domain1.pk)

        with override_settings(
            IDENTITY_PROVIDER="keycloak",
            FEATURE_MAILDOMAIN_MANAGE_TOTP=True,
            KEYCLOAK_TOTP_ROLE_ID="role-id-123",
        ):
            response = api_client.post(url, data={"enabled": True}, format="json")

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_admin_maildomains_mailbox_mandatory_totp_validates_payload_before_eligibility(
        self,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
    ):
        """Malformed body returns 400 even when the mailbox is ineligible.

        Without "validate first", an ineligible mailbox could mask a missing
        ``enabled`` field. The contract: bad input always 400.
        """
        # Build an ineligible mailbox (shared, not personal).
        ineligible = factories.MailboxFactory(
            domain=mail_domain1, local_part="shared", is_identity=False
        )

        api_client.force_authenticate(user=domain_admin_user)
        url = self.mandatory_totp_url(mail_domain1.pk, ineligible.pk)

        with override_settings(
            IDENTITY_PROVIDER="keycloak",
            FEATURE_MAILDOMAIN_MANAGE_TOTP=True,
            KEYCLOAK_TOTP_ROLE_ID="role-id-123",
        ):
            response = api_client.post(url, data={}, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        # The error must be about the missing field, not eligibility.
        assert "enabled" in str(response.data).lower()

    def test_admin_maildomains_mailbox_mandatory_totp_requires_manage_mailboxes_ability(
        self,
        api_client,
        other_user,
        mail_domain1,
        mailbox1_domain1,
    ):
        """Non-admin domain members can't toggle TOTP.

        Pins the backend contract that the action requires the same
        ``manage_mailboxes`` ability the frontend gates the UI on.
        """
        # Give `other_user` non-admin domain access (would fail IsMailDomainAdmin).
        api_client.force_authenticate(user=other_user)
        url = self.mandatory_totp_url(mail_domain1.pk, mailbox1_domain1.pk)

        with override_settings(
            IDENTITY_PROVIDER="keycloak",
            FEATURE_MAILDOMAIN_MANAGE_TOTP=True,
            KEYCLOAK_TOTP_ROLE_ID="role-id-123",
        ):
            response = api_client.post(url, data={"enabled": True}, format="json")

        assert response.status_code == status.HTTP_403_FORBIDDEN

    def test_admin_maildomains_mailbox_mandatory_totp_404_when_feature_disabled(
        self,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
        mailbox1_domain1,
    ):
        """The endpoint returns 404 when the mandatory TOTP feature flag is disabled."""
        api_client.force_authenticate(user=domain_admin_user)
        url = self.mandatory_totp_url(mail_domain1.pk, mailbox1_domain1.pk)

        with override_settings(
            IDENTITY_PROVIDER="keycloak",
            FEATURE_MAILDOMAIN_MANAGE_TOTP=False,
            KEYCLOAK_TOTP_ROLE_ID="role-id-123",
        ):
            response = api_client.post(url, data={"enabled": True}, format="json")

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_admin_maildomains_mailbox_mandatory_totp_404_when_role_id_missing(
        self,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
        mailbox1_domain1,
    ):
        """Missing role id is treated as feature-not-enabled (404).

        The frontend gates the UI on the feature flag, so distinguishing
        misconfiguration from disablement isn't worth a separate status code.
        """
        api_client.force_authenticate(user=domain_admin_user)
        url = self.mandatory_totp_url(mail_domain1.pk, mailbox1_domain1.pk)

        with override_settings(
            IDENTITY_PROVIDER="keycloak",
            FEATURE_MAILDOMAIN_MANAGE_TOTP=True,
            KEYCLOAK_TOTP_ROLE_ID=None,
        ):
            response = api_client.post(url, data={"enabled": True}, format="json")

        assert response.status_code == status.HTTP_404_NOT_FOUND

    @patch("core.api.viewsets.maildomain.keycloak_service.batch_realm_role_membership")
    def test_admin_maildomains_mailbox_list_batches_totp_lookup(
        self,
        mock_batch,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
    ):
        """Single batched call to the bulk-role-membership endpoint per page."""
        mailboxes = [
            factories.MailboxFactory(
                domain=mail_domain1, local_part=f"mb{i}", is_identity=True
            )
            for i in range(5)
        ]
        usernames = [f"{m.local_part}@{mail_domain1.name}" for m in mailboxes]
        # First two carry the TOTP role.
        mock_batch.return_value = {
            usernames[0]: True,
            usernames[1]: True,
            usernames[2]: False,
            usernames[3]: False,
            usernames[4]: False,
        }

        api_client.force_authenticate(user=domain_admin_user)
        url = self.mailboxes_url(mail_domain1.pk)

        with override_settings(
            IDENTITY_PROVIDER="keycloak",
            FEATURE_MAILDOMAIN_MANAGE_TOTP=True,
            KEYCLOAK_TOTP_ROLE_ID="role-id-123",
        ):
            response = api_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        # Exactly one batched call, scoped to the page's usernames.
        mock_batch.assert_called_once()
        call_usernames, call_role_id = mock_batch.call_args[0]
        assert sorted(call_usernames) == sorted(usernames)
        assert call_role_id == "role-id-123"

        by_local = {row["local_part"]: row for row in response.data["results"]}
        assert by_local["mb0"]["has_mandatory_totp"] is True
        assert by_local["mb1"]["has_mandatory_totp"] is True
        assert by_local["mb2"]["has_mandatory_totp"] is False

    @patch("core.api.viewsets.maildomain.keycloak_service.batch_realm_role_membership")
    def test_admin_maildomains_mailbox_list_keycloak_failure_returns_null(
        self,
        mock_get_members,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
        mailbox1_domain1,
    ):
        """If the batched Keycloak fetch fails, rows still render with `null`."""
        mock_get_members.side_effect = Exception("keycloak down")

        api_client.force_authenticate(user=domain_admin_user)
        url = self.mailboxes_url(mail_domain1.pk)

        with override_settings(
            IDENTITY_PROVIDER="keycloak",
            FEATURE_MAILDOMAIN_MANAGE_TOTP=True,
            KEYCLOAK_TOTP_ROLE_ID="role-id-123",
        ):
            response = api_client.get(url)

        assert response.status_code == status.HTTP_200_OK
        for row in response.data["results"]:
            assert row["has_mandatory_totp"] is None

    @patch("core.services.identity.keycloak.reset_keycloak_user_totp")
    def test_admin_maildomains_mailbox_reset_totp_success(
        self,
        mock_reset_totp,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
        mailbox1_domain1,
    ):
        """Reset-TOTP endpoint forwards the call to Keycloak and returns the removal count."""
        mock_reset_totp.return_value = {"removed_credentials": 1}
        api_client.force_authenticate(user=domain_admin_user)
        url = self.reset_totp_url(mail_domain1.pk, mailbox1_domain1.pk)

        with override_settings(
            IDENTITY_PROVIDER="keycloak",
            FEATURE_MAILDOMAIN_MANAGE_TOTP=True,
            KEYCLOAK_TOTP_ROLE_ID="role-id-123",
        ):
            response = api_client.patch(url)

        assert response.status_code == status.HTTP_200_OK
        assert response.data == {"removed_credentials": 1}
        mock_reset_totp.assert_called_once_with(
            f"{mailbox1_domain1.local_part}@{mail_domain1.name}"
        )

    @patch("core.api.viewsets.maildomain.export_mailbox_task")
    def test_admin_maildomains_mailbox_export_success(
        self,
        mock_export_task,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
        mailbox1_domain1,
    ):
        """A domain admin queues an export to a mailbox of their choice."""
        requester_mailbox = factories.MailboxFactory(
            domain=mail_domain1,
            local_part="admin",
            users_admin=[domain_admin_user],
        )
        mock_export_task.delay.return_value.id = "task-id-123"
        api_client.force_authenticate(user=domain_admin_user)

        response = api_client.post(
            self.export_url(mail_domain1.pk, mailbox1_domain1.pk),
            data={"recipient_mailbox_id": str(requester_mailbox.id)},
        )

        assert response.status_code == status.HTTP_202_ACCEPTED
        assert response.data == {
            "task_id": "task-id-123",
            "recipient": str(requester_mailbox),
        }
        mock_export_task.delay.assert_called_once_with(
            str(mailbox1_domain1.id),
            str(domain_admin_user.id),
            str(requester_mailbox.id),
        )

    @patch("core.api.viewsets.maildomain.export_mailbox_task")
    def test_admin_maildomains_mailbox_export_requires_recipient(
        self,
        mock_export_task,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
        mailbox1_domain1,
    ):
        """No chosen destination means no export: nothing is auto-picked."""
        api_client.force_authenticate(user=domain_admin_user)

        response = api_client.post(
            self.export_url(mail_domain1.pk, mailbox1_domain1.pk)
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "recipient_mailbox_id" in response.data["error"]
        mock_export_task.delay.assert_not_called()

    @patch("core.api.viewsets.maildomain.export_mailbox_task")
    def test_admin_maildomains_mailbox_export_malformed_recipient(
        self,
        mock_export_task,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
        mailbox1_domain1,
    ):
        """A destination that isn't a UUID is a malformed payload, not a 404."""
        api_client.force_authenticate(user=domain_admin_user)

        response = api_client.post(
            self.export_url(mail_domain1.pk, mailbox1_domain1.pk),
            data={"recipient_mailbox_id": "not-a-uuid"},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "recipient_mailbox_id" in response.data["error"]
        mock_export_task.delay.assert_not_called()

    @patch("core.api.viewsets.maildomain.export_mailbox_task")
    def test_admin_maildomains_mailbox_export_unknown_recipient(
        self,
        mock_export_task,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
        mailbox1_domain1,
    ):
        """A destination that does not exist is reported as not found."""
        api_client.force_authenticate(user=domain_admin_user)

        response = api_client.post(
            self.export_url(mail_domain1.pk, mailbox1_domain1.pk),
            data={"recipient_mailbox_id": "00000000-0000-0000-0000-000000000000"},
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        mock_export_task.delay.assert_not_called()

    @patch("core.api.viewsets.maildomain.export_mailbox_task")
    def test_admin_maildomains_mailbox_export_foreign_recipient(
        self,
        mock_export_task,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
        mailbox1_domain1,
    ):
        """The destination must be a mailbox the requester can access."""
        api_client.force_authenticate(user=domain_admin_user)

        response = api_client.post(
            self.export_url(mail_domain1.pk, mailbox1_domain1.pk),
            data={"recipient_mailbox_id": str(mailbox1_domain1.id)},
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        mock_export_task.delay.assert_not_called()

    @patch("core.api.viewsets.maildomain.export_mailbox_task")
    def test_admin_maildomains_mailbox_export_requires_domain_admin(
        self,
        mock_export_task,
        api_client,
        other_user,
        mail_domain1,
        mailbox1_domain1,
    ):
        """A user who does not administer the domain cannot export its mailboxes."""
        factories.MailboxFactory(
            domain=mail_domain1, local_part="outsider", users_admin=[other_user]
        )
        api_client.force_authenticate(user=other_user)

        response = api_client.post(
            self.export_url(mail_domain1.pk, mailbox1_domain1.pk)
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        mock_export_task.delay.assert_not_called()

    @patch("core.api.viewsets.maildomain.export_mailbox_task")
    def test_admin_maildomains_mailbox_export_requires_admin_of_that_domain(
        self,
        mock_export_task,
        api_client,
        domain_admin_user,
        domain_admin_access2,
        mail_domain1,
        mail_domain2,
        mailbox1_domain1,
    ):
        """Administering one domain grants nothing over another domain.

        Two independent guards refuse this, and the test only passes while at
        least one holds: ``IsMailDomainAdmin`` matching the URL's
        ``maildomain_pk`` (it widens to "admin of any domain" without one), and
        the ``CAN_MANAGE_MAILBOXES`` re-check against the fetched mailbox's own
        domain.
        """
        assert domain_admin_access2.maildomain_id == mail_domain2.pk
        factories.MailboxFactory(
            domain=mail_domain2, local_part="admin", users_admin=[domain_admin_user]
        )
        api_client.force_authenticate(user=domain_admin_user)

        response = api_client.post(
            self.export_url(mail_domain1.pk, mailbox1_domain1.pk)
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        mock_export_task.delay.assert_not_called()

    @patch("core.api.viewsets.maildomain.export_mailbox_task")
    def test_admin_maildomains_mailbox_export_mailbox_access_is_not_enough(
        self,
        mock_export_task,
        api_client,
        other_user,
        mail_domain1,
        mailbox1_domain1,
    ):
        """Holding ADMIN access on the mailbox itself does not allow exporting it.

        Mailbox-level admin is a mailbox-sharing role; exporting the whole
        archive is a domain-administration act.
        """
        factories.MailboxAccessFactory(
            mailbox=mailbox1_domain1,
            user=other_user,
            role=MailboxRoleChoices.ADMIN,
        )
        api_client.force_authenticate(user=other_user)

        response = api_client.post(
            self.export_url(mail_domain1.pk, mailbox1_domain1.pk),
            data={"recipient_mailbox_id": str(mailbox1_domain1.id)},
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        mock_export_task.delay.assert_not_called()

    @patch("core.api.viewsets.maildomain.export_mailbox_task")
    def test_admin_maildomains_mailbox_export_requires_authentication(
        self,
        mock_export_task,
        api_client,
        mail_domain1,
        mailbox1_domain1,
    ):
        """Anonymous callers cannot queue an export."""
        response = api_client.post(
            self.export_url(mail_domain1.pk, mailbox1_domain1.pk)
        )

        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        )
        mock_export_task.delay.assert_not_called()

    @patch("core.api.viewsets.maildomain.export_mailbox_task")
    def test_admin_maildomains_mailbox_export_other_domain_mailbox(
        self,
        mock_export_task,
        api_client,
        domain_admin_user,
        domain_admin_access1,
        mail_domain1,
        mailbox1_domain2,
    ):
        """A mailbox of another domain is not reachable through this domain's URL."""
        factories.MailboxFactory(
            domain=mail_domain1, local_part="admin", users_admin=[domain_admin_user]
        )
        api_client.force_authenticate(user=domain_admin_user)

        response = api_client.post(
            self.export_url(mail_domain1.pk, mailbox1_domain2.pk)
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        mock_export_task.delay.assert_not_called()
