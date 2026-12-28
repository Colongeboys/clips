# Self-hosted runner setup

The daily job runs on your own computer, so YouTube sees your home IP
and does not block it. Keep the computer on at 10:00 (your time zone).

## 1. Install tools

Linux (Debian/Ubuntu):
```
sudo apt-get update
sudo apt-get install -y ffmpeg python3 python3-pip git
pip3 install -r requirements.txt
```
macOS:
```
brew install ffmpeg python git
pip3 install -r requirements.txt
```
Windows (PowerShell):
```
winget install Gyan.FFmpeg Python.Python.3.12 Git.Git
pip install -r requirements.txt
```

Check:
```
ffmpeg -version | head -1
python3 --version
yt-dlp --version
```

## 2. Register the runner

1. Open https://github.com/Colongeboys/clips/settings/actions/runners
2. Click "New self-hosted runner".
3. Pick your OS and architecture. GitHub shows exact commands.
4. Run them in a folder, for example ~/actions-runner:
   - Download and extract the runner.
   - Run ./config.sh --url https://github.com/Colongeboys/clips --token <TOKEN_FROM_PAGE>
   - Choose labels: keep the default (self-hosted, <os>, <arch>).
5. Start it:
   - ./run.sh  (test)
   - sudo ./svc.sh install && sudo ./svc.sh start  (run as a service, Linux/macOS)
   - On Windows: .\svc.cmd install then .\svc.cmd start

## 3. Make sure it stays online

The runner must be on at 10:00 UTC. Use the service mode so it
starts with the computer. Set the computer to not sleep.

## 4. Test

Go to Actions -> "Daily clips" -> "Run workflow".
Set count=3, max_videos=3, upload=1. Watch the run.
If it succeeds, the site shows 3 clips.

## Notes

- The workflow no longer installs ffmpeg (it uses yours).
- Cookies (YT_COOKIES) are not needed on a home IP.
- If the runner is offline at 10:00, the job waits and runs when it comes back.