# Джарвіс — голосовий асистент для Windows

Слухає мікрофон за wake word «Джарвісе», розуміє українську/російську/англійську,
відповідає голосом і виконує дії на комп'ютері.

```
мікрофон → wake word → VAD → Hex (STT, офлайн) → Gemini (мозок + інструменти)
        → голос: Edge TTS (онлайн) / Piper (офлайн) → динаміки
```

- **Розпізнавання** — локальне, через ваш Hex CLI (`hex transcribe`), нічого не йде в хмару.
- **Мозок** — Gemini: сам викликає потрібний інструмент.
- **Голос** — два движки: Edge TTS (красивіший, онлайн) і Piper (офлайн, локальний).
  За замовчуванням `auto`: Edge, а якщо інтернету немає — Piper.
- **Wake word** — `openWakeWord` (`hey_jarvis`), працює локально.
- **Трей** — іконка в системному треї, пауза/лог/вихід, автозапуск.

## Встановлення

```powershell
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
copy .env.example .env      # вставте ключ Gemini
.venv\Scripts\python.exe jarvis.py --setup   # докачати голоси і wake word
```

Що потрібно:

1. **Python 3.11+** (перевірено на 3.13).
2. **Hex** із встановленою моделлю (`parakeet_v3` або `whisper_large_v3_turbo`).
3. **Ключ Gemini** — https://aistudio.google.com/apikey

## Запуск

```powershell
run.bat                  # голосовий режим у консолі
run.bat --tray           # у треї, без консолі (так працює автозапуск)
```

Режими:

```powershell
.venv\Scripts\python.exe jarvis.py --devices             # список мікрофонів
.venv\Scripts\python.exe jarvis.py --text "котра година?"  # одна команда без мікрофона
.venv\Scripts\python.exe jarvis.py --stt-test file.wav   # перевірити розпізнавання
.venv\Scripts\python.exe jarvis.py --no-tts              # без озвучення
.venv\Scripts\python.exe jarvis.py --setup               # докачати моделі
```

Автозапуск:

```powershell
.venv\Scripts\python.exe jarvis.py --install-autostart    # додати в автозапуск
.venv\Scripts\python.exe jarvis.py --uninstall-autostart  # прибрати
```

Ярлик створюється в `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\Jarvis.lnk`
і запускає `pythonw.exe jarvis.py --tray` (без вікна консолі).

## Як користуватися

1. Скажіть **«Джарвісе»** — пролунає короткий сигнал.
2. Говоріть команду.
3. Після відповіді ще 8 секунд можна говорити без wake word (уточнення).
4. Пауза/вихід — через іконку в треї.

Приклади:

- «Джарвісе, яка сьогодні дата?»
- «Відкрий калькулятор» / «Відкрий YouTube»
- «Зроби гучніше» / «Вимкни звук»
- «Що в мене на екрані?» / «Прочитай, що тут написано»
- «Запиши нотатку: купити молоко»
- «Заблокуй екран»
- «Відкрий термінал і покажи список файлів» (перепитає підтвердження голосом)

## Інструменти

| Інструмент | Що робить |
|---|---|
| `open_app` | відкрити програму/сайт/папку за назвою (шукає і ярлики в «Пуск») |
| `open_url`, `search_web` | відкрити посилання, знайти в Google |
| `volume`, `media` | гучність, mute, play/pause/next/prev |
| `type_text` | надрукувати текст у активному вікні |
| `screenshot`, `look_at_screen` | скріншот; питання про екран через Gemini Vision |
| `close_app` | закрити програму (голосове підтвердження) |
| `run_command` | PowerShell-команда (голосове підтвердження) |
| `lock_screen`, `sleep_pc`, `shutdown_pc` | блокування/сон/вимкнення (підтвердження) |
| `get_time`, `get_date` | година/дата |
| `write_note` | нотатка у `notes/notes-РРРР-ММ-ДД.md` |

Підтвердження працює голосом: асистент питає «скажіть так або ні» і слухає 8 секунд.

## Налаштування (`.env`)

| Змінна | За замовчуванням | Опис |
|---|---|---|
| `GEMINI_API_KEY` | — | ключ Gemini (обов'язково) |
| `GEMINI_MODEL` | `gemini-3.5-flash` | модель-мозок |
| `STT_MODEL` | `parakeet_v3` | модель Hex для розпізнавання |
| `STT_LANGUAGE` | `auto` | `auto`, `uk`, `ru`, `en` |
| `MIC_DEVICE` | `fifine` | частина назви мікрофона; порожньо = системний |
| `SENSITIVITY` | `1.0` | чутливість VAD (2.0 — чутливіше) |
| `WAKE_WORD` | `on` | wake word увімкнено/вимкнено |
| `WAKE_THRESHOLD` | `0.55` | поріг спрацювання (нижче — чутливіше) |
| `FOLLOW_UP_SECONDS` | `8` | скільки слухати без wake word після відповіді |
| `TTS_ENGINE` | `auto` | `auto`, `edge` (онлайн), `piper` (офлайн) |
| `TTS_VOICE_UK/RU/EN` | Ostap/Dmitry/Ryan | голоси Edge TTS |

Голоси Piper і модель wake word зберігаються в `%LOCALAPPDATA%\jarvis\`
(не в папці проєкту — Piper ламається на кириличних шляхах).

## Як це працює всередині

- **Wake word:** `openWakeWord`, модель `hey_jarvis_v0.1`, 80-мс кадри, поріг 0.55,
  захист від випадкових спрацювань (5 кадрів поспіль).
- **VAD:** калібрування тиші 1 с; фраза починається після 200 мс голосу,
  закінчується після 1.1 с тиші; максимум 30 с.
- **STT:** `hex transcribe --model parakeet_v3 --json` — той самий офлайн-движок, що в Hex.
- **TTS:** речення синтезуються й відтворюються по одному, тому відповідь починається швидше.
- **Мозок:** Gemini з function calling; після помилки чат перестворюється автоматично.

## Що можна додати далі

- Перебивання: зупиняти озвучення, коли ви починаєте говорити.
- Локальний мозок (Ollama) замість Gemini.
- Довготривала пам'ять (SQLite з фактами про вас).
- Барge-in і черга фраз (зараз обробка послідовна).
- Окремий wake word українською (навчання власної моделі openWakeWord).

## Безпека

- `run_command`, `close_app`, `sleep_pc`, `shutdown_pc` питають підтвердження голосом.
- Ключ Gemini лежить у `.env` — не комітьте його (`.gitignore` налаштований).
- Мікрофон активний, поки запущений застосунок; у треї можна поставити на паузу.
