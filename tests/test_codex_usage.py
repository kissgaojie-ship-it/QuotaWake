from __future__ import annotations

import importlib.util
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock


SCRIPT = Path(__file__).parents[1] / "skills/codex-usage/scripts/codex_usage.py"
SPEC = importlib.util.spec_from_file_location("codex_usage", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
codex_usage = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(codex_usage)


class NormalizeUsageTests(unittest.TestCase):
    def test_app_server_command_uses_supported_read_only_policy(self) -> None:
        self.assertEqual(
            codex_usage.build_app_server_command("/path/to/codex"),
            ["/path/to/codex", "-s", "read-only", "-a", "never", "app-server", *codex_usage.PRIVATE_FLAGS],
        )
        self.assertEqual(
            codex_usage.build_app_server_command("/path/to/codex", "untrusted"),
            ["/path/to/codex", "-s", "read-only", "-a", "untrusted", "app-server", *codex_usage.PRIVATE_FLAGS],
        )

    def test_fetch_retries_legacy_policy_only_when_new_name_is_rejected(self) -> None:
        expected = {"ok": True}
        with mock.patch.object(
            codex_usage,
            "fetch_usage_with_policy",
            side_effect=[
                codex_usage.UsageReadError("invalid value 'never' for '--ask-for-approval'"),
                expected,
            ],
        ) as fetch:
            self.assertEqual(codex_usage.fetch_usage("/path/to/codex", 12), expected)

        self.assertEqual(
            [call.args[2] for call in fetch.call_args_list],
            ["never", "untrusted"],
        )

    def test_normalizes_primary_secondary_and_credits(self) -> None:
        result = {
            "rateLimits": {
                "limitId": "codex",
                "limitName": "Codex",
                "planType": "plus",
                "primary": {
                    "usedPercent": 35,
                    "windowDurationMins": 300,
                    "resetsAt": 2_000_000_000,
                },
                "secondary": {
                    "usedPercent": 72,
                    "windowDurationMins": 10_080,
                    "resetsAt": 2_000_100_000,
                },
                "credits": {"hasCredits": True, "unlimited": False, "balance": "12.5"},
            }
        }

        snapshot = codex_usage.normalize_usage(
            result,
            now=datetime.fromtimestamp(1_900_000_000).astimezone(),
        )

        self.assertEqual(snapshot["plan_type"], "plus")
        self.assertEqual(len(snapshot["buckets"]), 1)
        self.assertEqual(snapshot["buckets"][0]["name"], "Codex")
        windows = snapshot["buckets"][0]["windows"]
        self.assertEqual(windows[0]["label"], "5 小时窗口")
        self.assertEqual(windows[0]["remaining_percent"], 65.0)
        self.assertEqual(windows[1]["label"], "每周窗口")
        self.assertEqual(windows[1]["remaining_percent"], 28.0)
        self.assertEqual(snapshot["credits"]["balance"], "12.5")

    def test_preserves_all_rate_limit_buckets_without_duplicate_base(self) -> None:
        base = {
            "limitId": "codex",
            "limitName": "Codex",
            "primary": {"usedPercent": 10, "windowDurationMins": 300},
        }
        spark = {
            "limitId": "codex-spark",
            "limitName": "Codex Spark",
            "primary": {"usedPercent": 80, "windowDurationMins": 300},
        }
        result = {
            "rateLimits": base,
            "rateLimitsByLimitId": {"codex": base, "codex-spark": spark},
            "rateLimitResetCredits": {"availableCount": 1, "credits": []},
        }

        snapshot = codex_usage.normalize_usage(result)

        self.assertEqual([bucket["id"] for bucket in snapshot["buckets"]], ["codex", "codex-spark"])
        self.assertEqual(snapshot["rate_limit_reset_credits"]["availableCount"], 1)

    def test_recovers_wham_payload_embedded_in_rpc_error(self) -> None:
        error = (
            'request failed: {"plan_type":"pro","rate_limit":'
            '{"primary_window":{"used_percent":25,"limit_window_seconds":18000,"reset_at":2000000000}}}'
        )

        recovered = codex_usage.recover_usage_from_error(error)
        assert recovered is not None
        snapshot = codex_usage.normalize_usage(recovered)

        self.assertEqual(snapshot["plan_type"], "pro")
        self.assertEqual(snapshot["buckets"][0]["windows"][0]["remaining_percent"], 75.0)

    def test_render_text_contains_remaining_reset_and_read_only_source(self) -> None:
        result = {
            "rateLimits": {
                "limitName": "Codex",
                "primary": {
                    "usedPercent": 50,
                    "windowDurationMins": 300,
                    "resetsAt": 2_000_000_000,
                },
            },
            "rateLimitResetCredits": {"availableCount": 2},
        }
        now = datetime.fromtimestamp(1_999_996_400).astimezone()
        report = codex_usage.render_text(codex_usage.normalize_usage(result, now=now), now=now)

        self.assertIn("剩余 50%", report)
        self.assertIn("额度重置次数：2 次可用", report)
        self.assertIn("只读，不消耗模型额度", report)

    def test_missing_rate_limits_is_an_error(self) -> None:
        with self.assertRaises(codex_usage.UsageReadError):
            codex_usage.normalize_usage({})


if __name__ == "__main__":
    unittest.main()
