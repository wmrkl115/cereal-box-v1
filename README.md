# DeepSeek Cereal Box v1

A one-station Tkinter app that asks a Manager to split a request into parallel
worker jobs and then runs those workers through DeepSeek Harness.

This repository combines two distribution ideas:

1. **Option A — native one-file builds.** A GitHub Actions workflow builds
   portable executables for Windows, macOS, and Linux and attaches them to a
   GitHub Release. Users do not need Python installed.
2. **Option B — one-button download page.** `docs/index.html` is a tiny GitHub
   Pages page with one button. It detects the visitor's operating system and
   downloads the matching asset from the latest release.

Push a version tag and the whole release pipeline runs by itself.

## Features

- Manager plans work, workers run in parallel, results are collected per run.
- Parallel workers are configurable from 1 (serial) to 8.
- Confirm mode: the Manager restates the command before any worker starts, and
  you choose Confirm or Refine.
- Per-worker guard rails: timeout, tool actions, screenshots, searches, web
  fetches, and chart/spreadsheet builds.
- Total Budget Control: one run-wide limit in USD or CNY, or in tokens. All
  workers stop when the limit is reached.
- DeepSeek model selector, dark mode, usage/cost dashboard, and work summary.
- A portable runtime workspace is created at `~/CerealBox` on first launch so
  the packaged app always has a writable folder.

## Run from source

```bash
python3 -m pip install -r requirements.txt
./cereal-box
```

The app expects Python 3.10+ with Tkinter available.

## Build locally

```bash
python3 -m pip install pyinstaller
pyinstaller --noconfirm --clean cereal_box.spec
```

Output is under `dist/`. The workflow uses the same spec file.

## Push to GitHub

### 1. Create an empty repository

Create a new **public** repository on GitHub named `cereal-box-v1`. Do not add
a README, license, or `.gitignore` on the website; this folder already has
what it needs.

### 2. Push this folder

Replace `YOUR_GITHUB_USERNAME` with your GitHub username.

```bash
cd ~/Desktop/cereal-box-v1
git init
git config user.name "YOUR NAME"
git config user.email "YOUR_GITHUB_EMAIL"
git add .
git commit -m "Initial Cereal Box v1"
git branch -M main
git remote add origin https://github.com/YOUR_GITHUB_USERNAME/cereal-box-v1.git
git push -u origin main
```

The `git config` lines are required on a fresh machine; use the email associated
with your GitHub account. If you already added a placeholder remote, replace
that line with:

```bash
git remote set-url origin https://github.com/YOUR_GITHUB_USERNAME/cereal-box-v1.git
```

If you use SSH, use `git@github.com:YOUR_GITHUB_USERNAME/cereal-box-v1.git`
instead of the HTTPS URL.

### 3. Publish a release

Tag a version. This is the trigger that builds and publishes all three files.

```bash
git tag v1.0.0
git push origin v1.0.0
```

In the GitHub repository open **Actions → Build and release**. Wait for the
three build jobs and the release job to finish green. Then open **Releases**;
you should see:

- `DeepSeek-Cereal-Box-Windows.exe`
- `DeepSeek-Cereal-Box-macOS-Apple-Silicon.zip`
- `DeepSeek-Cereal-Box-macOS-Intel.zip`
- `DeepSeek-Cereal-Box-Linux-x86_64`

You can also test the build without creating a release by running the workflow
manually from the Actions tab. Manual runs upload downloadable Actions
artifacts but do not create a Release.

### 4. Turn on the one-button page

In GitHub open **Settings → Pages**:

- Source: **Deploy from a branch**
- Branch: **main**
- Folder: **/docs**
- Save

After a minute the page is at:

```text
https://YOUR_GITHUB_USERNAME.github.io/cereal-box-v1/
```

The page infers the repository from that URL, asks the GitHub API for the
latest release, detects the visitor's OS, and turns the button into
**Download for Windows**, **Download for macOS**, or **Download for Linux**.

If you use a custom domain or the inference does not work, set this near the
top of `docs/index.html`:

```js
const REPO_OVERRIDE = "YOUR_GITHUB_USERNAME/cereal-box-v1";
```

### 5. Test the downloads

Open the Pages URL in a browser and click the button. On the first release:

- **Windows:** SmartScreen may warn because the binary is unsigned. Choose
  More info → Run anyway.
- **macOS:** The build is unsigned. Right-click the `.app` and choose Open the
  first time.
- **Linux:** Run `chmod +x DeepSeek-Cereal-Box-Linux-x86_64` if needed, then
  launch it.

For signed builds later, add a Windows code-signing certificate and an Apple
Developer ID. The workflow itself does not need changes until then.

## How the guarded worker limits work

The GUI passes limits to `init.py`, which passes them to `pipeline.py`. The
runner cancels a worker turn when one is crossed. Defaults:

| Setting | Default |
| --- | --- |
| Parallel workers | 3 |
| Tool actions per worker | 60 |
| Images per worker | 3 |
| Web searches per worker | 8 |
| Web fetches per worker | 6 |
| Chart/spreadsheet build runs | 4 |
| Total Budget Control | 5 USD, or a token limit |
| Worker timeout | 600s |
| Hard agent maximum | 8 |

## Tests

```bash
python3 -m unittest discover -s tests -p 'test_*.py'
python3 tests/gui_smoke.py
```

## Notes

- API keys are stored locally by the app; nothing in this repository contains
  credentials.
- The frozen build copies runtime files into `~/CerealBox` on first launch.
  That folder is the workspace for `Manager/`, worker folders, and
  `work-results/`.
- The release pipeline builds separate Apple Silicon (`macos-latest`) and
  Intel (`macos-15-intel`) macOS artifacts.
