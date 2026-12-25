"""Opening the installed catalog is not opening a vendor conversation."""

import subprocess
import sys


def test_installed_agy_entry_point_loads_only_the_catalog():
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from importlib.metadata import distribution
from zettcode.harness import ApprovalCapability, HarnessRegistration

points = [point for point in distribution('zettcode-harness-agy').entry_points if point.group == 'zettcode.harnesses']
assert [point.name for point in points] == ['agy']
registered = points[0].load()
assert isinstance(registered, HarnessRegistration)
assert registered.descriptor.id == 'agy' and registered.discover_models is not None
caps = registered.descriptor.capabilities
assert caps.resume and caps.select_model and caps.user_questions
assert caps.operator_approval and caps.foreground_approval is ApprovalCapability.FULL
assert caps.daemon_posix_only
assert 'zettcode.harness_agy.lifecycle' not in sys.modules
""",
        ],
        check=True,
    )
