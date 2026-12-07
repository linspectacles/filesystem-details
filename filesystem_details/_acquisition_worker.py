"""Bounded, cancellable Qt acquisition worker for Filesystem Details.

Only pure Python/backend calls happen off-thread. The receiving QWidget owns all
widget updates; QObject signals automatically disconnect on destruction.
"""
from __future__ import annotations

from threading import Event
from PyQt6.QtCore import QObject, pyqtSignal, pyqtSlot

try:
    from .filesystem_details import InspectionCancelled, filesystem_map, inspect_filesystem
    from .mountinfo import MountChangedError, validate_current_mount
except ImportError:
    from filesystem_details import InspectionCancelled, filesystem_map, inspect_filesystem
    from mountinfo import MountChangedError, validate_current_mount


class FilesystemAcquisitionWorker(QObject):
    result = pyqtSignal(object)

    def __init__(self, kind, request_id, record, namespace, unique, cancel_event=None):
        super().__init__()
        self.kind = kind
        self.request_id = request_id
        self.record = dict(record)
        self.namespace = namespace
        self.unique = unique
        self.cancel_event = cancel_event if cancel_event is not None else Event()

    @pyqtSlot()
    def run(self):
        response = {"request_id": self.request_id, "kind": self.kind,
                    "state": "error", "data": None, "reason": ""}
        try:
            if self.cancel_event.is_set():
                raise InspectionCancelled()
            validate_current_mount(self.record, expected_namespace=self.namespace,
                                   expected_unique=self.unique)
            if self.kind == "inspection":
                response["data"] = inspect_filesystem(
                    self.record, cancel_check=self.cancel_event.is_set,
                    verify_fd=True, expected_unique=self.unique)
            elif self.kind == "map":
                response["data"] = filesystem_map(
                    self.record, max_records=20000, batch_size=256,
                    cancel_check=self.cancel_event.is_set,
                    verify_fd=True, expected_unique=self.unique)
            else:
                raise ValueError("Unknown acquisition request")
            if self.cancel_event.is_set():
                raise InspectionCancelled()
            validate_current_mount(self.record, expected_namespace=self.namespace,
                                   expected_unique=self.unique)
            response["state"] = "ok"
        except InspectionCancelled:
            response["state"] = "cancelled"
            response["data"] = None
        except MountChangedError as exc:
            response["state"] = "stale"
            response["data"] = None
            response["reason"] = str(exc)
        except Exception as exc:
            response["state"] = "error"
            response["data"] = None
            response["reason"] = f"{type(exc).__name__}: {exc}"
        self.result.emit(response)
