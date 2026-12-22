"""Sign Kit: drop .ipa files in a window; they get signed with your Apple ID
and installed on the iPhone connected over USB. Uses go-ios (go-ios\\ios.exe)
and plumesign (plumesign\\plumesign.exe) - run setup.ps1 if they're missing.

Run:  python ipa_installer.py   (or build Sign Kit.exe with build.ps1)
"""
import base64
import json
import os
from datetime import datetime, timedelta, timezone
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote

APP_NAME = "Sign Kit"
FROZEN = getattr(sys, "frozen", False)
# Folder with go-ios\ and plumesign\: next to Sign Kit.exe, or next to this script.
HERE = os.path.dirname(sys.executable if FROZEN else os.path.abspath(__file__))
# Bundled files (the icon) live in PyInstaller's unpack folder when frozen.
RES = getattr(sys, "_MEIPASS", HERE)
PORT = 8766
UPLOAD_DIR = os.path.join(tempfile.gettempdir(), "signkit_uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)

NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def find_ios():
    for p in (os.path.join(HERE, "go-ios", "ios.exe"), os.path.join(HERE, "ios.exe")):
        if os.path.isfile(p):
            return p
    return shutil.which("ios") or shutil.which("ios.exe")


IOS = find_ios()

# plumesign (Impactor CLI, github.com/claration/Impactor) signs IPAs with the
# user's Apple ID. The user logs in once in its own console window; this app
# never sees the password. The session lives in %APPDATA%\PlumeImpactor.
PLUME = os.path.join(HERE, "plumesign", "plumesign.exe")
if not os.path.isfile(PLUME):
    PLUME = None
PLUME_ENV = {**os.environ, "RUST_LOG": "info"}
ANSI = re.compile(r"\x1b\[[0-9;]*m")

_account_cache = {"t": 0, "email": None}


def get_account():
    """Email of the Apple ID plumesign is signed in with, or None."""
    if not PLUME:
        return None
    if time.time() - _account_cache["t"] < 5:
        return _account_cache["email"]
    email = None
    try:
        p = subprocess.run([PLUME, "account", "list"], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=15,
                           env=PLUME_ENV, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
        for line in ANSI.sub("", p.stdout + p.stderr).splitlines():
            if "(selected)" in line:
                m = re.search(r"\S+@\S+", line)
                email = m.group(0) if m else "your Apple ID"
    except (subprocess.TimeoutExpired, OSError):
        pass
    _account_cache.update(t=time.time(), email=email)
    return email


def open_login_console():
    """Open a console window where the user signs in to their Apple ID."""
    # A .bat avoids Python's argument quoting, which cmd.exe misreads.
    bat = os.path.join(os.path.dirname(PLUME), "login.bat")
    subprocess.Popen(["cmd", "/c", bat], cwd=os.path.dirname(PLUME),
                     creationflags=subprocess.CREATE_NEW_CONSOLE)
    _account_cache["t"] = 0


def run_ios(*args, timeout=30):
    """Run go-ios, return (returncode, stdout, stderr)."""
    if not IOS:
        return 1, "", "go-ios not found. Run setup.ps1 first."
    try:
        p = subprocess.run([IOS, *args], capture_output=True, text=True,
                           encoding="utf-8", errors="replace",
                           timeout=timeout, creationflags=NO_WINDOW)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 1, "", "go-ios timed out"


def json_lines(text):
    out = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


# ---------------------------------------------------------------- jailbreaks
# Public jailbreaks as of Nov 2026: (name, lowest chip, highest chip,
# lowest iOS, highest iOS). Chip numbers are the A-series number (A12 -> 12).
# Sources: Dopamine and palera1n GitHub READMEs, plus the long-settled ranges
# of the older tools. Update this table when new jailbreaks come out.
JAILBREAKS = [
    ("Dopamine",  12, 17, "15.0", "17.3.1"),
    ("Dopamine",  12, 13, "15.0", "18.7.1"),
    ("Dopamine",  12, 13, "26.0", "26.0.1"),
    ("Dopamine",   8, 11, "15.0", "18.7.1"),
    ("palera1n (needs a Mac or Linux PC)", 8, 11, "15.0", "99"),
    ("checkra1n (needs a Mac or Linux PC)", 7, 11, "12.0", "14.8.1"),
    ("Taurine",    7, 14, "14.0", "14.8.1"),
    ("unc0ver",    7, 14, "11.0", "14.8"),
    ("Odyssey",    7, 13, "13.0", "13.7"),
    ("Chimera",    7, 12, "12.0", "12.5.7"),
    ("Electra",    7, 11, "11.0", "11.4.1"),
]


def ver(v):
    return tuple(int(x) for x in re.findall(r"\d+", str(v))[:3]) or (0,)


def chip_for(product_type):
    """iPhone6,x is A7, iPhone7,x is A8 ... iPhone18,x is A19."""
    m = re.fullmatch(r"iPhone(\d+),\d+", product_type or "")
    if m:
        return int(m.group(1)) + 1
    return {"iPod7,1": 8, "iPod9,1": 10}.get(product_type)


def jailbreaks_for(chip, ios):
    if not chip or not ios:
        return None  # unknown device: can't say
    v = ver(ios)
    names = []
    for name, lo_chip, hi_chip, lo, hi in JAILBREAKS:
        if lo_chip <= chip <= hi_chip and ver(lo) <= v <= ver(hi) and name not in names:
            names.append(name)
    return names


def trollstore_ok(ios, build):
    """TrollStore installs IPAs without signing, without jailbreaking."""
    v = ver(ios)
    return (ver("14.0") <= v <= ver("16.6.1")) or build == "20H18" or v == ver("17.0")


# ---------------------------------------------------------------- devices
_device_cache = {"t": 0, "data": None}
_device_lock = threading.Lock()


def get_devices():
    with _device_lock:
        if time.time() - _device_cache["t"] < 2.5 and _device_cache["data"] is not None:
            return _device_cache["data"]
        devices = []
        error = None
        rc, out, err = run_ios("list", timeout=10)
        udids = []
        for obj in json_lines(out):
            udids = obj.get("deviceList") or udids
        if rc != 0 and not udids:
            error = (err or out).strip().splitlines()[-1:] or ["go-ios failed"]
            error = error[0]
        for udid in udids:
            info = {"udid": udid, "name": "iPhone", "model": "", "ios": ""}
            rc, out, _ = run_ios("info", f"--udid={udid}", timeout=10)
            for obj in json_lines(out):
                if "ProductVersion" in obj:
                    info["name"] = obj.get("DeviceName", "iPhone")
                    info["model"] = obj.get("ProductType", "")
                    info["ios"] = obj.get("ProductVersion", "")
                    info["build"] = obj.get("BuildVersion", "")
            info["chip"] = chip_for(info["model"])
            info["jailbreaks"] = jailbreaks_for(info["chip"], info["ios"])
            info["trollstore"] = trollstore_ok(info["ios"], info.get("build", ""))
            devices.append(info)
        data = {"devices": devices, "error": error, "ios_found": bool(IOS)}
        _device_cache.update(t=time.time(), data=data)
        return data


# ---------------------------------------------------------------- IPA info
def read_ipa_info(path):
    info = {"name": None, "bundle_id": None, "version": None, "min_ios": None,
            "signed": None, "valid": False}
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            plist_name = next((n for n in names
                               if re.fullmatch(r"Payload/[^/]+\.app/Info\.plist", n)), None)
            if not plist_name:
                info["error"] = "Not a valid IPA (no Payload/*.app/Info.plist)"
                return info
            app_dir = plist_name[: -len("Info.plist")]
            pl = plistlib.loads(z.read(plist_name))
            info.update(
                valid=True,
                name=pl.get("CFBundleDisplayName") or pl.get("CFBundleName"),
                bundle_id=pl.get("CFBundleIdentifier"),
                version=pl.get("CFBundleShortVersionString") or pl.get("CFBundleVersion"),
                min_ios=pl.get("MinimumOSVersion"),
                signed=(app_dir + "_CodeSignature/CodeResources") in names,
                provisioned=(app_dir + "embedded.mobileprovision") in names,
            )
    except zipfile.BadZipFile:
        info["error"] = "Not a valid IPA (not a zip file)"
    except Exception as e:  # noqa: BLE001
        info["error"] = f"Could not read IPA: {e}"
    return info


# ---------------------------------------------------------------- jobs
JOBS = {}
JOBS_LOCK = threading.Lock()

FRIENDLY_ERRORS = [
    (r"ApplicationVerificationFailed|signature|0xe8008015|0xe8008016|0xe800801c",
     "The IPA isn't signed for this iPhone. Re-sign it with your Apple ID or "
     "developer certificate (for example with Sideloadly, AltStore or zsign) and try again."),
    (r"DeviceOSVersionTooLow|MinimumOSVersion",
     "This app needs a newer iOS version than the phone has."),
    (r"Developer ?Mode",
     "Turn on Developer Mode: Settings > Privacy & Security > Developer Mode, then restart."),
    (r"PasswordProtected|locked|0xe800000a",
     "Unlock the iPhone and try again."),
    (r"pair|Pairing|InvalidHostID|trust",
     "The phone doesn't trust this PC. Unplug, reconnect, unlock and tap Trust."),
    (r"no space|kAMDNoSpaceError|DiskFull",
     "Not enough free space on the iPhone."),
    (r"MismatchedApplicationIdentifierEntitlement",
     "An app with this bundle ID is already installed with a different signature. "
     "Delete it from the phone first."),
    (r"No account selected|login first",
     "Sign in with your Apple ID first (button at the top)."),
    (r"maximum number of apps|MaximumAppsReached|0xe8008021|three apps|3 apps",
     "A free Apple ID can only have 3 sideloaded apps on the phone at once. "
     "Delete one of them and try again."),
    (r"App ID.*limit|maximum App ID|10 App IDs|7 days",
     "A free Apple ID can only create 10 app IDs per week. Wait a few days, "
     "or reinstall an app you already installed before."),
    (r"Missing bundle ID|Failed to get bundle ID",
     "The phone couldn't read the app inside this IPA. It's probably packed wrong "
     "or incomplete. Rebuild it as Payload/<App>.app zipped, then signed."),
]


def normalize_ipa(path):
    """iOS' installer needs folder entries in the zip, and zips made with
    Windows' Compress-Archive have none. Repack in place if any are missing.
    Returns True if the file was rewritten."""
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        dirs = set()
        for n in names:
            parts = n.split("/")[:-1]
            for i in range(1, len(parts) + 1):
                dirs.add("/".join(parts[:i]) + "/")
        missing = dirs - names
        if not missing:
            return False
        tmp = path + ".repack"
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as out:
            for d in sorted(dirs):
                out.writestr(zipfile.ZipInfo(d), b"")
            for item in z.infolist():
                if item.filename in dirs:
                    continue
                out.writestr(item, z.read(item.filename))
    os.replace(tmp, path)
    return True


def friendly(text):
    for pat, msg in FRIENDLY_ERRORS:
        if re.search(pat, text, re.I):
            return msg
    return None


def job_log(job, line):
    with JOBS_LOCK:
        job["log"].append(line)


def run_install(job):
    job["state"] = "installing"
    try:
        if normalize_ipa(job["path"]):
            job_log(job, "Repacked IPA with folder entries (zip was made without them)")
        if job.get("sign") and not sign_ipa(job):
            return
        job_log(job, "Installing on the iPhone...")
        # go-ios reuses the given path as the staging path on the phone, so a
        # Windows path like C:\... breaks the install. Pass a bare file name and
        # run from the upload folder instead.
        args = [IOS, "install", f"--path={os.path.basename(job['path'])}"]
        if job.get("udid"):
            args.append(f"--udid={job['udid']}")
        p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, encoding="utf-8", errors="replace",
                             cwd=os.path.dirname(job["path"]),
                             creationflags=NO_WINDOW)
        raw = []
        for line in p.stdout:
            line = line.rstrip()
            if not line:
                continue
            raw.append(line)
            msg = line
            if line.startswith("{"):
                try:
                    obj = json.loads(line)
                    msg = obj.get("msg") or obj.get("err") or line
                    extra = {k: v for k, v in obj.items()
                             if k not in ("time", "level", "msg", "module")}
                    if extra:
                        msg += "  " + json.dumps(extra)
                    pct = obj.get("percentComplete", obj.get("PercentComplete"))
                    if isinstance(pct, (int, float)):
                        job["percent"] = min(100, int(pct))
                    if obj.get("status"):
                        msg = f"{obj['status']} ({pct}%)" if pct is not None else obj["status"]
                except ValueError:
                    pass
            job_log(job, msg)
        p.wait()
        text = "\n".join(raw)
        failed = p.returncode != 0 or re.search(r'"level":"(ERROR|FATAL)"', text)
        if failed:
            job["state"] = "failed"
            job["error"] = friendly(text) or "Install failed. See the log for details."
        else:
            job["state"] = "done"
            job["percent"] = 100
            if job.get("signed_ok"):
                add_to_library(job)
                left = days_left(job.get("expires"))
                job_log(job, "Installed and saved to My apps. "
                        + (f"It keeps working for about {int(left)} days; re-sign it "
                           "there before then." if left is not None else ""))
    except Exception as e:  # noqa: BLE001
        job["state"] = "failed"
        job["error"] = str(e)
    finally:
        for p in (job["path"], job.get("orig")):
            try:
                if p:
                    os.remove(p)
            except OSError:
                pass
        _device_cache["t"] = 0


def run_plume(job, args, timeout=600):
    """Run plumesign, log its output into the job, return (ok, text)."""
    p = subprocess.Popen([PLUME, *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
                         errors="replace", env=PLUME_ENV,
                         cwd=os.path.dirname(job["path"]), creationflags=NO_WINDOW)
    raw = []
    for line in p.stdout:
        line = ANSI.sub("", line).rstrip()
        if not line:
            continue
        raw.append(line)
        # "[2026-... INFO  plumesign::commands::sign] Saved signed package to: ..."
        job_log(job, re.sub(r"^\[[^\]]*\]\s*", "", line))
    p.wait(timeout=timeout)
    return p.returncode == 0, "\n".join(raw)


def fail(job, msg):
    job["state"] = "failed"
    job["error"] = msg
    return False


def sign_ipa(job):
    """Sign the IPA with the Apple ID or the imported certificate. plumesign
    only talks to Apple's servers here; go-ios does the USB install afterwards
    (plumesign's own USB lookup can't find devices on some Windows setups).
    Returns True on success and points job["path"] at the signed IPA; the
    unsigned original is kept at job["orig"] for the app library."""
    udid = job.get("udid")
    devs = get_devices()["devices"]
    dev = next((d for d in devs if d["udid"] == udid), devs[0] if devs else None)
    if not dev:
        return fail(job, "No iPhone connected.")
    job["udid"] = dev["udid"]
    signed = job["path"][:-4] + "-signed.ipa"

    if job["sign"] == "cert":
        c = cert_info()
        if not c:
            return fail(job, "Import a certificate first, or switch signing to Apple ID.")
        if c["expired"]:
            return fail(job, f"The imported certificate expired on {c['expires'][:10]}. "
                             "Import a new one or switch signing to Apple ID.")
        if not c["all_devices"] and dev["udid"] not in c["devices"]:
            return fail(job, "The certificate's provisioning profile doesn't include this iPhone "
                             f"(UDID {dev['udid']}). Its owner has to add that UDID, or sign "
                             "with your Apple ID instead.")
        job_log(job, f"Signing with certificate \"{c['name']}\"...")
        args = ["sign", "--package", os.path.basename(job["path"]),
                "--pem", CERT_PEM, "--provision", CERT_PROFILE, "-o", os.path.basename(signed)]
        if not c["wildcard"]:
            # The profile only allows one app ID, so the app has to use it.
            args += ["--custom-identifier", c["app_id"]]
            job_log(job, f"Profile is for {c['app_id']} only; using that app ID.")
        ok, text = run_plume(job, args)
        if not ok or not os.path.isfile(signed):
            return fail(job, friendly(text) or "Signing failed. See the log for details.")
        job["expires"] = c["expires"]
        return keep_original(job, signed)

    # The provisioning profile only covers phones registered on the account.
    job_log(job, "Registering this iPhone with your Apple ID...")
    ok, text = run_plume(job, ["account", "register-device",
                               "-u", dev["udid"], "-n", dev.get("name") or "iPhone"], 120)
    if not ok and "already exists" not in text:
        job["state"] = "failed"
        job["error"] = friendly(text) or "Couldn't register the iPhone with your Apple ID."
        return False

    job_log(job, "Signing with your Apple ID (this takes a minute)...")
    ok, text = run_plume(job, ["sign", "--package", os.path.basename(job["path"]),
                               "--apple-id", "-o", os.path.basename(signed)])
    if not ok or not os.path.isfile(signed):
        return fail(job, friendly(text) or "Signing failed. See the log for details.")
    job["expires"] = (datetime.now(timezone.utc) + timedelta(days=FREE_DAYS)).isoformat()
    return keep_original(job, signed)


def keep_original(job, signed):
    job["orig"] = job["path"]
    job["path"] = signed
    job["signed_ok"] = True
    return True


# ---------------------------------------------------------------- certificate + library
DATA_DIR = os.path.join(os.environ.get("APPDATA") or HERE, "Sign Kit")
CERT_DIR = os.path.join(DATA_DIR, "certificate")
CERT_PEM = os.path.join(CERT_DIR, "identity.pem")          # certificate + private key
CERT_PROFILE = os.path.join(CERT_DIR, "profile.mobileprovision")
CERT_JSON = os.path.join(CERT_DIR, "certificate.json")
LIB_DIR = os.path.join(DATA_DIR, "library")
LIB_JSON = os.path.join(DATA_DIR, "library.json")
SETTINGS_JSON = os.path.join(DATA_DIR, "settings.json")
FREE_DAYS = 7
DATA_LOCK = threading.Lock()
for _d in (CERT_DIR, LIB_DIR):
    os.makedirs(_d, exist_ok=True)


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1)
    os.replace(tmp, path)


def days_left(iso):
    try:
        return (datetime.fromisoformat(iso) - datetime.now(timezone.utc)).total_seconds() / 86400
    except (TypeError, ValueError):
        return None


def parse_profile(data):
    """A .mobileprovision is a signed plist; the plist sits in the middle as plain XML."""
    s, e = data.find(b"<?xml"), data.find(b"</plist>")
    if s < 0 or e < 0:
        raise ValueError("That isn't a .mobileprovision file.")
    pl = plistlib.loads(data[s:e + len(b"</plist>")])
    appid = pl.get("Entitlements", {}).get("application-identifier", "")
    bundle = appid.split(".", 1)[1] if "." in appid else appid
    exp = pl.get("ExpirationDate")
    if exp is not None and exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    return {
        "profile_name": pl.get("Name", ""),
        "team": pl.get("TeamName", ""),
        "team_id": (pl.get("TeamIdentifier") or [""])[0],
        "profile_expires": exp.isoformat() if exp else None,
        "devices": list(pl.get("ProvisionedDevices") or []),
        "all_devices": bool(pl.get("ProvisionsAllDevices")),
        "app_id": bundle,
        "wildcard": bundle == "*" or bundle.endswith(".*"),
        "dev_certs": [bytes(c) for c in pl.get("DeveloperCertificates") or []],
    }


def import_certificate(p12, password, profile):
    from cryptography.hazmat.primitives.serialization import (
        Encoding, NoEncryption, PrivateFormat, pkcs12)
    from cryptography.x509.oid import NameOID
    try:
        key, cert, _ = pkcs12.load_key_and_certificates(
            p12, password.encode() if password else None)
    except ValueError:
        raise ValueError("Wrong password for the .p12 file, or it isn't a .p12 file.")
    if key is None or cert is None:
        raise ValueError("The .p12 file has no certificate and private key in it.")
    prof = parse_profile(profile)
    if prof["dev_certs"] and cert.public_bytes(Encoding.DER) not in prof["dev_certs"]:
        raise ValueError("This provisioning profile wasn't made for this certificate. "
                         "Use the .mobileprovision that came with the .p12.")
    cn = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    cert_exp = cert.not_valid_after_utc.isoformat()
    exps = [x for x in (cert_exp, prof["profile_expires"]) if x]
    info = {k: v for k, v in prof.items() if k != "dev_certs"}
    info.update(name=cn[0].value if cn else "Certificate", cert_expires=cert_exp,
                expires=min(exps), imported=datetime.now(timezone.utc).isoformat())
    with DATA_LOCK:
        with open(CERT_PEM, "wb") as f:
            f.write(cert.public_bytes(Encoding.PEM) +
                    key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))
        with open(CERT_PROFILE, "wb") as f:
            f.write(profile)
        save_json(CERT_JSON, info)
    return cert_info()


def cert_info():
    info = load_json(CERT_JSON, None)
    if not info or not (os.path.isfile(CERT_PEM) and os.path.isfile(CERT_PROFILE)):
        return None
    left = days_left(info.get("expires"))
    info["days_left"] = left
    info["expired"] = left is not None and left <= 0
    return info


def remove_certificate():
    with DATA_LOCK:
        for p in (CERT_PEM, CERT_PROFILE, CERT_JSON):
            try:
                os.remove(p)
            except OSError:
                pass


def get_settings():
    s = {"sign_mode": "appleid", "auto_refresh": True}
    s.update(load_json(SETTINGS_JSON, {}))
    return s


def lib_name(bundle_id):
    return re.sub(r"[^A-Za-z0-9._-]", "_", bundle_id or "app") + ".ipa"


def add_to_library(job):
    """Remember an app Sign Kit signed, with a copy of the unsigned IPA, so it
    can be re-signed in one click before it expires."""
    info = job["info"]
    bid = info.get("bundle_id")
    if not bid or not job.get("orig"):
        return
    dest = os.path.join(LIB_DIR, lib_name(bid))
    if os.path.abspath(job["orig"]) != os.path.abspath(dest):
        shutil.copyfile(job["orig"], dest)
    with DATA_LOCK:
        lib = load_json(LIB_JSON, {})
        lib[bid] = {"bundle_id": bid, "name": info.get("name") or job["filename"],
                    "version": info.get("version"), "file": os.path.basename(dest),
                    "mode": job["sign"], "udid": job.get("udid"),
                    "installed": datetime.now(timezone.utc).isoformat(),
                    "expires": job.get("expires")}
        save_json(LIB_JSON, lib)


def library_list():
    lib = load_json(LIB_JSON, {})
    out = []
    for e in lib.values():
        e = dict(e)
        e["days_left"] = days_left(e.get("expires"))
        e["missing"] = not os.path.isfile(os.path.join(LIB_DIR, e.get("file", "")))
        out.append(e)
    out.sort(key=lambda e: e["days_left"] if e["days_left"] is not None else 1e9)
    return out


def library_remove(bid):
    with DATA_LOCK:
        lib = load_json(LIB_JSON, {})
        e = lib.pop(bid, None)
        save_json(LIB_JSON, lib)
    if e:
        try:
            os.remove(os.path.join(LIB_DIR, e["file"]))
        except OSError:
            pass


def new_job(path, filename, info, udid, sign):
    jid = uuid.uuid4().hex[:12]
    job = {"id": jid, "filename": filename, "path": path, "info": info, "udid": udid,
           "sign": sign, "state": "queued", "percent": 0, "log": [], "error": None}
    with JOBS_LOCK:
        JOBS[jid] = job
    INSTALL_QUEUE.append(job)
    QUEUE_EVENT.set()
    return job


def sign_mode(value):
    """Map the page's choice to a signing mode this setup can actually do."""
    if not PLUME:
        return None
    if value in ("1", "appleid"):
        return "appleid"
    if value == "cert":
        return "cert"
    return None


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, obj, ctype="application/json"):
        body = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            return self.send(200, PAGE.encode(), "text/html; charset=utf-8")
        if self.path == "/icon.png":
            try:
                with open(os.path.join(RES, "signkit.png"), "rb") as f:
                    return self.send(200, f.read(), "image/png")
            except OSError:
                return self.send(404, {"error": "no icon"})
        if self.path == "/api/devices":
            return self.send(200, get_devices())
        if self.path == "/api/account":
            return self.send(200, {"signer": bool(PLUME), "email": get_account()})
        if self.path == "/api/cert":
            return self.send(200, {"cert": public_cert(cert_info())})
        if self.path == "/api/library":
            return self.send(200, {"apps": library_list()})
        if self.path == "/api/settings":
            return self.send(200, get_settings())
        if self.path.startswith("/api/job/"):
            jid = self.path.rsplit("/", 1)[-1]
            job = JOBS.get(jid)
            if not job:
                return self.send(404, {"error": "no such job"})
            with JOBS_LOCK:
                return self.send(200, {k: v for k, v in job.items() if k != "path"})
        self.send(404, {"error": "not found"})

    def do_POST(self):
        # Only accept requests from our own page.
        origin = self.headers.get("Origin", "")
        if origin and origin not in (f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"):
            return self.send(403, {"error": "forbidden"})
        if self.path == "/api/login":
            if not PLUME:
                return self.send(400, {"error": "plumesign is missing"})
            open_login_console()
            return self.send(200, {"ok": True})
        if self.path == "/api/logout":
            if PLUME:
                subprocess.run([PLUME, "account", "logout"], capture_output=True, timeout=30,
                               env=PLUME_ENV, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
            _account_cache["t"] = 0
            return self.send(200, {"ok": True})
        if self.path == "/api/cert":
            body = self.read_json()
            try:
                c = import_certificate(base64.b64decode(body.get("p12", "")),
                                       body.get("password", ""),
                                       base64.b64decode(body.get("profile", "")))
            except ValueError as e:
                return self.send(400, {"error": str(e)})
            except Exception as e:  # noqa: BLE001
                return self.send(400, {"error": f"Couldn't import the certificate: {e}"})
            return self.send(200, {"cert": public_cert(c)})
        if self.path == "/api/cert/remove":
            remove_certificate()
            return self.send(200, {"ok": True})
        if self.path == "/api/settings":
            body = self.read_json()
            s = get_settings()
            if body.get("sign_mode") in ("appleid", "cert", "none"):
                s["sign_mode"] = body["sign_mode"]
            if isinstance(body.get("auto_refresh"), bool):
                s["auto_refresh"] = body["auto_refresh"]
            save_json(SETTINGS_JSON, s)
            return self.send(200, s)
        if self.path == "/api/library/refresh":
            body = self.read_json()
            lib = load_json(LIB_JSON, {})
            e = lib.get(body.get("bundle_id"))
            src = os.path.join(LIB_DIR, e["file"]) if e else None
            if not e or not os.path.isfile(src):
                return self.send(404, {"error": "That app's IPA is no longer saved. Drop it in again."})
            mode = e["mode"]
            if mode == "cert" and not cert_info():
                mode = "appleid"  # certificate was removed; fall back
            path = os.path.join(UPLOAD_DIR, uuid.uuid4().hex[:12] + ".ipa")
            shutil.copyfile(src, path)
            info = read_ipa_info(path)
            job = new_job(path, e["name"], info, body.get("udid") or e.get("udid"),
                          sign_mode(mode))
            return self.send(200, {"id": job["id"], "info": info})
        if self.path == "/api/library/remove":
            library_remove(self.read_json().get("bundle_id"))
            return self.send(200, {"ok": True})
        if self.path == "/api/upload":
            filename = unquote(self.headers.get("X-Filename", "app.ipa"))
            filename = os.path.basename(filename)
            if not filename.lower().endswith(".ipa"):
                return self.send(400, {"error": "Only .ipa files can be installed"})
            length = int(self.headers.get("Content-Length", 0))
            path = os.path.join(UPLOAD_DIR, f"{uuid.uuid4().hex[:12]}.ipa")
            remaining = length
            with open(path, "wb") as f:
                while remaining > 0:
                    chunk = self.rfile.read(min(1 << 20, remaining))
                    if not chunk:
                        break
                    f.write(chunk)
                    remaining -= len(chunk)
            info = read_ipa_info(path)
            if not info["valid"]:
                os.remove(path)
                return self.send(400, {"error": info.get("error", "Invalid IPA")})
            job = new_job(path, filename, info, self.headers.get("X-Udid") or None,
                          sign_mode(self.headers.get("X-Sign")))
            return self.send(200, {"id": job["id"], "info": info})
        self.send(404, {"error": "not found"})

    def read_json(self):
        length = int(self.headers.get("Content-Length", 0))
        if length > 50 * 1024 * 1024:
            return {}
        try:
            return json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return {}


def public_cert(c):
    """What the page needs to know about the certificate (no UDID list)."""
    if not c:
        return None
    return {k: c[k] for k in ("name", "team", "team_id", "profile_name", "expires",
                              "days_left", "expired", "all_devices", "app_id", "wildcard")} | {
        "device_count": len(c["devices"]), "devices": c["devices"]}


INSTALL_QUEUE = []
QUEUE_EVENT = threading.Event()


def queue_worker():
    # One install at a time; the phone's installer doesn't like parallel jobs.
    while True:
        QUEUE_EVENT.wait()
        while INSTALL_QUEUE:
            run_install(INSTALL_QUEUE.pop(0))
        QUEUE_EVENT.clear()


def open_window(url):
    edge_paths = [
        os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
    ]
    for edge in edge_paths:
        if os.path.isfile(edge):
            subprocess.Popen([edge, f"--app={url}", "--window-size=760,820"],
                             creationflags=NO_WINDOW)
            return
    webbrowser.open(url)


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>Sign Kit</title>
<link rel="icon" href="/icon.png">
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
:root{--bg:#111115;--card:#1b1b21;--card2:#22222a;--line:#2c2c36;--text:#ecebf3;--mute:#8e8ca3;
--a1:#8b4dff;--a2:#4f22e0;--accent:#7a45ff;--ok:#3ccf91;--bad:#ff6b7a;--warn:#f5b84c;--r:16px}
*{box-sizing:border-box}
[hidden]{display:none!important}
html,body{margin:0;background:var(--bg);color:var(--text);font:14px/1.45 "Segoe UI Variable Text","Segoe UI",system-ui,sans-serif}
body{min-height:100vh;background:radial-gradient(900px 380px at 0% -10%,rgba(139,77,255,.16),transparent 70%),var(--bg)}
header{display:flex;align-items:center;gap:16px;padding:18px 28px;border-bottom:1px solid var(--line);
position:sticky;top:0;z-index:5;background:rgba(17,17,21,.86);backdrop-filter:blur(14px)}
header img{width:46px;height:46px;filter:drop-shadow(0 6px 14px rgba(110,60,255,.45))}
.title b{display:block;font-size:22px;font-weight:700;letter-spacing:-.3px}
.title span{color:var(--mute);font-size:12.5px}
.chip{border:1px solid var(--line);background:var(--card);border-radius:999px;padding:5px 12px;font-size:12px;color:var(--mute)}
.status{margin-left:auto;display:flex;align-items:center;gap:8px}
.dot{width:9px;height:9px;border-radius:50%;background:var(--bad);flex:none}
.dot.on{background:var(--ok);box-shadow:0 0 10px var(--ok)}
.layout{display:grid;grid-template-columns:300px 1fr;gap:26px;padding:24px 28px 34px;max-width:1280px;margin:0 auto}
@media (max-width:820px){.layout{grid-template-columns:1fr}}
.col{display:flex;flex-direction:column;gap:22px;min-width:0}
.label{display:flex;justify-content:space-between;align-items:baseline;margin:0 4px 9px;
font-size:11px;letter-spacing:.14em;text-transform:uppercase;color:var(--mute);font-weight:600}
.label em{font-style:normal;letter-spacing:0;text-transform:none;font-size:12px;font-weight:400}
.card{background:var(--card);border:1px solid var(--line);border-radius:var(--r);padding:18px}
.card h2{margin:0 0 12px;font-size:18px;font-weight:650}
.muted{color:var(--mute);font-size:12.5px}
.btn{display:block;width:100%;background:var(--card2);color:var(--text);border:1px solid var(--line);border-radius:12px;
padding:11px 14px;font:inherit;font-weight:600;cursor:pointer;text-align:center;transition:.12s}
.btn:hover{border-color:#43435a;background:#272731}
.btn.primary{background:linear-gradient(135deg,var(--a1),var(--a2));border-color:transparent;color:#fff;
box-shadow:0 6px 18px rgba(90,40,230,.35)}
.btn.primary:hover{filter:brightness(1.08)}
.btn.danger{color:var(--bad)}
.stack{display:flex;flex-direction:column;gap:10px}
.who{display:flex;align-items:center;gap:12px;margin-bottom:14px}
.avatar{width:40px;height:40px;border-radius:12px;display:grid;place-items:center;font-weight:700;font-size:17px;
background:linear-gradient(135deg,var(--a1),var(--a2));flex:none}
.avatar.off{background:var(--card2);color:var(--mute)}
.who .mail{font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.toggle{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-top:14px;padding-top:14px;
border-top:1px solid var(--line);cursor:pointer}
.switch{position:relative;width:40px;height:23px;flex:none}
.switch input{opacity:0;width:0;height:0}
.switch i{position:absolute;inset:0;border-radius:99px;background:#34343f;transition:.15s}
.switch i:after{content:"";position:absolute;left:3px;top:3px;width:17px;height:17px;border-radius:50%;background:#fff;transition:.15s}
.switch input:checked+i{background:var(--accent)}
.switch input:checked+i:after{transform:translateX(17px)}
.menu{padding:6px}
.menu button{display:flex;justify-content:space-between;align-items:center;width:100%;background:none;border:0;color:var(--text);
font:inherit;font-weight:600;padding:12px 12px;border-radius:10px;cursor:pointer}
.menu button:hover{background:var(--card2)}
.menu button+button{border-top:1px solid var(--line)}
.menu kbd{font:12px "Segoe UI",sans-serif;color:var(--mute)}
.devices{display:flex;flex-direction:column;gap:10px}
.device{display:flex;align-items:center;gap:14px;padding:14px 16px;border-radius:13px;border:1px solid var(--line);
background:var(--card2);cursor:pointer;transition:.12s}
.device.sel{border-color:var(--accent);background:linear-gradient(135deg,rgba(139,77,255,.18),rgba(79,34,224,.10))}
.device .ph{width:30px;height:46px;border:2px solid #6b6a85;border-radius:8px;position:relative;flex:none}
.device.sel .ph{border-color:#b9a3ff}
.device .ph:after{content:"";position:absolute;left:50%;top:4px;width:8px;height:2px;border-radius:2px;background:currentColor;transform:translateX(-50%);opacity:.5}
.device .nm{font-weight:650}
.device .tag{margin-left:auto;font-size:12px;border-radius:99px;padding:4px 11px;background:rgba(255,255,255,.07);color:var(--mute)}
.device.sel .tag{background:var(--accent);color:#fff}
.empty{border:1px dashed var(--line);border-radius:13px;padding:22px;text-align:center;color:var(--mute)}
.jb{margin-top:12px;font-size:12.5px;color:var(--mute)}
#drop{border:2px dashed #3a3a4a;border-radius:14px;padding:34px 20px;text-align:center;cursor:pointer;transition:.15s;
background:repeating-linear-gradient(135deg,transparent 0 12px,rgba(255,255,255,.012) 12px 24px)}
#drop:hover,#drop.over{border-color:var(--accent);background:rgba(122,69,255,.08)}
#drop .big{font-size:17px;font-weight:650;margin-top:8px}
#drop svg{width:38px;height:38px;color:#a68bff}
.mode{margin-top:12px;font-size:12.5px;color:var(--mute);text-align:center}
.mode b{color:var(--text)}
.jobs{display:flex;flex-direction:column;gap:10px}
.job{background:var(--card2);border:1px solid var(--line);border-radius:13px;padding:13px 15px}
.job .top{display:flex;gap:10px;align-items:baseline}
.job .name{font-weight:650;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.job .meta{color:var(--mute);font-size:12px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.job .state{margin-left:auto;font-size:12px;font-weight:650;white-space:nowrap}
.state.done{color:var(--ok)}.state.failed{color:var(--bad)}.state.installing,.state.uploading{color:#a68bff}
.bar{height:5px;background:#15151a;border-radius:3px;margin-top:10px;overflow:hidden}
.bar>i{display:block;height:100%;width:0;background:linear-gradient(90deg,var(--a1),var(--a2));transition:width .2s}
.bar.indet>i{width:30%;animation:slide 1.1s infinite ease-in-out}
@keyframes slide{0%{margin-left:-30%}100%{margin-left:100%}}
.err{color:var(--bad);margin-top:8px}
.warn{color:var(--warn);font-size:12px;margin-top:6px}
.info{color:var(--mute);font-size:12px;margin-top:6px}
details{margin-top:8px}summary{color:var(--mute);cursor:pointer;font-size:12px}
pre{background:#0e0e12;border:1px solid var(--line);border-radius:8px;padding:8px;max-height:180px;overflow:auto;
font-size:11.5px;white-space:pre-wrap;word-break:break-all;margin:6px 0 0}
.field{display:flex;flex-direction:column;gap:5px;font-size:12.5px;color:var(--mute)}
.field input{background:#141419;border:1px solid var(--line);border-radius:10px;padding:9px 10px;color:var(--text);font:inherit;font-size:13px}
.field input::file-selector-button{background:var(--card2);color:var(--text);border:1px solid var(--line);border-radius:7px;padding:4px 9px;margin-right:8px;cursor:pointer}
.kv{display:flex;justify-content:space-between;gap:10px;padding:7px 0;border-bottom:1px solid var(--line);font-size:13px}
.kv span{color:var(--mute)}.kv b{font-weight:600;text-align:right;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.good{color:var(--ok)!important}.bad{color:var(--bad)!important}
.seg{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-bottom:14px}
.seg button{background:var(--card2);border:1px solid var(--line);border-radius:12px;padding:10px 8px;color:var(--text);
font:inherit;cursor:pointer;display:flex;flex-direction:column;gap:2px;transition:.12s}
.seg button span{font-size:11.5px;color:var(--mute)}
.seg button.on{border-color:var(--accent);background:linear-gradient(135deg,rgba(139,77,255,.22),rgba(79,34,224,.12))}
.seg button:disabled{opacity:.45;cursor:not-allowed}
.apps{display:flex;flex-direction:column;gap:8px}
.app{display:flex;align-items:center;gap:12px;padding:11px 13px;border-radius:12px;background:var(--card2);border:1px solid var(--line)}
.app .ic{width:36px;height:36px;border-radius:10px;display:grid;place-items:center;font-weight:700;flex:none;
background:linear-gradient(135deg,#3a2d6b,#22223a);color:#cbb8ff}
.app .t{min-width:0;flex:1}.app .t div{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.app .left{font-size:12px;font-weight:650;white-space:nowrap}
.app .act{display:flex;gap:6px}
.app .act button{background:none;border:1px solid var(--line);color:var(--text);border-radius:9px;padding:6px 10px;font:inherit;font-size:12.5px;cursor:pointer}
.app .act button:hover{border-color:var(--accent)}
.app .act button.x{color:var(--mute);padding:6px 9px}
.mini{display:flex;align-items:center;gap:6px;cursor:pointer;color:var(--mute)}
.tips{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.tip{background:var(--card2);border:1px solid var(--line);border-radius:12px;padding:12px 14px}
.tip b{display:block;font-size:20px;background:linear-gradient(135deg,#c3a8ff,#7a45ff);-webkit-background-clip:text;color:transparent}
.tip span{font-size:12px;color:var(--mute)}
</style></head><body>
<header>
 <img src="/icon.png" alt="">
 <div class="title"><b>Sign Kit</b><span>Sign &amp; install IPAs over USB</span></div>
 <span class="chip">v1.0</span>
 <div class="status chip"><span class="dot" id="hdrDot"></span><span id="hdrText">Looking for iPhone…</span></div>
</header>
<div class="layout">
 <div class="col">
  <section>
   <div class="label">Account</div>
   <div class="card" id="acctCard">
    <h2>Apple ID</h2>
    <div class="who"><div class="avatar off" id="avatar">?</div>
     <div style="min-width:0"><div class="mail" id="acctName">Not signed in</div>
     <div class="muted" id="acctSub">Sign in once to sign apps for your iPhone</div></div></div>
    <div class="stack">
     <button class="btn primary" id="loginBtn">Sign in</button>
     <button class="btn danger" id="logoutBtn" hidden>Sign out</button>
    </div>
    <p class="muted" id="noSigner" hidden>plumesign is missing, so apps can't be signed. Run setup.ps1.</p>
   </div>
  </section>
  <section>
   <div class="label">Certificate <em>longer than 7 days</em></div>
   <div class="card">
    <div id="certNone">
     <h2>No certificate</h2>
     <p class="muted" style="margin:-4px 0 14px">Import a .p12 + .mobileprovision from a paid Apple
      developer account. Apps then work until the certificate expires (up to a year).</p>
     <button class="btn" id="certShow">Import certificate</button>
     <form id="certForm" class="stack" hidden style="margin-top:12px">
      <label class="field"><span>Certificate (.p12)</span><input type="file" id="p12" accept=".p12,.pfx" required></label>
      <label class="field"><span>Password</span><input type="password" id="p12pw" placeholder="Leave empty if none" autocomplete="off"></label>
      <label class="field"><span>Provisioning profile (.mobileprovision)</span><input type="file" id="prov" accept=".mobileprovision" required></label>
      <div class="err" id="certErr" hidden></div>
      <button class="btn primary" type="submit" id="certImport">Import</button>
     </form>
    </div>
    <div id="certHave" hidden>
     <h2 id="certName"></h2>
     <div class="kv"><span>Team</span><b id="certTeam"></b></div>
     <div class="kv"><span>Valid until</span><b id="certExp"></b></div>
     <div class="kv"><span>This iPhone</span><b id="certDev"></b></div>
     <div class="kv"><span>Apps</span><b id="certApp"></b></div>
     <button class="btn danger" id="certRemove" style="margin-top:12px">Remove certificate</button>
    </div>
   </div>
  </section>
  <section>
   <div class="label">Tools</div>
   <div class="card menu">
    <button id="mPick">Choose IPA… <kbd>Ctrl+O</kbd></button>
    <button id="mRefresh">Refresh devices <kbd>Ctrl+R</kbd></button>
    <button id="mClear">Clear finished <kbd>Ctrl+L</kbd></button>
   </div>
  </section>
  <section>
   <div class="label">Free Apple ID</div>
   <div class="tips">
    <div class="tip"><b>3</b><span>sideloaded apps on the phone at once</span></div>
    <div class="tip"><b>7 days</b><span>per signing: re-sign from My apps</span></div>
   </div>
  </section>
 </div>
 <div class="col">
  <section>
   <div class="label">Devices <em id="activeTxt"></em></div>
   <div class="card">
    <h2>Connected</h2>
    <div class="devices" id="devices"><div class="empty">Looking for iPhone…</div></div>
    <div class="jb" id="jbLine"></div>
   </div>
  </section>
  <section>
   <div class="label">Install <em>.ipa files</em></div>
   <div class="card">
    <div class="seg" id="seg">
     <button data-mode="appleid"><b>Apple ID</b><span id="segApple">7 days</span></button>
     <button data-mode="cert"><b>Certificate</b><span id="segCert">import one first</span></button>
     <button data-mode="none"><b>Don't sign</b><span>already signed IPA</span></button>
    </div>
    <div id="drop">
     <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 15V3m0 0 4.5 4.5M12 3 7.5 7.5"/><path d="M4 14v4a3 3 0 0 0 3 3h10a3 3 0 0 0 3-3v-4"/></svg>
     <div class="big">Drop .ipa files here</div><div class="muted">or click to choose</div>
     <input type="file" id="file" accept=".ipa" multiple hidden>
    </div>
    <div class="mode" id="modeTxt"></div>
   </div>
  </section>
  <section id="libSec" hidden>
   <div class="label">My apps <em><label class="mini"><input type="checkbox" id="autoChk"> Auto re-sign before expiry</label></em></div>
   <div class="card"><div class="apps" id="apps"></div>
    <button class="btn" id="refreshAll" style="margin-top:12px">Re-sign everything expiring soon</button></div>
  </section>
  <section id="actSec" hidden>
   <div class="label">Activity</div>
   <div class="jobs" id="jobs"></div>
  </section>
 </div>
</div>
<script>
const $=s=>document.querySelector(s);
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
let devices=[],selected=null,account={signer:false,email:null};

async function refreshDevices(){
  let r;
  try{r=await (await fetch('/api/devices')).json();}
  catch(e){$('#hdrText').textContent='Sign Kit service stopped';$('#hdrDot').className='dot';return;}
  devices=r.devices||[];
  if(!devices.some(d=>d.udid===selected)) selected=devices[0]?.udid||null;
  const box=$('#devices');
  if(!r.ios_found){box.innerHTML='<div class="empty">go-ios is missing. Run setup.ps1.</div>';}
  else if(!devices.length){box.innerHTML=`<div class="empty">No iPhone connected<br><span class="muted">${esc(r.error||'Plug it in with USB, unlock it and tap Trust')}</span></div>`;}
  else{
    box.innerHTML=devices.map(d=>`<div class="device${d.udid===selected?' sel':''}" data-udid="${esc(d.udid)}">
      <div class="ph"></div><div><div class="nm">${esc(d.name)}</div>
      <div class="muted">USB · ${esc([d.model,d.ios&&'iOS '+d.ios].filter(Boolean).join(' · '))}</div></div>
      <span class="tag">${d.udid===selected?'Selected':'Select'}</span></div>`).join('');
    box.querySelectorAll('.device').forEach(el=>el.onclick=()=>{selected=el.dataset.udid;refreshDevices();});
  }
  const d=cur();
  $('#hdrDot').className='dot'+(d?' on':'');
  $('#hdrText').textContent=d?`${d.name} connected`:'No iPhone';
  $('#activeTxt').textContent=d?`Active: ${d.name} (${d.ios})`:'';
  $('#jbLine').textContent=d?jbText(d):'';
}
const cur=()=>devices.find(d=>d.udid===selected)||null;

async function refreshAccount(){
  try{account=await (await fetch('/api/account')).json();}catch{return;}
  $('#noSigner').hidden=account.signer;
  $('#loginBtn').hidden=!account.signer||!!account.email;
  $('#logoutBtn').hidden=!account.email;
  if(account.email){
    $('#acctName').textContent=account.email;
    $('#acctSub').textContent='Signed in';
    $('#avatar').textContent=account.email[0].toUpperCase();$('#avatar').className='avatar';
  }else{
    $('#acctName').textContent='Not signed in';
    if(!$('#acctSub').dataset.wait) $('#acctSub').textContent='Sign in once to sign apps for your iPhone';
    $('#avatar').textContent='?';$('#avatar').className='avatar off';
  }
  updateMode();
}
// ---------- signing mode
let settings={sign_mode:'appleid',auto_refresh:true},cert=null;
const fmtDate=iso=>iso?new Date(iso).toLocaleDateString(undefined,{year:'numeric',month:'short',day:'numeric'}):'?';
const certUsable=()=>cert&&!cert.expired&&(cert.all_devices||!selected||cert.devices.includes(selected));
function mode(){  // what will actually happen for the next IPA
  const m=settings.sign_mode;
  if(m==='cert') return certUsable()?'cert':'none';
  if(m==='appleid') return account.signer&&account.email?'appleid':'none';
  return 'none';
}
const signing=()=>mode()!=='none';
function updateMode(){
  document.querySelectorAll('#seg button').forEach(b=>b.classList.toggle('on',b.dataset.mode===settings.sign_mode));
  $('#segApple').textContent=account.email?'7 days':'sign in first';
  $('#segCert').textContent=!cert?'import one first':cert.expired?'expired':`until ${fmtDate(cert.expires)}`;
  const m=settings.sign_mode,t=$('#modeTxt');
  if(m==='appleid') t.innerHTML=account.email?`Signed with <b>${esc(account.email)}</b>, works for 7 days, then re-sign from My apps.`
    :'<span class="bad">Sign in with your Apple ID first</span>, or pick another option.';
  else if(m==='cert') t.innerHTML=!cert?'<span class="bad">Import a certificate first</span> (left side).'
    :cert.expired?'<span class="bad">The certificate has expired.</span> Import a new one.'
    :!certUsable()?'<span class="bad">The certificate\'s profile doesn\'t include this iPhone.</span>'
    :`Signed with <b>${esc(cert.name)}</b>, works until <b>${fmtDate(cert.expires)}</b>.`;
  else t.textContent='No signing: only IPAs that are already signed for this iPhone will install.';
}
document.querySelectorAll('#seg button').forEach(b=>b.onclick=async()=>{
  settings.sign_mode=b.dataset.mode;updateMode();
  await post('/api/settings',{sign_mode:b.dataset.mode});
});
async function post(url,body){
  const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})});
  let j={};try{j=await r.json()}catch{}
  if(!r.ok) throw new Error(j.error||'Request failed');
  return j;
}

// ---------- certificate
async function refreshCert(){
  try{cert=(await (await fetch('/api/cert')).json()).cert;}catch{return;}
  $('#certNone').hidden=!!cert;$('#certHave').hidden=!cert;
  if(cert){
    $('#certName').textContent=cert.name;
    $('#certTeam').textContent=cert.team||cert.team_id||'?';
    const d=Math.floor(cert.days_left??0);
    $('#certExp').textContent=cert.expired?'Expired':`${fmtDate(cert.expires)} (${d} days)`;
    $('#certExp').className=cert.expired?'bad':d<14?'':'good';
    const dev=cur();
    $('#certDev').textContent=cert.all_devices?'Any device ✓':!dev?'—':cert.devices.includes(dev.udid)?'Included ✓':'Not in profile ✗';
    $('#certDev').className=cert.all_devices||(dev&&cert.devices.includes(dev.udid))?'good':dev?'bad':'';
    $('#certApp').textContent=cert.wildcard?'Any app':cert.app_id;
  }
  updateMode();
}
$('#certShow').onclick=()=>{$('#certForm').hidden=false;$('#certShow').hidden=true;};
const fileB64=f=>new Promise((ok,no)=>{const r=new FileReader();r.onload=()=>ok(r.result.split(',')[1]);r.onerror=no;r.readAsDataURL(f);});
$('#certForm').onsubmit=async e=>{
  e.preventDefault();
  const err=$('#certErr');err.hidden=true;
  const p12=$('#p12').files[0],prov=$('#prov').files[0];
  if(!p12||!prov){err.textContent='Pick both files.';err.hidden=false;return;}
  $('#certImport').disabled=true;$('#certImport').textContent='Importing…';
  try{
    await post('/api/cert',{p12:await fileB64(p12),profile:await fileB64(prov),password:$('#p12pw').value});
    $('#p12pw').value='';$('#certForm').reset();$('#certForm').hidden=true;$('#certShow').hidden=false;
    settings.sign_mode='cert';await post('/api/settings',{sign_mode:'cert'});
  }catch(x){err.textContent=x.message;err.hidden=false;}
  $('#certImport').disabled=false;$('#certImport').textContent='Import';
  refreshCert();
};
$('#certRemove').onclick=async()=>{
  if(!confirm('Remove the imported certificate from Sign Kit?'))return;
  await post('/api/cert/remove');
  if(settings.sign_mode==='cert'){settings.sign_mode='appleid';await post('/api/settings',{sign_mode:'appleid'});}
  refreshCert();
};

// ---------- my apps (library) + re-signing
const refreshing=new Set();
async function refreshLibrary(){
  let apps;try{apps=(await (await fetch('/api/library')).json()).apps;}catch{return;}
  $('#libSec').hidden=!apps.length;
  $('#autoChk').checked=!!settings.auto_refresh;
  $('#apps').innerHTML=apps.map(a=>{
    const d=a.days_left,days=d==null?'?':Math.floor(d);
    const cls=d==null?'':d<=0?'bad':d<=2?'':'good';
    const txt=d==null?'unknown':d<=0?'Expired':d<1?'Expires today':`${days} day${days==1?'':'s'} left`;
    return `<div class="app"><div class="ic">${esc((a.name||'?')[0].toUpperCase())}</div>
      <div class="t"><div><b>${esc(a.name)}</b> <span class="muted">${esc(a.version||'')}</span></div>
      <div class="muted">${a.mode==='cert'?'Certificate':'Apple ID'} · ${esc(a.bundle_id)}</div></div>
      <span class="left ${cls}">${refreshing.has(a.bundle_id)?'Re-signing…':txt}</span>
      <div class="act"><button data-r="${esc(a.bundle_id)}" ${a.missing||refreshing.has(a.bundle_id)?'disabled':''}>Re-sign</button>
      <button class="x" data-x="${esc(a.bundle_id)}" title="Forget">✕</button></div></div>`;}).join('');
  $('#apps').querySelectorAll('[data-r]').forEach(b=>b.onclick=()=>resign(b.dataset.r,apps.find(a=>a.bundle_id===b.dataset.r)));
  $('#apps').querySelectorAll('[data-x]').forEach(b=>b.onclick=async()=>{
    if(!confirm('Forget this app in Sign Kit? It stays on the phone.'))return;
    await post('/api/library/remove',{bundle_id:b.dataset.x});refreshLibrary();});
  if(settings.auto_refresh&&cur()) apps.filter(a=>a.days_left!=null&&a.days_left<=2&&!a.missing
    &&!refreshing.has(a.bundle_id)&&!autoDone.has(a.bundle_id)).forEach(a=>{autoDone.add(a.bundle_id);resign(a.bundle_id,a);});
  return apps;
}
const autoDone=new Set();
async function resign(bid,a){
  if(refreshing.has(bid))return;
  if(!cur()){alert('Connect the iPhone first.');return;}
  refreshing.add(bid);refreshLibrary();
  const el=card({name:a?.name||bid,size:0});el.querySelector('.meta').textContent='Re-signing';
  try{
    const r=await post('/api/library/refresh',{bundle_id:bid,udid:selected});
    await poll(el,r.id);
  }catch(x){setState(el,'failed','Failed');el.querySelector('.errbox').innerHTML=`<div class="err">${esc(x.message)}</div>`;}
  refreshing.delete(bid);refreshLibrary();
}
$('#refreshAll').onclick=async()=>{
  const apps=await refreshLibrary()||[];
  const due=apps.filter(a=>a.days_left!=null&&a.days_left<=3&&!a.missing);
  if(!due.length){alert('Nothing expires in the next 3 days.');return;}
  for(const a of due) await resign(a.bundle_id,a);
};
$('#autoChk').onchange=async()=>{settings.auto_refresh=$('#autoChk').checked;await post('/api/settings',{auto_refresh:settings.auto_refresh});};
$('#loginBtn').onclick=async()=>{
  await fetch('/api/login',{method:'POST'});
  $('#acctSub').dataset.wait=1;
  $('#acctSub').textContent='Type your email, password and code in the window that opened.';
};
$('#logoutBtn').onclick=async()=>{
  if(!confirm('Sign out of '+account.email+'?'))return;
  await fetch('/api/logout',{method:'POST'});delete $('#acctSub').dataset.wait;refreshAccount();
};

function jbText(d){
  const where=`iOS ${d.ios}${d.chip?', A'+d.chip:''}`;
  if(d.jailbreaks==null) return `Jailbreak: unknown for this model (${where}).`;
  let t=d.jailbreaks.length?`Jailbreak available (${where}): ${d.jailbreaks.join(', ')}.`
    :`No jailbreaks available for this phone (${where}).`;
  if(d.trollstore) t+=' TrollStore works on this iOS.';
  return t;
}

const drop=$('#drop'),input=$('#file');
drop.onclick=()=>input.click();
input.onchange=()=>{[...input.files].forEach(add);input.value='';};
['dragenter','dragover'].forEach(e=>document.addEventListener(e,ev=>{ev.preventDefault();drop.classList.add('over');}));
['dragleave','drop'].forEach(e=>document.addEventListener(e,ev=>{ev.preventDefault();if(e==='drop'||ev.target===drop)drop.classList.remove('over');}));
document.addEventListener('drop',ev=>{[...ev.dataTransfer.files].forEach(add);});

function card(file){
  $('#actSec').hidden=false;
  const el=document.createElement('div');el.className='job';
  el.innerHTML=`<div class="top"><span class="name"></span><span class="meta"></span><span class="state uploading">Uploading</span></div>
  <div class="bar"><i></i></div><div class="warnbox"></div><div class="errbox"></div>
  <details><summary>Log</summary><pre></pre></details>`;
  el.querySelector('.name').textContent=file.name;
  el.querySelector('.meta').textContent=(file.size/1048576).toFixed(1)+' MB';
  $('#jobs').prepend(el);return el;
}
function setState(el,state,label){const s=el.querySelector('.state');s.className='state '+state;s.textContent=label;el.dataset.state=state;}
function add(file){
  const el=card(file);
  if(!file.name.toLowerCase().endsWith('.ipa')){setState(el,'failed','Skipped');
    el.querySelector('.errbox').innerHTML='<div class="err">Only .ipa files can be installed.</div>';
    el.querySelector('.bar').hidden=true;return;}
  const xhr=new XMLHttpRequest();
  xhr.open('POST','/api/upload');
  xhr.setRequestHeader('X-Filename',encodeURIComponent(file.name));
  if(selected) xhr.setRequestHeader('X-Udid',selected);
  const m=mode(),sign=m!=='none'; xhr.setRequestHeader('X-Sign',m);
  const bar=el.querySelector('.bar>i');
  xhr.upload.onprogress=e=>{if(e.lengthComputable)bar.style.width=(e.loaded/e.total*100)+'%';};
  xhr.onload=()=>{
    let r={};try{r=JSON.parse(xhr.responseText)}catch{}
    if(xhr.status!==200){setState(el,'failed','Failed');
      el.querySelector('.errbox').innerHTML=`<div class="err">${esc(r.error||'Upload failed')}</div>`;return;}
    const i=r.info||{},dev=cur(),w=[];
    if(i.name) el.querySelector('.name').textContent=`${i.name}${i.version?' '+i.version:''}`;
    el.querySelector('.meta').textContent=i.bundle_id||'';
    if(sign){
      el.querySelector('.warnbox').innerHTML='<div class="info">Signing with '+esc(m==='cert'?cert.name:account.email)+' first.</div>';
    }else{
      if(i.signed===false) w.push('This IPA is not signed, so iOS will most likely reject it.'+
        (account.signer?' Sign in with your Apple ID to fix this.':''));
      if(i.provisioned===false) w.push('No provisioning profile inside; it may only install on jailbroken phones. '+(dev?jbText(dev):''));
    }
    if(dev&&i.min_ios&&cmpVer(dev.ios,i.min_ios)<0) w.push(`Needs iOS ${i.min_ios}, phone has ${dev.ios}.`);
    if(w.length) el.querySelector('.warnbox').innerHTML+=w.map(x=>`<div class="warn">⚠ ${esc(x)}</div>`).join('');
    poll(el,r.id);
  };
  xhr.onerror=()=>{setState(el,'failed','Failed');el.querySelector('.errbox').innerHTML='<div class="err">Could not reach Sign Kit.</div>';};
  xhr.send(file);
}
function cmpVer(a,b){a=String(a).split('.').map(Number);b=String(b).split('.').map(Number);
  for(let i=0;i<Math.max(a.length,b.length);i++){const d=(a[i]||0)-(b[i]||0);if(d)return d;}return 0;}
async function poll(el,id){
  const barWrap=el.querySelector('.bar'),bar=barWrap.querySelector('i'),pre=el.querySelector('pre');
  while(true){
    let j;try{j=await (await fetch('/api/job/'+id)).json();}catch{await new Promise(r=>setTimeout(r,1000));continue;}
    pre.textContent=j.log.join('\n');pre.scrollTop=pre.scrollHeight;
    const signingNow=j.log.some(l=>/^Signing with/.test(l))&&!j.log.some(l=>/Installing on the iPhone/.test(l));
    if(j.state==='queued'){setState(el,'installing','Waiting…');barWrap.className='bar indet';}
    if(j.state==='installing'){
      setState(el,'installing',signingNow?'Signing…':j.percent?`Installing ${j.percent}%`:'Installing…');
      if(j.percent&&!signingNow){barWrap.className='bar';bar.style.width=j.percent+'%';}else barWrap.className='bar indet';}
    if(j.state==='done'){setState(el,'done','Installed ✓');barWrap.className='bar';bar.style.width='100%';
      bar.style.background='var(--ok)';refreshLibrary();return;}
    if(j.state==='failed'){setState(el,'failed','Failed');barWrap.className='bar';bar.style.background='var(--bad)';
      el.querySelector('.errbox').innerHTML=`<div class="err">${esc(j.error)}</div>`;el.querySelector('details').open=true;return;}
    await new Promise(r=>setTimeout(r,700));
  }
}
function clearDone(){
  document.querySelectorAll('.job').forEach(j=>{if(['done','failed'].includes(j.dataset.state))j.remove();});
  $('#actSec').hidden=!document.querySelector('.job');
}
$('#mPick').onclick=()=>input.click();
$('#mRefresh').onclick=()=>refreshDevices();
$('#mClear').onclick=clearDone;
document.addEventListener('keydown',e=>{
  if(!e.ctrlKey)return;const k=e.key.toLowerCase();
  if(k==='o'){e.preventDefault();input.click();}
  if(k==='r'){e.preventDefault();refreshDevices();}
  if(k==='l'){e.preventDefault();clearDone();}
});
(async()=>{
  try{settings=await (await fetch('/api/settings')).json();}catch{}
  await refreshDevices();await refreshAccount();await refreshCert();await refreshLibrary();
  setInterval(refreshDevices,3000);setInterval(refreshAccount,3000);
  setInterval(refreshCert,5000);setInterval(refreshLibrary,30000);
})();
</script></body></html>"""


def main():
    if not IOS:
        print("go-ios (ios.exe) not found. Run:  powershell -ExecutionPolicy Bypass -File .\\setup.ps1")
    url = f"http://127.0.0.1:{PORT}/"
    # On Windows SO_REUSEADDR lets several servers share a port, so turn it off:
    # if the app is already running, just show its window.
    ThreadingHTTPServer.allow_reuse_address = False
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        server = None  # already running: just show another window onto it
    if server:
        threading.Thread(target=queue_worker, daemon=True).start()
        print(f"{APP_NAME} running at {url}")
    if "--no-window" in sys.argv:
        if server:
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
        return
    if server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        import webview  # pywebview: a real app window (uses Edge WebView2)
    except ImportError:
        open_window(url)
        if server:
            server.serve_forever()
        return
    webview.create_window(APP_NAME, url, width=1120, height=800, min_size=(560, 600),
                          background_color="#0f1115")
    icon = os.path.join(RES, "signkit.ico")  # Windows needs .ico here
    webview.start(icon=icon if os.path.isfile(icon) else None)
    # Window closed: the app quits (daemon threads stop with it).


if __name__ == "__main__":
    main()
