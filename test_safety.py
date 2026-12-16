"""Offline safety tests: no real account, browser actions, or submissions."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import server as mj

TEST_FOLDER_ID = "11111111-2222-4333-8444-555555555555"
TEST_FOLDER_NAME = "Demo-Private"
TEST_OWNER = "demo_owner"


def make_test_config(base: Path) -> mj.Config:
    return mj.Config(
        folder_id=TEST_FOLDER_ID,
        folder_name=TEST_FOLDER_NAME,
        owner=TEST_OWNER,
        browser_app="Comet",
        browser_bundle_id="ai.perplexity.comet",
        output_dir=base / "downloads",
        state_dir=base / ".state",
        browser_downloads_dir=base / "browser-downloads",
    )


class ConfigValidation(unittest.TestCase):
    def test_missing_required_config_fails_fast(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(mj.ConfigError) as ctx:
                mj.load_config(env={}, root=Path(td))
            msg = str(ctx.exception)
            self.assertIn("MJ_FOLDER_ID", msg)
            self.assertIn("MJ_FOLDER_NAME", msg)
            self.assertIn("MJ_OWNER", msg)

    def test_invalid_uuid_and_injection_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(mj.ConfigError):
                mj.load_config(
                    env={
                        "MJ_FOLDER_ID": "not-a-uuid",
                        "MJ_FOLDER_NAME": TEST_FOLDER_NAME,
                        "MJ_OWNER": TEST_OWNER,
                    },
                    root=Path(td),
                )
            with self.assertRaises(mj.ConfigError):
                mj.load_config(
                    env={
                        "MJ_FOLDER_ID": TEST_FOLDER_ID,
                        "MJ_FOLDER_NAME": TEST_FOLDER_NAME,
                        "MJ_OWNER": "../bad",
                    },
                    root=Path(td),
                )
            with self.assertRaises(mj.ConfigError):
                mj.load_config(
                    env={
                        "MJ_FOLDER_ID": TEST_FOLDER_ID,
                        "MJ_FOLDER_NAME": TEST_FOLDER_NAME,
                        "MJ_OWNER": TEST_OWNER,
                        "MJ_BROWSER_APP": 'Comet"\ndo shell script "id',
                    },
                    root=Path(td),
                )

    def test_config_file_and_env_override_and_browser_presets(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "config.json").write_text(
                json.dumps(
                    {
                        "folder_id": TEST_FOLDER_ID.upper(),
                        "folder_name": TEST_FOLDER_NAME,
                        "owner": TEST_OWNER,
                        "browser_app": "Google Chrome",
                        "output_dir": "./out",
                    }
                ),
                encoding="utf-8",
            )
            cfg = mj.load_config(env={}, root=root)
            self.assertEqual(cfg.folder_id, TEST_FOLDER_ID)
            self.assertEqual(cfg.browser_app, "Google Chrome")
            self.assertEqual(cfg.browser_bundle_id, "com.google.Chrome")
            self.assertEqual(cfg.output_dir, (root / "out").resolve())

            cfg2 = mj.load_config(
                env={
                    "MJ_OWNER": "override_user",
                    "MJ_BROWSER_APP": "Brave Browser",
                },
                root=root,
            )
            self.assertEqual(cfg2.owner, "override_user")
            self.assertEqual(cfg2.browser_bundle_id, "com.brave.Browser")

    def test_cli_startup_fails_when_unconfigured(self):
        with tempfile.TemporaryDirectory() as td:
            proc = subprocess.run(
                [sys.executable, str(Path(mj.__file__).resolve())],
                cwd=td,
                env={"PATH": "/usr/bin:/bin", "MJ_CONFIG_FILE": ""},
                text=True,
                capture_output=True,
                check=False,
                timeout=10,
            )
            self.assertEqual(proc.returncode, 2)
            self.assertIn("MJ_FOLDER_ID", proc.stderr)
            self.assertIn("MJ_OWNER", proc.stderr)


class Safety(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.cfg = make_test_config(Path(self._td.name))
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True)
        mj.set_config(self.cfg)

    def tearDown(self):
        mj.set_config(None)
        self._td.cleanup()

    def test_empty_prompt_settings(self):
        clean = ["Image", "Attachments", "Styles", "Personalization"]
        for setting in ("Settings", "Settings · Relax"):
            self.assertEqual(mj.input_blockers("", [*clean, setting]), [])
        for extra in (
            [],
            ["Settings · Fast"],
            ["Settings · Turbo"],
            ["Settings · raw · Relax"],
            ["Settings · Relax · Other"],
            ["Settings", "Settings · Fast"],
        ):
            with self.subTest(extra=extra):
                self.assertTrue(mj.input_blockers("", clean + extra))
        for draft in (None, " ", "user draft"):
            self.assertTrue(mj.input_blockers(draft, [*clean, "Settings · Relax"]))
        for field in clean:
            changed = [v if v != field else v + " · Image" for v in clean]
            self.assertTrue(mj.input_blockers("", [*changed, "Settings · Relax"]))

    def test_live_edit_state_never_writes(self):
        options = [
            "Image · 4:5",
            "Attachments · Image",
            "Styles",
            "Personalization",
            "Settings · Relax",
        ]
        with (
            patch.object(mj, "auth", return_value=[]),
            patch.object(mj, "one", return_value="prompt"),
            patch.object(mj, "a", return_value=""),
            patch.object(mj, "opts", return_value=options),
            patch.object(mj, "set_prompt") as write,
        ):
            with self.assertRaisesRegex(ValueError, "Image · 4:5, Attachments · Image"):
                mj.prepare("A quiet lotus garden", "4:5")
            write.assert_not_called()

    def test_relax_dry_run_and_post_fill_guard(self):
        text = "A quiet lotus garden"
        line = mj.build(text, "4:5")
        field, send, aspect = "field", "send", "aspect"
        nodes = [field, send, aspect]
        attrs = {"Enabled": True, "DOMClassList": ["group-button"]}
        values = [
            "Image",
            "Attachments",
            "Styles",
            "Personalization",
            "Settings · Relax",
        ]
        for setting in (
            "Settings · raw · Relax",
            "Settings · Relax",
            "Settings · raw · Fast",
        ):
            after = ["Image · 4:5", *values[1:4], setting]
            with (
                self.subTest(setting=setting),
                patch.object(mj, "auth", return_value=nodes),
                patch.object(
                    mj,
                    "one",
                    side_effect=lambda ns, kind, label: {
                        "Prompt": field,
                        "Image · 4:5": aspect,
                        "": send,
                    }[label],
                ),
                patch.object(
                    mj,
                    "a",
                    side_effect=lambda el, key: attrs.get(
                        key, line if write.called else ""
                    ),
                ),
                patch.object(mj, "opts", side_effect=[values, after]),
                patch.object(mj, "set_prompt") as write,
                patch.object(mj, "view", return_value=nodes),
                patch.object(mj, "walk", return_value=nodes),
                patch.object(mj, "page", return_value="web"),
                patch.object(mj, "url", return_value=self.cfg.folder_url),
                patch.object(mj, "press") as press,
                patch.object(mj, "ledger") as ledger,
            ):
                ledger.return_value.exists.return_value = False
                if setting == "Settings · raw · Relax":
                    result = mj.imagine.__wrapped__(text, "test-relax", submit=False)
                    self.assertTrue(result["ready"])
                    self.assertFalse(result["submitted"])
                    self.assertEqual(result["owner"], TEST_OWNER)
                else:
                    with self.assertRaisesRegex(ValueError, "Could not verify"):
                        mj.imagine.__wrapped__(text, "test-relax", submit=True)
                self.assertEqual(
                    [c.args for c in write.call_args_list], [(field, line), (field, "")]
                )
                press.assert_not_called()
                ledger.return_value.open.assert_not_called()

    def test_unsafe_input(self):
        for arg in (
            "a flower --fast",
            "garden --repeat 5",
            "crop {a,b}",
            "flowers\n--turbo",
            "https://x.invalid",
        ):
            with self.assertRaises(ValueError):
                mj.build(arg, "4:5")
        self.assertTrue(mj.build("a quiet garden", "4:5").endswith("--raw --relax"))
        with self.assertRaises(ValueError):
            mj.ledger("../test")

    def test_wrong_url(self):
        for wrong in (
            "https://www.midjourney.com/imagine",
            self.cfg.folder_url + "-other",
            self.cfg.folder_url + "?test=1",
        ):
            with (
                patch.object(mj, "page", return_value=object()),
                patch.object(mj, "url", return_value=wrong),
                patch.object(mj, "press") as click,
            ):
                with self.assertRaises(ValueError):
                    mj.auth()
                click.assert_not_called()

    def test_auth_verifies_sole_owner_private_and_closes_modal(self):
        def run_auth(member_labels, access_label):
            main_nodes = ["link", "share"]
            modal_nodes = ["heading", "list", "access", "close"]
            roles = {
                "link": "AXLink",
                "share": "AXButton",
                "heading": "AXHeading",
                "list": "AXList",
                "access": "AXButton",
                "close": "AXButton",
                "t0": "AXStaticText",
                "t1": "AXStaticText",
                "t2": "AXStaticText",
            }
            titles = {
                "link": f"{TEST_FOLDER_NAME}, 0 of 0 jobs finished",
                "share": "Share",
                "heading": f"Share “{TEST_FOLDER_NAME}”",
                "access": access_label,
                "close": "Close",
            }
            values = {f"t{i}": v for i, v in enumerate(member_labels)}

            def fake_walk(e):
                if e == "web_main":
                    return main_nodes
                if e == "web_modal":
                    return modal_nodes
                if e == "list":
                    return ["list", *[f"t{i}" for i in range(len(member_labels))]]
                return []

            with (
                patch.object(mj, "view", side_effect=["web_main", "web_modal", "web_main"]),
                patch.object(mj, "walk", side_effect=fake_walk),
                patch.object(mj, "role", side_effect=lambda e: roles.get(e)),
                patch.object(mj, "title", side_effect=lambda e: titles.get(e, "")),
                patch.object(
                    mj,
                    "url",
                    side_effect=lambda e: self.cfg.folder_url if e == "link" else "",
                ),
                patch.object(mj, "a", side_effect=lambda e, k: values.get(e)),
                patch.object(mj, "press") as press,
                patch.object(mj.time, "sleep"),
            ):
                try:
                    mj.auth()
                    return True, press.call_args_list
                except ValueError:
                    return False, press.call_args_list

        ok, calls = run_auth(
            [TEST_OWNER, "you", "Owner"], "GENERAL ACCESS Private Only people with access"
        )
        self.assertTrue(ok)
        self.assertEqual([c.args for c in calls], [("share",), ("close",)])

        ok, calls = run_auth(
            ["other_user", "you", "Owner"], "GENERAL ACCESS Private Only people with access"
        )
        self.assertFalse(ok)
        self.assertEqual([c.args for c in calls], [("share",), ("close",)])

        ok, calls = run_auth(
            [TEST_OWNER, "you", "Owner"], "GENERAL ACCESS Anyone with the link"
        )
        self.assertFalse(ok)
        self.assertEqual([c.args for c in calls], [("share",), ("close",)])

    def test_download_rejects_unrecorded_job(self):
        job_id = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
        with (
            patch.object(mj, "auth", return_value=[]),
            patch.object(mj, "jobs", return_value={job_id: {0: "el"}}),
            patch.object(mj, "get_image") as fetch,
        ):
            with self.assertRaisesRegex(ValueError, "Unrecognized job"):
                mj.download.__wrapped__(job_id, 1)
            fetch.assert_not_called()

    def test_imagine_duplicate_and_pending_guards(self):
        text = "A quiet lotus garden"
        line = mj.build(text, "4:5")
        rec = {
            "request": "req-1",
            "digest": mj.hashlib.sha256(line.encode()).hexdigest(),
            "status": "pending",
            "previous": [],
            "prefix": text[:72],
            "aspect": "4:5",
        }
        (self.cfg.state_dir / "req-1.json").write_text(json.dumps(rec))

        same = mj.imagine.__wrapped__(text, "req-1", aspect="4:5", submit=True)
        self.assertTrue(same["duplicate"])
        self.assertFalse(same["submitted"])

        with self.assertRaisesRegex(ValueError, "different prompt"):
            mj.imagine.__wrapped__("A completely different prompt", "req-1", aspect="4:5")

    def test_release_pending_requires_confirmation(self):
        rec = {
            "request": "req-unbound",
            "digest": "abc",
            "status": "pending",
            "previous": [],
            "prefix": "A quiet lotus garden",
            "aspect": "4:5",
        }
        path = self.cfg.state_dir / "req-unbound.json"
        path.write_text(json.dumps(rec))

        with self.assertRaisesRegex(ValueError, "Not an unbound pending request"):
            mj.release_pending.__wrapped__("req-unbound", confirm_not_submitted=False)

        with (
            patch.object(mj, "auth", return_value=[]),
            patch.object(
                mj,
                "observe",
                return_value={"request": "req-unbound", "status": "pending", "page_status": [], "new_jobs": 0},
            ),
        ):
            closed = mj.release_pending.__wrapped__("req-unbound", confirm_not_submitted=True)
            self.assertEqual(closed["status"], "closed")
            self.assertEqual(json.loads(path.read_text())["status"], "closed")

    def test_in_progress(self):
        with (
            patch.object(mj, "view", return_value="web"),
            patch.object(mj, "walk", return_value=["rerun", "sidebar"]),
            patch.object(
                mj, "jobs", return_value={"test": dict.fromkeys(range(4), "thumb")}
            ),
            patch.object(
                mj,
                "role",
                side_effect=lambda e: "AXButton" if e == "rerun" else "AXLink",
            ),
            patch.object(mj, "url", return_value=self.cfg.folder_url),
            patch.object(mj, "a", return_value=True),
            patch.object(
                mj,
                "title",
                side_effect=lambda e: {
                    "thumb": "a test prompt",
                    "sidebar": f"{TEST_FOLDER_NAME}, 0 of 1 jobs finished",
                    "rerun": "Rerun",
                }[e],
            ),
        ):
            req = {"request": "test1", "prefix": "a test prompt", "previous": []}
            self.assertEqual(mj.observe(req)["status"], "pending")
            with patch.object(
                mj,
                "title",
                side_effect=lambda e: {
                    "thumb": "a test prompt",
                    "sidebar": f"{TEST_FOLDER_NAME}, 1 of 1 jobs finished",
                    "rerun": "Rerun",
                }[e],
            ):
                self.assertEqual(mj.observe(req)["status"], "complete")

    def test_observe_fullwidth_colon_normalized(self):
        with (
            patch.object(mj, "view", return_value="web"),
            patch.object(mj, "walk", return_value=["rerun", "sidebar"]),
            patch.object(
                mj, "jobs", return_value={"job10": dict.fromkeys(range(4), "thumb")}
            ),
            patch.object(
                mj,
                "role",
                side_effect=lambda e: "AXButton" if e == "rerun" else "AXLink",
            ),
            patch.object(mj, "url", return_value=self.cfg.folder_url),
            patch.object(mj, "a", return_value=True),
            patch.object(
                mj,
                "title",
                side_effect=lambda e: {
                    "thumb": "商业静物摄影，瓶身标签:大树与白鹿",
                    "sidebar": f"{TEST_FOLDER_NAME}, 1 of 1 jobs finished",
                    "rerun": "Rerun",
                }[e],
            ),
        ):
            req = {"request": "cn10", "prefix": "商业静物摄影，瓶身标签：大树", "previous": []}
            res = mj.observe(req)
            self.assertEqual(res["status"], "complete")
            self.assertEqual(res["job"], "job10")
            mismatch = {
                "request": "cn11",
                "prefix": "另一段完全不匹配的提示词：大树",
                "previous": [],
            }
            self.assertEqual(mj.observe(mismatch)["status"], "pending")


if __name__ == "__main__":
    unittest.main()
