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
from urllib.parse import parse_qs, quote, urlparse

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
VERSION = "1.8.0"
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
                  "categoryIds", "bucketId", "attributes", "deliveryMethod", "buyNow", "site", "vinted", "tweakers",
                  "hints", "categoryGuess"):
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
        learn_category(ad)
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

    def __init__(self, host="marktplaats.nl", front=True):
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
        if front:  # opzoekwerk voor het formulier laat het tabblad waar het is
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
    # De gekozen categorie onthouden, zodat de volgende keer niets meer gekozen hoeft te worden.
    c = page.try_eval("((window.__CONFIG__||{}).reactData||{}).category", None) or {}
    if str(c.get("l1Id") or "").isdigit() and str(c.get("l2Id") or "").isdigit():
        update_ad(ad["id"], categoryIds=[int(c["l1Id"]), int(c["l2Id"])], bucketId=str(c.get("bucketId") or ""),
                  category=ad.get("category") or " > ".join(n for n in (c.get("l1Name"), c.get("l2Name")) if n))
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


# Welke kenmerken er nu in het plaatsformulier zijn ingevuld, met de naam en of Marktplaats ze verplicht stelt.
MP_ATTR_STATE_JS = r"""(function(){
 const defs=((((window.__CONFIG__||{}).reactData||{}).attributeDetails||{}).attributes)||{}, info={};
 for(const kind of ['singleSelect','multiSelect','text','numeric','boolean']) for(const a of defs[kind]||[]) info[a.key]={label:a.label||a.key,mandatory:!!a.mandatory};
 const out=[], add=(e,kind,key,value,text)=>out.push({id:e.id,kind,key,value,text,label:(info[key]||{}).label||key,mandatory:!!(info[key]||{}).mandatory});
 for(const e of document.querySelectorAll('[id^="singleSelectAttribute["],[id^="textAttribute["],[id^="numericAttribute["]')){
  const m=e.id.match(/^(\w+)Attribute\[(.+)\]$/); if(!m||!e.value) continue;
  add(e,m[1],m[2],e.value,e.tagName==='SELECT'?(((e.selectedOptions[0]||{}).text||e.value).trim()):e.value);}
 for(const e of document.querySelectorAll('input[id^="multiSelectAttribute["]')){
  const m=e.id.match(/^multiSelectAttribute\[(.+?)\]-(.+)$/); if(m&&e.checked) add(e,'multiSelect',m[1],m[2],m[2]);}
 return out;})()"""


def mp_sync_attributes(page, ad):
    """Marktplaats vult op basis van de titel zelf kenmerken in. Wat in de advertentie staat gaat voor: een overschreven waarde
    wordt hersteld. Wat er niet in stond wordt weer leeggemaakt waar het formulier dat toelaat (tekst en vinkjes); een keuzelijst
    kan op Marktplaats niet terug naar leeg, dus dat wordt alleen gemeld."""
    wanted = {a.get("key"): [str(v) for v in a.get("values") or []] for a in ad.get("attributes") or [] if a.get("values")}
    uncheck = "(e=>!!e&&e.checked&&(e.click(),true))(document.getElementById(%s))"
    for f in page.try_eval(MP_ATTR_STATE_JS, []) or []:
        fid, want = json.dumps(f["id"]), wanted.get(f["key"])
        if want is not None:
            if f["kind"] == "singleSelect" and f["value"] not in want and f["text"] not in want:
                page.try_eval("__pf.setSelect(%s,%s)" % (fid, json.dumps(want[0])))
            elif f["kind"] == "multiSelect" and f["value"] not in want:
                page.try_eval(uncheck % fid)
            continue
        if f["mandatory"]:
            log("Marktplaats heeft zelf '%s: %s' ingevuld (verplicht veld). Dat stond niet in je advertentie; pas het zo nodig aan op Marktplaats."
                % (f["label"], f["text"]), "warn")
            continue
        if f["kind"] == "singleSelect":
            page.try_eval("__pf.setSelect(%s,'')" % fid)
        elif f["kind"] == "multiSelect":
            page.try_eval(uncheck % fid)
        elif page.try_eval("__pf.focusId(%s)" % fid, False):
            for t in ("keyDown", "keyUp"):
                page.cmd("Input.dispatchKeyEvent", {"type": t, "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8})
        time.sleep(0.3)
        if page.try_eval("(e=>!!e&&(e.type==='checkbox'?e.checked:!!e.value))(document.getElementById(%s))" % fid, True):
            log("Marktplaats heeft zelf '%s: %s' ingevuld op basis van de titel. Dat staat niet in je advertentie in het portaal en is "
                "in het formulier niet leeg te maken; kies bij Bewerken zelf een waarde als je iets anders wilt." % (f["label"], f["text"]))
        else:
            log("Marktplaats had zelf '%s: %s' ingevuld; dat stond niet in je advertentie en is weer weggehaald." % (f["label"], f["text"]))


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
        elif a.get("type") in ("NUMERIC", "NUMBER"):
            fid = json.dumps("numericAttribute[%s]" % key)
            if page.try_eval("__pf.focusId(%s)" % fid, False):
                page.cmd("Input.insertText", {"text": str(vals[0])})
                time.sleep(0.4)
                ok = (page.try_eval("document.getElementById(%s).value" % fid, "") or "").strip() == str(vals[0]).strip()
        elif a.get("type") == "BOOLEAN":
            ok = str(vals[0]).lower() not in ("true", "1", "ja") or bool(page.try_eval("__pf.check(%s)" % json.dumps("booleanAttribute[%s]" % key), False))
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
    if ad.get("buyNow", True) and ptype == "FIXED" and ad.get("deliveryMethod") != "Ophalen":  # Direct Kopen kan alleen met verzenden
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
    time.sleep(2)  # voorstellen van Marktplaats bij de titel laten binnenkomen
    mp_sync_attributes(page, ad)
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
    if ad.get("categoryGuess") and not old_id:
        raise RuntimeError("De categorie '%s' is een voorstel van Marktplaats bij de titel. Controleer die eerst: open Bewerken en klik op Opslaan."
                           % (ad.get("category") or ""))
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
    elif not old_id:
        # Een concept zet nooit een tweede advertentie naast een bestaande met dezelfde titel: dan alleen koppelen.
        taken = {a.get("mpItemId") for a in load_ads() if a["id"] != ad_id}
        same = [i for i, t in ads if norm_title(t) == title and i not in taken]
        if same:
            update_ad(ad_id, mpItemId=same[0], mpUrl=MP + "/seller/view/" + same[0])
            log("Deze advertentie staat al op Marktplaats (nummer %s) en is nu gekoppeld; er is niets nieuws geplaatst. "
                "Met Herplaatsen vervang je hem." % same[0], "ok")
            return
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
    update_ad(ad_id, mpItemId=new_id, mpUrl=MP + "/seller/view/" + new_id, lastPosted=now(), categoryGuess=False)
    learn_category(get_ad(ad_id))  # geplaatst met deze categorie: die keuze geldt voortaan voor kopieën uit dezelfde broncategorie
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


def v_grid_pick(page, code, option_id):
    """Klikt een keuze aan in een veld met tegels. Staat de keuze onder een ander tabblad (S/M/L, EU, UK ...), dan de tabbladen langs."""
    option = '[data-testid^="%s-group-"][data-testid$="-grid-option-%s"]' % (code, option_id)
    if v_click(page, option, 1.5, mouse=True):
        return True
    tabs = "[...document.querySelectorAll('[data-testid=\"%s-grid-chips\"] button')]" % code
    for n in range(page.try_eval(tabs + ".length", 0) or 0):
        if page.try_eval("(b=>!!b&&(b.scrollIntoView({block:'nearest',inline:'center'}),b.click(),true))(%s[%d])" % (tabs, n), False):
            time.sleep(0.6)
            if v_click(page, option, 1.5, mouse=True):
                return True
    return False


def vinted_login(page):
    if "vinted.nl" not in page.url():
        page.goto(VINTED + "/")
    uid = lambda: (v_api(page, "/api/v2/users/current").get("user") or {}).get("id")
    me = uid()
    if not me:  # na een tijd stilstaan verloopt de sessie van de pagina; opnieuw laden ververst die zonder opnieuw in te loggen
        page.goto(VINTED + "/")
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
  const m=(e.getAttribute('data-testid')||'').match(/^category-(.+?)-(single|multi)-[a-z_]+-input$/);if(!m)return null;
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
            field = '[data-testid^="category-%s-multi-"][data-testid$="-input"]' % code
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
        elif ok and page.try_eval("!!document.querySelector('[data-testid^=\"%s-group-\"]')" % code, False):
            for i in ids:  # keuzes als tegels (zoals maten), soms verdeeld over tabbladen
                ok = ok and v_grid_pick(page, code, i)
        else:
            for i in ids:
                ok = ok and v_click(page, "#%s-%s" % (code, i), 5)
        (done if ok else missed).append({"condition": "staat", "size": "maat", "material": "materiaal"}.get(code, code))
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
    missing = missing_for(ad)
    if missing:
        raise RuntimeError("Nog niet compleet voor Vinted. Vul bij Bewerken in: %s." % ", ".join(missing))
    old_id = ad.get("mpItemId") or ""
    if old_id:
        countdown()
    uid = vinted_login(page)
    items = vinted_items(page, uid)
    title = norm_title(ad["title"])
    listed = old_id in [str(i["id"]) for i in items]
    if not (old_id or ad.get("lastPosted") or ad.get("wasLive")):
        # Een concept zet nooit een tweede artikel naast een bestaand met dezelfde titel: dan alleen koppelen.
        taken = {a.get("mpItemId") for a in load_ads() if a["id"] != ad_id}
        same = [str(i["id"]) for i in items if norm_title(i.get("title")) == title and str(i["id"]) not in taken
                and not (i.get("is_closed") or i.get("is_draft") or i.get("is_hidden"))]
        if same:
            update_ad(ad_id, mpItemId=same[0], mpUrl="%s/items/%s" % (VINTED, same[0]))
            log("Dit artikel staat al op Vinted (nummer %s) en is nu gekoppeld; er is niets nieuws geplaatst. Met Herplaatsen vervang je het." % same[0], "ok")
            return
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
    return lookup("tweakers.net", tw_search, kind, kw, front=True) if len(kw) >= 2 else []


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


# ---------------------------------------------------------------- kopiëren tussen de sites
SITE_NAMES = {"marktplaats": "Marktplaats", "vinted": "Vinted", "tweakers": "Tweakers"}
TITLE_MAX = {"marktplaats": 60, "vinted": 100, "tweakers": 100}
PHOTO_MAX = {"marktplaats": 24, "vinted": 20, "tweakers": 99}
CATEGORY_MAP_FILE = os.path.join(DATA, "category-map.json")
lookup_lock = threading.Lock()
CACHE = {}  # wat de sites zelf aanleveren en zelden verandert: categorieboom, kleuren en de velden per categorie

# De staat van een artikel in treden die alle drie de sites kennen.
V_CONDITION = {6: "new", 1: "new", 2: "as_new", 3: "used", 4: "worn", 7: "defect"}
TW_CONDITION = {"nieuw": "new", "goede staat": "as_new", "gebruikssporen": "used", "defect": "defect"}
TW_STATE_FOR = {"new": "nieuw", "as_new": "goede staat", "used": "gebruikssporen", "worn": "gebruikssporen", "defect": "defect"}
SEALED_RE = re.compile(r"sealed|geseald|verzegeld|nieuw in (de )?doos|in (de )?(originele |ongeopende )?verpakking|with tags|met kaartje", re.I)
# Kleuren: de vaste nummers van Vinted met de basiskleur zoals Marktplaats die noemt.
V_COLOR = {1: "zwart", 3: "grijs", 12: "wit", 20: "beige", 4: "beige", 21: "oranje", 11: "oranje", 22: "oranje", 7: "rood", 23: "rood", 5: "roze",
           24: "roze", 6: "paars", 25: "paars", 26: "blauw", 9: "blauw", 27: "blauw", 17: "turquoise", 30: "groen", 10: "groen", 28: "groen",
           16: "groen", 2: "bruin", 29: "geel", 8: "geel", 13: "zilver", 14: "goud"}
V_COLOR_ID = {"zwart": 1, "grijs": 3, "wit": 12, "beige": 4, "oranje": 11, "rood": 7, "roze": 5, "paars": 6, "blauw": 9, "turquoise": 17,
              "groen": 10, "bruin": 2, "geel": 8, "zilver": 13, "goud": 14}
# Prijstypes: Tweakers kent vraagprijs / n.o.t.k. / ruilen / gratis, Marktplaats vaste prijs / bieden / gratis / zie omschrijving.
MP_PRICE_TYPE = {"vraagprijs": "FIXED", "notk": "FAST_BID", "gratis": "FREE", "ruilen": "SEE_DESCRIPTION"}
TW_PRICE_TYPE = {"FIXED": "vraagprijs", "FREE": "gratis"}  # al het andere (bieden, zie omschrijving) wordt n.o.t.k.
SUGGEST_SKIP = {"voor", "with", "from", "nieuw", "nieuwe", "goed", "goede", "staat", "zeer", "zgan", "sealed", "maat", "size", "kleur", "color",
                "origineel", "originele", "original", "other", "overige", "accessoires", "accessories", "devices", "heren", "dames", "product"}


def site_of(ad):
    return ad.get("site") if ad.get("site") in SITE_NAMES else "marktplaats"


def mp_condition(value):
    t = (value or "").strip().lower()
    if not t:
        return ""
    if t == "nieuw":
        return "new"
    if "zo goed als nieuw" in t or "refurbished" in t:
        return "as_new"
    if re.search(r"defect|niet werkend|onderdelen|opknapper", t):
        return "defect"
    return "used"  # gebruikt, gedragen


def category_key(ad):
    """De categorie van een advertentie op zijn eigen site, als sleutel om te onthouden waar hij elders bij hoort."""
    site = site_of(ad)
    if site == "vinted":
        path = (ad.get("vinted") or {}).get("catalogPath") or []
        return str(path[-1]) if path else ""
    if site == "tweakers":
        return str((ad.get("tweakers") or {}).get("categoryId") or "")
    ids = ad.get("categoryIds") or []
    return str(ids[1]) if len(ids) == 2 else ""


def category_value(ad):
    site = site_of(ad)
    if site == "vinted":
        path = (ad.get("vinted") or {}).get("catalogPath") or []
        return {"catalogPath": path, "category": ad.get("category") or ""} if path else None
    if site == "tweakers":
        t = ad.get("tweakers") or {}
        return {"categoryId": t["categoryId"], "categoryTitle": t.get("categoryTitle") or ""} if t.get("categoryId") else None
    ids = ad.get("categoryIds") or []
    return {"categoryIds": ids, "bucketId": ad.get("bucketId") or "", "category": ad.get("category") or ""} if len(ids) == 2 else None


def load_category_map():
    try:
        with open(CATEGORY_MAP_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def learn_category(ad):
    """Onthoudt welke categorie je op deze site koos voor een categorie van de site waar de advertentie vandaan komt,
    zodat een volgende kopie uit dezelfde categorie meteen goed staat. Een voorstel dat nog niet is bevestigd telt niet."""
    src = ad.get("hints") or {}
    value = category_value(ad)
    if not src.get("site") or not src.get("categoryKey") or not value or ad.get("categoryGuess"):
        return
    key = "%s:%s>%s" % (src["site"], src["categoryKey"], site_of(ad))
    with lock:
        known = load_category_map()
        if known.get(key) != value:
            known[key] = value
            with open(CATEGORY_MAP_FILE, "w", encoding="utf-8") as f:
                json.dump(known, f, ensure_ascii=False, indent=1)


def ad_hints(ad):
    """Wat er over het artikel bekend is, los van de site: staat, merk, kleuren en maat."""
    site, cond, brand, colors, size = site_of(ad), "", "", [], ""
    if site == "vinted":
        v = ad.get("vinted") or {}
        ids = next((a.get("ids") or [] for a in v.get("attributes") or [] if a.get("code") == "condition"), [])
        cond = V_CONDITION.get(ids[0], "") if ids else ""
        brand = v.get("brandTitle") or ""
        colors = [V_COLOR.get(c) for c in v.get("colorIds") or []]
    elif site == "tweakers":
        cond = TW_CONDITION.get((ad.get("tweakers") or {}).get("state") or "", "")
    else:
        for a in ad.get("attributes") or []:
            vals, label, key = a.get("values") or [], (a.get("label") or "").strip().lower(), (a.get("key") or "").lower()
            if not vals:
                continue
            if key == "condition" or label == "conditie":
                cond = mp_condition(vals[0])
            elif label == "merk" or "brand" in key:
                brand = str(vals[0])
            elif key == "color" or label == "kleur":
                colors = [next((c for c in V_COLOR_ID if str(v).lower().startswith(c)), None) for v in vals]
            elif key == "size" or label == "maat":
                size = str(vals[0])
    return {"site": site, "categoryKey": category_key(ad), "category": ad.get("category") or "", "condition": cond, "brand": brand,
            "colors": [c for c in dict.fromkeys(colors) if c], "size": size}


def mp_prefill(defs, hints):
    """Kenmerken voor Marktplaats die uit de bron volgen (conditie, merk, kleur en maat), voor zover de categorie ze kent."""
    out = []
    for d in defs:
        key, label, opts, val = d["key"], (d.get("label") or "").strip().lower(), d.get("options") or [], None
        pick = lambda rx: next((o["value"] for o in opts if re.search(rx, (o["label"] or "").lower())), None)
        same = lambda text: next((o["value"] for o in opts if (o["label"] or "").strip().lower() == text.strip().lower()), None)
        if (key == "condition" or label == "conditie") and hints.get("condition"):
            val = {"new": pick(r"^nieuw$"), "as_new": pick(r"zo goed als nieuw"), "used": pick(r"gebruikt|gedragen"), "worn": pick(r"gebruikt|gedragen"),
                   "defect": pick(r"defect|niet werkend|onderdelen") or pick(r"gebruikt|gedragen")}.get(hints["condition"])
        elif label == "merk" and hints.get("brand"):
            val = hints["brand"][: d.get("max") or 64] if d["type"] == "TEXT" else same(hints["brand"])
        elif (key == "color" or label == "kleur") and hints.get("colors"):
            val = next((o["value"] for c in hints["colors"] for o in opts if (o["label"] or "").lower().startswith(c)), None)
        elif (key == "size" or label == "maat") and hints.get("size"):
            if d["type"] == "NUMERIC":
                val = hints["size"].replace(",", ".") if re.match(r"^\d+([.,]\d)?$", hints["size"].strip()) else None
            else:
                val = same(hints["size"])
        if val:
            out.append({"key": key, "label": d.get("label") or key, "type": d["type"], "values": [val]})
    return out


def missing_for(ad):
    """Wat er nog moet gebeuren voordat het portaal de advertentie zelf kan plaatsen. Bij Marktplaats en Vinted alleen voor
    concepten: wat al op de site heeft gestaan, had daar toen alles voor."""
    site = site_of(ad)
    if site == "tweakers":
        return tw_missing(ad)
    if ad.get("mpItemId") or ad.get("mpUrl") or ad.get("lastPosted") or ad.get("wasLive"):
        return []
    out = []
    if site == "vinted":
        v = ad.get("vinted") or {}
        if not v.get("catalogPath"):
            out.append("categorie")
        else:
            have = {a.get("code") for a in v.get("attributes") or [] if a.get("ids")}
            out += [n.get("label") or n.get("code") for n in v.get("required") or [{"code": "condition", "label": "staat"}] if n.get("code") not in have]
        if not (ad.get("price") or "").strip():
            out.append("prijs")
        if not (ad.get("description") or "").strip():
            out.append("beschrijving")
        if not ad.get("photos"):
            out.append("foto")
    else:
        if len(ad.get("categoryIds") or []) != 2:
            out.append("categorie")
        elif ad.get("categoryGuess"):
            out.append("categorie controleren (voorstel: %s)" % (ad.get("category") or "onbekend"))
        if (ad.get("priceType") or "FIXED") == "FIXED" and not (ad.get("price") or "").strip():
            out.append("prijs")
    return out


def lookup(host, fn, *args, **kw):
    """Opzoekwerk voor het formulier in het portaal: leest iets op via de browser van het portaal, alleen als daar geen taak loopt."""
    if JOB["state"] in ("running", "waiting"):
        raise RuntimeError("Er loopt nu een taak in de browser van het portaal. Probeer het opnieuw als die klaar is.")
    with lookup_lock:
        page = Page(host, front=kw.get("front", False))
        try:
            return fn(page, *args)
        finally:
            page.close()


def num(value, what="categorie"):
    try:
        return int(value)
    except (TypeError, ValueError):
        raise RuntimeError("Ongeldige %s." % what)


def mp_origin(page):
    if not page.url().startswith(MP + "/"):
        page.goto(MP + "/")


def mp_categories(page, kw):
    """Categorieën die Marktplaats zelf voorstelt bij een titel of zoekwoord (dezelfde zoeker als 'Vind categorie' bij het plaatsen)."""
    mp_origin(page)
    res = page.eval("%s(%s)" % (V_FETCH, json.dumps("/plaats/api/v1/categories/suggestion?keywords=" + quote(kw))))
    if not isinstance(res, list):
        raise RuntimeError("Marktplaats gaf geen categorieën terug (code %s). Ben je ingelogd bij Marktplaats?" % (res or {}).get("__status"))
    return [{"l1": c["parentId"], "l2": c["id"], "bucket": str(c.get("bucketId") or ""), "title": "%s > %s" % (c.get("parentName") or "", c.get("name") or ""),
             "path": c.get("bucketName") or ""} for c in res[:10] if c.get("id") and c.get("parentId")]


def mp_attribute_defs(page, l1, l2, bucket):
    """De kenmerken die het plaatsformulier van Marktplaats in deze categorie kent, uit de gegevens van het formulier zelf."""
    l1, l2, bucket = num(l1), num(l2), str(bucket or "").strip()
    if ("mp", l2, bucket) not in CACHE:
        mp_origin(page)
        url = "/plaats/%d/%d" % (l1, l2) + ("?bucketId=%d" % num(bucket) if bucket else "")
        html = page.eval("fetch(%s,{credentials:'include'}).then(r=>r.ok?r.text():'').catch(()=>'')" % json.dumps(url)) or ""
        try:
            cfg = json.JSONDecoder().raw_decode(html[re.search(r"window\.__CONFIG__\s*=\s*", html).end():])[0]
            raw = cfg["reactData"]["attributeDetails"]["attributes"]
        except Exception:
            raise RuntimeError("Marktplaats gaf de kenmerken van deze categorie niet terug. Ben je ingelogd bij Marktplaats?")
        out = []
        for kind, typ in (("singleSelect", "SINGLE_SELECT"), ("multiSelect", "MULTI_SELECT"), ("text", "TEXT"), ("numeric", "NUMERIC"), ("boolean", "BOOLEAN")):
            for a in raw.get(kind) or []:
                if a.get("editable") is False or not a.get("key"):
                    continue
                out.append({"key": a["key"], "label": a.get("label") or a["key"], "type": typ, "required": bool(a.get("mandatory")),
                            "options": [{"value": o.get("key"), "label": o.get("value") or o.get("key")} for o in a.get("values") or []],
                            "max": a.get("maxLength") or 0, "unit": a.get("unit") or ""})
        out.sort(key=lambda a: not a["required"])
        CACHE[("mp", l2, bucket)] = out
    return CACHE[("mp", l2, bucket)]


# Zelfde verzoek als het uploadformulier van Vinted zelf doet om de velden van een categorie te tonen, vanuit de ingelogde pagina
# en met het kenmerk dat die pagina daarvoor meekrijgt. Het leest alleen op; er wordt niets op het account gewijzigd.
V_POST = r"""((u,b)=>{const m=document.documentElement.innerHTML.match(/CSRF_TOKEN\\?":\\?"([^"\\]+)/);
  return fetch(u,{method:'POST',credentials:'include',headers:{accept:'application/json','content-type':'application/json','x-csrf-token':m?m[1]:''},
    body:JSON.stringify(b)}).then(r=>r.ok?r.json():({__status:r.status})).catch(e=>({__status:0}))})"""


def vinted_read(page, fetch):
    """Leest iets op bij Vinted; bij een verlopen sessie van de pagina eerst opnieuw laden en het nog één keer proberen."""
    if not page.url().startswith(VINTED + "/"):
        page.goto(VINTED + "/")
    res = fetch()
    if isinstance(res, dict) and res.get("__status") in (401, 403):
        page.goto(VINTED + "/")
        res = fetch()
    if not isinstance(res, dict) or "__status" in res:
        raise RuntimeError("Vinted gaf geen antwoord (code %s). Ben je ingelogd bij Vinted? Klik op het tabblad Vinted op 'Browser openen / inloggen'."
                           % (res.get("__status") if isinstance(res, dict) else "?"))
    return res


def vinted_tree(page):
    if "v-tree" not in CACHE:
        flat = []

        def walk(nodes, ids, names):
            for n in nodes or []:
                i, t = ids + [n.get("id")], names + [n.get("title") or ""]
                if n.get("catalogs"):
                    walk(n["catalogs"], i, t)
                else:
                    flat.append({"id": n.get("id"), "ids": i, "title": t[-1], "path": " > ".join(t[:-1]), "full": " > ".join(t).lower()})

        walk(vinted_read(page, lambda: v_api(page, "/api/v2/item_upload/catalogs")).get("catalogs"), [], [])
        if not flat:
            raise RuntimeError("Vinted gaf de categorieën niet terug.")
        CACHE["v-tree"] = flat
    return CACHE["v-tree"]


def v_cat(c):
    return {"id": c["id"], "ids": c["ids"], "title": c["title"], "path": c["path"]}


def vinted_categories(page, kw):
    """Zoekt in de categorieboom van Vinted; alle zoekwoorden moeten in het pad voorkomen."""
    words = [w for w in re.split(r"[\s>]+", kw.lower()) if w]
    hits = [c for c in vinted_tree(page) if all(w in c["full"] for w in words)]
    hits.sort(key=lambda c: (not all(w in c["title"].lower() for w in words), len(c["ids"]), c["full"]))
    return [v_cat(c) for c in hits[:12]]


def vinted_suggest(page, text):
    """Vinted stelt zelf geen categorie voor bij een titel. Dit zoekt categorieën waarvan de naam woorden uit de titel of uit de
    categorie van de bron bevat; het blijft een voorstel waaruit je zelf kiest."""
    words = {w for w in re.findall(r"[a-z0-9à-ÿ]{4,}", (text or "").lower())} - SUGGEST_SKIP
    stems = {w[:-1] if w.endswith("s") and len(w) > 4 else w for w in words}
    tree = vinted_tree(page)
    rare = {w: 1.0 / max(1, sum(1 for c in tree if w in c["title"].lower())) for w in stems}  # een zeldzaam woord zegt meer dan een algemeen
    scored = []
    for c in tree:
        title = c["title"].lower()
        score = sum(rare[w] for w in stems if w in title)
        if score:
            scored.append((-score, len(c["ids"]), c["full"], c))
    scored.sort(key=lambda s: s[:3])
    return [v_cat(s[3]) for s in scored[:8]]


def vinted_attribute_defs(page, catalog_id):
    """De velden die Vinted in deze categorie vraagt (staat, maat, materiaal ...) met hun keuzes."""
    cid = num(catalog_id)
    if ("v", cid) not in CACHE:
        body = json.dumps({"attributes": [{"code": "category", "value": [cid]}]})
        d = vinted_read(page, lambda: page.eval("%s(%s,%s)" % (V_POST, json.dumps("/api/v2/item_upload/attributes"), body)))
        attrs, special = [], []
        for a in d.get("attributes") or []:
            c = a.get("configuration")
            if not c:
                special.append(a.get("code"))
                continue
            groups, opts = c.get("options") or [], []
            for g in groups:
                for o in g.get("options") or ([] if g.get("type") == "group" else [g]):
                    opts.append({"value": o.get("id"), "label": o.get("title") or "", "group": (g.get("title") or "") if len(groups) > 1 else ""})
            attrs.append({"key": a.get("code"), "label": c.get("title") or a.get("code"), "required": bool(c.get("required")),
                          "type": "MULTI_SELECT" if c.get("selection_type") == "multi" else "SINGLE_SELECT", "limit": c.get("selection_limit") or 0, "options": opts})
        if not attrs and not special:
            raise RuntimeError("Vinted gaf de velden van deze categorie niet terug.")
        CACHE[("v", cid)] = {"attributes": attrs, "brand": "brand" in special, "color": "color" in special}
    return CACHE[("v", cid)]


def vinted_brands(page, catalog_id, kw):
    path = "/api/v2/item_upload/brands?%skeyword=%s" % ("category_id=%d&" % num(catalog_id) if str(catalog_id or "").strip() else "", quote(kw))
    return [{"id": b.get("id"), "title": b.get("title") or ""} for b in (vinted_read(page, lambda: v_api(page, path)).get("brands") or [])[:12]]


def vinted_colors(page):
    if "v-colors" not in CACHE:
        cols = vinted_read(page, lambda: v_api(page, "/api/v2/item_upload/colors")).get("colors") or []
        CACHE["v-colors"] = [{"id": c.get("id"), "title": c.get("title") or "", "hex": c.get("hex") or ""} for c in cols]
    return CACHE["v-colors"]


def vinted_prefill(page, catalog_id, hints, text=""):
    """Velden voor Vinted die uit de bron volgen (staat, maat, merk en kleur), en welke velden Vinted in deze categorie verplicht stelt."""
    defs = vinted_attribute_defs(page, catalog_id)
    by_key = {d["key"]: d for d in defs["attributes"]}
    out = {"attributes": [], "required": [{"code": d["key"], "label": "staat" if d["key"] == "condition" else d["label"].lower()}
                                          for d in defs["attributes"] if d["required"]]}
    if "condition" in by_key and hints.get("condition"):
        ids = [o["value"] for o in by_key["condition"]["options"]]
        want = {"new": 6 if SEALED_RE.search(text or "") else 1, "as_new": 2, "used": 3, "worn": 4, "defect": 7 if 7 in ids else 4}.get(hints["condition"])
        if want in ids:
            out["attributes"].append({"code": "condition", "ids": [want]})
    if "size" in by_key and hints.get("size"):
        hit = next((o["value"] for o in by_key["size"]["options"] if (o["label"] or "").strip().lower() == hints["size"].strip().lower()), None)
        if hit:
            out["attributes"].append({"code": "size", "ids": [hit]})
    if defs["brand"] and hints.get("brand"):
        for name in dict.fromkeys([hints["brand"].strip(), re.sub(r"[^\w\s&'.+-]", "", hints["brand"]).strip()]):
            hit = next((b for b in (vinted_brands(page, catalog_id, name) if len(name) >= 2 else []) if (b["title"] or "").strip().lower() == name.lower()), None)
            if hit:
                out.update(brandId=hit["id"], brandTitle=hit["title"])
                break
    if defs["color"]:
        out["colorIds"] = [V_COLOR_ID[c] for c in hints.get("colors") or [] if c in V_COLOR_ID][:2]
    return out


def vinted_form_fields(page, catalog_id, hints, text="", title=""):
    """Alles wat het formulier in het portaal nodig heeft zodra een Vinted-categorie is gekozen."""
    defs = vinted_attribute_defs(page, catalog_id)
    out = dict(defs, colors=vinted_colors(page) if defs["color"] else [], prefill=vinted_prefill(page, catalog_id, hints or {}, text), brandSuggest=[])
    first = (re.findall(r"[^\W\d_]{3,}", title or "") or [""])[0]
    if defs["brand"] and first and not out["prefill"].get("brandId"):
        try:  # alleen een voorstel om uit te kiezen: het eerste woord van de titel is vaak het merk
            found = vinted_brands(page, catalog_id, first)
            out["brandSuggest"] = sorted(found, key=lambda b: (b["title"] or "").strip().lower() != first.lower())[:4]
        except Exception:
            pass
    return out


def form_lookup(path, q):
    """Opzoekwerk voor het formulier in het portaal: categorieën, merken en de velden van een categorie."""
    kw = (q.get("q") or "").strip()
    ad = get_ad(q.get("ad") or "") or {}
    hints = ad.get("hints") or {}
    title = (q.get("title") or ad.get("title") or "").strip()
    text = "%s\n%s" % (title, ad.get("description") or "")
    if path == "/api/tweakers/search":
        return {"results": tweakers_search(q.get("kind") or "", kw)}
    if path == "/api/marktplaats/search":
        return {"results": lookup("marktplaats.nl", mp_categories, kw) if len(kw) >= 2 else []}
    if path == "/api/marktplaats/attributes":
        defs = lookup("marktplaats.nl", mp_attribute_defs, q.get("l1"), q.get("l2"), q.get("bucket"))
        return {"attributes": defs, "prefill": mp_prefill(defs, hints)}
    if path == "/api/vinted/search":
        if q.get("kind") == "suggest":
            return {"results": lookup("vinted.nl", vinted_suggest, "%s %s" % (kw, (hints.get("category") or "").split(">")[-1]))}
        if len(kw) < 2:
            return {"results": []}
        if q.get("kind") == "brand":
            return {"results": lookup("vinted.nl", vinted_brands, q.get("catalog"), kw)}
        return {"results": lookup("vinted.nl", vinted_categories, kw)}
    if path == "/api/vinted/attributes":
        return lookup("vinted.nl", vinted_form_fields, q.get("catalog"), hints, text, title)
    raise RuntimeError("Niet gevonden")


def clip_title(title, limit):
    """Kort een titel in tot wat de site toelaat, bij voorkeur op een woordgrens."""
    title = re.sub(r"\s+", " ", title or "").strip()
    if len(title) <= limit:
        return title
    cut = title[:limit + 1]
    cut = cut[:cut.rfind(" ")] if cut.rfind(" ") > limit * 0.6 else title[:limit]
    return cut.rstrip(" -–,;:/|")


def vinted_size_label(page, ad):
    """De maat van een Vinted-artikel als tekst (het artikel zelf bewaart alleen het nummer van de keuze)."""
    v = ad.get("vinted") or {}
    ids = next((a.get("ids") or [] for a in v.get("attributes") or [] if a.get("code") == "size"), [])
    field = next((d for d in vinted_attribute_defs(page, v["catalogPath"][-1])["attributes"] if d["key"] == "size"), None) if ids else None
    return next((o["label"] for o in (field or {}).get("options", []) if o["value"] == ids[0]), "") if ids else ""


def enrich_copy(page, ad_id):
    """Vult een kopie aan met wat de doelsite zelf aanlevert: een categorievoorstel bij de titel (Marktplaats) en de kenmerken die
    uit de bron volgen. Het voorstel moet je nog bevestigen; een eerder door jou gekozen categorie niet."""
    ad = get_ad(ad_id)
    site, hints, text = site_of(ad), ad.get("hints") or {}, "%s\n%s" % (ad.get("title") or "", ad.get("description") or "")
    if site == "marktplaats":
        if len(ad.get("categoryIds") or []) != 2:
            found = mp_categories(page, ad["title"])
            if not found:
                return
            update_ad(ad_id, categoryIds=[found[0]["l1"], found[0]["l2"]], bucketId=found[0]["bucket"], category=found[0]["title"], categoryGuess=True)
            ad = get_ad(ad_id)
        update_ad(ad_id, attributes=mp_prefill(mp_attribute_defs(page, ad["categoryIds"][0], ad["categoryIds"][1], ad.get("bucketId")), hints))
    elif site == "vinted" and (ad.get("vinted") or {}).get("catalogPath"):
        v = dict(ad["vinted"])
        v.update(vinted_prefill(page, v["catalogPath"][-1], hints, text))
        update_ad(ad_id, vinted=v)


def copy_ad(ad_id, site):
    """Maakt van een advertentie een concept voor een andere site. Titel, tekst, prijs en foto's gaan mee; staat, merk, kleur en
    maat worden vertaald naar wat de andere site kent. Geeft (advertentie, bestond_al) terug."""
    src = get_ad(ad_id)
    if not src or site not in SITE_NAMES or site == site_of(src):
        raise RuntimeError("Kies een andere site om naar te kopiëren.")
    title = clip_title(src.get("title") or "", TITLE_MAX[site])
    twin = next((a for a in load_ads() if site_of(a) == site and norm_title(a.get("title")) == norm_title(title)), None)
    if twin:  # staat er al: geen tweede concept ernaast
        return twin, True
    hints = ad_hints(src)
    if hints["site"] == "vinted" and site == "marktplaats":
        try:
            hints["size"] = lookup("vinted.nl", vinted_size_label, src)
        except Exception:
            pass
    learned = (load_category_map().get("%s:%s>%s" % (hints["site"], hints["categoryKey"], site)) if hints["categoryKey"] else None) or {}
    body = {"site": site, "title": title, "description": src.get("description") or "", "mpUrl": "", "hints": hints, "categoryGuess": False,
            "price": src.get("price") if re.match(r"^\d+(,\d{1,2})?$", (src.get("price") or "").strip()) else "", "category": ""}
    kind = src.get("priceType") or ""  # het prijstype van de bron, vertaald naar wat de doelsite kent
    if site == "tweakers":
        tw = {"state": TW_STATE_FOR.get(hints["condition"], "")}
        if learned.get("categoryId"):
            tw.update(categoryId=learned["categoryId"], categoryTitle=learned.get("categoryTitle") or "")
        body.update(priceType=TW_PRICE_TYPE.get(kind, "notk") if hints["site"] == "marktplaats" and kind else "vraagprijs",
                    category=tw.get("categoryTitle") or "", tweakers=tw)
    elif site == "vinted":
        v = {"packageSizeId": 1, "attributes": [], "colorIds": [V_COLOR_ID[c] for c in hints["colors"] if c in V_COLOR_ID][:2]}
        if learned.get("catalogPath"):
            v["catalogPath"] = learned["catalogPath"]
        body.update(priceType="FIXED", category=learned.get("category") or "", vinted=v)
    else:
        body.update(priceType=MP_PRICE_TYPE.get(kind, "FIXED") if hints["site"] == "tweakers" else "FIXED", buyNow=True, attributes=[],
                    deliveryMethod="Ophalen of Verzenden", categoryIds=learned.get("categoryIds") or [],
                    bucketId=learned.get("bucketId") or "", category=learned.get("category") or "")
    ad = upsert_ad(body)
    folder = os.path.join(PHOTOS, ad["id"])
    os.makedirs(folder, exist_ok=True)
    names = []
    for fn in (src.get("photos") or [])[:PHOTO_MAX[site]]:
        try:
            shutil.copyfile(os.path.join(PHOTOS, src["id"], fn), os.path.join(folder, fn))
            names.append(fn)
        except OSError:
            pass
    update_ad(ad["id"], photos=names)
    note = "Gekopieerd van %s" % SITE_NAMES[hints["site"]]
    if title != re.sub(r"\s+", " ", src.get("title") or "").strip():
        note += "; titel ingekort tot %d tekens" % TITLE_MAX[site]
    if site != "tweakers":
        try:
            lookup({"marktplaats": "marktplaats.nl", "vinted": "vinted.nl"}[site], enrich_copy, ad["id"])
        except Exception:
            pass  # de browser van het portaal is bezet of niet ingelogd: het formulier vult dit later aan
    add_history(ad["id"], note)
    return get_ad(ad["id"]), False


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
            return self.send_json({"ads": [dict(a, missing=missing_for(a)) for a in load_ads()], "job": JOB, "chrome": chrome_running(), "vncPort": VNC_PORT,
                                   "vncPassword": VNC_PASSWORD, "auth": AUTH_REQUIRED, "settings": load_settings(), "version": VERSION})
        if path == "/api/log":
            return self.send_json({"log": read_log()})
        if re.match(r"^/api/(tweakers|marktplaats|vinted)/(search|attributes)$", path):
            try:
                return self.send_json(form_lookup(path, {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}))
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
                ad, existing = copy_ad(m.group(1), body.get("site"))
                return self.send_json({"ad": dict(ad, missing=missing_for(ad)), "existing": existing})
            if m and m.group(2) == "repost":
                ad = get_ad(m.group(1)) or {}
                if ad.get("site") == "tweakers":
                    start_job("%s op Tweakers: %s" % ("Herplaatsen" if ad.get("mpItemId") else "Plaatsen", ad.get("title", "")),
                              job_tweakers_repost, m.group(1), host="tweakers.net")
                elif ad.get("site") == "vinted":
                    start_job("%s op Vinted: %s" % ("Herplaatsen" if ad.get("mpItemId") else "Plaatsen", ad.get("title", "")),
                              job_vinted_repost, m.group(1), host="vinted.nl")
                else:
                    start_job("%s: %s" % ("Herplaatsen" if ad.get("mpItemId") else "Plaatsen", ad.get("title", "")), job_repost, m.group(1))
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
