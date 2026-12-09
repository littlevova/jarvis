"""Jarvis — голосовий асистент для Windows.

мікрофон → wake word («Джарвісе») → VAD → Hex (STT, офлайн) → Gemini (мозок + інструменти)
→ голос (Edge TTS онлайн / Piper офлайн) → динаміки.

Запуск:
    run.bat                       голосовий режим у консолі
    run.bat --tray                у треї, без консолі (автозапуск)
    run.bat --text "..."          одна команда без мікрофона
    run.bat --devices             список мікрофонів
    run.bat --setup               докачати голоси Piper і модель wake word
    run.bat --install-autostart   додати в автозапуск Windows
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import uuid
import wave
import webbrowser
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import numpy as np
import sounddevice as sd

# --------------------------------------------------------------------------- #
# Налаштування
# --------------------------------------------------------------------------- #

BASE_DIR = Path(__file__).resolve().parent
NOTES_DIR = BASE_DIR / "notes"
SHOTS_DIR = Path(os.environ.get("USERPROFILE", BASE_DIR)) / "Pictures" / "Jarvis"
DATA_DIR = Path(os.environ.get("LOCALAPPDATA", BASE_DIR)) / "jarvis"
PIPER_DIR = DATA_DIR / "piper"
VOICES_DIR = PIPER_DIR / "voices"
LOG_PATH = DATA_DIR / "jarvis.log"

# Голоси лежать в ASCII-шляху: espeak-ng усередині Piper ламається на кирилиці.
PIPER_VOICES = {
    "uk": ("uk_UA-ukrainian_tts-medium", "uk/uk_UA/ukrainian_tts/medium"),
    "ru": ("ru_RU-dmitri-medium", "ru/ru_RU/dmitri/medium"),
    "en": ("en_GB-alan-medium", "en/en_GB/alan/medium"),
}
HF_BASE = os.environ.get("HF_ENDPOINT", "https://huggingface.co").rstrip("/")


def load_env(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_env(BASE_DIR / ".env")
os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash")
STT_MODEL = os.environ.get("STT_MODEL", "parakeet_v3")
STT_LANGUAGE = os.environ.get("STT_LANGUAGE", "auto")
MIC_DEVICE = os.environ.get("MIC_DEVICE", "fifine")
SENSITIVITY = float(os.environ.get("SENSITIVITY", "1.0"))
TTS_ENGINE = os.environ.get("TTS_ENGINE", "auto")  # edge | piper | auto
WAKE_ENABLED = os.environ.get("WAKE_WORD", "on").lower() not in {"off", "0", "no"}
WAKE_THRESHOLD = float(os.environ.get("WAKE_THRESHOLD", "0.55"))
FOLLOW_UP = float(os.environ.get("FOLLOW_UP_SECONDS", "8"))

SAMPLE_RATE = 16000
BLOCK = 1600           # 100 мс для VAD
WAKE_BLOCK = 1280      # 80 мс для openWakeWord
SILENCE_STOP = 1.1
MAX_UTTERANCE = 30.0
WAKE_SENSITIVITY = 5.0  # скільки кадрів поспіль тримати пік вище порогу

EDGE_VOICES = {
    "uk": os.environ.get("TTS_VOICE_UK", "uk-UA-OstapNeural"),
    "ru": os.environ.get("TTS_VOICE_RU", "ru-RU-DmitryNeural"),
    "en": os.environ.get("TTS_VOICE_EN", "en-GB-RyanNeural"),
}

SYSTEM_PROMPT = """Ти — Джарвіс, голосовий асистент на Windows. Тебе чують, а не читають.
Відповідай стисло: 1–3 речення, без списків, без markdown, без емодзі.
Відповідай тією мовою, якою звертається користувач (українська, російська або англійська).
Для дій на комп'ютері викликай інструменти, не описуй їх словами.
Якщо інструмент повернув помилку — скажи про це коротко й запропонуй інший варіант.
Не вигадуй результати дій. Небезпечні дії (вимкнення, перезавантаження) — тільки після підтвердження."""


# --------------------------------------------------------------------------- #
# Стан (для трею)
# --------------------------------------------------------------------------- #

@dataclass
class State:
    listening: threading.Event = field(default_factory=threading.Event)
    stop: threading.Event = field(default_factory=threading.Event)
    status: str = "старт"

    def __post_init__(self) -> None:
        self.listening.set()


STATE = State()


def log(message: str) -> None:
    stamp = datetime.now().strftime("%H:%M:%S")
    line = f"[{stamp}] {message}"
    try:
        print(line, flush=True)
    except Exception:  # noqa: BLE001
        pass
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def hex_bin() -> str:
    explicit = os.environ.get("HEX_BIN")
    if explicit and Path(explicit).exists():
        return explicit
    candidate = Path(os.environ["APPDATA"]) / "hex" / "bin" / "hex.com"
    if candidate.exists():
        return str(candidate)
    version_dir = Path(os.environ["APPDATA"]) / "hex" / "versions"
    if version_dir.exists():
        for folder in sorted(version_dir.iterdir(), reverse=True):
            exe = folder / "hex.com"
            if exe.exists():
                return str(exe)
    return "hex"


# --------------------------------------------------------------------------- #
# Мова
# --------------------------------------------------------------------------- #

def detect_lang(text: str) -> str:
    if re.search(r"[іїєґІЇЄҐ]", text):
        return "uk"
    if re.search(r"[а-яА-ЯёЁ]", text):
        return "ru"
    return "en"


def split_sentences(text: str, limit: int = 220) -> list[str]:
    parts = re.split(r"(?<=[.!?…])\s+", text.strip())
    out: list[str] = []
    for part in parts:
        part = part.strip()
        if not part:
            continue
        while len(part) > limit:
            cut = part.rfind(" ", 0, limit)
            cut = cut if cut > 0 else limit
            out.append(part[:cut])
            part = part[cut:].strip()
        out.append(part)
    return out or ["Готово."]


# --------------------------------------------------------------------------- #
# Офлайн-голос: Piper
# --------------------------------------------------------------------------- #

def espeak_data_dir() -> str | None:
    try:
        import piper_tts

        path = Path(piper_tts.__file__).parent / "espeak-ng-data"
        if path.exists():
            return str(path)
    except Exception:  # noqa: BLE001
        pass
    return None


def download(url: str, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".part")
    with urllib.request.urlopen(url, timeout=120) as response, tmp.open("wb") as handle:
        while chunk := response.read(1 << 20):
            handle.write(chunk)
    tmp.replace(target)


def ensure_piper_voice(lang: str) -> Path | None:
    name, path = PIPER_VOICES[lang]
    model = VOICES_DIR / f"{name}.onnx"
    config = VOICES_DIR / f"{name}.onnx.json"
    try:
        if not model.exists():
            log(f"Завантажую офлайн-голос {name} (~60 МБ)...")
            download(f"{HF_BASE}/rhasspy/piper-voices/resolve/main/{path}/{name}.onnx", model)
        if not config.exists():
            download(f"{HF_BASE}/rhasspy/piper-voices/resolve/main/{path}/{name}.onnx.json", config)
    except Exception as exc:  # noqa: BLE001
        log(f"Голос {name} недоступний: {exc}")
        return None
    return model


def piper_say(text: str, lang: str) -> Path | None:
    model = ensure_piper_voice(lang)
    if model is None:
        return None
    out = Path(tempfile.gettempdir()) / f"jarvis_piper_{uuid.uuid4().hex}.wav"
    env = dict(os.environ)
    data_dir = espeak_data_dir()
    if data_dir:
        env["ESPEAK_DATA_PATH"] = data_dir
    try:
        result = subprocess.run(
            [sys.executable, "-m", "piper", "-m", str(model), "-f", str(out)],
            input=text.lower().encode("utf-8"), capture_output=True, env=env, timeout=120,
        )
    except Exception as exc:  # noqa: BLE001
        log(f"Piper: {exc}")
        return None
    if result.returncode != 0 or not out.exists() or out.stat().st_size == 0:
        log("Piper: " + result.stderr.decode("utf-8", "replace").strip()[-200:])
        return None
    return out


# --------------------------------------------------------------------------- #
# Онлайн-голос: Edge TTS
# --------------------------------------------------------------------------- #

async def _edge_synth(text: str, voice: str, path: Path) -> None:
    import edge_tts

    await edge_tts.Communicate(text, voice).save(str(path))


def edge_say(text: str, lang: str) -> Path | None:
    out = Path(tempfile.gettempdir()) / f"jarvis_edge_{uuid.uuid4().hex}.mp3"
    try:
        asyncio.run(_edge_synth(text, EDGE_VOICES[lang], out))
    except Exception as exc:  # noqa: BLE001
        log(f"Edge TTS: {exc}")
        return None
    return out if out.exists() and out.stat().st_size > 0 else None


# --------------------------------------------------------------------------- #
# Відтворення
# --------------------------------------------------------------------------- #

def play(path: Path) -> None:
    import pygame

    if not pygame.mixer.get_init():
        pygame.mixer.init()
    pygame.mixer.music.load(str(path))
    pygame.mixer.music.set_volume(0.9)
    pygame.mixer.music.play()
    while pygame.mixer.music.get_busy():
        time.sleep(0.05)
    pygame.mixer.music.unload()


def speak(text: str, enabled: bool = True) -> None:
    if not enabled or not text.strip():
        return
    if STATE.stop.is_set():
        return
    lang = detect_lang(text)
    for sentence in split_sentences(text):
        if STATE.stop.is_set():
            return
        path: Path | None = None
        if TTS_ENGINE in {"edge", "auto"}:
            path = edge_say(sentence, lang)
        if path is None and TTS_ENGINE in {"piper", "auto", "edge"}:
            path = piper_say(sentence, lang)
        if path is None:
            log("Немає доступного голосу — відповідь лише текстом")
            return
        try:
            play(path)
        except Exception as exc:  # noqa: BLE001
            log(f"Відтворення: {exc}")
        finally:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
    time.sleep(0.2)


# --------------------------------------------------------------------------- #
# Інструменти ПК
# --------------------------------------------------------------------------- #

ALIASES = {
    "браузер": "msedge", "browser": "msedge", "chrome": "chrome", "хром": "chrome",
    "edge": "msedge", "блокнот": "notepad", "нотатник": "notepad", "notepad": "notepad",
    "калькулятор": "calc", "calculator": "calc", "проводник": "explorer",
    "explorer": "explorer", "термінал": "wt", "terminal": "wt", "консоль": "cmd",
    "диспетчер задач": "taskmgr", "task manager": "taskmgr",
    "налаштування": "ms-settings:", "settings": "ms-settings:",
    "панель керування": "control", "spotify": "spotify", "discord": "discord",
    "telegram": "telegram", "steam": "steam",
}

VK = {"volume_up": 0xAF, "volume_down": 0xAE, "mute": 0xAD,
      "play": 0xB3, "next": 0xB0, "prev": 0xB1}


def _press(vk: int, times: int = 1) -> None:
    for _ in range(max(1, times)):
        ctypes.windll.user32.keybd_event(vk, 0, 0, 0)
        ctypes.windll.user32.keybd_event(vk, 0, 2, 0)
        time.sleep(0.05)


def _ps(command: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )


def confirm(prompt: str) -> bool:
    """Підтвердження: голосом («так») або в консолі (y)."""
    log(f"Підтвердіть: {prompt}")
    speak(f"{prompt} Підтвердіть: скажіть так або ні.", True)
    answer = listen_once(timeout=8.0)
    if answer:
        log(f"Відповідь: {answer}")
        low = answer.lower()
        if any(word in low for word in ("так", "да", "yes", "окей", "ок", "згоден", "підтверджую")):
            return True
        if any(word in low for word in ("ні", "нет", "no", "скасуй", "відміна")):
            return False
    return False


def open_app(name: str) -> str:
    """Відкрити програму, сайт або папку за назвою."""
    key = name.strip().lower()
    target = ALIASES.get(key, key)
    if target.startswith(("http://", "https://")):
        webbrowser.open(target)
        return f"Відкрив {name}."
    if "." in target and not target.endswith(":"):
        webbrowser.open("https://" + target)
        return f"Відкрив {target}."
    result = _ps(f"Start-Process '{target}' -ErrorAction Stop")
    if result.returncode == 0:
        return f"Відкрив {name}."
    script = (
        "$m = Get-ChildItem \"$env:APPDATA\\Microsoft\\Windows\\Start Menu\\Programs\","
        "\"$env:ProgramData\\Microsoft\\Windows\\Start Menu\\Programs\" -Recurse -Filter *.lnk "
        f"| Where-Object {{ $_.BaseName -like '*{name}*' }} | Select-Object -First 1;"
        "if ($m) { Start-Process $m.FullName; 'ok' } else { 'no' }"
    )
    if "ok" in (_ps(script).stdout or ""):
        return f"Відкрив {name}."
    return f"Не знайшов програму «{name}»."


def open_url(url: str) -> str:
    """Відкрити посилання в браузері."""
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    webbrowser.open(url)
    return f"Відкрив {url}."


def search_web(query: str) -> str:
    """Знайти щось у браузері (Google)."""
    webbrowser.open("https://www.google.com/search?q=" + query.replace(" ", "+"))
    return f"Шукаю «{query}»."


def volume(action: str, steps: int = 5) -> str:
    """Керувати гучністю: up, down, mute."""
    action = action.lower().strip()
    if action in {"up", "гучніше", "louder"}:
        _press(VK["volume_up"], steps)
        return "Додав гучності."
    if action in {"down", "тихіше", "quieter"}:
        _press(VK["volume_down"], steps)
        return "Зменшив гучність."
    if action in {"mute", "вимкни звук", "без звуку"}:
        _press(VK["mute"])
        return "Вимкнув звук."
    return "Невідома дія з гучністю."


def media(action: str) -> str:
    """Керувати медіа: play, pause, next, prev."""
    key = {"play": "play", "pause": "play", "next": "next", "prev": "prev"}.get(action.lower())
    if not key:
        return "Невідома медіа-дія."
    _press(VK[key])
    return "Готово."


def type_text(text: str) -> str:
    """Надрукувати текст у активному вікні."""
    subprocess.run(["powershell", "-NoProfile", "-Command", "$input | Set-Clipboard"],
                   input=text, text=True, encoding="utf-8", capture_output=True)
    time.sleep(0.2)
    ctypes.windll.user32.keybd_event(0x11, 0, 0, 0)
    ctypes.windll.user32.keybd_event(0x56, 0, 0, 0)
    ctypes.windll.user32.keybd_event(0x56, 0, 2, 0)
    ctypes.windll.user32.keybd_event(0x11, 0, 2, 0)
    return "Надрукував."


def screenshot() -> str:
    """Зробити скріншот екрана."""
    SHOTS_DIR.mkdir(parents=True, exist_ok=True)
    path = SHOTS_DIR / f"shot-{datetime.now():%Y%m%d-%H%M%S}.png"
    _ps(
        "Add-Type -AssemblyName System.Windows.Forms,System.Drawing;"
        "$b = [System.Windows.Forms.SystemInformation]::VirtualScreen;"
        "$bmp = New-Object System.Drawing.Bitmap $b.Width, $b.Height;"
        "$g = [System.Drawing.Graphics]::FromImage($bmp);"
        "$g.CopyFromScreen($b.Location, [System.Drawing.Point]::Empty, $b.Size);"
        f"$bmp.Save('{path}')"
    )
    return str(path)


def look_at_screen(question: str) -> str:
    """Подивитися на екран і відповісти на питання про нього."""
    path = screenshot()
    try:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=GEMINI_API_KEY)
        image = types.Part.from_bytes(data=Path(path).read_bytes(), mime_type="image/png")
        reply = client.models.generate_content(
            model=GEMINI_MODEL,
            contents=[question or "Що на екрані? Опиши стисло.", image],
        )
        return (reply.text or "").strip() or "Не вдалося роздивитися екран."
    except Exception as exc:  # noqa: BLE001
        return f"Не вдалося проаналізувати екран: {exc}"


def close_app(name: str) -> str:
    """Закрити програму за назвою вікна або процесу."""
    if not confirm(f"Закрити {name}?"):
        return "Скасовано."
    script = (
        f"Get-Process | Where-Object {{ $_.MainWindowTitle -like '*{name}*' -or $_.ProcessName -like '*{name}*' }} "
        "| ForEach-Object { $_.CloseMainWindow() | Out-Null }; 'ok'"
    )
    _ps(script)
    return f"Закриваю {name}."


def lock_screen() -> str:
    """Заблокувати екран."""
    ctypes.windll.user32.LockWorkStation()
    return "Заблокував екран."


def sleep_pc() -> str:
    """Перевести комп'ютер у сон."""
    if not confirm("Перевести комп'ютер у сон?"):
        return "Скасовано."
    _ps("rundll32.exe powrprof.dll,SetSuspendState 0,1,0")
    return "Засинаю."


def shutdown_pc() -> str:
    """Вимкнути комп'ютер."""
    if not confirm("Вимкнути комп'ютер?"):
        return "Скасовано."
    _ps("shutdown /s /t 15")
    return "Вимикаю через 15 секунд."


def run_command(command: str) -> str:
    """Виконати команду в PowerShell (з підтвердженням)."""
    if not confirm(f"Виконати команду {command}?"):
        return "Скасовано."
    result = _ps(command)
    output = (result.stdout or "").strip() or (result.stderr or "").strip()
    return output[:1500] or "Команда виконана без виводу."


def get_time() -> str:
    """Поточна година."""
    return datetime.now().strftime("%H:%M")


def get_date() -> str:
    """Поточна дата."""
    months = ["січня", "лютого", "березня", "квітня", "травня", "червня", "липня",
              "серпня", "вересня", "жовтня", "листопада", "грудня"]
    now = datetime.now()
    return f"{now.day} {months[now.month - 1]} {now.year}"


def write_note(text: str) -> str:
    """Записати нотатку у файл."""
    NOTES_DIR.mkdir(parents=True, exist_ok=True)
    path = NOTES_DIR / f"notes-{datetime.now():%Y-%m-%d}.md"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(f"- {datetime.now():%H:%M} — {text}\n")
    return "Записав."


TOOLS = [
    open_app, open_url, search_web, volume, media, type_text,
    screenshot, look_at_screen, close_app, lock_screen, sleep_pc,
    shutdown_pc, run_command, get_time, get_date, write_note,
]


# --------------------------------------------------------------------------- #
# Мікрофон
# --------------------------------------------------------------------------- #

def find_device() -> int | None:
    if not MIC_DEVICE:
        return None
    wanted = MIC_DEVICE.lower()
    for index, device in enumerate(sd.query_devices()):
        if device["max_input_channels"] > 0 and wanted in device["name"].lower():
            return index
    return None


def calibrate(device: int | None) -> float:
    log("Калібрую тишу (1 с), не говоріть...")
    with sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="float32",
                        blocksize=BLOCK, device=device) as stream:
        levels = [float(np.sqrt(np.mean(stream.read(BLOCK)[0][:, 0] ** 2))) for _ in range(10)]
    noise = float(np.median(levels))
    threshold = max(noise * 2.5, 0.006) / max(SENSITIVITY, 0.1)
    log(f"Шум {noise:.4f}, поріг {threshold:.4f}")
    return threshold


def record_utterance(device: int | None, threshold: float,
                     start_timeout: float | None = None) -> np.ndarray | None:
    frames: list[np.ndarray] = []
    speaking = False
    silence = 0.0
    loud = 0
    started = time.time()

    with sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="float32",
                        blocksize=BLOCK, device=device) as stream:
        while not STATE.stop.is_set():
            if not STATE.listening.is_set():
                time.sleep(0.1)
                continue
            block, _ = stream.read(BLOCK)
            mono = block[:, 0].copy()
            rms = float(np.sqrt(np.mean(mono ** 2)))

            loud = loud + 1 if rms > threshold else 0

            if not speaking:
                if loud >= 2:
                    speaking = True
                    frames = [mono]
                    started = time.time()
                elif start_timeout is not None and time.time() - started > start_timeout:
                    return None
                continue

            frames.append(mono)
            if rms < threshold * 0.7:
                silence += BLOCK / SAMPLE_RATE
            else:
                silence = 0.0

            if silence > SILENCE_STOP or time.time() - started > MAX_UTTERANCE:
                break

    audio = np.concatenate(frames) if frames else np.array([], dtype=np.float32)
    if audio.size < SAMPLE_RATE * 0.3:
        return None
    return audio


def save_wav(audio: np.ndarray, path: Path) -> None:
    pcm = (np.clip(audio, -1.0, 1.0) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(SAMPLE_RATE)
        handle.writeframes(pcm.tobytes())


def transcribe(wav_path: Path) -> str:
    command = [hex_bin(), "transcribe", str(wav_path), "--model", STT_MODEL, "--json"]
    if STT_LANGUAGE and STT_LANGUAGE != "auto":
        command += ["--language", STT_LANGUAGE]
    try:
        result = subprocess.run(command, capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=180)
    except Exception as exc:  # noqa: BLE001
        log(f"STT: {exc}")
        return ""
    if result.returncode != 0:
        log(f"STT: {result.stderr.strip()[:300]}")
        return ""
    try:
        return (json.loads(result.stdout).get("text") or "").strip()
    except json.JSONDecodeError:
        return ""


def listen_once(timeout: float = 10.0) -> str:
    """Записати одну фразу без wake word (для підтверджень)."""
    device = find_device()
    threshold = calibrate(device)
    audio = record_utterance(device, threshold, start_timeout=timeout)
    if audio is None:
        return ""
    wav_path = Path(tempfile.gettempdir()) / f"jarvis_in_{uuid.uuid4().hex}.wav"
    save_wav(audio, wav_path)
    try:
        return transcribe(wav_path)
    finally:
        wav_path.unlink(missing_ok=True)


# --------------------------------------------------------------------------- #
# Wake word
# --------------------------------------------------------------------------- #

class WakeWord:
    def __init__(self) -> None:
        import openwakeword.utils as utils
        from openwakeword.model import Model

        try:
            utils.download_models(model_names=["hey_jarvis_v0.1"])
        except Exception as exc:  # noqa: BLE001
            log(f"Модель wake word не завантажилась: {exc}")
        self.model = Model(wakeword_models=["hey_jarvis_v0.1"], inference_framework="onnx")

    def wait(self, device: int | None) -> bool:
        hits = 0
        with sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="int16",
                            blocksize=WAKE_BLOCK, device=device) as stream:
            while not STATE.stop.is_set():
                if not STATE.listening.is_set():
                    time.sleep(0.1)
                    continue
                block, _ = stream.read(WAKE_BLOCK)
                score = max(float(v) for v in self.model.predict(block[:, 0]).values())
                if score >= WAKE_THRESHOLD:
                    hits += 1
                    if hits >= WAKE_SENSITIVITY:
                        self.model.reset()
                        return True
                else:
                    hits = 0
        return False


def beep() -> None:
    try:
        import winsound

        winsound.Beep(880, 90)
    except Exception:  # noqa: BLE001
        pass


# --------------------------------------------------------------------------- #
# Мозок
# --------------------------------------------------------------------------- #

class Brain:
    def __init__(self) -> None:
        from google import genai
        from google.genai import types

        if not GEMINI_API_KEY:
            raise SystemExit("Немає GEMINI_API_KEY — створіть файл .env (див. .env.example).")
        self.client = genai.Client(api_key=GEMINI_API_KEY)
        self._types = types
        self._new_chat()

    def _new_chat(self) -> None:
        self.chat = self.client.chats.create(
            model=GEMINI_MODEL,
            config=self._types.GenerateContentConfig(
                tools=TOOLS,
                system_instruction=SYSTEM_PROMPT,
                temperature=0.6,
            ),
        )

    def ask(self, text: str) -> str:
        try:
            return (self.chat.send_message(text).text or "").strip()
        except Exception as exc:  # noqa: BLE001
            log(f"Gemini: {exc}")
            try:
                self._new_chat()
                return (self.chat.send_message(text).text or "").strip()
            except Exception as exc2:  # noqa: BLE001
                return f"Не вдалося звернутися до мозку: {exc2}"


# --------------------------------------------------------------------------- #
# Основний цикл
# --------------------------------------------------------------------------- #

def process(brain: Brain, text: str, tts: bool) -> None:
    if not text:
        return
    log(f"Ви: {text}")
    STATE.status = "думаю"
    answer = brain.ask(text)
    log(f"Джарвіс: {answer}")
    STATE.status = "говорю"
    speak(answer, tts)
    STATE.status = "слухаю"


def run_voice(brain: Brain, tts: bool) -> None:
    device = find_device()
    if device is None:
        log("Мікрофон не знайдено — використовую системний")
    threshold = calibrate(device)
    wake = WakeWord() if WAKE_ENABLED else None

    log("Готово. " + ("Скажіть «Джарвісе»." if wake else "Говоріть."))
    STATE.status = "чекаю wake word" if wake else "слухаю"

    follow_up_until = 0.0
    while not STATE.stop.is_set():
        if not STATE.listening.is_set():
            time.sleep(0.1)
            continue

        if wake and time.time() > follow_up_until:
            STATE.status = "чекаю wake word"
            if not wake.wait(device):
                break
            beep()
            STATE.status = "слухаю"

        STATE.status = "слухаю"
        timeout = None if wake is None else max(1.0, FOLLOW_UP)
        audio = record_utterance(device, threshold, start_timeout=timeout)
        if audio is None:
            continue

        wav_path = Path(tempfile.gettempdir()) / f"jarvis_in_{uuid.uuid4().hex}.wav"
        save_wav(audio, wav_path)
        text = transcribe(wav_path)
        wav_path.unlink(missing_ok=True)
        if not text:
            log("Нічого не розпізнав")
            continue

        process(brain, text, tts)
        follow_up_until = time.time() + FOLLOW_UP


# --------------------------------------------------------------------------- #
# Трей і автозапуск
# --------------------------------------------------------------------------- #

def tray_image():
    from PIL import Image, ImageDraw

    size = 64
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.ellipse((4, 4, size - 4, size - 4), fill=(16, 22, 34, 255), outline=(90, 200, 255, 255), width=3)
    draw.ellipse((24, 24, size - 24, size - 24), fill=(90, 200, 255, 255))
    return image


def run_tray(brain: Brain, tts: bool) -> None:
    import pystray

    def toggle(icon, item) -> None:
        if STATE.listening.is_set():
            STATE.listening.clear()
            STATE.status = "пауза"
        else:
            STATE.listening.set()
            STATE.status = "слухаю"
        icon.update_menu()

    def quit_app(icon, item) -> None:
        STATE.stop.set()
        icon.stop()

    def open_log(icon, item) -> None:
        subprocess.Popen(["notepad.exe", str(LOG_PATH)])

    menu = pystray.Menu(
        pystray.MenuItem(lambda item: f"Статус: {STATE.status}", None, enabled=False),
        pystray.MenuItem("Слухати", toggle, checked=lambda item: STATE.listening.is_set()),
        pystray.MenuItem("Лог", open_log),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Вихід", quit_app),
    )
    icon = pystray.Icon("jarvis", tray_image(), "Джарвіс", menu)

    def worker() -> None:
        try:
            run_voice(brain, tts)
        except Exception as exc:  # noqa: BLE001
            log(f"Помилка голосового циклу: {exc}")
            STATE.status = "помилка"

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    icon.run()
    STATE.stop.set()


AUTOSTART_DIR = Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
AUTOSTART_LNK = AUTOSTART_DIR / "Jarvis.lnk"


def install_autostart() -> None:
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    exe = pythonw if pythonw.exists() else Path(sys.executable)
    script = (
        "$s = (New-Object -ComObject WScript.Shell).CreateShortcut('%s');"
        "$s.TargetPath = '%s';"
        "$s.Arguments = '\"%s\" --tray';"
        "$s.WorkingDirectory = '%s';"
        "$s.IconLocation = '%s,0';"
        "$s.Save()"
    ) % (AUTOSTART_LNK, exe, BASE_DIR / "jarvis.py", BASE_DIR, exe)
    _ps(script)
    log(f"Автозапуск: {AUTOSTART_LNK}")


def remove_autostart() -> None:
    AUTOSTART_LNK.unlink(missing_ok=True)
    log("Автозапуск вимкнено")


def setup() -> None:
    log("Перевіряю wake word...")
    import openwakeword.utils as utils

    utils.download_models(model_names=["hey_jarvis_v0.1"])
    log("Перевіряю офлайн-голоси...")
    for lang in PIPER_VOICES:
        if ensure_piper_voice(lang):
            log(f"{lang}: ok")
    log("Готово.")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

    parser = argparse.ArgumentParser()
    parser.add_argument("--text", help="одна команда текстом, без мікрофона")
    parser.add_argument("--stt-test", help="розпізнати аудіофайл і вийти")
    parser.add_argument("--devices", action="store_true", help="список пристроїв вводу")
    parser.add_argument("--no-tts", action="store_true", help="не озвучувати відповіді")
    parser.add_argument("--tray", action="store_true", help="працювати в треї")
    parser.add_argument("--setup", action="store_true", help="докачати моделі")
    parser.add_argument("--install-autostart", action="store_true")
    parser.add_argument("--uninstall-autostart", action="store_true")
    args = parser.parse_args()

    if args.devices:
        for index, device in enumerate(sd.query_devices()):
            if device["max_input_channels"] > 0:
                print(index, device["name"])
        return

    if args.stt_test:
        print(transcribe(Path(args.stt_test)))
        return

    if args.setup:
        setup()
        return

    if args.install_autostart:
        install_autostart()
        return

    if args.uninstall_autostart:
        remove_autostart()
        return

    brain = Brain()
    if args.text:
        answer = brain.ask(args.text)
        log(f"Джарвіс: {answer}")
        speak(answer, not args.no_tts)
        return

    try:
        if args.tray:
            run_tray(brain, not args.no_tts)
        else:
            run_voice(brain, not args.no_tts)
    except KeyboardInterrupt:
        log("Бувай!")
    finally:
        STATE.stop.set()


if __name__ == "__main__":
    main()
