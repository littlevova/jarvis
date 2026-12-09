"""Jarvis — голосовий асистент для Windows.

Ланцюжок: мікрофон -> VAD -> Hex (STT, офлайн) -> Gemini (мозок + інструменти)
-> Edge TTS (голос) -> динаміки. Керує ПК через набір інструментів.

Запуск:
    .venv\\Scripts\\python.exe jarvis.py              # голосовий режим
    .venv\\Scripts\\python.exe jarvis.py --text "..."  # текстовий, без мікрофона
    .venv\\Scripts\\python.exe jarvis.py --devices     # список мікрофонів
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
import time
import uuid
import wave
import webbrowser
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
STT_MODEL = os.environ.get("STT_MODEL", "whisper_large_v3_turbo")
STT_LANGUAGE = os.environ.get("STT_LANGUAGE", "auto")
MIC_DEVICE = os.environ.get("MIC_DEVICE", "")  # частина назви пристрою
SENSITIVITY = float(os.environ.get("SENSITIVITY", "1.0"))  # більше = чутливіше

SAMPLE_RATE = 16000
BLOCK = 1600  # 100 мс
SILENCE_STOP = 1.1  # секунд тиші -> кінець фрази
MAX_UTTERANCE = 30.0

VOICES = {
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


def hex_bin() -> str:
    """Шлях до CLI Hex (на Windows це hex.com)."""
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
# Мова, TTS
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


async def _synth(text: str, voice: str, path: Path) -> None:
    import edge_tts

    await edge_tts.Communicate(text, voice).save(str(path))


def speak(text: str, enabled: bool = True) -> None:
    if not enabled or not text.strip():
        return
    try:
        import pygame
    except ImportError:
        print("[tts] pygame не встановлено")
        return

    voice = VOICES[detect_lang(text)]
    if not pygame.mixer.get_init():
        pygame.mixer.init()
    for sentence in split_sentences(text):
        tmp = Path(tempfile.gettempdir()) / f"jarvis_tts_{uuid.uuid4().hex}.mp3"
        try:
            asyncio.run(_synth(sentence, voice, tmp))
            pygame.mixer.music.load(str(tmp))
            pygame.mixer.music.set_volume(0.9)
            pygame.mixer.music.play()
            while pygame.mixer.music.get_busy():
                time.sleep(0.05)
            pygame.mixer.music.unload()
        except Exception as exc:  # noqa: BLE001
            print(f"[tts] {exc}")
            return
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    time.sleep(0.15)


# --------------------------------------------------------------------------- #
# Інструменти ПК
# --------------------------------------------------------------------------- #

ALIASES = {
    "браузер": "msedge",
    "browser": "msedge",
    "chrome": "chrome",
    "хром": "chrome",
    "edge": "msedge",
    "блокнот": "notepad",
    "нотатник": "notepad",
    "notepad": "notepad",
    "калькулятор": "calc",
    "calculator": "calc",
    "проводник": "explorer",
    "explorer": "explorer",
    "термінал": "wt",
    "terminal": "wt",
    "консоль": "cmd",
    "cmd": "cmd",
    "диспетчер задач": "taskmgr",
    "task manager": "taskmgr",
    "налаштування": "ms-settings:",
    "settings": "ms-settings:",
    "панель керування": "control",
    "spotify": "spotify",
    "discord": "discord",
    "telegram": "telegram",
    "steam": "steam",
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
    answer = input(f"[джарвіс] {prompt} [y/N] ").strip().lower()
    return answer in {"y", "yes", "т", "так", "д"}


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
    try:
        result = _ps(f"Start-Process '{target}' -ErrorAction Stop")
        if result.returncode == 0:
            return f"Відкрив {name}."
    except Exception:  # noqa: BLE001
        pass
    # пошук ярлика в меню «Пуск»
    script = (
        "$m = Get-ChildItem \"$env:APPDATA\\Microsoft\\Windows\\Start Menu\\Programs\","
        "\"$env:ProgramData\\Microsoft\\Windows\\Start Menu\\Programs\" -Recurse -Filter *.lnk "
        f"| Where-Object {{ $_.BaseName -like '*{name}*' }} | Select-Object -First 1;"
        "if ($m) { Start-Process $m.FullName; 'ok' } else { 'no' }"
    )
    result = _ps(script)
    if "ok" in (result.stdout or ""):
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
    subprocess.run(["powershell", "-NoProfile", "-Command",
                    "$input | Set-Clipboard"], input=text, text=True,
                   encoding="utf-8", capture_output=True)
    time.sleep(0.2)
    ctypes.windll.user32.keybd_event(0x11, 0, 0, 0)   # Ctrl down
    ctypes.windll.user32.keybd_event(0x56, 0, 0, 0)   # V down
    ctypes.windll.user32.keybd_event(0x56, 0, 2, 0)   # V up
    ctypes.windll.user32.keybd_event(0x11, 0, 2, 0)   # Ctrl up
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
    if not confirm(f"Закрити «{name}»?"):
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
    if not confirm("Перевести ПК в сон?"):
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
    if not confirm(f"Виконати команду: {command}"):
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
# STT через Hex
# --------------------------------------------------------------------------- #

def transcribe(wav_path: Path) -> str:
    command = [hex_bin(), "transcribe", str(wav_path), "--model", STT_MODEL, "--json"]
    if STT_LANGUAGE and STT_LANGUAGE != "auto":
        command += ["--language", STT_LANGUAGE]
    result = subprocess.run(command, capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=180)
    if result.returncode != 0:
        print(f"[stt] {result.stderr.strip()[:300]}")
        return ""
    try:
        return (json.loads(result.stdout).get("text") or "").strip()
    except json.JSONDecodeError:
        return ""


# --------------------------------------------------------------------------- #
# Мікрофон і VAD
# --------------------------------------------------------------------------- #

def pick_device() -> int | None:
    if not MIC_DEVICE:
        return None
    for index, device in enumerate(sd.query_devices()):
        if device["max_input_channels"] > 0 and MIC_DEVICE.lower() in device["name"].lower():
            return index
    return None


def record_utterance(device: int | None, threshold: float) -> np.ndarray | None:
    frames: list[np.ndarray] = []
    speaking = False
    silence = 0.0
    loud = 0
    started = time.time()

    with sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="float32",
                        blocksize=BLOCK, device=device) as stream:
        while True:
            block, _ = stream.read(BLOCK)
            mono = block[:, 0].copy()
            rms = float(np.sqrt(np.mean(mono ** 2)))

            if rms > threshold:
                loud += 1
            else:
                loud = 0

            if not speaking:
                if loud >= 2:  # 200 мс голосу — початок фрази
                    speaking = True
                    frames = [mono]
                    started = time.time()
                continue

            frames.append(mono)
            if rms < threshold * 0.7:
                silence += BLOCK / SAMPLE_RATE
            else:
                silence = 0.0

            if silence > SILENCE_STOP:
                break
            if time.time() - started > MAX_UTTERANCE:
                break

    audio = np.concatenate(frames) if frames else np.array([], dtype=np.float32)
    if audio.size < SAMPLE_RATE * 0.3:
        return None
    return audio


def save_wav(audio: np.ndarray, path: Path) -> None:
    pcm = np.clip(audio, -1.0, 1.0)
    pcm = (pcm * 32767).astype("<i2")
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(SAMPLE_RATE)
        handle.writeframes(pcm.tobytes())


def calibrate(device: int | None) -> float:
    print("Калібрую тишу (1 с), не говоріть...")
    with sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="float32",
                        blocksize=BLOCK, device=device) as stream:
        levels = []
        for _ in range(10):
            block, _ = stream.read(BLOCK)
            levels.append(float(np.sqrt(np.mean(block[:, 0] ** 2))))
    noise = float(np.median(levels))
    threshold = max(noise * 2.5, 0.006) / max(SENSITIVITY, 0.1)
    print(f"Шум: {noise:.4f}, поріг: {threshold:.4f}")
    return threshold


# --------------------------------------------------------------------------- #
# Діалог
# --------------------------------------------------------------------------- #

class Brain:
    def __init__(self) -> None:
        from google import genai
        from google.genai import types

        if not GEMINI_API_KEY:
            raise SystemExit("Немає GEMINI_API_KEY — створіть файл .env (див. .env.example).")
        self.client = genai.Client(api_key=GEMINI_API_KEY)
        self._types = types
        self.chat = self.client.chats.create(
            model=GEMINI_MODEL,
            config=types.GenerateContentConfig(
                tools=TOOLS,
                system_instruction=SYSTEM_PROMPT,
                temperature=0.6,
            ),
        )

    def ask(self, text: str) -> str:
        try:
            reply = self.chat.send_message(text)
            return (reply.text or "").strip()
        except Exception as exc:  # noqa: BLE001
            return f"Помилка мозку: {exc}"


def run_voice(brain: Brain, tts: bool) -> None:
    device = pick_device()
    threshold = calibrate(device)
    print("\nГотово. Говоріть — я слухаю. Ctrl+C — вихід.\n")
    while True:
        audio = record_utterance(device, threshold)
        if audio is None:
            continue
        wav_path = Path(tempfile.gettempdir()) / "jarvis_in.wav"
        save_wav(audio, wav_path)
        text = transcribe(wav_path)
        if not text:
            print("[stt] нічого не розпізнав")
            continue
        print(f"Ви: {text}")
        answer = brain.ask(text)
        print(f"Джарвіс: {answer}\n")
        speak(answer, tts)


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
    args = parser.parse_args()

    if args.devices:
        for index, device in enumerate(sd.query_devices()):
            if device["max_input_channels"] > 0:
                print(index, device["name"])
        return

    if args.stt_test:
        print(transcribe(Path(args.stt_test)))
        return

    brain = Brain()
    if args.text:
        answer = brain.ask(args.text)
        print(f"Джарвіс: {answer}")
        speak(answer, not args.no_tts)
        return

    try:
        run_voice(brain, not args.no_tts)
    except KeyboardInterrupt:
        print("\nБувай!")


if __name__ == "__main__":
    main()
