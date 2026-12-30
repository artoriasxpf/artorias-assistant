"""A delay starts when the action receipt commits, never at model dispatch."""

from enum import Enum


class ObservationPolicy(str, Enum):
    DIRECT = "direct"
    IMMEDIATE = "immediate"
    SETTLE = "settle"
    EVENT = "event"
    WAIT = "wait"


POLICIES = {
    name: policy
    for policy, names in (
        (ObservationPolicy.DIRECT, "observe screenshot zoom list_surfaces capture"),
        (ObservationPolicy.IMMEDIATE, "move mouse_down key_down key_up"),
        (ObservationPolicy.SETTLE, "click drag mouse_up type type_text keypress select scroll"),
        (ObservationPolicy.EVENT, "open close upload download"),
        (ObservationPolicy.WAIT, "wait"),
    )
    for name in names.split()
}


def delay_ms(action):
    if action.type == "wait":
        return action.duration_ms or 250
    return {ObservationPolicy.SETTLE: 150, ObservationPolicy.EVENT: 500}.get(POLICIES[action.type], 0)
