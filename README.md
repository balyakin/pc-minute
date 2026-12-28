# PcMinute

[![CI](https://github.com/balyakin/pc-minute/actions/workflows/ci.yml/badge.svg)](https://github.com/balyakin/pc-minute/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB.svg?logo=python&logoColor=white)](https://www.python.org/downloads/release/python-3120/)
[![Windows 11 x64](https://img.shields.io/badge/platform-Windows%2011%20x64-0078D4.svg?logo=windows11&logoColor=white)](https://www.microsoft.com/windows/windows-11)
[![psutil 7.2.2](https://img.shields.io/badge/psutil-7.2.2-2E7D32.svg)](https://pypi.org/project/psutil/7.2.2/)
[![Windows build pending](https://img.shields.io/badge/Windows%20build-pending-orange.svg)](#status)

[![PcMinute showing a finished recording](docs/screenshot.png)](docs/screenshot.png)

PcMinute records one minute of CPU load, physical memory use, and the busiest program names on a Windows 11 PC. Hit start, do the thing that makes the machine stutter, press **Mark delay** when it does. Save one HTML file. Attach it to the ticket.

That is the whole product. No service, no agent sitting in the tray, no network call, no telemetry. The report opens offline in Edge or Firefox on some other machine.

The screenshot above is the real Tk window with the demo fixture loaded, captured under Xvfb on Linux. No Windows chrome was harmed, or included.

## Why this exists

By the time a ticket reaches IT, the spike is long gone. Task Manager is flat. The user says "it lags sometimes," and the next hour goes into chasing a bad minute that has already passed.

PcMinute catches that minute while it is happening. One minute of samples around the moment somebody felt the lag — enough to ask a sharper question ("CPU sat at 75% and `sync.exe` took a quarter of it; what was syncing?") and not enough to pretend it knows the root cause.

One thing deserves a blunt warning. The mark is the time the interface handled the click, not the instant the kernel froze or the first stalled frame appeared. If the machine locks up completely, the user presses the button after it comes back, and the report calls it what it is: «Момент нажатия», the press moment. A timestamp lining up with a CPU spike is a lead. It is not a verdict.

## What gets measured

Roughly once a second, a worker thread reads a snapshot and turns adjacent snapshots into one row:

- **Overall CPU load** for the interval, from `psutil.cpu_percent(interval=None)` called in that same worker thread. The very first reading is thrown away.
- **Occupied physical memory** at the right edge of the interval — the end of the snapshot, not an average, and not attributed to any program in the list.
- **Up to three program names** with the largest CPU-time gain over the interval. Instances with the same name are summed first. Names are normalized to a lowercase executable basename, with control and bidi formatting characters stripped; two unrelated `editor.exe` files from different folders become one entry. Blunt grouping, on purpose.
- **Two counters per row**: matched process instances (compared with the previous snapshot, zero-gain instances included) and unreadable instances from the snapshot closing the interval. That second number does not cover processes that were born or died between walks, and the report says so.

Shares are computed against interval length times the number of logical CPUs, capped at 100% per name, and rounded only for display. Reads happen sequentially, so per-program percentages are approximate and need not add up to the overall CPU number. That is expected, not a bug.

An interval longer than 2.5 seconds becomes a gap — `Пропуск`. The snapshot after the gap is the next baseline; nothing is interpolated. If the last clean interval crosses the 60-second mark, it keeps its real duration instead of being chopped to fit the minute.

What never gets read: command lines, full paths, user names, window titles, environment variables, network connections. No date, hostname, or timezone reaches the file either. Just relative time, counters, and normalized names from the top three.

## The report

<p align="center">
  <a href="docs/report.png"><img src="docs/report.png" alt="Offline HTML report from the demo fixture: summary, press moment, CPU peak, and interval table" width="820"></a>
</p>

One static UTF-8 file. No JavaScript, no external fonts, images, or links; styles live in a `<style>` block. The layout uses relative units, wraps long process names, gives the table its own horizontal scroll on narrow windows, and keeps every label when printed. Browser zoom at 200% hides nothing. The marked row is identified by the text «Момент нажатия», not by colour alone.

Order goes like this: summary first (duration, measured and skipped interval counts, press moment, CPU peak), then every interval in recording order, then notes explaining how to read the numbers. A press moment can land inside a gap; then the summary says «Для момента нажатия нет измерения» and still shows the gap boundaries. No mark? «Момент нажатия не отмечен», and the rest of the report stays useful. Every interval skipped? The peak section says «За время записи нет измеренных интервалов».

The demo fixture, marked at 1.500 s, resolves to the 1.000–2.000 s row: 75.0% overall CPU, 55.0% memory, `sync.exe` at 25.0%, `editor.exe` at 12.5%. The 2.000–5.000 s row is a gap. Decimal commas, Russian labels, and Cyrillic UI text are part of the first release; the people using it are Russian-speaking.

## Using it

The interface is in Russian. Here is the translation map you actually need.

### For the employee

1. Unzip the archive in full and run `PcMinute\PcMinute.exe`. Do not drag the EXE out on its own; it needs the rest of the folder.
2. Press «Начать запись» (Start recording). You can use Tab to move, Space or Enter to press. Minimize the window if you like — recording continues.
3. Do whatever usually slows the computer down. When you notice the stall, press «Отметить задержку» (Mark delay) once. If the PC freezes solid, press it as soon as the screen responds again.
4. Wait for the minute to end and look through the preview: summary, «Момент нажатия», «Пик общего CPU», every interval, notes. Text can be selected and copied.
5. Press «Сохранить HTML…» (Save HTML…), choose an existing folder, and attach the resulting `pc-minute.html` to your request. Saving twice is fine; the second copy lands in `pc-minute-2.html`. Existing files are never overwritten.
6. «Отменить запись» cancels right away. Closing the window mid-recording asks whether to cancel and close or keep going. An unsaved finished report also asks before it is discarded; the default answer is «Остаться» (Stay).

If organisation policy blocks unsigned EXEs or launching software from user folders, the app may not start at all. That is a pilot constraint, not a bug to work around. Attachment rules can also ban HTML; check them before promising a report in a ticket.

### For the specialist

1. Open the attached `pc-minute*.html` in Edge or Firefox. Offline is fine. Everything — markup, styles, data — is in that one file.
2. Find «Момент нажатия» in the summary and note which interval it points to. The same row carries a text tag in the table.
3. Compare it with «Пик общего CPU»: the measured row with the highest overall CPU, earliest one on a tie. Both blocks list the interval, CPU, memory, top programs, matched count, and unreadable count.
4. Scan for «Пропуск» rows. A gap means two neighbouring snapshots were more than 2.5 seconds apart; it has no CPU or memory value and never wins the peak. Check «Пропущено при чтении» too — those are process instances the snapshot at the interval's end failed to read.
5. Keep the claims modest. These numbers show overall CPU time, occupied physical memory at interval ends, and coarse executable-name grouping. They cannot confirm a memory leak, disk wait, GPU load, network trouble, or the original cause of a stall. Per-program shares are approximate, memory belongs to the whole machine, and intervals shorter than the sampling step can blur together.

## Status

Straight answer: the sources and tests are here and green on Linux, while the Windows binary and real Windows acceptance have not happened yet.

- **Verified on Linux:** Ubuntu 24.04.5, kernel 6.8.0-149-generic x86_64, CPython 3.12.3, Tk 8.6, psutil 7.2.2. Tests pass; details under [Tests](#tests). `python app.py` on Linux prints `Для записи нужна Windows 11 x64` to stderr and exits with code 2 before importing Tk.
- **Not built yet:** `PcMinute.exe`, `dist\PcMinute`, `PcMinute-win-x64.zip`. PyInstaller does not cross-compile from Linux, and shipping a hand-made empty ZIP would help nobody. The exact PowerShell commands are below.
- **CI is wired, not yet exercised:** `.github/workflows/ci.yml` runs lint and the tests on `ubuntu-latest` and `windows-latest`, then builds `PcMinute-win-x64.zip` on Windows and uploads it as a workflow artifact. The first push has not happened yet, so the top badge will stay grey until Actions actually runs it.
- **Waiting for a real Windows 11 x64 pass:** launching the extracted EXE without Python and without network, real Windows counters and process names, a clean 60-second recording (at least 45 clean intervals on the reference PC), NTFS saves in a Cyrillic-named folder, offline reading in Edge and Firefox, printing, 200% browser zoom, Windows 150% display scaling, and the `TestSaveReportWindows` suite. The acceptance run should also log the PC model, visible process count, gap count, overall CPU, and how often `pcminute.exe` itself made the top three.

## Requirements and running from source

The app itself targets Windows 11 x64 with 1–64 logical CPUs and CPython 3.12 x64 with Tk 8.6. Runtime dependency: `psutil==7.2.2`. Build dependency: `pyinstaller==6.22.3`. Both are pinned in `requirements.txt` and `requirements-build.txt`.

Pure code — `analysis.py`, `report.py`, and the `Session` / `worker` logic in `app.py` — does not need Windows, Tk, network, or a real minute of waiting. The tests feed fake snapshots, fake clocks, and an event double that never sleeps.

On Windows (PowerShell):

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-build.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe app.py
```

On Linux or macOS (only tests and pure modules are usable):

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m unittest discover -s tests -v
```

Importing the modules never opens a window or starts a recording. `python app.py` runs the platform check before importing Tk, so the refusal message works even on a box with no Tk at all.

## Building the portable ZIP

From the `pc-minute` folder on Windows x64, after the tests pass:

```powershell
.\.venv\Scripts\python.exe -m PyInstaller --clean --noconfirm --onedir --windowed --name PcMinute app.py
Copy-Item README.md dist\PcMinute\README.md -Force
Copy-Item LICENSE dist\PcMinute\LICENSE -Force
New-Item -ItemType Directory -Force -Path dist\PcMinute\docs | Out-Null
Copy-Item -Path docs\* -Destination dist\PcMinute\docs -Recurse -Force
Compress-Archive -Path dist\PcMinute -DestinationPath dist\PcMinute-win-x64.zip -Force
```

`--onedir` and `--windowed` are not optional. Neither is zipping the whole `dist\PcMinute` folder: the EXE needs the bundled Python, Tk, and psutil next to it. After building, extract the ZIP somewhere else and run `PcMinute\PcMinute.exe` with no Python installed and no network.

Want the control report without clicking through a minute of recording? Run this on Windows from the source folder. It creates a fresh file and leaves earlier copies alone:

```powershell
@'
import sys
from pathlib import Path
sys.path.insert(0, "tests")
from test_analysis import demo_rows
from report import presentation, render_html, save_report

view = presentation(demo_rows(), 1500)
print(save_report(Path.cwd(), render_html(view)))
'@ | .\.venv\Scripts\python.exe -
```

For the acceptance load test, open a separate PowerShell console and run this little furnace for about eight seconds. It is not part of the app:

```powershell
$loadTimer = [System.Diagnostics.Stopwatch]::StartNew()
while ($loadTimer.Elapsed.TotalSeconds -lt 8) { [void][Math]::Sqrt(42) }
```

## How saving behaves

The HTML is assembled in memory first and encoded as UTF-8 without a BOM. Then the bytes go into a temporary `.pc-minute-*.tmp` file inside the chosen folder, get flushed and `fsync`-ed, the file closes, and only then is it published with `os.rename`.

Windows `rename` refuses to overwrite an existing file, which is exactly the property this code leans on. Busy names fall through to `pc-minute-2.html`, `pc-minute-3.html`, and so on, with the choice decided by the rename result rather than a check-then-write race. Two copies of the app saving into the same folder at once both survive; existing reports keep their bytes.

An `fsync` or `rename` failure leaves no half-written final HTML. The temporary file is removed when the OS lets it go. If the OS refuses to delete it, or the process is killed mid-write, a `.pc-minute-*.tmp` file may remain in the folder — it is safe to delete, and the template is worth remembering during support. The folder path appears only in the app window after a successful save, never inside the report. On non-Windows systems `save_report()` refuses outright with «Сохранение поддерживается на Windows».

## Tests

```bash
python -m unittest discover -s tests -v
```

On Linux this gives **136 tests, OK, 5 skipped**. The five skipped tests live in `TestSaveReportWindows` and need real Windows file semantics; everything else runs without a display. Those cross-platform save tests use a `rename` double that raises `FileExistsError` on an existing target, so the collision loop, parallel writers, `fsync` failures, and temp-file cleanup are still exercised here. The `windows-latest` CI job runs the real five.

Coverage is deliberately grumpy about edge cases: the demo fixture with its reused PID and 3-second gap, 2500 vs 2501 ms intervals, sessions ending at 60.3 s or clipped at 60.0 s, cancelled reads and dead workers, bad counters, missing CPU count, zero mark and 60 000 ms mark, all-gap recordings, talkative names like `<img onerror=x>.exe` and `a&b.exe`, leaked paths/PIDs/birth times in HTML, and the window state machine with no display attached.

`python -m pyflakes analysis.py collector.py report.py app.py tests/*.py` is clean too (pyflakes was installed separately for that check).

The Tk window itself was walked through by hand under Xvfb: shortened three-second recording, keyboard-only start/mark/cancel, repeated Enter/Space failing to cancel a freshly started or freshly marked recording, focus landing on a neutral status instead of Cancel, read-only preview copy, save failure followed by a successful retry, both confirmation dialogs, close-while-recording, and completion racing with the close prompt. It was also checked at 144 DPI (Tk scaling 2.0) on 1280×720 and 911×512 screens, with Tab cycling only through visible controls. None of that substitutes for a pass on real Windows.

## Project layout

```text
analysis.py              Frame/Row types, interval maths, mark and peak lookup
collector.py             name normalization, psutil snapshot, timed record loop
report.py                presentation, text preview, HTML render, save_report
app.py                   worker wrapper, Session state machine, Tk window, main()
tests/
  test_analysis.py       fixture and interval/matching/mark/peak tests
  test_collector.py      fake psutil, name rules, record() and cancellation tests
  test_report.py         formatting, presentation, HTML parsing, save tests
  test_app.py            marks, timer, worker outcomes, Session, save attempt
docs/
  screenshot.png         PcMinute window with the demo report
  report.png             the same data rendered as the offline HTML report
.github/workflows/ci.yml Ubuntu + Windows tests, Windows ZIP artifact
requirements.txt         psutil==7.2.2
requirements-build.txt   -r requirements.txt + pyinstaller==6.22.3
.gitignore, .gitattributes, .editorconfig
CONTRIBUTING.md          local checks and ground rules
LICENSE                  MIT
README.md                you are here
```

## Contributing

Small, focused pull requests are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md) for the local checks and the few ground rules this recorder cares about.

## License

MIT. Copyright (c) 2026 Evgeny Balyakin. See [LICENSE](LICENSE).
