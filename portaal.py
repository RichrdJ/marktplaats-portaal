#!/usr/bin/env python3
"""Marktplaats-portaal: beheer je advertenties lokaal en herplaats ze halfautomatisch.

Geen extra installaties nodig: alleen Python 3 en Google Chrome.
Het portaal stuurt een apart Chrome-venster aan (eigen profiel in data/chrome-profile)
waarin je zelf inlogt. Wachtwoorden worden nergens door het portaal opgeslagen of ingevuld.
"""
import base64, hashlib, hmac, json, os, re, shutil, socket, struct, subprocess, sys, threading, time, uuid
import urllib.request
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, "data")
PHOTOS = os.path.join(DATA, "photos")
ADS_FILE = os.path.join(DATA, "ads.json")
PROFILE = os.environ.get("PORTAAL_PROFILE") or os.path.join(DATA, "chrome-profile")
HOST = os.environ.get("PORTAAL_HOST", "127.0.0.1")
# Hostnamen waarop het portaal mag worden benaderd (bijv. de naam of het IP-adres van je server).
ALLOWED_HOSTS = {"localhost", "127.0.0.1"} | {h.strip() for h in os.environ.get("PORTAAL_ALLOWED_HOSTS", "").split(",") if h.strip()}
# Inloggen via de webpagina is verplicht zodra het portaal vanaf het netwerk bereikbaar is (zoals in Docker).
AUTH_REQUIRED = os.environ.get("PORTAAL_AUTH", "") == "1" or HOST not in ("127.0.0.1", "localhost")
AUTH_FILE = os.path.join(DATA, "auth.json")
VNC_PASSWORD = os.environ.get("PORTAAL_VNC_PASSWORD", "")  # willekeurig per containerstart, alleen zichtbaar na inloggen
SESSIONS = {}  # token -> verloopt (tijdstip)
SESSION_DAYS = 30
CHROME_FLAGS = os.environ.get("PORTAAL_CHROME_FLAGS", "").split()
VNC_PORT = os.environ.get("PORTAAL_VNC_PORT", "")  # gezet in de Docker-versie: poort van de meekijkpagina
PORT = int(os.environ.get("PORTAAL_PORT", "8765"))
CDP_PORT = int(os.environ.get("PORTAAL_CDP_PORT", "9333"))
CHROME = os.environ.get("PORTAAL_CHROME", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
MP = "https://www.marktplaats.nl"
SELL_PAGE = MP + "/my-account/sell/index.html"
ITEM_RE = re.compile(r"\b([am]\d{8,})\b")

os.makedirs(PHOTOS, exist_ok=True)
lock = threading.RLock()
VERSION = "1.7.0"
LOG_FILE = os.path.join(DATA, "log.jsonl")


# ---------------------------------------------------------------- opslag
def load_ads():
    with lock:
        if not os.path.exists(ADS_FILE):
            return []
        with open(ADS_FILE, encoding="utf-8") as f:
            return json.load(f)


def save_ads(ads):
    with lock:
        tmp = ADS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(ads, f, ensure_ascii=False, indent=2)
        os.replace(tmp, ADS_FILE)


def get_ad(ad_id):
    return next((a for a in load_ads() if a["id"] == ad_id), None)


def update_ad(ad_id, **fields):
    with lock:
        ads = load_ads()
        for a in ads:
            if a["id"] == ad_id:
                a.update(fields)
        save_ads(ads)


def add_history(ad_id, text):
    with lock:
        ads = load_ads()
        for a in ads:
            if a["id"] == ad_id:
                a.setdefault("history", []).insert(0, {"at": now(), "text": text})
                a["history"] = a["history"][:30]
        save_ads(ads)


SETTINGS_FILE = os.path.join(DATA, "settings.json")
DEFAULT_SETTINGS = {"autoPlace": True}


def load_settings():
    out = dict(DEFAULT_SETTINGS)
    try:
        with open(SETTINGS_FILE) as f:
            out.update({k: v for k, v in json.load(f).items() if k in DEFAULT_SETTINGS})
    except Exception:
        pass
    return out


def save_settings(new):
    with lock:
        cur = load_settings()
        cur.update({k: bool(v) for k, v in new.items() if k in DEFAULT_SETTINGS})
        with open(SETTINGS_FILE, "w") as f:
            json.dump(cur, f)
        return cur


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def safe_name(name):
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", os.path.basename(name or "foto.jpg"))
    return name[-60:] or "foto.jpg"


def upsert_ad(body):
    with lock:
        ads = load_ads()
        ad = next((a for a in ads if a["id"] == body.get("id")), None)
        if ad is None:
            ad = {"id": uuid.uuid4().hex[:12], "created": now(), "photos": [], "history": []}
            ads.append(ad)
        for k in ("title", "description", "price", "priceType", "category", "mpUrl",
                  "categoryIds", "bucketId", "attributes", "deliveryMethod", "buyNow", "site", "vinted", "tweakers"):
            if k in body:
                ad[k] = (body[k] or "").strip() if isinstance(body[k], str) else body[k]
        if ad.get("site") == "vinted":
            m = re.search(r"/items/(\d+)", ad.get("mpUrl") or "")
        elif ad.get("site") == "tweakers":
            m = re.search(r"/aanbod/(\d+)(?:/|$)", ad.get("mpUrl") or "")
        else:
            m = ITEM_RE.search(ad.get("mpUrl") or "")
        ad["mpItemId"] = m.group(1) if m else ""
        if "photos" in body:
            folder = os.path.join(PHOTOS, ad["id"])
            os.makedirs(folder, exist_ok=True)
            keep = []
            for i, p in enumerate(body["photos"]):
                if p.get("file") and p["file"] in ad["photos"]:
                    keep.append(p["file"])
                elif p.get("data"):
                    raw = base64.b64decode(p["data"].split(",", 1)[-1])
                    fn = "%s-%s" % (uuid.uuid4().hex[:6], safe_name(p.get("name")))
                    with open(os.path.join(folder, fn), "wb") as f:
                        f.write(raw)
                    keep.append(fn)
            for old in ad["photos"]:
                if old not in keep:
                    try:
                        os.remove(os.path.join(folder, old))
                    except OSError:
                        pass
            ad["photos"] = keep
        ad["updated"] = now()
        save_ads(ads)
        return ad


def delete_ad(ad_id):
    with lock:
        save_ads([a for a in load_ads() if a["id"] != ad_id])
        shutil.rmtree(os.path.join(PHOTOS, ad_id), ignore_errors=True)


# ---------------------------------------------------------------- inloggen op het portaal
def pw_hash(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 200000).hex()


def auth_configured():
    return os.path.exists(AUTH_FILE)


def auth_set(password):
    salt = os.urandom(16).hex()
    tmp = AUTH_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"salt": salt, "hash": pw_hash(password, salt)}, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, AUTH_FILE)


def auth_check(password):
    try:
        with open(AUTH_FILE) as f:
            a = json.load(f)
        return hmac.compare_digest(pw_hash(password, a["salt"]), a["hash"])
    except Exception:
        return False


def new_session():
    token = base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")
    with lock:
        for t in [t for t, exp in SESSIONS.items() if exp < time.time()]:
            SESSIONS.pop(t, None)
        SESSIONS[token] = time.time() + SESSION_DAYS * 86400
    return token


# ---------------------------------------------------------------- Chrome (DevTools-protocol)
class WS:
    """Minimale websocket-client (alleen wat het DevTools-protocol nodig heeft)."""

    def __init__(self, url):
        u = urlparse(url)
        self.s = socket.create_connection((u.hostname, u.port), timeout=60)
        key = base64.b64encode(os.urandom(16)).decode()
        self.s.sendall((
            "GET %s HTTP/1.1\r\nHost: %s:%s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n" % (u.path, u.hostname, u.port, key)
        ).encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.s.recv(4096)
            if not chunk:
                raise ConnectionError("Chrome sloot de verbinding")
            buf += chunk
        head, self.buf = buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n")[0]:
            raise ConnectionError("Websocket geweigerd: %r" % head[:120])

    def _read(self, n):
        while len(self.buf) < n:
            chunk = self.s.recv(65536)
            if not chunk:
                raise ConnectionError("Verbinding met Chrome verbroken")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def _frame(self, opcode, payload):
        mask = os.urandom(4)
        n = len(payload)
        head = bytes([0x80 | opcode])
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        body = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self.s.sendall(head + mask + body)

    def send(self, text):
        self._frame(1, text.encode())

    def recv(self):
        data = b""
        while True:
            b0, b1 = self._read(2)
            op, n = b0 & 0x0F, b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            payload = self._read(n)
            if op == 8:
                raise ConnectionError("Chrome sloot de verbinding")
            if op == 9:
                self._frame(10, payload)
                continue
            if op == 10:
                continue
            data += payload
            if b0 & 0x80:
                return data.decode("utf-8", "replace")

    def close(self):
        try:
            self.s.close()
        except OSError:
            pass


def cdp_http(path, method="GET"):
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (CDP_PORT, path), method=method)
    with urllib.request.urlopen(req, timeout=3) as r:
        return json.loads(r.read().decode())


def chrome_running():
    try:
        cdp_http("/json/version")
        return True
    except Exception:
        return False


def ensure_chrome(url=MP + "/"):
    if chrome_running():
        return
    if not os.path.exists(CHROME):
        raise RuntimeError("Google Chrome niet gevonden op %s" % CHROME)
    os.makedirs(PROFILE, exist_ok=True)
    subprocess.Popen(
        [CHROME, "--remote-debugging-port=%d" % CDP_PORT, "--user-data-dir=" + PROFILE,
         "--no-first-run", "--no-default-browser-check"] + CHROME_FLAGS + [url],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(60):
        time.sleep(0.5)
        if chrome_running():
            time.sleep(1)
            return
    raise RuntimeError("Chrome startte niet op")


class Page:
    """Eén tabblad in het portaal-Chrome."""

    def __init__(self, host="marktplaats.nl"):
        ensure_chrome()
        pages = [t for t in cdp_http("/json") if t.get("type") == "page"]
        target = next((t for t in pages if host in t.get("url", "")), None)
        if target is None:  # eigen tabblad per site, zodat taken elkaars pagina niet overschrijven
            blank = next((t for t in pages if t.get("url", "") in ("about:blank", "chrome://newtab/", "chrome://new-tab-page/")), None)
            target = blank or cdp_http("/json/new?https://www.%s/" % host, "PUT")
            time.sleep(1.5)
        self.ws = WS(target["webSocketDebuggerUrl"])
        self.n = 0
        self.cmd("Page.enable")
        try:  # een nog openstaande 'pagina verlaten?'-melding van een eerdere taak wegklikken
            self.cmd("Page.handleJavaScriptDialog", {"accept": True})
        except RuntimeError:
            pass
        self.cmd("Page.bringToFront")

    def cmd(self, method, params=None):
        self.n += 1
        want = self.n
        self.ws.send(json.dumps({"id": want, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("method") == "Page.javascriptDialogOpening":
                # 'Pagina verlaten?' van een half ingevuld formulier bevestigen en een losse melding wegklikken;
                # elke andere vraag van de pagina wordt geannuleerd, zodat het portaal nooit ongevraagd ergens 'ja' op zegt.
                kind = msg.get("params", {}).get("type")
                self.n += 1
                self.ws.send(json.dumps({"id": self.n, "method": "Page.handleJavaScriptDialog",
                                         "params": {"accept": kind in ("beforeunload", "alert")}}))
                continue
            if msg.get("id") == want:
                if "error" in msg:
                    raise RuntimeError("%s: %s" % (method, msg["error"].get("message")))
                return msg.get("result", {})

    def eval(self, js):
        r = self.cmd("Runtime.evaluate", {"expression": js, "returnByValue": True, "awaitPromise": True})
        if "exceptionDetails" in r:
            raise RuntimeError("Scriptfout in pagina: %s" % r["exceptionDetails"].get("text"))
        return r.get("result", {}).get("value")

    def try_eval(self, js, default=None):
        try:
            return self.eval(js)
        except Exception:
            return default

    def url(self):
        return self.try_eval("location.href", "") or ""

    def goto(self, url):
        self.cmd("Page.navigate", {"url": url})
        for _ in range(60):
            time.sleep(0.5)
            if self.try_eval("document.readyState") == "complete":
                break
        time.sleep(1.2)

    def type_into(self, kind, text):
        """Zet de cursor in het veld (inhoud geselecteerd) en typ de tekst als gebruikersinvoer."""
        self.eval(HELPERS)
        if not self.eval("__pf.focus(%s)" % json.dumps(kind)):
            return False
        time.sleep(0.2)
        lines = text.split("\n") if kind == "description" else [text]
        for i, line in enumerate(lines):
            if i:  # regeleinde als echte Enter-toets, zodat de teksteditor er een nieuwe regel van maakt
                for t in ("keyDown", "keyUp"):
                    self.cmd("Input.dispatchKeyEvent", {"type": t, "key": "Enter", "code": "Enter",
                                                        "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13,
                                                        **({"text": "\r"} if t == "keyDown" else {})})
            if line:
                self.cmd("Input.insertText", {"text": line})
        time.sleep(0.3)
        return True

    def set_files(self, paths, selector="input[type=file]"):
        doc = self.cmd("DOM.getDocument", {"depth": 0})
        node = self.cmd("DOM.querySelector", {"nodeId": doc["root"]["nodeId"], "selector": selector})
        if not node.get("nodeId"):
            return False
        self.cmd("DOM.setFileInputFiles", {"files": paths, "nodeId": node["nodeId"]})
        return True

    def close(self):
        self.ws.close()


# Zoekt velden op naam/label, zodat kleine wijzigingen op Marktplaats het portaal niet meteen breken.
HELPERS = r"""
(function(){
 const vis=e=>e&&e.offsetParent!==null&&!e.disabled;
 const first=sel=>[...document.querySelectorAll(sel)].find(vis)||null;
 const byLabel=re=>{for(const l of document.querySelectorAll('label')){if(re.test(l.textContent)){
   const c=l.control||l.querySelector('input,textarea,[contenteditable="true"]');if(vis(c))return c;}}return null;};
 window.__pf={
  find(kind){
   if(kind==='title') return first('input[name="title"],input#title,input[name*="title" i],input[id*="title" i]')||byLabel(/titel/i)||first('input[placeholder*="titel" i]');
   if(kind==='description') return first('textarea[name*="description" i],textarea[id*="description" i],[contenteditable="true"],[contenteditable=""]')||byLabel(/beschrijving|omschrijving/i)||first('textarea');
   if(kind==='price') return first('input[name*="price" i],input[id*="price" i],input[name*="prijs" i],input[id*="prijs" i]')||byLabel(/prijs/i);
   return null;},
  has(kind){return !!this.find(kind);},
  setSelect(id,val){const e=document.getElementById(id);if(!e||e.disabled)return false;
   const o=[...e.options].find(o=>o.value==String(val)||o.text.trim()==String(val));if(!o)return false;
   if(e.value!==o.value){Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype,'value').set.call(e,o.value);
    e.dispatchEvent(new Event('change',{bubbles:true}));}return true;},
  check(id){const e=document.getElementById(id);if(!e)return false;if(!e.checked)e.click();return true;},
  focusId(id){const e=document.getElementById(id);if(!e)return false;e.scrollIntoView({block:'center'});e.focus();if(e.select)e.select();return true;},
  focus(kind){const e=this.find(kind);if(!e)return false;e.scrollIntoView({block:'center'});e.focus();
   if(typeof e.select==='function')e.select();
   else{const r=document.createRange();r.selectNodeContents(e);const s=getSelection();s.removeAllRanges();s.addRange(r);}
   return true;}
 };return true;})()
"""

EXTRACT_AD = r"""
(function(){
 const l=(window.__CONFIG__||{}).listing; if(!l) return null;
 const imgs=((l.gallery||{}).imageUrls||[]);
 if(l.categoryInformation){
  const c=l.categoryInformation,p=l.price||{};
  const html=(l.description||'').replace(/<br\s*\/?>/gi,'\n').replace(/<\/(p|div|li)>/gi,'\n');
  const text=new DOMParser().parseFromString(html,'text/html').body.textContent.replace(/\n{3,}/g,'\n\n').trim();
  return {itemId:l.itemId,title:l.title,description:text,priceCents:p.priceCent||0,priceType:p.priceType||'FIXED',
   category:(c.parentCategoryName?c.parentCategoryName+' > ':'')+c.categoryName,categoryIds:[c.parentCategoryId,c.categoryId],
   attributes:(l.attributes||[]).map(a=>({key:a.key,label:a.label,type:a.attributeType,
     values:(a.values&&a.values.length)?a.values.map(v=>v.key):(a.value?[a.value]:[])})),
   deliveryMethod:l.deliveryMethod||'',images:imgs,url:location.origin+'/seller/view/'+l.itemId};
 }
 const d=document.querySelector('[class*="Description-module-description"],[data-collapsable]');
 const p=l.priceInfo||{};
 return {itemId:l.itemId,title:l.title,description:d?d.innerText.replace(/\n{3,}/g,'\n\n').trim():'',
  priceCents:p.priceCents||0,priceType:p.priceType||'',
  category:l.category?((l.category.parentName?l.category.parentName+' > ':'')+l.category.name):'',
  categoryIds:l.category?[l.category.parentId,l.category.id]:[],attributes:[],deliveryMethod:'',
  images:imgs,url:location.origin+location.pathname};
})()
"""

DIAGNOSE = r"""
(function(){
 const lab=e=>{const l=e.labels&&e.labels[0];return (l?l.textContent:(e.getAttribute('aria-label')||'')).trim().slice(0,60)};
 return {url:location.href,title:document.title,
  fields:[...document.querySelectorAll('input,textarea,select,[contenteditable]')].slice(0,120).map(e=>({tag:e.tagName,type:e.type||'',name:e.name||'',id:e.id||'',
    placeholder:e.placeholder||'',label:lab(e),visible:e.offsetParent!==null,testid:e.getAttribute('data-testid')||''})),
  buttons:[...document.querySelectorAll('button,a[role=button],[role=button]')].slice(0,120).map(e=>({text:(e.innerText||'').trim().slice(0,50),
    id:e.id||'',cls:(e.className||'').toString().slice(0,60),testid:e.getAttribute('data-testid')||'',visible:e.offsetParent!==null})).filter(b=>b.text)};
})()
"""


# ---------------------------------------------------------------- taken (één tegelijk)
JOB = {"id": 0, "state": "idle", "title": "", "steps": [], "skip": False, "cancel": False, "canSkip": False}


class Stop(Exception):
    pass


def log(msg, kind="info"):
    JOB["steps"].append({"at": time.strftime("%H:%M:%S"), "msg": msg, "kind": kind})
    try:  # ook op schijf, zodat het logboek een herstart overleeft
        with lock, open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps({"at": now(), "job": JOB["title"], "kind": kind, "msg": msg}, ensure_ascii=False) + "\n")
    except OSError:
        pass


def read_log(limit=300):
    try:
        with open(LOG_FILE, encoding="utf-8") as f:
            lines = f.readlines()[-limit:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def trim_log(keep=3000):
    try:
        if os.path.getsize(LOG_FILE) < 1024 * 1024:
            return
        with lock:
            with open(LOG_FILE, encoding="utf-8") as f:
                lines = f.readlines()[-keep:]
            with open(LOG_FILE, "w", encoding="utf-8") as f:
                f.writelines(lines)
    except OSError:
        pass


def checkpoint():
    """Stopt de taak als er op Annuleren is geklikt."""
    if JOB["cancel"]:
        raise Stop()


def countdown(seconds=5):
    """Korte bedenktijd in plaats van een bevestigingsvenster: herplaatsen vraagt verder geen handeling."""
    log("Start over %d seconden. Klik op Annuleren als dit een vergissing was." % seconds)
    wait_for(lambda: False, seconds)


def every(seconds, fn):
    """Controle die hooguit eens per 'seconds' echt wordt uitgevoerd (tussendoor: False)."""
    last = [0.0]

    def check():
        if time.time() - last[0] < seconds:
            return False
        last[0] = time.time()
        return fn()
    return check


def norm_title(text):
    return re.sub(r"\s+", " ", text or "").strip().casefold()


def wait_for(check, timeout, can_skip=False):
    """Wacht tot check() waar is. Geeft True, of 'skip' / False (tijd op) terug."""
    end = time.time() + timeout
    JOB["skip"] = False
    JOB["canSkip"] = can_skip
    try:
        while time.time() < end:
            if JOB["cancel"]:
                raise Stop()
            if can_skip and JOB["skip"]:
                return "skip"
            try:
                if check():
                    return True
            except ConnectionError:
                raise
            except Exception:
                pass
            time.sleep(1.5)
        return False
    finally:
        JOB["canSkip"] = False


def start_job(title, fn, *args, host="marktplaats.nl"):
    with lock:
        if JOB["state"] in ("running", "waiting"):
            raise RuntimeError("Er loopt al een taak. Wacht tot die klaar is of annuleer hem.")
        JOB.update(id=JOB["id"] + 1, state="running", title=title, steps=[], skip=False, cancel=False, canSkip=False)
    trim_log()

    def run():
        page = None
        try:
            page = Page(host)
            fn(page, *args)
            JOB["state"] = "done"
        except Stop:
            log("Geannuleerd.", "warn")
            JOB["state"] = "done"
        except Exception as e:
            log("Fout: %s" % e, "error")
            JOB["state"] = "error"
        finally:
            if page:
                page.close()

    threading.Thread(target=run, daemon=True).start()


def ensure_login(page):
    page.goto(SELL_PAGE)
    if "/identity/" in page.url() or "login" in page.url():
        log("Je bent niet ingelogd bij Marktplaats. Log zelf in in de browser van het portaal; daarna gaat het vanzelf verder.", "action")
        JOB["state"] = "waiting"
        ok = wait_for(lambda: "/identity/" not in page.url() and "login" not in page.url(), 600)
        JOB["state"] = "running"
        if not ok:
            raise RuntimeError("Niet ingelogd binnen 10 minuten.")
        log("Ingelogd.")
        page.goto(SELL_PAGE)


FORM_ERRORS_JS = r"""(function(){const vis=e=>{const r=e.getBoundingClientRect();return r.width>1&&r.height>1;};const out=new Set();
  document.querySelectorAll('[aria-invalid="true"]').forEach(e=>{const l=e.labels&&e.labels[0];out.add('veld '+(((l&&l.textContent)||e.name||e.id||'').trim()));});
  document.querySelectorAll('[class*="error" i],[class*="invalid" i],[role=alert]').forEach(e=>{if(!vis(e)||e.children.length>2)return;
    const t=(e.innerText||'').trim().replace(/\s+/g,' ');if(t&&t.length<160&&!/characters used/i.test(t))out.add(t);});
  return [...out].slice(0,6);})()"""
PICKER = "document.querySelector('#AutocmpleteDialog,.ReactModal__Content[role=dialog]')"


ACCOUNT_ADS_JS = r"""(async function(){const out=[],seen=new Set();
  for(let bn=1;bn<=20;bn++){
    const q=new URLSearchParams({batchNumber:String(bn),batchSize:'50',query:'',categoryId:'',inExpirationWindow:''});
    const r=await fetch('/my-account/sell/api/listings?'+q,{credentials:'same-origin',headers:{accept:'application/json'}});
    if(!r.ok)return null;const j=await r.json();const ads=j.ads;if(!Array.isArray(ads))return null;
    for(const a of ads){if(!seen.has(a.itemId)){seen.add(a.itemId);out.push([a.itemId,(a.title||'').trim()]);}}
    if(!ads.length||out.length>=(j.totalNumberOfResults||0))break;}
  return out;})()"""


def account_ads(page, tries=3):
    """Alle advertenties van het account als (nummer, titel), met dezelfde leesaanvraag die 'Mijn advertenties' zelf doet.
    Werkt vanaf elke Marktplaats-pagina. Geeft None als het uitlezen niet lukt."""
    for n in range(tries):
        rows = page.try_eval(ACCOUNT_ADS_JS, None)
        if rows is not None:
            return [(r[0], r[1]) for r in rows]
        if n + 1 < tries:
            time.sleep(1.5)
    return None


def save_diagnose(page):
    try:
        info = page.eval(DIAGNOSE)
        with open(os.path.join(DATA, "diagnose.json"), "w", encoding="utf-8") as f:
            json.dump(info, f, ensure_ascii=False, indent=2)
        return info
    except Exception:
        return None


# Venster 'Advertentie verwijderen' op Mijn advertenties. Gewoon geval: de knop 'Niet verkocht via Marktplaats';
# één klik daarop verwijdert de advertentie direct. Twee gevallen laat het portaal bewust aan jou over:
# 'sold' (er is via Marktplaats betaald: alleen 'Ja'/'Annuleren') en 'subscription' (betaald abonnement: 'Direct'/'Automatisch').
DELETE_DIALOG_JS = r"""(function(click){
  const bs=[...document.querySelectorAll('.ReactModal__Content button,[role=dialog] button')].filter(b=>b.offsetParent!==null);
  const has=x=>bs.find(b=>(b.innerText||'').trim().toLowerCase()===x);
  const ns=has('niet verkocht via marktplaats');
  if(ns){if(click)ns.click();return 'reason';}
  if(has('direct')&&has('automatisch'))return 'subscription';
  if(has('ja')&&has('annuleren'))return 'sold';
  return '';})(%s)"""
SELECT_AND_DELETE_JS = r"""(function(id){
  document.querySelectorAll('input[id^="select-ad-"]:checked').forEach(c=>{if(c.id!=='select-ad-'+id)c.click();});
  const c=document.getElementById('select-ad-'+id); if(!c) return false;
  c.scrollIntoView({block:'center'}); if(!c.checked) c.click();
  return new Promise(res=>setTimeout(()=>{
    const n=document.querySelectorAll('input[id^="select-ad-"]:checked').length;
    const b=document.querySelector('[data-testid="delete-ads-button"]');
    if(n!==1||!c.checked||!b||b.disabled) return res(false);
    b.click(); res(true);},600));
})(%s)"""


def remove_old(page, item_id):
    """Verwijdert de oude advertentie op 'Mijn advertenties'. Geeft True als die weg is, False als de gebruiker
    het verwijderen overslaat; stopt de taak als het niet lukt."""
    row = "!!document.getElementById(%s)" % json.dumps("ad-listing-row-" + item_id)

    def is_gone():  # bevestigd weg: staat niet meer in de lijst van het account
        ads = account_ads(page, tries=1)
        return (item_id not in [i for i, _ in ads]) if ads is not None else not page.eval(row)

    ask = ""
    for attempt in (1, 2):
        checkpoint()
        kind = ""
        if wait_for(lambda: page.eval(row), 10) is True and page.try_eval(SELECT_AND_DELETE_JS % json.dumps(item_id), False):
            found = {}

            def dialog():
                found["kind"] = page.eval(DELETE_DIALOG_JS % "true")
                return bool(found["kind"])

            wait_for(dialog, 12)
            kind = found.get("kind", "")
        if kind == "reason":
            log("Verwijderen gestart met reden 'Niet verkocht via Marktplaats'.")
            found = {}
            gone = every(2.5, is_gone)

            def finished():
                if gone():
                    return True
                found["kind"] = page.eval(DELETE_DIALOG_JS % "false")
                return found["kind"] == "subscription"

            wait_for(finished, 25)
            if is_gone():
                log("Oude advertentie is verwijderd.")
                return True
            if found.get("kind") == "subscription":
                ask = ("Deze advertentie heeft een lopend betaald abonnement. Kies in de browser zelf 'Direct' (nu verwijderen) "
                       "of 'Automatisch', of klik hier op Overslaan.")
                break
        elif kind == "sold":
            ask = ("Marktplaats meldt dat er voor deze advertentie via Marktplaats is betaald. Bevestig het verwijderen zelf met 'Ja' "
                   "in de browser als je hem toch opnieuw wilt plaatsen, of klik hier op Annuleren.")
            break
        elif kind == "subscription":
            ask = "Deze advertentie heeft een lopend betaald abonnement. Kies in de browser zelf 'Direct' of 'Automatisch', of klik hier op Overslaan."
            break
        if attempt == 1:
            log("Verwijderen is nog niet gelukt; tweede poging.", "warn")
            page.goto(SELL_PAGE)
            if is_gone():
                log("Oude advertentie is verwijderd.")
                return True
    log(ask or "Het verwijderen is niet gelukt. Verwijder de oude advertentie zelf in de browser, of klik hier op Overslaan.", "action")
    JOB["state"] = "waiting"
    res = wait_for(every(3, is_gone), 300, can_skip=True)
    JOB["state"] = "running"
    if res is True:
        log("Oude advertentie is verwijderd.")
        return True
    if res == "skip":
        log("Verwijderen overgeslagen; de oude advertentie blijft staan.", "warn")
        return False
    else:
        raise RuntimeError("De oude advertentie kon niet worden verwijderd. Er is niets geplaatst, om een dubbele advertentie te voorkomen.")


def fmt_price(price):
    p = (price or "").replace("€", "").replace(" ", "").replace(".", "").strip()
    return p[:-3] if p.endswith(",00") else p


def open_form(page, ad):
    """Opent het plaatsformulier in de juiste categorie. Geeft False als de gebruiker moet kiezen."""
    ids = ad.get("categoryIds") or []
    title = ad["title"]
    has_form = lambda: page.eval(HELPERS) and page.eval("!!document.getElementById('title_nl-NL')||__pf.has('description')")
    if len(ids) == 2 and ad.get("bucketId"):
        from urllib.parse import quote
        page.goto("%s/plaats/%s/%s?bucketId=%s&title=%s" % (MP, ids[0], ids[1], ad["bucketId"], quote(title)))
        if wait_for(has_form, 12) is True:
            return True
    page.goto(MP + "/plaats")
    if wait_for(lambda: page.eval(HELPERS) and page.eval("__pf.has('title')"), 15) is True:
        page.type_into("title", title)
    if len(ids) == 2 and page.try_eval("__pf.setSelect('cat_sel_1',%s)" % json.dumps(ids[0]), False):
        time.sleep(1.2)
        found = page.try_eval("__pf.setSelect('cat_sel_2',%s)" % json.dumps(ids[1]), False)
        if not found:
            opts = page.try_eval("[...document.getElementById('cat_sel_2').options].map(o=>o.value).filter(Boolean)", []) or []
            for v in opts:
                page.eval("__pf.setSelect('cat_sel_2',%s)" % json.dumps(v))
                time.sleep(0.9)
                if page.try_eval("__pf.setSelect('cat_sel_3',%s)" % json.dumps(ids[1]), False):
                    found = True
                    break
        time.sleep(0.8)
        if found and page.try_eval("(b=>b&&!b.disabled&&(b.click(),true))(document.querySelector('[data-testid=redirectToPlaceAd]'))", False):
            if wait_for(has_form, 15) is True:
                m = re.search(r"bucketId=(\d+)", page.url())
                if m:
                    update_ad(ad["id"], bucketId=m.group(1))
                log("Categorie gekozen: %s." % (ad.get("category") or ids[1]))
                return True
    hint = (" (was: %s)" % ad["category"]) if ad.get("category") else ""
    log("Kies in de browser van het portaal de categorie%s en klik op Verder. Het portaal vult daarna de rest in." % hint, "action")
    JOB["state"] = "waiting"
    ok = wait_for(has_form, 600)
    JOB["state"] = "running"
    if not ok:
        raise RuntimeError("Formulier niet bereikt binnen 10 minuten.")
    return True


def pick_in_dialog(page, field_id, value):
    """Kenmerk met een keuzevenster (zoals Merk): venster openen, de waarde zoeken en aanklikken."""
    field = "document.getElementById(%s)" % json.dumps(field_id)
    if not page.try_eval("(e=>{const b=e&&e.closest('button[aria-haspopup]');if(!b)return false;"
                         "b.scrollIntoView({block:'center'});b.click();return true})(%s)" % field, False):
        return None  # gewoon tekstveld, geen keuzevenster
    try:
        search = "(d=>d&&d.querySelector('input[role=combobox],input[type=text]'))(%s)" % PICKER
        if wait_for(lambda: page.eval("!!%s" % search), 6) is not True:
            return False
        page.eval("(i=>{i.focus();i.select();})(%s)" % search)
        time.sleep(0.2)
        page.cmd("Input.insertText", {"text": value})
        pick = r"""(v=>{const d=%s;if(!d)return false;const t=b=>(b.innerText||'').trim();
            const bs=[...d.querySelectorAll('button.hz-HubControl')];
            const b=bs.find(b=>t(b)===v)||bs.find(b=>t(b)==='"'+v+'" gebruiken')||bs.find(b=>t(b).toLowerCase()===v.toLowerCase());
            if(!b)return false;b.click();return true;})(%s)""" % (PICKER, json.dumps(value))
        time.sleep(1.2)  # suggesties laten laden
        if wait_for(lambda: page.eval(pick), 6) is not True:
            return False
        return wait_for(lambda: (page.eval("%s.value" % field) or "").strip().lower() == value.strip().lower(), 5) is True
    finally:  # het venster mag nooit open blijven staan
        page.try_eval("(d=>{const b=d&&d.querySelector('button[aria-label=\"Close\"],button[aria-label=\"Sluiten\"]');if(b)b.click();})(%s)" % PICKER)
        time.sleep(0.4)


def fill_form(page, ad):
    """Vult het plaatsformulier in. Klikt nergens op plaatsen of betalen."""
    time.sleep(3)  # formulier laten uitladen (Marktplaats kan een eerder concept terugzetten)
    page.eval(HELPERS)
    done, missed = [], []
    # Foto's uit een eerder, niet afgemaakt concept weghalen, zodat advertenties niet door elkaar lopen.
    stale = page.try_eval(r"""(async function(){let n=0;for(let i=0;i<40;i++){
        const img=document.querySelector('img[data-testid^="uploaded-image-"]');if(!img)break;
        const li=img.closest('li')||img.parentElement.parentElement;const b=li&&li.querySelector('button[aria-label="delete"]');
        if(!b)break;b.click();n++;await new Promise(r=>setTimeout(r,500));}return n;})()""", 0)
    if stale:
        log("Er stond nog een concept in het formulier; %d oude foto's zijn daaruit verwijderd." % stale, "warn")
    files = [os.path.join(PHOTOS, ad["id"], f) for f in ad.get("photos", [])]
    files = [f for f in files if os.path.exists(f)]
    if files:
        ok = False
        try:
            ok = page.set_files(files)
        except Exception:
            pass
        (done if ok else missed).append("%d foto's" % len(files))
    (done if page.type_into("title", ad["title"]) else missed).append("titel")
    (done if page.type_into("description", ad.get("description", "")) else missed).append("beschrijving")

    attr_missed = []
    for a in ad.get("attributes") or []:
        key, vals, ok = a.get("key"), a.get("values") or [], False
        if not vals:
            continue
        if a.get("type") == "SINGLE_SELECT":
            ok = page.try_eval("__pf.setSelect(%s,%s)" % (json.dumps("singleSelectAttribute[%s]" % key), json.dumps(vals[0])), False)
        elif a.get("type") == "MULTI_SELECT":
            ok = all(page.try_eval("__pf.check(%s)" % json.dumps("multiSelectAttribute[%s]-%s" % (key, v)), False) for v in vals)
        elif a.get("type") == "TEXT":
            ok = pick_in_dialog(page, "textAttribute[%s]" % key, vals[0])
            if ok is None and page.try_eval("__pf.focusId(%s)" % json.dumps("textAttribute[%s]" % key), False):
                page.cmd("Input.insertText", {"text": vals[0]})
                time.sleep(0.4)
                ok = bool(page.try_eval("document.getElementById(%s).value" % json.dumps("textAttribute[%s]" % key), ""))
        if not ok:
            attr_missed.append("%s: %s" % (a.get("label") or key, ", ".join(vals)))
    if ad.get("attributes"):
        done.append("kenmerken")
    if ad.get("deliveryMethod"):
        if not page.try_eval("__pf.check(%s)" % json.dumps(ad["deliveryMethod"].replace(" ", "_")), False):
            attr_missed.append("Levering: %s" % ad["deliveryMethod"])

    if page.try_eval("__pf.check('Radio-kleinPakket-s')", False):
        done.append("pakketformaat klein pakket")

    ptype = {"BIDDING": "FAST_BID"}.get(ad.get("priceType") or "FIXED", ad.get("priceType") or "FIXED")
    if page.try_eval("__pf.setSelect('Dropdown-prijstype',%s)" % json.dumps(ptype), False):
        time.sleep(0.5)
        if ad.get("price") and ptype in ("FIXED", "FAST_BID"):
            (done if page.type_into("price", fmt_price(ad["price"])) else missed).append("prijs")
    else:
        missed.append("prijstype (%s)" % ptype)
    if ad.get("buyNow", True) and ptype == "FIXED":
        time.sleep(0.5)
        page.try_eval("__pf.check('syi-buy-now-switch-input')")
        time.sleep(0.5)
        if page.try_eval("(e=>!!e&&e.checked)(document.getElementById('syi-buy-now-switch-input'))", False):
            done.append("Direct Kopen aan")
        else:
            missed.append("Direct Kopen inschakelen")
    if not page.try_eval("__pf.check('feature-FREE')", False):
        missed.append("pakket 'Gratis' aanvinken")
    page.try_eval("document.activeElement&&document.activeElement.blur()")

    # Nacontrole: staat er precies wat er hoort te staan?
    count_js = "document.querySelectorAll('img[data-testid^=\"uploaded-image-\"]').length"
    if files:
        end = time.time() + 25
        while time.time() < end and (page.try_eval(count_js, 0) or 0) < len(files):
            time.sleep(1)
    squash = lambda t: re.sub(r"\s+", "", t or "")
    got = page.try_eval("""({t:(document.getElementById('title_nl-NL')||{}).value||'',
        d:(document.getElementById('DescriptionEditor_nl-NL')||{}).innerText||'',n:%s})""" % count_js, {}) or {}
    problems = []
    if got.get("t", "").strip() != ad["title"].strip():
        problems.append("titel wijkt af")
    if squash(got.get("d")) != squash(ad.get("description")):
        problems.append("beschrijving wijkt af")
    if got.get("n", 0) != len(files):
        problems.append("%s foto's in het formulier in plaats van %d" % (got.get("n", 0), len(files)))
    page.try_eval("window.scrollTo(0,0)")
    if done:
        log("Ingevuld: %s. Het gratis pakket is geselecteerd." % ", ".join(done))
    if missed:
        log("Niet automatisch gelukt: %s. Vul dit zelf in." % ", ".join(missed), "warn")
    if attr_missed:
        log("Controleer zelf deze kenmerken: %s." % "; ".join(attr_missed), "warn")
    if problems:
        log("Nacontrole van het formulier: %s. Corrigeer dit in de browser voordat je plaatst." % "; ".join(problems), "warn")
    return done, missed + attr_missed, not problems and not missed


def job_repost(page, ad_id):
    ad = get_ad(ad_id)
    if not ad:
        raise RuntimeError("Advertentie niet gevonden.")
    log("Start met '%s'." % ad["title"])
    old_id = ad.get("mpItemId") or ""
    if old_id:
        countdown()
    ensure_login(page)
    ads = account_ads(page)
    if ads is None:
        raise RuntimeError("Kon je advertenties op Marktplaats niet uitlezen. Er is niets gewijzigd; probeer het later opnieuw.")
    title = norm_title(ad["title"])
    if (old_id or ad.get("lastPosted") or ad.get("wasLive")) and old_id not in [i for i, _ in ads]:
        # Elders opnieuw geplaatst (ander portaal of met de hand)? Dan dezelfde advertentie op titel terugvinden,
        # zodat er geen tweede advertentie naast komt te staan.
        taken = {a.get("mpItemId") for a in load_ads() if a["id"] != ad_id}
        same = [i for i, t in ads if norm_title(t) == title and i not in taken]
        if len(same) > 1:
            raise RuntimeError("Er staan %d advertenties met deze titel op je account; het portaal weet niet welke vervangen moet worden. "
                               "Plak de juiste link bij Bewerken en probeer het opnieuw." % len(same))
        if same:
            log("Deze advertentie staat nu onder nummer %s op Marktplaats%s; die wordt vervangen."
                % (same[0], (" (was %s)" % old_id) if old_id else ""))
            old_id = same[0]
            update_ad(ad_id, mpItemId=old_id, mpUrl=MP + "/seller/view/" + old_id)
        elif old_id:
            log("Oude advertentie %s staat niet meer op Marktplaats; er wordt alleen een nieuwe geplaatst." % old_id)
            old_id = ""
    before = {i for i, _ in ads} - {old_id}
    if old_id and remove_old(page, old_id):
        # Staat nu niet meer op Marktplaats, ook als het plaatsen straks niet lukt. 'wasLive' onthoudt dat hij er
        # wel heeft gestaan, zodat een later toch geplaatste advertentie op titel wordt teruggevonden.
        update_ad(ad_id, mpItemId="", mpUrl="", wasLive=True)
    checkpoint()
    open_form(page, ad)
    checkpoint()
    _, _, verified = fill_form(page, get_ad(ad_id))
    form_path = urlparse(page.url()).path
    submit = json.dumps('[data-testid="place-listing-submit-button"]')
    found = {"id": ""}

    def new_ad():
        """Geplaatst = er staat een nieuwe advertentie op het account (bij voorkeur met dezelfde titel)."""
        new = [(i, t) for i, t in (account_ads(page, tries=1) or []) if i not in before and i != old_id]
        found["id"] = next((i for i, t in new if norm_title(t) == title), "") or (new[0][0] if len(new) == 1 else "")
        return bool(found["id"])

    def on_form():
        return urlparse(page.url()).path == form_path or bool(page.try_eval("!!document.querySelector(%s)" % submit, False))

    auto = load_settings()["autoPlace"]
    if auto and not verified:
        auto = False
        log("Automatisch plaatsen overgeslagen omdat het formulier niet klopt met de advertentie.", "warn")
    res = False
    if auto:
        checkpoint()
        time.sleep(2.5)  # foto's laten uploaden
        page.try_eval(r"""new Promise(res=>{let n=0;const t=setInterval(()=>{
            const busy=document.querySelector('[class*="ImageUploader"] [class*="oading" i],[class*="ImageUploader"] [class*="pinner" i]');
            if(!busy||++n>40){clearInterval(t);res(true);}},500);})""")
        click = "(b=>!!b&&!b.disabled&&(b.scrollIntoView({block:'center'}),b.click(),true))(document.querySelector(%s))" % submit
        if wait_for(lambda: page.eval(click), 40) is True:
            log("Op 'Plaats je advertentie' geklikt. Wachten op bevestiging van Marktplaats...")
            res = wait_for(every(4, new_ad), 90)
            if res is not True and not on_form():
                # Het formulier is aangenomen, maar de advertentie staat nog niet in de lijst (bijvoorbeeld een controle door Marktplaats).
                res = wait_for(every(6, new_ad), 150)
                if res is not True:
                    update_ad(ad_id, mpItemId="", mpUrl="", lastPosted=now())
                    add_history(ad_id, "Herplaatst" if ad.get("mpItemId") else "Geplaatst")
                    log("Marktplaats heeft het formulier aangenomen, maar de advertentie staat nog niet tussen je advertenties "
                        "(mogelijk wordt hij nog gecontroleerd). Het nummer wordt bij de volgende keer herplaatsen vanzelf teruggevonden.", "warn")
                    return
        else:
            auto = False
            log("De knop 'Plaats je advertentie' is niet beschikbaar.", "warn")
    if res is not True:
        if auto:
            errs = page.try_eval(FORM_ERRORS_JS, []) or []
            save_diagnose(page)
            log("Marktplaats heeft de advertentie niet geplaatst%s. Maak het formulier af in de browser en klik zelf op 'Plaats je advertentie'."
                % ((" en meldt: " + "; ".join(errs)) if errs else ""), "action")
        else:
            log("Controleer alles in de browser (ook verzendopties) en klik zelf op 'Plaats je advertentie'. Het portaal wacht tot dat gelukt is.", "action")
        JOB["state"] = "waiting"
        res = wait_for(every(5, new_ad), 1200, can_skip=True)
        JOB["state"] = "running"
    if res is not True:
        log("Niet gezien dat de advertentie is geplaatst.", "warn")
        return
    new_id = found["id"]
    update_ad(ad_id, mpItemId=new_id, mpUrl=MP + "/seller/view/" + new_id, lastPosted=now())
    add_history(ad_id, "Herplaatst" if ad.get("mpItemId") else "Geplaatst")
    log("Geplaatst als %s." % new_id, "ok")


def import_one(page, url, live_ids=None):
    page.goto(url.split("?")[0])
    info = page.try_eval(EXTRACT_AD)
    if not info or not info.get("title"):
        raise RuntimeError("Kon de advertentie niet uitlezen op %s" % url)
    cents = info.get("priceCents") or 0
    mine = [a for a in load_ads() if a.get("site") not in ("vinted", "tweakers")]
    existing = next((a for a in mine if a.get("mpItemId") == info["itemId"]), None)
    if not existing and live_ids is not None:
        # Elders opnieuw geplaatst: dezelfde advertentie in het portaal bijwerken in plaats van een tweede aan te maken.
        existing = next((a for a in mine if norm_title(a["title"]) == norm_title(info["title"])
                         and a.get("mpItemId") not in live_ids), None)
    ad = upsert_ad({
        "id": existing["id"] if existing else None, "title": info["title"], "description": info["description"],
        "price": ("%d,%02d" % (cents // 100, cents % 100)) if cents else "",
        "priceType": info.get("priceType") or "FIXED", "category": info.get("category", ""), "mpUrl": info["url"],
        "categoryIds": info.get("categoryIds") or [], "attributes": info.get("attributes") or [],
        "deliveryMethod": info.get("deliveryMethod") or ""})
    if not existing or not existing.get("photos"):
        folder = os.path.join(PHOTOS, ad["id"])
        os.makedirs(folder, exist_ok=True)
        names = []
        for i, src in enumerate(info.get("images", [])[:24]):
            src = ("https:" + src if src.startswith("//") else src).replace("#.JPG", "86").replace("#", "86")
            if urlparse(src).scheme != "https":
                continue
            try:
                req = urllib.request.Request(src, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=30) as r:
                    raw = r.read(20 * 1024 * 1024)
                fn = "%02d-foto.jpg" % (i + 1)
                with open(os.path.join(folder, fn), "wb") as f:
                    f.write(raw)
                names.append(fn)
            except Exception as e:
                log("Foto %d niet opgehaald: %s" % (i + 1, e), "warn")
        update_ad(ad["id"], photos=names)
    add_history(ad["id"], "Geïmporteerd van Marktplaats")
    log("Geïmporteerd: %s (%d foto's)." % (info["title"], len(get_ad(ad["id"])["photos"])), "ok")


def job_import(page, url):
    if not re.match(r"^https://(www\.)?marktplaats\.nl/", url or ""):
        raise RuntimeError("Dat is geen Marktplaats-link.")
    import_one(page, url)


def job_import_all(page):
    ensure_login(page)
    ads = account_ads(page)
    if ads is None:  # terugvallen op wat er op de pagina staat
        time.sleep(3)
        ads = [(x, "") for x in (page.try_eval(r"""[...new Set([...document.querySelectorAll('.ad-listing[id^="ad-listing-row-"]')]
            .map(r=>r.id.replace('ad-listing-row-','')))]""", []) or [])]
    ids = [i for i, _ in ads if re.match(r"^[am]\d{8,}$", i or "")]
    if not ids:
        log("Geen advertenties gevonden op 'Mijn advertenties'. Importeer ze los via de link van elke advertentie.", "warn")
        return
    log("%d advertenties gevonden." % len(ids))
    for item_id in ids:
        if JOB["cancel"]:
            raise Stop()
        try:
            import_one(page, MP + "/seller/view/" + item_id, set(ids))
        except Exception as e:
            log(str(e), "warn")
        time.sleep(2)


def job_open(page):
    ensure_login(page)
    log("De browser is open en je bent ingelogd bij Marktplaats.", "ok")


def job_diagnose(page):
    info = page.eval(DIAGNOSE)
    with open(os.path.join(DATA, "diagnose.json"), "w", encoding="utf-8") as f:
        json.dump(info, f, ensure_ascii=False, indent=2)
    log("Paginastructuur van %s opgeslagen in data/diagnose.json." % info.get("url"), "ok")



# ---------------------------------------------------------------- Vinted
VINTED = "https://www.vinted.nl"
V_FETCH = "(u=>fetch(u,{credentials:'include',headers:{accept:'application/json'}}).then(r=>r.ok?r.json():({__status:r.status})).catch(e=>({__status:0})))"


def v_api(page, path):
    """Leest gegevens van Vinted op vanuit de ingelogde pagina zelf (alleen lezen)."""
    return page.eval("%s(%s)" % (V_FETCH, json.dumps(path))) or {}


def v_click(page, selector, timeout=8, mouse=False):
    """Klikt op een element zodra het bestaat (mouse=True: echte muisklik op het midden van het element)."""
    js = "(e=>e?(e.scrollIntoView({block:'center'}),e.click(),true):false)(document.querySelector(%s))" % json.dumps(selector)
    if mouse:
        js = ("(e=>{if(!e)return null;e.scrollIntoView({block:'center'});const r=e.getBoundingClientRect();"
              "return r.width?[r.left+r.width/2,r.top+r.height/2]:null})(document.querySelector(%s))" % json.dumps(selector))
    end = time.time() + timeout
    while time.time() < end:
        hit = page.try_eval(js, None)
        if hit and mouse:
            time.sleep(0.3)
            hit = page.try_eval(js, None) or hit  # positie na het scrollen
            for t in ("mousePressed", "mouseReleased"):
                page.cmd("Input.dispatchMouseEvent", {"type": t, "x": hit[0], "y": hit[1], "button": "left", "clickCount": 1})
        if hit:
            time.sleep(0.7)
            return True
        time.sleep(0.4)
    return False


def v_close_dropdown(page):
    for t in ("keyDown", "keyUp"):
        page.cmd("Input.dispatchKeyEvent", {"type": t, "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
    page.try_eval("document.body.click()")
    time.sleep(0.5)


def v_sync(page, checked_js, click_selector, wanted, mouse=False):
    """Zet een meerkeuzelijst precies op de gewenste waarden (Vinted selecteert soms zelf al iets voor)."""
    wanted = {str(w) for w in wanted}
    for _ in range(8):  # na elke klik opnieuw kijken: Vinted vervangt soms zelf een eerdere keuze
        current = {str(c) for c in (page.try_eval(checked_js, []) or [])}
        if current == wanted:
            return True
        extra, missing = sorted(current - wanted), sorted(wanted - current)
        v_click(page, click_selector % (extra[0] if extra else missing[0]), 4, mouse)
    return {str(c) for c in (page.try_eval(checked_js, []) or [])} == wanted


def v_type(page, element_id, text):
    if not page.try_eval("(e=>e?(e.scrollIntoView({block:'center'}),e.focus(),e.select&&e.select(),true):false)(document.getElementById(%s))" % json.dumps(element_id), False):
        return False
    time.sleep(0.2)
    page.cmd("Input.insertText", {"text": text})
    time.sleep(0.3)
    return True


def vinted_login(page):
    if "vinted.nl" not in page.url():
        page.goto(VINTED + "/")
    uid = lambda: (v_api(page, "/api/v2/users/current").get("user") or {}).get("id")
    me = uid()
    if not me:
        log("Je bent niet ingelogd bij Vinted. Log zelf in in de browser van het portaal (tabblad Vinted); daarna gaat het vanzelf verder.", "action")
        JOB["state"] = "waiting"
        ok = wait_for(lambda: bool(uid()), 600)
        JOB["state"] = "running"
        if not ok:
            raise RuntimeError("Niet ingelogd bij Vinted binnen 10 minuten.")
        me = uid()
        log("Ingelogd bij Vinted.")
    return me


def vinted_import_one(page, item_id):
    d = v_api(page, "/api/v2/item_upload/items/%s" % item_id)
    it = d.get("item") or d
    if not it.get("title"):
        raise RuntimeError("Kon Vinted-artikel %s niet uitlezen." % item_id)
    path = page.try_eval(r"""%s('/api/v2/item_upload/catalogs').then(j=>{const f=(ns,p)=>{for(const n of ns||[]){const q=[...p,[n.id,n.title]];
        if(n.id===%d)return q;const r=f(n.catalogs,q);if(r)return r;}return null};return f(j.catalogs,[])})""" % (V_FETCH, int(it.get("catalog_id") or 0)), None) or []
    try:
        cents = int(round(float((it.get("price") or {}).get("amount") or 0) * 100))
    except (TypeError, ValueError):
        cents = 0
    existing = next((a for a in load_ads() if a.get("site") == "vinted" and a.get("mpItemId") == str(it["id"])), None)
    ad = upsert_ad({
        "id": existing["id"] if existing else None, "site": "vinted", "title": it["title"], "description": it.get("description") or "",
        "price": ("%d,%02d" % (cents // 100, cents % 100)) if cents else "", "priceType": "FIXED",
        "category": " > ".join(t for _, t in path), "mpUrl": "%s/items/%s" % (VINTED, it["id"]),
        "vinted": {"catalogPath": [i for i, _ in path], "brandId": it.get("brand_id"),
                   "brandTitle": (it.get("brand_dto") or {}).get("title") or "",
                   "colorIds": [c for c in (it.get("color1_id"), it.get("color2_id")) if c],
                   "packageSizeId": it.get("package_size_id"),
                   "attributes": [{"code": a.get("code"), "ids": a.get("ids") or []} for a in it.get("item_attributes") or []]}})
    if not existing or not existing.get("photos"):
        folder = os.path.join(PHOTOS, ad["id"])
        os.makedirs(folder, exist_ok=True)
        names = []
        for i, ph in enumerate((it.get("photos") or [])[:20]):
            src = ph.get("full_size_url") or ph.get("url") or ""
            if urlparse(src).scheme != "https":
                continue
            try:
                req = urllib.request.Request(src, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=30) as r:
                    raw = r.read(25 * 1024 * 1024)
                fn = "%02d-foto.jpg" % (i + 1)
                with open(os.path.join(folder, fn), "wb") as f:
                    f.write(raw)
                names.append(fn)
            except Exception as e:
                log("Foto %d niet opgehaald: %s" % (i + 1, e), "warn")
        update_ad(ad["id"], photos=names)
    add_history(ad["id"], "Geïmporteerd van Vinted")
    log("Geïmporteerd: %s (%d foto's)." % (it["title"], len(get_ad(ad["id"])["photos"])), "ok")


def vinted_active_items(page, uid):
    w = v_api(page, "/api/v2/wardrobe/%s/items?page=1&per_page=100&order=relevance" % uid)
    return [i for i in w.get("items") or [] if not (i.get("is_closed") or i.get("is_draft") or i.get("is_hidden"))]


def job_vinted_import_all(page):
    uid = vinted_login(page)
    items = vinted_active_items(page, uid)
    if not items:
        log("Geen actieve artikelen gevonden op Vinted.", "warn")
        return
    log("%d actieve artikelen gevonden (verkochte en verborgen artikelen worden overgeslagen)." % len(items))
    for it in items:
        if JOB["cancel"]:
            raise Stop()
        try:
            vinted_import_one(page, it["id"])
        except Exception as e:
            log(str(e), "warn")
        time.sleep(1.5)


def job_vinted_open(page):
    vinted_login(page)
    log("De browser is open en je bent ingelogd bij Vinted.", "ok")


def vinted_items(page, uid):
    """Alle artikelen van het account (ook verkocht/verborgen), om een nieuw artikel te kunnen herkennen."""
    w = v_api(page, "/api/v2/wardrobe/%s/items?page=1&per_page=100&order=relevance" % uid)
    if "items" not in w:
        raise RuntimeError("Vinted gaf de lijst met artikelen niet terug (code %s)." % w.get("__status"))
    return w["items"] or []


def vinted_delete(page, item_id, uid=None):
    """Verwijdert het oude artikel op Vinted. Stopt de taak als dat niet lukt.
    Met uid wordt ook in de lijst van het account gekeken of het artikel echt weg is."""

    def check():
        if v_api(page, "/api/v2/item_upload/items/%s" % item_id).get("__status") in (404, 410):
            return True
        return bool(uid) and item_id not in [str(i["id"]) for i in vinted_items(page, uid)]

    gone = every(3, check)
    if check():
        log("Oud artikel %s staat niet (meer) op Vinted; verwijderen overgeslagen." % item_id)
        return True
    page.goto("%s/items/%s" % (VINTED, item_id))
    checkpoint()
    confirmed = False
    opened = v_click(page, '[data-testid="item-delete-button"]', 15)
    if opened:
        # Bevestigingsknop in het venster dat daarna opent (op kenmerk, anders op tekst).
        confirm = r"""(function(){const ok=x=>x.offsetParent!==null&&x.getAttribute('data-testid')!=='item-delete-button';
          const tid=x=>x.getAttribute('data-testid')||'';
          const txt=/^\s*(delete|delete item|yes, delete|confirm and delete|confirm|verwijder|verwijderen|artikel verwijderen|ja, verwijder|ja, verwijderen|bevestig|bevestigen|bevestigen en verwijderen)\s*$/i;
          const box=[...document.querySelectorAll('[role=dialog],[aria-modal=true],[class*="Dialog" i],[class*="modal" i]')].filter(x=>x.offsetParent!==null||x.getClientRects().length);
          const inBox=box.flatMap(d=>[...d.querySelectorAll('button,[role=button]')]).filter(ok);
          const b=[...document.querySelectorAll('[data-testid="item-delete-confirmation-button"]')].find(ok)||
                  inBox.find(x=>/confirm/i.test(tid(x))&&!/cancel|close|dismiss/i.test(tid(x)))||inBox.find(x=>txt.test(x.innerText||''))||
                  [...document.querySelectorAll('button,[role=button]')].filter(ok).find(x=>txt.test(x.innerText||''));
          if(!b)return false;b.click();return true;})()"""
        confirmed = wait_for(lambda: page.eval(confirm), 10) is True
    if confirmed:
        log("Verwijderen van het oude artikel bevestigd.")
        if wait_for(gone, 40) is True:
            log("Oud artikel is verwijderd.")
            return True
        log("Het oude artikel staat er nog. Verwijder het zelf in de browser, of klik op Overslaan.", "action")
    elif opened:
        log("Bevestig het verwijderen van het oude artikel zelf in de browser, of klik op Overslaan.", "action")
    else:
        log("Kon de verwijderknop niet vinden. Verwijder het oude artikel zelf in de browser, of klik op Overslaan.", "action")
    JOB["state"] = "waiting"
    res = wait_for(gone, 300, can_skip=True)
    JOB["state"] = "running"
    if res is True:
        log("Oud artikel is verwijderd.")
        return True
    if res == "skip":
        log("Verwijderen overgeslagen; het oude artikel blijft staan.", "warn")
        return False
    else:
        raise RuntimeError("Het oude artikel kon niet worden verwijderd. Er is niets geplaatst, om een dubbel artikel te voorkomen.")


# Kenmerkvelden op het Vinted-formulier: code, soort (single/multi), huidige waarde en het opschrift van het veld.
V_ATTR_FIELDS_JS = r"""[...document.querySelectorAll('[data-testid^="category-"][data-testid$="-input"]')].map(e=>{
  const m=(e.getAttribute('data-testid')||'').match(/^category-(.+)-(single|multi)-list-input$/);if(!m)return null;
  const box=e.closest('[class*="Cell"],li,div[data-testid]')||e.parentElement;const l=box&&box.querySelector('label,h3,[class*="title" i]');
  return {code:m[1],kind:m[2],value:e.value||'',label:l?l.innerText.trim().slice(0,60):m[1]};}).filter(Boolean)"""


def vinted_clear_suggestions(page, stored_codes):
    """Vinted vult sommige kenmerken zelf in (bijvoorbeeld materiaal, op basis van foto's en titel). Wat niet in het
    oorspronkelijke artikel stond, hoort niet in de nieuwe: aanbevolen/optionele velden worden weer leeggemaakt."""
    for f in page.try_eval(V_ATTR_FIELDS_JS, []) or []:
        code = f["code"]
        if code in stored_codes or not f["value"]:
            continue
        cleared = False
        if f["kind"] == "multi" and re.search(r"recommended|optional|aanbevolen|optioneel", f["label"], re.I):
            field = '[data-testid="category-%s-multi-list-input"]' % code
            if v_click(page, field, 5):
                checked = ("[...document.querySelectorAll('input[id^=\"%s-checkbox-\"]')]"
                           ".filter(i=>i.checked).map(i=>i.id.split('-').pop())" % code)
                v_sync(page, checked, "#" + code + "-%s", [])
            v_close_dropdown(page)
            cleared = not (page.try_eval("(e=>e?e.value:'x')(document.querySelector(%s))" % json.dumps(field), "x") or "")
        if cleared:
            log("Vinted had zelf '%s: %s' ingevuld; dat stond niet in je artikel en is weer weggehaald." % (f["label"], f["value"]))
        else:
            log("Vinted heeft zelf '%s: %s' ingevuld. Dat stond niet in je oorspronkelijke artikel; pas het zo nodig aan op Vinted."
                % (f["label"], f["value"]), "warn")


def vinted_fill(page, ad):
    """Vult het Vinted-formulier in. Klikt niet op uploaden."""
    v = ad.get("vinted") or {}
    page.goto(VINTED + "/items/new")
    if wait_for(lambda: page.eval("!!document.getElementById('title')"), 20) is not True:
        raise RuntimeError("Het Vinted-formulier is niet geladen.")
    time.sleep(1.5)
    done, missed = [], []
    files = [os.path.join(PHOTOS, ad["id"], f) for f in ad.get("photos", [])]
    files = [f for f in files if os.path.exists(f)]
    photo_count = "document.querySelectorAll('[data-testid=\"media-upload-grid\"] img').length"
    if files:
        ok = False
        try:
            ok = page.set_files(files, '[data-testid="add-photos-input"]')
        except Exception:
            pass
        if ok:
            end = time.time() + 60
            while time.time() < end and (page.try_eval(photo_count, 0) or 0) < len(files):
                time.sleep(1)
        (done if ok else missed).append("%d foto's" % len(files))
    (done if v_type(page, "title", ad["title"]) else missed).append("titel")
    (done if v_type(page, "description", ad.get("description", "")) else missed).append("beschrijving")

    path = v.get("catalogPath") or []
    ok = bool(path) and v_click(page, '[data-testid="catalog-select-dropdown-input"]')
    for cid in path:
        ok = ok and v_click(page, "#catalog-%s" % cid)
    (done if ok else missed).append("categorie")
    if not ok:
        v_close_dropdown(page)
    time.sleep(1.5)

    if v.get("brandId") and v.get("brandTitle"):
        ok = v_click(page, '[data-testid="brand-select-dropdown-input"]')
        if ok and not page.try_eval("!!document.getElementById('brand-%s')" % v["brandId"], False) and v.get("brandTitle"):
            v_type(page, "brand-search-input", v["brandTitle"])
            time.sleep(1.5)
        ok = ok and v_click(page, "#brand-%s" % v["brandId"], 5)
        (done if ok else missed).append("merk")
        v_close_dropdown(page)
    for a in v.get("attributes") or []:
        code, ids = a.get("code"), a.get("ids") or []
        if not code or not ids:
            continue
        ok = v_click(page, '[data-testid^="category-%s-"][data-testid$="-input"]' % code, 5)
        multi = "[...document.querySelectorAll('input[id^=\"%s-checkbox-\"]')]" % code
        if ok and page.try_eval(multi + ".length", 0):
            ok = v_sync(page, multi + ".filter(i=>i.checked).map(i=>i.id.split('-').pop())", "#" + code + "-%s", ids)
        else:
            for i in ids:
                ok = ok and v_click(page, "#%s-%s" % (code, i), 5)
        (done if ok else missed).append(code)
        v_close_dropdown(page)
    if v.get("colorIds"):
        ok = v_click(page, '[data-testid="color-select-dropdown-input"]', 5)
        ok = ok and v_sync(page, "[...document.querySelectorAll('[data-testid^=\"filter-grid-option-\"][aria-checked=\"true\"]')]"
                                 ".map(e=>e.getAttribute('data-testid').split('-').pop())",
                           '[data-testid="filter-grid-option-%s"]', v["colorIds"], mouse=True)
        (done if ok else missed).append("kleur")
        v_close_dropdown(page)

    amount = (ad.get("price") or "").replace(".", "").replace("€", "").strip()
    digits = re.sub(r"\D", "", amount)
    price_ok = False
    for text in (amount, amount.replace(",", ".")):
        if v_type(page, "price", text):
            page.try_eval("document.activeElement&&document.activeElement.blur()")
            time.sleep(0.5)
            shown = re.sub(r"\D", "", page.try_eval("document.getElementById('price').value", "") or "")
            if shown and shown.rstrip("0") == digits.rstrip("0") or shown == digits:
                price_ok = True
                break
    (done if price_ok else missed).append("prijs")
    if v.get("packageSizeId"):
        (done if v_click(page, "#package_type_selector_%s" % v["packageSizeId"], 5) else missed).append("pakketformaat")
    time.sleep(1)  # voorstellen van Vinted laten binnenkomen
    vinted_clear_suggestions(page, {a.get("code") for a in v.get("attributes") or [] if a.get("ids")})

    got = page.try_eval("({t:document.getElementById('title').value,d:document.getElementById('description').value,n:%s})" % photo_count, {}) or {}
    squash = lambda t: re.sub(r"\s+", "", t or "")
    problems = []
    if got.get("t", "").strip() != ad["title"].strip():
        problems.append("titel wijkt af")
    if squash(got.get("d")) != squash(ad.get("description")):
        problems.append("beschrijving wijkt af")
    if got.get("n", 0) != len(files):
        problems.append("%s foto's in het formulier in plaats van %d" % (got.get("n", 0), len(files)))
    page.try_eval("window.scrollTo(0,0)")
    if done:
        log("Ingevuld: %s." % ", ".join(done))
    if missed:
        log("Niet automatisch gelukt: %s. Vul dit zelf in." % ", ".join(missed), "warn")
    if problems:
        log("Nacontrole van het formulier: %s. Corrigeer dit in de browser voordat je plaatst." % "; ".join(problems), "warn")
    return done, missed, not problems and not missed


def job_vinted_repost(page, ad_id):
    ad = get_ad(ad_id)
    if not ad:
        raise RuntimeError("Advertentie niet gevonden.")
    log("Start met '%s' op Vinted." % ad["title"])
    old_id = ad.get("mpItemId") or ""
    if old_id:
        countdown()
    uid = vinted_login(page)
    items = vinted_items(page, uid)
    title = norm_title(ad["title"])
    listed = old_id in [str(i["id"]) for i in items]
    if (old_id or ad.get("lastPosted") or ad.get("wasLive")) and not listed:
        # Elders opnieuw geplaatst? Dan hetzelfde artikel op titel terugvinden, zodat er geen tweede naast komt te staan.
        taken = {a.get("mpItemId") for a in load_ads() if a["id"] != ad_id}
        same = [str(i["id"]) for i in items if norm_title(i.get("title")) == title and str(i["id"]) not in taken
                and not (i.get("is_closed") or i.get("is_draft") or i.get("is_hidden"))]
        if len(same) > 1:
            raise RuntimeError("Er staan %d artikelen met deze titel op je Vinted-account; het portaal weet niet welke vervangen moet worden." % len(same))
        if same:
            log("Dit artikel staat nu onder nummer %s op Vinted%s; dat wordt vervangen." % (same[0], (" (was %s)" % old_id) if old_id else ""))
            old_id, listed = same[0], True
            update_ad(ad_id, mpItemId=old_id, mpUrl="%s/items/%s" % (VINTED, old_id))
    before = {str(i["id"]) for i in items}
    if any(str(i["id"]) == old_id and i.get("is_closed") for i in items):
        log("Het oude artikel is op Vinted al verkocht of gesloten; het blijft staan en er wordt een nieuw artikel geplaatst.", "warn")
    elif old_id and vinted_delete(page, old_id, uid if listed else None):
        update_ad(ad_id, mpItemId="", mpUrl="", wasLive=True)  # staat nu niet meer op Vinted, ook als het uploaden straks niet lukt
    checkpoint()
    _, _, verified = vinted_fill(page, get_ad(ad_id))
    found = {"id": ""}

    def new_item():
        """Geplaatst = er staat een nieuw artikel op het account (bij voorkeur met dezelfde titel)."""
        new = [i for i in vinted_items(page, uid) if str(i["id"]) not in before and str(i["id"]) != old_id and not i.get("is_draft")]
        hit = next((i for i in new if norm_title(i.get("title")) == title), new[0] if len(new) == 1 else None)
        found["id"] = str(hit["id"]) if hit else ""
        return bool(found["id"])

    auto = load_settings()["autoPlace"]
    if auto and not verified:
        auto = False
        log("Automatisch plaatsen overgeslagen omdat het formulier niet volledig klopt.", "warn")
    res = False
    if auto:
        checkpoint()
        if v_click(page, '[data-testid="upload-form-save-button"]', 8):
            log("Op 'Uploaden' geklikt. Wachten op bevestiging van Vinted...")
            res = wait_for(every(4, new_item), 90)
        else:
            auto = False
            log("De uploadknop is niet beschikbaar.", "warn")
    if res is not True:
        if auto:
            errs = page.try_eval(FORM_ERRORS_JS, []) or []
            save_diagnose(page)
            log("Vinted heeft het artikel niet geplaatst%s. Maak het formulier af in de browser en klik zelf op 'Uploaden'."
                % ((" en meldt: " + "; ".join(errs)) if errs else ""), "action")
        else:
            log("Controleer alles in de browser en klik zelf op 'Uploaden'. Het portaal wacht tot dat gelukt is.", "action")
        JOB["state"] = "waiting"
        res = wait_for(every(8, new_item), 1200, can_skip=True)
        JOB["state"] = "running"
    if res is not True:
        log("Niet gezien dat het artikel is geplaatst.", "warn")
        return
    new_id = found["id"]
    update_ad(ad_id, mpItemId=new_id, mpUrl="%s/items/%s" % (VINTED, new_id), lastPosted=now())
    add_history(ad_id, "Herplaatst op Vinted" if ad.get("mpItemId") else "Geplaatst op Vinted")
    log("Geplaatst op Vinted als %s." % new_id, "ok")


# ---------------------------------------------------------------- Tweakers (Vraag & Aanbod)
TWEAKERS = "https://tweakers.net"
TW_NEW = TWEAKERS + "/aanbod/nieuw/aanbod/"
TW_MANAGER = TWEAKERS + "/aanbod/admanager/"
TW_REL = "advertisement_form_relatedTweakbase"
TW_WEEK_DAYS = 7  # voorwaarden V&A: niet binnen één week na plaatsing dezelfde advertentie opnieuw plaatsen
TW_STATES = {"nieuw": "Nieuw", "goede staat": "Goed", "gebruikssporen": "Zichtbaar gebruikt", "defect": "Met gebreken"}
TW_PRICE_TYPES = {"vraagprijs": "Vraagprijs", "ruilen": "Ruilen", "notk": "N.o.t.k.", "gratis": "Gratis"}
TW_COSTS = {"0": "Exclusief", "1": "Inclusief", "2": "Niet van toepassing"}
TW_DELIVERY = {"1": "Langsbrengen", "2": "Ophalen", "3": "(Pakket)post nationaal", "4": "(Pakket)post internationaal",
               "5": "Koerier", "6": "Digitaal"}
TW_PAYMENT = {"1": "Contant", "2": "Rembours", "3": "Bank vooraf", "4": "PayPal vooraf", "5": "Bank achteraf",
              "6": "PayPal achteraf", "7": "Bitcoin", "9": "Betaalverzoek", "8": "Niet van toepassing"}
TW_TITLE_WORDS = ("nieuw", "sealed", "te koop", "actie", "garantie")  # kreten die Tweakers niet in een titel toestaat
TW_MONTHS = {"jan": 1, "feb": 2, "mrt": 3, "maa": 3, "apr": 4, "mei": 5, "jun": 6, "jul": 7, "aug": 8, "sep": 9,
             "okt": 10, "nov": 11, "dec": 12}
TW_DAYS = ["maandag", "dinsdag", "woensdag", "donderdag", "vrijdag", "zaterdag", "zondag"]
tw_search_lock = threading.Lock()

# Ingelogd = geen inloglink meer op de pagina; het eigen profielnummer staat in de link naar het eigen profiel.
TW_ME_JS = r"""(function(){if(location.hostname!=='tweakers.net')return {on:false};
  if(/\/my\.tnet\/login/.test(location.pathname)||document.querySelector('a[href*="/my.tnet/login"]'))return {on:true,uid:''};
  const own=[...document.querySelectorAll('#userbar a[href*="/gallery/"]')]
    .map(a=>(a.getAttribute('href').match(/\/gallery\/(\d+)\//)||[])[1]).find(Boolean);
  return {on:true,uid:own||'?'};})()"""


def tweakers_login(page):
    """Geeft het profielnummer van het ingelogde account ('?' als dat niet te vinden is)."""
    me = page.try_eval(TW_ME_JS, {}) or {}
    if not me.get("uid") and not (me.get("on") and "/my.tnet/login" in page.url()):
        page.goto(TWEAKERS + "/aanbod/")
        me = page.try_eval(TW_ME_JS, {}) or {}
    if not me.get("uid"):
        if "/my.tnet/login" not in page.url():
            page.goto(TWEAKERS + "/my.tnet/login/?location=" + TWEAKERS + "/aanbod/")
        log("Je bent niet ingelogd bij Tweakers. Log zelf in in de browser van het portaal (tabblad Tweakers); daarna gaat het vanzelf verder.", "action")
        JOB["state"] = "waiting"
        ok = wait_for(lambda: bool((page.try_eval(TW_ME_JS, {}) or {}).get("uid")), 600)
        JOB["state"] = "running"
        if not ok:
            raise RuntimeError("Niet ingelogd bij Tweakers binnen 10 minuten.")
        me = page.try_eval(TW_ME_JS, {}) or {}
        log("Ingelogd bij Tweakers.")
    return me["uid"]


def job_tweakers_open(page):
    tweakers_login(page)
    log("De browser is open en je bent ingelogd bij Tweakers.", "ok")


# Zoeken in de producten en categorieën van Tweakers: dezelfde zoeker als op het plaatsformulier.
TW_SEARCH_JS = r"""(async function(kw,entity){const u=new URL('/ajax/relation-editor/search/',location.origin);
  u.searchParams.append('kw',kw);u.searchParams.append('entity',entity);u.searchParams.append('p',1);u.searchParams.append('domain','va');
  if(entity==='category')u.searchParams.append('db','va');
  const r=await fetch(u.toString(),{credentials:'include'});if(!r.ok)return {error:r.status};
  const d=((await r.json())||{}).data||{};
  return {results:(d.results||[]).map(x=>{const c=(x.derived||[]).find(y=>y.itemtype==='category');
    return {id:x.itemid,title:x.title,path:x.itemtype==='category'?(x.prefix||''):(x.subtitle||''),
      ok:x.itemtype==='category'?x.isForAanbod!==false:!(x.derived||[]).some(y=>y.itemtype==='category'&&y.isForAanbod===false),
      category:c?{id:c.itemid,title:c.title,path:c.prefix||''}:null};})};})(%s,%s)"""


def tw_search(page, kind, kw):
    if "//tweakers.net/" not in page.url():
        page.goto(TWEAKERS + "/aanbod/")
    res = page.eval(TW_SEARCH_JS % (json.dumps(kw), json.dumps("category" if kind == "category" else "productedition"))) or {}
    if "results" not in res:
        raise RuntimeError("Tweakers gaf geen zoekresultaat (code %s)." % res.get("error"))
    return res["results"][:10]


def tweakers_search(kind, kw):
    """Voor het formulier in het portaal: zoekt via de browser van het portaal, alleen als daar geen taak loopt."""
    kw = (kw or "").strip()
    if len(kw) < 2:
        return []
    if JOB["state"] in ("running", "waiting"):
        raise RuntimeError("Er loopt nu een taak in de browser van het portaal. Zoek opnieuw als die klaar is.")
    with tw_search_lock:
        page = Page("tweakers.net")
        try:
            return tw_search(page, kind, kw)
        finally:
            page.close()


# De eigen advertenties uit Advertentiebeheer (zonder de pagina in de browser te verlaten).
TW_LIST_JS = r"""(async function(path,maxPages){const out=[];
  for(let n=1;n<=maxPages;n++){const r=await fetch(path+(n>1?'?page='+n:''),{credentials:'include'});if(!r.ok)return null;
    const doc=new DOMParser().parseFromString(await r.text(),'text/html');
    const h=doc.querySelector('#contentArea h1');if(!h||!/Advertentiebeheer/i.test(h.textContent))return null;
    for(const tr of doc.querySelectorAll('#contentArea table.listing tbody tr')){const a=tr.querySelector('p.title a[href*="/aanbod/"]');if(!a)continue;
      const m=(a.getAttribute('href')||'').match(/\/aanbod\/(\d+)\//);if(!m)continue;
      out.push({id:m[1],title:(a.getAttribute('title')||a.textContent||'').trim(),url:a.getAttribute('href'),
        date:((tr.querySelector('span.date')||{}).textContent||'').trim(),
        status:((tr.querySelector('td.pwimage')||{}).className||'').replace(/pwimage|large/g,'').trim(),
        buttons:[...tr.querySelectorAll('.managerButtons a')].map(b=>({text:b.textContent.trim(),status:b.dataset.status||''}))});}
    if(![...doc.querySelectorAll('#contentArea a[href*="page="]')].some(a=>new RegExp('[?&]page='+(n+1)+'(&|$)').test(a.getAttribute('href')||'')))break;}
  return out;})(%s,%d)"""


def tweakers_ads(page, inactive=False):
    """Actieve (of juist de laatste inactieve) advertenties van het account, of None als Tweakers de lijst niet teruggeeft."""
    return page.try_eval(TW_LIST_JS % (json.dumps(TW_MANAGER + ("inactief/" if inactive else "")), 2 if inactive else 10), None)


def tw_waiting(row):
    """Een advertentie die nog op de activatiecode wacht telt niet als geplaatst."""
    texts = [row.get("status") or ""] + [b.get("text") or "" for b in row.get("buttons") or []]
    return any(re.search(r"(^|[^a-z])activ", t.lower()) for t in texts)  # 'Activeren', maar niet 'Heractiveren' of 'inactief'


def tw_parse_date(text, today=None):
    """Datum uit de advertentielijst ('8 minuten geleden', 'zondag', '3 dec'); geeft (datum, exact) of (None, False)."""
    today = today or datetime.now()
    t = (text or "").strip().lower()
    day = today.replace(hour=0, minute=0, second=0, microsecond=0)
    if not t:
        return None, False
    if "geleden" in t or t in ("zojuist", "nu") or re.match(r"^\d{1,2}:\d{2}$", t):
        return today, True
    if t in ("vandaag", "gisteren", "eergisteren"):
        return day - timedelta(days=("vandaag", "gisteren", "eergisteren").index(t)), False
    if t in TW_DAYS:
        return day - timedelta(days=(today.weekday() - TW_DAYS.index(t)) % 7 or 7), False
    m = re.match(r"^(\d{1,2})[\s-]+([a-z]{3})[a-z.]*(?:[\s-]+'?(\d{2,4}))?$", t)
    if m and m.group(2) in TW_MONTHS:
        year = int(m.group(3)) if m.group(3) else today.year
        year += 2000 if year < 100 else 0
        try:
            d = datetime(year, TW_MONTHS[m.group(2)], int(m.group(1)))
        except ValueError:
            return None, False
        if not m.group(3) and d > today:
            d = d.replace(year=year - 1)
        return d, False
    m = re.match(r"^(\d{1,2})-(\d{1,2})-(\d{4})", t)
    if m:
        try:
            return datetime(int(m.group(3)), int(m.group(2)), int(m.group(1))), False
        except ValueError:
            pass
    return None, False


def tw_allowed_from(placed, exact=True):
    """Het moment vanaf wanneer opnieuw plaatsen mag. Is alleen de dag bekend, dan telt die dag helemaal mee."""
    return placed + timedelta(days=TW_WEEK_DAYS + (0 if exact else 1))


def tw_placed(ad, row=None, today=None, earlier=()):
    """Wanneer de advertentie het laatst is geplaatst of ingestuurd: (moment, exact, bron) of (None, False, ""). Bij twijfel telt de laatste datum.
    earlier = advertenties met dezelfde titel die niet meer actief zijn (verkocht, verlopen of weggehaald)."""
    found = []

    def stamp(value, source):
        try:
            found.append((datetime.strptime(value[:19], "%Y-%m-%dT%H:%M:%S"), True, source))
        except (TypeError, ValueError):
            pass

    tw = ad.get("tweakers") or {}
    stamp(ad.get("lastPosted"), "portaal")
    stamp(tw.get("submittedAt"), "ingestuurd")
    for r, source in [(row, "lijst")] + [(e, "eerder") for e in earlier]:
        if r and r.get("date"):
            found.append(tw_parse_date(r["date"], today) + (source,))
    try:
        found.append((datetime.strptime((tw.get("placedAt") or "")[:10], "%Y-%m-%d"), False, "import"))
    except ValueError:
        pass
    found = [f for f in found if f[0] is not None]
    return max(found, key=lambda f: tw_allowed_from(f[0], f[1])) if found else (None, False, "")


def tw_norm_text(text):
    lines = [re.sub(r"[ \t ]+", " ", l).strip() for l in (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def tw_price(ad):
    """Prijs zoals het formulier hem krijgt: '45' of '45,50'."""
    return fmt_price(ad.get("price"))


def tw_missing(ad):
    """Wat er nog ingevuld moet worden voordat Tweakers de advertentie aanneemt."""
    tw = ad.get("tweakers") or {}
    out = []
    if not (tw.get("categoryId") or tw.get("productId")):
        out.append("categorie of product")
    if tw.get("state") not in TW_STATES:
        out.append("staat")
    if (ad.get("priceType") or "vraagprijs") not in TW_PRICE_TYPES:
        out.append("prijstype")
    elif (ad.get("priceType") or "vraagprijs") == "vraagprijs" and not tw_price(ad):
        out.append("prijs")
    if not (ad.get("description") or "").strip():
        out.append("omschrijving")
    if len(ad.get("title") or "") > 100:
        out.append("titel van hooguit 100 tekens")
    return out


TW_SET_JS = r"""(function(id,val){const e=document.getElementById(id);if(!e)return false;
  if(e.type==='checkbox'||e.type==='radio'){if(e.checked!==!!val)e.click();return e.checked===!!val;}
  const proto=e.tagName==='SELECT'?HTMLSelectElement.prototype:e.tagName==='TEXTAREA'?HTMLTextAreaElement.prototype:HTMLInputElement.prototype;
  Object.getOwnPropertyDescriptor(proto,'value').set.call(e,String(val));
  e.dispatchEvent(new Event('input',{bubbles:true}));e.dispatchEvent(new Event('change',{bubbles:true}));return e.value===String(val);})(%s,%s)"""
TW_CHECKS_JS = r"""(function(name,want){const f=document.forms['advertisement_form'];
  for(const e of f.querySelectorAll('input[name="'+name+'"]')){if(e.checked!==want.includes(e.value))e.click();}
  return [...f.querySelectorAll('input[name="'+name+'"]:checked')].map(e=>e.value).sort().join()===want.slice().sort().join();})(%s,%s)"""
TW_PICK_JS = "(function(list,id){const l=document.getElementById(list);if(!l)return null;return [...l.querySelectorAll('.resultItem,.resultItemSimple')].find(e=>new RegExp('_[a-z]'+id+'$').test(e.id))||null})"
TW_EDITOR = "document.querySelector('twk-editor .tiptap.ProseMirror')"
TW_EDITOR_TEXT_JS = "(function(){const e=%s;if(!e)return null;return [...e.children].map(c=>c.innerText.replace(/\\n+$/,'')).join('\\n\\n');})()" % TW_EDITOR
# Een foto telt pas als het formulier zijn bestandsnaam van Tweakers heeft teruggekregen (het voorbeeldplaatje staat er al eerder).
TW_UPLOADED = "((document.getElementById('advertisement_form_images_uploadedImages')||{}).value||'').split(',').filter(Boolean).length"
TW_FILE_INPUT = "twk-multi-image-upload .image-upload-dropspot input[type=file]"
TW_SNAP_JS = r"""(function(){const f=document.forms['advertisement_form'];if(!f)return null;const v=id=>{const e=document.getElementById(id);return e?e.value:null};
  const chk=n=>[...f.querySelectorAll('input[name="'+n+'"]:checked')].map(e=>e.value).sort();
  return {title:v('advertisement_form_title'),priceType:v('advertisement_form_price_priceType'),price:v('advertisement_form_price_price'),
    age:v('advertisement_form_productAge'),ageUnknown:!!(document.getElementById('advertisement_form_productAgeUnknown')||{}).checked,
    state:v('advertisement_form_productState'),warranty:!!(document.getElementById('advertisement_form_warranty')||{}).checked,
    costs:v('advertisement_form_deliveryCosts'),delivery:chk('advertisement_form[deliveryMethods][]'),payment:chk('advertisement_form[paymentOptions][]'),
    products:v('%(rel)s_products')||'',categories:v('%(rel)s_categories')||'',
    derived:!!document.querySelector('#%(rel)s_categoryPreview .added'),
    photos:((document.getElementById('advertisement_form_images_uploadedImages')||{}).value||'').split(',').filter(Boolean).length,
    address:!!v('advertisement_form_address_postalCode')&&!!v('advertisement_form_address_city'),
    activation:[...document.querySelectorAll('twk-flash-message')].some(e=>/activatie/i.test(e.textContent)),
    submit:!!document.getElementById('advertisement_form_submit_submit')};})()""" % {"rel": TW_REL}
# Na het opslaan: staat het formulier er nog (met meldingen), of vraagt Tweakers om de activatiecode uit de e-mail?
TW_AFTER_JS = r"""(function(){const c=document.querySelector('#contentArea')||document.body;const form=!!document.forms['advertisement_form'];
  const errs=[...c.querySelectorAll('[class*="error" i],twk-flash-message[error]')].filter(e=>e.offsetParent!==null&&e.children.length<3)
    .map(e=>e.textContent.trim().replace(/\s+/g,' ').slice(0,160)).filter(Boolean);
  return {form:form,activation:!form&&/activatiecode|activeren|activatie/i.test(c.innerText||''),errors:[...new Set(errs)].slice(0,5)};})()"""


def tw_key(page, key, vk, shift=False):
    for t in ("keyDown", "keyUp"):
        prm = {"type": t, "key": key, "code": key, "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk, "modifiers": 8 if shift else 0}
        if t == "keyDown" and key == "Enter":
            prm["text"] = "\r"
        page.cmd("Input.dispatchKeyEvent", prm)


def tw_pick(page, kind, item_id, title):
    """Kiest een product ('Product') of categorie ('Category') in de zoeker van het formulier, op nummer."""
    field, lst = "%s_search%s" % (TW_REL, kind), "%s_%sResultlist" % (TW_REL, kind)
    hidden = "%s_%s" % (TW_REL, "products" if kind == "Product" else "categories")
    typed = "(function(f,v){f=document.getElementById(f);if(!f)return false;f.focus();f.value=v;f.dispatchEvent(new KeyboardEvent('keyup',{bubbles:true}));return true;})(%s,%s)"
    if not page.try_eval(typed % (json.dumps(field), json.dumps(title)), False):
        return False
    if wait_for(lambda: page.eval("!!%s(%s,%d)" % (TW_PICK_JS, json.dumps(lst), int(item_id))), 10) is not True:
        page.try_eval(typed % (json.dumps(field), json.dumps("")))
        return False
    page.eval("%s(%s,%d).click()" % (TW_PICK_JS, json.dumps(lst), int(item_id)))
    time.sleep(0.6)
    return str(item_id) in (page.try_eval("document.getElementById(%s).value" % json.dumps(hidden), "") or "").split(",")


def tw_type_description(page, text):
    """Typt de omschrijving in de editor: een lege regel wordt een nieuwe alinea, een gewone regelovergang een nieuwe regel."""
    want = tw_norm_text(text)
    if page.try_eval("!!(%s&&%s.offsetParent)" % (TW_EDITOR, TW_EDITOR), False):
        page.eval("%s.focus()" % TW_EDITOR)
        time.sleep(0.2)
        if (page.try_eval(TW_EDITOR_TEXT_JS, "") or "").strip():
            page.eval("document.execCommand('selectAll')")
            tw_key(page, "Backspace", 8)
        for pi, para in enumerate(want.split("\n\n")):
            if pi:
                tw_key(page, "Enter", 13)
            for li, line in enumerate(para.split("\n")):
                if li:
                    tw_key(page, "Enter", 13, shift=True)
                if line:
                    page.cmd("Input.insertText", {"text": line})
        time.sleep(0.4)
        got = page.try_eval(TW_EDITOR_TEXT_JS, "") or ""
    else:  # broncodeweergave van de editor: daar is het gewone tekstvak zichtbaar
        page.try_eval(TW_SET_JS % (json.dumps("advertisement_form_description"), json.dumps(want)))
        got = page.try_eval("document.getElementById('advertisement_form_description').value", "") or ""
    return tw_norm_text(got) == want


def tweakers_fill(page, ad):
    """Vult het plaatsformulier in. Geeft (ingevuld, niet gelukt, klopt alles) terug."""
    tw = ad.get("tweakers") or {}
    page.goto(TW_NEW)
    if "/my.tnet/login" in page.url():
        tweakers_login(page)
        page.goto(TW_NEW)
    if wait_for(lambda: page.eval("!!document.forms['advertisement_form']"), 20) is not True:
        raise RuntimeError("Het plaatsformulier van Tweakers is niet geladen.")
    done, missed = [], []

    def mark(name, ok):
        (done if ok else missed).append(name)
        return ok

    product = bool(tw.get("productId")) and tw_pick(page, "Product", tw["productId"], tw.get("productTitle") or ad["title"])
    if product:
        done.append("product")
    else:
        if tw.get("productId"):
            log("Het product '%s' is niet gevonden in de zoeker van Tweakers; de advertentie krijgt alleen de categorie." % (tw.get("productTitle") or tw["productId"]), "warn")
        mark("categorie", bool(tw.get("categoryId")) and tw_pick(page, "Category", tw["categoryId"], tw.get("categoryTitle") or ""))
    checkpoint()
    title = (ad.get("title") or "").strip()
    mark("titel", bool(page.try_eval(TW_SET_JS % (json.dumps("advertisement_form_title"), json.dumps(title)), False)))
    descr_ok = mark("omschrijving", tw_type_description(page, ad.get("description") or ""))
    ptype = ad.get("priceType") if ad.get("priceType") in TW_PRICE_TYPES else "vraagprijs"
    price_ok = True
    if page.try_eval("document.getElementById('advertisement_form_price_priceType').value", "") != ptype:
        price_ok = bool(page.try_eval(TW_SET_JS % (json.dumps("advertisement_form_price_priceType"), json.dumps(ptype)), False))
        time.sleep(2)  # na een ander prijstype maakt het formulier zelf het prijsveld even later leeg; pas daarna de prijs invullen
    set_price = TW_SET_JS % (json.dumps("advertisement_form_price_price"), json.dumps(tw_price(ad)))
    if ptype == "vraagprijs":
        price_ok = price_ok and bool(page.try_eval(set_price, False))
    mark("prijs", price_ok)
    age = tw.get("age")
    if age in (None, ""):
        mark("leeftijd", bool(page.try_eval(TW_SET_JS % (json.dumps("advertisement_form_productAgeUnknown"), "true"), False)))
    else:
        page.try_eval(TW_SET_JS % (json.dumps("advertisement_form_productAgeUnknown"), "false"))
        mark("leeftijd", bool(page.try_eval(TW_SET_JS % (json.dumps("advertisement_form_productAge"), json.dumps(str(int(age)))), False)))
    mark("staat", bool(page.try_eval(TW_SET_JS % (json.dumps("advertisement_form_productState"), json.dumps(tw.get("state") or "")), False)))
    page.try_eval(TW_SET_JS % (json.dumps("advertisement_form_warranty"), "true" if tw.get("warranty") else "false"))
    if tw.get("deliveryCosts") in TW_COSTS:
        mark("verzendkosten", bool(page.try_eval(TW_SET_JS % (json.dumps("advertisement_form_deliveryCosts"), json.dumps(tw["deliveryCosts"])), False)))
    # Verzending en betaling: alleen aanpassen als de advertentie eigen keuzes heeft; anders gelden je voorkeuren bij Tweakers.
    for key, name, label in (("deliveryMethods", "advertisement_form[deliveryMethods][]", "verzending"),
                             ("paymentOptions", "advertisement_form[paymentOptions][]", "betaling")):
        if tw.get(key):
            mark(label, bool(page.try_eval(TW_CHECKS_JS % (json.dumps(name), json.dumps([str(x) for x in tw[key]])), False)))
    if tw.get("link"):
        page.try_eval(TW_SET_JS % (json.dumps("advertisement_form_link"), json.dumps(tw["link"])))
    checkpoint()
    paths = [os.path.join(PHOTOS, ad["id"], f) for f in (ad.get("photos") or [])[:30]]
    paths = [p for p in paths if os.path.isfile(p)]
    for i, path in enumerate(paths):  # één voor één, zodat de volgorde van de foto's gelijk blijft
        if not page.set_files([path], TW_FILE_INPUT) or wait_for(lambda: (page.try_eval(TW_UPLOADED, 0) or 0) >= i + 1, 90) is not True:
            log("Foto %d is niet geüpload." % (i + 1), "warn")
            break
    snap = page.try_eval(TW_SNAP_JS, None) or {}
    if ptype == "vraagprijs" and fmt_price(snap.get("price")) != tw_price(ad):  # door het formulier zelf gewist: nog één keer invullen
        page.try_eval(set_price)
        time.sleep(1.5)
        snap = page.try_eval(TW_SNAP_JS, None) or {}
    if paths:
        mark("%d foto's" % len(paths) if len(paths) != 1 else "1 foto", snap.get("photos") == len(paths))
    checks = {
        "titel": snap.get("title") == title, "omschrijving": descr_ok,
        "prijs": snap.get("priceType") == ptype and (ptype != "vraagprijs" or fmt_price(snap.get("price")) == tw_price(ad)),
        "staat": snap.get("state") == tw.get("state"),
        "leeftijd": snap.get("ageUnknown") is True if age in (None, "") else (snap.get("age") == str(int(age)) and not snap.get("ageUnknown")),
        "product": not product or (str(tw.get("productId")) in (snap.get("products") or "").split(",") and bool(snap.get("derived"))),
        "categorie": product or str(tw.get("categoryId")) in (snap.get("categories") or "").split(","),
        "foto's": snap.get("photos") == len(paths), "garantie": snap.get("warranty") == bool(tw.get("warranty")),
        "verzendkosten": tw.get("deliveryCosts") not in TW_COSTS or snap.get("costs") == tw["deliveryCosts"],
        "verzending": not tw.get("deliveryMethods") or snap.get("delivery") == sorted(str(x) for x in tw["deliveryMethods"]),
        "betaling": not tw.get("paymentOptions") or snap.get("payment") == sorted(str(x) for x in tw["paymentOptions"]),
        "postcode en woonplaats": bool(snap.get("address")), "opslaanknop": bool(snap.get("submit"))}
    wrong = [k for k, ok in checks.items() if not ok]
    if snap and not snap.get("address"):
        log("Postcode of woonplaats ontbreekt op het formulier. Vul die in bij je profiel op Tweakers.", "warn")
    verified = not missed and not wrong
    log("Ingevuld: %s." % ", ".join(done) if done else "Er is niets ingevuld.", "info" if done else "warn")
    if missed:
        log("Niet gelukt: %s." % ", ".join(missed), "warn")
    elif wrong:
        log("Het formulier wijkt af van wat het portaal heeft ingevuld bij: %s." % ", ".join(wrong), "warn")
    return done, missed, verified, bool(snap.get("activation"))


def tweakers_remove(page, item_id):
    """Haalt een actieve advertentie weg via Advertentiebeheer. True = weg, False = overgeslagen; anders een foutmelding."""
    def gone():
        cur = tweakers_ads(page)
        return cur is not None and item_id not in [a["id"] for a in cur]

    page.goto(TW_MANAGER)
    btn = r"""(function(mode){const tr=[...document.querySelectorAll('#contentArea table.listing tbody tr')].find(tr=>tr.querySelector('a[href*="/aanbod/%s/"]'));
      const b=tr&&[...tr.querySelectorAll('.managerButtons a[data-popup="twk-va-ad-status-popup"]')].find(b=>{
        const t=[b.textContent,b.title,b.dataset.status,b.parentElement.className].join(' ');return /verwijder|intrek|ingetrokken|delete|remove/i.test(t)&&!/verkocht|sold/i.test(t);});
      if(mode==='has')return !!b;if(!b)return null;if(mode==='label')return (b.textContent.trim()||b.title||b.dataset.status||'').trim();b.click();return true;})""" % item_id
    confirm = "document.querySelector('twk-va-ad-status-popup .popup__footer .confirm')"
    started = False
    if page.try_eval(btn + '("has")', False):
        label = page.try_eval(btn + '("label")', "") or ""
        page.eval(btn + '("click")')
        if wait_for(lambda: page.eval("!!(%s&&%s.offsetParent)" % (confirm, confirm)), 12) is True:
            asked = page.try_eval("(document.querySelector('twk-va-ad-status-popup .popup__title')||{}).textContent", "") or ""
            checkpoint()
            page.eval("%s.click()" % confirm)
            started = True
            log("Oude advertentie afgemeld via '%s'%s. Wachten tot Tweakers hem uit de lijst haalt..." % (label, (" (%s)" % asked.strip()) if asked.strip() else ""))
    if started and wait_for(every(3, gone), 60) is True:
        log("De oude advertentie staat niet meer bij je actieve advertenties.")
        return True
    log("Het portaal kon de oude advertentie niet zelf weghalen. Verwijder hem in de browser (Advertentiebeheer op Tweakers); daarna gaat het vanzelf verder. "
        "Met Overslaan stopt de taak zonder iets te plaatsen.", "action")
    JOB["state"] = "waiting"
    res = wait_for(every(6, gone), 1200, can_skip=True)
    JOB["state"] = "running"
    if res is True:
        log("De oude advertentie staat niet meer bij je actieve advertenties.")
        return True
    if res == "skip":
        return False
    raise RuntimeError("De oude advertentie staat nog op Tweakers. Er is niets geplaatst, om een dubbele advertentie te voorkomen.")


def job_tweakers_repost(page, ad_id):
    ad = get_ad(ad_id)
    if not ad:
        raise RuntimeError("Advertentie niet gevonden.")
    log("Start met '%s' op Tweakers." % ad["title"])
    missing = tw_missing(ad)
    if missing:
        raise RuntimeError("Nog niet compleet voor Tweakers. Vul bij Bewerken in: %s." % ", ".join(missing))
    old_id = ad.get("mpItemId") or ""
    was_live = bool(old_id)
    if old_id:
        countdown()
    tweakers_login(page)
    ads = tweakers_ads(page)
    if ads is None:
        raise RuntimeError("Tweakers gaf de lijst met je advertenties niet terug. Er is niets veranderd.")
    title = norm_title(ad["title"])
    row = next((a for a in ads if a["id"] == old_id), None)
    adopted = False
    if not row:
        # Staat dezelfde advertentie (zelfde titel) onder een ander nummer op het account? Bijvoorbeeld elders opnieuw geplaatst,
        # of pas geactiveerd nadat het portaal was gestopt met wachten. Dan komt er geen tweede naast te staan.
        taken = {a.get("mpItemId") for a in load_ads() if a["id"] != ad_id and a.get("site") == "tweakers"}
        same = [a for a in ads if norm_title(a["title"]) == title and a["id"] not in taken]
        if len(same) > 1:
            raise RuntimeError("Er staan %d advertenties met deze titel op je Tweakers-account; het portaal weet niet welke vervangen moet worden." % len(same))
        if same:
            row, adopted = same[0], True
            seen, seen_exact = tw_parse_date(row.get("date"))
            tw = dict(ad.get("tweakers") or {})
            if seen:
                tw["placedAt"] = seen.strftime("%Y-%m-%d")
            url = row.get("url") or "/aanbod/%s/" % row["id"]
            update_ad(ad_id, mpItemId=row["id"], mpUrl=(TWEAKERS + url) if url.startswith("/") else url, tweakers=tw)
            if not was_live:
                # Een concept haalt nooit iets weg: de advertentie staat er al, dus alleen koppelen.
                again = tw_allowed_from(seen, seen_exact) if seen else None
                log("Deze advertentie staat al op Tweakers (nummer %s) en is nu gekoppeld; er is niets nieuws geplaatst. Met Herplaatsen vervang je hem%s."
                    % (row["id"], (" (kan vanaf %s)" % again.strftime("%d-%m-%Y %H:%M")) if again and again > datetime.now() else ""), "ok")
                return
            log("Deze advertentie staat nu onder nummer %s op Tweakers (was %s); die wordt vervangen." % (row["id"], old_id))
            old_id = row["id"]
            ad = get_ad(ad_id)
    # Weekregel van Tweakers: niet opnieuw plaatsen binnen een week na plaatsing. Ook een advertentie met dezelfde titel die
    # kort geleden is geplaatst en nu niet meer actief is telt mee, net als een insturing die nog op activatie wacht.
    inactive = tweakers_ads(page, True)
    if inactive is None:
        log("Tweakers gaf de lijst met niet-actieve advertenties niet terug; de weekcontrole gebruikt alleen wat het portaal zelf weet.", "warn")
    earlier = [a for a in inactive or [] if norm_title(a["title"]) == title]
    if row and tw_parse_date(row.get("date"))[0] is None and (adopted or not ad.get("lastPosted")):
        raise RuntimeError("Het portaal kan niet zien wanneer deze advertentie is geplaatst. Tweakers staat opnieuw plaatsen pas een week na plaatsing toe; er is niets veranderd.")
    placed, exact, source = tw_placed(ad, row, earlier=earlier)
    if placed is not None and datetime.now() < tw_allowed_from(placed, exact):
        why = {"eerder": " Op je account staat een eerdere advertentie met deze titel, geplaatst op %s." % placed.strftime("%d-%m-%Y"),
               "ingestuurd": " Het portaal heeft deze advertentie op %s ingestuurd; wacht hij nog op activatie, gebruik dan de code uit de e-mail van Tweakers."
                             % placed.strftime("%d-%m-%Y %H:%M")}.get(source, "")
        raise RuntimeError("Tweakers staat niet toe dat je binnen een week na plaatsing dezelfde advertentie opnieuw plaatst.%s Opnieuw plaatsen kan vanaf %s. Er is niets veranderd."
                           % (why, tw_allowed_from(placed, exact).strftime("%d-%m-%Y %H:%M")))
    words = [w for w in TW_TITLE_WORDS if re.search(r"(?<![a-z])%s(?![a-z])" % re.escape(w), ad["title"].lower())]
    if words:
        log("Let op: Tweakers staat woorden als '%s' niet toe in een titel; de advertentie kan daarom worden verwijderd." % "', '".join(words), "warn")
    before = {a["id"] for a in ads}
    if row:
        if not tweakers_remove(page, old_id):
            log("Overgeslagen. Er is niets geplaatst.", "warn")
            return
        update_ad(ad_id, mpItemId="", mpUrl="", wasLive=True)  # staat nu niet meer op Tweakers, ook als het plaatsen straks niet lukt
    elif old_id:
        log("De oude advertentie staat niet meer bij je actieve advertenties; er wordt een nieuwe geplaatst.")
        update_ad(ad_id, mpItemId="", mpUrl="", wasLive=True)
    checkpoint()
    _, _, verified, activation = tweakers_fill(page, get_ad(ad_id))
    found = {"id": "", "url": ""}

    def new_ad():
        """Geplaatst = er staat een nieuwe advertentie bij de actieve advertenties (bij voorkeur met dezelfde titel)."""
        cur = tweakers_ads(page)
        if cur is None:
            return False
        new = [a for a in cur if a["id"] not in before and a["id"] != old_id and not tw_waiting(a)]
        hit = next((a for a in new if norm_title(a["title"]) == title), new[0] if len(new) == 1 else None)
        found.update(id=hit["id"], url=hit.get("url") or "") if hit else found.update(id="", url="")
        return bool(hit)

    auto = load_settings()["autoPlace"]
    if auto and not verified:
        auto = False
        log("Automatisch plaatsen overgeslagen omdat het formulier niet volledig klopt.", "warn")
    res = False
    asked = False
    if auto:
        checkpoint()
        if page.try_eval("(function(){const b=document.getElementById('advertisement_form_submit_submit');if(!b||b.disabled)return false;b.click();return true;})()", False):
            log("Op 'Advertentie opslaan' geklikt. Wachten op bevestiging van Tweakers...")
            res = wait_for(every(4, new_ad), 45)
        else:
            auto = False
            log("De knop 'Advertentie opslaan' is niet beschikbaar.", "warn")
    if res is not True:
        after = page.try_eval(TW_AFTER_JS, {}) or {}
        logged_in = bool((page.try_eval(TW_ME_JS, {}) or {}).get("on"))
        if auto and logged_in and (after.get("activation") or (activation and not after.get("form"))):
            asked = True
            update_ad(ad_id, tweakers=dict((get_ad(ad_id) or {}).get("tweakers") or {}, submittedAt=now()))
            log("Tweakers heeft een e-mail met een activatiecode gestuurd. Vul die code in in de browser van het portaal of gebruik de link in de e-mail; "
                "daarna gaat het vanzelf verder. Tip van Tweakers: met tweestapsverificatie op je account is deze stap niet nodig.", "action")
        elif auto:
            save_diagnose(page)
            errs = after.get("errors") or []
            log("Tweakers heeft de advertentie niet geplaatst%s. Maak het formulier af in de browser en klik zelf op 'Advertentie opslaan'."
                % ((" en meldt: " + "; ".join(errs)) if errs else ""), "action")
        else:
            log("Controleer alles in de browser en klik zelf op 'Advertentie opslaan'. Het portaal wacht tot dat gelukt is.", "action")
        JOB["state"] = "waiting"
        res = wait_for(every(8, new_ad), 1800 if asked else 1200, can_skip=True)
        JOB["state"] = "running"
    if res is not True:
        log("De advertentie is ingestuurd, maar staat nog niet bij je actieve advertenties. Activeer hem met de code uit de e-mail van Tweakers en klik daarna "
            "nog een keer op Plaatsen: het portaal koppelt hem dan, zonder iets nieuws te plaatsen." if asked else "Niet gezien dat de advertentie is geplaatst.", "warn")
        return
    new_id = found["id"]
    update_ad(ad_id, mpItemId=new_id, mpUrl=found["url"] or "%s/aanbod/%s/" % (TWEAKERS, new_id), lastPosted=now())
    add_history(ad_id, "Herplaatst op Tweakers" if ad.get("mpItemId") else "Geplaatst op Tweakers")
    log("Geplaatst op Tweakers als %s." % new_id, "ok")


# Een advertentie uitlezen van zijn eigen pagina (werkt ook voor verlopen advertenties, die je niet meer kunt bewerken).
TW_EXTRACT_JS = r"""(function(){const q=s=>document.querySelector(s);const specs={};
  for(const tr of document.querySelectorAll('table.adDetails.main tr')){const th=tr.querySelector('th'),td=tr.querySelector('td');
    if(th&&td)specs[th.textContent.trim().toLowerCase()]=td.textContent.trim().replace(/\s+/g,' ');}
  const d=q('#advertisementDescription .ugcContent');
  const pw=q('.adLinks a[href*="/pricewatch/"]');const pm=pw&&pw.getAttribute('href').match(/\/pricewatch\/(\d+)\/([^.\/#]+)/);
  const cat=[...document.querySelectorAll('.rbEntitylist a[href$="/aanbod/"]')].find(a=>!/\/(merk|serie)\//.test(a.getAttribute('href')));
  const og=q('meta[property="og:title"]');const m=location.pathname.match(/\/aanbod\/(\d+)\//);
  const owner=q('.adverteerder a[href*="/gallery/"]');
  return {id:m?m[1]:'',title:((og&&og.content)||'').trim(),specs:specs,description:d?d.innerText.trim():'',
    photos:[...new Set([...document.querySelectorAll('.imageCarousel a[href*="/m/"]')].map(a=>a.href))],
    product:pm?{id:+pm[1],words:pm[2].replace(/-/g,' ')}:null,category:cat?cat.textContent.trim():'',
    uid:owner?((owner.getAttribute('href').match(/\/gallery\/(\d+)\//)||[])[1]||''):''};})()"""


def tw_from_specs(specs):
    """Zet de kenmerken van de advertentiepagina om naar de waarden van het plaatsformulier."""
    def key_of(table, text):
        return next((k for k, v in table.items() if v.lower() == (text or "").strip().lower()), None)

    def keys_of(table, text):
        parts = [x.strip() for x in re.split(r",| en ", text or "") if x.strip()]
        return [k for k in (key_of(table, x) for x in parts) if k]

    price_txt = (specs.get("vraagprijs") or specs.get("prijs") or "").strip()
    ptype, price = "vraagprijs", ""
    if "€" in price_txt:
        num = re.sub(r"[^\d,]", "", price_txt.replace(".", "")).rstrip(",")
        price = num if "," in num else num + ",00"
    else:
        ptype = {"n.o.t.k.": "notk", "gratis": "gratis", "ruilen": "ruilen"}.get(price_txt.lower(), "notk")
    m = re.match(r"^(\d+)", specs.get("leeftijd") or "")
    return ptype, price, {
        "state": key_of(TW_STATES, specs.get("staat")) or "", "age": int(m.group(1)) if m else None,
        "warranty": (specs.get("garantie") or "").strip().lower().startswith("ja"),
        "deliveryCosts": key_of(TW_COSTS, specs.get("verzendkosten")) or "",
        "deliveryMethods": keys_of(TW_DELIVERY, specs.get("verzending")), "paymentOptions": keys_of(TW_PAYMENT, specs.get("betaling"))}


def tweakers_import_one(page, url, uid, row=None, seen=None):
    """row = de regel uit de actieve lijst (dan houdt de advertentie zijn nummer); seen = de regel uit de inactieve lijst."""
    m = re.search(r"tweakers\.net/aanbod/(\d+)(?:/|$)", url or "")
    if not m:
        raise RuntimeError("Dit is geen link naar een advertentie in Vraag & Aanbod van Tweakers.")
    page.goto("%s/aanbod/%s/" % (TWEAKERS, m.group(1)))
    info = page.try_eval(TW_EXTRACT_JS, None) or {}
    if not info.get("title") or info.get("id") != m.group(1):
        raise RuntimeError("Kon de advertentie niet uitlezen op %s" % url)
    if uid != "?" and info.get("uid") and info["uid"] != uid:
        raise RuntimeError("'%s' is geen advertentie van jouw account; het portaal importeert alleen je eigen advertenties." % info["title"])
    ptype, price, tw = tw_from_specs(info.get("specs") or {})
    if info.get("category"):
        hit = next((c for c in tw_search(page, "category", info["category"]) if c["title"].lower() == info["category"].lower()), None)
        if hit:
            tw.update(categoryId=hit["id"], categoryTitle=hit["title"])
    if info.get("product"):
        hit = next((p for p in tw_search(page, "product", info["product"]["words"]) if p["id"] == info["product"]["id"]), None)
        if hit:
            tw.update(productId=hit["id"], productTitle=hit["title"])
            if hit.get("category") and not tw.get("categoryId"):
                tw.update(categoryId=hit["category"]["id"], categoryTitle=hit["category"]["title"])
    placed, _ = tw_parse_date((row or seen or {}).get("date"))
    if placed:
        tw["placedAt"] = placed.strftime("%Y-%m-%d")
    mine = [a for a in load_ads() if a.get("site") == "tweakers"]
    existing = next((a for a in mine if a.get("mpItemId") == info["id"]), None) or next(
        (a for a in mine if not a.get("mpItemId") and norm_title(a["title"]) == norm_title(info["title"])), None)
    ad = upsert_ad({"id": existing["id"] if existing else None, "site": "tweakers", "title": info["title"], "description": info.get("description") or "",
                    "price": price, "priceType": ptype, "category": tw.get("categoryTitle") or info.get("category") or "",
                    "mpUrl": "%s/aanbod/%s/" % (TWEAKERS, info["id"]) if row else "", "tweakers": tw})
    if not existing or not existing.get("photos"):
        folder = os.path.join(PHOTOS, ad["id"])
        os.makedirs(folder, exist_ok=True)
        names = []
        for i, src in enumerate((info.get("photos") or [])[:30]):
            if urlparse(src).scheme != "https" or urlparse(src).hostname != "tweakers.net":
                continue
            try:
                req = urllib.request.Request(src, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=30) as r:
                    raw = r.read(25 * 1024 * 1024)
                fn = "%02d-foto.jpg" % (i + 1)
                with open(os.path.join(folder, fn), "wb") as f:
                    f.write(raw)
                names.append(fn)
            except Exception as e:
                log("Foto %d niet opgehaald: %s" % (i + 1, e), "warn")
        update_ad(ad["id"], photos=names)
    add_history(ad["id"], "Geïmporteerd van Tweakers")
    todo = tw_missing(get_ad(ad["id"]))
    log("Geïmporteerd: %s (%d foto's)%s." % (info["title"], len(get_ad(ad["id"])["photos"]),
                                             ("; nog invullen bij Bewerken: " + ", ".join(todo)) if todo else ""), "ok")


def job_tweakers_import(page, url):
    uid = tweakers_login(page)
    ads = tweakers_ads(page) or []
    m = re.search(r"/aanbod/(\d+)", url or "")
    # Alleen een advertentie die nu actief is houdt zijn nummer; een verlopen advertentie komt als concept in het portaal.
    row = next((a for a in ads if m and a["id"] == m.group(1)), None)
    seen = None if row else next((a for a in tweakers_ads(page, True) or [] if m and a["id"] == m.group(1)), None)
    tweakers_import_one(page, url, uid, row, seen)


def job_tweakers_import_all(page):
    uid = tweakers_login(page)
    ads = tweakers_ads(page)
    if ads is None:
        raise RuntimeError("Tweakers gaf de lijst met je advertenties niet terug.")
    if not ads:
        log("Je hebt op dit moment geen actieve advertenties op Tweakers. Een verlopen advertentie kun je importeren via zijn link.", "warn")
        return
    log("%d actieve advertenties gevonden." % len(ads))
    for a in ads:
        checkpoint()
        try:
            tweakers_import_one(page, a["url"], uid, a)
        except Exception as e:
            log(str(e), "warn")
        time.sleep(1.5)


def copy_ad(ad_id, site):
    """Maakt van een advertentie een concept voor een andere site (titel, tekst, prijs en foto's gaan mee)."""
    src = get_ad(ad_id)
    if not src or site != "tweakers":
        raise RuntimeError("Kopiëren kan alleen naar Tweakers.")
    ad = upsert_ad({"site": site, "title": (src.get("title") or "")[:100], "description": src.get("description") or "",
                    "price": src.get("price") or "", "priceType": "vraagprijs", "category": "", "mpUrl": "", "tweakers": {}})
    folder = os.path.join(PHOTOS, ad["id"])
    os.makedirs(folder, exist_ok=True)
    names = []
    for fn in src.get("photos") or []:
        try:
            shutil.copyfile(os.path.join(PHOTOS, src["id"], fn), os.path.join(folder, fn))
            names.append(fn)
        except OSError:
            pass
    update_ad(ad["id"], photos=names)
    add_history(ad["id"], "Gekopieerd van %s" % {"vinted": "Vinted"}.get(src.get("site"), "Marktplaats"))
    return get_ad(ad["id"])


# ---------------------------------------------------------------- webserver
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path, ctype):
        with open(path, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def session_token(self):
        m = re.search(r"(?:^|;\s*)portaal_session=([A-Za-z0-9_-]+)", self.headers.get("Cookie") or "")
        return m.group(1) if m else ""

    def logged_in(self):
        return SESSIONS.get(self.session_token(), 0) > time.time()

    def origin_ok(self):
        """Toegestane hostnaam, en geen verzoeken vanaf andere websites."""
        host = (self.headers.get("Host") or "").split(":")[0]
        origin = self.headers.get("Origin")
        ok = ("*" in ALLOWED_HOSTS or host in ALLOWED_HOSTS) and (not origin or urlparse(origin).hostname == host)
        if not ok:
            self.send_json({"error": "Geen toegang vanaf dit adres."}, 403)
        return ok

    def allowed(self):
        if not self.origin_ok():
            return False
        if AUTH_REQUIRED and not self.logged_in():
            self.send_json({"error": "Niet ingelogd.", "auth": True}, 401)
            return False
        return True

    def send_session(self, token, max_age):
        body = b'{"ok": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Set-Cookie", "portaal_session=%s; Path=/; HttpOnly; SameSite=Strict; Max-Age=%d" % (token, max_age))
        self.end_headers()
        self.wfile.write(body)

    def handle_auth(self, path, body):
        """Wachtwoord instellen (alleen de eerste keer), inloggen en uitloggen."""
        pw = body.get("password") or ""
        if path == "/api/auth/setup":
            with lock:
                if auth_configured():
                    return self.send_json({"error": "Er is al een wachtwoord ingesteld."}, 400)
                if len(pw) < 8:
                    return self.send_json({"error": "Kies een wachtwoord van minstens 8 tekens."}, 400)
                auth_set(pw)
            return self.send_session(new_session(), SESSION_DAYS * 86400)
        if path == "/api/auth/login":
            if not auth_check(pw):
                time.sleep(1.5)  # remt raden af
                return self.send_json({"error": "Onjuist wachtwoord."}, 401)
            return self.send_session(new_session(), SESSION_DAYS * 86400)
        if path == "/api/auth/logout":
            SESSIONS.pop(self.session_token(), None)
            return self.send_session("", 0)
        self.send_json({"error": "Niet gevonden"}, 404)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/":
            return self.origin_ok() and self.send_file(os.path.join(ROOT, "static", "index.html"), "text/html; charset=utf-8")
        if path == "/api/auth":
            return self.origin_ok() and self.send_json({"required": AUTH_REQUIRED, "configured": auth_configured(),
                                                        "loggedIn": self.logged_in()})
        if not self.allowed():
            return
        if path == "/api/state":
            return self.send_json({"ads": load_ads(), "job": JOB, "chrome": chrome_running(), "vncPort": VNC_PORT,
                                   "vncPassword": VNC_PASSWORD, "auth": AUTH_REQUIRED, "settings": load_settings(), "version": VERSION})
        if path == "/api/log":
            return self.send_json({"log": read_log()})
        if path == "/api/tweakers/search":
            q = parse_qs(urlparse(self.path).query)
            try:
                return self.send_json({"results": tweakers_search((q.get("kind") or [""])[0], (q.get("q") or [""])[0])})
            except Exception as e:
                return self.send_json({"error": str(e)}, 400)
        m = re.match(r"^/photos/([a-f0-9]{12})/([A-Za-z0-9._-]+)$", path)
        if m:
            fp = os.path.join(PHOTOS, m.group(1), m.group(2))
            if os.path.isfile(fp):
                ext = fp.rsplit(".", 1)[-1].lower()
                return self.send_file(fp, {"png": "image/png", "webp": "image/webp", "gif": "image/gif"}.get(ext, "image/jpeg"))
        self.send_json({"error": "Niet gevonden"}, 404)

    def do_POST(self):
        path = urlparse(self.path).path
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n).decode() or "{}") if n else {}
            if path.startswith("/api/auth/"):
                return self.origin_ok() and self.handle_auth(path, body)
            if not self.allowed():
                return
            m = re.match(r"^/api/ads/([a-f0-9]{12})/(repost|delete|copy)$", path)
            if path == "/api/ads":
                if not (body.get("title") or "").strip():
                    raise RuntimeError("Titel is verplicht.")
                return self.send_json({"ad": upsert_ad(body)})
            if m and m.group(2) == "delete":
                delete_ad(m.group(1))
                return self.send_json({"ok": True})
            if m and m.group(2) == "copy":
                return self.send_json({"ad": copy_ad(m.group(1), body.get("site"))})
            if m and m.group(2) == "repost":
                ad = get_ad(m.group(1)) or {}
                if ad.get("site") == "tweakers":
                    start_job("%s op Tweakers: %s" % ("Herplaatsen" if ad.get("mpItemId") else "Plaatsen", ad.get("title", "")),
                              job_tweakers_repost, m.group(1), host="tweakers.net")
                elif ad.get("site") == "vinted":
                    start_job("Herplaatsen op Vinted: %s" % ad.get("title", ""), job_vinted_repost, m.group(1), host="vinted.nl")
                else:
                    start_job("Herplaatsen: %s" % ad.get("title", ""), job_repost, m.group(1))
            elif path == "/api/vinted/import-all":
                start_job("Vinted-artikelen importeren", job_vinted_import_all, host="vinted.nl")
            elif path == "/api/tweakers/open":
                start_job("Tweakers openen", job_tweakers_open, host="tweakers.net")
            elif path == "/api/tweakers/import-all":
                start_job("Tweakers-advertenties importeren", job_tweakers_import_all, host="tweakers.net")
            elif path == "/api/tweakers/import":
                start_job("Importeren van Tweakers", job_tweakers_import, (body.get("url") or "").strip(), host="tweakers.net")
            elif path == "/api/vinted/open":
                start_job("Vinted openen", job_vinted_open, host="vinted.nl")
            elif path == "/api/import":
                start_job("Importeren", job_import, (body.get("url") or "").strip())
            elif path == "/api/import-all":
                start_job("Alle advertenties importeren", job_import_all)
            elif path == "/api/chrome/open":
                start_job("Browser openen", job_open)
            elif path == "/api/diagnose":
                start_job("Diagnose", job_diagnose)
            elif path == "/api/settings":
                save_settings(body)
            elif path == "/api/job/skip":
                JOB["skip"] = True
            elif path == "/api/job/cancel":
                JOB["cancel"] = True
            else:
                return self.send_json({"error": "Niet gevonden"}, 404)
            self.send_json({"ok": True})
        except Exception as e:
            self.send_json({"error": str(e)}, 400)


if __name__ == "__main__":
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    print("Marktplaats-portaal draait op http://localhost:%d  (stoppen: Ctrl+C)" % PORT, flush=True)
    if "--open" in sys.argv:
        subprocess.Popen(["open", "http://localhost:%d" % PORT])
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
