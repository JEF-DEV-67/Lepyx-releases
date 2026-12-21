from copy import deepcopy
from datetime import datetime
import json
import unittest
from unittest.mock import patch, MagicMock
import release_push as push

NOW = 1_800_000_000


def fixture(beta=True, code=40, rid=10):
    v = "1.8.0-beta.9" if beta else "1.8.0"
    assets = []
    for i, abi in enumerate(sorted(push.ABIS)):
        name = f"App-{v}-vc{code}-{abi}.apk"
        assets.append({"name": name, "size": 100, "state": "uploaded", "digest": "sha256:" + "a"*64,
                       "id": rid*10+i, "browser_download_url":
                       f"https://github.com/{push.REPO}/releases/download/v{v}/{name}"})
    return {"id": rid, "tag_name": f"v{v}", "name": "App", "prerelease": beta, "draft": False,
            "body": "Teste", "assets": assets, "published_at": datetime.fromtimestamp(
                NOW - 10, __import__("datetime").timezone.utc).isoformat()}


def prepare(r, catalog=None, latest=None, now=NOW):
    return push.prepare(r, [r] if catalog is None else catalog,
                        r if latest is None else latest, check=lambda _: None, now=now)


class Sender(unittest.TestCase):
    def test_contract(self):
        for beta, channel in [(True, "beta"), (False, "stable")]:
            r = fixture(beta)
            msg = prepare(r)["message"]
            self.assertEqual("nabbit_android_"+channel, msg["topic"])
            self.assertEqual({"type": "android-release-v1", "channel": channel, "package": "com.nabbit.app",
                              "version": r["tag_name"][1:], "versionCode": "40",
                              "publishedAt": str(NOW-10)}, msg["data"])
            self.assertNotIn("notification", msg)
            self.assertNotIn("notification", msg["android"])
            self.assertEqual("HIGH", msg["android"]["priority"])
            self.assertEqual("86400s", msg["android"]["ttl"])
            self.assertEqual(msg["topic"], msg["android"]["collapseKey"])
            self.assertEqual("com.nabbit.app", msg["android"]["restrictedPackageName"])

    def test_draft_stale_malformed_or_misclassified(self):
        for invalid in [{"draft": True}, {"prerelease": False}, {"name": " "}, {"body": ""}, {"body": None},
                        {"tag_name": "v1.8.0-rc.9"}, {"tag_name": "v1.8.0-beta.9/../"}]:
            with self.assertRaises(ValueError):
                prepare(fixture() | invalid)
        for now in (NOW+86400, NOW-7200):
            with self.assertRaises(ValueError):
                prepare(fixture(), now=now)

    def test_wrong_or_missing_asset(self):
        for change in [{"state": "starter"}, {"size": 0}, {"digest": None}, {"digest": "sha256:bad"},
                       {"browser_download_url": "https://example.invalid/outro.apk"}]:
            r = fixture()
            r["assets"][0].update(change)
            with self.assertRaises(ValueError):
                prepare(r)
        for attrs in [[], fixture()["assets"][:1], fixture()["assets"][:1]*2,
                      fixture()["assets"][:1] + fixture(code=41)["assets"][1:]]:
            with self.assertRaises(ValueError):
                prepare(fixture() | {"assets": attrs})

    def test_catalog_and_latest_must_be_ready(self):
        r = fixture(False)
        bad = deepcopy(r)
        bad["assets"][1]["state"] = "starter"
        for catalog, latest in [([], r), ([bad], r), ([r], bad), ([r], fixture(False, rid=11))]:
            with self.assertRaises(ValueError):
                prepare(r, catalog, latest)

    def test_late_run_cannot_announce_old_release(self):
        for beta in (True, False):
            r = fixture(beta)
            for code in (40, 41):
                with self.assertRaises(ValueError):
                    prepare(r, [r, fixture(beta, code, rid=11)])
        stable = fixture(False)
        self.assertEqual("stable", prepare(stable, [stable, fixture(True, 42, 11)])["message"]["data"]["channel"])

    def test_inaccessible_bytes_block_send(self):
        r = fixture()
        def broken(a):
            raise ValueError("indisponível")
        with self.assertRaises(ValueError):
            push.prepare(r, [r], None, check=broken, now=NOW)

    @patch("release_push.urlopen")
    def test_fcm_request(self, open_url):
        project = "demo-nabbit"
        response = MagicMock()
        response.read.return_value = b'{"name":"projects/demo-nabbit/messages/test"}'
        open_url.return_value.__enter__.return_value = response
        payload = prepare(fixture())
        push.send(payload, project, "ficticio")
        request = open_url.call_args.args[0]
        self.assertEqual("POST", request.get_method())
        self.assertEqual("https://fcm.googleapis.com/v1/projects/demo-nabbit/messages:send", request.full_url)
        self.assertEqual("Bearer ficticio", request.get_header("Authorization"))
        self.assertEqual(payload, json.loads(request.data))

    @patch("release_push.send")
    @patch("release_push.get")
    @patch("release_push.time.sleep")
    def test_published_waits_for_catalog_and_sends_once(self, sleep, get, send):
        r = fixture()
        get.side_effect = [r, [], r, [r]]
        event = json.dumps({"action": "published", "release": r})
        env = {"GITHUB_REPOSITORY": push.REPO, "GITHUB_EVENT_NAME": "release", "GITHUB_EVENT_PATH": "event.json",
               "FIREBASE_PROJECT_ID": "demo-nabbit", "FCM_ACCESS_TOKEN": "ficticio"}
        with (patch("sys.argv", ["test", "--release-id", "10", "--send"]),
              patch.dict("os.environ", env), patch("release_push.Path.read_text", return_value=event),
              patch("release_push.time.time", return_value=NOW),
              patch("release_push.urlopen") as url):
            response = url.return_value.__enter__.return_value
            response.read.return_value = b"PK\x03\x04"
            response.status = 206
            response.headers = {"Content-Range": "bytes 0-3/100"}
            push.main()
        self.assertEqual(2, url.call_count)
        self.assertEqual(2, sleep.call_count)
        send.assert_called_once_with(prepare(r), "demo-nabbit", "ficticio")

    @patch("release_push.send")
    @patch("release_push.get")
    def test_event_id_wrong_action_or_draft_never_send(self, get, send):
        r = fixture()
        for action, release in [("published", r | {"draft": True}), ("edited", r), ("published", r | {"id": 11})]:
            event = json.dumps({"action": action, "release": release})
            env = {"GITHUB_REPOSITORY": push.REPO, "GITHUB_EVENT_NAME": "release", "GITHUB_EVENT_PATH": "event.json"}
            with (patch("sys.argv", ["test", "--release-id", "10", "--send"]),
                  patch.dict("os.environ", env), patch("release_push.Path.read_text", return_value=event),
                  self.assertRaises(ValueError)):
                push.main()
        get.assert_not_called()
        send.assert_not_called()

    @patch("release_push.send")
    @patch("release_push.get")
    def test_default_is_dry_run_and_unrelated_events_cannot_send(self, get, send):
        r = fixture()
        get.side_effect = [r, [r]]
        with patch("sys.argv", ["test", "--release-id", "10"]), patch("release_push.prepare", return_value={"message": {"data": {}}}):
            push.main()
        with patch("sys.argv", ["test", "--release-id", "10", "--send"]), patch.dict(
                "os.environ", {"GITHUB_REPOSITORY": push.REPO, "GITHUB_EVENT_NAME": "push"}):
            with self.assertRaises(ValueError):
                push.main()
        send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
