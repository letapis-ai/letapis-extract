# Test data for the dependency-direction probe, NOT package code:
# a deliberate violator — a reader reaching into the service's own modules.
from letapis_extract.server import app  # noqa: F401
import letapis_extract.api.tasks  # noqa: F401