"""Build and install Desk Deck Helper.app (menu bar on/off switch + Claude project-window raiser). See main.swift.

Signing: macOS keys the helper's Accessibility grant to its signature. An ad hoc signature changes with every build,
so each rebuild needs the grant again. With a code signing certificate named SIGN_NAME in the login keychain (make
one with `desk-deck cert`), builds are signed with it and keep the grant."""
import os
import plistlib
import secrets
import shutil
import subprocess
import tempfile
from pathlib import Path

from .. import __version__

SOURCE = Path(__file__).with_name("main.swift")
APP = Path.home() / "Applications" / "Desk Deck Helper.app"
BUNDLE_ID = "com.deskdeck.helper"
SIGN_NAME = "Desk Deck Local Signing"


def issues_url() -> str:
    """The GitHub issues page from pyproject.toml's [project.urls] Issues, for the helper's Report an Issue button."""
    try:
        from importlib.metadata import metadata
        for entry in metadata("desk-deck").get_all("Project-URL") or []:
            label, _, url = entry.partition(",")
            if label.strip().lower() == "issues" and url.strip().startswith("https://") and "/OWNER/" not in url:
                return url.strip()
    except Exception:
        pass
    return ""


def signing_identity() -> str:
    """SIGN_NAME if that certificate is in the keychain, else "-" (ad hoc). DESK_DECK_SIGN_IDENTITY overrides."""
    if os.environ.get("DESK_DECK_SIGN_IDENTITY"):
        return os.environ["DESK_DECK_SIGN_IDENTITY"]
    out = subprocess.run(["security", "find-identity", "-p", "codesigning"], capture_output=True, text=True).stdout
    return SIGN_NAME if f'"{SIGN_NAME}"' in out else "-"


def make_cert() -> bool:
    """Create a self-signed code signing certificate (10 years) in the login keychain, usable by codesign without a
    prompt. Local only: it signs apps on this Mac and is not trusted for anything else. False if it already exists."""
    if signing_identity() == SIGN_NAME:
        return False
    with tempfile.TemporaryDirectory() as d:
        cnf, key, crt, p12 = (Path(d) / n for n in ("c.cnf", "k.pem", "c.pem", "id.p12"))
        cnf.write_text(f"""[req]
distinguished_name = dn
x509_extensions = ext
prompt = no
[dn]
CN = {SIGN_NAME}
[ext]
basicConstraints = critical,CA:false
keyUsage = critical,digitalSignature
extendedKeyUsage = critical,codeSigning
""")
        run = lambda *a: subprocess.run(list(a), check=True, capture_output=True)
        run("/usr/bin/openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(crt),
            "-days", "3650", "-config", str(cnf))
        pw = secrets.token_hex(12)
        run("/usr/bin/openssl", "pkcs12", "-export", "-inkey", str(key), "-in", str(crt), "-name", SIGN_NAME,
            "-out", str(p12), "-passout", f"pass:{pw}")
        run("security", "import", str(p12), "-k", str(Path.home() / "Library/Keychains/login.keychain-db"),
            "-P", pw, "-T", "/usr/bin/codesign")
    return True


def _make_icon(resources: Path) -> bool:
    """AppIcon.icns from the phone app's icon, for the Dock while Settings is open. Built with macOS's own sips and
    iconutil; a missing icon is not worth failing the build over."""
    src = Path(__file__).resolve().parent.parent / "web" / "static" / "icon-512.png"
    iconset = resources / "AppIcon.iconset"
    try:
        iconset.mkdir(parents=True)
        for px in (16, 32, 128, 256, 512):
            for scale in (1, 2):
                size = min(px * scale, 512)
                name = f"icon_{px}x{px}{'@2x' if scale == 2 else ''}.png"
                subprocess.run(["sips", "-z", str(size), str(size), str(src), "--out", str(iconset / name)],
                               check=True, capture_output=True)
        subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(resources / "AppIcon.icns")],
                       check=True, capture_output=True)
        return True
    except (OSError, subprocess.CalledProcessError):
        return False
    finally:
        shutil.rmtree(iconset, ignore_errors=True)


def build(dest: Path = APP) -> Path:
    """Compile with swiftc, wrap in an .app bundle (menu bar only, no Dock icon) and sign it (see signing_identity)."""
    tmp = dest.with_name(dest.name + ".building")
    shutil.rmtree(tmp, ignore_errors=True)
    macos = tmp / "Contents" / "MacOS"
    macos.mkdir(parents=True)
    subprocess.run(["swiftc", "-O", "-o", str(macos / "DeskDeckHelper"), str(SOURCE)], check=True)
    icon = _make_icon(tmp / "Contents" / "Resources")
    with open(tmp / "Contents" / "Info.plist", "wb") as f:
        plistlib.dump({"CFBundleIdentifier": BUNDLE_ID, "CFBundleName": "Desk Deck Helper",
                       "CFBundleDisplayName": "Desk Deck Helper", "CFBundleExecutable": "DeskDeckHelper",
                       "CFBundlePackageType": "APPL", "CFBundleShortVersionString": "1.0", "CFBundleVersion": "1",
                       "LSMinimumSystemVersion": "13.0", "LSUIElement": True,
                       **({"CFBundleIconFile": "AppIcon"} if icon else {}),
                       "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True},
                       "CFBundleShortVersionString": __version__, "DDIssuesURL": issues_url()}, f)
    subprocess.run(["codesign", "--force", "--sign", signing_identity(), "--identifier", BUNDLE_ID, str(tmp)], check=True,
                   capture_output=True)
    dest.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["pkill", "-f", str(dest / "Contents/MacOS/DeskDeckHelper")], capture_output=True)
    shutil.rmtree(dest, ignore_errors=True)
    tmp.rename(dest)
    return dest
