import os
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from bot import executor as ex
from bot.types import RunMode


_VALID_HEX = "A1b2C3d4" * 8
_VALID_LOWER = f"0x{_VALID_HEX.lower()}"
_DUMMY_KEY = "0x" + ("11" * 32)
_DUMMY_ADDR = "0x" + ("22" * 20)


def _make_config(mode: RunMode = RunMode.LIVE, api_key: str = "k", sig_type: int = 0):
    secrets = SimpleNamespace(
        private_key=_DUMMY_KEY,
        api_key=api_key,
        api_secret="s",
        api_passphrase="p",
        address=_DUMMY_ADDR,
        signature_type=sig_type,
        funder_address=_DUMMY_ADDR if sig_type != 0 else "",
    )
    return SimpleNamespace(
        mode=mode,
        clob_api="https://clob.polymarket.com",
        secrets=secrets,
    )


class ExecutorBuilderCodeTests(unittest.TestCase):
    def test_paper_mode_never_passes_builder_config(self):
        mock_cls = MagicMock()
        with patch.dict(os.environ, {"POLYMARKET_BUILDER_CODE": _VALID_LOWER}, clear=True), \
             patch.object(ex, "ClobClient", mock_cls):
            runner = ex.Executor(_make_config(mode=RunMode.PAPER))

        self.assertIsNone(runner.client)
        self.assertEqual(mock_cls.call_count, 1)
        self.assertNotIn("builder_config", mock_cls.call_args.kwargs)

    def test_live_unset_or_blank_omits_builder_config(self):
        for val in ("", "   \t\n "):
            mock_cls = MagicMock()
            with patch.dict(os.environ, {"POLYMARKET_BUILDER_CODE": val}, clear=True), \
                 patch.object(ex, "ClobClient", mock_cls):
                ex.Executor(_make_config(mode=RunMode.LIVE))

            self.assertEqual(mock_cls.call_count, 2)
            for call in mock_cls.call_args_list:
                self.assertNotIn("builder_config", call.kwargs)

    def test_live_valid_builder_code_attaches_only_to_live_client(self):
        for raw in (f"  0X{_VALID_HEX} ", f"  {_VALID_HEX} "):
            mock_cls = MagicMock()
            with patch.dict(os.environ, {"POLYMARKET_BUILDER_CODE": raw}, clear=True), \
                 patch.object(ex, "ClobClient", mock_cls):
                ex.Executor(_make_config(mode=RunMode.LIVE))

            read_call, live_call = mock_cls.call_args_list
            self.assertNotIn("builder_config", read_call.kwargs)
            self.assertIn("builder_config", live_call.kwargs)
            self.assertEqual(live_call.kwargs["builder_config"].builder_code, _VALID_LOWER)

    def test_invalid_or_zero_builder_code_warns_and_is_ignored(self):
        bad_vals = (
            "not-hex",
            "0x1234",
            "0x" + ("ab" * 33),
            "0x" + ("0" * 64),
            "0" * 64,
        )
        for bad in bad_vals:
            mock_cls = MagicMock()
            with patch.dict(os.environ, {"POLYMARKET_BUILDER_CODE": bad}, clear=True), \
                 patch.object(ex, "ClobClient", mock_cls), \
                 self.assertLogs(ex.logger, level="WARNING"):
                ex.Executor(_make_config(mode=RunMode.LIVE))

            read_call, live_call = mock_cls.call_args_list
            self.assertNotIn("builder_config", read_call.kwargs)
            self.assertNotIn("builder_config", live_call.kwargs)

    def test_incompatible_client_signature_warns_and_skips_builder_config(self):
        created = []

        class LegacyClobClient:
            def __init__(self, host, chain_id, key=None, creds=None, signature_type=None, funder=None):
                self.key = key
                self.creds = creds
                created.append(self)

        with patch.dict(os.environ, {"POLYMARKET_BUILDER_CODE": _VALID_LOWER}, clear=True), \
             patch.object(ex, "ClobClient", LegacyClobClient), \
             self.assertLogs(ex.logger, level="WARNING"):
            runner = ex.Executor(_make_config(mode=RunMode.LIVE))

        self.assertIsInstance(runner.client, LegacyClobClient)
        self.assertEqual(len(created), 2)
        self.assertIsNone(created[0].key)
        self.assertEqual(created[1].key, _DUMMY_KEY)


if __name__ == "__main__":
    unittest.main()
