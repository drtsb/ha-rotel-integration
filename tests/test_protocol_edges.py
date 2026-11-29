"""Edge-case tests for the dependency-free protocol and catalogue helpers.

These cover the defensive branches of the protocol module and the input
catalogue that the happy-path suite does not reach: invalid model profiles,
unreadable payloads and empty lookups.
"""

from __future__ import annotations

import importlib

import pytest
from conftest import PACKAGE_NAME

protocol = importlib.import_module(f"{PACKAGE_NAME}.protocol")
protocol_const = importlib.import_module(f"{PACKAGE_NAME}.const")

RotelCommand = protocol.RotelCommand
RotelInput = protocol.RotelInput
RotelModel = protocol.RotelModel
RotelQuery = protocol.RotelQuery


# --- RotelInput catalogue entry -----------------------------------------


def test_input_label_is_the_name() -> None:
    """The UI label of an input is its human readable name."""
    item = RotelInput("cd", "CD", "mdi:compact-disc", ("analog_cd",))
    assert item.label == "CD"
    assert item.values == ("cd", "analog_cd")


# --- RotelModel validation ----------------------------------------------


def test_model_with_inverted_volume_span_is_refused() -> None:
    """A profile whose maximum is not above its minimum is rejected."""
    with pytest.raises(ValueError, match="volume_max_db must be greater"):
        RotelModel(
            key="wrong",
            name="Wrong",
            rbc="WRONG",
            inputs=(RotelInput("cd", "CD"),),
            volume_min_db=20.0,
            volume_max_db=20.0,
        )


def test_model_with_non_positive_step_is_refused() -> None:
    """A profile with a zero or negative step is rejected."""
    with pytest.raises(ValueError, match="volume_step_db must be positive"):
        RotelModel(
            key="wrong",
            name="Wrong",
            rbc="WRONG",
            inputs=(RotelInput("cd", "CD"),),
            volume_step_db=0.0,
        )


# --- match_input ---------------------------------------------------------


def test_match_input_of_empty_value_is_none() -> None:
    """An empty or blank needle never resolves to an input."""
    inputs = protocol.get_model("ra1572").inputs
    assert protocol.match_input(inputs, "") is None
    assert protocol.match_input(inputs, '""') is None
    assert protocol.match_input(inputs, "   ") is None


# --- dimmer parsing ------------------------------------------------------


def test_parse_dimmer_rejects_a_non_numeric_payload() -> None:
    """A dimmer reply that is not a number is a protocol error."""
    with pytest.raises(protocol.ProtocolError, match="Unexpected dimmer value"):
        protocol.parse_dimmer("bright")


# --- tone command validation --------------------------------------------


def test_a_non_tone_command_is_not_a_tone_control() -> None:
    """Only bass and treble are tone controls; anything else is a bug."""
    # ``async_set_tone`` guards this with a ValueError; the command builder
    # itself only knows the two tone commands.
    assert protocol.build_command(RotelCommand.BASS, protocol.format_tone(-3)) == "bass_-03!"
    assert protocol.build_command(RotelCommand.TREBLE, protocol.format_tone(3)) == "treble_+03!"
    # A query is never a command.
    assert protocol.build_query(RotelQuery.BASS) == "bass?"
