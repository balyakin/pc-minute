# Contributing

Small, focused pull requests are welcome. So are bug reports with a clear reproduction.

## Local checks

```bash
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
python -m pyflakes analysis.py collector.py report.py app.py tests
```

On Linux the five real-filesystem tests in `TestSaveReportWindows` skip. They run on Windows and in CI. The [CI workflow](.github/workflows/ci.yml) tests on Ubuntu and Windows, then builds the portable Windows ZIP as a downloadable artifact.

## Ground rules

- Keep the recorder local and quiet. No telemetry, network calls, auto-start, background service, or saved history.
- Collect only the documented counters and normalized process names. No command lines, paths, user names, window titles, environment variables, or connections.
- The HTML report stays self-contained: no JavaScript, no external fonts, images, or links. Escape dynamic text once, when inserting it in `render_html()`.
- Keep the "Момент нажатия" semantics honest: it is a button-press timestamp, not a claim about the original cause of a stall. Same for the 2.5-second gap rule and the 60-second boundary.
- Test time-dependent behavior with fake snapshots, fake clocks, and a cancellation double that never sleeps. A real minute belongs to manual Windows acceptance, not the unit suite.
- UI labels and existing code comments stay in Russian; README and contributor docs are English. Keep new UI strings consistent with the translation table in the README.
- Update the README, screenshots, or notes when behavior changes.
