"""
The workshop wiki serves a bundle file, filtered by the caller's tier.

What must hold is that a note a caller may not open leaves no trace in what
they get back: it is not in the index, in a note's links or backlinks, in the
graph or in search, and a link to it inside a note's text is reduced to its
words. Hidden and absent notes both answer 404.

No database: the bundle is a temp file, the users come from the in-memory
stand-in in conftest.py.
"""
import json
import os
from urllib.parse import quote

import pytest

from app.core.auth import CAP_WORKSHOP_2026
from app.services.wiki_service import CAP_WIKI_INTERNAL, fold, get_wiki_store


def _link(nid, text, lang="hr", cls="wl"):
    # The shape app/scripts/wiki/build_wiki.py emits (Vault.anchor).
    return f'<a class="{cls}" href="/2026Workshop/{lang}/n/{quote(nid, safe="")}" data-id="{nid}">{text}</a>'


def _note(nid, section, tier, md_hr, md_en=None, out=(), inn=(), title_en=None):
    return {
        "id": nid, "section": section, "tier": tier, "type": "pojam", "tags": ["tema/tdeb"],
        "aliases": [], "created": "2026-11-03", "updated": "2026-11-04",
        "title": {"hr": nid, "en": title_en},
        "md": {"hr": md_hr, "en": md_en},
        "en_status": "ok" if md_en is not None else "missing",
        "badges": {"R": 1}, "out": list(out), "in": list(inn),
    }


BUNDLE = {
    "version": 1,
    "built": "2026-11-07T12:00",
    "sections": ["concepts", "drive"],
    "notes": {
        "Slaba homeostaza": _note(
            "Slaba homeostaza", "concepts", "open",
            "- `R` Vidi " + _link("Čovjek", "čovjeka") + " i " + _link("Interni izvještaj", "izvještaj C1")
            + ' · <span class="audio-embed">🎙 X' + " · " + _link("Tajna", "transkript", cls="wl wl-rec") + "</span>"
            + "\n- Ključna riječ kvazistacionarnost.",
            "- `R` See " + _link("Čovjek", "human", "en") + " and " + _link("Interni izvještaj", "report C1", "en"),
            out=["Čovjek", "Interni izvještaj", "Tajna"], title_en="Weak homeostasis"),
        "Čovjek": _note("Čovjek", "concepts", "open", "Organizam.", "Organism.",
                        inn=["Slaba homeostaza", "Interni izvještaj"], title_en="Human"),
        "Interni izvještaj": _note(
            "Interni izvještaj", "drive", "internal", "Tajni projektni podatak " + _link("Čovjek", "čovjek") + ".",
            out=["Čovjek"], inn=["Slaba homeostaza"]),
        "Tajna": _note("Tajna", "drive", "raw", "Sirova građa.", inn=["Slaba homeostaza"]),
    },
    "assets": {},
}


@pytest.fixture
def bundle_path(tmp_path, monkeypatch):
    from app.core.config import settings
    path = tmp_path / "wiki-bundle.json"
    path.write_text(json.dumps(BUNDLE, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(settings, "WIKI_BUNDLE_PATH", str(path))
    return path


@pytest.fixture
def readers(make_user):
    return {
        "member": make_user("member@example.org", roles=["knowledge_explorator"],
                            capabilities=[CAP_WORKSHOP_2026]),
        "insider": make_user("insider@example.org", roles=["knowledge_explorator"],
                             capabilities=[CAP_WORKSHOP_2026, CAP_WIKI_INTERNAL]),
        "admin": make_user("admin@example.org", roles=["administrator"]),
    }


def _get(client, auth_header, user, path, **params):
    return client.get(path, headers=auth_header(user), params=params)


def _ids(index):
    return {n["id"] for n in index["notes"]}


def test_index_follows_the_tier(client, auth_header, readers, bundle_path):
    seen = {who: _ids(_get(client, auth_header, u, "/api/wiki/index").json()) for who, u in readers.items()}
    assert seen["member"] == {"Slaba homeostaza", "Čovjek"}
    assert seen["insider"] == {"Slaba homeostaza", "Čovjek", "Interni izvještaj"}
    assert seen["admin"] == set(BUNDLE["notes"])


def test_a_member_sees_no_trace_of_hidden_notes(client, auth_header, readers, bundle_path):
    note = _get(client, auth_header, readers["member"], "/api/wiki/notes/" + quote("Slaba homeostaza")).json()
    assert note["out"] == ["Čovjek"]
    for md in note["md"].values():
        assert 'data-id="Interni izvještaj"' not in md
        assert "Tajna" not in md and "transkript" not in md
        assert 'data-id="Čovjek"' in md
    # The words of a hidden link stay, the link does not.
    assert '<span class="wl wl-hidden">izvještaj C1</span>' in note["md"]["hr"]

    human = _get(client, auth_header, readers["member"], "/api/wiki/notes/" + quote("Čovjek")).json()
    assert human["in"] == ["Slaba homeostaza"]

    graph = _get(client, auth_header, readers["member"], "/api/wiki/graph").json()
    assert {n["id"] for n in graph["nodes"]} == {"Slaba homeostaza", "Čovjek"}
    assert graph["edges"] == [["Slaba homeostaza", "Čovjek"]]


def test_hidden_and_absent_notes_both_404(client, auth_header, readers, bundle_path):
    for nid in ("Interni izvještaj", "Tajna", "Nema je"):
        r = _get(client, auth_header, readers["member"], "/api/wiki/notes/" + quote(nid))
        assert r.status_code == 404, nid
    r = _get(client, auth_header, readers["insider"], "/api/wiki/notes/" + quote("Tajna"))
    assert r.status_code == 404
    r = _get(client, auth_header, readers["insider"], "/api/wiki/notes/" + quote("Interni izvještaj"))
    assert r.status_code == 200
    assert r.json()["in"] == ["Slaba homeostaza"]


def test_search_ignores_diacritics_and_respects_the_tier(client, auth_header, readers, bundle_path):
    hits = _get(client, auth_header, readers["member"], "/api/wiki/search", q="kvazistacionarnost").json()["results"]
    assert [h["id"] for h in hits] == ["Slaba homeostaza"]
    # "covjek" finds "Čovjek" by its title.
    hits = _get(client, auth_header, readers["member"], "/api/wiki/search", q="covjek").json()["results"]
    assert hits[0]["id"] == "Čovjek"
    # The internal note's text is not searchable for a member …
    assert _get(client, auth_header, readers["member"], "/api/wiki/search", q="tajni").json()["results"] == []
    # … but is for someone who may read it.
    hits = _get(client, auth_header, readers["insider"], "/api/wiki/search", q="tajni").json()["results"]
    assert [h["id"] for h in hits] == ["Interni izvještaj"]


def test_english_falls_back_to_croatian(client, auth_header, readers, bundle_path):
    note = _get(client, auth_header, readers["admin"], "/api/wiki/notes/" + quote("Interni izvještaj")).json()
    assert note["md"]["en"] is None and note["en_status"] == "missing"
    hits = _get(client, auth_header, readers["admin"], "/api/wiki/search", q="projektni", lang="en").json()["results"]
    assert [h["id"] for h in hits] == ["Interni izvještaj"]


def test_a_replaced_bundle_is_picked_up(client, auth_header, readers, bundle_path):
    assert len(_get(client, auth_header, readers["member"], "/api/wiki/index").json()["notes"]) == 2
    changed = json.loads(json.dumps(BUNDLE))
    changed["notes"]["Novi pojam"] = _note("Novi pojam", "concepts", "open", "Novo.")
    bundle_path.write_text(json.dumps(changed, ensure_ascii=False), encoding="utf-8")
    st = os.stat(bundle_path)
    os.utime(bundle_path, (st.st_atime, st.st_mtime + 5))
    assert "Novi pojam" in _ids(_get(client, auth_header, readers["member"], "/api/wiki/index").json())


def test_no_bundle_is_a_clear_503(client, auth_header, readers, tmp_path, monkeypatch):
    from app.core.config import settings
    monkeypatch.setattr(settings, "WIKI_BUNDLE_PATH", str(tmp_path / "missing.json"))
    r = _get(client, auth_header, readers["member"], "/api/wiki/index")
    assert r.status_code == 503
    assert "not been published" in r.json()["detail"]


def test_reload_is_for_administrators(client, auth_header, readers, bundle_path):
    r = client.post("/api/wiki/reload", headers=auth_header(readers["member"]))
    assert r.status_code == 403
    r = client.post("/api/wiki/reload", headers=auth_header(readers["admin"]))
    assert r.status_code == 200 and r.json()["notes"] == len(BUNDLE["notes"])


def test_fold_keeps_positions():
    text = "Đurđa čita Š-ž KAPPA κ"
    assert len(fold(text)) == len(text)
    assert fold(text).startswith("durda cita s-z kappa")


def test_one_store_per_path(tmp_path):
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    assert get_wiki_store(str(a)) is get_wiki_store(str(a))
    assert get_wiki_store(str(a)) is not get_wiki_store(str(b))


# --------------------------------------------------------------------------- #
# Who may open the wiki at all                                                  #
# --------------------------------------------------------------------------- #

WIKI_GETS = ["/api/wiki/index", "/api/wiki/graph", "/api/wiki/notes/" + quote("Čovjek")]


def test_new_accounts_do_not_see_the_wiki(client, auth_header, make_user, bundle_path):
    """New users and new experts start without it; only a grant opens it."""
    newcomers = [
        make_user("new@example.org", roles=["knowledge_explorator"]),
        make_user("new-expert@example.org", roles=["knowledge_explorator"], capabilities=["sf_elicitation"]),
        make_user("curator@example.org", roles=["knowledge_curator"]),
        make_user("external@example.org", roles=["external_contributor"], capabilities=["sf_elicitation"]),
    ]
    for user in newcomers:
        for path in WIKI_GETS:
            assert _get(client, auth_header, user, path).status_code == 403, (user["email"], path)
        assert _get(client, auth_header, user, "/api/wiki/search", q="x").status_code == 403


def test_the_grant_opens_the_wiki_to_an_external_expert_and_nothing_else(
        client, auth_header, make_user, bundle_path):
    expert = make_user("visitor@example.org", roles=["external_contributor"],
                       capabilities=["sf_elicitation", CAP_WORKSHOP_2026])
    for path in WIKI_GETS:
        assert _get(client, auth_header, expert, path).status_code == 200, path
    # Still confined everywhere else.
    assert _get(client, auth_header, expert, "/api/documents/").status_code == 403
    assert _get(client, auth_header, expert, "/api/chat/sessions").status_code == 403
    # And no administration of the wiki.
    assert _get(client, auth_header, expert, "/api/wiki/access").status_code == 403


def test_an_administrator_lists_and_grants_access(client, auth_header, make_user, readers, bundle_path):
    admin = readers["admin"]
    expert = make_user("expert@example.org", roles=["knowledge_explorator"], capabilities=["sf_elicitation"])
    plain = make_user("plain@example.org", roles=["knowledge_explorator"])

    listing = _get(client, auth_header, admin, "/api/wiki/access").json()
    rows = {u["email"]: u for u in listing["users"]}
    assert rows["expert@example.org"]["is_expert"] and not rows["expert@example.org"]["has_access"]
    assert not rows["plain@example.org"]["is_expert"]
    assert rows["admin@example.org"]["has_access"] and not rows["admin@example.org"]["is_expert"]
    assert rows["member@example.org"]["granted"]

    r = client.post("/api/wiki/access", headers=auth_header(admin),
                    json={"user_ids": [str(expert["_id"]), str(plain["_id"])], "granted": True})
    assert r.status_code == 200 and r.json()["matched"] == 2
    assert _get(client, auth_header, expert, "/api/wiki/index").status_code == 200
    assert _get(client, auth_header, plain, "/api/wiki/index").status_code == 200

    r = client.post("/api/wiki/access", headers=auth_header(admin),
                    json={"user_ids": [str(plain["_id"])], "granted": False})
    assert r.status_code == 200
    assert _get(client, auth_header, plain, "/api/wiki/index").status_code == 403
    assert _get(client, auth_header, expert, "/api/wiki/index").status_code == 200


def test_granting_is_for_administrators_and_checks_its_input(client, auth_header, readers, bundle_path):
    r = client.post("/api/wiki/access", headers=auth_header(readers["member"]),
                    json={"user_ids": [str(readers["member"]["_id"])], "granted": True})
    assert r.status_code == 403
    admin = auth_header(readers["admin"])
    assert client.post("/api/wiki/access", headers=admin,
                       json={"user_ids": ["not-an-id"], "granted": True}).status_code == 400
    assert client.post("/api/wiki/access", headers=admin,
                       json={"user_ids": [], "granted": True}).status_code == 422
    assert client.post("/api/wiki/access", headers=admin,
                       json={"user_ids": ["6560f0f0f0f0f0f0f0f0f0f0"], "granted": True}).status_code == 404


# --------------------------------------------------------------------------- #
# A second workshop: the same routes with ?workshop=                           #
# --------------------------------------------------------------------------- #

OSIJEK = {
    "version": 1,
    "built": "2026-12-06T12:00",
    "sections": ["concepts", "journal"],
    "notes": {
        # The same id as a note of the first workshop, with other content.
        "Slaba homeostaza": _note("Slaba homeostaza", "concepts", "open",
                                  "Koliko je jaka slaba homeostaza u Osijeku."),
        "2026-11-30": _note("2026-11-30", "journal", "open", "Dan 1 u Osijeku."),
    },
    "assets": {},
}


@pytest.fixture
def osijek_path(tmp_path, monkeypatch):
    from app.core.config import settings
    path = tmp_path / "osijek" / "wiki-bundle.json"
    path.parent.mkdir()
    path.write_text(json.dumps(OSIJEK, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(settings, "WIKI_OSIJEK_BUNDLE_PATH", str(path))
    return path


def test_each_workshop_serves_its_own_bundle(client, auth_header, readers, bundle_path, osijek_path):
    member = readers["member"]
    first = _ids(_get(client, auth_header, member, "/api/wiki/index").json())
    same = _ids(_get(client, auth_header, member, "/api/wiki/index", workshop="2026Workshop").json())
    osijek = _ids(_get(client, auth_header, member, "/api/wiki/index", workshop="2026OsijekWorkshop").json())
    assert first == same and "Čovjek" in first
    assert osijek == {"Slaba homeostaza", "2026-11-30"}

    nid = "/api/wiki/notes/" + quote("Slaba homeostaza")
    assert "Osijeku" not in _get(client, auth_header, member, nid).json()["md"]["hr"]
    assert "Osijeku" in _get(client, auth_header, member, nid, workshop="2026OsijekWorkshop").json()["md"]["hr"]
    r = _get(client, auth_header, member, "/api/wiki/notes/" + quote("Čovjek"), workshop="2026OsijekWorkshop")
    assert r.status_code == 404

    graph = _get(client, auth_header, member, "/api/wiki/graph", workshop="2026OsijekWorkshop").json()
    assert {n["id"] for n in graph["nodes"]} == osijek
    hits = _get(client, auth_header, member, "/api/wiki/search", q="osijeku", workshop="2026OsijekWorkshop").json()
    assert {h["id"] for h in hits["results"]} == osijek
    assert _get(client, auth_header, member, "/api/wiki/search", q="osijeku").json()["results"] == []


def test_an_unknown_workshop_is_refused(client, auth_header, readers, bundle_path, osijek_path):
    r = _get(client, auth_header, readers["admin"], "/api/wiki/index", workshop="../../etc")
    assert r.status_code == 422


def test_an_unpublished_workshop_is_a_clear_503(client, auth_header, readers, bundle_path, tmp_path, monkeypatch):
    from app.core.config import settings
    monkeypatch.setattr(settings, "WIKI_OSIJEK_BUNDLE_PATH", str(tmp_path / "missing.json"))
    r = _get(client, auth_header, readers["member"], "/api/wiki/index", workshop="2026OsijekWorkshop")
    assert r.status_code == 503
    assert _get(client, auth_header, readers["member"], "/api/wiki/index").status_code == 200


def test_the_one_grant_opens_both_workshops(client, auth_header, make_user, bundle_path, osijek_path):
    plain = make_user("plain-osijek@example.org", roles=["knowledge_explorator"])
    expert = make_user("external-osijek@example.org", roles=["external_contributor"],
                       capabilities=["sf_elicitation", CAP_WORKSHOP_2026])
    r = _get(client, auth_header, plain, "/api/wiki/index", workshop="2026OsijekWorkshop")
    assert r.status_code == 403
    r = _get(client, auth_header, expert, "/api/wiki/index", workshop="2026OsijekWorkshop")
    assert r.status_code == 200
