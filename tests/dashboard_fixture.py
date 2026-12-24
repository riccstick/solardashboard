"""Isolated simulation for tests that exercise the Flask routes."""

import tempfile
from dataclasses import replace
from functools import cached_property
from unittest.mock import patch

from app import create_app


class DashboardMixin:
    @cached_property
    def app(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        app = create_app({"SIMULATION_MODE": "true"}, instance_path=directory)
        app.testing = True
        return app

    @property
    def runtime(self):
        return self.app.extensions["solar_dashboard"]

    def control_headers(self, origin="http://localhost"):
        return {"Origin": origin, "X-Dashboard-Config": self.runtime.config.version}

    def site_config(self, **changes):
        return patch.object(self.runtime, "config", replace(self.runtime.config, **changes))
