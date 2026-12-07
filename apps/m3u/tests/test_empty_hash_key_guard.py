"""An M3U Hash Key that names no field must never collapse a library.

Hashing no field gave every stream one digest, so a refresh kept one row
and a rehash merged every stream into one. The cache can hold the ``""``
code default while Postgres holds the real key, so callers reread storage
once and refuse when it names no field either; they never guess.
"""
import json
import os
import tempfile
from contextlib import ExitStack, contextmanager
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from rest_framework.test import APIClient

from apps.channels.models import ChannelGroup, ChannelGroupM3UAccount, Stream
from apps.m3u.models import M3UAccount
from apps.m3u.tasks import _refresh_single_m3u_account_impl
from apps.m3u.utils import UnusableHashKeyError, resolve_m3u_hash_keys
from core.models import CoreSettings, STREAM_SETTINGS_KEY
from core.tasks import rehash_streams

# Empty, blank tokens, and the pre-0020 free-text spelling of tvg_id.
UNUSABLE_KEYS = ("", " , ", "tvg-id")


def _set_global_hash_key(value):
    CoreSettings._update_group(
        STREAM_SETTINGS_KEY, "Stream Settings", {"m3u_hash_key": value}
    )


def _cached_key(value):
    """The settings cache serves ``value``; the stored row is unchanged."""
    return patch.object(CoreSettings, "get_m3u_hash_key", return_value=value)


def _mute_create_refresh(testcase):
    patcher = patch("apps.m3u.signals.refresh_m3u_groups")
    patcher.start()
    testcase.addCleanup(patcher.stop)


@contextmanager
def _stubbed_locks(acquired=()):
    """Run the real rehash without Redis; its own acquire takes ``acquired``."""
    with patch(
        "core.tasks.try_acquire_rehash_locks",
        return_value=(list(acquired), [], "own-token"),
    ), patch(
        "core.tasks.confirm_preacquired_rehash_locks",
        side_effect=lambda ids, token: (list(ids or []), []),
    ), patch(
        "core.tasks._start_rehash_lock_renewers", return_value=[]
    ), patch("core.tasks.release_rehash_locks") as release, patch(
        "core.tasks.send_websocket_update"
    ) as ws:
        yield SimpleNamespace(release=release, ws=ws)


class GenerateHashKeyGuardTests(SimpleTestCase):
    def test_a_key_list_naming_no_field_raises(self):
        for keys in ([], [""], [" "], ["bogus"], ["tvg-id"]):
            with self.subTest(keys=keys), self.assertRaises(UnusableHashKeyError):
                Stream.generate_hash_key("A", "http://a.ts", None, keys)

    def test_a_usable_key_hashes_as_before(self):
        # dev's digest: existing hashes must not move, and an unknown name
        # beside a real field is still ignored.
        self.assertEqual(
            Stream.generate_hash_key("A", "http://a.ts", None, ["bogus", "url"]),
            "9872458db6f388b4ff141c9df8c54d082cbfbb9e721ad8f9b7f75ab822729964",
        )


class RefreshTests(TransactionTestCase):
    """Drives ``_refresh_single_m3u_account_impl`` with a stubbed provider."""

    def setUp(self):
        _mute_create_refresh(self)
        _set_global_hash_key("url")
        # The refresh reads and deletes <m3u_dir>/<id>.json; use a temp dir.
        self.cache_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.cache_dir.cleanup)
        patcher = patch("apps.m3u.tasks.m3u_dir", self.cache_dir.name)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.account = M3UAccount.objects.create(
            name="Provider",
            server_url="http://example.com/playlist.m3u",
            account_type=M3UAccount.Types.STADNARD,
            is_active=True,
        )
        self.group = ChannelGroup.objects.create(name="Sports")
        ChannelGroupM3UAccount.objects.create(
            m3u_account=self.account, channel_group=self.group, enabled=True
        )

    @staticmethod
    def _entry(name):
        return {
            "name": name,
            "url": f"http://example.com/{name}.ts",
            "attributes": {"group-title": "Sports", "tvg-id": name},
        }

    def _refresh(self, names, batch_size=1500):
        streams = [self._entry(n) for n in names]
        with ExitStack() as stack:
            for ctx in (
                patch("apps.m3u.tasks.BATCH_SIZE", batch_size),
                patch(
                    "apps.m3u.tasks.refresh_m3u_groups",
                    return_value=(streams, {"Sports": self.group.id}),
                ),
                patch("apps.m3u.tasks.log_system_event"),
                patch("apps.m3u.tasks.cleanup_stale_group_relationships"),
                patch("apps.m3u.tasks.sync_auto_channels", return_value={"status": "ok"}),
                patch("apps.m3u.tasks.rollup_channel_catchup_fields"),
                patch(
                    "apps.output.streaming_chunk_cache."
                    "invalidate_output_caches_after_m3u_refresh"
                ),
            ):
                stack.enter_context(ctx)
            return _refresh_single_m3u_account_impl(self.account.id)

    def _streams(self):
        return Stream.objects.filter(m3u_account=self.account)

    def test_an_empty_cached_key_recovers_the_stored_key(self):
        """The reported bug: cache ``""``, Postgres holds the real key."""
        _set_global_hash_key("name,tvg_id")
        names = [f"Sports {i}" for i in range(6)]

        with _cached_key(""):
            self._refresh(names, batch_size=2)  # three batches

        self.assertEqual(self._streams().values("stream_hash").distinct().count(), 6)
        self.assertEqual(
            self._streams().get(name="Sports 0").stream_hash,
            Stream.generate_hash_key(
                "Sports 0", "http://example.com/Sports 0.ts", "Sports 0",
                ["name", "tvg_id"], m3u_id=self.account.id, group="Sports",
            ),
        )

    def test_an_unusable_key_refuses_and_writes_nothing(self):
        existing = Stream.objects.create(
            name="Kept",
            url="http://example.com/kept.ts",
            m3u_account=self.account,
            channel_group=self.group,
            stream_hash="a-previously-good-hash",
        )
        for key in UNUSABLE_KEYS:
            with self.subTest(key=key):
                _set_global_hash_key(key)

                result = self._refresh(["Sports 1", "Sports 2"])

                self.assertIn("Cannot refresh M3U account", result)
                self.account.refresh_from_db()
                self.assertEqual(self.account.status, M3UAccount.Status.ERROR)
                self.assertEqual(self._streams().count(), 1)
                existing.refresh_from_db()
                self.assertEqual(existing.stream_hash, "a-previously-good-hash")
                self.assertFalse(existing.is_stale)

    def test_a_refusal_drops_the_parsed_playlist(self):
        """The retry after a repair must refetch, not replay this parse."""
        path = os.path.join(self.cache_dir.name, f"{self.account.id}.json")
        with open(path, "w") as handle:
            json.dump(
                {"extinf_data": [self._entry("BeforeFix")], "groups": {"Sports": self.group.id}},
                handle,
            )
        _set_global_hash_key("")

        self._refresh(["unused: the cache is read first"])
        self.assertFalse(os.path.exists(path))

        _set_global_hash_key("url")
        self._refresh(["AfterFix"])
        self.assertEqual(list(self._streams().values_list("name", flat=True)), ["AfterFix"])


class RehashTests(TestCase):
    def setUp(self):
        _mute_create_refresh(self)
        _set_global_hash_key("name,url")
        self.account = M3UAccount.objects.create(name="Global Key", is_active=True)

    def _stream(self, name, url="http://example.com/shared.ts", stream_hash=None):
        return Stream.objects.create(
            name=name,
            url=url,
            m3u_account=self.account,
            stream_hash=stream_hash or self._hash(name, url),
        )

    def _hash(self, name, url):
        return Stream.generate_hash_key(name, url, None, ["name", "url"], m3u_id=self.account.id)

    def test_an_empty_key_list_rehashes_by_the_stored_key(self):
        """Not ``{}``, and not a guess such as ``url``: both merge A and B."""
        self._stream("Channel A")
        self._stream("Channel B")
        stale = self._stream("Old", "http://example.com/old.ts", "older-key-hash")

        with _stubbed_locks():
            rehash_streams([], account_id=self.account.id)

        self.assertEqual(self.account.streams.count(), 3)
        stale.refresh_from_db()
        self.assertEqual(stale.stream_hash, self._hash("Old", "http://example.com/old.ts"))

    def test_a_rehash_refuses_when_storage_names_no_field(self):
        """Nothing merged, the UI told, and every lock released: those handed
        over by the request and those the task took itself."""
        self._stream("Channel A")
        self._stream("Channel B")
        before = sorted(Stream.objects.values_list("id", "stream_hash"))
        _set_global_hash_key("")
        handed_over = {
            "locks_preacquired": True,
            "preacquired_lock_ids": [self.account.id],
            "preacquired_lock_token": "handed-over",
        }
        for kwargs, acquired, token in (
            (handed_over, (), "handed-over"),
            ({}, (self.account.id,), "own-token"),
        ):
            with self.subTest(token=token), _stubbed_locks(acquired) as mocks:
                result = rehash_streams([], **kwargs)

                self.assertIn("refused", result.lower())
                self.assertEqual(sorted(Stream.objects.values_list("id", "stream_hash")), before)
                payload = mocks.ws.call_args.args[2]
                self.assertEqual((payload["success"], payload["action"]), (False, "blocked"))
                mocks.release.assert_called_once_with([self.account.id], token)


class AccountOverrideClearTests(TestCase):
    """PATCH ``hash_key: ""`` queues a rehash by the inherited global key."""

    def setUp(self):
        _mute_create_refresh(self)
        User = get_user_model()
        self.client = APIClient()
        self.client.force_authenticate(
            user=User.objects.create_user(
                username="hash_key_admin",
                password="synthetic-password",
                user_level=User.UserLevel.ADMIN,
            )
        )
        self.account = M3UAccount.objects.create(
            name="Override", is_active=True, custom_properties={"hash_key": "name,url"}
        )

    def _clear(self, data=None, fmt="json"):
        """PATCH a cleared override with the account lock stubbed as free."""
        with patch(
            "apps.m3u.api_views.try_acquire_rehash_locks",
            return_value=([self.account.id], [], "handed-over"),
        ) as acquire, patch("apps.m3u.api_views.release_rehash_locks"), patch(
            "apps.m3u.api_views.rehash_streams.delay"
        ) as delay:
            response = self.client.patch(
                f"/api/m3u/accounts/{self.account.id}/",
                data or {"hash_key": ""},
                format=fmt,
            )
        self.account.refresh_from_db()
        return response, acquire, delay

    def test_an_empty_cached_global_queues_the_stored_key(self):
        _set_global_hash_key("name,tvg_id")
        with _cached_key(""):
            response, _, delay = self._clear()

        self.assertEqual(response.status_code, 200, response.content)
        self.assertNotIn("hash_key", self.account.custom_properties or {})
        self.assertEqual(delay.call_args.args[0], ["name", "tvg_id"])

    def test_a_key_made_unusable_after_the_check_still_answers_200(self):
        """The clear is saved, so a race must not turn it into a 500."""
        _set_global_hash_key("url")
        check = resolve_m3u_hash_keys

        def check_then_unset(keys):
            result = check(keys)
            _set_global_hash_key("")
            return result

        with patch(
            "apps.m3u.api_views.resolve_m3u_hash_keys", side_effect=check_then_unset
        ), self.assertLogs("apps.m3u.api_views", "WARNING"):
            response, _, delay = self._clear()

        self.assertEqual(response.status_code, 200, response.content)
        delay.assert_not_called()

    def test_an_unusable_global_refuses_the_clear_before_saving(self):
        """400 before the save, the lock or any uploaded file is touched; on
        dev this saved the clear and queued a rehash by ``[]``."""
        _set_global_hash_key("")
        upload_dir = tempfile.TemporaryDirectory()
        self.addCleanup(upload_dir.cleanup)
        old_playlist = os.path.join(upload_dir.name, "old.m3u")
        new_playlist = os.path.join(upload_dir.name, "new.m3u")
        with open(old_playlist, "w") as handle:
            handle.write("#EXTM3U\n#EXTINF:-1,Old\nhttp://old.example/a.ts\n")
        self.account.file_path = old_playlist
        self.account.save(update_fields=["file_path"])
        upload = {"hash_key": "", "file": SimpleUploadedFile("new.m3u", b"#EXTM3U\n")}

        for data, fmt in (({"hash_key": ""}, "json"), (upload, "multipart")):
            with self.subTest(fmt), patch(
                "apps.m3u.api_views.safe_upload_path", return_value=new_playlist
            ), patch("apps.m3u.api_views.os.makedirs"):
                response, acquire, delay = self._clear(data, fmt)

                self.assertEqual(response.status_code, 400, response.content)
                self.assertIn("M3U Hash Key", response.json()["detail"])
                self.assertEqual(self.account.custom_properties.get("hash_key"), "name,url")
                self.assertEqual(self.account.file_path, old_playlist)
                self.assertTrue(os.path.exists(old_playlist))
                self.assertFalse(os.path.exists(new_playlist))
                acquire.assert_not_called()
                delay.assert_not_called()
