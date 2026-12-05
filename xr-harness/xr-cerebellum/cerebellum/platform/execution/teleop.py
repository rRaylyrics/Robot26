"""Platform-owned teleoperation reservation, retained across pause/rebase."""
from .ownership import ControlReservation


class TeleopControl(ControlReservation):
    def __init__(self,*args,command_service=None,**kwargs):
        super().__init__(*args,**kwargs)
        self.command_service=command_service
        self.sources_pinned=False
        self.action_requests = {}

    def bind(self, session):
        config = session.config
        addresses = {config['destination']}
        if (config.get('guiding') and not config.get('same_runtime')
                and config.get('mode') != 'joint_slave'):
            addresses.add(config['source'])
        if self.addresses and addresses != self.addresses:
            raise RuntimeError('teleoperation devices changed during pause')
        for transport in (session.source, session.destination):
            transport.motion.owner = self.owner
        if self.command_service is not None and config.get('expected_sources'):
            self.command_service.pin_owner_sources(self.owner,config['expected_sources'])
            self.sources_pinned=True
        self.acquire(addresses)
        request_id = getattr(session, "request_id", "")
        request_id = request_id if isinstance(request_id, str) else ""
        self.action_requests = {config["destination"]: request_id} if request_id else {}
        if request_id and config["source"] != config["destination"] and config["source"] in addresses:
            self.action_requests[config["source"]] = request_id + "-input"

    def close(self):
        super().close(recover_stream_stop=True, completed_requests=self.action_requests)
        if self.sources_pinned:
            self.command_service.clear_owner_sources(self.owner)
            self.sources_pinned=False
