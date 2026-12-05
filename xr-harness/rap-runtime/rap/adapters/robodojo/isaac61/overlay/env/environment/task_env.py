from rap.adapters.robodojo.isaac61 import original


class TaskEnv(original("env/environment/task_env.py").TaskEnv):
    def __init__(self, config, app, **kwargs):
        if "Garment" in config.task_env:
            if config.sim.scene.num_envs != 1:
                raise ValueError("Isaac 6.1 cloth requires one environment per process")
            config.sim.device = "cuda:0"
            config.sim.use_fabric = True
        super().__init__(config, app, **kwargs)
