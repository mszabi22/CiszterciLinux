#!/usr/bin/env python3 
"""Ciszterci Admin – YaST-szerű vezérlőpult (GTK3) egyszerű felhasználóknak.

Első indításkor (python3 ciszterci-admin.py) telepíti, amire szüksége van, beépül a rendszerbe
(/usr/local/bin/ciszterci-admin, alkalmazásmenü: Rendszer › Ciszterci Admin), majd újraindul.
A jogosultságot pkexec adja: egyetlen hitelesítés után egy szűk műveletkészletű root segéd
dolgozik (nem tetszőleges parancsokat futtat). Eltávolítás: ciszterci-admin --uninstall
"""
import copy
import sys, os, json, re, shlex, subprocess, shutil, hashlib, time, threading, urllib.request, datetime
import base64, ipaddress, pwd, grp

LIBDIR = "/usr/local/lib/ciszterci-admin"
INSTALL_PATH = LIBDIR + "/ciszterci-admin.py"      # root tulajdonú példány, ezt futtatja a pkexec
BIN_PATH = "/usr/local/bin/ciszterci-admin"
DESKTOP_PATH = "/usr/share/applications/ciszterci-admin.desktop"
ICON_PATH = "/usr/share/icons/hicolor/scalable/apps/ciszterci-admin.svg"
LOG = "/var/log/ciszterci-admin-install.log"
APP_NAME = os.path.basename(LIBDIR)                  # az alkalmazás neve (a LIBDIR utolsó eleme)
APP_TITLE = APP_NAME.replace("-", " ").title()
VPN_GROUP = "vpn"                                    # tagjai jelszó nélkül kapcsolhatják a VPN-t
VPN_HELPER = LIBDIR + "/vpn-helper"                  # szűk root segéd: csak wg_list / wg_up / wg_down
POLKIT_ID = "hu." + APP_NAME.replace("-", ".") + ".vpn"
POLKIT_POLICY = f"/usr/share/polkit-1/actions/{POLKIT_ID}.policy"
POLKIT_RULE = f"/etc/polkit-1/rules.d/49-{APP_NAME}-vpn.rules"
REQUIRED = ["python3", "python3-gi", "gir1.2-gtk-3.0", "pkexec"]
POLKIT_AGENTS = ["policykit-1-gnome", "polkit-1-gnome", "xfce-polkit", "lxpolkit", "mate-polkit"]

GREETER_CONF = "/etc/lightdm/lightdm-gtk-greeter.conf"
LIGHTDM_CONF = "/etc/lightdm/lightdm.conf"
LIGHTDM_DROPIN = "/etc/lightdm/lightdm.conf.d/99-ciszterci-admin.conf"
BG_DIR = "/usr/share/backgrounds/ciszterci"
SCRIPTS = {
    "admin_tools": "/usr/local/bin/add-admin-tools.sh",
    "remove_admin_tools": "/usr/local/bin/remove-admin-tools.sh",
    "old_kernels": "/usr/local/bin/old-kernel-remover",
}

DESKTOP_FILE = (
    "[Desktop Entry]\nVersion=1.0\nType=Application\n"
    "Name=Ciszterci Vezérlőpult\nGenericName=Vezérlőpult\n"
    "Comment=Ciszterci Vezérlőpult – bejelentkező ablak, távoli segítség, tartomány, idő, rendszer\n"
    "Exec=/usr/local/bin/ciszterci-admin\nIcon=ciszterci-admin\nTerminal=false\n"
    "Categories=System;\nKeywords=admin;vezérlőpult;beállítások;bejelentkezés;tartomány;idő;megosztás;samba;\n")

ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128">
<defs><linearGradient id="g" x1="0" y1="0" x2="0" y2="1">
<stop offset="0" stop-color="#60a5fa"/><stop offset="1" stop-color="#1d4ed8"/></linearGradient></defs>
<rect x="8" y="8" width="112" height="112" rx="26" fill="url(#g)"/>
<ellipse cx="62" cy="70" rx="27" ry="13" transform="rotate(-22 62 70)" fill="#fff"/>
<circle cx="84" cy="56" r="10" fill="#fff"/>
<path d="M91 53 L114 42 L92 59 Z" fill="#fff"/>
<path d="M50 66 C40 38 64 28 82 34 C72 46 62 57 50 66 Z" fill="#dbeafe"/>
<path d="M38 80 L18 94 L46 84 Z" fill="#fff"/>
<circle cx="86" cy="54" r="2.6" fill="#1d4ed8"/>
</svg>
"""


# ------------------------------------------------- telepítés / eltávolítás
def have(cmd):
    return any(os.path.exists(f"{d}/{cmd}") for d in ("/usr/sbin", "/usr/bin", "/sbin", "/bin"))


def deps_ok():
    try:
        import gi
        gi.require_version("Gtk", "3.0")
        from gi.repository import Gtk  # noqa: F401
    except (ImportError, ValueError):
        return False
    return have("pkexec")


def self_installed():
    return all(os.path.exists(p) for p in (INSTALL_PATH, BIN_PATH, DESKTOP_PATH, ICON_PATH))


def same_file(a, b):
    try:
        def h(p):
            with open(p, "rb") as f:
                return hashlib.sha256(f.read()).hexdigest()
        return h(a) == h(b)
    except OSError:
        return False


def note(msg):
    print(msg, flush=True)
    if shutil.which("notify-send"):
        subprocess.run(["notify-send", "Ciszterci Admin", msg], check=False)


def run_elevated(args):
    cmd = [sys.executable, os.path.realpath(__file__)] + args
    if os.geteuid() == 0:
        return subprocess.call(cmd)
    if sys.stdin.isatty() and shutil.which("sudo"):
        print("Rendszergazdai jogosultság kell (sudo jelszó)…")
        return subprocess.call(["sudo"] + cmd)
    if have("pkexec"):
        return subprocess.call(["pkexec"] + cmd)
    if shutil.which("sudo"):
        return subprocess.call(["sudo"] + cmd)
    print("Nincs sudo és pkexec sem: futtasd rendszergazdaként: " + " ".join(cmd))
    return 1


def ilog(msg):
    print(msg, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(msg + "\n")
    except OSError:
        pass


def sh(cmd, **kw):
    env = dict(os.environ, DEBIAN_FRONTEND="noninteractive")
    try:
        with open(LOG, "a") as lf:
            return subprocess.run(cmd, env=env, stdout=lf, stderr=subprocess.STDOUT, **kw).returncode
    except FileNotFoundError:
        return 127


def pkg_ok(p):
    try:
        r = subprocess.run(["dpkg-query", "-W", "-f=${Status}", p], capture_output=True, text=True)
    except FileNotFoundError:
        return False
    return r.returncode == 0 and "install ok installed" in r.stdout


def put(path, data, mode):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(data)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def refresh_caches():
    if shutil.which("update-desktop-database"):
        sh(["update-desktop-database", "/usr/share/applications"])
    if shutil.which("gtk-update-icon-cache"):
        sh(["gtk-update-icon-cache", "-f", "-t", "/usr/share/icons/hicolor"])


# ------------------------------------- jelszó nélküli VPN (vpn csoport + polkit)
def vpn_helper_script():
    """A pkexec-kel indított szűk segéd: a fő program moduljából csak a vpn_helper_main()-t hívja."""
    return ("#!/usr/bin/python3 -I\n"
            f"# {APP_TITLE}: szűk jogosultságú VPN-segéd. A polkit-szabály a(z) '{VPN_GROUP}' csoport tagjainak\n"
            "# jelszó nélkül engedi; csak a wg_list / wg_up / wg_down műveletet hajtja végre.\n"
            "import importlib.util\n"
            f"spec = importlib.util.spec_from_file_location(\"admin_core\", {INSTALL_PATH!r})\n"
            "core = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(core)\n"
            "core.vpn_helper_main()\n")


def vpn_policy_xml():
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE policyconfig PUBLIC "-//freedesktop//DTD PolicyKit Policy Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/PolicyKit/1.0/policyconfig.dtd">
<policyconfig>
  <vendor>{APP_TITLE}</vendor>
  <action id="{POLKIT_ID}">
    <description>VPN (WireGuard) ki/be kapcsolása</description>
    <message>A VPN kapcsolásához hitelesítés szükséges</message>
    <defaults>
      <allow_any>auth_admin</allow_any>
      <allow_inactive>auth_admin</allow_inactive>
      <allow_active>auth_admin_keep</allow_active>
    </defaults>
    <annotate key="org.freedesktop.policykit.exec.path">{VPN_HELPER}</annotate>
  </action>
</policyconfig>
"""


def vpn_rule_js():
    return (f"// {APP_TITLE}: a '{VPN_GROUP}' csoport tagjai jelszó nélkül kapcsolhatják a VPN-t\n"
            "polkit.addRule(function(action, subject) {\n"
            f'    if (action.id == "{POLKIT_ID}" && subject.isInGroup("{VPN_GROUP}")) {{\n'
            "        return polkit.Result.YES;\n"
            "    }\n"
            "});\n")


def invoking_user():
    """Az a felhasználó, aki a telepítést (sudo-val vagy pkexec-kel) elindította."""
    u = os.environ.get("SUDO_USER")
    if not u and os.environ.get("PKEXEC_UID", "").isdigit():
        try:
            u = pwd.getpwuid(int(os.environ["PKEXEC_UID"])).pw_name
        except KeyError:
            u = None
    return u if u and u != "root" else None


def vpn_group_setup(user=None, log=None):
    """A vpn csoport létrehozása (ha kell) és a felhasználó felvétele. A root segédből hlog-gal hívjuk,
    mert az ilog stdoutra írna, ami ott a JSON-protokoll csatornája. True: a felhasználó tag lett."""
    log = log or ilog
    if subprocess.run(["getent", "group", VPN_GROUP], capture_output=True).returncode != 0:
        if sh(["groupadd", "-r", VPN_GROUP]) != 0:
            log(f"HIBA: a(z) {VPN_GROUP} csoport létrehozása nem sikerült (részletek: {LOG}).")
            return False
        log(f"A(z) {VPN_GROUP} csoport létrehozva.")
    if not user:
        log(f"Figyelem: nem derült ki, melyik felhasználót vegyem fel a(z) {VPN_GROUP} csoportba. "
            f"Pótlás: {APP_NAME} --vpn-user FELHASZNÁLÓ")
        return False
    try:
        pwd.getpwnam(user)
    except KeyError:
        log(f"HIBA: nincs ilyen felhasználó: {user}")
        return False
    if sh(["usermod", "-aG", VPN_GROUP, user]) != 0:
        log(f"HIBA: {user} hozzáadása a(z) {VPN_GROUP} csoporthoz nem sikerült (részletek: {LOG}).")
        return False
    log(f"{user} hozzáadva a(z) {VPN_GROUP} csoporthoz: a VPN jelszó nélkül kapcsolható.")
    return True


def vpn_files_install():
    put(VPN_HELPER, vpn_helper_script(), 0o755)
    put(POLKIT_POLICY, vpn_policy_xml(), 0o644)
    put(POLKIT_RULE, vpn_rule_js(), 0o644)


def vpn_first_setup():
    """Új profil létrehozásakor/importálásakor (root segéd): szűk segéd + polkit-szabály, vpn csoport,
    és az adott felhasználó felvétele. Hiba esetén a profil mentése attól még sikeres."""
    try:
        vpn_files_install()
        user = invoking_user()
        if vpn_group_setup(user, hlog):
            return f" A(z) {user} a(z) {VPN_GROUP} csoport tagja lett: a VPN innentől jelszó nélkül kapcsolható."
    except Exception as e:  # noqa: BLE001
        hlog(f"Figyelem: a jelszó nélküli VPN beállítása nem sikerült: {e}")
    return ""


def vpn_user_main(user):
    vpn_files_install()
    if not vpn_group_setup(user):
        return 1
    print(f"Kész: {user} a(z) {VPN_GROUP} csoport tagja.")
    return 0


def install_main(src):
    if os.geteuid() != 0:
        print("A telepítéshez root jog kell.")
        return 1
    ilog("== Ciszterci Admin telepítése ==")
    need = [p for p in REQUIRED if not pkg_ok(p)]
    if need:
        ilog("Hiányzó csomagok telepítése: " + ", ".join(need))
        sh(["apt-get", "update"])
        if sh(["apt-get", "install", "-y"] + need) != 0:
            ilog(f"HIBA: a csomagtelepítés nem sikerült (részletek: {LOG}).")
            return 1
    agent = subprocess.run(["pgrep", "-f", "polkit.*agent|polkit-gnome|xfce-polkit|lxpolkit|polkit-kde"],
                           capture_output=True).returncode == 0
    if not agent:
        for c in POLKIT_AGENTS:
            if sh(["apt-cache", "show", c]) == 0:
                ilog(f"Polkit hitelesítő ügynök telepítése: {c} (kijelentkezés/belépés után él)")
                sh(["apt-get", "install", "-y", c])
                break
    if os.path.exists("/usr/bin/xflock4"):
        try:
            ilog(lock_setup(sh, ilog, invoking_user()))
        except Exception as e:  # noqa: BLE001
            ilog(f"Figyelem: a képernyőzár beállítása nem sikerült: {e}")
    os.makedirs(LIBDIR, exist_ok=True)
    os.chmod(LIBDIR, 0o755)
    if os.path.realpath(src) != INSTALL_PATH:
        shutil.copyfile(src, INSTALL_PATH + ".tmp")
        os.chmod(INSTALL_PATH + ".tmp", 0o755)
        os.replace(INSTALL_PATH + ".tmp", INSTALL_PATH)
    put(BIN_PATH, f'#!/bin/sh\nexec /usr/bin/python3 {INSTALL_PATH} "$@"\n', 0o755)
    put(DESKTOP_PATH, DESKTOP_FILE, 0o644)
    put(ICON_PATH, ICON_SVG, 0o644)
    refresh_caches()
    ilog("Kész: Alkalmazásmenü › Rendszer › Ciszterci Admin (parancs: ciszterci-admin)")
    return 0


def uninstall_main():
    for p in (BIN_PATH, DESKTOP_PATH, ICON_PATH, POLKIT_POLICY, POLKIT_RULE):
        try:
            os.remove(p)
        except OSError:
            pass
    shutil.rmtree(LIBDIR, ignore_errors=True)
    refresh_caches()
    print("Eltávolítva. A telepített csomagokat és a beállításokat nem töröltem.")
    return 0


# --------------------------------------------------------------- ini-kezelés
def ini_get(path, section):
    out, cur = {}, None
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                t = line.strip()
                if not t or t[0] in "#;":
                    continue
                if t.startswith("[") and t.endswith("]"):
                    cur = t[1:-1]
                    continue
                if cur == section and "=" in t:
                    k, v = t.split("=", 1)
                    out[k.strip()] = v.strip()
    except OSError:
        pass
    return out


def ini_set(path, section, updates):
    """Kulcsok beállítása/törlése (None = törlés) egy szakaszban, a megjegyzések megmaradnak."""
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        lines = []
    start = next((i for i, l in enumerate(lines) if l.strip() == f"[{section}]"), None)
    if start is None:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(f"[{section}]")
        start = len(lines) - 1
    for k, v in updates.items():
        end = next((i for i in range(start + 1, len(lines)) if lines[i].strip().startswith("[")), len(lines))
        idx = next((i for i in range(start + 1, end)
                    if re.match(rf"^\s*{re.escape(k)}\s*=", lines[i])), None)
        if v is None:
            if idx is not None:
                del lines[idx]
        elif idx is not None:
            lines[idx] = f"{k}={v}"
        else:
            ins = end
            while ins > start + 1 and not lines[ins - 1].strip():
                ins -= 1
            lines.insert(ins, f"{k}={v}")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


# ----------------------------------------------------------- root segéd (pkexec)
def emit(o):
    print(json.dumps(o), flush=True)


def hlog(m):
    emit({"log": m})


def hrun(cmd, check=True, stdin_text=None):
    """Parancs futtatása a segédben. A stdin_text (pl. jelszó) a gyerekfolyamat stdin-jére megy, és nem kerül naplóba."""
    hlog("$ " + " ".join(cmd))
    env = dict(os.environ, DEBIAN_FRONTEND="noninteractive", LC_ALL="C.UTF-8")
    p = subprocess.Popen(cmd, stdin=(subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL),
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                         encoding="utf-8", errors="replace", env=env)
    if stdin_text is not None:
        try:
            p.stdin.write(stdin_text + "\n")
            p.stdin.close()
        except (BrokenPipeError, OSError):
            pass
    for line in p.stdout:
        line = line.rstrip()
        if line:
            hlog(line)
    rc = p.wait()
    if check and rc != 0:
        raise RuntimeError(f"A(z) {cmd[0]} hibakóddal állt le: {rc}")
    return rc


INDICATOR_RE = re.compile(r"~(host|spacer|clock|session|language|a11y|power)(;~(host|spacer|clock|session|language|a11y|power))*")
POSITION_RE = re.compile(r"\d{1,3}%(,(start|center|end))? \d{1,3}%(,(start|center|end))?")


def check_image(path):
    st = os.stat(path)
    if not os.path.isfile(path) or st.st_size > 40 * 1024 * 1024:
        raise RuntimeError("A háttérkép nem szabályos fájl, vagy túl nagy (max. 40 MB).")
    with open(path, "rb") as f:
        head = f.read(12)
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if head.startswith(b"BM"):
        return ".bmp"
    raise RuntimeError("Csak PNG, JPEG vagy BMP háttérkép használható.")


def op_login(r):
    if not os.path.isdir("/etc/lightdm"):
        raise RuntimeError("A LightDM nincs telepítve, ezt a beállítást nem lehet alkalmazni.")
    upd = {}
    cf = r.get("clock_format")
    if cf is not None:
        if not re.fullmatch(r"[^\x00-\x1f\x7f]{1,64}", cf):
            raise RuntimeError("Érvénytelen időformátum.")
        upd["clock-format"] = cf
    ind = r.get("indicators")
    if ind is not None:
        if not INDICATOR_RE.fullmatch(ind):
            raise RuntimeError("Érvénytelen fejléc-elemlista.")
        upd["indicators"] = ind
    pp = r.get("panel_position")
    if pp is not None:
        if pp not in ("top", "bottom"):
            raise RuntimeError("Érvénytelen panelhely.")
        upd["panel-position"] = pp
    pos = r.get("position")
    if pos is not None:
        if not POSITION_RE.fullmatch(pos):
            raise RuntimeError("Érvénytelen ablakpozíció.")
        upd["position"] = pos
    bg = r.get("bg")
    if bg and bg.get("src"):
        ext = check_image(bg["src"])
        os.makedirs(BG_DIR, exist_ok=True)
        os.chmod(BG_DIR, 0o755)
        for old in os.listdir(BG_DIR):
            if old.startswith("login-background."):
                os.remove(os.path.join(BG_DIR, old))
        dest = os.path.join(BG_DIR, "login-background" + ext)
        shutil.copyfile(bg["src"], dest)
        os.chmod(dest, 0o644)
        upd["background"] = dest
        hlog(f"Háttérkép másolva: {dest}")
    elif bg and bg.get("reset"):
        upd["background"] = None
    if os.path.exists(GREETER_CONF) and not os.path.exists(GREETER_CONF + ".ciszterci-orig"):
        shutil.copy2(GREETER_CONF, GREETER_CONF + ".ciszterci-orig")
    ini_set(GREETER_CONF, "greeter", upd)
    hlog(f"Greeter beállítás írva: {', '.join(upd) or '(nincs változás)'}")
    if "hide_users" in r:
        # Mindkét állapotot explicit módon rögzítjük, így a kikapcsolás
        # akkor is érvényesül, ha egy korábbi konfiguráció true értéket tartalmaz.
        hide = bool(r["hide_users"])
        lines = ["[Seat:*]", f"greeter-hide-users={'true' if hide else 'false'}"]
        if hide:
            lines.append("greeter-show-manual-login=true")
        put(LIGHTDM_DROPIN, "\n".join(lines) + "\n", 0o644)

        # A korábbi verzió drop-in fájljának eltávolítása, ha létezik.
        legacy_dropin = "/etc/lightdm/lightdm.conf.d/50-ciszterci-admin.conf"
        try:
            os.remove(legacy_dropin)
        except FileNotFoundError:
            pass

        hlog("Felhasználólista elrejtve." if hide else "Felhasználólista újra látható.")
    return "Mentve. A változás a következő bejelentkező képernyőnél lép életbe (kijelentkezés után)."


PKG_WHITELIST = {"chrony", "nextcloud-desktop", "wireguard-tools", "samba", "cups", "system-config-printer",
                 "xfce4-settings", "veyon-service", "veyon-configurator",
                 "xfce4-screensaver", "light-locker", "light-locker-settings", "xscreensaver", "xfce4-session",
                 "xfconf", "procps", "tcplay", "age",
                 "rclone", "fuse3", "xdg-utils", "timekpr-next", "dnsmasq-base", "nftables", "cron", "libnotify-bin", "gpg"}


# ------------------------------------------------ képernyőzár: csak az xscreensaver (xflock4 ezen keresztül zár)
LOCK_WRAPPER = "/usr/local/bin/" + APP_NAME + "-lock"      # ezt hívja az xflock4 (xfconf: /general/LockCommand)
LOCK_AUTOSTART = "/etc/xdg/autostart/" + APP_NAME + "-xscreensaver.desktop"
LOCK_PKGS = ["xfce4-session", "xfconf", "xscreensaver", "procps"]
LOCK_REMOVE = ["xfce4-screensaver", "light-locker", "light-locker-settings"]
LOCK_KILL = ["^(/usr/bin/)?xfce4-screensaver( |$)", "^(/usr/bin/)?light-locker( |$)"]
LOCK_SCRIPT = """#!/bin/sh
# Automatikusan készült: az xflock4 ezen keresztül zárol az xscreensaverrel.
if ! pgrep -u "$(id -u)" -x xscreensaver >/dev/null 2>&1; then
    xscreensaver -no-splash >/dev/null 2>&1 &
    sleep 2
fi
exec xscreensaver-command -lock
"""
LOCK_DESKTOP = """[Desktop Entry]
Type=Application
Name=XScreenSaver
Comment=Képernyővédő és képernyőzár (xscreensaver)
Exec=xscreensaver -no-splash
OnlyShowIn=XFCE;
X-GNOME-Autostart-enabled=true
"""


def lock_user_xfconf(run, log, user):
    """A felhasználó xfce4-session csatornájában a LockCommand beállítása (a root segédből, runuser-rel)."""
    if not user:
        log("Figyelem: nem derült ki a felhasználó, a LockCommand a Képernyővédő oldalon állítható be.")
        return
    try:
        uid = pwd.getpwnam(user).pw_uid
    except KeyError:
        return
    bus = f"/run/user/{uid}/bus"
    if not os.path.exists(bus):
        log("Nincs futó felhasználói D-Bus munkamenet, a LockCommand a Képernyővédő oldalon állítható be.")
        return
    run(["runuser", "-u", user, "--", "env", f"DBUS_SESSION_BUS_ADDRESS=unix:path={bus}", "xfconf-query",
         "-c", "xfce4-session", "-p", "/general/LockCommand", "--create", "-t", "string", "-s", LOCK_WRAPPER])


def lock_setup(run, log, user=None):
    """Csak az xscreensaver marad: hiányzó csomagok telepítése, xfce4-screensaver és light-locker törlése,
    autostart, zároló-wrapper és LockCommand beállítása."""
    need = [p for p in LOCK_PKGS if not pkg_ok(p)]
    if need:
        log("Hiányzó csomagok telepítése: " + ", ".join(need))
        run(["apt-get", "update"])
        if run(["apt-get", "install", "-y"] + need) != 0:
            raise RuntimeError("A zároláshoz szükséges csomagok telepítése nem sikerült: " + ", ".join(need))
    gone = [p for p in LOCK_REMOVE if pkg_ok(p)]
    if gone:
        log("Ütköző csomagok eltávolítása: " + ", ".join(gone))
        run(["apt-get", "remove", "--purge", "-y"] + gone)
    for pat in LOCK_KILL:
        run(["pkill", "-f", pat])
    if not os.path.exists("/etc/xdg/autostart/xscreensaver.desktop"):
        put(LOCK_AUTOSTART, LOCK_DESKTOP, 0o644)
        log(f"Autostart létrehozva: {LOCK_AUTOSTART}")
    put(LOCK_WRAPPER, LOCK_SCRIPT, 0o755)
    log(f"Zároló-wrapper kész: {LOCK_WRAPPER}")
    lock_user_xfconf(run, log, user or invoking_user())
    return ("Kész: csak az xscreensaver marad. Az xflock4 a(z) " + LOCK_WRAPPER + " parancsot hívja "
            "(xscreensaver-command -lock). A következő bejelentkezéstől az xscreensaver magától indul.")


def op_sv_setup(r):
    return lock_setup(lambda c: hrun(c, check=False), hlog)


def lock_status():
    """Figyelmeztetés a Képernyővédő oldalra. Üres: minden rendben."""
    out = []
    try:
        p = subprocess.run(["xfconf-query", "-c", "xfce4-session", "-p", "/general/LockCommand"],
                           capture_output=True, text=True, timeout=5)
        cur = p.stdout.strip() if p.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        cur = ""
    if cur != LOCK_WRAPPER:
        out.append("⚠ Az xflock4 zárolóparancsa nincs beállítva (LockCommand): a „Zárolás javítása” gomb rendbe teszi.")
    other = [p for p in sv_running() if p != "xscreensaver"]
    if other:
        out.append("⚠ Az xscreensaver mellett fut: " + ", ".join(other) + ". Ez jelszó nélkül feloldhatatlan zárat "
                   "okozhat: a „Zárolás javítása” gomb eltávolítja.")
    return "\n".join(out)


def sv_set_lockcommand():
    """A bejelentkezett felhasználó saját xfconf-jában a LockCommand beállítása. (True, ha sikerült)"""
    try:
        return subprocess.run(["xfconf-query", "-c", "xfce4-session", "-p", "/general/LockCommand", "--create",
                               "-t", "string", "-s", LOCK_WRAPPER], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def op_pkg(r):
    names = r.get("pkgs", [])
    if not names or not set(names) <= PKG_WHITELIST:
        raise RuntimeError("Nem engedélyezett csomag.")
    if r["action"] == "install":
        hrun(["apt-get", "update"], check=False)
        hrun(["apt-get", "install", "-y"] + names)
        return "Telepítve."
    if r["action"] == "remove":
        hrun(["apt-get", "remove", "-y"] + names)
        return "Eltávolítva."
    raise RuntimeError("Ismeretlen művelet.")


def download(url, dest, sha256=None):
    hlog(f"Letöltés: {url}")
    req = urllib.request.Request(url, headers={"User-Agent": "ciszterci-admin"})
    h, done, last = hashlib.sha256(), 0, 0
    with urllib.request.urlopen(req, timeout=60) as resp, open(dest, "wb") as f:
        while True:
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
            h.update(chunk)
            done += len(chunk)
            if done - last >= 10 << 20:
                last = done
                hlog(f"  {done >> 20} MB letöltve…")
    with open(dest, "rb") as f:
        if f.read(8) != b"!<arch>\n":
            raise RuntimeError("A letöltött fájl nem .deb csomag.")
    if sha256 and h.hexdigest() != sha256.lower():
        raise RuntimeError("A letöltött csomag ellenőrző összege nem egyezik.")
    hlog(f"Letöltve ({done >> 20} MB)." + (" Ellenőrző összeg rendben." if sha256 else ""))


def op_deb(r):
    kind = r.get("kind")
    arch = subprocess.run(["dpkg", "--print-architecture"], capture_output=True, text=True).stdout.strip()
    os.makedirs("/var/cache/ciszterci-admin", exist_ok=True)
    dest = f"/var/cache/ciszterci-admin/{kind}.deb"
    sha = None
    if kind == "teamviewer":
        if arch not in ("amd64", "arm64", "armhf"):
            raise RuntimeError(f"A TeamViewer nem érhető el ehhez az architektúrához: {arch}")
        url = f"https://download.teamviewer.com/download/linux/teamviewer_{arch}.deb"
    elif kind == "rustdesk":
        suffix = {"amd64": "x86_64.deb", "arm64": "aarch64.deb", "armhf": "armv7-sciter.deb"}.get(arch)
        if not suffix:
            raise RuntimeError(f"A RustDesk nem érhető el ehhez az architektúrához: {arch}")
        api = urllib.request.Request("https://api.github.com/repos/rustdesk/rustdesk/releases/latest",
                                     headers={"User-Agent": "ciszterci-admin", "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(api, timeout=30) as resp:
            rel = json.load(resp)
        asset = next((a for a in rel.get("assets", []) if a["name"].endswith("-" + suffix)), None)
        if not asset or not asset["browser_download_url"].startswith("https://github.com/rustdesk/rustdesk/releases/download/"):
            raise RuntimeError("Nem találom a RustDesk .deb csomagot a legfrissebb kiadásban.")
        url = asset["browser_download_url"]
        d = asset.get("digest") or ""
        sha = d.split(":", 1)[1] if d.startswith("sha256:") else None
        hlog(f"RustDesk verzió: {rel.get('tag_name', '?')}")
    else:
        raise RuntimeError("Ismeretlen csomag.")
    download(url, dest, sha)
    hrun(["apt-get", "update"], check=False)
    hrun(["apt-get", "install", "-y", dest])
    os.remove(dest)
    return "Telepítve."


def op_debremove(r):
    if r.get("kind") not in ("teamviewer", "rustdesk"):
        raise RuntimeError("Ismeretlen csomag.")
    hrun(["apt-get", "remove", "-y", r["kind"]])
    return "Eltávolítva."


HOST_RE = re.compile(r"[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")


def op_chrony(r):
    servers = r.get("servers") or []
    if not servers or not all(HOST_RE.fullmatch(s) for s in servers):
        raise RuntimeError("Érvénytelen időszerver-lista.")
    hrun(["apt-get", "update"], check=False)
    hrun(["apt-get", "install", "-y", "chrony"])
    os.makedirs("/etc/chrony/sources.d", exist_ok=True)
    lines = [("pool" if "pool" in s else "server") + f" {s} iburst" for s in servers]
    put("/etc/chrony/sources.d/ciszterci.sources", "# Ciszterci Admin\n" + "\n".join(lines) + "\n", 0o644)
    conf = "/etc/chrony/chrony.conf"
    try:
        with open(conf, encoding="utf-8") as f:
            txt = f.read()
        if "sourcedir /etc/chrony/sources.d" not in txt:
            with open(conf, "a", encoding="utf-8") as f:
                f.write("\nsourcedir /etc/chrony/sources.d\n")
            hlog("A chrony.conf kiegészítve a sources.d könyvtárral.")
    except OSError:
        pass
    hrun(["systemctl", "enable", "chrony"])
    hrun(["systemctl", "restart", "chrony"])
    hrun(["chronyc", "reload", "sources"], check=False)
    time.sleep(2)
    hrun(["chronyc", "makestep"], check=False)
    return "Az internetes időszinkron be van állítva."


def op_chrony_ctl(r):
    if r.get("action") == "enable":
        hrun(["systemctl", "enable", "--now", "chrony"])
        return "Az internetes időszinkron bekapcsolva."
    if r.get("action") == "disable":
        hrun(["systemctl", "disable", "--now", "chrony"])
        return "Az internetes időszinkron kikapcsolva."
    raise RuntimeError("Ismeretlen művelet.")


def op_time(r):
    dt = r.get("datetime", "")
    try:
        datetime.datetime.strptime(dt, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        raise RuntimeError("Érvénytelen dátum/idő.")
    hrun(["systemctl", "stop", "chrony"], check=False)
    hrun(["timedatectl", "set-ntp", "false"], check=False)
    hrun(["timedatectl", "set-time", dt])
    return "Az idő beállítva. (Az internetes szinkron, ha be volt kapcsolva, újraindításkor visszaáll.)"


# ------------------------------------------------------- Tartományba léptetés (AD / Samba DC)
# realmd + adcli + SSSD. A belépés a root segédben fut: ellenőrzött mezőket kap (gépnév, tartomány,
# felhasználó, jelszó), a jelszót a realm join stdin-jén keresztül adja át, és nem naplózza.
AD_HOST_RE = re.compile(r"[a-z0-9]([a-z0-9-]{0,13}[a-z0-9])?")                 # NetBIOS-korlát: max. 15
AD_DOM_RE = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+")
AD_USER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
AD_PKGS = ["realmd", "sssd", "sssd-ad", "sssd-tools", "libnss-sss", "libpam-sss", "adcli",
           "samba-common-bin", "krb5-user", "libpam-modules", "sudo"]
# Kilépés után eltávolított csomagok (a libpam-modules lényeges rendszercsomag, azt nem töröljük)
AD_PURGE_PKGS = ["realmd", "sssd", "sssd-ad", "sssd-tools", "libnss-sss", "libpam-sss",
                 "adcli", "samba-common-bin", "krb5-user"]
SSSD_CONF = "/etc/sssd/sssd.conf"
AD_SUDOERS = "/etc/sudoers.d/ad-admins"
AD_MKHOME_PROFILE = "/usr/share/pam-configs/mkhomedir"


AD_DIAG = ""          # a legutóbbi állapotlekérdezés diagnosztikája (a GUI a Naplóba írja)


def ad_krb5_realm():
    """A /etc/krb5.conf default_realm értéke (a fájl mindenki számára olvasható)."""
    try:
        with open("/etc/krb5.conf", encoding="utf-8", errors="replace") as f:
            m = re.search(r"^\s*default_realm\s*=\s*(\S+)", f.read(), re.M)
        return m.group(1) if m else None
    except OSError:
        return None


def ad_info():
    """A gép tartományi állapota; None, ha nincs tartományban.
    Elsődleges forrás: `realm list`. Ha az nem futtatható vagy hibával tér vissza (pl. normál felhasználóként
    nincs D-Bus/polkit jogosultság), tartalék: nem üres gépi kulcstábla + Kerberos realm a krb5.conf-ban."""
    global AD_DIAG
    AD_DIAG = ""
    if have("realm"):
        try:
            p = subprocess.run(["realm", "list"], capture_output=True, text=True, timeout=30,
                               env=dict(os.environ, LC_ALL="C.UTF-8"))
        except (OSError, subprocess.TimeoutExpired) as e:
            AD_DIAG = f"realm list nem futtatható: {e}"
        else:
            if p.returncode == 0:
                if re.search(r"^\s*configured:\s*kerberos-member", p.stdout, re.M):
                    m = re.search(r"^\s*domain-name:\s*(\S+)", p.stdout, re.M)
                    return {"domain": (m.group(1) if m else "ismeretlen").lower()}
                AD_DIAG = f"realm list: nincs tartomány (kimenet: {p.stdout.strip()[:200]!r})"
                return None
            AD_DIAG = (f"realm list hibakód: {p.returncode}; stderr: {p.stderr.strip()[:200]!r}; "
                       f"stdout: {p.stdout.strip()[:200]!r}")
    else:
        AD_DIAG = "a realm parancs nincs telepítve"
    realm = ad_krb5_realm()
    try:
        keytab = os.path.getsize("/etc/krb5.keytab") > 8
    except OSError:
        keytab = False
    if realm and keytab:
        AD_DIAG += " | tartalék: a gépi kulcstábla és a krb5.conf alapján tagnak tűnik"
        return {"domain": realm.lower()}
    return None


def ad_clean(v, need_login=True, need_host=True):
    """Bemenet ellenőrzése és tisztítása (a GUI és a segéd is ezt használja)."""
    host = (v.get("host") or "").strip().lower()
    dom = (v.get("domain") or "").strip().lower()
    user = (v.get("user") or "").strip().split("@")[0]
    pw = v.get("password") or ""
    if need_host and not AD_HOST_RE.fullmatch(host):
        raise RuntimeError("Érvénytelen gépnév: legfeljebb 15 karakter, csak kisbetű, szám és kötőjel "
                           "lehet, kötőjellel nem kezdődhet és nem végződhet.")
    if not AD_DOM_RE.fullmatch(dom):
        raise RuntimeError("Érvénytelen tartománynév (pl. samba.lan).")
    if need_login:
        if not AD_USER_RE.fullmatch(user):
            raise RuntimeError("Add meg a tartományi felhasználónevet (domain nélkül, pl. mszabi).")
        if not pw or "\n" in pw or "\r" in pw or len(pw) > 256:
            raise RuntimeError("Add meg a tartományi felhasználó jelszavát.")
    return {"host": host, "domain": dom, "user": user, "password": pw, "sudo": bool(v.get("sudo"))}


def ad_sssd_section(path=SSSD_CONF):
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                m = re.match(r"\s*\[(domain/[^\]]+)\]", line)
                if m:
                    return m.group(1)
    except OSError:
        pass
    return None


def ad_fix_nsswitch(path="/etc/nsswitch.conf"):
    """A winbind kivétele a passwd/group sorokból, az sss biztosítása (passwd, group, shadow)."""
    with open(path, encoding="utf-8") as f:
        lines = f.read().splitlines()
    out = []
    for line in lines:
        m = re.match(r"^(passwd|group|shadow):(.*)$", line)
        if m:
            toks = m.group(2).split()
            if m.group(1) in ("passwd", "group"):
                toks = [t for t in toks if t != "winbind"]
            if "sss" not in toks:
                toks.append("sss")
            line = f"{m.group(1)}:".ljust(16) + " ".join(toks)
        out.append(line)
    put(path, "\n".join(out) + "\n", 0o644)


def ad_clear_sss_cache():
    import glob
    for pat in ("/var/lib/sss/db/*", "/var/lib/sss/mc/*"):
        for p in glob.glob(pat):
            try:
                os.remove(p)
            except OSError:
                pass


def op_ad_join(r):
    v = ad_clean(r)
    host, dom, user, pw = v["host"], v["domain"], v["user"], v["password"]
    realm, fqdn = dom.upper(), f"{host}.{dom}"
    if ad_info():
        raise RuntimeError("A gép már tagja egy tartománynak. Előbb lépj ki belőle.")

    hlog("[1/9] Csomagok telepítése…")
    hrun(["apt-get", "update"], check=False)
    hrun(["apt-get", "install", "-y"] + AD_PKGS)

    hlog("[2/9] Gépnév és /etc/hosts beállítása…")
    hrun(["hostnamectl", "set-hostname", fqdn])
    try:
        with open("/etc/hosts", encoding="utf-8") as f:
            hl = [l for l in f.read().splitlines() if not re.match(r"^127\.0\.1\.1\s", l)]
    except OSError:
        hl = ["127.0.0.1 localhost"]
    hl.append(f"127.0.1.1 {fqdn} {host}")
    put("/etc/hosts", "\n".join(hl) + "\n", 0o644)
    hrun(["timedatectl", "set-ntp", "true"], check=False)

    hlog("[3/9] DNS ellenőrzése és Kerberos beállítása…")
    if subprocess.run(["getent", "hosts", dom], stdout=subprocess.DEVNULL).returncode != 0:
        raise RuntimeError(f"A(z) {dom} nem oldható fel. A gép DNS-szervere a Samba DC legyen.")
    if os.path.exists("/etc/krb5.conf") and not os.path.exists("/etc/krb5.conf.bak-ad"):
        shutil.copy2("/etc/krb5.conf", "/etc/krb5.conf.bak-ad")
    put("/etc/krb5.conf",
        f"[libdefaults]\n    default_realm = {realm}\n    dns_lookup_realm = false\n"
        "    dns_lookup_kdc = true\n    rdns = false\n    forwardable = true\n"
        "    ticket_lifetime = 24h\n    renew_lifetime = 7d\n", 0o644)

    hlog("[4/9] Tartomány felderítése…")
    if hrun(["realm", "discover", realm], check=False) != 0:
        raise RuntimeError(f"A(z) {dom} tartomány nem található. Ellenőrizd a DNS-t (SRV rekordok: _ldap._tcp.{dom}).")

    hlog(f"[5/9] Belépés a tartományba ({user})…")
    rc = hrun(["realm", "join", "--verbose", "--membership-software=adcli", "--client-software=sssd",
               f"--user={user}", realm], check=False, stdin_text=pw)
    if rc != 0:
        raise RuntimeError("A tartományba lépés nem sikerült. Lehetséges ok: hibás jelszó, nincs jogosultság "
                           "a gép felvételére, a gép órája eltér a DC-étől (max. 5 perc), vagy DNS-hiba.")
    hrun(["realm", "permit", "--all"], check=False)

    hlog("[6/9] SSSD beállítása…")
    sec = ad_sssd_section()
    if not sec:
        raise RuntimeError(f"Nem találom a domain szekciót a(z) {SSSD_CONF} fájlban.")
    ini_set(SSSD_CONF, sec, {
        "use_fully_qualified_names": "False",
        "fallback_homedir": "/home/%d/%u",
        "default_shell": "/bin/bash",
        "ad_gpo_access_control": "permissive",
        "krb5_ccname_template": "FILE:%d/krb5cc_%U_XXXXXX",
        "ad_hostname": fqdn,
        "cache_credentials": "True",
        "krb5_store_password_if_offline": "True"})
    os.chmod(SSSD_CONF, 0o600)

    hlog("[7/9] NSS és PAM (home könyvtár automatikus létrehozása)…")
    ad_fix_nsswitch()
    put(AD_MKHOME_PROFILE,
        "Name: Create home directory on login\nDefault: yes\nPriority: 900\nSession-Type: Additional\n"
        "Session:\n\trequired\tpam_mkhomedir.so umask=0077 skel=/etc/skel\n", 0o644)
    try:
        with open("/etc/pam.d/common-session", encoding="utf-8") as f:
            cs = [l for l in f.read().splitlines() if "pam_mkhomedir.so" not in l]
        put("/etc/pam.d/common-session", "\n".join(cs) + "\n", 0o644)
    except OSError:
        pass
    hrun(["pam-auth-update", "--enable", "sss", "mkhomedir", "--force"], check=False)

    hlog("[8/9] Sudo jogosultság…")
    for old in ("/etc/sudoers.d/domain_admins", AD_SUDOERS):
        try:
            os.remove(old)
        except OSError:
            pass
    if v["sudo"]:
        txt = ("%domain\\ admins ALL=(ALL:ALL) ALL\n%Domain\\ Admins ALL=(ALL:ALL) ALL\n"
               f"{user} ALL=(ALL:ALL) ALL\n")
        tmp = "/run/ciszterci-sudoers.tmp"
        put(tmp, txt, 0o440)
        try:
            hrun(["visudo", "-cf", tmp])
            put(AD_SUDOERS, txt, 0o440)
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass

    hlog("[9/9] SSSD újraindítása tiszta gyorsítótárral…")
    hrun(["systemctl", "stop", "sssd"], check=False)
    ad_clear_sss_cache()
    hrun(["systemctl", "enable", "sssd"], check=False)
    hrun(["systemctl", "start", "sssd"])
    time.sleep(3)
    if hrun(["id", user], check=False) != 0:
        return (f"A gép bekerült a tartományba, de a(z) {user} felhasználó még nem található. "
                "Indítsd újra a gépet, és ha a bejelentkezés nem megy, nézd meg: journalctl -u sssd", None)
    return (f"Sikeres tartományba léptetés: {fqdn} ({realm}). Indítsd újra a gépet, utána a tartományi "
            "felhasználóval jelentkezhetsz be (felhasználónév domain nélkül).", None)


def op_ad_leave(r):
    info = ad_info()
    if not info:
        raise RuntimeError("A gép nem tagja tartománynak.")
    dom = info["domain"]
    removed = False
    if r.get("remove_account"):
        v = ad_clean(r, need_host=False)
        hlog("A gépfiók törlése az AD-ból…")
        rc = hrun(["realm", "leave", "--remove", f"--user={v['user']}", dom], check=False, stdin_text=v["password"])
        removed = rc == 0
        if not removed:
            hlog("A gépfiókot nem sikerült törölni (jogosultság/jelszó?), helyi kilépés következik.")
    if not removed:
        hrun(["realm", "leave", dom])
    for f in (AD_SUDOERS, "/etc/sudoers.d/domain_admins"):
        try:
            os.remove(f)
        except OSError:
            pass
    hrun(["systemctl", "stop", "sssd"], check=False)
    ad_clear_sss_cache()
    # A gépfiók kulcstáblája a kilépés után értelmetlen (és a GUI tartalék-felismerését is megzavarná).
    try:
        os.remove("/etc/krb5.keytab")
    except OSError:
        pass

    hlog("Tartományi csomagok eltávolítása (purge)…")
    purged = hrun(["apt-get", "remove", "--purge", "-y"] + AD_PURGE_PKGS, check=False) == 0
    msg = f"A gép kilépett a(z) {dom} tartományból."
    if not removed:
        msg += " A gépfiók az AD-ban megmaradt (a tartomány adminisztrátora törölheti)."
    if purged:
        msg += " A tartományi csomagok eltávolítva."
    else:
        msg += " A csomagok eltávolítása nem sikerült (részletek a Naplóban)."
    return msg + " A gépnév változatlan maradt."


# ------------------------------------------------------------------ WireGuard
# A profilok az /etc/wireguard/<név>.conf fájlokban vannak (root:root, 0600), a kapcsolást
# a wg-quick végzi. A root segéd a GUI-tól NEM nyers konfigot fogad (abban PostUp/PreUp
# parancsok lehetnének), hanem ellenőrzött mezőket, és abból maga állítja össze a fájlt.
WG_DIR = "/etc/wireguard"
WG_NAME_RE = re.compile(r"[A-Za-z0-9_=+.-]{1,15}")      # Linux interfésznév-korlát
WG_KEY_RE = re.compile(r"[A-Za-z0-9+/]{43}=")
WG_IFACE_KEYS = {"privatekey", "address", "dns", "mtu"}
WG_PEER_KEYS = {"publickey", "presharedkey", "endpoint", "allowedips", "persistentkeepalive"}


def wg_key_ok(k):
    if not WG_KEY_RE.fullmatch(k or ""):
        return False
    try:
        return len(base64.b64decode(k, validate=True)) == 32
    except ValueError:
        return False


def wg_split(s):
    return [x for x in re.split(r"[\s,;]+", (s or "").strip()) if x]


def wg_pubkey(priv):
    """Kliens nyilvános kulcs a privátból (a wg pubkey stdin-ről olvas, a kulcs nem kerül parancssorba)."""
    if not wg_key_ok(priv):
        return ""
    try:
        r = subprocess.run(["wg", "pubkey"], input=priv + "\n", capture_output=True, text=True, timeout=10)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


def wg_active(name):
    """Fel van-e hozva a profil WireGuard-interfésze (root nélkül is kiolvasható)."""
    try:
        with open(f"/sys/class/net/{name}/uevent") as f:
            return "DEVTYPE=wireguard" in f.read()
    except OSError:
        return False


def wg_parse_text(text):
    iface, peers, cur = {}, [], None
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        low = line.lower()
        if low == "[interface]":
            cur = iface
        elif low == "[peer]":
            cur = {}
            peers.append(cur)
        elif low.startswith("["):
            cur = {}                                  # ismeretlen szakasz: eldobjuk
        elif "=" in line and cur is not None:
            k, v = line.split("=", 1)
            cur.setdefault(k.strip().lower(), []).append(v.strip())
    return iface, peers


def wg_fields(iface, peers):
    """Az űrlapmezők + az 'extra' (nem támogatott) kulcsok listája. simple=True: itt szerkeszthető."""
    def j(d, k):
        return ", ".join(x for v in d.get(k, []) for x in wg_split(v))

    def first(d, k):
        return (d.get(k) or [""])[0]
    p = peers[0] if peers else {}
    extra = sorted(set(iface) - WG_IFACE_KEYS) + sorted(set(p) - WG_PEER_KEYS)
    if len(peers) > 1:
        extra.append("további [Peer] szakaszok")
    out = {"private_key": first(iface, "privatekey"), "address": j(iface, "address"),
           "dns": j(iface, "dns"), "mtu": first(iface, "mtu"),
           "server_pub": first(p, "publickey"), "psk": first(p, "presharedkey"),
           "endpoint": first(p, "endpoint"), "allowed": j(p, "allowedips"),
           "keepalive": first(p, "persistentkeepalive")}
    out["simple"] = len(peers) == 1 and not extra
    return out, extra


def wg_endpoint_ok(e):
    m = re.fullmatch(r"\[([0-9A-Fa-f:.]+)\]:([0-9]{1,5})", e)
    if m:
        host, port = m.groups()
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            return False
    else:
        if e.count(":") != 1:
            return False
        host, port = e.split(":")
        if not HOST_RE.fullmatch(host) or not re.fullmatch(r"[0-9]{1,5}", port):
            return False
    return 1 <= int(port) <= 65535


def wg_validate(f, need_priv=True):
    """Az űrlap ellenőrzése és normalizálása. Hibánál RuntimeError (magyar üzenettel)."""
    o = {}
    pk = (f.get("private_key") or "").strip()
    if (pk or need_priv) and not wg_key_ok(pk):
        raise RuntimeError("Érvénytelen kliens privát kulcs (44 karakteres base64 kulcs kell).")
    o["private_key"] = pk
    sp = (f.get("server_pub") or "").strip()
    if not wg_key_ok(sp):
        raise RuntimeError("Érvénytelen szerver nyilvános kulcs.")
    o["server_pub"] = sp
    psk = (f.get("psk") or "").strip()
    if psk and not wg_key_ok(psk):
        raise RuntimeError("Érvénytelen előmegosztott kulcs.")
    o["psk"] = psk
    try:
        o["address"] = [str(ipaddress.ip_interface(a)) for a in wg_split(f.get("address"))]
    except ValueError:
        raise RuntimeError("Érvénytelen kliens cím (pl. 10.8.0.2/32).") from None
    if not o["address"]:
        raise RuntimeError("Add meg a kliens címét (pl. 10.8.0.2/32).")
    try:
        o["allowed"] = [str(ipaddress.ip_network(a, strict=False)) for a in wg_split(f.get("allowed"))]
    except ValueError:
        raise RuntimeError("Érvénytelen az engedélyezett IP-k listája (pl. 10.8.0.0/24 vagy 0.0.0.0/0, ::/0).") from None
    if not o["allowed"]:
        raise RuntimeError("Add meg az engedélyezett IP-ket (pl. 10.8.0.0/24).")
    dns = []
    for d in wg_split(f.get("dns")):
        try:
            dns.append(str(ipaddress.ip_address(d)))
        except ValueError:
            if not HOST_RE.fullmatch(d):
                raise RuntimeError(f"Érvénytelen DNS-bejegyzés: {d}") from None
            dns.append(d)
    o["dns"] = dns
    ep = (f.get("endpoint") or "").strip()
    if not wg_endpoint_ok(ep):
        raise RuntimeError("Érvénytelen szerver-végpont (host:port, pl. vpn.example.hu:51820).")
    o["endpoint"] = ep
    mtu = str(f.get("mtu") or "").strip()
    if mtu and not (re.fullmatch(r"[0-9]{3,4}", mtu) and 576 <= int(mtu) <= 9000):
        raise RuntimeError("Érvénytelen MTU (576–9000).")
    o["mtu"] = mtu
    ka = str(f.get("keepalive") or "").strip()
    if ka and not (re.fullmatch(r"[0-9]{1,5}", ka) and int(ka) <= 65535):
        raise RuntimeError("Érvénytelen keepalive érték.")
    o["keepalive"] = "" if ka in ("", "0") else ka
    return o


def wg_render_conf(o):
    lines = ["# Ciszterci Admin – WireGuard profil", "[Interface]",
             f"PrivateKey = {o['private_key']}", f"Address = {', '.join(o['address'])}"]
    if o["dns"]:
        lines.append(f"DNS = {', '.join(o['dns'])}")
    if o["mtu"]:
        lines.append(f"MTU = {o['mtu']}")
    lines += ["", "[Peer]", f"PublicKey = {o['server_pub']}"]
    if o["psk"]:
        lines.append(f"PresharedKey = {o['psk']}")
    lines.append(f"Endpoint = {o['endpoint']}")
    lines.append(f"AllowedIPs = {', '.join(o['allowed'])}")
    if o["keepalive"]:
        lines.append(f"PersistentKeepalive = {o['keepalive']}")
    return "\n".join(lines) + "\n"


def put_secret(path, data):
    """Titkos fájl írása: a tartalom sosem kerül világ által olvasható fájlba."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    try:
        os.remove(tmp)
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(data)
    os.replace(tmp, path)


def wg_read_profile(path):
    with open(path, encoding="utf-8", errors="replace") as fh:
        iface, peers = wg_parse_text(fh.read(1 << 20))
    out, extra = wg_fields(iface, peers)
    out["extra"] = extra
    return out


def wg_autostart_on(name):
    try:
        return subprocess.run(["systemctl", "is-enabled", "--quiet", f"wg-quick@{name}"]).returncode == 0
    except FileNotFoundError:
        return False


def wg_collect():
    """A profilok listája a GUI-nak. Privát kulcs és PSK soha nem hagyja el a segédet."""
    out = []
    try:
        names = sorted(fn[:-5] for fn in os.listdir(WG_DIR) if fn.endswith(".conf"))
    except OSError:
        return out
    for n in names:
        if not WG_NAME_RE.fullmatch(n):
            continue
        try:
            info = wg_read_profile(f"{WG_DIR}/{n}.conf")
        except OSError:
            continue
        priv, psk = info.pop("private_key", ""), info.pop("psk", "")
        info.update(name=n, has_psk=bool(psk), client_pub=wg_pubkey(priv), autostart=wg_autostart_on(n))
        out.append(info)
    return out


def wg_need_tools():
    if not (have("wg") and have("wg-quick")):
        raise RuntimeError("A WireGuard eszközök nincsenek telepítve (wireguard-tools).")


def wg_profile(r, must_exist=True):
    name = r.get("name", "")
    if not WG_NAME_RE.fullmatch(name):
        raise RuntimeError("Érvénytelen profilnév (1–15 karakter: betű, szám, _ = + . -).")
    path = f"{WG_DIR}/{name}.conf"
    if must_exist and not os.path.isfile(path):
        raise RuntimeError(f"Nincs ilyen profil: {name}")
    return name, path


def op_wg_list(r):
    return "A lista frissítve.", wg_collect()


def op_wg_save(r):
    wg_need_tools()
    name, path = wg_profile(r, must_exist=False)
    form = dict(r)
    if r.get("edit"):
        name, path = wg_profile(r)
        old = wg_read_profile(path)
        if not old["simple"]:
            raise RuntimeError("Összetett profil (több peer vagy egyéb beállítás), itt nem szerkeszthető.")
        if wg_active(name):
            raise RuntimeError("Szerkesztés előtt kapcsold ki a VPN-t.")
        if not (r.get("private_key") or "").strip():
            form["private_key"] = old["private_key"]
        if not (r.get("psk") or "").strip():
            form["psk"] = "" if r.get("psk_clear") else old["psk"]
    else:
        if os.path.exists(path):
            raise RuntimeError(f"Már van ilyen nevű profil: {name}")
        if os.path.exists(f"/sys/class/net/{name}"):
            raise RuntimeError(f"Ilyen nevű hálózati eszköz már létezik: {name}")
    o = wg_validate(form)
    os.makedirs(WG_DIR, exist_ok=True)
    os.chmod(WG_DIR, 0o700)
    put_secret(path, wg_render_conf(o))
    hlog(f"Profil mentve: {path}")
    note = "" if r.get("edit") else vpn_first_setup()
    return f"Profil mentve: {name}." + note, wg_collect()


def op_wg_up(r):
    wg_need_tools()
    name, path = wg_profile(r)
    if wg_active(name):
        return "Már csatlakozva.", wg_collect()
    if wg_read_profile(path)["dns"] and not have("resolvconf"):
        # A wg-quick a DNS beállításához resolvconfot használ: első használatkor pótoljuk.
        hlog("A profil DNS-t állít be, de a resolvconf hiányzik: az openresolv telepítése…")
        hrun(["apt-get", "update"], check=False)
        hrun(["apt-get", "install", "-y", "openresolv"])
        if not have("resolvconf"):
            raise RuntimeError("Az openresolv telepítése után sem található a resolvconf.")
    hrun(["wg-quick", "up", name])
    return f"A VPN csatlakozott: {name}", wg_collect()


def op_wg_down(r):
    wg_need_tools()
    name, _path = wg_profile(r)
    if not wg_active(name):
        return "Már le van kapcsolva.", wg_collect()
    hrun(["wg-quick", "down", name])
    return f"A VPN lekapcsolva: {name}", wg_collect()


def op_wg_delete(r):
    name, path = wg_profile(r)
    if wg_active(name):
        hrun(["wg-quick", "down", name], check=False)
    hrun(["systemctl", "disable", f"wg-quick@{name}"], check=False)
    os.remove(path)
    return f"Profil törölve: {name}", wg_collect()


def op_wg_autostart(r):
    name, _path = wg_profile(r)
    if r.get("action") not in ("enable", "disable"):
        raise RuntimeError("Ismeretlen művelet.")
    hrun(["systemctl", r["action"], f"wg-quick@{name}"])
    return ("Indítás rendszerindításkor: bekapcsolva." if r["action"] == "enable"
            else "Indítás rendszerindításkor: kikapcsolva."), wg_collect()


# ------------------------------------------------------- Mappamegosztás (Samba / SMB)
# A megosztásokat egy saját fájl (SHARE_CONF) tartalmazza, amit az smb.conf végéről húzunk be (include),
# így az smb.conf többi része érintetlen marad. A root segéd minden mezőt ellenőriz, mentés előtt
# testparm-mal kipróbálja a konfigurációt, hibánál visszaállítja az előzőt.
SMB_CONF = "/etc/samba/smb.conf"
SHARE_CONF = "/etc/samba/ciszterci-shares.conf"
SHARE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,31}")
SHARE_RESERVED = {"global", "homes", "printers", "print$", "ipc$"}
SHARE_ROOTS = ("/home", "/srv", "/mnt", "/media", "/opt", "/data", "/shares")
SHARE_MODES = ("users", "guest_ro", "guest_rw")
UNIX_NAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,31}")
SHARE_BAD_CHARS = re.compile(r"[\x00-\x1f\x7f%]")


def share_path_ok(rp):
    """Csak a megengedett gyökerek alatti mappa osztható meg (maga a gyökér nem)."""
    return any(rp.startswith(r + "/") for r in SHARE_ROOTS)


def share_need():
    if not (have("smbd") and have("smbpasswd")):
        raise RuntimeError("A Samba nincs telepítve (samba csomag).")


def share_unix_user(name):
    """Rendes (nem rendszer-) felhasználó: uid 1000–59999."""
    if not isinstance(name, str) or not UNIX_NAME_RE.fullmatch(name):
        raise RuntimeError(f"Érvénytelen felhasználónév: {name}")
    try:
        u = pwd.getpwnam(name)
    except KeyError:
        raise RuntimeError(f"Nincs ilyen felhasználó: {name}")
    if not 1000 <= u.pw_uid < 60000:
        raise RuntimeError(f"Rendszerfelhasználó nem használható: {name}")
    return u


def share_principal(p):
    """Felhasználó vagy @csoport ellenőrzése a hozzáférési listához."""
    if isinstance(p, str) and p.startswith("@"):
        g = p[1:]
        if not UNIX_NAME_RE.fullmatch(g):
            raise RuntimeError(f"Érvénytelen csoportnév: {g}")
        try:
            gr = grp.getgrnam(g)
        except KeyError:
            raise RuntimeError(f"Nincs ilyen csoport: {g}")
        if gr.gr_gid == 0:
            raise RuntimeError("A root csoport nem használható.")
        return p
    share_unix_user(p)
    return p


def share_path(p):
    if not isinstance(p, str) or not p.startswith("/") or len(p) > 1000 or SHARE_BAD_CHARS.search(p):
        raise RuntimeError("Érvénytelen mappa-útvonal.")
    rp = os.path.realpath(p)
    if SHARE_BAD_CHARS.search(rp) or not os.path.isdir(rp):
        raise RuntimeError(f"A mappa nem létezik vagy nem használható: {p}")
    if not share_path_ok(rp):
        raise RuntimeError("Biztonsági okból csak a /home, /srv, /mnt, /media, /opt, /data és /shares "
                           "alatti mappa osztható meg (maga ez a könyvtár nem).")
    return rp


def share_main_names():
    """Az smb.conf saját szakaszainak nevei (hogy ne ütközzünk velük)."""
    try:
        with open(SMB_CONF, encoding="utf-8", errors="replace") as f:
            return {m.group(1).strip().lower() for m in re.finditer(r"^\s*\[([^\]]+)\]", f.read(), re.M)}
    except OSError:
        return set()


def share_read():
    """A kezelt megosztások beolvasása a SHARE_CONF-ból."""
    raw, cur = [], None
    try:
        with open(SHARE_CONF, encoding="utf-8") as f:
            for line in f:
                t = line.strip()
                if not t or t[0] in "#;":
                    continue
                m = re.fullmatch(r"\[([^\]]+)\]", t)
                if m:
                    cur = {"name": m.group(1), "kv": {}}
                    raw.append(cur)
                elif cur is not None and "=" in t:
                    k, v = t.split("=", 1)
                    cur["kv"][k.strip().lower()] = v.strip()
    except OSError:
        return []

    def split(s):
        return [x for x in re.split(r"[,\s]+", s or "") if x]
    out = []
    for c in raw:
        kv = c["kv"]
        guest = kv.get("guest ok", "no").lower() == "yes"
        ro = kv.get("read only", "yes").lower() != "no"
        wl = split(kv.get("write list"))
        if guest and not ro:
            mode, users = "guest_rw", []
        elif guest:
            mode, users = "guest_ro", [{"name": u, "rw": True} for u in wl]
        else:
            mode, users = "users", [{"name": u, "rw": u in wl} for u in split(kv.get("valid users"))]
        out.append({"name": c["name"], "path": kv.get("path", ""), "comment": kv.get("comment", ""),
                    "mode": mode, "users": users, "force_user": kv.get("force user", ""),
                    "available": kv.get("available", "yes").lower() != "no"})
    return out


def share_render(shares):
    lines = ["# Ciszterci Admin – kezelt megosztások. Kézzel ne szerkeszd: a program felülírja.", ""]
    for s in shares:
        lines.append(f"[{s['name']}]")
        lines.append(f"   path = {s['path']}")
        if s.get("comment"):
            lines.append(f"   comment = {s['comment']}")
        lines.append("   browseable = yes")
        lines.append("   available = " + ("yes" if s.get("available", True) else "no"))
        writers = [u["name"] for u in s["users"] if u["rw"]]
        if s["mode"] == "guest_rw":
            lines += ["   guest ok = yes", "   read only = no"]
        elif s["mode"] == "guest_ro":
            lines += ["   guest ok = yes", "   read only = yes"]
            if writers:
                lines.append("   write list = " + ", ".join(writers))
        else:
            lines += ["   guest ok = no", "   read only = yes",
                      "   valid users = " + ", ".join(u["name"] for u in s["users"])]
            if writers:
                lines.append("   write list = " + ", ".join(writers))
        if s.get("force_user"):
            lines.append(f"   force user = {s['force_user']}")
        lines += ["   create mask = 0664", "   directory mask = 0775", ""]
    return "\n".join(lines)


def share_ensure_include():
    try:
        with open(SMB_CONF, encoding="utf-8") as f:
            txt = f.read()
    except OSError:
        raise RuntimeError(f"Nem található: {SMB_CONF}")
    if not os.path.exists(SHARE_CONF):
        put(SHARE_CONF, share_render([]), 0o644)
    if re.search(rf"^\s*include\s*=\s*{re.escape(SHARE_CONF)}\s*$", txt, re.M):
        return
    if not os.path.exists(SMB_CONF + ".ciszterci-orig"):
        shutil.copy2(SMB_CONF, SMB_CONF + ".ciszterci-orig")
    with open(SMB_CONF, "a", encoding="utf-8") as f:
        f.write(f"\n# Ciszterci Admin: kezelt megosztások\ninclude = {SHARE_CONF}\n")
    hlog("Az smb.conf kiegészítve a kezelt megosztások fájljával.")


def share_write(shares):
    """Beírja a listát, kipróbálja testparm-mal, újratölti a Sambát; hibánál visszaállítja az előzőt."""
    share_ensure_include()
    try:
        with open(SHARE_CONF, encoding="utf-8") as f:
            old = f.read()
    except OSError:
        old = None
    put(SHARE_CONF, share_render(shares), 0o644)
    if have("testparm"):
        r = subprocess.run(["testparm", "-s", SMB_CONF], capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, env=dict(os.environ, LC_ALL="C.UTF-8"))
        if r.returncode != 0:
            if old is None:
                os.remove(SHARE_CONF)
            else:
                put(SHARE_CONF, old, 0o644)
            tail = " ".join((r.stderr or r.stdout).strip().splitlines()[-3:])
            raise RuntimeError("A Samba nem fogadta el a beállítást, az előző állapot visszaállt. " + tail)
    if svc_active("smbd"):
        hrun(["smbcontrol", "smbd", "reload-config"], check=False)
    else:
        hrun(["systemctl", "enable", "--now", "smbd"], check=False)


def share_guest_warn():
    try:
        r = subprocess.run(["testparm", "-s", "--parameter-name=map to guest", SMB_CONF],
                           capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    v = r.stdout.strip().lower()
    if r.returncode == 0 and v and "bad user" not in v:
        return (" Figyelem: az smb.conf-ban a 'map to guest' nem 'Bad User', ezért egyes (pl. Windows) "
                "gépek nem fogják elérni a jelszó nélküli megosztást.")
    return ""


def share_collect():
    """A GUI-nak szóló teljes állapot: megosztások, felhasználók, Samba-jelszavak, csatlakozott gépek."""
    users = sorted(u.pw_name for u in pwd.getpwall() if 1000 <= u.pw_uid < 60000)
    groups = sorted(g.gr_name for g in grp.getgrall() if 1000 <= g.gr_gid < 60000)
    smb_users = []
    if have("pdbedit"):
        try:
            r = subprocess.run(["pdbedit", "-L"], capture_output=True, text=True,
                               stdin=subprocess.DEVNULL, timeout=15)
            if r.returncode == 0:
                smb_users = sorted(l.split(":", 1)[0] for l in r.stdout.splitlines() if ":" in l)
        except (OSError, subprocess.TimeoutExpired):
            pass
    shares = share_read()
    for s in shares:
        try:
            s["path_ok"] = os.path.isdir(s["path"])
            s["owner"] = pwd.getpwuid(os.stat(s["path"]).st_uid).pw_name
        except (OSError, KeyError):
            s["path_ok"], s["owner"] = False, ""
    sessions = ""
    if have("smbstatus"):
        try:
            r = subprocess.run(["smbstatus", "-b"], capture_output=True, text=True,
                               stdin=subprocess.DEVNULL, timeout=15)
            sessions = r.stdout.strip() if r.returncode == 0 else ""
        except (OSError, subprocess.TimeoutExpired):
            pass
    return {"shares": shares, "users": users, "groups": groups, "smb_users": smb_users,
            "sessions": sessions, "running": svc_active("smbd")}


def share_find(name):
    if not isinstance(name, str) or not SHARE_NAME_RE.fullmatch(name):
        raise RuntimeError("Érvénytelen megosztásnév.")
    shares = share_read()
    cur = next((s for s in shares if s["name"].lower() == name.lower()), None)
    if cur is None:
        raise RuntimeError(f"Nincs ilyen megosztás: {name}")
    return shares, cur


def op_share_setup(r):
    share_need()
    share_ensure_include()
    hrun(["systemctl", "enable", "--now", "smbd"], check=False)
    hrun(["systemctl", "enable", "--now", "nmbd"], check=False)
    return "A Samba be van állítva.", share_collect()


def op_share_list(r):
    return "A lista frissítve.", share_collect()


def op_share_restart(r):
    share_need()
    hrun(["systemctl", "restart", "smbd"])
    hrun(["systemctl", "restart", "nmbd"], check=False)
    return "A Samba újraindítva.", share_collect()


def op_share_save(r):
    share_need()
    name = r.get("name", "")
    if not isinstance(name, str) or not SHARE_NAME_RE.fullmatch(name) or name.lower() in SHARE_RESERVED:
        raise RuntimeError("Érvénytelen megosztásnév (1–32 karakter: betű, szám, _ . -).")
    edit = bool(r.get("edit"))
    shares = share_read()
    cur = next((s for s in shares if s["name"].lower() == name.lower()), None)
    if edit and cur is None:
        raise RuntimeError(f"Nincs ilyen megosztás: {name}")
    if not edit:
        if cur is not None:
            raise RuntimeError(f"Már van ilyen nevű megosztás: {name}")
        if name.lower() in share_main_names():
            raise RuntimeError(f"Az smb.conf-ban már van ilyen nevű szakasz: {name}")
    rp = share_path(r.get("path"))
    mode = r.get("mode")
    if mode not in SHARE_MODES:
        raise RuntimeError("Ismeretlen hozzáférési mód.")
    comment = SHARE_BAD_CHARS.sub("", str(r.get("comment") or "")).strip()[:120]
    users, seen = [], set()
    for u in (r.get("users") or [])[:64]:
        n = share_principal(str(u.get("name", "")))
        if n not in seen:
            seen.add(n)
            users.append({"name": n, "rw": bool(u.get("rw"))})
    if mode == "users" and not users:
        raise RuntimeError("Adj meg legalább egy felhasználót, vagy válassz jelszó nélküli hozzáférést.")
    if mode == "guest_rw":
        users = []
    elif mode == "guest_ro":
        users = [u for u in users if u["rw"]]
    force = ""
    if r.get("force_owner"):
        try:
            own = pwd.getpwuid(os.stat(rp).st_uid)
        except KeyError:
            own = None
        if own is None or not 1000 <= own.pw_uid < 60000:
            raise RuntimeError("A mappa tulajdonosa nem rendes felhasználó (pl. root), ezért a „tulajdonos "
                               "nevében” opció nem használható: kapcsold ki, vagy add át a mappát egy felhasználónak.")
        force = own.pw_name
    entry = {"name": name if cur is None else cur["name"], "path": rp, "comment": comment, "mode": mode,
             "users": users, "force_user": force, "available": bool(r.get("available", True))}
    if cur is None:
        shares.append(entry)
    else:
        shares[shares.index(cur)] = entry
    share_write(shares)
    note = share_guest_warn() if mode != "users" else ""
    data = share_collect()
    miss = [u["name"] for u in users if not u["name"].startswith("@") and u["name"] not in data["smb_users"]]
    if miss:
        note += " Figyelem: nincs Samba-jelszavuk, ezért nem tudnak belépni: " + ", ".join(miss) + "."
    return f"Megosztás mentve: {name}." + note, data


def op_share_delete(r):
    share_need()
    shares, cur = share_find(r.get("name"))
    share_write([s for s in shares if s is not cur])
    hrun(["smbcontrol", "smbd", "close-share", cur["name"]], check=False)
    return f"A megosztás megszüntetve: {cur['name']}. A mappa és a fájlok érintetlenek.", share_collect()


def op_share_toggle(r):
    share_need()
    shares, cur = share_find(r.get("name"))
    cur["available"] = bool(r.get("available"))
    share_write(shares)
    if not cur["available"]:
        hrun(["smbcontrol", "smbd", "close-share", cur["name"]], check=False)
    return (f"Megosztás {'újra elérhető' if cur['available'] else 'szüneteltetve'}: {cur['name']}",
            share_collect())


def op_share_pw(r):
    share_need()
    u = share_unix_user(r.get("user"))
    pw = r.get("password")
    if not isinstance(pw, str) or not 6 <= len(pw) <= 128 or re.search(r"[\x00-\x1f\x7f]", pw):
        raise RuntimeError("A jelszó 6–128 karakter lehet, vezérlőkarakter nélkül.")
    hrun(["smbpasswd", "-s", "-a", u.pw_name], stdin_text=pw + "\n" + pw)
    return f"A(z) {u.pw_name} Samba-jelszava beállítva.", share_collect()


def op_share_pwdel(r):
    share_need()
    u = share_unix_user(r.get("user"))
    hrun(["smbpasswd", "-x", u.pw_name])
    return f"A(z) {u.pw_name} Samba-hozzáférése törölve (a megosztások listáin megmarad a neve).", share_collect()


# ------------------------------------------------------------ csomagkezelő (apt + Flatpak)
PM_APT_RE = re.compile(r"^[a-z0-9][a-z0-9+.\-]{0,127}$")
PM_FP_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]{0,200}$")           # tároló neve / alkalmazásazonosító
PM_FP_ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_\-]*(\.[A-Za-z0-9_\-]+)+$")
PM_APT_OPTS = ["-y", "-o", "Dpkg::Options::=--force-confdef", "-o", "Dpkg::Options::=--force-confold"]
PM_HIDE_RE = re.compile(r"(-dev|-dbg|-dbgsym|-doc)$|^lib(?!reoffice)")
FLATHUB_URL = "https://dl.flathub.org/repo/flathub.flatpakrepo"
PM_APT_COLOR, PM_FP_COLOR = "#A80030", "#2E6DB4"


def pm_has_flatpak():
    return shutil.which("flatpak") is not None


def pm_fp_remote_add():
    hrun(["flatpak", "remote-add", "--system", "--if-not-exists", "flathub", FLATHUB_URL])


def op_pm_refresh(r):
    hrun(["apt-get", "update"])
    if pm_has_flatpak():
        hrun(["flatpak", "update", "--system", "--appstream"], check=False)
    return "A csomaglisták frissítve."


def op_pm_upgrade(r):
    hrun(["apt-get", "update"])
    hrun(["apt-get", "full-upgrade"] + PM_APT_OPTS)
    if pm_has_flatpak():
        hrun(["flatpak", "update", "--system", "-y", "--noninteractive"])
    return "A rendszer frissítve (apt és Flatpak)."


def op_pm_install(r):
    src, name = r.get("source"), str(r.get("id", ""))
    if src == "apt":
        if not PM_APT_RE.match(name):
            raise RuntimeError("Érvénytelen csomagnév.")
        hrun(["apt-get", "update"], check=False)
        hrun(["apt-get", "install"] + PM_APT_OPTS + [name])
        return f"Telepítve (apt): {name}"
    if src == "flatpak":
        remote = str(r.get("remote") or "flathub")
        if not (PM_FP_ID_RE.match(name) and PM_FP_RE.match(remote)):
            raise RuntimeError("Érvénytelen Flatpak-azonosító vagy tároló.")
        if not pm_has_flatpak():
            raise RuntimeError("A Flatpak nincs telepítve.")
        if remote == "flathub":
            pm_fp_remote_add()
        hrun(["flatpak", "install", "--system", "-y", "--noninteractive", remote, name])
        return f"Telepítve (Flatpak): {name}"
    raise RuntimeError("Ismeretlen forrás.")


def op_pm_remove(r):
    src, name = r.get("source"), str(r.get("id", ""))
    if src == "apt":
        if not PM_APT_RE.match(name):
            raise RuntimeError("Érvénytelen csomagnév.")
        rc = subprocess.run(["dpkg-query", "-W", "-f", "${Essential}", name], capture_output=True, text=True)
        if rc.stdout.strip() == "yes":
            raise RuntimeError("Ez a rendszer működéséhez nélkülözhetetlen csomag, nem távolítható el.")
        hrun(["apt-get", "remove", "-y", name])
        return f"Eltávolítva (apt): {name}"
    if src == "flatpak":
        if not PM_FP_ID_RE.match(name):
            raise RuntimeError("Érvénytelen Flatpak-azonosító.")
        hrun(["flatpak", "uninstall", "--system", "-y", "--noninteractive", name])
        return f"Eltávolítva (Flatpak): {name}"
    raise RuntimeError("Ismeretlen forrás.")


def op_pm_cleanup(r):
    what = r.get("what")
    if what not in ("autoremove", "clean", "both"):
        raise RuntimeError("Ismeretlen takarítási művelet.")
    if what in ("autoremove", "both"):
        hrun(["apt-get", "autoremove", "-y"])
        if pm_has_flatpak():
            hrun(["flatpak", "uninstall", "--system", "--unused", "-y", "--noninteractive"])
    if what in ("clean", "both"):
        hrun(["apt-get", "clean"])
    return "A takarítás kész."


def op_pm_flatpak_setup(r):
    if not pm_has_flatpak():
        hrun(["apt-get", "update"], check=False)
        hrun(["apt-get", "install", "-y", "flatpak"])
    pm_fp_remote_add()
    return ("A Flatpak és a Flathub tároló beállítva. A Flatpak programok az alkalmazásmenübe "
            "újrabejelentkezés után kerülnek be.")


# -- olvasó segédek (root nélkül, a GUI-ból)
def pm_run(cmd, env=None, timeout=90):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           env=env, timeout=timeout)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return 127, ""
    return p.returncode, p.stdout


def pm_terms(term):
    return [w for w in (x.lstrip("-") for x in term.split()) if w]


def pm_apt_installed():
    rc, out = pm_run(["dpkg-query", "-W", "-f", "${Package}\t${db:Status-Abbrev}\t${Version}\t${binary:Summary}\n"])
    d = {}
    for line in out.splitlines():
        p = line.split("\t")
        if len(p) >= 4 and p[1].startswith("ii"):
            d[p[0]] = (p[2], p[3])
    return d


def pm_apt_manual():
    rc, out = pm_run(["apt-mark", "showmanual"])
    return set(out.split())


def pm_apt_search(term):
    pats = [re.sub(r"([.^$*+?()\[\]{}|\\])", r"\\\1", w) for w in pm_terms(term)]
    rc, out = pm_run(["apt-cache", "search"] + pats)
    res = []
    for line in out.splitlines():
        name, _, desc = line.partition(" - ")
        if PM_APT_RE.match(name):
            res.append((name, desc))
    return res


def pm_fp_installed():
    if not pm_has_flatpak():
        return {}
    rc, out = pm_run(["flatpak", "list", "--system", "--app", "--columns=application,name,version,origin"])
    d = {}
    for line in out.splitlines():
        p = line.split("\t")
        if p and PM_FP_ID_RE.match(p[0]):
            d[p[0]] = (p[1] if len(p) > 1 and p[1] else p[0], p[2] if len(p) > 2 else "", p[3] if len(p) > 3 else "")
    return d


def pm_fp_search(term):
    if not pm_has_flatpak():
        return []
    rc, out = pm_run(["flatpak", "search", "--columns=application,name,description,remotes",
                      " ".join(pm_terms(term))], timeout=60)
    res = []
    for line in out.splitlines():
        p = line.split("\t")
        if len(p) >= 2 and PM_FP_ID_RE.match(p[0]):
            res.append((p[0], p[1], p[2] if len(p) > 2 else "", p[3] if len(p) > 3 else ""))
    return res


def pm_apt_upgradable():
    rc, out = pm_run(["apt", "list", "--upgradable"], env=dict(os.environ, LC_ALL="C"))
    res = []
    for line in out.splitlines():
        m = re.match(r"^(\S+?)/\S+ (\S+) \S+ \[upgradable from: (\S+)\]", line)
        if m:
            res.append((m.group(1), m.group(3), m.group(2)))
    return res


def pm_fp_updates():
    if not pm_has_flatpak():
        return []
    rc, out = pm_run(["flatpak", "remote-ls", "--system", "--updates", "--app",
                      "--columns=application,name,version"], timeout=60)
    res = []
    for line in out.splitlines():
        p = line.split("\t")
        if p and PM_FP_ID_RE.match(p[0]):
            res.append((p[0], p[1] if len(p) > 1 and p[1] else p[0], p[2] if len(p) > 2 else ""))
    return res


def pm_apt_sim(action, name=None):
    """apt-get -s: mely csomagok települnének / törlődnének (szimuláció, root nélkül)."""
    cmd = ["apt-get", "-s", action] + ([name] if name else [])
    rc, out = pm_run(cmd, env=dict(os.environ, LC_ALL="C"))
    tag = "Inst" if action == "install" else "Remv"
    pk = []
    for line in out.splitlines():
        m = re.match(rf"^{tag} (\S+)", line)
        if m:
            pk.append(m.group(1))
    return rc, pk


def pm_score(name, term):
    n, t = name.lower(), term.lower().strip()
    if not t:
        return 3
    if n == t:
        return 0
    if n.startswith(t):
        return 1
    return 2 if t in n else 3


def pm_cache_size():
    tot = 0
    try:
        for e in os.scandir("/var/cache/apt/archives"):
            if e.is_file():
                tot += e.stat().st_size
    except OSError:
        pass
    return tot


def pm_hsize(n):
    for u in ("B", "kB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024


# -- magyar ABC szerinti rendezés (az ikonok sorrendjéhez)
_HU_DI = ("dzs", "cs", "dz", "gy", "ly", "ny", "sz", "ty", "zs")
_HU_ORDER = "a b c cs d dz dzs e f g gy h i j k l ly m n ny o ö p q r s sz t ty u ü v w x y z zs".split()
_HU_BASE = str.maketrans("áéíóőúű", "aeioöuü")


def hu_key(s):
    t = s.lower().translate(_HU_BASE)
    out, i = [], 0
    while i < len(t):
        for d in _HU_DI:
            if t.startswith(d, i):
                out.append(_HU_ORDER.index(d) + 1)
                i += len(d)
                break
        else:
            ch = t[i]
            out.append(_HU_ORDER.index(ch) + 1 if ch in _HU_ORDER else 0)
            i += 1
    return (out, s.lower())


# ------------------------------------------------------------ felhasználók kezelése
US_NAME_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")                 # új felhasználó neve
US_ANY_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$")      # meglévő név / csoportnév
US_UID_MIN, US_UID_MAX = 1000, 60000
US_ADMIN_GROUP = "sudo"


def us_shells():
    seen, out = set(), []
    try:
        with open("/etc/shells", encoding="utf-8") as f:
            for line in f:
                s = line.strip()
                if s.startswith("/") and os.path.exists(s) and not s.endswith(("nologin", "/false")):
                    rp = os.path.realpath(s)
                    if rp not in seen:
                        seen.add(rp)
                        out.append(s)
    except OSError:
        pass
    return out or ["/bin/bash"]


def us_shadow_field(name):
    try:
        with open("/etc/shadow", encoding="utf-8") as f:
            for line in f:
                p = line.rstrip("\n").split(":")
                if p[0] == name and len(p) > 1:
                    return p[1]
    except OSError:
        pass
    return None


def us_collect():
    groups = grp.getgrall()
    by_user = {}
    for g in groups:
        for m in g.gr_mem:
            by_user.setdefault(m, []).append(g.gr_name)
    gname = {g.gr_gid: g.gr_name for g in groups}
    users = []
    for u in pwd.getpwall():
        sh = us_shadow_field(u.pw_name)
        users.append({"name": u.pw_name, "uid": u.pw_uid, "gid": u.pw_gid, "group": gname.get(u.pw_gid, str(u.pw_gid)),
                      "full": u.pw_gecos.split(",")[0], "home": u.pw_dir, "shell": u.pw_shell,
                      "locked": bool(sh and sh.startswith("!")), "groups": sorted(by_user.get(u.pw_name, []))})
    return {"users": users,
            "groups": [{"name": g.gr_name, "gid": g.gr_gid, "members": list(g.gr_mem)} for g in groups],
            "shells": us_shells(), "admin_group": US_ADMIN_GROUP}


def us_target(r):
    name = r.get("name")
    if not isinstance(name, str) or not US_ANY_NAME_RE.match(name):
        raise RuntimeError("Érvénytelen felhasználónév.")
    try:
        u = pwd.getpwnam(name)
    except KeyError:
        raise RuntimeError("Nincs ilyen felhasználó.")
    if not US_UID_MIN <= u.pw_uid < US_UID_MAX:
        raise RuntimeError("A rendszerfiókok és a root itt nem módosíthatók.")
    return u


def us_password(pw):
    if not isinstance(pw, str) or not 6 <= len(pw) <= 128 or re.search(r"[\x00-\x1f\x7f]", pw):
        raise RuntimeError("A jelszó 6–128 karakter lehet, vezérlőkarakter nélkül.")
    return pw


def us_fullname(s):
    s = (s or "").strip() if isinstance(s, str) else ""
    if len(s) > 100 or re.search(r"[:,\x00-\x1f\x7f]", s):
        raise RuntimeError("A teljes név legfeljebb 100 karakter lehet, és nem tartalmazhat kettőspontot vagy vesszőt.")
    return s


def us_shell(sh):
    try:
        with open("/etc/shells", encoding="utf-8") as f:
            ok = {line.strip() for line in f if line.strip().startswith("/")}
    except OSError:
        ok = set()
    if not isinstance(sh, str) or sh not in ok:
        raise RuntimeError("Érvénytelen parancsértelmező (shell).")
    return sh


def us_groups(names):
    out = []
    for n in names or []:
        if not isinstance(n, str) or not US_ANY_NAME_RE.match(n):
            raise RuntimeError("Érvénytelen csoportnév.")
        try:
            grp.getgrnam(n)
        except KeyError:
            raise RuntimeError(f"Nincs ilyen csoport: {n}")
        out.append(n)
    return out


def us_admins_after(removed):
    try:
        mem = set(grp.getgrnam(US_ADMIN_GROUP).gr_mem)
    except KeyError:
        return None
    return mem - {removed}


def op_user_list(r):
    return "A felhasználók betöltve.", us_collect()


def op_user_add(r):
    name = r.get("name", "")
    if not isinstance(name, str) or not US_NAME_RE.match(name):
        raise RuntimeError("Érvénytelen felhasználónév: kisbetűvel vagy _ jellel kezdődjön, csak kisbetű, szám, _ és - lehet, "
                           "legfeljebb 32 karakter.")
    try:
        pwd.getpwnam(name)
        raise RuntimeError("Már van ilyen nevű felhasználó.")
    except KeyError:
        pass
    try:
        grp.getgrnam(name)
        raise RuntimeError("Már létezik ilyen nevű csoport.")
    except KeyError:
        pass
    full = us_fullname(r.get("fullname"))
    shell = us_shell(r.get("shell") or "/bin/bash")
    pw = us_password(r.get("password"))
    groups = us_groups(r.get("add_groups"))
    hrun(["useradd", "-m" if r.get("create_home", True) else "-M", "-s", shell, "-c", full, name])
    try:
        hrun(["chpasswd"], stdin_text=f"{name}:{pw}")
        if groups:
            hrun(["usermod", "-a", "-G", ",".join(groups), name])
        if r.get("force_change"):
            hrun(["chage", "-d", "0", name])
    except Exception:
        hrun(["userdel", "-r", name], check=False)       # félig kész fiók nem maradhat
        raise
    return f"A(z) {name} felhasználó létrehozva.", us_collect()


def op_user_edit(r):
    u = us_target(r)
    name = u.pw_name
    me = invoking_user()
    full = us_fullname(r.get("fullname"))
    if full != u.pw_gecos.split(",")[0]:
        hrun(["usermod", "-c", full, name])
    shell = r.get("shell")
    if shell and shell != u.pw_shell:
        hrun(["usermod", "-s", us_shell(shell), name])
    add, rm = us_groups(r.get("add_groups")), us_groups(r.get("rm_groups"))
    if US_ADMIN_GROUP in rm:
        if name == me:
            raise RuntimeError("Saját magadat nem veheted ki a(z) sudo csoportból.")
        left = us_admins_after(name)
        if left is not None and not left:
            raise RuntimeError("Az utolsó rendszergazdát nem lehet kivenni a(z) sudo csoportból.")
    pw = r.get("password")
    if pw:
        hrun(["chpasswd"], stdin_text=f"{name}:{us_password(pw)}")
    want_locked = bool(r.get("locked"))
    field = us_shadow_field(name) or ""
    now_locked = field.startswith("!")
    if want_locked and not now_locked:
        if name == me:
            raise RuntimeError("Saját fiókodat nem zárolhatod.")
        hrun(["usermod", "-L", name])
    elif not want_locked and now_locked:
        if field.lstrip("!*") == "":
            raise RuntimeError("A zárolás feloldásához új jelszót kell megadni (a fióknak most nincs jelszava).")
        hrun(["usermod", "-U", name])
    if r.get("force_change"):
        hrun(["chage", "-d", "0", name])
    if add:
        hrun(["usermod", "-a", "-G", ",".join(add), name])
    for g in rm:
        hrun(["gpasswd", "-d", name, g], check=False)
    return f"A(z) {name} felhasználó adatai mentve.", us_collect()


def op_user_delete(r):
    u = us_target(r)
    name = u.pw_name
    if name == invoking_user():
        raise RuntimeError("Saját magadat nem törölheted.")
    left = us_admins_after(name)
    if left is not None and not left and name in grp.getgrnam(US_ADMIN_GROUP).gr_mem:
        raise RuntimeError("Az utolsó rendszergazdát nem lehet törölni.")
    if subprocess.run(["pgrep", "-u", str(u.pw_uid)], capture_output=True).returncode == 0:
        raise RuntimeError("A felhasználó be van jelentkezve, vagy futnak a folyamatai: előbb jelentkeztesd ki.")
    hrun(["userdel"] + (["-r"] if r.get("remove_home") else []) + [name])
    return f"A(z) {name} felhasználó eltávolítva.", us_collect()


# ------------------------------------------------------------ önfrissítés (GitHub)
UPDATE_URL = "https://github.com/mszabi22/CiszterciLinux/blob/main/config/includes.chroot/usr/local/lib/ciszterci-admin/ciszterci-admin.py"
UPDATE_RAW = re.sub(r"^https://github\.com/([^/]+)/([^/]+)/blob/", r"https://raw.githubusercontent.com/\1/\2/", UPDATE_URL)
UPDATE_MAX = 8_000_000


def up_fetch(url=None):
    """A script letöltése (csak HTTPS, csak a raw.githubusercontent.com tárolóról)."""
    url = url or UPDATE_RAW
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or parts.hostname != "raw.githubusercontent.com":
        raise RuntimeError("A frissítés csak a GitHub (raw.githubusercontent.com) HTTPS-címéről tölthető le.")
    req = urllib.request.Request(url, headers={"User-Agent": APP_NAME + "-updater", "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = r.read(UPDATE_MAX + 1)
    if len(data) > UPDATE_MAX:
        raise RuntimeError("A letöltött fájl gyanúsan nagy, nem fogadom el.")
    return data


def up_validate(data):
    """Épségellenőrzés telepítés előtt: érvényes Python, és tényleg ennek a programnak a scriptje."""
    try:
        text = data.decode("utf-8")
        compile(text, "<frissítés>", "exec")
    except (UnicodeDecodeError, SyntaxError, ValueError) as e:
        raise RuntimeError(f"A letöltött fájl nem érvényes Python-script: {e}")
    m = re.search(r'^LIBDIR = "/usr/local/lib/([^"]+)"', text, re.M)
    if not m or m.group(1) != APP_NAME:
        raise RuntimeError(f"A letöltött fájl nem a(z) {APP_NAME} scriptje, ezért nem telepítem.")
    for marker in ("def helper_main", "def install_main", 'if __name__ == "__main__":'):
        if marker not in text:
            raise RuntimeError("A letöltött fájlból hiányzik egy alapvető rész, ezért nem telepítem.")
    return text


def up_diffstat(old, new):
    """(hozzáadott, törölt) sorok száma; old = None, ha nincs telepített példány."""
    if old is None:
        return None
    import difflib
    add = rem = 0
    for line in difflib.unified_diff(old.decode("utf-8", "replace").splitlines(),
                                     new.decode("utf-8", "replace").splitlines(), lineterm="", n=0):
        if line.startswith("+") and not line.startswith("+++"):
            add += 1
        elif line.startswith("-") and not line.startswith("---"):
            rem += 1
    return add, rem


def up_read_installed():
    try:
        with open(INSTALL_PATH, "rb") as f:
            return f.read()
    except OSError:
        return None


def up_install(data, keep_prev=True):
    """Az új script telepítése: a saját telepítője fut le, siker esetén ellenőrzés, hiba esetén visszaállítás."""
    import tempfile
    sha = hashlib.sha256(data).hexdigest()
    prev = INSTALL_PATH + ".prev"
    old = up_read_installed()
    tmpdir = tempfile.mkdtemp(prefix="admin-update-")
    try:
        os.chmod(tmpdir, 0o700)
        new = os.path.join(tmpdir, os.path.basename(INSTALL_PATH))
        with open(new, "wb") as f:
            f.write(data)
        os.chmod(new, 0o755)
        if keep_prev and old is not None:
            with open(prev + ".tmp", "wb") as f:
                f.write(old)
            os.replace(prev + ".tmp", prev)
        rc = hrun(["/usr/bin/python3", new, "--install", new], check=False)
        cur = up_read_installed()
        if rc != 0 or cur is None or hashlib.sha256(cur).hexdigest() != sha:
            if old is not None:
                with open(INSTALL_PATH + ".restore", "wb") as f:
                    f.write(old)
                os.chmod(INSTALL_PATH + ".restore", 0o755)
                os.replace(INSTALL_PATH + ".restore", INSTALL_PATH)
            raise RuntimeError("A telepítés nem sikerült, a korábbi verziót visszaállítottam (részletek a naplóban).")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    return sha


def op_self_update(r):
    data = up_fetch()
    sha = hashlib.sha256(data).hexdigest()
    exp = r.get("sha256")
    if exp and exp != sha:
        raise RuntimeError("A GitHubon közben megváltozott a fájl: nem azt telepíteném, amit megerősítettél. "
                           "Keress újra frissítést.")
    up_validate(data)
    hlog(f"Letöltve: {len(data)} bájt, SHA-256: {sha}")
    up_install(data)
    return f"A(z) {APP_TITLE} frissítve (SHA-256: {sha[:12]}…). Az előző verzió mentve maradt."


def op_self_rollback(r):
    prev = INSTALL_PATH + ".prev"
    try:
        with open(prev, "rb") as f:
            data = f.read()
    except OSError:
        raise RuntimeError("Nincs mentett előző verzió.")
    up_validate(data)
    up_install(data, keep_prev=False)
    return "Az előző verzió visszaállítva."


# ------------------------------------------------------------ titkosítás (tcplay)
TC_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
TC_STATE = f"/run/{APP_NAME}-crypt.json"          # a megnyitott kötetek listája (jelszót nem tartalmaz)
TC_CIPHERS = ("AES-256-XTS", "TWOFISH-256-XTS", "SERPENT-256-XTS", "AES-256-XTS,TWOFISH-256-XTS",
              "AES-256-XTS,TWOFISH-256-XTS,SERPENT-256-XTS")
TC_HASHES = ("RIPEMD160", "SHA512", "whirlpool")
TC_FS = {"ext4": ("mkfs.ext4", ["-F"], "-L"), "exfat": ("mkfs.exfat", [], "-L"),
         "vfat": ("mkfs.vfat", ["-F", "32"], "-n"), "ntfs": ("mkfs.ntfs", ["-f"], "-L")}
TC_MOUNT_ROOTS = ("/media/", "/mnt/", "/home/")
TC_MAPPER = "/dev/mapper/"                              # (tesztekhez felülírható)
TC_MAX_PASS = 64                                  # a TrueCrypt-formátum jelszóhossz-határa


def sbin_which(name):
    """Mint a shutil.which, de a /usr/sbin és /sbin is számít (a normál felhasználó PATH-jában nincsenek ott)."""
    return shutil.which(name, path=os.environ.get("PATH", "") + ":/usr/local/sbin:/usr/sbin:/sbin")


def tc_bin():
    exe = sbin_which("tcplay")
    if not exe:
        raise RuntimeError("A tcplay nincs telepítve.")
    return exe


def tc_state_read():
    """A megnyitott kötetek (root nélkül is olvasható); csak a ténylegesen létező leképezések."""
    try:
        with open(TC_STATE, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(d, dict):
        return {}
    return {n: v for n, v in d.items() if isinstance(v, dict) and os.path.exists(TC_MAPPER + n)}


def tc_state_write(d):
    tmp = TC_STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f)
    os.chmod(tmp, 0o644)
    os.replace(tmp, TC_STATE)


def tc_name(n):
    if not isinstance(n, str) or not TC_NAME_RE.match(n):
        raise RuntimeError("Érvénytelen név: betű, szám, _ és - lehet, legfeljebb 32 karakter.")
    return n


def tc_pass(p, allow_empty=False, minlen=1):
    p = p if isinstance(p, str) else ""
    if not p:
        if allow_empty:
            return ""
        raise RuntimeError("Jelszó vagy kulcsfájl megadása kötelező.")
    if len(p.encode("utf-8")) > TC_MAX_PASS or re.search(r"[\x00-\x1f\x7f]", p):
        raise RuntimeError(f"A jelszó legfeljebb {TC_MAX_PASS} bájt lehet, vezérlőkarakter nélkül.")
    if len(p) < minlen:
        raise RuntimeError(f"A jelszó legalább {minlen} karakter legyen.")
    return p


def tc_keyfiles(lst):
    out = []
    for k in lst or []:
        if not isinstance(k, str) or not k.startswith("/") or not os.path.isfile(k):
            raise RuntimeError(f"A kulcsfájl nem található: {k}")
        out.append(k)
    if len(out) > 16:
        raise RuntimeError("Legfeljebb 16 kulcsfájl adható meg.")
    return out


def tc_path(p):
    import stat
    if not isinstance(p, str) or not p.startswith("/"):
        raise RuntimeError("Adj meg egy teljes elérési utat.")
    real = os.path.realpath(p)
    try:
        mode = os.stat(real).st_mode
    except OSError:
        raise RuntimeError(f"Nem található: {p}")
    if not (stat.S_ISREG(mode) or stat.S_ISBLK(mode)):
        raise RuntimeError("Csak fájl-konténer vagy lemez/partíció használható.")
    return real


def tc_mountpoint(mp, name):
    if not mp:
        u = invoking_user()
        mp = f"/media/{u}/{name}" if u else f"/mnt/{name}"
    mp = os.path.normpath(mp)
    if ".." in mp.split("/") or not mp.startswith(TC_MOUNT_ROOTS):
        raise RuntimeError("A csatlakozási pont a /media, /mnt vagy /home alatt lehet.")
    if os.path.ismount(mp) or (os.path.isdir(mp) and os.listdir(mp)):
        raise RuntimeError("A csatlakozási pont nem üres vagy már használatban van.")
    return mp


def tc_mask(text, secret):
    if secret and len(secret) >= 4:
        text = text.replace(secret, "***")
    return text


def tc_friendly(out):
    low = out.lower()
    if "incorrect" in low or ("password" in low and "not a" in low):
        return "Hibás jelszó vagy kulcsfájl, vagy a forrás nem TrueCrypt-kompatibilis kötet."
    lines = [x.strip() for x in re.split(r"[\r\n]+", out) if x.strip() and not re.search(r"(?i)pass(phrase|word).*:\s*$", x)]
    return "A tcplay hibát jelzett: " + " | ".join(lines[-3:])[:300]


def tc_pty_run(argv, secret="", max_pw=1, yes=False, idle_prompt=25, log=None):
    """A tcplay futtatása álterminálon: a jelszót és az igen-megerősítést a program kérdéseire adjuk meg
    (a jelszó soha nem kerül parancssorba vagy naplóba). Visszatérés: (kilépési kód, maszkolt kimenet)."""
    import pty, select, signal
    pid, fd = pty.fork()
    if pid == 0:
        try:
            os.execvpe(argv[0], argv, dict(os.environ, LC_ALL="C"))
        except OSError:
            pass
        os._exit(127)
    out, scanned, logged, sent, last, killed = "", 0, 0, 0, time.time(), ""
    try:
        while True:
            r, _, _ = select.select([fd], [], [], 1.0)
            if r:
                try:
                    chunk = os.read(fd, 4096)
                except OSError:
                    chunk = b""
                if not chunk:
                    break
                last = time.time()
                out += chunk.decode("utf-8", "replace").replace("\r\n", "\n")
                nl = out.rfind("\n")
                if nl >= logged:
                    for ln in re.split(r"[\r\n]+", out[logged:nl]):
                        if ln.strip():
                            (log or hlog)(tc_mask(ln.strip(), secret))
                    logged = nl + 1
            lastline = out[scanned:].rsplit("\n", 1)[-1]
            if re.search(r"(?i)pass(?:phrase|word)[^\n]*:\s*$", lastline):
                if sent < max_pw:
                    os.write(fd, (secret + "\n").encode("utf-8"))
                    sent += 1
                    scanned = len(out)
                else:
                    killed = "A jelszó nem fogadható el (a program újra kérte)."
                    os.kill(pid, signal.SIGTERM)
                    break
            elif yes and re.search(r"(?i)(\(y/n\)|\[y/n\]|\(yes/no\)|\[yes/no\])\s*:?\s*$", lastline):
                os.write(fd, b"y\n")
                scanned = len(out)
            elif lastline and re.search(r"[:?\)\]]\s*$", lastline) and time.time() - last > idle_prompt:
                killed = f"Ismeretlen kérdés a tcplay-től: {lastline.strip()[:80]}"
                os.kill(pid, signal.SIGTERM)
                break
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    _, status = os.waitpid(pid, 0)
    rc = os.WEXITSTATUS(status) if os.WIFEXITED(status) else 1
    out = tc_mask(out, secret)
    if killed:
        return 1, killed + "\n" + out
    return rc, out


def tc_attach(path, ro):
    """Fájl-konténer esetén loop-eszköz (a tcplay blokkeszközt vár). Visszatérés: (eszköz, loop vagy None)."""
    import stat
    mode = os.stat(path).st_mode
    if stat.S_ISBLK(mode):
        return path, None
    p = subprocess.run(["losetup", "--find", "--show"] + (["--read-only"] if ro else []) + [path],
                       capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError("A fájl nem csatolható loop-eszközként: " + p.stderr.strip()[:150])
    loop = p.stdout.strip()
    return loop, loop


def tc_detach(loop):
    if loop:
        hrun(["losetup", "-d", loop], check=False)


def tc_user_ids():
    """A programot indító (nem root) felhasználó (uid, gid) azonosítója, vagy (None, None)."""
    u = invoking_user()
    try:
        e = pwd.getpwnam(u) if u else None
    except KeyError:
        e = None
    return (e.pw_uid, e.pw_gid) if e else (None, None)


TC_OWNER_FS = ("ext2", "ext3", "ext4", "xfs", "btrfs", "f2fs")      # POSIX-jogú fájlrendszerek: a gyökér tulajdonosa számít


def tc_unmap(tc, name, tries=12):
    """A leképezés lezárása. Frissen formázott vagy lecsatolt eszközt az udev még egy darabig vizsgálhat
    (ilyenkor "foglalt" a hiba), ezért megvárjuk a csendet és néhányszor újrapróbáljuk."""
    udev = sbin_which("udevadm")
    if udev:
        subprocess.run([udev, "settle", "--timeout=10"], capture_output=True)
    for i in range(tries):
        p = subprocess.run([tc, f"--unmap={name}"], capture_output=True, text=True)
        if p.returncode == 0 or not os.path.exists(TC_MAPPER + name):
            hlog(f"A(z) {name} leképezés lezárva.")
            return True
        if i == 0:
            hlog(f"A(z) {name} leképezés még foglalt, újrapróbálom…")
        time.sleep(0.5)
    return False


def tc_map_args(tc, name, dev, keyfiles, pw):
    return ([tc, f"--map={name}", f"--device={dev}"] + [f"--keyfile={k}" for k in keyfiles]
            + (["--prompt-passphrase"] if keyfiles and pw else []))


def tc_mount(name, mp, ro, uid, gid):
    dev = TC_MAPPER + name
    for _ in range(50):
        if os.path.exists(dev):
            break
        time.sleep(0.1)
    p = subprocess.run(["blkid", "-o", "value", "-s", "TYPE", dev], capture_output=True, text=True)
    fs = p.stdout.strip()
    if not fs:
        raise RuntimeError("A kötetben nincs felismerhető fájlrendszer. Új kötetet a létrehozás formáz meg.")
    created = not os.path.isdir(mp)
    if created:
        os.makedirs(mp, mode=0o755)
    opts = ["nosuid", "nodev", "ro" if ro else "rw"]
    if fs in ("vfat", "exfat", "ntfs"):
        opts += [f"uid={uid}", f"gid={gid}", "umask=022"]
    hrun(["mount", "-o", ",".join(opts), dev, mp])
    return fs, created


def op_tc_open(r):
    tc = tc_bin()
    name = tc_name(r.get("name"))
    src = tc_path(r.get("path"))
    ro = bool(r.get("readonly"))
    keyfiles = tc_keyfiles(r.get("keyfiles"))
    pw = tc_pass(r.get("passphrase"), allow_empty=bool(keyfiles))
    mp = tc_mountpoint(r.get("mountpoint"), name)
    if os.path.exists(TC_MAPPER + name):
        raise RuntimeError("Már van ilyen nevű leképezés, adj meg másik nevet.")
    u = invoking_user()
    try:
        pw_ent = pwd.getpwnam(u) if u else None
    except KeyError:
        pw_ent = None
    uid, gid = (pw_ent.pw_uid, pw_ent.pw_gid) if pw_ent else (0, 0)
    undo = []
    try:
        dev, loop = tc_attach(src, ro)
        if loop:
            undo.insert(0, lambda: tc_detach(loop))
        rc, out = tc_pty_run(tc_map_args(tc, name, dev, keyfiles, pw), pw, max_pw=1 if pw else 0)
        if rc != 0:
            raise RuntimeError(tc_friendly(out))
        undo.insert(0, lambda: tc_unmap(tc, name))
        if ro:
            hrun(["blockdev", "--setro", TC_MAPPER + name], check=False)
        fs, created = tc_mount(name, mp, ro, uid, gid)
        if r.get("take_owner", True) and not ro and uid and fs in TC_OWNER_FS:
            try:
                if os.stat(mp).st_uid == 0:
                    os.chown(mp, uid, gid)
                    hlog(f"A kötet gyökérmappájának tulajdonosa mostantól: {u}.")
            except OSError as e:
                hlog(f"A tulajdonos beállítása nem sikerült: {e}")
    except Exception:
        for fn in undo:
            try:
                fn()
            except Exception:  # noqa: BLE001
                pass
        raise
    st = tc_state_read()
    st[name] = {"source": src, "loop": loop, "mount": mp, "ro": ro, "fs": fs, "created_mp": created}
    tc_state_write(st)
    return f"A kötet csatlakoztatva: {mp} ({fs}{', csak olvasható' if ro else ''})."


def op_tc_close(r):
    tc = tc_bin()
    name = tc_name(r.get("name"))
    st = tc_state_read()
    ent = st.get(name, {})
    mp = ent.get("mount")
    if not mp:                                         # nem általunk megnyitott: keressük a csatolást
        try:
            with open("/proc/mounts", encoding="utf-8") as f:
                for line in f:
                    p = line.split()
                    if p and p[0] == TC_MAPPER + name:
                        mp = p[1].replace("\\040", " ")
        except OSError:
            pass
    if not os.path.exists(TC_MAPPER + name):
        st.pop(name, None)
        tc_state_write(st)
        raise RuntimeError("Ez a kötet már nincs megnyitva.")
    if mp and os.path.ismount(mp):
        rc = hrun(["umount", mp], check=False)
        if rc != 0:
            raise RuntimeError("A kötet használatban van (nyitott fájl vagy mappa): zárd be, majd próbáld újra.")
    if not tc_unmap(tc, name):
        raise RuntimeError("A kötet lecsatolva, de a leképezés még foglalt (más folyamat használja az eszközt). "
                           "Próbáld újra néhány másodperc múlva.")
    tc_detach(ent.get("loop"))
    if ent.get("created_mp") and mp:
        try:
            os.rmdir(mp)
        except OSError:
            pass
    st.pop(name, None)
    tc_state_write(st)
    return f"A(z) {name} kötet lecsatlakoztatva és lezárva."


def op_tc_info(r):
    tc = tc_bin()
    src = tc_path(r.get("path"))
    keyfiles = tc_keyfiles(r.get("keyfiles"))
    pw = tc_pass(r.get("passphrase"), allow_empty=bool(keyfiles))
    dev, loop = tc_attach(src, True)
    try:
        args = [tc, "--info", f"--device={dev}"] + [f"--keyfile={k}" for k in keyfiles]
        if keyfiles and pw:
            args.append("--prompt-passphrase")
        rc, out = tc_pty_run(args, pw, max_pw=1 if pw else 0)
    finally:
        tc_detach(loop)
    if rc != 0:
        raise RuntimeError(tc_friendly(out))
    text = "\n".join(x for x in out.splitlines() if x.strip() and not re.search(r"(?i)pass(phrase|word).*:\s*$", x))
    return "Kötetinformáció lekérdezve.", {"info": text}


def tc_block_device_ok(path, confirm):
    import stat
    if not isinstance(path, str) or not path.startswith("/dev/"):
        raise RuntimeError("Adj meg egy /dev/ alatti lemezt vagy partíciót.")
    real = os.path.realpath(path)
    try:
        if not stat.S_ISBLK(os.stat(real).st_mode):
            raise RuntimeError("Ez nem blokkeszköz.")
    except OSError:
        raise RuntimeError("Az eszköz nem található.")
    if confirm not in (path, real):
        raise RuntimeError("A megerősítés nem egyezik az eszköz nevével: a művelet megszakítva.")
    t = subprocess.run(["lsblk", "-dnro", "TYPE", real], capture_output=True, text=True)
    if t.returncode != 0 or t.stdout.strip() not in ("disk", "part"):
        raise RuntimeError("Csak lemez vagy partíció formázható titkosított kötetnek.")
    m = subprocess.run(["lsblk", "-nro", "MOUNTPOINT", real], capture_output=True, text=True)
    if m.returncode != 0 or any(x.strip() for x in m.stdout.splitlines()):
        raise RuntimeError("Az eszköz (vagy egy partíciója) használatban van: csatolva vagy swap. Nem formázom.")
    holders = f"/sys/class/block/{os.path.basename(real)}/holders"
    if os.path.isdir(holders) and os.listdir(holders):
        raise RuntimeError("Az eszközt egy másik kötet (LVM, titkosítás vagy RAID) használja. Nem formázom.")
    return real


def op_tc_create(r):
    tc = tc_bin()
    kind = r.get("kind")
    pw = tc_pass(r.get("passphrase"), minlen=8)
    keyfiles = tc_keyfiles(r.get("keyfiles"))
    cipher, hsh = r.get("cipher") or "", r.get("hash") or ""
    if cipher and cipher not in TC_CIPHERS:
        raise RuntimeError("Ismeretlen titkosító.")
    if hsh and hsh not in TC_HASHES:
        raise RuntimeError("Ismeretlen kivonatoló algoritmus.")
    fs = r.get("fs")
    if fs not in TC_FS:
        raise RuntimeError("Ismeretlen fájlrendszer.")
    mkfs, mk_extra, lab_opt = TC_FS[fs]
    if not sbin_which(mkfs):
        raise RuntimeError(f"A(z) {mkfs} nincs telepítve, ezért ezt a fájlrendszert nem tudom létrehozni.")
    label = re.sub(r"[^A-Za-z0-9_. -]", "", str(r.get("label") or ""))[:11 if fs == "vfat" else 16]
    fast = bool(r.get("fast"))
    created_file, loop, tmpname = None, None, None
    try:
        if kind == "file":
            path = r.get("path")
            if not isinstance(path, str) or not path.startswith("/") or ".." in path.split("/"):
                raise RuntimeError("Adj meg egy teljes, új fájlnevet.")
            if os.path.lexists(path):
                raise RuntimeError("Ez a fájl már létezik: a program nem ír felül meglévő fájlt.")
            parent = os.path.dirname(path)
            if not os.path.isdir(parent):
                raise RuntimeError("A célmappa nem létezik.")
            try:
                size_mb = int(r.get("size_mb"))
            except (TypeError, ValueError):
                raise RuntimeError("Adj meg egy méretet megabájtban.")
            if not 10 <= size_mb <= 4 * 1024 * 1024:
                raise RuntimeError("A méret 10 MB és 4 TB között lehet.")
            sv = os.statvfs(parent)
            if size_mb * 1024 * 1024 > sv.f_bavail * sv.f_frsize - 64 * 1024 * 1024:
                raise RuntimeError("Nincs elég szabad hely a célmappában.")
            if hrun(["fallocate", "-l", f"{size_mb}M", path], check=False) != 0:
                hrun(["truncate", "-s", f"{size_mb}M", path])
            created_file = path
            os.chmod(path, 0o600)
            dev, loop = tc_attach(path, False)
        elif kind == "device":
            dev = tc_block_device_ok(r.get("path"), r.get("confirm"))
        else:
            raise RuntimeError("Ismeretlen célpont.")
        args = ([tc, "--create", f"--device={dev}"] + ([f"--cipher={cipher}"] if cipher else [])
                + ([f"--pbkdf-prf={hsh}"] if hsh else []) + [f"--keyfile={k}" for k in keyfiles]
                + (["--insecure-erase"] if fast else []))
        hlog("Kötet létrehozása" + ("" if fast else " (biztonságos felülírással: nagy méretnél hosszan tarthat)") + "…")
        rc, out = tc_pty_run(args, pw, max_pw=2, yes=True)
        if rc != 0:
            raise RuntimeError(tc_friendly(out))
        tmpname = "tcnew" + os.urandom(3).hex()
        rc, out = tc_pty_run(tc_map_args(tc, tmpname, dev, keyfiles, pw), pw, max_pw=1)
        if rc != 0:
            raise RuntimeError("A létrehozott kötet nem nyitható meg az ellenőrzéshez: " + tc_friendly(out))
        mapped = TC_MAPPER + tmpname
        for _ in range(50):
            if os.path.exists(mapped):
                break
            time.sleep(0.1)
        mk_opts = list(mk_extra)
        uid_o, gid_o = tc_user_ids()
        if fs == "ext4" and uid_o:
            mk_opts += ["-E", f"root_owner={uid_o}:{gid_o}"]
        hrun([mkfs] + mk_opts + ([lab_opt, label] if label else []) + [mapped])
    except Exception:
        if tmpname:
            tc_unmap(tc, tmpname)
        tc_detach(loop)
        loop = None
        if created_file and os.path.exists(created_file):
            os.remove(created_file)
        raise
    # Innen a kötet kész és formázott: semmilyen későbbi hiba nem törölheti.
    subprocess.run(["sync"], capture_output=True)
    if not tc_unmap(tc, tmpname):
        st = tc_state_read()
        st[tmpname] = {"source": created_file or dev, "loop": loop, "mount": None, "ro": False, "fs": fs,
                       "created_mp": False}
        tc_state_write(st)
        raise RuntimeError(f"A kötet elkészült és formázva van, de a leképezése még foglalt, ezért nem sikerült lezárni. "
                           f"A „Kötetek” fülön a Lecsatlakoztatás gombbal lezárhatod ({tmpname}). Az adat nem sérült.")
    tc_detach(loop)
    return "A titkosított kötet elkészült. Csatlakoztatni a „Kötetek” fülön lehet."


# ------------------------------------------------------------ mentett kulcsfájl-útvonalak (csak útvonalak, titkot nem tárolunk)
KP_FILE = os.path.join(os.path.expanduser("~"), ".config", APP_NAME, "key-paths.json")
KP_MAX = 12
KP_KINDS = ("age", "pq")


def kp_load():
    try:
        with open(KP_FILE, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def kp_get(kind):
    """(megjegyzés be van-e kapcsolva, mentett útvonalak: legutóbbi elöl)"""
    e = kp_load().get(kind)
    if not isinstance(e, dict):
        return True, []
    paths = [p for p in e.get("paths", []) if isinstance(p, str) and p.startswith("/")]
    return bool(e.get("remember", True)), paths[:KP_MAX]


def kp_write(d):
    try:
        os.makedirs(os.path.dirname(KP_FILE), mode=0o700, exist_ok=True)
        tmp = KP_FILE + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, KP_FILE)
        return True
    except OSError:
        return False


def kp_store(kind, path=None, remember=None, clear=False):
    """Útvonal mentése (legutóbbi elöl), a megjegyzés be-/kikapcsolása vagy a lista törlése. Hibánál nem dob kivételt."""
    if kind not in KP_KINDS:
        return False
    d = kp_load()
    e = d.get(kind) if isinstance(d.get(kind), dict) else {}
    on, paths = kp_get(kind)
    if remember is not None:
        on = bool(remember)
    if clear:
        paths = []
    if path and isinstance(path, str) and path.startswith("/"):
        path = os.path.normpath(path)
        paths = [path] + [p for p in paths if p != path]
    d[kind] = {"remember": on, "paths": paths[:KP_MAX]}
    return kp_write(d)



# ------------------------------------------------------------ age (fájl- és mappatitkosítás, root nélkül)
AGE_RECIP_RE = re.compile(r"^(age1[a-z0-9]{10,}|ssh-(ed25519|rsa) [A-Za-z0-9+/=]+(\s.*)?)$")


def age_bin(name="age"):
    exe = shutil.which(name)
    if not exe:
        raise RuntimeError(f"A(z) {name} nincs telepítve.")
    return exe


def age_friendly(out, killed_hint=""):
    low = out.lower()
    if "incorrect passphrase" in low:
        return "Hibás jelszó."
    if "no identity matched" in low:
        return "A megadott kulcs nem tudja visszafejteni ezt a fájlt."
    if "not an age file" in low or "parsing age header" in low or "failed to read header" in low:
        return "Ez nem age-fájl, vagy sérült."
    if killed_hint and "nem fogadható el" in out:
        return killed_hint
    lines = [x.strip() for x in re.split(r"[\r\n]+", out) if x.strip() and not re.search(r"(?i)pass(phrase|word).*:\s*$", x)]
    return "Az age hibát jelzett: " + " | ".join(lines[-3:])[:300]


def age_pass(p, minlen=1):
    p = p if isinstance(p, str) else ""
    if len(p) < minlen:
        raise RuntimeError(f"A jelszó legalább {minlen} karakter legyen.")
    if len(p.encode("utf-8")) > 256 or re.search(r"[\x00-\x1f\x7f]", p):
        raise RuntimeError("A jelszó legfeljebb 256 bájt lehet, vezérlőkarakter nélkül.")
    return p


def age_abs(p, what="elérési út"):
    if not isinstance(p, str) or not p.startswith("/"):
        raise RuntimeError(f"Adj meg teljes {what}.")
    return os.path.normpath(p)


def age_encrypt(src, out, passphrase=None, recipients=None, armor=False, log=None):
    """Fájl vagy mappa titkosítása. A mappából előbb tar-archívum készül. Visszatérés: a kimeneti fájl."""
    import tempfile, tarfile
    age = age_bin()
    src, out = age_abs(src, "forrásútvonalat"), age_abs(out, "kimeneti útvonalat")
    if not os.path.exists(src):
        raise RuntimeError("A titkosítandó fájl vagy mappa nem található.")
    if os.path.lexists(out):
        raise RuntimeError("A kimeneti fájl már létezik, a program nem ír felül meglévő fájlt.")
    outdir = os.path.dirname(out)
    if not os.path.isdir(outdir):
        raise RuntimeError("A kimeneti mappa nem létezik.")
    if passphrase is not None:
        passphrase = age_pass(passphrase, 8)
    else:
        lines = [x.strip() for x in (recipients or []) if x.strip() and not x.strip().startswith("#")]
        if not lines:
            raise RuntimeError("Adj meg legalább egy nyilvános kulcsot (címzettet).")
        for x in lines:
            if not AGE_RECIP_RE.match(x):
                raise RuntimeError(f"Ez nem érvényes nyilvános kulcs: {x[:60]}")
    tmp_tar = tmp_rec = None
    try:
        data = src
        if os.path.isdir(src):
            fd, tmp_tar = tempfile.mkstemp(prefix=".age-", suffix=".tar", dir=outdir)
            os.close(fd)
            if log:
                log("A mappa becsomagolása…")
            with tarfile.open(tmp_tar, "w") as t:
                t.add(src, arcname=os.path.basename(src))
            data = tmp_tar
        args = [age] + (["-a"] if armor else [])
        if passphrase is not None:
            args.append("-p")
        else:
            fd, tmp_rec = tempfile.mkstemp(prefix=".age-rec-")
            with os.fdopen(fd, "w") as f:
                f.write("\n".join(lines) + "\n")
            args += ["-R", tmp_rec]
        args += ["-o", out, data]
        rc, o = tc_pty_run(args, passphrase or "", max_pw=2 if passphrase is not None else 0, log=log)
        if rc != 0:
            raise RuntimeError(age_friendly(o))
    except Exception:
        if os.path.lexists(out):
            os.remove(out)
        raise
    finally:
        for f in (tmp_tar, tmp_rec):
            if f and os.path.exists(f):
                os.remove(f)
    return out


def age_untar(tar_path, dest):
    """Biztonságos kicsomagolás: nem enged abszolút útvonalat, '..'-ot, eszközfájlt, és nem ír felül semmit."""
    import tarfile
    dest = os.path.realpath(dest)
    with tarfile.open(tar_path, "r") as t:
        members = t.getmembers()
        tops = set()
        for m in members:
            parts = m.name.split("/")
            if m.name.startswith("/") or ".." in parts or m.isdev():
                raise RuntimeError("Az archívum veszélyes elemet tartalmaz, ezért nem csomagolom ki.")
            tops.add(parts[0])
        for top in tops:
            if os.path.lexists(os.path.join(dest, top)):
                raise RuntimeError(f"A célhelyen már létezik ilyen nevű elem: {top}")
        kw = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
        t.extractall(dest, members=members, **kw)
    return sorted(tops)


def age_decrypt(src, target, passphrase=None, identity=None, ident_pass="", as_dir=False, log=None):
    """Visszafejtés. as_dir=False: target a kimeneti fájl; as_dir=True: target a célmappa (a tar-archívum kicsomagolódik)."""
    import tempfile, tarfile
    age = age_bin()
    src, target = age_abs(src, "forrásútvonalat"), age_abs(target, "kimeneti útvonalat")
    if not os.path.isfile(src):
        raise RuntimeError("A visszafejtendő fájl nem található.")
    if identity is not None:
        identity = age_abs(identity, "kulcsfájl-útvonalat")
        if not os.path.isfile(identity):
            raise RuntimeError("A kulcsfájl nem található.")
    elif passphrase is None:
        raise RuntimeError("Adj meg jelszót vagy kulcsfájlt.")
    if as_dir:
        if not os.path.isdir(target):
            raise RuntimeError("A célmappa nem létezik.")
        fd, out = tempfile.mkstemp(prefix=".age-", suffix=".tar", dir=target)
        os.close(fd)
        os.remove(out)                                      # az age maga hozza létre
    else:
        out = target
        if os.path.lexists(out):
            raise RuntimeError("A kimeneti fájl már létezik, a program nem ír felül meglévő fájlt.")
        if not os.path.isdir(os.path.dirname(out)):
            raise RuntimeError("A kimeneti mappa nem létezik.")
    secret = passphrase if passphrase is not None else (ident_pass or "")
    args = [age, "-d"] + (["-i", identity] if identity else []) + ["-o", out, src]
    try:
        rc, o = tc_pty_run(args, secret, max_pw=1 if secret else 0, log=log)
        if rc != 0:
            raise RuntimeError(age_friendly(o, "A kulcsfájl jelszóval védett: add meg a jelszavát."))
        if as_dir:
            if not tarfile.is_tarfile(out):
                raise RuntimeError("A visszafejtett adat nem mappa-archívum. Válaszd a „Fájl” tartalmat.")
            tops = age_untar(out, target)
            return os.path.join(target, tops[0]) if len(tops) == 1 else target
        return out
    except Exception:
        if not as_dir and os.path.lexists(out):
            os.remove(out)
        raise
    finally:
        if as_dir and os.path.exists(out):
            os.remove(out)


def age_keygen(out):
    exe = age_bin("age-keygen")
    out = age_abs(out, "kulcsfájl-útvonalat")
    if os.path.lexists(out):
        raise RuntimeError("Ez a fájl már létezik, a program nem ír felül meglévő kulcsot.")
    p = subprocess.run([exe, "-o", out], capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError("Az age-keygen hibát jelzett: " + p.stderr.strip()[:200])
    os.chmod(out, 0o600)
    m = re.search(r"(age1[a-z0-9]+)", p.stderr + p.stdout)
    return m.group(1) if m else ""


def age_pubkey(identity):
    exe = age_bin("age-keygen")
    identity = age_abs(identity, "kulcsfájl-útvonalat")
    p = subprocess.run([exe, "-y", identity], capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError("A nyilvános kulcs nem olvasható ki (hibás vagy jelszóval védett kulcsfájl).")
    return p.stdout.strip()


# ------------------------------------------------------------ Google Drive (rclone + FUSE)
GD_REMOTE = "googledrive"
GD_UNIT = "rclone-googledrive.service"
GD_PKGS = ["rclone", "fuse3", "xdg-utils"]
GD_PATH_RE = re.compile(r"^/[A-Za-z0-9._/-]+$")


def gd_check_mount(mp):
    if not isinstance(mp, str) or not GD_PATH_RE.match(mp) or ".." in mp.split("/"):
        raise RuntimeError("A csatlakozási pont útvonalában csak betű, szám, . _ - és / lehet.")
    mp = os.path.normpath(mp)
    if not mp.startswith(TC_MOUNT_ROOTS):
        raise RuntimeError("A csatlakozási pont a /media, /mnt vagy /home alatt lehet.")
    return mp


def op_gd_prepare(r):
    """A csatlakozási mappa létrehozása a felhasználó tulajdonában (a /media/<felhasználó> root-é, ezért kell hozzá jog)."""
    mp = gd_check_mount(r.get("mountpoint"))
    u = invoking_user()
    try:
        ent = pwd.getpwnam(u) if u else None
    except KeyError:
        ent = None
    if not ent:
        raise RuntimeError("A felhasználó nem állapítható meg.")
    try:
        os.stat(mp)
    except OSError as e:
        if e.errno == 107:                           # megmaradt, leválasztatlan FUSE-csatolás
            hrun(["umount", "-l", mp], check=False)
    if os.path.ismount(mp):
        return "A csatlakozási pont már csatolva van."
    if os.path.exists(mp) and not os.path.isdir(mp):
        raise RuntimeError("A csatlakozási pont egy fájl, nem mappa.")
    if os.path.isdir(mp) and os.listdir(mp):
        raise RuntimeError("A csatlakozási mappa nem üres.")
    os.makedirs(mp, mode=0o755, exist_ok=True)
    os.chown(mp, ent.pw_uid, ent.pw_gid)
    os.chmod(mp, 0o755)
    return f"A csatlakozási mappa előkészítve: {mp}"


# -- a felhasználó saját jogaival futó részek
def gd_have():
    return bool(shutil.which("rclone") and (shutil.which("fusermount3") or shutil.which("fusermount")))


def gd_run(args, timeout=30):
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return 127, ""
    return p.returncode, p.stdout + p.stderr


def gd_remote_ready():
    """Van-e bejelentkezett (tokennel rendelkező) Google Drive-távoli."""
    exe = shutil.which("rclone")
    if not exe:
        return False
    rc, out = gd_run([exe, "config", "dump"])
    try:
        d = json.loads(out)
    except ValueError:
        return False
    r = d.get(GD_REMOTE) if isinstance(d, dict) else None
    return bool(r and r.get("type") == "drive" and r.get("token"))


def gd_login(holder, client_id="", client_secret="", timeout=300):
    """Google-bejelentkezés: az rclone megnyitja a böngészőt, és megvárja a visszatérést.
    A holder-be kerül: proc (a folyamat), url (a böngészős hivatkozás), on_url (értesítő függvény), cancel."""
    exe = shutil.which("rclone")
    if not exe:
        raise RuntimeError("Az rclone nincs telepítve.")
    gd_run([exe, "config", "delete", GD_REMOTE])                 # tiszta lappal indulunk
    args = [exe, "config", "create", GD_REMOTE, "drive", "scope=drive"]
    if client_id and client_secret:
        args += [f"client_id={client_id}", f"client_secret={client_secret}"]
    p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, stdin=subprocess.DEVNULL)
    holder["proc"] = p
    lines = []

    def reader():
        for line in p.stdout:
            lines.append(line.rstrip())
            m = re.search(r"https?://127\.0\.0\.1:\d+/auth\S*", line)
            if m:
                holder["url"] = m.group(0)
                if holder.get("on_url"):
                    holder["on_url"](m.group(0))
    t = threading.Thread(target=reader, daemon=True)
    t.start()
    try:
        p.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        p.wait()
        t.join(3)
        gd_run([exe, "config", "delete", GD_REMOTE])
        raise RuntimeError("A bejelentkezés túllépte az időkorlátot (5 perc). Próbáld újra.")
    t.join(5)
    if holder.get("cancel"):
        gd_run([exe, "config", "delete", GD_REMOTE])
        raise RuntimeError("A bejelentkezést megszakítottad.")
    if p.returncode != 0 or not gd_remote_ready():
        gd_run([exe, "config", "delete", GD_REMOTE])
        tail = [x for x in lines if x.strip()]
        raise RuntimeError("A bejelentkezés nem sikerült: " + (" | ".join(tail[-2:])[:200] or "ismeretlen hiba"))
    return True


def gd_userinfo():
    exe = shutil.which("rclone")
    rc, out = gd_run([exe, "config", "userinfo", f"{GD_REMOTE}:"], timeout=30) if exe else (1, "")
    info = {}
    for line in out.splitlines():
        k, _, v = line.partition(":")
        if v.strip():
            info[k.strip().lower()] = v.strip()
    name, mail = info.get("name", ""), info.get("email", "")
    return f"{name} ({mail})" if name and mail else (mail or name)


def gd_about():
    exe = shutil.which("rclone")
    rc, out = gd_run([exe, "about", f"{GD_REMOTE}:"], timeout=40) if exe else (1, "")
    vals = {}
    for line in out.splitlines():
        k, _, v = line.partition(":")
        if v.strip():
            vals[k.strip().lower()] = v.strip()
    if "total" in vals and "used" in vals:
        return f"Tárhely: {vals['used']} használt / {vals['total']} összesen"
    return ""


def gd_unit_path():
    return os.path.join(os.path.expanduser("~"), ".config", "systemd", "user", GD_UNIT)


def gd_systemd_user():
    rc, _ = gd_run(["systemctl", "--user", "show-environment"], timeout=10)
    return rc == 0


def gd_mounted(mp):
    try:
        return os.path.ismount(mp)
    except OSError:
        return False


def gd_state(mp):
    st = {"mounted": gd_mounted(mp), "active": False, "enabled": False}
    if shutil.which("systemctl"):
        st["active"] = gd_run(["systemctl", "--user", "is-active", GD_UNIT], 10)[0] == 0
        st["enabled"] = gd_run(["systemctl", "--user", "is-enabled", GD_UNIT], 10)[0] == 0
    return st


def gd_mount_args(mp):
    return ["mount", f"{GD_REMOTE}:", mp, "--vfs-cache-mode", "full", "--vfs-cache-max-size", "2G",
            "--vfs-cache-max-age", "24h", "--dir-cache-time", "5m", "--poll-interval", "30s"]


def gd_write_unit(mp):
    exe = shutil.which("rclone")
    fm = shutil.which("fusermount3") or shutil.which("fusermount")
    if not exe or not fm:
        raise RuntimeError("Az rclone vagy a fuse3 nincs telepítve.")
    text = ("[Unit]\nDescription=Google Drive csatlakoztatása (rclone)\nAfter=network-online.target\n"
            "Wants=network-online.target\n\n[Service]\nType=notify\n"
            f"ExecStart={exe} {' '.join(gd_mount_args(mp))}\n"
            f"ExecStop={fm} -u {mp}\nRestart=on-failure\nRestartSec=15\nTimeoutStartSec=90\n\n"
            "[Install]\nWantedBy=default.target\n")
    path = gd_unit_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path


def gd_start(mp, autostart=True):
    """A Google Drive csatlakoztatása a felhasználó saját folyamataként (systemd --user, vagy tartalék: háttérfolyamat)."""
    mp = gd_check_mount(mp)
    if gd_mounted(mp):
        return f"A Google Drive már csatlakoztatva van: {mp}"
    if not os.path.isdir(mp) or not os.access(mp, os.W_OK):
        raise RuntimeError("A csatlakozási mappa nem létezik vagy nem a te tulajdonodban van.")
    if gd_systemd_user() and shutil.which("systemctl"):
        gd_write_unit(mp)
        gd_run(["systemctl", "--user", "daemon-reload"], 20)
        gd_run(["systemctl", "--user", "enable" if autostart else "disable", GD_UNIT], 20)
        rc, out = gd_run(["systemctl", "--user", "restart", GD_UNIT], 120)
        for _ in range(40):
            if gd_mounted(mp):
                break
            time.sleep(0.5)
        if not gd_mounted(mp):
            _, log = gd_run(["journalctl", "--user", "-u", GD_UNIT, "-n", "5", "--no-pager", "-o", "cat"], 10)
            raise RuntimeError("A csatlakoztatás nem sikerült: " + (log.strip().splitlines()[-1][:200] if log.strip() else out.strip()[:200]))
    else:
        p = subprocess.run([shutil.which("rclone")] + gd_mount_args(mp) + ["--daemon"], capture_output=True, text=True)
        for _ in range(40):
            if gd_mounted(mp):
                break
            time.sleep(0.5)
        if not gd_mounted(mp):
            raise RuntimeError("A csatlakoztatás nem sikerült: " + (p.stderr.strip()[-200:] or "ismeretlen hiba"))
    return f"A Google Drive csatlakoztatva: {mp}"


def gd_stop(mp):
    mp = gd_check_mount(mp)
    if shutil.which("systemctl") and os.path.exists(gd_unit_path()):
        gd_run(["systemctl", "--user", "stop", GD_UNIT], 60)
    if gd_mounted(mp):
        fm = shutil.which("fusermount3") or shutil.which("fusermount")
        if fm:
            gd_run([fm, "-u", mp], 30)
    for _ in range(20):
        if not gd_mounted(mp):
            return "A Google Drive lecsatlakoztatva."
        time.sleep(0.5)
    raise RuntimeError("A mappa használatban van (nyitott fájl vagy mappa): zárd be, majd próbáld újra.")


def gd_logout(mp):
    exe = shutil.which("rclone")
    try:
        gd_stop(mp)
    except RuntimeError:
        raise RuntimeError("Előbb zárd be a Google Drive mappában nyitva lévő fájlokat, hogy le lehessen csatlakoztatni.")
    if shutil.which("systemctl"):
        gd_run(["systemctl", "--user", "disable", GD_UNIT], 20)
    try:
        os.remove(gd_unit_path())
    except OSError:
        pass
    if exe:
        gd_run([exe, "config", "disconnect", f"{GD_REMOTE}:"], 30)
        gd_run([exe, "config", "delete", GD_REMOTE], 30)
    return "Kijelentkeztél: a Google-fiók hozzáférési kulcsa törölve lett erről a gépről."


# ------------------------------------------------------------ szülői felügyelet (időkorlát + webszűrés)
PC_POLICY = f"/etc/{APP_NAME}/parental.json"                 # a szabályok (jelszót nem tartalmaz)
PC_DIR = f"/etc/{APP_NAME}/parental"
PC_APPLIED = f"/var/lib/{APP_NAME}-parental.json"            # az utoljára alkalmazott felhasználók (visszaállításhoz)
PC_UNIT = f"{APP_NAME}-parental-dns.service"
PC_TABLE = "parental_filter"
PC_PORT = 5353
PC_PROVIDERS = {
    "cleanbrowsing": ("CleanBrowsing Family: felnőtt tartalom, proxy/VPN-oldalak tiltása, SafeSearch kényszerítése",
                      ["185.228.168.168", "185.228.169.168"]),
    "cloudflare": ("Cloudflare Families: kártevők és felnőtt tartalom tiltása", ["1.1.1.3", "1.0.0.3"]),
    "opendns": ("OpenDNS FamilyShield: felnőtt tartalom tiltása", ["208.67.222.123", "208.67.220.123"]),
}
# nyilvános DNS/DoH-szolgáltatók, amelyekhez a szűrt felhasználó nem kapcsolódhat (a szűrés megkerülése ellen)
PC_DOH4 = ["1.1.1.1", "1.0.0.1", "1.1.1.2", "1.0.0.2", "1.1.1.3", "1.0.0.3", "8.8.8.8", "8.8.4.4", "9.9.9.9",
           "9.9.9.10", "149.112.112.112", "149.112.112.10", "208.67.222.222", "208.67.220.220", "208.67.222.123",
           "208.67.220.123", "94.140.14.14", "94.140.15.15", "185.228.168.9", "185.228.169.9", "185.228.168.168",
           "185.228.169.168", "76.76.2.0", "76.76.10.0", "45.90.28.0", "45.90.30.0", "64.6.64.6", "64.6.65.6",
           "8.26.56.26", "8.20.247.20", "156.154.70.1", "156.154.71.1"]
PC_DOH6 = ["2606:4700:4700::1111", "2606:4700:4700::1001", "2606:4700:4700::1113", "2606:4700:4700::1003",
           "2001:4860:4860::8888", "2001:4860:4860::8844", "2620:fe::fe", "2620:fe::9"]
PC_DOMAIN_RE = re.compile(r"^(?=.{4,253}$)[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$")
PC_DOH_JSON = {
    "/etc/firefox/policies/policies.json": '{"policies": {"DNSOverHTTPS": {"Enabled": false, "Locked": true}}}\n',
    "/etc/chromium/policies/managed/parental-doh.json": '{"DnsOverHttpsMode": "off"}\n',
    "/etc/opt/chrome/policies/managed/parental-doh.json": '{"DnsOverHttpsMode": "off"}\n',
}


def pc_read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, type(default)) else default
    except (OSError, ValueError):
        return default


def pc_write_json(path, data, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def pc_regular_users():
    return {u.pw_name: u.pw_uid for u in pwd.getpwall() if US_UID_MIN <= u.pw_uid < US_UID_MAX}


def pc_members(kind, name):
    """Egy profil érintett (valódi) felhasználói."""
    users = pc_regular_users()
    if kind == "user":
        return [name] if name in users else []
    try:
        g = grp.getgrnam(name)
    except KeyError:
        return []
    out = {m for m in g.gr_mem if m in users}
    out |= {n for n, _uid in users.items() if pwd.getpwnam(n).pw_gid == g.gr_gid}
    return sorted(out)


def pc_effective(policy):
    """Felhasználónként a hatályos profil: a csoportprofilt a felhasználói profil felülírja."""
    eff = {}
    for e in sorted(policy.get("profiles", []), key=lambda e: 0 if e["kind"] == "group" else 1):
        for u in pc_members(e["kind"], e["name"]):
            eff[u] = e
    return eff


def pc_default_time():
    days = {str(d): {"on": True, "min": 120 if d <= 5 else 180} for d in range(1, 8)}
    return {"enabled": True, "days": days,
            "window": {"work": {"on": False, "from": 7, "to": 21}, "weekend": {"on": False, "from": 8, "to": 22}}}


def pc_clean_policy(p):
    if not isinstance(p, dict):
        raise RuntimeError("Hibás szabályfájl.")
    flt = p.get("filter") if isinstance(p.get("filter"), dict) else {}
    prov = flt.get("provider", "cleanbrowsing")
    if prov not in PC_PROVIDERS:
        raise RuntimeError("Ismeretlen szűrőszolgáltatás.")
    block, seen_d = [], set()
    for d in flt.get("block", []) or []:
        d = str(d).strip().lower().lstrip(".")
        if d.startswith("www."):
            d = d[4:]
        if not d:
            continue
        if not PC_DOMAIN_RE.match(d):
            raise RuntimeError(f"Érvénytelen tartománynév a tiltólistában: {d[:60]}")
        if d not in seen_d:
            seen_d.add(d)
            block.append(d)
    if len(block) > 1000:
        raise RuntimeError("A tiltólista legfeljebb 1000 tételes lehet.")
    profiles, seen = [], set()
    for e in p.get("profiles", []) or []:
        kind, name = e.get("kind"), e.get("name")
        if kind not in ("user", "group") or not isinstance(name, str) or not US_ANY_NAME_RE.match(name):
            raise RuntimeError("Hibás profil.")
        if (kind, name) in seen:
            raise RuntimeError(f"Ez a profil már létezik: {name}")
        seen.add((kind, name))
        if kind == "user":
            if name not in pc_regular_users():
                raise RuntimeError(f"Nincs ilyen (nem rendszer-) felhasználó: {name}")
        else:
            try:
                grp.getgrnam(name)
            except KeyError:
                raise RuntimeError(f"Nincs ilyen csoport: {name}")
        t = e.get("time") if isinstance(e.get("time"), dict) else {}
        time_ok = {"enabled": bool(t.get("enabled")), "days": {}, "window": {}}
        for d in range(1, 8):
            dd = (t.get("days") or {}).get(str(d)) or {}
            try:
                mins = int(dd.get("min", 120))
            except (TypeError, ValueError):
                raise RuntimeError("Hibás időkorlát.")
            if not 5 <= mins <= 1440:
                raise RuntimeError("Az időkorlát napi 5 perc és 24 óra között lehet.")
            time_ok["days"][str(d)] = {"on": bool(dd.get("on", True)), "min": mins}
        for key in ("work", "weekend"):
            w = (t.get("window") or {}).get(key) or {}
            try:
                fr, to = int(w.get("from", 0)), int(w.get("to", 24))
            except (TypeError, ValueError):
                raise RuntimeError("Hibás időszak.")
            if bool(w.get("on")) and not (0 <= fr <= 23 and 1 <= to <= 24 and fr < to):
                raise RuntimeError("A használható időszak kezdete előbb legyen, mint a vége (0–24 óra).")
            time_ok["window"][key] = {"on": bool(w.get("on")), "from": fr, "to": to}
        if time_ok["enabled"] and not any(v["on"] for v in time_ok["days"].values()):
            raise RuntimeError(f"A(z) {name} profilnál legalább egy napot engedélyezni kell.")
        profiles.append({"kind": kind, "name": name, "time": time_ok, "filter": bool(e.get("filter"))})
    return {"version": 1, "filter": {"provider": prov, "block": block}, "profiles": profiles}


def pc_hours(window, day):
    """A timekpr "engedélyezett órák" listája az adott napra (1 = hétfő … 7 = vasárnap)."""
    w = window["work" if day <= 5 else "weekend"]
    fr, to = (w["from"], w["to"]) if w["on"] else (0, 24)
    return ";".join(str(h) for h in range(fr, to))


def pc_apply_time(ta, user, t):
    """Időkorlát beállítása egy felhasználónak; t=None vagy kikapcsolt: korlátozás nélküli állapot."""
    if not t or not t["enabled"]:
        t = {"days": {str(d): {"on": True, "min": 1440} for d in range(1, 8)},
             "window": {"work": {"on": False, "from": 0, "to": 24}, "weekend": {"on": False, "from": 0, "to": 24}}}
    days = [d for d in range(1, 8) if t["days"][str(d)]["on"]]
    hrun([ta, "--setalloweddays", user, ";".join(str(d) for d in days)])
    hrun([ta, "--settimelimits", user, ";".join(str(t["days"][str(d)]["min"] * 60) for d in days)])
    hours = {d: pc_hours(t["window"], d) for d in range(1, 8)}
    if len(set(hours.values())) == 1:
        hrun([ta, "--setallowedhours", user, "ALL", hours[1]])
    else:
        for d in range(1, 8):
            hrun([ta, "--setallowedhours", user, str(d), hours[d]])
    hrun([ta, "--setlockouttype", user, "terminate"])
    hrun([ta, "--settrackinactive", user, "false"])


def pc_dnsmasq_conf(provider, block):
    ipv6 = os.path.exists("/proc/net/if_inet6") and "00000000000000000000000000000001" in open("/proc/net/if_inet6").read()
    lines = ["# A(z) " + APP_NAME + " szülői felügyelete hozta létre, kézzel ne szerkeszd.",
             f"port={PC_PORT}", "listen-address=127.0.0.1" + (",::1" if ipv6 else ""), "bind-interfaces",
             "no-resolv", "no-hosts", "no-poll", "domain-needed", "bogus-priv", "cache-size=2000"]
    lines += [f"server={ip}" for ip in PC_PROVIDERS[provider][1]]
    lines += ["# a böngészők automatikus (DoH) átállásának tiltása",
              "address=/use-application-dns.net/", "address=/mask.icloud.com/", "address=/mask-h2.icloud.com/"]
    for d in block:
        lines += [f"address=/{d}/0.0.0.0", f"address=/{d}/::"]
    return "\n".join(lines) + "\n"


def pc_nft_rules(uids):
    s = "{ " + ", ".join(str(u) for u in sorted(uids)) + " }"
    return (f"table inet {PC_TABLE}\ndelete table inet {PC_TABLE}\ntable inet {PC_TABLE} {{\n"
            f"    set doh4 {{\n        type ipv4_addr\n        elements = {{ {', '.join(PC_DOH4)} }}\n    }}\n"
            f"    set doh6 {{\n        type ipv6_addr\n        elements = {{ {', '.join(PC_DOH6)} }}\n    }}\n"
            f"    chain dns_redirect {{\n        type nat hook output priority -100; policy accept;\n"
            f"        meta skuid {s} udp dport 53 redirect to :{PC_PORT}\n"
            f"        meta skuid {s} tcp dport 53 redirect to :{PC_PORT}\n    }}\n"
            f"    chain deny_bypass {{\n        type filter hook output priority 0; policy accept;\n"
            f"        meta skuid {s} tcp dport 853 reject\n        meta skuid {s} udp dport 853 reject\n"
            f"        meta skuid {s} ip daddr @doh4 tcp dport 443 reject\n"
            f"        meta skuid {s} ip daddr @doh4 udp dport 443 reject\n"
            f"        meta skuid {s} ip6 daddr @doh6 tcp dport 443 reject\n"
            f"        meta skuid {s} ip6 daddr @doh6 udp dport 443 reject\n    }}\n}}\n")


def pc_unit_text(nft, dnsmasq):
    return (f"[Unit]\nDescription=Szülői felügyelet: szűrt DNS ({APP_NAME})\nAfter=network.target\n\n[Service]\n"
            f"ExecStartPre={nft} -f {PC_DIR}/rules.nft\nExecStart={dnsmasq} --keep-in-foreground --conf-file={PC_DIR}/dnsmasq.conf\n"
            f"ExecStopPost=-{nft} delete table inet {PC_TABLE}\nRestart=on-failure\nRestartSec=3\n\n"
            "[Install]\nWantedBy=multi-user.target\n")


def pc_doh_policies(on):
    for path, text in PC_DOH_JSON.items():
        try:
            cur = open(path, encoding="utf-8").read() if os.path.exists(path) else None
        except OSError:
            cur = None
        if on:
            if cur is None:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w", encoding="utf-8") as f:
                    f.write(text)
                os.chmod(path, 0o644)
            elif cur != text:
                hlog(f"Megjegyzés: a(z) {path} már létezik (nem a programé), nem módosítom.")
        elif cur == text:
            os.remove(path)


def pc_apply_filter(uids, provider, block):
    unit = f"/etc/systemd/system/{PC_UNIT}"
    if not uids:
        hrun(["systemctl", "disable", "--now", PC_UNIT], check=False)
        nft = sbin_which("nft")
        if nft:
            hrun([nft, "delete", "table", "inet", PC_TABLE], check=False)
        for f in (unit, f"{PC_DIR}/rules.nft", f"{PC_DIR}/dnsmasq.conf"):
            if os.path.exists(f):
                os.remove(f)
        pc_doh_policies(False)
        hrun(["systemctl", "daemon-reload"], check=False)
        return
    nft, dnsmasq = sbin_which("nft"), sbin_which("dnsmasq")
    if not nft or not dnsmasq:
        raise RuntimeError("A webszűrés eszközei nincsenek telepítve (dnsmasq-base, nftables).")
    os.makedirs(PC_DIR, mode=0o755, exist_ok=True)
    conf, rules = f"{PC_DIR}/dnsmasq.conf", f"{PC_DIR}/rules.nft"
    with open(conf, "w", encoding="utf-8") as f:
        f.write(pc_dnsmasq_conf(provider, block))
    with open(rules, "w", encoding="utf-8") as f:
        f.write(pc_nft_rules(uids))
    if hrun([dnsmasq, "--test", f"--conf-file={conf}"], check=False) != 0:
        raise RuntimeError("A szűrő beállítása (dnsmasq) hibás, ezért nem kapcsolom be.")
    if hrun([nft, "-c", "-f", rules], check=False) != 0:
        raise RuntimeError("A szűrőszabályok (nftables) hibásak, ezért nem kapcsolom be.")
    with open(unit, "w", encoding="utf-8") as f:
        f.write(pc_unit_text(nft, dnsmasq))
    pc_doh_policies(True)
    hrun(["systemctl", "daemon-reload"])
    hrun(["systemctl", "enable", PC_UNIT])
    hrun(["systemctl", "restart", PC_UNIT])
    if hrun(["systemctl", "is-active", "--quiet", PC_UNIT], check=False) != 0:
        raise RuntimeError("A szűrő szolgáltatása nem indult el (részletek: journalctl -u " + PC_UNIT + ").")


def pc_userinfo(user):
    ta = shutil.which("timekpra")
    if not ta:
        return {}
    p = subprocess.run([ta, "--userinfo", user], capture_output=True, text=True)
    kv = {}
    for line in p.stdout.splitlines():
        k, _, v = line.partition(":")
        if v.strip():
            kv[k.strip()] = v.strip()
    def num(key):
        try:
            return int(kv.get(key, ""))
        except ValueError:
            return None
    return {"left": num("TIME_LEFT_DAY"), "spent": num("TIME_SPENT_DAY")}


def pc_status_data(policy):
    info = {u: pc_userinfo(u) for u in pc_effective(policy)} if shutil.which("timekpra") else {}
    return {"policy": policy, "info": info}


def op_pc_status(r):
    policy = pc_clean_policy(pc_read_json(PC_POLICY, {"profiles": []}))
    return "Állapot lekérdezve.", pc_status_data(policy)


def op_pc_apply(r):
    policy = pc_clean_policy(r.get("policy"))
    eff = pc_effective(policy)
    prev = pc_read_json(PC_APPLIED, {"users": []})
    prev_users = [u for u in prev.get("users", []) if isinstance(u, str)]
    need_time = any(e["time"]["enabled"] for e in eff.values()) or any(u not in eff for u in prev_users)
    ta = shutil.which("timekpra")
    errors = []
    if need_time:
        if not ta:
            raise RuntimeError("Az időkorlát programja (timekpr-next) nincs telepítve.")
        if hrun(["systemctl", "is-active", "--quiet", "timekpr.service"], check=False) != 0:
            hrun(["systemctl", "enable", "--now", "timekpr.service"], check=False)
            time.sleep(2)
        users_now = pc_regular_users()
        for u in sorted(set(eff) | set(prev_users)):
            if u not in users_now:
                continue
            try:
                pc_apply_time(ta, u, eff[u]["time"] if u in eff else None)
            except Exception as e:  # noqa: BLE001
                errors.append(f"{u}: {str(e)[:80]}")
    fuids = sorted({pwd.getpwnam(u).pw_uid for u, e in eff.items() if e["filter"]})
    try:
        pc_apply_filter(fuids, policy["filter"]["provider"], policy["filter"]["block"])
    except Exception as e:  # noqa: BLE001
        errors.append(str(e))
    pc_write_json(PC_POLICY, policy)
    pc_write_json(PC_APPLIED, {"users": sorted(eff)}, 0o600)
    if errors:
        raise RuntimeError("Részben sikerült: " + " | ".join(errors))
    return f"A szülői felügyelet beállításai alkalmazva ({len(eff)} felhasználóra).", pc_status_data(policy)


def pc_load_safe():
    """A szabályfájl beolvasása root nélkül; a már nem létező felhasználók/csoportok profiljait kihagyja."""
    raw = pc_read_json(PC_POLICY, {"profiles": []})
    users = pc_regular_users()
    keep = []
    for e in raw.get("profiles", []) if isinstance(raw.get("profiles"), list) else []:
        try:
            if e.get("kind") == "user" and e.get("name") not in users:
                continue
            if e.get("kind") == "group":
                grp.getgrnam(e.get("name"))
            keep.append(e)
        except (KeyError, AttributeError, TypeError):
            continue
    raw["profiles"] = keep
    try:
        return pc_clean_policy(raw)
    except RuntimeError:
        return {"version": 1, "filter": {"provider": "cleanbrowsing", "block": []}, "profiles": []}


# ------------------------------------------------------------ időzítő (cron)
TM_SYS_FILE = f"/etc/cron.d/{APP_NAME}-timer"                  # a rendszerszintű feladatok (a program kezeli)
TM_SCRIPT = f"{LIBDIR}/shutdown-timer.sh"                      # a kikapcsolás-sablon indítóscriptje
TM_TPL_NAME = "Sablon: a gép automatikus kikapcsolása"
TM_SYS_HEADER = [f"# A(z) {APP_TITLE} Időzítő oldala kezeli ezt a fájlt (a #@ kezdetű sorokat ne szerkeszd kézzel).",
                 "SHELL=/bin/sh",
                 "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"]
TM_SPECIALS = ("@reboot", "@hourly", "@daily", "@midnight", "@weekly", "@monthly", "@yearly", "@annually")
TM_MONTHS = {n: i + 1 for i, n in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"))}
TM_WDAYS = {n: i for i, n in enumerate(("sun", "mon", "tue", "wed", "thu", "fri", "sat"))}
TM_LIMITS = ((0, 59, {}), (0, 23, {}), (1, 31, {}), (1, 12, TM_MONTHS), (0, 7, TM_WDAYS))
TM_FIELD_NAMES = ("perc", "óra", "a hónap napja", "hónap", "a hét napja")
TM_FIELD_RE = re.compile(r"(\*|[A-Za-z0-9]+(?:-[A-Za-z0-9]+)?)(?:/([0-9]{1,3}))?")
TM_DAY_SHORT = ("H", "K", "Sze", "Cs", "P", "Szo", "V")
TM_DAY_FULL = ("Hétfő", "Kedd", "Szerda", "Csütörtök", "Péntek", "Szombat", "Vasárnap")


def tm_check_schedule(s):
    """Egy cron-időzítés ellenőrzése (5 mező vagy @-os rövidítés); a rendezett alakot adja vissza."""
    s = str(s or "").strip()
    if s in TM_SPECIALS:
        return s
    f = s.split()
    if len(f) != 5:
        raise RuntimeError("Az időzítés öt mezőből áll (perc óra nap hónap hét-napja), vagy @-os rövidítés (pl. @reboot).")
    for i, part in enumerate(f):
        lo, hi, names = TM_LIMITS[i]
        for item in part.split(","):
            m = TM_FIELD_RE.fullmatch(item)
            if not m:
                raise RuntimeError(f"Hibás érték a(z) {TM_FIELD_NAMES[i]} mezőben: {item[:30]}")
            base, step = m.groups()
            if step is not None and int(step) < 1:
                raise RuntimeError(f"Hibás lépésköz a(z) {TM_FIELD_NAMES[i]} mezőben.")
            if base == "*":
                continue
            for v in base.split("-"):
                n = int(v) if v.isdigit() else names.get(v.lower())
                if n is None or not lo <= n <= hi:
                    raise RuntimeError(f"A(z) {TM_FIELD_NAMES[i]} mező értéke {lo} és {hi} között lehet: {v[:20]}")
    return " ".join(f)


def tm_job_from_line(s, system):
    if not s or s.startswith("#"):
        return None
    if s.startswith("@"):
        parts = s.split(None, 1)
        if parts[0] not in TM_SPECIALS or len(parts) < 2:
            return None
        sched, rest = parts[0], parts[1]
    else:
        parts = s.split(None, 5)
        if len(parts) < 6:
            return None
        sched, rest = " ".join(parts[:5]), parts[5]
        try:
            tm_check_schedule(sched)
        except RuntimeError:
            return None
    user = ""
    if system:
        up = rest.split(None, 1)
        if len(up) < 2:
            return None
        user, rest = up
    return {"schedule": sched, "user": user, "command": rest.strip().replace("\\%", "%")}


def tm_parse(text, system):
    """A crontab szövegéből (kezdősorok, feladatok); ami nem feladat, azt változatlanul megőrzi."""
    pre, jobs, meta = [], [], {}
    for raw in text.splitlines():
        s = raw.strip()
        if not s:
            continue
        if s.startswith("#@name "):
            meta["name"] = s[7:].strip()
            continue
        if s.startswith("#@tpl "):
            meta["tpl"] = s[6:].strip()
            continue
        enabled = True
        if s.startswith("#@off "):
            enabled, s = False, s[6:].strip()
        job = tm_job_from_line(s, system)
        if job:
            job.update(enabled=enabled, name=meta.get("name", ""), tpl=meta.get("tpl", ""))
            jobs.append(job)
            meta = {}
        else:
            meta = {}
            pre.append(raw.rstrip())
    return pre, jobs


def tm_render(pre, jobs, system):
    out = list(pre)
    for j in jobs:
        out.append("")
        if j.get("name"):
            out.append("#@name " + j["name"])
        if j.get("tpl"):
            out.append("#@tpl " + j["tpl"])
        line = j["schedule"] + ((" " + j["user"]) if system else "") + " " + j["command"].replace("%", "\\%")
        out.append(line if j.get("enabled", True) else "#@off " + line)
    return "\n".join(out).strip("\n") + "\n"


def tm_scope(r):
    scope = r.get("scope")
    if scope == "system":
        return "system", ""
    if scope == "user":
        u = str(r.get("user", ""))
        if not US_ANY_NAME_RE.match(u):
            raise RuntimeError("Hibás felhasználónév.")
        try:
            pw = pwd.getpwnam(u)
        except KeyError:
            raise RuntimeError(f"Nincs ilyen felhasználó: {u}")
        if pw.pw_uid != 0 and not US_UID_MIN <= pw.pw_uid < US_UID_MAX:
            raise RuntimeError("Rendszerfelhasználó időzítései itt nem szerkeszthetők.")
        return "user", u
    raise RuntimeError("Ismeretlen időzítési terület.")


def tm_read(scope, user):
    if scope == "system":
        try:
            with open(TM_SYS_FILE, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            text = ""
    else:
        try:
            p = subprocess.run(["crontab", "-l", "-u", user], capture_output=True, text=True,
                               encoding="utf-8", errors="replace")
            text = p.stdout if p.returncode == 0 else ""
        except OSError:
            text = ""
    return tm_parse(text, scope == "system")


def tm_write(scope, user, pre, jobs):
    text = tm_render(pre, jobs, scope == "system")
    if scope == "system":
        put(TM_SYS_FILE, text, 0o644)
    elif not pre and not jobs:
        hrun(["crontab", "-r", "-u", user], check=False)
    else:
        hrun(["crontab", "-u", user, "-"], stdin_text=text.rstrip("\n"))


def tm_read_me():
    """A bejelentkezett felhasználó saját crontabja: rendszergazdai jog nélkül, közvetlenül olvasható."""
    try:
        p = subprocess.run(["crontab", "-l"], capture_output=True, text=True, encoding="utf-8", errors="replace")
    except OSError:
        raise RuntimeError("A crontab program nincs telepítve (a cron telepítéséhez rendszergazdai jog kell).")
    return tm_parse(p.stdout if p.returncode == 0 else "", False)


def tm_write_me(pre, jobs):
    try:
        if not pre and not jobs:
            p = subprocess.run(["crontab", "-r"], capture_output=True, text=True)
        else:
            p = subprocess.run(["crontab", "-"], input=tm_render(pre, jobs, False), capture_output=True, text=True,
                               encoding="utf-8")
    except OSError:
        raise RuntimeError("A crontab program nincs telepítve (a cron telepítéséhez rendszergazdai jog kell).")
    if p.returncode != 0 and jobs:
        raise RuntimeError("A crontab nem fogadta el a feladatokat: " + (p.stderr or "").strip()[:200])


def tm_ensure_cron():
    if not pkg_ok("cron"):
        hlog("A cron nincs telepítve, telepítem…")
        hrun(["apt-get", "update"], check=False)
        hrun(["apt-get", "install", "-y", "cron"])
    if hrun(["systemctl", "is-active", "--quiet", "cron.service"], check=False) != 0:
        hrun(["systemctl", "enable", "--now", "cron.service"], check=False)


def tm_clean_job(j, system):
    if not isinstance(j, dict):
        raise RuntimeError("Hibás feladat.")
    name = str(j.get("name", "")).strip()
    if len(name) > 80 or re.search(r"[\x00-\x1f\x7f]", name):
        raise RuntimeError("A megnevezés egy soros, legfeljebb 80 karakteres lehet.")
    sched = tm_check_schedule(j.get("schedule"))
    cmd = str(j.get("command", "")).strip()
    if not cmd:
        raise RuntimeError("A parancs nem lehet üres.")
    if len(cmd) > 1000 or re.search(r"[\x00-\x08\x0a-\x1f\x7f]", cmd):
        raise RuntimeError("A parancs egy soros, legfeljebb 1000 karakteres lehet.")
    user = ""
    if system:
        user = str(j.get("user") or "root")
        if not US_ANY_NAME_RE.match(user):
            raise RuntimeError("Hibás futtató felhasználó.")
        try:
            pwd.getpwnam(user)
        except KeyError:
            raise RuntimeError(f"Nincs ilyen felhasználó: {user}")
    tpl = str(j.get("tpl", "")) if system else ""
    if not re.fullmatch(r"shutdown[a-z0-9_=:, .-]{0,100}", tpl):
        tpl = ""
    return {"name": name, "schedule": sched, "user": user, "command": cmd, "enabled": bool(j.get("enabled", True)),
            "tpl": tpl}


def tm_collect():
    cron = pkg_ok("cron")
    _pre, system_jobs = tm_read("system", "")
    users = {}
    for u in ["root"] + sorted(pc_regular_users()):
        users[u] = tm_read("user", u)[1] if cron else []
    return {"cron": cron, "system": system_jobs, "users": users}


def op_timer_list(r):
    return "Az időzített feladatok listája frissítve.", tm_collect()


def op_timer_save(r):
    scope, user = tm_scope(r)
    system = scope == "system"
    raw = r.get("jobs")
    if not isinstance(raw, list) or len(raw) > 300:
        raise RuntimeError("Hibás feladatlista.")
    jobs = [tm_clean_job(j, system) for j in raw]
    tm_ensure_cron()
    pre, _old = tm_read(scope, user)
    if system and not pre and not _old:
        pre = list(TM_SYS_HEADER)
    tm_write(scope, user, pre, jobs)
    return "Az időzített feladatok mentve.", tm_collect()


def tm_shutdown_script():
    return f"""#!/bin/sh
# {APP_TITLE}: a gép időzített kikapcsolása (az Időzítő oldal sablonja hozza létre, kézzel ne szerkeszd).
# Használat: shutdown-timer.sh <figyelmeztetés percben>
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
WARN="${{1:-0}}"
case "$WARN" in ''|*[!0-9]*) WARN=0 ;; esac
if [ "$WARN" -gt 0 ]; then
    MSG="A gép $WARN perc múlva kikapcsol. Mentsd el a munkádat!"
    if command -v notify-send >/dev/null 2>&1; then
        loginctl list-sessions --no-legend 2>/dev/null | while read -r sid uid user rest; do
            [ "$uid" -ge 1000 ] 2>/dev/null || continue
            [ -S "/run/user/$uid/bus" ] || continue
            runuser -u "$user" -- env DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$uid/bus" \\
                notify-send -u critical -t 0 "Kikapcsolás" "$MSG" >/dev/null 2>&1 &
        done
    fi
    exec shutdown -P "+$WARN" "$MSG"
fi
exec shutdown -P now "A gép kikapcsol."
"""


def op_timer_template(r):
    enabled = bool(r.get("enabled"))
    m = re.fullmatch(r"([01]?[0-9]|2[0-3]):([0-5][0-9])", str(r.get("time", "")))
    if not m:
        raise RuntimeError("Az időpont ÓÓ:PP alakú legyen (pl. 22:30).")
    hh, mi = int(m.group(1)), int(m.group(2))
    try:
        days = sorted({int(d) for d in (r.get("days") or [])})
        warn = int(r.get("warn", 0))
    except (TypeError, ValueError):
        raise RuntimeError("Hibás nap vagy figyelmeztetési idő.")
    if not days or not set(days) <= set(range(1, 8)):
        raise RuntimeError("Legalább egy napot jelölj ki.")
    if not 0 <= warn <= 120:
        raise RuntimeError("A figyelmeztetés 0 és 120 perc között lehet.")
    pre, jobs = tm_read("system", "")
    old = next((j for j in jobs if j["tpl"].startswith("shutdown")), None)
    if not enabled and not old:
        return "A kikapcsolás időzítése nincs élesítve, nincs mit kikapcsolni.", tm_collect()
    total, shift = hh * 60 + mi - warn, 0           # a figyelmeztetés miatt korábban indul a script
    while total < 0:
        total += 1440
        shift -= 1
    cron_days = sorted({(d - 1 + shift) % 7 + 1 for d in days})
    dow = "*" if len(cron_days) == 7 else ",".join(str(d) for d in cron_days)
    job = {"name": TM_TPL_NAME, "schedule": f"{total % 60} {total // 60} * * {dow}", "user": "root",
           "command": f"{TM_SCRIPT} {warn}", "enabled": enabled,
           "tpl": f"shutdown time={hh:02d}:{mi:02d} days={','.join(str(d) for d in days)} warn={warn}"}
    if enabled:
        tm_ensure_cron()
        put(TM_SCRIPT, tm_shutdown_script(), 0o755)
        if warn and not shutil.which("notify-send"):
            hrun(["apt-get", "install", "-y", "libnotify-bin"], check=False)
    if old:
        jobs = [job if j is old else j for j in jobs]
    else:
        jobs.append(job)
    if not pre and not old:
        pre = list(TM_SYS_HEADER)
    tm_write("system", "", pre, jobs)
    return ("A gép automatikus kikapcsolása élesítve." if enabled else "A gép automatikus kikapcsolása kikapcsolva."), tm_collect()


def op_timer_cancel(r):
    rc = hrun([sbin_which("shutdown") or "shutdown", "-c"], check=False)
    return ("A folyamatban lévő kikapcsolás megszakítva." if rc == 0
            else "Nem volt folyamatban lévő (előre ütemezett) kikapcsolás."), None


# --- a GUI által is használt, tisztán számító segédek (ütemezés összeállítása / felismerése / leírása)
def tm_days_text(days):
    """Napszámok (1 = hétfő … 7 = vasárnap) cron-alakban: a sorozatokat tartománnyá vonja össze."""
    days = sorted(set(days))
    if len(days) == 7:
        return "*"
    out, i = [], 0
    while i < len(days):
        j = i
        while j + 1 < len(days) and days[j + 1] == days[j] + 1:
            j += 1
        out.append(str(days[i]) if j == i else (f"{days[i]},{days[j]}" if j == i + 1 else f"{days[i]}-{days[j]}"))
        i = j + 1
    return ",".join(out)


def tm_build(mode, n=15, mi=0, ho=0, days=None, dom=1, expr=""):
    if mode == "minute":
        return "* * * * *"
    if mode == "every_n":
        return f"*/{int(n)} * * * *"
    if mode == "hourly":
        return f"{int(mi)} * * * *"
    if mode == "daily":
        return f"{int(mi)} {int(ho)} * * {tm_days_text(days or range(1, 8))}"
    if mode == "monthly":
        return f"{int(mi)} {int(ho)} {int(dom)} * *"
    if mode == "reboot":
        return "@reboot"
    return str(expr).strip()


def tm_expand_dow(s):
    out = set()
    for item in s.split(","):
        m = re.fullmatch(r"([0-7])(?:-([0-7]))?", item)
        if not m:
            return None
        a = int(m.group(1))
        b = int(m.group(2)) if m.group(2) else a
        if a > b:
            return None
        out |= {7 if x == 0 else x for x in range(a, b + 1)}
    return sorted(out)


def tm_detect(expr):
    """Egy cron-kifejezésből (mód, paraméterek); amit nem ismer fel, az „egyéni”."""
    e = (expr or "").strip()
    alld = list(range(1, 8))
    special = {"@hourly": ("hourly", {"mi": 0}),
               "@daily": ("daily", {"mi": 0, "ho": 0, "days": alld}), "@midnight": ("daily", {"mi": 0, "ho": 0, "days": alld}),
               "@weekly": ("daily", {"mi": 0, "ho": 0, "days": [7]}),
               "@monthly": ("monthly", {"mi": 0, "ho": 0, "dom": 1})}
    if e == "@reboot":
        return "reboot", {}
    if e in special:
        return special[e]
    f = e.split()
    if len(f) == 5:
        mi, ho, dom, mon, dow = f
        def num(x, lo, hi):
            return int(x) if re.fullmatch(r"[0-9]{1,2}", x) and lo <= int(x) <= hi else None
        if f == ["*"] * 5:
            return "minute", {}
        m = re.fullmatch(r"\*/([0-9]{1,2})", mi)
        if m and 2 <= int(m.group(1)) <= 59 and f[1:] == ["*"] * 4:
            return "every_n", {"n": int(m.group(1))}
        mm = num(mi, 0, 59)
        if mm is not None:
            if ho == "*" and dom == mon == dow == "*":
                return "hourly", {"mi": mm}
            hh = num(ho, 0, 23)
            if hh is not None and mon == "*":
                if dom == "*":
                    days = alld if dow == "*" else tm_expand_dow(dow)
                    if days:
                        return "daily", {"mi": mm, "ho": hh, "days": days}
                elif dow == "*" and num(dom, 1, 31) is not None:
                    return "monthly", {"mi": mm, "ho": hh, "dom": int(dom)}
    return "custom", {"expr": e}


def tm_describe(expr):
    mode, p = tm_detect(expr)
    if mode == "minute":
        return "Minden percben"
    if mode == "every_n":
        return f"{p['n']} percenként"
    if mode == "hourly":
        return f"Óránként, {p['mi']}. percben"
    if mode == "daily":
        d = p["days"]
        label = ("Naponta" if d == list(range(1, 8)) else "Munkanapokon" if d == [1, 2, 3, 4, 5] else
                 "Hétvégén" if d == [6, 7] else TM_DAY_FULL[d[0] - 1] if len(d) == 1 else
                 ", ".join(TM_DAY_SHORT[x - 1] for x in d))
        return f"{label}, {p['ho']:02d}:{p['mi']:02d}"
    if mode == "monthly":
        return f"Havonta, a hónap {p['dom']}. napján, {p['ho']:02d}:{p['mi']:02d}"
    if mode == "reboot":
        return "Rendszerindításkor"
    return p["expr"]


def tm_tpl_parse(tpl):
    """A kikapcsolás-sablon címkéjéből (idő, napok, figyelmeztetés)."""
    kv = dict(x.split("=", 1) for x in str(tpl).split()[1:] if "=" in x)
    m = re.fullmatch(r"([0-9]{1,2}):([0-9]{2})", kv.get("time", ""))
    try:
        days = [int(x) for x in kv.get("days", "").split(",") if x]
        warn = int(kv.get("warn", "0"))
    except ValueError:
        return None
    if not m or not days:
        return None
    return {"hh": int(m.group(1)), "mm": int(m.group(2)), "days": days, "warn": warn}


# ---------------------------------------------------------------- UPDATE modul (GitHub "update" mappa)
# A tároló "update" mappájában lévő *.sh scriptek nevük szerinti sorrendben, root jogokkal futnak le.
# Minden script csak egyszer: a célgépen a végrehajtott scriptek neve és verziója (git blob SHA) a
# UPD_STATE fájlban van nyilvántartva. Minden script mellett kell egy GPG leválasztott aláírás
# (NÉV.sh.sig), amelyet a fent rögzített kulcs (UPD_FPR) készített; aláírás nélkül vagy hibás aláírással semmi nem fut. Módosult script (azonos név, más tartalom) újra függőben lesz.
UPD_DIR_NAME = "update"          # a GitHub-tároló mappája (a UPDATE_URL tárolójában, ugyanazon az ágon)
# ha ide teljes GitHub-linket írtak (…/tree/ÁG/update), abból csak a mappa neve marad
UPD_DIR_NAME = re.sub(r"^https?://github\.com/[^/]+/[^/]+/tree/[^/]+/", "", UPD_DIR_NAME).strip("/")
_upd_m = re.match(r"^https://github\.com/([^/]+)/([^/]+)/blob/([^/]+)/", UPDATE_URL)
UPD_OWNER, UPD_REPO, UPD_BRANCH = _upd_m.groups() if _upd_m else ("", "", "main")
UPD_API = f"https://api.github.com/repos/{UPD_OWNER}/{UPD_REPO}/contents/{UPD_DIR_NAME}?ref={UPD_BRANCH}"
UPD_RAW = f"https://raw.githubusercontent.com/{UPD_OWNER}/{UPD_REPO}/{UPD_BRANCH}/{UPD_DIR_NAME}/"
UPD_WEB = f"https://github.com/{UPD_OWNER}/{UPD_REPO}/tree/{UPD_BRANCH}/{UPD_DIR_NAME}"
UPD_STATE = f"/var/lib/{APP_NAME}/update-state.json"
UPD_LOG = f"/var/log/{APP_NAME}-update.log"
UPD_LOCK = f"/run/{APP_NAME}-update.lock"
UPD_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.sh$")
UPD_MAX_FILE = 1_000_000
UPD_MAX_FILES = 200
UPD_TIMEOUT = 1800               # egy script legfeljebb ennyi másodpercig futhat
UPD_FPR = "3ABD611F9C1787CD41A5629EA7B0EC3A32538630"      # Major Szabolcs <majorsza@gmail.com>
UPD_PUBKEY = """-----BEGIN PGP PUBLIC KEY BLOCK-----

mQINBGON6VIBEADbCLDZRVBHqJW5prW1FsJDITgAg62V1mzN7klqxdx3cNOAx4lM
mLxEXTfmFcxvYuT8s/sIBUbp39Azqz2KPSTqbbkI1GCUab6Xgcfq/oxOEUQzmHhp
GI7+8xhiQZ3VojZzYyKnOXk4V7lbFs52ISNINXQJFznSmJ8FOAlNmtdHgVdN6ma0
lnwKr6KWxOmPybl+vHqSAGjgS2qfBn+k5P7PdLli7GmZZ1yWWltR3xH4dBX86t2O
1tTJHSiL0c7/AaHR0Xyr5XLgvhGvdDTCJ15qnollAAvfffNY7Ev/zqBCEgrGW+wf
CfjK/bV7cU+5An6ZoGC2Lx9vA0pQdxTQvkvqm6oHnvqu7vOXq7rZuKOHBZOBh0Dt
8ZKILcllp9bKvPpfAT1v7q4h1BouS5znj62qnx+0z/Q2+26UrhWOW9FDAoNifYgl
LWIsheZ25sSY34D1JjTGtxW6D4Kki3NcP4CMOD0EzonXhic9IKpVHvdlNxpdlE8Q
pgZYoWfDh970zOEuATKJ1ktDgyAvX7f9az/vtS44BKQEhohho8jsCQrJc7kVtI11
p/CI2Y7JnJW5w6xMBnXkRqIZumT8jHnrvJBLWHpa8NU/CJxl2GQGJvBHRSjMTQFt
h8uhh2+lZU2ac3BpH/v4LTqeL1G1VIGZ8bBMAR3ORq/e4s9lJC76aDEbswARAQAB
tCNNYWpvciBTemFib2xjcyA8bWFqb3JzemFAZ21haWwuY29tPokCUQQTAQgAOxYh
BDq9YR+cF4fNQaVinqew7DoyU4YwBQJjjelSAhsDBQsJCAcCAiICBhUKCQgLAgQW
AgMBAh4HAheAAAoJEKew7DoyU4YwBk0QALCUJw5goPGCNXj0CqHsnHwptCr6cItK
yVHGCFVAIq1WPC4rxlj2S0l0kS1IYkbbxrapB5Fb6/jUV1KyGzYJTKLEzAh+C0o3
T5GdTnNw1q9/OY9PbDWlpyGZyjIou+7uhYEZ32SywLz23T+zotkz3eBCLXCkwFoK
mvzvJYgy3heQT3gZtlvkWZh+AXhiw39a0Ks1pDuiQyJfsVP3SpJWzrS4XDaYVJ+B
TCpm6mI6SkTjP+EifeJMglB0gdbvTkXeQO4cBLfl0F5Sd6mBs06+5rna/O5Q3rV+
dKUv2AX3TGZs4mxzI9Na/4VEzRHTtKsoG5vOP5BHFqC7xUPmHWHBvHAwR/14pQ/G
tHNrmHYQb6Vn1+4rsit80M9SnDZ0rkcyy9ysDemHHqNiybyrrKWm8rHNXiKHXeVb
71oYiaJ5cSr/jpt6qmjx0nF4mjDtq4C0lKc6mm0gMNaI1/xJNxztHWqpGgRqXnVR
S397nlGLXtbOV3aHPmSc28DHlg/IV1hfSCGh10t33NlzG5qPWIwq1sz8/nAe8tlT
zICZgxO+k7F6u40wRn01NrSQv7d3fuFGfk/L6rRFrB6FIaCPQysmq8og80oXveTZ
5Nr/tRCNJTeyp9hh/N01zs3xvBdJr9fCR0jRP9MgyDsT9jkW+mPbcl7D0CUwK11v
6FELjq6bJZ62uQINBGON6VIBEADnF1L7klBy0zWwuaM+bRp87EowtEw2J+EjWJWi
2Ncj9CZycchDJryzjILNhj00a9V9+ze5LIzJT8LFxqqu59cBIa89Zwan63gQz70b
+Z16qqge2byxAUOmKxK1UCY5W+FS2kHbz6s/Ut3a5f2DgPUQijtjc1zSXNCgzAjJ
5RxVwV+v723LvDBVuYQFigmrZEMcoNhEwHyev2PAeN99Yh43SMnzi/Q48oRPs9Cc
DOOwjDb+3q6EgOxJjea9d6rjGJ0mN8jzWXfbFXtQogq0IUH6JhzeE2Q03HOwoUcz
XfsitQAnhFOpr+8b9ztjYrTBTePtvmgRGKHfi5pa2sHFRBW6x/4LFwRgg7+0UAUT
uH/hCEZMfuMa92GFkKDjH9mKMeSdxCzTiWkTi4tX1ToUg0iTevHehaVApmB3fclg
DemzWjAgkKrFBF4pk6J+V1Fk2fNqcdm99Jm7XNyh3OuzU6rhYfPmNzwCMLteTw3c
EBloxCAERokUiEpOgBJWJUtrFZqm2SzCN3FumjDUalRdDziEQn7+MI0JjdtJQBsI
4W3w+oOkzjejCmiPQhaXgb3ZILrsHUjRZatLUDpAUrMAnutxXTBhpamwVg2xsux0
NlfHJ26g1cHJcCW2uI8VvNDhQ35ZXB6RrXQJRboHsMoZ/kVKPmNrvUZF95r9tbHJ
dF/LdwARAQABiQI2BBgBCAAgFiEEOr1hH5wXh81BpWKep7DsOjJThjAFAmON6VIC
GwwACgkQp7DsOjJThjBRBA//VHBtGCbvY+rJlIcrzecgLYI83Tb75GM/p9cBtfN/
UIE4IeHEY+HyCihkGEJNl0SGnmWDAt47NpkiPQbqB/SOoqQosQTtfP7BA6WiivSe
7yaV19ORilUmI6ctWU6RKq/CGygT+op4NwV0z7FkXuB4dFmk7v8NA456dDn9+Ham
zDKaYKdnTL1cCH9rMqDk9scxu3ygrfy/Wg3hWQDLPXHC2D9hGsNtq8QdLjH/wFxg
zN7+Yv3kbMEjQlvmxwuiGmaONf1mBCW+T5tbTNwmCflo3I0VjXgGk0JcEo9SVA6T
Lm1cK8OK63RPHUOVzMzrmHVr6Fqu+thahaFb6NUD1Wl+e5begkwbSQfkokqkbzgk
wPC67SFyywURpI+X/dBuZIPINdZQLYJsN2GdZ99jvuCCEWc04FTyCtomPwSL+89p
iWiGYmZGkRprKjND1xLZPeOtWEsqhuFRimRLDWD8gcMZtmYonI3hIHU6oPk5wlZ6
K4G6xTtlCbnZX/NI5fudRQE2TKDmKsOgP9FfjwnZTZx6CCPwLpsrqEUqAgANTI33
Aoc9Q9ASTRQIgjCo+7w/ZorrGeRjaQePCT/hEYgfFunfJzWkV2EwaXXH+iYTUKCS
GusIcC8J+s7hB3ICMUnbPfagUnnety1bsn0DadvMNo3xRGm/23EosjecSkljc/IA
BkY=
=hMkj
-----END PGP PUBLIC KEY BLOCK-----"""
UPD_TITLE = APP_NAME.split("-")[0].title() + " UPDATE"


def upd_list(cache_path=None):
    """Az update mappa tartalma a GitHub API-ból: [{name, sha, size}], név szerint rendezve.
    Ha van cache_path, ETag-gel kérdez (a 304-es válasz nem számít bele a GitHub kérésszámlálójába)."""
    headers = {"User-Agent": APP_NAME + "-updater", "Accept": "application/vnd.github+json"}
    cache = {}
    if cache_path:
        try:
            with open(cache_path, encoding="utf-8") as f:
                cache = json.load(f)
        except (OSError, ValueError):
            cache = {}
        if cache.get("etag") and cache.get("items") is not None and cache.get("url") == UPD_API:
            headers["If-None-Match"] = cache["etag"]
    req = urllib.request.Request(UPD_API, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read(4_000_000)
            etag = r.headers.get("ETag", "")
        listing = json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 304 and cache.get("items") is not None:
            return cache["items"]
        if e.code == 404:
            raise RuntimeError(f"Az update mappa nem található a GitHubon: {UPD_WEB}")
        if e.code in (403, 429):
            raise RuntimeError("A GitHub átmenetileg korlátozta a lekérdezéseket (óránként kevés kérés engedett ugyanarról az IP-címről). Próbáld később.")
        raise RuntimeError(f"GitHub-hiba a lista lekérésekor: HTTP {e.code}")
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise RuntimeError(f"Nem érhető el a GitHub: {e}")
    if not isinstance(listing, list):
        raise RuntimeError("Váratlan válasz a GitHubtól: az update nem mappa.")
    items, sigs = [], set()
    for it in listing:
        if not isinstance(it, dict) or it.get("type") != "file":
            continue
        name, sha = str(it.get("name", "")), str(it.get("sha", ""))
        if name.endswith(".sig") and UPD_NAME_RE.match(name[:-4]):
            sigs.add(name[:-4])
        elif UPD_NAME_RE.match(name) and re.fullmatch(r"[0-9a-f]{40}", sha):
            items.append({"name": name, "sha": sha, "size": int(it.get("size") or 0)})
    for it in items:
        it["sig"] = it["name"] in sigs
    items.sort(key=lambda x: x["name"])
    if len(items) > UPD_MAX_FILES:
        raise RuntimeError(f"Túl sok frissítés-script az update mappában (több mint {UPD_MAX_FILES}).")
    if cache_path and etag:
        try:
            os.makedirs(os.path.dirname(cache_path), exist_ok=True)
            with open(cache_path, "w", encoding="utf-8") as f:
                json.dump({"etag": etag, "url": UPD_API, "items": items}, f)
        except OSError:
            pass
    return items


def upd_state():
    """A célgépen végrehajtott frissítések nyilvántartása (bárki olvashatja)."""
    try:
        with open(UPD_STATE, encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    if not isinstance(st, dict):
        st = {}
    for k in ("applied", "failed"):
        if not isinstance(st.get(k), dict):
            st[k] = {}
    return st


def upd_classify(items, st):
    """Állapot: done (megvan), new (új), changed (módosult a tárolóban), failed (korábbi futás hibás)."""
    out = []
    for it in items:
        a = st["applied"].get(it["name"])
        if a and a.get("sha") == it["sha"]:
            status = "done"
        elif not it.get("sig"):
            status = "nosig"
        elif a:
            status = "changed"
        elif it["name"] in st["failed"]:
            status = "failed"
        else:
            status = "new"
        out.append(dict(it, status=status, pending=status not in ("done", "nosig"),
                        when=(a or st["failed"].get(it["name"]) or {}).get("when", "")))
    return out


def upd_git_sha(data):
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def upd_fetch(name):
    if not UPD_NAME_RE.match(name[:-4] if name.endswith(".sig") else name):
        raise RuntimeError(f"Érvénytelen fájlnév: {name}")
    url = UPD_RAW + urllib.parse.quote(name)
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or parts.hostname != "raw.githubusercontent.com":
        raise RuntimeError("Csak a GitHub (raw.githubusercontent.com) HTTPS-címéről tölthető le.")
    req = urllib.request.Request(url, headers={"User-Agent": APP_NAME + "-updater", "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = r.read(UPD_MAX_FILE + 1)
    if len(data) > UPD_MAX_FILE:
        raise RuntimeError(f"{name}: gyanúsan nagy fájl, nem fogadom el.")
    return data


def upd_gpg_verify(data, sig, tmp):
    """A script GPG-aláírásának ellenőrzése a beépített kulccsal; hibánál RuntimeError."""
    if not shutil.which("gpg"):
        raise RuntimeError("Az aláírás ellenőrzéséhez a gpg csomag kell.")
    home = os.path.join(tmp, "gnupg")
    os.makedirs(home, mode=0o700, exist_ok=True)
    kf, df, sf = (os.path.join(tmp, n) for n in ("key.asc", "data.sh", "data.sh.sig"))
    for p, b in ((kf, UPD_PUBKEY.encode()), (df, data), (sf, sig)):
        with open(p, "wb") as f:
            f.write(b)
    base = ["gpg", "--homedir", home, "--batch", "--no-tty", "--status-fd", "1"]
    imp = subprocess.run(base + ["--import", kf], capture_output=True, text=True)
    if imp.returncode != 0:
        raise RuntimeError("A beépített GPG-kulcs nem importálható.")
    res = subprocess.run(base + ["--verify", sf, df], capture_output=True, text=True)
    good = valid = False
    for line in res.stdout.splitlines():
        p = line.split()
        if line.startswith("[GNUPG:] GOODSIG"):
            good = True
        elif line.startswith("[GNUPG:] VALIDSIG") and len(p) >= 12:
            valid = valid or UPD_FPR in (p[2].upper(), p[-1].upper())
    if res.returncode != 0 or not (good and valid):
        raise RuntimeError("Érvénytelen vagy nem a megbízott kulccsal készült aláírás.")


def upd_save(st):
    os.makedirs(os.path.dirname(UPD_STATE), exist_ok=True)
    put(UPD_STATE, json.dumps(st, indent=1, ensure_ascii=False, sort_keys=True), 0o644)


def upd_now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def upd_run_items(items, say):
    """A megadott scriptek letöltése, ellenőrzése és futtatása (root). Az első hibánál megáll.
    items: [{name, sha}], a sha a felhasználó által jóváhagyott verzió: ha a letöltött tartalom mást ad, nem fut."""
    import fcntl
    import tempfile
    lock = open(UPD_LOCK, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise RuntimeError("Már fut egy másik frissítés.")
    done = 0
    if not shutil.which("gpg"):
        say("A gpg csomag telepítése az aláírás-ellenőrzéshez…")
        op_pkg({"action": "install", "pkgs": ["gpg"]})
    with tempfile.TemporaryDirectory(prefix="upd-") as tmp:
        os.chmod(tmp, 0o700)
        for it in items:
            name, sha = str(it.get("name", "")), str(it.get("sha", ""))
            if not UPD_NAME_RE.match(name) or not re.fullmatch(r"[0-9a-f]{40}", sha):
                raise RuntimeError(f"Érvénytelen frissítés-azonosító: {name}")
            say(f"=== {name} ({sha[:8]}) ===")
            data = upd_fetch(name)
            if upd_git_sha(data) != sha:
                raise RuntimeError(f"{name}: a GitHubon közben megváltozott a tartalom. Keress újra frissítést.")
            if b"\0" in data or not data.strip():
                raise RuntimeError(f"{name}: nem szöveges vagy üres script.")
            try:
                sig = upd_fetch(name + ".sig")
            except (urllib.error.URLError, OSError):
                raise RuntimeError(f"{name}: nincs hozzá aláírás ({name}.sig), nem futtatom.")
            try:
                upd_gpg_verify(data, sig, tmp)
            except RuntimeError as e:
                raise RuntimeError(f"{name}: {e} A script nem futott le.")
            say(f"{name}: a GPG-aláírás rendben ({UPD_FPR[-16:]}).")
            path = os.path.join(tmp, name)
            with open(path, "wb") as f:
                f.write(data)
            os.chmod(path, 0o700)
            env = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8",
                   "DEBIAN_FRONTEND": "noninteractive", "HOME": "/root", "UPDATE_NAME": name,
                   "UPDATE_SHA": sha, "UPDATE_APP": APP_NAME}
            p = subprocess.Popen(["/bin/bash", path], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, cwd="/", env=env, text=True, errors="replace",
                                 start_new_session=True)
            timer = threading.Timer(UPD_TIMEOUT, lambda: os.killpg(p.pid, 9))
            timer.start()
            try:
                with open(UPD_LOG, "a", encoding="utf-8") as lf:
                    lf.write(f"\n[{upd_now()}] === {name} ({sha}) ===\n")
                    for line in p.stdout:
                        say(line.rstrip("\n"))
                        lf.write(line)
                rc = p.wait()
            finally:
                timer.cancel()
            st = upd_state()
            if rc == 0:
                st["applied"][name] = {"sha": sha, "when": upd_now()}
                st["failed"].pop(name, None)
                upd_save(st)
                done += 1
                say(f"{name}: kész.")
            else:
                st["failed"][name] = {"sha": sha, "when": upd_now(), "rc": rc}
                upd_save(st)
                raise RuntimeError(f"{name} hibával leállt (kilépési kód: {rc}); a többi frissítés nem futott le. "
                                   f"Részletek: {UPD_LOG}")
    return done


def op_upd_run(r):
    items = r.get("items") or []
    if not items:
        return "Nincs végrehajtandó frissítés."
    n = upd_run_items(items, hlog)
    return f"{n} frissítés sikeresen végrehajtva."


def op_upd_mark(r):
    """Megjelölés elvégzettnek futtatás nélkül (pl. kézzel már elvégzett, vagy nem kívánt frissítések)."""
    st = upd_state()
    n = 0
    for it in r.get("items") or []:
        name, sha = str(it.get("name", "")), str(it.get("sha", ""))
        if UPD_NAME_RE.match(name) and re.fullmatch(r"[0-9a-f]{40}", sha):
            st["applied"][name] = {"sha": sha, "when": upd_now(), "marked": True}
            st["failed"].pop(name, None)
            n += 1
    upd_save(st)
    return f"{n} frissítés megjelölve elvégzettként (nem futott le)."


def updates_cli_main():
    """--run-updates: a függőben lévő frissítések végrehajtása felület nélkül (pl. az Időzítőből, rendszerszinten)."""
    try:
        cls = upd_classify(upd_list(), upd_state())
        for i in cls:
            if i["status"] == "nosig":
                print(f"Kihagyva (nincs aláírás): {i['name']}")
        pend = [i for i in cls if i["pending"]]
        if not pend:
            print("Nincs függőben lévő frissítés.")
            return 0
        n = upd_run_items(pend, print)
        print(f"{n} frissítés végrehajtva.")
        return 0
    except RuntimeError as e:
        print(f"Hiba: {e}")
        return 1


# ------------------------------------------------------------ posztkvantum-titkosítás (ML-KEM + AES-256-GCM)
# Szabványos építőelemek, saját algoritmus nélkül:
#   kulcsegységesítés: ML-KEM-768 / ML-KEM-1024 (NIST FIPS 203)
#   szimmetrikus titkosítás: AES-256-GCM (NIST SP 800-38D), darabolt (STREAM-szerű) adatfolyamban
#   kulcsleszármaztatás: HKDF-SHA-256 (RFC 5869), fejlécvédelem: HMAC-SHA-256 (RFC 2104)
#   jelszóból kulcs: Argon2id (RFC 9106)
# A megvalósítást a pyca/cryptography adja (OpenSSL-alapú); a program ehhez nem tartalmaz saját kriptográfiát.
PQ_LIB = f"{LIBDIR}/pqlib"                       # a rögzített, ellenőrző összeggel védett modul helye
PQ_FILE_MAGIC = b"PQENC\x00"
PQ_FILE_VERSION = 1
PQ_KEY_MAGIC = b"PQKY"
PQ_KEY_VERSION = 1
PQ_CHUNK = 262144                                 # 256 KiB-os blokkok: a memóriahasználat a fájlmérettől független
PQ_MIN_CHUNK, PQ_MAX_CHUNK = 4096, 8 * 1024 * 1024
PQ_MAX_HEADER = 1 << 20
PQ_MIN_PASS = 10
PQ_ARGON = {"m": 65536, "i": 3, "p": 4}           # RFC 9106 2. ajánlott paraméterkészlet: 64 MiB, 3 menet, 4 szál
PQ_ARGON_CAP = {"m": 1 << 20, "i": 10, "p": 16}   # beolvasáskor ennél nagyobb költséget nem fogadunk el (DoS ellen)
PQ_KEMS = {1: ("ML-KEM-768", 1184, 1088), 2: ("ML-KEM-1024", 1568, 1568)}   # név, nyilvános kulcs, rejtjelezett kulcs hossza
PQ_SIGS = {1: ("ML-DSA-44", 1312, 2420), 2: ("ML-DSA-65", 1952, 3309), 3: ("ML-DSA-87", 2592, 4627)}   # név, nyilvános kulcs, aláírás hossza
PQ_SIG_CONTEXT = b"PQENC-v1/file-signature"       # az ML-DSA környezetszövege: az aláírás nem használható fel más célra
PQ_SIG_MAGIC, PQ_SIG_VERSION = b"PQSG", 1
PQ_K_PUB, PQ_K_PRIV, PQ_K_SPUB, PQ_K_SPRIV = 1, 2, 3, 4   # kulcsfájl-típusok: KEM nyilvános/titkos, aláíró nyilvános/titkos
PQ_CRITICAL_SUPPORTED = ()                        # a fejlécben "crit"-ként megadott, általunk ismert szolgáltatások
PQ_MIN_CRYPTO = (47, 0)                           # az ML-KEM a pyca/cryptography 47.0 óta érhető el

PQ_PINS = {
    "cffi|aarch64|cp311": ("https://files.pythonhosted.org/packages/b8/56/6033f5e86e8cc9bb629f0077ba71679508bdf54a9a5e112a3c0b91870332/cffi-2.0.0-cp311-cp311-manylinux2014_aarch64.manylinux_2_17_aarch64.whl",
                          "730cacb21e1bdff3ce90babf007d0a0917cc3e6492f336c2f0134101e0944f93", 216476),
    "cffi|aarch64|cp312": ("https://files.pythonhosted.org/packages/d5/72/12b5f8d3865bf0f87cf1404d8c374e7487dcf097a1c91c436e72e6badd83/cffi-2.0.0-cp312-cp312-manylinux2014_aarch64.manylinux_2_17_aarch64.whl",
                          "b21e08af67b8a103c71a250401c78d5e0893beff75e28c53c98f4de42f774062", 220097),
    "cffi|aarch64|cp313": ("https://files.pythonhosted.org/packages/a9/f5/a2c23eb03b61a0b8747f211eb716446c826ad66818ddc7810cc2cc19b3f2/cffi-2.0.0-cp313-cp313-manylinux2014_aarch64.manylinux_2_17_aarch64.whl",
                          "d48a880098c96020b02d5a1f7d9251308510ce8858940e6fa99ece33f610838b", 220101),
    "cffi|aarch64|cp314": ("https://files.pythonhosted.org/packages/d6/43/0e822876f87ea8a4ef95442c3d766a06a51fc5298823f884ef87aaad168c/cffi-2.0.0-cp314-cp314-manylinux2014_aarch64.manylinux_2_17_aarch64.whl",
                          "24b6f81f1983e6df8db3adc38562c83f7d4a0c36162885ec7f7b77c7dcbec97b", 220049),
    "cffi|x86_64|cp311": ("https://files.pythonhosted.org/packages/d7/91/500d892b2bf36529a75b77958edfcd5ad8e2ce4064ce2ecfeab2125d72d1/cffi-2.0.0-cp311-cp311-manylinux2014_x86_64.manylinux_2_17_x86_64.whl",
                         "8941aaadaf67246224cee8c3803777eed332a19d909b47e29c9842ef1e79ac26", 215574),
    "cffi|x86_64|cp312": ("https://files.pythonhosted.org/packages/78/2d/7fa73dfa841b5ac06c7b8855cfc18622132e365f5b81d02230333ff26e9e/cffi-2.0.0-cp312-cp312-manylinux2014_x86_64.manylinux_2_17_x86_64.whl",
                         "3e17ed538242334bf70832644a32a7aae3d83b57567f9fd60a26257e992b79ba", 219572),
    "cffi|x86_64|cp313": ("https://files.pythonhosted.org/packages/98/df/0a1755e750013a2081e863e7cd37e0cdd02664372c754e5560099eb7aa44/cffi-2.0.0-cp313-cp313-manylinux2014_x86_64.manylinux_2_17_x86_64.whl",
                         "c8d3b5532fc71b7a77c09192b4a5a200ea992702734a2e9279a37f2478236f26", 219499),
    "cffi|x86_64|cp314": ("https://files.pythonhosted.org/packages/47/d9/d83e293854571c877a92da46fdec39158f8d7e68da75bf73581225d28e90/cffi-2.0.0-cp314-cp314-manylinux2014_x86_64.manylinux_2_17_x86_64.whl",
                         "afb8db5439b81cf9c9d0c80404b60c3cc9c3add93e114dcae767f1477cb53775", 219244),
    "cryptography|aarch64|": ("https://files.pythonhosted.org/packages/38/6b/61a3f8d8c5e1e49a6cddccafc4015cc1c0021360ab0acb4080e7a423644a/cryptography-50.0.2-cp311-abi3-manylinux_2_28_aarch64.whl",
                             "f9f6143a8c75945eb960d9eb98905a441394abfa24afaae239d514ffb2586480", 4738340),
    "cryptography|x86_64|": ("https://files.pythonhosted.org/packages/1a/f1/b474e930c4d910328780e3940da76f5aa5cbc48ce1fc14e44d239d9ea9db/cryptography-50.0.2-cp311-abi3-manylinux_2_28_x86_64.whl",
                            "4061c0079120205fb760c58acab6443e217307dcf05e3702cf970e0689972856", 4753050),
}


class PqError(RuntimeError):
    """Felhasználónak szóló, titkot nem tartalmazó hibaüzenet."""


_PQ = None


def pq_wipe(b):
    """A titkos bájtok felülírása (legjobb szándék szerint: a Python nem garantálja a memória törlését)."""
    if isinstance(b, bytearray):
        for i in range(len(b)):
            b[i] = 0


def pq_crypto():
    """A rögzített modul (vagy egy elég új rendszer-cryptography) betöltése; hibánál érthető üzenet."""
    global _PQ
    if _PQ is not None:
        return _PQ
    import types
    if os.path.isdir(PQ_LIB) and PQ_LIB not in sys.path:
        sys.path.insert(0, PQ_LIB)
    try:
        import cryptography
        from cryptography.exceptions import InvalidSignature, InvalidTag
        from cryptography.hazmat.primitives import hashes, hmac
        from cryptography.hazmat.primitives.asymmetric import mldsa, mlkem
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    except Exception as e:  # noqa: BLE001  (ImportError, AttributeError, a hiányzó natív modul stb.)
        raise PqError("A posztkvantum modul nincs telepítve, vagy nem használható. Telepítsd a Posztkvantum fülön "
                      f"({type(e).__name__}).")
    ver = tuple(int(x) for x in re.findall(r"\d+", cryptography.__version__)[:2])
    if ver < PQ_MIN_CRYPTO:
        raise PqError(f"A betöltött cryptography ({cryptography.__version__}) túl régi az ML-KEM-hez "
                      f"(legalább {PQ_MIN_CRYPTO[0]}.{PQ_MIN_CRYPTO[1]} kell). Telepítsd a rögzített modult, majd indítsd újra a programot.")
    _PQ = types.SimpleNamespace(
        version=cryptography.__version__, InvalidTag=InvalidTag, hashes=hashes, hmac=hmac, AESGCM=AESGCM,
        Argon2id=Argon2id, HKDF=HKDF,
        kem_priv={1: mlkem.MLKEM768PrivateKey, 2: mlkem.MLKEM1024PrivateKey},
        kem_pub={1: mlkem.MLKEM768PublicKey, 2: mlkem.MLKEM1024PublicKey},
        sig_priv={1: mldsa.MLDSA44PrivateKey, 2: mldsa.MLDSA65PrivateKey, 3: mldsa.MLDSA87PrivateKey},
        sig_pub={1: mldsa.MLDSA44PublicKey, 2: mldsa.MLDSA65PublicKey, 3: mldsa.MLDSA87PublicKey},
        MuHasher=mldsa.MLDSAMuHasher, InvalidSignature=InvalidSignature)
    return _PQ


def pq_hkdf(P, ikm, salt, info, length=32):
    return P.HKDF(algorithm=P.hashes.SHA256(), length=length, salt=salt, info=info).derive(ikm)


def pq_selftest():
    """Ismert-válaszos (KAT) és működési ellenőrzések a használt építőelemekre; sikertelenség esetén kivétel."""
    P = pq_crypto()
    done = []
    try:
        okm = P.HKDF(algorithm=P.hashes.SHA256(), length=42, salt=bytes(range(13)), info=bytes(range(0xf0, 0xfa))).derive(b"\x0b" * 22)
        assert okm.hex() == ("3cb25f25faacd57a90434f64d0362f2a2d2d0a90cf1a5a4c5db02d56ecc4c5bf34007208d5b887185865"), "HKDF"
        done.append("HKDF-SHA-256 (RFC 5869, 1. tesztvektor)")
        sealed = P.AESGCM(bytes(32)).encrypt(bytes(12), b"", None)
        assert sealed.hex() == "530f8afbc74536b9a963b4f1c4cb738b", "AES-256-GCM"
        done.append("AES-256-GCM (NIST tesztvektor)")
        for kid, (name, _pk, _ct) in PQ_KEMS.items():
            sk = P.kem_priv[kid].generate()
            ss, ct = sk.public_key().encapsulate()
            assert sk.decapsulate(ct) == ss and len(ss) == 32, name
            bad = bytearray(ct)
            bad[0] ^= 1
            assert sk.decapsulate(bytes(bad)) != ss, name + " (módosított rejtjelezett kulcs)"
            done.append(f"{name}: kulcsgenerálás, kulcsegységesítés, módosítás-elutasítás")
        for sid, (name, _pk, _sl) in PQ_SIGS.items():
            sk = P.sig_priv[sid].generate()
            pub = sk.public_key()
            data = b"onteszt" * 1000
            h = P.MuHasher(pub, PQ_SIG_CONTEXT)
            h.update(data[:3000])
            h.update(data[3000:])
            sig = sk.sign_mu(h.finalize())
            pub.verify(sig, data, PQ_SIG_CONTEXT)                  # a darabolt aláírást a szabványos ellenőrzés is elfogadja
            for bad_data, bad_ctx in ((data + b"x", PQ_SIG_CONTEXT), (data, b"mas-kontextus")):
                try:
                    pub.verify(sig, bad_data, bad_ctx)
                    raise AssertionError(name + " (módosítás nem lett elutasítva)")
                except P.InvalidSignature:
                    pass
            done.append(f"{name}: kulcsgenerálás, darabolt (külső-μ) aláírás, szabványos ellenőrzés, módosítás-elutasítás")
        a = P.Argon2id(salt=b"\x01" * 16, length=32, iterations=1, lanes=1, memory_cost=64).derive(b"x")
        b = P.Argon2id(salt=b"\x02" * 16, length=32, iterations=1, lanes=1, memory_cost=64).derive(b"x")
        assert a != b and len(a) == 32, "Argon2id"
        done.append("Argon2id: működik, a só befolyásolja az eredményt")
    except AssertionError as e:
        raise PqError(f"A kriptográfiai önteszt sikertelen ({e}): a modult nem szabad használni.")
    except Exception as e:  # noqa: BLE001
        raise PqError(f"A kriptográfiai önteszt hibával leállt ({type(e).__name__}).")
    return done


def pq_status():
    """A modul állapota a felülethez (soha nem dob kivételt)."""
    try:
        P = pq_crypto()
        checks = pq_selftest()
        return {"ok": True, "version": P.version, "checks": checks, "msg": ""}
    except PqError as e:
        return {"ok": False, "version": "", "checks": [], "msg": str(e)}


# -- a rögzített modul telepítése (rendszergazdai művelet)
def pq_wheel_plan():
    import platform
    arch = platform.machine()
    tag = f"cp{sys.version_info.major}{sys.version_info.minor}"
    if arch not in ("x86_64", "aarch64"):
        raise RuntimeError(f"Ezen a processzorarchitektúrán ({arch}) nincs rögzített telepítőcsomag.")
    try:
        return [PQ_PINS[f"cryptography|{arch}|"], PQ_PINS[f"cffi|{arch}|{tag}"]]
    except KeyError:
        raise RuntimeError(f"Ehhez a Python-verzióhoz ({sys.version_info.major}.{sys.version_info.minor}) nincs rögzített telepítőcsomag.")


def pq_download(url, sha, size, dest_file):
    """Letöltés csak a PyPI fájlszerveréről, a rögzített méret és SHA-256 ellenőrzésével."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or parts.hostname != "files.pythonhosted.org":
        raise RuntimeError("A letöltés csak a files.pythonhosted.org HTTPS-címéről engedélyezett.")
    h, total = hashlib.sha256(), 0
    req = urllib.request.Request(url, headers={"User-Agent": APP_NAME + "-pqsetup"})
    with urllib.request.urlopen(req, timeout=60) as r, open(dest_file, "wb") as out:
        while True:
            part = r.read(65536)
            if not part:
                break
            total += len(part)
            if total > size:
                raise RuntimeError("A letöltött fájl nagyobb a vártnál, elutasítom.")
            h.update(part)
            out.write(part)
    if total != size or h.hexdigest() != sha:
        raise RuntimeError("A letöltött csomag ellenőrző összege nem egyezik a rögzítettel: nem telepítem.")


def pq_extract_wheel(path, dest):
    import zipfile
    with zipfile.ZipFile(path) as z:
        for info in z.infolist():
            name = info.filename
            parts = name.split("/")
            if name.startswith("/") or ".." in parts or "\\" in name or ((info.external_attr >> 16) & 0o170000) == 0o120000:
                raise RuntimeError("A csomag gyanús elérési utat vagy szimbolikus linket tartalmaz.")
            target = os.path.join(dest, *parts)
            if info.is_dir():
                os.makedirs(target, mode=0o755, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target), mode=0o755, exist_ok=True)
            with z.open(info) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out, 65536)
            os.chmod(target, 0o755 if name.endswith(".so") or ".so." in name else 0o644)


def op_pq_setup(r):
    import tempfile
    plan = pq_wheel_plan()
    dest = PQ_LIB
    work = tempfile.mkdtemp(prefix="pqsetup-", dir=LIBDIR if os.path.isdir(LIBDIR) else None)
    try:
        new = os.path.join(work, "pqlib")
        os.makedirs(new, mode=0o755)
        for url, sha, size in plan:
            f = os.path.join(work, os.path.basename(urllib.parse.urlsplit(url).path))
            hlog(f"Letöltés és ellenőrzés: {os.path.basename(f)}")
            pq_download(url, sha, size, f)
            pq_extract_wheel(f, new)
        hlog("A telepített modul ellenőrzése…")
        code = ("import sys; sys.path.insert(0, sys.argv[1])\n"
                "from cryptography.hazmat.primitives.asymmetric.mlkem import MLKEM768PrivateKey as K\n"
                "k = K.generate(); s, c = k.public_key().encapsulate(); assert k.decapsulate(c) == s\n"
                "import cryptography; print(cryptography.__version__)\n")
        p = subprocess.run([sys.executable, "-c", code, new], capture_output=True, text=True, timeout=120)
        if p.returncode != 0:
            raise RuntimeError("A telepített modul önellenőrzése sikertelen: " + p.stderr.strip()[-200:])
        os.chmod(new, 0o755)
        old = dest + ".old"
        if os.path.exists(dest):
            if os.path.exists(old):
                shutil.rmtree(old)
            os.rename(dest, old)
        os.rename(new, dest)
        shutil.rmtree(old, ignore_errors=True)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return f"A posztkvantum modul telepítve (cryptography {p.stdout.strip()}). A program újraindítása után használható."


# -- atomi fájl- és mappaműveletek
class PqAtomicFile:
    """Ideiglenes fájlba ír (azonos mappában, 0600), és csak a sikeres lezárás után kerül a végleges helyére."""

    def __init__(self, path, mode=0o600, overwrite=False):
        import tempfile
        self.path, self.overwrite, self.state = path, overwrite, "open"
        parent = os.path.dirname(path)
        if not os.path.isdir(parent):
            raise PqError("A célmappa nem létezik.")
        if not overwrite and os.path.lexists(path):
            raise PqError("A célfájl már létezik, a program nem ír felül meglévő fájlt.")
        try:
            fd, self.tmp = tempfile.mkstemp(prefix=".pqenc-", suffix=".tmp", dir=parent)
            os.fchmod(fd, mode)
            self.f = os.fdopen(fd, "wb")
        except OSError as e:
            raise PqError(f"A célmappába nem lehet írni: {e.strerror or e}")

    def write(self, data):
        try:
            return self.f.write(data)
        except OSError as e:
            raise PqError(f"Írási hiba: {e.strerror or e}")

    def commit(self):
        try:
            self.f.flush()
            os.fsync(self.f.fileno())
            self.f.close()
            if self.overwrite:
                os.replace(self.tmp, self.path)
            else:
                try:
                    os.link(self.tmp, self.path)           # létrehozás, felülírás nélkül (atomi)
                except FileExistsError:
                    raise PqError("A célfájl közben létrejött, a program nem ír felül meglévő fájlt.")
                except OSError:                            # a fájlrendszer nem támogatja a linkelést
                    if os.path.lexists(self.path):
                        raise PqError("A célfájl már létezik, a program nem ír felül meglévő fájlt.")
                    os.replace(self.tmp, self.path)
                    self.tmp = None
                if self.tmp:
                    os.unlink(self.tmp)
                    self.tmp = None
            self.state = "done"
            try:
                dfd = os.open(os.path.dirname(self.path), os.O_RDONLY)
                try:
                    os.fsync(dfd)
                finally:
                    os.close(dfd)
            except OSError:
                pass
        except OSError as e:
            self.abort()
            raise PqError(f"A fájl lezárása nem sikerült: {e.strerror or e}")

    def abort(self):
        if self.state == "open":
            self.state = "aborted"
            try:
                self.f.close()
            except OSError:
                pass
        if self.tmp:
            try:
                os.unlink(self.tmp)
            except OSError:
                pass
            self.tmp = None

    def __enter__(self):
        return self

    def __exit__(self, et, ev, tb):
        if et is not None:
            self.abort()
        return False


# -- darabolt, hitelesített adatfolyam (AES-256-GCM; blokkonként 11 bájtos számláló + 1 bájtos "utolsó" jelző)
class PqWriter:
    def __init__(self, sink, P, key, aad, chunk, progress=None, cancel=None):
        self.sink, self.aead, self.aad, self.chunk = sink, P.AESGCM(key), aad, chunk
        self.buf, self.n, self.progress, self.cancel, self.done, self.closed = bytearray(), 0, progress, cancel, 0, False

    def _emit(self, data, final):
        if self.cancel is not None and self.cancel.is_set():
            raise PqError("A művelet megszakítva.")
        if self.n >= (1 << 40):
            raise PqError("Túl sok adatblokk.")
        nonce = self.n.to_bytes(11, "big") + (b"\x01" if final else b"\x00")
        try:
            self.sink.write(self.aead.encrypt(nonce, bytes(data), self.aad))
        except PqError:
            raise
        except Exception as e:  # noqa: BLE001
            raise PqError(f"A titkosítás hibával leállt ({type(e).__name__}).")
        self.n += 1
        self.done += len(data)
        if self.progress:
            self.progress(self.done)

    def write(self, data):
        self.buf += data
        while len(self.buf) > self.chunk:                  # az utolsó blokkot csak a lezáráskor jelöljük
            self._emit(self.buf[:self.chunk], False)
            del self.buf[:self.chunk]
        return len(data)

    def close(self):
        if not self.closed:
            self._emit(bytes(self.buf), True)
            self.buf.clear()
            self.closed = True


class PqReader:
    def __init__(self, src, P, key, aad, chunk, progress=None, cancel=None):
        self.src, self.P, self.aead, self.aad, self.chunk = src, P, P.AESGCM(key), aad, chunk
        self.ctsize, self.n, self.buf, self.eof, self.carry = chunk + 16, 0, b"", False, b""
        self.progress, self.cancel, self.done = progress, cancel, 0

    def _take(self, n):
        data, self.carry = self.carry, b""
        while len(data) < n:
            part = self.src.read(n - len(data))
            if not part:
                break
            data += part
        return data

    def _next(self):
        if self.cancel is not None and self.cancel.is_set():
            raise PqError("A művelet megszakítva.")
        try:
            block = self._take(self.ctsize)
        except OSError as e:
            raise PqError(f"Olvasási hiba: {e.strerror or e}")
        if len(block) < 16:
            raise PqError("A fájl csonka: hiányzik az adatfolyam vége.")
        final = len(block) < self.ctsize
        if not final:
            nxt = self.src.read(1)
            if nxt:
                self.carry = nxt
            else:
                final = True
        nonce = self.n.to_bytes(11, "big") + (b"\x01" if final else b"\x00")
        try:
            pt = self.aead.decrypt(nonce, block, self.aad)
        except self.P.InvalidTag:
            raise PqError(f"Sérült, módosított vagy csonka adat a(z) {self.n + 1}. blokknál: a fájl nem fogadható el.")
        except Exception as e:  # noqa: BLE001
            raise PqError(f"A visszafejtés hibával leállt ({type(e).__name__}).")
        self.n += 1
        self.eof = final
        self.done += len(pt)
        if self.progress:
            self.progress(self.done)
        return pt

    def read(self, size=-1):
        while not self.eof and (size < 0 or len(self.buf) < size):
            self.buf += self._next()
        if size < 0:
            out, self.buf = self.buf, b""
        else:
            out, self.buf = self.buf[:size], self.buf[size:]
        return out

    def drain(self):
        """A maradék adatfolyam végigolvasása és ellenőrzése (a hitelesítés csak az utolsó blokkal teljes)."""
        while not self.eof:
            self._next()
        self.buf = b""


# -- kulcsfájlok
PQ_LABEL_PUB, PQ_LABEL_PRIV = "PQENC PUBLIC KEY", "PQENC ENCRYPTED PRIVATE KEY"


class _Rd:
    def __init__(self, b):
        self.b, self.i = b, 0

    def take(self, n):
        if n < 0 or self.i + n > len(self.b):
            raise PqError("A fájl sérült vagy csonka.")
        v = self.b[self.i:self.i + n]
        self.i += n
        return v

    def u8(self):
        return self.take(1)[0]

    def u16(self):
        return int.from_bytes(self.take(2), "big")

    def u32(self):
        return int.from_bytes(self.take(4), "big")


def pq_armor(label, raw):
    b64 = base64.b64encode(raw).decode()
    return f"-----BEGIN {label}-----\n" + "\n".join(b64[i:i + 64] for i in range(0, len(b64), 64)) + f"\n-----END {label}-----\n"


def pq_dearmor(text, label):
    m = re.fullmatch(rf"\s*-----BEGIN {re.escape(label)}-----\s*([A-Za-z0-9+/=\s]+?)\s*-----END {re.escape(label)}-----\s*", text)
    if not m:
        raise PqError("Ez nem a várt típusú kulcsfájl.")
    try:
        return base64.b64decode("".join(m.group(1).split()), validate=True)
    except ValueError:
        raise PqError("A kulcsfájl tartalma sérült (érvénytelen kódolás).")


def pq_read_small(path, limit=65536):
    try:
        with open(path, "rb") as f:
            data = f.read(limit + 1)
    except OSError as e:
        raise PqError(f"A fájl nem olvasható: {e.strerror or e}")
    if len(data) > limit:
        raise PqError("A fájl túl nagy ahhoz, hogy kulcsfájl legyen.")
    try:
        return data.decode("ascii")
    except UnicodeDecodeError:
        raise PqError("Ez nem szöveges kulcsfájl.")


def pq_fp(kem_id, pk, sig=False):
    return hashlib.sha256((b"PQENC-v1/sigkey\x00" if sig else b"PQENC-v1/key\x00") + kem_id.to_bytes(2, "big") + pk).digest()


def pq_fp_text(fp):
    h = fp.hex().upper()[:32]
    return " ".join(h[i:i + 4] for i in range(0, 32, 4))


def pq_check_password(pw, minlen=PQ_MIN_PASS):
    if not isinstance(pw, str) or not pw:
        raise PqError("Add meg a jelszót.")
    if len(pw) < minlen:
        raise PqError(f"A jelszó legalább {minlen} karakter legyen (hosszú, könnyen megjegyezhető mondat ajánlott).")
    if len(pw.encode("utf-8")) > 1024 or any(ord(c) < 32 or ord(c) == 127 for c in pw):
        raise PqError("A jelszó legfeljebb 1024 bájt lehet, vezérlőkarakter nélkül.")


def pq_derive_pw(P, pw, salt, m, i, p):
    import unicodedata
    if not (1024 <= m <= PQ_ARGON_CAP["m"] and 1 <= i <= PQ_ARGON_CAP["i"] and 1 <= p <= PQ_ARGON_CAP["p"]):
        raise PqError("A fájl a megengedettnél nagyobb jelszó-költséget kér, elutasítom.")
    pb = bytearray(unicodedata.normalize("NFKC", pw).encode("utf-8"))
    try:
        return P.Argon2id(salt=salt, length=32, iterations=i, lanes=p, memory_cost=m).derive(bytes(pb))
    except Exception as e:  # noqa: BLE001
        raise PqError(f"A jelszóból kulcsot képezni nem sikerült ({type(e).__name__}).")
    finally:
        pq_wipe(pb)


def pq_key_head(kind, kem_id, pk, name, ext=b""):
    nb = name.encode("utf-8")
    return (PQ_KEY_MAGIC + bytes([PQ_KEY_VERSION, kind]) + kem_id.to_bytes(2, "big") + len(ext).to_bytes(2, "big") + ext
            + len(pk).to_bytes(2, "big") + pk + bytes([len(nb)]) + nb)


def pq_ext_pack(items):
    """Kiterjesztés-mezők: (típus u8, hossz u8, érték) sorozat; típus 1 = e-mail cím."""
    out = b""
    for t, v in items.items():
        vb = v.encode("utf-8")
        if len(vb) > 255:
            raise PqError("Egy kiterjesztés-mező túl hosszú.")
        out += bytes([t, len(vb)]) + vb
    return out


def pq_ext_get(ext, t):
    i = 0
    while i + 2 <= len(ext):
        ty, ln = ext[i], ext[i + 1]
        if i + 2 + ln > len(ext):
            return None
        if ty == t:
            try:
                return ext[i + 2:i + 2 + ln].decode("utf-8")
            except UnicodeDecodeError:
                return None
        i += 2 + ln
    return None


def pq_key_parse(raw, want_kind, registry=None, seed_len=64):
    import hmac as hmac_std
    registry = registry or PQ_KEMS
    if len(raw) < 64:
        raise PqError("A kulcsfájl sérült vagy csonka.")
    body, chk = raw[:-32], raw[-32:]
    if not hmac_std.compare_digest(hashlib.sha256(body).digest(), chk):
        raise PqError("A kulcsfájl sérült (az ellenőrző összeg nem egyezik).")
    r = _Rd(body)
    if r.take(4) != PQ_KEY_MAGIC:
        raise PqError("Ez nem kulcsfájl.")
    if r.u8() != PQ_KEY_VERSION:
        raise PqError("A kulcsfájl formátumverziója ismeretlen: újabb programverzió kell hozzá.")
    if r.u8() != want_kind:
        raise PqError("Nem a várt típusú kulcs (nyilvános/titkos).")
    kem_id = r.u16()
    if kem_id not in registry:
        raise PqError("A kulcs ismeretlen algoritmusú.")
    ext = r.take(r.u16())                                 # kiterjesztések: az ismeretleneket kihagyjuk (a checksum védi)
    pk_len = r.u16()
    if pk_len != registry[kem_id][1]:
        raise PqError("A nyilvános kulcs mérete hibás.")
    pk = r.take(pk_len)
    try:
        name = r.take(r.u8()).decode("utf-8")
    except UnicodeDecodeError:
        raise PqError("A kulcs neve hibás.")
    sig = want_kind in (PQ_K_SPUB, PQ_K_SPRIV)
    info = {"kem_id": kem_id, "kem": registry[kem_id][0], "pk": pk, "name": name, "fp": pq_fp(kem_id, pk, sig),
            "email": pq_ext_get(ext, 1)}
    if want_kind in (PQ_K_PUB, PQ_K_SPUB):
        if r.i != len(body):
            raise PqError("A nyilvános kulcsfájl végén ismeretlen adat van.")
        return info
    if r.u8() != 1:
        raise PqError("A kulcsfájl ismeretlen jelszóvédelmi eljárást használ.")
    info["m"], info["i"], info["p"] = r.u32(), r.u32(), r.u8()
    if r.u8() != 16:
        raise PqError("A kulcsfájl sója hibás.")
    info["salt"] = r.take(16)
    if r.u8() != 1:
        raise PqError("A kulcsfájl ismeretlen titkosítást használ.")
    info["nonce"] = r.take(12)
    info["aad"] = body[:r.i]
    ct_len = r.u16()
    if ct_len != seed_len + 16:
        raise PqError("A titkos kulcs mérete hibás.")
    info["ct"] = r.take(ct_len)
    if r.i != len(body):
        raise PqError("A titkos kulcsfájl végén ismeretlen adat van.")
    return info


def pq_read_pub(path):
    return pq_key_parse(pq_dearmor(pq_read_small(path), PQ_LABEL_PUB), 1)


def pq_read_priv_info(path):
    return pq_key_parse(pq_dearmor(pq_read_small(path), PQ_LABEL_PRIV), 2)


def pq_seal_private(P, info_head, seed, password):
    salt, nonce = os.urandom(16), os.urandom(12)
    key = pq_derive_pw(P, password, salt, PQ_ARGON["m"], PQ_ARGON["i"], PQ_ARGON["p"])
    head = (info_head + bytes([1]) + PQ_ARGON["m"].to_bytes(4, "big") + PQ_ARGON["i"].to_bytes(4, "big")
            + bytes([PQ_ARGON["p"], 16]) + salt + bytes([1]) + nonce)
    try:
        ct = P.AESGCM(key).encrypt(nonce, bytes(seed), head)
    except Exception as e:  # noqa: BLE001
        raise PqError(f"A titkos kulcs védelme nem sikerült ({type(e).__name__}).")
    body = head + len(ct).to_bytes(2, "big") + ct
    return body + hashlib.sha256(body).digest()


def pq_generate(kem_id, name, password, priv_path, pub_path, log=None):
    P = pq_crypto()
    if kem_id not in PQ_KEMS:
        raise PqError("Ismeretlen algoritmus.")
    name = (name or "").strip()
    if not name or len(name.encode("utf-8")) > 200 or any(ord(c) < 32 for c in name):
        raise PqError("Adj a kulcsnak nevet (legfeljebb 200 bájt, vezérlőkarakter nélkül).")
    pq_check_password(password)
    priv_path, pub_path = os.path.abspath(priv_path), os.path.abspath(pub_path)
    if priv_path == pub_path:
        raise PqError("A titkos és a nyilvános kulcs különböző fájl legyen.")
    for p in (priv_path, pub_path):
        if os.path.lexists(p):
            raise PqError(f"Ez a fájl már létezik, a program nem írja felül: {os.path.basename(p)}")
    seed = bytearray()
    try:
        try:
            sk = P.kem_priv[kem_id].generate()
            pk = sk.public_key().public_bytes_raw()
            seed = bytearray(sk.private_bytes_raw())
        except Exception as e:  # noqa: BLE001
            raise PqError(f"A kulcsgenerálás nem sikerült ({type(e).__name__}).")
        raw_priv = pq_seal_private(P, pq_key_head(2, kem_id, pk, name), seed, password)
        pub_body = pq_key_head(1, kem_id, pk, name)
        raw_pub = pub_body + hashlib.sha256(pub_body).digest()
        with PqAtomicFile(priv_path, 0o600) as f:
            f.write(pq_armor(PQ_LABEL_PRIV, raw_priv).encode("ascii"))
            f.commit()
        try:
            with PqAtomicFile(pub_path, 0o644) as f:
                f.write(pq_armor(PQ_LABEL_PUB, raw_pub).encode("ascii"))
                f.commit()
        except PqError:
            try:
                os.unlink(priv_path)                      # félkész kulcspár nem maradhat
            except OSError:
                pass
            raise
    finally:
        pq_wipe(seed)
    if log:
        log(f"Kulcspár létrehozva: {PQ_KEMS[kem_id][0]}")
    return {"kem": PQ_KEMS[kem_id][0], "fp": pq_fp(kem_id, pk), "name": name}


def pq_unlock(path, password):
    P = pq_crypto()
    info = pq_read_priv_info(path)
    key = pq_derive_pw(P, password or "", info["salt"], info["m"], info["i"], info["p"])
    try:
        seed = P.AESGCM(key).decrypt(info["nonce"], info["ct"], info["aad"])
    except P.InvalidTag:
        raise PqError("Hibás jelszó, vagy a kulcsfájl sérült vagy módosított.")
    except Exception as e:  # noqa: BLE001
        raise PqError(f"A titkos kulcs feloldása nem sikerült ({type(e).__name__}).")
    try:
        sk = P.kem_priv[info["kem_id"]].from_seed_bytes(seed)
        if sk.public_key().public_bytes_raw() != info["pk"]:
            raise PqError("A kulcsfájl belső ellenőrzése sikertelen (a titkos és a nyilvános kulcs nem illik össze).")
    except PqError:
        raise
    except Exception as e:  # noqa: BLE001
        raise PqError(f"A titkos kulcs betöltése nem sikerült ({type(e).__name__}).")
    return info, sk


def pq_change_password(path, old, new, log=None):
    P = pq_crypto()
    info, sk = pq_unlock(path, old)
    pq_check_password(new)
    seed = bytearray(sk.private_bytes_raw())
    try:
        raw = pq_seal_private(P, pq_key_head(2, info["kem_id"], info["pk"], info["name"]), seed, new)
    finally:
        pq_wipe(seed)
    with PqAtomicFile(os.path.abspath(path), 0o600, overwrite=True) as f:
        f.write(pq_armor(PQ_LABEL_PRIV, raw).encode("ascii"))
        f.commit()
    if log:
        log("A titkos kulcs jelszava megváltozott.")


# -- a titkosított fájl fejléce (verziózott, bővíthető; a pontos bájtokat HMAC védi)
def _pq_dups(pairs):
    d = {}
    for k, v in pairs:
        if k in d:
            raise ValueError("ismétlődő kulcs")
        d[k] = v
    return d


def _pq_b64(s, n=None):
    if not isinstance(s, str):
        raise PqError("A fájl fejléce hibás.")
    try:
        b = base64.b64decode(s, validate=True)
    except ValueError:
        raise PqError("A fájl fejléce hibás (kódolás).")
    if n is not None and len(b) != n:
        raise PqError("A fájl fejléce hibás (mezőméret).")
    return b


def pq_parse_header(hb):
    try:
        h = json.loads(hb.decode("utf-8"), object_pairs_hook=_pq_dups)
    except (UnicodeDecodeError, ValueError):
        raise PqError("A fájl fejléce hibás vagy sérült.")
    if not isinstance(h, dict) or h.get("v") != PQ_FILE_VERSION:
        raise PqError("A fájl fejlécének verziója nem egyezik a fájlformátum-verzióval.")
    crit = h.get("crit", [])
    if not isinstance(crit, list) or any(c not in PQ_CRITICAL_SUPPORTED for c in crit):
        raise PqError("A fájl olyan szolgáltatást használ, amelyet ez a programverzió nem ismer: újabb verzió kell hozzá.")
    if h.get("payload") not in ("file", "tar") or h.get("aead") != "AES-256-GCM":
        raise PqError("A fájl ismeretlen tartalom- vagy titkosítási módot használ.")
    chunk = h.get("chunk")
    if not isinstance(chunk, int) or isinstance(chunk, bool) or not PQ_MIN_CHUNK <= chunk <= PQ_MAX_CHUNK:
        raise PqError("A fájl blokkmérete érvénytelen.")
    out = {"payload": h["payload"], "chunk": chunk, "nonce": _pq_b64(h.get("nonce"), 16), "recipients": [], "password": None}
    recs = h.get("recipients", [])
    if not isinstance(recs, list) or len(recs) > 64:
        raise PqError("A fájl címzettlistája hibás.")
    for s in recs:
        if not isinstance(s, dict) or s.get("t") != "ML-KEM":
            continue                                       # ismeretlen, nem kritikus címzetttípus: kihagyjuk
        kem_id = {v[0]: k for k, v in PQ_KEMS.items()}.get(s.get("kem"))
        if kem_id is None:
            continue
        out["recipients"].append({"kem": s["kem"], "kem_id": kem_id, "kid": _pq_b64(s.get("kid"), 8),
                                  "ct": _pq_b64(s.get("ct"), PQ_KEMS[kem_id][2]), "wn": _pq_b64(s.get("wn"), 12),
                                  "wk": _pq_b64(s.get("wk"), 48)})
    ps = h.get("password")
    if ps is not None:
        if not isinstance(ps, dict) or ps.get("t") != "argon2id":
            raise PqError("A fájl ismeretlen jelszóvédelmet használ.")
        try:
            m, i, p = int(ps["m"]), int(ps["i"]), int(ps["p"])
        except (KeyError, TypeError, ValueError):
            raise PqError("A fájl jelszóvédelmi adatai hibásak.")
        out["password"] = {"m": m, "i": i, "p": p, "salt": _pq_b64(ps.get("salt"), 16), "wn": _pq_b64(ps.get("wn"), 12),
                           "wk": _pq_b64(ps.get("wk"), 48)}
    if not out["recipients"] and out["password"] is None:
        raise PqError("A fájlban nincs a program által ismert címzett vagy jelszó.")
    return out


def pq_read_header(f):
    def need(n):
        data = f.read(n)
        if len(data) != n:
            raise PqError("A fájl csonka: a fejléc nem teljes.")
        return data
    try:
        if need(6) != PQ_FILE_MAGIC:
            raise PqError("Ez nem PQENC titkosított fájl.")
        ver = int.from_bytes(need(2), "big")
        if ver != PQ_FILE_VERSION:
            raise PqError(f"Ez a fájl újabb formátumverzióval készült ({ver}): frissítsd a programot.")
        hl = int.from_bytes(need(4), "big")
        if not 2 <= hl <= PQ_MAX_HEADER:
            raise PqError("A fájl fejlécének mérete érvénytelen.")
        hb, mac = need(hl), need(32)
    except OSError as e:
        raise PqError(f"Olvasási hiba: {e.strerror or e}")
    h = pq_parse_header(hb)
    h["raw"], h["mac"] = hb, mac
    return h


def pq_inspect(path):
    """Fejlécadatok megjelenítéshez. FIGYELEM: a fejléc hitelességét csak a kulcs ismeretében lehet ellenőrizni."""
    try:
        with open(os.path.abspath(path), "rb") as f:
            h = pq_read_header(f)
    except OSError as e:
        raise PqError(f"A fájl nem olvasható: {e.strerror or e}")
    return {"payload": h["payload"], "chunk": h["chunk"], "password": h["password"] is not None,
            "recipients": [{"kem": r["kem"], "kid": r["kid"].hex().upper()} for r in h["recipients"]]}


def pq_wrap(P, fk, wrapkey, nonce16, label):
    wn = os.urandom(12)
    try:
        return wn, P.AESGCM(wrapkey).encrypt(wn, bytes(fk), b"PQENC-v1/wrap/" + label + b"\x00" + nonce16)
    except Exception as e:  # noqa: BLE001
        raise PqError(f"A fájlkulcs védelme nem sikerült ({type(e).__name__}).")


def pq_kem_wrapkey(P, ss, fp, ct):
    return pq_hkdf(P, ss, None, b"PQENC-v1/wrap/kem\x00" + fp + hashlib.sha256(ct).digest())


def pq_keys(P, fk, nonce):
    return (pq_hkdf(P, bytes(fk), nonce, b"PQENC-v1/header"), pq_hkdf(P, bytes(fk), nonce, b"PQENC-v1/payload"))


def pq_mac(P, hkey, hb):
    h = P.hmac.HMAC(hkey, P.hashes.SHA256())
    h.update(hb)
    return h.finalize()


def pq_tree_size(path):
    if os.path.isfile(path):
        return os.path.getsize(path)
    total = 0
    for root, _dirs, files in os.walk(path):
        for n in files:
            try:
                total += os.lstat(os.path.join(root, n)).st_size
            except OSError:
                pass
    return total


def pq_tar_write(src_dir, writer, log=None):
    import tarfile
    skipped = []

    def flt(ti):
        if not (ti.isfile() or ti.isdir() or ti.issym()):
            skipped.append(ti.name)
            return None                                     # eszközfájl, socket, FIFO: nem kerül az archívumba
        ti.uid = ti.gid = 0
        ti.uname = ti.gname = ""
        ti.mode &= 0o777                                   # setuid/setgid nem őrződik meg
        return ti
    try:
        with tarfile.open(fileobj=writer, mode="w|") as tar:
            tar.add(src_dir, arcname=os.path.basename(os.path.normpath(src_dir)), filter=flt)
    except OSError as e:
        raise PqError(f"A mappa beolvasása nem sikerült: {e.strerror or e}")
    if skipped and log:
        log(f"{len(skipped)} különleges fájl (eszköz, socket, FIFO) kimaradt az archívumból.")


def pq_untar(reader, tmpdir):
    import tarfile
    if not hasattr(tarfile, "data_filter"):
        raise PqError("Ez a Python-verzió nem támogatja a biztonságos kicsomagolást: frissítsd a Pythont.")
    tops = set()
    try:
        with tarfile.open(fileobj=reader, mode="r|") as tar:
            for m in tar:
                parts = m.name.split("/")
                if m.name.startswith("/") or ".." in parts or m.isdev() or m.name in ("", "."):
                    raise PqError("Az archívum veszélyes vagy érvénytelen elemet tartalmaz, ezért nem csomagolom ki.")
                tops.add(parts[0])
                if len(tops) > 1:
                    raise PqError("Az archívum nem egyetlen mappát tartalmaz, ezért nem csomagolom ki.")
                tar.extract(m, path=tmpdir, filter="data")
    except tarfile.TarError:
        raise PqError("A visszafejtett mappa-archívum hibás.")
    reader.drain()                                          # a hitelesítés az utolsó blokkal válik teljessé
    if len(tops) != 1:
        raise PqError("A visszafejtett archívum üres vagy érvénytelen.")
    return tops.pop()


def pq_encrypt(src, out, recipients=(), password=None, progress=None, log=None, cancel=None, overwrite=False):
    """Fájl vagy mappa titkosítása egy vagy több ML-KEM címzettnek és/vagy jelszóval. Visszatérés: a kimeneti fájl."""
    P = pq_crypto()
    src, out = os.path.abspath(src), os.path.abspath(out)
    if not os.path.exists(src):
        raise PqError("A titkosítandó fájl vagy mappa nem található.")
    is_dir = os.path.isdir(src)
    if not is_dir and not os.path.isfile(src):
        raise PqError("Csak fájl vagy mappa titkosítható.")
    if is_dir and (out + os.sep).startswith(src.rstrip(os.sep) + os.sep):
        raise PqError("A kimeneti fájl nem lehet a titkosítandó mappán belül.")
    if not recipients and not password:
        raise PqError("Adj meg legalább egy címzettet (nyilvános kulcsot) vagy egy jelszót.")
    if password:
        pq_check_password(password)
    uniq, seen = [], set()
    for r in recipients:
        if r["fp"] not in seen:
            seen.add(r["fp"])
            uniq.append(r)
    total, chunk = pq_tree_size(src), PQ_CHUNK
    cb = (lambda done: progress(done, total)) if progress else None
    fk, nonce = bytearray(os.urandom(32)), os.urandom(16)
    try:
        stanzas = []
        for r in uniq:
            try:
                pub = P.kem_pub[r["kem_id"]].from_public_bytes(r["pk"])
                ss, ct = pub.encapsulate()
            except Exception as e:  # noqa: BLE001
                raise PqError(f"A(z) {r['name']} nevű kulcshoz nem sikerült kulcsot egyeztetni ({type(e).__name__}).")
            wn, wk = pq_wrap(P, fk, pq_kem_wrapkey(P, ss, r["fp"], ct), nonce, b"kem")
            stanzas.append({"t": "ML-KEM", "kem": r["kem"], "kid": base64.b64encode(r["fp"][:8]).decode(),
                            "ct": base64.b64encode(ct).decode(), "wn": base64.b64encode(wn).decode(),
                            "wk": base64.b64encode(wk).decode()})
        header = {"v": PQ_FILE_VERSION, "payload": "tar" if is_dir else "file", "aead": "AES-256-GCM", "chunk": chunk,
                  "nonce": base64.b64encode(nonce).decode(), "crit": [], "recipients": stanzas}
        if password:
            salt = os.urandom(16)
            key = pq_derive_pw(P, password, salt, PQ_ARGON["m"], PQ_ARGON["i"], PQ_ARGON["p"])
            wn, wk = pq_wrap(P, fk, key, nonce, b"password")
            header["password"] = {"t": "argon2id", **PQ_ARGON, "salt": base64.b64encode(salt).decode(),
                                  "wn": base64.b64encode(wn).decode(), "wk": base64.b64encode(wk).decode()}
        hb = json.dumps(header, sort_keys=True, separators=(",", ":")).encode("utf-8")
        hkey, pkey = pq_keys(P, fk, nonce)
        mac = pq_mac(P, hkey, hb)
        with PqAtomicFile(out, 0o644, overwrite) as af:
            af.write(PQ_FILE_MAGIC + PQ_FILE_VERSION.to_bytes(2, "big") + len(hb).to_bytes(4, "big") + hb + mac)
            w = PqWriter(af, P, pkey, mac, chunk, cb, cancel)
            if is_dir:
                pq_tar_write(src, w, log)
            else:
                try:
                    with open(src, "rb") as f:
                        while True:
                            block = f.read(chunk)
                            if not block:
                                break
                            w.write(block)
                except OSError as e:
                    raise PqError(f"A forrásfájl olvasása nem sikerült: {e.strerror or e}")
            w.close()
            af.commit()
    except PqError:
        raise
    except Exception as e:  # noqa: BLE001
        raise PqError(f"A titkosítás váratlan hibával leállt ({type(e).__name__}).")
    finally:
        pq_wipe(fk)
    if log:
        log("A titkosítás kész: " + os.path.basename(out))
    return out


def pq_recover_filekey(P, h, priv_path, key_password, file_password):
    aadlabel = lambda lab: b"PQENC-v1/wrap/" + lab + b"\x00" + h["nonce"]
    if priv_path:
        info, sk = pq_unlock(priv_path, key_password)
        cands = [s for s in h["recipients"] if s["kem"] == info["kem"] and s["kid"] == info["fp"][:8]]
        if not cands:
            raise PqError("A fájl nem ehhez a kulcshoz van titkosítva (a címzettek között nincs ez a kulcs).")
        for s in cands:
            try:
                ss = sk.decapsulate(s["ct"])
                wk = pq_kem_wrapkey(P, ss, info["fp"], s["ct"])
                return bytearray(P.AESGCM(wk).decrypt(s["wn"], s["wk"], aadlabel(b"kem")))
            except Exception:  # noqa: BLE001  (InvalidTag, ValueError): a következő címzett-bejegyzés
                continue
        raise PqError("A kulccsal nem sikerült feloldani a fájlt: a fejléc sérült vagy módosított.")
    if file_password is not None:
        ps = h["password"]
        if ps is None:
            raise PqError("A fájl nincs jelszóval védve: használj kulcsfájlt.")
        key = pq_derive_pw(P, file_password, ps["salt"], ps["m"], ps["i"], ps["p"])
        try:
            return bytearray(P.AESGCM(key).decrypt(ps["wn"], ps["wk"], aadlabel(b"password")))
        except P.InvalidTag:
            raise PqError("Hibás jelszó, vagy a fájl fejléce sérült vagy módosított.")
    raise PqError("Adj meg kulcsfájlt vagy jelszót.")


def pq_decrypt(src, target, priv_path=None, key_password=None, file_password=None, overwrite=False,
               progress=None, log=None, cancel=None):
    """Visszafejtés. Fájl esetén a target a kimeneti fájl, mappa-archívum esetén a célmappa. Visszatér: a létrejött elérési út."""
    import hmac as hmac_std
    import tempfile
    P = pq_crypto()
    src, target = os.path.abspath(src), os.path.abspath(target)
    try:
        total = os.path.getsize(src)
        f = open(src, "rb")
    except OSError as e:
        raise PqError(f"A titkosított fájl nem olvasható: {e.strerror or e}")
    cb = (lambda done: progress(done, total)) if progress else None
    fk = bytearray()
    try:
        with f:
            h = pq_read_header(f)
            fk = pq_recover_filekey(P, h, priv_path, key_password, file_password)
            hkey, pkey = pq_keys(P, fk, h["nonce"])
            if not hmac_std.compare_digest(pq_mac(P, hkey, h["raw"]), h["mac"]):
                raise PqError("A fájl fejléce módosított vagy sérült: a fájl nem fogadható el.")
            reader = PqReader(f, P, pkey, h["mac"], h["chunk"], cb, cancel)
            if h["payload"] == "file":
                with PqAtomicFile(target, 0o600, overwrite) as af:
                    while True:
                        data = reader.read(h["chunk"])
                        if not data:
                            break
                        af.write(data)
                    reader.drain()
                    af.commit()
                result = target
            else:
                if not os.path.isdir(target):
                    raise PqError("A célmappa nem létezik.")
                tmp = tempfile.mkdtemp(prefix=".pqenc-", dir=target)
                try:
                    top = pq_untar(reader, tmp)
                    final = os.path.join(target, top)
                    if os.path.lexists(final):
                        raise PqError(f"A célmappában már van ilyen nevű elem: {top}")
                    os.rename(os.path.join(tmp, top), final)
                finally:
                    shutil.rmtree(tmp, ignore_errors=True)
                result = final
    except PqError:
        raise
    except Exception as e:  # noqa: BLE001
        raise PqError(f"A visszafejtés váratlan hibával leállt ({type(e).__name__}).")
    finally:
        pq_wipe(fk)
    if log:
        log("A visszafejtés kész, az adatok épségét ellenőriztem.")
    return result


# -- digitális aláírás: ML-DSA (NIST FIPS 204), különálló aláírásfájl (.pqsig), darabolt feldolgozással
PQ_LABEL_SPUB, PQ_LABEL_SPRIV, PQ_LABEL_SIG = "PQENC SIGNING PUBLIC KEY", "PQENC ENCRYPTED SIGNING PRIVATE KEY", "PQENC SIGNATURE"
PQ_SIG_MAX_META = 8192


def pq_key_type(path):
    txt = pq_read_small(path)
    for label, typ in ((PQ_LABEL_PRIV, "kem-priv"), (PQ_LABEL_PUB, "kem-pub"), (PQ_LABEL_SPRIV, "sig-priv"),
                       (PQ_LABEL_SPUB, "sig-pub")):
        if f"-----BEGIN {label}-----" in txt:
            return typ
    raise PqError("Ez nem ismert típusú kulcsfájl.")


def pq_clean_text(s, maxlen, what):
    s = (s or "").strip() if isinstance(s, str) or s is None else ""
    if len(s.encode("utf-8")) > maxlen or any(ord(c) < 32 or ord(c) == 127 for c in s):
        raise PqError(f"A(z) {what} legfeljebb {maxlen} bájt lehet, vezérlőkarakter nélkül.")
    return s


def pq_clean_email(s):
    s = pq_clean_text(s, 254, "e-mail cím")
    if s and not re.fullmatch(r"[^@\s<>]{1,64}@[^@\s<>]+\.[^@\s<>]+", s):
        raise PqError("Az e-mail cím formátuma hibás.")
    return s


def pq_read_spub(path):
    return pq_key_parse(pq_dearmor(pq_read_small(path), PQ_LABEL_SPUB), PQ_K_SPUB, PQ_SIGS, 32)


def pq_read_spriv_info(path):
    return pq_key_parse(pq_dearmor(pq_read_small(path), PQ_LABEL_SPRIV), PQ_K_SPRIV, PQ_SIGS, 32)


def pq_sig_generate(sig_id, name, email, password, priv_path, pub_path, log=None):
    P = pq_crypto()
    if sig_id not in PQ_SIGS:
        raise PqError("Ismeretlen aláíró algoritmus.")
    name = pq_clean_text(name, 200, "kulcsnév")
    if not name:
        raise PqError("Adj a kulcsnak nevet.")
    email = pq_clean_email(email)
    pq_check_password(password)
    priv_path, pub_path = os.path.abspath(priv_path), os.path.abspath(pub_path)
    if priv_path == pub_path:
        raise PqError("A titkos és a nyilvános kulcs különböző fájl legyen.")
    for p in (priv_path, pub_path):
        if os.path.lexists(p):
            raise PqError(f"Ez a fájl már létezik, a program nem írja felül: {os.path.basename(p)}")
    ext = pq_ext_pack({1: email}) if email else b""
    seed = bytearray()
    try:
        try:
            sk = P.sig_priv[sig_id].generate()
            pk = sk.public_key().public_bytes_raw()
            seed = bytearray(sk.private_bytes_raw())
        except Exception as e:  # noqa: BLE001
            raise PqError(f"A kulcsgenerálás nem sikerült ({type(e).__name__}).")
        raw_priv = pq_seal_private(P, pq_key_head(PQ_K_SPRIV, sig_id, pk, name, ext), seed, password)
        pub_body = pq_key_head(PQ_K_SPUB, sig_id, pk, name, ext)
        raw_pub = pub_body + hashlib.sha256(pub_body).digest()
        with PqAtomicFile(priv_path, 0o600) as f:
            f.write(pq_armor(PQ_LABEL_SPRIV, raw_priv).encode("ascii"))
            f.commit()
        try:
            with PqAtomicFile(pub_path, 0o644) as f:
                f.write(pq_armor(PQ_LABEL_SPUB, raw_pub).encode("ascii"))
                f.commit()
        except PqError:
            try:
                os.unlink(priv_path)
            except OSError:
                pass
            raise
    finally:
        pq_wipe(seed)
    if log:
        log(f"Aláíró kulcspár létrehozva: {PQ_SIGS[sig_id][0]}")
    return {"alg": PQ_SIGS[sig_id][0], "fp": pq_fp(sig_id, pk, True), "name": name, "email": email}


def pq_sunlock(path, password):
    P = pq_crypto()
    info = pq_read_spriv_info(path)
    key = pq_derive_pw(P, password or "", info["salt"], info["m"], info["i"], info["p"])
    try:
        seed = P.AESGCM(key).decrypt(info["nonce"], info["ct"], info["aad"])
    except P.InvalidTag:
        raise PqError("Hibás jelszó, vagy a kulcsfájl sérült vagy módosított.")
    except Exception as e:  # noqa: BLE001
        raise PqError(f"A titkos kulcs feloldása nem sikerült ({type(e).__name__}).")
    try:
        sk = P.sig_priv[info["kem_id"]].from_seed_bytes(seed)
        if sk.public_key().public_bytes_raw() != info["pk"]:
            raise PqError("A kulcsfájl belső ellenőrzése sikertelen (a titkos és a nyilvános kulcs nem illik össze).")
    except PqError:
        raise
    except Exception as e:  # noqa: BLE001
        raise PqError(f"A titkos kulcs betöltése nem sikerült ({type(e).__name__}).")
    return info, sk


def pq_change_sign_password(path, old, new, log=None):
    P = pq_crypto()
    info, sk = pq_sunlock(path, old)
    pq_check_password(new)
    seed = bytearray(sk.private_bytes_raw())
    try:
        ext = pq_ext_pack({1: info["email"]}) if info["email"] else b""
        raw = pq_seal_private(P, pq_key_head(PQ_K_SPRIV, info["kem_id"], info["pk"], info["name"], ext), seed, new)
    finally:
        pq_wipe(seed)
    with PqAtomicFile(os.path.abspath(path), 0o600, overwrite=True) as f:
        f.write(pq_armor(PQ_LABEL_SPRIV, raw).encode("ascii"))
        f.commit()
    if log:
        log("Az aláíró titkos kulcs jelszava megváltozott.")


def pq_change_any_password(path, old, new, log=None):
    t = pq_key_type(path)
    if t == "sig-priv":
        return pq_change_sign_password(path, old, new, log)
    if t == "kem-priv":
        return pq_change_password(path, old, new, log)
    raise PqError("A jelszót csak titkos kulcsfájlnál lehet módosítani.")


def pq_sig_parse(raw):
    import hmac as hmac_std
    if len(raw) < 64:
        raise PqError("Az aláírásfájl sérült vagy csonka.")
    body, chk = raw[:-32], raw[-32:]
    if not hmac_std.compare_digest(hashlib.sha256(body).digest(), chk):
        raise PqError("Az aláírásfájl sérült (az ellenőrző összeg nem egyezik).")
    r = _Rd(body)
    if r.take(4) != PQ_SIG_MAGIC:
        raise PqError("Ez nem aláírásfájl.")
    if r.u8() != PQ_SIG_VERSION:
        raise PqError("Az aláírásfájl formátumverziója ismeretlen: újabb programverzió kell hozzá.")
    alg = r.u16()
    if alg not in PQ_SIGS:
        raise PqError("Az aláírás ismeretlen algoritmusú.")
    if r.u16() != PQ_SIGS[alg][1]:
        raise PqError("Az aláíró kulcs mérete hibás.")
    pk = r.take(PQ_SIGS[alg][1])
    ml = r.u32()
    if not 2 <= ml <= PQ_SIG_MAX_META:
        raise PqError("Az aláírás adatmezője érvénytelen méretű.")
    meta = r.take(ml)
    if r.u16() != PQ_SIGS[alg][2]:
        raise PqError("Az aláírás mérete hibás.")
    sig = r.take(PQ_SIGS[alg][2])
    if r.i != len(body):
        raise PqError("Az aláírásfájl végén ismeretlen adat van.")
    return {"alg": alg, "pk": pk, "meta": meta, "sig": sig}


def pq_sig_parse_meta(mb):
    try:
        m = json.loads(mb.decode("utf-8"), object_pairs_hook=_pq_dups)
    except (UnicodeDecodeError, ValueError):
        raise PqError("Az aláírás adatai hibásak.")
    if not isinstance(m, dict) or m.get("v") != 1:
        raise PqError("Az aláírás adatai újabb formátumúak: frissítsd a programot.")
    size = m.get("size")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        raise PqError("Az aláírásban a fájlméret érvénytelen.")
    out = {"size": size}
    for k, mx in (("file", 255), ("name", 200), ("email", 254), ("time", 40)):
        if k in m:
            if not isinstance(m[k], str):
                raise PqError("Az aláírás adatai hibásak.")
            out[k] = pq_clean_text(m[k], mx, "aláírási adat")
    return out


def pq_mu(P, pub, mb, src, expected, progress=None, cancel=None):
    """A fájl μ-értéke (ML-DSA külső-μ mód), darabolva beolvasva; a memóriahasználat a fájlmérettől független."""
    h = P.MuHasher(pub, PQ_SIG_CONTEXT)
    h.update(b"PQSIG-v1\x00" + len(mb).to_bytes(4, "big") + mb)
    total = 0
    try:
        with open(src, "rb") as f:
            while True:
                if cancel is not None and cancel.is_set():
                    raise PqError("A művelet megszakítva.")
                block = f.read(1 << 20)
                if not block:
                    break
                h.update(block)
                total += len(block)
                if progress:
                    progress(total, expected)
    except OSError as e:
        raise PqError(f"A fájl olvasása nem sikerült: {e.strerror or e}")
    if total != expected:
        raise PqError(f"A fájl mérete ({total} bájt) nem egyezik az aláírtéval ({expected} bájt): csonka, módosított vagy közben változó fájl.")
    return h.finalize()


def pq_sign(src, out, key_path, password, name=None, email=None, progress=None, log=None, cancel=None, overwrite=False):
    """Fájl aláírása. A név és az e-mail cím opcionális, az aláírás részeként védett (módosítás érvényteleníti)."""
    P = pq_crypto()
    src, out = os.path.abspath(src), os.path.abspath(out)
    if not os.path.isfile(src):
        raise PqError("Csak fájl írható alá (mappát előbb titkosíts, vagy csomagold egyetlen fájlba).")
    name, email = pq_clean_text(name, 200, "aláíró neve"), pq_clean_email(email)
    try:
        info, sk = pq_sunlock(key_path, password)
        size = os.path.getsize(src)
        meta = {"v": 1, "file": os.path.basename(src)[:255], "size": size,
                "time": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        if name:
            meta["name"] = name
        if email:
            meta["email"] = email
        mb = json.dumps(meta, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        pub = sk.public_key()
        mu = pq_mu(P, pub, mb, src, size, progress, cancel)
        sig = sk.sign_mu(mu)
        try:
            pub.verify_mu(sig, mu)                              # hibafelismerés: a frissen készült aláírást azonnal ellenőrizzük
        except P.InvalidSignature:
            raise PqError("Belső hiba: a frissen készült aláírás ellenőrzése sikertelen, nem mentem el.")
        body = (PQ_SIG_MAGIC + bytes([PQ_SIG_VERSION]) + info["kem_id"].to_bytes(2, "big") + len(info["pk"]).to_bytes(2, "big")
                + info["pk"] + len(mb).to_bytes(4, "big") + mb + len(sig).to_bytes(2, "big") + sig)
        with PqAtomicFile(out, 0o644, overwrite) as f:
            f.write(pq_armor(PQ_LABEL_SIG, body + hashlib.sha256(body).digest()).encode("ascii"))
            f.commit()
    except PqError:
        raise
    except Exception as e:  # noqa: BLE001
        raise PqError(f"Az aláírás váratlan hibával leállt ({type(e).__name__}).")
    if log:
        log("Az aláírás elkészült: " + os.path.basename(out))
    return {"out": out, "fp": info["fp"], "alg": info["kem"], "meta": pq_sig_parse_meta(mb)}


def pq_sig_inspect(sigpath):
    """Az aláírásfájl adatai megjelenítéshez. FIGYELEM: hitelességük csak az ellenőrzés után biztos."""
    sg = pq_sig_parse(pq_dearmor(pq_read_small(sigpath, 65536), PQ_LABEL_SIG))
    return {"alg": PQ_SIGS[sg["alg"]][0], "fp": pq_fp(sg["alg"], sg["pk"], True), "meta": pq_sig_parse_meta(sg["meta"])}


def pq_verify(src, sigpath, trusted_pub=None, progress=None, log=None, cancel=None):
    """Aláírás ellenőrzése. Hibás vagy hamis aláírásnál kivételt dob. trusted: egyezik-e a megadott megbízható kulccsal."""
    P = pq_crypto()
    src = os.path.abspath(src)
    try:
        sg = pq_sig_parse(pq_dearmor(pq_read_small(sigpath, 65536), PQ_LABEL_SIG))
        meta = pq_sig_parse_meta(sg["meta"])
        try:
            pub = P.sig_pub[sg["alg"]].from_public_bytes(sg["pk"])
        except Exception as e:  # noqa: BLE001
            raise PqError(f"Az aláíró kulcs érvénytelen ({type(e).__name__}).")
        fp = pq_fp(sg["alg"], sg["pk"], True)
        trusted = False
        if trusted_pub:
            tp = pq_read_spub(trusted_pub)
            if tp["fp"] != fp:
                raise PqError("Az aláíró kulcsa nem egyezik a megadott megbízható kulccsal (az ujjlenyomat más).")
            trusted = True
        if not os.path.isfile(src):
            raise PqError("Az ellenőrizendő fájl nem található.")
        size = os.path.getsize(src)
        if size != meta["size"]:
            raise PqError(f"A fájl mérete ({size} bájt) nem egyezik az aláírtéval ({meta['size']} bájt): csonka vagy módosított fájl.")
        mu = pq_mu(P, pub, sg["meta"], src, size, progress, cancel)
        try:
            pub.verify_mu(sg["sig"], mu)
        except P.InvalidSignature:
            raise PqError("AZ ALÁÍRÁS ÉRVÉNYTELEN: a fájl módosult, vagy az aláírás nem ehhez a fájlhoz tartozik, vagy hamisított.")
    except PqError:
        raise
    except Exception as e:  # noqa: BLE001
        raise PqError(f"Az ellenőrzés váratlan hibával leállt ({type(e).__name__}).")
    if log:
        log("Az aláírás érvényes.")
    return {"alg": PQ_SIGS[sg["alg"]][0], "fp": fp, "meta": meta, "trusted": trusted}


OPS = {"login": op_login, "pkg": op_pkg, "sv_setup": op_sv_setup, "deb": op_deb, "debremove": op_debremove,
       "chrony": op_chrony, "chrony_ctl": op_chrony_ctl, "time": op_time,
       "wg_list": op_wg_list, "wg_save": op_wg_save, "wg_up": op_wg_up, "wg_down": op_wg_down,
       "wg_delete": op_wg_delete, "wg_autostart": op_wg_autostart,
       "share_setup": op_share_setup, "share_list": op_share_list, "share_save": op_share_save,
       "share_delete": op_share_delete, "share_toggle": op_share_toggle, "share_pw": op_share_pw,
       "share_pwdel": op_share_pwdel, "share_restart": op_share_restart,
       "ad_join": op_ad_join, "ad_leave": op_ad_leave,
       "pm_refresh": op_pm_refresh, "pm_upgrade": op_pm_upgrade, "pm_install": op_pm_install,
       "pm_remove": op_pm_remove, "pm_cleanup": op_pm_cleanup, "pm_flatpak_setup": op_pm_flatpak_setup,
       "user_list": op_user_list, "user_add": op_user_add, "user_edit": op_user_edit,
       "user_delete": op_user_delete,
       "self_update": op_self_update, "self_rollback": op_self_rollback,
       "tc_open": op_tc_open, "tc_close": op_tc_close, "tc_info": op_tc_info, "tc_create": op_tc_create,
       "gd_prepare": op_gd_prepare, "pc_apply": op_pc_apply, "pc_status": op_pc_status,
       "timer_list": op_timer_list, "timer_save": op_timer_save, "timer_template": op_timer_template,
       "timer_cancel": op_timer_cancel,
       "upd_run": op_upd_run, "upd_mark": op_upd_mark,
       "pq_setup": op_pq_setup}


def helper_main():
    for line in sys.stdin:
        try:
            req = json.loads(line)
            res = OPS[req["op"]](req)
            if isinstance(res, tuple):          # (üzenet, adat): az adat a GUI-nak szól (pl. WireGuard lista)
                emit({"rc": 0, "msg": res[0] or "Kész.", "data": res[1]})
            else:
                emit({"rc": 0, "msg": res or "Kész."})
        except Exception as e:  # noqa: BLE001
            emit({"rc": 1, "msg": str(e)})


VPN_OPS = ("wg_list", "wg_up", "wg_down")
FRESH_AUTH_OPS = ("login", "self_update", "self_rollback", "pc_apply", "upd_run", "pq_setup")      # ezeknél a művelet mindig új hitelesítést kér (nem használja a már hitelesített segédet)


def vpn_helper_main():
    """A szűk segéd: ugyanaz a JSON-protokoll, de csak a VPN ki/be kapcsolása és a lista."""
    for line in sys.stdin:
        try:
            req = json.loads(line)
            if req.get("op") not in VPN_OPS:
                raise RuntimeError("Ez a művelet jelszó nélkül nem engedélyezett.")
            msg, data = OPS[req["op"]](req)
            emit({"rc": 0, "msg": msg, "data": data})
        except Exception as e:  # noqa: BLE001
            emit({"rc": 1, "msg": str(e)})


class Helper:
    def __init__(self, cmd=None):
        self.cmd = cmd or ["pkexec", "/usr/bin/python3", INSTALL_PATH, "--helper"]
        self.p = None
        self.data = None

    def _start(self):
        if self.p is None or self.p.poll() is not None:
            self.p = subprocess.Popen(self.cmd,
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8")

    def close(self):
        """A segédfolyamat leállítása: a következő hívás új hitelesítést kér."""
        p, self.p = self.p, None
        if p is not None and p.poll() is None:
            try:
                p.stdin.close()
            except OSError:
                pass
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.terminate()

    def call(self, req, on_log=None):
        self.data = None
        try:
            self._start()
            self.p.stdin.write(json.dumps(req) + "\n")
            self.p.stdin.flush()
            while True:
                line = self.p.stdout.readline()
                if not line:
                    return 126, "A hitelesítés megszakadt, vagy a segédfolyamat leállt."
                r = json.loads(line)
                if "log" in r:
                    if on_log:
                        on_log(r["log"])
                    continue
                self.data = r.get("data")
                return r["rc"], r["msg"]
        except (BrokenPipeError, OSError, ValueError) as e:
            return 126, f"A segédfolyamat nem érhető el: {e}"


# ------------------------------------------------------------------------ GUI
TERMINALS = [
    ("xfce4-terminal", lambda t, c: ["xfce4-terminal", "--title", t, "-x", "bash", "-c", c]),
    ("gnome-terminal", lambda t, c: ["gnome-terminal", "--title", t, "--", "bash", "-c", c]),
    ("konsole", lambda t, c: ["konsole", "-e", "bash", "-c", c]),
    ("xterm", lambda t, c: ["xterm", "-T", t, "-e", "bash", "-c", c]),
    ("x-terminal-emulator", lambda t, c: ["x-terminal-emulator", "-e", "bash", "-c", c]),
]
POSITIONS = [("Középen", "50%,center 50%,center"), ("Balra", "5%,start 50%,center"),
             ("Jobbra", "95%,end 50%,center"), ("Fent, középen", "50%,center 5%,start"),
             ("Lent, középen", "50%,center 95%,end")]
CLOCK_FORMATS = ["%H:%M", "%Y.%m.%d. %H:%M", "%A, %Y. %B %d., %H:%M", "%a %H:%M", "%H:%M:%S", "%I:%M %p"]
INDICATORS = [("~host", "Gépnév"), ("~clock", "Dátum és idő"), ("~session", "Munkamenet-választó"),
              ("~language", "Nyelvválasztó"), ("~a11y", "Akadálymentesítés"),
              ("~power", "Kikapcsolás / újraindítás menü")]


def vpn_direct():
    """Tagja-e a program felhasználója a vpn csoportnak (a polkit-szabály a /etc/group alapján dönt,
    így újrabejelentkezés nélkül is él), és telepítve van-e a szűk segéd."""
    try:
        g = grp.getgrnam(VPN_GROUP)
        u = pwd.getpwuid(os.getuid())
    except KeyError:
        return False
    return ((u.pw_name in g.gr_mem or u.pw_gid == g.gr_gid)
            and os.path.exists(VPN_HELPER) and os.path.exists(POLKIT_POLICY))


KJ_TOOLS = ("xfce4-display-settings", "arandr", "lxrandr")
FW_BIN = "/usr/local/bin/ciszterci-tuzfal"      # a Ciszterci tűzfal parancsa
SV_TOOLS = (("xscreensaver-settings", "xscreensaver"),)          # (beállító program, háttérfolyamat)
SV_PROCS = ("xfce4-screensaver", "xscreensaver", "light-locker")
SV_LEGACY = ("xfce4-screensaver", "light-locker", "light-locker-settings")           # az Xfce 4.20 óta nem támogatott, ütközik az újjal


def sv_tool():
    """Az első telepített képernyővédő-beállító: (parancs, folyamatnév) vagy None."""
    for exe, proc in SV_TOOLS:
        if shutil.which(exe):
            return exe, proc
    return None


def sv_running():
    out = []
    for proc in SV_PROCS:
        try:
            if subprocess.run(["pgrep", "-f", "^(/usr/bin/)?" + proc + "( |$)"], capture_output=True).returncode == 0:
                out.append(proc)
        except OSError:
            break
    return out


def sv_legacy():
    return [p for p in SV_LEGACY if pkg_ok(p)]


def kj_tool():
    for t in KJ_TOOLS:
        if shutil.which(t):
            return t
    return None


def kj_summary():
    """A csatlakoztatott kijelzők jelenlegi állapota (xrandr). None: nem olvasható."""
    try:
        p = subprocess.run(["xrandr", "--query"], capture_output=True, text=True, timeout=5)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if p.returncode != 0:
        return None
    res, cur = [], None
    for line in p.stdout.splitlines():
        m = re.match(r"^(\S+) (connected|disconnected)(?: (primary))?(?: (\d+x\d+)\+(-?\d+)\+(-?\d+))?", line)
        if m:
            cur = None
            if m.group(2) == "connected":
                cur = {"name": m.group(1), "primary": bool(m.group(3)), "mode": m.group(4), "rate": ""}
                res.append(cur)
            continue
        if cur and cur["mode"]:
            mm = re.match(r"^\s+(\d+x\d+)i?\s+(.*)$", line)
            if mm and mm.group(1) == cur["mode"]:
                r = re.search(r"([\d.]+)\*", mm.group(2))
                if r:
                    cur["rate"] = r.group(1)
    return res


def svc_active(name):
    try:
        return subprocess.run(["systemctl", "is-active", "--quiet", name]).returncode == 0
    except FileNotFoundError:
        return False


def lightdm_hides_users():
    import glob
    val = None
    for p in [LIGHTDM_CONF] + sorted(glob.glob("/etc/lightdm/lightdm.conf.d/*.conf")):
        v = ini_get(p, "Seat:*").get("greeter-hide-users")
        if v is not None:
            val = v
    return str(val).lower() == "true"


def default_dm():
    try:
        with open("/etc/X11/default-display-manager") as f:
            return os.path.basename(f.read().strip()) or "ismeretlen"
    except OSError:
        return "ismeretlen"


# ------------------------------------------------------------- XP (Luna) kinézet
XP_DUPLA_KATTINTAS = False   # True: a kezdőlapon dupla kattintás nyit (mint az eredeti XP-ben)

_SVG_HEAD = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 48 48"><defs>'
             '<linearGradient id="a" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#5b97f5"/>'
             '<stop offset="1" stop-color="#1a3fa8"/></linearGradient>'
             '<linearGradient id="b" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#f6f4ea"/>'
             '<stop offset="1" stop-color="#b3af9c"/></linearGradient>'
             '<linearGradient id="y" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#fff0a0"/>'
             '<stop offset="1" stop-color="#e5b53a"/></linearGradient>'
             '<linearGradient id="c" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#d6ecff"/>'
             '<stop offset="1" stop-color="#4a8fe6"/></linearGradient>'
             '<linearGradient id="g" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#7fdc6c"/>'
             '<stop offset="1" stop-color="#1f8f1f"/></linearGradient></defs>')

XP_SVG = {
    "login": '<rect x="3" y="5" width="42" height="30" rx="3" fill="url(#b)" stroke="#6e6a58"/>'
             '<rect x="7" y="9" width="34" height="22" fill="url(#a)" stroke="#0b2a7a"/>'
             '<circle cx="24" cy="17" r="5" fill="#fff"/><path d="M14 31 C14 23 34 23 34 31 Z" fill="#fff"/>'
             '<rect x="19" y="35" width="10" height="4" fill="#a8a493"/>'
             '<rect x="12" y="39" width="24" height="4" rx="2" fill="url(#b)" stroke="#6e6a58"/>',
    "remote": '<circle cx="24" cy="24" r="15" fill="none" stroke="#fff" stroke-width="8"/>'
              '<circle cx="24" cy="24" r="15" fill="none" stroke="#e03a2a" stroke-width="8" '
              'stroke-dasharray="11.78 11.78"/>'
              '<circle cx="24" cy="24" r="19" fill="none" stroke="#7a1a1a"/>'
              '<circle cx="24" cy="24" r="11" fill="none" stroke="#7a1a1a"/>',
    "cloud": '<g fill="#1d4fa0" stroke="#1d4fa0" stroke-width="2.4"><circle cx="15" cy="28" r="8"/>'
             '<circle cx="25" cy="21" r="10"/><circle cx="34" cy="28" r="8"/><rect x="15" y="28" width="19" height="8"/></g>'
             '<g fill="url(#c)"><circle cx="15" cy="28" r="8"/><circle cx="25" cy="21" r="10"/>'
             '<circle cx="34" cy="28" r="8"/><rect x="15" y="28" width="19" height="8"/></g>'
             '<path d="M24 34 V22 M19 27 L24 22 L29 27" stroke="#fff" stroke-width="3" fill="none" '
             'stroke-linecap="round" stroke-linejoin="round"/>',
    "domain": '<path d="M24 18 V26 M12 26 H36 M12 26 V30 M36 26 V30" stroke="#5a5748" stroke-width="2" fill="none"/>'
              '<rect x="12" y="4" width="24" height="14" rx="2" fill="url(#b)" stroke="#6e6a58"/>'
              '<rect x="16" y="8" width="12" height="2" fill="#6e6a58"/><rect x="16" y="12" width="12" height="2" fill="#6e6a58"/>'
              '<circle cx="32" cy="11" r="2" fill="#3ccf3c"/>'
              '<rect x="3" y="30" width="18" height="12" rx="1.5" fill="url(#a)" stroke="#0b2a7a"/>'
              '<rect x="27" y="30" width="18" height="12" rx="1.5" fill="url(#a)" stroke="#0b2a7a"/>',
    "vpn": '<path d="M24 3 L41 9 V23 C41 34 33 41 24 45 C15 41 7 34 7 23 V9 Z" fill="url(#a)" stroke="#0b2a7a" stroke-width="1.5"/>'
           '<path d="M19 23 V20 A5 5 0 0 1 29 20 V23" stroke="#fff" stroke-width="3" fill="none"/>'
           '<rect x="16" y="23" width="16" height="12" rx="2" fill="#ffd451" stroke="#a77c00"/>',
    "share": '<path d="M4 10 H18 L21 14 H44 V40 H4 Z" fill="#e5b53a" stroke="#a77c00"/>'
             '<path d="M4 19 H44 V40 H4 Z" fill="url(#y)" stroke="#a77c00"/>'
             '<circle cx="36" cy="34" r="9" fill="url(#a)" stroke="#fff" stroke-width="1.5"/>'
             '<path d="M31 34 H40 M36 30 L40 34 L36 38" stroke="#fff" stroke-width="2.5" fill="none" '
             'stroke-linecap="round" stroke-linejoin="round"/>',
    "time": '<circle cx="24" cy="24" r="20" fill="url(#a)" stroke="#0b2a7a"/>'
            '<circle cx="24" cy="24" r="16" fill="#fff" stroke="#8a8a8a"/>'
            '<path d="M24 10 V13 M24 35 V38 M10 24 H13 M35 24 H38" stroke="#333" stroke-width="2"/>'
            '<path d="M24 24 V15" stroke="#222" stroke-width="2.5" stroke-linecap="round"/>'
            '<path d="M24 24 L32 28" stroke="#222" stroke-width="2" stroke-linecap="round"/>'
            '<path d="M24 24 L19 31" stroke="#d22" stroke-width="1.2"/><circle cx="24" cy="24" r="2" fill="#222"/>',
    "system": '<rect x="3" y="7" width="30" height="24" rx="2" fill="url(#b)" stroke="#6e6a58"/>'
              '<rect x="6" y="10" width="24" height="18" fill="url(#a)" stroke="#0b2a7a"/>'
              '<rect x="14" y="31" width="8" height="4" fill="#a8a493"/>'
              '<rect x="9" y="35" width="18" height="4" rx="2" fill="url(#b)" stroke="#6e6a58"/>'
              '<rect x="35" y="14" width="10" height="26" rx="1.5" fill="url(#b)" stroke="#6e6a58"/>'
              '<rect x="37" y="18" width="6" height="2" fill="#6e6a58"/><circle cx="40" cy="35" r="1.5" fill="#3ccf3c"/>'
              '<path d="M12 19 L17 24 L25 14" stroke="#fff" stroke-width="3" fill="none" '
              'stroke-linecap="round" stroke-linejoin="round"/>',
    "back": '<circle cx="24" cy="24" r="21" fill="url(#g)" stroke="#1d6f1d" stroke-width="2"/>'
            '<path d="M27 12 L15 24 L27 36 M15 24 H37" stroke="#fff" stroke-width="5" fill="none" '
            'stroke-linecap="round" stroke-linejoin="round"/>',
    "fwd": '<circle cx="24" cy="24" r="21" fill="url(#g)" stroke="#1d6f1d" stroke-width="2"/>'
           '<path d="M21 12 L33 24 L21 36 M33 24 H11" stroke="#fff" stroke-width="5" fill="none" '
           'stroke-linecap="round" stroke-linejoin="round"/>',
    "up": '<circle cx="24" cy="24" r="21" fill="url(#g)" stroke="#1d6f1d" stroke-width="2"/>'
          '<path d="M12 27 L24 15 L36 27 M24 15 V37" stroke="#fff" stroke-width="5" fill="none" '
          'stroke-linecap="round" stroke-linejoin="round"/>',
}
XP_FALLBACK_ICON = {"login": "system-users", "remote": "help-browser", "cloud": "folder-remote",
                    "domain": "network-workgroup", "vpn": "network-vpn", "share": "folder-publicshare",
                    "time": "preferences-system-time", "system": "computer",
                    "back": "go-previous", "fwd": "go-next", "up": "go-up"}

XP_SVG["pkg"] = ('<path d="M6 16 L24 8 L42 16 L24 24 Z" fill="#ecd093" stroke="#8a5f1d"/>'
                 '<path d="M6 16 V34 L24 42 V24 Z" fill="#dcae60" stroke="#8a5f1d"/>'
                 '<path d="M42 16 V34 L24 42 V24 Z" fill="#c28f42" stroke="#8a5f1d"/>'
                 '<path d="M15 12 L33 20" stroke="#fff6dc" stroke-width="3"/>'
                 '<circle cx="35" cy="35" r="10" fill="url(#g)" stroke="#1d6f1d" stroke-width="1.5"/>'
                 '<path d="M35 30 V40 M31 36 L35 41 L39 36" stroke="#fff" stroke-width="2.8" fill="none" '
                 'stroke-linecap="round" stroke-linejoin="round"/>')
XP_FALLBACK_ICON["pkg"] = "system-software-install"
XP_SVG["users"] = ('<circle cx="32" cy="14" r="6" fill="#f5d6a8" stroke="#8a5f1d"/>'
                   '<path d="M21 36 C21 26 43 26 43 36 Z" fill="#8fbdf2" stroke="#0b2a7a"/>'
                   '<circle cx="17" cy="18" r="7" fill="#f5c27a" stroke="#8a5f1d"/>'
                   '<path d="M4 42 C4 29 30 29 30 42 Z" fill="url(#a)" stroke="#0b2a7a"/>')
XP_SVG["question"] = ('<circle cx="24" cy="24" r="20" fill="url(#a)" stroke="#0b2a7a" stroke-width="1.5"/>'
                      '<path d="M17 19 C17 10 31 10 31 19 C31 25 24 25 24 31" stroke="#fff" stroke-width="5" fill="none" '
                      'stroke-linecap="round"/><circle cx="24" cy="38" r="3" fill="#fff"/>')
XP_FALLBACK_ICON["users"] = "system-users"
XP_FALLBACK_ICON["question"] = "dialog-question"
XP_SVG["printer"] = ('<rect x="12" y="5" width="24" height="16" fill="#fff" stroke="#8a8a8a"/>'
                    '<path d="M17 10 H31 M17 14 H31" stroke="#aab" stroke-width="1.5"/>'
                    '<path d="M4 20 H44 V35 H4 Z" fill="url(#b)" stroke="#6e6a58" stroke-linejoin="round"/>'
                    '<rect x="11" y="30" width="26" height="13" fill="#fff" stroke="#8a8a8a"/>'
                    '<path d="M16 35 H32 M16 38.5 H27" stroke="#aab" stroke-width="1.5"/>'
                    '<circle cx="38" cy="25" r="2" fill="#3ccf3c"/>')
XP_FALLBACK_ICON["printer"] = "printer"
XP_SVG["display"] = ('<rect x="7" y="5" width="34" height="24" rx="2" fill="url(#b)" stroke="#6e6a58"/>'
                     '<rect x="10" y="8" width="28" height="18" fill="url(#a)" stroke="#0b2a7a"/>'
                     '<path d="M10 26 L19 15 L25 21 L30 17 L38 26 Z" fill="#7fd36a"/>'
                     '<circle cx="32" cy="13" r="2.5" fill="#ffe36a"/>'
                     '<rect x="20" y="29" width="8" height="5" fill="#a8a493"/>'
                     '<rect x="13" y="34" width="22" height="4" rx="2" fill="url(#b)" stroke="#6e6a58"/>')
XP_FALLBACK_ICON["display"] = "video-display"
XP_SVG["update"] = ('<circle cx="22" cy="22" r="18" fill="url(#a)" stroke="#0b2a7a"/>'
                    '<ellipse cx="22" cy="22" rx="7" ry="18" fill="none" stroke="#fff" stroke-width="1.5"/>'
                    '<path d="M4 22 H40 M7 13 H37 M7 31 H37" stroke="#fff" stroke-width="1.5" fill="none"/>'
                    '<circle cx="36" cy="36" r="10" fill="url(#g)" stroke="#1d6f1d" stroke-width="1.5"/>'
                    '<path d="M36 41 V31 M31 36 L36 31 L41 36" stroke="#fff" stroke-width="3" fill="none" '
                    'stroke-linecap="round" stroke-linejoin="round"/>')
XP_FALLBACK_ICON["update"] = "software-update-available"
XP_SVG["fw"] = ('<rect x="4" y="16" width="40" height="27" fill="#c8502d" stroke="#7a2a12"/>'
                '<path d="M4 25 H44 M4 34 H44 M16 16 V25 M30 16 V25 M10 25 V34 M23 25 V34 M36 25 V34 M16 34 V43 M30 34 V43" '
                'stroke="#f3dccb" stroke-width="2" fill="none"/>'
                '<path d="M24 2 C28 8 34 11 32 18 C31 21 28 22 24 22 C20 22 17 20 18 16 C19 13 22 12 22 9 C22 6 23 4 24 2 Z" '
                'fill="#ff9a1a" stroke="#c2570a"/>'
                '<path d="M24 11 C26 14 28 15 27 18 C26 20 22 20 21 18 C21 16 23 15 24 11 Z" fill="#ffe36a"/>')
XP_FALLBACK_ICON["fw"] = "security-high"
XP_SVG["screensaver"] = ('<rect x="7" y="5" width="34" height="24" rx="2" fill="url(#b)" stroke="#6e6a58"/>'
                        '<rect x="10" y="8" width="28" height="18" fill="#12205a" stroke="#0b1440"/>'
                        '<path d="M27 11 A7 7 0 1 0 33 21 A5.5 5.5 0 1 1 27 11 Z" fill="#ffe36a"/>'
                        '<circle cx="15" cy="12" r="1" fill="#fff"/><circle cx="21" cy="21" r="1" fill="#fff"/>'
                        '<circle cx="34" cy="12" r="1" fill="#fff"/>'
                        '<rect x="20" y="29" width="8" height="5" fill="#a8a493"/>'
                        '<rect x="13" y="34" width="22" height="4" rx="2" fill="url(#b)" stroke="#6e6a58"/>')
XP_FALLBACK_ICON["screensaver"] = "preferences-desktop-screensaver"
XP_SVG["crypto"] = ('<path d="M14 23 V16 A10 10 0 0 1 34 16 V23" fill="none" stroke="#7d7d7d" stroke-width="5"/>'
                    '<path d="M14 23 V16 A10 10 0 0 1 34 16 V23" fill="none" stroke="#d9d9d9" stroke-width="2"/>'
                    '<rect x="8" y="22" width="32" height="22" rx="3" fill="url(#y)" stroke="#a77c00" stroke-width="1.5"/>'
                    '<circle cx="24" cy="31" r="3.5" fill="#6b4a00"/><rect x="22.5" y="31" width="3" height="8" fill="#6b4a00"/>')
XP_FALLBACK_ICON["crypto"] = "dialog-password"
XP_SVG["parental"] = ('<circle cx="15" cy="14" r="6" fill="#f5c27a" stroke="#8a5f1d"/>'
                     '<path d="M4 40 C4 26 26 26 26 40 Z" fill="url(#a)" stroke="#0b2a7a"/>'
                     '<circle cx="34" cy="31" r="12" fill="#fff" stroke="#0b2a7a" stroke-width="2"/>'
                     '<path d="M34 31 V23 M34 31 L40 34" stroke="#222" stroke-width="2.2" stroke-linecap="round"/>'
                     '<circle cx="34" cy="31" r="1.6" fill="#222"/>')
XP_FALLBACK_ICON["parental"] = "preferences-system-time"
XP_SVG["timer"] = ('<circle cx="11" cy="11" r="6" fill="url(#a)" stroke="#0b2a7a"/>'
                   '<circle cx="37" cy="11" r="6" fill="url(#a)" stroke="#0b2a7a"/>'
                   '<circle cx="24" cy="26" r="15" fill="#fff" stroke="#0b2a7a" stroke-width="2.5"/>'
                   '<path d="M24 26 V16 M24 26 L31 30" stroke="#222" stroke-width="2.4" stroke-linecap="round"/>'
                   '<circle cx="24" cy="26" r="1.8" fill="#222"/>'
                   '<path d="M14 42 L18 38 M34 38 L38 42" stroke="#0b2a7a" stroke-width="3" stroke-linecap="round"/>')
XP_FALLBACK_ICON["timer"] = "appointment-soon"
XP_SVG["upd"] = ('<circle cx="24" cy="24" r="19" fill="url(#a)" stroke="#0b2a7a" stroke-width="2"/>'
                  '<path d="M24 10 V28 M15 20 L24 29 L33 20" fill="none" stroke="#fff" stroke-width="4.5" stroke-linecap="round" stroke-linejoin="round"/>'
                  '<path d="M13 36 H35" stroke="#fff" stroke-width="4.5" stroke-linecap="round"/>')
XP_FALLBACK_ICON["upd"] = "system-software-update"
XP_CSS = """
window.xp, window.xp.background, window.xp.dialog { background-color: #ECE9D8; background-image: none; color: #000000; }
.xp box, .xp grid, .xp buttonbox, .xp .dialog-vbox, .xp .dialog-action-area { background-color: transparent; background-image: none; }
.xp * { font-family: Tahoma, "DejaVu Sans", "Noto Sans", sans-serif; font-size: 9pt; }
.xp .monospace, .xp textview.monospace { font-family: monospace; }
.xp label, .xp checkbutton, .xp radiobutton { color: #000000; }
.xp label:disabled { color: #ACA899; }
.xp separator { background-color: #ACA899; min-height: 1px; min-width: 1px; }
.xp scrolledwindow.xp-scroll, .xp scrolledwindow.xp-scroll viewport { background-color: #ECE9D8; }
.xp textview text { background-color: #FFFFFF; color: #000000; }

.xp button { background-image: linear-gradient(to bottom, #FFFFFF, #ECEBE5 85%, #D6D0C5);
             background-color: #ECEBE5; border: 1px solid #003C74; border-radius: 3px;
             padding: 3px 12px; color: #000000; box-shadow: none; text-shadow: none; min-height: 0; }
.xp button:hover { box-shadow: inset 0 0 0 2px #FFC83C; }
.xp button:active { background-image: linear-gradient(to bottom, #CDCAC3, #E3E3DB); box-shadow: none; }
.xp button:disabled { color: #ACA899; border-color: #C9C7BA; background-image: none; background-color: #F4F2E8; }

.xp entry, .xp spinbutton { background-color: #FFFFFF; color: #000000; border: 1px solid #7F9DB9;
                            border-radius: 0; box-shadow: none; padding: 2px 3px; min-height: 0; }
.xp entry:focus { border-color: #316AC5; }
.xp frame > border { border: 1px solid #D0D0BF; border-radius: 3px; }

.xp progressbar trough { background-color: #FFFFFF; border: 1px solid #686868; border-radius: 3px; min-height: 12px; }
.xp progressbar progress { background-image: repeating-linear-gradient(to right, #37D237 0px, #37D237 7px, #FFFFFF 7px, #FFFFFF 9px);
                           border: none; border-radius: 0; min-height: 10px; }

.xp menubar { background-image: none; background-color: #ECE9D8; border-bottom: 1px solid #ACA899; }
.xp menubar > menuitem { padding: 3px 8px; }
.xp menubar > menuitem:hover { background-color: #316AC5; }
.xp menubar > menuitem:hover label { color: #FFFFFF; }

.xp .xp-toolbar { background-image: linear-gradient(to bottom, #F7F6EF, #ECE9D8); padding: 2px 4px;
                  border-bottom: 1px solid #ACA899; }
.xp button.xp-tool { background-image: none; background-color: transparent; border: 1px solid transparent;
                     border-radius: 3px; padding: 2px 6px; box-shadow: none; }
.xp button.xp-tool:hover { border-color: #ACA899; background-image: linear-gradient(to bottom, #FFFFFF, #E8E6DA); box-shadow: none; }
.xp button.xp-tool:disabled { background-image: none; background-color: transparent; border-color: transparent; opacity: 0.45; }
.xp .xp-addrrow { background-color: #ECE9D8; padding: 3px 6px; border-bottom: 1px solid #ACA899; }
.xp .xp-addr { background-color: #FFFFFF; border: 1px solid #7F9DB9; padding: 2px 4px; }

.xp .xp-left { background-image: linear-gradient(to bottom, #7BA2E7, #6375D6); padding: 12px 10px; }
.xp .xp-tb-head { background-image: linear-gradient(to right, #FFFFFF, #C6D3F7); border-radius: 6px 6px 0px 0px; padding: 4px 8px; }
.xp .xp-tb-head label { color: #215DC6; font-weight: bold; }
.xp .xp-tb-body { background-color: #D6DFF7; border-style: solid; border-color: #FFFFFF; border-width: 0px 1px 1px 1px; padding: 6px 8px; }
.xp label.xp-det-title { font-weight: bold; }
.xp button.xp-link { background-image: none; background-color: transparent; border: none; box-shadow: none; padding: 2px 0px; }
.xp button.xp-link:hover { background-image: none; background-color: transparent; box-shadow: none; }
.xp button.xp-link label { color: #215DC6; }
.xp button.xp-link:hover label { color: #428EFF; text-decoration: underline; }

.xp .xp-home, .xp .xp-home viewport, .xp .xp-home flowbox { background-color: #FFFFFF; }
.xp .xp-home flowboxchild:hover { background-color: #EAF1FB; }
.xp .xp-home flowboxchild:selected { background-color: #316AC5; }
.xp .xp-home flowboxchild:selected label { color: #FFFFFF; }

.xp .xp-pagehead { background-image: linear-gradient(to right, #FFFFFF, #CCD9F5); border-bottom: 1px solid #7F9DB9; padding: 10px 18px; }
.xp label.xp-pagetitle { font-size: 15pt; font-weight: bold; color: #1D3E8F; }
.xp label.xp-head { color: #0046D5; border-bottom: 1px solid #D0D0BF; padding-bottom: 2px; }
.xp .xp-status { background-color: #ECE9D8; border-top: 1px solid #ACA899; }
.xp treeview.view { background-color: #FFFFFF; color: #000000; }
.xp treeview.view:selected { background-color: #316AC5; color: #FFFFFF; }
.xp treeview header button { border-radius: 0px; padding: 2px 6px; border: 1px solid #ACA899;
                             background-image: linear-gradient(to bottom, #FFFFFF, #EBEADB); box-shadow: none; }
.xp treeview header button:hover { box-shadow: inset 0 -2px 0 0 #FFC83C; }
.xp scrolledwindow.xp-list { border: 1px solid #7F9DB9; }
.xp notebook > header { background-color: #ECE9D8; border: none; }
.xp notebook > header > tabs > tab { padding: 4px 14px; border: 1px solid #919B9C; border-radius: 3px 3px 0px 0px;
                                     background-image: linear-gradient(to bottom, #FFFFFF, #ECE9D8); color: #000000; }
.xp notebook > header > tabs > tab:checked { background-image: none; background-color: #FCFCFE; border-top: 2px solid #FFC83C; }
.xp notebook > stack { background-color: #FCFCFE; border: 1px solid #919B9C; }
"""


def gui_main(helper=None, run=True):
    import gi
    import locale
    gi.require_version("Gtk", "3.0")
    from gi.repository import Gtk, GLib, GdkPixbuf
    try:
        locale.setlocale(locale.LC_ALL, "")
    except locale.Error:
        pass
    GLib.set_prgname("ciszterci-admin")
    GLib.set_application_name("Ciszterci Admin")
    Gtk.Window.set_default_icon_name("ciszterci-admin")
    V, H = Gtk.Orientation.VERTICAL, Gtk.Orientation.HORIZONTAL

    def xp_image(kind, size):
        """XP-szerű ikon (beágyazott SVG); ha az SVG-betöltő hiányzik, a téma ikonja."""
        svg = _SVG_HEAD + XP_SVG.get(kind, "") + "</svg>"
        try:
            ld = GdkPixbuf.PixbufLoader.new_with_type("svg")
            ld.set_size(size, size)
            ld.write(svg.encode("utf-8"))
            ld.close()
            return Gtk.Image.new_from_pixbuf(ld.get_pixbuf())
        except Exception:
            return Gtk.Image.new_from_icon_name(XP_FALLBACK_ICON.get(kind, "image-missing"), Gtk.IconSize.DIALOG)

    def xp_mark_dialogs():
        for w in Gtk.Window.list_toplevels():
            if isinstance(w, Gtk.Dialog):
                sc = w.get_style_context()
                if not sc.has_class("xp"):
                    sc.add_class("xp")
        return True

    def xp_apply_css():
        from gi.repository import Gdk
        try:   # sötét rendszertéma mellett is világos ablakok (főablak és párbeszédablakok egységesen)
            st = Gtk.Settings.get_default()
            st.set_property("gtk-application-prefer-dark-theme", False)
            env = os.environ.get("GTK_THEME", "")
            name = st.get_property("gtk-theme-name") or ""
            if re.search(r"dark", env + " " + name, re.I):
                cur = env.split(":")[0] if re.search(r"dark", env, re.I) else name
                base = re.sub(r"[-_ ]?dark(er)?", "", cur, flags=re.I).strip("-_ ") or "Adwaita"
                known = [os.path.expanduser("~/.themes"), os.path.expanduser("~/.local/share/themes"),
                         "/usr/share/themes", "/usr/local/share/themes"]
                if base != "Adwaita" and not any(os.path.isdir(os.path.join(d, base)) for d in known):
                    base = "Adwaita"
                st.set_property("gtk-theme-name", base)
        except Exception:
            pass
        GLib.timeout_add(50, xp_mark_dialogs)       # minden később megnyíló párbeszédablak megkapja a stílust
        prov = Gtk.CssProvider()
        try:
            prov.load_from_data(XP_CSS.encode("utf-8"))
        except GLib.Error as e:
            print("XP-stílus betöltési hiba:", e.message, file=sys.stderr)
            return
        Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), prov,
                                                 Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    class Win(Gtk.Window):
        def __init__(self, helper):
            super().__init__(title="Ciszterci Vezérlőpult")
            self.set_default_size(980, 720)
            self.connect("destroy", Gtk.main_quit)
            self.h = helper or Helper()
            self.helper_injected = helper is not None
            self.hv = Helper(["pkexec", VPN_HELPER]) if (helper is None and vpn_direct()) else None
            self.busy = False
            self.pkgrows = []
            self.bg_path = None
            self.wg_profiles, self.wg_loaded, self.wg_editing = [], False, None
            self.sh_data, self.sh_loaded, self.sh_editing = {}, False, None
            self.sh_users, self.sh_edit_avail = [], True

            self.get_style_context().add_class("xp")
            xp_apply_css()
            pages = [
                ("Bejelentkező ablak", self.page_login, "login",
                 "A bejelentkező képernyő (LightDM) megjelenésének és működésének beállítása."),
                ("Távoli segítség", self.page_remote, "remote",
                 "Programok, amelyekkel egy rendszergazda távolról segíthet."),
                ("Felhő tárhely", self.page_cloud, "cloud",
                 "Google Drive csatlakoztatása mappaként (bejelentkezéssel), és a Nextcloud kliens."),
                ("Tartományba léptetés", self.page_domain, "domain",
                 "A gép felvétele a tartományba (Active Directory), illetve kivétele onnan."),
                ("WireGuard VPN", self.page_wg, "vpn",
                 "VPN-profilok importálása, kezelése, a VPN ki- és bekapcsolása."),
                ("Mappamegosztás", self.page_share, "share",
                 "Mappák megosztása a hálózaton (Samba), jogosultságokkal."),
                ("Rendszeridő", self.page_time, "time",
                 "Dátum, idő és az internetes időszinkron beállítása."),
                ("Rendszer", self.page_system, "system",
                 "Rendszergazdai eszközök, régi kernelek törlése és egyéb karbantartás."),
                ("Csomagkezelő", self.page_pkg, "pkg",
                 "Programok keresése, telepítése, eltávolítása, rendszerfrissítés és takarítás (apt és Flatpak)."),
                ("Szülői felügyelet", self.page_parental, "parental",
                 "Napi gépidő-korlát és webes tartalomszűrés felhasználóknak és csoportoknak."),
                (UPD_TITLE, self.page_upd_scripts, "upd",
                 "Frissítések letöltése a GitHub update mappából, és végrehajtásuk root jogokkal (verziókövetéssel)."),
                ("Időzítő", self.page_timer, "timer",
                 "Időzített feladatok grafikus szerkesztése (cron), és a gép automatikus kikapcsolása."),
                ("Titkosítás", self.page_crypto, "crypto",
                 "Titkosított kötetek (tcplay), valamint fájlok és mappák titkosítása (age)."),
                ("Tűzfal", self.page_firewall, "fw",
                 "Az iptables tűzfal egyszerű, grafikus kezelése (Ciszterci tűzfal)."),
                ("Képernyővédő", self.page_screensaver, "screensaver",
                 "A képernyővédő és a képernyőzár beállítása (indulási idő, megjelenés, zárolás)."),
                ("Kijelző", self.page_display, "display",
                 "A képernyő beállítása: felbontás, képfrissítés, tájolás, több monitor (kijelzőbeállító)."),
                ("Vezérlőpult frissítése", self.page_update, "update",
                 "A program legújabb verziójának letöltése a GitHubról és telepítése (visszaállítható)."),
                ("Nyomtatók", self.page_printers, "printer",
                 "Nyomtatók hozzáadása, eltávolítása és beállítása (system-config-printer)."),
                ("Felhasználók", self.page_users, "users",
                 "Helyi felhasználói fiókok: hozzáadás, eltávolítás, csoporttagságok és tulajdonságok szerkesztése.")]
            pages.sort(key=lambda p: hu_key(p[0]))      # az ikonok magyar ABC-sorrendben
            self.pages_meta = pages
            # közvetlenül indító elemek: (kész-e, indítás); ha nem kész, megnyílik az oldal a teendőkkel
            self.launchers = {"Tűzfal": (lambda: os.access(FW_BIN, os.X_OK), self.fw_open)}
            self.page_names = []
            self.wg_idx = [p[0] for p in pages].index("WireGuard VPN")
            self.sh_idx = [p[0] for p in pages].index("Mappamegosztás")
            self.pm_idx = [p[0] for p in pages].index("Csomagkezelő")
            self.us_idx = [p[0] for p in pages].index("Felhasználók")
            self.pc_idx = [p[0] for p in pages].index("Szülői felügyelet")
            self.tm_idx = [p[0] for p in pages].index("Időzítő")
            self.upd_idx = [p[0] for p in pages].index(UPD_TITLE)
            self.cloud_idx = [p[0] for p in pages].index("Felhő tárhely")
            self.pm_loaded, self.pm_seq = False, 0
            self.nav_hist, self.nav_pos = [-1], 0

            outer = Gtk.Box(orientation=V)
            self.add(outer)
            outer.pack_start(self.xp_toolbar(), False, False, 0)
            body = Gtk.Box(orientation=H)
            outer.pack_start(body, True, True, 0)
            self.stack = Gtk.Stack()
            self.stack.set_transition_type(Gtk.StackTransitionType.NONE)
            self.stack.add_named(self.home_view(), "home")
            for i, (title, builder, kind, _desc) in enumerate(pages):
                self._build_kind = kind
                sw = Gtk.ScrolledWindow()
                sw.get_style_context().add_class("xp-scroll")
                w = builder()
                sw.add(getattr(w, "xp_root", w))
                self.stack.add_named(sw, f"p{i}")
                self.page_names.append(f"p{i}")
            self._build_kind = None
            body.pack_start(self.stack, True, True, 0)

            bottom = Gtk.Box(orientation=V, spacing=4)
            bottom.set_border_width(6)
            bottom.get_style_context().add_class("xp-status")
            self.progress = Gtk.ProgressBar()
            self.status = Gtk.Label(xalign=0)
            self.status.set_line_wrap(True)
            self.logview = Gtk.TextView(editable=False, monospace=True)
            lsw = Gtk.ScrolledWindow()
            lsw.set_min_content_height(130)
            lsw.add(self.logview)
            self.expander = Gtk.Expander(label="Napló")
            self.expander.add(lsw)
            for w in (self.progress, self.status, self.expander):
                bottom.pack_start(w, False, False, 0)
            outer.pack_start(bottom, False, False, 0)
            self.show_all()
            self.progress.hide()
            self.go(-1, record=False)
            self.refresh_status()

        # ------------------------------------------------ XP-s keret: menü, eszköztár, navigáció
        def xp_toolbar(self):
            wrap = Gtk.Box(orientation=V)
            bar = Gtk.Box(spacing=2)
            bar.get_style_context().add_class("xp-toolbar")

            def tb(kind, text, cb):
                b = Gtk.Button()
                b.set_relief(Gtk.ReliefStyle.NONE)
                b.get_style_context().add_class("xp-tool")
                box = Gtk.Box(spacing=5)
                box.pack_start(xp_image(kind, 24), False, False, 0)
                if text:
                    box.pack_start(Gtk.Label(label=text), False, False, 0)
                b.add(box)
                b.connect("clicked", cb)
                bar.pack_start(b, False, False, 0)
                return b
            self.b_back = tb("back", "Vissza", lambda *_: self.nav_step(-1))
            self.b_fwd = tb("fwd", "", lambda *_: self.nav_step(1))
            self.b_up = tb("up", "Fel", lambda *_: self.go(-1))
            wrap.pack_start(bar, False, False, 0)
            return wrap

        def home_view(self):
            sw = Gtk.ScrolledWindow()
            sw.get_style_context().add_class("xp-home")
            fb = Gtk.FlowBox()
            fb.set_valign(Gtk.Align.START)
            fb.set_homogeneous(True)
            fb.set_min_children_per_line(2)
            fb.set_max_children_per_line(6)
            fb.set_row_spacing(6)
            fb.set_column_spacing(6)
            fb.set_border_width(14)
            fb.set_selection_mode(Gtk.SelectionMode.SINGLE)
            fb.set_activate_on_single_click(not XP_DUPLA_KATTINTAS)
            for title, _b, kind, desc in self.pages_meta:
                it = Gtk.Box(orientation=V, spacing=4)
                it.set_border_width(8)
                it.pack_start(xp_image(kind, 48), False, False, 0)
                l = Gtk.Label(label=title)
                l.set_justify(Gtk.Justification.CENTER)
                l.set_line_wrap(True)
                l.set_max_width_chars(14)
                it.pack_start(l, False, False, 0)
                it.set_tooltip_text(desc)
                fb.add(it)
            fb.connect("child-activated", lambda _fb, ch: self.open_item(ch.get_index()))
            sw.add(fb)
            return sw

        def open_item(self, idx):
            ready, action = self.launchers.get(self.pages_meta[idx][0], (None, None))
            if action and ready():
                action()
            else:
                self.go(idx)

        def go(self, idx, record=True):
            if record and idx != self.nav_hist[self.nav_pos]:
                del self.nav_hist[self.nav_pos + 1:]
                self.nav_hist.append(idx)
                self.nav_pos += 1
            if idx < 0:
                self.stack.set_visible_child_name("home")
            else:
                self.stack.set_visible_child_name(self.page_names[idx])
                if idx == self.wg_idx and not self.wg_loaded and pkg_ok("wireguard-tools"):
                    self.wg_refresh()
                if idx == self.sh_idx and not self.sh_loaded and pkg_ok("samba"):
                    self.sh_refresh()
                if idx == self.pm_idx and not self.pm_loaded:
                    self.pm_on_show()
                if idx == self.us_idx and not self.us_loaded:
                    self.us_on_show()
                if idx == self.cloud_idx:
                    self.gd_refresh(info=True)
                if idx == self.pc_idx:
                    self.pc_on_show()
                if idx == self.tm_idx:
                    self.tm_on_show()
                if idx == self.upd_idx:
                    self.upd_on_show()
            self.b_back.set_sensitive(self.nav_pos > 0)
            self.b_fwd.set_sensitive(self.nav_pos < len(self.nav_hist) - 1)
            self.b_up.set_sensitive(idx >= 0)

        def nav_step(self, d):
            p = self.nav_pos + d
            if 0 <= p < len(self.nav_hist):
                self.nav_pos = p
                self.go(self.nav_hist[p], record=False)

        # ---------------------------------------------------------- segédek
        def mk_page(self, title, sub=""):
            root = Gtk.Box(orientation=V)
            hd = Gtk.Box(spacing=12)
            hd.get_style_context().add_class("xp-pagehead")
            kind = getattr(self, "_build_kind", None)
            if kind:
                hd.pack_start(xp_image(kind, 40), False, False, 0)
            tx = Gtk.Box(orientation=V, spacing=2)
            t = Gtk.Label(label=title, xalign=0)
            t.get_style_context().add_class("xp-pagetitle")
            tx.pack_start(t, False, False, 0)
            if sub:
                tx.pack_start(self.lab(sub), False, False, 0)
            hd.pack_start(tx, True, True, 0)
            root.pack_start(hd, False, False, 0)
            box = Gtk.Box(orientation=V, spacing=8)
            box.set_border_width(18)
            root.pack_start(box, True, True, 0)
            box.xp_root = root
            return box

        def lab(self, text):
            l = Gtk.Label(label=text, xalign=0)
            l.set_line_wrap(True)
            return l

        def head(self, box, text):
            l = Gtk.Label(xalign=0)
            l.set_markup(f"<b>{text}</b>")
            l.get_style_context().add_class("xp-head")
            l.set_margin_top(10)
            box.pack_start(l, False, False, 2)

        def btn(self, text, cb):
            b = Gtk.Button(label=text)
            b.connect("clicked", cb)
            return b

        def say(self, rc, msg):
            self.status.set_text(("✔ " if rc == 0 else "✖ ") + msg)

        def log(self, msg):
            buf = self.logview.get_buffer()
            buf.insert(buf.get_end_iter(), msg + "\n")
            mark = buf.create_mark(None, buf.get_end_iter(), False)
            self.logview.scroll_mark_onscreen(mark)
            if self.busy and msg.strip():
                self.status.set_text(msg.strip()[:160])
            return False

        def confirm(self, text):
            d, area = self.xp_dialog("Megerősítés", "question", "", "OK")
            l = Gtk.Label(label=text, xalign=0)
            l.set_line_wrap(True)
            l.set_max_width_chars(52)
            for m in ("top", "bottom", "start", "end"):
                getattr(l, f"set_margin_{m}")(18)
            area.pack_start(l, True, True, 0)
            d.show_all()
            ok = d.run() == Gtk.ResponseType.OK
            d.destroy()
            return ok

        def run_task(self, steps, cb=None):
            if self.busy:
                return False
            self.busy = True
            self.stack.set_sensitive(False)
            self.progress.show()
            self.status.set_text("Folyamatban… (hitelesítést kérhet)")
            GLib.timeout_add(120, self.pulse)

            def worker():
                rc, msg, data = 0, "", None
                for op, params in steps:
                    fresh = op in FRESH_AUTH_OPS and not self.helper_injected
                    h = Helper() if fresh else (self.hv if (self.hv and op in VPN_OPS) else self.h)
                    try:
                        rc, msg = h.call(dict(params, op=op), on_log=lambda m: GLib.idle_add(self.log, m))
                        data = h.data
                    finally:
                        if fresh:
                            h.close()
                    if rc != 0:
                        break
                GLib.idle_add(self.task_done, rc, msg, cb, data)
            threading.Thread(target=worker, daemon=True).start()
            return True

        def pulse(self):
            if self.busy:
                self.progress.pulse()
            return self.busy

        def task_done(self, rc, msg, cb=None, data=None):
            self.busy = False
            self.progress.hide()
            self.stack.set_sensitive(True)
            self.log(("OK: " if rc == 0 else "HIBA: ") + msg)
            if rc != 0:
                self.expander.set_expanded(True)
            self.say(rc, msg)
            if cb:
                cb(rc, msg, data)
            self.refresh_status()
            return False

        def run_terminal(self, title, path):
            if not os.path.exists(path):
                self.say(1, f"Hiányzik a script: {path}")
                return
            # A pkexec közvetlenül a scriptet indítva Permission denied hibát
            # adhat, ha azon nincs végrehajtási bit. A bash-t indítjuk rootként,
            # a scriptet pedig argumentumként adjuk át.
            cmd = (f'pkexec /bin/bash -- {shlex.quote(path)}; rc=$?; echo; '
                   f'echo "[Kilépési kód: $rc]"; '
                   'read -rp "Nyomj Entert a bezáráshoz… " _')
            for term, build in TERMINALS:
                if shutil.which(term):
                    subprocess.Popen(build(title, cmd), start_new_session=True)
                    self.say(0, f"Terminál megnyitva: {title} (a jelszót ott kéri a rendszer).")
                    return
            self.say(1, "Nem találok terminál-emulátort (xfce4-terminal, xterm…).")

        def pkg_row(self, box, title, desc, pkg, inst_steps, rm_steps):
            row = Gtk.Box(spacing=10)
            left = Gtk.Box(orientation=V, spacing=2)
            t = Gtk.Label(xalign=0)
            t.set_markup(f"<b>{title}</b>")
            st = Gtk.Label(xalign=0)
            for w in (t, self.lab(desc), st):
                left.pack_start(w, False, False, 0)
            bi = self.btn("Telepítés", lambda *_: self.run_task(inst_steps))
            br = self.btn("Eltávolítás",
                          lambda *_: self.confirm(f"Eltávolítod: {title}?") and self.run_task(rm_steps))
            row.pack_start(left, True, True, 0)
            row.pack_start(bi, False, False, 0)
            row.pack_start(br, False, False, 0)
            box.pack_start(row, False, False, 6)
            box.pack_start(Gtk.Separator(), False, False, 4)
            self.pkgrows.append((st, pkg, bi, br))

        def script_row(self, box, title, desc, key, button, confirm_text=None):
            path = SCRIPTS[key]
            row = Gtk.Box(spacing=10)
            left = Gtk.Box(orientation=V, spacing=2)
            t = Gtk.Label(xalign=0)
            t.set_markup(f"<b>{title}</b>")
            left.pack_start(t, False, False, 0)
            left.pack_start(self.lab(desc), False, False, 0)
            exists = os.path.exists(path)
            left.pack_start(self.lab(path if exists else f"Hiányzik: {path}"), False, False, 0)

            def go(*_):
                if confirm_text is None or self.confirm(confirm_text):
                    self.run_terminal(title, path)
            b = self.btn(button, go)
            b.set_sensitive(exists)
            row.pack_start(left, True, True, 0)
            row.pack_start(b, False, False, 0)
            box.pack_start(row, False, False, 6)
            box.pack_start(Gtk.Separator(), False, False, 4)

        def stub_row(self, box, title, desc):
            row = Gtk.Box(spacing=10)
            left = Gtk.Box(orientation=V, spacing=2)
            t = Gtk.Label(xalign=0)
            t.set_markup(f"<b>{title}</b>")
            left.pack_start(t, False, False, 0)
            left.pack_start(self.lab(desc), False, False, 0)
            b = Gtk.Button(label="Hamarosan")
            b.set_sensitive(False)
            row.pack_start(left, True, True, 0)
            row.pack_start(b, False, False, 0)
            box.pack_start(row, False, False, 6)
            box.pack_start(Gtk.Separator(), False, False, 4)

        def refresh_status(self):
            for st, pkg, bi, br in self.pkgrows:
                ok = pkg_ok(pkg)
                st.set_markup('<span foreground="#15803d">● telepítve</span>' if ok
                              else '<span foreground="#b45309">○ nincs telepítve</span>')
                bi.set_sensitive(not ok)
                br.set_sensitive(ok)
            if hasattr(self, "fw_btn"):
                ok = os.access(FW_BIN, os.X_OK)
                self.fw_btn.set_sensitive(ok)
                self.fw_hint.set_text("A tűzfalprogram telepítve van, a gombbal megnyithatod." if ok else
                                      f"⚠ A tűzfalprogram nincs telepítve ({os.path.basename(FW_BIN)}). Telepítéséhez "
                                      f"indítsd el egyszer a(z) {os.path.basename(FW_BIN)}.py fájlt: "
                                      "első indításkor beépül a rendszerbe.")
            if hasattr(self, "up_inst"):
                self.up_show_installed()
            if hasattr(self, "pc_st_time"):
                self.pc_refresh_labels()
            if hasattr(self, "tm_st_cron"):
                self.tm_refresh_labels()
            if hasattr(self, "gd_b_connect"):
                self.gd_refresh()
            if hasattr(self, "cr_store"):
                self.cr_reload()
                self.ag_sens()
                self.cr_hint.set_text("⚠ A tcplay nincs telepítve (a titkosított kötetekhez): telepítsd a fenti gombbal." if not self.cr_have() else
                                      "A tcplay TrueCrypt-kompatibilis köteteket kezel; az újabb VeraCrypt-kötetek nem "
                                      "biztos, hogy támogatottak. A jelszót csak a művelet idejére kapja meg a program.")
            if hasattr(self, "sv_btn"):
                t, legacy, run = sv_tool(), sv_legacy(), sv_running()
                self.sv_btn.set_sensitive(bool(t))
                self.sv_inst.set_sensitive(not t)
                self.sv_fix.set_sensitive(bool(legacy) and bool(t))
                self.sv_lbl.set_text(("● Fut: " + ", ".join(run) + ".") if run else
                                     "○ A képernyővédő szolgáltatás most nem fut (telepítés után a következő "
                                     "bejelentkezéskor indul el).")
                if legacy and t:
                    warn = (f"⚠ A(z) {', '.join(legacy)} az {t[1]} mellett ütközhet (dupla zárolás, hibásan működő "
                            "időzítés). Javasolt eltávolítani: a „Felesleges zárolók eltávolítása” gomb ezt elvégzi.")
                elif legacy:
                    warn = ("⚠ Az xscreensaver nincs telepítve, de van másik zároló (" + ", ".join(legacy) + "): a "
                            "„Zárolás javítása” gomb telepíti az xscreensavert, a többit eltávolítja.")
                else:
                    warn = ""
                self.sv_warn.set_text("\n".join(x for x in (warn, lock_status()) if x))
                self.sv_hint.set_text(f"A megnyitandó program: {t[0]}." if t else
                                      "⚠ Nincs használható képernyővédő-beállító program telepítve: telepítsd az "
                                      "alábbi gombbal.")
            if hasattr(self, "kj_btn"):
                tool = kj_tool()
                self.kj_btn.set_sensitive(bool(tool))
                self.kj_inst.set_sensitive(not tool)
                self.kj_hint.set_text(f"A megnyitandó program: {tool}." if tool else
                                      "⚠ Nincs kijelzőbeállító program telepítve: telepítsd az alábbi gombbal.")
            if hasattr(self, "pr_btn"):
                ok = pkg_ok("system-config-printer")
                self.pr_btn.set_sensitive(ok)
                if not ok:
                    hint = "⚠ A nyomtatókezelő nincs telepítve: előbb telepítsd fent."
                elif svc_active("cups"):
                    hint = "● A CUPS nyomtatószolgáltatás fut."
                else:
                    hint = ("○ A CUPS nyomtatószolgáltatás nem fut, ezért a nyomtatók nem érhetők el "
                            "(indítás: sudo systemctl enable --now cups).")
                self.pr_hint.set_text(hint)
            if hasattr(self, "chrony_lbl"):
                self.chrony_lbl.set_text(self.chrony_state())
            if hasattr(self, "ad_state"):
                self.ad_refresh()
            if hasattr(self, "wg_ctrls"):
                ok = pkg_ok("wireguard-tools")
                for w in self.wg_ctrls:
                    w.set_sensitive(ok)
                if not ok:
                    hint = "⚠ A WireGuard eszközök nincsenek telepítve: előbb telepítsd őket fent."
                elif self.hv:
                    hint = (f"✔ A(z) {VPN_GROUP} csoport tagja vagy: a VPN jelszó nélkül kapcsolható. "
                            "Profil létrehozásához, szerkesztéséhez és törléséhez rendszergazdai jelszó kell.")
                else:
                    hint = (f"A VPN kapcsolásához jelszó kell. Az első profil létrehozásakor a program felveszi "
                            f"a felhasználót a(z) {VPN_GROUP} csoportba, utána jelszó nélkül kapcsolható. "
                            f"Más felhasználó: {APP_NAME} --vpn-user FELHASZNÁLÓ")
                self.wg_hint.set_text(hint)
                if ok and not self.wg_loaded and self.stack.get_visible_child_name() == self.page_names[self.wg_idx]:
                    self.wg_refresh()
            if hasattr(self, "sh_ctrls"):
                ok = pkg_ok("samba")
                for w in self.sh_ctrls:
                    w.set_sensitive(ok)
                if not ok:
                    hint = "⚠ A Samba nincs telepítve: előbb telepítsd fent."
                elif svc_active("smbd"):
                    hint = ("● A Samba fut. Ha a gépen tűzfal is van, a 445/tcp portot (és a névkereséshez a "
                            "139/tcp, 137–138/udp portot) engedélyezni kell. "
                            "Megosztás létrehozásához, módosításához és törléséhez rendszergazdai jelszó kell.")
                else:
                    hint = "○ A Samba szolgáltatás nem fut: próbáld a „Samba újraindítása” gombot."
                self.sh_hint.set_text(hint)
                if ok and not self.sh_loaded and self.stack.get_visible_child_name() == self.page_names[self.sh_idx]:
                    self.sh_refresh()

        # ------------------------------------------------ Csomagkezelő (apt + Flatpak)
        def pm_badge(self, src, remote=""):
            from xml.sax.saxutils import escape
            if src == "apt":
                return f'<span background="{PM_APT_COLOR}" foreground="#FFFFFF"><b> apt </b></span>'
            tail = f" · {escape(remote)}" if remote else ""
            return f'<span background="{PM_FP_COLOR}" foreground="#FFFFFF"><b> Flatpak{tail} </b></span>'

        def pm_src_text(self, src, remote=""):
            return "apt – Debian csomagtár" if src == "apt" else f"Flatpak – {remote or 'flathub'} tároló"

        def page_pkg(self):
            b = self.mk_page("Csomagkezelő",
                             "Programok keresése, telepítése és eltávolítása az apt (Debian-tárolók) és a Flatpak "
                             "(Flathub) közös felületén, rendszerfrissítés és takarítás.")
            legend = Gtk.Label(xalign=0)
            legend.set_use_markup(True)
            legend.set_markup(f'Forrás jelölése:  {self.pm_badge("apt")} Debian csomagtár     '
                              f'{self.pm_badge("flatpak", "flathub")} Flatpak-tároló (általában Flathub)')
            b.pack_start(legend, False, False, 0)
            nb = Gtk.Notebook()
            nb.append_page(self.pm_tab_search(), Gtk.Label(label="Keresés és telepítés"))
            nb.append_page(self.pm_tab_updates(), Gtk.Label(label="Frissítések"))
            nb.append_page(self.pm_tab_clean(), Gtk.Label(label="Karbantartás"))
            b.pack_start(nb, True, True, 0)
            return b

        def pm_list_view(self, store, columns):
            from gi.repository import Pango
            tv = Gtk.TreeView(model=store)
            for title, idx, markup, expand, sortcol in columns:
                r = Gtk.CellRendererText()
                if expand:
                    r.set_property("ellipsize", Pango.EllipsizeMode.END)
                col = Gtk.TreeViewColumn(title, r, **({"markup": idx} if markup else {"text": idx}))
                col.set_resizable(True)
                col.set_expand(expand)
                if sortcol is not None:
                    col.set_sort_column_id(sortcol)
                tv.append_column(col)
            sw = Gtk.ScrolledWindow()
            sw.get_style_context().add_class("xp-list")
            sw.set_min_content_height(300)
            sw.add(tv)
            return tv, sw

        def pm_tab_search(self):
            v = Gtk.Box(orientation=V, spacing=8)
            v.set_border_width(10)
            row = Gtk.Box(spacing=6)
            self.pm_entry = Gtk.Entry()
            self.pm_entry.set_placeholder_text("Program neve vagy leírása…")
            self.pm_entry.connect("activate", self.pm_do_search)
            self.pm_src = Gtk.ComboBoxText()
            for t in ("Minden forrás", "Csak apt", "Csak Flatpak"):
                self.pm_src.append_text(t)
            self.pm_src.set_active(0)
            self.pm_sbtn = self.btn("Keresés", self.pm_do_search)
            row.pack_start(self.pm_entry, True, True, 0)
            row.pack_start(self.pm_src, False, False, 0)
            row.pack_start(self.pm_sbtn, False, False, 0)
            v.pack_start(row, False, False, 0)
            opts = Gtk.Box(spacing=16)
            self.pm_chk_inst = Gtk.CheckButton(label="Csak a telepítettek")
            self.pm_chk_lib = Gtk.CheckButton(label="Könyvtárak és fejlesztői csomagok elrejtése")
            self.pm_chk_lib.set_active(True)
            opts.pack_start(self.pm_chk_inst, False, False, 0)
            opts.pack_start(self.pm_chk_lib, False, False, 0)
            v.pack_start(opts, False, False, 0)
            self.pm_fp_hint = self.lab("")
            self.pm_fp_btn = self.btn("Flatpak beállítása", self.pm_fp_setup)
            for w in (self.pm_fp_hint, self.pm_fp_btn):
                w.set_no_show_all(True)
                w.hide()
                v.pack_start(w, False, False, 0)
            self.pm_store = Gtk.ListStore(str, str, str, str, str, str, str, bool)
            self.pm_tv, sw = self.pm_list_view(self.pm_store, [
                ("Forrás", 1, True, False, 0), ("Név", 2, False, False, 2),
                ("Leírás", 3, False, True, None), ("Állapot", 4, False, False, 4)])
            self.pm_tv.get_selection().connect("changed", self.pm_on_sel)
            self.pm_tv.connect("row-activated", lambda *_: self.pm_primary())
            v.pack_start(sw, True, True, 0)
            self.pm_msg = self.lab("")
            v.pack_start(self.pm_msg, False, False, 0)
            self.pm_info = Gtk.Label(xalign=0)
            self.pm_info.set_use_markup(True)
            self.pm_info.set_line_wrap(True)
            self.pm_info.set_selectable(True)
            v.pack_start(self.pm_info, False, False, 0)
            bar = Gtk.Box(spacing=8)
            self.pm_b_inst = self.btn("Telepítés", self.pm_install)
            self.pm_b_rm = self.btn("Eltávolítás", self.pm_remove)
            for w in (self.pm_b_inst, self.pm_b_rm):
                w.set_sensitive(False)
                bar.pack_start(w, False, False, 0)
            v.pack_start(bar, False, False, 0)
            return v

        def pm_selected(self):
            model, it = self.pm_tv.get_selection().get_selected()
            return model[it] if it else None

        def pm_on_sel(self, *_):
            from xml.sax.saxutils import escape
            row = self.pm_selected()
            if not row:
                self.pm_info.set_text("")
                self.pm_b_inst.set_label("Telepítés")
                self.pm_b_rm.set_label("Eltávolítás")
                self.pm_b_inst.set_sensitive(False)
                self.pm_b_rm.set_sensitive(False)
                return
            src, badge, name, desc, state, pid, remote, inst = row[0], row[1], row[2], row[3], row[4], row[5], row[6], row[7]
            tag = "apt" if src == "apt" else "Flatpak"
            self.pm_info.set_markup(f"<b>{escape(name)}</b>  {badge}\nForrás: <b>{escape(self.pm_src_text(src, remote))}</b>"
                                    + (f"   ·   azonosító: {escape(pid)}" if src != "apt" else ""))
            self.pm_b_inst.set_label(f"Telepítés ({tag})")
            self.pm_b_rm.set_label(f"Eltávolítás ({tag})")
            self.pm_b_inst.set_sensitive(not inst)
            self.pm_b_rm.set_sensitive(bool(inst))

        def pm_primary(self):
            row = self.pm_selected()
            if row:
                (self.pm_remove if row[7] else self.pm_install)()

        def pm_row(self, src, name, desc, pid, remote, inst):
            return [src, self.pm_badge(src, remote), name, desc, "✔ telepítve" if inst else "",
                    pid, remote, bool(inst)]

        def pm_do_search(self, *_):
            term = self.pm_entry.get_text().strip()
            only = self.pm_chk_inst.get_active()
            hide = self.pm_chk_lib.get_active()
            sel = self.pm_src.get_active()
            if not term and not only:
                self.pm_msg.set_text("Írd be a keresett program nevét vagy egy szót a leírásából.")
                return
            self.pm_seq += 1
            seq = self.pm_seq
            self.pm_sbtn.set_sensitive(False)
            self.pm_msg.set_text("Keresés…")
            fp_ok = pm_has_flatpak()

            def worker():
                rows, notes = [], []
                try:
                    words = [w.lower() for w in pm_terms(term)]
                    if sel in (0, 1):
                        inst = pm_apt_installed()
                        if only:
                            manual = pm_apt_manual() if not words else None
                            for n, (ver, summ) in inst.items():
                                if manual is not None and n not in manual:
                                    continue
                                if all(w in (n + " " + summ).lower() for w in words):
                                    if not (hide and PM_HIDE_RE.search(n)):
                                        rows.append(self.pm_row("apt", n, summ, n, "", True))
                        else:
                            for n, d in pm_apt_search(term):
                                if not (hide and PM_HIDE_RE.search(n)):
                                    rows.append(self.pm_row("apt", n, d, n, "", n in inst))
                    if sel in (0, 2):
                        if not fp_ok:
                            if sel == 2:
                                notes.append("A Flatpak nincs telepítve.")
                        else:
                            fi = pm_fp_installed()
                            if only:
                                for pid, (n, ver, orig) in fi.items():
                                    if all(w in (pid + " " + n).lower() for w in words):
                                        rows.append(self.pm_row("flatpak", n, f"{ver}  —  {pid}".strip(" —"),
                                                                pid, orig or "flathub", True))
                            else:
                                for pid, n, d, rem in pm_fp_search(term):
                                    rows.append(self.pm_row("flatpak", n, f"{d}  —  {pid}", pid,
                                                            (rem.split(",")[0].strip() if rem else "flathub"),
                                                            pid in fi))
                    rows.sort(key=lambda r: (pm_score(r[2], term), r[2].lower(), r[0]))
                    if len(rows) > 500:
                        rows = rows[:500]
                        notes.append("Csak az első 500 találat látszik, szűkítsd a keresést.")
                    na = sum(1 for r in rows if r[0] == "apt")
                    msg = f"{len(rows)} találat (apt: {na}, Flatpak: {len(rows) - na})."
                    if not rows:
                        msg = "Nincs találat."
                    msg = " ".join([msg] + notes)
                except Exception as e:  # noqa: BLE001
                    rows, msg = [], f"Hiba a keresés közben: {e}"
                GLib.idle_add(self.pm_show_results, seq, rows, msg)
            threading.Thread(target=worker, daemon=True).start()

        def pm_show_results(self, seq, rows, msg):
            if seq != self.pm_seq:
                return False
            self.pm_sbtn.set_sensitive(True)
            self.pm_store.clear()
            for r in rows:
                self.pm_store.append(r)
            self.pm_msg.set_text(msg)
            self.pm_on_sel()
            return False

        def pm_refresh_states(self):
            def worker():
                ai, fi = pm_apt_installed(), pm_fp_installed()
                GLib.idle_add(self.pm_apply_states, set(ai), set(fi))
            threading.Thread(target=worker, daemon=True).start()

        def pm_apply_states(self, ai, fi):
            for row in self.pm_store:
                inst = (row[5] in ai) if row[0] == "apt" else (row[5] in fi)
                row[7] = inst
                row[4] = "✔ telepítve" if inst else ""
            self.pm_on_sel()
            return False

        def pm_install(self, *_):
            row = self.pm_selected()
            if not row or row[7]:
                return
            src, name, pid, remote = row[0], row[2], row[5], row[6]
            if src == "apt":
                rc, pk = pm_apt_sim("install", pid)
                extra = [p for p in pk if p != pid]
                text = f"Telepítés\n\nProgram: {name}\nForrás: {self.pm_src_text('apt')}"
                if extra:
                    text += (f"\n\nA függőségek miatt további {len(extra)} csomag települ: "
                             + ", ".join(extra[:8]) + (" …" if len(extra) > 8 else ""))
                if rc != 0:
                    text += "\n\n⚠ Az előzetes ellenőrzés hibát jelzett, a telepítés valószínűleg nem sikerül."
                params = {"source": "apt", "id": pid}
            else:
                text = (f"Telepítés\n\nProgram: {name} ({pid})\nForrás: {self.pm_src_text('flatpak', remote)}\n\n"
                        "A Flatpak programok saját futtatókörnyezetet is letölthetnek (akár több száz MB).")
                params = {"source": "flatpak", "id": pid, "remote": remote or "flathub"}
            if self.confirm(text):
                self.run_task([("pm_install", params)], cb=lambda *_: self.pm_refresh_states())

        def pm_remove(self, *_):
            row = self.pm_selected()
            if not row or not row[7]:
                return
            src, name, pid, remote = row[0], row[2], row[5], row[6]
            text = f"Eltávolítás\n\nProgram: {name}\nForrás: {self.pm_src_text(src, remote)}"
            if src == "apt":
                rc, pk = pm_apt_sim("remove", pid)
                extra = [p for p in pk if p != pid]
                if extra:
                    text += (f"\n\nVele együtt további {len(extra)} csomag is eltávolításra kerül: "
                             + ", ".join(extra[:10]) + (" …" if len(extra) > 10 else ""))
                    if len(extra) >= 10:
                        text += "\n\n⚠ Ez sok csomag: ellenőrizd a listát, mielőtt folytatod!"
                params = {"source": "apt", "id": pid}
            else:
                params = {"source": "flatpak", "id": pid}
            if self.confirm(text):
                self.run_task([("pm_remove", params)], cb=lambda *_: self.pm_refresh_states())

        # --- Flatpak állapot és beállítás
        def pm_check_flatpak(self):
            def worker():
                have_fp = pm_has_flatpak()
                remotes = []
                if have_fp:
                    rc, out = pm_run(["flatpak", "remotes", "--system", "--columns=name"])
                    remotes = [x.strip() for x in out.splitlines() if x.strip()]
                GLib.idle_add(self.pm_fp_show, have_fp, remotes)
            threading.Thread(target=worker, daemon=True).start()

        def pm_fp_show(self, have_fp, remotes):
            if not have_fp:
                self.pm_fp_hint.set_text("⚠ A Flatpak nincs telepítve, ezért most csak az apt-programok között lehet keresni.")
                self.pm_fp_btn.set_label("Flatpak telepítése és a Flathub hozzáadása")
            elif not remotes:
                self.pm_fp_hint.set_text("⚠ Nincs beállított Flatpak-tároló, ezért a Flatpak-programok keresése nem ad találatot.")
                self.pm_fp_btn.set_label("Flathub tároló hozzáadása")
            else:
                self.pm_fp_hint.hide()
                self.pm_fp_btn.hide()
                return False
            self.pm_fp_hint.show()
            self.pm_fp_btn.show()
            return False

        def pm_fp_setup(self, *_):
            if self.confirm("Beállítom a Flatpak-ot: szükség esetén telepítem (apt-get install flatpak), "
                            "és hozzáadom a Flathub tárolót?"):
                self.run_task([("pm_flatpak_setup", {})], cb=lambda *_: self.pm_check_flatpak())

        # --- frissítések
        def pm_tab_updates(self):
            v = Gtk.Box(orientation=V, spacing=8)
            v.set_border_width(10)
            self.pm_ulbl = self.lab("")
            v.pack_start(self.pm_ulbl, False, False, 0)
            bar = Gtk.Box(spacing=8)
            bar.pack_start(self.btn("Frissítések keresése", self.pm_check_updates), False, False, 0)
            bar.pack_start(self.btn("Összes frissítése", self.pm_upgrade_all), False, False, 0)
            v.pack_start(bar, False, False, 0)
            self.pm_ustore = Gtk.ListStore(str, str, str, str)
            tv, sw = self.pm_list_view(self.pm_ustore, [
                ("Forrás", 0, True, False, None), ("Program", 1, False, True, 1),
                ("Jelenlegi verzió", 2, False, False, None), ("Új verzió", 3, False, False, None)])
            v.pack_start(sw, True, True, 0)
            self.pm_reboot = self.lab("")
            v.pack_start(self.pm_reboot, False, False, 0)
            return v

        def pm_load_updates(self):
            self.pm_ulbl.set_text("Frissítések keresése…")

            def worker():
                try:
                    a, f = pm_apt_upgradable(), pm_fp_updates()
                except Exception:  # noqa: BLE001
                    a, f = [], []
                GLib.idle_add(self.pm_show_updates, a, f)
            threading.Thread(target=worker, daemon=True).start()

        def pm_show_updates(self, apt_up, fp_up):
            self.pm_ustore.clear()
            for n, old, new in apt_up:
                self.pm_ustore.append([self.pm_badge("apt"), n, old, new])
            for pid, n, ver in fp_up:
                self.pm_ustore.append([self.pm_badge("flatpak", "flathub"), n, "", ver])
            tot = len(apt_up) + len(fp_up)
            if tot:
                self.pm_ulbl.set_text(f"{tot} frissítés érhető el (apt: {len(apt_up)}, Flatpak: {len(fp_up)}).")
            else:
                self.pm_ulbl.set_text("Nincs elérhető frissítés. (A lista a legutóbbi csomaglista-frissítés "
                                      "állapotát mutatja: a „Frissítések keresése” gomb újratölti.)")
            self.pm_reboot.set_text("⚠ A rendszer újraindítást kér a frissítések érvényesítéséhez."
                                    if os.path.exists("/run/reboot-required") else "")
            return False

        def pm_check_updates(self, *_):
            self.run_task([("pm_refresh", {})], cb=lambda *_: self.pm_load_updates())

        def pm_upgrade_all(self, *_):
            if self.confirm("Frissítsem a teljes rendszert?\n\nAz apt-csomagok (apt-get full-upgrade) és a "
                            "Flatpak-programok is frissülnek. Ez eltarthat egy ideig."):
                self.run_task([("pm_upgrade", {})],
                              cb=lambda *_: (self.pm_load_updates(), self.pm_refresh_states()))

        # --- karbantartás
        def pm_tab_clean(self):
            v = Gtk.Box(orientation=V, spacing=8)
            v.set_border_width(10)
            self.head(v, "Felesleges csomagok")
            v.pack_start(self.lab("Az apt-get autoremove törli azokat a csomagokat, amelyeket korábban "
                                  "függőségként telepített a rendszer, de már semmi sem igényli őket. "
                                  "A Flatpak nem használt futtatókörnyezeteit is eltávolítja."), False, False, 0)
            v.pack_start(self.btn("Felesleges csomagok eltávolítása", self.pm_do_autoremove), False, False, 0)
            self.head(v, "Letöltött csomagfájlok")
            self.pm_cache_lbl = self.lab("")
            v.pack_start(self.pm_cache_lbl, False, False, 0)
            v.pack_start(self.lab("Az apt-get clean törli a letöltött .deb fájlokat; a telepített programokat "
                                  "nem érinti."), False, False, 0)
            v.pack_start(self.btn("Letöltött csomagfájlok törlése", self.pm_do_clean), False, False, 0)
            self.head(v, "Teljes takarítás")
            v.pack_start(self.btn("Mindkettő egyszerre", self.pm_do_both), False, False, 0)
            return v

        def pm_update_cache_lbl(self, *_):
            self.pm_cache_lbl.set_text(f"A gyorsítótár jelenlegi mérete: {pm_hsize(pm_cache_size())}")

        def pm_do_autoremove(self, *_):
            self.pm_cleanup("autoremove")

        def pm_do_clean(self, *_):
            self.pm_cleanup("clean")

        def pm_do_both(self, *_):
            self.pm_cleanup("both")

        def pm_cleanup(self, what):
            text = ""
            if what in ("autoremove", "both"):
                rc, pk = pm_apt_sim("autoremove")
                if pk:
                    text += (f"Az apt-get autoremove a következő {len(pk)} csomagot törli: "
                             + ", ".join(pk[:15]) + (" …" if len(pk) > 15 else "") + "\n\n")
                else:
                    text += "Nincs felesleges apt-csomag.\n\n"
                text += "A Flatpak nem használt futtatókörnyezetei is törlődnek.\n\n"
            if what in ("clean", "both"):
                text += f"A letöltött csomagfájlok törlődnek ({pm_hsize(pm_cache_size())}).\n\n"
            if self.confirm(text + "Folytatod?"):
                self.run_task([("pm_cleanup", {"what": what})], cb=lambda *_: self.pm_update_cache_lbl())

        def pm_on_show(self):
            self.pm_loaded = True
            self.pm_check_flatpak()
            self.pm_load_updates()
            self.pm_update_cache_lbl()

        # ------------------------------------------------ XP-s párbeszédablakok
        def xp_banner(self, kind, title, sub=""):
            hd = Gtk.Box(spacing=12)
            hd.get_style_context().add_class("xp-pagehead")
            hd.pack_start(xp_image(kind, 40), False, False, 0)
            tx = Gtk.Box(orientation=V, spacing=2)
            t = Gtk.Label(label=title, xalign=0)
            t.set_line_wrap(True)
            t.get_style_context().add_class("xp-pagetitle")
            tx.pack_start(t, False, False, 0)
            if sub:
                s = Gtk.Label(label=sub, xalign=0)
                s.set_line_wrap(True)
                tx.pack_start(s, False, False, 0)
            hd.pack_start(tx, True, True, 0)
            return hd

        def xp_dialog(self, title, kind, sub, ok_label):
            d = Gtk.Dialog(title=title, transient_for=self, modal=True)
            d.get_style_context().add_class("xp")
            d.add_buttons("Mégse", Gtk.ResponseType.CANCEL, ok_label, Gtk.ResponseType.OK)
            d.set_default_response(Gtk.ResponseType.OK)
            d.get_action_area().set_border_width(8)
            area = d.get_content_area()
            area.set_spacing(0)
            area.pack_start(self.xp_banner(kind, title, sub), False, False, 0)
            return d, area

        # ------------------------------------------------ Felhasználók
        US_GROUP_INFO = {
            "sudo": "rendszergazdai jog (sudo)", "adm": "rendszernaplók olvasása", "audio": "hangeszközök",
            "video": "kamera, videó, grafika", "cdrom": "CD/DVD-meghajtó", "plugdev": "cserélhető eszközök",
            "netdev": "hálózati beállítások", "users": "általános felhasználói csoport", "dialout": "soros portok",
            "lpadmin": "nyomtatók kezelése", "scanner": "lapolvasók", "sambashare": "Samba-megosztások létrehozása",
            "vpn": "VPN jelszó nélküli kapcsolása", "docker": "Docker (gyakorlatilag rendszergazdai jog!)",
            "libvirt": "virtualizáció", "kvm": "virtualizáció", "bluetooth": "Bluetooth", "wireshark": "hálózatfigyelés",
            "systemd-journal": "rendszernapló (journal)", "input": "beviteli eszközök", "render": "grafikus gyorsítás",
            "floppy": "hajlékonylemez-meghajtó", "fuse": "FUSE-fájlrendszerek", "staff": "helyi programtelepítés"}
        US_DEFAULT_GROUPS = ("audio", "video", "cdrom", "plugdev", "netdev")

        def page_users(self):
            b = self.mk_page("Felhasználók",
                             "A helyi felhasználói fiókok kezelése: hozzáadás, eltávolítás, csoporttagságok (jogok) "
                             "és tulajdonságok szerkesztése. Rendszergazdai hitelesítés után használható.")
            self.us_data = {"users": [], "groups": [], "shells": []}
            self.us_loaded = False
            ar = Gtk.Box(spacing=10)
            self.us_hint = self.lab("A felhasználók kezeléséhez rendszergazdai hitelesítés szükséges.")
            self.us_auth = self.btn("Hitelesítés és a lista betöltése", self.us_refresh)
            ar.pack_start(self.us_hint, True, True, 0)
            ar.pack_start(self.us_auth, False, False, 0)
            b.pack_start(ar, False, False, 0)
            bar = Gtk.Box(spacing=8)
            self.us_b_new = self.btn("Új felhasználó…", self.us_new)
            self.us_b_edit = self.btn("Szerkesztés…", self.us_edit)
            self.us_b_del = self.btn("Eltávolítás…", self.us_delete)
            self.us_chk_sys = Gtk.CheckButton(label="Rendszerfiókok mutatása")
            self.us_chk_sys.connect("toggled", self.us_render)
            for w in (self.us_b_new, self.us_b_edit, self.us_b_del, self.us_chk_sys):
                bar.pack_start(w, False, False, 0)
            b.pack_start(bar, False, False, 0)
            self.us_store = Gtk.ListStore(str, str, str, str, str, str)
            self.us_tv, sw = self.pm_list_view(self.us_store, [
                ("Felhasználó", 0, False, False, 0), ("Teljes név", 1, False, True, 1),
                ("UID", 2, False, False, 2), ("Csoportok", 3, False, True, 3),
                ("Parancsértelmező", 4, False, False, 4), ("Állapot", 5, True, False, None)])
            self.us_tv.get_selection().connect("changed", self.us_set_sensitivity)
            self.us_tv.connect("row-activated", lambda *_: self.us_edit())
            b.pack_start(sw, True, True, 0)
            self.us_set_sensitivity()
            return b

        def us_me(self):
            try:
                return pwd.getpwuid(os.getuid()).pw_name
            except KeyError:
                return ""

        def us_selected(self):
            model, it = self.us_tv.get_selection().get_selected()
            if not it:
                return None
            for u in self.us_data["users"]:
                if u["name"] == model[it][0]:
                    return u
            return None

        def us_regular(self, u):
            return US_UID_MIN <= u["uid"] < US_UID_MAX

        def us_set_sensitivity(self, *_):
            ok = self.us_loaded
            self.us_b_new.set_sensitive(ok)
            self.us_chk_sys.set_sensitive(ok)
            u = self.us_selected() if ok else None
            self.us_b_edit.set_sensitive(bool(u and self.us_regular(u)))
            self.us_b_del.set_sensitive(bool(u and self.us_regular(u) and u["name"] != self.us_me()))

        def us_render(self, *_):
            sel = self.us_selected()
            self.us_store.clear()
            me = self.us_me()
            show_sys = self.us_chk_sys.get_active()
            for u in sorted(self.us_data["users"], key=lambda x: x["uid"]):
                regular = self.us_regular(u)
                if not (regular or show_sys):
                    continue
                if not regular:
                    state = "rendszerfiók"
                elif u["locked"]:
                    state = '<span foreground="#b45309">zárolva</span>'
                else:
                    state = "aktív"
                if u["name"] == me:
                    state += " (te)"
                self.us_store.append([u["name"], u["full"], str(u["uid"]), ", ".join([u["group"]] + u["groups"]),
                                      u["shell"], state])
            if sel:
                for row in self.us_store:
                    if row[0] == sel["name"]:
                        self.us_tv.get_selection().select_iter(row.iter)
            self.us_set_sensitivity()

        def us_refresh(self, *_):
            self.run_task([("user_list", {})], self.us_done)

        def us_done(self, rc, msg, data):
            if rc == 0 and isinstance(data, dict):
                self.us_data = data
                self.us_loaded = True
                self.us_hint.set_text("✔ Hitelesítve. A módosításokhoz a rendszer újabb jelszót nem kér ebben a munkamenetben.")
                self.us_auth.set_label("Lista frissítése")
                self.us_render()
            elif not self.us_loaded:
                self.us_hint.set_text("⚠ A hitelesítés nem sikerült, vagy a lista nem tölthető be. Próbáld újra.")
            self.us_set_sensitivity()

        def us_form(self, user=None):
            editing = user is not None
            title = f"Felhasználó szerkesztése: {user['name']}" if editing else "Új felhasználó"
            d, area = self.xp_dialog(title, "users",
                                     "A módosítások a mentés után azonnal érvénybe lépnek." if editing
                                     else "Add meg az új fiók adatait és jogait.",
                                     "Mentés" if editing else "Létrehozás")
            d.set_default_size(580, -1)
            g = Gtk.Grid(column_spacing=10, row_spacing=8)
            g.set_border_width(16)
            area.pack_start(g, True, True, 0)

            def row(r, text, w):
                g.attach(Gtk.Label(label=text, xalign=1), 0, r, 1, 1)
                w.set_hexpand(True)
                g.attach(w, 1, r, 1, 1)
            e_name = Gtk.Entry()
            e_name.set_placeholder_text("pl. kovacs.janos (kisbetű, szám, _ és -)")
            e_full = Gtk.Entry()
            e_full.set_placeholder_text("pl. Kovács János")
            e_pw, e_pw2 = Gtk.Entry(), Gtk.Entry()
            for e in (e_pw, e_pw2):
                e.set_visibility(False)
            e_pw.set_placeholder_text("(üresen hagyva nem változik)" if editing else "legalább 6 karakter")
            shells = list(self.us_data.get("shells") or ["/bin/bash"])
            cur_shell = user["shell"] if editing else "/bin/bash"
            if cur_shell not in shells:
                shells.append(cur_shell)
            cb_shell = Gtk.ComboBoxText()
            for sh in shells:
                cb_shell.append_text(sh)
            cb_shell.set_active(shells.index(cur_shell) if cur_shell in shells else 0)
            if editing:
                e_name.set_text(user["name"])
                e_name.set_sensitive(False)
                e_full.set_text(user["full"])
            row(0, "Felhasználónév:", e_name)
            row(1, "Teljes név:", e_full)
            row(2, "Jelszó:" if not editing else "Új jelszó:", e_pw)
            row(3, "Jelszó még egyszer:", e_pw2)
            row(4, "Parancsértelmező:", cb_shell)
            chk_lock = Gtk.CheckButton(label="Fiók zárolása (nem tud belépni)")
            chk_force = Gtk.CheckButton(label="Jelszócsere kötelező a következő belépéskor")
            chk_home = Gtk.CheckButton(label="Saját mappa létrehozása")
            chk_home.set_active(True)
            opts = Gtk.Box(orientation=V, spacing=4)
            if editing:
                chk_lock.set_active(user["locked"])
                opts.pack_start(chk_lock, False, False, 0)
            else:
                opts.pack_start(chk_home, False, False, 0)
            opts.pack_start(chk_force, False, False, 0)
            g.attach(opts, 1, 5, 1, 1)
            # --- csoporttagságok (jogok)
            hl = Gtk.Label(xalign=0)
            hl.set_markup("<b>Csoporttagságok (jogok)</b>")
            hl.get_style_context().add_class("xp-head")
            hl.set_margin_top(6)
            g.attach(hl, 0, 6, 2, 1)
            groups = [x for x in self.us_data.get("groups", []) if not (editing and x["name"] == user["group"])]
            initial = set(user["groups"]) if editing else set()
            state = {x["name"]: ((x["name"] in initial) if editing else (x["name"] in self.US_DEFAULT_GROUPS))
                     for x in groups}
            gstore = Gtk.ListStore(bool, str, str)
            gtv = Gtk.TreeView(model=gstore)
            tog = Gtk.CellRendererToggle()

            def on_tog(_c, path):
                r = gstore[path]
                r[0] = not r[0]
                state[r[1]] = r[0]
            tog.connect("toggled", on_tog)
            gtv.append_column(Gtk.TreeViewColumn("", tog, active=0))
            c1 = Gtk.TreeViewColumn("Csoport", Gtk.CellRendererText(), text=1)
            c1.set_sort_column_id(1)
            gtv.append_column(c1)
            gtv.append_column(Gtk.TreeViewColumn("Mire jogosít", Gtk.CellRendererText(), text=2))
            gsw = Gtk.ScrolledWindow()
            gsw.get_style_context().add_class("xp-list")
            gsw.set_min_content_height(190)
            gsw.add(gtv)
            g.attach(gsw, 0, 7, 2, 1)
            chk_all = Gtk.CheckButton(label="Az összes csoport mutatása (a rendszercsoportokat is)")
            g.attach(chk_all, 0, 8, 2, 1)

            def fill(*_):
                gstore.clear()
                for x in sorted(groups, key=lambda y: y["name"]):
                    n = x["name"]
                    if chk_all.get_active() or x["gid"] >= US_UID_MIN or n in self.US_GROUP_INFO or state.get(n):
                        gstore.append([state[n], n, self.US_GROUP_INFO.get(n, "")])
            chk_all.connect("toggled", fill)
            fill()
            err = Gtk.Label(xalign=0)
            err.set_line_wrap(True)
            err.set_margin_start(16)
            err.set_margin_end(16)
            area.pack_start(err, False, False, 4)
            d.show_all()
            while True:
                if d.run() != Gtk.ResponseType.OK:
                    d.destroy()
                    return None
                name, p1, p2 = e_name.get_text().strip(), e_pw.get_text(), e_pw2.get_text()
                msg = ""
                if not editing and not re.match(r"^[a-z_][a-z0-9_-]{0,31}$", name):
                    msg = "Érvénytelen felhasználónév: kisbetűvel vagy _ jellel kezdődjön, csak kisbetű, szám, _ és - lehet."
                elif re.search(r"[:,]", e_full.get_text()):
                    msg = "A teljes név nem tartalmazhat kettőspontot vagy vesszőt."
                elif (not editing or p1 or p2) and p1 != p2:
                    msg = "A két jelszó nem egyezik."
                elif (not editing or p1) and not 6 <= len(p1) <= 128:
                    msg = "A jelszó legalább 6 karakter legyen."
                if msg:
                    err.set_markup(f'<span foreground="#b91c1c">⚠ {msg}</span>')
                    continue
                break
            chosen = {n for n, v in state.items() if v}
            res = {"name": name, "fullname": e_full.get_text().strip(), "shell": cb_shell.get_active_text(),
                   "password": p1, "force_change": chk_force.get_active(),
                   "add_groups": sorted(chosen - initial), "rm_groups": sorted(initial - chosen)}
            if editing:
                res["locked"] = chk_lock.get_active()
            else:
                res["create_home"] = chk_home.get_active()
            d.destroy()
            return res

        def us_new(self, *_):
            data = self.us_form()
            if data:
                self.run_task([("user_add", data)], self.us_done)

        def us_edit(self, *_):
            u = self.us_selected()
            if not u or not self.us_regular(u):
                return
            data = self.us_form(u)
            if data:
                self.run_task([("user_edit", data)], self.us_done)

        def us_delete(self, *_):
            u = self.us_selected()
            if not u or not self.us_regular(u) or u["name"] == self.us_me():
                return
            d, area = self.xp_dialog("Felhasználó eltávolítása", "users", "", "Eltávolítás")
            box = Gtk.Box(orientation=V, spacing=10)
            box.set_border_width(18)
            l = self.lab(f"Eltávolítod a(z) {u['name']} ({u['full'] or 'név nélkül'}) felhasználót?")
            chk = Gtk.CheckButton(label=f"A saját mappa ({u['home']}) és a levelek törlése is "
                                        "(nem vonható vissza)")
            box.pack_start(l, False, False, 0)
            box.pack_start(chk, False, False, 0)
            area.pack_start(box, True, True, 0)
            d.show_all()
            ok = d.run() == Gtk.ResponseType.OK
            rm = chk.get_active()
            d.destroy()
            if ok:
                self.run_task([("user_delete", {"name": u["name"], "remove_home": rm})], self.us_done)

        def us_on_show(self):
            # ha a segéd már hitelesítve fut (korábbi művelet), a lista jelszó nélkül betölthető
            p = getattr(self.h, "p", None)
            if not self.us_loaded and p is not None and p.poll() is None:
                self.us_refresh()

        # ------------------------------------------------ Nyomtatók (system-config-printer)
        def page_printers(self):
            b = self.mk_page("Nyomtatók",
                             "Nyomtatók hozzáadása, eltávolítása és beállítása a system-config-printer programmal.")
            self.pkg_row(b, "Nyomtatókezelő",
                         "A system-config-printer program és a CUPS nyomtatószolgáltatás a Debian-tárolóból.",
                         "system-config-printer",
                         [("pkg", {"action": "install", "pkgs": ["cups", "system-config-printer"]})],
                         [("pkg", {"action": "remove", "pkgs": ["system-config-printer"]})])
            self.head(b, "Nyomtatók kezelése")
            self.pr_hint = self.lab("")
            b.pack_start(self.pr_hint, False, False, 0)
            bar = Gtk.Box(spacing=8)
            self.pr_btn = self.btn("Nyomtatóbeállítások megnyitása", self.pr_open)
            bar.pack_start(self.pr_btn, False, False, 0)
            b.pack_start(bar, False, False, 0)
            return b

        def pr_open(self, *_):
            exe = shutil.which("system-config-printer")
            if not exe:
                self.say(1, "A system-config-printer nincs telepítve: előbb telepítsd.")
                return
            try:
                subprocess.Popen([exe], start_new_session=True)
            except OSError as e:
                self.say(1, f"A nyomtatókezelő nem indítható: {e}")
                return
            self.say(0, "A nyomtatókezelő megnyílt (a módosításokhoz a program maga kér jelszót).")

        # ------------------------------------------------ Kijelző (xfce4-display-settings)
        def page_display(self):
            b = self.mk_page("Kijelző",
                             "A képernyő beállítása: felbontás, képfrissítés, tájolás, több monitor elrendezése "
                             "a kijelzőkezelő programmal.")
            self.head(b, "Jelenlegi állapot")
            self.kj_lbl = self.lab("")
            b.pack_start(self.kj_lbl, False, False, 0)
            self.head(b, "Beállítás")
            self.kj_hint = self.lab("")
            b.pack_start(self.kj_hint, False, False, 0)
            bar = Gtk.Box(spacing=8)
            self.kj_btn = self.btn("Kijelzőbeállítások megnyitása", self.kj_open)
            self.kj_refresh = self.btn("Állapot frissítése", lambda *_: self.kj_update())
            self.kj_inst = self.btn("Kijelzőbeállító telepítése",
                                    lambda *_: self.run_task([("pkg", {"action": "install", "pkgs": ["xfce4-settings"]})]))
            for w in (self.kj_btn, self.kj_refresh, self.kj_inst):
                bar.pack_start(w, False, False, 0)
            b.pack_start(bar, False, False, 0)
            self.kj_update()
            return b

        def kj_update(self):
            info = kj_summary()
            if info is None:
                text = "A kijelzők adatai nem olvashatók (az xrandr hiányzik, vagy nincs grafikus munkamenet)."
            elif not info:
                text = "Nincs csatlakoztatott kijelző."
            else:
                lines = []
                for d in info:
                    st = (f"{d['mode']}" + (f", {d['rate']} Hz" if d["rate"] else "")) if d["mode"] else "kikapcsolva"
                    lines.append(f"{d['name']}{' (elsődleges)' if d['primary'] else ''}: {st}")
                text = "\n".join(lines)
            self.kj_lbl.set_text(text)

        def kj_open(self, *_):
            exe = kj_tool()
            if not exe:
                self.say(1, "Nincs kijelzőbeállító program telepítve: előbb telepítsd.")
                return
            try:
                subprocess.Popen([exe], start_new_session=True)
            except OSError as e:
                self.say(1, f"A kijelzőbeállító nem indítható: {e}")
                return
            self.say(0, "A kijelzőbeállító megnyílt. A módosítás után az „Állapot frissítése” gombbal ellenőrizheted.")

        # ------------------------------------------------ Vezérlőpult frissítése (GitHub)
        def page_update(self):
            from gi.repository import Pango
            b = self.mk_page("Vezérlőpult frissítése",
                             f"A(z) {APP_TITLE} legújabb verziójának letöltése a GitHubról és telepítése a rendszerbe.")
            self.head(b, "Telepített példány")
            self.up_inst = self.lab("")
            b.pack_start(self.up_inst, False, False, 0)
            self.head(b, "Forrás (GitHub)")
            src = Gtk.Label(label=UPDATE_URL, xalign=0)
            src.set_line_wrap(True)
            src.set_line_wrap_mode(Pango.WrapMode.CHAR)
            src.set_selectable(True)
            b.pack_start(src, False, False, 0)
            self.up_state = self.lab("")
            b.pack_start(self.up_state, False, False, 0)
            bar = Gtk.Box(spacing=8)
            self.up_b_check = self.btn("Frissítések keresése", self.up_check)
            self.up_b_go = self.btn("Frissítés és telepítés", self.up_go)
            self.up_b_rb = self.btn("Visszaállítás az előző verzióra", self.up_rollback)
            self.up_b_go.set_sensitive(False)
            for w in (self.up_b_check, self.up_b_go, self.up_b_rb):
                bar.pack_start(w, False, False, 0)
            b.pack_start(bar, False, False, 0)
            b.pack_start(self.lab("A telepítés és a visszaállítás mindig rendszergazdai hitelesítést kér. A telepítés "
                                  "előtt a program ellenőrzi, hogy a letöltött fájl érvényes, és ehhez az "
                                  "alkalmazáshoz tartozik. A korábbi verzió mentve marad."), False, False, 0)
            self.up_new = None
            self.up_show_installed()
            return b

        def up_show_installed(self):
            data = up_read_installed()
            if data is None:
                self.up_inst.set_text(f"A program nincs telepítve a rendszerbe ({INSTALL_PATH}).")
                self.up_b_rb.set_sensitive(False)
                return
            try:
                when = datetime.datetime.fromtimestamp(os.path.getmtime(INSTALL_PATH)).strftime("%Y.%m.%d. %H:%M")
            except OSError:
                when = "?"
            has_prev = os.path.exists(INSTALL_PATH + ".prev")
            self.up_inst.set_text(f"{INSTALL_PATH}\n{len(data) // 1024} kB, módosítva: {when}, "
                                  f"SHA-256: {hashlib.sha256(data).hexdigest()[:12]}…"
                                  + ("\nVan mentett előző verzió." if has_prev else ""))
            self.up_b_rb.set_sensitive(has_prev)

        def up_check(self, *_):
            self.up_state.set_text("Keresés a GitHubon…")
            self.up_b_check.set_sensitive(False)
            self.up_b_go.set_sensitive(False)

            def worker():
                try:
                    data = up_fetch()
                    up_validate(data)
                    res = (hashlib.sha256(data).hexdigest(), up_diffstat(up_read_installed(), data), len(data), None)
                except Exception as e:  # noqa: BLE001
                    res = (None, None, 0, str(e))
                GLib.idle_add(self.up_checked, res)
            threading.Thread(target=worker, daemon=True).start()

        def up_checked(self, res):
            sha, stat, size, err = res
            self.up_b_check.set_sensitive(True)
            self.up_new = None
            if err:
                self.up_state.set_text(f"⚠ A frissítés keresése nem sikerült: {err}")
                return False
            cur = up_read_installed()
            if cur is not None and hashlib.sha256(cur).hexdigest() == sha:
                self.up_state.set_text("✔ A telepített verzió megegyezik a GitHubon lévővel, naprakész.")
                return False
            self.up_new = sha
            extra = f" (+{stat[0]} / −{stat[1]} sor a telepítetthez képest)" if stat else ""
            self.up_state.set_text(f"⬆ Új verzió érhető el a GitHubon: {size // 1024} kB, "
                                   f"SHA-256: {sha[:12]}…{extra}")
            self.up_b_go.set_sensitive(True)
            return False

        def up_go(self, *_):
            if not self.up_new:
                return
            if self.confirm(f"Letöltöm és telepítem a(z) {APP_TITLE} új verzióját a GitHubról?\n\n"
                            f"Ellenőrző összeg (SHA-256): {self.up_new[:16]}…\n\n"
                            "A régi verzió mentve marad, így visszaállítható. A telepítés rendszergazdai "
                            "hitelesítést kér."):
                self.run_task([("self_update", {"sha256": self.up_new})], self.up_after)

        def up_rollback(self, *_):
            if self.confirm("Visszaállítod a program előző (mentett) verzióját?"):
                self.run_task([("self_rollback", {})], self.up_after)

        def up_after(self, rc, msg, data):
            self.up_show_installed()
            if rc != 0:
                return
            self.up_new = None
            self.up_b_go.set_sensitive(False)
            self.up_state.set_text("✔ " + msg)
            if self.confirm("A telepítés kész. Újraindítsam most a programot az új verzióval?"):
                GLib.idle_add(self.up_restart)

        def up_restart(self):
            for h in (self.h, self.hv):
                try:
                    if h:
                        h.close()
                except Exception:  # noqa: BLE001
                    pass
            try:
                os.execv(sys.executable, [sys.executable, INSTALL_PATH] + sys.argv[1:])
            except OSError as e:
                self.say(1, f"Az újraindítás nem sikerült: {e}")
            return False

        # ------------------------------------------------ Tűzfal (ciszterci-tuzfal)
        def page_firewall(self):
            b = self.mk_page("Tűzfal", "Az iptables tűzfal egyszerű, grafikus kezelése a Ciszterci tűzfal programmal.")
            self.head(b, "Tűzfalkezelő")
            self.fw_hint = self.lab("")
            b.pack_start(self.fw_hint, False, False, 0)
            bar = Gtk.Box(spacing=8)
            self.fw_btn = self.btn("Tűzfal megnyitása", self.fw_open)
            bar.pack_start(self.fw_btn, False, False, 0)
            b.pack_start(bar, False, False, 0)
            return b

        def fw_open(self, *_):
            if not os.access(FW_BIN, os.X_OK):
                self.say(1, "A tűzfalprogram nincs telepítve.")
                return
            try:
                subprocess.Popen([FW_BIN], start_new_session=True)
            except OSError as e:
                self.say(1, f"A tűzfalprogram nem indítható: {e}")
                return
            self.say(0, "A tűzfalprogram megnyílt (a módosításokhoz a program maga kér jelszót).")

        # ------------------------------------------------ Képernyővédő (xfce4-screensaver)
        def page_screensaver(self):
            b = self.mk_page("Képernyővédő",
                             "A képernyővédő és a képernyőzár beállítása: indulási idő, megjelenés, zárolás.")
            self.head(b, "Állapot")
            self.sv_lbl = self.lab("")
            b.pack_start(self.sv_lbl, False, False, 0)
            self.sv_warn = self.lab("")
            b.pack_start(self.sv_warn, False, False, 0)
            self.head(b, "Beállítás")
            self.sv_hint = self.lab("")
            b.pack_start(self.sv_hint, False, False, 0)
            bar = Gtk.Box(spacing=8)
            self.sv_btn = self.btn("Képernyővédő beállításainak megnyitása", self.sv_open)
            self.sv_inst = self.btn("Képernyővédő telepítése (xscreensaver)", self.sv_install)
            self.sv_fix = self.btn("Felesleges zárolók eltávolítása", self.sv_remove_legacy)
            self.sv_lock = self.btn("Zárolás javítása (xflock4)", self.sv_lock_setup)
            for w in (self.sv_btn, self.sv_inst, self.sv_fix, self.sv_lock):
                bar.pack_start(w, False, False, 0)
            b.pack_start(bar, False, False, 0)
            return b

        def sv_open(self, *_):
            t = sv_tool()
            if not t:
                self.say(1, "Nincs képernyővédő-beállító program telepítve: előbb telepítsd.")
                return
            try:
                subprocess.Popen([t[0]], start_new_session=True)
            except OSError as e:
                self.say(1, f"A beállító nem indítható: {e}")
                return
            self.say(0, "A képernyővédő beállításai megnyíltak.")

        def sv_lock_setup(self, *_):
            gone = [p for p in LOCK_REMOVE if pkg_ok(p)]
            text = ("Rendbe teszem a képernyőzárat? Az xscreensaver marad az egyetlen képernyővédő és zároló; "
                    "hiányzó csomagok (xfce4-session, xfconf, xscreensaver) telepítése, autostart, valamint az "
                    "xflock4 beállítása (xscreensaver-command -lock).")
            if gone:
                text += "\n\nEltávolításra kerül: " + ", ".join(gone) + "."
            if not self.confirm(text):
                return

            def after(rc, msg, data):
                if rc == 0:
                    ok = sv_set_lockcommand()
                    self.say(0 if ok else 1, msg if ok else msg + " A LockCommand beállítása nem sikerült (xfconf-query).")
            self.run_task([("sv_setup", {})], after)

        def sv_install(self, *_):
            self.sv_lock_setup()

        def sv_remove_legacy(self, *_):
            self.sv_lock_setup()

        # ------------------------------------------------ Titkosítás (tcplay)
        def page_crypto(self):
            b = self.mk_page("Titkosítás",
                             "TrueCrypt-kompatibilis titkosított kötetek (fájl-konténer vagy lemez) kezelése a tcplay "
                             "programmal, valamint fájlok és mappák titkosítása az age programmal vagy posztkvantum "
                             "(ML-KEM) kulcsegységesítéssel.")
            self.pkg_row(b, "tcplay", "A tcplay program a Debian-tárolóból.", "tcplay",
                         [("pkg", {"action": "install", "pkgs": ["tcplay"]})],
                         [("pkg", {"action": "remove", "pkgs": ["tcplay"]})])
            self.cr_hint = self.lab("")
            b.pack_start(self.cr_hint, False, False, 0)
            nb = Gtk.Notebook()
            nb.append_page(self.cr_tab_volumes(), Gtk.Label(label="Kötetek"))
            nb.append_page(self.cr_tab_create(), Gtk.Label(label="Új kötet létrehozása"))
            nb.append_page(self.cr_tab_age(), Gtk.Label(label="Fájl és mappa (age)"))
            nb.append_page(self.cr_tab_pq(), Gtk.Label(label="Posztkvantum"))
            b.pack_start(nb, True, True, 0)
            self.cr_keys = []
            self.cr_reload()
            return b

        def cr_have(self):
            return sbin_which("tcplay") is not None

        # --- megnyitott kötetek
        def cr_tab_volumes(self):
            v = Gtk.Box(orientation=V, spacing=8)
            v.set_border_width(10)
            self.cr_store = Gtk.ListStore(str, str, str, str)
            self.cr_tv, sw = self.pm_list_view(self.cr_store, [
                ("Név", 0, False, False, 0), ("Forrás", 1, False, True, 1),
                ("Csatlakozási pont", 2, False, True, 2), ("Mód", 3, False, False, 3)])
            self.cr_tv.get_selection().connect("changed", lambda *_: self.cr_sens())
            v.pack_start(sw, True, True, 0)
            bar = Gtk.Box(spacing=8)
            self.cr_b_open = self.btn("Csatlakoztatás…", self.cr_open)
            self.cr_b_close = self.btn("Lecsatlakoztatás", self.cr_close)
            self.cr_b_info = self.btn("Kötetinformáció…", self.cr_info)
            for w in (self.cr_b_open, self.cr_b_close, self.cr_b_info):
                bar.pack_start(w, False, False, 0)
            v.pack_start(bar, False, False, 0)
            return v

        def cr_reload(self):
            sel = self.cr_selected()
            self.cr_store.clear()
            for name, e in sorted(tc_state_read().items()):
                self.cr_store.append([name, e.get("source", "?"), e.get("mount") or "(nincs csatolva)",
                                      "csak olvasható" if e.get("ro") else "írható"])
            if sel:
                for row in self.cr_store:
                    if row[0] == sel:
                        self.cr_tv.get_selection().select_iter(row.iter)
            self.cr_sens()

        def cr_selected(self):
            model, it = self.cr_tv.get_selection().get_selected()
            return model[it][0] if it else None

        def cr_sens(self):
            ok = self.cr_have()
            self.cr_b_open.set_sensitive(ok)
            self.cr_b_info.set_sensitive(ok)
            self.cr_b_close.set_sensitive(ok and bool(self.cr_selected()))
            if hasattr(self, "cr_b_create"):
                self.cr_b_create.set_sensitive(ok)

        # --- közös: forrás- és kulcsfájl-választás
        def cr_devices(self):
            """Nem csatolt lemezek és partíciók (lsblk), (útvonal, leírás) párokban."""
            try:
                p = subprocess.run(["lsblk", "-J", "-p", "-o", "NAME,SIZE,TYPE,MODEL,FSTYPE,LABEL,MOUNTPOINTS"],
                                   capture_output=True, text=True, timeout=10)
                data = json.loads(p.stdout)
            except (OSError, ValueError, subprocess.TimeoutExpired):
                return []
            out = []

            def mounted(n):
                if any(m for m in (n.get("mountpoints") or []) if m):
                    return True
                return any(mounted(c) for c in n.get("children") or [])

            def walk(n):
                if n.get("type") in ("disk", "part") and n.get("size") not in (None, "0B") and not mounted(n):
                    desc = " · ".join(x for x in (n.get("size"), n.get("model"), n.get("fstype"), n.get("label")) if x)
                    out.append((n["name"], f"{n['name']}  ({desc})"))
                for c in n.get("children") or []:
                    walk(c)
            for n in data.get("blockdevices", []):
                walk(n)
            return out

        def cr_pick_file(self, title, multiple=False, save=False):
            act = Gtk.FileChooserAction.SAVE if save else Gtk.FileChooserAction.OPEN
            d = Gtk.FileChooserDialog(title=title, transient_for=self, action=act)
            d.add_buttons("Mégse", Gtk.ResponseType.CANCEL, "Kiválasztás", Gtk.ResponseType.OK)
            d.set_select_multiple(multiple)
            if save:
                d.set_do_overwrite_confirmation(True)
            res = None
            if d.run() == Gtk.ResponseType.OK:
                res = d.get_filenames() if multiple else d.get_filename()
            d.destroy()
            return res

        def cr_volume_dialog(self, title, ok_label, full):
            """Közös ablak a csatlakoztatáshoz (full=True) és az információhoz. Visszatér: paraméterek vagy None."""
            d, area = self.xp_dialog(title, "crypto",
                                     "Add meg a kötet helyét és a jelszót (vagy kulcsfájlt).", ok_label)
            d.set_default_size(560, -1)
            g = Gtk.Grid(column_spacing=10, row_spacing=8)
            g.set_border_width(16)
            area.pack_start(g, True, True, 0)
            keys = []
            rb_file = Gtk.RadioButton.new_with_label_from_widget(None, "Fájl-konténer")
            rb_dev = Gtk.RadioButton.new_with_label_from_widget(rb_file, "Lemez / partíció")
            kind = Gtk.Box(spacing=14)
            kind.pack_start(rb_file, False, False, 0)
            kind.pack_start(rb_dev, False, False, 0)
            g.attach(Gtk.Label(label="Forrás:", xalign=1), 0, 0, 1, 1)
            g.attach(kind, 1, 0, 1, 1)
            e_path = Gtk.Entry()
            e_path.set_placeholder_text("/elérési/út/konténer.tc")
            b_browse = self.btn("Tallózás…", lambda *_: e_path.set_text(self.cr_pick_file("Konténerfájl") or e_path.get_text()))
            frow = Gtk.Box(spacing=6)
            frow.pack_start(e_path, True, True, 0)
            frow.pack_start(b_browse, False, False, 0)
            devs = self.cr_devices()
            cb_dev = Gtk.ComboBoxText()
            for _p, desc in devs:
                cb_dev.append_text(desc)
            if devs:
                cb_dev.set_active(0)
            g.attach(frow, 1, 1, 1, 1)
            g.attach(cb_dev, 1, 2, 1, 1)

            def swap(*_):
                frow.set_visible(rb_file.get_active())
                cb_dev.set_visible(rb_dev.get_active())
            rb_file.connect("toggled", swap)
            rb_dev.connect("toggled", swap)
            e_pw = Gtk.Entry()
            e_pw.set_visibility(False)
            e_pw.set_activates_default(True)
            g.attach(Gtk.Label(label="Jelszó:", xalign=1), 0, 3, 1, 1)
            e_pw.set_hexpand(True)
            g.attach(e_pw, 1, 3, 1, 1)
            klbl = Gtk.Label(label="nincs", xalign=0)

            def add_keys(*_):
                got = self.cr_pick_file("Kulcsfájlok", multiple=True)
                if got:
                    keys.extend(k for k in got if k not in keys)
                    klbl.set_text(", ".join(os.path.basename(k) for k in keys))

            def clr_keys(*_):
                keys.clear()
                klbl.set_text("nincs")
            krow = Gtk.Box(spacing=6)
            krow.pack_start(klbl, True, True, 0)
            krow.pack_start(self.btn("Hozzáadás…", add_keys), False, False, 0)
            krow.pack_start(self.btn("Törlés", clr_keys), False, False, 0)
            g.attach(Gtk.Label(label="Kulcsfájlok:", xalign=1), 0, 4, 1, 1)
            g.attach(krow, 1, 4, 1, 1)
            e_name = e_mp = None
            chk_ro = Gtk.CheckButton(label="Csak olvasható csatlakoztatás")
            chk_own = Gtk.CheckButton(label="A kötet gyökérmappája legyen az enyém (sudo nélkül is írható, ext4 stb.)")
            chk_own.set_active(True)
            if full:
                e_name = Gtk.Entry()
                e_name.set_placeholder_text("pl. adatok (betű, szám, _ és -)")
                e_mp = Gtk.Entry()
                e_mp.set_placeholder_text("üresen hagyva: /media/<felhasználó>/<név>")
                g.attach(Gtk.Label(label="Név:", xalign=1), 0, 5, 1, 1)
                g.attach(e_name, 1, 5, 1, 1)
                g.attach(Gtk.Label(label="Csatlakozási pont:", xalign=1), 0, 6, 1, 1)
                g.attach(e_mp, 1, 6, 1, 1)
                g.attach(chk_ro, 1, 7, 1, 1)
                g.attach(chk_own, 1, 8, 1, 1)
            err = Gtk.Label(xalign=0)
            err.set_line_wrap(True)
            err.set_margin_start(16)
            err.set_margin_end(16)
            area.pack_start(err, False, False, 4)
            d.show_all()
            swap()
            while True:
                if d.run() != Gtk.ResponseType.OK:
                    d.destroy()
                    return None
                path = e_path.get_text().strip() if rb_file.get_active() else \
                    (devs[cb_dev.get_active()][0] if devs and cb_dev.get_active() >= 0 else "")
                name = (e_name.get_text().strip() if e_name else "")
                msg = ""
                if not path:
                    msg = "Add meg a kötet helyét."
                elif not e_pw.get_text() and not keys:
                    msg = "Jelszó vagy kulcsfájl megadása kötelező."
                elif full and not name and rb_file.get_active():
                    name = re.sub(r"[^A-Za-z0-9_-]", "_", os.path.splitext(os.path.basename(path))[0])[:32] or "kotet"
                elif full and not name:
                    name = re.sub(r"[^A-Za-z0-9_-]", "_", os.path.basename(path))[:32] or "kotet"
                if full and not msg and not re.match(r"^[A-Za-z0-9_-]{1,32}$", name):
                    msg = "A név csak betűt, számot, _ és - jelet tartalmazhat (legfeljebb 32 karakter)."
                if msg:
                    err.set_markup(f'<span foreground="#b91c1c">⚠ {msg}</span>')
                    continue
                break
            res = {"path": path, "passphrase": e_pw.get_text(), "keyfiles": list(keys)}
            if full:
                res.update({"name": name, "mountpoint": e_mp.get_text().strip(), "readonly": chk_ro.get_active(),
                            "take_owner": chk_own.get_active()})
            d.destroy()
            return res

        def cr_open(self, *_):
            p = self.cr_volume_dialog("Titkosított kötet csatlakoztatása", "Csatlakoztatás", True)
            if p:
                self.run_task([("tc_open", p)], lambda *_: self.cr_reload())

        def cr_close(self, *_):
            n = self.cr_selected()
            if n and self.confirm(f"Lecsatlakoztatod és lezárod a(z) {n} kötetet?\n\n"
                                  "Előtte zárd be a kötet fájljait és mappáit."):
                self.run_task([("tc_close", {"name": n})], lambda *_: self.cr_reload())

        def cr_info(self, *_):
            p = self.cr_volume_dialog("Kötetinformáció", "Lekérdezés", False)
            if not p:
                return

            def done(rc, msg, data):
                if rc == 0 and isinstance(data, dict):
                    d, area = self.xp_dialog("Kötetinformáció", "crypto", "", "OK")
                    l = Gtk.Label(label=data.get("info") or "(nincs adat)", xalign=0)
                    l.set_selectable(True)
                    for m in ("top", "bottom", "start", "end"):
                        getattr(l, f"set_margin_{m}")(18)
                    area.pack_start(l, True, True, 0)
                    d.show_all()
                    d.run()
                    d.destroy()
            self.run_task([("tc_info", p)], done)

        # --- új kötet
        def cr_tab_create(self):
            v = Gtk.Box(orientation=V, spacing=8)
            v.set_border_width(10)
            self.cr_keys = []
            g = Gtk.Grid(column_spacing=10, row_spacing=8)
            v.pack_start(g, False, False, 0)

            def row(r, text, w):
                g.attach(Gtk.Label(label=text, xalign=1), 0, r, 1, 1)
                w.set_hexpand(True)
                g.attach(w, 1, r, 1, 1)
            self.cr_rb_file = Gtk.RadioButton.new_with_label_from_widget(None, "Új fájl-konténer")
            self.cr_rb_dev = Gtk.RadioButton.new_with_label_from_widget(self.cr_rb_file, "Lemez / partíció (a tartalma TÖRLŐDIK)")
            kind = Gtk.Box(orientation=V, spacing=2)
            kind.pack_start(self.cr_rb_file, False, False, 0)
            kind.pack_start(self.cr_rb_dev, False, False, 0)
            row(0, "Cél:", kind)
            self.cr_e_path = Gtk.Entry()
            self.cr_e_path.set_placeholder_text("/elérési/út/uj-konténer.tc")
            b_br = self.btn("Tallózás…", lambda *_: self.cr_e_path.set_text(
                self.cr_pick_file("Az új konténer helye", save=True) or self.cr_e_path.get_text()))
            frow = Gtk.Box(spacing=6)
            frow.pack_start(self.cr_e_path, True, True, 0)
            frow.pack_start(b_br, False, False, 0)
            self.cr_frow = frow
            row(1, "Fájl:", frow)
            self.cr_e_size = Gtk.Entry()
            self.cr_e_size.set_placeholder_text("méret megabájtban, pl. 1024")
            self.cr_size_row = self.cr_e_size
            row(2, "Méret (MB):", self.cr_e_size)
            self.cr_cb_dev = Gtk.ComboBoxText()
            self.cr_devs = []
            b_ref = self.btn("Lista frissítése", lambda *_: self.cr_fill_devs())
            drow = Gtk.Box(spacing=6)
            drow.pack_start(self.cr_cb_dev, True, True, 0)
            drow.pack_start(b_ref, False, False, 0)
            self.cr_drow = drow
            row(3, "Eszköz:", drow)
            self.cr_pw1, self.cr_pw2 = Gtk.Entry(), Gtk.Entry()
            for e in (self.cr_pw1, self.cr_pw2):
                e.set_visibility(False)
            self.cr_pw1.set_placeholder_text("legalább 8 karakter (hosszú jelszó ajánlott)")
            row(4, "Jelszó:", self.cr_pw1)
            row(5, "Jelszó még egyszer:", self.cr_pw2)
            self.cr_klbl = Gtk.Label(label="nincs", xalign=0)

            def add_keys(*_):
                got = self.cr_pick_file("Kulcsfájlok", multiple=True)
                if got:
                    self.cr_keys.extend(k for k in got if k not in self.cr_keys)
                    self.cr_klbl.set_text(", ".join(os.path.basename(k) for k in self.cr_keys))

            def clr_keys(*_):
                self.cr_keys.clear()
                self.cr_klbl.set_text("nincs")
            krow = Gtk.Box(spacing=6)
            krow.pack_start(self.cr_klbl, True, True, 0)
            krow.pack_start(self.btn("Hozzáadás…", add_keys), False, False, 0)
            krow.pack_start(self.btn("Törlés", clr_keys), False, False, 0)
            row(6, "Kulcsfájlok (nem kötelező):", krow)
            self.cr_cb_cipher = Gtk.ComboBoxText()
            for t in ("Alapértelmezett (AES-256-XTS)", "TWOFISH-256-XTS", "SERPENT-256-XTS",
                      "AES-256-XTS,TWOFISH-256-XTS (kaszkád)", "AES-256-XTS,TWOFISH-256-XTS,SERPENT-256-XTS (kaszkád)"):
                self.cr_cb_cipher.append_text(t)
            self.cr_cb_cipher.set_active(0)
            row(7, "Titkosító:", self.cr_cb_cipher)
            self.cr_cb_hash = Gtk.ComboBoxText()
            for t in ("Alapértelmezett (RIPEMD160)", "SHA512", "whirlpool"):
                self.cr_cb_hash.append_text(t)
            self.cr_cb_hash.set_active(0)
            row(8, "Kulcsképzés (PBKDF2):", self.cr_cb_hash)
            self.cr_cb_fs = Gtk.ComboBoxText()
            self.cr_fs_keys = []
            for key, label in (("ext4", "ext4 (Linux)"), ("exfat", "exFAT (Linux, Windows, macOS)"),
                               ("vfat", "FAT32 (régi eszközök, max. 4 GB-os fájlok)"), ("ntfs", "NTFS (Windows)")):
                if sbin_which(TC_FS[key][0]):
                    self.cr_cb_fs.append_text(label)
                    self.cr_fs_keys.append(key)
            if self.cr_fs_keys:
                self.cr_cb_fs.set_active(0)
            row(9, "Fájlrendszer:", self.cr_cb_fs)
            self.cr_e_label = Gtk.Entry()
            self.cr_e_label.set_placeholder_text("a kötet címkéje (nem kötelező)")
            row(10, "Címke:", self.cr_e_label)
            self.cr_chk_fast = Gtk.CheckButton(label="Gyors létrehozás: a biztonságos felülírás kihagyása (nem ajánlott)")
            g.attach(self.cr_chk_fast, 1, 11, 1, 1)
            v.pack_start(self.lab("A létrehozás alapból véletlen adatokkal írja felül a teljes célt, ami nagy méretnél "
                                  "(főleg lemezen) hosszú ideig tarthat. A jelszó nélkül az adatok nem állíthatók vissza, "
                                  "ezért jegyezd meg jól, vagy mentsd el biztonságos helyre."), False, False, 0)
            bar = Gtk.Box(spacing=8)
            self.cr_b_create = self.btn("Létrehozás…", self.cr_create)
            bar.pack_start(self.cr_b_create, False, False, 0)
            v.pack_start(bar, False, False, 0)
            self.cr_rb_file.connect("toggled", self.cr_kind_changed)
            self.cr_rb_dev.connect("toggled", self.cr_kind_changed)
            self.cr_fill_devs()
            self.cr_kind_changed()
            return v

        def cr_fill_devs(self):
            self.cr_cb_dev.remove_all()
            self.cr_devs = self.cr_devices()
            for _p, desc in self.cr_devs:
                self.cr_cb_dev.append_text(desc)
            if self.cr_devs:
                self.cr_cb_dev.set_active(0)

        def cr_kind_changed(self, *_):
            f = self.cr_rb_file.get_active()
            for w in (self.cr_frow, self.cr_size_row):
                w.set_sensitive(f)
            self.cr_drow.set_sensitive(not f)

        def cr_create(self, *_):
            f = self.cr_rb_file.get_active()
            p1, p2 = self.cr_pw1.get_text(), self.cr_pw2.get_text()
            path = self.cr_e_path.get_text().strip() if f else \
                (self.cr_devs[self.cr_cb_dev.get_active()][0] if self.cr_devs and self.cr_cb_dev.get_active() >= 0 else "")
            msg = ""
            if not path:
                msg = "Add meg a célt."
            elif f and not self.cr_e_size.get_text().strip().isdigit():
                msg = "Add meg a méretet megabájtban."
            elif p1 != p2:
                msg = "A két jelszó nem egyezik."
            elif len(p1) < 8:
                msg = "A jelszó legalább 8 karakter legyen."
            elif not self.cr_fs_keys:
                msg = "Nincs elérhető formázóprogram a fájlrendszerekhez."
            if msg:
                self.say(1, msg)
                return
            ci = self.cr_cb_cipher.get_active_text() or ""
            ha = self.cr_cb_hash.get_active_text() or ""
            params = {"kind": "file" if f else "device", "path": path, "passphrase": p1, "keyfiles": list(self.cr_keys),
                      "cipher": "" if ci.startswith("Alap") else ci.split(" ")[0],
                      "hash": "" if ha.startswith("Alap") else ha,
                      "fs": self.cr_fs_keys[self.cr_cb_fs.get_active()], "label": self.cr_e_label.get_text().strip(),
                      "fast": self.cr_chk_fast.get_active()}
            if f:
                params["size_mb"] = int(self.cr_e_size.get_text().strip())
                if not self.confirm(f"Új titkosított konténer létrehozása\n\nFájl: {path}\nMéret: {params['size_mb']} MB\n"
                                    f"Fájlrendszer: {params['fs']}\n\nA jelszó nélkül az adatok nem állíthatók vissza."):
                    return
            else:
                typed = self.cr_confirm_device(path)
                if not typed:
                    return
                params["confirm"] = typed
            self.cr_pw1.set_text("")
            self.cr_pw2.set_text("")
            self.run_task([("tc_create", params)], lambda *_: self.cr_reload())

        def cr_confirm_device(self, path):
            d, area = self.xp_dialog("Lemez törlésének megerősítése", "crypto", "", "Törlés és létrehozás")
            box = Gtk.Box(orientation=V, spacing=10)
            box.set_border_width(18)
            l = Gtk.Label(xalign=0)
            l.set_line_wrap(True)
            l.set_max_width_chars(56)
            l.set_markup(f"<b>FIGYELEM!</b> A(z) <b>{GLib.markup_escape_text(path)}</b> teljes tartalma "
                         "véglegesen és visszavonhatatlanul <b>törlődik</b>.\n\nA megerősítéshez írd be az eszköz "
                         "pontos nevét:")
            e = Gtk.Entry()
            e.set_placeholder_text(path)
            box.pack_start(l, False, False, 0)
            box.pack_start(e, False, False, 0)
            area.pack_start(box, True, True, 0)
            d.show_all()
            ok = d.run() == Gtk.ResponseType.OK
            typed = e.get_text().strip()
            d.destroy()
            if ok and typed == path:
                return typed
            if ok:
                self.say(1, "A beírt név nem egyezik az eszköz nevével: a művelet megszakítva.")
            return None

        # ------------------------------------------------ age: fájl- és mappatitkosítás
        def ag_sens(self):
            ok = self.ag_have()
            for w in (self.ag_b_enc, self.ag_b_dec, self.ag_b_gen, self.ag_b_pub):
                w.set_sensitive(ok)

        def ag_have(self):
            return shutil.which("age") is not None and shutil.which("age-keygen") is not None

        def run_local(self, fn, cb=None):
            """Helyi (root nélküli) művelet háttérszálon, ugyanazzal a folyamatjelzéssel, mint a rendszergazdai feladatoknál."""
            if self.busy:
                return False
            self.busy = True
            self.stack.set_sensitive(False)
            self.progress.show()
            self.status.set_text("Folyamatban…")
            GLib.timeout_add(120, self.pulse)

            def worker():
                try:
                    rc, msg = 0, fn()
                except Exception as e:  # noqa: BLE001
                    rc, msg = 1, str(e)
                GLib.idle_add(self.task_done, rc, msg, cb, None)
            threading.Thread(target=worker, daemon=True).start()
            return True

        def ag_choose(self, title, mode, default=None, kind=None):
            """mode: open | save | dir. kind (age | pq): a mentett kulcsútvonalak csoportja. Visszatérés: útvonal vagy None."""
            act = {"open": Gtk.FileChooserAction.OPEN, "save": Gtk.FileChooserAction.SAVE,
                   "dir": Gtk.FileChooserAction.SELECT_FOLDER}[mode]
            d = Gtk.FileChooserDialog(title=title, transient_for=self, action=act)
            d.add_buttons("Mégse", Gtk.ResponseType.CANCEL, "Kiválasztás", Gtk.ResponseType.OK)
            if mode == "save":
                d.set_do_overwrite_confirmation(True)
                if default:
                    d.set_current_folder(os.path.dirname(default))
                    d.set_current_name(os.path.basename(default))
            elif kind and mode == "open":
                on, saved = kp_get(kind)
                if on and saved and os.path.isdir(os.path.dirname(saved[0])):
                    d.set_current_folder(os.path.dirname(saved[0]))
            res = d.get_filename() if d.run() == Gtk.ResponseType.OK else None
            d.destroy()
            if res and kind and mode == "open" and kp_get(kind)[0]:
                kp_store(kind, res)
            return res

        def ag_path_row(self, g, r, text, entry, mode, ph="", remember=None):
            """remember (age | pq): a kulcsfájl útvonalának megjegyzése, mentett lista és előtöltés."""
            entry.set_placeholder_text(ph)
            row = Gtk.Box(spacing=6)
            row.pack_start(entry, True, True, 0)

            def browse(*_):
                p = self.ag_choose(text, mode, kind=remember)
                if p:
                    entry.set_text(p)
            row.pack_start(self.btn("Tallózás…", browse), False, False, 0)
            if remember:
                chk = Gtk.CheckButton(label="Útvonal megjegyzése")
                chk.set_tooltip_text("A kiválasztott kulcsfájl útvonalát elmenti (csak az útvonalat, a kulcs tartalmát és a jelszót nem).")
                on, saved = kp_get(remember)
                chk.set_active(on)
                if on and saved and not entry.get_text().strip() and os.path.isfile(saved[0]):
                    entry.set_text(saved[0])

                def toggled(*_):
                    kp_store(remember, remember=chk.get_active())
                chk.connect("toggled", toggled)

                def focus_out(*_):
                    p = entry.get_text().strip()
                    if chk.get_active() and p.startswith("/") and os.path.isfile(p):
                        kp_store(remember, p)
                    return False
                entry.connect("focus-out-event", focus_out)

                def show_saved(*_):
                    menu = Gtk.Menu()
                    paths = kp_get(remember)[1]
                    for p in paths:
                        it = Gtk.MenuItem(label=p if os.path.exists(p) else p + "  (nem található)")
                        it.connect("activate", lambda _w, pp=p: (entry.set_text(pp), kp_store(remember, pp)))
                        menu.append(it)
                    if not paths:
                        it = Gtk.MenuItem(label="(még nincs mentett útvonal)")
                        it.set_sensitive(False)
                        menu.append(it)
                    menu.append(Gtk.SeparatorMenuItem())
                    it = Gtk.MenuItem(label="A beírt útvonal mentése")
                    it.connect("activate", lambda *_: kp_store(remember, entry.get_text().strip())
                               if entry.get_text().strip().startswith("/") else None)
                    menu.append(it)
                    it = Gtk.MenuItem(label="Mentett útvonalak törlése")
                    it.connect("activate", lambda *_: kp_store(remember, clear=True))
                    menu.append(it)
                    menu.show_all()
                    menu.popup_at_pointer(None)
                row.pack_start(self.btn("Mentettek ▾", show_saved), False, False, 0)
                row.pack_start(chk, False, False, 0)
            g.attach(Gtk.Label(label=text + ":", xalign=1), 0, r, 1, 1)
            row.set_hexpand(True)
            g.attach(row, 1, r, 1, 1)
            return row

        def cr_tab_age(self):
            v = Gtk.Box(orientation=V, spacing=8)
            v.set_border_width(10)
            self.pkg_row(v, "age", "Az age egyszerű, modern fájltitkosító a Debian-tárolóból.", "age",
                         [("pkg", {"action": "install", "pkgs": ["age"]})],
                         [("pkg", {"action": "remove", "pkgs": ["age"]})])
            v.pack_start(self.lab("Fájlok és mappák titkosítása jelszóval vagy kulccsal. Nem kell hozzá rendszergazdai "
                                  "jelszó, a program a saját jogaiddal dolgozik. A mappák .tar.age fájlba kerülnek."),
                         False, False, 0)
            nb = Gtk.Notebook()
            nb.append_page(self.ag_tab_encrypt(), Gtk.Label(label="Titkosítás"))
            nb.append_page(self.ag_tab_decrypt(), Gtk.Label(label="Visszafejtés"))
            nb.append_page(self.ag_tab_keys(), Gtk.Label(label="Kulcsok"))
            v.pack_start(nb, True, True, 0)
            return v

        # --- titkosítás
        def ag_tab_encrypt(self):
            v = Gtk.Box(orientation=V, spacing=8)
            v.set_border_width(10)
            g = Gtk.Grid(column_spacing=10, row_spacing=8)
            v.pack_start(g, False, False, 0)
            self.ag_e_file = Gtk.RadioButton.new_with_label_from_widget(None, "Fájl")
            self.ag_e_dir = Gtk.RadioButton.new_with_label_from_widget(self.ag_e_file, "Mappa")
            kb = Gtk.Box(spacing=14)
            kb.pack_start(self.ag_e_file, False, False, 0)
            kb.pack_start(self.ag_e_dir, False, False, 0)
            g.attach(Gtk.Label(label="Mit titkosítsunk:", xalign=1), 0, 0, 1, 1)
            g.attach(kb, 1, 0, 1, 1)
            self.ag_e_src = Gtk.Entry()

            def browse_src(*_):
                p = self.ag_choose("Titkosítandó " + ("fájl" if self.ag_e_file.get_active() else "mappa"),
                                   "open" if self.ag_e_file.get_active() else "dir")
                if p:
                    self.ag_e_src.set_text(p)
            row = Gtk.Box(spacing=6)
            row.pack_start(self.ag_e_src, True, True, 0)
            row.pack_start(self.btn("Tallózás…", browse_src), False, False, 0)
            self.ag_e_src.set_placeholder_text("/elérési/út")
            g.attach(Gtk.Label(label="Elérési út:", xalign=1), 0, 1, 1, 1)
            row.set_hexpand(True)
            g.attach(row, 1, 1, 1, 1)
            self.ag_e_pw_rb = Gtk.RadioButton.new_with_label_from_widget(None, "Jelszóval")
            self.ag_e_key_rb = Gtk.RadioButton.new_with_label_from_widget(self.ag_e_pw_rb, "Nyilvános kulccsal (címzettnek)")
            mb = Gtk.Box(spacing=14)
            mb.pack_start(self.ag_e_pw_rb, False, False, 0)
            mb.pack_start(self.ag_e_key_rb, False, False, 0)
            g.attach(Gtk.Label(label="Mód:", xalign=1), 0, 2, 1, 1)
            g.attach(mb, 1, 2, 1, 1)
            self.ag_e_pw1, self.ag_e_pw2 = Gtk.Entry(), Gtk.Entry()
            for e in (self.ag_e_pw1, self.ag_e_pw2):
                e.set_visibility(False)
            self.ag_e_pw1.set_placeholder_text("legalább 8 karakter")
            for r, (t, w) in enumerate((("Jelszó:", self.ag_e_pw1), ("Jelszó még egyszer:", self.ag_e_pw2)), start=3):
                g.attach(Gtk.Label(label=t, xalign=1), 0, r, 1, 1)
                w.set_hexpand(True)
                g.attach(w, 1, r, 1, 1)
            self.ag_e_rec = Gtk.TextView()
            self.ag_e_rec.set_wrap_mode(Gtk.WrapMode.CHAR)
            rs = Gtk.ScrolledWindow()
            rs.get_style_context().add_class("xp-list")
            rs.set_min_content_height(70)
            rs.add(self.ag_e_rec)

            def load_rec(*_):
                p = self.ag_choose("Nyilvános kulcsokat tartalmazó fájl", "open")
                if p:
                    try:
                        with open(p, encoding="utf-8") as f:
                            txt = f.read(65536)
                    except (OSError, UnicodeDecodeError) as e:
                        self.say(1, f"A fájl nem olvasható: {e}")
                        return
                    buf = self.ag_e_rec.get_buffer()
                    buf.set_text((buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False) + "\n" + txt).strip())
            rbox = Gtk.Box(orientation=V, spacing=4)
            rbox.pack_start(rs, True, True, 0)
            rbox.pack_start(self.btn("Kulcsok betöltése fájlból…", load_rec), False, False, 0)
            self.ag_e_recbox = rbox
            g.attach(Gtk.Label(label="Nyilvános kulcsok\n(soronként egy):", xalign=1), 0, 5, 1, 1)
            rbox.set_hexpand(True)
            g.attach(rbox, 1, 5, 1, 1)
            self.ag_e_out = Gtk.Entry()
            self.ag_path_row(g, 6, "Kimeneti fájl", self.ag_e_out, "save",
                             "üresen hagyva: a forrás neve + .age (mappánál .tar.age)")
            self.ag_e_armor = Gtk.CheckButton(label="Szöveges (ASCII) kimenet, pl. e-mailben küldhető")
            g.attach(self.ag_e_armor, 1, 7, 1, 1)

            def mode_changed(*_):
                pw = self.ag_e_pw_rb.get_active()
                for w in (self.ag_e_pw1, self.ag_e_pw2):
                    w.set_sensitive(pw)
                self.ag_e_recbox.set_sensitive(not pw)
            self.ag_e_pw_rb.connect("toggled", mode_changed)
            mode_changed()
            self.ag_b_enc = self.btn("Titkosítás", self.ag_encrypt)
            v.pack_start(self.ag_b_enc, False, False, 0)
            v.pack_start(self.lab("A jelszó nélkül (vagy a titkos kulcsfájl nélkül) az adat nem állítható vissza: jegyezd "
                                  "meg jól, vagy mentsd el biztonságos helyre. Meglévő fájlt a program nem ír felül."),
                         False, False, 0)
            return v

        def ag_encrypt(self, *_):
            src = self.ag_e_src.get_text().strip()
            pw_mode = self.ag_e_pw_rb.get_active()
            p1, p2 = self.ag_e_pw1.get_text(), self.ag_e_pw2.get_text()
            buf = self.ag_e_rec.get_buffer()
            recips = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False).splitlines()
            msg = ""
            if not src:
                msg = "Add meg a titkosítandó fájl vagy mappa útvonalát."
            elif pw_mode and p1 != p2:
                msg = "A két jelszó nem egyezik."
            elif pw_mode and len(p1) < 8:
                msg = "A jelszó legalább 8 karakter legyen."
            elif not pw_mode and not any(x.strip() and not x.strip().startswith("#") for x in recips):
                msg = "Adj meg legalább egy nyilvános kulcsot."
            if msg:
                self.say(1, msg)
                return
            is_dir = os.path.isdir(src)
            out = self.ag_e_out.get_text().strip() or (src.rstrip("/") + (".tar.age" if is_dir else ".age"))
            armor = self.ag_e_armor.get_active()
            self.ag_e_pw1.set_text("")
            self.ag_e_pw2.set_text("")
            log = lambda m: GLib.idle_add(self.log, m)
            self.run_local(lambda: "Titkosítva: " + age_encrypt(src, out, passphrase=p1 if pw_mode else None,
                                                                recipients=None if pw_mode else recips,
                                                                armor=armor, log=log))

        # --- visszafejtés
        def ag_tab_decrypt(self):
            v = Gtk.Box(orientation=V, spacing=8)
            v.set_border_width(10)
            g = Gtk.Grid(column_spacing=10, row_spacing=8)
            v.pack_start(g, False, False, 0)
            self.ag_d_src = Gtk.Entry()
            row = self.ag_path_row(g, 0, "Titkosított fájl", self.ag_d_src, "open", "/elérési/út/fajl.age")
            self.ag_d_src.connect("changed", lambda *_: self.ag_d_dir.set_active(True)
                                  if self.ag_d_src.get_text().strip().endswith(".tar.age") else self.ag_d_file.set_active(True))
            self.ag_d_file = Gtk.RadioButton.new_with_label_from_widget(None, "Fájl")
            self.ag_d_dir = Gtk.RadioButton.new_with_label_from_widget(self.ag_d_file, "Mappa (.tar.age)")
            kb = Gtk.Box(spacing=14)
            kb.pack_start(self.ag_d_file, False, False, 0)
            kb.pack_start(self.ag_d_dir, False, False, 0)
            g.attach(Gtk.Label(label="Tartalma:", xalign=1), 0, 1, 1, 1)
            g.attach(kb, 1, 1, 1, 1)
            self.ag_d_pw_rb = Gtk.RadioButton.new_with_label_from_widget(None, "Jelszóval")
            self.ag_d_key_rb = Gtk.RadioButton.new_with_label_from_widget(self.ag_d_pw_rb, "Kulcsfájllal")
            mb = Gtk.Box(spacing=14)
            mb.pack_start(self.ag_d_pw_rb, False, False, 0)
            mb.pack_start(self.ag_d_key_rb, False, False, 0)
            g.attach(Gtk.Label(label="Mód:", xalign=1), 0, 2, 1, 1)
            g.attach(mb, 1, 2, 1, 1)
            self.ag_d_pw = Gtk.Entry()
            self.ag_d_pw.set_visibility(False)
            g.attach(Gtk.Label(label="Jelszó:", xalign=1), 0, 3, 1, 1)
            self.ag_d_pw.set_hexpand(True)
            g.attach(self.ag_d_pw, 1, 3, 1, 1)
            self.ag_d_key = Gtk.Entry()
            self.ag_d_keyrow = self.ag_path_row(g, 4, "Kulcsfájl", self.ag_d_key, "open", "/elérési/út/key.txt", remember="age")
            self.ag_d_kpw = Gtk.Entry()
            self.ag_d_kpw.set_visibility(False)
            self.ag_d_kpw.set_placeholder_text("csak ha a kulcsfájl jelszóval védett")
            g.attach(Gtk.Label(label="Kulcsfájl jelszava:", xalign=1), 0, 5, 1, 1)
            self.ag_d_kpw.set_hexpand(True)
            g.attach(self.ag_d_kpw, 1, 5, 1, 1)
            self.ag_d_out = Gtk.Entry()
            self.ag_d_out.set_placeholder_text("üresen hagyva: a titkosított fájl mellé")
            orow = Gtk.Box(spacing=6)
            orow.pack_start(self.ag_d_out, True, True, 0)

            def browse_out(*_):
                if self.ag_d_dir.get_active():
                    p = self.ag_choose("Célmappa", "dir")
                else:
                    src = self.ag_d_src.get_text().strip()
                    p = self.ag_choose("Kimeneti fájl", "save", src[:-4] if src.endswith(".age") else None)
                if p:
                    self.ag_d_out.set_text(p)
            orow.pack_start(self.btn("Tallózás…", browse_out), False, False, 0)
            g.attach(Gtk.Label(label="Kimenet (fájl vagy célmappa):", xalign=1), 0, 6, 1, 1)
            orow.set_hexpand(True)
            g.attach(orow, 1, 6, 1, 1)

            def mode_changed(*_):
                pw = self.ag_d_pw_rb.get_active()
                self.ag_d_pw.set_sensitive(pw)
                self.ag_d_keyrow.set_sensitive(not pw)
                self.ag_d_kpw.set_sensitive(not pw)
            self.ag_d_pw_rb.connect("toggled", mode_changed)
            mode_changed()
            self.ag_b_dec = self.btn("Visszafejtés", self.ag_decrypt)
            v.pack_start(self.ag_b_dec, False, False, 0)
            v.pack_start(self.lab("Mappa esetén a kimenet a célmappa: a visszafejtett mappa ebbe kerül kicsomagolva. "
                                  "Meglévő fájlt vagy mappát a program nem ír felül."), False, False, 0)
            return v

        def ag_decrypt(self, *_):
            src = self.ag_d_src.get_text().strip()
            pw_mode = self.ag_d_pw_rb.get_active()
            as_dir = self.ag_d_dir.get_active()
            key = self.ag_d_key.get_text().strip()
            pw, kpw = self.ag_d_pw.get_text(), self.ag_d_kpw.get_text()
            msg = ""
            if not src:
                msg = "Add meg a visszafejtendő fájl útvonalát."
            elif pw_mode and not pw:
                msg = "Add meg a jelszót."
            elif not pw_mode and not key:
                msg = "Add meg a kulcsfájlt."
            if msg:
                self.say(1, msg)
                return
            out = self.ag_d_out.get_text().strip()
            if not out:
                out = os.path.dirname(src) if as_dir else (src[:-4] if src.endswith(".age") else src + ".dec")
            self.ag_d_pw.set_text("")
            self.ag_d_kpw.set_text("")
            log = lambda m: GLib.idle_add(self.log, m)
            self.run_local(lambda: "Visszafejtve: " + age_decrypt(
                src, out, passphrase=pw if pw_mode else None, identity=None if pw_mode else key,
                ident_pass=kpw, as_dir=as_dir, log=log))

        # --- kulcsok
        def ag_tab_keys(self):
            v = Gtk.Box(orientation=V, spacing=8)
            v.set_border_width(10)
            v.pack_start(self.lab("Az age-kulcspárnak két része van: a titkos kulcsot (kulcsfájl) senkinek ne add oda, és "
                                  "őrizd meg biztonságban. A nyilvános kulcsot (age1…) szabadon megoszthatod: aki ezzel "
                                  "titkosít neked, azt csak a te kulcsfájlod fejti vissza."), False, False, 0)
            bar = Gtk.Box(spacing=8)
            self.ag_b_gen = self.btn("Új kulcspár készítése…", self.ag_keygen)
            self.ag_b_pub = self.btn("Nyilvános kulcs kiolvasása kulcsfájlból…", self.ag_pubkey)
            for w in (self.ag_b_gen, self.ag_b_pub):
                bar.pack_start(w, False, False, 0)
            v.pack_start(bar, False, False, 0)
            return v

        def ag_show_key(self, title, text):
            d, area = self.xp_dialog(title, "crypto", "", "OK")
            box = Gtk.Box(orientation=V, spacing=10)
            box.set_border_width(18)
            l = Gtk.Label(label=text, xalign=0)
            l.set_selectable(True)
            l.set_line_wrap(True)
            l.set_line_wrap_mode(2)
            l.set_max_width_chars(70)
            box.pack_start(l, False, False, 0)

            def copy(*_):
                from gi.repository import Gdk
                Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).set_text(text.splitlines()[-1] if "\n" in text else text, -1)
                self.say(0, "A nyilvános kulcs a vágólapra másolva.")
            box.pack_start(self.btn("Nyilvános kulcs másolása", copy), False, False, 0)
            area.pack_start(box, True, True, 0)
            d.show_all()
            d.run()
            d.destroy()

        def ag_keygen(self, *_):
            default = os.path.join(os.path.expanduser("~"), "age-kulcs.txt")
            path = self.ag_choose("Hová mentsem a titkos kulcsfájlt?", "save", default)
            if not path:
                return

            def done(rc, msg, data):
                if rc == 0:
                    self.ag_show_key("Új age-kulcspár",
                                     f"A titkos kulcsfájl elkészült:\n{path}\n\nA nyilvános kulcsod:\n{msg}")
            self.run_local(lambda: age_keygen(path), done)

        def ag_pubkey(self, *_):
            path = self.ag_choose("Kulcsfájl", "open", kind="age")
            if not path:
                return

            def done(rc, msg, data):
                if rc == 0:
                    self.ag_show_key("Nyilvános kulcs", msg)
            self.run_local(lambda: age_pubkey(path), done)

        # ------------------------------------------------------ Szülői felügyelet
        PC_DAY_NAMES = ("Hétfő", "Kedd", "Szerda", "Csütörtök", "Péntek", "Szombat", "Vasárnap")
        PC_DAY_SHORT = ("H", "K", "Sze", "Cs", "P", "Szo", "V")

        def page_parental(self):
            b = self.mk_page("Szülői felügyelet",
                             "Napi gépidő-korlát és webes tartalomszűrés megadott felhasználóknak vagy csoportoknak. "
                             "Ha lejár az idő, a felhasználót a rendszer kijelentkezteti.")
            self.head(b, "Állapot")
            self.pc_st_time = self.lab("")
            self.pc_st_filter = self.lab("")
            b.pack_start(self.pc_st_time, False, False, 0)
            b.pack_start(self.pc_st_filter, False, False, 0)
            self.pkg_row(b, "Időkorlát (timekpr-next)",
                         "A gépidő mérését és a kijelentkeztetést végző program a Debian-tárolóból.", "timekpr-next",
                         [("pkg", {"action": "install", "pkgs": ["timekpr-next"]})],
                         [("pkg", {"action": "remove", "pkgs": ["timekpr-next"]})])
            self.pkg_row(b, "Webszűrés eszközei (dnsmasq-base, nftables)",
                         "A szűrt DNS-szolgáltatás és az átirányító szabályok programjai a Debian-tárolóból.",
                         "dnsmasq-base", [("pkg", {"action": "install", "pkgs": ["dnsmasq-base", "nftables"]})],
                         [("pkg", {"action": "remove", "pkgs": ["dnsmasq-base"]})])
            self.head(b, "Profilok")
            b.pack_start(self.lab("Egy profil egy felhasználóra vagy egy csoport minden tagjára vonatkozik. Ha egy felhasználó "
                                  "csoportprofilba és saját profilba is tartozik, a saját profilja érvényes. Csoport tagjainak "
                                  "változása után használd az „Alkalmazás újra” gombot."), False, False, 0)
            self.pc_store = Gtk.ListStore(str, str, str, str, str, str)
            self.pc_tv, sw = self.pm_list_view(self.pc_store, [
                ("Név", 1, False, False, 1), ("Típus", 2, False, False, 2), ("Időkorlát", 3, False, True, None),
                ("Webszűrés", 4, False, False, 4), ("Ma", 5, False, True, None)])
            self.pc_tv.get_selection().connect("changed", lambda *_: self.pc_sens())
            self.pc_tv.connect("row-activated", lambda *_: self.pc_edit())
            b.pack_start(sw, True, True, 0)
            self.pc_warn = self.lab("")
            b.pack_start(self.pc_warn, False, False, 0)
            bar = Gtk.Box(spacing=8)
            self.pc_b_new = self.btn("Új profil…", self.pc_new)
            self.pc_b_edit = self.btn("Szerkesztés…", self.pc_edit)
            self.pc_b_del = self.btn("Törlés…", self.pc_delete)
            self.pc_b_apply = self.btn("Alkalmazás újra", lambda *_: self.pc_apply(self.pc_policy))
            self.pc_b_info = self.btn("Hátralévő idő lekérdezése", self.pc_query)
            for w in (self.pc_b_new, self.pc_b_edit, self.pc_b_del, self.pc_b_apply, self.pc_b_info):
                bar.pack_start(w, False, False, 0)
            b.pack_start(bar, False, False, 0)
            self.head(b, "Webszűrés beállításai (minden szűrt felhasználóra)")
            self.pc_cb_prov = Gtk.ComboBoxText()
            self.pc_prov_keys = list(PC_PROVIDERS)
            for k in self.pc_prov_keys:
                self.pc_cb_prov.append_text(PC_PROVIDERS[k][0])
            frow = Gtk.Box(spacing=8)
            frow.pack_start(Gtk.Label(label="Szűrőszolgáltatás:"), False, False, 0)
            frow.pack_start(self.pc_cb_prov, True, True, 0)
            b.pack_start(frow, False, False, 0)
            b.pack_start(Gtk.Label(label="Mindig tiltott oldalak (soronként egy tartomány, pl. pelda.hu):", xalign=0),
                         False, False, 0)
            self.pc_tv_block = Gtk.TextView()
            self.pc_tv_block.set_wrap_mode(Gtk.WrapMode.CHAR)
            bs = Gtk.ScrolledWindow()
            bs.get_style_context().add_class("xp-list")
            bs.set_min_content_height(80)
            bs.add(self.pc_tv_block)
            b.pack_start(bs, False, False, 0)
            b.pack_start(self.lab("A szűrés DNS-alapú: a szűrt felhasználó név-lekérdezései a kiválasztott családbarát szolgáltatón "
                                  "és a fenti tiltólistán mennek át, a titkosított DNS (DoH/DoT) és a közismert nyilvános DNS-"
                                  "szolgáltatók elérését pedig a rendszer megakadályozza. Ez a legtöbb nem kívánt oldalt kiszűri, "
                                  "de nem hibátlan: VPN, Tor, IP-cím szerinti elérés vagy másik eszköz megkerülheti. Rendszergazdai "
                                  "joggal rendelkező felhasználó ki tudja kapcsolni, ezért a felügyelt felhasználók ne legyenek "
                                  "rendszergazdák."), False, False, 0)
            self.pc_b_filter = self.btn("Webszűrés beállításainak mentése és alkalmazása", self.pc_save_filter)
            b.pack_start(self.pc_b_filter, False, False, 0)
            self.pc_policy = pc_load_safe()
            self.pc_info = {}
            self.pc_render()
            self.pc_refresh_labels()
            return b

        # --- megjelenítés
        def pc_fmt_min(self, m):
            if m >= 1440:
                return "korlátlan"
            h, mm = divmod(m, 60)
            return f"{h} ó {mm} p" if h and mm else (f"{h} ó" if h else f"{mm} p")

        def pc_summary(self, t):
            if not t["enabled"]:
                return "nincs korlát"
            days, parts, i = t["days"], [], 1
            while i <= 7:
                d, j = days[str(i)], i
                while j < 7 and days[str(j + 1)] == d:
                    j += 1
                label = self.PC_DAY_SHORT[i - 1] if i == j else f"{self.PC_DAY_SHORT[i - 1]}–{self.PC_DAY_SHORT[j - 1]}"
                parts.append(f"{label}: " + (self.pc_fmt_min(d["min"]) if d["on"] else "tiltva"))
                i = j + 1
            s = ", ".join(parts)
            wins = []
            for key, name in (("work", "H–P"), ("weekend", "Szo–V")):
                w = t["window"][key]
                if w["on"]:
                    wins.append(f"{name} {w['from']}–{w['to']} óra között")
            return s + ((" · " + ", ".join(wins)) if wins else "")

        def pc_render(self):
            sel = self.pc_selected_key()
            self.pc_store.clear()
            for e in self.pc_policy.get("profiles", []):
                key = f"{e['kind']}:{e['name']}"
                members = pc_members(e["kind"], e["name"])
                if e["kind"] == "user":
                    inf = self.pc_info.get(e["name"]) or {}
                    st = f"még {self.pc_fmt_min(max(inf['left'], 0) // 60)}" if inf.get("left") is not None and e["time"]["enabled"] else "—"
                else:
                    lefts = [self.pc_info[m]["left"] for m in members if (self.pc_info.get(m) or {}).get("left") is not None]
                    st = f"{len(members)} felhasználó" + (f", legkevesebb még {self.pc_fmt_min(max(min(lefts), 0) // 60)}" if lefts and e["time"]["enabled"] else "")
                self.pc_store.append([key, e["name"], "felhasználó" if e["kind"] == "user" else "csoport",
                                      self.pc_summary(e["time"]), "be" if e["filter"] else "ki", st])
            if sel:
                for row in self.pc_store:
                    if row[0] == sel:
                        self.pc_tv.get_selection().select_iter(row.iter)
            flt = self.pc_policy.get("filter", {"provider": "cleanbrowsing", "block": []})
            self.pc_cb_prov.set_active(self.pc_prov_keys.index(flt["provider"]) if flt["provider"] in self.pc_prov_keys else 0)
            self.pc_tv_block.get_buffer().set_text("\n".join(flt.get("block", [])))
            admins = set()
            for gname in ("sudo", "adm"):
                try:
                    admins |= set(grp.getgrnam(gname).gr_mem)
                except KeyError:
                    pass
            risky = sorted(u for u in pc_effective(self.pc_policy) if u in admins)
            self.pc_warn.set_text(("⚠ Rendszergazdai joga van, ezért ki tudja kapcsolni a korlátokat: " + ", ".join(risky))
                                  if risky else "")
            self.pc_sens()

        def pc_selected_key(self):
            model, it = self.pc_tv.get_selection().get_selected()
            return model[it][0] if it else None

        def pc_sens(self):
            k = self.pc_selected_key()
            self.pc_b_edit.set_sensitive(bool(k))
            self.pc_b_del.set_sensitive(bool(k))

        def pc_refresh_labels(self):
            t_ok = pkg_ok("timekpr-next")
            t_act = gd_run(["systemctl", "is-active", "timekpr.service"], 10)[0] == 0
            self.pc_st_time.set_text("⚠ Időkorlát: a timekpr-next nincs telepítve." if not t_ok else
                                     ("● Időkorlát: a szolgáltatás fut." if t_act else
                                      "○ Időkorlát: telepítve van, de a szolgáltatás nem fut (az első profil alkalmazásakor elindul)."))
            tools = bool(sbin_which("nft") and sbin_which("dnsmasq"))
            f_act = gd_run(["systemctl", "is-active", PC_UNIT], 10)[0] == 0
            n = sum(1 for e in pc_effective(self.pc_policy).values() if e["filter"])
            self.pc_st_filter.set_text("⚠ Webszűrés: a szükséges programok nincsenek telepítve." if not tools else
                                       (f"● Webszűrés: aktív ({n} felhasználóra)." if f_act else
                                        "○ Webszűrés: ki van kapcsolva (nincs szűrt profil)."))

        # --- profilok
        def pc_find(self, key):
            for e in self.pc_policy.get("profiles", []):
                if f"{e['kind']}:{e['name']}" == key:
                    return e
            return None

        def pc_new(self, *_):
            e = self.pc_profile_dialog(None)
            if e:
                pol = copy.deepcopy(self.pc_policy)
                pol.setdefault("profiles", []).append(e)
                self.pc_apply(pol)

        def pc_edit(self, *_):
            k = self.pc_selected_key()
            cur = self.pc_find(k) if k else None
            if not cur:
                return
            e = self.pc_profile_dialog(cur)
            if e:
                pol = copy.deepcopy(self.pc_policy)
                pol["profiles"] = [e if (x["kind"], x["name"]) == (cur["kind"], cur["name"]) else x for x in pol["profiles"]]
                self.pc_apply(pol)

        def pc_delete(self, *_):
            k = self.pc_selected_key()
            cur = self.pc_find(k) if k else None
            if cur and self.confirm(f"Törlöd a(z) {cur['name']} profilt?\n\nA hozzá tartozó korlátozások megszűnnek: a "
                                    "felhasználó(k) újra korlátlanul használhatják a gépet."):
                pol = copy.deepcopy(self.pc_policy)
                pol["profiles"] = [x for x in pol["profiles"] if (x["kind"], x["name"]) != (cur["kind"], cur["name"])]
                self.pc_apply(pol)

        def pc_save_filter(self, *_):
            buf = self.pc_tv_block.get_buffer()
            lines = [x.strip() for x in buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False).splitlines() if x.strip()]
            pol = copy.deepcopy(self.pc_policy)
            pol["filter"] = {"provider": self.pc_prov_keys[max(self.pc_cb_prov.get_active(), 0)], "block": lines}
            self.pc_apply(pol)

        def pc_apply(self, policy):
            self.run_task([("pc_apply", {"policy": policy})], self.pc_done)

        def pc_query(self, *_):
            self.run_task([("pc_status", {})], self.pc_done)

        def pc_done(self, rc, msg, data):
            if rc == 0 and isinstance(data, dict):
                self.pc_policy = data.get("policy", self.pc_policy)
                self.pc_info = data.get("info", {})
            else:
                self.pc_policy = pc_load_safe()
            self.pc_render()
            self.pc_refresh_labels()

        def pc_on_show(self):
            self.pc_policy = pc_load_safe()
            self.pc_render()
            self.pc_refresh_labels()
            p = getattr(self.h, "p", None)
            if not self.pc_info and p is not None and p.poll() is None and shutil.which("timekpra"):
                self.pc_query()

        # --- szerkesztő ablak
        def pc_profile_dialog(self, prof):
            editing = prof is not None
            d, area = self.xp_dialog("Profil szerkesztése" if editing else "Új profil", "parental",
                                     "Az időkorlát és a webszűrés a mentés után azonnal érvénybe lép.", "Mentés")
            d.set_default_size(640, -1)
            top = Gtk.Grid(column_spacing=10, row_spacing=8)
            top.set_border_width(16)
            area.pack_start(top, False, False, 0)
            used = {(x["kind"], x["name"]) for x in self.pc_policy.get("profiles", [])}
            users = sorted(pc_regular_users())
            groups = sorted(g.gr_name for g in grp.getgrall() if g.gr_gid >= US_UID_MIN or g.gr_name == "users")
            rb_u = Gtk.RadioButton.new_with_label_from_widget(None, "Felhasználó")
            rb_g = Gtk.RadioButton.new_with_label_from_widget(rb_u, "Csoport")
            cb = Gtk.ComboBoxText()
            if editing:
                top.attach(Gtk.Label(label="Profil:", xalign=1), 0, 0, 1, 1)
                top.attach(Gtk.Label(label=f"{'felhasználó' if prof['kind'] == 'user' else 'csoport'}: {prof['name']}", xalign=0),
                           1, 0, 1, 1)
            else:
                kb = Gtk.Box(spacing=14)
                kb.pack_start(rb_u, False, False, 0)
                kb.pack_start(rb_g, False, False, 0)
                top.attach(Gtk.Label(label="Kire vonatkozzon:", xalign=1), 0, 0, 1, 1)
                top.attach(kb, 1, 0, 1, 1)
                top.attach(Gtk.Label(label="Név:", xalign=1), 0, 1, 1, 1)
                cb.set_hexpand(True)
                top.attach(cb, 1, 1, 1, 1)

                def fill(*_):
                    cb.remove_all()
                    kind = "user" if rb_u.get_active() else "group"
                    for n in (users if kind == "user" else groups):
                        if (kind, n) not in used:
                            cb.append_text(n)
                    cb.set_active(0)
                rb_u.connect("toggled", fill)
                fill()
            T = copy.deepcopy(prof["time"]) if editing else pc_default_time()
            nb = Gtk.Notebook()
            nb.set_border_width(8)
            area.pack_start(nb, True, True, 0)
            # --- időkorlát fül
            tv = Gtk.Box(orientation=V, spacing=8)
            tv.set_border_width(10)
            chk_t = Gtk.CheckButton(label="Időkorlát bekapcsolása")
            chk_t.set_active(T["enabled"])
            tv.pack_start(chk_t, False, False, 0)
            tbody = Gtk.Box(orientation=V, spacing=8)
            tv.pack_start(tbody, False, False, 0)

            def spins(minutes):
                sh = Gtk.SpinButton.new_with_range(0, 24, 1)
                sm = Gtk.SpinButton.new_with_range(0, 55, 5)
                sh.set_value(minutes // 60)
                sm.set_value(minutes % 60)
                return sh, sm
            day_w = []
            grid = Gtk.Grid(column_spacing=8, row_spacing=4)
            tbody.pack_start(Gtk.Label(label="Napi gépidő (a felhasználó ennyit használhatja a gépet naponta):", xalign=0), False, False, 0)
            tbody.pack_start(grid, False, False, 0)
            for i in range(7):
                dd = T["days"][str(i + 1)]
                c = Gtk.CheckButton(label=self.PC_DAY_NAMES[i])
                c.set_active(dd["on"])
                sh, sm = spins(dd["min"])
                grid.attach(c, 0, i, 1, 1)
                grid.attach(sh, 1, i, 1, 1)
                grid.attach(Gtk.Label(label="ó"), 2, i, 1, 1)
                grid.attach(sm, 3, i, 1, 1)
                grid.attach(Gtk.Label(label="p"), 4, i, 1, 1)
                day_w.append((c, sh, sm))

            def quick(label, idxs):
                row = Gtk.Box(spacing=6)
                sh, sm = spins(120)
                row.pack_start(Gtk.Label(label=label), False, False, 0)
                row.pack_start(sh, False, False, 0)
                row.pack_start(Gtk.Label(label="ó"), False, False, 0)
                row.pack_start(sm, False, False, 0)
                row.pack_start(Gtk.Label(label="p"), False, False, 0)

                def setall(*_):
                    for i in idxs:
                        day_w[i][0].set_active(True)
                        day_w[i][1].set_value(sh.get_value())
                        day_w[i][2].set_value(sm.get_value())
                row.pack_start(self.btn("Beállítás a napokra", setall), False, False, 0)
                return row
            tbody.pack_start(quick("Munkanapok (H–P):", range(0, 5)), False, False, 0)
            tbody.pack_start(quick("Hétvége (Szo–V):", range(5, 7)), False, False, 0)
            tbody.pack_start(Gtk.Label(label="Használható időszak (nem kötelező; ezen kívül a felhasználót kijelentkezteti):", xalign=0),
                             False, False, 0)
            win_w = {}
            for key, name in (("work", "Munkanapokon (H–P)"), ("weekend", "Hétvégén (Szo–V)")):
                w = T["window"][key]
                row = Gtk.Box(spacing=6)
                c = Gtk.CheckButton(label=name)
                c.set_active(w["on"])
                f = Gtk.SpinButton.new_with_range(0, 23, 1)
                f.set_value(w["from"])
                t = Gtk.SpinButton.new_with_range(1, 24, 1)
                t.set_value(w["to"])
                for x in (c, Gtk.Label(label="ekkortól:"), f, Gtk.Label(label="óra  eddig:"), t, Gtk.Label(label="óra")):
                    row.pack_start(x, False, False, 0)
                tbody.pack_start(row, False, False, 0)
                win_w[key] = (c, f, t)
            chk_t.connect("toggled", lambda *_: tbody.set_sensitive(chk_t.get_active()))
            tbody.set_sensitive(T["enabled"])
            nb.append_page(tv, Gtk.Label(label="Időkorlát"))
            # --- webszűrés fül
            fv = Gtk.Box(orientation=V, spacing=8)
            fv.set_border_width(10)
            chk_f = Gtk.CheckButton(label="Webes tartalomszűrés bekapcsolása ennél a profilnál")
            chk_f.set_active(bool(prof["filter"]) if editing else False)
            fv.pack_start(chk_f, False, False, 0)
            fv.pack_start(self.lab("A szűrt felhasználó csak a kiválasztott családbarát DNS-szolgáltatón és a tiltólistán keresztül érhet "
                                   "el weboldalakat. A szolgáltatást és a tiltólistát az oldal alján, a „Webszűrés beállításai” "
                                   "részben lehet megadni (minden szűrt felhasználóra közös)."), False, False, 0)
            nb.append_page(fv, Gtk.Label(label="Webszűrés"))
            err = Gtk.Label(xalign=0)
            err.set_line_wrap(True)
            err.set_margin_start(16)
            err.set_margin_end(16)
            area.pack_start(err, False, False, 4)
            d.show_all()
            while True:
                if d.run() != Gtk.ResponseType.OK:
                    d.destroy()
                    return None
                msg = ""
                if not editing and not cb.get_active_text():
                    msg = "Nincs több kiválasztható név."
                days = {}
                for i, (c, sh, sm) in enumerate(day_w):
                    mins = int(sh.get_value()) * 60 + int(sm.get_value())
                    if chk_t.get_active() and c.get_active() and not 5 <= mins <= 1440:
                        msg = f"{self.PC_DAY_NAMES[i]}: az idő 5 perc és 24 óra között lehet."
                    days[str(i + 1)] = {"on": c.get_active(), "min": max(5, min(1440, mins))}
                if not msg and chk_t.get_active() and not any(v["on"] for v in days.values()):
                    msg = "Legalább egy napot engedélyezni kell."
                window = {}
                for key, (c, f, t) in win_w.items():
                    fr, to = int(f.get_value()), int(t.get_value())
                    if not msg and chk_t.get_active() and c.get_active() and fr >= to:
                        msg = "A használható időszak kezdete előbb legyen, mint a vége."
                    window[key] = {"on": c.get_active(), "from": fr, "to": to}
                if msg:
                    err.set_markup(f'<span foreground="#b91c1c">⚠ {msg}</span>')
                    continue
                break
            if editing:
                kind, name = prof["kind"], prof["name"]
            else:
                kind, name = ("user" if rb_u.get_active() else "group"), cb.get_active_text()
            res = {"kind": kind, "name": name, "filter": chk_f.get_active(),
                   "time": {"enabled": chk_t.get_active(), "days": days, "window": window}}
            d.destroy()
            return res


        # ------------------------------------------------------ Időzítő (cron)
        TM_DAY_NAMES = ("Hétfő", "Kedd", "Szerda", "Csütörtök", "Péntek", "Szombat", "Vasárnap")
        TM_MODES = (("minute", "Percenként"), ("every_n", "Néhány percenként"), ("hourly", "Óránként"),
                    ("daily", "Naponta, vagy kiválasztott napokon"), ("monthly", "Havonta"),
                    ("reboot", "A gép indulásakor"), ("custom", "Egyéni (cron-kifejezés)"))

        def tm_two_digit(self, sp):
            sp.connect("output", lambda s: s.set_text("%02d" % int(s.get_value())) or True)
            return sp

        def page_timer(self):
            b = self.mk_page("Időzítő",
                             "Időzített feladatok grafikus szerkesztése (cron): rendszerszintű és felhasználói feladatok, "
                             "valamint a gép automatikus kikapcsolása. Az időpontok a gép helyi idejében értendők.")
            self.head(b, "Állapot")
            self.tm_st_cron = self.lab("")
            b.pack_start(self.tm_st_cron, False, False, 0)
            self.pkg_row(b, "Időzítő szolgáltatás (cron)",
                         "A feladatokat időben elindító szolgáltatás és az értesítések programja a Debian-tárolóból.", "cron",
                         [("pkg", {"action": "install", "pkgs": ["cron", "libnotify-bin"]})],
                         [("pkg", {"action": "remove", "pkgs": ["cron"]})])
            self.tm_data = {"cron": pkg_ok("cron"), "system": [], "users": {}}
            self.tm_loaded = False
            self.tm_me_jobs, self.tm_me_pre = [], []
            self.tm_me = pwd.getpwuid(os.getuid()).pw_name
            # --- sablon: a gép kikapcsolása
            self.head(b, "Sablon: a gép automatikus kikapcsolása")
            b.pack_start(self.lab("Pipáld be, add meg az időpontot és a napokat, majd kattints a „Sablon alkalmazása” gombra: "
                                  "ettől kezdve a gép a megadott időben magától kikapcsol. A kikapcsolás előtt a "
                                  "bejelentkezett felhasználók értesítést kapnak."), False, False, 0)
            self.tm_chk = Gtk.CheckButton(label="A gép automatikus kikapcsolása legyen bekapcsolva")
            b.pack_start(self.tm_chk, False, False, 0)
            trow = Gtk.Box(spacing=6)
            self.tm_hh = self.tm_two_digit(Gtk.SpinButton.new_with_range(0, 23, 1))
            self.tm_mm = self.tm_two_digit(Gtk.SpinButton.new_with_range(0, 59, 1))
            self.tm_hh.set_value(22)
            self.tm_warn = Gtk.SpinButton.new_with_range(0, 60, 1)
            self.tm_warn.set_value(5)
            for w in (Gtk.Label(label="Kikapcsolás időpontja:"), self.tm_hh, Gtk.Label(label=":"), self.tm_mm,
                      Gtk.Label(label="   Figyelmeztetés ennyi perccel előtte:"), self.tm_warn,
                      Gtk.Label(label="(0 = figyelmeztetés nélkül)")):
                trow.pack_start(w, False, False, 0)
            b.pack_start(trow, False, False, 0)
            drow = Gtk.Box(spacing=10)
            drow.pack_start(Gtk.Label(label="Napok:"), False, False, 0)
            self.tm_days = []
            for i, n in enumerate(self.TM_DAY_NAMES):
                c = Gtk.CheckButton(label=n)
                c.set_active(True)
                drow.pack_start(c, False, False, 0)
                self.tm_days.append(c)
            b.pack_start(drow, False, False, 0)

            def setdays(idxs):
                for i, c in enumerate(self.tm_days):
                    c.set_active(i in idxs)
            qrow = Gtk.Box(spacing=8)
            qrow.pack_start(self.btn("Minden nap", lambda *_: setdays(range(7))), False, False, 0)
            qrow.pack_start(self.btn("Munkanapok", lambda *_: setdays(range(5))), False, False, 0)
            qrow.pack_start(self.btn("Hétvége", lambda *_: setdays((5, 6))), False, False, 0)
            b.pack_start(qrow, False, False, 0)
            self.tm_tpl_state = self.lab("")
            b.pack_start(self.tm_tpl_state, False, False, 0)
            arow = Gtk.Box(spacing=8)
            arow.pack_start(self.btn("Sablon alkalmazása", self.tm_tpl_apply), False, False, 0)
            arow.pack_start(self.btn("Folyamatban lévő kikapcsolás megszakítása", self.tm_cancel), False, False, 0)
            b.pack_start(arow, False, False, 0)
            # --- időzített feladatok (grafikus crontab)
            self.head(b, "Időzített feladatok")
            b.pack_start(self.lab("A „Saját feladataim” a bejelentkezett felhasználó saját crontabja: ehhez nem kell rendszergazdai jelszó, "
                                  "a feladatok a saját jogaival futnak. A rendszerszintű feladatok bármelyik felhasználó nevében futhatnak "
                                  "(alapból root), a többi felhasználó crontabja is csak hitelesítéssel érhető el. A már meglévő, nem ezzel a "
                                  "programmal létrehozott sorok is láthatók és kezelhetők."), False, False, 0)
            srow = Gtk.Box(spacing=8)
            srow.pack_start(Gtk.Label(label="Terület:"), False, False, 0)
            self.tm_scope = Gtk.ComboBoxText()
            self.tm_scope_keys = ["me", "system"]
            self.tm_scope.append_text("Saját feladataim (rendszergazdai jelszó nélkül)")
            self.tm_scope.append_text("Rendszerszintű feladatok (hitelesítéssel)")
            self.tm_scope.set_active(0)
            self.tm_scope_h = self.tm_scope.connect("changed", lambda *_: self.tm_render())
            srow.pack_start(self.tm_scope, True, True, 0)
            self.tm_b_load = self.btn("Rendszerszintű és más felhasználók listája (hitelesítéssel)", self.tm_refresh)
            srow.pack_start(self.tm_b_load, False, False, 0)
            b.pack_start(srow, False, False, 0)
            self.tm_store = Gtk.ListStore(int, str, str, str, str, str, str)
            self.tm_tv, sw = self.pm_list_view(self.tm_store, [
                ("Be", 1, False, False, 1), ("Megnevezés", 2, False, True, 2), ("Mikor", 3, False, True, None),
                ("Cron", 6, False, False, 6), ("Futtató", 4, False, False, 4), ("Parancs", 5, False, True, 5)])
            self.tm_tv.get_selection().connect("changed", lambda *_: self.tm_sens())
            self.tm_tv.connect("row-activated", lambda *_: self.tm_edit())
            b.pack_start(sw, True, True, 0)
            bar = Gtk.Box(spacing=8)
            self.tm_b_new = self.btn("Új feladat…", self.tm_new)
            self.tm_b_edit = self.btn("Szerkesztés…", self.tm_edit)
            self.tm_b_toggle = self.btn("Be/ki kapcsolás", self.tm_toggle)
            self.tm_b_del = self.btn("Törlés…", self.tm_delete)
            for w in (self.tm_b_new, self.tm_b_edit, self.tm_b_toggle, self.tm_b_del):
                bar.pack_start(w, False, False, 0)
            b.pack_start(bar, False, False, 0)
            self.tm_me_load()
            self.tm_render()
            self.tm_refresh_labels()
            return b

        # --- állapot, megjelenítés
        def tm_refresh_labels(self):
            ok = pkg_ok("cron")
            act = gd_run(["systemctl", "is-active", "cron.service"], 10)[0] == 0
            self.tm_st_cron.set_text("⚠ Időzítő: a cron nincs telepítve (az első mentéskor magától telepítődik, vagy telepítsd itt)." if not ok else
                                     ("● Időzítő: a cron szolgáltatás fut." if act else
                                      "○ Időzítő: a cron telepítve van, de nem fut (az első mentéskor elindul)."))

        def tm_cur(self):
            i = max(self.tm_scope.get_active(), 0)
            key = self.tm_scope_keys[i] if i < len(self.tm_scope_keys) else "me"
            if key == "me":
                return "me", self.tm_me
            return ("system", "") if key == "system" else ("user", key.split(":", 1)[1])

        def tm_jobs(self):
            scope, user = self.tm_cur()
            if scope == "me":
                return self.tm_me_jobs
            return self.tm_data["system"] if scope == "system" else self.tm_data["users"].get(user, [])

        def tm_fill_scopes(self):
            scope, user = self.tm_cur()
            keep = scope if scope in ("me", "system") else "user:" + user
            self.tm_scope.handler_block(self.tm_scope_h)
            self.tm_scope.remove_all()
            self.tm_scope_keys = ["me", "system"]
            self.tm_scope.append_text("Saját feladataim (rendszergazdai jelszó nélkül)")
            self.tm_scope.append_text("Rendszerszintű feladatok (hitelesítéssel)")
            for u in self.tm_data["users"]:
                self.tm_scope_keys.append("user:" + u)
                self.tm_scope.append_text(f"Felhasználó: {u}")
            self.tm_scope.set_active(self.tm_scope_keys.index(keep) if keep in self.tm_scope_keys else 0)
            self.tm_scope.handler_unblock(self.tm_scope_h)

        def tm_render(self):
            sel = self.tm_selected()
            self.tm_store.clear()
            for i, j in enumerate(self.tm_jobs()):
                self.tm_store.append([i, "✔" if j["enabled"] else "—",
                                      j["name"] or ("(sablon)" if j.get("tpl") else ""),
                                      tm_describe(j["schedule"]), j.get("user", ""), j["command"], j["schedule"]])
            if sel is not None:
                for row in self.tm_store:
                    if row[0] == sel:
                        self.tm_tv.get_selection().select_iter(row.iter)
            self.tm_sens()

        def tm_selected(self):
            model, it = self.tm_tv.get_selection().get_selected()
            return model[it][0] if it else None

        def tm_sens(self):
            i = self.tm_selected()
            jobs = self.tm_jobs()
            have = i is not None and i < len(jobs)
            tpl = have and bool(jobs[i].get("tpl"))
            self.tm_b_edit.set_sensitive(have and not tpl)
            self.tm_b_toggle.set_sensitive(have)
            self.tm_b_del.set_sensitive(have)
            scope = self.tm_cur()[0]
            self.tm_b_new.set_sensitive(bool(shutil.which("crontab")) if scope == "me" else self.tm_loaded)

        def tm_sync_template(self):
            job = next((j for j in self.tm_data["system"] if str(j.get("tpl", "")).startswith("shutdown")), None)
            info = tm_tpl_parse(job["tpl"]) if job else None
            if not info:
                self.tm_chk.set_active(False)
                self.tm_tpl_state.set_text("○ A gép automatikus kikapcsolása jelenleg nincs élesítve.")
                return
            self.tm_chk.set_active(bool(job["enabled"]))
            self.tm_hh.set_value(info["hh"])
            self.tm_mm.set_value(info["mm"])
            self.tm_warn.set_value(info["warn"])
            for i, c in enumerate(self.tm_days):
                c.set_active(i + 1 in info["days"])
            when = tm_describe(tm_build("daily", mi=info["mm"], ho=info["hh"], days=info["days"]))
            w = f"; {info['warn']} perccel előtte figyelmeztet" if info["warn"] else ""
            self.tm_tpl_state.set_text((f"● Élesítve: a gép kikapcsol – {when}{w}." if job["enabled"] else
                                        f"○ Be van állítva ({when}), de ki van kapcsolva, nincs élesítve."))

        # --- műveletek
        def tm_refresh(self, *_):
            self.run_task([("timer_list", {})], self.tm_done)

        def tm_done(self, rc, msg, data):
            if rc == 0 and isinstance(data, dict) and "system" in data:
                self.tm_data, self.tm_loaded = data, True
                self.tm_b_load.set_label("Lista frissítése")
                self.tm_fill_scopes()
                self.tm_render()
                self.tm_sync_template()
            self.tm_refresh_labels()

        def tm_on_show(self):
            self.tm_me_load()
            self.tm_render()
            self.tm_refresh_labels()
            p = getattr(self.h, "p", None)
            if not self.tm_loaded and p is not None and p.poll() is None:
                self.tm_refresh()

        def tm_me_load(self):
            try:
                self.tm_me_pre, self.tm_me_jobs = tm_read_me()
            except RuntimeError:
                self.tm_me_pre, self.tm_me_jobs = [], []

        def tm_save(self, jobs):
            scope, user = self.tm_cur()
            if scope == "me":       # a saját crontab közvetlenül, hitelesítés nélkül írható
                try:
                    clean = [tm_clean_job(j, False) for j in jobs]
                    pre, _old = tm_read_me()
                    tm_write_me(pre, clean)
                except RuntimeError as e:
                    self.say(1, str(e))
                    return
                self.tm_me_load()
                self.tm_render()
                self.say(0, "A saját időzített feladataid mentve.")
                return
            self.run_task([("timer_save", {"scope": scope, "user": user, "jobs": jobs})], self.tm_done)

        def tm_new(self, *_):
            scope, _u = self.tm_cur()
            j = self.tm_job_dialog(None, scope == "system")
            if j:
                self.tm_save(list(self.tm_jobs()) + [j])

        def tm_edit(self, *_):
            i, jobs = self.tm_selected(), self.tm_jobs()
            if i is None or i >= len(jobs):
                return
            if jobs[i].get("tpl"):
                self.say(1, "Ezt a feladatot a „Sablon: a gép automatikus kikapcsolása” rész szerkeszti.")
                return
            scope, _u = self.tm_cur()
            j = self.tm_job_dialog(jobs[i], scope == "system")
            if j:
                new = list(jobs)
                new[i] = j
                self.tm_save(new)

        def tm_toggle(self, *_):
            i, jobs = self.tm_selected(), self.tm_jobs()
            if i is None or i >= len(jobs):
                return
            new = [dict(j) for j in jobs]
            new[i]["enabled"] = not new[i]["enabled"]
            self.tm_save(new)

        def tm_delete(self, *_):
            i, jobs = self.tm_selected(), self.tm_jobs()
            if i is None or i >= len(jobs):
                return
            label = jobs[i]["name"] or jobs[i]["command"][:50]
            if self.confirm(f"Törlöd ezt az időzített feladatot?\n\n{label}"):
                self.tm_save([j for k, j in enumerate(jobs) if k != i])

        def tm_tpl_apply(self, *_):
            days = [i + 1 for i, c in enumerate(self.tm_days) if c.get_active()]
            if self.tm_chk.get_active() and not days:
                self.say(1, "Legalább egy napot jelölj ki a kikapcsoláshoz.")
                return
            params = {"enabled": self.tm_chk.get_active(), "days": days or [1],
                      "time": f"{int(self.tm_hh.get_value()):02d}:{int(self.tm_mm.get_value()):02d}",
                      "warn": int(self.tm_warn.get_value())}
            self.run_task([("timer_template", params)], self.tm_done)

        def tm_cancel(self, *_):
            self.run_task([("timer_cancel", {})])

        # --- szerkesztő ablak
        def tm_job_dialog(self, job, system):
            editing = job is not None
            d, area = self.xp_dialog("Feladat szerkesztése" if editing else "Új időzített feladat", "timer",
                                     "Add meg, mit és mikor futtasson a gép.", "Mentés")
            d.set_default_size(660, -1)
            g = Gtk.Grid(column_spacing=10, row_spacing=8)
            g.set_border_width(16)
            area.pack_start(g, False, False, 0)
            name = Gtk.Entry()
            name.set_hexpand(True)
            name.set_placeholder_text("pl. Éjszakai mentés (nem kötelező)")
            cmd = Gtk.Entry()
            cmd.set_placeholder_text("pl. /usr/local/bin/mentes.sh")
            cmd.set_hexpand(True)
            r = 0
            g.attach(Gtk.Label(label="Megnevezés:", xalign=1), 0, r, 1, 1)
            g.attach(name, 1, r, 1, 1)
            r += 1
            g.attach(Gtk.Label(label="Parancs:", xalign=1), 0, r, 1, 1)
            g.attach(cmd, 1, r, 1, 1)
            r += 1
            who = Gtk.ComboBoxText()
            users = list(self.tm_data["users"]) or ["root"]
            if system:
                for u in users:
                    who.append_text(u)
                g.attach(Gtk.Label(label="Futtató felhasználó:", xalign=1), 0, r, 1, 1)
                g.attach(who, 1, r, 1, 1)
                r += 1
            mode_cb = Gtk.ComboBoxText()
            keys = [k for k, _t in self.TM_MODES]
            for _k, t in self.TM_MODES:
                mode_cb.append_text(t)
            g.attach(Gtk.Label(label="Mikor fusson:", xalign=1), 0, r, 1, 1)
            g.attach(mode_cb, 1, r, 1, 1)
            r += 1
            stack = Gtk.Stack()
            g.attach(stack, 1, r, 1, 1)
            r += 1

            def spin(lo, hi, val, two=False):
                s = Gtk.SpinButton.new_with_range(lo, hi, 1)
                s.set_value(val)
                return self.tm_two_digit(s) if two else s

            def rowbox(*ws):
                bx = Gtk.Box(spacing=6)
                for w in ws:
                    bx.pack_start(w, False, False, 0)
                return bx
            w_n, w_hmi = spin(2, 59, 15), spin(0, 59, 0)
            w_dh, w_dm = spin(0, 23, 8, True), spin(0, 59, 0, True)
            w_mdom, w_mh, w_mm = spin(1, 31, 1), spin(0, 23, 8, True), spin(0, 59, 0, True)
            w_days = [Gtk.CheckButton(label=n) for n in self.TM_DAY_NAMES]
            for c in w_days:
                c.set_active(True)
            w_expr = Gtk.Entry()
            w_expr.set_placeholder_text("perc óra nap hónap hét-napja, pl. 30 2 * * 1-5")
            w_expr.set_hexpand(True)
            stack.add_named(Gtk.Label(label="Minden percben lefut.", xalign=0), "minute")
            stack.add_named(rowbox(Gtk.Label(label="Ennyi percenként:"), w_n, Gtk.Label(label="perc")), "every_n")
            stack.add_named(rowbox(Gtk.Label(label="Minden órában, ennyi perckor:"), w_hmi), "hourly")
            dv = Gtk.Box(orientation=V, spacing=6)
            dv.pack_start(rowbox(*w_days), False, False, 0)
            dv.pack_start(rowbox(Gtk.Label(label="Időpont:"), w_dh, Gtk.Label(label=":"), w_dm), False, False, 0)
            stack.add_named(dv, "daily")
            mv = Gtk.Box(orientation=V, spacing=6)
            mv.pack_start(rowbox(Gtk.Label(label="A hónap"), w_mdom, Gtk.Label(label=". napján (a rövidebb hónapokban kimarad)")),
                          False, False, 0)
            mv.pack_start(rowbox(Gtk.Label(label="Időpont:"), w_mh, Gtk.Label(label=":"), w_mm), False, False, 0)
            stack.add_named(mv, "monthly")
            stack.add_named(Gtk.Label(label="Egyszer fut le, amikor a gép elindul.", xalign=0), "reboot")
            stack.add_named(w_expr, "custom")
            prev = Gtk.Label(xalign=0)
            prev.set_line_wrap(True)
            area.pack_start(prev, False, False, 4)
            err = Gtk.Label(xalign=0)
            err.set_line_wrap(True)
            err.set_margin_start(16)
            err.set_margin_end(16)
            area.pack_start(err, False, False, 4)

            def current():
                mode = keys[max(mode_cb.get_active(), 0)]
                return tm_build(mode, n=w_n.get_value(), mi=(w_hmi.get_value() if mode == "hourly" else
                                                             w_dm.get_value() if mode == "daily" else w_mm.get_value()),
                                ho=(w_dh.get_value() if mode == "daily" else w_mh.get_value()),
                                days=[i + 1 for i, c in enumerate(w_days) if c.get_active()] or [1],
                                dom=w_mdom.get_value(), expr=w_expr.get_text())

            def update(*_):
                mode = keys[max(mode_cb.get_active(), 0)]
                stack.set_visible_child_name(mode)
                try:
                    e = tm_check_schedule(current())
                    prev.set_markup(f"Időzítés: <b>{GLib.markup_escape_text(tm_describe(e))}</b>   (cron: <tt>{GLib.markup_escape_text(e)}</tt>)")
                except RuntimeError as ex:
                    prev.set_markup(f'<span foreground="#b91c1c">⚠ {GLib.markup_escape_text(str(ex))}</span>')
            mode_cb.connect("changed", update)
            for w in (w_n, w_hmi, w_dh, w_dm, w_mdom, w_mh, w_mm):
                w.connect("value-changed", update)
            for c in w_days:
                c.connect("toggled", update)
            w_expr.connect("changed", update)
            # kezdőértékek
            if editing:
                name.set_text(job["name"])
                cmd.set_text(job["command"])
                if system and job.get("user") in users:
                    who.set_active(users.index(job["user"]))
                mode, p = tm_detect(job["schedule"])
                mode_cb.set_active(keys.index(mode))
                if mode == "every_n":
                    w_n.set_value(p["n"])
                elif mode == "hourly":
                    w_hmi.set_value(p["mi"])
                elif mode == "daily":
                    w_dh.set_value(p["ho"])
                    w_dm.set_value(p["mi"])
                    for i, c in enumerate(w_days):
                        c.set_active(i + 1 in p["days"])
                elif mode == "monthly":
                    w_mdom.set_value(p["dom"])
                    w_mh.set_value(p["ho"])
                    w_mm.set_value(p["mi"])
                elif mode == "custom":
                    w_expr.set_text(p["expr"])
            else:
                mode_cb.set_active(keys.index("daily"))
                if system:
                    who.set_active(users.index("root") if "root" in users else 0)
            d.show_all()
            update()
            while True:
                if d.run() != Gtk.ResponseType.OK:
                    d.destroy()
                    return None
                msg = ""
                c = cmd.get_text().strip()
                if not c:
                    msg = "A parancs nem lehet üres."
                elif len(name.get_text().strip()) > 80:
                    msg = "A megnevezés legfeljebb 80 karakter lehet."
                try:
                    sched = tm_check_schedule(current())
                except RuntimeError as ex:
                    msg = msg or str(ex)
                if msg:
                    err.set_markup(f'<span foreground="#b91c1c">⚠ {GLib.markup_escape_text(msg)}</span>')
                    continue
                break
            res = {"name": name.get_text().strip(), "schedule": sched, "command": c,
                   "user": (who.get_active_text() or "root") if system else "",
                   "enabled": job["enabled"] if editing else True, "tpl": ""}
            d.destroy()
            return res


        # ------------------------------------------------ UPDATE modul
        UPD_STATUS_TXT = {"done": "Telepítve", "new": "Új, függőben", "changed": "Módosult, függőben",
                          "failed": "Korábban hibás, függőben",
                          "nosig": "Nincs aláírás, nem futtatható"}

        def page_upd_scripts(self):
            b = self.mk_page(UPD_TITLE,
                             "A GitHub-tároló update mappájából letölti a frissítéseket (bash scripteket), és root jogokkal "
                             "lefuttatja azokat, amelyek ezen a gépen még nem futottak le.")
            self.pkg_row(b, "GPG (aláírás-ellenőrzés)",
                         "A scriptek aláírását ellenőrző program a Debian-tárolóból; a futtatás előtt magától is települ.", "gpg",
                         [("pkg", {"action": "install", "pkgs": ["gpg"]})],
                         [("pkg", {"action": "remove", "pkgs": ["gpg"]})])
            self.upd_info = self.lab("")
            b.pack_start(self.upd_info, False, False, 0)
            self.upd_items, self.upd_checked_once, self.upd_checking = [], False, False
            self.upd_store = Gtk.ListStore(str, str, str, str, str, str, str)
            self.upd_tv, sw = self.pm_list_view(self.upd_store, [
                ("Frissítés", 0, False, True, 0), ("Állapot", 1, False, False, 1), ("Verzió", 2, False, False, 2),
                ("Méret", 3, False, False, None), ("Utolsó futás", 4, False, False, 4)])
            self.upd_tv.get_selection().set_mode(Gtk.SelectionMode.MULTIPLE)
            b.pack_start(sw, True, True, 0)
            row = Gtk.Box(spacing=8)
            row.pack_start(self.btn("Frissítések keresése", lambda *_: self.upd_check()), False, False, 0)
            row.pack_start(self.btn("Függő frissítések végrehajtása", self.upd_run_pending), False, False, 0)
            b.pack_start(row, False, False, 0)
            row2 = Gtk.Box(spacing=8)
            row2.pack_start(self.btn("Kijelöltek újrafuttatása", self.upd_run_selected), False, False, 0)
            row2.pack_start(self.btn("Kijelöltek megjelölése elvégzettnek (futtatás nélkül)", self.upd_mark_selected),
                            False, False, 0)
            b.pack_start(row2, False, False, 0)
            b.pack_start(self.lab(f"Felület nélkül, rendszerszinten (pl. az Időzítőből) így futtatható a függő frissítések "
                                  f"végrehajtása: {APP_NAME} --run-updates"), False, False, 0)
            return b

        def upd_on_show(self):
            self.upd_render()
            if not self.upd_checked_once:
                self.upd_check()

        def upd_render(self):
            st = upd_state()
            self.upd_cls = upd_classify(self.upd_items, st)
            self.upd_store.clear()
            for it in self.upd_cls:
                self.upd_store.append([it["name"], self.UPD_STATUS_TXT[it["status"]], it["sha"][:8],
                                       f"{it['size']} B", it["when"], it["sha"], it["status"]])
            pend = sum(1 for i in self.upd_cls if i["pending"])
            if not self.upd_checked_once:
                self.upd_info.set_text("A lista még nincs lekérve.")
            else:
                nos = sum(1 for i in self.upd_cls if i["status"] == "nosig")
                self.upd_info.set_text(f"{len(self.upd_cls)} frissítés a tárolóban, ebből {pend} függőben"
                                       + (f", {nos} aláírás nélkül (nem futtatható)." if nos else "."))

        def upd_check(self):
            if self.upd_checking:
                return
            self.upd_checking = True
            self.status.set_text("Frissítések keresése…")
            cache = os.path.expanduser(f"~/.cache/{APP_NAME}/update-listing.json")

            def work():
                try:
                    res, err = upd_list(cache), None
                except RuntimeError as e:
                    res, err = None, str(e)
                GLib.idle_add(self.upd_checked, res, err)
            threading.Thread(target=work, daemon=True).start()

        def upd_checked(self, items, err):
            self.upd_checking = False
            if err:
                self.say(1, err)
            else:
                self.upd_items, self.upd_checked_once = items, True
                self.say(0, "A lista frissítve.")
            self.upd_render()
            return False

        def upd_sel(self):
            model, paths = self.upd_tv.get_selection().get_selected_rows()
            return [{"name": model[p][0], "sha": model[p][5]} for p in paths]

        def upd_pending(self):
            return [{"name": i["name"], "sha": i["sha"]} for i in getattr(self, "upd_cls", []) if i["pending"]]

        def upd_names(self, items):
            return "\n".join(f"  {i['name']}" for i in items[:15]) + (f"\n  … és még {len(items) - 15}" if len(items) > 15 else "")

        def upd_run(self, items, what):
            if not items:
                self.say(1, "Nincs kiválasztott vagy függőben lévő frissítés.")
                return
            if self.confirm(f"{what} root jogokkal lefut ({len(items)} db), előtte a GPG-aláírásuk ellenőrzése megtörténik:"
                            f"\n\n{self.upd_names(items)}"):
                self.run_task([("upd_run", {"items": items})], self.upd_after)

        def upd_run_pending(self, *_):
            self.upd_run(self.upd_pending(), "A függőben lévő frissítések")

        def upd_run_selected(self, *_):
            self.upd_run(self.upd_sel(), "A kijelölt frissítések")

        def upd_mark_selected(self, *_):
            items = self.upd_sel()
            if not items:
                self.say(1, "Jelölj ki legalább egy frissítést a listában.")
                return
            if self.confirm(f"Megjelölöd elvégzettnek, futtatás nélkül ({len(items)} db)?\n\n{self.upd_names(items)}"):
                self.run_task([("upd_mark", {"items": items})], self.upd_after)

        def upd_after(self, rc, msg, data):
            self.upd_render()

        # ------------------------------------------------ Posztkvantum-titkosítás (ML-KEM + AES-256-GCM)
        def pq_run(self, title, work):
            """work(progress, cancel, log) -> üzenet. Folyamatjelzős, megszakítható ablak. Visszatér: {"msg"|"err": ...}."""
            d, area = self.xp_dialog(title, "crypto", "", "OK")
            box = Gtk.Box(orientation=V, spacing=10)
            box.set_border_width(18)
            lbl = Gtk.Label(label="Folyamatban… A művelet megszakítható, ilyenkor semmilyen részleges fájl nem marad hátra.", xalign=0)
            lbl.set_line_wrap(True)
            lbl.set_max_width_chars(58)
            pb = Gtk.ProgressBar()
            pb.set_show_text(True)
            box.pack_start(lbl, False, False, 0)
            box.pack_start(pb, False, False, 0)
            area.pack_start(box, True, True, 0)
            d.show_all()
            d.get_widget_for_response(Gtk.ResponseType.OK).hide()
            cancel, result, state, alive = threading.Event(), {}, {"done": 0, "total": 0}, {"v": True}

            def progress(done, total):
                state["done"], state["total"] = done, total

            def worker():
                try:
                    result["msg"] = work(progress, cancel, lambda m: GLib.idle_add(self.log, m))
                except PqError as e:
                    result["err"] = str(e)
                except Exception as e:  # noqa: BLE001
                    result["err"] = f"Váratlan hiba ({type(e).__name__})."

                def close():
                    if alive["v"]:
                        d.response(Gtk.ResponseType.OK)
                    return False
                GLib.idle_add(close)

            def tick():
                if not alive["v"]:
                    return False
                if state["total"] > 0:
                    pb.set_fraction(min(1.0, state["done"] / state["total"]))
                    pb.set_text(f"{state['done'] / 1048576:.1f} / {state['total'] / 1048576:.1f} MiB")
                else:
                    pb.pulse()
                return True
            GLib.timeout_add(150, tick)
            th = threading.Thread(target=worker, daemon=True)
            th.start()
            resp = d.run()
            alive["v"] = False
            if resp != Gtk.ResponseType.OK:
                cancel.set()
                th.join(15)
            d.destroy()
            if "msg" not in result and "err" not in result:
                result["err"] = "A művelet megszakítva."
            return result

        def pq_report(self, result, ok_prefix=""):
            if "err" in result:
                self.say(1, result["err"])
            else:
                self.say(0, ok_prefix + result["msg"])

        def cr_tab_pq(self):
            v = Gtk.Box(orientation=V, spacing=8)
            v.set_border_width(10)
            self.pq_ok = False
            self.pq_stat = self.lab("A posztkvantum modul állapota: ellenőrzés…")
            v.pack_start(self.pq_stat, False, False, 0)
            bar = Gtk.Box(spacing=8)
            self.pq_b_setup = self.btn("Posztkvantum modul telepítése / frissítése", self.pq_setup)
            self.pq_b_check = self.btn("Újraellenőrzés (önteszt)", lambda *_: self.pq_refresh())
            bar.pack_start(self.pq_b_setup, False, False, 0)
            bar.pack_start(self.pq_b_check, False, False, 0)
            v.pack_start(bar, False, False, 0)
            v.pack_start(self.lab("Szabványos ML-KEM (NIST FIPS 203) kulcsegységesítés, AES-256-GCM adattitkosítás és ML-DSA (NIST FIPS 204) digitális aláírás. Fájlokat és "
                                  "mappákat titkosít egy vagy több címzett nyilvános kulcsára és/vagy jelszóval; a nagy fájlokat "
                                  "darabolva dolgozza fel, a visszafejtés a teljes fájl hitelesítése után hozza létre a kimenetet."),
                         False, False, 0)
            nb = Gtk.Notebook()
            nb.append_page(self.pq_tab_encrypt(), Gtk.Label(label="Titkosítás"))
            nb.append_page(self.pq_tab_decrypt(), Gtk.Label(label="Visszafejtés"))
            nb.append_page(self.pq_tab_sign(), Gtk.Label(label="Aláírás"))
            nb.append_page(self.pq_tab_verify(), Gtk.Label(label="Aláírás ellenőrzése"))
            nb.append_page(self.pq_tab_keys(), Gtk.Label(label="Kulcsok"))
            nb.append_page(self.pq_tab_info(), Gtk.Label(label="Biztonsági információ"))
            v.pack_start(nb, True, True, 0)
            self.pq_recips = []
            self.pq_refresh()
            return v

        def pq_refresh(self):
            self.pq_stat.set_text("A posztkvantum modul állapota: ellenőrzés…")

            def worker():
                GLib.idle_add(self.pq_apply_status, pq_status())
            threading.Thread(target=worker, daemon=True).start()

        def pq_apply_status(self, st):
            self.pq_ok = st["ok"]
            if st["ok"]:
                self.pq_stat.set_text(f"● Posztkvantum modul: kész (pyca/cryptography {st['version']}), az önteszt sikeres "
                                      f"({len(st['checks'])} ellenőrzés: HKDF és AES-256-GCM tesztvektorok, ML-KEM-768/1024, ML-DSA-44/65/87, Argon2id).")
            else:
                self.pq_stat.set_text("⚠ Posztkvantum modul: " + st["msg"])
            for w in (self.pq_b_enc, self.pq_b_dec, self.pq_b_gen, self.pq_b_chpw, self.pq_b_sign, self.pq_b_verify, self.pq_b_sgen):
                w.set_sensitive(st["ok"])
            return False

        def pq_setup(self, *_):
            if self.confirm("Telepítem a posztkvantum modult?\n\nA program letölti a pyca/cryptography 50.0.2 és a cffi 2.0.0 "
                            "csomagot a PyPI fájlszerveréről (files.pythonhosted.org), ellenőrzi a beépített SHA-256 összegüket, és "
                            f"a {PQ_LIB} mappába telepíti. A rendszer saját csomagjait nem módosítja."):
                self.run_task([("pq_setup", {})], lambda rc, *_: self.pq_after_setup(rc))

        def pq_after_setup(self, rc):
            self.pq_refresh()
            if rc == 0:
                return
            return

        # --- titkosítás
        def pq_tab_encrypt(self):
            v = Gtk.Box(orientation=V, spacing=8)
            v.set_border_width(10)
            g = Gtk.Grid(column_spacing=10, row_spacing=8)
            v.pack_start(g, False, False, 0)
            self.pq_e_file = Gtk.RadioButton.new_with_label_from_widget(None, "Fájl")
            self.pq_e_dir = Gtk.RadioButton.new_with_label_from_widget(self.pq_e_file, "Mappa")
            kb = Gtk.Box(spacing=14)
            kb.pack_start(self.pq_e_file, False, False, 0)
            kb.pack_start(self.pq_e_dir, False, False, 0)
            g.attach(Gtk.Label(label="Mit titkosítsunk:", xalign=1), 0, 0, 1, 1)
            g.attach(kb, 1, 0, 1, 1)
            self.pq_e_src = Gtk.Entry()

            def browse_src(*_):
                p = self.ag_choose("Titkosítandó " + ("fájl" if self.pq_e_file.get_active() else "mappa"),
                                   "open" if self.pq_e_file.get_active() else "dir")
                if p:
                    self.pq_e_src.set_text(p)
            row = Gtk.Box(spacing=6)
            row.pack_start(self.pq_e_src, True, True, 0)
            row.pack_start(self.btn("Tallózás…", browse_src), False, False, 0)
            row.set_hexpand(True)
            g.attach(Gtk.Label(label="Elérési út:", xalign=1), 0, 1, 1, 1)
            g.attach(row, 1, 1, 1, 1)
            self.pq_r_store = Gtk.ListStore(str, str, str, str)
            self.pq_r_tv, rsw = self.pm_list_view(self.pq_r_store, [
                ("Név", 0, False, False, 0), ("Algoritmus", 1, False, False, 1), ("Ujjlenyomat", 2, False, True, None),
                ("Fájl", 3, False, True, None)])
            rsw.set_min_content_height(110)
            rbox = Gtk.Box(orientation=V, spacing=4)
            rbox.pack_start(rsw, True, True, 0)
            rbar = Gtk.Box(spacing=6)
            rbar.pack_start(self.btn("Nyilvános kulcs hozzáadása…", self.pq_add_recip), False, False, 0)
            rbar.pack_start(self.btn("Eltávolítás", self.pq_del_recip), False, False, 0)
            rbox.pack_start(rbar, False, False, 0)
            rbox.set_hexpand(True)
            g.attach(Gtk.Label(label="Címzettek\n(nyilvános kulcsok):", xalign=1), 0, 2, 1, 1)
            g.attach(rbox, 1, 2, 1, 1)
            self.pq_e_usepw = Gtk.CheckButton(label="Jelszóval is feloldható legyen (Argon2id)")
            g.attach(self.pq_e_usepw, 1, 3, 1, 1)
            self.pq_e_pw1, self.pq_e_pw2 = Gtk.Entry(), Gtk.Entry()
            for e in (self.pq_e_pw1, self.pq_e_pw2):
                e.set_visibility(False)
            self.pq_e_pw1.set_placeholder_text(f"legalább {PQ_MIN_PASS} karakter")
            for r, (t, w) in enumerate((("Jelszó:", self.pq_e_pw1), ("Jelszó még egyszer:", self.pq_e_pw2)), start=4):
                g.attach(Gtk.Label(label=t, xalign=1), 0, r, 1, 1)
                w.set_hexpand(True)
                g.attach(w, 1, r, 1, 1)

            def usepw_changed(*_):
                on = self.pq_e_usepw.get_active()
                self.pq_e_pw1.set_sensitive(on)
                self.pq_e_pw2.set_sensitive(on)
            self.pq_e_usepw.connect("toggled", usepw_changed)
            usepw_changed()
            self.pq_e_out = Gtk.Entry()
            self.ag_path_row(g, 6, "Kimeneti fájl", self.pq_e_out, "save", "üresen hagyva: a forrás neve + .pqenc")
            self.pq_b_enc = self.btn("Titkosítás", self.pq_encrypt)
            v.pack_start(self.pq_b_enc, False, False, 0)
            v.pack_start(self.lab("A kimeneti fájl csak a teljes feldolgozás sikeres lezárása után jön létre; meglévő fájlt a program "
                                  "nem ír felül. A fájlnevet a titkosított fájl nem tartalmazza."), False, False, 0)
            return v

        def pq_add_recip(self, *_):
            files = self.cr_pick_file("Nyilvános kulcsfájl (.pqpub)", multiple=True)
            for f in files or []:
                try:
                    k = pq_read_pub(f)
                except PqError as e:
                    self.say(1, f"{os.path.basename(f)}: {e}")
                    continue
                if any(r["fp"] == k["fp"] for r in self.pq_recips):
                    continue
                k["path"] = f
                self.pq_recips.append(k)
                self.pq_r_store.append([k["name"], k["kem"], pq_fp_text(k["fp"]), os.path.basename(f)])

        def pq_del_recip(self, *_):
            model, it = self.pq_r_tv.get_selection().get_selected()
            if it:
                fp = model[it][2]
                self.pq_recips = [r for r in self.pq_recips if pq_fp_text(r["fp"]) != fp]
                model.remove(it)

        def pq_encrypt(self, *_):
            src = self.pq_e_src.get_text().strip()
            usepw = self.pq_e_usepw.get_active()
            p1, p2 = self.pq_e_pw1.get_text(), self.pq_e_pw2.get_text()
            msg = ""
            if not src:
                msg = "Add meg a titkosítandó fájl vagy mappa útvonalát."
            elif not self.pq_recips and not usepw:
                msg = "Adj meg legalább egy címzettet (nyilvános kulcsot), vagy kapcsold be a jelszavas feloldást."
            elif usepw and p1 != p2:
                msg = "A két jelszó nem egyezik."
            if msg:
                self.say(1, msg)
                return
            out = self.pq_e_out.get_text().strip() or (src.rstrip("/") + ".pqenc")
            recips = list(self.pq_recips)
            pw = p1 if usepw else None
            self.pq_e_pw1.set_text("")
            self.pq_e_pw2.set_text("")
            res = self.pq_run("Titkosítás", lambda progress, cancel, log: "Titkosítva: " + pq_encrypt(
                src, out, recipients=recips, password=pw, progress=progress, log=log, cancel=cancel))
            self.pq_report(res)

        # --- visszafejtés
        def pq_tab_decrypt(self):
            v = Gtk.Box(orientation=V, spacing=8)
            v.set_border_width(10)
            g = Gtk.Grid(column_spacing=10, row_spacing=8)
            v.pack_start(g, False, False, 0)
            self.pq_d_src = Gtk.Entry()
            self.ag_path_row(g, 0, "Titkosított fájl", self.pq_d_src, "open", "/elérési/út/fajl.pqenc")
            self.pq_d_info = Gtk.Label(xalign=0)
            self.pq_d_info.set_line_wrap(True)
            g.attach(self.pq_d_info, 1, 1, 1, 1)
            self.pq_d_kind = "file"
            self.pq_d_src.connect("changed", self.pq_d_inspect)
            self.pq_d_key_rb = Gtk.RadioButton.new_with_label_from_widget(None, "Titkos kulcsfájllal")
            self.pq_d_pw_rb = Gtk.RadioButton.new_with_label_from_widget(self.pq_d_key_rb, "A fájl jelszavával")
            mb = Gtk.Box(spacing=14)
            mb.pack_start(self.pq_d_key_rb, False, False, 0)
            mb.pack_start(self.pq_d_pw_rb, False, False, 0)
            g.attach(Gtk.Label(label="Mód:", xalign=1), 0, 2, 1, 1)
            g.attach(mb, 1, 2, 1, 1)
            self.pq_d_key = Gtk.Entry()
            self.pq_d_keyrow = self.ag_path_row(g, 3, "Titkos kulcsfájl", self.pq_d_key, "open", "/elérési/út/kulcs.pqkey", remember="pq")
            self.pq_d_pw = Gtk.Entry()
            self.pq_d_pw.set_visibility(False)
            self.pq_d_pwlbl = Gtk.Label(label="Kulcs jelszava:", xalign=1)
            g.attach(self.pq_d_pwlbl, 0, 4, 1, 1)
            self.pq_d_pw.set_hexpand(True)
            g.attach(self.pq_d_pw, 1, 4, 1, 1)

            def mode_changed(*_):
                key = self.pq_d_key_rb.get_active()
                self.pq_d_keyrow.set_sensitive(key)
                self.pq_d_pwlbl.set_text("Kulcs jelszava:" if key else "Fájl jelszava:")
            self.pq_d_key_rb.connect("toggled", mode_changed)
            mode_changed()
            self.pq_d_out = Gtk.Entry()
            self.pq_d_out.set_placeholder_text("üresen hagyva: a titkosított fájl mellé")
            orow = Gtk.Box(spacing=6)
            orow.pack_start(self.pq_d_out, True, True, 0)

            def browse_out(*_):
                p = (self.ag_choose("Célmappa", "dir") if self.pq_d_kind == "tar"
                     else self.ag_choose("Kimeneti fájl", "save", self.pq_default_out()))
                if p:
                    self.pq_d_out.set_text(p)
            orow.pack_start(self.btn("Tallózás…", browse_out), False, False, 0)
            orow.set_hexpand(True)
            g.attach(Gtk.Label(label="Kimenet (fájl vagy célmappa):", xalign=1), 0, 5, 1, 1)
            g.attach(orow, 1, 5, 1, 1)
            self.pq_d_over = Gtk.CheckButton(label="Meglévő célfájl felülírása (csak sikeres, ellenőrzött visszafejtés után cserélődik)")
            g.attach(self.pq_d_over, 1, 6, 1, 1)
            self.pq_b_dec = self.btn("Visszafejtés", self.pq_decrypt)
            v.pack_start(self.pq_b_dec, False, False, 0)
            v.pack_start(self.lab("Hibás, csonka vagy módosított fájlt a program nem fogad el: ilyenkor semmilyen részlegesen "
                                  "visszafejtett fájl vagy mappa nem marad hátra."), False, False, 0)
            return v

        def pq_default_out(self):
            src = self.pq_d_src.get_text().strip()
            return src[:-6] if src.endswith(".pqenc") else (src + ".dec" if src else None)

        def pq_d_inspect(self, *_):
            src = self.pq_d_src.get_text().strip()
            self.pq_d_kind = "file"
            if not src or not os.path.isfile(src):
                self.pq_d_info.set_text("")
                return
            try:
                inf = pq_inspect(src)
            except PqError as e:
                self.pq_d_info.set_text(f"⚠ {e}")
                return
            self.pq_d_kind = inf["payload"]
            kids = ", ".join(f"{r['kem']} (azonosító {r['kid'][:8]}…)" for r in inf["recipients"]) or "nincs"
            self.pq_d_info.set_text(f"Tartalom: {'mappa' if inf['payload'] == 'tar' else 'fájl'} · kulcsos címzettek: {kids} · "
                                    f"jelszóval is feloldható: {'igen' if inf['password'] else 'nem'}. (A fejléc hitelességét a "
                                    "visszafejtés ellenőrzi.)")
            self.pq_d_out.set_placeholder_text("üresen hagyva: a titkosított fájl mellé" if inf["payload"] == "tar"
                                               else "üresen hagyva: a fájl neve .pqenc nélkül")

        def pq_decrypt(self, *_):
            src = self.pq_d_src.get_text().strip()
            key_mode = self.pq_d_key_rb.get_active()
            key, pw = self.pq_d_key.get_text().strip(), self.pq_d_pw.get_text()
            msg = ""
            if not src:
                msg = "Add meg a visszafejtendő fájl útvonalát."
            elif key_mode and not key:
                msg = "Add meg a titkos kulcsfájlt."
            elif not pw:
                msg = "Add meg a jelszót."
            if msg:
                self.say(1, msg)
                return
            out = self.pq_d_out.get_text().strip()
            if not out:
                out = os.path.dirname(src) if self.pq_d_kind == "tar" else (self.pq_default_out() or "")
            over = self.pq_d_over.get_active()
            self.pq_d_pw.set_text("")
            res = self.pq_run("Visszafejtés", lambda progress, cancel, log: "Visszafejtve: " + pq_decrypt(
                src, out, priv_path=key if key_mode else None, key_password=pw if key_mode else None,
                file_password=None if key_mode else pw, overwrite=over, progress=progress, log=log, cancel=cancel))
            self.pq_report(res)

        # --- kulcsok
        def pq_tab_keys(self):
            v = Gtk.Box(orientation=V, spacing=8)
            v.set_border_width(10)
            v.pack_start(self.lab("A kulcspár két részből áll: a titkos kulcsfájlt (.pqkey) a program jelszóval védve tárolja, és senkinek "
                                  "nem szabad odaadni; a nyilvános kulcsot (.pqpub) szabadon megoszthatod: aki ezzel titkosít neked, "
                                  "azt csak a te titkos kulcsod és jelszavad fejti vissza. A titkos kulcs és a jelszó nélkül az adatok "
                                  "nem állíthatók vissza, ezért készíts biztonsági mentést a kulcsfájlról. Aláíráshoz külön aláíró kulcspár (.pqskey és "
                                  ".pqspub) szolgál; az „Új kulcspár” a titkosításhoz való."), False, False, 0)
            bar = Gtk.Box(spacing=8)
            self.pq_b_gen = self.btn("Új kulcspár készítése…", self.pq_keygen)
            self.pq_b_show = self.btn("Kulcs adatai…", self.pq_keyinfo)
            self.pq_b_sgen = self.btn("Új aláíró kulcspár készítése…", self.pq_sgen)
            self.pq_b_chpw = self.btn("Titkos kulcs jelszavának módosítása…", self.pq_chpw)
            for w in (self.pq_b_gen, self.pq_b_sgen, self.pq_b_show, self.pq_b_chpw):
                bar.pack_start(w, False, False, 0)
            v.pack_start(bar, False, False, 0)
            return v

        def pq_show(self, title, text):
            d, area = self.xp_dialog(title, "crypto", "", "OK")
            box = Gtk.Box(orientation=V, spacing=10)
            box.set_border_width(18)
            l = Gtk.Label(label=text, xalign=0)
            l.set_selectable(True)
            l.set_line_wrap(True)
            l.set_max_width_chars(70)
            box.pack_start(l, False, False, 0)
            area.pack_start(box, True, True, 0)
            d.show_all()
            d.get_widget_for_response(Gtk.ResponseType.CANCEL).hide()
            d.run()
            d.destroy()

        def pq_keygen(self, *_):
            d, area = self.xp_dialog("Új posztkvantum kulcspár", "crypto", "A titkos kulcs jelszóval védve kerül a fájlba (Argon2id + AES-256-GCM).", "Létrehozás")
            d.set_default_size(560, -1)
            g = Gtk.Grid(column_spacing=10, row_spacing=8)
            g.set_border_width(16)
            area.pack_start(g, True, True, 0)
            e_name = Gtk.Entry()
            e_name.set_placeholder_text("pl. Anna munkahelyi kulcsa")
            cb = Gtk.ComboBoxText()
            kems = [1, 2]
            cb.append_text("ML-KEM-768 (NIST 3. biztonsági kategória, ajánlott alapértelmezés)")
            cb.append_text("ML-KEM-1024 (NIST 5. biztonsági kategória, nagyobb kulcsok)")
            cb.set_active(0)
            p1, p2 = Gtk.Entry(), Gtk.Entry()
            for e in (p1, p2):
                e.set_visibility(False)
            p1.set_placeholder_text(f"legalább {PQ_MIN_PASS} karakter")
            keydir = os.path.join(os.path.expanduser("~"), ".config", APP_NAME, "keys")
            e_dir = Gtk.Entry()
            e_dir.set_text(keydir)
            for r, (t, w) in enumerate((("Kulcs neve:", e_name), ("Algoritmus:", cb), ("Jelszó:", p1), ("Jelszó még egyszer:", p2),
                                        ("Mentés ide (mappa):", e_dir))):
                g.attach(Gtk.Label(label=t, xalign=1), 0, r, 1, 1)
                w.set_hexpand(True)
                g.attach(w, 1, r, 1, 1)
            err = Gtk.Label(xalign=0)
            err.set_line_wrap(True)
            err.set_margin_start(16)
            err.set_margin_end(16)
            area.pack_start(err, False, False, 4)
            d.show_all()
            while True:
                if d.run() != Gtk.ResponseType.OK:
                    d.destroy()
                    return
                name, folder = e_name.get_text().strip(), e_dir.get_text().strip()
                msg = ""
                if not name:
                    msg = "Adj nevet a kulcsnak."
                elif p1.get_text() != p2.get_text():
                    msg = "A két jelszó nem egyezik."
                elif len(p1.get_text()) < PQ_MIN_PASS:
                    msg = f"A jelszó legalább {PQ_MIN_PASS} karakter legyen."
                elif not folder.startswith("/"):
                    msg = "A mappa teljes elérési út legyen."
                if msg:
                    err.set_markup(f'<span foreground="#b91c1c">⚠ {msg}</span>')
                    continue
                break
            kem, pw = kems[cb.get_active()], p1.get_text()
            d.destroy()
            base = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._") or "kulcs"
            priv, pub = os.path.join(folder, base + ".pqkey"), os.path.join(folder, base + ".pqpub")

            def work(progress, cancel, log):
                os.makedirs(folder, mode=0o700, exist_ok=True)
                r = pq_generate(kem, name, pw, priv, pub, log)
                return pq_fp_text(r["fp"]) + "|" + r["kem"]
            res = self.pq_run("Kulcspár létrehozása", work)
            if "err" in res:
                self.say(1, res["err"])
                return
            fp, kem_name = res["msg"].split("|")
            self.say(0, "A kulcspár elkészült.")
            self.pq_show("Új kulcspár", f"A kulcspár elkészült ({kem_name}).\n\nTitkos kulcs (jelszóval védve):\n{priv}\n\nNyilvános kulcs "
                         f"(megosztható):\n{pub}\n\nUjjlenyomat (a nyilvános kulcs azonosítására, pl. telefonon egyeztetéshez):\n{fp}\n\n"
                         "FIGYELEM: a titkos kulcsfájl és a jelszó nélkül a titkosított adatok nem állíthatók vissza. Készíts "
                         "biztonsági mentést a kulcsfájlról, és a jelszót őrizd biztonságos helyen.")

        def pq_chpw(self, *_):
            d, area = self.xp_dialog("Titkos kulcs jelszavának módosítása", "crypto", "", "Módosítás")
            d.set_default_size(540, -1)
            g = Gtk.Grid(column_spacing=10, row_spacing=8)
            g.set_border_width(16)
            area.pack_start(g, True, True, 0)
            e_key, o, n1, n2 = Gtk.Entry(), Gtk.Entry(), Gtk.Entry(), Gtk.Entry()
            for e in (o, n1, n2):
                e.set_visibility(False)
            self.ag_path_row(g, 0, "Titkos kulcsfájl", e_key, "open", "/elérési/út/kulcs.pqkey", remember="pq")
            for r, (t, w) in enumerate((("Jelenlegi jelszó:", o), ("Új jelszó:", n1), ("Új jelszó még egyszer:", n2)), start=1):
                g.attach(Gtk.Label(label=t, xalign=1), 0, r, 1, 1)
                w.set_hexpand(True)
                g.attach(w, 1, r, 1, 1)
            err = Gtk.Label(xalign=0)
            err.set_margin_start(16)
            area.pack_start(err, False, False, 4)
            d.show_all()
            while True:
                if d.run() != Gtk.ResponseType.OK:
                    d.destroy()
                    return
                msg = ""
                if not e_key.get_text().strip():
                    msg = "Add meg a kulcsfájlt."
                elif n1.get_text() != n2.get_text():
                    msg = "Az új jelszavak nem egyeznek."
                elif len(n1.get_text()) < PQ_MIN_PASS:
                    msg = f"Az új jelszó legalább {PQ_MIN_PASS} karakter legyen."
                if msg:
                    err.set_markup(f'<span foreground="#b91c1c">⚠ {msg}</span>')
                    continue
                break
            path, old, new = e_key.get_text().strip(), o.get_text(), n1.get_text()
            d.destroy()
            res = self.pq_run("Jelszó módosítása", lambda progress, cancel, log: (pq_change_any_password(path, old, new, log) or
                                                                                  "A titkos kulcs jelszava megváltozott."))
            self.pq_report(res)

        # --- digitális aláírás (ML-DSA, különálló .pqsig fájl)
        def pq_tab_sign(self):
            v = Gtk.Box(orientation=V, spacing=8)
            v.set_border_width(10)
            g = Gtk.Grid(column_spacing=10, row_spacing=8)
            v.pack_start(g, False, False, 0)
            self.pq_s_src = Gtk.Entry()
            self.ag_path_row(g, 0, "Aláírandó fájl", self.pq_s_src, "open", "/elérési/út/fajl")
            self.pq_s_key = Gtk.Entry()
            self.ag_path_row(g, 1, "Aláíró titkos kulcs", self.pq_s_key, "open", "/elérési/út/kulcs.pqskey")
            self.pq_s_pw = Gtk.Entry()
            self.pq_s_pw.set_visibility(False)
            self.pq_s_pw.set_hexpand(True)
            g.attach(Gtk.Label(label="Kulcs jelszava:", xalign=1), 0, 2, 1, 1)
            g.attach(self.pq_s_pw, 1, 2, 1, 1)
            self.pq_s_withid = Gtk.CheckButton(label="Az aláíró nevét és e-mail címét is beleírom az aláírásba (nem kötelező)")
            self.pq_s_withid.set_active(True)
            g.attach(self.pq_s_withid, 1, 3, 1, 1)
            self.pq_s_name, self.pq_s_mail = Gtk.Entry(), Gtk.Entry()
            self.pq_s_name.set_placeholder_text("pl. Kovács Anna")
            self.pq_s_mail.set_placeholder_text("pl. anna@example.org")
            for r, (t, w) in enumerate((("Aláíró neve:", self.pq_s_name), ("E-mail cím:", self.pq_s_mail)), start=4):
                g.attach(Gtk.Label(label=t, xalign=1), 0, r, 1, 1)
                w.set_hexpand(True)
                g.attach(w, 1, r, 1, 1)

            def withid_changed(*_):
                for w in (self.pq_s_name, self.pq_s_mail):
                    w.set_sensitive(self.pq_s_withid.get_active())
            self.pq_s_withid.connect("toggled", withid_changed)
            self.pq_s_key.connect("changed", self.pq_s_keychanged)
            self.pq_s_out = Gtk.Entry()
            self.ag_path_row(g, 6, "Aláírásfájl", self.pq_s_out, "save", "üresen hagyva: a fájl neve + .pqsig")
            self.pq_b_sign = self.btn("Aláírás", self.pq_sign_do)
            v.pack_start(self.pq_b_sign, False, False, 0)
            v.pack_start(self.lab("Az aláírás különálló .pqsig fájl: az aláírt fájlt nem módosítja, a címzettnek a kettőt együtt kell átadni. "
                                  "A megadott név és e-mail cím az aláírás védett része (utólagos módosításuk érvényteleníti az aláírást), "
                                  "de ezeket az aláíró állítja: a program nem hitelesíti a személyazonosságot."), False, False, 0)
            return v

        def pq_s_keychanged(self, *_):
            p = self.pq_s_key.get_text().strip()
            if not p or not os.path.isfile(p):
                return
            try:
                info = pq_read_spriv_info(p)
            except PqError:
                return
            if not self.pq_s_name.get_text().strip():
                self.pq_s_name.set_text(info["name"])
            if not self.pq_s_mail.get_text().strip() and info.get("email"):
                self.pq_s_mail.set_text(info["email"])

        def pq_sign_do(self, *_):
            src, key, pw = self.pq_s_src.get_text().strip(), self.pq_s_key.get_text().strip(), self.pq_s_pw.get_text()
            msg = ""
            if not src:
                msg = "Add meg az aláírandó fájl útvonalát."
            elif not key:
                msg = "Add meg az aláíró titkos kulcsfájlt."
            elif not pw:
                msg = "Add meg a kulcs jelszavát."
            if msg:
                self.say(1, msg)
                return
            withid = self.pq_s_withid.get_active()
            name = self.pq_s_name.get_text().strip() if withid else None
            mail = self.pq_s_mail.get_text().strip() if withid else None
            out = self.pq_s_out.get_text().strip() or (src + ".pqsig")
            self.pq_s_pw.set_text("")
            holder = {}

            def work(progress, cancel, log):
                holder.update(pq_sign(src, out, key, pw, name=name, email=mail, progress=progress, log=log, cancel=cancel))
                return "Aláírva: " + holder["out"]
            res = self.pq_run("Aláírás", work)
            self.pq_report(res)
            if "msg" in res and holder:
                m = holder["meta"]
                who = ", ".join(x for x in (m.get("name"), m.get("email")) if x) or "(nincs megadva)"
                self.pq_show("Az aláírás elkészült",
                             f"Aláírásfájl:\n{holder['out']}\n\nAlgoritmus: {holder['alg']} (NIST FIPS 204)\n"
                             f"Az aláíró kulcs ujjlenyomata:\n{pq_fp_text(holder['fp'])}\n\nAz aláírásba írt adatok: {who}\n"
                             f"Fájl: {m['file']} ({m['size']} bájt)\nIdőpont (a te géped órája szerint): {m['time']}\n\n"
                             "Az ellenőrzéshez a címzettnek az aláírt fájl, a .pqsig fájl és lehetőleg az aláíró nyilvános kulcsa (.pqspub) "
                             "kell. A kulcs ujjlenyomatát érdemes külön csatornán (például telefonon) megerősíteni.")

        def pq_tab_verify(self):
            v = Gtk.Box(orientation=V, spacing=8)
            v.set_border_width(10)
            g = Gtk.Grid(column_spacing=10, row_spacing=8)
            v.pack_start(g, False, False, 0)
            self.pq_v_src, self.pq_v_sig, self.pq_v_trust = Gtk.Entry(), Gtk.Entry(), Gtk.Entry()
            self.ag_path_row(g, 0, "Ellenőrizendő fájl", self.pq_v_src, "open", "/elérési/út/fajl")
            self.ag_path_row(g, 1, "Aláírásfájl (.pqsig)", self.pq_v_sig, "open", "/elérési/út/fajl.pqsig")
            self.pq_v_info = Gtk.Label(xalign=0)
            self.pq_v_info.set_line_wrap(True)
            self.pq_v_info.set_max_width_chars(80)
            g.attach(self.pq_v_info, 1, 2, 1, 1)
            self.ag_path_row(g, 3, "Megbízható aláíró kulcs\n(.pqspub, nem kötelező)", self.pq_v_trust, "open", "/elérési/út/aláíró.pqspub")
            self.pq_v_src.connect("changed", self.pq_v_changed)
            self.pq_v_sig.connect("changed", self.pq_v_changed)
            self.pq_b_verify = self.btn("Ellenőrzés", self.pq_verify_do)
            v.pack_start(self.pq_b_verify, False, False, 0)
            v.pack_start(self.lab("Ha megadod az aláíró megbízható nyilvános kulcsát, a program azt is ellenőrzi, hogy az aláírás tőle származik. "
                                  "Enélkül az aláírás csak matematikailag ellenőrizhető: ilyenkor az ujjlenyomatot kell külön egyeztetni "
                                  "az aláíróval."), False, False, 0)
            return v

        def pq_v_changed(self, *_):
            src, sig = self.pq_v_src.get_text().strip(), self.pq_v_sig.get_text().strip()
            if src and not sig and os.path.isfile(src + ".pqsig"):
                self.pq_v_sig.set_text(src + ".pqsig")
                return
            if not sig or not os.path.isfile(sig):
                self.pq_v_info.set_text("")
                return
            try:
                i = pq_sig_inspect(sig)
            except PqError as e:
                self.pq_v_info.set_text(f"⚠ {e}")
                return
            m = i["meta"]
            who = ", ".join(x for x in (m.get("name"), m.get("email")) if x) or "nincs megadva"
            self.pq_v_info.set_text(f"Az aláírásfájl szerint (még ellenőrizetlen): aláíró: {who} · {i['alg']} · "
                                    f"kulcs ujjlenyomata: {pq_fp_text(i['fp'])}")

        def pq_verify_do(self, *_):
            src, sig, trust = self.pq_v_src.get_text().strip(), self.pq_v_sig.get_text().strip(), self.pq_v_trust.get_text().strip()
            if not src or not sig:
                self.say(1, "Add meg az ellenőrizendő fájlt és az aláírásfájlt.")
                return
            holder = {}

            def work(progress, cancel, log):
                holder.update(pq_verify(src, sig, trusted_pub=trust or None, progress=progress, log=log, cancel=cancel))
                return "Az aláírás érvényes."
            res = self.pq_run("Aláírás ellenőrzése", work)
            if "err" in res:
                self.say(1, res["err"])
                self.pq_show("Az aláírás NEM fogadható el", res["err"])
                return
            self.say(0, "Az aláírás érvényes.")
            m = holder["meta"]
            who = ", ".join(x for x in (m.get("name"), m.get("email")) if x) or "(az aláíró nem adott meg adatot)"
            trusted = ("IGEN: az aláírás a megadott megbízható kulccsal készült." if holder["trusted"] else
                       "NEM ELLENŐRZÖTT: megbízható kulcsot nem adtál meg. Az aláírás matematikailag érvényes, de azt, hogy a kulcs kié, "
                       "az ujjlenyomat külön csatornán történő egyeztetésével kell megerősítened.")
            self.pq_show("Az aláírás érvényes",
                         f"✔ A fájl tartalma megegyezik azzal, amit az aláíró kulcs birtokosa aláírt.\n\nAlgoritmus: {holder['alg']} (NIST FIPS 204)\n"
                         f"Az aláíró kulcs ujjlenyomata:\n{pq_fp_text(holder['fp'])}\n\nMegbízható kulcs: {trusted}\n\n"
                         f"Az aláíró által megadott adatok (nem hitelesített személyazonosság): {who}\n"
                         f"Aláírt fájlnév: {m.get('file', '?')} ({m['size']} bájt)\n"
                         f"Időpont az aláíró gépének órája szerint (nem hiteles időbélyeg): {m.get('time', '?')}")

        def pq_sgen(self, *_):
            d, area = self.xp_dialog("Új aláíró kulcspár", "crypto",
                                     "A titkos kulcs jelszóval védve kerül a fájlba (Argon2id + AES-256-GCM).", "Létrehozás")
            d.set_default_size(560, -1)
            g = Gtk.Grid(column_spacing=10, row_spacing=8)
            g.set_border_width(16)
            area.pack_start(g, True, True, 0)
            e_name, e_mail = Gtk.Entry(), Gtk.Entry()
            e_name.set_placeholder_text("pl. Anna aláíró kulcsa")
            e_mail.set_placeholder_text("nem kötelező, pl. anna@example.org")
            cb = Gtk.ComboBoxText()
            sigs = [2, 1, 3]
            cb.append_text("ML-DSA-65 (NIST 3. biztonsági kategória, ajánlott alapértelmezés)")
            cb.append_text("ML-DSA-44 (NIST 2. biztonsági kategória, kisebb kulcsok)")
            cb.append_text("ML-DSA-87 (NIST 5. biztonsági kategória, nagyobb kulcsok)")
            cb.set_active(0)
            p1, p2 = Gtk.Entry(), Gtk.Entry()
            for e in (p1, p2):
                e.set_visibility(False)
            p1.set_placeholder_text(f"legalább {PQ_MIN_PASS} karakter")
            e_dir = Gtk.Entry()
            e_dir.set_text(os.path.join(os.path.expanduser("~"), ".config", APP_NAME, "keys"))
            for r, (t, w) in enumerate((("Kulcs neve:", e_name), ("E-mail cím:", e_mail), ("Algoritmus:", cb), ("Jelszó:", p1),
                                        ("Jelszó még egyszer:", p2), ("Mentés ide (mappa):", e_dir))):
                g.attach(Gtk.Label(label=t, xalign=1), 0, r, 1, 1)
                w.set_hexpand(True)
                g.attach(w, 1, r, 1, 1)
            err = Gtk.Label(xalign=0)
            err.set_line_wrap(True)
            err.set_margin_start(16)
            err.set_margin_end(16)
            area.pack_start(err, False, False, 4)
            d.show_all()
            while True:
                if d.run() != Gtk.ResponseType.OK:
                    d.destroy()
                    return
                name, mail, folder = e_name.get_text().strip(), e_mail.get_text().strip(), e_dir.get_text().strip()
                msg = ""
                try:
                    pq_clean_email(mail)
                except PqError as e:
                    msg = str(e)
                if not msg and not name:
                    msg = "Adj nevet a kulcsnak."
                elif not msg and p1.get_text() != p2.get_text():
                    msg = "A két jelszó nem egyezik."
                elif not msg and len(p1.get_text()) < PQ_MIN_PASS:
                    msg = f"A jelszó legalább {PQ_MIN_PASS} karakter legyen."
                elif not msg and not folder.startswith("/"):
                    msg = "A mappa teljes elérési út legyen."
                if msg:
                    err.set_markup(f'<span foreground="#b91c1c">⚠ {msg}</span>')
                    continue
                break
            sid, pw = sigs[cb.get_active()], p1.get_text()
            d.destroy()
            base = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._") or "alairo"
            priv, pub = os.path.join(folder, base + ".pqskey"), os.path.join(folder, base + ".pqspub")

            def work(progress, cancel, log):
                os.makedirs(folder, mode=0o700, exist_ok=True)
                r = pq_sig_generate(sid, name, mail, pw, priv, pub, log)
                return pq_fp_text(r["fp"]) + "|" + r["alg"]
            res = self.pq_run("Aláíró kulcspár létrehozása", work)
            if "err" in res:
                self.say(1, res["err"])
                return
            fp, alg = res["msg"].split("|")
            self.say(0, "Az aláíró kulcspár elkészült.")
            self.pq_show("Új aláíró kulcspár", f"Az aláíró kulcspár elkészült ({alg}).\n\nTitkos kulcs (jelszóval védve):\n{priv}\n\n"
                         f"Nyilvános kulcs (megosztható, ezzel ellenőrzik az aláírásaidat):\n{pub}\n\nUjjlenyomat:\n{fp}\n\n"
                         "FIGYELEM: a titkos kulcsfájl és a jelszó nélkül nem tudsz aláírni, és aki hozzáfér a kulcsfájlhoz és a "
                         "jelszóhoz, a te nevedben írhat alá. Készíts biztonsági mentést, a jelszót őrizd biztonságos helyen. "
                         "Az ujjlenyomatot érdemes külön csatornán (például telefonon) megosztani a címzettekkel.")

        def pq_keyinfo(self, *_):
            path = self.ag_choose("Kulcsfájl (.pqkey, .pqpub, .pqskey vagy .pqspub)", "open")
            if not path:
                return
            try:
                t = pq_key_type(path)
                if t == "kem-priv":
                    i, kind, std = pq_read_priv_info(path), "titkosító titkos kulcs (jelszóval védett)", "FIPS 203"
                elif t == "kem-pub":
                    i, kind, std = pq_read_pub(path), "titkosító nyilvános kulcs", "FIPS 203"
                elif t == "sig-priv":
                    i, kind, std = pq_read_spriv_info(path), "aláíró titkos kulcs (jelszóval védett)", "FIPS 204"
                else:
                    i, kind, std = pq_read_spub(path), "aláíró nyilvános kulcs", "FIPS 204"
            except PqError as e:
                self.say(1, str(e))
                return
            mail = f"\nE-mail: {i['email']}" if i.get("email") else ""
            self.pq_show("Kulcs adatai", f"Típus: {kind}\nNév: {i['name']}{mail}\nAlgoritmus: {i['kem']} (NIST {std})\n"
                         f"Ujjlenyomat: {pq_fp_text(i['fp'])}\nFájl: {path}")

        # --- biztonsági információ
        def pq_tab_info(self):
            v = Gtk.Box(orientation=V, spacing=8)
            v.set_border_width(10)
            txt = (
                "Mit használ a program (szabványos építőelemek, saját kriptográfiai algoritmus nélkül):\n"
                "• Kulcsegységesítés: ML-KEM-768 vagy ML-KEM-1024 (NIST FIPS 203, 2024), a NIST által szabványosított, posztkvantum "
                "célú kulcsegységesítő eljárás.\n"
                "• Adattitkosítás: AES-256-GCM (NIST SP 800-38D), 256 KiB-os hitelesített blokkokban; minden blokk hitelesítése és az "
                "utolsó blokk megjelölése véd a módosítás, a csonkítás és a blokkcsere ellen.\n"
                "• Kulcsleszármaztatás: HKDF-SHA-256 (RFC 5869); a fejlécet HMAC-SHA-256 védi.\n"
                "• Jelszóvédelem: Argon2id (RFC 9106). A titkos kulcsfájl és a jelszavas mód ezen alapul; a jelszavakat a program "
                "sehol nem tárolja.\n"
                "• Digitális aláírás: ML-DSA-44/65/87 (NIST FIPS 204, 2024), a NIST által szabványosított posztkvantum aláírási eljárás. "
                "Az aláírás különálló .pqsig fájl; a nagy fájlokat az ML-DSA szabványos külső-μ (external mu) módján, darabolva dolgozza fel, "
                "és az eredményt a szabványos ML-DSA-ellenőrzés is elfogadja.\n"
                "• Megvalósítás: pyca/cryptography (OpenSSL-alapú), rögzített, ellenőrző összeggel védett kiadásban.\n\n"
                "Mit jelent ez, és mit nem:\n"
                "• Az ML-KEM-et a NIST kvantumszámítógépes támadások elleni védelemre szabványosította. Ez nem matematikai bizonyíték "
                "arra, hogy az eljárás feltörhetetlen: a biztonság a szabvány szerinti paraméterek és a megvalósítás helyességén alapul.\n"
                "• Ez a program nem rendelkezik FIPS 140 hitelesítéssel és független biztonsági auditon sem esett át.\n"
                "• A program csak a szabványos ML-KEM-et és ML-DSA-t használja, klasszikus (például X25519, Ed25519) kiegészítés nélkül. Egyes hatóságok az "
                "átmeneti időszakra hibrid megoldást javasolnak; a fájlformátum helyet hagy a későbbi bővítésre.\n"
                "• A titkosítás önmagában nem igazolja a feladó kilétét: ehhez szolgál az Aláírás fül. Az aláírás azt bizonyítja, hogy a fájlt az "
                "aláíró kulcs birtokosa írta alá, és azóta nem módosult; hogy a kulcs kié, azt a kulcs hiteles átadása dönti el (az ujjlenyomat "
                "külön csatornán történő egyeztetése). Hivatalos kulcshitelesítő rendszer (PKI) nincs benne.\n"
                "• Az aláírásban megadható név és e-mail cím az aláíró állítása, a program nem hitelesíti; az aláírásban lévő időpont az "
                "aláíró gépének órája szerinti érték, nem hiteles időbélyeg.\n"
                "• Aláírni fájlt lehet; mappát előbb titkosítani kell, és a .pqenc fájlt lehet aláírni.\n"
                "• A fájl fejléce nem titkosított: elárulja a tartalom típusát (fájl vagy mappa), a címzettek kulcsának azonosítóját és "
                "megközelítőleg a méretet. A fájlnevet a titkosított fájl nem tartalmazza.\n"
                "• A jelszavas mód szimmetrikus 256 bites kulcsot használ. A Grover-algoritmus a hatékony kulcserősséget nagyjából "
                "felezi (kb. 128 bit), ami a jelenlegi becslések szerint elegendő; a gyenge pont ilyenkor a jelszó erőssége.\n"
                "• A Python nem garantálja a memória törlését: a titkos adatok a művelet után rövid ideig a memóriában maradhatnak.")
            l = Gtk.Label(label=txt, xalign=0)
            l.set_line_wrap(True)
            l.set_selectable(True)
            v.pack_start(l, False, False, 0)
            return v

        # ------------------------------------------------ Bejelentkező ablak
        def page_login(self):
            b = self.mk_page("Bejelentkező ablak beállítása",
                             "A LightDM (GTK greeter) képernyőjét állítja. A változás a következő "
                             "bejelentkező képernyőnél lép életbe (kijelentkezés után).")
            usable = pkg_ok("lightdm-gtk-greeter") and os.path.isdir("/etc/lightdm")
            if not usable:
                b.pack_start(self.lab(f"⚠ Ez a modul a LightDM + GTK greeter párosra készült "
                                      f"(aktív bejelentkezéskezelő: {default_dm()}); itt nem használható."),
                             False, False, 0)
            conf = ini_get(GREETER_CONF, "greeter")
            ap = self.btn("Alkalmaz", self.apply_login)
            ap.set_halign(Gtk.Align.START)
            b.pack_start(ap, False, False, 0)
            b.pack_start(self.lab("A módosítás alkalmazásához mindig rendszergazdai hitelesítés szükséges."),
                         False, False, 0)

            self.head(b, "Felhasználók")
            self.c_hide = Gtk.CheckButton(label="Felhasználónevek elrejtése (a nevet be kell gépelni)")
            self.c_hide.set_active(lightdm_hides_users())
            b.pack_start(self.c_hide, False, False, 0)

            self.head(b, "Fejléc (felső sáv)")
            g = Gtk.Grid(column_spacing=10, row_spacing=6)
            g.attach(Gtk.Label(label="Dátum/idő formátum:", xalign=1), 0, 0, 1, 1)
            self.cb_clock = Gtk.ComboBoxText()
            for f in CLOCK_FORMATS:
                self.cb_clock.append(f, f"{time.strftime(f)}    [{f}]")
            self.cb_clock.connect("changed", lambda c: self.e_clock.set_text(c.get_active_id() or ""))
            g.attach(self.cb_clock, 1, 0, 1, 1)
            g.attach(Gtk.Label(label="Egyéni (strftime):", xalign=1), 0, 1, 1, 1)
            self.e_clock = Gtk.Entry()
            self.e_clock.set_text(conf.get("clock-format", "%a, %H:%M"))
            self.clock_prev = Gtk.Label(xalign=0)
            self.e_clock.connect("changed", self.on_clock_changed)
            g.attach(self.e_clock, 1, 1, 1, 1)
            g.attach(Gtk.Label(label="Előnézet:", xalign=1), 0, 2, 1, 1)
            g.attach(self.clock_prev, 1, 2, 1, 1)
            g.attach(Gtk.Label(label="Sáv helye:", xalign=1), 0, 3, 1, 1)
            self.cb_panel = Gtk.ComboBoxText()
            self.cb_panel.append("top", "Fent")
            self.cb_panel.append("bottom", "Lent")
            self.cb_panel.set_active_id(conf.get("panel-position", "top"))
            g.attach(self.cb_panel, 1, 3, 1, 1)
            b.pack_start(g, False, False, 0)
            self.on_clock_changed(self.e_clock)
            b.pack_start(self.lab("A sávban megjelenő elemek:"), False, False, 4)
            cur = conf.get("indicators")
            toks = set(cur.split(";")) if cur else {t for t, _n in INDICATORS}
            self.ind = {}
            fg = Gtk.Grid(column_spacing=18, row_spacing=2)
            for i, (tok, name) in enumerate(INDICATORS):
                c = Gtk.CheckButton(label=name)
                c.set_active(tok in toks)
                self.ind[tok] = c
                fg.attach(c, i % 2, i // 2, 1, 1)
            b.pack_start(fg, False, False, 0)

            self.head(b, "Bejelentkező doboz helye")
            self.cb_pos = Gtk.ComboBoxText()
            for name, val in POSITIONS:
                self.cb_pos.append(val, name)
            curpos = conf.get("position", POSITIONS[0][1])
            if curpos not in [v for _n, v in POSITIONS]:
                self.cb_pos.append(curpos, f"Egyéni: {curpos}")
            self.cb_pos.set_active_id(curpos)
            b.pack_start(self.cb_pos, False, False, 0)

            self.head(b, "Háttérkép")
            row = Gtk.Box(spacing=8)
            self.fc = Gtk.FileChooserButton(title="Háttérkép kiválasztása", action=Gtk.FileChooserAction.OPEN)
            flt = Gtk.FileFilter()
            flt.set_name("Képek (PNG, JPEG, BMP)")
            for pat in ("*.png", "*.jpg", "*.jpeg", "*.bmp"):
                flt.add_pattern(pat)
            self.fc.add_filter(flt)
            self.fc.connect("file-set", self.on_bg_chosen)
            self.c_bgreset = Gtk.CheckButton(label="Alapértelmezett háttér")
            self.c_bgreset.connect("toggled", lambda *_: self.c_bgreset.get_active() and self.set_preview(None))
            row.pack_start(self.fc, False, False, 0)
            row.pack_start(self.c_bgreset, False, False, 0)
            b.pack_start(row, False, False, 0)
            self.bg_img = Gtk.Image()
            b.pack_start(self.bg_img, False, False, 4)
            curbg = conf.get("background")
            if curbg and os.path.isfile(curbg):
                self.set_preview(curbg)
            self.login_widgets = [w for w in (self.c_hide, self.cb_clock, self.e_clock, self.cb_panel,
                                              self.cb_pos, self.fc, self.c_bgreset, ap, fg)]
            for w in self.login_widgets:
                w.set_sensitive(usable)
            return b

        def on_clock_changed(self, entry):
            try:
                self.clock_prev.set_text(time.strftime(entry.get_text()))
            except ValueError:
                self.clock_prev.set_text("(érvénytelen formátum)")

        def set_preview(self, path):
            try:
                pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(path, 360, 200, True) if path else None
            except GLib.Error:
                pb = None
            self.bg_img.set_from_pixbuf(pb)

        def on_bg_chosen(self, fc):
            self.bg_path = fc.get_filename()
            self.c_bgreset.set_active(False)
            self.set_preview(self.bg_path)

        def build_indicators(self):
            on = {t: c.get_active() for t, c in self.ind.items()}
            parts = []
            if on["~host"]:
                parts.append("~host")
            parts.append("~spacer")
            if on["~clock"]:
                parts.append("~clock")
            parts.append("~spacer")
            parts += [t for t in ("~session", "~language", "~a11y", "~power") if on[t]]
            return ";".join(parts)

        def login_params(self):
            bg = None
            if self.c_bgreset.get_active():
                bg = {"reset": True}
            elif self.bg_path:
                bg = {"src": self.bg_path}
            pos = self.cb_pos.get_active_id()
            return {"hide_users": self.c_hide.get_active(),
                    "clock_format": self.e_clock.get_text().strip() or None,
                    "indicators": self.build_indicators(),
                    "panel_position": self.cb_panel.get_active_id(),
                    "position": pos if pos and POSITION_RE.fullmatch(pos) else None,
                    "bg": bg}

        def apply_login(self, *_):
            self.run_task([("login", self.login_params())])

        # ------------------------------------------------- Távoli segítség
        def page_remote(self):
            b = self.mk_page("Távoli segítség", "Programok, amelyekkel egy rendszergazda távolról segíthet.")
            self.pkg_row(b, "TeamViewer",
                         "A hivatalos teamviewer.com Debian-csomagot tölti le és telepíti az apt-tal.",
                         "teamviewer", [("deb", {"kind": "teamviewer"})], [("debremove", {"kind": "teamviewer"})])
            self.pkg_row(b, "RustDesk",
                         "A GitHub legfrissebb hivatalos kiadását tölti le (az ellenőrző összeget ellenőrzi, "
                         "ha a kiadás tartalmazza).",
                         "rustdesk", [("deb", {"kind": "rustdesk"})], [("debremove", {"kind": "rustdesk"})])
            self.pkg_row(b, "Veyon Service",
                         "A Veyon kliensszolgáltatás és a Veyon Configurator a Debian-tárolóból: a tanári gép "
                         "(Veyon Master) ennek segítségével látja és kezelheti távolról ezt a gépet, a "
                         "Configurator pedig a hitelesítő kulcsok beállításához kell.",
                         "veyon-service",
                         [("pkg", {"action": "install", "pkgs": ["veyon-service", "veyon-configurator"]})],
                         [("pkg", {"action": "remove", "pkgs": ["veyon-service", "veyon-configurator"]})])
            return b

        # ------------------------------------------------------ Felhő tárhely
        def page_cloud(self):
            b = self.mk_page("Felhő tárhely",
                             "Felhőtárhelyek használata: a Google Drive mappaként csatlakoztatható a gépre, a Nextcloudhoz "
                             "kliensprogram telepíthető.")
            self.gd_section(b)
            self.head(b, "Nextcloud")
            self.pkg_row(b, "Nextcloud kliens", "A nextcloud-desktop csomag (Debian-tárolóból).",
                         "nextcloud-desktop", [("pkg", {"action": "install", "pkgs": ["nextcloud-desktop"]})],
                         [("pkg", {"action": "remove", "pkgs": ["nextcloud-desktop"]})])
            return b

        def gd_section(self, b):
            self.head(b, "Google Drive")
            b.pack_start(self.lab("Elég bejelentkezned a Google-fiókodba: a program telepíti a szükséges programokat, "
                                  "és a Google Drive-ot egy mappaként csatlakoztatja a gépre, így a fájlokat a "
                                  "fájlkezelőből ugyanúgy használhatod, mint a saját mappáidat."), False, False, 0)
            try:
                user = pwd.getpwuid(os.getuid()).pw_name
            except KeyError:
                user = "felhasznalo"
            self.gd_default = f"/media/{user}/GoogleDrive"
            self.gd_acct = self.lab("")
            self.gd_stat = self.lab("")
            b.pack_start(self.gd_acct, False, False, 0)
            b.pack_start(self.gd_stat, False, False, 0)
            row = Gtk.Box(spacing=8)
            row.pack_start(Gtk.Label(label="Csatlakozási pont:"), False, False, 0)
            self.gd_mp = Gtk.Entry()
            self.gd_mp.set_text(self.gd_default)
            row.pack_start(self.gd_mp, True, True, 0)
            b.pack_start(row, False, False, 0)
            self.gd_chk_auto = Gtk.CheckButton(label="Automatikus csatlakoztatás minden bejelentkezéskor")
            self.gd_chk_auto.set_active(True)
            b.pack_start(self.gd_chk_auto, False, False, 0)
            exp = Gtk.Expander(label="Haladó: saját Google API-azonosító (nem kötelező)")
            ebox = Gtk.Box(orientation=V, spacing=6)
            ebox.set_border_width(8)
            ebox.pack_start(self.lab("Alapból az rclone közös azonosítóját használja a program, ami kisebb használatnál "
                                     "megfelel. Sokan egyszerre, vagy nagy forgalom esetén érdemes saját azonosítót "
                                     "létrehozni a Google Cloud Console-ban (Drive API, asztali alkalmazás), és ide beírni."),
                            False, False, 0)
            self.gd_cid, self.gd_csec = Gtk.Entry(), Gtk.Entry()
            self.gd_cid.set_placeholder_text("Client ID")
            self.gd_csec.set_placeholder_text("Client Secret")
            self.gd_csec.set_visibility(False)
            ebox.pack_start(self.gd_cid, False, False, 0)
            ebox.pack_start(self.gd_csec, False, False, 0)
            exp.add(ebox)
            b.pack_start(exp, False, False, 0)
            bar = Gtk.Box(spacing=8)
            self.gd_b_connect = self.btn("Bejelentkezés Google-fiókkal és csatlakoztatás", self.gd_connect)
            self.gd_b_open = self.btn("Mappa megnyitása", self.gd_open)
            self.gd_b_disc = self.btn("Lecsatlakoztatás", self.gd_disconnect)
            self.gd_b_out = self.btn("Kijelentkezés…", self.gd_signout)
            for w in (self.gd_b_connect, self.gd_b_open, self.gd_b_disc, self.gd_b_out):
                bar.pack_start(w, False, False, 0)
            b.pack_start(bar, False, False, 0)
            self.pkg_row(b, "Google Drive-kezelő programok", "Az rclone és a fuse3 csomag (Debian-tárolóból).",
                         "rclone", [("pkg", {"action": "install", "pkgs": GD_PKGS})],
                         [("pkg", {"action": "remove", "pkgs": ["rclone"]})])
            self.gd_apply(False, {"mounted": False, "active": False, "enabled": False}, None)

        def gd_mount_text(self):
            return self.gd_mp.get_text().strip() or self.gd_default

        def gd_refresh(self, info=False):
            mp = self.gd_mount_text()

            def worker():
                try:
                    mpc = gd_check_mount(mp)
                except RuntimeError:
                    mpc = mp
                ready = gd_remote_ready() if shutil.which("rclone") else False
                st = gd_state(mpc)
                extra = (gd_userinfo(), gd_about()) if (info and ready and gd_have()) else None
                GLib.idle_add(self.gd_apply, ready, st, extra)
            threading.Thread(target=worker, daemon=True).start()

        def gd_apply(self, ready, st, extra):
            mounted = st["mounted"]
            if not gd_have():
                self.gd_stat.set_text("○ A szükséges programok még nincsenek telepítve: a bejelentkezéskor "
                                      "automatikusan telepítem őket.")
            elif mounted:
                self.gd_stat.set_text(f"● Csatlakoztatva: {self.gd_mount_text()}")
            else:
                self.gd_stat.set_text("○ Jelenleg nincs csatlakoztatva.")
            if not ready:
                self.gd_acct.set_text("Nincs bejelentkezve Google-fiókba.")
            elif extra is not None:
                acct, quota = extra
                self.gd_acct.set_text("Fiók: " + (acct or "bejelentkezve") + (f"   ·   {quota}" if quota else ""))
            elif not self.gd_acct.get_text().startswith("Fiók"):
                self.gd_acct.set_text("Bejelentkezve Google-fiókba.")
            self.gd_b_connect.set_label("Csatlakoztatás" if ready else "Bejelentkezés Google-fiókkal és csatlakoztatás")
            self.gd_b_connect.set_sensitive(not mounted)
            self.gd_b_open.set_sensitive(mounted)
            self.gd_b_disc.set_sensitive(mounted)
            self.gd_b_out.set_sensitive(ready)
            return False

        def gd_connect(self, *_):
            try:
                mp = gd_check_mount(self.gd_mount_text())
            except RuntimeError as e:
                self.say(1, str(e))
                return
            need = [p for p in GD_PKGS if not pkg_ok(p)]
            if not need:
                self.gd_step_prepare(mp)
                return
            if self.confirm("A Google Drive használatához telepítem a következő programokat: " + ", ".join(need) +
                            ".\n\nFolytatod?"):
                self.run_task([("pkg", {"action": "install", "pkgs": need})],
                              lambda rc, *_: rc == 0 and self.gd_step_prepare(mp))

        def gd_step_prepare(self, mp):
            try:
                ok = gd_mounted(mp) or (os.path.isdir(mp) and os.access(mp, os.W_OK) and not os.listdir(mp))
            except OSError:
                ok = False
            if ok:
                self.gd_step_login(mp)
            else:
                self.run_task([("gd_prepare", {"mountpoint": mp})], lambda rc, *_: rc == 0 and self.gd_step_login(mp))

        def gd_step_login(self, mp):
            if gd_remote_ready():
                self.gd_step_mount(mp)
            else:
                self.gd_login_flow(lambda ok: ok and self.gd_step_mount(mp))

        def gd_step_mount(self, mp):
            auto = self.gd_chk_auto.get_active()
            self.run_local(lambda: gd_start(mp, auto), lambda rc, msg, data: self.gd_refresh(info=True))

        def gd_login_flow(self, cb):
            d, area = self.xp_dialog("Bejelentkezés a Google-fiókba", "cloud", "", "OK")
            box = Gtk.Box(orientation=V, spacing=12)
            box.set_border_width(18)
            l = Gtk.Label(xalign=0)
            l.set_line_wrap(True)
            l.set_max_width_chars(60)
            l.set_markup("<b>A böngészőben megnyílik a Google bejelentkezési oldala.</b>\n\n"
                         "Jelentkezz be a Google-fiókodba, majd engedélyezd a hozzáférést. Ha elkészültél, "
                         "térj vissza ide: az ablak magától bezárul.")
            pb = Gtk.ProgressBar()
            ulbl = Gtk.Label(xalign=0)
            ulbl.set_line_wrap(True)
            ulbl.set_line_wrap_mode(2)
            ulbl.set_max_width_chars(60)
            ulbl.set_selectable(True)
            ubar = Gtk.Box(spacing=8)
            urls = {"v": ""}

            def open_url(*_):
                try:
                    subprocess.Popen(["xdg-open", urls["v"]], start_new_session=True)
                except OSError:
                    pass

            def copy_url(*_):
                from gi.repository import Gdk
                Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).set_text(urls["v"], -1)
            ubar.pack_start(self.btn("Hivatkozás megnyitása", open_url), False, False, 0)
            ubar.pack_start(self.btn("Hivatkozás másolása", copy_url), False, False, 0)
            for w in (ulbl, ubar):
                w.set_no_show_all(True)
            box.pack_start(l, False, False, 0)
            box.pack_start(pb, False, False, 0)
            box.pack_start(ulbl, False, False, 0)
            box.pack_start(ubar, False, False, 0)

            def show_url(u):
                urls["v"] = u
                ulbl.set_text("Ha a böngésző nem nyílt meg magától, nyisd meg ezt a hivatkozást:\n" + u)
                ulbl.show()
                ubar.show_all()
                return False
            area.pack_start(box, True, True, 0)
            d.show_all()
            d.get_widget_for_response(Gtk.ResponseType.OK).hide()
            holder, result, alive = {}, {}, {"v": True}
            holder["on_url"] = lambda u: GLib.idle_add(show_url, u)
            cid, sec = self.gd_cid.get_text().strip(), self.gd_csec.get_text().strip()

            def worker():
                try:
                    result["ok"] = gd_login(holder, cid, sec)
                except Exception as e:  # noqa: BLE001
                    result["err"] = str(e)

                def close():
                    if alive["v"]:
                        d.response(Gtk.ResponseType.OK)
                    return False
                GLib.idle_add(close)

            def tick():
                if alive["v"]:
                    pb.pulse()
                return alive["v"]
            GLib.timeout_add(150, tick)
            threading.Thread(target=worker, daemon=True).start()
            resp = d.run()
            alive["v"] = False
            if resp != Gtk.ResponseType.OK:
                holder["cancel"] = True
                p = holder.get("proc")
                if p:
                    p.kill()
            d.destroy()
            if result.get("ok"):
                self.say(0, "Sikeres bejelentkezés a Google-fiókba.")
                cb(True)
            else:
                self.say(1, result.get("err") or "A bejelentkezés megszakadt.")
                cb(False)

        def gd_open(self, *_):
            try:
                subprocess.Popen(["xdg-open", self.gd_mount_text()], start_new_session=True)
            except OSError as e:
                self.say(1, f"A mappa nem nyitható meg: {e}")

        def gd_disconnect(self, *_):
            try:
                mp = gd_check_mount(self.gd_mount_text())
            except RuntimeError as e:
                self.say(1, str(e))
                return
            self.run_local(lambda: gd_stop(mp), lambda rc, msg, data: self.gd_refresh())

        def gd_signout(self, *_):
            try:
                mp = gd_check_mount(self.gd_mount_text())
            except RuntimeError as e:
                self.say(1, str(e))
                return
            if self.confirm("Kijelentkezel a Google-fiókból?\n\nA Google Drive lecsatlakozik, és a hozzáférési kulcs "
                            "törlődik erről a gépről. A fájljaid a Google Drive-on megmaradnak. A hozzáférést a Google-"
                            "fiókod biztonsági beállításaiban (Harmadik fél hozzáférése) is visszavonhatod."):
                self.run_local(lambda: gd_logout(mp), lambda rc, msg, data: self.gd_refresh())

        # ------------------------------------------------ Tartományba léptetés
        def page_domain(self):
            b = self.mk_page("Tartományba léptetés",
                             "Add meg az adatokat, a program mindent beállít, és szükség esetén telepít is. "
                             "A művelethez rendszergazdai jelszót kér a rendszer.")
            self.ad_joined_dom = None
            self.ad_state = Gtk.Label(xalign=0)
            self.ad_state.set_line_wrap(True)
            fr = Gtk.Frame()
            inner = Gtk.Box(orientation=V)
            inner.set_border_width(12)
            inner.pack_start(self.ad_state, False, False, 0)
            fr.add(inner)
            b.pack_start(fr, False, False, 4)

            self.head(b, "A tartomány és a gép adatai")
            grid = Gtk.Grid(column_spacing=14, row_spacing=10)
            self.ad_e = {}
            spec = [("host", "Gépnév", "pl. pc-cl-01", False),
                    ("domain", "Tartomány neve", "pl. samba.lan", False),
                    ("user", "Tartományi felhasználó", "domain nélkül, pl. mszabi", False),
                    ("password", "Jelszó", "", True)]
            for i, (k, label, ph, secret) in enumerate(spec):
                l = Gtk.Label(label=label, xalign=0)
                e = Gtk.Entry()
                e.set_placeholder_text(ph)
                e.set_width_chars(36)
                e.set_hexpand(True)
                if secret:
                    e.set_visibility(False)
                    e.set_input_purpose(Gtk.InputPurpose.PASSWORD)
                    e.connect("activate", self.ad_join_clicked)
                grid.attach(l, 0, i, 1, 1)
                grid.attach(e, 1, i, 1, 1)
                self.ad_e[k] = e
            self.ad_e["host"].set_text(os.uname().nodename.split(".")[0])
            self.ad_e["domain"].set_text("samba.lan")
            b.pack_start(grid, False, False, 4)
            b.pack_start(self.lab("A gépnév legfeljebb 15 karakter lehet (kisbetű, szám, kötőjel). "
                                  "A felhasználónak jogosultnak kell lennie a gép tartományba vételére."),
                         False, False, 2)

            self.ad_c_sudo = Gtk.CheckButton(
                label="Sudo jog a Domain Admins csoportnak és a belépést végző felhasználónak")
            self.ad_c_sudo.set_active(True)
            self.ad_c_rm = Gtk.CheckButton(
                label="Kilépéskor a gépfiókot az AD-ból is töröljék (a fenti felhasználó és jelszó kell hozzá)")
            b.pack_start(self.ad_c_sudo, False, False, 2)
            b.pack_start(self.ad_c_rm, False, False, 2)

            bt = Gtk.Box(spacing=10)
            bt.set_margin_top(10)
            self.ad_btn_join = self.btn("Belépés a tartományba", self.ad_join_clicked)
            self.ad_btn_join.get_style_context().add_class("suggested-action")
            self.ad_btn_leave = self.btn("Kilépés a tartományból", self.ad_leave_clicked)
            self.ad_btn_leave.get_style_context().add_class("destructive-action")
            bt.pack_start(self.ad_btn_join, False, False, 0)
            bt.pack_start(self.ad_btn_leave, False, False, 0)
            b.pack_start(bt, False, False, 4)
            return b

        def ad_refresh(self):
            info = ad_info()
            if AD_DIAG:
                self.log("Tartomány-állapot: " + AD_DIAG)
            self.ad_joined_dom = info["domain"] if info else None
            if info:
                dom = GLib.markup_escape_text(info["domain"])
                self.ad_state.set_markup(f'<span foreground="#15803d" weight="bold" size="large">'
                                         f'● A gép tagja a(z) {dom} tartománynak.</span>')
            else:
                extra = "" if have("realm") else " (a szükséges csomagokat a program telepíti)"
                self.ad_state.set_markup(f'<span foreground="#b45309" weight="bold" size="large">'
                                         f'○ A gép nincs tartományban.</span>{GLib.markup_escape_text(extra)}')
            joined = info is not None
            self.ad_btn_join.set_sensitive(not joined)
            self.ad_btn_leave.set_sensitive(joined)
            for k in ("host", "domain"):
                self.ad_e[k].set_sensitive(not joined)
            self.ad_c_sudo.set_sensitive(not joined)
            self.ad_c_rm.set_sensitive(joined)

        def ad_values(self):
            v = {k: e.get_text() for k, e in self.ad_e.items()}
            v["sudo"] = self.ad_c_sudo.get_active()
            return v

        def ad_join_clicked(self, *_):
            if self.busy or self.ad_joined_dom:
                return
            try:
                v = ad_clean(self.ad_values())
            except RuntimeError as ex:
                self.say(1, str(ex))
                return
            if not self.confirm(f"A(z) {v['host']} gép belép a(z) {v['domain']} tartományba, "
                                f"a gépnevet is átállítja. Folytatod?"):
                return
            self.run_task([("ad_join", v)], self.ad_joined)

        def ad_joined(self, rc, msg, data):
            if rc != 0:
                return
            self.ad_e["password"].set_text("")
            if self.confirm("A tartományba lépés kész. Újraindítod most a gépet? (ajánlott)"):
                subprocess.Popen(["systemctl", "reboot"])

        def ad_leave_clicked(self, *_):
            if self.busy or not self.ad_joined_dom:
                return
            params = {"remove_account": self.ad_c_rm.get_active()}
            if params["remove_account"]:
                try:
                    v = ad_clean(self.ad_values(), need_host=False)
                except RuntimeError as ex:
                    self.say(1, str(ex))
                    return
                params.update(domain=v["domain"], user=v["user"], password=v["password"])
            if not self.confirm(f"Biztosan kilépteted ezt a gépet a(z) {self.ad_joined_dom} tartományból? "
                                "Utána a tartományi csomagok (sssd, realmd, adcli…) is eltávolításra kerülnek."):
                return
            self.run_task([("ad_leave", params)], self.ad_left)

        def ad_left(self, rc, msg, data):
            if rc == 0:
                self.ad_e["password"].set_text("")

        # ----------------------------------------------------------- Rendszeridő
        def chrony_state(self):
            if not pkg_ok("chrony"):
                return "A chrony nincs telepítve."
            act = "fut" if svc_active("chrony") else "nem fut"
            try:
                sync = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                                      capture_output=True, text=True).stdout.strip()
            except FileNotFoundError:
                sync = ""
            return f"chrony: telepítve, {act}; szinkronban: {'igen' if sync == 'yes' else 'nem/ismeretlen'}"

        def page_time(self):
            b = self.mk_page("Rendszeridő")
            self.head(b, "Internetes idő szinkron (chrony)")
            self.chrony_lbl = self.lab("")
            b.pack_start(self.chrony_lbl, False, False, 0)
            row = Gtk.Box(spacing=8)
            row.pack_start(Gtk.Label(label="Időszerver(ek):"), False, False, 0)
            self.e_ntp = Gtk.Entry()
            self.e_ntp.set_text("hu.pool.ntp.org")
            self.e_ntp.set_width_chars(34)
            row.pack_start(self.e_ntp, False, False, 0)
            b.pack_start(row, False, False, 0)
            b.pack_start(self.lab("Több szervert szóközzel vagy vesszővel válassz el. A Debian alap "
                                  "időszerverei tartalékként megmaradnak."), False, False, 0)
            r2 = Gtk.Box(spacing=8)
            r2.pack_start(self.btn("Telepítés és bekapcsolás", self.on_chrony_install), False, False, 0)
            r2.pack_start(self.btn("Kikapcsolás",
                                   lambda *_: self.run_task([("chrony_ctl", {"action": "disable"})])), False, False, 0)
            r2.pack_start(self.btn("Bekapcsolás",
                                   lambda *_: self.run_task([("chrony_ctl", {"action": "enable"})])), False, False, 0)
            b.pack_start(r2, False, False, 4)

            self.head(b, "Kézi beállítás")
            self.cal = Gtk.Calendar()
            b.pack_start(self.cal, False, False, 0)
            tr = Gtk.Box(spacing=6)
            self.sp = [Gtk.SpinButton.new_with_range(0, mx, 1) for mx in (23, 59, 59)]
            for i, s in enumerate(self.sp):
                s.set_width_chars(2)
                s.set_numeric(True)
                s.connect("output", lambda sp: (sp.set_text(f"{int(sp.get_value()):02d}"), True)[1])
                tr.pack_start(s, False, False, 0)
                if i < 2:
                    tr.pack_start(Gtk.Label(label=":"), False, False, 0)
            tr.pack_start(self.btn("Mostani idő betöltése", lambda *_: self.load_now()), False, False, 8)
            b.pack_start(tr, False, False, 4)
            b.pack_start(self.btn("Idő beállítása", self.on_set_time), False, False, 4)
            b.pack_start(self.lab("A kézi beállítás leállítja a chrony-t, hogy ne írja felül az időt."),
                         False, False, 0)
            self.load_now()
            return b

        def load_now(self):
            n = datetime.datetime.now()
            self.cal.select_month(n.month - 1, n.year)
            self.cal.select_day(n.day)
            for s, v in zip(self.sp, (n.hour, n.minute, n.second)):
                s.set_value(v)

        def on_chrony_install(self, *_):
            servers = [s for s in re.split(r"[\s,;]+", self.e_ntp.get_text().strip()) if s]
            if not servers or not all(HOST_RE.fullmatch(s) for s in servers):
                self.say(1, "Érvénytelen időszerver-név.")
                return
            self.run_task([("chrony", {"servers": servers})])

        def on_set_time(self, *_):
            y, m, d = self.cal.get_date()
            h, mi, s = (int(x.get_value()) for x in self.sp)
            dt = f"{y:04d}-{m + 1:02d}-{d:02d} {h:02d}:{mi:02d}:{s:02d}"
            if self.confirm(f"A rendszeridő beállítása: {dt}\nA chrony leáll. Folytatod?"):
                self.run_task([("time", {"datetime": dt})])

        # -------------------------------------------------------------- WireGuard VPN
        def page_wg(self):
            b = self.mk_page("WireGuard VPN",
                             "Meglévő kliens-kulcsok (profilok) importálása és kezelése; a VPN profilonként "
                             "kapcsolható ki/be. Ha nem vagy a vpn csoport tagja, a lista megnyitásakor és a "
                             "kapcsoláskor hitelesítést kér a rendszer.")
            self.pkg_row(b, "WireGuard eszközök", "A wireguard-tools csomag (wg, wg-quick) a Debian-tárolóból.",
                         "wireguard-tools", [("pkg", {"action": "install", "pkgs": ["wireguard-tools"]})],
                         [("pkg", {"action": "remove", "pkgs": ["wireguard-tools"]})])
            self.head(b, "Kapcsolatok")
            bar = Gtk.Box(spacing=8)
            self.wg_ctrls = [self.btn("Új profil…", self.wg_new),
                             self.btn("Importálás .conf fájlból…", self.wg_import),
                             self.btn("Lista frissítése", self.wg_refresh)]
            for w in self.wg_ctrls:
                bar.pack_start(w, False, False, 0)
            b.pack_start(bar, False, False, 0)
            self.wg_hint = self.lab("")
            b.pack_start(self.wg_hint, False, False, 0)
            self.wg_box = Gtk.Box(orientation=V, spacing=4)
            b.pack_start(self.wg_box, False, False, 4)
            self.wg_render()

            # --- űrlap (új / szerkesztés)
            self.wg_exp = Gtk.Expander(label="Profil")
            g = Gtk.Grid(column_spacing=10, row_spacing=6)
            g.set_margin_start(12)
            g.set_margin_top(6)
            self.wg_e, self.wg_ph = {}, {}

            def entry(key, label, row, width=44, ph=""):
                g.attach(Gtk.Label(label=label, xalign=1), 0, row, 1, 1)
                e = Gtk.Entry()
                e.set_width_chars(width)
                e.set_placeholder_text(ph)
                g.attach(e, 1, row, 1, 1)
                self.wg_e[key], self.wg_ph[key] = e, ph
                return e
            entry("name", "Profil neve:", 0, 18, "pl. iskola (max. 15 karakter)")
            pk = entry("private_key", "Kliens privát kulcs:", 1)
            pk.set_visibility(False)
            pk.connect("changed", self.wg_on_priv_changed)
            kb = Gtk.Box(spacing=6)
            kb.pack_start(self.btn("Új kulcs generálása", self.wg_gen), False, False, 0)
            self.wg_c_show = Gtk.CheckButton(label="Mutat")
            self.wg_c_show.connect("toggled", lambda c: pk.set_visibility(c.get_active()))
            kb.pack_start(self.wg_c_show, False, False, 0)
            g.attach(kb, 2, 1, 1, 1)
            g.attach(Gtk.Label(label="Kliens nyilvános kulcs:", xalign=1), 0, 2, 1, 1)
            self.wg_pub = Gtk.Label(xalign=0)
            self.wg_pub.set_selectable(True)
            g.attach(self.wg_pub, 1, 2, 2, 1)
            entry("address", "Kliens cím:", 3, 44, "pl. 10.8.0.2/32")
            entry("dns", "DNS (nem kötelező):", 4, 44, "pl. 10.8.0.1")
            entry("server_pub", "Szerver nyilvános kulcsa:", 5)
            entry("psk", "Előmegosztott kulcs (nem kötelező):", 6)
            self.wg_c_pskclear = Gtk.CheckButton(label="Meglévő törlése")
            g.attach(self.wg_c_pskclear, 2, 6, 1, 1)
            entry("endpoint", "Szerver végpontja:", 7, 44, "pl. vpn.example.hu:51820")
            entry("allowed", "Engedélyezett IP-k:", 8, 44, "pl. 10.8.0.0/24")
            g.attach(self.btn("Teljes forgalom",
                              lambda *_: self.wg_e["allowed"].set_text("0.0.0.0/0, ::/0")), 2, 8, 1, 1)
            g.attach(Gtk.Label(label="Keepalive (mp, 0 = ki):", xalign=1), 0, 9, 1, 1)
            self.wg_sp = Gtk.SpinButton.new_with_range(0, 3600, 1)
            self.wg_sp.set_value(25)
            kk = Gtk.Box()
            kk.pack_start(self.wg_sp, False, False, 0)
            g.attach(kk, 1, 9, 1, 1)
            entry("mtu", "MTU (nem kötelező):", 10, 8)
            hb = Gtk.Box(spacing=8)
            hb.pack_start(self.btn("Mentés", self.wg_save), False, False, 0)
            hb.pack_start(self.btn("Mégse", self.wg_cancel), False, False, 0)
            g.attach(hb, 1, 11, 1, 1)
            self.wg_exp.add(g)
            b.pack_start(self.wg_exp, False, False, 6)
            return b

        # --- lista
        def wg_render(self):
            for c in self.wg_box.get_children():
                self.wg_box.remove(c)
            if not self.wg_profiles:
                self.wg_box.pack_start(self.lab("(Nincs betöltött profil.)"), False, False, 0)
            for p in self.wg_profiles:
                self.wg_box.pack_start(self.wg_row(p), False, False, 0)
            self.wg_box.show_all()

        def wg_row(self, p):
            name = p["name"]
            act = wg_active(name)
            box = Gtk.Box(orientation=V, spacing=2)
            row = Gtk.Box(spacing=10)
            left = Gtk.Box(orientation=V, spacing=2)
            t = Gtk.Label(xalign=0)
            state = ('<span foreground="#15803d">● csatlakozva</span>' if act
                     else '<span foreground="#6b7280">○ lekapcsolva</span>')
            t.set_markup(f"<b>{GLib.markup_escape_text(name)}</b>   {state}")
            left.pack_start(t, False, False, 0)
            left.pack_start(self.lab(f"Végpont: {p.get('endpoint') or '–'}    Cím: {p.get('address') or '–'}"),
                            False, False, 0)
            pub = self.lab("Kliens nyilvános kulcs: " + (p.get("client_pub") or "–"))
            pub.set_selectable(True)
            left.pack_start(pub, False, False, 0)
            if not p.get("simple"):
                extra = ", ".join(p.get("extra") or []) or "több peer"
                left.pack_start(self.lab(f"Összetett profil ({extra}): csak ki/be kapcsolható és törölhető."),
                                False, False, 0)
            sw = Gtk.Switch()
            sw.set_active(act)
            sw.set_valign(Gtk.Align.CENTER)
            sw.connect("state-set", self.on_wg_switch, name)
            ca = Gtk.CheckButton(label="Indul rendszerindításkor")
            ca.set_active(bool(p.get("autostart")))
            ca.connect("toggled", self.on_wg_auto, name)
            be = self.btn("Szerkesztés", lambda *_: self.wg_edit(p))
            be.set_sensitive(bool(p.get("simple")))
            bd = self.btn("Törlés", lambda *_: self.wg_delete(name))
            row.pack_start(left, True, True, 0)
            for w in (sw, ca, be, bd):
                row.pack_start(w, False, False, 0)
            box.pack_start(row, False, False, 4)
            box.pack_start(Gtk.Separator(), False, False, 2)
            return box

        def on_wg_switch(self, sw, state, name):
            if not self.busy:
                self.run_task([("wg_up" if state else "wg_down", {"name": name})], self.wg_done)
            return True        # a kapcsoló állapotát a művelet után a lista újrarajzolása állítja be

        def on_wg_auto(self, cb, name):
            if not self.busy:
                self.run_task([("wg_autostart", {"name": name,
                                                 "action": "enable" if cb.get_active() else "disable"})],
                              self.wg_done)

        def wg_delete(self, name):
            if self.confirm(f"Törlöd a(z) {name} profilt? A kliens kulcs is törlődik erről a gépről."):
                self.run_task([("wg_delete", {"name": name})], self.wg_done)

        def wg_refresh(self, *_):
            if self.run_task([("wg_list", {})], self.wg_done):
                self.wg_loaded = True
                return True
            return False

        def wg_done(self, rc, msg, data):
            if data is not None:
                self.wg_profiles = data
            self.wg_render()

        # --- űrlap
        def wg_clear_form(self):
            for k, e in self.wg_e.items():
                e.set_text("")
                e.set_placeholder_text(self.wg_ph[k])
                e.set_sensitive(True)
            self.wg_sp.set_value(25)
            self.wg_c_pskclear.set_active(False)
            self.wg_pub.set_text("")

        def wg_new(self, *_):
            self.wg_editing = None
            self.wg_clear_form()
            self.wg_exp.set_label("Új profil")
            self.wg_exp.set_expanded(True)
            self.wg_e["name"].grab_focus()

        def wg_edit(self, p):
            if wg_active(p["name"]):
                self.say(1, "Szerkesztés előtt kapcsold ki a VPN-t.")
                return
            self.wg_clear_form()
            self.wg_editing = p["name"]
            e = self.wg_e
            e["name"].set_text(p["name"])
            e["name"].set_sensitive(False)
            e["private_key"].set_placeholder_text("(változatlan marad, ha üresen hagyod)")
            if p.get("has_psk"):
                e["psk"].set_placeholder_text("(változatlan marad, ha üresen hagyod)")
            for k in ("address", "dns", "server_pub", "endpoint", "allowed", "mtu"):
                e[k].set_text(p.get(k) or "")
            ka = p.get("keepalive") or "0"
            self.wg_sp.set_value(int(ka) if ka.isdigit() else 0)
            self.wg_pub.set_text(p.get("client_pub") or "")
            self.wg_exp.set_label(f"Profil szerkesztése: {p['name']}")
            self.wg_exp.set_expanded(True)

        def wg_on_priv_changed(self, entry):
            t = entry.get_text().strip()
            if not t:
                self.wg_pub.set_text("")
            else:
                self.wg_pub.set_text(wg_pubkey(t) or "(érvénytelen kulcs, vagy hiányzik a wireguard-tools)")

        def wg_gen(self, *_):
            if not have("wg"):
                self.say(1, "Előbb telepítsd a WireGuard eszközöket.")
                return
            e = self.wg_e["private_key"]
            if e.get_text().strip() and not self.confirm("A mezőben már van kulcs. Felülírod egy újonnan generálttal?"):
                return
            r = subprocess.run(["wg", "genkey"], capture_output=True, text=True)
            if r.returncode == 0:
                e.set_text(r.stdout.strip())
                self.say(0, "Új kulcs generálva. A nyilvános kulcsot add meg a szerver adminisztrátorának.")

        def wg_import(self, *_):
            d = Gtk.FileChooserDialog(title="WireGuard .conf fájl kiválasztása", transient_for=self,
                                      action=Gtk.FileChooserAction.OPEN)
            d.add_buttons("Mégse", Gtk.ResponseType.CANCEL, "Megnyitás", Gtk.ResponseType.OK)
            f1 = Gtk.FileFilter()
            f1.set_name("WireGuard (*.conf)")
            f1.add_pattern("*.conf")
            d.add_filter(f1)
            f2 = Gtk.FileFilter()
            f2.set_name("Minden fájl")
            f2.add_pattern("*")
            d.add_filter(f2)
            path = d.get_filename() if d.run() == Gtk.ResponseType.OK else None
            d.destroy()
            if not path:
                return
            try:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    iface, peers = wg_parse_text(fh.read(65536))
            except OSError as ex:
                self.say(1, f"A fájl nem olvasható: {ex}")
                return
            if not peers or "privatekey" not in iface:
                self.say(1, "Ez nem tűnik érvényes WireGuard konfigurációnak (hiányzik a PrivateKey vagy a [Peer]).")
                return
            fl, extra = wg_fields(iface, peers)
            self.wg_new()
            stem = re.sub(r"[^A-Za-z0-9_=+.-]", "", os.path.splitext(os.path.basename(path))[0])[:15] or "vpn"
            e = self.wg_e
            e["name"].set_text(stem)
            for k in ("private_key", "address", "dns", "server_pub", "psk", "endpoint", "allowed", "mtu"):
                e[k].set_text(fl[k])
            ka = fl["keepalive"]
            self.wg_sp.set_value(int(ka) if ka.isdigit() else 0)
            msg = "Beolvasva. Ellenőrizd az adatokat, majd Mentés."
            if extra:
                msg += " Biztonsági okból nem importált beállítások: " + ", ".join(extra) + "."
            self.say(0, msg)

        def wg_form_values(self):
            e = self.wg_e
            v = {k: e[k].get_text().strip() for k in
                 ("name", "private_key", "address", "dns", "server_pub", "psk", "endpoint", "allowed", "mtu")}
            v["keepalive"] = str(int(self.wg_sp.get_value()))
            v["psk_clear"] = self.wg_c_pskclear.get_active()
            return v

        def wg_save(self, *_):
            v = self.wg_form_values()
            edit = self.wg_editing is not None
            try:
                if not WG_NAME_RE.fullmatch(v["name"]):
                    raise RuntimeError("A profilnév 1–15 karakter lehet: betű, szám, _ = + . -")
                wg_validate(v, need_priv=not edit)
            except RuntimeError as ex:
                self.say(1, str(ex))
                return
            self.run_task([("wg_save", dict(v, edit=edit))], self.wg_saved)

        def wg_saved(self, rc, msg, data):
            self.wg_done(rc, msg, data)
            if rc == 0:
                if self.hv is None and not self.helper_injected and vpn_direct():
                    self.hv = Helper(["pkexec", VPN_HELPER])     # az első profil után már jelszó nélkül megy
                self.wg_cancel()

        def wg_cancel(self, *_):
            self.wg_editing = None
            self.wg_clear_form()
            self.wg_exp.set_expanded(False)

        # ------------------------------------------------------------ Mappamegosztás
        def page_share(self):
            b = self.mk_page("Mappamegosztás",
                             "Mappa megosztása a hálózaton (Samba/SMB: Windows, Linux és Mac gépekről is elérhető). "
                             "Itt megszüntetheted vagy szüneteltetheted a megosztást, és beállíthatod, ki mit "
                             "érhet el rajta.")
            self.pkg_row(b, "Samba fájlszerver", "A samba csomag (smbd, nmbd) a Debian-tárolóból.", "samba",
                         [("pkg", {"action": "install", "pkgs": ["samba"]}), ("share_setup", {})],
                         [("pkg", {"action": "remove", "pkgs": ["samba"]})])
            self.head(b, "Megosztott mappák")
            bar = Gtk.Box(spacing=8)
            self.sh_ctrls = [self.btn("Új megosztás…", self.sh_new),
                             self.btn("Lista frissítése", self.sh_refresh),
                             self.btn("Samba újraindítása", self.sh_restart)]
            for w in self.sh_ctrls:
                bar.pack_start(w, False, False, 0)
            b.pack_start(bar, False, False, 0)
            self.sh_hint = self.lab("")
            b.pack_start(self.sh_hint, False, False, 0)
            self.sh_box = Gtk.Box(orientation=V, spacing=4)
            b.pack_start(self.sh_box, False, False, 4)

            # --- űrlap (új / szerkesztés)
            self.sh_exp = Gtk.Expander(label="Megosztás")
            g = Gtk.Grid(column_spacing=10, row_spacing=6)
            g.set_margin_start(12)
            g.set_margin_top(6)
            self.sh_e = {}

            def entry(key, label, row, width, ph=""):
                g.attach(Gtk.Label(label=label, xalign=1), 0, row, 1, 1)
                e = Gtk.Entry()
                e.set_width_chars(min(width, 12))
                e.set_hexpand(True)
                e.set_placeholder_text(ph)
                g.attach(e, 1, row, 1, 1)
                self.sh_e[key] = e
                return e
            entry("name", "Megosztás neve:", 0, 24, "pl. kozos (betű, szám, _ . -)")
            entry("path", "Mappa:", 1, 44, "/home/felhasznalo/mappa")
            g.attach(self.btn("Tallózás…", self.sh_browse), 2, 1, 1, 1)
            entry("comment", "Megjegyzés (nem kötelező):", 2, 44)
            g.attach(Gtk.Label(label="Ki érheti el:", xalign=1, yalign=0), 0, 3, 1, 1)
            mb = Gtk.Box(orientation=V, spacing=2)
            r1 = Gtk.RadioButton.new_with_label_from_widget(None, "Csak a megadott felhasználók (jelszavas belépés)")
            r2 = Gtk.RadioButton.new_with_label_from_widget(
                r1, "Bárki a hálózaton jelszó nélkül, csak olvashat (a felsoroltak írhatnak is)")
            r3 = Gtk.RadioButton.new_with_label_from_widget(
                r1, "Bárki a hálózaton jelszó nélkül, olvashat és írhat is")
            self.sh_radios = {"users": r1, "guest_ro": r2, "guest_rw": r3}
            for r in (r1, r2, r3):
                r.get_child().set_line_wrap(True)
                mb.pack_start(r, False, False, 0)
                r.connect("toggled", self.sh_mode_changed)
            g.attach(mb, 1, 3, 2, 1)
            g.attach(Gtk.Label(label="Felhasználók és jogaik:", xalign=1, yalign=0), 0, 4, 1, 1)
            ub = Gtk.Box(orientation=V, spacing=4)
            self.sh_ubox = Gtk.Box(orientation=V, spacing=3)
            ub.pack_start(self.sh_ubox, False, False, 0)
            add = Gtk.Box(spacing=6)
            self.sh_combo = Gtk.ComboBoxText.new_with_entry()
            add.pack_start(self.sh_combo, True, True, 0)
            add.pack_start(self.btn("Hozzáadás", self.sh_user_add), False, False, 0)
            ub.pack_start(add, False, False, 0)
            ub.pack_start(self.lab("„Írhat” jelölés nélkül a felhasználó csak olvashat. Csoportot @csoportnév "
                                   "alakban adj meg. A jelszavas belépéshez a felhasználónak Samba-jelszó kell "
                                   "(lejjebb állítható)."), False, False, 0)
            self.sh_uwrap = ub
            g.attach(ub, 1, 4, 2, 1)
            self.sh_c_force = Gtk.CheckButton(label="A mappa tulajdonosa nevében érjék el a fájlokat (ajánlott)")
            self.sh_c_force.set_active(True)
            g.attach(self.sh_c_force, 1, 5, 2, 1)
            g.attach(self.lab("Így a hálózati felhasználóknak nem kell külön fájlrendszer-jog: a jogokat "
                              "itt, a megosztáson állítod be. Az új fájlok a tulajdonos nevén jönnek létre."),
                     1, 6, 2, 1)
            hb = Gtk.Box(spacing=8)
            hb.pack_start(self.btn("Mentés", self.sh_save), False, False, 0)
            hb.pack_start(self.btn("Mégse", self.sh_cancel), False, False, 0)
            g.attach(hb, 1, 7, 1, 1)
            self.sh_exp.add(g)
            b.pack_start(self.sh_exp, False, False, 6)

            self.head(b, "Hálózati jelszavak (Samba)")
            b.pack_start(self.lab("A jelszavas megosztásokhoz a felhasználónak külön Samba-jelszó kell; ez lehet "
                                  "más, mint a gépre belépés jelszava."), False, False, 0)
            self.sh_smbbox = Gtk.Box(orientation=V, spacing=2)
            b.pack_start(self.sh_smbbox, False, False, 4)
            self.head(b, "Most csatlakozott gépek")
            self.sh_sess = Gtk.Label(xalign=0)
            self.sh_sess.set_selectable(True)
            ssw = Gtk.ScrolledWindow()
            ssw.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
            ssw.set_propagate_natural_height(True)
            ssw.add(self.sh_sess)
            b.pack_start(ssw, False, False, 0)
            self.sh_render()
            self.sh_users_render()
            return b

        # --- lista
        def sh_render(self):
            d = self.sh_data
            shares = d.get("shares") or []
            for c in self.sh_box.get_children():
                self.sh_box.remove(c)
            if not shares:
                self.sh_box.pack_start(self.lab("(Nincs megosztott mappa.)"), False, False, 0)
            for s in shares:
                self.sh_box.pack_start(self.sh_row(s), False, False, 0)
            self.sh_box.show_all()
            self.sh_combo.remove_all()
            for u in d.get("users") or []:
                self.sh_combo.append_text(u)
            for gname in d.get("groups") or []:
                self.sh_combo.append_text("@" + gname)
            for c in self.sh_smbbox.get_children():
                self.sh_smbbox.remove(c)
            users = d.get("users") or []
            smb = set(d.get("smb_users") or [])
            if not users:
                self.sh_smbbox.pack_start(self.lab("(Nincs rendes felhasználó a gépen.)"), False, False, 0)
            for u in users:
                self.sh_smbbox.pack_start(self.sh_smb_row(u, u in smb), False, False, 0)
            self.sh_smbbox.show_all()
            sess = d.get("sessions") or ""
            if sess:
                self.sh_sess.set_markup("<tt>" + GLib.markup_escape_text(sess) + "</tt>")
            else:
                self.sh_sess.set_text("(Nincs adat, vagy senki sincs csatlakozva.)")

        def sh_row(self, s):
            name = s["name"]
            on = s.get("available", True)
            smb = set(self.sh_data.get("smb_users") or [])
            host = os.uname().nodename
            box = Gtk.Box(orientation=V, spacing=2)
            row = Gtk.Box(spacing=10)
            left = Gtk.Box(orientation=V, spacing=2)
            t = Gtk.Label(xalign=0)
            state = ('<span foreground="#15803d">● megosztva</span>' if on
                     else '<span foreground="#b45309">⏸ szünetel</span>')
            t.set_markup(f"<b>{GLib.markup_escape_text(name)}</b>   {state}")
            left.pack_start(t, False, False, 0)
            owner = f"   (tulajdonos: {s['owner']})" if s.get("owner") else ""
            left.pack_start(self.lab("Mappa: " + s["path"] + owner), False, False, 0)
            if s["mode"] == "guest_rw":
                acc = "Bárki, jelszó nélkül: olvasás és írás"
            elif s["mode"] == "guest_ro":
                acc = "Bárki, jelszó nélkül: csak olvasás"
                if s["users"]:
                    acc += "; írhat: " + ", ".join(u["name"] for u in s["users"])
            else:
                acc = "Csak ők érhetik el: " + ", ".join(
                    u["name"] + (" (írás)" if u["rw"] else " (olvasás)") for u in s["users"])
            left.pack_start(self.lab(acc), False, False, 0)
            if s.get("comment"):
                left.pack_start(self.lab("Megjegyzés: " + s["comment"]), False, False, 0)
            unc = self.lab(f"Elérés: \\\\{host}\\{name}   vagy   smb://{host}/{name}")
            unc.set_selectable(True)
            left.pack_start(unc, False, False, 0)
            if not s.get("path_ok", True):
                left.pack_start(self.lab("⚠ A mappa nem létezik vagy nem érhető el."), False, False, 0)
            miss = [u["name"] for u in s["users"] if not u["name"].startswith("@") and u["name"] not in smb]
            if miss:
                left.pack_start(self.lab("⚠ Nincs Samba-jelszavuk, ezért nem tudnak belépni: " + ", ".join(miss)),
                                False, False, 0)
            sw = Gtk.Switch()
            sw.set_active(on)
            sw.set_valign(Gtk.Align.CENTER)
            sw.connect("state-set", self.on_sh_switch, name)
            be = self.btn("Szerkesztés", lambda *_: self.sh_edit(s))
            bd = self.btn("Megszüntetés", lambda *_: self.sh_delete(name))
            row.pack_start(left, True, True, 0)
            for w in (sw, be, bd):
                w.set_valign(Gtk.Align.CENTER)
                row.pack_start(w, False, False, 0)
            box.pack_start(row, False, False, 4)
            box.pack_start(Gtk.Separator(), False, False, 2)
            return box

        def sh_smb_row(self, user, has):
            row = Gtk.Box(spacing=10)
            nm = Gtk.Label(xalign=0)
            nm.set_markup(f"<b>{GLib.markup_escape_text(user)}</b>   " +
                          ('<span foreground="#15803d">● van Samba-jelszava</span>' if has
                           else '<span foreground="#6b7280">○ nincs Samba-jelszava</span>'))
            row.pack_start(nm, True, True, 0)
            row.pack_start(self.btn("Jelszó beállítása…" if not has else "Jelszó módosítása…",
                                    lambda *_: self.sh_setpw(user)), False, False, 0)
            if has:
                row.pack_start(self.btn("Hozzáférés törlése", lambda *_: self.sh_pwdel(user)), False, False, 0)
            return row

        def on_sh_switch(self, sw, state, name):
            if not self.busy:
                self.run_task([("share_toggle", {"name": name, "available": bool(state)})], self.sh_done)
            return True        # a kapcsoló állapotát a művelet után a lista újrarajzolása állítja be

        def sh_delete(self, name):
            if self.confirm(f"Megszünteted a(z) {name} megosztását? A mappa és a benne lévő fájlok megmaradnak, "
                            "de a hálózaton már nem lesz elérhető, a csatlakozott gépekről azonnal lekapcsolódik."):
                self.run_task([("share_delete", {"name": name})], self.sh_done)

        def sh_refresh(self, *_):
            if self.run_task([("share_list", {})], self.sh_done):
                self.sh_loaded = True
                return True
            return False

        def sh_restart(self, *_):
            self.run_task([("share_restart", {})], self.sh_done)

        def sh_done(self, rc, msg, data):
            if isinstance(data, dict):
                self.sh_data = data
                self.sh_render()

        # --- Samba-jelszavak
        def sh_setpw(self, user):
            d = Gtk.Dialog(title=f"Samba-jelszó: {user}", transient_for=self, modal=True)
            d.get_style_context().add_class("xp")
            d.add_buttons("Mégse", Gtk.ResponseType.CANCEL, "Beállítás", Gtk.ResponseType.OK)
            d.set_default_response(Gtk.ResponseType.OK)
            area = d.get_content_area()
            area.set_border_width(14)
            area.set_spacing(8)
            area.pack_start(self.lab("Ezzel a jelszóval lép be a felhasználó a hálózati megosztásokhoz "
                                     "(legalább 6 karakter)."), False, False, 0)
            e1, e2 = Gtk.Entry(), Gtk.Entry()
            for e, ph in ((e1, "Új jelszó"), (e2, "Jelszó még egyszer")):
                e.set_visibility(False)
                e.set_placeholder_text(ph)
                e.set_activates_default(True)
                area.pack_start(e, False, False, 0)
            d.show_all()
            resp = d.run()
            p1, p2 = e1.get_text(), e2.get_text()
            d.destroy()
            if resp != Gtk.ResponseType.OK:
                return
            if p1 != p2:
                self.say(1, "A két jelszó nem egyezik.")
                return
            if len(p1) < 6:
                self.say(1, "A jelszó legalább 6 karakter legyen.")
                return
            self.run_task([("share_pw", {"user": user, "password": p1})], self.sh_done)

        def sh_pwdel(self, user):
            if self.confirm(f"Törlöd {user} Samba-hozzáférését? A hálózaton nem tud majd belépni, "
                            "a gépre belépési jelszava nem változik."):
                self.run_task([("share_pwdel", {"user": user})], self.sh_done)

        # --- űrlap
        def sh_mode(self):
            return next((k for k, r in self.sh_radios.items() if r.get_active()), "users")

        def sh_mode_changed(self, *_):
            self.sh_uwrap.set_sensitive(self.sh_mode() != "guest_rw")

        def sh_users_render(self):
            for c in self.sh_ubox.get_children():
                self.sh_ubox.remove(c)
            if not self.sh_users:
                self.sh_ubox.pack_start(self.lab("(Még nincs felhasználó a listában.)"), False, False, 0)
            for u in self.sh_users:
                row = Gtk.Box(spacing=10)
                row.pack_start(Gtk.Label(label=u["name"], xalign=0), True, True, 0)
                cw = Gtk.CheckButton(label="Írhat")
                cw.set_active(u["rw"])
                cw.connect("toggled", lambda c, u=u: u.update(rw=c.get_active()))
                row.pack_start(cw, False, False, 0)
                row.pack_start(self.btn("Eltávolítás", lambda _b, u=u: self.sh_user_del(u)), False, False, 0)
                self.sh_ubox.pack_start(row, False, False, 0)
            self.sh_ubox.show_all()

        def sh_user_add(self, *_):
            n = (self.sh_combo.get_active_text() or "").strip()
            if not n:
                return
            if n in (self.sh_data.get("groups") or []) and n not in (self.sh_data.get("users") or []):
                n = "@" + n
            if not any(u["name"] == n for u in self.sh_users):
                self.sh_users.append({"name": n, "rw": False})
                self.sh_users_render()
            self.sh_combo.get_child().set_text("")

        def sh_user_del(self, u):
            self.sh_users = [x for x in self.sh_users if x is not u]
            self.sh_users_render()

        def sh_clear_form(self):
            for e in self.sh_e.values():
                e.set_text("")
                e.set_sensitive(True)
            self.sh_radios["users"].set_active(True)
            self.sh_users = []
            self.sh_users_render()
            self.sh_c_force.set_active(True)
            self.sh_edit_avail = True
            self.sh_mode_changed()

        def sh_new(self, *_):
            self.sh_editing = None
            self.sh_clear_form()
            self.sh_exp.set_label("Új megosztás")
            self.sh_exp.set_expanded(True)
            self.sh_e["name"].grab_focus()

        def sh_edit(self, s):
            self.sh_clear_form()
            self.sh_editing = s["name"]
            e = self.sh_e
            e["name"].set_text(s["name"])
            e["name"].set_sensitive(False)
            e["path"].set_text(s["path"])
            e["comment"].set_text(s.get("comment") or "")
            self.sh_radios[s["mode"]].set_active(True)
            self.sh_users = [dict(u) for u in s["users"]]
            self.sh_users_render()
            self.sh_c_force.set_active(bool(s.get("force_user")))
            self.sh_edit_avail = s.get("available", True)
            self.sh_exp.set_label(f"Megosztás szerkesztése: {s['name']}")
            self.sh_exp.set_expanded(True)

        def sh_browse(self, *_):
            d = Gtk.FileChooserDialog(title="Megosztandó mappa kiválasztása", transient_for=self,
                                      action=Gtk.FileChooserAction.SELECT_FOLDER)
            d.add_buttons("Mégse", Gtk.ResponseType.CANCEL, "Kiválasztás", Gtk.ResponseType.OK)
            cur = self.sh_e["path"].get_text().strip()
            d.set_current_folder(cur if cur.startswith("/") and os.path.isdir(cur) else os.path.expanduser("~"))
            path = d.get_filename() if d.run() == Gtk.ResponseType.OK else None
            d.destroy()
            if path:
                self.sh_e["path"].set_text(path)
                if not self.sh_e["name"].get_text().strip() and self.sh_editing is None:
                    stem = re.sub(r"[^A-Za-z0-9_.-]", "", os.path.basename(path.rstrip("/")))[:32]
                    self.sh_e["name"].set_text(stem)

        def sh_save(self, *_):
            e = self.sh_e
            name, path = e["name"].get_text().strip(), e["path"].get_text().strip()
            mode = self.sh_mode()
            edit = self.sh_editing is not None
            if not SHARE_NAME_RE.fullmatch(name) or name.lower() in SHARE_RESERVED:
                self.say(1, "A megosztás neve 1–32 karakter lehet: betű, szám, _ . -")
                return
            if not path.startswith("/") or not os.path.isdir(path):
                self.say(1, "Válaszd ki a megosztandó mappát.")
                return
            if not share_path_ok(os.path.realpath(path)):
                self.say(1, "Csak a /home, /srv, /mnt, /media, /opt, /data és /shares alatti mappa osztható meg.")
                return
            if mode == "users" and not self.sh_users:
                self.say(1, "Adj hozzá legalább egy felhasználót, vagy válassz jelszó nélküli hozzáférést.")
                return
            if mode == "guest_rw" and not self.confirm(
                    "Bárki, aki eléri ezt a gépet a hálózaton, jelszó nélkül módosíthatja és törölheti a mappa "
                    "tartalmát. Biztosan így állítod be?"):
                return
            self.run_task([("share_save", {"name": name, "path": path, "comment": e["comment"].get_text().strip(),
                                           "mode": mode, "users": self.sh_users,
                                           "force_owner": self.sh_c_force.get_active(),
                                           "available": self.sh_edit_avail if edit else True,
                                           "edit": edit})], self.sh_saved)

        def sh_saved(self, rc, msg, data):
            self.sh_done(rc, msg, data)
            if rc == 0:
                self.sh_cancel()

        def sh_cancel(self, *_):
            self.sh_editing = None
            self.sh_clear_form()
            self.sh_exp.set_expanded(False)

        # --------------------------------------------------------------- Rendszer
        def page_system(self):
            b = self.mk_page("Rendszer", "A műveletek terminálban futnak, rendszergazdai jelszót kér a rendszer.")
            self.script_row(b, "Rendszergazdai eszközök telepítése",
                            "A meglévő add-admin-tools.sh futtatása.", "admin_tools", "Indítás terminálban")
            self.script_row(b, "Rendszergazdai eszközök eltávolítása",
                            "Az add-admin-tools.sh által telepített csomagok és WinBox eltávolítása.",
                            "remove_admin_tools", "Eltávolítás",
                            "Eltávolítod a rendszergazdai eszközöket és a WinBoxot?")
            self.script_row(b, "Szükségtelen kernelek törlése",
                            "A meglévő old-kernel-remover futtatása.", "old_kernels", "Indítás terminálban",
                            "Törlöd a régi, már nem használt kerneleket?")
            return b

    win = Win(helper)
    if run:
        Gtk.main()
    return win


# ------------------------------------------------------------- belépési pont
def main():
    a = sys.argv[1:]
    if "--helper" in a:
        helper_main()
        return
    if a[:1] == ["--install"]:
        sys.exit(install_main(a[1] if len(a) > 1 else INSTALL_PATH))
    if "--uninstall" in a:
        sys.exit(uninstall_main() if os.geteuid() == 0 else run_elevated(["--uninstall"]))
    if a[:1] == ["--vpn-user"]:
        if len(a) != 2:
            sys.exit(f"Használat: {APP_NAME} --vpn-user FELHASZNÁLÓ")
        sys.exit(vpn_user_main(a[1]) if os.geteuid() == 0 else run_elevated(["--vpn-user", a[1]]))
    if a[:1] == ["--run-updates"]:
        sys.exit(updates_cli_main() if os.geteuid() == 0 else run_elevated(["--run-updates"]))
    me = os.path.realpath(__file__)
    if os.geteuid() == 0:
        rc = install_main(me)
        print("Kész. Normál felhasználóként indítsd: ciszterci-admin (vagy az alkalmazásmenüből).")
        sys.exit(rc)
    tried = os.environ.get("KOLIBRI_TRIED") == "1"
    if me != INSTALL_PATH:
        if not (self_installed() and same_file(me, INSTALL_PATH) and deps_ok()):
            note("Első indítás: függőségek telepítése és beépülés a rendszerbe…")
            if run_elevated(["--install", me]) != 0:
                sys.exit(f"A telepítés nem sikerült. Részletek: {LOG}")
        os.environ["KOLIBRI_TRIED"] = "1"
        os.execv(sys.executable, [sys.executable, INSTALL_PATH] + a)
    if not deps_ok():
        if tried:
            sys.exit(f"Hiányzó függőség a telepítés után is. Részletek: {LOG}")
        note("Hiányzó függőségek pótlása…")
        if run_elevated(["--install", me]) != 0:
            sys.exit(f"A telepítés nem sikerült. Részletek: {LOG}")
        os.environ["KOLIBRI_TRIED"] = "1"
        os.execv(sys.executable, [sys.executable, INSTALL_PATH] + a)
    gui_main()


if __name__ == "__main__":
    main()
