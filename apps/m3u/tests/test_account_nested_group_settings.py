"""Nested channel_groups settings on PATCH/PUT /api/m3u/accounts/{id}/.

The nested serializer declares and validates enabled, auto_channel_sync
and the auto-sync channel range, so the account update must persist them
instead of writing only `enabled`. A setting an entry omits must keep its
stored value. A nested custom_properties is still ignored, as before.
"""
import json
import os
import shutil
import tempfile
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError, connection
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.test.utils import CaptureQueriesContext
from rest_framework import status
from rest_framework.test import APIClient

from apps.channels.models import ChannelGroup, ChannelGroupM3UAccount
from apps.channels.serializers import ChannelGroupM3UAccountSerializer
from apps.m3u.models import M3UAccount
from apps.m3u.serializers import GROUP_SETTING_FIELDS

User = get_user_model()


class AccountNestedGroupSettingsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="nestedgroupuser", password="testpass123"
        )
        self.user.user_level = 10
        self.user.save()
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

        # Creating an account fires the post_save hook that queues a group
        # refresh; this test only cares about the write path, not the fetch.
        with patch("apps.m3u.signals.refresh_m3u_groups.delay"):
            self.account = M3UAccount.objects.create(
                name="Nested Provider",
                server_url="http://example.com/nested.m3u",
            )
        self.group = ChannelGroup.objects.create(name="Sports")
        self.membership = ChannelGroupM3UAccount.objects.create(
            m3u_account=self.account,
            channel_group=self.group,
            enabled=True,
        )

    def _patch(self, channel_groups):
        return self.client.patch(
            f"/api/m3u/accounts/{self.account.id}/",
            {"channel_groups": channel_groups},
            format="json",
        )

    def _reload(self):
        self.membership.refresh_from_db()
        return self.membership

    def _add_group(self, name, **settings):
        group = ChannelGroup.objects.create(name=name)
        membership = ChannelGroupM3UAccount.objects.create(
            m3u_account=self.account, channel_group=group, **settings
        )
        return group, membership

    # One test per setting the account update used to drop.

    def test_persists_enabled(self):
        response = self._patch([{"channel_group": self.group.id, "enabled": False}])
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(self._reload().enabled)

        response = self._patch([{"channel_group": self.group.id, "enabled": True}])
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(self._reload().enabled)

    def test_persists_auto_channel_sync(self):
        response = self._patch(
            [
                {
                    "channel_group": self.group.id,
                    "enabled": True,
                    "auto_channel_sync": True,
                }
            ]
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(self._reload().auto_channel_sync)

    def test_persists_auto_sync_channel_start(self):
        response = self._patch(
            [
                {
                    "channel_group": self.group.id,
                    "enabled": True,
                    "auto_sync_channel_start": 100,
                }
            ]
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self._reload().auto_sync_channel_start, 100.0)

    def test_persists_auto_sync_channel_end(self):
        response = self._patch(
            [
                {
                    "channel_group": self.group.id,
                    "enabled": True,
                    "auto_sync_channel_end": 199,
                }
            ]
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self._reload().auto_sync_channel_end, 199.0)

    def test_writable_serializer_fields_match_the_written_field_list(self):
        """Guard against the drift that caused this bug in the first place.

        A field added to the nested serializer but not to
        GROUP_SETTING_FIELDS would be validated and then dropped again.
        is_stale and last_seen are refresh bookkeeping, and custom_properties
        is set through /group-settings/; all three are still accepted here
        and not written, as before.
        """
        writable = {
            name
            for name, field in ChannelGroupM3UAccountSerializer().fields.items()
            if not field.read_only
        }
        self.assertEqual(
            writable - {"channel_group", "is_stale", "last_seen", "custom_properties"},
            set(GROUP_SETTING_FIELDS),
        )

    # Omitted settings keep their stored values.

    def test_enabled_only_patch_keeps_the_other_settings(self):
        self.membership.auto_channel_sync = True
        self.membership.auto_sync_channel_start = 100.0
        self.membership.custom_properties = {"channel_profile_ids": [3]}
        self.membership.save()

        response = self._patch([{"channel_group": self.group.id, "enabled": False}])
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        membership = self._reload()
        self.assertFalse(membership.enabled)
        self.assertTrue(membership.auto_channel_sync)
        self.assertEqual(membership.auto_sync_channel_start, 100.0)
        self.assertEqual(membership.custom_properties, {"channel_profile_ids": [3]})

    def test_patch_entry_without_enabled_keeps_enabled(self):
        """On dev this was a 500: update() wrote the absent `enabled` as None."""
        self.membership.auto_channel_sync = True
        self.membership.save()

        response = self._patch(
            [{"channel_group": self.group.id, "auto_channel_sync": False}]
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        membership = self._reload()
        self.assertFalse(membership.auto_channel_sync)
        self.assertTrue(membership.enabled)

    def test_entry_with_only_channel_group_changes_nothing(self):
        self.membership.auto_channel_sync = True
        self.membership.custom_properties = {"channel_profile_ids": [3]}
        self.membership.save()

        response = self._patch([{"channel_group": self.group.id}])
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        membership = self._reload()
        self.assertTrue(membership.enabled)
        self.assertTrue(membership.auto_channel_sync)
        self.assertEqual(membership.custom_properties, {"channel_profile_ids": [3]})

    def test_json_put_without_auto_channel_sync_keeps_it(self):
        # A PUT is not partial, so a serializer default would be written.
        self.membership.auto_channel_sync = True
        self.membership.save()

        response = self.client.put(
            f"/api/m3u/accounts/{self.account.id}/",
            {
                "name": self.account.name,
                "server_url": self.account.server_url,
                "channel_groups": [{"channel_group": self.group.id, "enabled": True}],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(self._reload().auto_channel_sync)

    def test_multipart_put_without_auto_channel_sync_keeps_it(self):
        # Form input cannot express a missing boolean, so DRF substitutes
        # False for an absent key on a non-partial request unless the field
        # opts out.
        self.membership.auto_channel_sync = True
        self.membership.save()

        response = self.client.put(
            f"/api/m3u/accounts/{self.account.id}/",
            {
                "name": self.account.name,
                "server_url": self.account.server_url,
                "channel_groups[0]channel_group": str(self.group.id),
                "channel_groups[0]enabled": "true",
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(self._reload().auto_channel_sync)

    def test_entries_with_different_fields_are_each_written(self):
        """Each row gets its own entry's settings; a narrow entry comes first."""
        other_group, other = self._add_group("Wide", enabled=True)

        response = self._patch(
            [
                {"channel_group": self.group.id, "enabled": False},
                {
                    "channel_group": other_group.id,
                    "enabled": False,
                    "auto_channel_sync": True,
                    "auto_sync_channel_start": 10,
                },
            ]
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.assertFalse(self._reload().enabled)
        other.refresh_from_db()
        self.assertFalse(other.enabled)
        self.assertTrue(other.auto_channel_sync)
        self.assertEqual(other.auto_sync_channel_start, 10.0)

    def test_nested_custom_properties_is_ignored(self):
        """As on dev: /group-settings/ is the endpoint that sets it.

        A value that passes the existing field validation is ignored, not
        rejected or written; the other settings in the entry are still
        written.
        """
        self.membership.custom_properties = {"xc_id": "42", "channel_profile_ids": [3]}
        self.membership.save()

        for value in ({"channel_profile_ids": [4]}, {}, [], 5, {"k": "a\x00b"}, {"k": ["\ud800"]}):
            entry = {
                "channel_group": self.group.id,
                "enabled": False,
                "custom_properties": value,
            }
            with self.subTest(value=value):
                # Pre-encoded as ASCII JSON: the test client's renderer
                # cannot encode an unpaired surrogate itself.
                response = self.client.patch(
                    f"/api/m3u/accounts/{self.account.id}/",
                    json.dumps({"channel_groups": [entry]}),
                    content_type="application/json",
                )
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                membership = self._reload()
                self.assertFalse(membership.enabled)
                self.assertEqual(
                    membership.custom_properties,
                    {"xc_id": "42", "channel_profile_ids": [3]},
                )
                membership.enabled = True
                membership.save()

    def test_other_accounts_membership_of_the_same_group_is_untouched(self):
        with patch("apps.m3u.signals.refresh_m3u_groups.delay"):
            other_account = M3UAccount.objects.create(
                name="Other Provider",
                server_url="http://example.com/other.m3u",
            )
        other = ChannelGroupM3UAccount.objects.create(
            m3u_account=other_account,
            channel_group=self.group,
            enabled=True,
            auto_channel_sync=False,
            auto_sync_channel_start=500.0,
        )

        response = self._patch(
            [
                {
                    "channel_group": self.group.id,
                    "enabled": False,
                    "auto_channel_sync": True,
                    "auto_sync_channel_start": 100,
                }
            ]
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        membership = self._reload()
        self.assertFalse(membership.enabled)
        self.assertTrue(membership.auto_channel_sync)
        other.refresh_from_db()
        self.assertTrue(other.enabled)
        self.assertFalse(other.auto_channel_sync)
        self.assertEqual(other.auto_sync_channel_start, 500.0)

    @skipUnlessDBFeature("has_select_for_update")
    def test_memberships_are_locked_in_pk_order(self):
        """The final-range check relies on bounds no concurrent request can move."""
        with CaptureQueriesContext(connection) as queries:
            response = self._patch([{"channel_group": self.group.id, "enabled": False}])
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        table = ChannelGroupM3UAccount._meta.db_table
        locked = [
            q["sql"]
            for q in queries.captured_queries
            if q["sql"].startswith("SELECT") and f'FROM "{table}"' in q["sql"]
            and "FOR UPDATE" in q["sql"]
        ]
        self.assertEqual(len(locked), 1, queries.captured_queries)
        self.assertIn(f'ORDER BY "{table}"."id" ASC', locked[0])

    def test_duplicate_entries_apply_in_order(self):
        """Later entries for one group win field by field; on dev the first won."""
        response = self._patch(
            [
                {"channel_group": self.group.id, "enabled": False},
                {"channel_group": self.group.id, "auto_sync_channel_end": 150},
                {"channel_group": self.group.id, "enabled": True},
            ]
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        membership = self._reload()
        self.assertTrue(membership.enabled)
        self.assertEqual(membership.auto_sync_channel_end, 150.0)

    def test_explicit_null_end_clears_the_stored_bound(self):
        """JSON null, or a blank form value, clears the bound."""
        json_body = {
            "channel_groups": [
                {
                    "channel_group": self.group.id,
                    "auto_sync_channel_start": 300,
                    "auto_sync_channel_end": None,
                }
            ]
        }
        form_body = {
            "channel_groups[0]channel_group": str(self.group.id),
            "channel_groups[0]enabled": "true",
            "channel_groups[0]auto_sync_channel_start": "300",
            "channel_groups[0]auto_sync_channel_end": "",
        }
        # Multipart first: on dev the JSON entry, which has no `enabled`,
        # fails the transaction the later subtest would run in.
        for body, format in ((form_body, "multipart"), (json_body, "json")):
            ChannelGroupM3UAccount.objects.filter(pk=self.membership.pk).update(
                enabled=True, auto_sync_channel_start=100, auto_sync_channel_end=200
            )
            with self.subTest(format=format):
                response = self.client.patch(
                    f"/api/m3u/accounts/{self.account.id}/", body, format=format
                )
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                membership = self._reload()
                self.assertEqual(membership.auto_sync_channel_start, 300.0)
                self.assertIsNone(membership.auto_sync_channel_end)

    def test_an_inverted_final_range_keeps_the_stored_bounds(self):
        """Judged on the final merged pair; an inverted one is not stored.

        Under fixed numbering an inverted range leaves no number for any
        stream in the group, so the stored bounds are kept, as on dev,
        without adding a 400. Equal bounds are a valid one-number range.
        """
        for entries, expected in (
            ([{"auto_sync_channel_end": 50}], (100.0, 200.0)),
            ([{"auto_sync_channel_start": 300}], (100.0, 200.0)),
            ([{"auto_sync_channel_start": 200}], (200.0, 200.0)),
            (
                [{"auto_sync_channel_start": 300}, {"auto_sync_channel_end": 400}],
                (300.0, 400.0),
            ),
        ):
            ChannelGroupM3UAccount.objects.filter(pk=self.membership.pk).update(
                enabled=True, auto_sync_channel_start=100, auto_sync_channel_end=200
            )
            with self.subTest(entries=entries):
                response = self._patch(
                    [
                        {"channel_group": self.group.id, "enabled": False, **entry}
                        for entry in entries
                    ]
                )
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                membership = self._reload()
                self.assertFalse(membership.enabled)
                self.assertEqual(
                    (
                        membership.auto_sync_channel_start,
                        membership.auto_sync_channel_end,
                    ),
                    expected,
                )

    def test_a_start_that_cannot_advance_keeps_the_stored_bounds(self):
        """Fixed numbering counts up from the start; at 2**53 it cannot.

        There adding one no longer changes a float, so once that number is
        taken the allocator would never find a free one. A start of 2**52
        or more can count up into it, so the stored bounds are kept, as on
        dev, without adding a 400.
        """
        for start, expected in (
            (2.0**52, (100.0, None)),
            (2.0**53 - 1, (100.0, None)),
            (1e300, (100.0, None)),
            (2.0**52 - 1, (2.0**52 - 1, None)),
        ):
            ChannelGroupM3UAccount.objects.filter(pk=self.membership.pk).update(
                enabled=True, auto_sync_channel_start=100, auto_sync_channel_end=None
            )
            with self.subTest(start=start):
                response = self._patch(
                    [
                        {
                            "channel_group": self.group.id,
                            "enabled": False,
                            "auto_sync_channel_start": start,
                        }
                    ]
                )
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                membership = self._reload()
                self.assertFalse(membership.enabled)
                self.assertEqual(
                    (
                        membership.auto_sync_channel_start,
                        membership.auto_sync_channel_end,
                    ),
                    expected,
                )

    def test_upload_with_odd_nested_values_still_succeeds(self):
        """These nested values must not fail an upload.

        M3UAccountViewSet.update() deletes the stored playlist before it
        validates anything, so a 400 or a 500 here would leave the account
        pointing at a deleted file. The end bound inverts the stored range,
        and each custom_properties below is one jsonb or Python cannot
        handle; all are ignored while auto_channel_sync, sent alongside, is
        written.
        """
        deep = "[" * 520 + "]" * 520
        legacy = json.dumps({"xc_id": "a\x00b"})  # a JSON string, as old rows hold
        cases = [
            ("null", {"channel_profile_ids": [3]}),
            ('{"k": "a\\u0000b"}', {"channel_profile_ids": [3]}),
            ('{"ratio": 1e400}', {"channel_profile_ids": [3]}),
            ('{"channel_profile_ids": [1e400]}', {"channel_profile_ids": [3]}),
            ('{"k": %s}' % deep, {"channel_profile_ids": [3]}),
            ('{"channel_profile_ids": [4]}', legacy),
        ]
        # The view hardcodes /data/uploads/m3us; point it at a temp dir.
        upload_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, upload_dir, True)

        for index, (sent, stored_properties) in enumerate(cases):
            with self.subTest(sent=sent[:40]):
                # update(), not save(): save() would decode the legacy string.
                ChannelGroupM3UAccount.objects.filter(pk=self.membership.pk).update(
                    auto_channel_sync=False,
                    auto_sync_channel_start=100,
                    auto_sync_channel_end=None,
                    custom_properties=stored_properties,
                )
                stored = os.path.join(upload_dir, f"stored{index}.m3u")
                with open(stored, "wb") as handle:
                    handle.write(b"#EXTM3U\n# stored\n")
                self.account.file_path = stored
                self.account.save(update_fields=["file_path"])
                replacement = f"#EXTM3U\n# replacement {index}\n".encode()

                with patch(
                    "apps.m3u.api_views.safe_upload_path",
                    lambda name, _directory: os.path.join(upload_dir, name),
                ), patch("apps.m3u.api_views.os.makedirs"):
                    response = self.client.put(
                        f"/api/m3u/accounts/{self.account.id}/",
                        {
                            "name": self.account.name,
                            "file": SimpleUploadedFile(
                                f"replacement{index}.m3u", replacement
                            ),
                            "channel_groups[0]channel_group": str(self.group.id),
                            "channel_groups[0]enabled": "true",
                            "channel_groups[0]auto_channel_sync": "true",
                            "channel_groups[0]auto_sync_channel_end": "99",
                            "channel_groups[0]custom_properties": sent,
                        },
                        format="multipart",
                    )

                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.account.refresh_from_db()
                with open(self.account.file_path, "rb") as handle:
                    self.assertEqual(handle.read(), replacement)
                membership = self._reload()
                self.assertTrue(membership.auto_channel_sync)
                self.assertIsNone(membership.auto_sync_channel_end)
                self.assertEqual(membership.custom_properties, stored_properties)


class AccountNestedGroupSettingsTransactionTests(TransactionTestCase):
    """Outside TestCase's wrapping transaction, as a real request runs."""

    def setUp(self):
        user = User.objects.create_user(username="atomicuser", password="testpass123")
        user.user_level = 10
        user.save()
        self.client = APIClient(raise_request_exception=False)
        self.client.force_authenticate(user=user)
        with patch("apps.m3u.signals.refresh_m3u_groups.delay"):
            self.account = M3UAccount.objects.create(
                name="Atomic Provider", server_url="http://example.com/atomic.m3u"
            )
        self.first = ChannelGroupM3UAccount.objects.create(
            m3u_account=self.account,
            channel_group=ChannelGroup.objects.create(name="First"),
            enabled=True,
        )
        self.second = ChannelGroupM3UAccount.objects.create(
            m3u_account=self.account,
            channel_group=ChannelGroup.objects.create(name="Second"),
            enabled=True,
        )

    def test_a_failed_membership_write_rolls_back_every_membership(self):
        """The membership writes are all-or-nothing; the account save is not
        part of them, as on dev."""
        real_bulk_update = ChannelGroupM3UAccount.objects.bulk_update
        calls = []

        def write_one_row_then_fail(rows, fields, *args, **kwargs):
            calls.append(len(rows))
            real_bulk_update(rows[:1], fields)
            raise DatabaseError("simulated failure after the first row")

        with patch.object(
            ChannelGroupM3UAccount.objects,
            "bulk_update",
            side_effect=write_one_row_then_fail,
        ):
            response = self.client.patch(
                f"/api/m3u/accounts/{self.account.id}/",
                {
                    "name": "Renamed",
                    "channel_groups": [
                        {"channel_group": self.first.channel_group_id, "enabled": False},
                        {"channel_group": self.second.channel_group_id, "enabled": False},
                    ],
                },
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
        self.assertEqual(calls, [2])
        self.first.refresh_from_db()
        self.second.refresh_from_db()
        self.assertTrue(self.first.enabled)
        self.assertTrue(self.second.enabled)
        self.account.refresh_from_db()
        self.assertEqual(self.account.name, "Renamed")

    def test_a_failed_upload_keeps_the_replacement_file_path(self):
        """A later 500 must not roll file_path back to the deleted playlist.

        The view writes the replacement and deletes the old file before the
        serializer runs. An unparseable cron_expression fails after the
        account is saved, as on dev, and file_path must still name the
        replacement then.
        """
        upload_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, upload_dir, True)
        nested = {
            "channel_groups[0]channel_group": str(self.first.channel_group_id),
            "channel_groups[0]enabled": "true",
        }
        for index, extra in enumerate(({}, nested)):
            with self.subTest(nested=bool(extra)):
                stored = os.path.join(upload_dir, f"stored{index}.m3u")
                with open(stored, "wb") as handle:
                    handle.write(b"#EXTM3U\n# stored\n")
                M3UAccount.objects.filter(pk=self.account.pk).update(file_path=stored)
                replacement = f"#EXTM3U\n# replacement {index}\n".encode()

                with patch(
                    "apps.m3u.api_views.safe_upload_path",
                    lambda name, _directory: os.path.join(upload_dir, name),
                ), patch("apps.m3u.api_views.os.makedirs"):
                    response = self.client.put(
                        f"/api/m3u/accounts/{self.account.id}/",
                        {
                            "name": self.account.name,
                            "file": SimpleUploadedFile(
                                f"replacement{index}.m3u", replacement
                            ),
                            "cron_expression": "0 3 * *",
                            **extra,
                        },
                        format="multipart",
                    )

                self.assertEqual(
                    response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR
                )
                self.account.refresh_from_db()
                self.assertTrue(os.path.exists(self.account.file_path))
                with open(self.account.file_path, "rb") as handle:
                    self.assertEqual(handle.read(), replacement)
