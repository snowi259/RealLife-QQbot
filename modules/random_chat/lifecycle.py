# -*- coding: utf-8 -*-
"""Small lifecycle helper shared by random-chat scheduling and sleep handling."""

import random


def force_wake_nap(bot_state, now, awake_min_minutes, awake_max_minutes, rng=random):
    """Wake a Bot only from a random nap; never override fixed night sleep."""
    if not isinstance(bot_state, dict):
        return False
    if bot_state.get("status") != "sleeping" or bot_state.get("sleep_kind") != "nap":
        return False
    bot_state["status"] = "awake"
    bot_state["sleep_kind"] = None
    bot_state["sleep_until"] = 0.0
    bot_state["just_woke"] = False
    bot_state["wake_override_until"] = 0.0
    bot_state["next_nap_at"] = float(now) + rng.uniform(
        float(awake_min_minutes), float(awake_max_minutes)
    ) * 60.0
    return True
