"""Offline safety tests: no real account, browser actions, or submissions."""

import dataclasses
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import time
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
            "a quiet garden --turbo",
            "a quiet garden --draft",
            "a quiet garden --stealth",
            "a quiet garden --p abc1234 --fast",
            "a quiet garden --sref 123456 --turbo",
            "garden --repeat 5",
            "a quiet garden --unknown 1",
            "a quiet garden --sw 100",
            "a quiet garden --sv 4",
            "a quiet garden --iw 2",
            "a quiet garden --cref abc1234",
            "a quiet garden --version 9",
            "a quiet garden --style raw",
            "a quiet garden --thinking",
            "a quiet garden --FAST",
            "a quiet garden ---fast",
            "a quiet garden --",
            "a quiet garden —fast",
            "a quiet garden –turbo",
            "a quiet garden--p abc1234",
            "--p abc1234 --ar 21:9",
            "short --p abc1234",
            "crop {a,b}",
            "flowers\n--turbo",
            "https://x.invalid",
        ):
            with self.subTest(arg=arg):
                with self.assertRaises(ValueError):
                    mj.build(arg, "4:5")
        self.assertTrue(mj.build("a quiet garden", "4:5").endswith("--raw --relax"))
        with self.assertRaises(ValueError):
            mj.ledger("../test")

    def test_whitelisted_parameters_allowed(self):
        for aspect in ("4:5", "3:4", "2:3", "1:1", "3:2", "16:9", "9:16", "21:9"):
            with self.subTest(aspect=aspect):
                line = mj.build("A quiet lotus garden", aspect)
                self.assertEqual(
                    line, f"A quiet lotus garden --ar {aspect} --raw --relax"
                )

        full = mj.build(
            "A cinematic obsidian monolith in mist "
            "--ar 21:9 --raw --p abc1234::1 def5678::2 "
            "--sref 1234567890::2 2345678901::0.5 --s 220 --exp 15 --v 9",
            "4:5",
        )
        self.assertEqual(
            full,
            "A cinematic obsidian monolith in mist "
            "--p abc1234::1 def5678::2 --sref 1234567890::2 2345678901::0.5 "
            "--s 220 --exp 15 --v 9 --ar 21:9 --raw --relax",
        )

        alt = mj.build(
            "A quiet lotus garden --profile prof01 mb02 --sref style_code_1 "
            "--stylize 1000 --exp 0 --v 8.2 --relax",
            "4:5",
        )
        self.assertEqual(
            alt,
            "A quiet lotus garden --profile prof01 mb02 --sref style_code_1 "
            "--stylize 1000 --exp 0 --v 8.2 --ar 4:5 --raw --relax",
        )

        bounds = mj.build("A quiet lotus garden --s 0 --exp 100", "21:9")
        self.assertEqual(
            bounds, "A quiet lotus garden --s 0 --exp 100 --ar 21:9 --raw --relax"
        )

        parsed = mj.parse_prompt("A quiet lotus garden --p abc1234 --ar 21:9", "4:5")
        self.assertEqual(parsed["body"], "A quiet lotus garden")
        self.assertEqual(parsed["aspect"], "21:9")

    def test_parameter_value_validation(self):
        bad_cases = (
            ("A quiet lotus garden --s -1", "4:5"),
            ("A quiet lotus garden --s 1001", "4:5"),
            ("A quiet lotus garden --s 100.5", "4:5"),
            ("A quiet lotus garden --s abc", "4:5"),
            ("A quiet lotus garden --s", "4:5"),
            ("A quiet lotus garden --stylize 1001", "4:5"),
            ("A quiet lotus garden --stylize -5", "4:5"),
            ("A quiet lotus garden --exp -1", "4:5"),
            ("A quiet lotus garden --exp 101", "4:5"),
            ("A quiet lotus garden --exp 10.5", "4:5"),
            ("A quiet lotus garden --exp high", "4:5"),
            ("A quiet lotus garden --exp", "4:5"),
            ("A quiet lotus garden --v 7", "4:5"),
            ("A quiet lotus garden --v 8", "4:5"),
            ("A quiet lotus garden --v 8.1", "4:5"),
            ("A quiet lotus garden --v 9.0", "4:5"),
            ("A quiet lotus garden --v 10", "4:5"),
            ("A quiet lotus garden --v niji", "4:5"),
            ("A quiet lotus garden --v", "4:5"),
            ("A quiet lotus garden --ar 4:3", "4:5"),
            ("A quiet lotus garden --ar 5:4", "4:5"),
            ("A quiet lotus garden --ar", "4:5"),
            ("A quiet lotus garden", "4:3"),
            ("A quiet lotus garden --ar 21:9", "4:3"),
            ("A quiet lotus garden --p", "4:5"),
            ("A quiet lotus garden --profile", "4:5"),
            ("A quiet lotus garden --sref", "4:5"),
            ("A quiet lotus garden --sref https://example.com/a.png", "4:5"),
            ("A quiet lotus garden --sref example.com/a.png", "4:5"),
            ("A quiet lotus garden --p https://example.com/a.png", "4:5"),
            ("A quiet lotus garden --sref 123456::0", "4:5"),
            ("A quiet lotus garden --sref 123456::-2", "4:5"),
            ("A quiet lotus garden --sref 123456::1001", "4:5"),
            ("A quiet lotus garden --sref 123456::abc", "4:5"),
            ("A quiet lotus garden --sref 123456::", "4:5"),
            ("A quiet lotus garden --sref ::2", "4:5"),
            ("A quiet lotus garden --p abc--fast", "4:5"),
            ("A quiet lotus garden --sref 123--turbo", "4:5"),
            ("A quiet lotus garden --p -abc", "4:5"),
            ("A quiet lotus garden --sref " + " ".join(str(i) for i in range(11)), "4:5"),
            ("A quiet lotus garden --raw true", "4:5"),
            ("A quiet lotus garden --relax fast", "4:5"),
            ("A quiet lotus garden --s 100 --stylize 200", "4:5"),
            ("A quiet lotus garden --p abc1234 --profile def5678", "4:5"),
            ("A quiet lotus garden --ar 16:9 --ar 21:9", "4:5"),
            ("A quiet lotus garden --v 9 --v 8.2", "4:5"),
            ("A quiet lotus garden --raw --raw", "4:5"),
        )
        for text, aspect in bad_cases:
            with self.subTest(text=text, aspect=aspect):
                with self.assertRaises(ValueError):
                    mj.build(text, aspect)

    def test_post_fill_guard_with_whitelisted_params_and_21_9(self):
        text = "A cinematic dark ocean horizon --ar 21:9 --p abc1234 --sref 123456::2 --s 200 --exp 15 --v 9"
        parsed = mj.parse_prompt(text, "4:5")
        line = parsed["line"]
        field, send, aspect_btn = "field", "send", "aspect"
        nodes = [field, send, aspect_btn]
        attrs = {"Enabled": True, "DOMClassList": ["group-button"]}
        before = [
            "Image",
            "Attachments",
            "Styles",
            "Personalization",
            "Settings · Relax",
        ]
        good_after = [
            "Image · 21:9",
            "Attachments",
            "Styles · 1",
            "Personalization · 1",
            "Settings · v9 · raw · Relax",
        ]
        bad_afters = (
            [
                "Image · 21:9",
                "Attachments · Image",
                "Styles · 1",
                "Personalization · 1",
                "Settings · v9 · raw · Relax",
            ],
            [
                "Image · 21:9",
                "Attachments",
                "Styles · 1",
                "Personalization · 1",
                "Settings · v9 · raw · Fast",
            ],
            [
                "Image · 21:9",
                "Attachments",
                "Styles · 1",
                "Personalization · 1",
                "Settings · v9 · raw · Turbo",
            ],
            [
                "Image · 21:9",
                "Attachments",
                "Styles · 1",
                "Personalization · 1",
                "Settings · v9 · Relax",
            ],
            [
                "Image · 4:5",
                "Attachments",
                "Styles · 1",
                "Personalization · 1",
                "Settings · v9 · raw · Relax",
            ],
        )
        for after in (good_after, *bad_afters):
            with (
                self.subTest(after=after),
                patch.object(mj, "auth", return_value=nodes),
                patch.object(
                    mj,
                    "one",
                    side_effect=lambda ns, kind, label: {
                        "Prompt": field,
                        "Image · 21:9": aspect_btn,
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
                patch.object(mj, "opts", side_effect=[before, after]),
                patch.object(mj, "set_prompt") as write,
                patch.object(mj, "view", return_value=nodes),
                patch.object(mj, "walk", return_value=nodes),
                patch.object(mj, "page", return_value="web"),
                patch.object(mj, "url", return_value=self.cfg.folder_url),
                patch.object(mj, "press") as press,
                patch.object(mj, "ledger") as ledger,
            ):
                ledger.return_value.exists.return_value = False
                if after is good_after:
                    result = mj.imagine.__wrapped__(text, "test-21-9", submit=False)
                    self.assertTrue(result["ready"])
                    self.assertFalse(result["submitted"])
                    self.assertEqual(result["owner"], TEST_OWNER)
                else:
                    with self.assertRaisesRegex(ValueError, "Could not verify"):
                        mj.imagine.__wrapped__(text, "test-21-9", submit=False)
                self.assertEqual(
                    [c.args for c in write.call_args_list], [(field, line), (field, "")]
                )
                press.assert_not_called()
                ledger.return_value.open.assert_not_called()

        plain_parsed = mj.parse_prompt("A quiet lotus garden", "4:5")
        self.assertFalse(
            mj.verify_post_fill(
                [
                    "Image · 4:5",
                    "Attachments",
                    "Styles · 1",
                    "Personalization",
                    "Settings · raw · Relax",
                ],
                plain_parsed,
            )
        )
        self.assertFalse(
            mj.verify_post_fill(
                [
                    "Image · 4:5",
                    "Attachments",
                    "Styles",
                    "Personalization · 1",
                    "Settings · raw · Relax",
                ],
                plain_parsed,
            )
        )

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


class _FakeNode:
    """Minimal hashable AX node mock with parent/children wiring."""

    def __init__(self, role: str, children=None, **attrs):
        self.attrs = {"Role": role, **attrs}
        self.children = list(children or [])
        self.attrs["Children"] = self.children
        self.attrs.setdefault("Parent", None)
        for child in self.children:
            child.attrs["Parent"] = self


class _FakeNSURL:
    def __init__(self, value: str):
        self._value = value

    def absoluteString(self) -> str:
        return self._value


def _fake_a(node, key):
    if isinstance(node, _FakeNode):
        return node.attrs.get(key)
    return None


def make_safari_config(
    base: Path,
    browser_app: str = "Safari",
    browser_bundle_id: str | None = "com.apple.Safari",
) -> mj.Config:
    return mj.Config(
        folder_id=TEST_FOLDER_ID,
        folder_name=TEST_FOLDER_NAME,
        owner=TEST_OWNER,
        browser_app=browser_app,
        browser_bundle_id=browser_bundle_id,
        output_dir=base / "downloads",
        state_dir=base / ".state",
        browser_downloads_dir=base / "browser-downloads",
    )


class SafariSupport(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.base = Path(self._td.name)
        self.cfg = make_safari_config(self.base)
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True)
        mj.set_config(self.cfg)

    def tearDown(self):
        mj.set_config(None)
        self._td.cleanup()

    def test_safari_browser_registry_and_engine_classification(self):
        base_env = {
            "MJ_FOLDER_ID": TEST_FOLDER_ID,
            "MJ_FOLDER_NAME": TEST_FOLDER_NAME,
            "MJ_OWNER": TEST_OWNER,
        }
        for app_name, expected_bundle in (
            ("Safari", "com.apple.Safari"),
            ("safari", "com.apple.Safari"),
            ("Safari Technology Preview", "com.apple.SafariTechnologyPreview"),
        ):
            with self.subTest(app=app_name):
                cfg = mj.load_config(
                    env={**base_env, "MJ_BROWSER_APP": app_name}, root=self.base
                )
                self.assertEqual(cfg.browser_bundle_id, expected_bundle)
                self.assertTrue(cfg.is_safari)
                self.assertEqual(cfg.browser_engine, "safari")

        custom_safari = mj.load_config(
            env={
                **base_env,
                "MJ_BROWSER_APP": "CustomBrowser",
                "MJ_BROWSER_BUNDLE_ID": "com.apple.Safari",
            },
            root=self.base,
        )
        self.assertTrue(custom_safari.is_safari)
        self.assertEqual(custom_safari.browser_engine, "safari")

        chrome_override = mj.load_config(
            env={
                **base_env,
                "MJ_BROWSER_APP": "Safari",
                "MJ_BROWSER_BUNDLE_ID": "com.google.Chrome",
            },
            root=self.base,
        )
        self.assertFalse(chrome_override.is_safari)
        self.assertEqual(chrome_override.browser_engine, "chromium")

        for chromium_app in (
            "Comet",
            "Google Chrome",
            "Chrome",
            "Brave Browser",
            "Brave",
            "Microsoft Edge",
            "Edge",
            "Chromium",
            "Vivaldi",
            "Arc",
        ):
            with self.subTest(chromium=chromium_app):
                cfg = mj.load_config(
                    env={**base_env, "MJ_BROWSER_APP": chromium_app}, root=self.base
                )
                self.assertFalse(cfg.is_safari)
                self.assertEqual(cfg.browser_engine, "chromium")

    def test_applescript_builders_safari_vs_chromium(self):
        safari_open = mj.build_open_tab_applescript(self.cfg)
        self.assertIn('tell application id "com.apple.Safari"', safari_open)
        self.assertIn(
            "if (exists document of w) and (exists current tab of w) then", safari_open
        )
        self.assertIn(
            "make new document with properties {URL:item 1 of args}", safari_open
        )
        self.assertIn(
            "set current tab to (make new tab with properties {URL:item 1 of args})",
            safari_open,
        )
        self.assertNotIn("active tab index", safari_open)
        self.assertNotIn("active tab", safari_open)

        safari_url = mj.build_get_url_applescript(self.cfg)
        self.assertIn('tell application id "com.apple.Safari"', safari_url)
        self.assertIn("return URL of current tab of targetWindow", safari_url)
        self.assertNotIn("active tab", safari_url)

        safari_ident = mj.build_get_tab_identity_applescript(self.cfg)
        self.assertIn('tell application id "com.apple.Safari"', safari_ident)
        self.assertIn("name of targetWindow", safari_ident)
        self.assertIn("name of current tab of targetWindow", safari_ident)
        self.assertIn("URL of current tab of targetWindow", safari_ident)
        self.assertNotIn("active tab", safari_ident)

        stp_cfg = make_safari_config(
            self.base,
            browser_app="Safari Technology Preview",
            browser_bundle_id="com.apple.SafariTechnologyPreview",
        )
        self.assertIn(
            'tell application id "com.apple.SafariTechnologyPreview"',
            mj.build_open_tab_applescript(stp_cfg),
        )

        chromium_cfg = make_test_config(self.base)
        chromium_open = mj.build_open_tab_applescript(chromium_cfg)
        self.assertIn('tell application id "ai.perplexity.comet"', chromium_open)
        self.assertIn('if (count of windows) is 0 then error "Open Comet"', chromium_open)
        self.assertIn(
            "set newPage to make new tab with properties {URL:item 1 of args}",
            chromium_open,
        )
        self.assertIn("set active tab index to count of tabs", chromium_open)
        self.assertNotIn("current tab", chromium_open)
        self.assertNotIn("make new document", chromium_open)

        chromium_url = mj.build_get_url_applescript(chromium_cfg)
        self.assertIn("return URL of active tab of front window", chromium_url)
        self.assertNotIn("current tab", chromium_url)

        bad_cfg = make_safari_config(
            self.base, browser_app='Safari"\nquit', browser_bundle_id=None
        )
        with self.assertRaises(ValueError):
            mj.build_open_tab_applescript(bad_cfg)

    def test_safari_applescript_compiles_with_osacompile(self):
        if not (
            Path("/usr/bin/osacompile").is_file()
            and Path("/Applications/Safari.app").exists()
        ):
            self.skipTest("osacompile or Safari.app not available")
        for label, src in (
            ("open_tab", mj.build_open_tab_applescript(self.cfg)),
            ("get_url", mj.build_get_url_applescript(self.cfg)),
            ("get_tab_identity", mj.build_get_tab_identity_applescript(self.cfg)),
        ):
            with self.subTest(script=label):
                out_scpt = self.base / f"{label}.scpt"
                proc = subprocess.run(
                    ["/usr/bin/osacompile", "-o", str(out_scpt)],
                    input=src,
                    text=True,
                    capture_output=True,
                    check=False,
                    timeout=10,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_fresh_dispatches_safari_open_tab_script(self):
        with (
            patch.object(mj.subprocess, "run") as run_mock,
            patch.object(mj, "wait_for", return_value=True),
            patch.object(mj.time, "sleep"),
        ):
            run_mock.return_value = subprocess.CompletedProcess(
                args=[], returncode=0, stdout="", stderr=""
            )
            mj.fresh()
            run_mock.assert_called_once()
            cmd = run_mock.call_args.args[0]
            self.assertEqual(cmd[0], "/usr/bin/osascript")
            self.assertEqual(cmd[1], "-e")
            self.assertIn("set current tab to", cmd[2])
            self.assertIn("make new document with properties", cmd[2])
            self.assertNotIn("active tab index", cmd[2])
            self.assertEqual(cmd[3], self.cfg.folder_url)

    def test_safari_ax_title_child_static_text_and_textarea_label(self):
        heading = _FakeNode(
            "AXHeading",
            Title="",
            children=[
                _FakeNode("AXStaticText", Value="Share “"),
                _FakeNode("AXStaticText", Value=TEST_FOLDER_NAME),
                _FakeNode("AXStaticText", Value="”"),
            ],
        )
        folder_link = _FakeNode(
            "AXLink",
            Title="",
            Description="",
            URL=_FakeNSURL(self.cfg.folder_url),
            children=[
                _FakeNode("AXStaticText", Value=TEST_FOLDER_NAME),
                _FakeNode("AXStaticText", Value="0 of 0 jobs finished"),
            ],
        )
        access_btn = _FakeNode(
            "AXButton",
            Title="",
            Description="",
            children=[
                _FakeNode("AXStaticText", Value="GENERAL ACCESS"),
                _FakeNode("AXStaticText", Value="Private"),
                _FakeNode("AXStaticText", Value="Only people with access"),
            ],
        )
        send_btn = _FakeNode(
            "AXButton",
            Title="",
            Description="",
            Help="Submit prompt",
            Enabled=True,
            DOMClassList=["group-button"],
            children=[_FakeNode("AXImage")],
        )
        label_node = _FakeNode("AXStaticText", Value="Prompt")
        textarea = _FakeNode(
            "AXTextArea",
            Title="",
            Description="",
            TitleUIElement=label_node,
            Value="user draft must never leak into title",
        )
        popup = _FakeNode("AXPopUpButton", Title="", Description="", Value="Image · 4:5")

        with patch.object(mj, "a", side_effect=_fake_a):
            self.assertEqual(mj.title(heading), f"Share “{TEST_FOLDER_NAME}”")
            self.assertEqual(
                mj.title(folder_link), f"{TEST_FOLDER_NAME} 0 of 0 jobs finished"
            )
            self.assertTrue(
                mj._matches_folder_link(mj.title(folder_link), TEST_FOLDER_NAME)
            )
            self.assertEqual(mj.url(folder_link), self.cfg.folder_url)
            self.assertEqual(
                mj.title(access_btn), "GENERAL ACCESS Private Only people with access"
            )
            self.assertEqual(mj.title(send_btn), "")
            self.assertEqual(mj.title(textarea), "Prompt")
            self.assertEqual(mj.title(popup), "Image · 4:5")

    def test_safari_url_extraction_and_applescript_fallback(self):
        web_with_url = _FakeNode("AXWebArea", URL=_FakeNSURL(self.cfg.folder_url))
        web_with_doc = _FakeNode(
            "AXWebArea", URL=None, Document=_FakeNSURL(self.cfg.folder_url)
        )
        web_detached = _FakeNode("AXWebArea", URL=None, Document=None)

        web_bound = _FakeNode(
            "AXWebArea", URL=None, Document=None, Title="Midjourney"
        )
        win = _FakeNode(
            "AXWindow",
            Subrole="AXStandardWindow",
            Title="Midjourney",
            children=[_FakeNode("AXTabGroup", children=[web_bound])],
        )
        app = _FakeNode(
            "AXApplication",
            FocusedWindow=win,
            MainWindow=win,
            Windows=[win],
            children=[win],
        )
        _ = app  # keeps parent reference wired via _FakeNode

        with (
            patch.object(mj, "a", side_effect=_fake_a),
            patch.object(
                mj,
                "get_current_tab_identity",
                return_value=(1, "Midjourney", "Midjourney", self.cfg.folder_url),
            ) as fallback,
        ):
            self.assertEqual(mj.page_url(web_with_url), self.cfg.folder_url)
            fallback.assert_not_called()

            self.assertEqual(mj.page_url(web_with_doc), self.cfg.folder_url)
            fallback.assert_not_called()

            # Detached web node with no verified AXStandardWindow fails closed
            self.assertEqual(mj.page_url(web_detached), "")
            fallback.assert_not_called()

            # Bound unique foreground AXStandardWindow with matching title succeeds
            self.assertEqual(mj.page_url(web_bound), self.cfg.folder_url)
            fallback.assert_called_once()

        with (
            patch.object(mj, "a", side_effect=_fake_a),
            patch.object(mj, "page", return_value=web_bound),
            patch.object(
                mj, "get_current_tab_identity", side_effect=RuntimeError("denied")
            ),
        ):
            self.assertEqual(mj.page_url(web_bound), "")
            with self.assertRaisesRegex(ValueError, "Please open"):
                mj.view()

        mj.set_config(make_test_config(self.base))
        with (
            patch.object(mj, "a", side_effect=_fake_a),
            patch.object(mj, "get_current_tab_identity") as fallback,
        ):
            self.assertEqual(mj.page_url(web_bound), "")
            fallback.assert_not_called()

    def test_safari_web_area_selection_ignores_extension_sidebar(self):
        ext_web = _FakeNode(
            "AXWebArea", URL=_FakeNSURL("safari-web-extension://ext-id/sidebar.html")
        )
        mj_web = _FakeNode("AXWebArea", URL=_FakeNSURL(self.cfg.folder_url))
        win = _FakeNode(
            "AXWindow",
            Subrole="AXStandardWindow",
            children=[
                _FakeNode("AXSplitGroup", children=[ext_web, _FakeNode("AXTabGroup", children=[mj_web])])
            ],
        )
        with (
            patch.object(mj, "window", return_value=win),
            patch.object(mj, "a", side_effect=_fake_a),
        ):
            self.assertIs(mj.page(), mj_web)

    def test_safari_share_modal_list_stripped_sole_owner_and_collaborators(self):
        def build_main_web():
            return _FakeNode(
                "AXWebArea",
                URL=_FakeNSURL(self.cfg.folder_url),
                children=[
                    _FakeNode(
                        "AXLink",
                        URL=_FakeNSURL(self.cfg.folder_url),
                        children=[_FakeNode("AXStaticText", Value=TEST_FOLDER_NAME)],
                    ),
                    _FakeNode(
                        "AXButton",
                        children=[_FakeNode("AXStaticText", Value="Share")],
                    ),
                ],
            )

        def build_modal_web(member_nodes, access_chunks):
            close_btn = _FakeNode("AXButton", Description="Close")
            dialog = _FakeNode(
                "AXDialog",
                children=[
                    _FakeNode(
                        "AXHeading",
                        children=[
                            _FakeNode("AXStaticText", Value="Share “"),
                            _FakeNode("AXStaticText", Value=TEST_FOLDER_NAME),
                            _FakeNode("AXStaticText", Value="”"),
                        ],
                    ),
                    *member_nodes,
                    _FakeNode(
                        "AXButton",
                        children=[_FakeNode("AXStaticText", Value=c) for c in access_chunks],
                    ),
                    close_btn,
                ],
            )
            return (
                _FakeNode(
                    "AXWebArea",
                    URL=_FakeNSURL(self.cfg.folder_url),
                    children=[dialog],
                ),
                close_btn,
            )

        def run_case(member_nodes, access_chunks, cfg=None):
            if cfg is not None:
                mj.set_config(cfg)
            main_web = build_main_web()
            modal_web, close_btn = build_modal_web(member_nodes, access_chunks)
            with (
                patch.object(mj, "a", side_effect=_fake_a),
                patch.object(mj, "page", side_effect=[main_web, modal_web, main_web]),
                patch.object(mj, "press") as press_mock,
                patch.object(mj.time, "sleep"),
            ):
                try:
                    mj.auth()
                    return True, press_mock.call_args_list, close_btn
                except ValueError:
                    return False, press_mock.call_args_list, close_btn

        private_chunks = ["GENERAL ACCESS", "Private", "Only people with access"]

        # Case A: Safari list-style:none <ul> -> AXGroup with sole owner + whitespace nodes
        sole_ul = _FakeNode(
            "AXGroup",
            children=[
                _FakeNode(
                    "AXGroup",
                    children=[
                        _FakeNode("AXStaticText", Value=f" {TEST_OWNER} "),
                        _FakeNode("AXStaticText", Value=" "),
                        _FakeNode("AXStaticText", Value="you"),
                        _FakeNode("AXStaticText", Value="Owner"),
                    ],
                )
            ],
        )
        ok, calls, close_btn = run_case([sole_ul], private_chunks)
        self.assertTrue(ok)
        self.assertEqual(len(calls), 2)
        self.assertIs(calls[1].args[0], close_btn)

        # Case B: Safari list-style:none <ul> with a second collaborator -> MUST REJECT
        two_member_ul = _FakeNode(
            "AXGroup",
            children=[
                _FakeNode(
                    "AXGroup",
                    children=[
                        _FakeNode("AXStaticText", Value=TEST_OWNER),
                        _FakeNode("AXStaticText", Value="you"),
                        _FakeNode("AXStaticText", Value="Owner"),
                    ],
                ),
                _FakeNode(
                    "AXGroup",
                    children=[
                        _FakeNode("AXStaticText", Value="alice"),
                        _FakeNode("AXStaticText", Value="Viewer"),
                    ],
                ),
            ],
        )
        ok, calls, close_btn = run_case([two_member_ul], private_chunks)
        self.assertFalse(ok)
        self.assertIs(calls[-1].args[0], close_btn)

        # Case C: Direct sibling row AXGroups under AXDialog -> MUST REJECT
        owner_row = _FakeNode(
            "AXGroup",
            children=[
                _FakeNode("AXStaticText", Value=TEST_OWNER),
                _FakeNode("AXStaticText", Value="you"),
                _FakeNode("AXStaticText", Value="Owner"),
            ],
        )
        collab_row = _FakeNode(
            "AXGroup",
            children=[
                _FakeNode("AXStaticText", Value="bob"),
                _FakeNode("AXStaticText", Value="Editor"),
            ],
        )
        ok, calls, close_btn = run_case([owner_row, collab_row], private_chunks)
        self.assertFalse(ok)
        self.assertIs(calls[-1].args[0], close_btn)

        # Case D: AXList present with collaborator -> MUST REJECT (never bypass AXList)
        axlist_shared = _FakeNode(
            "AXList",
            children=[
                _FakeNode("AXStaticText", Value=TEST_OWNER),
                _FakeNode("AXStaticText", Value="you"),
                _FakeNode("AXStaticText", Value="Owner"),
                _FakeNode("AXStaticText", Value="eve"),
                _FakeNode("AXStaticText", Value="Editor"),
            ],
        )
        ok, calls, close_btn = run_case([axlist_shared], private_chunks)
        self.assertFalse(ok)
        self.assertIs(calls[-1].args[0], close_btn)

        # Case E: Public access -> MUST REJECT
        ok, calls, close_btn = run_case(
            [sole_ul], ["GENERAL ACCESS", "Anyone with the link"]
        )
        self.assertFalse(ok)
        self.assertIs(calls[-1].args[0], close_btn)

        # Case F: AXGroup-only tree on Chromium -> MUST REJECT (Safari-only fallback)
        ok, calls, close_btn = run_case(
            [sole_ul], private_chunks, cfg=make_test_config(self.base)
        )
        self.assertFalse(ok)
        self.assertIs(calls[-1].args[0], close_btn)

    def test_safari_popup_option_buttons_and_imagine_dry_run(self):
        text = "A quiet lotus garden in morning mist"
        line = mj.build(text, "4:5")

        def make_web(prompt_val: str, image_label: str, settings_label: str):
            prompt = _FakeNode(
                "AXTextArea",
                Description="Prompt",
                Value=prompt_val,
                Focused=True,
            )
            send = _FakeNode(
                "AXButton",
                Title="",
                Description="",
                Enabled=True,
                DOMClassList=["group-button"],
            )
            # Safari maps <button aria-haspopup="dialog"> to AXButton + HasPopup/PopupValue.
            img_btn = _FakeNode(
                "AXButton", HasPopup=True, children=[_FakeNode("AXStaticText", Value=image_label)]
            )
            att_btn = _FakeNode("AXButton", PopupValue="dialog", Title="Attachments")
            sty_btn = _FakeNode("AXButton", HasPopup=True, Title="Styles")
            per_btn = _FakeNode("AXButton", HasPopup="menu", Title="Personalization")
            set_btn = _FakeNode(
                "AXButton",
                HasPopup=True,
                children=[_FakeNode("AXStaticText", Value=settings_label)],
            )
            # Non-popup sidebar Settings button must NOT be confused with prompt Settings!
            sidebar_settings = _FakeNode("AXButton", Title="Settings")
            web = _FakeNode(
                "AXWebArea",
                URL=_FakeNSURL(self.cfg.folder_url),
                children=[
                    sidebar_settings,
                    prompt,
                    send,
                    img_btn,
                    att_btn,
                    sty_btn,
                    per_btn,
                    set_btn,
                ],
            )
            return web, prompt, send

        before_web, before_prompt, _ = make_web("", "Image", "Settings · Relax")
        after_ok_web, after_ok_prompt, _ = make_web(
            line, "Image · 4:5", "Settings · raw · Relax"
        )

        with patch.object(mj, "a", side_effect=_fake_a):
            self.assertEqual(
                mj.opts(list(mj.walk(before_web))),
                ["Image", "Attachments", "Styles", "Personalization", "Settings · Relax"],
            )

        with (
            patch.object(mj, "a", side_effect=_fake_a),
            patch.object(mj, "auth", return_value=list(mj.walk(before_web))),
            patch.object(mj, "page", side_effect=[after_ok_web, after_ok_web]),
            patch.object(mj, "set_prompt") as write_mock,
            patch.object(mj, "press") as press_mock,
        ):
            res = mj.imagine.__wrapped__(text, "safari-dry-01", aspect="4:5", submit=False)
            self.assertTrue(res["ready"])
            self.assertFalse(res["submitted"])
            self.assertEqual(res["owner"], TEST_OWNER)
            self.assertEqual(
                [c.args for c in write_mock.call_args_list],
                [(before_prompt, line), (after_ok_prompt, "")],
            )
            press_mock.assert_not_called()

        after_fast_web, after_fast_prompt, _ = make_web(
            line, "Image · 4:5", "Settings · raw · Fast"
        )
        with (
            patch.object(mj, "a", side_effect=_fake_a),
            patch.object(mj, "auth", return_value=list(mj.walk(before_web))),
            patch.object(mj, "page", side_effect=[after_fast_web, after_fast_web]),
            patch.object(mj, "set_prompt") as write_mock,
            patch.object(mj, "press") as press_mock,
        ):
            with self.assertRaisesRegex(ValueError, "Could not verify"):
                mj.imagine.__wrapped__(text, "safari-fast-01", aspect="4:5", submit=True)
            self.assertEqual(
                [c.args for c in write_mock.call_args_list],
                [(before_prompt, line), (after_fast_prompt, "")],
            )
            press_mock.assert_not_called()

    def test_safari_observe_deep_job_card_wrapper_and_isolation(self):
        job_a = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
        job_b = "bbbbbbbb-cccc-4ddd-8eee-ffffffffffff"

        thumbs_a = [
            _FakeNode(
                "AXLink",
                URL=_FakeNSURL(f"https://www.midjourney.com/jobs/{job_a}?index={k}"),
                children=[_FakeNode("AXStaticText", Value="quiet lotus garden")],
            )
            for k in range(4)
        ]
        # 5 wrapper levels between thumbnail link and job card holding Rerun
        inner = _FakeNode("AXGroup", children=thumbs_a)
        for _ in range(3):
            inner = _FakeNode("AXGroup", children=[inner])
        rerun_a = _FakeNode("AXButton", Title="Rerun", Enabled=True)
        card_a = _FakeNode("AXGroup", children=[inner, rerun_a])
        sidebar = _FakeNode(
            "AXLink",
            URL=_FakeNSURL(self.cfg.folder_url),
            children=[_FakeNode("AXStaticText", Value=f"{TEST_FOLDER_NAME}, 1 of 1 jobs finished")],
        )
        web = _FakeNode(
            "AXWebArea", URL=_FakeNSURL(self.cfg.folder_url), children=[sidebar, card_a]
        )
        rec = {"request": "safari-deep", "prefix": "quiet lotus", "previous": []}
        with (
            patch.object(mj, "a", side_effect=_fake_a),
            patch.object(mj, "page", return_value=web),
        ):
            res = mj.observe(rec)
            self.assertEqual(res["status"], "complete")
            self.assertEqual(res["job"], job_a)

        # Isolation: if job_a has NO Rerun button, climbing must NOT pull in sibling job_b's Rerun!
        thumbs_a2 = [
            _FakeNode(
                "AXLink",
                URL=_FakeNSURL(f"https://www.midjourney.com/jobs/{job_a}?index={k}"),
                children=[_FakeNode("AXStaticText", Value="quiet lotus garden")],
            )
            for k in range(4)
        ]
        card_a_no_rerun = _FakeNode(
            "AXGroup", children=[_FakeNode("AXGroup", children=[_FakeNode("AXGroup", children=thumbs_a2)])]
        )
        card_b = _FakeNode(
            "AXGroup",
            children=[
                _FakeNode(
                    "AXLink",
                    URL=_FakeNSURL(f"https://www.midjourney.com/jobs/{job_b}?index=0"),
                    Title="other job",
                ),
                _FakeNode("AXButton", Title="Rerun", Enabled=True),
            ],
        )
        shared_feed = _FakeNode("AXGroup", children=[card_a_no_rerun, card_b])
        web2 = _FakeNode(
            "AXWebArea", URL=_FakeNSURL(self.cfg.folder_url), children=[sidebar, shared_feed]
        )
        rec2 = {"request": "safari-iso", "prefix": "quiet lotus", "previous": [job_b]}
        with (
            patch.object(mj, "a", side_effect=_fake_a),
            patch.object(mj, "page", return_value=web2),
        ):
            res2 = mj.observe(rec2)
            self.assertEqual(res2["status"], "pending")

    def test_safari_and_chromium_download_filename_matching(self):
        job_id = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
        pat = mj._download_name_re(TEST_OWNER, job_id, 0)
        for valid in (
            f"{TEST_OWNER}_lotus_garden_{job_id}_0.png",
            f"{TEST_OWNER}_lotus_garden_{job_id}_0 (1).png",
            f"{TEST_OWNER}_lotus_garden_{job_id}_0-1.png",
            f"{TEST_OWNER}_lotus_garden_{job_id}_0-2.png",
        ):
            with self.subTest(valid=valid):
                self.assertIsNotNone(pat.fullmatch(valid))
        for invalid in (
            f"{TEST_OWNER}_lotus_garden_{job_id}_0.png.download",
            f"{TEST_OWNER}_lotus_garden_{job_id}_0.png.crdownload",
            f"other_owner_lotus_garden_{job_id}_0.png",
            f"{TEST_OWNER}_lotus_garden_{job_id}_1.png",
            f"{TEST_OWNER}_lotus_garden_{job_id}_0-extra.png",
        ):
            with self.subTest(invalid=invalid):
                self.assertIsNone(pat.fullmatch(invalid))

    def test_safari_restore_accepts_detail_url_variants(self):
        job_id = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
        rec = {
            "request": "safari-restore",
            "digest": "abc",
            "status": "complete",
            "job": job_id,
            "previous": [],
            "prefix": "quiet lotus",
            "aspect": "4:5",
        }
        (self.cfg.state_dir / "safari-restore.json").write_text(json.dumps(rec))

        for detail_url in (
            f"https://www.midjourney.com/jobs/{job_id}?index=0",
            f"https://www.midjourney.com/jobs/{job_id}?index=0&from=folder",
        ):
            with self.subTest(url=detail_url):
                close_btn = _FakeNode("AXButton", Description="Close")
                detail_web = _FakeNode(
                    "AXWebArea",
                    URL=_FakeNSURL(detail_url),
                    children=[
                        _FakeNode(
                            "AXLink",
                            Title=TEST_FOLDER_NAME,
                            URL=_FakeNSURL(self.cfg.folder_url),
                        ),
                        close_btn,
                    ],
                )
                folder_web = _FakeNode("AXWebArea", URL=_FakeNSURL(self.cfg.folder_url))
                job_link = _FakeNode(
                    "AXLink",
                    URL=_FakeNSURL(f"https://www.midjourney.com/jobs/{job_id}?index=0"),
                )
                with (
                    patch.object(mj, "a", side_effect=_fake_a),
                    patch.object(mj, "page", side_effect=[detail_web, folder_web]),
                    patch.object(mj, "press") as press_mock,
                    patch.object(mj, "auth", return_value=[job_link]),
                    patch.object(mj.time, "sleep"),
                ):
                    res = mj.restore.__wrapped__("safari-restore", index=1)
                    self.assertTrue(res["restored"])
                    self.assertEqual(res["folder"], self.cfg.folder_url)
                    press_mock.assert_called_once_with(close_btn)

    def test_r1_h1_share_modal_blocks_all_adversarial_collaborator_bypasses(self):
        def make_main_web():
            return _FakeNode(
                "AXWebArea",
                URL=_FakeNSURL(self.cfg.folder_url),
                children=[
                    _FakeNode(
                        "AXLink",
                        URL=_FakeNSURL(self.cfg.folder_url),
                        children=[_FakeNode("AXStaticText", Value=TEST_FOLDER_NAME)],
                    ),
                    _FakeNode(
                        "AXButton",
                        children=[_FakeNode("AXStaticText", Value="Share")],
                    ),
                ],
            )

        def make_owner_row():
            return _FakeNode(
                "AXGroup",
                children=[
                    _FakeNode("AXStaticText", Value=TEST_OWNER),
                    _FakeNode("AXStaticText", Value="you"),
                    _FakeNode("AXStaticText", Value="Owner"),
                ],
            )

        def make_access_btn():
            return _FakeNode(
                "AXButton",
                children=[
                    _FakeNode("AXStaticText", Value="GENERAL ACCESS"),
                    _FakeNode("AXStaticText", Value="Private"),
                    _FakeNode("AXStaticText", Value="Only people with access"),
                ],
            )

        def make_heading():
            return _FakeNode(
                "AXHeading",
                children=[_FakeNode("AXStaticText", Value=f"Share “{TEST_FOLDER_NAME}”")],
            )

        def run_modal(dialog, close_btn):
            main_web = make_main_web()
            modal_web = _FakeNode(
                "AXWebArea",
                URL=_FakeNSURL(self.cfg.folder_url),
                children=[dialog],
            )
            with (
                patch.object(mj, "a", side_effect=_fake_a),
                patch.object(mj, "page", side_effect=[main_web, modal_web, main_web]),
                patch.object(mj, "press") as press_mock,
                patch.object(mj.time, "sleep"),
            ):
                try:
                    mj.auth()
                    return True, press_mock.call_args_list
                except ValueError:
                    return False, press_mock.call_args_list

        # Counterexample A1: owner_row grouped with GENERAL ACCESS, collaborator in sibling group
        close_a1 = _FakeNode("AXButton", Description="Close")
        dialog_a1 = _FakeNode(
            "AXDialog",
            children=[
                make_heading(),
                _FakeNode("AXGroup", children=[make_owner_row(), make_access_btn()]),
                _FakeNode(
                    "AXGroup",
                    children=[
                        _FakeNode(
                            "AXGroup",
                            children=[
                                _FakeNode("AXStaticText", Value="alice"),
                                _FakeNode("AXStaticText", Value="Editor"),
                            ],
                        )
                    ],
                ),
                close_a1,
            ],
        )
        ok, calls = run_modal(dialog_a1, close_a1)
        self.assertFalse(ok)
        self.assertIs(calls[-1].args[0], close_a1)

        # Counterexample A1-nested: all 3 anchors inside inner AXGroup while collaborator sits in sibling of AXDialog
        close_a1n = _FakeNode("AXButton", Description="Close")
        dialog_a1n = _FakeNode(
            "AXDialog",
            children=[
                _FakeNode(
                    "AXGroup",
                    children=[
                        make_heading(),
                        make_owner_row(),
                        make_access_btn(),
                        close_a1n,
                    ],
                ),
                _FakeNode(
                    "AXGroup",
                    children=[
                        _FakeNode("AXStaticText", Value="alice"),
                        _FakeNode("AXStaticText", Value="Editor"),
                    ],
                ),
            ],
        )
        ok, calls = run_modal(dialog_a1n, close_a1n)
        self.assertFalse(ok)
        self.assertIs(calls[-1].args[0], close_a1n)

        # Counterexample A2: collaborator with 1 AXStaticText + non-blocklisted AXPopUpButton("Pending")
        close_a2 = _FakeNode("AXButton", Description="Close")
        dialog_a2 = _FakeNode(
            "AXDialog",
            children=[
                make_heading(),
                make_owner_row(),
                _FakeNode(
                    "AXGroup",
                    children=[
                        _FakeNode("AXStaticText", Value="bob_collaborator"),
                        _FakeNode("AXPopUpButton", Title="Pending"),
                    ],
                ),
                make_access_btn(),
                close_a2,
            ],
        )
        ok, calls = run_modal(dialog_a2, close_a2)
        self.assertFalse(ok)
        self.assertIs(calls[-1].args[0], close_a2)

        # Counterexample A3: collaborator inside sibling AXGroup containing AXHeading("Pending invitations")
        close_a3 = _FakeNode("AXButton", Description="Close")
        dialog_a3 = _FakeNode(
            "AXDialog",
            children=[
                make_heading(),
                make_owner_row(),
                _FakeNode(
                    "AXGroup",
                    children=[
                        _FakeNode(
                            "AXHeading",
                            children=[_FakeNode("AXStaticText", Value="Pending invitations")],
                        ),
                        _FakeNode(
                            "AXGroup",
                            children=[
                                _FakeNode("AXStaticText", Value="eve"),
                                _FakeNode("AXStaticText", Value="Invited"),
                            ],
                        ),
                    ],
                ),
                make_access_btn(),
                close_a3,
            ],
        )
        ok, calls = run_modal(dialog_a3, close_a3)
        self.assertFalse(ok)
        self.assertIs(calls[-1].args[0], close_a3)

        # Positive control: sole owner with allowed static chrome ("People with access", Copy link, invite field)
        close_ok = _FakeNode("AXButton", Description="Close")
        dialog_ok = _FakeNode(
            "AXDialog",
            children=[
                make_heading(),
                _FakeNode("AXTextField", PlaceholderValue="Invite by username"),
                _FakeNode("AXStaticText", Value="People with access"),
                _FakeNode("AXGroup", children=[make_owner_row()]),
                make_access_btn(),
                _FakeNode("AXButton", Title="Copy link"),
                close_ok,
            ],
        )
        ok, calls = run_modal(dialog_ok, close_ok)
        self.assertTrue(ok)
        self.assertIs(calls[-1].args[0], close_ok)

    def test_r1_m3_background_axlist_does_not_reject_safari_share_modal(self):
        main_web = _FakeNode(
            "AXWebArea",
            URL=_FakeNSURL(self.cfg.folder_url),
            children=[
                _FakeNode(
                    "AXList",
                    children=[
                        _FakeNode("AXStaticText", Value="Home"),
                        _FakeNode("AXStaticText", Value="Explore"),
                    ],
                ),
                _FakeNode(
                    "AXLink",
                    URL=_FakeNSURL(self.cfg.folder_url),
                    children=[_FakeNode("AXStaticText", Value=TEST_FOLDER_NAME)],
                ),
                _FakeNode("AXButton", Title="Share"),
            ],
        )
        close_btn = _FakeNode("AXButton", Description="Close")
        dialog = _FakeNode(
            "AXDialog",
            children=[
                _FakeNode("AXHeading", Title=f"Share “{TEST_FOLDER_NAME}”"),
                _FakeNode(
                    "AXGroup",
                    children=[
                        _FakeNode("AXStaticText", Value=TEST_OWNER),
                        _FakeNode("AXStaticText", Value="you"),
                        _FakeNode("AXStaticText", Value="Owner"),
                    ],
                ),
                _FakeNode(
                    "AXButton", Title="GENERAL ACCESS Private Only people with access"
                ),
                close_btn,
            ],
        )
        # Background page has an unrelated sidebar AXList outside the Share modal
        modal_web = _FakeNode(
            "AXWebArea",
            URL=_FakeNSURL(self.cfg.folder_url),
            children=[
                _FakeNode(
                    "AXList",
                    children=[
                        _FakeNode("AXStaticText", Value="Home"),
                        _FakeNode("AXStaticText", Value="Explore"),
                    ],
                ),
                dialog,
            ],
        )
        with (
            patch.object(mj, "a", side_effect=_fake_a),
            patch.object(mj, "page", side_effect=[main_web, modal_web, main_web]),
            patch.object(mj, "press") as press_mock,
            patch.object(mj.time, "sleep"),
        ):
            mj.auth()
            self.assertIs(press_mock.call_args_list[-1].args[0], close_btn)

        # Two AXLists inside the Share modal itself (e.g. members + pending invites) -> MUST REJECT
        close_btn2 = _FakeNode("AXButton", Description="Close")
        dialog_two_lists = _FakeNode(
            "AXDialog",
            children=[
                _FakeNode("AXHeading", Title=f"Share “{TEST_FOLDER_NAME}”"),
                _FakeNode(
                    "AXList",
                    children=[
                        _FakeNode("AXStaticText", Value=TEST_OWNER),
                        _FakeNode("AXStaticText", Value="you"),
                        _FakeNode("AXStaticText", Value="Owner"),
                    ],
                ),
                _FakeNode(
                    "AXList",
                    children=[
                        _FakeNode("AXStaticText", Value="pending_user"),
                        _FakeNode("AXStaticText", Value="Pending"),
                    ],
                ),
                _FakeNode(
                    "AXButton", Title="GENERAL ACCESS Private Only people with access"
                ),
                close_btn2,
            ],
        )
        modal_web2 = _FakeNode(
            "AXWebArea",
            URL=_FakeNSURL(self.cfg.folder_url),
            children=[dialog_two_lists],
        )
        with (
            patch.object(mj, "a", side_effect=_fake_a),
            patch.object(mj, "page", side_effect=[main_web, modal_web2, main_web]),
            patch.object(mj, "press") as press_mock,
            patch.object(mj.time, "sleep"),
        ):
            with self.assertRaisesRegex(ValueError, "Cannot verify"):
                mj.auth()
            self.assertIs(press_mock.call_args_list[-1].args[0], close_btn2)

    def test_r1_h2_cross_window_and_extension_sidebar_url_fallback_blocked(self):
        # Counterexample B1: FocusedWindow is AXDialog (Settings), fallback Window B has no URL/Document
        wrong_web = _FakeNode("AXWebArea", URL=None, Document=None, Title="Other Site")
        win_b = _FakeNode(
            "AXWindow",
            Subrole="AXStandardWindow",
            Title="Other Site",
            children=[wrong_web],
        )
        settings_dlg = _FakeNode("AXWindow", Subrole="AXDialog", Title="Settings")
        _app_b1 = _FakeNode(
            "AXApplication",
            FocusedWindow=settings_dlg,
            MainWindow=win_b,
            Windows=[settings_dlg, win_b],
            children=[settings_dlg, win_b],
        )
        _ = _app_b1
        with (
            patch.object(mj, "a", side_effect=_fake_a),
            patch.object(mj, "page", return_value=wrong_web),
            patch.object(
                mj,
                "get_current_tab_identity",
                return_value=(1, "Midjourney", "Midjourney", self.cfg.folder_url),
            ) as ident_mock,
        ):
            self.assertEqual(mj.page_url(wrong_web), "")
            ident_mock.assert_not_called()
            with self.assertRaisesRegex(ValueError, "Please open"):
                mj.view()

        # Counterexample B1b: restore() hits Window B while Safari has 2 windows -> never clicks Close
        job_id = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
        (self.cfg.state_dir / "adv-restore.json").write_text(
            json.dumps(
                {
                    "request": "adv-restore",
                    "digest": "abc",
                    "status": "complete",
                    "job": job_id,
                    "previous": [],
                    "prefix": "quiet lotus",
                    "aspect": "4:5",
                }
            )
        )
        wrong_close = _FakeNode("AXButton", Description="Close")
        wrong_detail_web = _FakeNode(
            "AXWebArea",
            URL=None,
            Document=None,
            Title="Wrong Window",
            children=[
                _FakeNode("AXLink", URL=_FakeNSURL(self.cfg.folder_url)),
                wrong_close,
            ],
        )
        win_a = _FakeNode("AXWindow", Subrole="AXStandardWindow", Title="Midjourney")
        win_b2 = _FakeNode(
            "AXWindow",
            Subrole="AXStandardWindow",
            Title="Wrong Window",
            children=[wrong_detail_web],
        )
        _app_b1b = _FakeNode(
            "AXApplication",
            FocusedWindow=win_a,
            MainWindow=win_b2,
            Windows=[win_a, win_b2],
            children=[win_a, win_b2],
        )
        _ = _app_b1b
        with (
            patch.object(mj, "a", side_effect=_fake_a),
            patch.object(mj, "page", return_value=wrong_detail_web),
            patch.object(
                mj,
                "get_current_tab_identity",
                return_value=(
                    2,
                    "Midjourney",
                    "Midjourney",
                    f"https://www.midjourney.com/jobs/{job_id}?index=0",
                ),
            ),
            patch.object(mj, "press") as press_mock,
        ):
            with self.assertRaisesRegex(ValueError, "Unexpected detail"):
                mj.restore.__wrapped__("adv-restore", index=1)
            press_mock.assert_not_called()

        # Counterexample B2: [ext_sidebar(None, None), mj_main(None, folder_url)] -> selects mj_main
        ext_blank = _FakeNode("AXWebArea", URL=None, Document=None)
        mj_doc_only = _FakeNode(
            "AXWebArea", URL=None, Document=_FakeNSURL(self.cfg.folder_url)
        )
        win_b2_doc = _FakeNode(
            "AXWindow",
            Subrole="AXStandardWindow",
            Title="Midjourney",
            children=[_FakeNode("AXSplitGroup", children=[ext_blank, mj_doc_only])],
        )
        with (
            patch.object(mj, "a", side_effect=_fake_a),
            patch.object(mj, "window", return_value=win_b2_doc),
        ):
            self.assertIs(mj.page(), mj_doc_only)

        # Two AXWebAreas both with URL=None and Document=None -> MUST fail closed (never pick candidates[0])
        ext_blank2 = _FakeNode("AXWebArea", URL=None, Document=None)
        mj_blank2 = _FakeNode("AXWebArea", URL=None, Document=None)
        win_ambig = _FakeNode(
            "AXWindow",
            Subrole="AXStandardWindow",
            Title="Midjourney",
            children=[_FakeNode("AXSplitGroup", children=[ext_blank2, mj_blank2])],
        )
        with (
            patch.object(mj, "a", side_effect=_fake_a),
            patch.object(mj, "window", return_value=win_ambig),
        ):
            with self.assertRaisesRegex(ValueError, "No active Safari web page"):
                mj.page()

        # Single window with doc_count=2 or title mismatch in AppleScript -> MUST fail closed
        solo_web = _FakeNode("AXWebArea", URL=None, Document=None, Title="Other")
        solo_win = _FakeNode(
            "AXWindow",
            Subrole="AXStandardWindow",
            Title="Other Window",
            children=[solo_web],
        )
        _app_solo = _FakeNode(
            "AXApplication",
            FocusedWindow=solo_win,
            MainWindow=solo_win,
            Windows=[solo_win],
            children=[solo_win],
        )
        _ = _app_solo
        for ident_ret in (
            (2, "Other Window", "Other", self.cfg.folder_url),
            (1, "Midjourney", "Midjourney", self.cfg.folder_url),
            (1, "Other Window", "Different Tab", self.cfg.folder_url),
        ):
            with (
                self.subTest(ident=ident_ret),
                patch.object(mj, "a", side_effect=_fake_a),
                patch.object(mj, "get_current_tab_identity", return_value=ident_ret),
            ):
                self.assertEqual(mj.page_url(solo_web), "")

    def test_r1_m1_applescript_rejects_bad_browser_app_even_with_valid_bundle_id(self):
        payload = 'Safari"\ndo shell script "echo pwned"\n--'
        bad_safari = make_safari_config(
            self.base, browser_app=payload, browser_bundle_id="com.apple.Safari"
        )
        bad_chrome = mj.Config(
            folder_id=TEST_FOLDER_ID,
            folder_name=TEST_FOLDER_NAME,
            owner=TEST_OWNER,
            browser_app=payload,
            browser_bundle_id="com.google.Chrome",
            output_dir=self.base / "downloads",
            state_dir=self.base / ".state",
            browser_downloads_dir=self.base / "browser-downloads",
        )
        for bad_cfg in (bad_safari, bad_chrome):
            with self.assertRaisesRegex(ValueError, "Invalid browser_app"):
                mj.build_get_url_applescript(bad_cfg)
            with self.assertRaisesRegex(ValueError, "Invalid browser_app"):
                mj.build_open_tab_applescript(bad_cfg)
        with self.assertRaisesRegex(ValueError, "Invalid browser_app"):
            mj.build_get_tab_identity_applescript(bad_safari)

    def test_r1_l1_job_card_never_climbs_past_web_area_into_window(self):
        job_id = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
        thumbs = [
            _FakeNode(
                "AXLink",
                URL=_FakeNSURL(f"https://www.midjourney.com/jobs/{job_id}?index={k}"),
                children=[_FakeNode("AXStaticText", Value="quiet lotus garden")],
            )
            for k in range(4)
        ]
        # Shallow card only 1 AXGroup below AXWebArea (depth <= 3 from AXWebArea!)
        shallow_card = _FakeNode("AXGroup", children=thumbs)
        sidebar = _FakeNode(
            "AXLink",
            URL=_FakeNSURL(self.cfg.folder_url),
            children=[_FakeNode("AXStaticText", Value=f"{TEST_FOLDER_NAME}, 1 of 1 jobs finished")],
        )
        web = _FakeNode(
            "AXWebArea",
            URL=_FakeNSURL(self.cfg.folder_url),
            children=[sidebar, shallow_card],
        )
        # Stray Rerun button outside AXWebArea on AXWindow must NEVER be reached!
        win = _FakeNode(
            "AXWindow",
            Subrole="AXStandardWindow",
            children=[web, _FakeNode("AXButton", Title="Rerun", Enabled=True)],
        )
        _ = win
        rec = {"request": "safari-shallow", "prefix": "quiet lotus", "previous": []}
        with (
            patch.object(mj, "a", side_effect=_fake_a),
            patch.object(mj, "page", return_value=web),
        ):
            res = mj.observe(rec)
            self.assertEqual(res["status"], "pending")

    def test_r1_l2_popup_button_accepts_int_and_nsnumber_one(self):
        import Foundation

        btn_int1 = _FakeNode("AXButton", HasPopup=1, Title="Image")
        btn_int0 = _FakeNode("AXButton", HasPopup=0, Title="Settings")
        btn_ns_int1 = _FakeNode(
            "AXButton", HasPopup=Foundation.NSNumber.numberWithInt_(1), Title="Styles"
        )
        btn_ns_int0 = _FakeNode(
            "AXButton", HasPopup=Foundation.NSNumber.numberWithInt_(0), Title="Ignored"
        )
        btn_ns_bool = _FakeNode(
            "AXButton",
            HasPopup=Foundation.NSNumber.numberWithBool_(True),
            Title="Attachments",
        )
        with patch.object(mj, "a", side_effect=_fake_a):
            self.assertEqual(
                mj.opts([btn_int1, btn_int0, btn_ns_int1, btn_ns_int0, btn_ns_bool]),
                ["Image", "Styles", "Attachments"],
            )

    def test_collapsed_sidebar_folder_header_verification(self):
        def build_collapsed_web(header_children, extra_body=None):
            header = _FakeNode("AXGroup", children=header_children)
            children = [header] + list(extra_body or [])
            return _FakeNode(
                "AXWebArea", URL=_FakeNSURL(self.cfg.folder_url), children=children
            )

        # Positive: Back + AXStaticText(AXValue=folder_name, AXTitle="") + Rename folder + Share
        share_btn = _FakeNode("AXButton", Title="Share")
        ok_web = build_collapsed_web(
            [
                _FakeNode("AXButton", Title="Back"),
                _FakeNode("AXStaticText", Title="", Value=TEST_FOLDER_NAME),
                _FakeNode("AXButton", Title="Rename folder"),
                share_btn,
            ]
        )
        close_btn = _FakeNode("AXButton", Description="Close")
        modal_web = _FakeNode(
            "AXWebArea",
            URL=_FakeNSURL(self.cfg.folder_url),
            children=[
                _FakeNode(
                    "AXDialog",
                    children=[
                        _FakeNode("AXHeading", Title=f"Share “{TEST_FOLDER_NAME}”"),
                        _FakeNode(
                            "AXList",
                            children=[
                                _FakeNode("AXStaticText", Value=TEST_OWNER),
                                _FakeNode("AXStaticText", Value="you"),
                                _FakeNode("AXStaticText", Value="Owner"),
                            ],
                        ),
                        _FakeNode(
                            "AXButton",
                            Title="GENERAL ACCESS Private Only people with access",
                        ),
                        close_btn,
                    ],
                )
            ],
        )
        with (
            patch.object(mj, "a", side_effect=_fake_a),
            patch.object(mj, "page", side_effect=[ok_web, modal_web, ok_web]),
            patch.object(mj, "press") as press_mock,
            patch.object(mj.time, "sleep"),
        ):
            mj.auth()
            self.assertEqual([c.args[0] for c in press_mock.call_args_list], [share_btn, close_btn])

        # Negative 1: wrong folder name in header
        wrong_name_web = build_collapsed_web(
            [
                _FakeNode("AXButton", Title="Back"),
                _FakeNode("AXStaticText", Title="", Value="Other-Folder"),
                _FakeNode("AXButton", Title="Rename folder"),
                _FakeNode("AXButton", Title="Share"),
            ]
        )
        # Negative 2: missing Rename folder button
        no_rename_web = build_collapsed_web(
            [
                _FakeNode("AXButton", Title="Back"),
                _FakeNode("AXStaticText", Title="", Value=TEST_FOLDER_NAME),
                _FakeNode("AXButton", Title="Share"),
            ]
        )
        # Negative 3: folder_name text only appears in body outside header group
        body_spoof_web = build_collapsed_web(
            [
                _FakeNode("AXButton", Title="Back"),
                _FakeNode("AXStaticText", Title="", Value="Other-Folder"),
                _FakeNode("AXButton", Title="Rename folder"),
                _FakeNode("AXButton", Title="Share"),
            ],
            extra_body=[_FakeNode("AXStaticText", Value=TEST_FOLDER_NAME)],
        )
        for bad_web in (wrong_name_web, no_rename_web, body_spoof_web):
            with (
                patch.object(mj, "a", side_effect=_fake_a),
                patch.object(mj, "page", return_value=bad_web),
                patch.object(mj, "press") as press_mock,
            ):
                with self.assertRaisesRegex(ValueError, "wrong folder label"):
                    mj.auth()
                press_mock.assert_not_called()

    def test_breadcrumb_header_review_round_2(self):
        """Review follow-up: Back strictness, popup detection, boundaries, Share panel."""
        folders_url = "https://www.midjourney.com/folders"

        def back(url=folders_url, role="AXLink", **kw):
            attrs = {"Title": "Back", **kw}
            if url is not None:
                attrs["URL"] = _FakeNSURL(url)
            return _FakeNode(role, **attrs)

        def more(role="AXPopUpButton", **kw):
            return _FakeNode(role, Title="More options", **kw)

        def crumbs(
            name=TEST_FOLDER_NAME, back_node=None, more_node="default", share_node=None, extra=()
        ):
            kids = [
                back_node if back_node is not None else back(),
                _FakeNode("AXStaticText", Value="Folders"),
                _FakeNode("AXGroup", Subrole="AXApplicationGroup"),
                _FakeNode("AXStaticText", Value=name),
                _FakeNode("AXGroup"),
            ]
            if more_node == "default":
                kids.append(more())
            elif more_node is not None:
                kids.append(more_node)
            kids.extend(extra)
            kids.append(share_node if share_node is not None else _FakeNode("AXButton", Title="Share"))
            return kids

        def page_with(header, body=()):
            hdr = _FakeNode("AXGroup", children=[_FakeNode("AXGroup", children=header)])
            return _FakeNode(
                "AXWebArea",
                URL=_FakeNSURL(self.cfg.folder_url),
                children=[
                    _FakeNode(
                        "AXLink",
                        Title="Folders",
                        URL=_FakeNSURL(folders_url),
                        children=[_FakeNode("AXStaticText", Value="Folders")],
                    ),
                    hdr,
                    _FakeNode("AXTextArea", Title="Prompt", Value=""),
                    *body,
                ],
            )

        def label_ok(web, cfg=None):
            with patch.object(mj, "a", side_effect=_fake_a):
                return mj._has_folder_label(list(mj.walk(web)), cfg or self.cfg)

        # Positives.
        self.assertTrue(label_ok(page_with(crumbs())))
        # M2: Safari exposes the menu as AXButton + HasPopup.
        self.assertTrue(label_ok(page_with(crumbs(more_node=more("AXButton", HasPopup=1)))))
        self.assertTrue(
            label_ok(page_with(crumbs(more_node=more("AXButton", PopupValue="menu"))))
        )
        # L3: anchors may carry their own label text / icons.
        self.assertTrue(
            label_ok(
                page_with(
                    crumbs(
                        share_node=_FakeNode(
                            "AXButton",
                            Title="Share",
                            children=[
                                _FakeNode("AXImage"),
                                _FakeNode("AXStaticText", Value="Share"),
                            ],
                        )
                    )
                )
            )
        )
        # L1: a folder literally named "Folders".
        folders_cfg = dataclasses.replace(self.cfg, folder_name="Folders")
        self.assertTrue(label_ok(page_with(crumbs(name="Folders")), folders_cfg))
        self.assertFalse(
            label_ok(
                page_with(
                    crumbs(
                        name="Folders",
                        extra=[_FakeNode("AXStaticText", Value="Folders")],
                    )
                ),
                folders_cfg,
            )
        )
        # Exactly at the 24-node limit still passes.
        self.assertTrue(
            label_ok(page_with(crumbs(extra=[_FakeNode("AXGroup") for _ in range(16)])))
        )

        deep_share = _FakeNode("AXButton", Title="Share")
        nested = deep_share
        for _ in range(4):
            nested = _FakeNode("AXGroup", children=[nested])
        bad = {
            # M1
            "back is AXButton": crumbs(back_node=back(url=None, role="AXButton")),
            "back is AXButton with url": crumbs(back_node=back(role="AXButton")),
            "back url empty": crumbs(back_node=back(url="")),
            "back url missing": crumbs(back_node=back(url=None)),
            "back url query": crumbs(back_node=back(url=folders_url + "?sort=new")),
            "back url trailing slash": crumbs(back_node=back(url=folders_url + "/")),
            "two backs": crumbs(extra=[back()]),
            # M2
            "more options missing": crumbs(more_node=None),
            "more options plain button": crumbs(more_node=more("AXButton")),
            "two more options": crumbs(extra=[more("AXButton", HasPopup=1)]),
            "more options renamed": crumbs(
                more_node=_FakeNode("AXPopUpButton", Title="Folder options")
            ),
            "open menu under more options": crumbs(
                more_node=more(
                    children=[_FakeNode("AXMenu", children=[_FakeNode("AXMenuItem", Title="Delete")])]
                )
            ),
            # M4 boundaries
            "duplicate Folders": crumbs(extra=[_FakeNode("AXStaticText", Value="Folders")]),
            "duplicate name": crumbs(extra=[_FakeNode("AXStaticText", Value=TEST_FOLDER_NAME)]),
            # container = 1 group + 7 breadcrumb nodes + 16 = 24 is the limit; 17 -> 25.
            "over 24 nodes": crumbs(extra=[_FakeNode("AXGroup") for _ in range(17)]),
            "heading with other title": crumbs(extra=[_FakeNode("AXHeading", Title="Shared with you")]),
            # L3: controls hidden inside anchors
            "button inside share": crumbs(
                share_node=_FakeNode(
                    "AXButton", Title="Share", children=[_FakeNode("AXButton", Title="Delete")]
                )
            ),
            "foreign text inside back": crumbs(
                back_node=back(children=[_FakeNode("AXStaticText", Value="Other-Folder")])
            ),
        }
        for name, header in bad.items():
            with self.subTest(name):
                self.assertFalse(label_ok(page_with(header)))
        # Share nested more than 4 levels below the breadcrumb container.
        self.assertFalse(label_ok(page_with(crumbs(share_node=nested))))
        # Back only in the page body: the climb must stop at AXWebArea.
        self.assertFalse(
            label_ok(page_with(crumbs()[1:], body=[back()]))
        )

        # Share panel still decides ownership and privacy on the new path.
        def modal(members, access="GENERAL ACCESS Private Only people with access"):
            return _FakeNode(
                "AXWebArea",
                URL=_FakeNSURL(self.cfg.folder_url),
                children=[
                    _FakeNode(
                        "AXDialog",
                        children=[
                            _FakeNode("AXHeading", Title=f"Share “{TEST_FOLDER_NAME}”"),
                            _FakeNode(
                                "AXList",
                                children=[_FakeNode("AXStaticText", Value=v) for v in members],
                            ),
                            _FakeNode("AXButton", Title=access),
                            _FakeNode("AXButton", Title="Close"),
                        ],
                    )
                ],
            )

        panel_cases = {
            "public folder": modal(
                [TEST_OWNER, "you", "Owner"],
                access="GENERAL ACCESS Public Anyone with the link can view",
            ),
            "someone else owns it": modal(["someone_else", "Owner", TEST_OWNER, "you", "Editor"]),
            "I am only editor": modal([TEST_OWNER, "you", "Editor"]),
            "other owner alone": modal(["someone_else", "you", "Owner"]),
        }
        for name, panel in panel_cases.items():
            with self.subTest(name):
                main = page_with(crumbs())
                with (
                    patch.object(mj, "a", side_effect=_fake_a),
                    patch.object(mj, "page", side_effect=[main, panel, main]),
                    patch.object(mj, "press") as press_mock,
                    patch.object(mj.time, "sleep"),
                ):
                    with self.assertRaisesRegex(ValueError, "Cannot verify"):
                        mj.auth()
                    self.assertEqual(
                        [mj.title(c.args[0]) for c in press_mock.call_args_list],
                        ["Share", "Close"],
                    )

    def test_restore_requires_named_folder_link_on_detail_page(self):
        job_id = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
        rec = {
            "request": "safari-restore-neg",
            "digest": "abc",
            "status": "complete",
            "job": job_id,
            "previous": [],
            "prefix": "quiet lotus",
            "aspect": "4:5",
        }
        (self.cfg.state_dir / "safari-restore-neg.json").write_text(json.dumps(rec))
        other = "https://www.midjourney.com/folders/99999999-2222-4333-8444-555555555555"
        for link in (
            _FakeNode("AXLink", URL=_FakeNSURL(self.cfg.folder_url)),
            _FakeNode("AXLink", Title="Other-Folder", URL=_FakeNSURL(self.cfg.folder_url)),
            _FakeNode("AXLink", Title=TEST_FOLDER_NAME, URL=_FakeNSURL(other)),
            _FakeNode("AXLink", Title="Back", URL=_FakeNSURL("https://www.midjourney.com/folders")),
        ):
            with self.subTest(title=link.attrs.get("Title")):
                detail_web = _FakeNode(
                    "AXWebArea",
                    URL=_FakeNSURL(f"https://www.midjourney.com/jobs/{job_id}?index=0"),
                    children=[link, _FakeNode("AXButton", Title="Close")],
                )
                with (
                    patch.object(mj, "a", side_effect=_fake_a),
                    patch.object(mj, "page", return_value=detail_web),
                    patch.object(mj, "press") as press_mock,
                ):
                    with self.assertRaisesRegex(ValueError, "Wrong folder"):
                        mj.restore.__wrapped__("safari-restore-neg", index=1)
                    press_mock.assert_not_called()
                    with self.assertRaises(ValueError):
                        mj.wait_for(lambda: mj.detail(job_id, 0), 0)

    def test_breadcrumb_folder_header_verification(self):
        """Late-2026 header: Back / Folders / <name> / Share, no Rename, no sidebar link."""
        other_uuid = "99999999-2222-4333-8444-555555555555"
        def header_children(
            name=TEST_FOLDER_NAME,
            share=True,
            extra=(),
            back_url="https://www.midjourney.com/folders",
        ):
            # Mirrors the live Safari tree seen 2026-12-18.
            kids = [
                _FakeNode("AXLink", Title="Back", URL=_FakeNSURL(back_url)),
                _FakeNode("AXStaticText", Value="Folders"),
                _FakeNode("AXGroup", Subrole="AXApplicationGroup"),
                _FakeNode("AXStaticText", Value=name),
                _FakeNode("AXGroup"),
                _FakeNode("AXPopUpButton", Title="More options"),
            ]
            kids.extend(extra)
            if share:
                kids.append(_FakeNode("AXButton", Title="Share"))
            return kids

        def body():
            return [
                _FakeNode("AXStaticText", Value="You've reached the end"),
                _FakeNode("AXButton", Title="Shrink"),
                _FakeNode("AXButton", Title="Expand"),
                _FakeNode("AXTextArea", Title="Prompt", Value=""),
                _FakeNode("AXButton", Title="Search"),
            ]

        def build(page_url=None, header=None, extra_body=()):
            hdr = _FakeNode(
                "AXGroup",
                children=[_FakeNode("AXGroup", children=header if header is not None else header_children())],
            )
            return _FakeNode(
                "AXWebArea",
                URL=_FakeNSURL(page_url or self.cfg.folder_url),
                children=[*sidebar_copy(), hdr, *body(), *extra_body],
            )

        def sidebar_copy():
            return [
                _FakeNode(
                    "AXGroup",
                    children=[
                        _FakeNode("AXLink", Title="Create", URL=_FakeNSURL("https://www.midjourney.com/imagine")),
                        _FakeNode(
                            "AXLink",
                            Title="Folders",
                            URL=_FakeNSURL("https://www.midjourney.com/folders"),
                            children=[_FakeNode("AXStaticText", Value="Folders")],
                        ),
                    ],
                )
            ]

        def share_modal_web():
            return _FakeNode(
                "AXWebArea",
                URL=_FakeNSURL(self.cfg.folder_url),
                children=[
                    _FakeNode(
                        "AXDialog",
                        children=[
                            _FakeNode("AXHeading", Title=f"Share “{TEST_FOLDER_NAME}”"),
                            _FakeNode(
                                "AXList",
                                children=[
                                    _FakeNode("AXStaticText", Value=TEST_OWNER),
                                    _FakeNode("AXStaticText", Value="you"),
                                    _FakeNode("AXStaticText", Value="Owner"),
                                ],
                            ),
                            _FakeNode("AXButton", Title="GENERAL ACCESS Private Only people with access"),
                            _FakeNode("AXButton", Title="Close"),
                        ],
                    )
                ],
            )

        # Positive: new layout passes the header anchor and the Share panel checks.
        ok_web = build()
        with patch.object(mj, "a", side_effect=_fake_a):
            ok_nodes = list(mj.walk(ok_web))
            self.assertFalse(mj._has_collapsed_folder_header(ok_nodes, self.cfg))
            self.assertTrue(mj._has_folder_label(ok_nodes, self.cfg))
        modal = share_modal_web()
        with (
            patch.object(mj, "a", side_effect=_fake_a),
            patch.object(mj, "page", side_effect=[ok_web, modal, ok_web]),
            patch.object(mj, "press") as press_mock,
            patch.object(mj.time, "sleep"),
        ):
            mj.auth()
            pressed = [mj.title(c.args[0]) for c in press_mock.call_args_list]
        self.assertEqual(pressed, ["Share", "Close"])

        # Header passes, but Share panel shows a second member -> still refused.
        shared_modal = share_modal_web()
        with patch.object(mj, "a", side_effect=_fake_a):
            lst = [n for n in mj.walk(shared_modal) if mj.role(n) == "AXList"][0]
        lst.children.append(_FakeNode("AXStaticText", Value="intruder"))
        with (
            patch.object(mj, "a", side_effect=_fake_a),
            patch.object(mj, "page", side_effect=[build(), shared_modal, build()]),
            patch.object(mj, "press"),
            patch.object(mj.time, "sleep"),
        ):
            with self.assertRaisesRegex(ValueError, "Cannot verify"):
                mj.auth()

        # Old layouts still pass (sidebar link / Rename folder header) — covered
        # by test_collapsed_sidebar_folder_header_verification and other tests.

        def label_rejected(web):
            with patch.object(mj, "a", side_effect=_fake_a):
                return not mj._has_folder_label(list(mj.walk(web)), self.cfg)

        bad_cases = {
            "wrong name": build(header=header_children(name="Other-Folder")),
            "name prefix only": build(header=header_children(name=TEST_FOLDER_NAME + " copy")),
            "share missing": build(header=header_children(share=False)),
            "back missing": build(header=header_children()[1:]),
            "back points elsewhere": build(
                header=header_children(
                    back_url=f"https://www.midjourney.com/folders/{other_uuid}"
                )
            ),
            "second more-options menu": build(
                header=header_children(
                    extra=[_FakeNode("AXPopUpButton", Title="More options")]
                )
            ),
            "other popup in header": build(
                header=header_children(
                    extra=[_FakeNode("AXPopUpButton", Title="Move to folder")]
                )
            ),
            "folders crumb missing": build(
                header=[header_children()[0], *header_children()[2:]]
            ),
            "extra control in header": build(
                header=header_children(extra=[_FakeNode("AXButton", Title="Delete")])
            ),
            "extra text in header": build(
                header=header_children(extra=[_FakeNode("AXStaticText", Value="shared by someone")])
            ),
            "text area in header": build(
                header=header_children(extra=[_FakeNode("AXTextArea", Title="Prompt")])
            ),
            "second share button": build(
                extra_body=[_FakeNode("AXButton", Title="Share")]
            ),
            "wrong order": build(
                header=[
                    _FakeNode("AXLink", Title="Back", URL=_FakeNSURL("https://www.midjourney.com/folders")),
                    _FakeNode("AXStaticText", Value=TEST_FOLDER_NAME),
                    _FakeNode("AXStaticText", Value="Folders"),
                    _FakeNode("AXButton", Title="Share"),
                ]
            ),
            "name only in body": build(
                header=header_children(name="Other-Folder"),
                extra_body=[_FakeNode("AXStaticText", Value=TEST_FOLDER_NAME)],
            ),
        }
        # Flat nodes without AXParent wiring must fail closed.
        flat = [
            _FakeNode("AXLink", Title="Back", URL=_FakeNSURL("https://www.midjourney.com/folders")),
            _FakeNode("AXStaticText", Value="Folders"),
            _FakeNode("AXStaticText", Value=TEST_FOLDER_NAME),
            _FakeNode("AXButton", Title="Share"),
        ]
        with patch.object(mj, "a", side_effect=_fake_a):
            self.assertFalse(mj._has_breadcrumb_folder_header(flat, self.cfg))
        for name, web in bad_cases.items():
            with self.subTest(name):
                self.assertTrue(label_rejected(web))
                with (
                    patch.object(mj, "a", side_effect=_fake_a),
                    patch.object(mj, "page", return_value=web),
                    patch.object(mj, "press") as press_mock,
                ):
                    with self.assertRaisesRegex(ValueError, "wrong folder label"):
                        mj.auth()
                    press_mock.assert_not_called()

        # Correct name and header, but a different folder UUID in the URL.
        wrong_uuid_web = build(page_url=f"https://www.midjourney.com/folders/{other_uuid}")
        # Correct header on a non-folder Midjourney page.
        explore_web = build(page_url="https://www.midjourney.com/explore")
        for web in (wrong_uuid_web, explore_web):
            with (
                patch.object(mj, "a", side_effect=_fake_a),
                patch.object(mj, "page", return_value=web),
                patch.object(mj, "press") as press_mock,
            ):
                with self.assertRaisesRegex(ValueError, "Please open"):
                    mj.auth()
                press_mock.assert_not_called()

    def test_safari_share_modal_axcontentlist_sole_owner_and_rejection(self):
        def make_main_web():
            return _FakeNode(
                "AXWebArea",
                URL=_FakeNSURL(self.cfg.folder_url),
                children=[
                    _FakeNode(
                        "AXGroup",
                        children=[
                            _FakeNode("AXButton", Title="Back"),
                            _FakeNode("AXStaticText", Title="", Value=TEST_FOLDER_NAME),
                            _FakeNode("AXButton", Title="Rename folder"),
                            _FakeNode("AXButton", Title="Share"),
                        ],
                    )
                ],
            )

        def run_content_list_case(list_nodes):
            close_btn = _FakeNode("AXButton", Title="Close", Description="Close")
            modal = _FakeNode(
                "AXGroup",
                Subrole="AXApplicationDialog",
                Title=f"Share “{TEST_FOLDER_NAME}”",
                children=[
                    _FakeNode(
                        "AXHeading",
                        Title=f"Share “{TEST_FOLDER_NAME}”",
                        children=[
                            _FakeNode("AXStaticText", Value=f"Share “{TEST_FOLDER_NAME}”")
                        ],
                    ),
                    close_btn,
                    _FakeNode("AXComboBox", Title="Add people by username"),
                    _FakeNode("AXPopUpButton", Title="Role", Value="Collaborator"),
                    _FakeNode("AXButton", Title="Add"),
                    *list_nodes,
                    _FakeNode("AXStaticText", Value="GENERAL ACCESS"),
                    _FakeNode(
                        "AXGroup",
                        HasPopup=True,
                        PopupValue="menu",
                        children=[
                            _FakeNode(
                                "AXButton",
                                Title="GENERAL ACCESS Private Only people you add",
                            )
                        ],
                    ),
                ],
            )
            main_web = make_main_web()
            modal_web = _FakeNode(
                "AXWebArea", URL=_FakeNSURL(self.cfg.folder_url), children=[modal]
            )
            with (
                patch.object(mj, "a", side_effect=_fake_a),
                patch.object(mj, "page", side_effect=[main_web, modal_web, main_web]),
                patch.object(mj, "press") as press_mock,
                patch.object(mj.time, "sleep"),
            ):
                try:
                    mj.auth()
                    return True, press_mock.call_args_list, close_btn
                except ValueError:
                    return False, press_mock.call_args_list, close_btn

        # Real Safari WebKit structure: AXGroup(Subrole="AXContentList") with owner in AXLink
        sole_content_list = _FakeNode(
            "AXGroup",
            Subrole="AXContentList",
            children=[
                _FakeNode(
                    "AXGroup",
                    children=[
                        _FakeNode(
                            "AXGroup",
                            children=[
                                _FakeNode(
                                    "AXLink",
                                    Title=TEST_OWNER,
                                    children=[_FakeNode("AXStaticText", Value=TEST_OWNER)],
                                )
                            ],
                        ),
                        _FakeNode(
                            "AXGroup",
                            children=[_FakeNode("AXStaticText", Value="you")],
                        ),
                        _FakeNode("AXStaticText", Value="Owner"),
                    ],
                )
            ],
        )
        ok, calls, close_btn = run_content_list_case([sole_content_list])
        self.assertTrue(ok)
        self.assertIs(calls[-1].args[0], close_btn)

        # Two members inside AXContentList -> MUST REJECT and close modal
        shared_content_list = _FakeNode(
            "AXGroup",
            Subrole="AXContentList",
            children=[
                _FakeNode(
                    "AXGroup",
                    children=[
                        _FakeNode("AXStaticText", Value=TEST_OWNER),
                        _FakeNode("AXStaticText", Value="you"),
                        _FakeNode("AXStaticText", Value="Owner"),
                    ],
                ),
                _FakeNode(
                    "AXGroup",
                    children=[
                        _FakeNode("AXStaticText", Value="alice"),
                        _FakeNode("AXStaticText", Value="Collaborator"),
                    ],
                ),
            ],
        )
        ok, calls, close_btn = run_content_list_case([shared_content_list])
        self.assertFalse(ok)
        self.assertIs(calls[-1].args[0], close_btn)

        # Two AXContentLists in modal (e.g. members + pending) -> MUST REJECT
        pending_content_list = _FakeNode(
            "AXGroup",
            Subrole="AXContentList",
            children=[
                _FakeNode("AXStaticText", Value="bob"),
                _FakeNode("AXStaticText", Value="Pending"),
            ],
        )
        ok, calls, close_btn = run_content_list_case(
            [sole_content_list, pending_content_list]
        )
        self.assertFalse(ok)
        self.assertIs(calls[-1].args[0], close_btn)

    def test_safari_download_permission_dialog_reports_clear_error(self):
        dlg = _FakeNode(
            "AXGroup",
            Subrole="AXDialog",
            Title="Do you want to allow downloads on “www.midjourney.com”?",
            children=[
                _FakeNode("AXButton", Title="Cancel"),
                _FakeNode("AXButton", Title="Allow"),
            ],
        )
        win = _FakeNode(
            "AXWindow",
            Subrole="AXStandardWindow",
            children=[_FakeNode("AXSplitGroup", children=[_FakeNode("AXTabGroup", children=[dlg])])],
        )
        with (
            patch.object(mj, "a", side_effect=_fake_a),
            patch.object(mj, "window", return_value=win),
        ):
            with self.assertRaisesRegex(ValueError, "Allow downloads for www.midjourney.com"):
                mj.page()

    def test_auto_allow_safari_downloads_config_defaults_and_validation(self):
        example = json.loads(
            (Path(mj.__file__).resolve().parent / "config.example.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertIs(example["auto_allow_safari_downloads"], False)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "config.json").write_text(
                json.dumps(
                    {
                        "folder_id": TEST_FOLDER_ID,
                        "folder_name": TEST_FOLDER_NAME,
                        "owner": TEST_OWNER,
                        "browser_app": "Safari",
                    }
                ),
                encoding="utf-8",
            )
            cfg_default = mj.load_config(env={}, root=root)
            self.assertFalse(cfg_default.auto_allow_safari_downloads)

            cfg_env_true = mj.load_config(
                env={"MJ_AUTO_ALLOW_SAFARI_DOWNLOADS": "true"}, root=root
            )
            self.assertTrue(cfg_env_true.auto_allow_safari_downloads)

            (root / "config.json").write_text(
                json.dumps(
                    {
                        "folder_id": TEST_FOLDER_ID,
                        "folder_name": TEST_FOLDER_NAME,
                        "owner": TEST_OWNER,
                        "browser_app": "Safari",
                        "auto_allow_safari_downloads": True,
                    }
                ),
                encoding="utf-8",
            )
            cfg_json_true = mj.load_config(env={}, root=root)
            self.assertTrue(cfg_json_true.auto_allow_safari_downloads)

            cfg_env_false = mj.load_config(
                env={"MJ_AUTO_ALLOW_SAFARI_DOWNLOADS": "false"}, root=root
            )
            self.assertFalse(cfg_env_false.auto_allow_safari_downloads)

            with self.assertRaises(mj.ConfigError):
                mj.load_config(
                    env={"MJ_AUTO_ALLOW_SAFARI_DOWNLOADS": "always"}, root=root
                )

    def test_auto_allow_safari_download_dialog_matches_strictly_and_blocks_adversarial(
        self,
    ):
        safari_cfg = mj.Config(
            folder_id=TEST_FOLDER_ID,
            folder_name=TEST_FOLDER_NAME,
            owner=TEST_OWNER,
            browser_app="Safari",
            browser_bundle_id="com.apple.Safari",
            output_dir=self.base / "out",
            state_dir=self.base / "state",
            browser_downloads_dir=self.base / "browser-downloads",
            auto_allow_safari_downloads=True,
        )
        mj.set_config(safari_cfg)

        # 1. Chinese AXSheet with nested AXDialog wrapping same 允许 button -> allowed & deduplicated
        allow_zh = _FakeNode("AXButton", Title="允许", Enabled=True)
        cancel_zh = _FakeNode("AXButton", Title="取消", Enabled=True)
        inner_dlg = _FakeNode(
            "AXGroup",
            Subrole="AXDialog",
            children=[
                _FakeNode(
                    "AXStaticText",
                    Value="你要允许“www.midjourney.com”上的下载吗？",
                ),
                cancel_zh,
                allow_zh,
            ],
        )
        sheet_zh = _FakeNode("AXSheet", children=[inner_dlg])
        tab_group = _FakeNode("AXTabGroup", children=[sheet_zh])
        win = _FakeNode(
            "AXWindow",
            Subrole="AXStandardWindow",
            children=[_FakeNode("AXSplitGroup", children=[tab_group])],
        )
        web_area = _FakeNode("AXWebArea", URL=safari_cfg.folder_url)

        def press_dismiss(btn):
            self.assertIs(btn, allow_zh)
            tab_group.children[:] = [web_area]

        with (
            patch.object(mj, "a", side_effect=_fake_a),
            patch.object(mj, "window", return_value=win),
            patch.object(mj, "press", side_effect=press_dismiss) as mock_press,
            patch.object(mj.time, "sleep"),
        ):
            got = mj.page()
            self.assertIs(got, web_area)
            self.assertEqual(mock_press.call_count, 1)

        # 2. Adversarial dialogs that MUST NEVER be matched or pressed
        adversarial_cases = [
            # Wrong domain / subdomain / suffix
            _FakeNode(
                "AXGroup",
                Subrole="AXDialog",
                Title="Do you want to allow downloads on “evil.com”?",
                children=[
                    _FakeNode("AXButton", Title="Cancel"),
                    _FakeNode("AXButton", Title="Allow"),
                ],
            ),
            _FakeNode(
                "AXGroup",
                Subrole="AXDialog",
                Title="你要允许“www.midjourney.com.evil.com”上的下载吗？",
                children=[
                    _FakeNode("AXButton", Title="取消"),
                    _FakeNode("AXButton", Title="允许"),
                ],
            ),
            _FakeNode(
                "AXGroup",
                Subrole="AXDialog",
                Title="Do you want to allow downloads on “midjourney.com”?",
                children=[
                    _FakeNode("AXButton", Title="Cancel"),
                    _FakeNode("AXButton", Title="Allow"),
                ],
            ),
            # Non-download permission prompt on www.midjourney.com
            _FakeNode(
                "AXGroup",
                Subrole="AXDialog",
                Title="Do you want to allow “www.midjourney.com” to use your camera?",
                children=[
                    _FakeNode("AXButton", Title="Cancel"),
                    _FakeNode("AXButton", Title="Allow"),
                ],
            ),
            # macOS TCC system-style text
            _FakeNode(
                "AXDialog",
                Title="“Safari”想访问您“下载”文件夹中的文件。",
                children=[
                    _FakeNode("AXButton", Title="不允许"),
                    _FakeNode("AXButton", Title="允许"),
                ],
            ),
            # Unexpected extra button
            _FakeNode(
                "AXGroup",
                Subrole="AXDialog",
                Title="Do you want to allow downloads on “www.midjourney.com”?",
                children=[
                    _FakeNode("AXButton", Title="Cancel"),
                    _FakeNode("AXButton", Title="Allow"),
                    _FakeNode("AXButton", Title="Always Allow"),
                ],
            ),
            # Fake web DOM dialog inside AXWebArea MUST NEVER be touched
            _FakeNode(
                "AXWebArea",
                URL=safari_cfg.folder_url,
                children=[
                    _FakeNode(
                        "AXGroup",
                        Subrole="AXDialog",
                        Title="Do you want to allow downloads on “www.midjourney.com”?",
                        children=[
                            _FakeNode("AXButton", Title="Cancel"),
                            _FakeNode("AXButton", Title="Allow"),
                        ],
                    )
                ],
            ),
        ]
        for case_node in adversarial_cases:
            adv_win = _FakeNode(
                "AXWindow", Subrole="AXStandardWindow", children=[case_node]
            )
            with (
                patch.object(mj, "a", side_effect=_fake_a),
                patch.object(mj, "press") as mock_press,
            ):
                self.assertIsNone(mj._find_safari_download_dialog(adv_win))
                self.assertFalse(mj._try_allow_safari_download_dialog(adv_win, safari_cfg))
                mock_press.assert_not_called()

        # 3. Chromium config with auto_allow_safari_downloads=True never triggers Safari auto-allow
        chrome_cfg = mj.Config(
            folder_id=TEST_FOLDER_ID,
            folder_name=TEST_FOLDER_NAME,
            owner=TEST_OWNER,
            browser_app="Google Chrome",
            browser_bundle_id="com.google.Chrome",
            output_dir=self.base / "out",
            state_dir=self.base / "state",
            browser_downloads_dir=self.base / "browser-downloads",
            auto_allow_safari_downloads=True,
        )
        en_dlg = _FakeNode(
            "AXGroup",
            Subrole="AXDialog",
            Title="Do you want to allow downloads on “www.midjourney.com”?",
            children=[
                _FakeNode("AXButton", Title="Cancel"),
                _FakeNode("AXButton", Title="Allow"),
            ],
        )
        en_win = _FakeNode("AXWindow", Subrole="AXStandardWindow", children=[en_dlg])
        with (
            patch.object(mj, "a", side_effect=_fake_a),
            patch.object(mj, "press") as mock_press,
        ):
            self.assertFalse(mj._try_allow_safari_download_dialog(en_win, chrome_cfg))
            mock_press.assert_not_called()

        # 4. AX block surfaces explicit error without silent bypass
        with (
            patch.object(mj, "a", side_effect=_fake_a),
            patch.object(mj, "window", return_value=en_win),
            patch.object(mj, "press", side_effect=ValueError("No AXPress")),
        ):
            with self.assertRaisesRegex(ValueError, "macOS Accessibility blocked"):
                mj._try_allow_safari_download_dialog(en_win, safari_cfg)

    def test_safari_consecutive_get_image_auto_allows_download_sheet_and_ignores_stale(
        self,
    ):
        safari_cfg = mj.Config(
            folder_id=TEST_FOLDER_ID,
            folder_name=TEST_FOLDER_NAME,
            owner=TEST_OWNER,
            browser_app="Safari",
            browser_bundle_id="com.apple.Safari",
            output_dir=self.base / "out",
            state_dir=self.base / "state",
            browser_downloads_dir=self.base / "browser-downloads",
            auto_allow_safari_downloads=True,
        )
        safari_cfg.browser_downloads_dir.mkdir(parents=True, exist_ok=True)
        mj.set_config(safari_cfg)

        job_id = "cccccccc-dddd-4eee-8fff-000000000000"
        # Build minimal valid PNG bytes (>10KB) with distinct content per index
        def make_png(tag: bytes) -> bytes:
            header = b"\x89PNG\r\n\x1a\n"
            ihdr = struct.pack(">I4sIIBBBBB", 13, b"IHDR", 896, 1152, 8, 2, 0, 0, 0) + b"\x00\x00\x00\x00"
            payload = (tag * 3000)[:12000]
            idat = struct.pack(">I4s", len(payload), b"IDAT") + payload + b"\x00\x00\x00\x00"
            iend = struct.pack(">I4s", 0, b"IEND") + b"\xaeB`\x82"
            return header + ihdr + idat + iend

        # Pre-existing stale file for index 0 (older mtime) must be ignored in favor of new -2.png
        stale_p = safari_cfg.browser_downloads_dir / f"{TEST_OWNER}_old_{job_id}_0.png"
        stale_p.write_bytes(make_png(b"STALE"))
        old_time = time.time() - 600
        os.utime(stale_p, (old_time, old_time))

        folder_links = [
            _FakeNode(
                "AXLink",
                Title=f"prompt {k}",
                URL=f"https://www.midjourney.com/jobs/{job_id}?index={k}",
            )
            for k in range(4)
        ]
        folder_web = _FakeNode("AXWebArea", URL=safari_cfg.folder_url, children=folder_links)
        tab_group = _FakeNode("AXTabGroup", children=[folder_web])
        win = _FakeNode("AXWindow", Subrole="AXStandardWindow", children=[tab_group])

        state = {"active_idx": None, "allow_presses": 0}
        download_btns = {}
        close_btns = {}
        allow_btns = {}

        for k in range(4):
            dl_btn = _FakeNode("AXButton", Title="Download image")
            cl_btn = _FakeNode("AXButton", Title="Close")
            al_btn = _FakeNode("AXButton", Title="允许", Enabled=True)
            download_btns[k] = dl_btn
            close_btns[k] = cl_btn
            allow_btns[k] = al_btn

        def fake_press(btn):
            if btn in folder_links:
                idx = folder_links.index(btn)
                state["active_idx"] = idx
                detail_web = _FakeNode(
                    "AXWebArea",
                    URL=f"https://www.midjourney.com/jobs/{job_id}?index={idx}&thread=t1",
                    children=[
                        _FakeNode("AXLink", Title=TEST_FOLDER_NAME, URL=safari_cfg.folder_url),
                        download_btns[idx],
                        close_btns[idx],
                    ],
                )
                tab_group.children[:] = [detail_web]
            elif btn in download_btns.values():
                idx = state["active_idx"]
                if idx == 0:
                    # Simulate Safari showing Chinese download confirmation sheet on first download
                    sheet = _FakeNode(
                        "AXSheet",
                        children=[
                            _FakeNode(
                                "AXStaticText",
                                Value="你要允许“www.midjourney.com”上的下载吗？",
                            ),
                            _FakeNode("AXButton", Title="取消", Enabled=True),
                            allow_btns[idx],
                        ],
                    )
                    tab_group.children[:] = [tab_group.children[0], sheet]
                else:
                    out_p = safari_cfg.browser_downloads_dir / f"{TEST_OWNER}_img_{job_id}_{idx}.png"
                    out_p.write_bytes(make_png(f"IMG{idx}".encode()))
            elif btn in allow_btns.values():
                idx = state["active_idx"]
                state["allow_presses"] += 1
                # Dismiss sheet and deliver -2.png (Safari dedupe filename)
                tab_group.children[:] = [tab_group.children[0]]
                out_p = safari_cfg.browser_downloads_dir / f"{TEST_OWNER}_img_{job_id}_{idx}-2.png"
                out_p.write_bytes(make_png(f"NEW{idx}".encode()))
            elif btn in close_btns.values():
                state["active_idx"] = None
                tab_group.children[:] = [folder_web]
            else:
                raise AssertionError(f"Unexpected press: {btn}")

        with (
            patch.object(mj, "a", side_effect=_fake_a),
            patch.object(mj, "window", return_value=win),
            patch.object(mj, "press", side_effect=fake_press),
            patch.object(mj.time, "sleep"),
        ):
            results = [mj.get_image(job_id, k) for k in range(4)]

        self.assertEqual(state["allow_presses"], 1)
        self.assertEqual(len(results), 4)
        self.assertEqual(
            results[0]["sha256"], hashlib.sha256(make_png(b"NEW0")).hexdigest()
        )
        for k in range(1, 4):
            self.assertEqual(
                results[k]["sha256"],
                hashlib.sha256(make_png(f"IMG{k}".encode())).hexdigest(),
            )


if __name__ == "__main__":
    unittest.main()
