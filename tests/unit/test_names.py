"""Place names in another script show with their English name in brackets (seen on a Bangkok trip,
where most stops and areas came back in Thai)."""
import asyncio

import httpx

from app.tools import places, travel
from app.tools.names import display_name, english_area, is_latin


def test_a_thai_name_keeps_its_own_name_and_adds_the_english_one():
    tags = {"name": "วัดราชนัดดารามวรวิหาร", "name:en": "Wat Ratchanatdaram"}
    assert display_name(tags) == "วัดราชนัดดารามวรวิหาร (Wat Ratchanatdaram)"


def test_a_name_already_in_latin_letters_is_left_alone():
    assert display_name({"name": "Shamrock", "name:en": "Shamrock Pub"}) == "Shamrock"
    assert display_name({"name": "Café Zürich"}) == "Café Zürich"


def test_other_english_keys_and_latin_spellings_count():
    assert display_name({"name": "東京タワー", "int_name": "Tokyo Tower"}) == "東京タワー (Tokyo Tower)"
    assert display_name({"name": "東京タワー", "name:ja-Latn": "Tōkyō Tawā"}) == "東京タワー (Tōkyō Tawā)"


def test_with_no_english_name_it_says_what_kind_of_place_it_is():
    assert display_name({"name": "วัดน้อยนางหงษ์"}, "worship", "Bang Phlat") == "วัดน้อยนางหงษ์ (a place of worship in Bang Phlat)"
    assert display_name({"name": "วัดน้อยนางหงษ์"}, "worship", "เขตบางพลัด") == "วัดน้อยนางหงษ์ (a place of worship)"


def test_a_long_name_is_shortened_so_the_english_part_still_fits():
    tags = {"name": "วัดมหาธาตุยุวราชรังสฤษฎิ์ราชวรมหาวิหาร" * 3, "name:en": "Wat Mahathat Yuwaratrangsarit"}
    out = display_name(tags)
    assert len(out) <= 80 and out.endswith("(Wat Mahathat Yuwaratrangsarit)")


def test_an_area_in_another_script_uses_its_english_form_or_is_left_out():
    assert english_area({"addr:suburb": "เขตพระนคร", "addr:suburb:en": "Phra Nakhon"}, "addr:suburb") == "Phra Nakhon"
    assert english_area({"addr:suburb": "เขตพระนคร"}, "addr:suburb") == ""
    assert english_area({"addr:suburb": "เขตพระนคร", "addr:street": "Khao San Road"}, "addr:suburb", "addr:street") == "Khao San Road"
    assert is_latin("Indiranagar") and not is_latin("เขตพระนคร")


def test_a_map_place_in_thai_becomes_a_readable_candidate():
    el = {"type": "node", "id": 1, "lat": 13.75, "lon": 100.5,
          "tags": {"amenity": "place_of_worship", "name": "วัดราชนัดดารามวรวิหาร", "name:en": "Wat Ratchanatdaram",
                   "addr:suburb": "เขตพระนคร"}}
    c = places._to_candidate(el, "INR")
    assert c.name == "วัดราชนัดดารามวรวิหาร (Wat Ratchanatdaram)"
    assert c.area == ""


def test_the_map_search_asks_for_english_and_keeps_the_local_name_too():
    seen = {}

    def handler(req):
        seen.update(dict(req.url.params))
        return httpx.Response(200, json=[{
            "lat": "13.75", "lon": "100.50", "name": "Wat Ratchanatdaram", "category": "amenity",
            "type": "place_of_worship", "osm_type": "node", "osm_id": 7,
            "namedetails": {"name": "วัดราชนัดดารามวรวิหาร", "name:en": "Wat Ratchanatdaram"},
            "address": {"suburb": "Phra Nakhon District"}}])
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    rows = asyncio.run(places._fetch_nominatim(13.75, 100.5, 2000, ["spiritual"], False, http, food_too=False))
    assert seen["accept-language"] == "en" and seen["namedetails"] == "1"
    c = places._to_candidate(rows[0], "INR")
    assert c.name == "วัดราชนัดดารามวรวิหาร (Wat Ratchanatdaram)"
    assert c.area == "Phra Nakhon District"


def test_a_stay_in_thai_shows_its_english_name():
    el = {"lat": 13.75, "lon": 100.5, "tags": {"tourism": "hotel", "name": "โรงแรมรอยัล", "name:en": "Royal Hotel"}}
    stay = travel.pick_stay([el], (13.75, 100.5), "hotel", "INR", 2, 2, "Bangkok")
    assert stay.name == "โรงแรมรอยัล (Royal Hotel)"


def test_the_spelled_out_name_comes_before_a_translation():
    # Lal Qila, not Red Fort: names are written in English letters, not translated
    tags = {"name": "लाल किला", "name:en": "Red Fort", "name:hi-Latn": "Lal Qila"}
    assert display_name(tags) == "लाल किला (Lal Qila)"
    assert display_name({"name": "すき家", "name:ja_rm": "Sukiya", "name:en": "Sukiya Beef Bowl"}) == "すき家 (Sukiya)"
