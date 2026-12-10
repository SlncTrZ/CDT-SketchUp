"""Entrypoint tests — server.main() must honour CLI args (P0-2 regression).

The shipped start scripts pass `--transport http --host 127.0.0.1 --port 8814`,
but main() used to ignore argv entirely and bind the 8765 default instead.
"""

from __future__ import annotations

import os
import sys
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import uvicorn

from cdt_sketchup import server

ENV_NAMES = (
    "CDT_SKETCHUP_MCP_HOST",
    "CDT_SKETCHUP_MCP_PORT",
    "CDT_SKETCHUP_MCP_TRANSPORT",
    "CDT_SKETCHUP_RUNTIME_ENDPOINT",
    "CDT_SKETCHUP_RUNTIME_TOKEN_FILE",
    "CDT_SKETCHUP_RUNTIME_STATE_FILE",
    "CDT_SKETCHUP_LOG_LEVEL",
)


class _FakeMcp:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def run(self, **kwargs) -> None:
        self.calls.append(kwargs)


class EntrypointTests(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_env = {name: os.environ.get(name) for name in ENV_NAMES}
        for name in ENV_NAMES:
            os.environ.pop(name, None)

    def tearDown(self) -> None:
        for name, value in self._saved_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def _run_http(self, argv, env=None):
        if env:
            os.environ.update(env)
        calls: list[dict] = []
        with unittest.mock.patch.object(
            server, "create_app", return_value=object()
        ), unittest.mock.patch.object(
            uvicorn, "run", side_effect=lambda *a, **k: calls.append(k)
        ):
            server.main(argv)
        return calls

    def test_cli_port_wins_over_env(self) -> None:
        calls = self._run_http(
            ["--transport", "http", "--host", "127.0.0.1", "--port", "8814"],
            env={"CDT_SKETCHUP_MCP_PORT": "8765"},
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["port"], 8814)
        self.assertEqual(calls[0]["host"], "127.0.0.1")

    def test_env_port_used_without_cli_arg(self) -> None:
        calls = self._run_http([], env={"CDT_SKETCHUP_MCP_PORT": "8899"})
        self.assertEqual(calls[0]["port"], 8899)

    def test_default_port_when_no_env_or_cli(self) -> None:
        calls = self._run_http([])
        self.assertEqual(calls[0]["port"], 8765)

    def test_transport_http_alias_runs_streamable_http(self) -> None:
        calls = self._run_http(["--transport", "http"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["port"], 8765)

    def test_transport_stdio_calls_mcp_run(self) -> None:
        fake = _FakeMcp()
        with unittest.mock.patch.object(server, "mcp", fake):
            server.main(["--transport", "stdio"])
        self.assertEqual(fake.calls, [{"transport": "stdio"}])

    def test_invalid_port_raises(self) -> None:
        for bad in ("0", "70000"):
            with self.assertRaises(RuntimeError):
                server.main(["--port", bad])

    def test_invalid_transport_raises(self) -> None:
        with self.assertRaises(ValueError):
            server.main(["--transport", "grpc"])

    def test_non_integer_env_port_raises(self) -> None:
        os.environ["CDT_SKETCHUP_MCP_PORT"] = "not-a-port"
        with self.assertRaises(RuntimeError):
            server.main([])


if __name__ == "__main__":
    unittest.main()
