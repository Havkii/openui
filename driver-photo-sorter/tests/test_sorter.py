import json
import sys
import threading
import urllib.error
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).parents[1]))
import app
import sorter
from sorter import Driver, Session, match_typed, parse_roster


def car(number, confidence="high", driver=""):
    return {"number": number, "confidence": confidence, "driver": driver}


@pytest.fixture
def shoot(tmp_path):
    folder = tmp_path / "Saturday"
    for name in ("card1/IMG_1.JPG", "card1/IMG_2.JPG", "card2/IMG_1.JPG", "card2/IMG_3.JPG"):
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (900, 600), "red").save(path)
    (folder / "card1/IMG_1.CR3").write_bytes(b"raw")
    (folder / "card1/IMG_1.CR3.xmp").write_bytes(b"edits")
    session = Session.open(folder, tmp_path / "app")
    session.roster_text = "23, Alex Smith\n7\tSam Jones"
    return session


def test_roster_formats():
    assert parse_roster("#23, Alex Smith\n7\tSam Jones\n8 - Jo\n12A Kim Lee\n\nnumber,name\n99") == [
        Driver("23", "Alex Smith"), Driver("7", "Sam Jones"), Driver("8", "Jo"),
        Driver("12A", "Kim Lee"), Driver("99", ""),
    ]


def test_typed_matching():
    roster = parse_roster("7, A\n07, B\n5, C\n5, D")
    assert match_typed("7", roster) == ("7 - A", "")
    assert match_typed("07", roster) == ("07 - B", "")
    assert match_typed("5", roster)[1]
    assert match_typed("5 - D", roster) == ("5 - D", "")
    assert match_typed("../../x", roster) == ("x", "")


def test_review_rules(shoot):
    photo, roster = shoot.photos[0], shoot.roster
    def result(*cars):
        photo.reading = list(cars)
        return photo.result(roster)
    assert result(car("23")) == (["23 - Alex Smith"], "")
    assert result(car("23"), car("7")) == (["23 - Alex Smith", "7 - Sam Jones"], "")
    assert result(car("23", "low"))[1]
    assert result(car("28"))[1] == "28 isn't on your list"
    assert result(car(""))[1]
    assert result()[1] == "No driver found"
    shared = parse_roster("5, C\n5, D")
    photo.reading = [car("5")]
    assert photo.result(shared)[1]
    photo.reading = [car("5", driver="D")]
    assert photo.result(shared) == (["5 - D"], "")


def test_sort_copies_and_never_overwrites(shoot):
    before = {p: p.read_bytes() for p in shoot.folder.rglob("*") if p.is_file()}
    assert len(shoot.photos) == 4
    a1, _, b1, b3 = shoot.photos
    a1.reading = [car("23")]
    b1.reading = [car("23"), car("7")]
    b3.typed = ["7"]
    done = shoot.sort(zips=True)
    out = Path(done["path"])
    names = lambda d: sorted(p.name for p in (out / d).iterdir())
    assert names("23 - Alex Smith") == ["IMG_1.CR3", "IMG_1.CR3.xmp", "IMG_1.JPG", "IMG_1_2.JPG"]
    assert names("7 - Sam Jones") == ["IMG_1.JPG", "IMG_3.JPG"]
    assert names("_Needs review") == ["IMG_2.JPG"]
    assert len(zipfile.ZipFile(out / "7 - Sam Jones.zip").namelist()) == 2
    assert not (out / "_Needs review.zip").exists()
    assert {p: p.read_bytes() for p in shoot.folder.rglob("*") if p.is_file()} == before
    assert shoot.sort()["path"] != done["path"]


def test_progress_survives_restart(shoot, tmp_path):
    shoot.photos[0].reading = [car("23")]
    shoot.photos[1].typed = []
    shoot.save()
    again = Session.open(shoot.folder, tmp_path / "app")
    assert again.photos[0].reading == [car("23")]
    assert again.photos[1].typed == [] and len(again.unread()) == 2


@pytest.fixture
def claude():
    """A stand-in for the Claude API that records requests."""
    seen, answer = [], {"status": 200}

    class Fake(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            seen.append((self.headers, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            reply = {"type": "error", "error": {"type": "authentication_error", "message": "bad key"}}
            if answer["status"] == 200:
                reply = {
                    "id": "m", "type": "message", "role": "assistant", "model": "x", "stop_sequence": None,
                    "stop_reason": "end_turn", "usage": {"input_tokens": 1, "output_tokens": 1},
                    "content": [{"type": "text", "text": json.dumps({"vehicles": [car("23")]})}],
                }
            data = json.dumps(reply).encode()
            self.send_response(answer["status"])
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    import anthropic

    client = anthropic.Anthropic(api_key="test", base_url=f"http://127.0.0.1:{server.server_address[1]}")
    yield client, seen, answer
    server.shutdown()


def test_reading(shoot, claude):
    client, seen, _ = claude
    shoot.read_all(client, "claude-opus-5-6")
    assert all(p.result(shoot.roster) == (["23 - Alex Smith"], "") for p in shoot.photos)
    headers, body = seen[0]
    assert body["fallbacks"] == "default" and "server-side-fallback" in headers["anthropic-beta"]
    assert body["output_config"]["effort"] == "low" and body["output_config"]["format"]["type"] == "json_schema"
    shoot.read_all(client, "claude-opus-5-6")
    assert len(seen) == 4  # nothing is billed twice
    shoot.photos[0].reading = None
    shoot.read_all(client, "claude-haiku-5-5")
    assert "fallbacks" not in seen[-1][1]


def test_bad_key_stops_early(shoot, claude):
    client, _, answer = claude
    answer["status"] = 401
    shoot.read_all(client, "claude-opus-5-6")
    assert "API key" in shoot.message and not shoot.running
    assert len(shoot.unread()) == 4


def test_unreadable_photo_goes_to_review(shoot, claude):
    shoot.photos[0].source.write_bytes(b"broken")
    shoot.read_all(claude[0], "claude-opus-5-6")
    assert shoot.photos[0].result(shoot.roster) == ([], "Can't open this photo")


def test_other_websites_are_refused():
    server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/api/state"
    for request in (
        urllib.request.Request(url, headers={"Host": "evil.example"}),
        urllib.request.Request(url, data=b"{}"),
    ):
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(request)
        assert error.value.code == 403
    server.shutdown()
