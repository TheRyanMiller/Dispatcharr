"""Nested channel_groups settings on PATCH/PUT /api/m3u/accounts/{id}/.

The account update must persist every sync setting an entry carries, not
just `enabled`, and keep the stored value of any setting the entry omits.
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


class _AccountSetupMixin:
    def setUp(self):
        user = User.objects.create_user(username="nestedgroupuser", password="testpass123")
        user.user_level = 10
        user.save()
        self.client = APIClient(**self.client_kwargs)
        self.client.force_authenticate(user=user)
        self.account = self._create_account("Nested")
        self.url = f"/api/m3u/accounts/{self.account.id}/"
        self.group = ChannelGroup.objects.create(name="Sports")
        self.membership = ChannelGroupM3UAccount.objects.create(
            m3u_account=self.account, channel_group=self.group, enabled=True
        )
        self.upload_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.upload_dir, True)

    @staticmethod
    def _create_account(name):
        # Creating an account queues a group refresh; only the write path matters here.
        with patch("apps.m3u.signals.refresh_m3u_groups.delay"):
            return M3UAccount.objects.create(
                name=name, server_url=f"http://example.com/{name}.m3u"
            )

    def _upload(self, index, fields):
        """PUT a replacement playlist; return the response and whether
        file_path still names a readable copy of the replacement."""
        stored = os.path.join(self.upload_dir, f"stored{index}.m3u")
        with open(stored, "wb") as handle:
            handle.write(b"#EXTM3U\n# stored\n")
        M3UAccount.objects.filter(pk=self.account.pk).update(file_path=stored)
        replacement = f"#EXTM3U\n# replacement {index}\n".encode()
        # The view hardcodes /data/uploads/m3us; point it at the temp dir.
        with patch(
            "apps.m3u.api_views.safe_upload_path",
            lambda name, _directory: os.path.join(self.upload_dir, name),
        ), patch("apps.m3u.api_views.os.makedirs"):
            response = self.client.put(
                self.url,
                {
                    "name": self.account.name,
                    "file": SimpleUploadedFile(f"replacement{index}.m3u", replacement),
                    **fields,
                },
                format="multipart",
            )
        self.account.refresh_from_db()
        if not os.path.exists(self.account.file_path):
            return response, False
        with open(self.account.file_path, "rb") as handle:
            return response, handle.read() == replacement


class AccountNestedGroupSettingsTests(_AccountSetupMixin, TestCase):
    client_kwargs = {}

    def _patch(self, *entries):
        return self.client.patch(
            self.url,
            {"channel_groups": [{"channel_group": self.group.id, **e} for e in entries]},
            format="json",
        )

    def _set(self, **fields):
        ChannelGroupM3UAccount.objects.filter(pk=self.membership.pk).update(**fields)

    def _row(self):
        self.membership.refresh_from_db()
        return self.membership

    def test_each_entry_writes_its_own_settings(self):
        """On dev only `enabled` was written. The narrow entry comes first."""
        wide_group = ChannelGroup.objects.create(name="Wide")
        wide = ChannelGroupM3UAccount.objects.create(
            m3u_account=self.account, channel_group=wide_group, enabled=True
        )
        response = self._patch(
            {"enabled": False},
            {
                "channel_group": wide_group.id,
                "enabled": False,
                "auto_channel_sync": True,
                "auto_sync_channel_start": 100,
                "auto_sync_channel_end": 199,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(self._row().enabled)
        wide.refresh_from_db()
        self.assertEqual(
            [getattr(wide, field) for field in GROUP_SETTING_FIELDS],
            [False, True, 100.0, 199.0],
        )

    def test_writable_serializer_fields_match_the_written_field_list(self):
        """A writable field missing from GROUP_SETTING_FIELDS would be dropped
        again. is_stale, last_seen and custom_properties are deliberately not
        written (/group-settings/ sets custom_properties)."""
        writable = {
            name
            for name, field in ChannelGroupM3UAccountSerializer().fields.items()
            if not field.read_only
        }
        self.assertEqual(
            writable - {"channel_group", "is_stale", "last_seen", "custom_properties"},
            set(GROUP_SETTING_FIELDS),
        )

    def test_omitted_settings_keep_their_stored_values(self):
        """On dev an entry without `enabled` was a 500 (NOT NULL on enabled)."""
        stored = {
            "enabled": True,
            "auto_channel_sync": True,
            "auto_sync_channel_start": 100.0,
            "custom_properties": {"channel_profile_ids": [3]},
        }
        for entry in ({"enabled": False}, {"auto_channel_sync": False}, {}):
            self._set(**stored)
            with self.subTest(entry=entry):
                self.assertEqual(self._patch(entry).status_code, status.HTTP_200_OK)
                row = self._row()
                self.assertEqual({f: getattr(row, f) for f in stored}, {**stored, **entry})

    def test_put_without_auto_channel_sync_keeps_it(self):
        """A PUT is not partial: a field default, or DRF's False for a key
        missing from form input, would reset the stored value."""
        for fmt, groups in (
            ("json", {"channel_groups": [{"channel_group": self.group.id, "enabled": True}]}),
            (
                "multipart",
                {
                    "channel_groups[0]channel_group": str(self.group.id),
                    "channel_groups[0]enabled": "true",
                },
            ),
        ):
            self._set(auto_channel_sync=True)
            with self.subTest(format=fmt):
                response = self.client.put(
                    self.url,
                    {"name": self.account.name, "server_url": self.account.server_url, **groups},
                    format=fmt,
                )
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertTrue(self._row().auto_channel_sync)

    def test_other_accounts_membership_of_the_same_group_is_untouched(self):
        other = ChannelGroupM3UAccount.objects.create(
            m3u_account=self._create_account("Other"),
            channel_group=self.group,
            enabled=True,
            auto_sync_channel_start=500.0,
        )
        response = self._patch({"enabled": False, "auto_sync_channel_start": 100})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self._row().auto_sync_channel_start, 100.0)
        other.refresh_from_db()
        self.assertEqual((other.enabled, other.auto_sync_channel_start), (True, 500.0))

    @skipUnlessDBFeature("has_select_for_update")
    def test_memberships_are_locked_in_pk_order(self):
        """The final-range check relies on bounds no concurrent request can move."""
        with CaptureQueriesContext(connection) as queries:
            response = self._patch({"enabled": False})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        table = ChannelGroupM3UAccount._meta.db_table
        locked = [
            q["sql"]
            for q in queries.captured_queries
            if q["sql"].startswith("SELECT")
            and f'FROM "{table}"' in q["sql"]
            and "FOR UPDATE" in q["sql"]
        ]
        self.assertEqual(len(locked), 1, queries.captured_queries)
        self.assertIn(f'ORDER BY "{table}"."id" ASC', locked[0])

    def test_duplicate_entries_apply_in_order(self):
        """Later entries for one group win field by field; on dev the first won."""
        response = self._patch(
            {"enabled": False}, {"auto_sync_channel_end": 150}, {"enabled": True}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        row = self._row()
        self.assertTrue(row.enabled)
        self.assertEqual(row.auto_sync_channel_end, 150.0)

    def test_explicit_null_end_clears_the_stored_bound(self):
        """JSON null, or a blank form value, clears the bound."""
        form_body = {
            "channel_groups[0]channel_group": str(self.group.id),
            "channel_groups[0]enabled": "true",
            "channel_groups[0]auto_sync_channel_start": "300",
            "channel_groups[0]auto_sync_channel_end": "",
        }
        json_body = {
            "channel_groups": [
                {
                    "channel_group": self.group.id,
                    "auto_sync_channel_start": 300,
                    "auto_sync_channel_end": None,
                }
            ]
        }
        # Multipart first: on dev the JSON entry, which has no `enabled`,
        # fails the transaction the later subtest would run in.
        for body, fmt in ((form_body, "multipart"), (json_body, "json")):
            self._set(enabled=True, auto_sync_channel_start=100, auto_sync_channel_end=200)
            with self.subTest(format=fmt):
                response = self.client.patch(self.url, body, format=fmt)
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                row = self._row()
                self.assertEqual(row.auto_sync_channel_start, 300.0)
                self.assertIsNone(row.auto_sync_channel_end)

    def test_an_unusable_final_range_keeps_the_stored_bounds(self):
        """Judged on the final merged pair. Fixed numbering counts up from the
        start, so an inverted range, or a start of 2**52 or more (which can
        count up to 2**53, where adding one no longer changes a float), leaves
        it no number: the stored bounds are kept, as on dev, without a 400.
        Equal bounds are a valid one-number range."""
        start, end = "auto_sync_channel_start", "auto_sync_channel_end"
        for stored_end, entries, expected in (
            (200, [{end: 50}], (100.0, 200.0)),
            (200, [{start: 300}], (100.0, 200.0)),
            (200, [{start: 200}], (200.0, 200.0)),
            (200, [{start: 300}, {end: 400}], (300.0, 400.0)),
            (None, [{start: 2.0**52}], (100.0, None)),
            (None, [{start: 2.0**53 - 1}], (100.0, None)),
            (None, [{start: 1e300}], (100.0, None)),
            (None, [{start: 2.0**52 - 1}], (2.0**52 - 1, None)),
        ):
            self._set(enabled=True, auto_sync_channel_start=100, auto_sync_channel_end=stored_end)
            with self.subTest(entries=entries):
                response = self._patch(*({"enabled": False, **e} for e in entries))
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                row = self._row()
                self.assertFalse(row.enabled)
                self.assertEqual((row.auto_sync_channel_start, row.auto_sync_channel_end), expected)

    def test_upload_with_odd_nested_values_still_succeeds(self):
        """The view deletes the stored playlist before it validates anything,
        so a 400 or 500 here would leave the account pointing at a deleted
        file. The end bound inverts the stored range, and each nested
        custom_properties is one jsonb or Python cannot handle; all are
        ignored while auto_channel_sync, sent alongside, is written."""
        deep = "[" * 520 + "]" * 520
        legacy = json.dumps({"xc_id": "a\x00b"})  # a JSON string, as old rows hold
        profiles = {"channel_profile_ids": [3]}
        cases = [
            ("null", profiles),
            ('{"k": "a\\u0000b"}', profiles),
            ('{"ratio": 1e400}', profiles),
            ('{"channel_profile_ids": [1e400]}', profiles),
            ('{"k": %s}' % deep, profiles),
            ('{"channel_profile_ids": [4]}', legacy),
        ]
        for index, (sent, stored_properties) in enumerate(cases):
            with self.subTest(sent=sent[:40]):
                # update(), not save(): save() would decode the legacy string.
                self._set(
                    auto_channel_sync=False,
                    auto_sync_channel_start=100,
                    auto_sync_channel_end=None,
                    custom_properties=stored_properties,
                )
                response, kept = self._upload(
                    index,
                    {
                        "channel_groups[0]channel_group": str(self.group.id),
                        "channel_groups[0]enabled": "true",
                        "channel_groups[0]auto_channel_sync": "true",
                        "channel_groups[0]auto_sync_channel_end": "99",
                        "channel_groups[0]custom_properties": sent,
                    },
                )
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertTrue(kept)
                row = self._row()
                self.assertTrue(row.auto_channel_sync)
                self.assertIsNone(row.auto_sync_channel_end)
                self.assertEqual(row.custom_properties, stored_properties)


class AccountNestedGroupSettingsTransactionTests(_AccountSetupMixin, TransactionTestCase):
    """Outside TestCase's wrapping transaction, as a real request runs."""

    client_kwargs = {"raise_request_exception": False}

    def test_a_failed_membership_write_rolls_back_every_membership(self):
        """The membership writes are all-or-nothing; the account save is not
        part of them, as on dev."""
        second = ChannelGroupM3UAccount.objects.create(
            m3u_account=self.account,
            channel_group=ChannelGroup.objects.create(name="Second"),
            enabled=True,
        )
        real_bulk_update = ChannelGroupM3UAccount.objects.bulk_update
        calls = []

        def write_one_row_then_fail(rows, fields, *args, **kwargs):
            calls.append(len(rows))
            real_bulk_update(rows[:1], fields)
            raise DatabaseError("simulated failure after the first row")

        with patch.object(
            ChannelGroupM3UAccount.objects, "bulk_update", side_effect=write_one_row_then_fail
        ):
            response = self.client.patch(
                self.url,
                {
                    "name": "Renamed",
                    "channel_groups": [
                        {"channel_group": row.channel_group_id, "enabled": False}
                        for row in (self.membership, second)
                    ],
                },
                format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
        self.assertEqual(calls, [2])
        for row in (self.membership, second):
            row.refresh_from_db()
            self.assertTrue(row.enabled)
        self.account.refresh_from_db()
        self.assertEqual(self.account.name, "Renamed")

    def test_a_failed_upload_keeps_the_replacement_file_path(self):
        """The view deletes the old playlist before the serializer runs. An
        unparseable cron_expression fails after the account save, as on dev,
        and file_path must not roll back to the deleted file."""
        nested = {
            "channel_groups[0]channel_group": str(self.group.id),
            "channel_groups[0]enabled": "true",
        }
        for index, extra in enumerate(({}, nested)):
            with self.subTest(nested=bool(extra)):
                response, kept = self._upload(index, {"cron_expression": "0 3 * *", **extra})
                self.assertEqual(response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR)
                self.assertTrue(kept)
