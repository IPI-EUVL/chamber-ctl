"""Pressure tuning persisted in the same experiment library as laser tuning."""

import json
import os
from dataclasses import asdict
from pathlib import Path

from chamber_ctl.subsystems.vacuum_control import PressureControlSettings


class PressureSettingsStore:
    RECORD = "Vacuum Pressure Controller Save State"

    def __init__(self, data_root=None):
        self.root = data_root if data_root is not None else os.environ.get("EUVL_PATH")

    def _library(self):
        from ipi_ecs.db import db_library
        if not self.root:
            raise ValueError("EUVL_PATH is required to save pressure settings")
        path = Path(self.root) / "datasets"
        path.mkdir(parents=True, exist_ok=True)
        return db_library.Library(str(path))

    def load(self):
        if not self.root:
            return None
        db = self._library()
        try:
            records = db.query({"name": self.RECORD, "limit": 1})
            if not records:
                return None
            try:
                stream = records[0].resource("pressure_config.json", "Pressure Config", "rb")
            except FileNotFoundError:
                return None
            try:
                data = json.loads(stream.read())
            finally:
                stream.close()
            return PressureControlSettings.from_dict(data)
        finally:
            db.close()

    def save(self, settings):
        data = json.dumps(asdict(settings), allow_nan=False, indent=2).encode()
        db = self._library()
        try:
            records = db.query({"name": self.RECORD, "limit": 1})
            record = records[0] if records else db.create_entry(
                self.RECORD, "Pressure PID gains, operating limits and alarm margins")
            stream = record.resource("pressure_config.json", "Pressure Config", "wb")
            try:
                stream.write(data)
            finally:
                stream.close()
        finally:
            db.close()
