"""The everyday Kalagh tools: send, send media, find and read by name.

Every provider here is a fake transport; what is asserted is what a caller or a
recipient would observe - the request that went out (or that none did) and the
compact answer that came back.
"""

import asyncio
import json
import sqlite3
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from memory_mcp import kalagh_cli
from memory_mcp.config import settings
from memory_mcp.db import registry
from memory_mcp.providers import kalagh, kalagh_aliases, kalagh_messaging
from memory_mcp.tools import kalagh as tools

KEY = "kalagh-messaging-key-0123456789abcdef"
WHATSAPP = "https://wa.test"
TELEGRAM = "https://tg.test"
TELEGRAM_BOT = "https://tgbot.test"

WHATSAPP_PERSONAL = 2
TELEGRAM_PERSONAL = 4
TELEGRAM_BOT_CODE = 5
PRIVATE = 1
GROUP = 2
OPEN = 6

Handler = Callable[[httpx.Request], httpx.Response]


def chat(chat_id: str, name: str, kind: int = PRIVATE, platform_id: str | None = None, **extra):
    return {
        "id": chat_id,
        "name": name,
        "type": kind,
        "isGroup": kind != PRIVATE,
        "platformId": platform_id or f"{chat_id}@pid",
        "lastMessageAt": "2026-12-01T10:00:00.000Z",
        **extra,
    }


def contact(contact_id: str, name: str, platform_id: str | None = None, **extra):
    return {
        "id": contact_id,
        "publicName": name,
        "platformId": platform_id or f"{contact_id}@pid",
        **extra,
    }


class Deployment:
    """One fake Kalagh provider: its platform, one Open channel, chats and contacts."""

    def __init__(self, base: str, platform: int, platform_name: str, channel_id: str) -> None:
        self.base = base
        self.platform = platform
        self.platform_name = platform_name
        self.channel_id = channel_id
        self.chats: list[dict] = []
        self.contacts: list[dict] = []
        self.info_up = True
        self.overrides: dict[str, Handler] = {}

    def answer(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/kalagh/")
        if path in self.overrides:
            return self.overrides[path](request)
        if path == "info":
            if not self.info_up:
                return httpx.Response(503, json={"success": False, "error": "down", "code": 503})
            return httpx.Response(
                200, json={"platform": self.platform, "platformName": self.platform_name}
            )
        if path == "health":
            return httpx.Response(200, json={"status": "ok"})
        body = json.loads(request.content) if request.content and path != "messages/send-media" else {}
        return self._operation(path, body)

    def _operation(self, path: str, body: dict) -> httpx.Response:
        match path:
            case "channels/list":
                channel = {
                    "id": self.channel_id, "title": f"{self.platform_name} line",
                    "platform": self.platform, "state": OPEN,
                }
                return httpx.Response(200, json={"channels": [channel], "total": 1})
            case "chats/search":
                # The provider's search is a case-sensitive SQL LIKE.
                rows = [c for c in self.chats if body["query"] in c["name"]]
                return httpx.Response(200, json=rows)
            case "contacts/search":
                rows = [c for c in self.contacts if body["query"] in c["publicName"]]
                return httpx.Response(200, json=rows)
            case "chats/list":
                return httpx.Response(200, json={"chats": self.chats, "total": len(self.chats)})
            case "chats/get":
                found = [c for c in self.chats if c["id"] == body.get("chatId")]
                if not found:
                    return httpx.Response(404, json={"success": False, "error": "Chat not found", "code": 404})
                return httpx.Response(200, json={"chat": {**found[0], "channelId": self.channel_id}})
            case "contacts/get":
                return httpx.Response(404, json={"success": False, "error": "Contact not found", "code": 404})
            case "messages/send" | "messages/send-media" | "messages/send-location" | "messages/send-contact" | "messages/reply":
                return httpx.Response(200, json={"message": sent_echo()})
        return httpx.Response(404, json={"success": False, "error": "Not found", "code": 404})


def sent_echo() -> dict:
    """What the provider answers a send with: the whole stored message."""
    return {
        "id": "msg-1",
        "createdAt": "2026-12-12T09:00:00.000Z",
        "content": {"type": 1, "message": "x" * 5000},
        "rawMessage": {"blob": "A" * 50_000},
        "metadata": {"side": "channel"},
    }


class Fleet:
    """Every fake deployment, keyed by host, plus a log of what was asked."""

    def __init__(self) -> None:
        self.deployments: dict[str, Deployment] = {}
        self.requests: list[httpx.Request] = []

    def add(self, name: str, base: str, platform: int, platform_name: str) -> Deployment:
        deployment = Deployment(base, platform, platform_name, f"ch-{name}")
        self.deployments[httpx.URL(base).host] = deployment
        kalagh.add_integration(name, base, KEY)
        return deployment

    def handle(self, request: httpx.Request) -> httpx.Response:
        request.read()
        self.requests.append(request)
        return self.deployments[request.url.host].answer(request)

    def calls(self, method: str, host: str | None = None) -> list[httpx.Request]:
        return [
            r for r in self.requests
            if r.url.path == f"/api/kalagh/{method}" and (host is None or r.url.host == host)
        ]

    def body(self, method: str, index: int = -1) -> dict:
        return json.loads(self.calls(method)[index].content)

    def sends(self) -> list[httpx.Request]:
        return [r for r in self.requests if "/messages/send" in r.url.path or r.url.path.endswith("/reply")]


@pytest.fixture
def fleet(monkeypatch):
    kalagh_messaging.cache.clear()
    fake = Fleet()
    transport = httpx.MockTransport(fake.handle)
    real_init = httpx.Client.__init__

    def patched(self, *args, **kwargs):
        kwargs["transport"] = transport
        real_init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "__init__", patched)
    yield fake
    kalagh_messaging.cache.clear()


@pytest.fixture
def whatsapp(fleet):
    return fleet.add("wa", WHATSAPP, WHATSAPP_PERSONAL, "WhatsappPersonal")


def _size(value) -> int:
    return len(json.dumps(value))


class TestResolutionByName:
    def test_one_exact_match_sends(self, fleet, whatsapp):
        whatsapp.chats = [chat("c-sircon", "Sircon"), chat("c-other", "Maryam")]

        answer = tools.kalagh_send("Sircon", platform="whatsapp", text="hello")

        assert answer == {
            "status": "sent",
            "platform": "whatsapp",
            "channel": "WhatsappPersonal line",
            "recipient": {"name": "Sircon", "kind": "person", "id": "c-sircon"},
            "message_id": "msg-1",
            "at": "2026-12-12T09:00:00.000Z",
            "resolved_by": "lookup",
        }
        assert fleet.body("messages/send") == {
            "channelId": "ch-wa", "chatId": "c-sircon",
            "content": {"type": 1, "message": "hello"},
        }

    def test_two_whole_word_matches_send_nothing_and_list_candidates(self, fleet, whatsapp):
        whatsapp.chats = [chat("c-1", "Ali Reza"), chat("c-2", "Ali Karimi")]

        answer = tools.kalagh_send("Ali", text="hi")

        assert answer["status"] == "ambiguous"
        assert {c["id"] for c in answer["candidates"]} == {"c-1", "c-2"}
        assert fleet.sends() == []

    def test_an_exact_match_beats_whole_word_matches(self, fleet, whatsapp):
        whatsapp.chats = [chat("c-1", "Ali"), chat("c-2", "Ali Karimi")]

        answer = tools.kalagh_send("Ali", text="hi")

        assert answer["recipient"]["id"] == "c-1"

    def test_one_whole_word_match_sends(self, fleet, whatsapp):
        # The user's words: contact "Sircon Bay", "send to Sircon" - that is fine.
        whatsapp.chats = [chat("c-1", "Sircon Bay"), chat("c-2", "Maryam")]

        answer = tools.kalagh_send("Sircon", text="hi")

        assert answer["status"] == "sent"
        assert answer["recipient"]["id"] == "c-1"

    def test_part_of_a_word_never_sends(self, fleet, whatsapp):
        # The user's words: "send to Sir" must not reach "Sircon".
        whatsapp.chats = [chat("c-1", "Sircon Bay")]

        answer = tools.kalagh_send("Sir", text="hi")

        assert answer["status"] == "ambiguous"
        assert [(c["id"], c["tier"]) for c in answer["candidates"]] == [("c-1", "partial")]
        assert fleet.sends() == []

    def test_two_people_sharing_a_whole_word_are_both_offered(self, fleet, whatsapp):
        whatsapp.chats = [chat("c-1", "Sircon Bay"), chat("c-2", "Sircon Ahmadi")]

        answer = tools.kalagh_send("Sircon", text="hi")

        assert answer["status"] == "ambiguous"
        assert {(c["id"], c["tier"]) for c in answer["candidates"]} == {("c-1", "word"), ("c-2", "word")}
        assert fleet.sends() == []

    def test_exact_name_wins_over_a_longer_name_with_that_word(self, fleet, whatsapp):
        whatsapp.chats = [chat("c-bay", "Sircon Bay"), chat("c-exact", "Sircon")]

        answer = tools.kalagh_send("Sircon", text="hi")

        assert answer["recipient"]["id"] == "c-exact"

    def test_a_multi_word_query_matches_adjacent_whole_words(self, fleet, whatsapp):
        whatsapp.chats = [chat("c-1", "Sircon Bay Jr")]

        assert tools.kalagh_send("Sircon Bay", text="hi")["recipient"]["id"] == "c-1"
        assert tools.kalagh_send("Bay Jr", text="hi")["recipient"]["id"] == "c-1"
        assert tools.kalagh_send("Bay Sircon", text="hi")["status"] == "not_found"

    def test_words_with_a_gap_between_them_never_send(self, fleet, whatsapp):
        whatsapp.chats = [chat("c-1", "Sircon Bay Jr")]

        answer = tools.kalagh_send("Sircon Jr", text="hi")

        assert answer["status"] == "ambiguous"
        assert [(c["id"], c["tier"]) for c in answer["candidates"]] == [("c-1", "gapped")]
        assert fleet.sends() == []

    def test_separators_split_words(self, fleet, whatsapp):
        whatsapp.chats = [chat("c-1", "sircon_bay-team")]

        answer = tools.kalagh_send("Bay", text="hi")

        assert answer["recipient"]["id"] == "c-1"

    def test_persian_name_matches_across_arabic_and_persian_yeh(self, fleet, whatsapp):
        # Stored with the Arabic yeh and kaf, typed with the Persian ones.
        whatsapp.chats = [chat("c-1", "علي كريمي"), chat("c-2", "مریم")]

        word = tools.kalagh_send("علی", text="سلام")
        exact = tools.kalagh_send("علی کریمی", text="سلام")

        assert word["recipient"]["id"] == "c-1"
        assert exact["recipient"]["id"] == "c-1"

    def test_arabic_script_letters_keep_their_hamza_and_madda(self):
        assert kalagh_messaging.fold("آرش") == "آرش"
        assert kalagh_messaging.fold("آرش") != kalagh_messaging.fold("ارش")

    def test_a_substring_only_match_is_not_enough_to_send(self, fleet, whatsapp):
        whatsapp.chats = [chat("c-1", "Natalie")]

        answer = tools.kalagh_send("tali", text="hi")

        assert answer["status"] == "ambiguous"
        assert [c["id"] for c in answer["candidates"]] == ["c-1"]
        assert fleet.sends() == []

    def test_no_match_is_not_found(self, fleet, whatsapp):
        whatsapp.chats = [chat("c-1", "Maryam")]

        answer = tools.kalagh_send("Sircon", text="hi")

        assert answer == {"status": "not_found", "candidates": [], "resolved_by": "lookup"}
        assert fleet.sends() == []

    def test_case_and_diacritics_are_ignored_through_the_directory(self, fleet, whatsapp):
        whatsapp.chats = [chat("c-1", "Sırcon Öztürk")]

        answer = tools.kalagh_send("sircon ozturk", text="hi")

        assert answer["status"] == "sent"
        assert answer["recipient"]["id"] == "c-1"
        assert fleet.calls("chats/list"), "the case-sensitive search missed; the directory must be read"

    def test_a_contact_with_no_chat_is_sent_by_contact_id(self, fleet, whatsapp):
        whatsapp.contacts = [contact("p-1", "Maurice Dupont")]

        answer = tools.kalagh_send("Maurice Dupont", text="hi")

        assert answer["recipient"] == {"name": "Maurice Dupont", "kind": "person", "id": "p-1"}
        assert fleet.body("messages/send")["contactId"] == "p-1"

    def test_a_contact_who_has_a_chat_is_one_candidate(self, fleet, whatsapp):
        whatsapp.chats = [chat("c-1", "Maurice", platform_id="33600@s.whatsapp.net")]
        whatsapp.contacts = [contact("p-1", "Maurice", platform_id="33600@s.whatsapp.net")]

        answer = tools.kalagh_send("Maurice", text="hi")

        assert answer["recipient"]["id"] == "c-1"

    def test_an_id_from_find_is_used_as_is(self, fleet, whatsapp):
        chat_id = "20261011-0932-0c29-7f3a-0000000000b7"
        whatsapp.chats = [chat(chat_id, "Anything")]

        answer = tools.kalagh_send(chat_id, text="hi")

        assert answer["recipient"]["id"] == chat_id
        assert not fleet.calls("chats/search")


class TestDirectAddresses:
    def test_a_phone_number_is_sent_without_a_lookup(self, fleet, whatsapp):
        answer = tools.kalagh_send("+98 912 123-4567", text="hi")

        assert answer["status"] == "sent"
        assert fleet.body("messages/send")["phoneNumber"] == "+989121234567"
        assert not fleet.calls("chats/search") and not fleet.calls("contacts/search")

    def test_a_username_is_sent_without_a_lookup_on_telegram(self, fleet):
        fleet.add("tg", TELEGRAM, TELEGRAM_PERSONAL, "TelegramPersonal")

        answer = tools.kalagh_send("@kalagh_support", text="hi")

        assert fleet.body("messages/send")["username"] == "kalagh_support"
        assert answer["status"] == "sent"
        assert not fleet.calls("chats/search")

    def test_a_username_on_whatsapp_is_refused_before_sending(self, fleet, whatsapp):
        answer = tools.kalagh_send("@someone", text="hi")

        assert answer["code"] == "username_unsupported"
        assert fleet.sends() == []


class TestChatType:
    def test_a_person_and_a_group_of_one_name_are_ambiguous(self, fleet, whatsapp):
        whatsapp.chats = [chat("c-p", "Falcon"), chat("c-g", "Falcon", kind=GROUP)]

        answer = tools.kalagh_send("Falcon", text="hi")

        assert answer["status"] == "ambiguous"
        assert {c["kind"] for c in answer["candidates"]} == {"person", "group"}

    def test_chat_type_group_picks_the_group(self, fleet, whatsapp):
        whatsapp.chats = [chat("c-p", "Falcon"), chat("c-g", "Falcon", kind=GROUP)]

        answer = tools.kalagh_send("Falcon", text="hi", chat_type="group")

        assert answer["recipient"] == {"name": "Falcon", "kind": "group", "id": "c-g"}


class TestPlatforms:
    def test_one_configured_platform_needs_no_platform_argument(self, fleet, whatsapp):
        whatsapp.chats = [chat("c-1", "Sircon")]

        answer = tools.kalagh_send("Sircon", text="hi")

        assert answer["platform"] == "whatsapp"

    def test_two_platforms_without_a_platform_argument_are_refused(self, fleet, whatsapp):
        fleet.add("tg", TELEGRAM, TELEGRAM_PERSONAL, "TelegramPersonal")

        answer = tools.kalagh_send("Sircon", text="hi")

        assert answer["code"] == "platform_required"
        assert fleet.sends() == []

    def test_platform_picks_the_matching_integration(self, fleet, whatsapp):
        telegram = fleet.add("tg", TELEGRAM, TELEGRAM_PERSONAL, "TelegramPersonal")
        whatsapp.chats = [chat("c-wa", "Sircon")]
        telegram.chats = [chat("c-tg", "Sircon")]

        answer = tools.kalagh_send("Sircon", platform="Telegram", text="hi")

        assert answer["recipient"]["id"] == "c-tg"
        assert fleet.sends()[0].url.host == "tg.test"

    def test_two_telegram_integrations_with_the_person_in_one(self, fleet):
        personal = fleet.add("tg", TELEGRAM, TELEGRAM_PERSONAL, "TelegramPersonal")
        fleet.add("tgbot", TELEGRAM_BOT, TELEGRAM_BOT_CODE, "TelegramBot")
        personal.chats = [chat("c-tg", "Sircon")]

        answer = tools.kalagh_send("Sircon", platform="telegram", text="hi")

        assert answer["status"] == "sent"
        assert [r.url.host for r in fleet.sends()] == ["tg.test"]

    def test_two_telegram_integrations_with_the_person_in_both(self, fleet):
        personal = fleet.add("tg", TELEGRAM, TELEGRAM_PERSONAL, "TelegramPersonal")
        bot = fleet.add("tgbot", TELEGRAM_BOT, TELEGRAM_BOT_CODE, "TelegramBot")
        personal.chats = [chat("c-1", "Sircon")]
        bot.chats = [chat("c-2", "Sircon")]

        answer = tools.kalagh_send("Sircon", platform="telegram", text="hi")

        assert answer["status"] == "ambiguous"
        labels = {(c["integration"], c["platform_name"]) for c in answer["candidates"]}
        assert labels == {("tg", "TelegramPersonal"), ("tgbot", "TelegramBot")}
        assert fleet.sends() == []

    def test_an_explicit_integration_skips_the_others(self, fleet):
        personal = fleet.add("tg", TELEGRAM, TELEGRAM_PERSONAL, "TelegramPersonal")
        bot = fleet.add("tgbot", TELEGRAM_BOT, TELEGRAM_BOT_CODE, "TelegramBot")
        personal.chats = [chat("c-1", "Sircon")]
        bot.chats = [chat("c-2", "Sircon")]

        answer = tools.kalagh_send("Sircon", platform="telegram", integration="tgbot", text="hi")

        assert answer["recipient"]["id"] == "c-2"
        assert not fleet.calls("chats/search", host="tg.test")

    def test_an_integration_whose_info_is_down_is_left_out_and_named(self, fleet):
        personal = fleet.add("tg", TELEGRAM, TELEGRAM_PERSONAL, "TelegramPersonal")
        bot = fleet.add("tgbot", TELEGRAM_BOT, TELEGRAM_BOT_CODE, "TelegramBot")
        personal.chats = [chat("c-1", "Sircon")]
        bot.info_up = False

        answer = tools.kalagh_send("Sircon", platform="telegram", text="hi")

        assert answer["status"] == "sent"
        assert answer["unreachable"] == ["tgbot"]

    def test_the_platform_is_never_taken_from_the_integration_name(self, fleet):
        # Named like WhatsApp, but its /info says Telegram.
        deployment = fleet.add("whatsapp-main", TELEGRAM, TELEGRAM_PERSONAL, "TelegramPersonal")
        deployment.chats = [chat("c-1", "Sircon")]

        answer = tools.kalagh_send("Sircon", platform="whatsapp", text="hi")

        assert answer["code"] == "no_open_channel"

    def test_integrations_listing_shows_the_platform_name(self, fleet, whatsapp):
        rows = tools.kalagh_integrations()["integrations"]

        assert rows[0]["platformName"] == "WhatsappPersonal"


class TestMediaFiles:
    @pytest.fixture
    def photo(self, tmp_path) -> Path:
        path = tmp_path / "photo.jpg"
        path.write_bytes(b"\xff\xd8\xff\xe0jpegbytes")
        return path

    def test_one_local_file_goes_as_multipart_with_type_and_caption(self, fleet, whatsapp, photo):
        whatsapp.chats = [chat("c-1", "Sircon")]

        answer = tools.kalagh_send_media("Sircon", [str(photo)], caption="look")

        sent = fleet.calls("messages/send-media")[0]
        body = sent.content
        assert sent.headers["content-type"].startswith("multipart/form-data")
        assert b'name="channelId"\r\n\r\nch-wa' in body
        assert b'name="chatId"\r\n\r\nc-1' in body
        assert b'name="messageType"\r\n\r\n2' in body
        assert b'name="caption"\r\n\r\nlook' in body
        assert b'name="file"; filename="photo.jpg"' in body
        assert b"jpegbytes" in body
        assert answer["status"] == "sent"
        assert sent.headers["x-api-key"] == KEY

    def test_several_files_are_repeated_files_parts(self, fleet, whatsapp, tmp_path):
        whatsapp.chats = [chat("c-1", "Sircon")]
        first = tmp_path / "a.pdf"
        second = tmp_path / "b.pdf"
        first.write_bytes(b"%PDF-1")
        second.write_bytes(b"%PDF-2")

        tools.kalagh_send_media("Sircon", [str(first), str(second)])

        body = fleet.calls("messages/send-media")[0].content
        assert body.count(b'name="files"') == 2
        assert b'name="messageType"\r\n\r\n7' in body

    def test_over_the_size_limit_nothing_is_sent(self, fleet, whatsapp, photo, monkeypatch):
        monkeypatch.setattr(kalagh_messaging, "MEDIA_UPLOAD_LIMIT_BYTES", 4)

        answer = tools.kalagh_send_media("Sircon", [str(photo)])

        assert answer["code"] == "payload_too_large"
        assert fleet.requests == []

    @pytest.mark.parametrize("make", ["missing", "directory"])
    def test_a_path_that_is_not_a_regular_file_is_refused(self, fleet, whatsapp, tmp_path, make):
        target = tmp_path / "nothing.jpg" if make == "missing" else tmp_path

        answer = tools.kalagh_send_media("Sircon", [str(target)])

        assert answer["code"] in {"media_not_found", "media_not_a_file"}
        assert fleet.requests == []

    def test_a_file_in_this_servers_data_dir_is_never_sent(self, fleet, whatsapp):
        secret = settings.data_dir / "registry.db"
        secret.write_bytes(b"keys")

        answer = tools.kalagh_send_media("Sircon", [str(secret)])

        assert answer["code"] == "media_protected"
        assert fleet.requests == []

    def test_an_ogg_voice_note_is_sent_as_voice_without_conversion(self, fleet, whatsapp, tmp_path):
        whatsapp.chats = [chat("c-1", "Sircon")]
        note = tmp_path / "note.ogg"
        note.write_bytes(b"OggS")

        tools.kalagh_send_media("Sircon", [str(note)], as_voice=True)

        assert not fleet.calls("media/convert-voice")
        assert b'name="messageType"\r\n\r\n5' in fleet.calls("messages/send-media")[0].content

    def test_other_audio_is_converted_before_a_voice_send(self, fleet, whatsapp, tmp_path):
        whatsapp.chats = [chat("c-1", "Sircon")]
        whatsapp.overrides["media/convert-voice"] = lambda request: httpx.Response(200, json={
            "file": "T2dnUw==", "mimeType": "audio/ogg; codecs=opus", "filename": "talk.ogg",
        })
        clip = tmp_path / "talk.mp3"
        clip.write_bytes(b"ID3mp3")

        tools.kalagh_send_media("Sircon", [str(clip)], as_voice=True)

        convert = fleet.body("media/convert-voice")
        assert convert["filename"] == "talk.mp3" and convert["fileBase64"]
        body = fleet.calls("messages/send-media")[0].content
        assert b'filename="talk.ogg"' in body and b"OggS" in body
        assert b'name="messageType"\r\n\r\n5' in body

    def test_as_voice_needs_one_audio_file(self, fleet, whatsapp, photo):
        answer = tools.kalagh_send_media("Sircon", [str(photo)], as_voice=True)

        assert answer["code"] == "invalid_voice"


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
FREE_SAMPLES = {
    "shot.png": PNG,
    "photo.jpeg": b"\xff\xd8\xff\xe0" + b"\x00" * 8,
    "anim.gif": b"GIF89a" + b"\x00" * 8,
    "pic.webp": b"RIFF\x00\x00\x00\x00WEBPVP8 ",
    "phone.heic": b"\x00\x00\x00\x18ftypheic\x00\x00",
    "logo.svg": b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"/>',
    "report.pdf": b"%PDF-1.7\n",
    "old.doc": b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 8,
    "sheet.xlsx": b"PK\x03\x04" + b"\x00" * 8,
    "data.csv": b"name,amount\nAli,3\n",
    "notes.md": "# یادداشت\n".encode(),
    "letter.rtf": b"{\\rtf1 hello}",
    "song.mp3": b"ID3\x03\x00",
    "clip.mp4": b"\x00\x00\x00\x18ftypisom\x00\x00",
    "note.opus": b"OggS\x00",
    "sound.wav": b"RIFF\x00\x00\x00\x00WAVEfmt ",
    "movie.mkv": b"\x1a\x45\xdf\xa3\x00",
    "bundle.zip": b"PK\x03\x04" + b"\x00" * 8,
    "pack.7z": b"7z\xbc\xaf\x27\x1c\x00",
    "logs.gz": b"\x1f\x8b\x08\x00",
    "src.tar": b"\x00" * 257 + b"ustar\x0000",
}


class TestLocalFilePolicy:
    @pytest.fixture
    def home(self, tmp_path, monkeypatch) -> Path:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        return home

    @pytest.fixture
    def sircon(self, whatsapp):
        whatsapp.chats = [chat("c-1", "Sircon")]
        return whatsapp

    @pytest.mark.parametrize("name", sorted(FREE_SAMPLES))
    def test_images_documents_media_and_archives_go_freely(self, fleet, sircon, tmp_path, name):
        path = tmp_path / name
        path.write_bytes(FREE_SAMPLES[name])

        answer = tools.kalagh_send_media("Sircon", [str(path)])

        assert answer["status"] == "sent", answer
        assert len(fleet.calls("messages/send-media")) == 1

    @pytest.mark.parametrize(("name", "content"), [
        ("main.py", b"print('hi')\n"),
        (".bashrc", b"export PATH=x\n"),
        ("server.pem", b"-----BEGIN PRIVATE KEY-----\n"),
        ("api_token.txt", b"abc\n"),
        ("aws-credentials.csv", b"key,secret\n"),
    ])
    def test_other_files_need_confirm_sensitive(self, fleet, sircon, tmp_path, name, content):
        path = tmp_path / name
        path.write_bytes(content)

        refused = tools.kalagh_send_media("Sircon", [str(path)])

        assert refused["code"] == "confirm_sensitive_required"
        assert name in refused["error"]
        assert fleet.requests == []

    def test_an_extension_that_lies_about_the_content_is_sensitive(self, fleet, sircon, tmp_path):
        disguised = tmp_path / "holiday.jpg"
        disguised.write_bytes(b"DB_PASSWORD=hunter2\n")

        answer = tools.kalagh_send_media("Sircon", [str(disguised)])

        assert answer["code"] == "confirm_sensitive_required"
        assert "does not match its .jpg extension" in answer["error"]

    def test_a_pdf_holding_a_zip_is_sensitive(self, fleet, sircon, tmp_path):
        disguised = tmp_path / "invoice.pdf"
        disguised.write_bytes(b"PK\x03\x04" + b"\x00" * 8)

        answer = tools.kalagh_send_media("Sircon", [str(disguised)])

        assert answer["code"] == "confirm_sensitive_required"

    def test_an_env_file_is_refused_without_the_flag_and_sent_with_it(self, fleet, sircon, tmp_path):
        env = tmp_path / ".env.production"
        env.write_bytes(b"API_KEY=x\n")

        refused = tools.kalagh_send_media("Sircon", [str(env)])
        sent = tools.kalagh_send_media("Sircon", [str(env)], confirm_sensitive=True)

        assert refused["code"] == "confirm_sensitive_required"
        assert "only if the user asked" in refused["error"]
        assert sent["status"] == "sent"
        assert b'filename=".env.production"' in fleet.calls("messages/send-media")[0].content

    @pytest.mark.parametrize("folder", [
        ".ssh", ".gnupg", ".aws", ".kube", ".docker", ".config/gcloud",
    ])
    def test_credential_folders_are_never_sent_even_with_the_flag(
        self, fleet, sircon, home, folder,
    ):
        target = home / folder / "photo.png"
        target.parent.mkdir(parents=True)
        target.write_bytes(PNG)

        answer = tools.kalagh_send_media("Sircon", [str(target)], confirm_sensitive=True)

        assert answer["code"] == "media_protected"
        assert fleet.requests == []

    def test_the_data_folder_is_never_sent_even_with_the_flag(self, fleet, sircon):
        target = settings.data_dir / "export.png"
        target.write_bytes(PNG)

        answer = tools.kalagh_send_media("Sircon", [str(target)], confirm_sensitive=True)

        assert answer["code"] == "media_protected"

    def test_a_symlink_into_ssh_is_refused(self, fleet, sircon, home, tmp_path):
        key = home / ".ssh" / "id_ed25519"
        key.parent.mkdir()
        key.write_bytes(b"-----BEGIN OPENSSH PRIVATE KEY-----\n")
        link = tmp_path / "vacation.png"
        link.symlink_to(key)

        answer = tools.kalagh_send_media("Sircon", [str(link)], confirm_sensitive=True)

        assert answer["code"] == "media_protected"
        assert fleet.requests == []

    def test_urls_are_not_subject_to_the_file_policy(self, fleet, sircon):
        answer = tools.kalagh_send_media("Sircon", ["https://cdn.example.com/config.env"])

        assert answer["status"] == "sent"


class TestMediaUrls:
    @pytest.mark.parametrize(("url", "message_type", "attachment_type", "mime"), [
        ("https://cdn.example.com/a/report.pdf", 7, 6, "application/pdf"),
        ("https://cdn.example.com/pic.png", 2, 1, "image/png"),
        ("https://cdn.example.com/clip.mp4", 6, 5, "video/mp4"),
        ("https://cdn.example.com/song.mp3", 4, 3, "audio/mpeg"),
    ])
    def test_a_url_becomes_an_attachment_the_provider_fetches(
        self, fleet, whatsapp, url, message_type, attachment_type, mime,
    ):
        whatsapp.chats = [chat("c-1", "Sircon")]

        answer = tools.kalagh_send_media("Sircon", [url], caption="see this")

        content = fleet.body("messages/send")["content"]
        assert content["type"] == message_type
        assert content["message"] == "see this"
        attachment = content["attachments"][0]
        assert attachment["type"] == attachment_type
        assert attachment["url"] == url
        assert attachment["mimetype"] == mime
        assert not fleet.calls("messages/send-media")
        assert answer["status"] == "sent"

    def test_mixed_paths_and_urls_are_refused(self, fleet, whatsapp, tmp_path):
        local = tmp_path / "a.jpg"
        local.write_bytes(b"x")

        answer = tools.kalagh_send_media("Sircon", [str(local), "https://cdn.example.com/b.jpg"])

        assert answer["code"] == "mixed_media_kinds"
        assert fleet.requests == []

    @pytest.mark.parametrize("url", [
        "ftp://cdn.example.com/a.jpg",
        "file:///etc/passwd",
        "https://user:secret@cdn.example.com/a.jpg",
    ])
    def test_unsafe_urls_are_refused(self, fleet, whatsapp, url):
        answer = tools.kalagh_send_media("Sircon", [url])

        assert answer["code"] == "invalid_url"
        assert fleet.requests == []

    def test_a_private_url_refused_by_the_provider_is_explained(self, fleet, whatsapp):
        whatsapp.chats = [chat("c-1", "Sircon")]
        whatsapp.overrides["messages/send"] = lambda request: httpx.Response(500, json={
            "success": False, "error": "Outbound request refused: private address", "code": 500,
        })

        answer = tools.kalagh_send_media("Sircon", ["https://intranet.example.com/a.pdf"])

        assert answer["code"] == "url_not_public"
        assert "public URLs" in answer["error"]


class TestStructuredSends:
    def test_location(self, fleet, whatsapp):
        whatsapp.chats = [chat("c-1", "Sircon")]

        tools.kalagh_send("Sircon", location={"lat": 41.0082, "lng": 28.9784, "name": "HQ"})

        assert fleet.body("messages/send-location") == {
            "channelId": "ch-wa", "chatId": "c-1",
            "location": {"latitude": 41.0082, "longitude": 28.9784, "name": "HQ"},
        }

    def test_out_of_range_location_is_refused(self, fleet, whatsapp):
        answer = tools.kalagh_send("Sircon", location={"lat": 91, "lng": 0})

        assert answer["code"] == "invalid_location"
        assert fleet.requests == []

    def test_contact_card_is_built_without_injected_lines(self, fleet, whatsapp):
        whatsapp.chats = [chat("c-1", "Sircon")]

        tools.kalagh_send("Sircon", contact={"name": "Maryam\nTEL:+1", "phone": "+98 912 123 4567"})

        card = fleet.body("messages/send-contact")["contact"]
        assert card["vcard"].splitlines() == [
            "BEGIN:VCARD", "VERSION:3.0", "FN:MaryamTEL:+1",
            "TEL;type=CELL;waid=989121234567:+989121234567", "END:VCARD",
        ]

    def test_reply_to_quotes_the_message(self, fleet, whatsapp):
        whatsapp.chats = [chat("c-1", "Sircon")]

        tools.kalagh_send("Sircon", text="yes", reply_to="m-9")

        assert fleet.body("messages/reply") == {
            "channelId": "ch-wa", "chatId": "c-1", "messageId": "m-9",
            "content": {"type": 1, "message": "yes"},
        }

    def test_text_with_a_location_is_refused(self, fleet, whatsapp):
        answer = tools.kalagh_send("Sircon", text="here", location={"lat": 1, "lng": 1})

        assert answer["code"] == "one_kind_per_send"


class TestCache:
    def test_a_second_send_to_the_same_name_does_not_search_again(self, fleet, whatsapp):
        whatsapp.chats = [chat("c-1", "Sircon")]

        tools.kalagh_send("Sircon", text="one")
        tools.kalagh_send("Sircon", text="two")

        assert len(fleet.calls("chats/search")) == 1
        assert len(fleet.calls("channels/list")) == 1
        assert len(fleet.calls("info")) == 1
        assert len(fleet.calls("messages/send")) == 2

    def test_a_stale_cached_id_is_resolved_again_once(self, fleet, whatsapp):
        whatsapp.chats = [chat("c-old", "Sircon")]
        tools.kalagh_send("Sircon", text="one")
        whatsapp.chats = [chat("c-new", "Sircon")]

        def send(request):
            if json.loads(request.content).get("chatId") == "c-old":
                return httpx.Response(404, json={"success": False, "error": "Chat not found", "code": 404})
            return httpx.Response(200, json={"message": sent_echo()})

        whatsapp.overrides["messages/send"] = send

        answer = tools.kalagh_send("Sircon", text="two")

        assert answer["recipient"]["id"] == "c-new"
        targets = [json.loads(r.content)["chatId"] for r in fleet.calls("messages/send")]
        assert targets == ["c-old", "c-old", "c-new"]


class TestFind:
    def test_find_returns_compact_candidates_and_sends_nothing(self, fleet, whatsapp):
        whatsapp.chats = [
            chat(f"c-{n}", f"Ali {n}", metadata={"blob": "x" * 5000}, lastMessage={"raw": "y" * 5000})
            for n in range(40)
        ]

        answer = tools.kalagh_find("Ali")

        assert answer["status"] == "ambiguous"
        allowed = {
            "name", "kind", "platform", "platform_name", "integration", "channel", "id",
            "last_message_at", "tier",
        }
        assert all(set(c) <= allowed for c in answer["candidates"])
        assert len(answer["candidates"]) == kalagh_messaging.MAX_CANDIDATES
        assert _size(answer) < 4000
        assert fleet.sends() == []

    def test_find_one(self, fleet, whatsapp):
        whatsapp.chats = [chat("c-1", "VI Analytics", kind=GROUP)]

        answer = tools.kalagh_find("vi analytics")

        assert answer["status"] == "found"
        assert answer["candidates"][0]["id"] == "c-1"
        assert answer["candidates"][0]["kind"] == "group"
        assert answer["candidates"][0]["tier"] == "exact"

    def test_find_reports_each_candidates_tier(self, fleet, whatsapp):
        whatsapp.chats = [
            chat("c-1", "Sircon Bay"), chat("c-2", "Sircon Ahmadi"), chat("c-3", "Sirconi"),
            chat("c-4", "Sircon of the Bay"),
        ]

        word = tools.kalagh_find("Sircon")
        gapped = tools.kalagh_find("Sircon Bay")

        tiers = {c["id"]: c["tier"] for c in word["candidates"]}
        assert tiers == {"c-1": "word", "c-2": "word", "c-3": "partial", "c-4": "word"}
        assert gapped["status"] == "found"
        assert gapped["candidates"][0]["id"] == "c-1"
        assert kalagh_messaging.match_tier("sircon bay", "Sircon of the Bay").label == "gapped"


def message(n: int, **extra) -> dict:
    return {
        "id": f"m-{n:03d}",
        "createdAt": f"2026-12-12T09:{n // 60:02d}:{n % 60:02d}.000Z",
        "senderName": extra.pop("sender", "Maurice"),
        "senderPlatformId": "33600@s.whatsapp.net",
        "me": extra.pop("me", False),
        "content": extra.pop("content", {"type": 1, "message": f"text {n}"}),
        "rawMessage": {"blob": "R" * 2000},
        **extra,
    }


class TestRead:
    @pytest.fixture
    def group(self, whatsapp):
        whatsapp.chats = [chat("c-g", "VI Analytics", kind=GROUP)]
        return whatsapp

    def _serve(self, deployment, messages, **flags):
        def handler(request):
            body = json.loads(request.content)
            page = messages[: body.get("limit", 50)]
            return httpx.Response(200, json={"messages": page, **flags})

        deployment.overrides["messages/list"] = handler

    def test_reads_by_name_oldest_first_within_the_limit(self, fleet, group):
        newest_first = [message(n) for n in range(30, 0, -1)]
        self._serve(group, newest_first, nextCursor="m-000", total=30)

        answer = tools.kalagh_read("VI Analytics", limit=5)

        assert fleet.body("messages/list") == {"channelId": "ch-wa", "chatId": "c-g", "limit": 5}
        ids = [row["id"] for row in answer["messages"]]
        assert ids == ["m-026", "m-027", "m-028", "m-029", "m-030"]
        assert answer["chat"] == {"name": "VI Analytics", "kind": "group", "id": "c-g"}
        assert answer["has_older"] is True
        assert answer["older_before"] == "m-026"
        assert not fleet.calls("messages/fetch-history")

    def test_sender_filter_reports_how_many_matched(self, fleet, group):
        rows = [message(3, sender="Maurice"), message(2, sender="Nadia"), message(1, sender="maurice b")]
        self._serve(group, rows, nextCursor="m-000")

        answer = tools.kalagh_read("VI Analytics", sender="Maurice")

        assert answer["fetched"] == 3
        assert answer["matched"] == 2
        assert {row["sender"]["name"] for row in answer["messages"]} == {"Maurice", "maurice b"}

    def test_a_short_store_asks_for_history_once(self, fleet, group):
        self._serve(group, [message(1)], canFetchHistory=True, historyComplete=False)
        group.overrides["messages/fetch-history"] = lambda request: httpx.Response(
            200, json={"running": True, "started": True, "complete": False}
        )

        answer = tools.kalagh_read("VI Analytics", limit=20)

        assert len(fleet.calls("messages/fetch-history")) == 1
        assert len(fleet.calls("messages/list")) == 2
        assert answer["history"]["requested"] is True

    @pytest.mark.parametrize("flags", [
        {"canFetchHistory": False},
        {"canFetchHistory": True, "historyComplete": True},
        {"canFetchHistory": True, "historyLoading": True},
        {"canFetchHistory": True, "nextCursor": "m-0"},
    ])
    def test_history_is_not_asked_for_when_it_cannot_help(self, fleet, group, flags):
        self._serve(group, [message(1)], **flags)

        tools.kalagh_read("VI Analytics", limit=20)

        assert not fleet.calls("messages/fetch-history")

    def test_media_is_described_not_downloaded(self, fleet, group):
        attachment = {
            "type": 6, "filename": "brief.pdf", "size": 48213, "mimetype": "application/pdf",
            "url": "/storage/x/brief.pdf", "thumbnailBase64": "A" * 40_000,
        }
        rows = [message(1, content={"type": 7, "message": "the brief", "attachments": [attachment]})]
        self._serve(group, rows)

        answer = tools.kalagh_read("VI Analytics")

        row = answer["messages"][0]
        assert row["type"] == "document"
        assert row["media"] == {"kind": "document", "caption": "the brief", "file_name": "brief.pdf", "size": 48213}
        assert "thumbnailBase64" not in json.dumps(answer)
        assert all("/storage" not in r.url.path and "get-media" not in r.url.path for r in fleet.requests)

    def test_long_text_is_truncated_and_marked(self, fleet, group):
        rows = [message(1, content={"type": 1, "message": "z" * 9000})]
        self._serve(group, rows)

        answer = tools.kalagh_read("VI Analytics")

        row = answer["messages"][0]
        assert len(row["text"]) == kalagh_messaging.READ_TEXT_LIMIT
        assert row["truncated"] is True

    def test_reply_and_reactions_are_summarised(self, fleet, group):
        quoted = {"messageId": "3EB0", "content": {"type": 1, "message": "q" * 500}}
        reactions = [{"emoji": "+1", "count": 2, "isChosen": False}]
        self._serve(group, [message(1, quoted=quoted, reactions=reactions, me=True)])

        row = tools.kalagh_read("VI Analytics")["messages"][0]

        assert row["reply_to"] == {"id": "3EB0", "text_snippet": "q" * kalagh_messaging.READ_SNIPPET_LIMIT}
        assert row["reactions"] == [{"emoji": "+1", "count": 2}]
        assert row["sender"]["is_me"] is True

    def test_an_ambiguous_chat_reads_nothing(self, fleet, whatsapp):
        whatsapp.chats = [chat("c-1", "VI Analytics", kind=GROUP), chat("c-2", "VI Analytics", kind=GROUP)]

        answer = tools.kalagh_read("VI Analytics")

        assert answer["status"] == "ambiguous"
        assert not fleet.calls("messages/list")

    def test_limit_out_of_range_is_refused(self, fleet, group):
        answer = tools.kalagh_read("VI Analytics", limit=101)

        assert answer["code"] == "invalid_limit"
        assert fleet.requests == []

    def test_before_an_iso_time_keeps_only_older_rows(self, fleet, group):
        newest_first = [message(n) for n in range(10, 0, -1)]
        self._serve(group, newest_first)

        answer = tools.kalagh_read("VI Analytics", before="2026-12-12T09:00:05Z")

        assert [row["id"] for row in answer["messages"]] == ["m-001", "m-002", "m-003", "m-004"]

    def test_before_a_message_id_is_the_cursor(self, fleet, group):
        message_id = "20261011-0934-0c31-7f3a-0000000000c3"
        self._serve(group, [message(1)], nextCursor="x")

        tools.kalagh_read("VI Analytics", before=message_id)

        assert fleet.body("messages/list")["cursor"] == message_id


class TestOutputBudget:
    def test_read_of_a_huge_page_stays_small(self, fleet, whatsapp):
        whatsapp.chats = [chat("c-g", "VI Analytics", kind=GROUP)]
        thumbnail = {"type": 1, "filename": "p.jpg", "size": 1, "thumbnailBase64": "B" * 20_000}
        rows = [
            message(n, content={"type": 2, "message": "pic", "attachments": [thumbnail]},
                    metadata={"side": "C" * 3000})
            for n in range(20, 0, -1)
        ]
        whatsapp.overrides["messages/list"] = lambda request: httpx.Response(
            200, json={"messages": rows, "nextCursor": "x"}
        )
        assert _size(rows) > 500_000

        answer = tools.kalagh_read("VI Analytics")

        assert len(answer["messages"]) == 20
        assert _size(answer) < 8_000

    def test_send_never_returns_the_providers_echo(self, fleet, whatsapp):
        whatsapp.chats = [chat("c-1", "Sircon")]

        answer = tools.kalagh_send("Sircon", text="hi")

        assert _size(answer) < 500
        assert "rawMessage" not in json.dumps(answer)


class TestCallShaping:
    @pytest.fixture
    def many_chats(self, fleet, whatsapp):
        whatsapp.chats = [
            chat(f"c-{n}", f"Chat {n}", avatar="data:image/jpeg;base64," + "Q" * 4000)
            for n in range(300)
        ]
        return whatsapp

    def test_fields_project_each_list_item(self, many_chats):
        answer = tools.kalagh_call(
            "wa", "chats/list", {"channelId": "ch-wa"},
            fields=["chats.id", "chats.name", "total"], max_bytes=1_000_000,
        )

        assert answer["data"]["total"] == 300
        assert answer["data"]["chats"][0] == {"id": "c-0", "name": "Chat 0"}
        assert "truncated" not in answer

    def test_an_oversized_answer_is_cut_to_whole_items_and_marked(self, many_chats):
        answer = tools.kalagh_call("wa", "chats/list", {"channelId": "ch-wa"}, max_bytes=5_000)

        assert answer["truncated"] is True
        assert answer["total_items"] == 300
        assert 0 < answer["returned_items"] < 300
        assert len(answer["data"]["chats"]) == answer["returned_items"]
        assert _size(answer["data"]) <= 5_000

    def test_base64_is_replaced_with_its_size(self, many_chats):
        answer = tools.kalagh_call(
            "wa", "chats/list", {"channelId": "ch-wa"},
            fields=["chats.avatar"], max_bytes=1_000_000,
        )

        assert answer["data"]["chats"][0]["avatar"] == "<base64 3000 bytes omitted>"

    def test_long_prose_is_not_mistaken_for_base64(self):
        prose = "the quick brown fox " * 100

        assert kalagh.strip_base64({"text": prose}) == {"text": prose}

    def test_default_cap_applies(self, many_chats):
        answer = tools.kalagh_call("wa", "chats/list", {"channelId": "ch-wa"})

        assert _size(answer) < kalagh.DEFAULT_MAX_OUTPUT_BYTES + 500


class TestRegistration:
    def test_register_core_adds_the_four_everyday_tools(self):
        from fastmcp import FastMCP

        server = FastMCP("kalagh-core-test")
        tools.register_core(server)

        listed = asyncio.run(server.list_tools())
        assert {tool.name for tool in listed} == {
            "kalagh_send", "kalagh_send_media", "kalagh_find", "kalagh_read",
        }

    def test_no_core_tool_accepts_a_key(self):
        import inspect

        for _, function in tools.CORE_TOOLS:
            names = set(inspect.signature(function).parameters)
            assert not names & {"key", "api_key", "token", "secret"}

    def test_send_descriptions_say_they_reach_real_people(self):
        assert "SENDS A REAL MESSAGE" in tools.kalagh_send.__doc__
        assert "SENDS REAL FILES" in tools.kalagh_send_media.__doc__


CHAT_UUID = "20261011-0932-0c29-7f3a-0000000000b7"
OTHER_UUID = "20261011-0932-0c29-7f3a-0000000000c8"


def stored(name: str, platform: str = "whatsapp"):
    rows = kalagh_aliases.find(kalagh_messaging.fold(name), platform)
    return rows[0] if rows else None


def lookups(fleet: Fleet) -> list[str]:
    """Every provider call that is not the send or read itself."""
    acting = ("/api/kalagh/messages/send", "/api/kalagh/messages/reply", "/api/kalagh/messages/list")
    return [r.url.path for r in fleet.requests if not r.url.path.startswith(acting)]


class TestAliases:
    def test_a_unique_match_is_remembered_and_reused_without_lookups(self, fleet, whatsapp):
        whatsapp.chats = [chat("c-1", "Sircon Bay")]
        tools.kalagh_send("Sircon", text="one")
        alias = stored("Sircon")
        assert (alias.chat_id, alias.source.value, alias.kind) == ("c-1", "auto", "person")

        kalagh_messaging.cache.clear()
        fleet.requests.clear()
        answer = tools.kalagh_send("sircon", text="two")

        assert answer["resolved_by"] == "alias"
        assert answer["recipient"]["id"] == "c-1"
        assert lookups(fleet) == [], "an alias hit must not call the provider for a lookup"
        assert fleet.body("messages/send")["chatId"] == "c-1"

    def test_an_alias_is_exact_only(self, fleet, whatsapp):
        whatsapp.chats = [chat("c-1", "Sircon Bay")]
        tools.kalagh_send("Sircon", text="one")
        fleet.requests.clear()

        answer = tools.kalagh_send("Sircon Bay", text="two")

        assert answer["resolved_by"] == "lookup"

    def test_an_ambiguous_or_partial_answer_is_not_remembered(self, fleet, whatsapp):
        whatsapp.chats = [chat("c-1", "Sircon Bay"), chat("c-2", "Sircon Ahmadi")]

        tools.kalagh_send("Sircon", text="hi")
        tools.kalagh_send("Sirc", text="hi")

        assert kalagh_aliases.listing() == ()

    def test_a_failed_send_is_not_remembered(self, fleet, whatsapp):
        whatsapp.chats = [chat("c-1", "Sircon")]
        whatsapp.overrides["messages/send"] = lambda request: httpx.Response(
            500, json={"success": False, "error": "platform refused", "code": 500}
        )

        answer = tools.kalagh_send("Sircon", text="hi")

        assert answer["code"] == "http_500"
        assert stored("Sircon") is None

    def test_remember_as_saves_the_users_choice(self, fleet, whatsapp):
        whatsapp.chats = [chat(CHAT_UUID, "Mehdi Sircon"), chat("c-2", "Sircon Bay")]

        answer = tools.kalagh_send(CHAT_UUID, text="hi", remember_as="Sircon")

        assert answer["resolved_by"] == "id"
        alias = stored("Sircon")
        assert (alias.chat_id, alias.source.value, alias.alias_display) == (CHAT_UUID, "user", "Sircon")
        fleet.requests.clear()
        again = tools.kalagh_send("Sircon", text="again")
        assert again["recipient"]["id"] == CHAT_UUID
        assert again["resolved_by"] == "alias"

    def test_remember_as_on_a_read(self, fleet, whatsapp):
        whatsapp.chats = [chat(CHAT_UUID, "VI Analytics", kind=GROUP)]
        whatsapp.overrides["messages/list"] = lambda request: httpx.Response(
            200, json={"messages": [], "nextCursor": "x"}
        )

        tools.kalagh_read(CHAT_UUID, remember_as="analytics")

        assert stored("analytics").kind == "group"

    def test_remember_as_cannot_name_a_phone_number(self, fleet, whatsapp):
        answer = tools.kalagh_send("+989121234567", text="hi", remember_as="Mom")

        assert answer["code"] == "remember_needs_chat"
        assert fleet.sends() == []

    def test_a_user_alias_replaces_an_auto_one_and_auto_never_replaces_user(self, fleet, whatsapp):
        whatsapp.chats = [chat("c-auto", "Sircon"), chat(OTHER_UUID, "Sircon Ahmadi")]
        tools.kalagh_send("Sircon", text="one")
        assert stored("Sircon").source.value == "auto"

        tools.kalagh_send(OTHER_UUID, text="two", remember_as="Sircon")
        assert (stored("Sircon").chat_id, stored("Sircon").source.value) == (OTHER_UUID, "user")

        recipient = kalagh_messaging.Recipient(
            name="Sircon", kind=kalagh_messaging.Kind.PERSON,
            channel=kalagh_messaging.Channel("wa", "ch-wa", "", "whatsapp"),
            field=kalagh_messaging.Field.CHAT, value="c-auto",
        )
        written = kalagh_aliases.save(kalagh_messaging._new_alias(
            "Sircon", recipient, "whatsapp", kalagh_aliases.Source.AUTO,
        ))
        assert written is False
        assert stored("Sircon").chat_id == OTHER_UUID

    def test_aliases_are_per_platform(self, fleet, whatsapp):
        telegram = fleet.add("tg", TELEGRAM, TELEGRAM_PERSONAL, "TelegramPersonal")
        whatsapp.chats = [chat("c-wa", "Sircon")]
        telegram.chats = [chat("c-tg", "Sircon")]
        tools.kalagh_send("Sircon", platform="whatsapp", text="hi")
        tools.kalagh_send("Sircon", platform="telegram", text="hi")
        fleet.requests.clear()

        on_telegram = tools.kalagh_send("Sircon", platform="telegram", text="hi")
        unsaid = tools.kalagh_send("Sircon", text="hi")

        assert (stored("Sircon", "whatsapp").chat_id, stored("Sircon", "telegram").chat_id) == ("c-wa", "c-tg")
        assert on_telegram["resolved_by"] == "alias" and on_telegram["recipient"]["id"] == "c-tg"
        # Stored for two platforms and none named: no guess, the lookup path decides.
        assert unsaid["code"] == "platform_required"

    def test_one_stored_platform_needs_no_platform_argument(self, fleet, whatsapp):
        fleet.add("tg", TELEGRAM, TELEGRAM_PERSONAL, "TelegramPersonal")
        whatsapp.chats = [chat("c-wa", "Sircon")]
        tools.kalagh_send("Sircon", platform="whatsapp", text="hi")

        answer = tools.kalagh_send("Sircon", text="hi")

        assert answer["resolved_by"] == "alias"
        assert answer["platform"] == "whatsapp"

    def test_a_stale_alias_is_deleted_and_the_name_looked_up_again(self, fleet, whatsapp):
        whatsapp.chats = [chat("c-old", "Sircon")]
        tools.kalagh_send("Sircon", text="one")
        whatsapp.chats = [chat("c-new", "Sircon")]

        def send(request):
            if json.loads(request.content).get("chatId") == "c-old":
                return httpx.Response(404, json={"success": False, "error": "Chat not found", "code": 404})
            return httpx.Response(200, json={"message": sent_echo()})

        whatsapp.overrides["messages/send"] = send
        kalagh_messaging.cache.clear()

        answer = tools.kalagh_send("Sircon", text="two")

        assert answer["status"] == "sent"
        assert answer["recipient"]["id"] == "c-new"
        assert answer["resolved_by"] == "lookup"
        assert "no longer worked" in answer["stale_alias"]
        assert stored("Sircon").chat_id == "c-new"

    def test_a_stale_alias_with_an_ambiguous_lookup_returns_candidates(self, fleet, whatsapp):
        whatsapp.chats = [chat("c-old", "Sircon")]
        tools.kalagh_send("Sircon", text="one")
        whatsapp.chats = [chat("c-1", "Sircon Bay"), chat("c-2", "Sircon Ahmadi")]
        whatsapp.overrides["messages/send"] = lambda request: httpx.Response(
            404, json={"success": False, "error": "Chat not found", "code": 404}
        )
        kalagh_messaging.cache.clear()

        answer = tools.kalagh_send("Sircon", text="two")

        assert answer["status"] == "ambiguous"
        assert "stale_alias" in answer
        assert stored("Sircon") is None

    def test_a_stale_alias_on_a_read_is_replaced(self, fleet, whatsapp):
        whatsapp.chats = [chat("g-old", "VI Analytics", kind=GROUP)]

        def listing(request):
            if json.loads(request.content)["chatId"] == "g-old" and whatsapp.chats[0]["id"] != "g-old":
                return httpx.Response(404, json={"success": False, "error": "Chat not found", "code": 404})
            return httpx.Response(200, json={"messages": [message(1)], "nextCursor": "x"})

        whatsapp.overrides["messages/list"] = listing
        tools.kalagh_read("VI Analytics")
        whatsapp.chats = [chat("g-new", "VI Analytics", kind=GROUP)]
        kalagh_messaging.cache.clear()

        answer = tools.kalagh_read("VI Analytics")

        assert answer["chat"]["id"] == "g-new"
        assert "stale_alias" in answer

    @pytest.mark.parametrize("failure", ["network", "auth"])
    def test_other_failures_keep_the_alias(self, fleet, whatsapp, failure):
        whatsapp.chats = [chat("c-1", "Sircon")]
        tools.kalagh_send("Sircon", text="one")

        def broken(request):
            if failure == "network":
                raise httpx.ConnectError("down", request=request)
            return httpx.Response(401, json={"success": False, "error": "Invalid API key", "code": 401})

        whatsapp.overrides["messages/send"] = broken

        answer = tools.kalagh_send("Sircon", text="two")

        assert answer["code"] in {"unreachable", "http_401"}
        assert stored("Sircon").chat_id == "c-1"

    def test_aliases_tool_lists_and_forget_removes(self, fleet, whatsapp):
        whatsapp.chats = [chat("c-1", "Sircon")]
        tools.kalagh_send("Sircon", text="one")

        listed = tools.kalagh_aliases()
        removed = tools.kalagh_forget("SIRCON")

        assert listed["aliases"][0]["chat_id"] == "c-1"
        assert listed["aliases"][0]["source"] == "auto"
        assert removed == {"removed": 1}
        assert tools.kalagh_aliases()["count"] == 0

    def test_cli_lists_and_forgets(self, fleet, whatsapp, capsys):
        whatsapp.chats = [chat("c-1", "Sircon")]
        tools.kalagh_send("Sircon", text="one")

        kalagh_cli.main(["aliases"])
        kalagh_cli.main(["forget", "Sircon", "--platform", "whatsapp"])

        out = capsys.readouterr().out
        assert "Sircon" in out and "chat c-1" in out and "[auto]" in out
        assert "Forgot 1" in out
        assert stored("Sircon") is None


class TestAliasMigration:
    def test_an_existing_registry_gains_the_alias_table_and_keeps_its_rows(self):
        settings.registry_path.unlink(missing_ok=True)
        with sqlite3.connect(settings.registry_path) as conn:
            conn.execute("CREATE TABLE app_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            conn.execute("INSERT INTO app_settings VALUES ('kept', 'yes')")

        assert registry.get_setting("kept") == "yes"
        with registry.registry_conn() as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(kalagh_aliases)")}
        assert {"alias_folded", "platform_group", "chat_id", "contact_id", "source"} <= columns
        assert kalagh_aliases.listing() == ()
