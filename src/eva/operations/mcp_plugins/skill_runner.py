"""The offline executor runs the same fixed calculation protocol as local skill trials."""
from eva.application.restricted_steps import runner_source


class SkillCalculationError(RuntimeError):
    """The offline function itself failed on the given input. Carries no values."""


def calculation_runner() -> str:
    return runner_source() + "\n_calculate()\n"
