"""A number sent as text is the number a person reads in it, or it is refused.

Python and Pydantic read an underscore between two digits as a separator, as in source
code, so a slip of the keyboard became another number and was stored. Measured before:
POST /removals?quantity_tco2e=1_0 stored 10.0 t and answered 200; POST
/reporting_periods/1_0/freeze froze period 10; an FX rate of 1_2 was stored as 12.0; an
hourly load of "1_000" kWh was stored as 1000.0, though the activity upload, which reads
its quantities through pandas, already refused the same cell; and a factor file's "0_1"
loaded a factor of 1. The reader of 1_0 cannot be known to have meant 10 rather than 1.0
or 1-0, so no reader of a number takes one.

Applied where a number enters:
- every integer and float in a path or a query string, by `services.request_boundary`,
  which puts `refuse_underscore` on the field, so `/export` and `/compliance`, which read
  a report's inputs by the same fields, refuse it too. A field declared as text (a name, a
  serial, a registry's id) is not a number and keeps its underscores;
- a cell of the hourly load CSV (`plain_float`), and of a factor file (`plain_float`,
  `plain_int`, `published_float`);
- the periods GET /reports/series_screen_history lists in one text parameter (`plain_int`).
A JSON body needs none of it: 1_0 is not JSON, and app.schemas declares its numbers strict,
so the string "1_0" is refused as a string is.

A cell of a column pandas read as True and False is no number either (`is_boolean`):
float(True) is 1.0, and an hourly load and an activity's quantity were each stored as it.

Left alone, because each is read as the number it shows: spaces around it, "+5", "1e3",
"007", and digits of another script. "0x10", "1 0" and "1,5" are refused by float().
"""
import copy
import re
import types
import typing
from typing import Optional

import numpy as np
from fastapi._compat import ModelField
from pydantic import BeforeValidator
from pydantic_core import PydanticCustomError

_SHOWN = 40                           # characters of the text a refusal quotes back
# Commas that can only group thousands: in threes, as DESNZ and the EPA print 1,234; or, of
# any width before the last three digits, ahead of a decimal point that is there (0,012.50).
_GROUPED = re.compile(r"[+-]?(?:[1-9][0-9]{0,2}(?:,[0-9]{3})+\.?"
                      r"|[0-9]+(?:,[0-9]+)*,[0-9]{3}\.[0-9]+(?:[eE][+-]?[0-9]+)?)")
_STARTS_AS_A_NUMBER = re.compile(r"[\W_]*\d")    # no letter stands before the first digit


def _quoted(text: str) -> str:
    return repr(text if len(text) <= _SHOWN else text[:_SHOWN] + "...")


def refuse_underscore(value):
    """`value`, unless it is text holding an underscore: a Pydantic validator that runs on
    the text as sent, before Pydantic reads a number in it."""
    if isinstance(value, str) and "_" in value:
        raise PydanticCustomError(
            "number_with_underscore",
            "Input should be a number written without an underscore: {shown} is not read as one",
            {"shown": _quoted(value)})
    return value


def is_boolean(value) -> bool:
    """True and False, Python's or NumPy's (a CSV column pandas read as booleans)."""
    return isinstance(value, (bool, np.bool_))


def _checked(value):
    """`value`, or ValueError where Python would read a number no one wrote."""
    if is_boolean(value) or (isinstance(value, str) and "_" in value):
        raise ValueError(f"{_quoted(str(value))} is not a number: write it in digits, with "
                         f"no underscore")
    return value


def plain_float(value) -> float:
    """float(value), refusing (ValueError) an underscore and a boolean."""
    return float(_checked(value))


def plain_int(value) -> int:
    """int(value), refusing (ValueError) an underscore and a boolean."""
    return int(_checked(value))


class AmbiguousFigure(ValueError):
    """A figure that can be read as two numbers, unlike a cell that holds none ("n/a")."""


def published_float(text: str) -> float:
    """`text` as DESNZ and the EPA print a figure: a number, whose thousands commas may
    group.

    Every comma used to be dropped, whatever it separated, so a decimal comma moved the
    point: "1,5" loaded as 15 and "0,048" as 48. A cell that starts as a number and is not
    one as it stands ("0,048", "1.234.567,8", "0,048*", "(0,048)", "1_0") is refused
    (AmbiguousFigure), so that no figure is left out unsaid. Any other text ("n/a", "-",
    "See note 3") is a plain ValueError: the cell holds no figure."""
    text = text.strip()
    if "_" not in text and ("," not in text or _GROUPED.fullmatch(text)):
        try:
            return float(text.replace(",", ""))
        except ValueError:
            pass                                # words, or a figure with something beside it
    if _STARTS_AS_A_NUMBER.match(text):
        raise AmbiguousFigure(f"{_quoted(text)} is not one number: write digits and a decimal "
                              f"point, commas only to group thousands, and nothing else")
    raise ValueError(f"{_quoted(text)} is no figure")


# --- the fields of a request --------------------------------------------------------------

def number_field(annotation) -> Optional[tuple]:
    """(int or float, the metadata nested in `annotation`) when it is one, Optional or not,
    Annotated or not (report_inputs.DbInt); None for any other type, bool included."""
    found = []
    while True:
        origin = typing.get_origin(annotation)
        if origin is typing.Annotated:
            annotation, *more = typing.get_args(annotation)
            found += more
        elif origin in (typing.Union, types.UnionType):
            arms = [a for a in typing.get_args(annotation) if a is not type(None)]
            if len(arms) != 1:
                return None
            annotation = arms[0]
        else:
            return (annotation, found) if annotation in (int, float) else None


def with_metadata(field: ModelField, *metadata) -> ModelField:
    """`field`, also held to `metadata`. The field is copied: its FieldInfo may be shared."""
    info = copy.copy(field.field_info)
    info.metadata = [*field.field_info.metadata, *metadata]
    return ModelField(field_info=info, name=field.name, mode=field.mode)


def held_to_plain_number(field: ModelField) -> ModelField:
    """`field` refusing an underscore when it is a number, else `field` itself. The
    validator is added last, so it runs first, on the text as sent."""
    if number_field(field.field_info.annotation) is None:
        return field
    return with_metadata(field, BeforeValidator(refuse_underscore))
