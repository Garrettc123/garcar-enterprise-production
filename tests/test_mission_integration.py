"""Install Mission Control router into existing enterprise API as release integration."""
import unittest
from fastapi.routing import APIRoute
from enterprise.mission_api import router

class IntegrationTests(unittest.TestCase):
    def test_no_external_charge_send_endpoints(self):
        paths={r.path for r in router.routes if isinstance(r,APIRoute)}
        self.assertIn('/v1/mission-control/tenants/{tenant}/missions',paths)
        self.assertIn('/v1/mission-control/tenants/{tenant}/steps/{step_id}/complete',paths)
        self.assertNotIn('/v1/mission-control/send',paths)
        self.assertNotIn('/v1/mission-control/charge',paths)
