"""TDQS P1/P3 served-surface tests — every tool states its side effects and
carries a registry-correct readOnlyHint; deprecated tools are marked.

Wing: code | Topic: sketchup_tdqs_p1 | Updated: 2026-12-10
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

try:
    from mcp import Client
except ImportError as exc:
    raise RuntimeError(
        "tests/test_tool_annotations.py requires mcp==2.2.0 (Client API); "
        "the installed mcp major is incompatible."
    ) from exc

from cdt_sketchup.capabilities import CAPABILITY_DESCRIPTORS, CAPABILITY_FINGERPRINT
from cdt_sketchup.server import mcp

REGISTRY = {row.tool: row for row in CAPABILITY_DESCRIPTORS}


class ToolAnnotationTests(unittest.IsolatedAsyncioTestCase):
    async def _list_tools(self):
        async with Client(mcp, raise_exceptions=True) as client:
            tools = await client.list_tools()
        return {tool.name: tool for tool in tools.tools}

    async def test_every_tool_description_states_side_effects(self) -> None:
        tools = await self._list_tools()
        self.assertEqual(len(tools), 68)
        missing = [
            name
            for name, tool in tools.items()
            if "Side-effects:" not in (tool.description or "")
        ]
        self.assertEqual(missing, [])

    async def test_read_only_hint_matches_registry(self) -> None:
        tools = await self._list_tools()
        mismatched = []
        read_only_count = 0
        for name, row in REGISTRY.items():
            tool = tools[name]
            hint = tool.annotations.read_only_hint if tool.annotations else None
            if hint != row.read_only:
                mismatched.append((name, hint, row.read_only))
            if hint:
                read_only_count += 1
        self.assertEqual(mismatched, [])
        self.assertEqual(read_only_count, 20)

    async def test_deprecated_tools_marked_with_replacement(self) -> None:
        tools = await self._list_tools()
        for name, row in REGISTRY.items():
            if not row.deprecated:
                continue
            desc = tools[name].description or ""
            self.assertIn("Deprecated", desc, name)
            if row.replacement:
                if row.replacement.startswith("execute_geometry:"):
                    self.assertIn("execute_geometry", desc, name)
                    self.assertIn(row.replacement.split(":", 1)[1], desc, name)
                else:
                    self.assertIn(row.replacement, desc, name)
            else:
                lowered = desc.lower()
                self.assertTrue(
                    "no replacement" in lowered or "no strict replacement" in lowered,
                    name,
                )

    async def test_help_tool_filter_narrows_tool_list(self) -> None:
        async with Client(mcp, raise_exceptions=True) as client:
            full = await client.call_tool("help", {})
            filtered = await client.call_tool("help", {"tool_filter": "model"})
        self.assertFalse(full.is_error)
        self.assertFalse(filtered.is_error)
        full_tools = full.structured_content["tools"]
        filtered_tools = filtered.structured_content["tools"]
        self.assertEqual(len(full_tools), 68)
        self.assertTrue(0 < len(filtered_tools) < 68)
        self.assertTrue(all("model" in tool_name for tool_name in filtered_tools))

    async def test_system_capabilities_tool_filter_narrows_rows(self) -> None:
        probe = AsyncMock(
            return_value={"bridge_connected": True, "live_model": True, "runtime": {}}
        )
        with patch("cdt_sketchup.server._bridge.probe", probe):
            async with Client(mcp, raise_exceptions=True) as client:
                result = await client.call_tool(
                    "system_capabilities", {"tool_filter": "delete"}
                )
        self.assertFalse(result.is_error)
        payload = result.structured_content
        rows = payload["capabilities"]
        self.assertTrue(0 < len(rows) < 68)
        self.assertTrue(all("delete" in row["tool"] for row in rows))
        self.assertTrue(
            all("delete" in tool_name for tool_name in payload["preferred_tools"])
        )
        # The fingerprint still describes the full static contract.
        self.assertEqual(payload["capability_fingerprint"], CAPABILITY_FINGERPRINT)
