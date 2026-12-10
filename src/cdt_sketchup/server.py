"""MCP Server — Streamable HTTP tools backed by the live SketchUp bridge.
Wing: code | Topic: sketchup_semantic_loop | Updated: 2026-10-07 22:21
"""

from __future__ import annotations

import argparse
import hmac
import logging
import math
import os
from collections.abc import Awaitable, Callable
from typing import Annotated, Any

from pydantic import Field

try:
    from mcp.server import MCPServer
    from mcp.server.transport_security import TransportSecuritySettings
    from mcp.types import ToolAnnotations
except ImportError as exc:
    raise RuntimeError(
        "CDT-SketchUp requires mcp==2.2.0 (MCPServer API); "
        "the installed mcp major is incompatible. "
        "Create a fresh Python 3.12 virtual environment and install "
        "the platform lock (pylock.windows.toml on Windows, "
        "pylock.linux.toml on Linux). "
        "See docs/REPRODUCIBLE_BASELINE.md."
    ) from exc

from .bridge import (
    BridgeClient,
    BridgeProtocolError,
    BridgeResponseLostError,
    BridgeUnavailableError,
)
from .capabilities import CAPABILITY_DESCRIPTORS
from .contract import (
    PROVIDER_NAME,
    PROVIDER_VERSION,
    build_capabilities,
    build_help,
    build_status,
)
from .local_runtime import LocalSketchUpRuntimeAdapter
from .mutation import mutation_envelope, new_mutation_id, valid_mutation_id
from .runtime_port import SketchUpRuntimePort
from .runtime_transport import (
    RuntimeAuthError,
    RuntimeBridgeProtocolError,
    RuntimeGenerationMismatchError,
    RuntimeOpRefusedError,
    RuntimeTransportError,
    RuntimeUnavailableError,
    RuntimeUncertainError,
)
from .units import (
    DEFAULT_COORDINATE_SPACE,
    DEFAULT_PUBLIC_UNIT,
    validate_coordinate_space,
    validate_public_unit,
)

logger = logging.getLogger(__name__)

DEFAULT_MCP_HOST = "127.0.0.1"
DEFAULT_MCP_PORT = 8765
LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}

mcp = MCPServer(
    PROVIDER_NAME,
    version=PROVIDER_VERSION,
    instructions=(
        "SketchUp-native CAD automation. Live-model tools require the "
        "CDT-SketchUp Ruby extension bridge. Capabilities fail closed."
    ),
)


# Registry-driven read-only annotations (TDQS P1): every served tool carries
# ToolAnnotations(read_only_hint=<registry read_only>). capabilities.py is the
# single source of truth; server.py only surfaces it on the served tools.
_READ_ONLY_BY_TOOL: dict[str, bool] = {
    descriptor.tool: descriptor.read_only for descriptor in CAPABILITY_DESCRIPTORS
}


def _filter_tool_names(names: list[str], tool_filter: str | None) -> list[str]:
    """Return only the tool names containing tool_filter (case-insensitive)."""
    if not tool_filter:
        return list(names)
    needle = tool_filter.lower()
    return [name for name in names if needle in name.lower()]
_runtime: SketchUpRuntimePort = LocalSketchUpRuntimeAdapter(BridgeClient())
# Backward-compatible alias: existing tests/tools patch `server._bridge`.
# Both names point at the same S1 adapter object, so the seam and the
# patch target stay in sync. New code should use get_runtime()/set_runtime().
_bridge = _runtime


def get_runtime() -> SketchUpRuntimePort:
    """Return the active provider-side runtime (default: local loopback)."""
    return _runtime


def set_runtime(runtime: SketchUpRuntimePort) -> None:
    """Swap the provider-side runtime (e.g. RemoteSketchUpRuntimeAdapter)."""
    global _runtime, _bridge
    from .remote_runtime import RemoteSketchUpRuntimeAdapter

    if not isinstance(runtime, (SketchUpRuntimePort, RemoteSketchUpRuntimeAdapter)):
        raise TypeError("set_runtime requires a SketchUpRuntimePort")
    _runtime = runtime
    _bridge = runtime


def _error(kind: str, message: str, *, retryable: bool) -> dict[str, Any]:
    return {
        "ok": False,
        "error": {
            "kind": kind,
            "message": message,
            "retryable": retryable,
        },
    }


async def _call_bridge(
    command: str,
    params: Annotated[
        dict[str, Any] | None, Field(description="Action-specific parameter dictionary")
    ] = None,
    *,
    mutation_id: str | None = None,
) -> dict[str, Any]:
    body = dict(params) if params else {}
    if mutation_id is not None and command != "execute_geometry":
        raise ValueError("mutation_id is only valid for execute_geometry")
    if (
        command == "execute_geometry"
        and isinstance(body.get("action"), str)
        and "mutation" not in body
    ):
        chosen_id = mutation_id if mutation_id is not None else new_mutation_id()
        body["mutation"] = mutation_envelope(chosen_id, body)
    try:
        return await _runtime.call(command, body if params is not None else None)
    except (BridgeResponseLostError, RuntimeUncertainError):
        logger.warning("bridge response lost command=%s", command)
        if command == "execute_geometry":
            return _error(
                "unknown_commit",
                "Mutation completion is unknown; reconcile the operation before retry.",
                retryable=False,
            )
        return _error(
            "bridge_response_lost",
            "Bridge response was lost; completion is unknown.",
            retryable=False,
        )
    except (BridgeUnavailableError, RuntimeUnavailableError):
        logger.warning("bridge unavailable command=%s", command)
        return _error(
            "live_bridge_unavailable",
            "SketchUp live bridge is unavailable.",
            retryable=True,
        )
    except (BridgeProtocolError, RuntimeBridgeProtocolError) as exc:
        logger.warning("bridge protocol error command=%s", command)
        kind = str(exc).partition(":")[0] or "bridge_error"
        return _error(kind, "SketchUp bridge rejected the operation.", retryable=False)
    except RuntimeGenerationMismatchError:
        logger.warning("runtime generation mismatch command=%s", command)
        return _error(
            "runtime_generation_mismatch",
            "SketchUp runtime generation changed; revalidate runtime identity before continuing.",
            retryable=False,
        )
    except RuntimeAuthError:
        logger.warning("runtime authentication error command=%s", command)
        return _error(
            "runtime_authentication_error",
            "SketchUp runtime authentication failed.",
            retryable=False,
        )
    except RuntimeOpRefusedError:
        logger.warning("runtime op refused command=%s", command)
        return _error(
            "runtime_op_refused", "SketchUp runtime refused the operation.", retryable=False
        )
    except RuntimeTransportError:
        logger.warning("runtime transport error command=%s", command)
        return _error(
            "runtime_error", "SketchUp runtime returned an invalid response.", retryable=False
        )


def _matrix_multiply(left: list[float], right: list[float]) -> list[float]:
    if len(left) != 16 or len(right) != 16:
        raise ValueError("transform matrices must contain exactly 16 numbers")
    return [
        sum(left[row + 4 * k] * right[k + 4 * col] for k in range(4))
        for col in range(4)
        for row in range(4)
    ]


def _translation_matrix(
    vector: Annotated[
        list[float], Field(description="[X, Y, Z] translation offset vector in specified unit")
    ],
) -> list[float]:
    if len(vector) != 3:
        raise ValueError("vector must contain exactly 3 numbers")
    x, y, z = (float(v) for v in vector)
    if not all(math.isfinite(v) for v in (x, y, z)):
        raise ValueError("vector must contain finite numbers")
    return [1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, x, y, z, 1.0]


def _rotation_matrix(
    origin: Annotated[
        list[float], Field(description="[X, Y, Z] origin base point in specified unit")
    ],
    axis: Annotated[
        list[float], Field(description="[X, Y, Z] directional vector defining the rotation axis")
    ],
    degrees: Annotated[float, Field(description="Rotation angle in degrees")],
) -> list[float]:
    if len(origin) != 3 or len(axis) != 3:
        raise ValueError("axis_origin and axis must contain exactly 3 numbers")
    ox, oy, oz = (float(v) for v in origin)
    ax, ay, az = (float(v) for v in axis)
    deg = float(degrees)
    if not all(math.isfinite(v) for v in (ox, oy, oz, ax, ay, az, deg)):
        raise ValueError("rotation inputs must be finite")
    length = math.sqrt(ax * ax + ay * ay + az * az)
    if length == 0.0:
        raise ValueError("axis must be non-zero")
    x, y, z = ax / length, ay / length, az / length
    a = math.radians(deg)
    c = math.cos(a)
    q = math.sin(a)
    t = 1.0 - c
    r = [
        t * x * x + c,
        t * x * y + q * z,
        t * x * z - q * y,
        0.0,
        t * x * y - q * z,
        t * y * y + c,
        t * y * z + q * x,
        0.0,
        t * x * z + q * y,
        t * y * z - q * x,
        t * z * z + c,
        0.0,
        0.0,
        0.0,
        0.0,
        1.0,
    ]
    return _matrix_multiply(
        _translation_matrix([ox, oy, oz]), _matrix_multiply(r, _translation_matrix([-ox, -oy, -oz]))
    )


def _scale_matrix(
    origin: Annotated[
        list[float], Field(description="[X, Y, Z] origin base point in specified unit")
    ],
    factors: Annotated[list[float], Field(description="[X, Y, Z] scale multipliers")],
) -> list[float]:
    if len(origin) != 3 or len(factors) != 3:
        raise ValueError("origin and factors must contain exactly 3 numbers")
    ox, oy, oz = (float(v) for v in origin)
    sx, sy, sz = (float(v) for v in factors)
    if not all(math.isfinite(v) for v in (ox, oy, oz, sx, sy, sz)):
        raise ValueError("scale inputs must be finite")
    if 0.0 in (sx, sy, sz):
        raise ValueError("scale factors must be non-zero")
    scale = [sx, 0.0, 0.0, 0.0, 0.0, sy, 0.0, 0.0, 0.0, 0.0, sz, 0.0, 0.0, 0.0, 0.0, 1.0]
    return _matrix_multiply(
        _translation_matrix([ox, oy, oz]),
        _matrix_multiply(scale, _translation_matrix([-ox, -oy, -oz])),
    )


def _reflection_matrix(
    plane_point: Annotated[list[float], Field(description="[X, Y, Z] point on the mirror plane")],
    plane_normal: Annotated[
        list[float], Field(description="[X, Y, Z] normal vector of the mirror plane")
    ],
) -> list[float]:
    if len(plane_point) != 3 or len(plane_normal) != 3:
        raise ValueError("plane_point and plane_normal must contain exactly 3 numbers")
    px, py, pz = (float(v) for v in plane_point)
    nx, ny, nz = (float(v) for v in plane_normal)
    if not all(math.isfinite(v) for v in (px, py, pz, nx, ny, nz)):
        raise ValueError("mirror plane inputs must be finite")
    length = math.sqrt(nx * nx + ny * ny + nz * nz)
    if length == 0.0:
        raise ValueError("plane_normal must be non-zero")
    nx, ny, nz = nx / length, ny / length, nz / length
    linear = [
        1.0 - 2.0 * nx * nx,
        -2.0 * nx * ny,
        -2.0 * nx * nz,
        0.0,
        -2.0 * nx * ny,
        1.0 - 2.0 * ny * ny,
        -2.0 * ny * nz,
        0.0,
        -2.0 * nx * nz,
        -2.0 * ny * nz,
        1.0 - 2.0 * nz * nz,
        0.0,
        0.0,
        0.0,
        0.0,
        1.0,
    ]
    return _matrix_multiply(
        _translation_matrix([px, py, pz]),
        _matrix_multiply(linear, _translation_matrix([-px, -py, -pz])),
    )


async def _strict_object_guards(
    persistent_id: Annotated[
        int, Field(description="Persistent ID (PID) of the entity in the active SketchUp model")
    ],
    *,
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ],
    coordinate_space: Annotated[
        str, Field(description="Coordinate reference frame ('world' or 'local')")
    ],
    if_context: Annotated[
        dict[str, str] | None,
        Field(description="Predecessor edit context guard from prior receipt"),
    ],
    if_match: Annotated[
        str | None, Field(description="Predecessor entity fingerprint guard from prior receipt")
    ],
    allowed: tuple[str, ...] = ("Group", "ComponentInstance"),
    kind: str = "Duplication",
) -> dict[str, Any]:
    unit = validate_public_unit(unit)
    coordinate_space = validate_coordinate_space(coordinate_space)
    receipt = await _call_bridge(
        "get_entity_state",
        {"persistent_id": persistent_id, "unit": unit, "coordinate_space": coordinate_space},
    )
    if receipt.get("ok") is False:
        return receipt
    state = receipt.get("result", {})
    obj_type = state.get("type")
    if obj_type not in allowed:
        return _error(
            "unsupported_object_type", f"{kind} does not support this entity type.", retryable=False
        )
    current_context = {key: receipt["context"][key] for key in ("id", "revision")}
    if if_context is not None and if_context != current_context:
        return _error(
            "context_mismatch",
            "Active model/edit context changed since the supplied receipt.",
            retryable=False,
        )
    if if_match is not None and if_match != receipt.get("entity_fingerprint"):
        return _error(
            "stale_entity_state",
            "Target entity state changed since the supplied receipt.",
            retryable=False,
        )
    return {
        "unit": unit,
        "coordinate_space": coordinate_space,
        "context": current_context,
        "match": receipt["entity_fingerprint"],
        "type": obj_type,
    }


async def _strict_relative_transform(
    persistent_id: Annotated[
        int, Field(description="Persistent ID (PID) of the entity in the active SketchUp model")
    ],
    delta: list[float] | Callable[[dict[str, Any]], list[float]],
    *,
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ],
    coordinate_space: Annotated[
        str, Field(description="Coordinate reference frame ('world' or 'local')")
    ],
    if_context: Annotated[
        dict[str, str] | None,
        Field(description="Predecessor edit context guard from prior receipt"),
    ],
    if_match: Annotated[
        str | None, Field(description="Predecessor entity fingerprint guard from prior receipt")
    ],
) -> dict[str, Any]:
    unit = validate_public_unit(unit)
    coordinate_space = validate_coordinate_space(coordinate_space)
    receipt = await _call_bridge(
        "get_entity_state",
        {"persistent_id": persistent_id, "unit": unit, "coordinate_space": coordinate_space},
    )
    if receipt.get("ok") is False:
        return receipt
    state = receipt.get("result", {})
    current = state.get("transformation")
    if not isinstance(current, list) or len(current) != 16:
        return _error(
            "unsupported_object_type", "Entity does not expose a transform.", retryable=False
        )
    current_context = {key: receipt["context"][key] for key in ("id", "revision")}
    if if_context is not None and if_context != current_context:
        return _error(
            "context_mismatch",
            "Active model/edit context changed since the supplied receipt.",
            retryable=False,
        )
    if if_match is not None and if_match != receipt.get("entity_fingerprint"):
        return _error(
            "stale_entity_state",
            "Target entity state changed since the supplied receipt.",
            retryable=False,
        )
    relative = delta(state) if callable(delta) else delta
    target = _matrix_multiply(relative, [float(v) for v in current])
    return await _call_bridge(
        "execute_geometry",
        {
            "action": "transform_entity",
            "params": {"persistent_id": persistent_id, "matrix": target},
            "expect": {"active_entity_delta": 0, "transformation": target},
            "unit": unit,
            "coordinate_space": coordinate_space,
            "if_context": current_context,
            "if_match": receipt["entity_fingerprint"],
        },
    )


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["help"]))
def help(
    tool_filter: Annotated[
        str | None,
        Field(description="Optional case-insensitive substring filter on tool names"),
    ] = None,
) -> dict[str, Any]:
    """Return provider identity, versions, safety invariants, and callable S0 tools.

    Pass tool_filter to list only tools whose names contain the substring
    (case-insensitive).

    Side-effects: None — read-only; inspects state without changing the model, files, or external systems.
    """
    payload = build_help()
    payload["tools"] = _filter_tool_names(payload["tools"], tool_filter)
    return payload


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["system_status"]))
async def system_status() -> dict[str, Any]:
    """Probe live bridge/model readiness without mutating SketchUp.

    Side-effects: None — read-only; inspects state without changing the model, files, or external systems.
    """
    probe = await _runtime.probe()
    return build_status(**probe)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["system_capabilities"]))
async def system_capabilities(
    tool_filter: Annotated[
        str | None,
        Field(description="Optional case-insensitive substring filter on tool names"),
    ] = None,
) -> dict[str, Any]:
    """Return capability declarations derived from current live state.

    Pass tool_filter to return only capabilities whose tool names contain the
    substring (case-insensitive); the capability fingerprint is unchanged (it
    describes the full static contract).

    Side-effects: None — read-only; inspects state without changing the model, files, or external systems.
    """
    probe = await _runtime.probe()
    payload = build_capabilities(
        bridge_connected=probe["bridge_connected"],
        live_model=probe["live_model"],
        runtime=probe.get("runtime"),
    )
    if tool_filter:
        needle = tool_filter.lower()
        payload["capabilities"] = [
            row for row in payload["capabilities"] if needle in row["tool"].lower()
        ]
        payload["preferred_tools"] = _filter_tool_names(payload["preferred_tools"], tool_filter)
        payload["compatibility_tools"] = _filter_tool_names(
            payload["compatibility_tools"], tool_filter
        )
    return payload


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["document_info"]))
async def document_info() -> dict[str, Any]:
    """Return information for the active SketchUp model and edit context.

    Side-effects: None — read-only; inspects state without changing the model, files, or external systems.
    """
    return await _call_bridge("document_info")


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["object_list"]))
async def object_list(
    limit: Annotated[int, Field(description="Maximum number of items to return")] = 100,
    type: Annotated[
        str | None,
        Field(
            description="Optional entity type filter (e.g. 'Face', 'Edge', 'ComponentInstance', 'Group')"
        ),
    ] = None,
) -> dict[str, Any]:
    """List bounded entities from the active SketchUp edit context.

    Side-effects: None — read-only; inspects state without changing the model, files, or external systems.
    """
    params: dict[str, Any] = {"limit": limit}
    if type is not None:
        params["type"] = type
    return await _call_bridge("object_list", params)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["object_get"]))
async def object_get(
    persistent_id: Annotated[
        int, Field(description="Persistent ID (PID) of the entity in the active SketchUp model")
    ],
) -> dict[str, Any]:
    """Get one SketchUp entity by persistent ID.

    Side-effects: None — read-only; inspects state without changing the model, files, or external systems.
    """
    return await _call_bridge("object_get", {"persistent_id": persistent_id})


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["execute_geometry"]))
async def execute_geometry(
    action: Annotated[str, Field(description="Geometry action to execute")],
    params: Annotated[dict[str, Any], Field(description="Action-specific parameter dictionary")],
    expect: Annotated[
        dict[str, Any],
        Field(description="Expected postcondition assertions for optimistic verification"),
    ],
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
    coordinate_space: Annotated[
        str, Field(description="Coordinate reference frame ('world' or 'local')")
    ] = DEFAULT_COORDINATE_SPACE,
    if_context: Annotated[
        dict[str, str] | None,
        Field(description="Predecessor edit context guard from prior receipt"),
    ] = None,
    if_match: Annotated[
        str | dict[str, str] | None,
        Field(description="Predecessor entity fingerprint guard from prior receipt"),
    ] = None,
    target_context: Annotated[  # target_context: dict[str, Any] | None = None
        dict[str, Any] | None, Field(description="Optional target edit context specification")
    ] = None,
    operation_id: Annotated[
        str | None, Field(description="Client operation identifier for idempotency")
    ] = None,
) -> dict[str, Any]:
    """Execute one closed action with optional caller-stable retry identity.

    Side-effects: Destructive mutation of the active SketchUp model inside one transaction (rollback verified); deleted or altered geometry is recoverable only by undo.
    """
    unit = validate_public_unit(unit)
    coordinate_space = validate_coordinate_space(coordinate_space)
    payload: dict[str, Any] = {
        "action": action,
        "params": params,
        "expect": expect,
        "unit": unit,
        "coordinate_space": coordinate_space,
    }
    if if_context is not None:
        payload["if_context"] = if_context
    if if_match is not None:
        payload["if_match"] = if_match
    if target_context is not None:
        payload["target_context"] = target_context
    if operation_id is not None and not valid_mutation_id(operation_id):
        raise ValueError("operation_id must be lowercase hex32")
    return await _call_bridge(
        "execute_geometry",
        payload,
        mutation_id=operation_id,
    )


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["reconcile_operation"]))
async def reconcile_operation(
    operation_id: Annotated[str, Field(description="Client operation identifier for idempotency")],
    before: Annotated[
        dict[str, Any] | None,
        Field(description="Expected pre-mutation entity state for reconciliation"),
    ] = None,
    expect_post: Annotated[
        dict[str, Any] | None,
        Field(description="Expected post-mutation entity state for reconciliation"),
    ] = None,
) -> dict[str, Any]:
    """Reconcile one caller-stable operation without retrying the mutation.

    Side-effects: None — read-only; inspects state without changing the model, files, or external systems.
    """
    if not valid_mutation_id(operation_id):
        raise ValueError("operation_id must be lowercase hex32")
    payload: dict[str, Any] = {"mutation_id": operation_id}
    if before is not None:
        payload["before"] = before
    if expect_post is not None:
        payload["expect_post"] = expect_post
    return await _call_bridge("mutation_reconcile", payload)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["get_entity_state"]))
async def get_entity_state(
    persistent_id: Annotated[
        int, Field(description="Persistent ID (PID) of the entity in the active SketchUp model")
    ],
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
    coordinate_space: Annotated[
        str, Field(description="Coordinate reference frame ('world' or 'local')")
    ] = DEFAULT_COORDINATE_SPACE,
) -> dict[str, Any]:
    """Return one semantic entity state in an explicit public length unit.

    Side-effects: None — read-only; inspects state without changing the model, files, or external systems.
    """
    unit = validate_public_unit(unit)
    coordinate_space = validate_coordinate_space(coordinate_space)
    return await _call_bridge(
        "get_entity_state",
        {"persistent_id": persistent_id, "unit": unit, "coordinate_space": coordinate_space},
    )


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["transform_entity"]))
async def transform_entity(
    persistent_id: Annotated[
        int, Field(description="Persistent ID (PID) of the entity in the active SketchUp model")
    ],
    matrix: Annotated[
        list[float], Field(description="16-element 4x4 transformation matrix in column-major order")
    ],
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
    coordinate_space: Annotated[
        str, Field(description="Coordinate reference frame ('world' or 'local')")
    ] = DEFAULT_COORDINATE_SPACE,
    if_context: Annotated[
        dict[str, str] | None,
        Field(description="Predecessor edit context guard from prior receipt"),
    ] = None,
    if_match: Annotated[
        str | None, Field(description="Predecessor entity fingerprint guard from prior receipt")
    ] = None,
) -> dict[str, Any]:
    """Set an absolute transform with optional context and entity-state preconditions.

    Side-effects: Mutates the active SketchUp model inside one transaction (rollback verified); no file or external side effects.
    """
    unit = validate_public_unit(unit)
    coordinate_space = validate_coordinate_space(coordinate_space)
    payload: dict[str, Any] = {
        "action": "transform_entity",
        "params": {"persistent_id": persistent_id, "matrix": matrix},
        "expect": {"active_entity_delta": 0, "transformation": matrix},
        "unit": unit,
        "coordinate_space": coordinate_space,
    }
    if if_context is not None:
        payload["if_context"] = if_context
    if if_match is not None:
        payload["if_match"] = if_match
    return await _call_bridge("execute_geometry", payload)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["move_entity"]))
async def move_entity(
    persistent_id: Annotated[
        int, Field(description="Persistent ID (PID) of the entity in the active SketchUp model")
    ],
    vector: Annotated[
        list[float], Field(description="[X, Y, Z] translation offset vector in specified unit")
    ],
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
    coordinate_space: Annotated[
        str, Field(description="Coordinate reference frame ('world' or 'local')")
    ] = DEFAULT_COORDINATE_SPACE,
    if_context: Annotated[
        dict[str, str] | None,
        Field(description="Predecessor edit context guard from prior receipt"),
    ] = None,
    if_match: Annotated[
        str | None, Field(description="Predecessor entity fingerprint guard from prior receipt")
    ] = None,
) -> dict[str, Any]:
    """Move relatively through the strict absolute-transform engine.

    Side-effects: Mutates the active SketchUp model inside one transaction (rollback verified); no file or external side effects.
    """
    return await _strict_relative_transform(
        persistent_id,
        _translation_matrix(vector),
        unit=unit,
        coordinate_space=coordinate_space,
        if_context=if_context,
        if_match=if_match,
    )


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["rotate_entity"]))
async def rotate_entity(
    persistent_id: Annotated[
        int, Field(description="Persistent ID (PID) of the entity in the active SketchUp model")
    ],
    axis_origin: Annotated[
        list[float], Field(description="[X, Y, Z] coordinate of rotation axis origin point")
    ],
    axis: Annotated[
        list[float], Field(description="[X, Y, Z] directional vector defining the rotation axis")
    ],
    degrees: Annotated[float, Field(description="Rotation angle in degrees")],
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
    coordinate_space: Annotated[
        str, Field(description="Coordinate reference frame ('world' or 'local')")
    ] = DEFAULT_COORDINATE_SPACE,
    if_context: Annotated[
        dict[str, str] | None,
        Field(description="Predecessor edit context guard from prior receipt"),
    ] = None,
    if_match: Annotated[
        str | None, Field(description="Predecessor entity fingerprint guard from prior receipt")
    ] = None,
) -> dict[str, Any]:
    """Rotate relatively through the strict absolute-transform engine.

    Side-effects: Mutates the active SketchUp model inside one transaction (rollback verified); no file or external side effects.
    """
    return await _strict_relative_transform(
        persistent_id,
        _rotation_matrix(axis_origin, axis, degrees),
        unit=unit,
        coordinate_space=coordinate_space,
        if_context=if_context,
        if_match=if_match,
    )


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["scale_entity"]))
async def scale_entity(
    persistent_id: Annotated[
        int, Field(description="Persistent ID (PID) of the entity in the active SketchUp model")
    ],
    factors: Annotated[list[float], Field(description="[X, Y, Z] scale multipliers")],
    origin: Annotated[
        list[float] | None, Field(description="[X, Y, Z] origin base point in specified unit")
    ] = None,
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
    coordinate_space: Annotated[
        str, Field(description="Coordinate reference frame ('world' or 'local')")
    ] = DEFAULT_COORDINATE_SPACE,
    if_context: Annotated[
        dict[str, str] | None,
        Field(description="Predecessor edit context guard from prior receipt"),
    ] = None,
    if_match: Annotated[
        str | None, Field(description="Predecessor entity fingerprint guard from prior receipt")
    ] = None,
) -> dict[str, Any]:
    """Scale relatively through the strict absolute-transform engine.

    Side-effects: Mutates the active SketchUp model inside one transaction (rollback verified); no file or external side effects.
    """

    def build_delta(state: dict[str, Any]) -> list[float]:
        chosen = origin if origin is not None else state.get("bounds", {}).get("center")
        if not isinstance(chosen, list):
            raise ValueError("scale origin is unavailable")
        return _scale_matrix(chosen, factors)

    return await _strict_relative_transform(
        persistent_id,
        build_delta,
        unit=unit,
        coordinate_space=coordinate_space,
        if_context=if_context,
        if_match=if_match,
    )


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["boolean_operation"]))
async def boolean_operation(
    tool_pid: Annotated[int, Field(description="Persistent ID of the cutting tool solid entity")],
    target_pid: Annotated[
        int, Field(description="Persistent ID of the target solid entity to modify")
    ],
    operation_type: Annotated[
        str,
        Field(
            description="Boolean operation: 'union', 'subtract', 'intersect', 'trim', or 'split'"
        ),
    ],
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
    coordinate_space: Annotated[
        str, Field(description="Coordinate reference frame ('world' or 'local')")
    ] = DEFAULT_COORDINATE_SPACE,
    if_context: Annotated[
        dict[str, str] | None,
        Field(description="Predecessor edit context guard from prior receipt"),
    ] = None,
    if_match: Annotated[
        str | None, Field(description="Predecessor entity fingerprint guard from prior receipt")
    ] = None,
) -> dict[str, Any]:
    """Apply a strict boolean; if_match guards the target_pid semantic state.

    Side-effects: Destructive mutation of the active SketchUp model inside one transaction (rollback verified); deleted or altered geometry is recoverable only by undo.
    """
    unit = validate_public_unit(unit)
    coordinate_space = validate_coordinate_space(coordinate_space)
    payload: dict[str, Any] = {
        "action": "boolean_operation",
        "params": {
            "tool_pid": tool_pid,
            "target_pid": target_pid,
            "operation_type": operation_type,
        },
        "expect": {"active_entity_delta": -1, "type": "Group", "manifold": True},
        "unit": unit,
        "coordinate_space": coordinate_space,
    }
    if if_context is not None:
        payload["if_context"] = if_context
    if if_match is not None:
        payload["if_match"] = if_match
    return await _call_bridge("execute_geometry", payload)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["delete_entity"]))
async def delete_entity(
    persistent_id: Annotated[
        int, Field(description="Persistent ID (PID) of the entity in the active SketchUp model")
    ],
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
    coordinate_space: Annotated[
        str, Field(description="Coordinate reference frame ('world' or 'local')")
    ] = DEFAULT_COORDINATE_SPACE,
    if_context: Annotated[
        dict[str, str] | None,
        Field(description="Predecessor edit context guard from prior receipt"),
    ] = None,
    if_match: Annotated[
        str | None, Field(description="Predecessor entity fingerprint guard from prior receipt")
    ] = None,
) -> dict[str, Any]:
    """Strictly delete one object with optional context and entity-state preconditions.

    Side-effects: Destructive mutation of the active SketchUp model inside one transaction (rollback verified); deleted or altered geometry is recoverable only by undo.
    """
    unit = validate_public_unit(unit)
    coordinate_space = validate_coordinate_space(coordinate_space)
    payload: dict[str, Any] = {
        "action": "delete_entity",
        "params": {"persistent_id": persistent_id},
        "expect": {"active_entity_delta": -1, "deleted": True},
        "unit": unit,
        "coordinate_space": coordinate_space,
    }
    if if_context is not None:
        payload["if_context"] = if_context
    if if_match is not None:
        payload["if_match"] = if_match
    return await _call_bridge("execute_geometry", payload)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["group_entities"]))
async def group_entities(
    persistent_ids: Annotated[list[int], Field(description="List of persistent entity IDs (PIDs)")],
    name: Annotated[str | None, Field(description="Entity or definition name")] = None,
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
    coordinate_space: Annotated[
        str, Field(description="Coordinate reference frame ('world' or 'local')")
    ] = DEFAULT_COORDINATE_SPACE,
    if_context: Annotated[
        dict[str, str] | None,
        Field(description="Predecessor edit context guard from prior receipt"),
    ] = None,
    if_match: Annotated[
        dict[str, str] | None,
        Field(description="Predecessor entity fingerprint guard from prior receipt"),
    ] = None,
) -> dict[str, Any]:
    """Strictly group an exact active-context PID set while preserving input identities.

    Side-effects: Mutates the active SketchUp model inside one transaction (rollback verified); no file or external side effects.
    """
    unit = validate_public_unit(unit)
    coordinate_space = validate_coordinate_space(coordinate_space)
    params: dict[str, Any] = {"persistent_ids": persistent_ids}
    if name is not None:
        params["name"] = name
    payload: dict[str, Any] = {
        "action": "group_entities",
        "params": params,
        "expect": {
            "active_entity_delta": 1 - len(persistent_ids),
            "type": "Group",
            "child_persistent_ids": persistent_ids,
        },
        "unit": unit,
        "coordinate_space": coordinate_space,
    }
    if if_context is not None:
        payload["if_context"] = if_context
    if if_match is not None:
        payload["if_match"] = if_match
    return await _call_bridge("execute_geometry", payload)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["create_component"]))
async def create_component(
    persistent_ids: Annotated[list[int], Field(description="List of persistent entity IDs (PIDs)")],
    name: Annotated[str | None, Field(description="Entity or definition name")] = None,
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
    coordinate_space: Annotated[
        str, Field(description="Coordinate reference frame ('world' or 'local')")
    ] = DEFAULT_COORDINATE_SPACE,
    if_context: Annotated[
        dict[str, str] | None,
        Field(description="Predecessor edit context guard from prior receipt"),
    ] = None,
    if_match: Annotated[
        dict[str, str] | None,
        Field(description="Predecessor entity fingerprint guard from prior receipt"),
    ] = None,
) -> dict[str, Any]:
    """Strictly compose an exact active-context PID set into a new component definition.

    Side-effects: Mutates the active SketchUp model inside one transaction (rollback verified); no file or external side effects.
    """
    unit = validate_public_unit(unit)
    coordinate_space = validate_coordinate_space(coordinate_space)
    params: dict[str, Any] = {"persistent_ids": persistent_ids}
    if name is not None:
        params["name"] = name
    payload: dict[str, Any] = {
        "action": "create_component",
        "params": params,
        "expect": {
            "active_entity_delta": 1 - len(persistent_ids),
            "type": "ComponentInstance",
            "child_persistent_ids": persistent_ids,
        },
        "unit": unit,
        "coordinate_space": coordinate_space,
    }
    if if_context is not None:
        payload["if_context"] = if_context
    if if_match is not None:
        payload["if_match"] = if_match
    return await _call_bridge("execute_geometry", payload)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["place_instance"]))
async def place_instance(
    definition_guid: Annotated[str, Field(description="Unique GUID of the component definition")],
    matrix: Annotated[
        list[float], Field(description="16-element 4x4 transformation matrix in column-major order")
    ],
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
    coordinate_space: Annotated[
        str, Field(description="Coordinate reference frame ('world' or 'local')")
    ] = DEFAULT_COORDINATE_SPACE,
    if_context: Annotated[
        dict[str, str] | None,
        Field(description="Predecessor edit context guard from prior receipt"),
    ] = None,
    if_match: Annotated[
        str | None, Field(description="Predecessor entity fingerprint guard from prior receipt")
    ] = None,
) -> dict[str, Any]:
    """Place a new instance of a component definition at an absolute transform.

    Side-effects: Mutates the active SketchUp model inside one transaction (rollback verified); no file or external side effects.
    """
    unit = validate_public_unit(unit)
    coordinate_space = validate_coordinate_space(coordinate_space)
    payload: dict[str, Any] = {
        "action": "place_instance",
        "params": {"definition_guid": definition_guid, "matrix": matrix},
        "expect": {
            "active_entity_delta": 1,
            "type": "ComponentInstance",
            "definition_guid": definition_guid,
            "transformation": matrix,
        },
        "unit": unit,
        "coordinate_space": coordinate_space,
    }
    if if_context is not None:
        payload["if_context"] = if_context
    if if_match is not None:
        payload["if_match"] = if_match
    return await _call_bridge("execute_geometry", payload)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["make_unique"]))
async def make_unique(
    persistent_id: Annotated[
        int, Field(description="Persistent ID (PID) of the entity in the active SketchUp model")
    ],
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
    coordinate_space: Annotated[
        str, Field(description="Coordinate reference frame ('world' or 'local')")
    ] = DEFAULT_COORDINATE_SPACE,
    if_context: Annotated[
        dict[str, str] | None,
        Field(description="Predecessor edit context guard from prior receipt"),
    ] = None,
    if_match: Annotated[
        str | None, Field(description="Predecessor entity fingerprint guard from prior receipt")
    ] = None,
) -> dict[str, Any]:
    """Make one component instance unique with optional context and entity-state preconditions.

    Side-effects: Mutates the active SketchUp model inside one transaction (rollback verified); no file or external side effects.
    """
    unit = validate_public_unit(unit)
    coordinate_space = validate_coordinate_space(coordinate_space)
    payload: dict[str, Any] = {
        "action": "make_unique",
        "params": {"persistent_id": persistent_id},
        "expect": {"active_entity_delta": 0, "type": "ComponentInstance"},
        "unit": unit,
        "coordinate_space": coordinate_space,
    }
    if if_context is not None:
        payload["if_context"] = if_context
    if if_match is not None:
        payload["if_match"] = if_match
    return await _call_bridge("execute_geometry", payload)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["copy_entity"]))
async def copy_entity(
    persistent_id: Annotated[
        int, Field(description="Persistent ID (PID) of the entity in the active SketchUp model")
    ],
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
    coordinate_space: Annotated[
        str, Field(description="Coordinate reference frame ('world' or 'local')")
    ] = DEFAULT_COORDINATE_SPACE,
    if_context: Annotated[
        dict[str, str] | None,
        Field(description="Predecessor edit context guard from prior receipt"),
    ] = None,
    if_match: Annotated[
        str | None, Field(description="Predecessor entity fingerprint guard from prior receipt")
    ] = None,
) -> dict[str, Any]:
    """Copy one group/component instance sharing its definition or geometry.

    Side-effects: Mutates the active SketchUp model inside one transaction (rollback verified); no file or external side effects.
    """
    guards = await _strict_object_guards(
        persistent_id,
        unit=unit,
        coordinate_space=coordinate_space,
        if_context=if_context,
        if_match=if_match,
    )
    if guards.get("ok") is False:
        return guards
    return await _call_bridge(
        "execute_geometry",
        {
            "action": "copy_entity",
            "params": {"persistent_id": persistent_id},
            "expect": {"active_entity_delta": 1, "type": guards["type"]},
            "unit": guards["unit"],
            "coordinate_space": guards["coordinate_space"],
            "if_context": guards["context"],
            "if_match": guards["match"],
        },
    )


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["linear_array"]))
async def linear_array(
    persistent_id: Annotated[
        int, Field(description="Persistent ID (PID) of the entity in the active SketchUp model")
    ],
    vector: Annotated[
        list[float], Field(description="[X, Y, Z] translation offset vector in specified unit")
    ],
    count: Annotated[int, Field(description="Number of array copies to generate")],
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
    coordinate_space: Annotated[
        str, Field(description="Coordinate reference frame ('world' or 'local')")
    ] = DEFAULT_COORDINATE_SPACE,
    if_context: Annotated[
        dict[str, str] | None,
        Field(description="Predecessor edit context guard from prior receipt"),
    ] = None,
    if_match: Annotated[
        str | None, Field(description="Predecessor entity fingerprint guard from prior receipt")
    ] = None,
) -> dict[str, Any]:
    """Duplicate one object into a linear array of count copies in one transaction.

    Side-effects: Mutates the active SketchUp model inside one transaction (rollback verified); no file or external side effects.
    """
    if len(vector) != 3:
        raise ValueError("vector must contain exactly 3 numbers")
    guards = await _strict_object_guards(
        persistent_id,
        unit=unit,
        coordinate_space=coordinate_space,
        if_context=if_context,
        if_match=if_match,
    )
    if guards.get("ok") is False:
        return guards
    return await _call_bridge(
        "execute_geometry",
        {
            "action": "linear_array",
            "params": {
                "persistent_id": persistent_id,
                "vector": [float(v) for v in vector],
                "count": count,
            },
            "expect": {"active_entity_delta": count, "type": guards["type"], "count": count},
            "unit": guards["unit"],
            "coordinate_space": guards["coordinate_space"],
            "if_context": guards["context"],
            "if_match": guards["match"],
        },
    )


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["radial_array"]))
async def radial_array(
    persistent_id: Annotated[
        int, Field(description="Persistent ID (PID) of the entity in the active SketchUp model")
    ],
    axis_origin: Annotated[
        list[float], Field(description="[X, Y, Z] coordinate of rotation axis origin point")
    ],
    axis: Annotated[
        list[float], Field(description="[X, Y, Z] directional vector defining the rotation axis")
    ],
    degrees: Annotated[float, Field(description="Rotation angle in degrees")],
    count: Annotated[int, Field(description="Number of array copies to generate")],
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
    coordinate_space: Annotated[
        str, Field(description="Coordinate reference frame ('world' or 'local')")
    ] = DEFAULT_COORDINATE_SPACE,
    if_context: Annotated[
        dict[str, str] | None,
        Field(description="Predecessor edit context guard from prior receipt"),
    ] = None,
    if_match: Annotated[
        str | None, Field(description="Predecessor entity fingerprint guard from prior receipt")
    ] = None,
) -> dict[str, Any]:
    """Duplicate one object into a radial array of count copies in one transaction.

    Side-effects: Mutates the active SketchUp model inside one transaction (rollback verified); no file or external side effects.
    """
    if len(axis_origin) != 3 or len(axis) != 3:
        raise ValueError("axis_origin and axis must contain exactly 3 numbers")
    guards = await _strict_object_guards(
        persistent_id,
        unit=unit,
        coordinate_space=coordinate_space,
        if_context=if_context,
        if_match=if_match,
    )
    if guards.get("ok") is False:
        return guards
    return await _call_bridge(
        "execute_geometry",
        {
            "action": "radial_array",
            "params": {
                "persistent_id": persistent_id,
                "axis_origin": [float(v) for v in axis_origin],
                "axis": [float(v) for v in axis],
                "degrees": float(degrees),
                "count": count,
            },
            "expect": {"active_entity_delta": count, "type": guards["type"], "count": count},
            "unit": guards["unit"],
            "coordinate_space": guards["coordinate_space"],
            "if_context": guards["context"],
            "if_match": guards["match"],
        },
    )


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["mirror_entity"]))
async def mirror_entity(
    persistent_id: Annotated[
        int, Field(description="Persistent ID (PID) of the entity in the active SketchUp model")
    ],
    plane_point: Annotated[list[float], Field(description="[X, Y, Z] point on the mirror plane")],
    plane_normal: Annotated[
        list[float], Field(description="[X, Y, Z] normal vector of the mirror plane")
    ],
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
    coordinate_space: Annotated[
        str, Field(description="Coordinate reference frame ('world' or 'local')")
    ] = DEFAULT_COORDINATE_SPACE,
    if_context: Annotated[
        dict[str, str] | None,
        Field(description="Predecessor edit context guard from prior receipt"),
    ] = None,
    if_match: Annotated[
        str | None, Field(description="Predecessor entity fingerprint guard from prior receipt")
    ] = None,
) -> dict[str, Any]:
    """Mirror relatively through the strict absolute-transform engine.

    Side-effects: Mutates the active SketchUp model inside one transaction (rollback verified); no file or external side effects.
    """
    return await _strict_relative_transform(
        persistent_id,
        _reflection_matrix(plane_point, plane_normal),
        unit=unit,
        coordinate_space=coordinate_space,
        if_context=if_context,
        if_match=if_match,
    )


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["create_polyline"]))
async def create_polyline(
    points: Annotated[
        list[list[float]], Field(description="List of [X, Y, Z] coordinates in specified unit")
    ],
    closed: Annotated[
        bool, Field(description="Whether to close polyline back to the starting vertex")
    ] = False,
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
    coordinate_space: Annotated[
        str, Field(description="Coordinate reference frame ('world' or 'local')")
    ] = DEFAULT_COORDINATE_SPACE,
    if_context: Annotated[
        dict[str, str] | None,
        Field(description="Predecessor edit context guard from prior receipt"),
    ] = None,
) -> dict[str, Any]:
    """Create a strict edge-chain polyline grouped as one object.

    Side-effects: Mutates the active SketchUp model inside one transaction (rollback verified); no file or external side effects.
    """
    unit = validate_public_unit(unit)
    coordinate_space = validate_coordinate_space(coordinate_space)
    expect: dict[str, Any] = {"active_entity_delta": 1, "type": "Group"}
    try:
        tuples = [tuple(p) for p in points]
        edges = len(tuples) - 1 + (1 if closed and tuples[0] != tuples[-1] else 0)
        expect["edge_count"] = edges
        expect["vertex_count"] = len(set(tuples))
    except TypeError:
        pass
    payload: dict[str, Any] = {
        "action": "create_polyline",
        "params": {"points": points, "closed": closed},
        "expect": expect,
        "unit": unit,
        "coordinate_space": coordinate_space,
    }
    if if_context is not None:
        payload["if_context"] = if_context
    return await _call_bridge("execute_geometry", payload)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["create_rectangle"]))
async def create_rectangle(
    origin: Annotated[
        list[float], Field(description="[X, Y, Z] origin base point in specified unit")
    ],
    width: Annotated[float, Field(description="Width dimension in specified unit")],
    height: Annotated[float, Field(description="Height dimension in specified unit")],
    normal: Annotated[list[float], Field(description="[X, Y, Z] plane normal vector")],
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
    coordinate_space: Annotated[
        str, Field(description="Coordinate reference frame ('world' or 'local')")
    ] = DEFAULT_COORDINATE_SPACE,
    if_context: Annotated[
        dict[str, str] | None,
        Field(description="Predecessor edit context guard from prior receipt"),
    ] = None,
) -> dict[str, Any]:
    """Create a strict rectangle face from origin, dimensions and plane normal.

    Side-effects: Mutates the active SketchUp model inside one transaction (rollback verified); no file or external side effects.
    """
    unit = validate_public_unit(unit)
    coordinate_space = validate_coordinate_space(coordinate_space)
    payload: dict[str, Any] = {
        "action": "create_rectangle",
        "params": {"origin": origin, "width": width, "height": height, "normal": normal},
        "expect": {
            "active_entity_delta": 1,
            "type": "Group",
            "edge_count": 4,
            "vertex_count": 4,
        },
        "unit": unit,
        "coordinate_space": coordinate_space,
    }
    if if_context is not None:
        payload["if_context"] = if_context
    return await _call_bridge("execute_geometry", payload)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["create_circle"]))
async def create_circle(
    center: Annotated[
        list[float], Field(description="[X, Y, Z] center point coordinate in specified unit")
    ],
    normal: Annotated[list[float], Field(description="[X, Y, Z] plane normal vector")],
    radius: Annotated[float, Field(description="Positive radius dimension in specified unit")],
    segments: Annotated[int, Field(description="Number of polygon segments for circle or arc")],
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
    coordinate_space: Annotated[
        str, Field(description="Coordinate reference frame ('world' or 'local')")
    ] = DEFAULT_COORDINATE_SPACE,
    if_context: Annotated[
        dict[str, str] | None,
        Field(description="Predecessor edit context guard from prior receipt"),
    ] = None,
) -> dict[str, Any]:
    """Create a strict circle edge loop grouped as one object.

    Side-effects: Mutates the active SketchUp model inside one transaction (rollback verified); no file or external side effects.
    """
    unit = validate_public_unit(unit)
    coordinate_space = validate_coordinate_space(coordinate_space)
    payload: dict[str, Any] = {
        "action": "create_circle",
        "params": {"center": center, "normal": normal, "radius": radius, "segments": segments},
        "expect": {"active_entity_delta": 1, "type": "Group", "edge_count": segments},
        "unit": unit,
        "coordinate_space": coordinate_space,
    }
    if if_context is not None:
        payload["if_context"] = if_context
    return await _call_bridge("execute_geometry", payload)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["create_arc"]))
async def create_arc(
    center: Annotated[
        list[float], Field(description="[X, Y, Z] center point coordinate in specified unit")
    ],
    normal: Annotated[list[float], Field(description="[X, Y, Z] plane normal vector")],
    radius: Annotated[float, Field(description="Positive radius dimension in specified unit")],
    start_degrees: Annotated[float, Field(description="Start angle in degrees counter-clockwise")],
    end_degrees: Annotated[float, Field(description="End angle in degrees counter-clockwise")],
    segments: Annotated[int, Field(description="Number of polygon segments for circle or arc")],
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
    coordinate_space: Annotated[
        str, Field(description="Coordinate reference frame ('world' or 'local')")
    ] = DEFAULT_COORDINATE_SPACE,
    if_context: Annotated[
        dict[str, str] | None,
        Field(description="Predecessor edit context guard from prior receipt"),
    ] = None,
) -> dict[str, Any]:
    """Create a strict arc edge chain grouped as one object.

    Side-effects: Mutates the active SketchUp model inside one transaction (rollback verified); no file or external side effects.
    """
    unit = validate_public_unit(unit)
    coordinate_space = validate_coordinate_space(coordinate_space)
    payload: dict[str, Any] = {
        "action": "create_arc",
        "params": {
            "center": center,
            "normal": normal,
            "radius": radius,
            "start_degrees": start_degrees,
            "end_degrees": end_degrees,
            "segments": segments,
        },
        "expect": {"active_entity_delta": 1, "type": "Group", "edge_count": segments},
        "unit": unit,
        "coordinate_space": coordinate_space,
    }
    if if_context is not None:
        payload["if_context"] = if_context
    return await _call_bridge("execute_geometry", payload)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["create_polygon"]))
async def create_polygon(
    center: Annotated[
        list[float], Field(description="[X, Y, Z] center point coordinate in specified unit")
    ],
    normal: Annotated[list[float], Field(description="[X, Y, Z] plane normal vector")],
    radius: Annotated[float, Field(description="Positive radius dimension in specified unit")],
    sides: Annotated[int, Field(description="Number of polygon sides")],
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
    coordinate_space: Annotated[
        str, Field(description="Coordinate reference frame ('world' or 'local')")
    ] = DEFAULT_COORDINATE_SPACE,
    if_context: Annotated[
        dict[str, str] | None,
        Field(description="Predecessor edit context guard from prior receipt"),
    ] = None,
) -> dict[str, Any]:
    """Create a strict regular-polygon face from center, normal, radius and side count.

    Side-effects: Mutates the active SketchUp model inside one transaction (rollback verified); no file or external side effects.
    """
    unit = validate_public_unit(unit)
    coordinate_space = validate_coordinate_space(coordinate_space)
    payload: dict[str, Any] = {
        "action": "create_polygon",
        "params": {"center": center, "normal": normal, "radius": radius, "sides": sides},
        "expect": {
            "active_entity_delta": 1,
            "type": "Group",
            "edge_count": sides,
            "vertex_count": sides,
        },
        "unit": unit,
        "coordinate_space": coordinate_space,
    }
    if if_context is not None:
        payload["if_context"] = if_context
    return await _call_bridge("execute_geometry", payload)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["create_mesh"]))
async def create_mesh(
    name: Annotated[str, Field(description="Entity or definition name")],
    points: Annotated[
        list[list[float]], Field(description="List of [X, Y, Z] coordinates in specified unit")
    ],
    faces: Annotated[list[list[int]], Field(description="List of face vertex index lists")],
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
    coordinate_space: Annotated[
        str, Field(description="Coordinate reference frame ('world' or 'local')")
    ] = DEFAULT_COORDINATE_SPACE,
    if_context: Annotated[
        dict[str, str] | None,
        Field(description="Predecessor edit context guard from prior receipt"),
    ] = None,
) -> dict[str, Any]:
    """Create a bounded indexed polygon mesh grouped as one semantic object.

    Side-effects: Mutates the active SketchUp model inside one transaction (rollback verified); no file or external side effects.
    """
    unit = validate_public_unit(unit)
    coordinate_space = validate_coordinate_space(coordinate_space)
    payload: dict[str, Any] = {
        "action": "create_mesh",
        "params": {"name": name, "points": points, "faces": faces},
        "expect": {
            "active_entity_delta": 1,
            "type": "Group",
            "vertex_count": len(points),
            "face_count": len(faces),
        },
        "unit": unit,
        "coordinate_space": coordinate_space,
    }
    if if_context is not None:
        payload["if_context"] = if_context
    return await _call_bridge("execute_geometry", payload)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["sweep_profile"]))
async def sweep_profile(
    face_pid: Annotated[int, Field(description="Persistent ID of the profile face to sweep")],
    path_pids: Annotated[
        list[int], Field(description="List of persistent IDs of edge path entities to sweep along")
    ],
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
    coordinate_space: Annotated[
        str, Field(description="Coordinate reference frame ('world' or 'local')")
    ] = DEFAULT_COORDINATE_SPACE,
    if_context: Annotated[
        dict[str, str] | None,
        Field(description="Predecessor edit context guard from prior receipt"),
    ] = None,
    if_match: Annotated[
        dict[str, str] | None,
        Field(description="Predecessor entity fingerprint guard from prior receipt"),
    ] = None,
) -> dict[str, Any]:
    """Sweep an isolated profile face along a connected edge path into a manifold group.

    Side-effects: Mutates the active SketchUp model inside one transaction (rollback verified); no file or external side effects.
    """
    unit = validate_public_unit(unit)
    coordinate_space = validate_coordinate_space(coordinate_space)
    face_receipt = await _call_bridge(
        "get_entity_state",
        {"persistent_id": face_pid, "unit": unit, "coordinate_space": coordinate_space},
    )
    if face_receipt.get("ok") is False:
        return face_receipt
    face_result = face_receipt.get("result", {})
    if face_result.get("type") != "Face":
        return _error("unsupported_object_type", "Sweep profile must be a Face.", retryable=False)
    face_edge_ids = (face_result.get("hierarchy") or {}).get("edge_persistent_ids")
    if not isinstance(face_edge_ids, list):
        raise ValueError("profile face is too large to sweep exactly")
    full_inputs = [face_pid, *face_edge_ids, *path_pids]
    payload: dict[str, Any] = {
        "action": "sweep_profile",
        "params": {"face_pid": face_pid, "path_pids": path_pids},
        "expect": {
            "active_entity_delta": 1 - len(full_inputs),
            "type": "Group",
            "manifold": True,
        },
        "unit": unit,
        "coordinate_space": coordinate_space,
    }
    if if_context is not None:
        payload["if_context"] = if_context
    if if_match is not None:
        payload["if_match"] = if_match
    return await _call_bridge("execute_geometry", payload)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["measure_distance"]))
async def measure_distance(
    first_pid: Annotated[int, Field(description="First entity persistent ID")],
    second_pid: Annotated[int, Field(description="Second entity persistent ID")],
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
) -> dict[str, Any]:
    """Measure exact manifold-solid surface clearance plus legacy center/bounds facts.

    Side-effects: None — read-only; inspects state without changing the model, files, or external systems.
    """
    unit = validate_public_unit(unit)
    return await _call_bridge(
        "measure_distance", {"first_pid": first_pid, "second_pid": second_pid, "unit": unit}
    )


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["query_topology"]))
async def query_topology(
    persistent_id: Annotated[
        int, Field(description="Persistent ID (PID) of the entity in the active SketchUp model")
    ],
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
) -> dict[str, Any]:
    """Return bounded connectivity and loop facts for one entity.

    Side-effects: None — read-only; inspects state without changing the model, files, or external systems.
    """
    unit = validate_public_unit(unit)
    return await _call_bridge("query_topology", {"persistent_id": persistent_id, "unit": unit})


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["query_overlap"]))
async def query_overlap(
    first_pid: Annotated[int, Field(description="First entity persistent ID")],
    second_pid: Annotated[int, Field(description="Second entity persistent ID")],
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
) -> dict[str, Any]:
    """Report exact manifold-solid disjoint/touching/penetrating relation plus bounds facts.

    Side-effects: None — read-only; inspects state without changing the model, files, or external systems.
    """
    unit = validate_public_unit(unit)
    return await _call_bridge(
        "query_overlap", {"first_pid": first_pid, "second_pid": second_pid, "unit": unit}
    )


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["asset_list"]))
async def asset_list(
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
) -> dict[str, Any]:
    """List owner-curated component assets available for strict placement.

    Side-effects: None — read-only; inspects state without changing the model, files, or external systems.
    """
    unit = validate_public_unit(unit)
    return await _call_bridge("asset_list", {"unit": unit})


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["place_asset"]))
async def place_asset(
    asset_key: Annotated[str, Field(description="Unique library asset key identifier")],
    matrix: Annotated[
        list[float], Field(description="16-element 4x4 transformation matrix in column-major order")
    ],
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
    coordinate_space: Annotated[
        str, Field(description="Coordinate reference frame ('world' or 'local')")
    ] = DEFAULT_COORDINATE_SPACE,
    if_context: Annotated[
        dict[str, str] | None,
        Field(description="Predecessor edit context guard from prior receipt"),
    ] = None,
    target_context: Annotated[
        dict[str, Any] | None, Field(description="Optional target edit context specification")
    ] = None,
) -> dict[str, Any]:
    """Place one verified registry asset, optionally inside a bounded nested instance path.

    Side-effects: Mutates the active SketchUp model inside one transaction (rollback verified); no file or external side effects.
    """
    unit = validate_public_unit(unit)
    coordinate_space = validate_coordinate_space(coordinate_space)
    registry = await _call_bridge("asset_list", {"unit": unit})
    if registry.get("ok") is False:
        return registry
    assets = registry.get("assets", [])
    match = next((row for row in assets if row.get("asset_key") == asset_key), None)
    if match is None:
        return _error("asset_not_found", "Component asset was not found.", retryable=False)
    if match.get("available") is not True:
        return _error(
            "asset_identity_unverified",
            "Component asset identity is not verified.",
            retryable=False,
        )
    payload: dict[str, Any] = {
        "action": "place_asset",
        "params": {"asset_key": asset_key, "matrix": matrix},
        "expect": {
            "active_entity_delta": 1,
            "type": "ComponentInstance",
            "transformation": matrix,
        },
        "unit": unit,
        "coordinate_space": coordinate_space,
    }
    if if_context is not None:
        payload["if_context"] = if_context
    if target_context is not None:
        payload["target_context"] = target_context
    return await _call_bridge("execute_geometry", payload)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["texture_list"]))
async def texture_list(
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
) -> dict[str, Any]:
    """List owner-curated texture assets available for material use.

    Side-effects: None — read-only; inspects state without changing the model, files, or external systems.
    """
    unit = validate_public_unit(unit)
    return await _call_bridge("texture_list", {"unit": unit})


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["material_apply_texture"]))
async def material_apply_texture(
    material: Annotated[str, Field(description="Material name identifier")],
    texture_key: Annotated[str, Field(description="Unique texture asset key identifier")],
    width: Annotated[float, Field(description="Width dimension in specified unit")],
    height: Annotated[float, Field(description="Height dimension in specified unit")],
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
    coordinate_space: Annotated[
        str, Field(description="Coordinate reference frame ('world' or 'local')")
    ] = DEFAULT_COORDINATE_SPACE,
    if_context: Annotated[
        dict[str, str] | None,
        Field(description="Predecessor edit context guard from prior receipt"),
    ] = None,
) -> dict[str, Any]:
    """Apply a registry texture to a material at an explicit real-world size.

    Side-effects: Mutates the active SketchUp model inside one transaction (rollback verified); no file or external side effects.
    """
    unit = validate_public_unit(unit)
    coordinate_space = validate_coordinate_space(coordinate_space)
    payload: dict[str, Any] = {
        "action": "material_apply_texture",
        "params": {
            "material": material,
            "texture_key": texture_key,
            "width": width,
            "height": height,
        },
        "expect": {"active_entity_delta": 0, "material": material},
        "unit": unit,
        "coordinate_space": coordinate_space,
    }
    if if_context is not None:
        payload["if_context"] = if_context
    return await _call_bridge("execute_geometry", payload)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["material_info"]))
async def material_info(
    material: Annotated[str, Field(description="Material name identifier")],
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
) -> dict[str, Any]:
    """Return one material state with texture facts by name.

    Side-effects: None — read-only; inspects state without changing the model, files, or external systems.
    """
    unit = validate_public_unit(unit)
    return await _call_bridge("material_info", {"material": material, "unit": unit})


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["camera_get"]))
async def camera_get(
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
) -> dict[str, Any]:
    """Return the active view camera state in an explicit length unit.

    Side-effects: None — read-only; inspects state without changing the model, files, or external systems.
    """
    unit = validate_public_unit(unit)
    return await _call_bridge("camera_get", {"unit": unit})


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["camera_set"]))
async def camera_set(
    eye: Annotated[list[float], Field(description="[X, Y, Z] camera eye position coordinate")],
    target: Annotated[list[float], Field(description="[X, Y, Z] camera look-at target coordinate")],
    up: Annotated[
        list[float] | None, Field(description="[X, Y, Z] camera up direction vector")
    ] = None,
    fov: Annotated[float | None, Field(description="Camera field of view in degrees")] = None,
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
    coordinate_space: Annotated[
        str, Field(description="Coordinate reference frame ('world' or 'local')")
    ] = DEFAULT_COORDINATE_SPACE,
    if_context: Annotated[
        dict[str, str] | None,
        Field(description="Predecessor edit context guard from prior receipt"),
    ] = None,
    if_match: Annotated[
        str | None, Field(description="Predecessor entity fingerprint guard from prior receipt")
    ] = None,
) -> dict[str, Any]:
    """Set the active view camera with optional stale-view guards.

    Side-effects: Mutates the active SketchUp model inside one transaction (rollback verified); no file or external side effects.
    """
    unit = validate_public_unit(unit)
    coordinate_space = validate_coordinate_space(coordinate_space)
    if up is None or fov is None:
        current = await _call_bridge("camera_get", {"unit": unit})
        if current.get("ok") is False:
            return current
        if up is None:
            up = current.get("camera_up", [0.0, 1.0, 0.0])
        if fov is None:
            fov = current.get("camera_fov", 35.0)
    payload: dict[str, Any] = {
        "action": "camera_set",
        "params": {"eye": eye, "target": target, "up": up, "fov": fov},
        "expect": {"active_entity_delta": 0, "camera_fov": fov},
        "unit": unit,
        "coordinate_space": coordinate_space,
    }
    if if_context is not None:
        payload["if_context"] = if_context
    if if_match is not None:
        payload["if_match"] = if_match
    return await _call_bridge("execute_geometry", payload)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["scene_list"]))
async def scene_list(
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
) -> dict[str, Any]:
    """List model scenes by name.

    Side-effects: None — read-only; inspects state without changing the model, files, or external systems.
    """
    unit = validate_public_unit(unit)
    return await _call_bridge("scene_list", {"unit": unit})


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["scene_create"]))
async def scene_create(
    name: Annotated[str, Field(description="Entity or definition name")],
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
    coordinate_space: Annotated[
        str, Field(description="Coordinate reference frame ('world' or 'local')")
    ] = DEFAULT_COORDINATE_SPACE,
    if_context: Annotated[
        dict[str, str] | None,
        Field(description="Predecessor edit context guard from prior receipt"),
    ] = None,
) -> dict[str, Any]:
    """Create one model scene with an exact name.

    Side-effects: Mutates the active SketchUp model inside one transaction (rollback verified); no file or external side effects.
    """
    unit = validate_public_unit(unit)
    coordinate_space = validate_coordinate_space(coordinate_space)
    payload: dict[str, Any] = {
        "action": "scene_create",
        "params": {"name": name},
        "expect": {"active_entity_delta": 0, "scene_name": name},
        "unit": unit,
        "coordinate_space": coordinate_space,
    }
    if if_context is not None:
        payload["if_context"] = if_context
    return await _call_bridge("execute_geometry", payload)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["model_save"]))
async def model_save() -> dict[str, Any]:
    """Save the active model to its current path.

    Side-effects: Writes the active model to its current file on disk (external side effect); the on-disk file changes; no rollback of the written file.
    """
    return await _call_bridge("model_save", {})


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["model_save_as"]))
async def model_save_as(
    file: Annotated[str, Field(description="Filesystem path to model or export destination")],
    overwrite: Annotated[
        bool, Field(description="Whether to overwrite existing destination file")
    ] = False,
) -> dict[str, Any]:
    """Save the active model under a rooted file name with explicit overwrite.

    Side-effects: Writes the active model to a new file on disk (external side effect); the on-disk file changes; no rollback of the written file.
    """
    return await _call_bridge("model_save_as", {"file": file, "overwrite": overwrite})


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["model_open"]))
async def model_open(
    file: Annotated[str, Field(description="Filesystem path to model or export destination")],
    if_model_guid: Annotated[
        str | None, Field(description="Expected model GUID guard to prevent opening wrong model")
    ] = None,
) -> dict[str, Any]:
    """Open a rooted model file, optionally guarded by the current model GUID.

    Side-effects: Opens a file from disk and replaces the active model (external side effect, destructive); the previously active model is closed; no rollback.
    """
    params: dict[str, Any] = {"file": file}
    if if_model_guid is not None:
        params["if_model_guid"] = if_model_guid
    return await _call_bridge("model_open", params)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["model_export"]))
async def model_export(
    file: Annotated[str, Field(description="Filesystem path to model or export destination")],
    format: Annotated[
        str, Field(description="Export format ('skp', 'dae', 'obj', 'stl', 'png', etc.)")
    ],
    overwrite: Annotated[
        bool, Field(description="Whether to overwrite existing destination file")
    ] = False,
    width: Annotated[int | None, Field(description="Width dimension in specified unit")] = None,
    height: Annotated[int | None, Field(description="Height dimension in specified unit")] = None,
) -> dict[str, Any]:
    """Export the active model to a rooted file in a supported format.

    Side-effects: Writes an export file to disk (external side effect); the model itself is unchanged; no rollback of the written file.
    """
    params: dict[str, Any] = {"file": file, "format": format, "overwrite": overwrite}
    if width is not None:
        params["width"] = width
    if height is not None:
        params["height"] = height
    return await _call_bridge("model_export", params)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["model_list"]))
async def model_list() -> dict[str, Any]:
    """List saved models in the rooted models directory.

    Side-effects: None — read-only; inspects state without changing the model, files, or external systems.
    """
    return await _call_bridge("model_list", {})


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["artifact_seal"]))
async def artifact_seal(
    file: Annotated[str, Field(description="Filesystem path to model or export destination")],
) -> dict[str, Any]:
    """Seal one saved rooted SKP as a content-addressed accepted artifact.

    Side-effects: Writes a content-addressed artifact seal for a saved SKP file (external side effect); the model itself is unchanged.
    """
    return await _call_bridge("artifact_seal", {"file": file})


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["artifact_verify"]))
async def artifact_verify(
    file: Annotated[str, Field(description="Filesystem path to model or export destination")],
    sha256: Annotated[str, Field(description="Expected SHA-256 hash for artifact verification")],
) -> dict[str, Any]:
    """Verify a rooted SKP against an accepted content-addressed artifact seal.

    Side-effects: None — read-only; inspects state without changing the model, files, or external systems.
    """
    return await _call_bridge("artifact_verify", {"file": file, "sha256": sha256})


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["integrity_report"]))
async def integrity_report(
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
) -> dict[str, Any]:
    """Report generic CAD integrity facts without discipline conclusions.

    Side-effects: None — read-only; inspects state without changing the model, files, or external systems.
    """
    unit = validate_public_unit(unit)
    return await _call_bridge("integrity_report", {"unit": unit})


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["repair_reverse_face"]))
async def repair_reverse_face(
    persistent_id: Annotated[
        int, Field(description="Persistent ID (PID) of the entity in the active SketchUp model")
    ],
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
    coordinate_space: Annotated[
        str, Field(description="Coordinate reference frame ('world' or 'local')")
    ] = DEFAULT_COORDINATE_SPACE,
    if_context: Annotated[
        dict[str, str] | None,
        Field(description="Predecessor edit context guard from prior receipt"),
    ] = None,
    if_match: Annotated[
        str | None, Field(description="Predecessor entity fingerprint guard from prior receipt")
    ] = None,
) -> dict[str, Any]:
    """Strictly reverse one face with stale-state guards.

    Side-effects: Mutates the active SketchUp model inside one transaction (rollback verified); no file or external side effects.
    """
    guards = await _strict_object_guards(
        persistent_id,
        unit=unit,
        coordinate_space=coordinate_space,
        if_context=if_context,
        if_match=if_match,
        allowed=("Face",),
        kind="Face repair",
    )
    if guards.get("ok") is False:
        return guards
    return await _call_bridge(
        "execute_geometry",
        {
            "action": "repair_reverse_face",
            "params": {"persistent_id": persistent_id},
            "expect": {"active_entity_delta": 0, "type": "Face"},
            "unit": guards["unit"],
            "coordinate_space": guards["coordinate_space"],
            "if_context": guards["context"],
            "if_match": guards["match"],
        },
    )


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["repair_erase_degenerate"]))
async def repair_erase_degenerate(
    persistent_id: Annotated[
        int, Field(description="Persistent ID (PID) of the entity in the active SketchUp model")
    ],
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
    coordinate_space: Annotated[
        str, Field(description="Coordinate reference frame ('world' or 'local')")
    ] = DEFAULT_COORDINATE_SPACE,
    if_context: Annotated[
        dict[str, str] | None,
        Field(description="Predecessor edit context guard from prior receipt"),
    ] = None,
    if_match: Annotated[
        str | None, Field(description="Predecessor entity fingerprint guard from prior receipt")
    ] = None,
) -> dict[str, Any]:
    """Strictly erase one degenerate edge with stale-state guards.

    Side-effects: Destructive mutation of the active SketchUp model inside one transaction (rollback verified); deleted or altered geometry is recoverable only by undo.
    """
    guards = await _strict_object_guards(
        persistent_id,
        unit=unit,
        coordinate_space=coordinate_space,
        if_context=if_context,
        if_match=if_match,
        allowed=("Edge",),
        kind="Degenerate repair",
    )
    if guards.get("ok") is False:
        return guards
    return await _call_bridge(
        "execute_geometry",
        {
            "action": "repair_erase_degenerate",
            "params": {"persistent_id": persistent_id},
            "expect": {"active_entity_delta": -1, "deleted": True},
            "unit": guards["unit"],
            "coordinate_space": guards["coordinate_space"],
            "if_context": guards["context"],
            "if_match": guards["match"],
        },
    )


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["definition_info"]))
async def definition_info(
    definition_guid: Annotated[str, Field(description="Unique GUID of the component definition")],
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
) -> dict[str, Any]:
    """Return one component definition state by GUID in an explicit public length unit.

    Side-effects: None — read-only; inspects state without changing the model, files, or external systems.
    """
    unit = validate_public_unit(unit)
    return await _call_bridge("definition_info", {"definition_guid": definition_guid, "unit": unit})


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["create_edge"]))
async def create_edge(
    start: Annotated[
        list[float], Field(description="[X, Y, Z] start point coordinates in internal inches")
    ],
    end: Annotated[
        list[float], Field(description="[X, Y, Z] end point coordinates in internal inches")
    ],
) -> dict[str, Any]:
    """Create one edge in the active edit context using internal-inch coordinates.

    Deprecated: no strict replacement exists for a single raw edge; scheduled for removal in 0.2.0.

    Side-effects: Creates one edge in the active model through the legacy compatibility path (internal-inch coordinates, rollback not verified); no file or external side effects.
    """
    return await _call_bridge("create_edge", {"start": start, "end": end})


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["create_face"]))
async def create_face(
    points: Annotated[
        list[list[float]], Field(description="List of [X, Y, Z] coordinates in specified unit")
    ],
) -> dict[str, Any]:
    """Create one face in the active edit context from 3D points.

    Deprecated: use `execute_geometry` action `create_face`.

    Side-effects: Creates one face in the active model through the legacy compatibility path (internal-inch coordinates, rollback not verified); no file or external side effects.
    """
    return await _call_bridge("create_face", {"points": points})


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["create_group"]))
async def create_group(
    persistent_ids: Annotated[list[int], Field(description="List of persistent entity IDs (PIDs)")],
    name: Annotated[str | None, Field(description="Entity or definition name")] = None,
) -> dict[str, Any]:
    """Deprecated compatibility alias for strict group_entities using internal-inch units.

    Side-effects: Mutates the active SketchUp model inside one transaction (rollback verified); no file or external side effects.
    """
    params: dict[str, Any] = {"persistent_ids": persistent_ids}
    if name is not None:
        params["name"] = name
    return await _call_bridge(
        "execute_geometry",
        {
            "action": "group_entities",
            "params": params,
            "expect": {
                "active_entity_delta": 1 - len(persistent_ids),
                "type": "Group",
                "child_persistent_ids": persistent_ids,
            },
            "unit": "in",
            "coordinate_space": DEFAULT_COORDINATE_SPACE,
        },
    )


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["selection_by_ids"]))
async def selection_by_ids(
    persistent_ids: Annotated[list[int], Field(description="List of persistent entity IDs (PIDs)")],
    replace: Annotated[
        bool, Field(description="Whether to replace existing selection (True) or add to it (False)")
    ] = True,
) -> dict[str, Any]:
    """Select bounded active-context entities by persistent ID.

    Deprecated: no replacement; strict tools address entities by persistent ID and do not need a selection. Scheduled for removal in 0.2.0.

    Side-effects: Mutates SketchUp selection state only (legacy compatibility path); the model geometry is unchanged.
    """
    return await _call_bridge(
        "selection_by_ids",
        {"persistent_ids": persistent_ids, "replace": replace},
    )


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["selection_clear"]))
async def selection_clear() -> dict[str, Any]:
    """Clear the active SketchUp selection.

    Deprecated: no replacement; strict tools address entities by persistent ID and do not need a selection. Scheduled for removal in 0.2.0.

    Side-effects: Mutates SketchUp selection state only (legacy compatibility path); the model geometry is unchanged.
    """
    return await _call_bridge("selection_clear")


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["object_delete"]))
async def object_delete(
    persistent_id: Annotated[
        int, Field(description="Persistent ID (PID) of the entity in the active SketchUp model")
    ],
) -> dict[str, Any]:
    """Delete one entity from the active edit context.

    Deprecated: use `delete_entity`.

    Side-effects: Destructive mutation of the active SketchUp model through the legacy compatibility path (rollback not verified); deleted or altered geometry is recoverable only by undo.
    """
    return await _call_bridge("object_delete", {"persistent_id": persistent_id})


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["object_move"]))
async def object_move(
    persistent_id: Annotated[
        int, Field(description="Persistent ID (PID) of the entity in the active SketchUp model")
    ],
    vector: Annotated[
        list[float], Field(description="[X, Y, Z] translation offset vector in specified unit")
    ],
) -> dict[str, Any]:
    """Deprecated alias for strict move_entity using internal inches.

    Side-effects: Mutates the active SketchUp model inside one transaction (rollback verified); no file or external side effects.
    """
    return await _strict_relative_transform(
        persistent_id,
        _translation_matrix(vector),
        unit="in",
        coordinate_space=DEFAULT_COORDINATE_SPACE,
        if_context=None,
        if_match=None,
    )


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["object_rotate"]))
async def object_rotate(
    persistent_id: Annotated[
        int, Field(description="Persistent ID (PID) of the entity in the active SketchUp model")
    ],
    axis_origin: Annotated[
        list[float], Field(description="[X, Y, Z] coordinate of rotation axis origin point")
    ],
    axis: Annotated[
        list[float], Field(description="[X, Y, Z] directional vector defining the rotation axis")
    ],
    degrees: Annotated[float, Field(description="Rotation angle in degrees")],
) -> dict[str, Any]:
    """Deprecated alias for strict rotate_entity using internal inches.

    Side-effects: Mutates the active SketchUp model inside one transaction (rollback verified); no file or external side effects.
    """
    return await _strict_relative_transform(
        persistent_id,
        _rotation_matrix(axis_origin, axis, degrees),
        unit="in",
        coordinate_space=DEFAULT_COORDINATE_SPACE,
        if_context=None,
        if_match=None,
    )


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["object_scale"]))
async def object_scale(
    persistent_id: Annotated[
        int, Field(description="Persistent ID (PID) of the entity in the active SketchUp model")
    ],
    factors: Annotated[list[float], Field(description="[X, Y, Z] scale multipliers")],
    origin: Annotated[
        list[float] | None, Field(description="[X, Y, Z] origin base point in specified unit")
    ] = None,
) -> dict[str, Any]:
    """Deprecated alias for strict scale_entity using internal inches.

    Side-effects: Mutates the active SketchUp model inside one transaction (rollback verified); no file or external side effects.
    """

    def build_delta(state: dict[str, Any]) -> list[float]:
        chosen = origin if origin is not None else state.get("bounds", {}).get("center")
        if not isinstance(chosen, list):
            raise ValueError("scale origin is unavailable")
        return _scale_matrix(chosen, factors)

    return await _strict_relative_transform(
        persistent_id,
        build_delta,
        unit="in",
        coordinate_space=DEFAULT_COORDINATE_SPACE,
        if_context=None,
        if_match=None,
    )


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["push_pull_face"]))
async def push_pull_face(
    persistent_id: Annotated[
        int, Field(description="Persistent ID (PID) of the entity in the active SketchUp model")
    ],
    distance: Annotated[float, Field(description="Push/pull extrusion distance in specified unit")],
) -> dict[str, Any]:
    """Push/pull one active-context face by an internal-inch distance.

    Deprecated: use `execute_geometry` action `push_pull_topology_face` (strict; obtain `topology_closure_fingerprint` from `query_topology` first).

    Side-effects: Destructive mutation of the active SketchUp model through the legacy compatibility path (rollback not verified); deleted or altered geometry is recoverable only by undo.
    """
    return await _call_bridge(
        "push_pull_face",
        {"persistent_id": persistent_id, "distance": distance},
    )


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["component_create_box"]))
async def component_create_box(
    name: Annotated[str, Field(description="Entity or definition name")],
    dimensions: Annotated[
        list[float], Field(description="[X, Y, Z] box dimensions in specified unit")
    ],
    origin: Annotated[
        list[float] | None, Field(description="[X, Y, Z] origin base point in specified unit")
    ] = None,
) -> dict[str, Any]:
    """Create a box component definition and one instance in the active context.

    Deprecated: use `execute_geometry` action `create_box`.

    Side-effects: Creates a box component definition and one instance in the active model through the legacy compatibility path (rollback not verified); no file or external side effects.
    """
    return await _call_bridge(
        "component_create_box",
        {
            "name": name,
            "dimensions": dimensions,
            "origin": origin or [0.0, 0.0, 0.0],
        },
    )


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["tag_create"]))
async def tag_create(
    name: Annotated[str, Field(description="Entity or definition name")],
) -> dict[str, Any]:
    """Create or return one SketchUp tag by name.

    Deprecated: no replacement; strict tools assign existing tags only. Scheduled for removal in 0.2.0.

    Side-effects: Creates (or returns) a SketchUp tag in the active model through the legacy compatibility path (rollback not verified); no file or external side effects.
    """
    return await _call_bridge("tag_create", {"name": name})


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["tag_assign"]))
async def tag_assign(
    persistent_id: Annotated[
        int, Field(description="Persistent ID (PID) of the entity in the active SketchUp model")
    ],
    tag: Annotated[str, Field(description="Tag (layer) name to assign")],
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
    coordinate_space: Annotated[
        str, Field(description="Coordinate reference frame ('world' or 'local')")
    ] = DEFAULT_COORDINATE_SPACE,
    if_context: Annotated[
        dict[str, str] | None,
        Field(description="Predecessor edit context guard from prior receipt"),
    ] = None,
    if_match: Annotated[
        str | None, Field(description="Predecessor entity fingerprint guard from prior receipt")
    ] = None,
) -> dict[str, Any]:
    """Strictly assign one object to an existing tag with stale-write guards.

    Side-effects: Mutates the active SketchUp model inside one transaction (rollback verified); no file or external side effects.
    """
    guards = await _strict_object_guards(
        persistent_id,
        unit=unit,
        coordinate_space=coordinate_space,
        if_context=if_context,
        if_match=if_match,
        kind="Tag assignment",
    )
    if guards.get("ok") is False:
        return guards
    return await _call_bridge(
        "execute_geometry",
        {
            "action": "tag_assign",
            "params": {"persistent_id": persistent_id, "tag": tag},
            "expect": {"active_entity_delta": 0, "type": guards["type"], "tag": tag},
            "unit": guards["unit"],
            "coordinate_space": guards["coordinate_space"],
            "if_context": guards["context"],
            "if_match": guards["match"],
        },
    )


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["material_create"]))
async def material_create(
    name: Annotated[str, Field(description="Entity or definition name")],
    color: Annotated[
        list[int] | None, Field(description="RGB color values [0-255, 0-255, 0-255]")
    ] = None,
) -> dict[str, Any]:
    """Create or update one SketchUp material with an optional RGB color.

    Deprecated: no replacement; strict tools assign existing materials only. Scheduled for removal in 0.2.0.

    Side-effects: Creates or updates a SketchUp material in the active model through the legacy compatibility path (rollback not verified); no file or external side effects.
    """
    params: dict[str, Any] = {"name": name}
    if color is not None:
        params["color"] = color
    return await _call_bridge("material_create", params)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=_READ_ONLY_BY_TOOL["material_assign"]))
async def material_assign(
    persistent_id: Annotated[
        int, Field(description="Persistent ID (PID) of the entity in the active SketchUp model")
    ],
    material: Annotated[str, Field(description="Material name identifier")],
    side: Annotated[
        str, Field(description="Face side to assign material: 'front', 'back', or 'both'")
    ] = "both",
    unit: Annotated[
        str, Field(description="Length measurement unit ('mm', 'cm', 'm', 'in', 'ft')")
    ] = DEFAULT_PUBLIC_UNIT,
    coordinate_space: Annotated[
        str, Field(description="Coordinate reference frame ('world' or 'local')")
    ] = DEFAULT_COORDINATE_SPACE,
    if_context: Annotated[
        dict[str, str] | None,
        Field(description="Predecessor edit context guard from prior receipt"),
    ] = None,
    if_match: Annotated[
        str | None, Field(description="Predecessor entity fingerprint guard from prior receipt")
    ] = None,
) -> dict[str, Any]:
    """Strictly assign an existing material; faces support front/back/both side semantics.

    Side-effects: Mutates the active SketchUp model inside one transaction (rollback verified); no file or external side effects.
    """
    guards = await _strict_object_guards(
        persistent_id,
        unit=unit,
        coordinate_space=coordinate_space,
        if_context=if_context,
        if_match=if_match,
        allowed=("Group", "ComponentInstance", "Face"),
        kind="Material assignment",
    )
    if guards.get("ok") is False:
        return guards
    return await _call_bridge(
        "execute_geometry",
        {
            "action": "material_assign",
            "params": {"persistent_id": persistent_id, "material": material, "side": side},
            "expect": {"active_entity_delta": 0, "type": guards["type"], "material": material},
            "unit": guards["unit"],
            "coordinate_space": guards["coordinate_space"],
            "if_context": guards["context"],
            "if_match": guards["match"],
        },
    )


class BearerAuthMiddleware:
    """Small ASGI bearer gate for deployments that expose MCP beyond loopback."""

    def __init__(self, app: Callable[..., Awaitable[Any]], token: str) -> None:
        self._app = app
        self._token = token

    async def __call__(
        self,
        scope: dict[str, Any],
        receive: Callable[..., Awaitable[Any]],
        send: Callable[..., Awaitable[Any]],
    ) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        supplied = self._bearer_token(scope.get("headers", []))
        if supplied is None or not hmac.compare_digest(supplied, self._token):
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"www-authenticate", b"Bearer"),
                    ],
                }
            )
            await send(
                {
                    "type": "http.response.body",
                    "body": b'{"error":"unauthorized"}',
                }
            )
            return
        await self._app(scope, receive, send)

    @staticmethod
    def _bearer_token(headers: list[tuple[bytes, bytes]]) -> str | None:
        for raw_name, raw_value in headers:
            if raw_name.lower() != b"authorization":
                continue
            try:
                value = raw_value.decode("ascii")
            except UnicodeDecodeError:
                return None
            scheme, separator, credential = value.partition(" ")
            if separator and scheme.lower() == "bearer" and credential:
                return credential
            return None
        return None


def _csv_env(
    name: Annotated[str, Field(description="Entity or definition name")],
) -> list[str]:
    value = os.environ.get(name, "")
    return [item.strip() for item in value.split(",") if item.strip()]


def create_app() -> Any:
    """Create the ASGI app with fail-closed network exposure controls."""
    host = os.environ.get("CDT_SKETCHUP_MCP_HOST", DEFAULT_MCP_HOST).strip()
    token = os.environ.get("CDT_SKETCHUP_MCP_TOKEN", "")
    allowed_hosts = _csv_env("CDT_SKETCHUP_ALLOWED_HOSTS")
    allowed_origins = _csv_env("CDT_SKETCHUP_ALLOWED_ORIGINS")

    security: TransportSecuritySettings | None = None
    if token and len(token) < 32:
        raise RuntimeError("CDT_SKETCHUP_MCP_TOKEN must be at least 32 characters")
    if host not in LOOPBACK_HOSTS:
        if len(token) < 32:
            raise RuntimeError(
                "CDT_SKETCHUP_MCP_TOKEN (>=32 chars) is required for non-loopback bind"
            )
        if not allowed_hosts:
            raise RuntimeError("CDT_SKETCHUP_ALLOWED_HOSTS is required for non-loopback bind")
        security = TransportSecuritySettings(
            allowed_hosts=allowed_hosts,
            allowed_origins=allowed_origins,
        )

    app = mcp.streamable_http_app(
        host=host,
        json_response=True,
        transport_security=security,
    )
    if token:
        app = BearerAuthMiddleware(app, token)
    return app


def _parse_main_args(argv: list[str] | None) -> argparse.Namespace:
    """Parse provider entrypoint arguments.

    Precedence: CLI argument > environment variable > built-in default.
    ``--transport http`` is accepted as an alias for ``streamable-http``
    because the shipped start scripts pass ``http``.
    """
    default_host = os.environ.get("CDT_SKETCHUP_MCP_HOST", DEFAULT_MCP_HOST).strip()
    try:
        default_port = int(os.environ.get("CDT_SKETCHUP_MCP_PORT", str(DEFAULT_MCP_PORT)))
    except ValueError as exc:
        raise RuntimeError("CDT_SKETCHUP_MCP_PORT must be an integer") from exc
    default_transport = os.environ.get("CDT_SKETCHUP_MCP_TRANSPORT", "streamable-http").strip()
    parser = argparse.ArgumentParser(
        prog="cdt_sketchup.server",
        description="Run the local Streamable HTTP provider.",
    )
    parser.add_argument(
        "--transport",
        default=default_transport,
        help="stdio, http or streamable-http (default: CDT_SKETCHUP_MCP_TRANSPORT or streamable-http)",
    )
    parser.add_argument(
        "--host",
        default=default_host,
        help="bind host (default: CDT_SKETCHUP_MCP_HOST or 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=default_port,
        help="bind port (default: CDT_SKETCHUP_MCP_PORT or 8765)",
    )
    args = parser.parse_args(argv)
    transport = args.transport.strip().lower()
    if transport == "http":
        transport = "streamable-http"
    if transport not in ("stdio", "streamable-http"):
        raise ValueError("CDT_SKETCHUP_MCP_TRANSPORT must be stdio or streamable-http")
    if not (1 <= args.port <= 65535):
        raise RuntimeError("CDT_SKETCHUP_MCP_PORT must be 1..65535")
    args.transport = transport
    return args


def main(argv: list[str] | None = None) -> None:
    """Run the local Streamable HTTP provider."""
    import uvicorn

    args = _parse_main_args(argv)
    host = args.host.strip()
    port = args.port
    transport = args.transport

    level_name = os.environ.get("CDT_SKETCHUP_LOG_LEVEL", "INFO").strip().upper()
    logging.basicConfig(
        level=getattr(logging, level_name, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logger.info("starting provider transport=%s host=%s port=%s", transport, host, port)

    from .runtime_config import configured_runtime

    runtime = configured_runtime()
    if runtime is not None:
        set_runtime(runtime)
    try:
        if transport == "stdio":
            mcp.run(transport="stdio")
        elif transport == "streamable-http":
            uvicorn.run(create_app(), host=host, port=port, log_level="info")
        else:  # pragma: no cover - guarded by _parse_main_args
            raise ValueError("CDT_SKETCHUP_MCP_TRANSPORT must be stdio or streamable-http")
    finally:
        if runtime is not None:
            import asyncio

            asyncio.run(runtime.close())


if __name__ == "__main__":
    main()
