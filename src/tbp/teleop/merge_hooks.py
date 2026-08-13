# Copyright 2026 Thousand Brains Project
#
# Copyright may exist in Contributors' modifications
# and/or contributions to the work.
#
# Use of this source code is governed by the MIT
# license that can be found in the LICENSE file or at
# https://opensource.org/licenses/MIT.
"""Install merge-animation callbacks on Monty graph memories from Teleop.

Monty does not know about Teleop, so the merge-animation hook lives here:
`install_merge_animation_callback` wraps `_merge_graphs` on a specific
`EvidenceGraphMemory` instance and invokes the callback with the exact
reference-frame transform inputs and the final merged point cloud once a
merge commits. If a Monty build ships a native
`set_merge_animation_callback` setter, that is preferred over wrapping.

The callback is visualization-only: any exception it (or the payload
capture) raises is logged and never prevents the memory merge.
"""

from __future__ import annotations

import copy
import logging
from typing import Any, Callable

import numpy as np

logger = logging.getLogger(__name__)

_ORIGINAL_ATTR = "_teleop_original_merge_graphs"
_CALLBACK_ATTR = "_teleop_merge_animation_callback"

MergeAnimationCallback = Callable[..., None]


def install_merge_animation_callback(
    memory: Any,
    callback: MergeAnimationCallback,
) -> bool:
    """Attach `callback` to `memory`, wrapping `_merge_graphs` if needed.

    Returns:
        Whether the callback was installed.
    """
    setter = getattr(memory, "set_merge_animation_callback", None)
    if callable(setter):
        setter(callback)
        return True

    required = (
        "_merge_graphs",
        "get_locations_in_graph",
        "get_features_by_name",
        "models_in_memory",
    )
    if not all(hasattr(memory, name) for name in required):
        return False

    if not hasattr(memory, _ORIGINAL_ATTR):
        setattr(memory, _ORIGINAL_ATTR, memory._merge_graphs)
        # Shadow the class method with an instance-level wrapper.
        memory._merge_graphs = _make_merge_graphs_wrapper(memory)
    setattr(memory, _CALLBACK_ATTR, callback)
    return True


def remove_merge_animation_callback(memory: Any) -> None:
    """Detach a callback previously installed on `memory`."""
    setter = getattr(memory, "set_merge_animation_callback", None)
    if callable(setter):
        setter(None)
        return

    if hasattr(memory, _ORIGINAL_ATTR):
        memory.__dict__.pop("_merge_graphs", None)
        delattr(memory, _ORIGINAL_ATTR)
    if hasattr(memory, _CALLBACK_ATTR):
        delattr(memory, _CALLBACK_ATTR)


def _make_merge_graphs_wrapper(memory: Any) -> Callable[..., bool]:
    original = getattr(memory, _ORIGINAL_ATTR)

    def _merge_graphs_with_animation(
        first_graph_id: str,
        merge_data: dict[str, list[tuple]],
        new_graph_id: str,
        old_graph_ids: list[str],
        location_rel_model: np.ndarray,
    ) -> bool:
        try:
            captured = _capture_pre_merge(
                memory,
                first_graph_id,
                merge_data,
                old_graph_ids,
            )
        except Exception:
            logger.exception(
                "Merge-animation pre-capture failed; "
                "continuing with graph merge."
            )
            captured = {}

        merged = original(
            first_graph_id=first_graph_id,
            merge_data=merge_data,
            new_graph_id=new_graph_id,
            old_graph_ids=old_graph_ids,
            location_rel_model=location_rel_model,
        )

        callback = getattr(memory, _CALLBACK_ATTR, None)
        if merged and captured and callback is not None:
            try:
                channels = _finalize_channels(memory, captured, new_graph_id)
                if channels:
                    callback(
                        memory=memory,
                        first_graph_id=first_graph_id,
                        new_graph_id=new_graph_id,
                        old_graph_ids=tuple(old_graph_ids),
                        location_rel_model=np.asarray(
                            location_rel_model,
                            dtype=float,
                        ).copy(),
                        channels=channels,
                    )
            except Exception:
                logger.exception(
                    "Merge-animation callback failed; "
                    "graph merge already committed."
                )
        return merged

    return _merge_graphs_with_animation


def _capture_pre_merge(
    memory: Any,
    first_graph_id: str,
    merge_data: dict[str, list[tuple]],
    old_graph_ids: list[str],
) -> dict[str, dict[str, Any]]:
    """Capture per-channel animation inputs before the source graphs vanish."""
    source_graph_ids = [
        graph_id
        for graph_id in old_graph_ids
        if graph_id != first_graph_id
    ]

    captured: dict[str, dict[str, Any]] = {}
    for channel, entries in merge_data.items():
        if len(entries) != len(source_graph_ids):
            logger.warning(
                "Cannot associate merge-animation entries with source graph "
                "IDs: %s entries for %s source graphs.",
                len(entries),
                len(source_graph_ids),
            )
            continue

        first_features = memory.get_features_by_name(first_graph_id, channel)
        animation_entries = []
        for entry_index, (
            other_locations,
            other_features,
            object_rotation,
            object_location_rel_body,
        ) in enumerate(entries):
            animation_entries.append(
                {
                    "source_graph_id": source_graph_ids[entry_index],
                    "locations": np.asarray(
                        other_locations,
                        dtype=float,
                    ).copy(),
                    "features": copy.deepcopy(other_features),
                    "object_rotation": copy.deepcopy(object_rotation),
                    "object_location_rel_body": np.asarray(
                        object_location_rel_body,
                        dtype=float,
                    ).copy(),
                }
            )

        captured[channel] = {
            "target_points": np.asarray(
                memory.get_locations_in_graph(first_graph_id, channel),
                dtype=float,
            ).copy(),
            "target_hsv": (
                np.asarray(first_features["hsv"], dtype=float).copy()
                if "hsv" in first_features
                else None
            ),
            "entries": animation_entries,
        }
    return captured


def _finalize_channels(
    memory: Any,
    captured: dict[str, dict[str, Any]],
    new_graph_id: str,
) -> dict[str, dict[str, Any]]:
    """Add the committed merged model's points and colors to each channel."""
    merged_models = memory.models_in_memory.get(new_graph_id, {})

    channels: dict[str, dict[str, Any]] = {}
    for channel, event in captured.items():
        model = merged_models.get(channel)
        if model is None:
            continue
        channels[channel] = {
            **event,
            "merged_points": np.asarray(model.pos, dtype=float).copy(),
            "merged_hsv": (
                np.asarray(
                    model.get_values_for_feature("hsv"),
                    dtype=float,
                ).copy()
                if "hsv" in model.feature_mapping
                else None
            ),
        }
    return channels
