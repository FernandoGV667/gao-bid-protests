import pytest

from gao_protests import outcome as oc


@pytest.mark.parametrize("text,expected", [
    ("We sustain the protest.", "SUSTAINED"),
    ("We deny the protest.", "DENIED"),
    ("We dismiss the protest.", "DISMISSED"),
    ("We deny the request.", "DENIED"),
    ("We deny the protest and request for reconsideration.", "DENIED"),
    ("We deny the protest in part and dismiss it in part.", "DENIED_IN_PART_DISMISSED_IN_PART"),
    ("We sustain the protest in part and deny it in part.", "SUSTAINED_IN_PART"),
    ("We grant the request.", "GRANTED"),
    ("We grant the request in part.", "GRANTED_IN_PART"),
    ("We modify our recommendation.", "MODIFIED"),
    ("We affirm our prior decision.", "AFFIRMED"),
    ("The protest is sustained.", "SUSTAINED"),
    ("The protest is denied.", "DENIED"),
    ("The protests are dismissed.", "DISMISSED"),
    ("The protest is denied in part and dismissed in part.", "DENIED_IN_PART_DISMISSED_IN_PART"),
    ("The request for reconsideration is denied.", "DENIED"),
    ("The agency evaluated proposals under FAR part 15.", None),
])
def test_classify(text, expected):
    assert oc.classify(text) == expected


def test_fallback_chain_order():
    # 1) listing status wins
    assert oc.resolve("We sustain the protest.", "We deny the protest.")[0] == "SUSTAINED"
    # 2) highlights tail when listing status is missing/unhelpful
    assert oc.resolve("", "Protester challenges the award. We deny the protest.") == ("DENIED", "We deny the protest.")
    # 3) closing paragraphs, searched from the end (signature ignored)
    closing = ["We recommend that the agency reimburse costs.", "The protest is sustained.", "Jane Doe General Counsel"]
    assert oc.resolve(None, "Highlights without a decision sentence.", closing) == (
        "SUSTAINED", "The protest is sustained.")
    # 4) digest (mixed items -> partial)
    digest = "1. Protest that the evaluation was unreasonable is denied. 2. Protest of the price analysis is sustained."
    assert oc.resolve(None, None, [], digest)[0] == "SUSTAINED_IN_PART"
    assert oc.resolve(None, None, None, None) == ("UNKNOWN", None)
