"""The JSON codec that replaced ``orjson``: same bytes, same errors, no native parser."""

from __future__ import annotations

import dataclasses
import datetime
import enum
import json
import math
import uuid
from typing import Any

import pytest

from baselith.core.utils import jsoncodec
from baselith.core.utils.jsoncodec import JSONDecodeError, dumps, loads

#: Naive on purpose: a datetime without a zone is written without an offset.
NAIVE = datetime.datetime(2026, 12, 14, 9, 30)  # noqa: DTZ001
NAIVE_SECONDS = datetime.datetime(2026, 1, 2, 3, 4, 5)  # noqa: DTZ001


class Colour(enum.Enum):
    RED = "red"


class Level(enum.IntEnum):
    HIGH = 3


class Name(str, enum.Enum):
    ADA = "ada"


@dataclasses.dataclass
class Inner:
    when: datetime.datetime


@dataclasses.dataclass
class Outer:
    name: str
    inner: Inner
    tags: tuple[str, ...] = ()


class TestDumps:
    def test_output_is_compact_utf8_bytes(self) -> None:
        out = dumps({"a": [1, 2.5, None, True], "b": "caffè 日本"})

        assert isinstance(out, bytes)
        assert out == '{"a":[1,2.5,null,true],"b":"caffè 日本"}'.encode()

    def test_control_characters_and_quotes_are_escaped(self) -> None:
        assert json.loads(dumps('a"b\\c\n\t\x01')) == 'a"b\\c\n\t\x01'

    def test_the_types_orjson_wrote_itself(self) -> None:
        moment = datetime.datetime(2026, 12, 14, 9, 30, 5, 250, tzinfo=datetime.UTC)
        uid = uuid.UUID("12345678-1234-5678-1234-567812345678")

        assert json.loads(dumps(moment)) == "2026-12-14T09:30:05.000250+00:00"
        assert json.loads(dumps(NAIVE)) == "2026-12-14T09:30:00"
        assert json.loads(dumps(datetime.date(2026, 12, 14))) == "2026-12-14"
        assert json.loads(dumps(datetime.time(9, 30, 5))) == "09:30:05"
        assert json.loads(dumps(uid)) == "12345678-1234-5678-1234-567812345678"
        assert json.loads(dumps([Colour.RED, Level.HIGH, Name.ADA])) == [
            "red",
            3,
            "ada",
        ]

    def test_a_dataclass_is_an_object_of_its_fields(self) -> None:
        value = Outer("x", Inner(NAIVE_SECONDS), ("a", "b"))

        assert json.loads(dumps(value)) == {
            "name": "x",
            "inner": {"when": "2026-01-02T03:04:05"},
            "tags": ["a", "b"],
        }

    def test_a_dataclass_class_is_not_a_dataclass_instance(self) -> None:
        with pytest.raises(TypeError):
            dumps(Outer)

    def test_default_sees_only_what_is_left(self) -> None:
        seen: list[object] = []

        def fallback(obj: Any) -> Any:
            seen.append(obj)
            return "fallback"

        moment = NAIVE
        out = json.loads(dumps([moment, {1, 2}], default=fallback))

        # The datetime keeps its RFC 3339 form: ``default=str`` must not turn it
        # into "2026-12-14 09:30:00".
        assert out == ["2026-12-14T09:30:00", "fallback"]
        assert seen == [{1, 2}]
        assert json.loads(dumps(moment, default=str)) == "2026-12-14T09:30:00"

    def test_each_default_applies_on_its_own(self) -> None:
        assert json.loads(dumps({1}, default=lambda _o: "one")) == "one"
        assert json.loads(dumps({1}, default=lambda _o: "two")) == "two"

    def test_a_default_may_return_more_unserialisable_values(self) -> None:
        assert json.loads(
            dumps({1}, default=lambda o: [uuid.UUID(int=1)] * len(o))
        ) == ["00000000-0000-0000-0000-000000000001"]

    @pytest.mark.parametrize("value", [b"bytes", {1, 2}, object(), complex(1, 2)])
    def test_what_nothing_can_write_is_a_type_error(self, value: object) -> None:
        with pytest.raises(TypeError):
            dumps(value)
        with pytest.raises(TypeError):
            dumps({"k": value}, sort_keys=True)

    def test_a_non_finite_float_is_null_never_nan(self) -> None:
        out = dumps({"a": math.nan, "b": [math.inf, -math.inf, 1.5], "c": (math.nan,)})

        assert json.loads(out) == {"a": None, "b": [None, None, 1.5], "c": [None]}
        assert b"NaN" not in out and b"Infinity" not in out

    def test_a_non_finite_float_behind_a_default_is_null_too(self) -> None:
        out = dumps(
            Outer, default=lambda _o: {"x": math.nan, "t": datetime.date(2026, 1, 1)}
        )

        assert json.loads(out) == {"x": None, "t": "2026-01-01"}

    @pytest.mark.parametrize(
        "value",
        [
            0.0,
            -0.0,
            1.0,
            0.1,
            1e-7,
            1e16,
            1.7976931348623157e308,
            5e-324,
            123456789.123456789,
        ],
    )
    def test_floats_round_trip_exactly(self, value: float) -> None:
        assert loads(dumps(value)) == value

    def test_integers_past_64_bits_are_written(self) -> None:
        assert loads(dumps(2**70)) == 2**70

    def test_sort_keys_orders_every_level(self) -> None:
        out = dumps({"b": {"z": 1, "a": 2}, "a": [{"y": 1, "x": 2}]}, sort_keys=True)

        assert out == b'{"a":[{"x":2,"y":1}],"b":{"a":2,"z":1}}'

    def test_mixed_key_types_still_have_one_canonical_form(self) -> None:
        one = {1: "a", "b": "c", None: "d", False: "e", 2.5: "f"}
        two = dict(reversed(list(one.items())))

        assert dumps(one, sort_keys=True) == dumps(two, sort_keys=True)
        assert json.loads(dumps(one, sort_keys=True)) == {
            "1": "a",
            "b": "c",
            "null": "d",
            "false": "e",
            "2.5": "f",
        }

    def test_non_text_keys_are_written_without_sorting_too(self) -> None:
        assert json.loads(dumps({1: "a", 2.5: "b", None: "c", False: "d"})) == {
            "1": "a",
            "2.5": "b",
            "null": "c",
            "false": "d",
        }

    def test_keys_that_are_dates_and_ids_are_text(self) -> None:
        uid = uuid.UUID(int=7)
        out = json.loads(
            dumps({datetime.date(2026, 1, 2): 1, uid: 2, Colour.RED: 3}, sort_keys=True)
        )

        assert out == {"2026-01-02": 1, str(uid): 2, "red": 3}

    @pytest.mark.parametrize("sort_keys", [False, True])
    def test_a_key_nothing_can_turn_into_text_is_a_type_error(
        self, sort_keys: bool
    ) -> None:
        with pytest.raises(TypeError):
            dumps({(1, 2): "tuple key"}, sort_keys=sort_keys)

    def test_a_circular_reference_is_not_swallowed(self) -> None:
        loop: list[Any] = []
        loop.append(loop)

        with pytest.raises(ValueError, match="Circular"):
            dumps(loop)

    def test_a_lone_surrogate_cannot_be_encoded(self) -> None:
        with pytest.raises(UnicodeEncodeError):
            dumps("\ud800")


class TestLoads:
    @pytest.mark.parametrize(
        "make",
        [
            str,
            lambda s: s.encode(),
            lambda s: bytearray(s.encode()),
            lambda s: memoryview(s.encode()),
        ],
    )
    def test_every_input_type(self, make: Any) -> None:
        assert loads(make('{"k": [1, 2.5, null, "é"]}')) == {"k": [1, 2.5, None, "é"]}

    def test_a_view_is_copied_before_it_is_read(self) -> None:
        buf = bytearray(b'{"k": 1}')
        view = memoryview(buf)
        value = loads(view)
        buf[:] = b"x" * len(buf)

        assert value == {"k": 1}

    def test_a_released_view_is_refused_not_read(self) -> None:
        view = memoryview(bytearray(b"{}"))
        view.release()

        with pytest.raises(ValueError):
            loads(view)

    @pytest.mark.parametrize(
        "text", ["NaN", "Infinity", "-Infinity", '{"x": NaN}', "[Infinity]"]
    )
    def test_non_finite_literals_are_not_json(self, text: str) -> None:
        with pytest.raises(JSONDecodeError):
            loads(text)

    @pytest.mark.parametrize(
        "text",
        ["", "not json", "{", '{"a": 1,}', "[1] [2]", "'single'", "﻿[1]"],
    )
    def test_malformed_documents_raise_the_decode_error(self, text: str) -> None:
        with pytest.raises(JSONDecodeError):
            loads(text)

    def test_invalid_utf8_raises_the_decode_error(self) -> None:
        with pytest.raises(JSONDecodeError, match="UTF-8"):
            loads(b'{"a": "\xff"}')

    def test_utf16_is_not_guessed(self) -> None:
        with pytest.raises(JSONDecodeError):
            loads('{"a": 1}'.encode("utf-16"))

    def test_nesting_past_the_recursion_limit_is_a_decode_error(self) -> None:
        with pytest.raises(JSONDecodeError, match="nested"):
            loads("[" * 200_000 + "]" * 200_000)

    def test_an_integer_past_the_digit_limit_is_a_decode_error(self) -> None:
        with pytest.raises(JSONDecodeError):
            loads("1" * 20_000)

    def test_the_error_is_both_json_and_value_error(self) -> None:
        assert jsoncodec.JSONDecodeError is json.JSONDecodeError
        assert issubclass(JSONDecodeError, ValueError)

    def test_keys_that_look_alike_never_leak_between_documents(self) -> None:
        # The ``orjson`` key cache reused a key on a hash match without comparing
        # the strings. Each call here parses on its own; one document's keys
        # cannot decide another's.
        first = loads('{"alpha": 1, "beta": 2}')
        second = loads('{"beta": 3, "alpha": 4}')

        assert first == {"alpha": 1, "beta": 2}
        assert second == {"beta": 3, "alpha": 4}


class TestRoundTrip:
    def test_what_dumps_writes_loads_reads(self) -> None:
        value = {"a": [1, 2.5, "x", None, True], "b": {"c": "日本"}, "d": []}

        assert loads(dumps(value)) == value
        assert loads(dumps(value, sort_keys=True).decode()) == value
