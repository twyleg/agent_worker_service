"""Small, synchronous change notifications shared by service components."""
from typing import Protocol


class Notify(Protocol):
    def __call__(self, topic: str, job_id: int | None = None) -> None: ...


def ignore_change(topic: str, job_id: int | None = None) -> None:
    pass
