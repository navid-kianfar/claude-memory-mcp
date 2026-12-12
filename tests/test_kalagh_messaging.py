"""The everyday Kalagh tools: send, send media, find and read by name.

Every provider here is a fake transport; what is asserted is what a caller or a
recipient would observe - the request that went out (or that none did) and the
compact answer that came back.
"""

import asyncio
import json
import os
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

    def __init__(
        self, name: str, base: str, platform: int, platform_name: str, channel_id: str,
    ) -> None:
        self.name = name
        self.base = base
        self.platform = platform
        self.platform_name = platform_name
        self.channel_id = channel_id
        self.chats: list[dict] = []
        self.contacts: list[dict] = []
        self.info_up = True
        self.overrides: dict[str, Handler] = {}

    def confirm(self, *chats: dict) -> None:
        """These chats, each already confirmed by the user under its own name,
        as `remember_as` after a confirmation would have saved them."""
        self.chats = list(chats)
        family = "whatsapp" if self.platform == WHATSAPP_PERSONAL else "telegram"
        for row in chats:
            kalagh_aliases.save(kalagh_aliases.NewAlias(
                alias_folded=kalagh_messaging.fold(row["name"]),
                alias_display=row["name"],
                platform_group=family,
                integration=self.name,
                channel_id=self.channel_id,
                channel_title=f"{self.platform_name} line",
                platform_name=self.platform_name,
                chat_id=row["id"],
                contact_id=None,
                kind="group" if row["type"] != PRIVATE else "person",
                display_name=row["name"],
            ))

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

    @staticmethod
    def _page(rows: list[dict], key: str, body: dict) -> dict:
        size = body.get("limit", 50)
        start = (body.get("page", 1) - 1) * size
        return {key: rows[start:start + size], "total": len(rows)}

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
                return httpx.Response(200, json=self._page(self.chats, "chats", body))
            case "contacts/list":
                return httpx.Response(200, json=self._page(self.contacts, "contacts", body))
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
        deployment = Deployment(name, base, platform, platform_name, f"ch-{name}")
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


def uid(n: int) -> str:
    """A chat row id in the provider's UUID form, as kalagh_find hands it out."""
    return f"20261011-0932-0c29-7f3a-{n:012d}"


def candidate_ids(answer: dict) -> list[str]:
    return [c.get("chat_id") or c.get("contact_id") for c in answer["candidates"]]


class TestFirstUseOfAName:
    def test_a_new_name_returns_confirm_and_sends_nothing(self, fleet, whatsapp):
        whatsapp.chats = [chat(uid(1), "Sircon"), chat(uid(2), "Maryam")]

        answer = tools.kalagh_send("Sircon", text="hello")

        assert answer["status"] == "confirm"
        assert answer["resolved_by"] == "lookup"
        assert answer["candidates"] == [{
            "name": "Sircon", "kind": "person", "platform": "whatsapp", "integration": "wa",
            "channel_id": "ch-wa", "channel_title": "WhatsappPersonal line",
            "chat_id": uid(1), "tier": "exact",
        }]
        assert fleet.sends() == []

    def test_a_new_name_reads_nothing(self, fleet, whatsapp):
        whatsapp.chats = [chat(uid(1), "VI Analytics", kind=GROUP)]

        answer = tools.kalagh_read("VI Analytics")

        assert answer["status"] == "confirm"
        assert not fleet.calls("messages/list")

    def test_candidates_are_ranked_by_tier_then_recent_activity(self, fleet, whatsapp):
        whatsapp.chats = [
            chat(uid(1), "Sirconi"),
            chat(uid(2), "Sircon Bay", lastMessageAt="2026-12-01T10:00:00.000Z"),
            chat(uid(3), "Sircon Ahmadi", lastMessageAt="2026-12-10T10:00:00.000Z"),
            chat(uid(4), "Sircon"),
            chat(uid(5), "Sircon of the Bay", lastMessageAt="2026-12-05T10:00:00.000Z"),
        ]

        answer = tools.kalagh_find("Sircon")

        assert [(c["chat_id"], c["tier"]) for c in answer["candidates"]] == [
            (uid(4), "exact"), (uid(3), "word"), (uid(5), "word"), (uid(2), "word"),
            (uid(1), "partial"),
        ]

    def test_tiers_for_adjacent_gapped_and_partial_words(self):
        tier = kalagh_messaging.match_tier
        query = kalagh_messaging.fold

        assert tier(query("Bay Jr"), "Sircon Bay Jr").label == "word"
        assert tier(query("Sircon Jr"), "Sircon Bay Jr").label == "gapped"
        assert tier(query("Sir"), "Sircon Bay").label == "partial"
        assert tier(query("Bay Sircon"), "Sircon Bay Jr") is None
        assert tier(query("bay"), "sircon_bay-team").label == "word"

    def test_case_accents_and_persian_letters_fold_together(self, fleet, whatsapp):
        whatsapp.chats = [chat(uid(1), "Sırcon Öztürk"), chat(uid(2), "علي كريمي")]

        latin = tools.kalagh_find("sircon ozturk")
        persian = tools.kalagh_find("علی کریمی")

        assert candidate_ids(latin) == [uid(1)] and latin["candidates"][0]["tier"] == "exact"
        assert candidate_ids(persian) == [uid(2)] and persian["candidates"][0]["tier"] == "exact"

    def test_arabic_script_letters_keep_their_hamza_and_madda(self):
        assert kalagh_messaging.fold("آرش") == "آرش"
        assert kalagh_messaging.fold("آرش") != kalagh_messaging.fold("ارش")

    def test_a_contact_with_no_chat_is_a_candidate_by_contact_id(self, fleet, whatsapp):
        whatsapp.contacts = [contact(uid(7), "Maurice Dupont")]

        answer = tools.kalagh_find("Maurice Dupont")

        assert answer["candidates"][0]["contact_id"] == uid(7)

    def test_a_contact_who_has_a_chat_is_one_candidate(self, fleet, whatsapp):
        whatsapp.chats = [chat(uid(1), "Maurice", platform_id="33600@s.whatsapp.net")]
        whatsapp.contacts = [contact(uid(7), "Maurice", platform_id="33600@s.whatsapp.net")]

        answer = tools.kalagh_find("Maurice")

        assert candidate_ids(answer) == [uid(1)]

    def test_no_match_is_not_found(self, fleet, whatsapp):
        whatsapp.chats = [chat(uid(1), "Maryam")]

        answer = tools.kalagh_send("Sircon", text="hi")

        assert answer == {"status": "not_found", "candidates": [], "resolved_by": "lookup"}

    def test_chat_type_narrows_the_candidates(self, fleet, whatsapp):
        whatsapp.chats = [chat(uid(1), "Falcon"), chat(uid(2), "Falcon", kind=GROUP)]

        both = tools.kalagh_find("Falcon")
        groups = tools.kalagh_find("Falcon", chat_type="group")

        assert {c["kind"] for c in both["candidates"]} == {"person", "group"}
        assert [(c["chat_id"], c["kind"]) for c in groups["candidates"]] == [(uid(2), "group")]


class TestConfirmedPath:
    def test_explicit_channel_and_chat_id_send_directly(self, fleet, whatsapp):
        whatsapp.chats = [chat(uid(1), "Sircon")]

        answer = tools.kalagh_send(uid(1), channel="ch-wa", text="hello")

        assert answer == {
            "status": "sent",
            "platform": "whatsapp",
            "channel": "WhatsappPersonal line",
            "recipient": {"name": "Sircon", "kind": "person", "id": uid(1)},
            "message_id": "msg-1",
            "at": "2026-12-12T09:00:00.000Z",
            "resolved_by": "id",
        }
        assert fleet.body("messages/send") == {
            "channelId": "ch-wa", "chatId": uid(1), "content": {"type": 1, "message": "hello"},
        }

    def test_remember_as_saves_the_confirmation_and_the_name_is_then_direct(self, fleet, whatsapp):
        whatsapp.chats = [chat(uid(1), "Mehdi Sircon"), chat(uid(2), "Sircon Bay")]
        tools.kalagh_send(uid(1), channel="ch-wa", text="hi", remember_as="Sircon")
        kalagh_messaging.cache.clear()
        fleet.requests.clear()

        answer = tools.kalagh_send("sircon", platform="whatsapp", text="again")

        assert answer["status"] == "sent"
        assert answer["resolved_by"] == "alias"
        assert answer["recipient"]["id"] == uid(1)
        assert lookups(fleet) == [], "a saved name must not call the provider for a lookup"

    def test_a_read_by_a_saved_name_is_direct(self, fleet, whatsapp):
        whatsapp.chats = [chat(uid(1), "VI Analytics", kind=GROUP)]
        whatsapp.overrides["messages/list"] = lambda request: httpx.Response(
            200, json={"messages": [], "nextCursor": "x"}
        )
        tools.kalagh_read(uid(1), channel="ch-wa", remember_as="analytics")
        kalagh_messaging.cache.clear()
        fleet.requests.clear()

        answer = tools.kalagh_read("Analytics", platform="whatsapp")

        assert answer["status"] == "ok" and answer["resolved_by"] == "alias"
        assert lookups(fleet) == []
        assert stored("analytics").kind == "group"

    def test_nothing_is_saved_without_remember_as(self, fleet, whatsapp):
        whatsapp.chats = [chat(uid(1), "Sircon")]

        tools.kalagh_send(uid(1), channel="ch-wa", text="hi")

        assert kalagh_aliases.listing() == ()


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


class TestPlatformsAndChannels:
    def test_one_configured_platform_needs_no_platform_argument(self, fleet, whatsapp):
        whatsapp.chats = [chat(uid(1), "Sircon")]

        answer = tools.kalagh_find("Sircon")

        assert answer["platform"] == "whatsapp"

    def test_two_platforms_without_a_platform_argument_are_refused(self, fleet, whatsapp):
        fleet.add("tg", TELEGRAM, TELEGRAM_PERSONAL, "TelegramPersonal")

        answer = tools.kalagh_send("Sircon", text="hi")

        assert answer["code"] == "platform_required"
        assert fleet.sends() == []

    def test_platform_picks_the_matching_integration(self, fleet, whatsapp):
        telegram = fleet.add("tg", TELEGRAM, TELEGRAM_PERSONAL, "TelegramPersonal")
        whatsapp.chats = [chat(uid(1), "Sircon")]
        telegram.chats = [chat(uid(2), "Sircon")]

        answer = tools.kalagh_find("Sircon", platform="Telegram")

        assert candidate_ids(answer) == [uid(2)]

    def test_several_channels_on_one_platform_give_candidates_labelled_by_channel(self, fleet):
        personal = fleet.add("tg", TELEGRAM, TELEGRAM_PERSONAL, "TelegramPersonal")
        bot = fleet.add("tgbot", TELEGRAM_BOT, TELEGRAM_BOT_CODE, "TelegramBot")
        personal.chats = [chat(uid(1), "Sircon")]
        bot.chats = [chat(uid(2), "Sircon")]

        answer = tools.kalagh_send("Sircon", platform="telegram", text="hi")

        assert answer["status"] == "confirm"
        labels = {(c["channel_id"], c["channel_title"], c["chat_id"]) for c in answer["candidates"]}
        assert labels == {
            ("ch-tg", "TelegramPersonal line", uid(1)), ("ch-tgbot", "TelegramBot line", uid(2)),
        }
        assert fleet.sends() == []

    def test_an_explicit_integration_skips_the_others(self, fleet):
        personal = fleet.add("tg", TELEGRAM, TELEGRAM_PERSONAL, "TelegramPersonal")
        bot = fleet.add("tgbot", TELEGRAM_BOT, TELEGRAM_BOT_CODE, "TelegramBot")
        personal.chats = [chat(uid(1), "Sircon")]
        bot.chats = [chat(uid(2), "Sircon")]

        answer = tools.kalagh_find("Sircon", platform="telegram") | {}
        narrowed = kalagh_messaging.resolve("Sircon", "telegram", integration="tgbot")[1]

        assert len(answer["candidates"]) == 2
        assert [c.value for c in narrowed.candidates] == [uid(2)]
        assert not fleet.calls("chats/search", host="tg.test")[1:]

    def test_a_phone_send_with_several_channels_asks_which_channel(self, fleet):
        fleet.add("tg", TELEGRAM, TELEGRAM_PERSONAL, "TelegramPersonal")
        fleet.add("tgbot", TELEGRAM_BOT, TELEGRAM_BOT_CODE, "TelegramBot")

        answer = tools.kalagh_send("+989121234567", platform="telegram", text="hi")

        assert answer["status"] == "confirm"
        assert {c["channel_id"] for c in answer["candidates"]} == {"ch-tg", "ch-tgbot"}
        assert fleet.sends() == []

    def test_an_integration_whose_info_is_down_is_left_out_and_named(self, fleet):
        personal = fleet.add("tg", TELEGRAM, TELEGRAM_PERSONAL, "TelegramPersonal")
        bot = fleet.add("tgbot", TELEGRAM_BOT, TELEGRAM_BOT_CODE, "TelegramBot")
        personal.chats = [chat(uid(1), "Sircon")]
        bot.info_up = False

        answer = tools.kalagh_find("Sircon", platform="telegram")

        assert candidate_ids(answer) == [uid(1)]
        assert answer["unreachable"] == ["tgbot"]

    def test_the_platform_is_never_taken_from_the_integration_name(self, fleet):
        # Named like WhatsApp, but its /info says Telegram.
        deployment = fleet.add("whatsapp-main", TELEGRAM, TELEGRAM_PERSONAL, "TelegramPersonal")
        deployment.chats = [chat(uid(1), "Sircon")]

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
        whatsapp.confirm(chat("c-1", "Sircon"))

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
        whatsapp.confirm(chat("c-1", "Sircon"))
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
        whatsapp.confirm(chat("c-1", "Sircon"))
        note = tmp_path / "note.ogg"
        note.write_bytes(b"OggS")

        tools.kalagh_send_media("Sircon", [str(note)], as_voice=True)

        assert not fleet.calls("media/convert-voice")
        assert b'name="messageType"\r\n\r\n5' in fleet.calls("messages/send-media")[0].content

    def test_other_audio_is_converted_before_a_voice_send(self, fleet, whatsapp, tmp_path):
        whatsapp.confirm(chat("c-1", "Sircon"))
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
        whatsapp.confirm(chat("c-1", "Sircon"))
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
        whatsapp.confirm(chat("c-1", "Sircon"))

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
        whatsapp.confirm(chat("c-1", "Sircon"))
        whatsapp.overrides["messages/send"] = lambda request: httpx.Response(500, json={
            "success": False, "error": "Outbound request refused: private address", "code": 500,
        })

        answer = tools.kalagh_send_media("Sircon", ["https://intranet.example.com/a.pdf"])

        assert answer["code"] == "url_not_public"
        assert "public URLs" in answer["error"]


class TestStructuredSends:
    def test_location(self, fleet, whatsapp):
        whatsapp.confirm(chat("c-1", "Sircon"))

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
        whatsapp.confirm(chat("c-1", "Sircon"))

        tools.kalagh_send("Sircon", contact={"name": "Maryam\nTEL:+1", "phone": "+98 912 123 4567"})

        card = fleet.body("messages/send-contact")["contact"]
        assert card["vcard"].splitlines() == [
            "BEGIN:VCARD", "VERSION:3.0", "FN:MaryamTEL:+1",
            "TEL;type=CELL;waid=989121234567:+989121234567", "END:VCARD",
        ]

    def test_reply_to_quotes_the_message(self, fleet, whatsapp):
        whatsapp.confirm(chat("c-1", "Sircon"))

        tools.kalagh_send("Sircon", text="yes", reply_to="m-9")

        assert fleet.body("messages/reply") == {
            "channelId": "ch-wa", "chatId": "c-1", "messageId": "m-9",
            "content": {"type": 1, "message": "yes"},
        }

    def test_text_with_a_location_is_refused(self, fleet, whatsapp):
        answer = tools.kalagh_send("Sircon", text="here", location={"lat": 1, "lng": 1})

        assert answer["code"] == "one_kind_per_send"


class TestFind:
    def test_find_returns_compact_candidates_and_sends_nothing(self, fleet, whatsapp):
        whatsapp.chats = [
            chat(uid(n), f"Ali {n}", metadata={"blob": "x" * 5000}, lastMessage={"raw": "y" * 5000})
            for n in range(40)
        ]

        answer = tools.kalagh_find("Ali")

        assert answer["status"] == "confirm"
        allowed = {
            "name", "kind", "platform", "integration", "channel_id", "channel_title",
            "chat_id", "contact_id", "tier",
        }
        assert all(set(c) <= allowed for c in answer["candidates"])
        assert len(answer["candidates"]) == kalagh_messaging.MAX_CANDIDATES
        assert _size(answer) < 4000
        assert fleet.sends() == []

    def test_find_by_a_saved_name_is_found(self, fleet, whatsapp):
        whatsapp.confirm(chat(uid(1), "VI Analytics", kind=GROUP))

        answer = tools.kalagh_find("vi analytics")

        assert answer["status"] == "found"
        assert answer["resolved_by"] == "alias"
        assert answer["candidates"][0]["chat_id"] == uid(1)
        assert answer["candidates"][0]["kind"] == "group"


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
        whatsapp.confirm(chat("c-g", "VI Analytics", kind=GROUP))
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

        assert row["reply_to"] == {
            "platform_message_id": "3EB0", "text_snippet": "q" * kalagh_messaging.READ_SNIPPET_LIMIT,
        }
        assert row["reactions"] == [{"emoji": "+1", "count": 2}]
        assert row["sender"]["is_me"] is True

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
        whatsapp.confirm(chat("c-g", "VI Analytics", kind=GROUP))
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
        whatsapp.confirm(chat("c-1", "Sircon"))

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
            "wa", "chats/list", {"channelId": "ch-wa", "limit": 300},
            fields=["chats.id", "chats.name", "total"], max_bytes=1_000_000,
        )

        assert answer["data"]["total"] == 300
        assert answer["data"]["chats"][0] == {"id": "c-0", "name": "Chat 0"}
        assert "truncated" not in answer

    def test_an_oversized_answer_is_cut_to_whole_items_and_marked(self, many_chats):
        answer = tools.kalagh_call("wa", "chats/list", {"channelId": "ch-wa", "limit": 300}, max_bytes=5_000)

        assert answer["truncated"] is True
        assert answer["total_items"] == 300
        assert 0 < answer["returned_items"] < 300
        assert len(answer["data"]["chats"]) == answer["returned_items"]
        assert _size(answer["data"]) <= 5_000

    def test_base64_is_replaced_with_its_size(self, many_chats):
        answer = tools.kalagh_call(
            "wa", "chats/list", {"channelId": "ch-wa", "limit": 300},
            fields=["chats.avatar"], max_bytes=1_000_000,
        )

        assert answer["data"]["chats"][0]["avatar"] == "<base64 3000 bytes omitted>"

    def test_long_prose_is_not_mistaken_for_base64(self):
        prose = "the quick brown fox " * 100

        assert kalagh.strip_base64({"text": prose}) == {"text": prose}

    def test_default_cap_applies(self, many_chats):
        answer = tools.kalagh_call("wa", "chats/list", {"channelId": "ch-wa", "limit": 300})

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
    def test_a_failed_send_saves_nothing(self, fleet, whatsapp):
        whatsapp.chats = [chat(CHAT_UUID, "Sircon")]
        whatsapp.overrides["messages/send"] = lambda request: httpx.Response(
            500, json={"success": False, "error": "platform refused", "code": 500}
        )

        answer = tools.kalagh_send(CHAT_UUID, channel="ch-wa", text="hi", remember_as="Sircon")

        assert answer["code"] == "http_500"
        assert stored("Sircon") is None

    def test_a_new_confirmation_replaces_the_old_one(self, fleet, whatsapp):
        whatsapp.chats = [chat(CHAT_UUID, "Sircon Bay"), chat(OTHER_UUID, "Sircon Ahmadi")]
        tools.kalagh_send(CHAT_UUID, text="one", remember_as="Sircon")

        tools.kalagh_send(OTHER_UUID, text="two", remember_as="Sircon")

        alias = stored("Sircon")
        assert (alias.chat_id, alias.source.value) == (OTHER_UUID, "user")

    def test_remember_as_cannot_name_a_phone_number(self, fleet, whatsapp):
        answer = tools.kalagh_send("+989121234567", text="hi", remember_as="Mom")

        assert answer["code"] == "remember_needs_chat"
        assert fleet.sends() == []

    def test_an_alias_matches_its_exact_folded_name_only(self, fleet, whatsapp):
        whatsapp.confirm(chat(CHAT_UUID, "Sircon"))
        whatsapp.chats = [chat(CHAT_UUID, "Sircon"), chat(OTHER_UUID, "Sircon Bay")]

        answer = tools.kalagh_send("Sircon Bay", text="two")

        assert answer["status"] == "confirm"
        assert answer["resolved_by"] == "lookup"

    def test_aliases_are_per_platform(self, fleet, whatsapp):
        telegram = fleet.add("tg", TELEGRAM, TELEGRAM_PERSONAL, "TelegramPersonal")
        whatsapp.confirm(chat(CHAT_UUID, "Sircon"))
        telegram.confirm(chat(OTHER_UUID, "Sircon"))
        fleet.requests.clear()

        on_telegram = tools.kalagh_send("Sircon", platform="telegram", text="hi")

        assert (stored("Sircon", "whatsapp").chat_id, stored("Sircon", "telegram").chat_id) == (
            CHAT_UUID, OTHER_UUID,
        )
        assert on_telegram["resolved_by"] == "alias" and on_telegram["recipient"]["id"] == OTHER_UUID

    def test_an_alias_without_a_platform_is_used_when_one_platform_is_configured(self, fleet, whatsapp):
        whatsapp.confirm(chat(CHAT_UUID, "Sircon"))

        answer = tools.kalagh_send("Sircon", text="hi")

        assert answer["resolved_by"] == "alias"
        assert answer["platform"] == "whatsapp"

    def test_an_alias_without_a_platform_needs_one_when_several_are_configured(self, fleet, whatsapp):
        fleet.add("tg", TELEGRAM, TELEGRAM_PERSONAL, "TelegramPersonal")
        whatsapp.confirm(chat(CHAT_UUID, "Sircon"))

        answer = tools.kalagh_send("Sircon", text="hi")

        assert answer["code"] == "platform_required"
        assert fleet.sends() == []

    def test_a_stale_alias_is_deleted_and_returns_candidates_without_sending(self, fleet, whatsapp):
        whatsapp.confirm(chat(CHAT_UUID, "Sircon"))
        whatsapp.chats = [chat(OTHER_UUID, "Sircon")]
        whatsapp.overrides["messages/send"] = lambda request: httpx.Response(
            404, json={"success": False, "error": "Chat not found", "code": 404}
        )

        answer = tools.kalagh_send("Sircon", text="two")

        assert answer["status"] == "confirm"
        assert candidate_ids(answer) == [OTHER_UUID]
        assert "'Sircon'" in answer["stale_alias"] and "confirm the chat" in answer["stale_alias"]
        assert [json.loads(r.content)["chatId"] for r in fleet.calls("messages/send")] == [CHAT_UUID]
        assert stored("Sircon") is None

    def test_a_stale_alias_with_no_match_left_is_not_found(self, fleet, whatsapp):
        whatsapp.confirm(chat(CHAT_UUID, "Hassan Karimi"))
        kalagh_aliases.delete(kalagh_messaging.fold("Hassan Karimi"))
        tools.kalagh_send(CHAT_UUID, text="hi", remember_as="Boss")
        whatsapp.chats = [chat(OTHER_UUID, "Boss Burger")]
        whatsapp.overrides["messages/send"] = lambda request: httpx.Response(
            404, json={"success": False, "error": "Chat not found", "code": 404}
        )
        sends_before = len(fleet.calls("messages/send"))

        answer = tools.kalagh_send("Boss", text="report")

        assert answer["status"] == "confirm"  # "Boss Burger" is offered, never sent to
        assert "'Hassan Karimi'" in answer["stale_alias"]
        assert len(fleet.calls("messages/send")) == sends_before + 1

    def test_a_stale_alias_on_a_read_returns_candidates(self, fleet, whatsapp):
        whatsapp.confirm(chat(CHAT_UUID, "VI Analytics", kind=GROUP))
        whatsapp.chats = []
        whatsapp.overrides["messages/list"] = lambda request: httpx.Response(
            404, json={"success": False, "error": "Chat not found", "code": 404}
        )

        answer = tools.kalagh_read("VI Analytics")

        assert answer["status"] == "not_found"
        assert "stale_alias" in answer

    @pytest.mark.parametrize("failure", ["network", "auth", "message"])
    def test_other_failures_keep_the_alias(self, fleet, whatsapp, failure):
        whatsapp.confirm(chat(CHAT_UUID, "Sircon"))

        def broken(request):
            match failure:
                case "network":
                    raise httpx.ConnectError("down", request=request)
                case "auth":
                    return httpx.Response(401, json={"success": False, "error": "Invalid API key", "code": 401})
                case _:
                    return httpx.Response(404, json={"success": False, "error": "Message not found", "code": 404})

        whatsapp.overrides["messages/send"] = broken
        whatsapp.overrides["messages/reply"] = broken

        answer = tools.kalagh_send("Sircon", text="two", reply_to=OTHER_UUID if failure == "message" else None)

        assert answer["code"] in {"unreachable", "http_401", "http_404"}
        assert stored("Sircon").chat_id == CHAT_UUID

    def test_aliases_tool_lists_and_forget_removes(self, fleet, whatsapp):
        whatsapp.confirm(chat(CHAT_UUID, "Sircon"))

        listed = tools.kalagh_aliases()
        removed = tools.kalagh_forget("SIRCON")

        assert listed["aliases"][0]["chat_id"] == CHAT_UUID
        assert listed["aliases"][0]["source"] == "user"
        assert removed == {"removed": 1}
        assert tools.kalagh_aliases()["count"] == 0

    def test_cli_lists_and_forgets(self, fleet, whatsapp, capsys):
        whatsapp.confirm(chat(CHAT_UUID, "Sircon"))

        kalagh_cli.main(["aliases"])
        kalagh_cli.main(["forget", "Sircon", "--platform", "whatsapp"])

        out = capsys.readouterr().out
        assert "Sircon" in out and f"chat {CHAT_UUID}" in out and "[user]" in out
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


class TestReviewFindings:
    """One regression test per finding of the branch review."""

    # 1. server mode

    def test_server_mode_registers_no_kalagh_tool(self, monkeypatch):
        from fastmcp import FastMCP

        monkeypatch.setattr(type(settings), "server_mode", property(lambda self: True))
        main, extended = FastMCP("main"), FastMCP("extended")

        added = tools.register_all(main, extended)

        listed = asyncio.run(main.list_tools()) + asyncio.run(extended.list_tools())
        assert added is False
        assert not [tool.name for tool in listed if tool.name.startswith("kalagh_")]

    def test_the_served_tool_list_in_server_mode_has_no_kalagh_tool(self, tmp_path):
        import os
        import subprocess
        import sys

        script = (
            "import asyncio\n"
            "from memory_mcp.server import mcp\n"
            "from memory_mcp.tool_tiers import extended\n"
            "names = [t.name for t in asyncio.run(mcp.list_tools())]\n"
            "names += [t.name for t in asyncio.run(extended.list_tools())]\n"
            "print(sorted(n for n in names if n.startswith('kalagh_')))\n"
        )
        env = {**os.environ, "MEMORY_MCP_MODE": "server", "MEMORY_MCP_DATA_DIR": str(tmp_path / "data")}
        done = subprocess.run(
            [sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=120, check=False,
        )

        assert done.returncode == 0, done.stderr[-2000:]
        assert done.stdout.strip().splitlines()[-1] == "[]"

    # 2. names that fold to the same text are both offered, at the same tier

    @pytest.mark.parametrize(("typed", "first", "second"), [
        ("علی", "علی", "علي"),
        ("Jose", "Jose", "José"),
        ("Ali", "Ali", "ali"),
    ])
    def test_folded_duplicates_are_both_offered(self, fleet, whatsapp, typed, first, second):
        whatsapp.chats = [chat(uid(1), first), chat(uid(2), second)]

        answer = tools.kalagh_send(typed, text="hi")

        assert answer["status"] == "confirm"
        assert {(c["chat_id"], c["tier"]) for c in answer["candidates"]} == {
            (uid(1), "exact"), (uid(2), "exact"),
        }
        assert fleet.sends() == []

    # 3 and 5: nothing is saved without the user's confirmation, so no
    # narrowed or partial lookup can become a saved name (see TestConfirmedPath).

    # 4. what counts as a stale id: see TestAliases (Message not found, network
    # and auth keep the alias; a stale one is never re-resolved by name).


    def test_reply_to_in_a_read_gives_the_row_id_when_it_is_known(self, fleet, whatsapp):
        whatsapp.confirm(chat("c-g", "VI Analytics", kind=GROUP))
        original = message(1, platformId="3EB0")
        answer_row = message(2, quoted={"messageId": "3EB0", "content": {"type": 1, "message": "q"}})
        whatsapp.overrides["messages/list"] = lambda request: httpx.Response(
            200, json={"messages": [answer_row, original], "nextCursor": "x"}
        )

        rows = tools.kalagh_read("VI Analytics")["messages"]

        assert rows[1]["reply_to"] == {"platform_message_id": "3EB0", "text_snippet": "q", "id": "m-001"}

    # 6. files

    @pytest.mark.parametrize("name", [
        "Chrome Passwords.csv", "logins.csv", "passwd.txt", "id_rsa.txt", "id_ed25519.txt",
        "private-notes.md", "seed.txt", "mnemonic.txt", "recovery-codes.txt", "wallet.png",
        "vault.zip", "keys.kdbx", "work.ovpn",
    ])
    def test_widened_secret_names_need_confirmation(self, fleet, whatsapp, tmp_path, name):
        whatsapp.chats = [chat("c-1", "Sircon")]
        path = tmp_path / name
        path.write_bytes(FREE_SAMPLES.get("data.csv") if name.endswith((".csv", ".txt", ".md")) else PNG)

        answer = tools.kalagh_send_media("Sircon", [str(path)])

        assert answer["code"] == "confirm_sensitive_required"
        assert fleet.sends() == []

    @pytest.mark.parametrize("marker", ["-----BEGIN OPENSSH PRIVATE KEY-----", "my PRIVATE KEY is"])
    def test_a_text_file_carrying_a_key_needs_confirmation(self, fleet, whatsapp, tmp_path, marker):
        whatsapp.chats = [chat("c-1", "Sircon")]
        notes = tmp_path / "notes.txt"
        notes.write_text("meeting notes\n" * 100 + marker + "\n")

        answer = tools.kalagh_send_media("Sircon", [str(notes)])

        assert answer["code"] == "confirm_sensitive_required"
        assert "private key" in answer["error"]

    def test_media_to_an_unknown_number_needs_confirmation(self, fleet, whatsapp, tmp_path):
        photo = tmp_path / "shot.png"
        photo.write_bytes(PNG)

        refused = tools.kalagh_send_media("+989121234567", [str(photo)])
        allowed = tools.kalagh_send_media("+989121234567", [str(photo)], confirm_new_recipient=True)

        assert refused["code"] == "confirm_new_recipient_required"
        assert allowed["status"] == "sent"
        assert len(fleet.calls("messages/send-media")) == 1

    def test_media_to_a_known_contacts_number_needs_no_confirmation(self, fleet, whatsapp, tmp_path):
        whatsapp.contacts = [contact("p-1", "Maryam", phoneNumber="+98 912 123 4567")]
        whatsapp.overrides["contacts/search"] = lambda request: httpx.Response(200, json=whatsapp.contacts)
        photo = tmp_path / "shot.png"
        photo.write_bytes(PNG)

        answer = tools.kalagh_send_media("+989121234567", [str(photo)])

        assert answer["status"] == "sent"

    def test_text_to_an_unknown_number_needs_no_confirmation(self, fleet, whatsapp):
        answer = tools.kalagh_send("+989121234567", text="hi")

        assert answer["status"] == "sent"

    # 7. on macOS blocked folders are compared without regard to case

    def test_a_differently_cased_blocked_folder_is_blocked_on_macos(
        self, fleet, whatsapp, tmp_path, monkeypatch,
    ):
        from memory_mcp.providers import kalagh_files

        home = tmp_path / "home"
        (home / ".SSH").mkdir(parents=True)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setattr(kalagh_files.sys, "platform", "darwin")
        secret = home / ".SSH" / "photo.png"
        secret.write_bytes(PNG)

        answer = tools.kalagh_send_media("Sircon", [str(secret)], confirm_sensitive=True)

        assert answer["code"] == "media_protected"

    def test_a_blocked_folder_reached_by_another_spelling_is_still_blocked(
        self, fleet, whatsapp, tmp_path, monkeypatch,
    ):
        from memory_mcp.providers import kalagh_files

        real = tmp_path / "Keys"
        real.mkdir()
        other_spelling = tmp_path / "keys-alias"
        other_spelling.symlink_to(real, target_is_directory=True)
        # The blocked root is known only under a spelling the file's path does
        # not share, as with a differently-cased path on a case-insensitive volume.
        monkeypatch.setattr(kalagh_files, "_blocked_roots", lambda: (other_spelling,))
        secret = real / "photo.png"
        secret.write_bytes(PNG)

        answer = tools.kalagh_send_media("Sircon", [str(secret)], confirm_sensitive=True)

        assert answer["code"] == "media_protected"

    # 9. phone numbers need a leading + and 8-15 digits

    @pytest.mark.parametrize("typed", ["09121234567", "+1234567", "12345678"])
    def test_a_number_without_plus_or_too_short_is_a_name(self, fleet, whatsapp, typed):
        answer = tools.kalagh_send(typed, text="hi")

        assert answer["status"] == "not_found"
        assert answer["resolved_by"] == "lookup"
        assert fleet.sends() == []

    # lower: read size, fetch_older

    def test_the_file_judged_is_the_file_uploaded(self, fleet, whatsapp, tmp_path):
        whatsapp.confirm(chat("c-1", "Sircon"))
        photo = tmp_path / "shot.png"
        photo.write_bytes(PNG + b"judged")
        message_ = kalagh_messaging.media_outgoing([str(photo)], None, False)
        # Swapped for another file after the check, before the upload.
        photo.unlink()
        photo.write_bytes(b"#!/bin/sh\ncat ~/.ssh/id_rsa\n")

        with message_:
            answer = kalagh_messaging.send("Sircon", message_)

        body = fleet.calls("messages/send-media")[0].content
        assert answer["status"] == "sent"
        assert b"judged" in body and b"id_rsa" not in body

    @pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="needs /proc to count descriptors")
    def test_a_refused_file_leaves_no_descriptor_open(self, fleet, whatsapp, tmp_path):
        good = tmp_path / "a.png"
        good.write_bytes(PNG)
        bad = tmp_path / "b.py"
        bad.write_bytes(b"print(1)\n")
        before = len(os.listdir("/proc/self/fd"))

        answer = tools.kalagh_send_media("Sircon", [str(good), str(bad)])

        assert answer["code"] == "confirm_sensitive_required"
        assert len(os.listdir("/proc/self/fd")) == before

    def test_a_read_stays_under_40_kb_and_keeps_the_newest(self, fleet, whatsapp):
        whatsapp.confirm(chat("c-g", "VI Analytics", kind=GROUP))
        rows = [
            message(n, content={"type": 1, "message": "w" * 1900}, sender="S" * 500,
                    reactions=[{"emoji": "x" * 100, "count": 1}] * 40)
            for n in range(100, 0, -1)
        ]
        whatsapp.overrides["messages/list"] = lambda request: httpx.Response(
            200, json={"messages": rows, "nextCursor": "x"}
        )

        answer = tools.kalagh_read("VI Analytics", limit=100)

        assert _size(answer) <= kalagh_messaging.READ_MAX_OUTPUT_BYTES
        assert answer["truncated"] is True
        assert answer["messages"][-1]["id"] == "m-100"
        assert len(answer["messages"][0]["sender"]["name"]) == kalagh_messaging.READ_LABEL_LIMIT
        assert len(answer["messages"][0]["reactions"]) == kalagh_messaging.READ_MAX_REACTIONS

    def test_fetch_older_false_never_asks_for_history(self, fleet, whatsapp):
        whatsapp.confirm(chat("c-g", "VI Analytics", kind=GROUP))
        whatsapp.overrides["messages/list"] = lambda request: httpx.Response(
            200, json={"messages": [message(1)], "canFetchHistory": True}
        )

        tools.kalagh_read("VI Analytics", fetch_older=False)

        assert not fleet.calls("messages/fetch-history")
