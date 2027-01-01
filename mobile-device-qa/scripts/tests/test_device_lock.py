#!/usr/bin/env python3
"""Unit tests for Orca device_lock.py."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "device_lock.py"
if str(SCRIPT.parent) not in sys.path:
    sys.path.insert(0, str(SCRIPT.parent))


def run_cli(lock_dir: Path, *args: str) -> tuple[int, dict]:
    proc = subprocess.run(
        [sys.executable, "-B", str(SCRIPT), "--lock-dir", str(lock_dir), "--json", *args],
        text=True,
        capture_output=True,
        check=False,
    )
    payload = json.loads(proc.stdout) if proc.stdout.strip() else {}
    return proc.returncode, payload


class DeviceLockTests(unittest.TestCase):
    def test_wildcard_release_auto_resolves_sole_owner_device_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ld = Path(tmp)
            rc, acq = run_cli(
                ld, "acquire", "--platform", "android", "--device", "TESTDEV001A",
                "--owner", "item:33", "--item", "33", "--chat", "chat-1", "--ttl", "15"
            )
            self.assertEqual(rc, 0)
            self.assertEqual(acq["lock"]["key"], "android--testdev001a")

            # Another waiter enqueues on the same specific device
            rc_enq, _ = run_cli(
                ld, "enqueue", "--platform", "android", "--device", "TESTDEV001A",
                "--owner", "item:67", "--item", "67", "--chat", "chat-2", "--priority", "short"
            )
            self.assertEqual(rc_enq, 0)

            # Release accidentally omits --device: must auto-resolve, release lock, and wake specific waiter
            rc_rel, rel = run_cli(
                ld, "release", "--platform", "android", "--owner", "item:33",
                "--restored-note", "ok"
            )
            self.assertEqual(rc_rel, 0)
            self.assertEqual(rel["status"], "released")
            self.assertEqual(rel["released_lock"]["key"], "android--testdev001a")
            self.assertEqual(rel["resolved_from_wildcard"], ["android->android--testdev001a"])
            self.assertEqual(rel["next_waiter"]["owner"], "item:67")
            self.assertFalse((ld / "android--testdev001a.lock.json").exists())

            hist = [json.loads(ln) for ln in (ld / "history.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertTrue(hist[-1].get("resolved_from_wildcard"))

    def test_wildcard_release_refuses_ambiguous_multi_device_locks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ld = Path(tmp)
            rc1, _ = run_cli(ld, "acquire", "--platform", "android", "--device", "devA", "--owner", "item:99")
            rc2, _ = run_cli(ld, "acquire", "--platform", "android", "--device", "devB", "--owner", "item:99")
            self.assertEqual((rc1, rc2), (0, 0))

            rc_rel, rel = run_cli(ld, "release", "--platform", "android", "--owner", "item:99")
            self.assertEqual(rc_rel, 2)
            self.assertEqual(rel["status"], "ambiguous_device_locks")
            self.assertEqual(sorted(rel["held_by_owner_on_platform"]), ["android--deva", "android--devb"])
            self.assertTrue((ld / "android--deva.lock.json").exists())
            self.assertTrue((ld / "android--devb.lock.json").exists())

    def test_wildcard_renew_hints_specific_device_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ld = Path(tmp)
            rc, _ = run_cli(ld, "acquire", "--platform", "android", "--device", "TESTDEV001A", "--owner", "item:33")
            self.assertEqual(rc, 0)

            rc_ren, ren = run_cli(ld, "renew", "--platform", "android", "--owner", "item:33", "--ttl", "20")
            self.assertEqual(rc_ren, 2)
            self.assertEqual(ren["status"], "not_locked")
            self.assertEqual(ren["held_by_owner_on_platform"], ["android--testdev001a"])

    def test_serial_as_platform_emits_non_blocking_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ld = Path(tmp)
            rc, acq = run_cli(ld, "acquire", "--platform", "MOCKSERIAL00123456", "--owner", "bot-x")
            self.assertEqual(rc, 0)
            self.assertTrue(acq.get("platform_warnings"))
            self.assertIn("--platform android --device mockserial00123456", acq["platform_warnings"][0].lower())

    def test_distinct_android_devices_run_concurrently_while_wildcard_blocks_both(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ld = Path(tmp)
            rc1, _ = run_cli(ld, "acquire", "--platform", "android", "--device", "TESTDEV001A", "--owner", "item:33")
            rc2, _ = run_cli(ld, "acquire", "--platform", "android", "--device", "MOCKSERIAL00123456", "--owner", "bot7")
            self.assertEqual((rc1, rc2), (0, 0))

            rc_wild, wild = run_cli(ld, "acquire", "--platform", "android", "--owner", "item:88")
            self.assertEqual(rc_wild, 2)
            self.assertEqual(wild["status"], "busy")

    def test_chat_id_prefixes_are_normalized_on_acquire_enqueue_and_renew(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ld = Path(tmp)
            rc, acq = run_cli(
                ld, "acquire", "--platform", "ohos", "--owner", "item:101",
                "--item", "101", "--chat", "orca_session_id:9c520b76-dda5-41af-aa57-21a52862903d", "--ttl", "20"
            )
            self.assertEqual(rc, 0)
            self.assertEqual(acq["lock"]["chat"], "9c520b76-dda5-41af-aa57-21a52862903d")

            rc_enq, enq = run_cli(
                ld, "enqueue", "--platform", "ohos", "--owner", "item:91",
                "--item", "91", "--chat", "chat:217170f0-4339-47ed-a580-9ced179581d7", "--priority", "short"
            )
            self.assertEqual(rc_enq, 0)
            self.assertEqual(enq["entry"]["chat"], "217170f0-4339-47ed-a580-9ced179581d7")

            rc_ren, ren = run_cli(
                ld, "renew", "--platform", "ohos", "--owner", "item:101",
                "--chat", "orca_session_id:aaaa-bbbb", "--ttl", "25"
            )
            self.assertEqual(rc_ren, 0)
            self.assertEqual(ren["lock"]["chat"], "aaaa-bbbb")

    def test_release_with_handoff_bot_prefers_item_and_falls_back_to_chat(self) -> None:
        import os
        import stat

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ld = tmp_path / "locks"
            sent_log = tmp_path / "sent.jsonl"
            fake_orca = tmp_path / "fake_orca.py"
            fake_orca.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, sys\n"
                "argv = sys.argv[1:]\n"
                "with open(os.environ['FAKE_ORCA_LOG'], 'a', encoding='utf-8') as f:\n"
                "    f.write(json.dumps(argv, ensure_ascii=False) + '\\n')\n"
                "if os.environ.get('FAIL_ITEM_ROUTE') == '1' and '--item' in argv:\n"
                "    sys.stderr.write('item route error\\n')\n"
                "    raise SystemExit(1)\n"
                "print('sent-ok')\n",
                encoding="utf-8",
            )
            fake_orca.chmod(fake_orca.stat().st_mode | stat.S_IEXEC)

            # Case 1: waiter has both item and chat -> routes via --item (immune to chat handoff drift)
            run_cli(ld, "acquire", "--platform", "ohos", "--owner", "item:98", "--item", "98", "--chat", "chat-98")
            run_cli(
                ld, "enqueue", "--platform", "ohos", "--owner", "item:91",
                "--item", "91", "--chat", "orca_session_id:stale-chat-91", "--purpose", "禅道5942复验"
            )
            env = {**os.environ, "ORCA_CLI_COMMAND": str(fake_orca), "FAKE_ORCA_LOG": str(sent_log)}
            proc = subprocess.run(
                [
                    sys.executable, "-B", str(SCRIPT), "--lock-dir", str(ld), "--json",
                    "release", "--platform", "ohos", "--owner", "item:98",
                    "--restored-note", "restored", "--handoff-bot", "qa-bot",
                ],
                text=True, capture_output=True, check=False, env=env,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            rel = json.loads(proc.stdout)
            self.assertEqual(rel["status"], "released")
            self.assertEqual(len(rel["handoffs"]), 1)
            self.assertEqual(rel["handoffs"][0]["status"], "sent")
            self.assertEqual(rel["handoffs"][0]["route"], "item")
            self.assertEqual(rel["handoffs"][0]["target"], "91")

            calls = [json.loads(ln) for ln in sent_log.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(calls), 1)
            self.assertIn("--item", calls[0])
            self.assertEqual(calls[0][calls[0].index("--item") + 1], "91")
            self.assertIn("orchestration reply --id", calls[0][calls[0].index("--body") + 1])

            # Case 2: --item route fails -> automatically falls back to normalized --chat
            sent_log.unlink()
            run_cli(
                ld, "acquire", "--platform", "ohos", "--owner", "item:99",
                "--item", "99", "--chat", "chat-99", "--bypass-reservation"
            )
            env_fb = {**env, "FAIL_ITEM_ROUTE": "1"}
            proc_fb = subprocess.run(
                [
                    sys.executable, "-B", str(SCRIPT), "--lock-dir", str(ld), "--json",
                    "release", "--platform", "ohos", "--owner", "item:99",
                    "--restored-note", "restored", "--handoff-bot", "qa-bot",
                ],
                text=True, capture_output=True, check=False, env=env_fb,
            )
            self.assertEqual(proc_fb.returncode, 0, proc_fb.stderr)
            rel_fb = json.loads(proc_fb.stdout)
            self.assertEqual(rel_fb["handoffs"][0]["status"], "sent")
            self.assertEqual(rel_fb["handoffs"][0]["route"], "chat")
            self.assertEqual(rel_fb["handoffs"][0]["target"], "stale-chat-91")

            calls_fb = [json.loads(ln) for ln in sent_log.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(calls_fb), 2)
            self.assertEqual(calls_fb[1][calls_fb[1].index("--chat") + 1], "stale-chat-91")

            hist = [json.loads(ln) for ln in (ld / "history.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(hist[-1]["event"], "handoff_sent")
            self.assertEqual(hist[-1]["route"], "chat")


class ExpiredReaperTests(unittest.TestCase):
    def test_reap_expired_reclaims_and_handoffs_by_item(self) -> None:
        import os
        import stat
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ld = root / "locks"
            rc, _ = run_cli(ld, "acquire", "--platform", "ohos", "--owner", "item:98", "--item", "98", "--chat", "old-chat", "--ttl", "1")
            self.assertEqual(rc, 0)
            lock = ld / "ohos.lock.json"
            data = json.loads(lock.read_text())
            data["expires_at"] = "2000-01-01T00:00:00+00:00"
            lock.write_text(json.dumps(data), encoding="utf-8")
            run_cli(ld, "enqueue", "--platform", "ohos", "--owner", "item:91", "--item", "91", "--chat", "stale-chat", "--priority", "short")
            fake = root / "fake_orca.py"
            sent = root / "sent.jsonl"
            fake.write_text("#!/usr/bin/env python3\nimport os,sys\nopen(os.environ['FAKE_LOG'],'a').write(' '.join(sys.argv[1:])+'\\n')\n", encoding="utf-8")
            fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
            env = {**os.environ, "ORCA_CLI_COMMAND": str(fake), "FAKE_LOG": str(sent)}
            proc = subprocess.run([sys.executable, "-B", str(SCRIPT), "--lock-dir", str(ld), "--json", "reap-expired", "--handoff-bot", "qa-bot"], text=True, capture_output=True, env=env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout)
            self.assertEqual(out["status"], "reaped")
            self.assertEqual(out["reclaimed"][0]["owner"], "item:98")
            self.assertEqual(out["next_waiter"]["item"], "91")
            self.assertFalse(lock.exists())
            self.assertIn("--item 91", sent.read_text())
            history = [json.loads(x) for x in (ld / "history.jsonl").read_text().splitlines()]
            self.assertEqual(history[-2]["event"], "expire_reclaim")
            self.assertEqual(history[-1]["event"], "handoff_sent")

    def test_reap_expired_does_not_touch_live_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ld = Path(tmp)
            run_cli(ld, "acquire", "--platform", "ios", "--owner", "item:1", "--ttl", "15")
            rc, out = run_cli(ld, "reap-expired", "--platform", "ios")
            self.assertEqual(rc, 0)
            self.assertEqual(out["reclaimed"], [])
            self.assertEqual(out["status"], "reaped")
            self.assertTrue((ld / "ios.lock.json").exists())

    def test_reap_expired_without_waiter_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ld = Path(tmp)
            run_cli(ld, "acquire", "--platform", "ble", "--owner", "item:2", "--ttl", "1")
            lock = ld / "ble.lock.json"
            data = json.loads(lock.read_text())
            data["expires_at"] = "2000-01-01T00:00:00+00:00"
            lock.write_text(json.dumps(data), encoding="utf-8")
            rc, out = run_cli(ld, "reap-expired", "--platform", "ble")
            self.assertEqual(rc, 0)
            self.assertEqual(len(out["reclaimed"]), 1)
            rc2, out2 = run_cli(ld, "reap-expired", "--platform", "ble")
            self.assertEqual(rc2, 0)
            self.assertEqual(out2["reclaimed"], [])

    def test_reap_expired_defers_active_dispatch(self) -> None:
        import os
        import stat
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ld = root / "locks"
            rc, _ = run_cli(ld, "acquire", "--platform", "ohos", "--owner", "item:98", "--dispatch", "ctx-live", "--ttl", "1")
            self.assertEqual(rc, 0)
            lock = ld / "ohos.lock.json"
            data = json.loads(lock.read_text())
            data["expires_at"] = "2000-01-01T00:00:00+00:00"
            lock.write_text(json.dumps(data), encoding="utf-8")
            fake = root / "fake_orca.py"
            fake.write_text(
                "#!/usr/bin/env python3\n"
                "import json\n"
                "print(json.dumps({'result': {'items': [{'dispatchId': 'ctx-live', 'state': 'working'}]}}))\n",
                encoding="utf-8",
            )
            fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
            env = {**os.environ, "ORCA_CLI_COMMAND": str(fake)}
            proc = subprocess.run(
                [sys.executable, "-B", str(SCRIPT), "--lock-dir", str(ld), "--json", "reap-expired", "--platform", "ohos"],
                text=True, capture_output=True, check=False, env=env,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout)
            self.assertEqual(out["reclaimed"], [])
            self.assertEqual(out["deferred"][0]["reason"], "active_dispatch")
            self.assertTrue(lock.exists())


class GuardrailTests(unittest.TestCase):
    def test_single_device_platform_rejects_device_suffix_on_acquire_and_enqueue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ld = Path(tmp)
            rc_acq, acq = run_cli(
                ld, "acquire", "--platform", "ohos", "--device", "6CS9K26107109366", "--owner", "item:98"
            )
            self.assertEqual(rc_acq, 1)
            self.assertEqual(acq["status"], "error")
            self.assertIn("Single-device platform 'ohos'", acq["message"])
            self.assertFalse((ld / "ohos--6cs9k26107109366.lock.json").exists())

            rc_enq, enq = run_cli(
                ld, "enqueue", "--platform", "ios", "--device", "iphone16", "--owner", "item:103"
            )
            self.assertEqual(rc_enq, 1)
            self.assertEqual(enq["status"], "error")
            self.assertIn("Single-device platform 'ios'", enq["message"])

            # Explicit override works when genuinely needed
            rc_ov, ov = run_cli(
                ld, "acquire", "--platform", "ohos", "--device", "6CS9K26107109366",
                "--owner", "item:98", "--allow-device-key"
            )
            self.assertEqual(rc_ov, 0)
            self.assertEqual(ov["lock"]["key"], "ohos--6cs9k26107109366")

    def test_artifact_precheck_blocks_missing_empty_or_unsigned_and_allows_signed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ld = root / "locks"

            # Missing file -> blocked, lock not created
            rc_miss, miss = run_cli(
                ld, "acquire", "--platform", "ohos", "--owner", "item:98",
                "--artifact", str(root / "nope.hap")
            )
            self.assertEqual(rc_miss, 1)
            self.assertIn("does not exist", miss["message"])
            self.assertFalse((ld / "ohos.lock.json").exists())

            # Empty file -> blocked
            empty_hap = root / "candidate.hap"
            empty_hap.write_bytes(b"")
            rc_emp, emp = run_cli(
                ld, "acquire", "--platform", "ohos", "--owner", "item:98",
                "--artifact", str(empty_hap)
            )
            self.assertEqual(rc_emp, 1)
            self.assertIn("empty", emp["message"])

            # Unsigned filename -> blocked unless --allow-unsigned
            unsigned_hap = root / "entry-default-unsigned.hap"
            unsigned_hap.write_bytes(b"zipdata")
            rc_uns, uns = run_cli(
                ld, "acquire", "--platform", "ohos", "--owner", "item:98",
                "--artifact", str(unsigned_hap)
            )
            self.assertEqual(rc_uns, 1)
            self.assertIn("unsigned", uns["message"])

            # Signed non-empty file -> allowed and recorded on lock
            signed_hap = root / "candidate-signed.hap"
            signed_hap.write_bytes(b"signed-hap-payload")
            rc_ok, ok = run_cli(
                ld, "acquire", "--platform", "ohos", "--owner", "item:98",
                "--artifact", str(signed_hap)
            )
            self.assertEqual(rc_ok, 0)
            self.assertEqual(len(ok["lock"]["artifacts"]), 1)
            self.assertEqual(ok["lock"]["artifacts"][0]["size_bytes"], len(b"signed-hap-payload"))

    def test_release_reserves_next_waiter_blocks_line_cutting_and_auto_expires(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ld = Path(tmp)
            rc, _ = run_cli(ld, "acquire", "--platform", "ohos", "--owner", "item:98", "--item", "98", "--ttl", "15")
            self.assertEqual(rc, 0)
            rc_enq, _ = run_cli(
                ld, "enqueue", "--platform", "ohos", "--owner", "item:101",
                "--item", "101", "--chat", "chat-101", "--priority", "short"
            )
            self.assertEqual(rc_enq, 0)

            # Release without --handoff-bot reserves next_waiter and surfaces actionable warning
            rc_rel, rel = run_cli(
                ld, "release", "--platform", "ohos", "--owner", "item:98",
                "--restored-note", "restored"
            )
            self.assertEqual(rc_rel, 0)
            self.assertTrue(rel.get("handoff_omitted_warning"))
            self.assertTrue(rel["next_waiter"].get("reserved_until"))

            # Former owner immediately trying to re-acquire is blocked by 90s reservation window
            rc_cut, cut = run_cli(ld, "acquire", "--platform", "ohos", "--owner", "item:98", "--item", "98")
            self.assertEqual(rc_cut, 2)
            self.assertEqual(cut["status"], "reserved_for_waiter")
            self.assertEqual(cut["reserved_waiter"]["owner"], "item:101")
            self.assertFalse((ld / "ohos.lock.json").exists())

            # Reserved waiter claims lock smoothly and is popped from queue
            rc_claim, claim = run_cli(ld, "acquire", "--platform", "ohos", "--owner", "item:101", "--item", "101")
            self.assertEqual(rc_claim, 0)
            self.assertEqual(claim["status"], "acquired")
            self.assertFalse((ld / "ohos.queue.json").exists())

            # Expired reservation auto-clears (zero deadlock risk)
            run_cli(ld, "enqueue", "--platform", "ohos", "--owner", "item:93", "--item", "93", "--priority", "short")
            run_cli(ld, "release", "--platform", "ohos", "--owner", "item:101", "--restored-note", "done")
            qpath = ld / "ohos.queue.json"
            qdata = json.loads(qpath.read_text(encoding="utf-8"))
            qdata[0]["reserved_until"] = "2000-01-01T00:00:00+00:00"
            qpath.write_text(json.dumps(qdata), encoding="utf-8")

            rc_after_exp, after_exp = run_cli(ld, "acquire", "--platform", "ohos", "--owner", "item:99", "--item", "99")
            self.assertEqual(rc_after_exp, 0)
            self.assertEqual(after_exp["status"], "acquired")

    def test_ttl_minutes_alias_and_empty_restored_note_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ld = Path(tmp)
            rc_acq, acq = run_cli(
                ld, "acquire", "--platform", "android", "--device", "TESTDEV001A",
                "--owner", "item:33", "--ttl-minutes", "30"
            )
            self.assertEqual(rc_acq, 0, acq)
            self.assertEqual(acq["lock"]["ttl_minutes"], 30)

            rc_ren, ren = run_cli(
                ld, "renew", "--platform", "android", "--device", "TESTDEV001A",
                "--owner", "item:33", "--ttl-minutes", "25"
            )
            self.assertEqual(rc_ren, 0, ren)
            self.assertEqual(ren["lock"]["ttl_minutes"], 25)

            # Release without --restored-note succeeds (non-blocking) but emits restored_note_omitted_warning
            rc_rel, rel = run_cli(
                ld, "release", "--platform", "android", "--device", "TESTDEV001A",
                "--owner", "item:33"
            )
            self.assertEqual(rc_rel, 0, rel)
            self.assertTrue(rel.get("restored_note_omitted_warning"))
            self.assertIn("--restored-note", rel["message"])

    def test_trailing_global_flags_and_suffixed_item_owner_routing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ld = Path(tmp)
            # Verify --json and --lock-dir accepted AFTER subcommand (matches automation prompt order)
            proc = subprocess.run(
                [sys.executable, str(SCRIPT), "reap-expired", "--handoff-bot", "qa-bot", "--lock-dir", str(ld), "--json"],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout)
            self.assertEqual(out["status"], "reaped")

            # Verify suffixed item owners route to --item even when --item is omitted
            rc_acq, _ = run_cli(ld, "acquire", "--platform", "ios", "--owner", "item:209-ios", "--ttl", "15")
            self.assertEqual(rc_acq, 0)
            rc_enq, _ = run_cli(ld, "enqueue", "--platform", "ios", "--owner", "item33-qa-283-ios", "--priority", "short")
            self.assertEqual(rc_enq, 0)
            rc_rel, rel = run_cli(
                ld, "release", "--platform", "ios", "--owner", "item:209-ios",
                "--restored-note", "done", "--handoff-bot", "qa-bot", "--handoff-dry-run"
            )
            self.assertEqual(rc_rel, 0, rel)
            self.assertEqual(rel["handoffs"][0]["status"], "dry_run")
            self.assertEqual(rel["handoffs"][0]["route"], "item")
            self.assertEqual(rel["handoffs"][0]["target"], "33")
            # Non-item owners must still return None (never misrouted)
            import device_lock as dl
            self.assertIsNone(dl.normalize_item_id("bot7-v112-test"))
            self.assertIsNone(dl.normalize_item_id("alma-shumi-annual283-ios"))
            self.assertEqual(dl.normalize_item_id("item:209-ios"), "209")
            self.assertEqual(dl.normalize_item_id("item33-qa-283-ios"), "33")

    def test_mobile_qa_lock_dir_env_and_optional_pid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {**__import__("os").environ, "MOBILE_QA_LOCK_DIR": tmp}
            env.pop("DEVICE_LOCK_DIR", None)
            proc = subprocess.run(
                [
                    sys.executable, "-B", str(SCRIPT), "--json",
                    "acquire", "--platform", "ios", "--owner", "qa-run-1",
                    "--pid", "42424", "--ttl", "10",
                ],
                text=True, capture_output=True, check=False, env=env,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout)
            self.assertEqual(out["lock"]["pid"], 42424)
            self.assertTrue((Path(tmp) / "ios.lock.json").exists())


if __name__ == "__main__":
    unittest.main()
