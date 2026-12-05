"""Attach RAP extensions before the first reset; never patch upstream modules."""
from .scene import ArticulationReset, SavedLayout, SceneReset
from .planner import PlannerExtension


def attach_extensions(env):
    # Import only after Isaac AppLauncher starts.
    from env.scene_manager.layout_manager import LayoutManager
    from env.scene_manager.scene_manager import SceneManager
    from env.planner_manager.curobo_planner import CuroboPlanner
    from env.scene_manager.objects.articulation import ArticulationObject

    class Layout(SavedLayout, LayoutManager):
        pass

    class Articulation(ArticulationReset, ArticulationObject):
        pass

    class Scene(SceneReset, SceneManager):
        def apply_saved_poses(self, env_idx_list):
            for env_idx in env_idx_list:
                for obj in self._articulation_objects[env_idx].values():
                    obj.__class__ = Articulation
            super().apply_saved_poses(env_idx_list)

    class Planner(PlannerExtension, CuroboPlanner):
        pass

    # Extend only these owned Python instances, retaining identity and aliases.
    # Never copy a cuRobo planner: its destructor destroys the GPU handles.
    env.scene_manager.__class__ = Scene
    env.scene_manager.layout_manager.__class__ = Layout
    for planner in env.robot_manager.planner.values():
        planner.__class__ = Planner
