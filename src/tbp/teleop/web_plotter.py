# Copyright 2026 Thousand Brains Project
#
# Copyright may exist in Contributors' modifications
# and/or contributions to the work.
#
# Use of this source code is governed by the MIT
# license that can be found in the LICENSE file or at
# https://opensource.org/licenses/MIT.
"""Browser-based live visualization and teleoperation for Monty experiments."""

from __future__ import annotations

import copy
import logging
import time
import webbrowser
from typing import TYPE_CHECKING, Any

import numpy as np

from tbp.monty.frameworks.actions.actions import SetAgentPose
from tbp.monty.frameworks.experiments.mode import ExperimentMode
from tbp.monty.frameworks.models.no_reset_evidence_matching import (
    MontyForNoResetEvidenceGraphMatching,
)
from tbp.monty.frameworks.utils.spatial_arithmetics import (
    apply_rf_transform_to_points,
)

from tbp.teleop.merge_hooks import (
    install_merge_animation_callback,
    remove_merge_animation_callback,
)
from tbp.teleop.policies import HEADINGS, interactive_policy_for
from tbp.teleop.split_hooks import (
    install_split_animation_callback,
    remove_split_animation_callback,
)
from tbp.teleop.web.server import CommandBridge, WebServer
from tbp.teleop.web.snapshot import (
    SnapshotBuilder,
    SnapshotHistory,
    WebChannelView,
    _hsv_to_rgb,
    _rgb_css,
)

if TYPE_CHECKING:
    from tbp.monty.context import RuntimeContext
    from tbp.monty.frameworks.actions.actions import Action
    from tbp.monty.frameworks.models.abstract_monty_classes import (
        LearningModule,
        Monty,
        Observations,
    )
    from tbp.monty.frameworks.utils.spatial_arithmetics import (
        apply_rf_transform_to_points,
    )
    from tbp.teleop.policies import InteractivePolicy


logger = logging.getLogger(__name__)

END_EPISODE = "End episode"
JUMP = "jump"


class WebPlotter:
    """Plotter implementation that moves presentation into a local browser UI.

    The class intentionally preserves the existing Plotter lifecycle. ``update`` never
    blocks for an action; interactive blocking remains exclusively in
    ``override_action``. Network callbacks never touch Monty state directly.
    """

    def __init__(
        self,
        interactive: bool = False,
        min_delay: float = 0.001,
        max_delay: float = 2.0,
        initial_speed: float = 1.0,
        host: str = "127.0.0.1",
        port: int = 0,
        open_browser: bool = True,
        ready_timeout: float = 60.0,
        forked: bool = False,
    ) -> None:
        """Configure web presentation and control behavior.

        Args:
            interactive: Whether choice points should wait for browser input.
            min_delay: Monitor delay at maximum speed.
            max_delay: Monitor delay at the slow end of the speed control.
            initial_speed: Starting value of the monitor speed control, in
                ``[0, 1]``. Defines the browser speed slider's initial position
                (1 = full speed, 0 = start paused).
            host: Interface on which the local web server listens.
            port: TCP port, or ``0`` to reserve an ephemeral port.
            open_browser: Whether initialization opens the UI in a browser tab.
            ready_timeout: Maximum seconds the experiment waits, before its
                first step continues, for a browser to render the first frame.
                The wait applies in monitor mode as well as interactive mode so
                slow-loading browsers do not miss the start of the experiment.
        """
        self.interactive = interactive
        self.min_delay = min_delay
        self.max_delay = max_delay
        self.initial_speed = initial_speed
        self.host = host
        self.port = port
        self.open_browser = open_browser
        self.ready_timeout = ready_timeout
        self.forked = forked

        self.model: Monty | None = None
        self._channel_view: WebChannelView | None = None
        self._history = SnapshotHistory()
        self._builder: SnapshotBuilder | None = None
        self._policy: InteractivePolicy | None = None
        self._bridge = CommandBridge(initial_speed=initial_speed)
        self._server: WebServer | None = None
        self._ui_ready = False
        self._last_observations: Observations | None = None
        self._last_step: int | None = None
        self._supervised_lm_ids: list[str] = []
        self._request_serial = 0
        self._active_request_id: str | None = None
        self._merge_hook_memories: list[Any] = []
        self._split_hook_memories: list[Any] = []
        self._proposed: list[Action] | None = None
        self._pending_jump_return: np.ndarray | None = None
        self._jump_feedback: str | None = None

    @property
    def url(self) -> str | None:
        """Return the local UI URL once initialized."""
        return self._server.url if self._server is not None else None

    def initialize(self, model: Monty, supervised_lm_ids: list[str]) -> None:
        """Bind live Monty state and start the browser transport."""
        self._remove_merge_animation_hooks()
        self.model = model
        self._bridge.reset()
        self._channel_view = WebChannelView(model)
        self._history = SnapshotHistory()
        self._builder = SnapshotBuilder(model, self._channel_view, self._history)
        self._policy = interactive_policy_for(model) if self.interactive else None
        self._last_observations = None
        self._last_step = None
        self._supervised_lm_ids = supervised_lm_ids
        self._proposed = None
        self._pending_jump_return = None
        self._jump_feedback = None
        if self._server is None:
            self._server = WebServer(self._bridge, host=self.host, port=self.port)
            self._server.start()
            if self.open_browser:
                webbrowser.open(self._server.url, new=2)
    
        self._install_merge_animation_hooks()

    def update(
        self,
        observations: Observations,
        step: int,
        proposed: list[Action] | None = None,
    ) -> None:
        """Publish one frame and apply monitor pacing without action blocking.

        Args:
            observations: The observations from the most recent step.
            step: The index of the current step within the episode.
            proposed: The actions the model computed for the next step. Used to mark
                a proposed jump's target in the hypothesis view and to notice the
                undo of a jump that missed the object.
        """
        model = self._model()
        self._server_or_raise()
        self._resolve_pending_jump(proposed)
        self._proposed = proposed
        self._apply_queued_navigation()
        previous_step = self._last_step
        self._last_observations = observations
        self._last_step = step
        if self._is_continual(model):
            history_step = model.total_steps
        else:
            if previous_step is None or step <= previous_step:
                self._history.clear()
            history_step = step
        self._history.accumulate(model.learning_modules, history_step)
        self._publish_frame()
        self._wait_for_ui_ready()
        if not self.interactive:
            self._monitor_pause()

    def _resolve_pending_jump(self, proposed: list[Action] | None) -> None:
        """Judge the outcome of the previous step's accepted jump, if any.

        A jump that misses the object (or lands inside it) is undone by the motor
        policy: the step after the jump it proposes a `SetAgentPose` teleport back
        to the recorded pre-jump position. Spotting that undo here sets the subtle
        feedback note the browser shows near the controls; any other proposal
        means the jump landed on the object and no note is shown.

        Args:
            proposed: The actions the model computed for the next step.
        """
        if self._pending_jump_return is None:
            return
        return_position, self._pending_jump_return = self._pending_jump_return, None
        undone = (
            bool(proposed)
            and isinstance(proposed[0], SetAgentPose)
            and np.allclose(
                np.asarray(proposed[0].location, dtype=float), return_position
            )
        )
        if undone:
            self._jump_feedback = (
                "Jump missed the object — returning to the previous position"
            )

    def _install_merge_animation_hooks(self) -> None:
        """Attach merge and split telemetry to compatible graph memories."""
        self._merge_hook_memories = []
        self._split_hook_memories = []

        for lm in self._model().learning_modules:
            memory = getattr(lm, "graph_memory", None)

            if memory is None:
                continue

            if install_merge_animation_callback(
                memory,
                self._animate_graph_merge,
            ):
                self._merge_hook_memories.append(memory)

            if install_split_animation_callback(
                memory,
                self._animate_graph_split,
            ):
                self._split_hook_memories.append(memory)

    def _remove_merge_animation_hooks(self) -> None:
        """Detach merge and split callbacks installed by this plotter."""
        for memory in self._merge_hook_memories:
            remove_merge_animation_callback(memory)

        self._merge_hook_memories = []

        for memory in self._split_hook_memories:
            remove_split_animation_callback(memory)

        self._split_hook_memories = []

    @staticmethod
    def _memory_display_points(
        points: np.ndarray,
        is_3d: bool,
    ) -> list[list[float]]:
        """Convert Monty coordinates to the Memory thumbnail display convention."""
        points = np.asarray(points, dtype=float)

        if points.ndim != 2:
            return []

        if is_3d and points.shape[1] >= 3:
            # Match MemoryPanel / MontyPanel: Y, X, Z.
            return points[:, [1, 0, 2]].tolist()

        return points[:, :2].tolist()

    def _animate_graph_merge(
        self,
        *,
        memory: Any,
        first_graph_id: str,
        new_graph_id: str,
        old_graph_ids: tuple[str, ...],
        location_rel_model: np.ndarray,
        channels: dict[str, Any],
    ) -> None:
        """Stream the same RF-transform merge animation as LivePlotter."""
        del old_graph_ids

        if self._channel_view is None or self._server is None or not channels:
            return

        # Just like the Matplotlib version, only animate merges belonging
        # to the LM currently selected in Teleop.
        selected_memory = getattr(
            self._channel_view.lm,
            "graph_memory",
            None,
        )

        if memory is not selected_memory:
            return

        # Prefer the selected input channel. If the merged graph does not
        # contain it, use the first channel represented by the merge event.
        channel = self._channel_view.channel

        if channel not in channels:
            channel = next(iter(channels))

        event = channels[channel]

        target_points = np.asarray(
            event["target_points"],
            dtype=float,
        )

        merged_points = np.asarray(
            event["merged_points"],
            dtype=float,
        )

        location_rel_model = np.asarray(
            location_rel_model,
            dtype=float,
        )

        is_3d = (
            target_points.ndim == 2
            and target_points.shape[1] >= 3
            and not np.allclose(target_points[:, 2], 0.0)
        )

        # ------------------------------------------------------------
        # Prepare every source graph and calculate its EXACT final RF
        # transform using the same function Monty uses for the real merge.
        # ------------------------------------------------------------
        prepared: list[dict[str, Any]] = []

        bounds_parts = [
            target_points,
            merged_points,
        ]

        for entry in event["entries"]:
            locations = np.asarray(
                entry["locations"],
                dtype=float,
            )

            features = copy.deepcopy(entry["features"])

            object_location_rel_body = np.asarray(
                entry["object_location_rel_body"],
                dtype=float,
            )

            object_rotation = entry["object_rotation"]

            final_locations, _final_features = apply_rf_transform_to_points(
                locations=locations.copy(),
                features=copy.deepcopy(features),
                location_rel_model=location_rel_model.copy(),
                object_location_rel_body=object_location_rel_body.copy(),
                object_rotation=object_rotation,
            )

            final_locations = np.asarray(
                final_locations,
                dtype=float,
            )

            prepared.append(
                {
                    "source_graph_id": entry["source_graph_id"],
                    "locations": locations,
                    "features": features,
                    "object_location_rel_body": object_location_rel_body,
                    "object_rotation": object_rotation,
                    "final_locations": final_locations,
                }
            )

            # Include both ends of the animation when calculating a fixed
            # bounding box, preventing zoom jitter while objects rotate.
            bounds_parts.append(locations)
            bounds_parts.append(final_locations)

        non_empty_bounds = [
            points
            for points in bounds_parts
            if points.size
        ]

        if non_empty_bounds:
            bounds_points = np.vstack(non_empty_bounds)
        else:
            bounds_points = np.empty((0, 3))

        # Tell the browser a merge animation is starting.
        #
        # The browser gets only display-ready coordinates; all actual
        # Monty/RF transformation logic remains here in Python.
        self._server.publish(
            {
                "type": "memory_merge_begin",
                "target_id": first_graph_id,
                "new_graph_id": new_graph_id,
                "is_3d": is_3d,
                "target_points": self._memory_display_points(
                    target_points,
                    is_3d,
                ),
                "source_points": {
                    entry["source_graph_id"]: self._memory_display_points(
                        entry["locations"],
                        is_3d,
                    )
                    for entry in prepared
                },
                "merged_points": self._memory_display_points(
                    merged_points,
                    is_3d,
                ),
                "bounds_points": self._memory_display_points(
                    bounds_points,
                    is_3d,
                ),
            }
        )

        # ------------------------------------------------------------
        # Animation timing.
        #
        # First 80%:
        #     replay the RF transform
        #
        # Last 20%:
        #     crossfade transformed observations into the actual merged
        #     GridObjectModel.
        # ------------------------------------------------------------
        n_frames = 40
        transform_end = 0.80
        frame_delay = 0.06

        for frame in range(n_frames + 1):
            overall_u = frame / n_frames

            # Phase 1: RF transformation.
            transform_u = min(
                overall_u / transform_end,
                1.0,
            )

            # Smoothstep.
            transform_t = (
                transform_u
                * transform_u
                * (3.0 - 2.0 * transform_u)
            )

            # Phase 2: reveal the actual merged graph.
            if overall_u <= transform_end:
                merged_u = 0.0
            else:
                merged_u = (
                    overall_u - transform_end
                ) / (1.0 - transform_end)

            merged_alpha = (
                merged_u
                * merged_u
                * (3.0 - 2.0 * merged_u)
            )

            # Used to fade the source Memory thumbnails away.
            overall_t = (
                overall_u
                * overall_u
                * (3.0 - 2.0 * overall_u)
            )

            frame_source_points: dict[str, list[list[float]]] = {}

            for entry in prepared:
                source_graph_id = entry["source_graph_id"]
                locations = entry["locations"]
                object_rotation = entry["object_rotation"]
                object_location_rel_body = entry[
                    "object_location_rel_body"
                ]

                if transform_u <= 0.0:
                    # Guarantee frame zero is exactly the source model.
                    frame_locations = locations.copy()

                elif transform_u >= 1.0:
                    # Guarantee the end of the RF phase is exactly the
                    # result of the real apply_rf_transform_to_points().
                    frame_locations = entry["final_locations"].copy()

                else:
                    # Interpolate rotation from identity to the real
                    # object rotation.
                    rotation_type = type(object_rotation)

                    partial_rotation = rotation_type.from_rotvec(
                        object_rotation.as_rotvec()
                        * transform_t
                    )

                    # At t=0 this equals object_location_rel_body, which
                    # cancels the translation and leaves the original
                    # coordinates. At t=1 it equals location_rel_model,
                    # making this the real merge transform.
                    partial_location_rel_model = (
                        (1.0 - transform_t)
                        * object_location_rel_body
                        + transform_t
                        * location_rel_model
                    )

                    frame_locations, _frame_features = (
                        apply_rf_transform_to_points(
                            locations=locations.copy(),
                            features=copy.deepcopy(
                                entry["features"]
                            ),
                            location_rel_model=(
                                partial_location_rel_model
                            ),
                            object_location_rel_body=(
                                object_location_rel_body.copy()
                            ),
                            object_rotation=partial_rotation,
                        )
                    )

                    frame_locations = np.asarray(
                        frame_locations,
                        dtype=float,
                    )

                frame_source_points[source_graph_id] = (
                    self._memory_display_points(
                        frame_locations,
                        is_3d,
                    )
                )

            self._server.publish(
                {
                    "type": "memory_merge_frame",
                    "source_points": frame_source_points,
                    "transform_progress": overall_t,
                    "merged_alpha": merged_alpha,
                }
            )

            # 41 frames at ~10 ms is about the timing of your current
            # Matplotlib implementation.
            time.sleep(frame_delay)

        # Leave the fully merged model on screen for a moment before Monty
        # is allowed to continue into the next episode.
        time.sleep(1.0)


        self._server.publish(
            {
                "type": "memory_merge_end",
            }
        )

    @staticmethod
    def _hsv_css_colors(
        hsv: np.ndarray | None,
        n_points: int,
    ) -> list[str] | None:
        """Convert per-node Monty HSV rows into browser-ready CSS colors.

        Returns:
            One CSS color string per node, or ``None`` when the rows are
            absent or do not align with the given number of points.
        """
        if hsv is None:
            return None

        hsv = np.asarray(hsv, dtype=float)

        if hsv.ndim != 2 or hsv.shape[0] != n_points or hsv.shape[1] < 3:
            return None

        return [_rgb_css(_hsv_to_rgb(row[:3])) for row in hsv]

    def _prepare_split_components(
        self,
        event: dict[str, Any],
        new_graph_ids: tuple[str, ...],
        source_points: np.ndarray,
        source_colors: list[str] | None,
        *,
        is_3d: bool,
    ) -> dict[str, dict[str, Any]]:
        """Build the display-ready start and end state of every component.

        A component's start positions are the exact node subset of the source
        model (as displayed in the MLH panel); its end state is the committed
        component GridObjectModel.

        Returns:
            Per-payload-key dicts (``component_points``, ``component_colors``,
            ``final_points``, ``final_colors``), each keyed by new graph id.
        """
        payload: dict[str, dict[str, Any]] = {
            "component_points": {},
            "component_colors": {},
            "final_points": {},
            "final_colors": {},
        }

        for new_graph_id in new_graph_ids:
            component = event["components"].get(new_graph_id)

            if component is None:
                continue

            node_ids = np.asarray(component["node_ids"], dtype=int)

            if not node_ids.size or node_ids.max() >= len(source_points):
                continue

            payload["component_points"][new_graph_id] = (
                self._memory_display_points(
                    source_points[node_ids],
                    is_3d,
                )
            )

            if source_colors is not None:
                payload["component_colors"][new_graph_id] = [
                    source_colors[index] for index in node_ids
                ]

            committed_points = np.asarray(
                component["points"],
                dtype=float,
            )

            payload["final_points"][new_graph_id] = (
                self._memory_display_points(
                    committed_points,
                    is_3d,
                )
            )

            committed_colors = self._hsv_css_colors(
                component.get("hsv"),
                len(committed_points),
            )

            if committed_colors is not None:
                payload["final_colors"][new_graph_id] = committed_colors

        return payload

    def _animate_graph_split(
        self,
        *,
        memory: Any,
        graph_id: str,
        new_graph_ids: tuple[str, ...],
        channels: dict[str, Any],
    ) -> None:
        """Stream a split (fork) animation from the MLH view into the gallery.

        Unlike a merge, a split involves no reference-frame transform: each
        component keeps the source graph's coordinates. The browser therefore
        does all the visual work (the component point clouds start stacked on
        the main MLH panel and physically travel into freshly created Memory
        cards); the frames streamed from here only pace the animation and
        keep Monty paused until it finishes, mirroring the merge animation.
        """
        if self._channel_view is None or self._server is None or not channels:
            return

        # Just like the merge animation, only animate splits belonging
        # to the LM currently selected in Teleop.
        selected_memory = getattr(
            self._channel_view.lm,
            "graph_memory",
            None,
        )

        if memory is not selected_memory:
            return

        # Prefer the selected input channel. If the split graph does not
        # contain it, use the first channel represented by the split event.
        channel = self._channel_view.channel

        if channel not in channels:
            channel = next(iter(channels))

        event = channels[channel]

        source_points = np.asarray(
            event["source_points"],
            dtype=float,
        )

        if source_points.ndim != 2 or not source_points.size:
            return

        is_3d = (
            source_points.shape[1] >= 3
            and not np.allclose(source_points[:, 2], 0.0)
        )

        source_colors = self._hsv_css_colors(
            event.get("source_hsv"),
            len(source_points),
        )

        components = self._prepare_split_components(
            event,
            new_graph_ids,
            source_points,
            source_colors,
            is_3d=is_3d,
        )

        if not components["component_points"]:
            return

        # Tell the browser a split animation is starting.
        #
        # The browser gets only display-ready coordinates; component
        # membership and committed models were computed here in Python.
        self._server.publish(
            {
                "type": "memory_split_begin",
                "source_id": graph_id,
                "new_graph_ids": list(new_graph_ids),
                "is_3d": is_3d,
                "source_points": self._memory_display_points(
                    source_points,
                    is_3d,
                ),
                **components,
            }
        )

        # ------------------------------------------------------------
        # Animation timing.
        #
        # First 80%:
        #     the component clouds travel from the MLH panel into
        #     their new Memory cards
        #
        # Last 20%:
        #     crossfade the travelled subsets into the actual committed
        #     component GridObjectModels.
        # ------------------------------------------------------------
        n_frames = 40
        travel_end = 0.80
        frame_delay = 0.06

        for frame in range(n_frames + 1):
            overall_u = frame / n_frames

            # Phase 1: physical travel.
            travel_u = min(
                overall_u / travel_end,
                1.0,
            )

            # Smoothstep.
            travel_t = (
                travel_u
                * travel_u
                * (3.0 - 2.0 * travel_u)
            )

            # Phase 2: reveal the actual committed component graphs.
            if overall_u <= travel_end:
                final_u = 0.0
            else:
                final_u = (
                    overall_u - travel_end
                ) / (1.0 - travel_end)

            final_alpha = (
                final_u
                * final_u
                * (3.0 - 2.0 * final_u)
            )

            self._server.publish(
                {
                    "type": "memory_split_frame",
                    "travel_progress": travel_t,
                    "final_alpha": final_alpha,
                }
            )

            time.sleep(frame_delay)

        # Leave the freshly forked models on screen for a moment before
        # Monty is allowed to continue.
        time.sleep(1.0)

        self._server.publish(
            {
                "type": "memory_split_end",
            }
        )

    def awaits_choice(self, proposed: list[Action]) -> bool:
        """Return whether this step is one of the existing policy choice points."""
        if self._is_jump(proposed):
            return True
        if self._policy is None:
            return False
        return self._policy.awaits_choice(proposed)

    def override_action(
        self,
        ctx: RuntimeContext,
        proposed: list[Action],
    ) -> list[Action]:
        """Wait for a browser choice and preserve existing policy/log semantics."""
        model = self._model()
        server = self._server_or_raise()
        if self._policy is None:
            return proposed
        specials = [JUMP, END_EPISODE] if self._is_jump(proposed) else [END_EPISODE]
        self._request_serial += 1
        request_id = f"{self._last_step}:{self._request_serial}"
        self._active_request_id = request_id
        server.publish(
            {
                "type": "action_request",
                "request_id": request_id,
                "headings": list(HEADINGS),
                "specials": specials,
                "keyboard": {
                    "w": "up",
                    "ArrowUp": "up",
                    "s": "down",
                    "ArrowDown": "down",
                    "a": "left",
                    "ArrowLeft": "left",
                    "d": "right",
                    "ArrowRight": "right",
                    "Space": JUMP,
                    "Delete": END_EPISODE,
                },
            }
        )
        selected = self._wait_for_action(request_id, set(HEADINGS) | set(specials))
        self._active_request_id = None
        server.publish({"type": "action_resolved", "request_id": request_id})
        # A completed choice clears any lingering jump-outcome note.
        self._jump_feedback = None
        if selected == END_EPISODE:
            model.deal_with_time_out()
            raise StopIteration
        if selected == JUMP:
            # Record the pre-jump position so the next update can tell whether
            # the motor policy undid the jump because it missed the object.
            agent_id = proposed[0].agent_id
            state = model.motor_system.action_sequence[-1][1]
            self._pending_jump_return = np.asarray(
                state[agent_id].position, dtype=float
            )
            return proposed
        state = model.motor_system.action_sequence[-1][1]
        chosen = self._policy.compute(ctx, selected, state, self._bridge.step_scale)
        self._policy.feedback(chosen)
        model.motor_system.action_sequence[-1] = (chosen, state)
        return chosen

    def close(self) -> None:
        """Release the local server and browser-side wait state."""
        self._remove_merge_animation_hooks()

        if self._server is not None:
            self._server.publish({"type": "session_closed"})
            self._server.stop()
            self._server = None
        self._ui_ready = False
        self._active_request_id = None
        self._last_observations = None
        self.model = None
        self._builder = None
        self._channel_view = None
        self._policy = None
        self._proposed = None
        self._pending_jump_return = None
        self._jump_feedback = None

    def _wait_for_action(self, request_id: str, valid: set[str]) -> str:
        while True:
            command = self._bridge.get(timeout=0.1)
            if command is None:
                continue
            kind = command.get("type")
            if kind == "action":
                if command.get("request_id") != request_id:
                    continue
                name = str(command.get("name", ""))
                if name in valid:
                    return name
                continue
            if kind in {"select_lm", "select_channel"}:
                if self._apply_navigation(command):
                    self._publish_frame()

    def _wait_for_ui_ready(self) -> None:
        """Hold the first step until a browser has rendered the first frame.

        Browsers can take several seconds to load the UI, by which time a
        significant part of the experiment may already have run. The first
        published frame therefore blocks (in monitor mode as well as
        interactive mode) until some client confirms it drew a frame, or
        until ``ready_timeout`` elapses so headless runs cannot hang.
        """
        if self._ui_ready:
            return
        server = self._server_or_raise()
        if not server.wait_for_client_ready(timeout=self.ready_timeout):
            logger.warning(
                "No browser rendered the teleop UI within %.0f s; "
                "continuing without it (URL: %s)",
                self.ready_timeout,
                server.url,
            )
        self._ui_ready = True

    def _monitor_pause(self) -> None:
        while True:
            self._apply_queued_navigation(redraw=True)
            speed = self._bridge.speed
            delay = self._pause_seconds(speed)
            if delay is None:
                self._bridge.wait_for_change(0.1)
                continue
            deadline = time.monotonic() + delay
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                self._bridge.wait_for_change(min(remaining, 0.05))
                # A speed change should take effect immediately rather than after an
                # old, slower delay finishes.
                if self._bridge.speed != speed:
                    break
                self._apply_queued_navigation(redraw=True)
            # Recompute the delay from the new speed.

    def _pause_seconds(self, speed: float) -> float | None:
        if speed <= 0.0:
            return None
        speed = min(speed, 1.0)
        return self.min_delay + (self.max_delay - self.min_delay) * (1.0 - speed)

    def _apply_queued_navigation(self, *, redraw: bool = False) -> None:
        changed = False
        for command in self._bridge.drain():
            if command.get("type") in {"select_lm", "select_channel"}:
                changed = self._apply_navigation(command) or changed
        # Action commands are only meaningful while override_action is blocking. If
        # they arrive outside a request, discard them; request IDs prevent stale clicks
        # from crossing choice points.
        if redraw and changed:
            self._publish_frame()

    def _apply_navigation(self, command: dict[str, Any]) -> bool:
        if self._channel_view is None:
            return False
        kind = command.get("type")
        if kind == "select_lm":
            return self._channel_view.select_lm(str(command.get("id", "")))
        if kind == "select_channel":
            return self._channel_view.select_channel(str(command.get("id", "")))
        return False

    def _publish_frame(self) -> None:
        if (
            self._builder is None
            or self._channel_view is None
            or self._server is None
            or self._last_observations is None
            or self._last_step is None
        ):
            return
        frame = self._builder.build(
            self._last_observations,
            self._last_step,
            building_graph=self._lm_building_graph(self._channel_view.lm),
            interactive=self.interactive,
            forked=self.forked,
            speed=self._bridge.speed,
            step_scale=self._bridge.step_scale,
            url=self._server.url,
            jump_proposed=self._is_jump(self._proposed or []),
            jump_feedback=self._jump_feedback,
        )
        self._server.publish(frame)

    def _lm_building_graph(self, lm: LearningModule) -> bool:
        model = self._model()
        if model.step_type == "exploratory_step":
            return True
        return (
            model.experiment_mode is ExperimentMode.TRAIN
            and lm.learning_module_id in self._supervised_lm_ids
        )

    @staticmethod
    def _is_jump(proposed: list[Action]) -> bool:
        return bool(proposed) and isinstance(proposed[0], SetAgentPose)

    @staticmethod
    def _is_continual(model: Monty) -> bool:
        return isinstance(model, MontyForNoResetEvidenceGraphMatching)

    def _model(self) -> Monty:
        if self.model is None:
            raise RuntimeError("WebPlotter.initialize must be called before use")
        return self.model

    def _server_or_raise(self) -> WebServer:
        if self._server is None:
            raise RuntimeError("WebPlotter.initialize must be called before use")
        return self._server
