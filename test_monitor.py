#!/usr/bin/env python3
"""Unit tests for monitor.py using isolated temporary directories."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import monitor  # noqa: E402


class MonitorTests(unittest.TestCase):
    def _make_workspace(self, tmpdir: str) -> Path:
        root = Path(tmpdir)
        cfg = {
            "retry_wait_seconds": 10,
            "max_retries": 1,
            "health_file": "run_health.json",
            "sites": {
                "hobbiesville": {"base_url": "https://www.hobbiesville.com"},
                "laytongaming": {"base_url": "https://laytongaming.com"},
            },
            "targets": [
                {
                    "id": "mtg_all",
                    "site": "hobbiesville",
                    "name": "Hobbiesville — MTG (All)",
                    "state_file": "baselines/hobbiesville-mtg-all.json",
                    "url": "https://www.hobbiesville.com/collections/magic-the-gathering",
                },
                {
                    "id": "magic_online",
                    "site": "laytongaming",
                    "name": "Layton Gaming — Magic Online",
                    "state_file": "baselines/laytongaming-magic-online.json",
                    "url": "https://laytongaming.com/collections/magic-online",
                },
            ],
        }
        config_path = root / "targets.json"
        config_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        return config_path

    def test_resolve_path_relative_to_config_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = self._make_workspace(tmpdir)
            old_cwd = os.getcwd()
            try:
                with tempfile.TemporaryDirectory() as other_cwd:
                    os.chdir(other_cwd)
                    resolved = monitor.resolve_path(config_path, "baselines/hobbiesville-mtg-all.json")
                    self.assertEqual(resolved, config_path.resolve().parent / "baselines/hobbiesville-mtg-all.json")
            finally:
                os.chdir(old_cwd)

    def test_normalize_handle(self) -> None:
        self.assertEqual(
            monitor.normalize_handle(
                "https://www.hobbiesville.com/collections/mtg/products/MTG-Booster%20Box/?variant=123"
            ),
            "mtg-booster box",
        )
        self.assertEqual(
            monitor.normalize_handle("https://laytongaming.com/products/Final-Fantasy-Play-Box/"),
            "final-fantasy-play-box",
        )
        self.assertEqual(
            monitor.normalize_handle("/products/Secret-Lair%3A-Drop"),
            "secret-lair:-drop",
        )
        self.assertEqual(
            monitor.normalize_handle("Custom-Handle"),
            "custom-handle",
        )
        with self.assertRaises(ValueError):
            monitor.normalize_handle("https://example.com/")

    def test_normalize_availability_out_of_stock_precedence(self) -> None:
        self.assertEqual(monitor.normalize_availability("Sold Out"), "out_of_stock")
        self.assertEqual(monitor.normalize_availability("OUT OF STOCK"), "out_of_stock")
        self.assertEqual(monitor.normalize_availability("Unavailable - Notify Me"), "out_of_stock")
        self.assertEqual(monitor.normalize_availability("Not in stock"), "out_of_stock")
        self.assertEqual(monitor.normalize_availability("In Stock"), "in_stock")
        self.assertEqual(monitor.normalize_availability("Add to Cart"), "in_stock")
        self.assertEqual(monitor.normalize_availability("Pre-Order"), "in_stock")
        self.assertEqual(monitor.normalize_availability(""), "unknown")
        self.assertEqual(monitor.normalize_availability(None), "unknown")
        self.assertEqual(monitor.normalize_availability("Mystery Status"), "unknown")

    def test_missing_baseline_requires_allow_init(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = self._make_workspace(tmpdir)
            scrape = {
                "targets": {
                    "mtg_all": {
                        "items": [
                            {
                                "title": "Box A",
                                "url": "https://www.hobbiesville.com/products/box-a",
                                "price": "$100.00",
                                "availability": "In Stock",
                            }
                        ]
                    }
                }
            }
            res = monitor.batch_diff(config_path, scrape, allow_init=False)
            self.assertEqual(res["summary"]["errored"], 1)
            self.assertEqual(res["summary"]["succeeded"], 0)
            self.assertFalse((Path(tmpdir) / "baselines/hobbiesville-mtg-all.json").exists())

            health = json.loads((Path(tmpdir) / "run_health.json").read_text(encoding="utf-8"))
            self.assertEqual(health["targets"]["mtg_all"]["consecutive_errors"], 1)

            # Now seed with --allow-init.
            init_res = monitor.batch_diff(config_path, scrape, allow_init=True)
            self.assertEqual(init_res["summary"]["succeeded"], 1)
            self.assertEqual(init_res["summary"]["initialized"], 1)
            self.assertEqual(init_res["summary"]["new_item_count"], 0)
            self.assertTrue((Path(tmpdir) / "baselines/hobbiesville-mtg-all.json").exists())

            health = json.loads((Path(tmpdir) / "run_health.json").read_text(encoding="utf-8"))
            self.assertEqual(health["targets"]["mtg_all"]["consecutive_errors"], 0)

    def test_batch_diff_detects_new_restock_preserves_unknown_and_retains_offpage(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = self._make_workspace(tmpdir)
            seed = {
                "targets": {
                    "mtg_all": {
                        "items": [
                            {
                                "title": "Box A",
                                "url": "https://www.hobbiesville.com/products/box-a",
                                "price": "$100.00",
                                "availability": "Sold Out",
                            },
                            {
                                "title": "Box B",
                                "url": "https://www.hobbiesville.com/products/box-b",
                                "price": "$120.00",
                                "availability": "In Stock",
                            },
                            {
                                "title": "Offpage Box C",
                                "url": "https://www.hobbiesville.com/products/box-c",
                                "price": "$90.00",
                                "availability": "In Stock",
                            },
                        ]
                    }
                }
            }
            monitor.batch_diff(config_path, seed, allow_init=True)

            next_scrape = {
                "targets": {
                    "mtg_all": {
                        "items": [
                            # Restock: out_of_stock -> in_stock
                            {
                                "title": "Box A",
                                "url": "https://www.hobbiesville.com/collections/mtg/products/BOX-A?variant=1",
                                "price": "$105.00",
                                "availability": "In Stock",
                            },
                            # Unknown scrape should preserve previous in_stock
                            {
                                "title": "Box B",
                                "url": "https://www.hobbiesville.com/products/box-b",
                                "price": "$120.00",
                                "availability": "mystery",
                            },
                            # New in-stock item
                            {
                                "title": "New Box D",
                                "url": "https://www.hobbiesville.com/products/box-d",
                                "price": "$150.00",
                                "availability": "In Stock",
                            },
                            # New out-of-stock item
                            {
                                "title": "New Box E",
                                "url": "https://www.hobbiesville.com/products/box-e",
                                "price": "$160.00",
                                "availability": "Notify Me",
                            },
                        ]
                    }
                }
            }
            res = monitor.batch_diff(config_path, next_scrape, allow_init=False)
            self.assertEqual(res["summary"]["restock_count"], 1)
            self.assertEqual(res["summary"]["new_in_stock_count"], 1)
            self.assertEqual(res["summary"]["new_item_count"], 2)
            self.assertEqual(res["alerts"]["restocks"][0]["handle"], "box-a")
            self.assertEqual(res["alerts"]["new_in_stock"][0]["handle"], "box-d")
            self.assertEqual(res["alerts"]["new_other"][0]["handle"], "box-e")
            self.assertEqual(res["targets"]["mtg_all"]["preserved_unknown_count"], 1)

            baseline = json.loads((Path(tmpdir) / "baselines/hobbiesville-mtg-all.json").read_text(encoding="utf-8"))
            self.assertEqual(baseline["items"]["box-b"]["availability"], "in_stock")
            self.assertIn("box-c", baseline["items"])

    def test_error_isolation_and_consecutive_errors_and_no_tmp_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = self._make_workspace(tmpdir)
            seed = {
                "targets": {
                    "mtg_all": {
                        "items": [
                            {
                                "title": "Box A",
                                "url": "https://www.hobbiesville.com/products/box-a",
                                "availability": "In Stock",
                            }
                        ]
                    },
                    "magic_online": {
                        "items": [
                            {
                                "title": "Deck 1",
                                "url": "https://laytongaming.com/products/deck-1",
                                "availability": "Sold Out",
                            }
                        ]
                    },
                }
            }
            monitor.batch_diff(config_path, seed, allow_init=True)
            before_magic = (Path(tmpdir) / "baselines/laytongaming-magic-online.json").read_text(
                encoding="utf-8"
            )

            mixed = [
                {
                    "target_id": "mtg_all",
                    "items": [
                        {
                            "title": "Box A",
                            "url": "https://www.hobbiesville.com/products/box-a",
                            "availability": "In Stock",
                        },
                        {
                            "title": "Box Z",
                            "url": "https://www.hobbiesville.com/products/box-z",
                            "availability": "In Stock",
                        },
                    ],
                },
                {
                    "target_id": "magic_online",
                    "error": "Timeout after retry",
                },
            ]
            res = monitor.batch_diff(config_path, mixed, allow_init=False)
            self.assertEqual(res["summary"]["succeeded"], 1)
            self.assertEqual(res["summary"]["errored"], 1)
            self.assertEqual(res["summary"]["new_in_stock_count"], 1)

            after_magic = (Path(tmpdir) / "baselines/laytongaming-magic-online.json").read_text(
                encoding="utf-8"
            )
            self.assertEqual(before_magic, after_magic)

            health = json.loads((Path(tmpdir) / "run_health.json").read_text(encoding="utf-8"))
            self.assertEqual(health["targets"]["mtg_all"]["consecutive_errors"], 0)
            self.assertEqual(health["targets"]["magic_online"]["consecutive_errors"], 1)

            status = monitor.get_status(config_path)
            self.assertEqual(len(status["targets"]), 2)
            by_id = {t["id"]: t for t in status["targets"]}
            self.assertEqual(by_id["mtg_all"]["item_count"], 2)
            self.assertEqual(by_id["magic_online"]["consecutive_errors"], 1)

            tmp_files = list(Path(tmpdir).rglob("*.tmp"))
            self.assertEqual(tmp_files, [])

    def test_build_mac_notification_quiet_and_transient_errors(self) -> None:
        self.assertIsNone(
            monitor.build_mac_notification(
                {
                    "alerts": {"restocks": [], "new_in_stock": [], "new_other": []},
                    "errors": [],
                }
            )
        )
        # new_other only (out of stock / unknown) stays silent.
        self.assertIsNone(
            monitor.build_mac_notification(
                {
                    "alerts": {
                        "restocks": [],
                        "new_in_stock": [],
                        "new_other": [
                            {
                                "site": "hobbiesville",
                                "handle": "box-oos",
                                "title": "Sold Out Box",
                                "availability": "out_of_stock",
                            }
                        ],
                    },
                    "errors": [],
                }
            )
        )
        # Transient errors (1, 2) and non-reminder error counts (4) stay silent.
        for count in (1, 2, 4):
            self.assertIsNone(
                monitor.build_mac_notification(
                    {
                        "alerts": {"restocks": [], "new_in_stock": [], "new_other": []},
                        "errors": [
                            {
                                "target_id": "mtg_all",
                                "target_name": "Hobbiesville — MTG (All)",
                                "consecutive_errors": count,
                            }
                        ],
                    }
                )
            )

    def test_build_mac_notification_persistent_error_and_repeat(self) -> None:
        for count in (3, 27):
            payload = monitor.build_mac_notification(
                {
                    "alerts": {"restocks": [], "new_in_stock": [], "new_other": []},
                    "errors": [
                        {
                            "target_id": "mtg_all",
                            "target_name": "Hobbiesville — MTG (All)",
                            "consecutive_errors": count,
                        }
                    ],
                }
            )
            self.assertIsNotNone(payload)
            assert payload is not None
            self.assertEqual(payload["title"], "TCG Monitor Error")
            self.assertEqual(payload["subtitle"], f"1 target failing ({count}x)")
            self.assertIn(f"({count}x)", payload["message"])

    def test_build_mac_notification_dedupes_and_truncates_items(self) -> None:
        payload = monitor.build_mac_notification(
            {
                "alerts": {
                    "restocks": [
                        {
                            "target_id": "mtg_all",
                            "site": "hobbiesville",
                            "handle": "box-a",
                            "title": "Box A",
                            "price": "$100.00",
                            "url": "https://www.hobbiesville.com/products/box-a",
                        },
                        {
                            "target_id": "mtg_booster_boxes",
                            "site": "hobbiesville",
                            "handle": "box-a",
                            "title": "Box A",
                            "price": "$100.00",
                            "url": "https://www.hobbiesville.com/products/box-a",
                        },
                    ],
                    "new_in_stock": [
                        # Same item as restock should be skipped.
                        {
                            "target_id": "mtg_collection_boxes",
                            "site": "hobbiesville",
                            "handle": "box-a",
                            "title": "Box A",
                            "price": "$100.00",
                            "url": "https://www.hobbiesville.com/products/box-a",
                        },
                        {
                            "target_id": "mtg_all",
                            "site": "hobbiesville",
                            "handle": "box-b",
                            "title": "Box B",
                            "price": None,
                            "url": "https://www.hobbiesville.com/products/box-b",
                        },
                        {
                            "target_id": "magic_online",
                            "site": "laytongaming",
                            "handle": "box-c",
                            "title": "Box C",
                            "price": "$120.00",
                            "url": "https://laytongaming.com/products/box-c",
                        },
                        {
                            "target_id": "pokemon_online",
                            "site": "laytongaming",
                            "handle": "box-d",
                            "title": "Box D",
                            "price": "$80.00",
                            "url": "https://laytongaming.com/products/box-d",
                        },
                    ],
                    "new_other": [],
                },
                "errors": [
                    {
                        "target_id": "pokemon_online",
                        "target_name": "Layton Gaming — Pokémon Online",
                        "consecutive_errors": 3,
                    }
                ],
            }
        )
        self.assertIsNotNone(payload)
        assert payload is not None
        self.assertEqual(payload["title"], "TCG Stock Alert")
        self.assertEqual(payload["subtitle"], "1 Restock, 3 New In-Stock")
        self.assertEqual(
            payload["message"],
            "Box A ($100.00); Box B; Box C ($120.00) (+1 more); 1 target failing",
        )
        self.assertEqual(payload["sound"], "Glass")

    def test_send_mac_notification_uses_argv_and_handles_failure(self) -> None:
        tricky_msg = 'Item "Special" \\ 100%'
        with patch("monitor.subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[], returncode=0, stdout="", stderr=""
            )
            res = monitor.send_mac_notification("Title", "Sub", tricky_msg)
            self.assertTrue(res["sent"])
            called_cmd = mock_run.call_args[0][0]
            self.assertEqual(called_cmd[0], "/usr/bin/osascript")
            self.assertIn("--", called_cmd)
            self.assertEqual(called_cmd[-4:], [tricky_msg, "Title", "Sub", "Glass"])

        with patch("monitor.subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                args=[], returncode=1, stdout="", stderr="permission denied"
            )
            res = monitor.send_mac_notification("Title", "Sub", "Body")
            self.assertFalse(res["sent"])
            self.assertIn("permission denied", res["error"])

    def test_cli_batch_diff_notify_mac(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = self._make_workspace(tmpdir)
            seed_path = Path(tmpdir) / "seed.json"
            seed_path.write_text(
                json.dumps(
                    {
                        "targets": {
                            "mtg_all": {
                                "items": [
                                    {
                                        "title": "Box A",
                                        "url": "https://www.hobbiesville.com/products/box-a",
                                        "price": "$100.00",
                                        "availability": "Sold Out",
                                    }
                                ]
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            # Baseline init should be silent.
            stdout = io.StringIO()
            with patch("monitor.send_mac_notification") as mock_notify, patch.object(
                sys, "stdout", stdout
            ):
                rc = monitor.main(
                    [
                        "batch-diff",
                        "--config",
                        str(config_path),
                        "--input",
                        str(seed_path),
                        "--allow-init",
                        "--notify-mac",
                    ]
                )
            self.assertEqual(rc, 0)
            mock_notify.assert_not_called()
            parsed = json.loads(stdout.getvalue())
            self.assertEqual(
                parsed["notification"], {"sent": False, "reason": "no_actionable_alerts"}
            )

            # Restock should trigger one notification.
            restock_path = Path(tmpdir) / "restock.json"
            restock_path.write_text(
                json.dumps(
                    {
                        "targets": {
                            "mtg_all": {
                                "items": [
                                    {
                                        "title": "Box A",
                                        "url": "https://www.hobbiesville.com/products/box-a",
                                        "price": "$105.00",
                                        "availability": "In Stock",
                                    }
                                ]
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            stdout = io.StringIO()
            with patch(
                "monitor.send_mac_notification",
                return_value={"sent": True, "title": "TCG Stock Alert"},
            ) as mock_notify, patch.object(sys, "stdout", stdout):
                rc = monitor.main(
                    [
                        "batch-diff",
                        "--config",
                        str(config_path),
                        "--input",
                        str(restock_path),
                        "--notify-mac",
                    ]
                )
            self.assertEqual(rc, 0)
            mock_notify.assert_called_once_with(
                title="TCG Stock Alert",
                subtitle="1 Restock",
                message="Box A ($105.00)",
                sound="Glass",
            )
            parsed = json.loads(stdout.getvalue())
            self.assertTrue(parsed["notification"]["sent"])


if __name__ == "__main__":
    unittest.main()
