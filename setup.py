"""Connect Versioneer and record the wheel build time."""

import os
from datetime import UTC, datetime
from pathlib import Path

import versioneer
from setuptools import setup

commands = versioneer.get_cmdclass()


class BuildPy(commands["build_py"]):
    def run(self) -> None:
        super().run()
        if self.editable_mode:
            return
        epoch = os.environ.get("SOURCE_DATE_EPOCH")
        built_at = (
            datetime.fromtimestamp(int(epoch), UTC) if epoch is not None else datetime.now(UTC)
        )
        metadata = Path(self.build_lib) / "agent_worker_service" / "build-time.txt"
        timestamp = built_at.isoformat(timespec="seconds").replace("+00:00", "Z")
        metadata.write_text(timestamp + "\n", encoding="ascii")


commands["build_py"] = BuildPy
setup(version=versioneer.get_version(), cmdclass=commands)
