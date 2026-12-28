FEATURES = ("doorbell", "fridge", "vacuum", "hvac", "ice_maker", "matterbridge")
DOORBELL_FEATURES = {name: name == "doorbell" for name in FEATURES}


def feature_for_event(event):
    if event.startswith("doorbell") or event in {"ring_talk_probe", "ring_agent_test", "ring_conversation_test", "ring_stt_compare", "ring_reply_benchmark", "ring_eleven_agent_setup", "ring_eleven_agent_probe", "ring_eleven_agent_test"}:
        return "doorbell"
    return event if event in FEATURES else None
