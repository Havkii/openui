"""Driver Photo Sorter: run `python app.py` and use it in your browser."""

import json
import re
import subprocess
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import sorter

HERE = Path(__file__).parent
APP_DIR = Path.home() / ".driver-photo-sorter"
session: sorter.Session | None = None


def choose_folder() -> str:
    """Show the computer's own folder picker. Returns "" if cancelled."""
    if sys.platform == "darwin":
        command = ["osascript", "-e", 'POSIX path of (choose folder with prompt "Choose your photo folder")']
    else:
        code = (
            "import tkinter as t; from tkinter import filedialog as f; r=t.Tk(); r.withdraw(); "
            "r.attributes('-topmost',True); print(f.askdirectory(title='Choose your photo folder'))"
        )
        command = [sys.executable, "-X", "utf8", "-c", code]
    done = subprocess.run(command, capture_output=True, encoding="utf-8")
    if done.returncode and "cancel" not in done.stderr.lower():
        raise ValueError("The folder picker isn't available here. Paste the folder's path instead.")
    return done.stdout.strip()


def state() -> dict:
    models = [
        {
            "id": key,
            "label": label,
            "each": (sorter.EST_INPUT_TOKENS * cost_in + sorter.EST_OUTPUT_TOKENS * cost_out) / 1e6,
        }
        for key, (label, cost_in, cost_out) in sorter.MODELS.items()
    ]
    if session is None:
        return {"folder": "", "models": models, "photos": [], "drivers": []}
    roster = session.roster
    photos = []
    for index, photo in enumerate(session.photos):
        folders, problem = photo.result(roster)
        photos.append(
            {
                "id": index,
                "key": photo.key,
                "name": photo.source.name,
                "folders": folders,
                "problem": problem,
                "waiting": photo.reading is None and photo.typed is None,
            }
        )
    return {
        "folder": str(session.folder),
        "models": models,
        "photos": photos,
        "drivers": [d.folder for d in roster],
        "roster": session.roster_text,
        "running": session.running,
        "message": session.message,
    }


def act(action: str, body: dict) -> dict:
    global session
    if action == "browse":
        return {"path": choose_folder()}
    if action == "open":
        folder = Path(body["path"].strip().strip("\"'")).expanduser()
        if not body["path"].strip() or not folder.is_dir():
            raise ValueError("That folder doesn't exist.")
        if session and session.running:
            raise ValueError("Stop reading before opening another folder.")
        opened = sorter.Session.open(folder, APP_DIR)
        if not opened.photos:
            raise ValueError("No photos found in that folder.")
        session = opened
        return state()
    if session is None:
        raise ValueError("Open a folder first.")
    if action == "roster":
        session.roster_text = body["text"]
        session.save()
    elif action == "read":
        if body["model"] not in sorter.MODELS:
            raise ValueError("Unknown model.")
        session.start_reading(sorter.make_client(body.get("key", "").strip()), body["model"])
    elif action == "stop":
        session.stop = True
    elif action == "tag":
        photo = session.photos[int(body["id"])]
        photo.typed = [t.strip() for t in re.split(r"[,;]", body["text"]) if t.strip()]
        session.save()
    elif action == "sort":
        if session.running:
            raise ValueError("Wait for reading to finish, or stop it first.")
        return session.sort(bool(body.get("zips")))
    else:
        raise ValueError("Unknown action.")
    return state()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:
        pass

    def reply(self, status: int, data: bytes, kind: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def reply_json(self, data: dict, status: int = 200) -> None:
        self.reply(status, json.dumps(data).encode(), "application/json")

    def is_local(self) -> bool:
        """Turn away other websites trying to reach this app through the browser."""
        port = self.server.server_address[1]
        return self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}")

    def do_GET(self) -> None:
        path = self.path.split("?")[0]
        if not self.is_local():
            return self.reply_json({"error": "Not allowed"}, 403)
        if path == "/":
            return self.reply(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/api/state":
            return self.reply_json(state())
        match = re.fullmatch(r"/(thumb|photo)/(\d+)", path)
        if match and session and int(match[2]) < len(session.photos):
            edge = sorter.THUMB_EDGE if match[1] == "thumb" else sorter.PREVIEW_EDGE
            try:
                return self.reply(200, session.picture(int(match[2]), edge), "image/jpeg")
            except Exception:
                return self.reply_json({"error": "Can't open this photo"}, 422)
        self.reply_json({"error": "Not found"}, 404)

    def do_POST(self) -> None:
        # The custom header can't be sent cross-site without a CORS approval we never give.
        if not self.is_local() or self.headers.get("X-Photo-Sorter") != "1":
            return self.reply_json({"error": "Not allowed"}, 403)
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            self.reply_json(act(self.path.removeprefix("/api/"), body))
        except Exception as error:
            self.reply_json({"error": str(error) or type(error).__name__}, 400)


def main() -> None:
    port = 8737
    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError:
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    print(f"Driver Photo Sorter is running at {url}\nKeep this window open. Press Ctrl+C to quit.")
    if "--no-browser" not in sys.argv:
        threading.Timer(0.5, webbrowser.open, [url]).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
