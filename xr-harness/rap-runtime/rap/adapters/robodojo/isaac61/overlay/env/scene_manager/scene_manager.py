from collections.abc import Sequence
import torch
from rap.adapters.robodojo.isaac61 import original


class SceneManager(original('env/scene_manager/scene_manager.py').SceneManager):
    def reload_envs(self, env_ids: Sequence[int]):
        """Reload specified environments from saved eval layouts.

        Args:
            env_ids: Sequence of environment IDs to reset
        """
        if self._background and not self.setup_scene:
            self.reload_background()

        if not isinstance(env_ids, torch.Tensor):
            env_ids = torch.tensor(env_ids, device=self.device, dtype=torch.int32)

        for env_id in env_ids:
            env_id = int(env_id)
            self._set_env_seed(env_id)
            self.reload_env_scene(env_id)

        if any(self._garment_objects):
            from importlib.metadata import version
            if version("isaacsim").startswith("6."):
                # Rebind solver views together after runtime surface schema creation.
                # Force-loading only the parser leaves stale robot tensor handles.
                self.sim.sim.reset()
        for obj in self.pending_initialization:
            obj.initialize()
        self.pending_initialization.clear()

        self.sim.sim_step()
        for env_idx in range(self.num_envs):
            self.relocate_stale_objects(env_idx)
            if self._tables[env_idx] is not None:
                self._tables[env_idx].relocate_offscreen()
