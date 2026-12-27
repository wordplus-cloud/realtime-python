"""The package against the conformance vectors (spec/vectors.json, @wordplus/realtime's scripts/vectors.php), and as
the browser uses its routes: what @wordplus/realtime's server part answers, case for case with its test/server.test.ts."""

import asyncio
import base64
import hashlib
import hmac
import json
import os
import pathlib
import random
import re
import tempfile
import time
import warnings

import pytest

from wordplus_realtime import FileDeliveries, Keys, Patterns, Realtime, RealtimeError, day_of, valid_label, valid_pattern, valid_room
from wordplus_realtime.keys import base64url
from wordplus_realtime.realtime import FILES_DIR, MAX_HISTORY_DAYS

V = json.loads((pathlib.Path(__file__).parent.parent / "spec" / "vectors.json").read_text())
API = "https://rest.example.test"

keys = Keys(V["local_key"])


def app(sent=None, answer=None, **options):
    """An app whose requests to the realtime server are recorded in ``sent`` and answered by ``answer(path)``."""

    def http(method, url, headers, body):
        path = url[len(API) :]
        if sent is not None:
            sent.append({"method": method, "url": url, "path": path, "headers": headers, "raw": body, "body": None if body is None else json.loads(body)})
        return 200, json.dumps({"ok": True} if answer is None else answer(path)).encode()

    defaults = {"api": API, "profile": lambda user: {"name": "User " + str(user), "avatar": "https://example.com/" + str(user) + ".png"}, "http": http}
    return Realtime(V["site"], V["secret"], V["local_key"], **{**defaults, **options})


def claims(token, label):
    """A token's claims, after checking its signature with the key it should be signed with."""
    header, payload, signature = token.split(".")
    key = hmac.new(V["secret"].encode(), label.encode(), hashlib.sha256).digest()
    assert base64url(hmac.new(key, (header + "." + payload).encode(), hashlib.sha256).digest()) == signature
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


class Store:
    def __init__(self):
        self.values = {}

    def get(self, name):
        return self.values.get(name)

    def set(self, name, generation):
        self.values[name] = generation


def test_the_vectors_keys_call_key_sealed_values_media_keys_and_proofs():
    for case in V["keys"]:
        assert keys.entry(case["label"]) == case["entry"]
    assert keys.key("profile-hash").hex() == V["profile_hash_key"]
    assert app().call_key(V["call_key"]["id"], V["call_key"]["caller"], V["call_key"]["callee"]) == V["call_key"]["key"]

    for case in V["sealed"]:
        assert keys.seal(case["plain"], case["label"], bytes.fromhex(case["nonce_hex"])) == case["sealed"]
        assert keys.open(case["sealed"]) == case["plain"]

    first = V["sealed"][0]
    assert keys.open(first["sealed"].replace(first["label"], "ch:order:43:1")) is None
    assert Keys("0" * 64).open(first["sealed"]) is None

    for media in V["media"]:
        assert keys.media(media["what"]) == media["key"]
    for proof in V["proofs"]:
        assert keys.proof(proof["what"]) == proof["proof"]


def test_an_emit_is_signed_as_the_vectors_say():
    sent = []
    app(sent).to("orders").emit("updated", {"status": "paid"})

    request = sent[0]
    assert request["path"] == V["emit"]["path"]
    assert request["raw"].decode() == V["emit"]["body"]
    assert request["headers"]["X-WordPlus-Site"] == V["site"]
    key = hmac.new(V["secret"].encode(), b"wordplus-realtime publish v1", hashlib.sha256).digest()
    assert key.hex() == V["derived"]["publish"]
    sign = lambda timestamp: hmac.new(key, (timestamp + "\nPOST\n" + V["emit"]["path"] + "\n" + hashlib.sha256(V["emit"]["body"].encode()).hexdigest()).encode(), hashlib.sha256).hexdigest()  # noqa: E731
    assert request["headers"]["X-WordPlus-Signature"] == sign(request["headers"]["X-WordPlus-Timestamp"])
    assert sign(V["emit"]["timestamp"]) == V["emit"]["signature"]


def test_a_local_key_must_be_64_hex_and_the_credentials_given():
    with pytest.raises(ValueError):
        Realtime(V["site"], V["secret"], "short")
    with pytest.raises(ValueError):
        Realtime("", V["secret"], V["local_key"])


def test_patterns_match_a_rooms_parts_the_rule_with_most_of_its_own_characters_deciding():
    p = Patterns()
    p.add("chat:{a}:{b}", "chat")
    p.add("chat:{a}:support", "support")
    p.add("order:{id}", "order")
    p.add("order.{id}", "laravel")
    p.add("{any}", "fallback")

    assert p.match("chat:34:42") == {"pattern": "chat:{a}:{b}", "value": "chat", "params": {"a": "34", "b": "42"}}
    assert p.match("chat:34:support")["value"] == "support"
    assert p.match("order:42")["params"] == {"id": "42"}
    assert p.match("order.42")["value"] == "laravel"
    assert p.match("order:42:x") is None
    assert p.match("news")["value"] == "fallback"
    with pytest.raises(ValueError, match="not a pattern"):
        p.add("bad pattern", "x")


def test_a_name_with_a_newline_at_its_end_is_refused_as_node_refuses_it():
    # Python's $ also matches before a newline at the end, so these went to the rule, as Node's `bad_room` shows they mustn't.
    realtime = app()
    asked = []
    realtime.room("order:{id}", lambda user, p: asked.append(p["id"]) or True)
    realtime.streams("show:{id}", lambda user, p: "viewer")

    assert not valid_room("order:42\n")
    assert not valid_pattern("order:{id}\n")
    assert not valid_label("d:1\n")
    assert realtime.authorize(["order:42\n"], 42)["denied"] == {"order:42\n": "bad_room"}
    assert asked == []
    assert realtime.authorize_call({"stream": "show:1\n"}, 42) == {"denied": "bad_request"}


def test_the_auth_route_signs_one_token_for_the_rooms_allowed_with_their_options_and_keys():
    realtime = app()
    realtime.room("order:{id}", lambda user, p: user == 42 and p["id"] == "42", history=20)
    realtime.room(
        "chat:{a}:{b}",
        lambda user, p: {"info": {"name": "Ben", "role": "Customer"}} if str(user) in (p["a"], p["b"]) else False,
        presence=True, history={"last": 500, "days": 7}, emit=["message", "typing"], webhook=["message"],
    )
    realtime.room("news", public=True, count=True)
    realtime.room("board:{id}", lambda user: {"readOnly": True} if user == 42 else True, emit="*")

    grant = realtime.authorize(["order:42", "chat:34:42", "news", "board:1", "order:43", "nobody:1", "bad room", "order:42"], 42)
    assert grant["denied"] == {"order:43": "forbidden", "nobody:1": "no_rule", "bad room": "bad_room"}

    c = claims(grant["token"], "wordplus-realtime channels v1")
    assert (c["iss"], c["aud"], c["sub"]) == (V["site"], "wordplus-realtime", "42")
    assert c["r"] == {
        "order:42": {"h": [20, MAX_HISTORY_DAYS]},
        "chat:34:42": {"p": 1, "h": [500, MAX_HISTORY_DAYS], "e": ["message", "typing"], "w": ["message"]},
        "news": {"c": 1},
        "board:1": {"e": "*", "ro": 1},
    }
    assert c["exp"] - c["iat"] == 21600
    assert json.loads(keys.open(c["infos"]["chat:34:42"])) == {"name": "Ben", "role": "Customer"}

    # The sealed rooms' keys come with the token; a public room is not sealed.
    assert grant["keys"] == [keys.entry("ch:order:42:1"), keys.entry("ch:chat:34:42:1"), keys.entry("ch:board:1:1")]
    assert json.dumps(realtime.authorize([], 7)) == '{"denied": {}}'


def test_a_rooms_history_takes_any_number_rounded_down_as_node_does():
    realtime = app()
    realtime.room("a:{id}", lambda user: True, history=20.9)
    realtime.room("b:{id}", lambda user: True, history=20.0)

    c = claims(realtime.authorize(["a:1", "b:1"], 42)["token"], "wordplus-realtime channels v1")
    assert [c["r"]["a:1"]["h"][0], c["r"]["b:1"]["h"][0]] == [20, 20]


def test_a_room_token_says_when_the_webhook_hears_room_occupied_and_room_vacated_at_once_never_or_after_up_to_60_seconds():
    realtime = app()
    realtime.room("a:{id}", lambda user: True, webhook="*")
    realtime.room("b:{id}", lambda user: True, occupancy=True)
    realtime.room("c:{id}", lambda user: True, occupancy=False)
    realtime.room("d:{id}", lambda user: True, occupancy=20)
    realtime.room("e:{id}", lambda user: True, occupancy=600)
    realtime.room("f:{id}", lambda user: True, occupancy=0)
    # A bool is an int in Python: 1 is a second, never True's "at once". A part of a second is rounded down.
    realtime.room("g:{id}", lambda user: True, occupancy=1)
    realtime.room("h:{id}", lambda user: True, occupancy=2.9)
    realtime.room("i:{id}", lambda user: True, occupancy=float("nan"))
    realtime.room("j:{id}", public=True, occupancy=-5)
    # A rule that narrows the room for one user keeps it.
    realtime.room("k:{id}", lambda user: {"emit": ["typing"], "readOnly": True}, emit="*", occupancy=20)

    r = claims(realtime.authorize([n + ":1" for n in "abcdefghijk"], 42)["token"], "wordplus-realtime channels v1")["r"]
    assert "o" not in r["a:1"] and "o" not in r["b:1"] and "o" not in r["i:1"]
    assert [r[n + ":1"]["o"] for n in "cdefghjk"] == [0, 20, 60, 0, 1, 2, 0, 20]
    assert r["k:1"]["e"] == ["typing"] and r["k:1"]["ro"] == 1
    # The option alone declares a room: it needs a rule then, as any other option does.
    with pytest.raises(ValueError):
        realtime.room("lobby", occupancy=10)


def test_a_rooms_history_keeps_a_part_of_a_day_and_the_cloud_limit_when_days_is_missing_or_not_above_0():
    realtime = app()
    realtime.room("a:{id}", lambda user: True, history={"last": 30, "days": 0.002})
    realtime.room("b:{id}", lambda user: True, history={"last": 30, "days": "0.002"})
    realtime.room("c:{id}", lambda user: True, history={"last": 30})
    realtime.room("d:{id}", lambda user: True, history={"last": 30, "days": 0})
    realtime.room("e:{id}", lambda user: True, history={"last": 30, "days": 1})

    # The realtime server refuses a room whose history keeps 0 days, so `days` 0.002 must stay 0.002.
    c = claims(realtime.authorize(["a:1", "b:1", "c:1", "d:1", "e:1"], 42)["token"], "wordplus-realtime channels v1")
    assert c["r"] == {
        "a:1": {"h": [30, 0.002]},
        "b:1": {"h": [30, 0.002]},
        "c:1": {"h": [30, MAX_HISTORY_DAYS]},
        "d:1": {"h": [30, MAX_HISTORY_DAYS]},
        "e:1": {"h": [30, MAX_HISTORY_DAYS]},
    }


def test_nobody_gets_presence_a_public_room_needs_no_rule_and_info_stays_plain_when_sealing_is_off():
    realtime = app(seal=False)
    realtime.room("lobby", lambda user: True, presence=True)
    realtime.room("product:{id}", public=True, count=True)

    assert realtime.authorize(["lobby"], None)["denied"] == {"lobby": "forbidden"}
    assert "sub" not in claims(realtime.authorize(["product:7"], None)["token"], "wordplus-realtime channels v1")

    many = realtime.authorize(["product:" + str(i) for i in range(101)], 7)
    assert many["denied"] == {"product:100": "too_many"}

    plain = claims(realtime.authorize(["lobby"], 7)["token"], "wordplus-realtime channels v1")
    assert plain["info"] == {"name": "User 7", "avatar": "https://example.com/7.png"}
    assert "infos" not in plain
    assert "keys" not in realtime.authorize(["lobby"], 7)


def test_patterns_take_pair_as_the_two_people_a_name_holds_weighing_what_a_b_weighs():
    p = Patterns()
    p.add("chat:{pair}", "pair")
    p.add("chat:{a}:{b}", "parts")
    p.add("chat:{id}", "one")

    assert p.match("chat:34:42") == {"pattern": "chat:{pair}", "value": "pair", "params": {"pair": "34:42"}}
    assert p.match("chat:7")["value"] == "one"
    assert p.match("chat:34:42:56") is None
    with pytest.raises(ValueError, match="one pair"):
        p.add("x:{pair}:{pair}", "x")


def test_a_room_of_pair_lets_in_the_two_people_its_name_holds_with_no_rule_and_nobody_else():
    realtime = app()
    assert realtime.room("chat:{pair}", history=50, emit=["message"]) is realtime

    assert realtime.may_join("chat:34:42", 34) is True
    assert realtime.may_join("chat:34:42", "42") is True
    assert realtime.may_join("chat:34:42", 7) is False
    assert realtime.may_join("chat:34:42", None) is False
    assert realtime.may_join("chat:42:42", 42) is False

    grant = realtime.authorize(["chat:34:42"], 42)
    assert claims(grant["token"], "wordplus-realtime channels v1")["r"]["chat:34:42"]["e"] == ["message"]

    assert realtime.room("dm:{pair}") is realtime
    assert realtime.may_join("dm:user_2abc:user_9xyz", "user_9xyz") is True


def test_a_room_of_pair_asks_the_apps_rule_only_about_the_two_told_who_the_other_is():
    asked = []

    def rule(user, params, room):
        asked.append((user, params, room))
        return params["other"] != "34"

    realtime = app().room("chat:{pair}", rule)

    assert realtime.may_join("chat:34:42", 7) is False
    assert asked == []

    assert realtime.may_join("chat:34:42", 42) is False
    assert asked == [(42, {"pair": "34:42", "other": "34"}, "chat:34:42")]
    assert realtime.may_join("chat:34:42", 34) is True

    # A rule of fewer arguments still works, as every rule does here.
    assert app().room("dm:{pair}", lambda user: user == 34).may_join("dm:34:42", 34) is True


def made_call(token):
    """What a call token holds."""
    return json.loads(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)))


def test_a_call_token_signs_the_call_keeping_from_the_realtime_server_what_is_the_pages_alone():
    realtime = app()
    made = made_call(realtime.call_token(42, 34))
    signed = claims(made["token"], "wordplus-realtime calls v1")

    assert signed["aud"] == "wordplus-realtime call"
    assert signed["call"] == "call:" + made["id"]
    assert (signed["id"], signed["sub"], signed["role"], signed["type"], signed["to"]) == (made["id"], 42, "caller", "video", 34)
    assert made["pair"] == [42, 34]
    assert made["key"] == realtime.call_key(made["id"], 42, 34)

    seen = json.dumps(signed)
    for secret in (made["key"], made["media_key"], made["member"], "_ring", "User 42"):
        assert secret not in seen


def test_a_call_token_takes_a_type_a_name_and_what_the_person_called_is_told():
    made = made_call(app(seal=False).call_token("user_2abc", 34, type="audio", name="support:17", info={"name": "Ann"}))
    signed = claims(made["token"], "wordplus-realtime calls v1")

    assert (signed["call"], signed["sub"], signed["type"], signed["info"]["name"]) == ("support:17", "user_2abc", "audio", "Ann")
    assert isinstance(signed["info"]["_ring"], str)


def test_the_person_rung_answers_a_call_token_with_its_proof_and_no_rule_and_nobody_else_does():
    realtime = app(seal=False)
    made = made_call(realtime.call_token(42, 34))
    ring = claims(made["token"], "wordplus-realtime calls v1")["info"]["_ring"]
    answering = {"call": made["call"], "id": made["id"], "role": "callee", "type": "video"}

    answer = realtime.authorize_call({**answering, "from": 42, "ring": ring}, 34)
    signed = claims(answer["token"], "wordplus-realtime calls v1")
    assert (signed["sub"], signed["role"]) == (34, "callee")
    assert (answer["key"], answer["media_key"], answer["pair"]) == (made["key"], made["media_key"], [42, 34])

    assert realtime.authorize_call({**answering, "from": 42, "ring": "A" * 43}, 34) == {"denied": "forbidden"}
    assert realtime.authorize_call({**answering, "from": 42, "ring": ring}, 56) == {"denied": "forbidden"}
    assert realtime.authorize_call({**answering, "from": 56, "ring": ring}, 34) == {"denied": "forbidden"}
    assert realtime.authorize_call({**answering, "from": 42}, 34) == {"denied": "forbidden"}


def test_a_call_token_is_the_only_way_to_start_a_call_with_no_rule_and_its_proof_renews_it_for_its_holder_alone():
    realtime = app()
    assert realtime.authorize_call({"call": "call:anything", "id": "abcDEF123_-xyz", "role": "caller", "to": 56, "type": "video"}, 42) == {"denied": "forbidden"}

    made = made_call(realtime.call_token(42, 34))
    renewing = {"call": made["call"], "id": made["id"], "role": "caller", "to": 34, "type": "video", "member": made["member"]}

    assert realtime.authorize_call(renewing, 42)["media_key"] == made["media_key"]
    assert realtime.authorize_call(renewing, 56) == {"denied": "forbidden"}
    assert realtime.authorize_call({**renewing, "to": 56}, 42) == {"denied": "forbidden"}

    # Being in a call brings nobody new into it.
    adding = {"call": made["call"], "id": "anotherAttempt1", "role": "caller", "to": 56, "type": "video", "group": made["id"], "pair": made["pair"], "member": made["member"]}
    assert realtime.authorize_call(adding, 42) == {"denied": "forbidden"}


def test_a_call_token_refuses_what_cant_be_a_call():
    realtime = app()
    for user, to, options in ((42, 42, {}), (42, "has a space", {}), (42, 34, {"name": "has a space"})):
        with pytest.raises(ValueError, match="wordplus-realtime"):
            realtime.call_token(user, to, **options)


def call_ref(made, member=None):
    return base64url(json.dumps({"id": made["id"], "name": made["call"], "type": made["type"], "pair": made["pair"], "member": member or made["member"]}).encode())


def test_a_call_token_with_into_rings_someone_into_a_call_of_this_user_and_they_answer_with_its_proof():
    realtime = app()
    first = made_call(realtime.call_token(42, 34, type="audio"))
    made = made_call(realtime.call_token(42, 56, into=call_ref(first)))
    signed = claims(made["token"], "wordplus-realtime calls v1")

    assert (signed["call"], signed["sub"], signed["role"], signed["to"], signed["type"], signed["group"]) == (first["call"], 42, "caller", 56, "audio", first["id"])
    assert made["pair"] == [42, 34]
    assert made["id"] != first["id"]

    answer = realtime.authorize_call({"call": first["call"], "id": made["id"], "role": "callee", "from": 42, "type": "audio", "group": first["id"], "pair": [42, 34], "ring": made["ring"]}, 56)
    assert claims(answer["token"], "wordplus-realtime calls v1")["sub"] == 56
    assert answer["media_key"] == first["media_key"]


def test_a_call_token_with_into_refuses_someone_not_in_the_call():
    realtime = app()
    first = made_call(realtime.call_token(42, 34))
    for user, into in ((77, call_ref(first)), (42, call_ref(first, "A" * 43)), (42, "nothing")):
        with pytest.raises(ValueError, match="a call this user is in"):
            realtime.call_token(user, 56, into=into)


def test_a_group_call_token_signs_a_place_in_the_call_as_asked_with_no_rule():
    realtime = app()
    made = made_call(realtime.group_call_token(42, "class:7", type="audio", publish=False, hidden=True))
    signed = claims(made["token"], "wordplus-realtime calls v1")

    assert (signed["aud"], signed["room"], signed["sub"], signed["type"], signed["publish"], signed["subscribe"], signed["admin"], signed["hidden"]) == ("wordplus-realtime room", "class:7", 42, "audio", False, True, False, True)
    assert (made["room"], made["user"]) == ("class:7", 42)
    assert "media_key" not in made and "host" not in made and "recorder" not in made

    # Encrypted, everyone gets the same key, which the realtime server never sees.
    ann = made_call(realtime.group_call_token(42, "meeting:7", encrypt=True))
    assert ann["media_key"] == made_call(realtime.group_call_token(34, "meeting:7", encrypt=True))["media_key"]
    assert ann["media_key"] not in json.dumps(claims(ann["token"], "wordplus-realtime calls v1"))

    # Nobody goes around the app through the SDK's own route.
    assert realtime.authorize_call({"room": "class:7", "type": "video"}, 42) == {"denied": "forbidden"}


def test_a_group_call_token_holds_the_recorder_proof_while_recording_is_unavailable():
    held = app([], lambda path: {"ok": True})
    assert "recorder" not in made_call(held.group_call_token(42, "class:7", admin=True))
    assert "recorder" not in made_call(held.group_call_token(34, "class:7", record=True))


def test_a_group_call_tokens_host_acts_through_the_sdks_route_with_its_proof_and_nobody_else(monkeypatch):
    # The switch on: the old answer.
    monkeypatch.setattr("wordplus_realtime.realtime.RECORDING_AVAILABLE", True)
    sent = []
    realtime = app(sent, lambda path: {"ok": True, "muted": True, "recording": {"id": "rec123456", "state": "recording"}, "id": "rec123456", "state": "recording"})
    host = made_call(realtime.group_call_token(42, "class:7", admin=True))
    ask = {"moderate": "class:7", "act": "mute", "user": 34}

    assert realtime.authorize_call({**ask, "host": host["host"]}, 42) == {"done": True}

    before = len(sent)
    assert realtime.authorize_call({**ask, "user": 42, "host": host["host"]}, 34) == {"denied": "forbidden"}
    assert realtime.authorize_call({**ask, "moderate": "class:8", "host": host["host"]}, 42) == {"denied": "forbidden"}
    assert realtime.authorize_call({**ask, "host": {"until": host["host"]["until"], "proof": "A" * 43}}, 42) == {"denied": "forbidden"}
    assert realtime.authorize_call(ask, 42) == {"denied": "forbidden"}
    assert realtime.authorize_call({**ask, "host": {"until": 1000, "proof": host["host"]["proof"]}}, 42) == {"denied": "forbidden"}
    assert len(sent) == before

    # Recording, with a host's proof, or when told.
    assert realtime.authorize_call({"call": "class:7", "record": "start"}, 42) == {"denied": "forbidden"}
    assert "recording" in realtime.authorize_call({"call": "class:7", "record": "start", "recorder": host["recorder"]}, 42)
    assert "recorder" not in made_call(realtime.group_call_token(42, "class:7", admin=True, record=False))
    assert "recorder" in made_call(realtime.group_call_token(34, "class:7", record=True))

    # A rule that owns the name decides, whatever proof a page holds.
    realtime.group_calls("class:{id}", lambda user, p: True)
    assert realtime.authorize_call({**ask, "host": host["host"]}, 42) == {"denied": "forbidden"}


def test_a_stream_token_signs_who_they_are_as_asked_with_no_rule_and_a_visitor_can_only_watch():
    realtime = app()

    def grant(token):
        payload = made_call(token)["token"].split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))

    host = grant(realtime.stream_token(42, "show:7", role="host", src=["camera"], quality="720p", settings={"reactions": True, "people": "all", "stage": False, "chat": {"offline": "closed", "links": False, "fresh": True}}))
    assert (host["str"], host["role"], host["sub"], host["name"], host["src"], host["q"], host["reactions"], host["people"], host["stage"], host["offline"], host["links"], host["fresh"]) == ("show:7", "host", "42", "User 42", ["camera"], "720p", True, "all", False, "closed", False, True)
    assert host["exp"] - host["iat"] == 600

    viewer = grant(realtime.stream_token(42, "show:7"))
    assert (viewer["role"], viewer["sub"]) == ("viewer", "42")
    visitor = grant(realtime.stream_token(None, "show:7"))
    assert visitor["role"] == "viewer" and "sub" not in visitor
    assert grant(realtime.stream_token(42, "show:7", mod=True))["mod"] is True

    with pytest.raises(ValueError, match="can only be a viewer"):
        realtime.stream_token(None, "show:7", role="host")
    with pytest.raises(ValueError, match="not a name"):
        realtime.stream_token(42, "has_underscore")

    assert realtime.authorize_call({"stream": "show:7"}, 42) == {"denied": "forbidden"}


def test_a_call_of_pair_lets_the_two_call_each_other_with_no_rule_and_nobody_else():
    realtime = app()
    assert realtime.calls("support:{pair}") is realtime

    def ask(to):
        return {"call": "support:34:42", "id": "abcDEF123_-xyz", "role": "caller", "to": to, "type": "video"}

    assert "token" in realtime.authorize_call(ask(34), 42)
    assert "token" in realtime.authorize_call(ask(42), 34)
    assert "token" in realtime.authorize_call({"call": "support:34:42", "id": "abcDEF123_-xyz", "role": "callee", "from": 34}, 42)

    # Someone else calling either of them, and either of them calling someone else, as a third person added would.
    assert realtime.authorize_call(ask(34), 7) == {"denied": "forbidden"}
    assert realtime.authorize_call(ask(7), 42) == {"denied": "forbidden"}


def test_a_call_of_pair_asks_the_apps_rule_only_about_the_two():
    asked = []

    def rule(user, with_user, params, call, side):
        asked.append((user, with_user, params, call, side))
        return user == 42

    realtime = app().calls("support:{pair}", rule)

    def ask(to):
        return {"call": "support:34:42", "id": "abcDEF123_-xyz", "role": "caller", "to": to, "type": "video"}

    assert realtime.authorize_call(ask(34), 7) == {"denied": "forbidden"}
    assert asked == []

    assert "token" in realtime.authorize_call(ask(34), 42)
    assert asked == [(42, 34, {"pair": "34:42"}, "support:34:42", {"role": "caller"})]
    assert realtime.authorize_call(ask(42), 34) == {"denied": "forbidden"}


@pytest.mark.parametrize(
    "declare, message",
    [
        (lambda r: r.room("chat:{pair}", public=True), r"take `\{pair\}` off"),
        (lambda r: r.group_calls("team:{pair}", lambda user: True), "not a group call"),
        (lambda r: r.streams("show:{pair}", lambda user: "host"), "not a live stream"),
        (lambda r: r.calls("support:{pair}", lambda user: True, people=lambda user: []), "only ever those two"),
        (lambda r: r.calls("support:{id}"), "needs a rule"),
    ],
)
def test_pair_is_refused_where_it_means_nothing(declare, message):
    with pytest.raises(ValueError, match=message):
        declare(app())


def test_a_room_needs_a_rule_and_a_public_room_has_no_members():
    realtime = app()
    with pytest.raises(ValueError, match="needs a rule"):
        realtime.room("order:{id}")
    with pytest.raises(ValueError, match="public room"):
        realtime.room("lobby", public=True, presence=True)


def test_every_page_gets_a_grant_for_the_public_rooms_made_once_and_again_before_it_runs_out():
    now = [1791676800]
    realtime = app(now=lambda: now[0])
    realtime.room("product:{id}", public=True, count=True)
    realtime.room("scores", public=True, history=10)
    realtime.room("order:{id}", lambda user: True)

    [grant] = realtime.public_grants()
    assert grant["rooms"] == ["product:{id}", "scores"]
    c = claims(grant["token"], "wordplus-realtime channels v1")
    assert c["r"] == {"product:{id}": {"c": 1}, "scores": {"h": [10, MAX_HISTORY_DAYS]}}
    assert "sub" not in c
    assert realtime.public_grants()[0]["token"] == grant["token"]
    assert realtime.config(None)["grants"] == [grant]

    now[0] += 19800
    assert realtime.public_grants()[0]["token"] != grant["token"]
    assert app().public_grants() == []


def test_the_calls_route_signs_a_line_each_side_of_a_call_and_a_place_in_a_group_call():
    realtime = app()
    realtime.calls("support:{a}:{b}", lambda user, with_user, p: p["a"] in (str(user), str(with_user)))
    realtime.group_calls("meeting:{id}", lambda user: {"admin": user == 1, "info": {"name": "Agent"}})

    line = claims(realtime.authorize_call({"line": True}, 42)["token"], "wordplus-realtime calls v1")
    assert (line["aud"], line["sub"]) == ("wordplus-realtime line", 42)

    caller = realtime.authorize_call({"call": "support:42:34", "id": "abcDEF123_-xyz", "role": "caller", "to": 34, "type": "audio"}, 42)
    c = claims(caller["token"], "wordplus-realtime calls v1")
    assert {k: c[k] for k in ("call", "id", "sub", "role", "type", "to")} == {"call": "support:42:34", "id": "abcDEF123_-xyz", "sub": 42, "role": "caller", "type": "audio", "to": 34}
    assert json.loads(keys.open(c["info"])) == {"name": "User 42", "avatar": "https://example.com/42.png"}
    assert caller["key"] == V["call_key"]["key"]

    callee = realtime.authorize_call({"call": "support:42:34", "id": "abcDEF123_-xyz", "role": "callee", "from": "42"}, "34")
    assert callee["key"] == V["call_key"]["key"]

    room = claims(realtime.authorize_call({"room": "meeting:daily"}, 1)["token"], "wordplus-realtime calls v1")
    assert {k: room[k] for k in ("room", "publish", "subscribe", "admin", "hidden")} == {"room": "meeting:daily", "publish": True, "subscribe": True, "admin": True, "hidden": False}
    assert room["info"].startswith("d:" + str(day_of()) + ":1.")


def test_the_calls_rule_hears_which_side_asks_so_a_user_may_answer_calls_they_may_not_place():
    # Pro members place calls, anyone answers them (an SDK review, 2026-10-14).
    asked = []
    realtime = app()

    def rule(user, with_user, p, call, side):
        asked.append([user, side["role"]])
        return side["role"] == "callee" or user == "user_ann"

    realtime.calls("dm:{a}:{b}", rule)
    # A rule of three arguments, as before, still works.
    realtime.calls("help:{id}", lambda user, with_user, p: True)

    assert "token" in realtime.authorize_call({"call": "dm:user_ann:user_cara", "id": "abcdefgh", "role": "caller", "to": "user_cara"}, "user_ann")
    assert "token" in realtime.authorize_call({"call": "dm:user_ann:user_cara", "id": "abcdefgh", "role": "callee", "from": "user_ann"}, "user_cara")
    assert realtime.authorize_call({"call": "dm:user_ann:user_cara", "id": "ijklmnop", "role": "caller", "to": "user_ann"}, "user_cara") == {"denied": "forbidden"}
    assert asked == [["user_ann", "caller"], ["user_cara", "callee"], ["user_cara", "caller"]]
    assert "token" in realtime.authorize_call({"call": "help:1", "id": "abcdefgh", "role": "caller", "to": 2}, 1)


def test_the_calls_route_refuses_nobody_an_id_with_a_space_what_nobody_owns_and_what_isnt_a_request():
    realtime = app()
    realtime.calls("support:{id}", lambda user: True)

    assert realtime.authorize_call({"line": True}, None) == {"denied": "no_user"}
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        assert realtime.authorize_call({"line": True}, "ann smith") == {"denied": "no_user"}
        assert realtime.authorize_call({"line": True}, "a" * 65) == {"denied": "no_user"}
    # An id of text is a user like any other, and one of digits a number.
    assert claims(realtime.authorize_call({"line": True}, "user_2abc")["token"], "wordplus-realtime calls v1")["sub"] == "user_2abc"
    assert claims(realtime.authorize_call({"line": True}, "42")["token"], "wordplus-realtime calls v1")["sub"] == 42
    assert realtime.authorize_call({"call": "sales:1", "id": "abcdefgh", "role": "caller", "to": 2}, 1) == {"denied": "forbidden"}
    assert realtime.authorize_call({"room": "meeting:1"}, 1) == {"denied": "forbidden"}
    assert realtime.authorize_call({"call": "support:1", "id": "short", "role": "caller", "to": 2}, 1) == {"denied": "bad_request"}
    assert realtime.authorize_call({"call": "support:1", "id": "abcdefgh", "role": "caller", "to": 1}, 1) == {"denied": "bad_request"}
    assert realtime.authorize_call({"room": "bad room"}, 1) == {"denied": "bad_request"}


def test_a_call_gives_both_sides_its_rooms_key_its_pair_and_each_ones_proof_of_being_in_it():
    realtime = app()
    realtime.calls("support-42", lambda user: True)

    caller = realtime.authorize_call({"call": "support-42", "id": "abcDEF123_-xyz", "role": "caller", "to": 34}, 42)
    callee = realtime.authorize_call({"call": "support-42", "id": "abcDEF123_-xyz", "role": "callee", "from": 42}, 34)

    assert [caller["media_key"], callee["media_key"]] == [V["media"][0]["key"]] * 2
    assert [caller["pair"], callee["pair"]] == [[42, 34], [42, 34]]
    assert caller["member"] == V["proofs"][0]["proof"]
    assert caller["member"] != callee["member"]
    assert "ring" not in caller


def test_someone_in_a_call_rings_a_person_in_with_their_proof_and_the_person_answers_with_the_ring():
    realtime = app()
    realtime.calls("support-42", lambda user: True)
    caller = realtime.authorize_call({"call": "support-42", "id": "abcDEF123_-xyz", "role": "caller", "to": 34}, 42)
    group = {"call": "support-42", "group": "abcDEF123_-xyz", "pair": caller["pair"]}

    ring = realtime.authorize_call({**group, "id": "ringCara0001", "role": "caller", "to": 56, "member": caller["member"]}, 42)
    c = claims(ring["token"], "wordplus-realtime calls v1")
    assert (c["sub"], c["to"], c["group"]) == (42, 56, "abcDEF123_-xyz")
    assert ring["ring"] == V["proofs"][1]["proof"]

    answer = realtime.authorize_call({**group, "id": "ringCara0001", "role": "callee", "from": 42, "ring": ring["ring"]}, 56)
    c = claims(answer["token"], "wordplus-realtime calls v1")
    assert (c["sub"], c["group"]) == (56, "abcDEF123_-xyz")
    assert answer["media_key"] == caller["media_key"]

    # Someone else's proof, none, another pair; another's ring; a pair that isn't two people; the ring's own id as the call.
    assert realtime.authorize_call({**group, "id": "ringCara0002", "role": "caller", "to": 78, "member": caller["member"]}, 34) == {"denied": "forbidden"}
    assert realtime.authorize_call({**group, "id": "ringCara0002", "role": "caller", "to": 78}, 42) == {"denied": "forbidden"}
    assert realtime.authorize_call({**group, "pair": [42, 35], "id": "ringCara0002", "role": "caller", "to": 78, "member": caller["member"]}, 42) == {"denied": "forbidden"}
    assert realtime.authorize_call({**group, "id": "ringCara0001", "role": "callee", "from": 42, "ring": ring["ring"]}, 57) == {"denied": "forbidden"}
    assert realtime.authorize_call({**group, "pair": [42, 42], "id": "ringCara0001", "role": "callee", "from": 42, "ring": ring["ring"]}, 56) == {"denied": "bad_request"}
    assert realtime.authorize_call({**group, "group": "ringCara0001", "id": "ringCara0001", "role": "callee", "from": 42, "ring": ring["ring"]}, 56) == {"denied": "bad_request"}


def test_calls_between_users_whose_ids_are_text_their_keys_and_proofs_never_the_same_for_two_pairs():
    realtime = app()
    realtime.calls("support-{id}", lambda user: True)

    # Ann, an id of Clerk, calls Ben, of Auth0, whose id holds the `|` keys are joined with: escaped there, as Node does.
    caller = realtime.authorize_call({"call": "support-1", "id": "abcDEF123_-xyz", "role": "caller", "to": "auth0|5f7c"}, "user_2abc")
    told = claims(caller["token"], "wordplus-realtime calls v1")
    assert (told["sub"], told["to"]) == ("user_2abc", "auth0|5f7c")
    assert caller["pair"] == ["user_2abc", "auth0|5f7c"]
    assert caller["media_key"] == keys.media("call|support-1|abcDEF123_-xyz|user_2abc|auth0%7C5f7c")

    # Another pair that would join to the same string unescaped: another key, and the proof of one is not that of the other.
    other = realtime.authorize_call({"call": "support-1", "id": "abcDEF123_-xyz", "role": "caller", "to": "5f7c"}, "user_2abc|auth0")
    assert other["media_key"] != caller["media_key"]
    ring = {"call": "support-1", "group": "abcDEF123_-xyz", "id": "ringCara0001", "role": "caller", "to": "cara@shop.example"}
    assert realtime.authorize_call({**ring, "pair": other["pair"], "member": caller["member"]}, "user_2abc") == {"denied": "forbidden"}
    rang = realtime.authorize_call({**ring, "pair": caller["pair"], "member": caller["member"]}, "user_2abc")
    assert claims(rang["token"], "wordplus-realtime calls v1")["to"] == "cara@shop.example"


def test_the_calls_route_takes_what_the_host_of_a_group_call_does_and_nothing_from_anyone_else():
    sent = []
    realtime = app(sent, lambda path: {"ok": True, "changed": False} if path.endswith("/permit") else {"ok": True, "muted": True, "removed": True})
    realtime.group_calls("meeting:{id}", lambda user: {"admin": True} if user == 1 else True)

    assert realtime.authorize_call({"moderate": "meeting:7", "act": "mute", "user": 42}, 1) == {"done": True}
    assert realtime.authorize_call({"moderate": "meeting:7", "act": "speak", "user": "auth0|5f7c8e"}, 1) == {"done": False}
    assert realtime.authorize_call({"moderate": "meeting:7", "act": "listen", "user": 42}, 1) == {"done": False}
    assert realtime.authorize_call({"moderate": "meeting:7", "act": "remove", "user": "42"}, 1) == {"done": True}
    # Each names its host as ``by``; Make Listener and its promotion hold, a mute is once.
    assert [(s["path"], s["body"]) for s in sent] == [
        ("/wordplus/realtime/calls/meeting%3A7/mute", {"user": "42", "track": "microphone", "by": "1"}),
        ("/wordplus/realtime/calls/meeting%3A7/permit", {"user": "auth0|5f7c8e", "publish": True, "hold": True, "by": "1"}),
        ("/wordplus/realtime/calls/meeting%3A7/permit", {"user": "42", "publish": False, "hold": True, "by": "1"}),
        ("/wordplus/realtime/calls/meeting%3A7/remove", {"user": "42", "by": "1"}),
    ]

    # Someone in it who isn't its host, a call no rule owns, an act or a person that isn't one, and the host themselves.
    sent.clear()
    assert realtime.authorize_call({"moderate": "meeting:7", "act": "remove", "user": 1}, 42) == {"denied": "forbidden"}
    assert realtime.authorize_call({"moderate": "board:7", "act": "remove", "user": 42}, 1) == {"denied": "forbidden"}
    assert realtime.authorize_call({"moderate": "meeting:7", "act": "end", "user": 42}, 1) == {"denied": "bad_request"}
    assert realtime.authorize_call({"moderate": "meeting:7", "act": "mute", "user": "two words"}, 1) == {"denied": "bad_request"}
    assert realtime.authorize_call({"moderate": "meeting:7", "act": "mute", "user": 1}, 1) == {"denied": "bad_request"}
    assert sent == []

    failing = app(http=lambda method, url, headers, body: (500, b'{"ok":false,"error":"server"}'))
    failing.group_calls("meeting:{id}", lambda user: {"admin": True})
    assert failing.authorize_call({"moderate": "meeting:7", "act": "mute", "user": 42}, 1) == {"denied": "server"}


def test_the_calls_route_records_a_group_call_for_whoever_its_rule_lets_record_its_admin_by_default():
    sent = []
    realtime = app(sent, lambda path: {"ok": True, "recording": {"id": "rec_abcdefgh12", "state": "recording"}} if path.endswith("/start") else {"ok": True, "state": "stopping"})
    realtime.group_calls("meeting:{id}", lambda user: {1: {"admin": True}, 2: {"record": True}, 3: {"admin": True, "record": False}}.get(user, True))

    assert realtime.authorize_call({"call": "meeting:7", "record": "start"}, 1) == {"recording": {"id": "rec_abcdefgh12", "state": "recording"}}
    assert realtime.authorize_call({"call": "meeting:7", "record": "stop", "recording": "rec_abcdefgh12"}, 2) == {"recording": {"id": "rec_abcdefgh12", "state": "stopping"}}
    assert [(s["path"], s["body"]) for s in sent] == [
        ("/wordplus/realtime/recordings/start", {"product": "call", "room": "meeting:7", "type": "video", "meta": '{"by":"1"}'}),
        ("/wordplus/realtime/recordings/stop", {"recording": "rec_abcdefgh12"}),
    ]

    # The room's answer says whom the call screen offers it to, asking the rule the same way.
    offered = lambda user: realtime.authorize_call({"room": "meeting:7", "type": "video"}, user).get("record")
    assert [offered(1), offered(2), offered(3), offered(42)] == [False, False, None, None]
    # Held: the answer says True again once the switch is on.
    import wordplus_realtime.realtime as held
    held.RECORDING_AVAILABLE = True
    try:
        assert [offered(1), offered(2), offered(3), offered(42)] == [True, True, None, None]
    finally:
        held.RECORDING_AVAILABLE = False

    # Its rule says no record for an admin, someone not its host, a stop naming no recording, an act that isn't one.
    sent.clear()
    assert realtime.authorize_call({"call": "meeting:7", "record": "start"}, 3) == {"denied": "forbidden"}
    assert realtime.authorize_call({"call": "meeting:7", "record": "start"}, 42) == {"denied": "forbidden"}
    assert realtime.authorize_call({"call": "meeting:7", "record": "stop"}, 1) == {"denied": "bad_request"}
    assert realtime.authorize_call({"call": "meeting:7", "record": "pause"}, 1) == {"denied": "bad_request"}
    assert sent == []

    # The cloud's refusal, for the call screen to say.
    spent = app(http=lambda method, url, headers, body: (403, b'{"ok":false,"error":"no_credits"}'))
    spent.group_calls("meeting:{id}", lambda user: {"admin": True})
    assert spent.authorize_call({"call": "meeting:7", "record": "start"}, 1) == {"denied": "no_credits"}


def test_recordings_start_stop_read_and_sync_through_the_realtime_server():
    sent = []
    answers = {
        "/start": {"ok": True, "recording": {"id": "rec_stream0001", "state": "recording"}},
        "/status": {"ok": True, "recording": {"id": "rec_stream0001", "state": "complete", "files": []}},
        "/sync": {"ok": True, "recordings": [{"id": "rec_stream0001", "files": []}]},
    }
    realtime = app(sent, lambda path: next((a for end, a in answers.items() if path.endswith(end)), {"ok": True, "state": "stopping"}))

    assert realtime.recordings.start(stream="show:1", meta="weekly", settings={"size": 1080}) == {"id": "rec_stream0001", "state": "recording"}
    assert realtime.recordings.stop("rec_stream0001") == "stopping"
    assert realtime.recordings.get("rec_stream0001")["state"] == "complete"
    assert realtime.recordings.sync(["rec_older00001"], 5) == [{"id": "rec_stream0001", "files": []}]
    assert [(s["path"], s["body"]) for s in sent] == [
        ("/wordplus/realtime/recordings/start", {"product": "stream", "stream": "show:1", "meta": "weekly", "settings": {"size": 1080}}),
        ("/wordplus/realtime/recordings/stop", {"recording": "rec_stream0001"}),
        ("/wordplus/realtime/recordings/status", {"recording": "rec_stream0001"}),
        ("/wordplus/realtime/recordings/sync", {"ack": ["rec_older00001"], "limit": 5}),
    ]


def test_the_calls_route_takes_a_hosts_spotlight_themselves_too_and_takes_everyone_out_with_nobody_named():
    sent = []
    realtime = app(sent, lambda path: {"ok": True, "changed": True, "spotlight": []})
    realtime.group_calls("meeting:{id}", lambda user: {"admin": True} if user == 1 else True)

    assert realtime.authorize_call({"moderate": "meeting:7", "act": "spotlight", "user": 42}, 1) == {"done": True}
    assert realtime.authorize_call({"moderate": "meeting:7", "act": "spotlight", "user": 1}, 1) == {"done": True}
    assert realtime.authorize_call({"moderate": "meeting:7", "act": "unspotlight", "user": 42}, 1) == {"done": True}
    assert realtime.authorize_call({"moderate": "meeting:7", "act": "unspotlight", "user": None}, 1) == {"done": True}
    assert [(s["path"], s["body"]) for s in sent] == [
        ("/wordplus/realtime/calls/meeting%3A7/spotlight", {"user": "42", "on": True}),
        ("/wordplus/realtime/calls/meeting%3A7/spotlight", {"user": "1", "on": True}),
        ("/wordplus/realtime/calls/meeting%3A7/spotlight", {"user": "42", "on": False}),
        ("/wordplus/realtime/calls/meeting%3A7/spotlight", {"on": False}),
    ]

    # Nobody named is for taking everyone out alone, and a member spotlights nobody.
    sent.clear()
    assert realtime.authorize_call({"moderate": "meeting:7", "act": "spotlight", "user": None}, 1) == {"denied": "bad_request"}
    assert realtime.authorize_call({"moderate": "meeting:7", "act": "mute", "user": None}, 1) == {"denied": "bad_request"}
    assert realtime.authorize_call({"moderate": "meeting:7", "act": "spotlight", "user": 42}, 42) == {"denied": "forbidden"}
    assert sent == []

    # A fifth person: the cloud's refusal, for the call screen to say.
    full = app(http=lambda method, url, headers, body: (409, b'{"ok":false,"error":"spotlight_full"}'))
    full.group_calls("meeting:{id}", lambda user: {"admin": True})
    assert full.authorize_call({"moderate": "meeting:7", "act": "spotlight", "user": 42}, 1) == {"denied": "spotlight_full"}


def test_the_calls_route_takes_every_act_of_a_hosts_screen_as_better_messages_holds_them():
    answers = {
        "mute": {"ok": True, "muted": False},
        "unmute": {"ok": True, "changed": True},
        "ban": {"ok": True, "removed": False, "until": 1791640000000},
        "unban": {"ok": True, "unbanned": True},
        "rules": {"ok": True, "rules": {"mode": "broadcast", "locked": True, "muted": False}},
        "ask": {"ok": True, "id": "ask_1", "devices": ["camera"]},
        "end": {"ok": True},
    }
    sent = []
    realtime = app(sent, lambda path: answers.get(path.rsplit("/", 1)[-1], {"ok": True}))
    realtime.group_calls("meeting:{id}", lambda user: {"admin": True} if user == 1 else True)

    def act(request):
        return realtime.authorize_call({"moderate": "meeting:7", **request}, 1)

    assert act({"act": "hold_mic", "user": 42}) == {"done": True}
    assert act({"act": "release_mic", "user": 42}) == {"done": True}
    assert act({"act": "ban", "user": 42, "minutes": 30}) == {"done": True}
    assert act({"act": "ban", "user": "auth0|5f7c8e"}) == {"done": True}
    assert act({"act": "unban", "user": 42}) == {"done": True}
    assert act({"act": "rules", "user": None, "rules": {"mode": "broadcast", "locked": True}}) == {"done": True, "rules": {"mode": "broadcast", "locked": True, "muted": False}}
    assert act({"act": "ask", "user": 42, "devices": ["camera"]}) == {"done": True, "id": "ask_1"}
    assert act({"act": "end", "user": None}) == {"done": True}
    assert [(s["path"].replace("/wordplus/realtime/calls/meeting%3A7", ""), s["body"]) for s in sent] == [
        ("/mute", {"user": "42", "track": "microphone", "hold": True, "by": "1"}),
        ("/unmute", {"user": "42", "by": "1"}),
        ("/ban", {"user": "42", "minutes": 30, "by": "1"}),
        ("/ban", {"user": "auth0|5f7c8e", "by": "1"}),
        ("/unban", {"user": "42", "by": "1"}),
        ("/rules", {"mode": "broadcast", "locked": True, "by": "1"}),
        ("/ask", {"user": "42", "devices": ["camera"], "by": "1"}),
        ("/end", {"by": "1"}),
    ]

    # What an act carries is checked before anyone is asked: a ban's minutes, an ask's devices, the rules, and rules and
    # end, which name nobody.
    sent.clear()
    for wrong in [
        {"act": "ban", "user": 42, "minutes": 0}, {"act": "ban", "user": 42, "minutes": 10081}, {"act": "ban", "user": 42, "minutes": 1.5}, {"act": "ban", "user": 42, "minutes": True},
        {"act": "ask", "user": 42}, {"act": "ask", "user": 42, "devices": []}, {"act": "ask", "user": 42, "devices": ["screen"]}, {"act": "ask", "user": 42, "devices": ["camera", "camera"]},
        {"act": "rules", "user": None}, {"act": "rules", "user": None, "rules": {}}, {"act": "rules", "user": None, "rules": {"mode": "quiet"}}, {"act": "rules", "user": None, "rules": {"locked": "yes"}},
        {"act": "rules", "user": 42, "rules": {"locked": True}}, {"act": "end", "user": 42}, {"act": "ban", "user": 1}, {"act": "ask", "user": 1, "devices": ["camera"]},
        {"act": "record", "user": 42}, {"act": "hand", "user": 42},
    ]:
        assert act(wrong) == {"denied": "bad_request"}, wrong
    # Someone who isn't its host.
    assert realtime.authorize_call({"moderate": "meeting:7", "act": "end", "user": None}, 42) == {"denied": "forbidden"}
    assert realtime.authorize_call({"moderate": "meeting:7", "act": "ban", "user": 43}, 42) == {"denied": "forbidden"}
    assert sent == []

    # The cloud's refusals the screen says in its own words: a host banned, an ask again, someone gone.
    for code, status in (("forbidden", 403), ("asked_recently", 429), ("not_in_call", 404)):
        refusing = app(http=lambda method, url, headers, body, code=code, status=status: (status, json.dumps({"ok": False, "error": code}).encode()))
        refusing.group_calls("meeting:{id}", lambda user: {"admin": True})
        assert refusing.authorize_call({"moderate": "meeting:7", "act": "ask", "user": 42, "devices": ["microphone"]}, 1) == {"denied": code}


def test_a_host_acts_on_the_new_acts_with_the_proof_of_its_token_and_a_member_proof_is_no_hosts():
    sent = []
    realtime = app(sent, lambda path: {"ok": True, "until": 1, "removed": True})
    host = made_call(realtime.group_call_token(1, "class:7", admin=True))
    member = made_call(realtime.group_call_token(42, "class:7"))

    assert realtime.authorize_call({"moderate": "class:7", "act": "ban", "user": 42, "host": host["host"]}, 1) == {"done": True}
    assert realtime.authorize_call({"moderate": "class:7", "act": "ban", "user": 43, "host": member["member"]}, 42) == {"denied": "forbidden"}
    assert len(sent) == 1


def test_every_group_call_token_and_room_answer_names_its_acts_and_everyone_gets_the_proof_of_being_in_it():
    realtime = app()
    realtime.group_calls("meeting:{id}", lambda user: {"admin": True} if user == 1 else True)
    acts = ["remove", "ban", "listen", "speak", "mute", "hold_mic", "release_mic", "rules", "hand", "ask", "end", "spotlight"]

    host = made_call(realtime.group_call_token(1, "class:7", admin=True))
    member = made_call(realtime.group_call_token(42, "class:7"))
    assert host["acts"] == acts and member["acts"] == acts
    assert isinstance(member["member"]["until"], int) and isinstance(member["member"]["proof"], str)
    assert host["member"]["proof"] != member["member"]["proof"]
    assert "host" not in member
    # No recording is offered among them.
    assert "record" not in member["acts"]

    assert realtime.authorize_call({"room": "meeting:7", "type": "video"}, 42)["acts"] == acts
    assert realtime.authorize_call({"room": "meeting:7", "type": "video"}, 1)["acts"] == acts
    assert "acts" not in realtime.authorize_call({"room": "board:7", "type": "video"}, 1)


def test_the_calls_route_takes_a_raised_hand_from_anyone_in_the_call_and_a_lowered_one_from_a_host():
    sent = []
    realtime = app(sent, lambda path: {"ok": True, "lowered": 2} if path.endswith("/lower") else {"ok": True, "changed": True})
    realtime.group_calls("meeting:{id}", lambda user: {"admin": True} if user == 1 else user == 42)
    made = made_call(realtime.group_call_token(56, "class:7"))
    host = made_call(realtime.group_call_token(1, "class:7", admin=True))

    assert realtime.authorize_call({"hand": "meeting:7", "up": True}, 42) == {"done": True}
    assert realtime.authorize_call({"hand": "meeting:7", "up": False}, 42) == {"done": True}
    assert realtime.authorize_call({"hand": "class:7", "up": True, "member": made["member"]}, 56) == {"done": True}
    assert realtime.authorize_call({"hand": "meeting:7", "up": False, "user": 42}, 1) == {"done": True}
    assert realtime.authorize_call({"hand": "meeting:7", "up": False, "user": None}, 1) == {"done": True}
    assert realtime.authorize_call({"hand": "class:7", "up": False, "user": 56, "host": host["host"]}, 1) == {"done": True}
    assert [(s["path"], s["body"]) for s in sent] == [
        ("/wordplus/realtime/calls/meeting%3A7/hand", {"user": "42", "up": True}),
        ("/wordplus/realtime/calls/meeting%3A7/hand", {"user": "42", "up": False}),
        ("/wordplus/realtime/calls/class%3A7/hand", {"user": "56", "up": True}),
        ("/wordplus/realtime/calls/meeting%3A7/hand", {"user": "42", "up": False}),
        ("/wordplus/realtime/calls/meeting%3A7/hands/lower", {"by": "1"}),
        ("/wordplus/realtime/calls/class%3A7/hand", {"user": "56", "up": False}),
    ]

    # Someone the rule keeps out, a proof of another user or call, a member lowering another's, a host raising one.
    sent.clear()
    assert realtime.authorize_call({"hand": "meeting:7", "up": True}, 43) == {"denied": "forbidden"}
    assert realtime.authorize_call({"hand": "class:7", "up": True}, 56) == {"denied": "forbidden"}
    assert realtime.authorize_call({"hand": "class:7", "up": True, "member": made["member"]}, 57) == {"denied": "forbidden"}
    assert realtime.authorize_call({"hand": "class:8", "up": True, "member": made["member"]}, 56) == {"denied": "forbidden"}
    assert realtime.authorize_call({"hand": "meeting:7", "up": False, "user": 43}, 42) == {"denied": "forbidden"}
    assert realtime.authorize_call({"hand": "meeting:7", "up": True, "user": 43}, 1) == {"denied": "bad_request"}
    assert realtime.authorize_call({"hand": "meeting:7", "up": "yes"}, 42) == {"denied": "bad_request"}
    assert realtime.authorize_call({"hand": "meeting:7", "up": False, "user": "two words"}, 1) == {"denied": "bad_request"}
    assert sent == []


def test_a_call_sends_what_1_0_sent_when_left_as_it_was_and_the_holds_and_by_only_when_given():
    sent = []
    realtime = app(sent, lambda path: {"ok": True, "muted": True, "removed": True, "changed": True, "unbanned": True, "lowered": 0, "until": 5,
                                       "rules": {"mode": "participatory", "locked": True, "muted": False}, "bans": [{"user": "43", "until": 5}, {"user": "44", "until": None}],
                                       "id": "a1", "devices": ["microphone"]})
    call = realtime.call("meeting:7")

    assert call.mute(42) is True
    assert call.remove(42) is True
    assert call.permit(42, publish=True) is True
    assert call.let_speak(42) is True
    call.end()
    assert call.mute(42, "microphone", hold=True, by=1) is True
    assert call.unmute(42) is True
    assert call.permit(42, publish=False, hold=True, by=1) is True
    assert call.remove(42, by=1) is True
    assert call.ban(42, minutes=60, by=1) == {"removed": True, "until": 5}
    assert call.unban(42) is True
    assert call.bans() == [{"user": "43", "until": 5}, {"user": "44", "until": None}]
    assert call.rules(locked=True) == {"mode": "participatory", "locked": True, "muted": False}
    assert call.hand(42, True) is True
    assert call.lower_hands() == 0
    assert call.ask(42, ["microphone"], 1) == {"id": "a1", "devices": ["microphone"]}
    call.end(by=1)

    assert [(s["method"], s["path"].replace("/wordplus/realtime/calls/meeting%3A7", ""), s["body"]) for s in sent] == [
        ("POST", "/mute", {"user": "42", "track": "microphone"}),
        ("POST", "/remove", {"user": "42"}),
        ("POST", "/permit", {"user": "42", "publish": True}),
        ("POST", "/permit", {"user": "42", "publish": True}),
        ("POST", "/end", None),
        ("POST", "/mute", {"user": "42", "track": "microphone", "hold": True, "by": "1"}),
        ("POST", "/unmute", {"user": "42"}),
        ("POST", "/permit", {"user": "42", "publish": False, "hold": True, "by": "1"}),
        ("POST", "/remove", {"user": "42", "by": "1"}),
        ("POST", "/ban", {"user": "42", "minutes": 60, "by": "1"}),
        ("POST", "/unban", {"user": "42"}),
        ("GET", "/bans", None),
        ("POST", "/rules", {"locked": True}),
        ("POST", "/hand", {"user": "42", "up": True}),
        ("POST", "/hands/lower", None),
        ("POST", "/ask", {"user": "42", "devices": ["microphone"], "by": "1"}),
        ("POST", "/end", {"by": "1"}),
    ]


def test_the_calls_route_still_takes_a_1_0_screens_act_with_no_acts_member_or_the_new_fields():
    sent = []
    realtime = app(sent, lambda path: {"ok": True, "muted": True, "removed": True, "changed": True})
    host = made_call(realtime.group_call_token(1, "class:7", admin=True))
    assert realtime.authorize_call({"moderate": "class:7", "act": "mute", "user": 42, "host": host["host"]}, 1) == {"done": True}
    assert realtime.authorize_call({"moderate": "class:7", "act": "unspotlight", "user": None, "host": host["host"]}, 1) == {"done": True}
    assert [s["body"] for s in sent] == [{"user": "42", "track": "microphone", "by": "1"}, {"on": False}]


def test_the_calls_route_answers_whether_a_user_may_call_each_person_for_the_call_buttons_of_a_list():
    profiles = []
    realtime = app(profile=lambda user: profiles.append(user) or {"name": "Someone"})
    sides = []

    def rule(user, with_user, params, call, side):
        sides.append(side["role"])
        return with_user != 56

    realtime.calls("support:{a}:{b}", rule)

    asks = [{"call": "support:34:42", "to": 34}, {"call": "support:42:56", "to": 56}, {"call": "meeting:1", "to": 34}, {"call": "support:42:42", "to": 42}, {"call": "support:42:x", "to": "two words"}, "junk"]
    assert realtime.authorize_call({"may": asks}, 42) == {"may": [True, False, False, False, False, False]}
    assert sides == ["caller", "caller"]
    # No profile is looked up for an answer no call is made with.
    assert profiles == []
    assert realtime.authorize_call({"may": [{"call": "support:34:42", "to": 34}] * 101}, 42) == {"denied": "bad_request"}
    assert realtime.authorize_call({"may": "support:34:42"}, 42) == {"denied": "bad_request"}
    assert realtime.authorize_call({"may": []}, None) == {"denied": "no_user"}


def test_the_calls_route_lists_whom_a_user_may_add_and_encrypts_a_group_call_whose_rule_says_so():
    realtime = app()
    realtime.calls("support:{id}", lambda user, with_user: with_user == 34 or user == 34, people=lambda user, call: [34, 56, 42, "two words", 0, 56])
    realtime.group_calls("board-{id}", lambda user: True, encrypt=True)
    realtime.group_calls("meeting:{id}", lambda user: True)

    assert realtime.authorize_call({"people": "support:42"}, 42)["people"] == [{"id": 34, "name": "User 34", "avatar": "https://example.com/34.png"}]
    assert [p["id"] for p in realtime.authorize_call({"people": "support:42"}, 34)["people"]] == [56, 42]
    assert realtime.authorize_call({"people": "board-1"}, 34) == {"people": []}
    assert realtime.authorize_call({"people": "bad name"}, 34) == {"denied": "bad_request"}

    assert realtime.authorize_call({"room": "board-7"}, 1)["media_key"] == V["media"][1]["key"]
    assert "media_key" not in realtime.authorize_call({"room": "meeting:daily"}, 34)
    assert realtime.config()["screen"] == {"add": True}


def test_a_user_is_labelled_by_their_id_any_id_of_text_included_never_two_ids_the_same():
    from wordplus_realtime.keys import label_user

    # As labels take them: the ids of digits, Clerk, UUIDs, emails without a plus. Each other character escaped, as Node does.
    assert [label_user(u) for u in [42, -7, "user_2abc", "0b6f1c9e-8f5d-4c38", "ann@shop.example"]] == ["42", "-7", "user_2abc", "0b6f1c9e-8f5d-4c38", "ann@shop.example"]
    assert label_user("auth0|5f7c") == "auth0=7C5f7c"
    assert label_user("a=b") == "a=3Db"
    assert label_user("a=7Cb") == "a=3D7Cb"
    assert label_user("ann+news@shop.example") == "ann=2Bnews@shop.example"
    assert label_user("Zoë") == "Zo=C3=AB"
    assert [label_user("ann smith"), label_user("a" * 65), label_user("")] == [None, None, None]

    # Such a user has their own key and an identity.
    start = app().keys_answer([], "auth0|5f7c")
    assert start["keys"][0] == keys.entry("u:auth0=7C5f7c:1")
    assert claims(start["identity"]["token"], "wordplus-realtime channels v1")["sub"] == "auth0|5f7c"


def test_the_keys_route_gives_a_users_keys_and_identity_and_the_keys_they_may_have():
    realtime = app()
    realtime.room("order:{id}", lambda user, p: user == 42 and p["id"] == "42")
    realtime.room("news", public=True)
    realtime.kind("note", lambda rest, user: rest == "7" and user == 42)
    today = day_of()

    start = realtime.keys_answer([], 42)
    assert start["keys"] == [keys.entry("u:42:1"), keys.entry("d:" + str(today - 1)), keys.entry("d:" + str(today)), keys.entry("d:" + str(today + 1))]
    identity = claims(start["identity"]["token"], "wordplus-realtime channels v1")
    assert (identity["aud"], identity["sub"]) == ("wordplus-realtime identity", "42")
    assert identity["pd"]["user_id"] == 42
    assert keys.open(identity["pd"]["name"]) == "User 42"
    assert len(identity["pdh"]) == 64
    assert "hid" not in identity

    asked = realtime.keys_answer(["d:" + str(today + 1), "d:" + str(today + 2), "u:42:1", "u:43:1", "ch:order:42:1", "ch:order:42:2", "ch:order:43:1", "ch:news:1", "note:7", "note:8", "nonsense"], 42)
    assert asked["keys"] == [keys.entry("d:" + str(today + 1)), keys.entry("u:42:1"), keys.entry("ch:order:42:1"), keys.entry("note:7")]
    assert realtime.keys_answer([], None) == {"keys": [], "app": V["site"]}


def test_the_directory_hash_follows_the_day_where_the_entry_is_sealed(monkeypatch):
    # The server keeps an entry as long as its hash matches: with one hash for weeks, a user who kept reconnecting kept
    # an entry sealed weeks ago (wordplus/realtime 64ca239). @wordplus/realtime c95f330.
    def on(day, name, seal=True):
        monkeypatch.setattr("wordplus_realtime.keys.time.time", lambda: day * 86400)
        return keys.profile(42, {"name": name}, seal)["pdh"]

    monday = on(20395, "Ann")
    tuesday = on(20396, "Ann")
    assert re.fullmatch(r"[0-9a-f]{64}", monday)
    assert monday[-8:] == "00004fab"
    assert tuesday[-8:] == "00004fac"
    assert tuesday[:56] == monday[:56]
    assert on(20395, "Ben")[:56] != monday[:56]

    # Nothing sealed, so nothing follows the day.
    assert on(20395, "Ann", False) == on(20396, "Ann", False)


def test_a_string_id_gets_its_keys_and_identity_and_a_hidden_user_is_marked():
    realtime = app(hidden=lambda user: user == "k7f3q:ben")

    start = realtime.keys_answer([], "k7f3q:ben")
    assert start["keys"][0] == keys.entry("u:k7f3q:ben:1")
    identity = claims(start["identity"]["token"], "wordplus-realtime channels v1")
    assert identity["pd"]["user_id"] == "k7f3q:ben"
    assert identity["sub"] == "k7f3q:ben"
    assert identity["hid"] is True


def test_a_rooms_key_moves_on_and_the_newest_comes_beside_an_older_one():
    realtime = app(generations=Store())
    realtime.room("team:{id}", lambda user: True)

    realtime.rotate_room("team:1")
    assert realtime.keys_answer(["ch:team:1:1"], 7) == {"keys": [keys.entry("ch:team:1:1"), keys.entry("ch:team:1:2")]}
    assert realtime.authorize(["team:1"], 7)["keys"] == [keys.entry("ch:team:1:2")]

    realtime.rotate_user("user_2abc")
    assert realtime.keys_answer([], "user_2abc")["keys"][0] == keys.entry("u:user_2abc:2")

    with pytest.raises(RuntimeError):
        app().rotate_room("team:1")


def test_no_key_for_a_user_cut_off_and_no_identity_without_a_profile():
    assert app(has_keys=lambda user: user != 42).keys_answer([], 42) == {"keys": [], "app": V["site"]}
    assert "identity" not in app(profile=lambda user: None).keys_answer([], 42)


def test_an_emit_seals_a_sealed_rooms_data_a_copy_each_sends_the_others_together_and_says_which_keep_it():
    sent = []
    realtime = app(sent, lambda path: {"ok": True, "ids": [{"order:42": "1-0"}, {}]} if path.endswith("/batch") else {"ok": True, "ids": {}})
    realtime.room("order:{id}", lambda user: True, history=20)
    realtime.room("news", public=True, history=5)
    realtime.room("ticker", public=True)

    ids = realtime.to(["order:42", "news", "ticker"]).except_tab("tab-1").emit("updated", {"status": "paid"})
    assert ids == {"order:42": "1-0"}
    assert len(sent) == 1 and sent[0]["path"] == "/wordplus/realtime/emit/batch"
    sealed, plain = sent[0]["body"]["events"]
    assert {k: v for k, v in sealed.items() if k != "data"} == {"rooms": ["order:42"], "event": "updated", "history": {"order:42": [20, MAX_HISTORY_DAYS]}, "except": "tab-1"}
    assert json.loads(keys.open(sealed["data"])) == {"status": "paid"}
    assert plain == {"rooms": ["news", "ticker"], "event": "updated", "data": {"status": "paid"}, "history": {"news": [5, MAX_HISTORY_DAYS]}, "except": "tab-1"}


def test_an_emit_to_users_seals_each_with_their_own_key_and_binary_goes_as_b():
    sent = []
    realtime = app(sent)

    realtime.to_user([42, "k7f3q:ben"]).emit("notice", {"text": "Shipped", "photo": bytes([7, 8])})
    assert sent[0]["path"] == "/wordplus/realtime/emit/batch"
    first, second = sent[0]["body"]["events"]
    assert first["users"] == ["42"]
    assert json.loads(keys.open(first["data"])) == {"text": "Shipped", "photo": {"$b": "Bwg="}}
    assert second["users"] == ["k7f3q:ben"]
    assert second["data"].startswith("u:k7f3q:ben:1:1.")

    realtime.to_user(7).emit("plain", 1, seal=False)
    assert (sent[1]["path"], sent[1]["body"]) == ("/wordplus/realtime/emit", {"users": ["7"], "event": "plain", "data": 1})


def test_a_batch_goes_in_as_few_requests_as_the_server_takes_each_event_given_its_own_ids_and_a_refusal_is_raised():
    sent = []

    def http(method, url, headers, body):
        path = url[len(API) :]
        events = json.loads(body).get("events") or []
        sent.append({"path": path, "events": events})
        # The batch answers the ids of each part in the order sent, and a plain emit its own.
        ids = [{e["rooms"][0]: e["rooms"][0] + "-id"} if "rooms" in e else {} for e in events] if path.endswith("/batch") else {"r0": "one"}
        return 200, json.dumps({"ok": True, "ids": ids}).encode()

    realtime = app(http=http)
    realtime.room("r{n}", public=True)

    # Three events, three rooms: one request, not one an event.
    assert realtime.batch([{"rooms": "r" + str(i), "event": "e"} for i in range(3)]) == [{"r0": "r0-id"}, {"r1": "r1-id"}, {"r2": "r2-id"}]
    assert [s["path"] for s in sent] == ["/wordplus/realtime/emit/batch"]
    assert len(sent[0]["events"]) == 3

    # 150 parts: two requests, and the ids of each event from where its parts went.
    sent.clear()
    answered = realtime.batch([{"rooms": "r" + str(i), "event": "e"} for i in range(150)])
    assert [len(s["events"]) for s in sent] == [100, 50]
    assert answered[149] == {"r149": "r149-id"}

    # One part in all is a plain emit, whichever event holds it, and an event with nowhere to go sends nothing.
    sent.clear()
    assert realtime.batch([{"event": "e"}, {"rooms": "r0", "event": "e"}]) == [{}, {"r0": "one"}]
    assert [s["path"] for s in sent] == ["/wordplus/realtime/emit"]

    # An event the server would refuse raises before anything is sent.
    sent.clear()
    for events, code in (
        ([{"rooms": "r1", "event": "e"}, {"rooms": "bad room", "event": "e"}], "bad_room"),
        ([{"rooms": "r1", "event": "e"}, {"event": ""}], "bad_request"),
    ):
        with pytest.raises(RealtimeError) as refused:
            realtime.batch(events)
        assert refused.value.code == code
    assert sent == []

    refusing = app(http=lambda *a: (413, b'{"ok":false,"error":"too_large"}'))
    with pytest.raises(RealtimeError) as refused:
        refusing.to("r1").emit("e", "x")
    assert (refused.value.code, refused.value.status) == ("too_large", 413)
    with pytest.raises(RealtimeError):
        refusing.to("bad room").emit("e")


def test_reading_a_rooms_count_members_and_history_opened_erasing_it_and_kicking_a_user_out():
    sealed_info = keys.seal_json({"name": "Ann"}, "ch:chat:1:1")
    sealed_data = keys.seal_json({"text": "Hi", "photo": {"$b": "CQ=="}}, "ch:chat:1:1")

    def answer(path):
        if "/history" in path and "id=" not in path:
            return {"ok": True, "events": [{"id": "1-0", "at": 1, "event": "message", "data": sealed_data, "from": "34"}], "more": False}
        if path.endswith("?members=1"):
            return {"ok": True, "count": 1, "members": {"count": 1, "list": [{"id": "34", "info": sealed_info}]}}
        return {"ok": True, "count": 3, "deleted": 1}

    sent = []
    store = Store()
    realtime = app(sent, answer, generations=store)

    assert realtime.in_room("chat:1").count() == 3
    assert realtime.in_room("chat:1").members() == {"count": 1, "list": [{"id": "34", "info": {"name": "Ann"}}]}
    history = realtime.in_room("chat:1").history(limit=10)
    assert history["events"][0] == {"id": "1-0", "at": 1, "event": "message", "data": {"text": "Hi", "photo": b"\x09"}, "from": "34"}
    assert history["more"] is False
    assert realtime.in_room("chat:1").forget("1-0") == 1

    realtime.in_room("chat:1").kick(43)
    assert [(s["method"], s["path"]) for s in sent] == [
        ("GET", "/wordplus/realtime/rooms/chat%3A1"),
        ("GET", "/wordplus/realtime/rooms/chat%3A1?members=1"),
        ("GET", "/wordplus/realtime/rooms/chat%3A1/history?limit=10"),
        ("DELETE", "/wordplus/realtime/rooms/chat%3A1/history?id=1-0"),
        ("POST", "/wordplus/realtime/rooms/chat%3A1/kick"),
    ]
    assert sent[4]["body"] == {"user": "43"}
    assert store.get("ch:chat:1") == 2


def test_one_room_by_its_name_alone_reads_it_sends_to_it_and_takes_someone_out_as_in_room_and_kick_still_do():
    sent = []
    store = {}

    class Store:
        def get(self, name):
            return store.get(name)

        def set(self, name, value):
            store[name] = value

    realtime = app(
        sent,
        lambda path: {"ok": True, "ids": {"chat:1": "1-0"}} if path.endswith("/emit") else {"ok": True, "count": 3},
        generations=Store(),
    )
    room = realtime.room("chat:1")

    assert room.count() == 3
    assert room.emit("renamed", {"title": "Team"}) == {"chat:1": "1-0"}
    room.remove(43)
    realtime.in_room("chat:1").kick(44)

    assert [(s["method"], s["path"]) for s in sent] == [
        ("GET", "/wordplus/realtime/rooms/chat%3A1"),
        ("POST", "/wordplus/realtime/emit"),
        ("POST", "/wordplus/realtime/rooms/chat%3A1/kick"),
        ("POST", "/wordplus/realtime/rooms/chat%3A1/kick"),
    ]
    assert sent[2]["body"] == {"user": "43"}
    assert sent[3]["body"] == {"user": "44"}


def test_everyone_out_of_a_room_and_its_rule_asked_again_for_one_or_all_moving_its_key_on_each_time():
    sent = []
    store = {}

    class Store:
        def get(self, name):
            return store.get(name)

        def set(self, name, value):
            store[name] = value

    realtime = app(sent, lambda path: {"ok": True}, generations=Store())
    room = realtime.room("chat:1")

    room.remove_everyone()
    assert store["ch:chat:1"] == 2
    room.recheck(43)
    assert store["ch:chat:1"] == 3
    room.recheck_everyone()
    assert store["ch:chat:1"] == 4

    assert [(s["path"], s["body"]) for s in sent] == [
        ("/wordplus/realtime/rooms/chat%3A1/kick", {"everyone": True}),
        ("/wordplus/realtime/rooms/chat%3A1/recheck", {"user": "43"}),
        ("/wordplus/realtime/rooms/chat%3A1/recheck", {"everyone": True}),
    ]


def test_sending_to_everyone_with_no_room_to_join_never_sealed_leaving_out_the_tab_named():
    sent = []
    realtime = app(sent, lambda path: {"ok": True, "ids": {}})

    realtime.to_everyone().emit("notice", {"text": "Back at 9"})
    assert sent[0]["path"] == "/wordplus/realtime/emit"
    assert sent[0]["body"] == {"everyone": True, "event": "notice", "data": {"text": "Back at 9"}}

    realtime.to_everyone().except_tab("tab1").emit("notice")
    assert sent[1]["body"] == {"everyone": True, "event": "notice", "data": None, "except": "tab1"}

    realtime.batch([{"everyone": True, "event": "notice", "data": 1}])
    assert sent[2]["body"] == {"everyone": True, "event": "notice", "data": 1}

    for mixed in ({"rooms": "chat:1"}, {"users": 42}):
        with pytest.raises(RealtimeError) as refused:
            realtime.emit_event({"everyone": True, "event": "notice", **mixed})
        assert refused.value.code == "bad_request"
    assert len(sent) == 3


def test_a_room_token_says_when_it_was_signed_to_the_millisecond_within_its_second_and_a_public_grant_does_not():
    realtime = app([])
    realtime.room("chat:{id}", lambda user, p: user == 42)
    realtime.room("news:{id}", public=True)

    def claims(token):
        part = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))

    room = claims(realtime.authorize(["chat:1"], 42)["token"])
    assert room["ms"] // 1000 == room["iat"]

    assert "ms" not in claims(realtime.public_grants()[0]["token"])

    # A clock given to the constructor says another second than the machine's, and `ms` stays within `iat`.
    fixed = app([], now=lambda: 1800000000)
    fixed.room("chat:{id}", lambda user, p: user == 42)
    assert claims(fixed.authorize(["chat:1"], 42)["token"])["ms"] == 1800000000000


def test_call_group_call_and_stream_tokens_say_when_they_were_signed_to_the_millisecond_as_a_room_token_does():
    import time

    def claims(token):
        part = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))

    def tokens(realtime):
        realtime.group_calls("meeting:{id}", lambda user: True)
        return {
            "call_token": made_call(realtime.call_token(42, 34))["token"],
            "group_call_token": made_call(realtime.group_call_token(42, "class:7"))["token"],
            "group_calls": realtime.authorize_call({"room": "meeting:daily"}, 42)["token"],
            "stream_token": made_call(realtime.stream_token(42, "show:7"))["token"],
        }

    before = int(time.time() * 1000)
    made = tokens(app([]))
    after = int(time.time() * 1000)
    for what, token in made.items():
        c = claims(token)
        assert before <= c["ms"] <= after, what
        assert c["ms"] // 1000 == c["iat"], what
    # In a stream's grant `ms` comes right after `iat`, as every language orders it.
    assert list(claims(made["stream_token"]))[-3:] == ["iat", "ms", "exp"]

    # A clock given to the constructor says another second than the machine's, and `ms` stays within `iat`.
    for what, token in tokens(app([], now=lambda: 1800000000)).items():
        assert claims(token)["ms"] == 1800000000000, what


def test_reading_who_is_online():
    sent = []
    realtime = app(sent, lambda path: {"ok": True, "count": 2, "online": [{"id": "34", "online": True}, {"id": "42", "online": False, "at": 5}]} if "ids=" in path else {"ok": True, "count": 2, "ids": ["34", "43"], "next": "0"})

    assert realtime.online.states([34, 42]) == [{"id": "34", "online": True}, {"id": "42", "online": False, "at": 5}]
    assert realtime.online.has(34) is True
    assert realtime.online.count() == 2
    assert realtime.online.list() == {"ids": ["34", "43"], "next": "0"}
    assert sent[0]["path"] == "/wordplus/realtime/online?ids=34,42"


def test_asking_the_pages_of_a_user_from_async_code_on_a_worker_thread():
    import asyncio
    import threading

    reply = Keys(V["local_key"]).seal_json({"ok": 1}, "u:42:1")
    threads = []

    def answer(path):
        threads.append(threading.current_thread())
        return {"ok": True, "replies": [{"data": reply, "at": 7}]}

    sent = []
    realtime = app(sent, answer)

    # An async route (FastAPI, Starlette, Django's async views) awaits it: the request waits up to its timeout for a page,
    # off the event loop, so the loop goes on serving others meanwhile.
    assert asyncio.run(realtime.user(42).aask("cart", {"why": "checkout"}, timeout=5000, all=True)) == [{"data": {"ok": 1}, "at": 7}]
    assert threads[0] is not threading.main_thread()
    assert sent[0]["path"] == "/wordplus/realtime/users/42/ask"
    assert sent[0]["body"]["timeout"] == 5000 and sent[0]["body"]["all"] is True


def test_reaching_rooms_users_usage_the_webhook_group_calls_and_live_streams():
    reply = Keys(V["local_key"]).seal_json({"ok": 1}, "u:42:1")

    def answer(path):
        if path.startswith("/wordplus/realtime/rooms"):
            return {"ok": True, "count": 1, "rooms": [{"name": "shop:1", "count": 2, "connections": 2}], "next": "1"}
        if path.endswith("/ask"):
            return {"ok": True, "replies": [{"data": reply, "at": 7}]}
        if path.startswith("/wordplus/realtime/users/"):
            return {"ok": True, "user": {"id": "42", "online": True, "connections": 2}}
        if path == "/wordplus/realtime/usage":
            return {"ok": True, "connections": {"now": 3, "limit": 1000}, "credits": None}
        if path == "/wordplus/realtime/webhooks":
            return {"ok": True, "deliveries": [{"id": "b1", "status": 500, "resendable": True}]}
        if path.startswith("/wordplus/realtime/webhooks/"):
            return {"ok": True, "delivered": True, "status": 204}
        if path == "/wordplus/realtime/calls":
            return {"ok": True, "calls": [{"name": "meeting:7", "people": 2, "started_at": 1}]}
        if path.startswith("/wordplus/realtime/calls/"):
            return {"ok": True, "call": {"name": "meeting:7", "people": 1, "started_at": 1, "list": []}, "muted": True, "removed": True, "changed": True}
        if path.endswith("/chat?limit=5"):
            return {"ok": True, "messages": [{"id": "1-0", "text": "hi"}]}
        if path.endswith("/chat"):
            return {"ok": True, "message": {"id": "2-0", "text": "Welcome"}}
        return {"ok": True, "stream": {"name": "show:1", "state": "live"}, "until": 99, "lifted": True, "deleted": True}

    sent = []
    realtime = app(sent, answer)

    assert realtime.list_rooms(prefix="shop:", limit=1) == {"count": 1, "rooms": [{"name": "shop:1", "count": 2, "connections": 2}], "next": "1"}
    assert realtime.user(42).get() == {"id": "42", "online": True, "connections": 2}
    realtime.user(42).disconnect()
    assert realtime.user(42).ask("cart", {"why": "checkout"}, timeout=5000) == [{"data": {"ok": 1}, "at": 7}]
    assert realtime.usage() == {"connections": {"now": 3, "limit": 1000}, "credits": None}
    assert realtime.webhooks.deliveries()[0]["resendable"] is True
    assert realtime.webhooks.resend("b1") == {"delivered": True, "status": 204}
    assert realtime.webhooks.test() == {"delivered": True, "status": 204}
    assert realtime.list_calls() == [{"name": "meeting:7", "people": 2, "started_at": 1}]
    assert realtime.call("meeting:7").get()["people"] == 1
    assert realtime.call("meeting:7").mute(42, "microphone") is True
    assert realtime.call("meeting:7").permit(43, publish=True) is True
    assert realtime.call("meeting:7").remove(43) is True
    realtime.call("meeting:7").end()
    assert realtime.stream("show:1").get()["state"] == "live"
    assert realtime.stream("show:1").chat(5) == [{"id": "1-0", "text": "hi"}]
    assert realtime.stream("show:1").say("Welcome", "Shop") == {"id": "2-0", "text": "Welcome"}
    assert realtime.stream("show:1").delete_message("1-0") is True
    realtime.stream("show:1").pin(None)
    realtime.stream("show:1").slow(10)
    assert realtime.stream("show:1").timeout(7, 600) == 99
    assert realtime.stream("show:1").unban(7) is True

    assert [(s["method"], s["path"]) for s in sent] == [
        ("GET", "/wordplus/realtime/rooms?prefix=shop%3A&limit=1"),
        ("GET", "/wordplus/realtime/users/42"),
        ("POST", "/wordplus/realtime/users/42/disconnect"),
        ("POST", "/wordplus/realtime/users/42/ask"),
        ("GET", "/wordplus/realtime/usage"),
        ("GET", "/wordplus/realtime/webhooks"),
        ("POST", "/wordplus/realtime/webhooks/b1/resend"),
        ("POST", "/wordplus/realtime/webhooks/test"),
        ("GET", "/wordplus/realtime/calls"),
        ("GET", "/wordplus/realtime/calls/meeting%3A7"),
        ("POST", "/wordplus/realtime/calls/meeting%3A7/mute"),
        ("POST", "/wordplus/realtime/calls/meeting%3A7/permit"),
        ("POST", "/wordplus/realtime/calls/meeting%3A7/remove"),
        ("POST", "/wordplus/realtime/calls/meeting%3A7/end"),
        ("GET", "/wordplus/realtime/streams/show%3A1"),
        ("GET", "/wordplus/realtime/streams/show%3A1/chat?limit=5"),
        ("POST", "/wordplus/realtime/streams/show%3A1/chat"),
        ("DELETE", "/wordplus/realtime/streams/show%3A1/chat/1-0"),
        ("POST", "/wordplus/realtime/streams/show%3A1/pin"),
        ("POST", "/wordplus/realtime/streams/show%3A1/slow"),
        ("POST", "/wordplus/realtime/streams/show%3A1/timeout"),
        ("POST", "/wordplus/realtime/streams/show%3A1/unban"),
    ]
    # The ask's data sealed with the user's key, which WordPlus Cloud doesn't hold.
    assert sent[3]["body"]["event"] == "cart" and sent[3]["body"]["timeout"] == 5000
    assert sent[3]["body"]["data"].startswith("u:42:1:1.")
    assert sent[10]["body"] == {"user": "42", "track": "microphone"}
    assert sent[11]["body"] == {"user": "43", "publish": True}
    assert sent[16]["body"] == {"text": "Welcome", "name": "Shop"}
    assert sent[18]["body"] == {"id": None}
    assert sent[20]["body"] == {"user": "7", "seconds": 600}


def test_reading_the_history_of_many_rooms_in_one_request_opened_and_room_by_room_from_a_realtime_server_without_it():
    sealed = keys.seal_json({"url": "https://docs.example/a/"}, "ch:pages:1:1")
    sent = []
    realtime = app(sent, lambda path: {"ok": True, "rooms": [
        {"room": "pages:1", "events": [{"id": "7-0", "at": 7, "event": "page", "data": sealed, "from": "34"}], "more": False},
        {"room": "pages:2", "events": [], "more": True},
    ]})
    realtime.room("pages:{id}", lambda user: True, history=10)

    read = realtime.histories({"pages:1": {"after": "6-0"}, "pages:2": {}})
    assert [(s["method"], s["path"]) for s in sent] == [("POST", "/wordplus/realtime/history/batch")]
    assert sent[0]["body"] == {"rooms": [{"room": "pages:1", "after": "6-0"}, {"room": "pages:2"}]}
    assert read == {
        "pages:1": {"events": [{"id": "7-0", "at": 7, "event": "page", "data": {"url": "https://docs.example/a/"}, "from": "34"}], "more": False},
        "pages:2": {"events": [], "more": True},
    }

    # 150 rooms: two requests of 100 and 50.
    sent.clear()
    realtime.histories({"pages:" + str(i): {"limit": 5} for i in range(150)})
    assert [len(s["body"]["rooms"]) for s in sent] == [100, 50]
    assert sent[0]["body"]["rooms"][0] == {"room": "pages:0", "limit": 5}

    # A realtime server without the route, by its 404 or its not_found: each room asked as before.
    for refusal in ((404, b"Not Found"), (404, b'{"ok":false,"error":"not_found"}')):
        asked = []

        def older(method, url, headers, body, refusal=refusal):
            path = url[len(API) :]
            asked.append(path)
            return refusal if path.endswith("/history/batch") else (200, b'{"ok":true,"events":[],"more":false}')

        assert app(http=older).histories({"pages:1": {"after": "7-0"}}) == {"pages:1": {"events": [], "more": False}}
        assert asked == ["/wordplus/realtime/history/batch", "/wordplus/realtime/rooms/pages%3A1/history?after=7-0"]

    # Any other refusal is raised.
    refusing = app(http=lambda *a: (400, b'{"ok":false,"error":"bad_room"}'))
    with pytest.raises(RealtimeError) as refused:
        refusing.histories({"pages:1": {}})
    assert refused.value.code == "bad_room"


def test_refresh_tells_the_realtime_server_a_users_entry_and_hidden_state_now_with_the_id_as_the_app_gave_it():
    hidden = set()
    sent = []
    realtime = app(
        sent,
        lambda path: {"ok": True, "profile": "set", "sockets": 1},
        # The id as the app gives it: 42 an int, which "42" would not match.
        profile=lambda user: {"name": "Ann"} if user == 42 else None,
        hidden=lambda user: user in hidden,
    )

    realtime.user(42).refresh()
    assert (sent[0]["method"], sent[0]["path"]) == ("POST", "/wordplus/realtime/users/42/profile")
    assert sent[0]["body"]["hidden"] is False
    assert sent[0]["body"]["profile"]["user_id"] == 42
    assert keys.open(sent[0]["body"]["profile"]["name"]) == "Ann"
    # What the identity's token carries for them: the same fields, and the same hash of the entry.
    identity = claims(realtime.identity(42)["token"], "wordplus-realtime channels v1")
    assert sent[0]["body"]["pdh"] == identity["pdh"]
    assert sorted(sent[0]["body"]["profile"]) == sorted(identity["pd"])

    hidden.add(42)
    realtime.user(42).refresh()
    assert sent[1]["body"]["hidden"] is True

    # A user without a profile, or cut off from the keys: none, which the realtime server forgets.
    realtime.user("7").refresh()
    assert (sent[2]["path"], sent[2]["body"]) == ("/wordplus/realtime/users/7/profile", {"profile": None, "hidden": False})
    cut_off = []
    app(cut_off, lambda path: {"ok": True}, has_keys=lambda user: False).user(42).refresh()
    assert cut_off[0]["body"] == {"profile": None, "hidden": False}

    old = app(http=lambda *a: (404, b"Not Found"))
    with pytest.raises(RealtimeError) as refused:
        old.user(42).refresh()
    assert refused.value.code == "http_404"


def hook_headers(body, timestamp=None):
    """A webhook's headers, signed as the realtime server signs them."""
    timestamp = timestamp or V["webhook"]["timestamp"]
    key = hmac.new(V["secret"].encode(), b"wordplus-realtime webhook v1", hashlib.sha256).digest()
    message = timestamp + "\nPOST\n" + V["webhook"]["path"] + "\n" + hashlib.sha256(body.encode()).hexdigest()
    return {"x-wordplus-site": V["site"], "x-wordplus-timestamp": timestamp, "x-wordplus-signature": hmac.new(key, message.encode(), hashlib.sha256).hexdigest()}


def test_a_webhooks_signature_is_the_vectors():
    assert hook_headers(V["webhook"]["body"])["x-wordplus-signature"] == V["webhook"]["signature"]


def test_a_webhook_hands_each_event_opened_to_its_handlers_and_answers_204():
    realtime = app(now=lambda: int(V["webhook"]["timestamp"]))
    seen = []
    realtime.on("room.occupied", lambda e: seen.append(["occupied", e["room"]]))
    realtime.on("message", lambda e: seen.append(["message", e["data"], e["from"]]))
    realtime.on("stream.live", lambda e: seen.append(["live", e["stream"], e["started_at"]]))
    realtime.on("*", lambda e: seen.append(["any", e["type"]]))

    body = json.dumps({"events": [
        {"id": "a", "at": 1, "type": "room.occupied", "room": "order:42"},
        {"id": "b", "at": 2, "type": "emit", "room": "chat:1", "event": "message", "data": keys.seal_json({"text": "Hi"}, "ch:chat:1:1"), "from": "34", "event_id": "1-0"},
        {"id": "c", "at": 3, "type": "stream.live", "stream": "show:mugs", "started_at": 3, "ended_at": None},
    ]})
    assert realtime.webhook(body.encode(), hook_headers(body), V["webhook"]["path"]) == (204, None)
    assert seen == [["occupied", "order:42"], ["any", "room.occupied"], ["message", {"text": "Hi"}, "34"], ["any", "emit"], ["live", "show:mugs", 3], ["any", "stream.live"]]


def test_a_webhook_hands_what_people_used_to_its_handlers_for_an_app_that_charges_by_it():
    realtime = app(now=lambda: int(V["webhook"]["timestamp"]))
    charged = []
    realtime.on("call.ended", lambda e: charged.append(["call", e["call"], e["from"], e["seconds"]]))
    realtime.on("group.left", lambda e: charged.append(["group", e["call"], e["user"], e["seconds"]]))
    realtime.on("stream.left", lambda e: charged.append(["stream", e["stream"], e["user"], e["seconds"]]))

    body = json.dumps({"events": [
        {"id": "call.ended:c1", "at": 1, "type": "call.ended", "call": "support:34:42", "call_id": "c1", "from": 42, "to": 34, "media": "video",
         "started_at": 1, "answered_at": 2, "ended_at": 125002, "seconds": 125, "reason": "hangup"},
        {"id": "group:EV_1", "at": 2, "type": "group.left", "call": "team:7", "user": "auth0|5f7c", "media": "audio", "joined_at": 1, "left_at": 61001, "seconds": 61},
        {"id": "s1", "at": 3, "type": "stream.left", "stream": "live:1", "user": 42, "role": "viewer", "watch": "w1", "joined_at": 1, "left_at": 30001, "seconds": 30},
    ]})
    assert realtime.webhook(body.encode(), hook_headers(body), V["webhook"]["path"]) == (204, None)
    assert charged == [["call", "support:34:42", 42, 125], ["group", "team:7", "auth0|5f7c", 61], ["stream", "live:1", 42, 30]]


def test_a_webhook_hands_a_hosts_act_in_a_group_call_to_its_handler():
    realtime = app(now=lambda: int(V["webhook"]["timestamp"]))
    acts = []
    realtime.on("call.moderated", lambda e: acts.append([e["act"], e["call"], e["user"], e["by"], e["held"], e.get("minutes"), e.get("rules")]))

    body = json.dumps({"events": [
        {"id": "m1", "at": 1, "type": "call.moderated", "call": "meeting:7", "act": "ban", "user": "43", "by": "1", "held": True, "minutes": 30},
        {"id": "m2", "at": 2, "type": "call.moderated", "call": "meeting:7", "act": "rules", "user": None, "by": None, "held": True,
         "rules": {"mode": "broadcast", "locked": False, "muted": False}},
    ]})
    assert realtime.webhook(body.encode(), hook_headers(body), V["webhook"]["path"]) == (204, None)
    assert acts == [
        ["ban", "meeting:7", "43", "1", True, 30, None],
        ["rules", "meeting:7", None, None, True, None, {"mode": "broadcast", "locked": False, "muted": False}],
    ]


def test_a_webhook_the_server_didnt_sign_a_stale_one_and_a_failing_handler_are_refused():
    now = [int(V["webhook"]["timestamp"])]
    realtime = app(now=lambda: now[0])
    good = hook_headers(V["webhook"]["body"])
    send = lambda headers, body=V["webhook"]["body"]: realtime.webhook(body, headers, V["webhook"]["path"])  # noqa: E731

    assert send({**good, "x-wordplus-signature": "x"})[0] == 401
    assert send({**good, "x-wordplus-site": "other"})[0] == 401
    assert send(good, V["webhook"]["body"] + " ")[0] == 401
    now[0] += 400
    assert send(good) == (401, {"code": "stale_signature"})
    now[0] -= 400
    assert send(good)[0] == 204

    def failing(event):
        raise RuntimeError("down")

    # Signed at another time, as a delivery taken already is refused.
    realtime.on("room.occupied", failing)
    assert send(hook_headers(V["webhook"]["body"], str(now[0] - 1)))[0] == 500


def test_a_webhook_takes_a_delivery_once_refusing_a_copy_within_its_window_and_takes_the_same_events_signed_anew():
    now = [int(V["webhook"]["timestamp"])]
    realtime = app(now=lambda: now[0])
    got = []
    realtime.on("user.online", lambda e: got.append(e["id"]))
    body = json.dumps({"events": [{"id": "w1", "type": "user.online", "user": "2", "at": 9}]})
    path = V["webhook"]["path"]

    assert realtime.webhook(body, hook_headers(body), path) == (204, None)
    assert realtime.webhook(body, hook_headers(body), path) == (401, {"code": "replayed_signature"})
    assert got == ["w1"]

    # Tried again by the server: the same events, signed at another time.
    later = str(now[0] - 1)
    assert realtime.webhook(body, hook_headers(body, later), path) == (204, None)
    assert got == ["w1", "w1"]

    # A request that isn't signed keeps nothing: only a signature that held is kept.
    other = str(now[0] - 2)
    assert realtime.webhook(body + " ", hook_headers(body, other), path) == (401, {"code": "bad_signature"})
    assert realtime.webhook(body, {**hook_headers(body, other), "x-wordplus-site": "other"}, path) == (401, {"code": "missing_signature"})
    assert realtime.webhook(body, hook_headers(body, other), path) == (204, None)

    # Once out of its window the copy is stale, whatever was kept.
    now[0] += 400
    assert realtime.webhook(body, hook_headers(body), path) == (401, {"code": "stale_signature"})
    assert len(got) == 3


def test_a_webhook_keeps_its_deliveries_where_the_app_says_for_servers_that_share_them_and_answers_500_when_that_store_fails(monkeypatch, caplog):
    timestamp = int(V["webhook"]["timestamp"])
    kept = {}

    class Shared:
        """A store several servers share, as Redis's SET NX EX is."""

        def add(self, key, seconds):
            if key in kept:
                return False
            kept[key] = seconds
            return True

    for name in ("SITE", "SECRET", "LOCAL_KEY"):
        monkeypatch.setenv("WORDPLUS_" + name, V[name.lower()])
    one = app(now=lambda: timestamp, webhook_deliveries=Shared())
    two = Realtime.from_environment(now=lambda: timestamp, webhook_deliveries=Shared())
    send = lambda realtime: realtime.webhook(V["webhook"]["body"], hook_headers(V["webhook"]["body"]), V["webhook"]["path"])  # noqa: E731

    assert send(one) == (204, None)
    assert send(two) == (401, {"code": "replayed_signature"})
    assert kept == {"wordplus-realtime:webhook:" + V["webhook"]["signature"]: 600}

    class Failing:
        def add(self, key, seconds):
            raise ConnectionError("down")

    assert send(app(now=lambda: timestamp, webhook_deliveries=Failing())) == (500, {"code": "store_failed"})
    assert "the webhook could not keep its delivery" in caplog.text

    # By default, files every worker of the server shares: two instances, as two workers, take a delivery once.
    first, second = app(now=lambda: timestamp), app(now=lambda: timestamp)
    assert send(first) == (204, None)
    assert send(second) == (401, {"code": "replayed_signature"})
    assert FileDeliveries().folder.startswith(tempfile.gettempdir())
    assert len(os.listdir(FileDeliveries().folder)) == 1


def test_the_file_store_keeps_a_key_once_and_takes_it_again_once_its_time_is_past(tmp_path, monkeypatch):
    folder = tmp_path / "deliveries"
    files = FileDeliveries(str(folder))
    assert files.add("a", 600) is True
    assert files.add("a", 600) is False
    assert FileDeliveries(str(folder)).add("a", 600) is False
    assert files.add("b", 600) is True

    # Its file older than its seconds, by its mtime: gone, and taken again.
    a = folder / hashlib.sha1(b"a").hexdigest()
    past = time.time() - 600
    os.utime(a, (past, past))
    assert files.add("a", 600) is True
    assert files.add("a", 600) is False

    # Now and then an add deletes the files past their time.
    os.utime(a, (past, past))
    monkeypatch.setattr(random, "randrange", lambda n: 0)
    assert files.add("c", 600) is True
    assert sorted(f.name for f in folder.iterdir()) == sorted(hashlib.sha1(k).hexdigest() for k in (b"b", b"c"))


def test_the_routes_answer_json_posts_only():
    realtime = app()
    realtime.room("order:{id}", lambda user: str(user) == "42")

    status, body = realtime.answer_request("POST", "application/json; charset=utf-8", "auth", b'{"rooms":["order:1"]}', 42)
    assert status == 200 and "token" in body
    assert realtime.answer_request("GET", "application/json", "auth", b"", 42)[0] == 405
    assert realtime.answer_request("POST", "text/plain", "auth", b"{}", 42)[0] == 415
    assert realtime.answer_request("POST", "application/json", "auth", b"{", 42)[0] == 400
    assert realtime.answer_request("POST", "application/json", "auth", b'{"rooms":"x"}', 42)[0] == 400
    assert realtime.answer_request("POST", "application/json", "other", b"{}", 42)[0] == 404
    assert realtime.answer_request("POST", "application/json", "calls", b'{"line":true}', 0) == (200, {"denied": "no_user"})


def test_the_browsers_settings_carry_a_users_keys_and_identity():
    config = app(base="/realtime/", worker="/realtime-worker.js", api="https://rest.wordplus.cloud").config(42, {"X-CSRFToken": "t"})

    assert config["server"] == "https://ws.wordplus.cloud"
    assert config["api"] == "https://rest.wordplus.cloud"
    assert config["site"] == V["site"]
    assert config["path"] == "/websocket"
    assert config["worker"] == "/realtime-worker.js"
    assert config["auth"] == {"endpoint": "/realtime/auth", "headers": {"X-CSRFToken": "t"}}
    assert config["calls"]["endpoint"] == "/realtime/calls"
    assert config["keys"]["endpoint"] == "/realtime/keys"
    assert len(config["keys"]["entries"]) == 4 and "identity" in config["keys"]
    assert re.fullmatch(r"/realtime/files/[0-9a-f]{12}/realtime-rooms\.min\.js", config["rooms"]) and "grants" not in config
    assert app().config(None)["keys"]["entries"] == []


def test_the_browser_files_are_served_as_the_package_carries_them():
    # From the routes, so a Python app needs no Node and copies nothing (an SDK review, 2026-10-15).
    realtime = app()
    at = realtime.file_at("realtime-worker.js")
    assert re.fullmatch(r"/api/realtime/files/[0-9a-f]{12}/realtime-worker\.js", at)
    version = at.split("/")[4]
    config = realtime.config(None)
    assert [config["worker"], config["rooms"]] == [at, at.replace("realtime-worker.js", "realtime-rooms.min.js")]

    # The copies are the files their manifest names, so a copy left behind fails here.
    with open(os.path.join(FILES_DIR, "files.json"), encoding="utf-8") as f:
        manifest = json.load(f)
    assert list(manifest["files"]) == ["realtime.js", "realtime-worker.js", "realtime-rooms.min.js", "realtime-rooms-e2ee.worker.js", "realtime-ui.min.js", "realtime-ui-streams.min.js", "realtime-ui-recording.min.js", "hls.light.min.js"]
    for name, sha in manifest["files"].items():
        with open(os.path.join(FILES_DIR, name), "rb") as f:
            text = f.read()
        assert hashlib.sha256(text).hexdigest() == sha, name
        status, headers, body = realtime.file("GET", realtime.file_at(name) + "?x=1")
        assert (status, headers["Content-Type"], headers["Cache-Control"], body) == (200, "text/javascript; charset=utf-8", "public, max-age=31536000, immutable", text)

    # By hand with no version: checked again, and not sent again while the same. Another version: kept by nobody.
    _, plain, _ = realtime.file("GET", "/api/realtime/files/realtime.js")
    assert (plain["Cache-Control"], plain["ETag"]) == ("no-cache", '"' + version + '"')
    assert realtime.file("GET", "/api/realtime/files/realtime.js", '"' + version + '"')[0] == 304
    assert realtime.file("GET", "/api/realtime/files/0123456789ab/realtime.js")[1]["Cache-Control"] == "no-store"
    assert realtime.file("HEAD", at)[2] is None

    assert realtime.file("GET", "/api/realtime/files/" + version + "/files.json")[0] == 404
    assert realtime.file("GET", "/api/realtime/files/a/b/realtime.js")[0] == 404
    assert realtime.file("POST", at) is None
    assert realtime.file("GET", "/api/realtime/auth") is None

    # An app that serves them itself.
    own = app(files=False)
    assert own.file("GET", at) is None and "worker" not in own.config(None)
    assert app(worker="/realtime-worker.js").config(None)["worker"] == "/realtime-worker.js"


def test_a_route_at_an_address_of_its_own_is_named_to_the_page_and_found_by_its_path_alone():
    mine = app(routes={"auth": "/permit/rooms", "calls": "/check-call/", "keys": "https://app.example.com/my/keys"})
    config = mine.config(None)

    assert [config["auth"]["endpoint"], config["calls"]["endpoint"], config["keys"]["endpoint"]] == ["/permit/rooms", "/check-call/", "https://app.example.com/my/keys"]
    assert mine.address("webhook") == "/api/realtime/webhook"
    assert mine.route_of("/permit/rooms") == "auth"
    assert mine.route_of("/check-call?x=1") == "calls"
    assert mine.route_of("/my/keys/") == "keys"
    assert mine.route_of("/api/realtime/webhook") == "webhook"
    # Not at their usual addresses any more, and nothing else ending as a route does.
    assert mine.route_of("/api/realtime/calls") is None
    assert mine.route_of("/blog/auth") is None
    # Without addresses of their own, the last part, as before.
    assert app().route_of("/anywhere/calls") == "calls"


def test_every_callback_takes_as_many_arguments_as_it_names():
    realtime = app()
    realtime.room("a:{id}", lambda: True)
    realtime.room("b:{id}", lambda user, params, room: room == "b:1" and params == {"id": "1"})
    assert realtime.authorize(["a:1", "b:1", "b:2"], 7)["denied"] == {"b:2": "forbidden"}


def test_from_the_environment(monkeypatch):
    monkeypatch.setenv("WORDPLUS_SITE", "s1")
    monkeypatch.setenv("WORDPLUS_SECRET", "x")
    monkeypatch.setenv("WORDPLUS_LOCAL_KEY", V["local_key"])
    assert Realtime.from_environment().site == "s1"
    assert Realtime.from_environment().app == "s1"
    assert Realtime.from_environment(app="s2").app == "s2"
    assert Realtime.from_environment(site="s3").app == "s3"


def test_the_app_is_named_app_and_still_site():
    assert Realtime("s1", "x", V["local_key"]).app == "s1"
    assert Realtime(app="s1", secret="x", local_key=V["local_key"]).app == "s1"
    assert Realtime(site="s1", secret="x", local_key=V["local_key"]).app == "s1"
    assert Realtime(app="s1", site="s2", secret="x", local_key=V["local_key"]).config(None)["site"] == "s1"
    with pytest.raises(ValueError, match="WORDPLUS_SITE and WORDPLUS_SECRET"):
        Realtime(secret="x", local_key=V["local_key"])


def test_the_keys_route_names_the_app_for_a_page_that_connects_with_no_options():
    realtime = app()
    assert realtime.keys_answer([], None)["app"] == V["site"]
    assert realtime.keys_answer([], 42)["app"] == V["site"]
    # Keys asked for by name are that and nothing more.
    assert "app" not in realtime.keys_answer(["u:42:1"], 42)


def test_a_rooms_history_keeps_the_seconds_it_names_within_the_clouds_five_minutes():
    realtime = app()
    realtime.room("a:{id}", lambda user: True, history={"last": 30, "seconds": 120})
    realtime.room("b:{id}", lambda user: True, history={"last": 30, "seconds": "120"})
    realtime.room("c:{id}", lambda user: True, history={"last": 30, "seconds": 3600})
    realtime.room("d:{id}", lambda user: True, history={"last": 30, "seconds": 0})

    c = claims(realtime.authorize(["a:1", "b:1", "c:1", "d:1"], 42)["token"], "wordplus-realtime channels v1")
    assert c["r"] == {
        "a:1": {"h": [30, 120 / 86400]},
        "b:1": {"h": [30, 120 / 86400]},
        "c:1": {"h": [30, MAX_HISTORY_DAYS]},
        "d:1": {"h": [30, MAX_HISTORY_DAYS]},
    }


def test_live_streams_sign_easy_streams_own_vectors():
    from wordplus_realtime.realtime import stream_grant

    g = json.loads((pathlib.Path(__file__).parent.parent / "spec" / "stream-grants.json").read_text(encoding="utf-8"))
    key = hmac.new(g["secret"].encode(), b"easy-stream grant v1", hashlib.sha256).digest()
    for case in g["cases"]:
        assert stream_grant({**case["claims"], "aud": "easy-stream"}, key) == case["token"], case["name"]


def test_the_calls_route_answers_a_streams_grant_as_its_rule_and_settings_say_a_visitor_as_a_viewer_only():
    realtime = app()

    def rule(user, params):
        if user == 1:
            return {"role": "host", "quality": "720p"}
        if user == 9:
            return False
        return "viewer" if user is None else {"role": "viewer", "chat": "read", "info": {"name": "Ben", "avatar": "http://not-https.example/b.png"}}

    realtime.streams("show:{id}", rule, stage=False, reactions=True, chat=lambda p: {"offline": "open" if p["id"] == "42" else "closed", "links": False})

    host = realtime.authorize_call({"stream": "show:42"}, 1)
    c = claims(host["token"], "easy-stream grant v1")
    assert list(c) == ["iss", "aud", "str", "role", "sub", "name", "avatar", "q", "stage", "offline", "links", "reactions", "iat", "ms", "exp"]
    assert {k: c[k] for k in list(c)[:12]} == {"iss": V["site"], "aud": "easy-stream", "str": "show:42", "role": "host", "sub": "1", "name": "User 1", "avatar": "https://example.com/1.png", "q": "720p", "stage": False, "offline": "open", "links": False, "reactions": True}
    assert c["exp"] - c["iat"] == 600 and host["exp"] == c["exp"]

    ben = claims(realtime.authorize_call({"stream": "show:7"}, 34)["token"], "easy-stream grant v1")
    assert [ben["role"], ben["sub"], ben["name"], ben["chat"], ben["offline"]] == ["viewer", "34", "Ben", "read", "closed"]
    assert "avatar" not in ben
    visitor = claims(realtime.authorize_call({"stream": "show:7"}, None)["token"], "easy-stream grant v1")
    assert visitor["role"] == "viewer" and "sub" not in visitor

    assert realtime.authorize_call({"stream": "show:7"}, 9) == {"denied": "forbidden"}
    assert realtime.authorize_call({"stream": "talk:7"}, 1) == {"denied": "forbidden"}
    assert realtime.authorize_call({"stream": "show_7"}, 1) == {"denied": "bad_request"}

    realtime.streams("open:{id}", lambda user: "host")
    assert realtime.authorize_call({"stream": "open:1"}, None) == {"denied": "no_user"}


def test_the_keys_may_be_checked_when_first_used_so_a_framework_command_runs_without_them():
    # Django's manage.py, collectstatic in a Docker build: the rules are declared before the keys are set (an SDK review,
    # 2026-10-15). The first token, request or emit says what is missing.
    later = Realtime("", "", "", check_keys=False)
    later.room("order:{id}", lambda user, p: True)
    later.calls("support:{a}:{b}", lambda user, other, p: True)
    assert later.file_at("realtime.js").startswith("/api/realtime/files/")
    with pytest.raises(ValueError, match="WORDPLUS_SITE and WORDPLUS_SECRET"):
        later.config(42)
    with pytest.raises(ValueError, match="WORDPLUS_SITE and WORDPLUS_SECRET"):
        later.to("order:1").emit("updated", {})

    # A local key checked when the keys are first used.
    short = Realtime(V["site"], V["secret"], "short", check_keys=False)
    with pytest.raises(ValueError):
        short.keys.room_label("order:1")


def test_the_local_cloud_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv("WORDPLUS_SITE", V["site"])
    monkeypatch.setenv("WORDPLUS_SECRET", V["secret"])
    monkeypatch.setenv("WORDPLUS_LOCAL_KEY", V["local_key"])
    monkeypatch.setenv("WORDPLUS_REALTIME_SERVER", "http://127.0.0.1:17613")
    monkeypatch.setenv("WORDPLUS_REALTIME_API", "http://127.0.0.1:17613/")
    config = Realtime.from_environment().config(None)
    assert (config["server"], config["api"]) == ("http://127.0.0.1:17613", "http://127.0.0.1:17613")
    assert Realtime.from_environment(server="https://ws.example.test").config(None)["server"] == "https://ws.example.test"


def test_a_user_is_sent_to_from_their_own_handle_as_a_room_from_its_own():
    sent = []
    realtime = app(sent)

    realtime.user(42).emit("notice", {"text": "Hi"}, seal=False, except_tab="tab-1")
    realtime.room("order:42").emit("updated", {"status": "paid"}, seal=False, except_tab="tab-2")

    assert sent[0]["path"] == "/wordplus/realtime/emit"
    assert sent[0]["body"] == {"users": ["42"], "event": "notice", "data": {"text": "Hi"}, "except": "tab-1"}
    assert sent[1]["body"] == {"rooms": ["order:42"], "event": "updated", "data": {"status": "paid"}, "except": "tab-2"}


def test_a_host_on_the_server_has_the_words_a_host_has_on_the_page():
    sent = []
    realtime = app(sent, lambda path: {"ok": True, "muted": True, "changed": True})
    call = realtime.call("meeting:7")

    assert call.mute(42) is True
    assert call.let_speak(43) is True
    assert call.make_listener(43) is True
    assert call.spotlight_on(43) is True
    assert call.spotlight_off(43) is True
    assert call.spotlight_off() is True

    assert [(s["path"], s["body"]) for s in sent] == [
        ("/wordplus/realtime/calls/meeting%3A7/mute", {"user": "42", "track": "microphone"}),
        ("/wordplus/realtime/calls/meeting%3A7/permit", {"user": "43", "publish": True}),
        ("/wordplus/realtime/calls/meeting%3A7/permit", {"user": "43", "publish": False}),
        ("/wordplus/realtime/calls/meeting%3A7/spotlight", {"user": "43", "on": True}),
        ("/wordplus/realtime/calls/meeting%3A7/spotlight", {"user": "43", "on": False}),
        ("/wordplus/realtime/calls/meeting%3A7/spotlight", {"on": False}),
    ]


def test_someone_leaves_a_stream_as_a_room_or_a_call_and_kick_still_does_it():
    sent = []
    realtime = app(sent)

    realtime.stream("show:1").remove(7)
    realtime.stream("show:1").kick(8)

    assert [(s["path"], s["body"]) for s in sent] == [
        ("/wordplus/realtime/streams/show%3A1/kick", {"user": "7"}),
        ("/wordplus/realtime/streams/show%3A1/kick", {"user": "8"}),
    ]


def test_a_name_no_rule_owns_is_said_once_in_the_log_and_refused_as_ever(caplog):
    realtime = app()

    with caplog.at_level("WARNING", logger="wordplus_realtime"):
        assert realtime.authorize(["nothing:1"], 42)["denied"] == {"nothing:1": "no_rule"}
        realtime.authorize(["nothing:1"], 43)
        assert realtime.authorize_call({"call": "nothing:1", "id": "attempt-1", "role": "caller", "to": 43}, 42) == {"denied": "forbidden"}
        assert realtime.authorize_call({"room": "nothing:1"}, 42) == {"denied": "forbidden"}
        assert realtime.authorize_call({"stream": "nothing:1"}, 42) == {"denied": "forbidden"}

    said = [record.getMessage() for record in caplog.records]
    assert len(said) == 4
    assert "'nothing:1'" in said[0] and "realtime.room(" in said[0]
    assert "realtime.call_token(" in said[1]
    assert "realtime.group_call_token(" in said[2]
    assert "realtime.stream_token(" in said[3]


def test_a_user_a_rule_turned_away_says_nothing_in_the_log(caplog):
    realtime = app()
    realtime.room("order:{id}", lambda user, params: False)

    with caplog.at_level("WARNING", logger="wordplus_realtime"):
        assert realtime.authorize(["order:1"], 42)["denied"] == {"order:1": "forbidden"}

    assert caplog.records == []


def test_it_stops_saying_so_after_a_few_names_however_many_a_page_makes_up(caplog):
    realtime = app()

    with caplog.at_level("WARNING", logger="wordplus_realtime"):
        for i in range(40):
            realtime.authorize(["nothing:" + str(i)], 42)

    assert len(caplog.records) == 20


def test_all_of_it_runs_from_async_code_under_aio():
    sent = []
    realtime = app(sent, lambda path: {"ok": True, "count": 3, "changed": True, "ids": {}})
    realtime.room("order:{id}", lambda user, params: True)

    async def go():
        count = await realtime.aio.room("chat:7").count()
        await realtime.aio.to("chat:7").except_tab("tab-1").emit("updated", {"a": 1}, seal=False)
        await realtime.aio.user(42).emit("notice", seal=False)
        changed = await realtime.aio.call("meeting:7").let_speak(43)
        online = await realtime.aio.online.count()
        return count, changed, online

    assert asyncio.run(go()) == (3, True, 3)
    assert [s["path"] for s in sent] == [
        "/wordplus/realtime/rooms/chat%3A7",
        "/wordplus/realtime/emit",
        "/wordplus/realtime/emit",
        "/wordplus/realtime/calls/meeting%3A7/permit",
        "/wordplus/realtime/online?limit=1",
    ]
    assert sent[1]["body"]["except"] == "tab-1"
