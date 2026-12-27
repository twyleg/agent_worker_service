"""Synchronize authorization changes with in-flight publication writes."""
from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager


class PublicationGate:
    def __init__(self) -> None:
        self.condition = threading.Condition()
        self.publishing = 0
        self.authorization_changes = 0
        self.changing_authorization = False

    @contextmanager
    def publish(self) -> Iterator[None]:
        with self.condition:
            # Give pending revocations a chance even when several jobs publish.
            self.condition.wait_for(lambda: not self.authorization_changes)
            self.publishing += 1
        try:
            yield
        finally:
            with self.condition:
                self.publishing -= 1
                self.condition.notify_all()

    @contextmanager
    def change_authorization(self) -> Iterator[None]:
        with self.condition:
            self.authorization_changes += 1
            self.condition.wait_for(lambda: not self.publishing and not self.changing_authorization)
            self.changing_authorization = True
        try:
            yield
        finally:
            with self.condition:
                self.changing_authorization = False
                self.authorization_changes -= 1
                self.condition.notify_all()
