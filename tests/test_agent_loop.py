from driftpilot.agent.loop import Action, decide


def drive(actions, budget=10):
    choices = iter(actions)
    observations = []

    def model(messages):
        observations.append(str(messages))
        return next(choices)

    result = decide("change", model, lambda a: "secret-token", {"secret-token"}, limit=budget)
    assert all("secret-token" not in obs for obs in observations)
    return result


def act(tool="search", target="Parcel"):
    return Action(tool=tool, path="", target=target, value="")


def test_dynamic_choice_and_finish():
    result = drive([act(), act("references", "load"), act("finish", "ready")])
    assert result.end == "finish"
    assert len(result.trace) == 3
    assert drive([act("stop")]).end == "stop"


def test_tool_budget_and_repeat():
    assert drive([act()], 1).end == "budget"
    assert drive([act()] * 4).end == "repeated"


def test_malformed_and_provider_failure():
    assert drive([None, act("stop")]).end == "stop"
    assert drive([]).end == "provider"
