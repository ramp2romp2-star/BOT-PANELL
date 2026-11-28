import base64
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from flask import Flask, jsonify, render_template, request
import requests

app = Flask(__name__)

BASE_DIR = Path(__file__).resolve().parent
BOTS_DIR = BASE_DIR / "bots"
BOTS_DIR.mkdir(exist_ok=True)

GITHUB_OWNER = os.getenv("GITHUB_OWNER", "ramp2romp2-star")
BACKUP_REPO = os.getenv("BACKUP_REPO", "BOT-YEDEKLER")
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")
PANEL_PASSWORD = os.getenv("PANEL_PASSWORD", "")

RUNNING_PROCS = {}


def is_authorized(req):
    if not PANEL_PASSWORD:
        return True
    token = req.headers.get("X-Panel-Password") or (req.get_json(silent=True) or {}).get("password") or req.form.get("password")
    return token == PANEL_PASSWORD


def safe_bot_name(raw_name):
    cleaned = "".join(ch for ch in (raw_name or "") if ch.isalnum() or ch in ("_", "-"))
    return cleaned.strip("_-")


def bot_paths(bot_name):
    bdir = BOTS_DIR / bot_name
    return {
        "dir": bdir,
        "script": bdir / "bot.py",
        "log": bdir / "bot.log",
    }


def is_running(bot_name):
    proc = RUNNING_PROCS.get(bot_name)
    if proc is None:
        return False
    if proc.poll() is not None:
        RUNNING_PROCS.pop(bot_name, None)
        return False
    return True


def gh_headers():
    return {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
    }


def gh_upsert_file(repo_path, content_bytes, message):
    if not GITHUB_TOKEN:
        return False, "GITHUB_TOKEN tanımlı değil."
    url = f"https://api.github.com/repos/{GITHUB_OWNER}/{BACKUP_REPO}/contents/{repo_path}"
    sha = None
    get_res = requests.get(url, headers=gh_headers(), timeout=20)
    if get_res.status_code == 200:
        sha = get_res.json().get("sha")

    payload = {
        "message": message,
        "content": base64.b64encode(content_bytes).decode("utf-8"),
    }
    if sha:
        payload["sha"] = sha

    put_res = requests.put(url, headers=gh_headers(), json=payload, timeout=20)
    if put_res.status_code in (200, 201):
        return True, "Yedeklendi."
    return False, f"GitHub hatası ({put_res.status_code}): {put_res.text[:200]}"


def gh_get_file(repo_path):
    if not GITHUB_TOKEN:
        return None, "GITHUB_TOKEN tanımlı değil."
    url = f"https://api.github.com/repos/{GITHUB_OWNER}/{BACKUP_REPO}/contents/{repo_path}"
    res = requests.get(url, headers=gh_headers(), timeout=20)
    if res.status_code != 200:
        return None, f"Yedek bulunamadı ({res.status_code})."
    data = res.json()
    raw = base64.b64decode(data["content"])
    return raw, None


@app.route("/")
def index():
    return render_template("index.html", password_required=bool(PANEL_PASSWORD))


@app.route("/api/upload", methods=["POST"])
def upload_bot():
    if not is_authorized(request):
        return jsonify({"ok": False, "error": "Yetkisiz erişim."}), 401

    bot_name = safe_bot_name(request.form.get("bot_name", ""))
    file = request.files.get("file")
    if not bot_name:
        return jsonify({"ok": False, "error": "Geçerli bir bot adı girin (uzantısız)."}), 400
    if not file or not file.filename:
        return jsonify({"ok": False, "error": "Dosya seçilmedi."}), 400

    paths = bot_paths(bot_name)
    paths["dir"].mkdir(parents=True, exist_ok=True)
    content = file.read()
    paths["script"].write_bytes(content)
    paths["log"].write_text("", encoding="utf-8")

    return jsonify({"ok": True, "message": f"{bot_name}/bot.py yüklendi."})


@app.route("/api/start", methods=["POST"])
def start_bot():
    if not is_authorized(request):
        return jsonify({"ok": False, "error": "Yetkisiz erişim."}), 401

    data = request.get_json(silent=True) or {}
    bot_name = safe_bot_name(data.get("bot_name", ""))
    paths = bot_paths(bot_name)
    if not bot_name or not paths["script"].exists():
        return jsonify({"ok": False, "error": "Böyle bir bot dosyası bulunamadı. Önce yükleyin."}), 404

    if is_running(bot_name):
        return jsonify({"ok": True, "message": f"{bot_name} zaten çalışıyor (PID: {RUNNING_PROCS[bot_name].pid})."})

    log_f = open(paths["log"], "a", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-u", str(paths["script"])],
        cwd=str(paths["dir"]),
        stdout=log_f,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    RUNNING_PROCS[bot_name] = proc
    return jsonify({"ok": True, "message": f"{bot_name} başlatıldı (PID: {proc.pid})."})


@app.route("/api/stop", methods=["POST"])
def stop_bot():
    if not is_authorized(request):
        return jsonify({"ok": False, "error": "Yetkisiz erişim."}), 401

    data = request.get_json(silent=True) or {}
    bot_name = safe_bot_name(data.get("bot_name", ""))
    if not bot_name or not is_running(bot_name):
        return jsonify({"ok": False, "error": f"{bot_name} şu an çalışmıyor."}), 400

    proc = RUNNING_PROCS.pop(bot_name)
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except Exception:
        proc.terminate()
    return jsonify({"ok": True, "message": f"{bot_name} durduruldu."})


@app.route("/api/log", methods=["GET"])
def read_log():
    if not is_authorized(request):
        return jsonify({"ok": False, "error": "Yetkisiz erişim."}), 401

    bot_name = safe_bot_name(request.args.get("bot_name", ""))
    paths = bot_paths(bot_name)
    if not bot_name or not paths["log"].exists():
        return jsonify({"ok": False, "error": "Log dosyası bulunamadı."}), 404

    lines = paths["log"].read_text(encoding="utf-8", errors="replace").splitlines()[-120:]
    return jsonify({"ok": True, "log": "\n".join(lines), "running": is_running(bot_name)})


@app.route("/api/backup", methods=["POST"])
def backup_bot():
    if not is_authorized(request):
        return jsonify({"ok": False, "error": "Yetkisiz erişim."}), 401

    data = request.get_json(silent=True) or {}
    bot_name = safe_bot_name(data.get("bot_name", ""))
    paths = bot_paths(bot_name)
    if not bot_name or not paths["script"].exists():
        return jsonify({"ok": False, "error": "Yedeklenecek bot.py bulunamadı."}), 404

    ok, msg = gh_upsert_file(
        f"{bot_name}/bot.py",
        paths["script"].read_bytes(),
        f"Backup {bot_name}/bot.py",
    )
    if not ok:
        return jsonify({"ok": False, "error": msg}), 500
    return jsonify({"ok": True, "message": f"{bot_name} {BACKUP_REPO} deposuna yedeklendi."})


@app.route("/api/restore", methods=["POST"])
def restore_bot():
    if not is_authorized(request):
        return jsonify({"ok": False, "error": "Yetkisiz erişim."}), 401

    data = request.get_json(silent=True) or {}
    bot_name = safe_bot_name(data.get("bot_name", ""))
    if not bot_name:
        return jsonify({"ok": False, "error": "Geçerli bir bot adı girin."}), 400

    raw, err = gh_get_file(f"{bot_name}/bot.py")
    if err:
        return jsonify({"ok": False, "error": err}), 404

    paths = bot_paths(bot_name)
    paths["dir"].mkdir(parents=True, exist_ok=True)
    paths["script"].write_bytes(raw)
    if not paths["log"].exists():
        paths["log"].write_text("", encoding="utf-8")

    return jsonify({"ok": True, "message": f"{bot_name}/bot.py yedeği geri yüklendi."})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", 5000)))
