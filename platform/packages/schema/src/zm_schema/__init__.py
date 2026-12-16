"""`workflow.json` schema v2 (#16, S1-07; v2: #214): models, validation and the versioning hook."""

from zm_schema import audience
from zm_schema.api import validate
from zm_schema.coverage import PHASES, Gap, coverage, current_phase, phases
from zm_schema.errors import Error
from zm_schema.forms import submission_errors
from zm_schema.models import WorkflowV1
from zm_schema.semantics import group_id, role_group
from zm_schema.subflows import flat_stage_models, flat_stages
from zm_schema.versioning import CURRENT_VERSION, SchemaVersionError, migrate

__version__ = "0.1.0"

__all__ = [
    "CURRENT_VERSION",
    "Error",
    "Gap",
    "SchemaVersionError",
    "WorkflowV1",
    "audience",
    "coverage",
    "current_phase",
    "phases",
    "PHASES",
    "flat_stage_models",
    "flat_stages",
    "group_id",
    "migrate",
    "role_group",
    "submission_errors",
    "validate",
]
