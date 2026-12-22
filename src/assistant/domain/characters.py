"""The kinds of characters a reader cannot see, by their Unicode categories.

Text is cleaned in several places, each for a purpose of its own, so the functions stay apart and
their results differ. They share these names, so that each says which kinds it removes.
"""

from __future__ import annotations

# Zero-width and tag characters, direction marks, the soft hyphen, the byte-order mark.
FORMAT = frozenset({"Cf"})
# With NUL, escape sequences, tabs and line ends.
CONTROL_AND_FORMAT = FORMAT | {"Cc"}
# With lone surrogates, which UTF-8 cannot encode. The prompts are cleaned with this set:
# changing it needs a new ``llm.prompts.PROMPT_VERSION``.
CONTROL_FORMAT_AND_SURROGATE = CONTROL_AND_FORMAT | {"Cs"}
