"""Reset fixes scoped to RAP-owned scene/layout instances."""
from contextlib import contextmanager
from copy import deepcopy

OBJECT_TYPES = ("Rigid", "Dynamic", "Geometry", "Articulation", "Garment", "Fluid")


class SavedLayout:
    @contextmanager
    def reward_geometry(self):
        # Official reward predicates repeatedly query the same baskets and
        # objects. Physics is fixed for this one evaluation on the owner thread.
        self._reward_poses, self._reward_bounds = {}, {}
        try:
            yield
        finally:
            self._reward_poses = self._reward_bounds = None

    def get_instance_pose(self, env_idx, label=None, inst_name=None, relative=True):
        cache = getattr(self, "_reward_poses", None)
        if cache is None:
            return super().get_instance_pose(env_idx, label, inst_name, relative)
        key = (env_idx, label, inst_name, relative)
        if key not in cache:
            cache[key] = super().get_instance_pose(env_idx, label, inst_name, relative)
        return deepcopy(cache[key])

    def get_instance_bbox_vertices(self, inst_name, env_idx):
        cache = getattr(self, "_reward_bounds", None)
        if cache is None:
            return super().get_instance_bbox_vertices(inst_name, env_idx)
        key = (inst_name, env_idx)
        if key not in cache:
            cache[key] = super().get_instance_bbox_vertices(inst_name, env_idx)
        return deepcopy(cache[key])

    def can_reuse_layout(self, env_idx, layout):
        layouts = [deepcopy(self.saved_layouts[env_idx]), deepcopy(layout)]
        for item in layouts:
            if item is None:
                return False
            for kind in OBJECT_TYPES:
                for instances in item.get(kind, {}).values():
                    for instance in instances:
                        instance.pop("default_pos", None)
                        instance.pop("default_ori", None)
        return layouts[0] == layouts[1]

    def load_saved_layout(self, env_idx):
        # Official loading resolves assets/metadata. Stable ordering and IDs
        # keep the same prims addressable after reset, even when prims exist.
        original = self.saved_layouts[env_idx]
        if original is not None:
            self.saved_layouts[env_idx] = {
                key: dict(sorted(value.items())) if key in OBJECT_TYPES else value
                for key, value in sorted(original.items())}
        self._object_id_counters = 0
        try:
            return super().load_saved_layout(env_idx)
        finally:
            self.saved_layouts[env_idx] = original

    def _get_next_object_id(self, env_idx, cat_name, model_idx, type):
        self._object_id_counters += 1
        return self._object_id_counters


class SceneReset:
    def post_init(self):
        # Re-initializing retained articulations would overwrite their initial
        # joint state with the final state of the previous episode.
        if self.setup_scene:
            super().post_init()

    def reload_env_scene(self, env_id, object_types=None):
        super().reload_env_scene(env_id, object_types)
        persistent = {"Articulation": self._articulation_objects[env_id]}
        if self.device.type == "cuda":
            persistent["Rigid"] = self._rigid_and_dynamic_objects[env_id]
        for kind, objects in persistent.items():
            for instances in self.config[f"env{env_id}"].get(kind, {}).values():
                for cfg in instances:
                    obj = objects[cfg["inst_name"]]
                    obj.instance_config = deepcopy(cfg)
                    obj.default_pos = cfg.get("default_pos", (0, 0, 0))
                    obj.default_ori = cfg.get("default_ori", (1, 0, 0, 0))



class ArticulationReset:
    def apply_saved_pose(self):
        super().apply_saved_pose()
        # After restoring position/drive targets, before the next physical step.
        self.set_joint_velocities(self.get_joint_velocities() * 0)
