"""Capability implementations plugged directly into Describe/Write/Read routing."""
from abc import ABC, abstractmethod


class Capability(ABC):
    def __init__(self, declaration):
        self.declaration = declaration

    @abstractmethod
    def binding(self):
        """Expose the handler and lifecycle actually implemented by this capability."""


class ReadCapability(Capability):
    @abstractmethod
    def read(self, request):
        """Async iterator of DataFrame; cleanup belongs in the iterator's finally."""

    def binding(self):
        from .io import Binding
        return Binding(self.declaration, read=self.read)


class WriteCapability(Capability):
    @abstractmethod
    async def write(self, targets, status):
        """Consume one bounded batch and return contract feedback."""

    @abstractmethod
    async def finish(self, status, cancellation):
        """Wait for real drain/stop. cancellation remains live during cleanup."""

    def binding(self):
        from .io import Binding
        return Binding(self.declaration, write=self.write, finish=self.finish)


class NativeRead(ReadCapability):
    def __init__(self, declaration, runtime):
        super().__init__(declaration)
        self.runtime = runtime

    def read(self, request):
        return self.runtime.read(request)

    def binding(self):
        from .io import Binding
        # Share the exact handler identity so a multi-target Read reaches one
        # native snapshot, rather than taking an independent snapshot per class.
        return Binding(self.declaration, read=self.runtime.read, provider=self.runtime.state,
                       shared_snapshot=True)


class NativeMotion(Capability):
    """A member of the native batch executor, never an independent arm task."""
    def binding(self):
        from .io import Binding
        return Binding(self.declaration, motion=True)
