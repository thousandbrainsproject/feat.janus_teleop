# Copyright 2026 Thousand Brains Project
#
# Copyright may exist in Contributors' modifications
# and/or contributions to the work.
#
# Use of this source code is governed by the MIT
# license that can be found in the LICENSE file or at
# https://opensource.org/licenses/MIT.
"""Install split-animation callbacks on Monty graph memories from Teleop.

Monty does not know about Teleop, so the split-animation hook lives here:
`install_split_animation_callback` wraps `_split_graph` on a specific
`EvidenceGraphMemory` instance and invokes the callback with the source
graph's point cloud, the node subsets that formed each component, and the
committed component models once a split commits. If a Monty build ships a
native `set_split_animation_callback` setter, that is preferred over
wrapping.

The callback is visualization-only: any exception it (or the payload
capture) raises is logged and never prevents the memory split.
"""

from __future__ import annotations

import logging
from typing import Any, Callable

import numpy as np

logger = logging.getLogger(__name__)

_ORIGINAL_ATTR = "_teleop_original_split_graph"
_CALLBACK_ATTR = "_teleop_split_animation_callback"

SplitAnimationCallback = Callable[..., None]


def install_split_animation_callback(
    memory: Any,
    callback: SplitAnimationCallback,
) -> bool:
    """Attach `callback` to `memory`, wrapping `_split_graph` if needed.

    Returns:
        Whether the callback was installed. Monty builds without model
        splitting (no `_split_graph`) are left untouched.
    """
    setter = getattr(memory, "set_split_animation_callback", None)
    if callable(setter):
        setter(callback)
        return True

    required = (
        "_split_graph",
        "get_locations_in_graph",
        "get_features_by_name",
        "models_in_memory",
    )
    if not all(hasattr(memory, name) for name in required):
        return False

    if not hasattr(memory, _ORIGINAL_ATTR):
        setattr(memory, _ORIGINAL_ATTR, memory._split_graph)
        # Shadow the class method with an instance-level wrapper.
        memory._split_graph = _make_split_graph_wrapper(memory)
    setattr(memory, _CALLBACK_ATTR, callback)
    return True


def remove_split_animation_callback(memory: Any) -> None:
    """Detach a callback previously installed on `memory`."""
    setter = getattr(memory, "set_split_animation_callback", None)
    if callable(setter):
        setter(None)
        return

    if hasattr(memory, _ORIGINAL_ATTR):
        memory.__dict__.pop("_split_graph", None)
        delattr(memory, _ORIGINAL_ATTR)
    if hasattr(memory, _CALLBACK_ATTR):
        delattr(memory, _CALLBACK_ATTR)


def _make_split_graph_wrapper(memory: Any) -> Callable[..., bool]:
    original = getattr(memory, _ORIGINAL_ATTR)

    def _split_graph_with_animation(
        graph_id: str,
        node_ids_per_channel: dict[str, list[np.ndarray]],
        new_graph_ids: list[str],
    ) -> bool:
        try:
            captured = _capture_pre_split(
                memory,
                graph_id,
                node_ids_per_channel,
                new_graph_ids,
            )
        except Exception:
            logger.exception(
                "Split-animation pre-capture failed; "
                "continuing with graph split."
            )
            captured = {}

        split = original(
            graph_id=graph_id,
            node_ids_per_channel=node_ids_per_channel,
            new_graph_ids=new_graph_ids,
        )

        callback = getattr(memory, _CALLBACK_ATTR, None)
        if split and captured and callback is not None:
            try:
                channels = _finalize_channels(memory, captured, new_graph_ids)
                if channels:
                    callback(
                        memory=memory,
                        graph_id=graph_id,
                        new_graph_ids=tuple(new_graph_ids),
                        channels=channels,
                    )
            except Exception:
                logger.exception(
                    "Split-animation callback failed; "
                    "graph split already committed."
                )
        return split

    return _split_graph_with_animation


def _capture_pre_split(
    memory: Any,
    graph_id: str,
    node_ids_per_channel: dict[str, list[np.ndarray]],
    new_graph_ids: list[str],
) -> dict[str, dict[str, Any]]:
    """Capture per-channel animation inputs before the source graph vanishes."""
    captured: dict[str, dict[str, Any]] = {}
    for channel, component_node_ids in node_ids_per_channel.items():
        if len(component_node_ids) != len(new_graph_ids):
            logger.warning(
                "Cannot associate split-animation node subsets with new graph "
                "IDs: %s subsets for %s new graphs.",
                len(component_node_ids),
                len(new_graph_ids),
            )
            continue

        features = memory.get_features_by_name(graph_id, channel)
        captured[channel] = {
            "source_points": np.asarray(
                memory.get_locations_in_graph(graph_id, channel),
                dtype=float,
            ).copy(),
            "source_hsv": (
                np.asarray(features["hsv"], dtype=float).copy()
                if "hsv" in features
                else None
            ),
            "component_node_ids": [
                np.asarray(node_ids, dtype=int).copy()
                for node_ids in component_node_ids
            ],
        }
    return captured


def _finalize_channels(
    memory: Any,
    captured: dict[str, dict[str, Any]],
    new_graph_ids: list[str],
) -> dict[str, dict[str, Any]]:
    """Add each committed component model's points and colors per channel."""
    channels: dict[str, dict[str, Any]] = {}
    for channel, event in captured.items():
        components: dict[str, dict[str, Any]] = {}
        for index, new_graph_id in enumerate(new_graph_ids):
            model = memory.models_in_memory.get(new_graph_id, {}).get(channel)
            if model is None:
                continue
            components[new_graph_id] = {
                "node_ids": event["component_node_ids"][index],
                "points": np.asarray(model.pos, dtype=float).copy(),
                "hsv": (
                    np.asarray(
                        model.get_values_for_feature("hsv"),
                        dtype=float,
                    ).copy()
                    if "hsv" in model.feature_mapping
                    else None
                ),
            }
        if components:
            channels[channel] = {**event, "components": components}
    return channels
