# Copyright 2026 Thousand Brains Project
#
# Copyright may exist in Contributors' modifications
# and/or contributions to the work.
#
# Use of this source code is governed by the MIT
# license that can be found in the LICENSE file or at
# https://opensource.org/licenses/MIT.
import numpy as np
import pytest
from scipy.spatial.transform import Rotation
from tbp.monty.frameworks.models.evidence_matching.graph_memory import (
    EvidenceGraphMemory,
)
from tbp.monty.frameworks.models.object_model import GridObjectModel

from tbp.teleop.merge_hooks import (
    install_merge_animation_callback,
    remove_merge_animation_callback,
)

CHANNEL = "patch"


def _make_model(object_id: str, offset: float) -> GridObjectModel:
    rng = np.random.default_rng(seed=int(offset * 10) + 3)
    locations = rng.uniform(-0.02, 0.02, size=(20, 3)) + offset
    features = {
        "hsv": rng.uniform(0, 1, size=(20, 3)),
        "pose_vectors": np.tile(np.eye(3).reshape(1, 9), (20, 1)),
        "pose_fully_defined": np.ones((20, 1)),
    }
    model = GridObjectModel(
        object_id=object_id,
        max_nodes=50,
        max_size=0.2,
        num_voxels_per_dim=20,
    )
    model.build_model(locations=locations, features=features)
    return model


@pytest.fixture
def memory() -> EvidenceGraphMemory:
    memory = EvidenceGraphMemory(
        max_nodes_per_graph=50,
        max_graph_size=0.2,
        num_model_voxels_per_dim=20,
    )
    memory.models_in_memory["obj_a"] = {CHANNEL: _make_model("obj_a", 0.0)}
    memory.models_in_memory["obj_b"] = {CHANNEL: _make_model("obj_b", 0.01)}
    return memory


def _merge(memory: EvidenceGraphMemory) -> bool:
    merge_data = {
        CHANNEL: [
            (
                np.asarray(memory.get_locations_in_graph("obj_b", CHANNEL)),
                memory.get_features_by_name("obj_b", CHANNEL),
                Rotation.identity(),
                np.zeros(3),
            )
        ]
    }
    return memory._merge_graphs(
        first_graph_id="obj_a",
        merge_data=merge_data,
        new_graph_id="obj_a_obj_b",
        old_graph_ids=["obj_a", "obj_b"],
        location_rel_model=np.zeros(3),
    )


def test_wrapper_invokes_callback_with_animation_payload(memory) -> None:
    events = []
    assert install_merge_animation_callback(memory, lambda **kw: events.append(kw))

    assert _merge(memory)

    assert memory.get_memory_ids() == ["obj_a_obj_b"]
    assert len(events) == 1
    event = events[0]
    assert event["memory"] is memory
    assert event["first_graph_id"] == "obj_a"
    assert event["new_graph_id"] == "obj_a_obj_b"
    assert event["old_graph_ids"] == ("obj_a", "obj_b")

    channel = event["channels"][CHANNEL]
    assert channel["target_points"].shape[1] == 3
    assert channel["target_hsv"].shape == (channel["target_points"].shape[0], 3)
    assert channel["merged_points"].shape[1] == 3
    assert channel["merged_hsv"].shape == (channel["merged_points"].shape[0], 3)

    (entry,) = channel["entries"]
    assert entry["source_graph_id"] == "obj_b"
    assert entry["locations"].shape[1] == 3
    assert "hsv" in entry["features"]


def test_callback_error_does_not_block_merge(memory) -> None:
    def broken(**_kwargs) -> None:
        raise RuntimeError("boom")

    install_merge_animation_callback(memory, broken)

    assert _merge(memory)
    assert memory.get_memory_ids() == ["obj_a_obj_b"]


def test_remove_restores_original_merge(memory) -> None:
    events = []
    install_merge_animation_callback(memory, lambda **kw: events.append(kw))
    remove_merge_animation_callback(memory)

    assert "_merge_graphs" not in memory.__dict__
    assert _merge(memory)
    assert events == []


def test_native_setter_preferred() -> None:
    class NativeMemory:
        def __init__(self) -> None:
            self.callback = "unset"

        def set_merge_animation_callback(self, callback) -> None:
            self.callback = callback

    native = NativeMemory()
    sentinel = object()
    assert install_merge_animation_callback(native, sentinel)
    assert native.callback is sentinel
    remove_merge_animation_callback(native)
    assert native.callback is None


def test_incompatible_memory_not_wrapped() -> None:
    class Bare:
        pass

    assert not install_merge_animation_callback(Bare(), lambda **kw: None)
