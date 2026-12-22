"""The classification prompt shows the manager's configured working hours, not the default."""

from assistant.pipeline import decisions
from tests.builders import answer, make_classification, make_email, make_settings, make_signals

from .support import ScriptedLLM


async def test_classify_passes_the_configured_working_hours_to_the_prompt() -> None:
    settings = make_settings(working_hours_start="07:30", working_hours_end="15:45")
    llm = ScriptedLLM(answer(make_classification(), "classify"))

    await decisions.classify(make_email(), make_signals(), llm=llm, settings=settings)

    assert "Manager's working hours: 07:30 to 15:45" in llm.requests[0].user
