#!/usr/bin/env python3
"""Marktplaats-portaal: beheer je advertenties lokaal en herplaats ze halfautomatisch.

Geen extra installaties nodig: alleen Python 3 en Google Chrome.
Het portaal stuurt een apart Chrome-venster aan (eigen profiel in data/chrome-profile)
waarin je zelf inlogt. Wachtwoorden worden nergens door het portaal opgeslagen of ingevuld.
"""
import base64, hashlib, hmac, json, os, re, shutil, socket, struct, subprocess, sys, threading, time, uuid
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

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
VERSION = "1.6.1"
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
                  "categoryIds", "bucketId", "attributes", "deliveryMethod", "buyNow", "site", "vinted"):
            if k in body:
                ad[k] = (body[k] or "").strip() if isinstance(body[k], str) else body[k]
        if ad.get("site") == "vinted":
            m = re.search(r"/items/(\d+)", ad.get("mpUrl") or "")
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
    mine = [a for a in load_ads() if a.get("site") != "vinted"]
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
            m = re.match(r"^/api/ads/([a-f0-9]{12})/(repost|delete)$", path)
            if path == "/api/ads":
                if not (body.get("title") or "").strip():
                    raise RuntimeError("Titel is verplicht.")
                return self.send_json({"ad": upsert_ad(body)})
            if m and m.group(2) == "delete":
                delete_ad(m.group(1))
                return self.send_json({"ok": True})
            if m and m.group(2) == "repost":
                ad = get_ad(m.group(1)) or {}
                if ad.get("site") == "vinted":
                    start_job("Herplaatsen op Vinted: %s" % ad.get("title", ""), job_vinted_repost, m.group(1), host="vinted.nl")
                else:
                    start_job("Herplaatsen: %s" % ad.get("title", ""), job_repost, m.group(1))
            elif path == "/api/vinted/import-all":
                start_job("Vinted-artikelen importeren", job_vinted_import_all, host="vinted.nl")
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
