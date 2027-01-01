#!/usr/bin/env python3
"""Unit tests for self-contained mobile-device-qa/scripts/device_lock.py."""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "device_lock.py"


def _run_lock(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
    )


class DeviceLockTests(unittest.TestCase):
    def test_acquire_renew_conflict_and_release_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res = _run_lock(
                "acquire",
                "--platform",
                "android",
                "--owner",
                "run-a",
                "--purpose",
                "smoke",
                "--ttl",
                "15",
                "--lock-dir",
                tmp,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(json.loads(res.stdout)["status"], "acquired")

            renew = _run_lock(
                "acquire",
                "--platform",
                "android",
                "--owner",
                "run-a",
                "--purpose",
                "smoke-2",
                "--ttl",
                "20",
                "--lock-dir",
                tmp,
            )
            self.assertEqual(renew.returncode, 0, renew.stderr)
            self.assertEqual(json.loads(renew.stdout)["status"], "renewed")

            busy = _run_lock(
                "acquire",
                "--platform",
                "android",
                "--owner",
                "run-b",
                "--purpose",
                "other",
                "--lock-dir",
                tmp,
            )
            self.assertEqual(busy.returncode, 2)
            busy_json = json.loads(busy.stdout)
            self.assertEqual(busy_json["status"], "busy")
            self.assertFalse(busy_json["expired"])

            wrong_rel = _run_lock(
                "release",
                "--platform",
                "android",
                "--owner",
                "run-b",
                "--lock-dir",
                tmp,
            )
            self.assertEqual(wrong_rel.returncode, 2)

            rel = _run_lock(
                "release",
                "--platform",
                "android",
                "--owner",
                "run-a",
                "--restored-note",
                "done",
                "--lock-dir",
                tmp,
            )
            self.assertEqual(rel.returncode, 0, rel.stderr)
            rel_json = json.loads(rel.stdout)
            self.assertEqual(rel_json["status"], "released")
            self.assertIsNone(rel_json["next_waiter"])

            rel_again = _run_lock(
                "release",
                "--platform",
                "android",
                "--owner",
                "run-a",
                "--lock-dir",
                tmp,
            )
            self.assertEqual(rel_again.returncode, 0)
            self.assertEqual(json.loads(rel_again.stdout)["status"], "already_free")

    def test_expired_lock_requires_reclaim_and_blocks_live_pid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_file = Path(tmp) / "android.lock.json"
            past = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
            # Alive PID (current test process)
            lock_file.write_text(
                json.dumps(
                    {
                        "platform": "android",
                        "owner": "live-owner",
                        "purpose": "still running",
                        "pid": os.getpid(),
                        "acquired_at": past,
                        "expires_at": past,
                    }
                ),
                encoding="utf-8",
            )

            no_flag = _run_lock(
                "acquire",
                "--platform",
                "android",
                "--owner",
                "new-owner",
                "--purpose",
                "verify",
                "--lock-dir",
                tmp,
            )
            self.assertEqual(no_flag.returncode, 2)
            no_flag_json = json.loads(no_flag.stdout)
            self.assertTrue(no_flag_json["expired"])
            self.assertIn("[EXPIRED]", no_flag_json["message"])

            live_reclaim = _run_lock(
                "acquire",
                "--platform",
                "android",
                "--owner",
                "new-owner",
                "--purpose",
                "verify",
                "--reclaim-expired",
                "--lock-dir",
                tmp,
            )
            self.assertEqual(live_reclaim.returncode, 2)
            self.assertTrue(json.loads(live_reclaim.stdout)["pid_alive"])

            # Dead PID can be safely reclaimed
            lock_file.write_text(
                json.dumps(
                    {
                        "platform": "android",
                        "owner": "dead-owner",
                        "purpose": "crashed",
                        "pid": 99999999,
                        "acquired_at": past,
                        "expires_at": past,
                    }
                ),
                encoding="utf-8",
            )
            dead_reclaim = _run_lock(
                "acquire",
                "--platform",
                "android",
                "--owner",
                "new-owner",
                "--purpose",
                "takeover",
                "--reclaim-expired",
                "--lock-dir",
                tmp,
            )
            self.assertEqual(dead_reclaim.returncode, 0, dead_reclaim.stderr)
            reclaimed_json = json.loads(dead_reclaim.stdout)
            self.assertEqual(reclaimed_json["status"], "reclaimed")
            self.assertEqual(reclaimed_json["lock"]["owner"], "new-owner")

    def test_enqueue_priority_order_and_release_returns_next_waiter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _run_lock(
                "acquire",
                "--platform",
                "android",
                "--owner",
                "holder",
                "--purpose",
                "hold",
                "--lock-dir",
                tmp,
            )
            self.assertEqual(
                _run_lock(
                    "enqueue",
                    "--platform",
                    "android",
                    "--owner",
                    "w-normal",
                    "--priority",
                    "normal",
                    "--purpose",
                    "later",
                    "--lock-dir",
                    tmp,
                ).returncode,
                0,
            )
            self.assertEqual(
                _run_lock(
                    "enqueue",
                    "--platform",
                    "android",
                    "--owner",
                    "w-short",
                    "--priority",
                    "short",
                    "--purpose",
                    "quick",
                    "--lock-dir",
                    tmp,
                ).returncode,
                0,
            )
            p0 = _run_lock(
                "enqueue",
                "--platform",
                "android",
                "--owner",
                "w-p0",
                "--priority",
                "p0",
                "--purpose",
                "urgent",
                "--chat",
                "chat-1",
                "--lock-dir",
                tmp,
            )
            self.assertEqual(p0.returncode, 0)
            self.assertEqual(json.loads(p0.stdout)["position"], 1)

            status = json.loads(
                _run_lock("status", "--platform", "android", "--lock-dir", tmp).stdout
            )
            owners = [item["owner"] for item in status["platforms"]["android"]["queue"]]
            self.assertEqual(owners, ["w-p0", "w-short", "w-normal"])

            rel = json.loads(
                _run_lock("release", "--platform", "android", "--owner", "holder", "--lock-dir", tmp).stdout
            )
            self.assertEqual(rel["next_waiter"]["owner"], "w-p0")
            self.assertEqual(rel["next_waiter"]["chat"], "chat-1")
            self.assertEqual(rel["queue_length"], 2)


if __name__ == "__main__":
    unittest.main()
