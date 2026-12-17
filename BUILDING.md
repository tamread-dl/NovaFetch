# Building NovaFetch

NovaFetch is Python + PySide6, packaged with PyInstaller as a
one-folder bundle. **PyInstaller cannot cross-compile**: the
Windows `.exe` must be built on Windows (locally or in CI). The
same spec builds a Linux bundle on Linux, which is how the bundle
is smoke-tested during development.

## Get a Windows build without building locally (recommended)

The repo ships a GitHub Actions workflow
(`.github/workflows/build-windows.yml`) that runs the tests, builds
the bundle on a `windows-latest` runner, smoke-tests it, and
produces the installer + portable zip:

1. Push this repo to GitHub.
2. Either push a tag (`git tag v1.0.0 && git push origin v1.0.0`)
   — the workflow publishes a GitHub Release with
   `NovaFetch-1.0.0-setup.exe` and `NovaFetch-1.0.0-portable.zip`
   attached — or open **Actions → Build Windows → Run workflow**
   and download the artifacts from the finished run.

## Build on Windows locally

Requirements: Python 3.12+ (python.org, tick *Add python.exe to
PATH*), and Inno Setup 6 only if you want the installer.

```powershell
build-windows.bat
```

That creates `.venv`, installs `novafetch[full]` + PyInstaller +
Pillow, generates icons, builds `dist\NovaFetch\`, and copies the
browser extension next to the executables. Then optionally:

```powershell
.venv\Scripts\python scripts\smoke_bundle.py dist\NovaFetch
.venv\Scripts\python scripts\make_portable.py
& "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" packaging\installer.iss
```

Outputs: `dist\NovaFetch\` (bundle),
`dist-release\NovaFetch-1.0.0-portable.zip`,
`dist-release\NovaFetch-1.0.0-setup.exe`.

## Build on Linux

```bash
./build-linux.sh
.venv/bin/python scripts/smoke_bundle.py dist/NovaFetch
```

The GUI needs the usual Qt system libraries at runtime
(libEGL/libGL, fontconfig, xcb/wayland plugins ship in the bundle).

## Bundle layout

```
NovaFetch/
├── NovaFetch.exe       windowed GUI (single-instance)
├── novafetch-cli.exe   console CLI (download/list/scheduler/…)
├── novafetch-host.exe  browser native-messaging host (stdio)
├── extension/          load this folder unpacked in the browser
└── _internal/          shared Python/Qt payload
```

One-folder (not one-file) on purpose: faster Qt startup, a stable
on-disk path for the native-messaging host, and far fewer antivirus
false positives than self-extracting one-file binaries. The
CLI/host executables exclude PySide6 — Qt loads only for the GUI.

## Code signing / SmartScreen

Release builds are **unsigned** unless you sign them, so Windows
SmartScreen warns on first run (*More info → Run anyway*). To sign,
get an Authenticode certificate (OV/EV) and either uncomment the
`SignTool` lines in `packaging/installer.iss` (signs installer +
uninstaller) and sign the three executables before compiling the
installer, e.g.:

```powershell
signtool sign /fd SHA256 /a /t http://timestamp.digicert.com dist\NovaFetch\*.exe
```

EV certificates build SmartScreen reputation immediately; OV
certificates accumulate it over downloads.

## Versioning

`novafetch.__version__` is the single source of truth: pyproject,
the Windows VERSIONINFO resource, the portable zip name, and CI
all read it. The extension manifests and the installer's default
`MyAppVersion` carry copies (tests assert they match); CI passes
the version to Inno Setup explicitly.

---

## ملخص سريع بالعربي

- البرنامج بيتبني بـPyInstaller، ولازم البناء يحصل على ويندوز
  نفسه (مفيش بناء ويندوز من لينكس).
- أسهل طريقة: ارفع المشروع على GitHub واعمل tag زي `v1.0.0`،
  وGitHub Actions هيبني ملف التثبيت والنسخة المحمولة وينشرهم
  في Release جاهز للتنزيل. أو شغّل Workflow يدويًا من تبويب
  Actions ونزّل الملفات من الـArtifacts.
- أو ابنِ على جهازك: ثبّت Python 3.12+ وشغّل `build-windows.bat`،
  وبعدين Inno Setup 6 لو عايز ملف Setup.
- النسخة غير موقعة رقميًا، فويندوز هيطلع تحذير SmartScreen أول
  مرة: دوس "More info" وبعدين "Run anyway".
