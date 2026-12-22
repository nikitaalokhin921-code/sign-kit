<p align="center"><img src="signkit.png" width="110" alt="Sign Kit icon"></p>

<h1 align="center">Sign Kit</h1>

<p align="center">Sign and install <code>.ipa</code> files on your iPhone from Windows, over USB.</p>

---

Drop an IPA into the window, and Sign Kit signs it and installs it on the iPhone plugged into your PC. No Mac needed.

## Features

- **Drag and drop install.** Drop one or more `.ipa` files and they install on the connected iPhone, one at a time, with live progress and a log.
- **Three signing modes**
  - **Apple ID:** sign with a free Apple ID. Apps work for 7 days.
  - **Certificate:** import a `.p12` and a `.mobileprovision` from a paid developer account. Apps work until the certificate expires (up to a year).
  - **Don't sign:** install IPAs that are already signed for your phone.
- **My apps library.** Every app you sign is saved, so you can re-sign it in one click before it expires. It can also re-sign automatically.
- **Device info.** Shows the connected iPhone's model, iOS version and chip, which public jailbreaks support it, and whether TrollStore works.
- **Clear errors.** Common install failures (device not trusted, Developer Mode off, the free account's 3-app limit, and so on) are explained in plain words.
- **Fixes broken IPAs.** Repacks IPAs zipped without folder entries (for example with Windows' `Compress-Archive`), which iOS would otherwise refuse.

## Requirements

- Windows 10 or 11
- Python 3.9+
- An iPhone connected with USB. Unlock it and tap **Trust**. On iOS 16 and later, also turn on **Settings > Privacy & Security > Developer Mode**.
- Apple's iPhone drivers. Installing iTunes or Apple Devices from the Microsoft Store gives you these.

## Setup

```powershell
git clone https://github.com/nikitaalokhin921-code/sign-kit.git
cd sign-kit
pip install -r requirements.txt
powershell -ExecutionPolicy Bypass -File .\setup.ps1
```

`setup.ps1` downloads the two command-line tools Sign Kit uses into this folder:

| Tool | What it does |
| --- | --- |
| [go-ios](https://github.com/danielpaulus/go-ios) | Talks to the iPhone over USB: lists devices and installs apps |
| [plumesign](https://github.com/claration/Impactor) (Impactor CLI) | Signs IPAs with your Apple ID or a certificate |

## Run

```powershell
python ipa_installer.py
```

or double-click `install_ipa.bat`.

### Build a standalone app

```powershell
powershell -ExecutionPolicy Bypass -File .\build.ps1
```

This builds `Sign Kit.exe` with PyInstaller, installs it to `%LOCALAPPDATA%\Programs\Sign Kit`, and adds Desktop and Start menu shortcuts.

## Signing in with an Apple ID

Click **Sign in**. A console window opens where you type your Apple ID email, password and the 6-digit code. Your password goes to Apple through plumesign; Sign Kit never sees or stores it.

Free Apple ID limits (set by Apple):

- 3 sideloaded apps on the phone at once
- 10 new app IDs per week
- Apps stop opening after 7 days; re-sign them from **My apps**

## Where data is kept

`%APPDATA%\Sign Kit\` holds the imported certificate, the saved app library and settings. The Apple ID session is kept by plumesign in `%APPDATA%\PlumeImpactor`.

## Disclaimer

Only install apps you have the right to use. Sign Kit is not affiliated with Apple.
