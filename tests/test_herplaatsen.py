#!/usr/bin/env python3
"""Nagebootste test van het herplaatsen: een nep-browser speelt Marktplaats, Vinted en Tweakers na.

Er wordt geen echte browser en geen echte site gebruikt; de klok is nep, dus de test duurt een paar seconden.
Draaien:  python3 tests/test_herplaatsen.py
"""
import json
import os
import re
import sys
import tempfile
import time as real_time
import unittest
from datetime import datetime, timedelta

TMP = tempfile.mkdtemp(prefix="portaal-test-")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import portaal as p  # noqa: E402

# Alles wat het portaal bewaart naar een tijdelijke map, zodat echte gegevens onaangeroerd blijven.
p.DATA = TMP
p.PHOTOS = os.path.join(TMP, "photos")
p.ADS_FILE = os.path.join(TMP, "ads.json")
p.SETTINGS_FILE = os.path.join(TMP, "settings.json")
p.LOG_FILE = os.path.join(TMP, "log.jsonl")


class FakeTime:
    """Klok die vooruit springt bij sleep(), met een haak om 'de gebruiker' iets te laten doen."""

    def __init__(self):
        self.t = 1_000_000.0
        self.hooks = []  # (tijdstip, functie)

    def time(self):
        return self.t

    def sleep(self, s):
        self.t += s
        for when, fn in list(self.hooks):
            if self.t >= when:
                self.hooks.remove((when, fn))
                fn()

    def after(self, seconds, fn):
        self.hooks.append((self.t + seconds, fn))

    def strftime(self, *a):
        return real_time.strftime(*a)


FORM = p.MP + "/plaats/1826/3041?bucketId=199"


class FakeMarktplaats:
    """Speelt 'Mijn advertenties' en het plaatsformulier na."""

    def __init__(self, ads, dialog="reason", delete_works=True, place_works=True, dialog_opens_on=1):
        self.ads = list(ads)
        self.dialog_kind = dialog          # welk venster de verwijderknop opent
        self.delete_works = delete_works
        self.place_works = place_works
        self.dialog_opens_on = dialog_opens_on  # bij de hoeveelste klik op verwijderen het venster opent
        self.open_dialog = ""
        self.delete_clicks = 0
        self.reason_clicks = 0
        self.submit_clicks = 0
        self.location = p.SELL_PAGE
        self.next_id = 2500000001
        self.title = ""

    # --- wat het portaal van een pagina gebruikt
    def url(self):
        return self.location

    def goto(self, url):
        self.location = url
        self.open_dialog = ""

    def close(self):
        pass

    def try_eval(self, js, default=None):
        try:
            return self.eval(js)
        except Exception:
            return default

    def place(self):
        new_id = "m%d" % self.next_id
        self.next_id += 1
        self.ads.insert(0, (new_id, self.title))
        self.location = p.MP + "/plaats/bevestiging"
        return new_id

    def eval(self, js):
        if js == p.ACCOUNT_ADS_JS:
            return [[i, t] for i, t in self.ads]
        m = re.match(r'^!!document\.getElementById\("ad-listing-row-(\w+)"\)$', js)
        if m:
            return self.location == p.SELL_PAGE and any(i == m.group(1) for i, _ in self.ads)
        if js.startswith(p.SELECT_AND_DELETE_JS.split("%s")[0][:60]):
            self.delete_clicks += 1
            if self.delete_clicks >= self.dialog_opens_on:
                self.open_dialog = self.dialog_kind
            self.target = json.loads(js[js.rindex("})(") + 3:-1])
            return True
        if js == p.DELETE_DIALOG_JS % "true":
            kind = self.open_dialog
            if kind == "reason":
                self.reason_clicks += 1
                self.open_dialog = ""
                if self.delete_works:
                    self.ads = [(i, t) for i, t in self.ads if i != self.target]
            return kind
        if js == p.DELETE_DIALOG_JS % "false":
            return self.open_dialog
        if "place-listing-submit-button" in js and "b.click()" in js:
            self.submit_clicks += 1
            if self.place_works:
                self.place()
            return True
        if "place-listing-submit-button" in js:
            return self.location.startswith(p.MP + "/plaats/1826")
        if js == p.FORM_ERRORS_JS:
            return ["veld Prijs"]
        if js == p.DIAGNOSE:
            return {"url": self.location}
        if js.startswith("new Promise"):
            return True
        raise AssertionError("Onverwacht script in de test: %s" % js[:80])


class MarktplaatsTest(unittest.TestCase):
    def setUp(self):
        self.clock = FakeTime()
        p.time = self.clock
        p.save_ads([])
        p.save_settings({"autoPlace": True})
        p.JOB.update(state="running", title="test", steps=[], skip=False, cancel=False, canSkip=False)
        p.ensure_login = lambda page: page.goto(p.SELL_PAGE)
        p.open_form = lambda page, ad: page.goto(FORM)
        self.verified = True
        p.fill_form = lambda page, ad: ([], [], self.verified)

    def ad(self, title="Fiets", item_id="m2400000001", **extra):
        ad = p.upsert_ad({"title": title, "mpUrl": (p.MP + "/seller/view/" + item_id) if item_id else ""})
        if extra:
            p.update_ad(ad["id"], **extra)
        return ad["id"]

    def run_job(self, site, ad_id):
        site.title = p.get_ad(ad_id)["title"]
        p.job_repost(site, ad_id)

    def msgs(self):
        return " | ".join(s["msg"] for s in p.JOB["steps"])

    def test_gewoon_herplaatsen_zonder_tussenkomst(self):
        ad_id = self.ad()
        site = FakeMarktplaats([("m2400000001", "Fiets"), ("m2400000002", "Bank")])
        self.run_job(site, ad_id)
        self.assertEqual(site.ads, [("m2500000001", "Fiets"), ("m2400000002", "Bank")])
        self.assertEqual(p.get_ad(ad_id)["mpItemId"], "m2500000001")
        self.assertEqual((site.reason_clicks, site.submit_clicks), (1, 1))
        self.assertNotIn("action", [s["kind"] for s in p.JOB["steps"]])  # nergens op de gebruiker gewacht
        self.assertIn("Geplaatst als m2500000001", self.msgs())

    def test_elders_opnieuw_geplaatst_wordt_op_titel_teruggevonden(self):
        ad_id = self.ad(item_id="m2400000001")
        site = FakeMarktplaats([("m2400000099", "Fiets"), ("m2400000002", "Bank")])
        self.run_job(site, ad_id)
        self.assertEqual(site.ads, [("m2500000001", "Fiets"), ("m2400000002", "Bank")])  # geen dubbele advertentie
        self.assertIn("staat nu onder nummer m2400000099", self.msgs())

    def test_oude_advertentie_bestaat_niet_meer(self):
        ad_id = self.ad()
        site = FakeMarktplaats([("m2400000002", "Bank")])
        self.run_job(site, ad_id)
        self.assertEqual(site.delete_clicks, 0)
        self.assertEqual(p.get_ad(ad_id)["mpItemId"], "m2500000001")

    def test_nieuwe_advertentie_zonder_oude(self):
        ad_id = self.ad(item_id="")
        site = FakeMarktplaats([("m2400000002", "Fiets")])  # zelfde titel van een andere advertentie blijft staan
        self.run_job(site, ad_id)
        self.assertEqual(len(site.ads), 2)
        self.assertEqual(site.delete_clicks, 0)

    def test_verwijdervenster_opent_pas_bij_tweede_poging(self):
        ad_id = self.ad()
        site = FakeMarktplaats([("m2400000001", "Fiets")], dialog_opens_on=2)
        self.run_job(site, ad_id)
        self.assertEqual(site.ads, [("m2500000001", "Fiets")])
        self.assertIn("tweede poging", self.msgs())

    def test_verwijderen_lukt_niet_dan_wordt_er_niets_geplaatst(self):
        ad_id = self.ad()
        site = FakeMarktplaats([("m2400000001", "Fiets")], delete_works=False)
        with self.assertRaises(RuntimeError):
            self.run_job(site, ad_id)
        self.assertEqual(site.submit_clicks, 0)
        self.assertEqual(site.ads, [("m2400000001", "Fiets")])

    def test_via_marktplaats_betaald_wacht_op_de_gebruiker(self):
        ad_id = self.ad()
        site = FakeMarktplaats([("m2400000001", "Fiets")], dialog="sold")
        with self.assertRaises(RuntimeError):
            self.run_job(site, ad_id)
        self.assertEqual((site.reason_clicks, site.submit_clicks), (0, 0))
        self.assertIn("via Marktplaats is betaald", self.msgs())

    def test_overslaan_van_verwijderen_plaatst_wel(self):
        ad_id = self.ad()
        site = FakeMarktplaats([("m2400000001", "Fiets")], dialog="sold")
        self.clock.after(60, lambda: p.JOB.update(skip=True))
        self.run_job(site, ad_id)
        self.assertEqual(len(site.ads), 2)
        self.assertIn("overgeslagen", self.msgs())

    def test_plaatsen_mislukt_gebruiker_maakt_het_af(self):
        ad_id = self.ad()
        site = FakeMarktplaats([("m2400000001", "Fiets")], place_works=False)
        self.clock.after(300, site.place)  # de gebruiker plaatst zelf, 5 minuten later
        self.run_job(site, ad_id)
        self.assertEqual(p.get_ad(ad_id)["mpItemId"], "m2500000001")
        self.assertIn("heeft de advertentie niet geplaatst en meldt: veld Prijs", self.msgs())

    def test_formulier_klopt_niet_dan_niet_automatisch_plaatsen(self):
        ad_id = self.ad()
        self.verified = False
        site = FakeMarktplaats([("m2400000001", "Fiets")])
        self.clock.after(200, lambda: p.JOB.update(skip=True))
        self.run_job(site, ad_id)
        self.assertEqual(site.submit_clicks, 0)
        self.assertEqual(site.ads, [])
        self.assertEqual(p.get_ad(ad_id)["mpItemId"], "")  # oude is weg en er is niets geplaatst: het portaal toont 'Concept'

    def test_daarna_opnieuw_plaatsen_maakt_geen_dubbele(self):
        ad_id = self.ad()
        self.verified = False
        site = FakeMarktplaats([("m2400000001", "Fiets")])
        self.clock.after(200, lambda: p.JOB.update(skip=True))
        self.run_job(site, ad_id)          # oude verwijderd, plaatsen overgeslagen
        site.place()                        # de gebruiker plaatst hem later toch zelf
        self.verified = True
        p.JOB.update(steps=[], skip=False)
        self.run_job(site, ad_id)          # opnieuw herplaatsen: vindt die advertentie op titel en vervangt hem
        self.assertEqual(site.ads, [("m2500000002", "Fiets")])
        self.assertEqual(p.get_ad(ad_id)["mpItemId"], "m2500000002")

    def test_automatisch_plaatsen_uit(self):
        ad_id = self.ad()
        p.save_settings({"autoPlace": False})
        site = FakeMarktplaats([("m2400000001", "Fiets")])
        self.clock.after(120, site.place)
        self.run_job(site, ad_id)
        self.assertEqual(site.submit_clicks, 0)
        self.assertEqual(p.get_ad(ad_id)["mpItemId"], "m2500000001")

    def test_annuleren_tijdens_aftellen_verwijdert_niets(self):
        ad_id = self.ad()
        site = FakeMarktplaats([("m2400000001", "Fiets")])
        self.clock.after(2, lambda: p.JOB.update(cancel=True))
        with self.assertRaises(p.Stop):
            self.run_job(site, ad_id)
        self.assertEqual((site.delete_clicks, site.submit_clicks), (0, 0))

    def test_twee_advertenties_met_dezelfde_titel_stopt(self):
        ad_id = self.ad(item_id="m2400000001")
        site = FakeMarktplaats([("m2400000098", "Fiets"), ("m2400000099", "Fiets")])
        with self.assertRaises(RuntimeError):
            self.run_job(site, ad_id)
        self.assertEqual((site.delete_clicks, site.submit_clicks), (0, 0))


class FakeVinted:
    """Speelt de artikelpagina, het uploadformulier en de leesaanvragen van Vinted na."""

    def __init__(self, items, delete_works=True, upload_works=True):
        self.items = [dict(i) for i in items]
        self.delete_works = delete_works
        self.upload_works = upload_works
        self.location = p.VINTED + "/"
        self.modal = False
        self.clicks = []
        self.next_id = 9000000001
        self.title = ""

    def url(self):
        return self.location

    def goto(self, url):
        self.location = url
        self.modal = False

    def close(self):
        pass

    def try_eval(self, js, default=None):
        try:
            return self.eval(js)
        except Exception:
            return default

    def upload(self):
        self.items.insert(0, {"id": self.next_id, "title": self.title})
        self.next_id += 1
        self.location = p.VINTED + "/member/42"

    def eval(self, js):
        if js.startswith(p.V_FETCH):
            path = json.loads(js[len(p.V_FETCH) + 1:-1])
            if path == "/api/v2/users/current":
                return {"user": {"id": 42}}
            if path.startswith("/api/v2/wardrobe/42/items"):
                return {"items": [dict(i) for i in self.items]}
            m = re.match(r"^/api/v2/item_upload/items/(\d+)$", path)
            if m:
                return {"item": {}} if any(str(i["id"]) == m.group(1) for i in self.items) else {"__status": 404}
        if 'item-delete-confirmation-button' in js:
            if not self.modal:
                return False
            self.clicks.append("confirm")
            self.modal = False
            if self.delete_works:
                current = self.location.rsplit("/", 1)[1]
                self.items = [i for i in self.items if str(i["id"]) != current]
            return True
        if 'item-delete-button' in js:
            self.clicks.append("delete")
            self.modal = True
            return True
        if 'upload-form-save-button' in js:
            self.clicks.append("upload")
            if self.upload_works:
                self.upload()
            return True
        if js == p.FORM_ERRORS_JS:
            return []
        if js == p.DIAGNOSE:
            return {"url": self.location}
        raise AssertionError("Onverwacht script in de test: %s" % js[:80])


class VintedTest(unittest.TestCase):
    def setUp(self):
        self.clock = FakeTime()
        p.time = self.clock
        p.save_ads([])
        p.save_settings({"autoPlace": True})
        p.JOB.update(state="running", title="test", steps=[], skip=False, cancel=False, canSkip=False)
        p.vinted_fill = lambda page, ad: (page.goto(p.VINTED + "/items/new"), ([], [], True))[1]

    def ad(self, title="Jas", item_id="8000000001"):
        return p.upsert_ad({"site": "vinted", "title": title, "mpUrl": "%s/items/%s" % (p.VINTED, item_id)})["id"]

    def run_job(self, site, ad_id):
        site.title = p.get_ad(ad_id)["title"]
        p.job_vinted_repost(site, ad_id)

    def msgs(self):
        return " | ".join(s["msg"] for s in p.JOB["steps"])

    def test_gewoon_herplaatsen_zonder_tussenkomst(self):
        ad_id = self.ad()
        site = FakeVinted([{"id": 8000000001, "title": "Jas"}, {"id": 8000000002, "title": "Broek"}])
        self.run_job(site, ad_id)
        self.assertEqual([i["id"] for i in site.items], [9000000001, 8000000002])
        self.assertEqual(site.clicks, ["delete", "confirm", "upload"])
        self.assertEqual(p.get_ad(ad_id)["mpItemId"], "9000000001")
        self.assertNotIn("action", [s["kind"] for s in p.JOB["steps"]])

    def test_verkocht_artikel_blijft_staan(self):
        ad_id = self.ad()
        site = FakeVinted([{"id": 8000000001, "title": "Jas", "is_closed": True}])
        self.run_job(site, ad_id)
        self.assertEqual(site.clicks, ["upload"])
        self.assertEqual(len(site.items), 2)

    def test_verwijderen_lukt_niet_dan_wordt_er_niets_geplaatst(self):
        ad_id = self.ad()
        site = FakeVinted([{"id": 8000000001, "title": "Jas"}], delete_works=False)
        with self.assertRaises(RuntimeError):
            self.run_job(site, ad_id)
        self.assertNotIn("upload", site.clicks)

    def test_uploaden_mislukt_gebruiker_maakt_het_af(self):
        ad_id = self.ad()
        site = FakeVinted([{"id": 8000000001, "title": "Jas"}], upload_works=False)
        self.clock.after(400, site.upload)
        self.run_job(site, ad_id)
        self.assertEqual(p.get_ad(ad_id)["mpItemId"], "9000000001")
        self.assertIn("heeft het artikel niet geplaatst", self.msgs())

    def test_elders_opnieuw_geplaatst_wordt_op_titel_teruggevonden(self):
        ad_id = self.ad(item_id="8000000001")
        site = FakeVinted([{"id": 8000000077, "title": "Jas"}])
        self.run_job(site, ad_id)
        self.assertEqual([i["id"] for i in site.items], [9000000001])


class FakeTweakers:
    """Speelt Advertentiebeheer, het afmeldvenster en het plaatsformulier van Tweakers na."""

    def __init__(self, ads, remove_button="Verwijderen", remove_works=True, place_works=True, activation=False, inactive=()):
        self.ads = [dict(a, buttons=a.get("buttons", [{"text": remove_button, "status": "verwijderd"}] if remove_button else []),
                         url="%s/aanbod/%s/x.html" % (p.TWEAKERS, a["id"]), status=a.get("status", ""), date=a.get("date", "")) for a in ads]
        self.inactive = [dict(a, buttons=[], status=a.get("status", "vervallen"), url="%s/aanbod/%s/x.html" % (p.TWEAKERS, a["id"])) for a in inactive]
        self.remove_works = remove_works
        self.place_works = place_works
        self.activation = activation      # Tweakers vraagt na het opslaan een activatiecode uit de e-mail
        self.pending = None
        self.popup = None
        self.clicks = []
        self.location = p.TWEAKERS + "/aanbod/"
        self.next_id = 5000001
        self.title = ""

    def url(self):
        return self.location

    def goto(self, url):
        self.location = url
        self.popup = None

    def close(self):
        pass

    def try_eval(self, js, default=None):
        try:
            return self.eval(js)
        except Exception:
            return default

    def place(self):
        """De advertentie staat (na activeren) bij de actieve advertenties."""
        self.ads.insert(0, {"id": str(self.next_id), "title": self.title, "url": "%s/aanbod/%d/x.html" % (p.TWEAKERS, self.next_id),
                            "date": "zojuist", "status": "", "buttons": []})
        self.next_id += 1
        self.pending = None
        self.location = p.TWEAKERS + "/aanbod/%s/x.html" % self.ads[0]["id"]

    def remove(self, item_id):
        self.ads = [a for a in self.ads if a["id"] != item_id]

    def row(self, js):
        m = re.search(r'/aanbod/(\d+)/"\]', js)
        return next((a for a in self.ads if m and a["id"] == m.group(1)), None)

    def eval(self, js):
        if js == p.TW_ME_JS:
            return {"on": True, "uid": "346"}
        if js.startswith("(async function(path,maxPages)"):
            return [dict(a) for a in (self.inactive if "/inactief/" in js else self.ads)]
        if "popup__footer .confirm" in js:
            if js.endswith(".click()"):
                self.clicks.append("confirm")
                if self.remove_works:
                    self.remove(self.popup)
                self.popup = None
                return None
            return self.popup is not None
        if "popup__title" in js:
            return "Advertentie verwijderen"
        if 'managerButtons a[data-popup="twk-va-ad-status-popup"]' in js:
            row = self.row(js)
            btn = next((b for b in (row or {}).get("buttons", []) if re.search("verwijder|intrek", b["text"], re.I)), None)
            if js.endswith('("has")'):
                return btn is not None
            if js.endswith('("label")'):
                return btn["text"]
            if js.endswith('("click")'):
                self.clicks.append("remove")
                self.popup = row["id"]
                return True
        if "advertisement_form_submit_submit" in js and "b.click()" in js:
            self.clicks.append("submit")
            if not self.place_works:
                return True
            if self.activation:
                self.pending = self.title
                self.location = p.TWEAKERS + "/aanbod/activeren/"
            else:
                self.place()
            return True
        if js == p.TW_AFTER_JS:
            return {"form": "/nieuw/" in self.location, "activation": self.pending is not None,
                    "errors": ["Prijs is verplicht"] if "/nieuw/" in self.location else []}
        if js == p.DIAGNOSE:
            return {"url": self.location}
        raise AssertionError("Onverwacht script in de test: %s" % js[:80])


class TweakersTest(unittest.TestCase):
    def setUp(self):
        self.clock = FakeTime()
        p.time = self.clock
        p.save_ads([])
        p.save_settings({"autoPlace": True})
        p.JOB.update(state="running", title="test", steps=[], skip=False, cancel=False, canSkip=False)
        self.verified = True
        p.tweakers_fill = lambda page, ad: (page.goto(p.TW_NEW), ([], [], self.verified, page.activation))[1]

    def ad(self, title="Apple Watch Ultra 2", item_id="4000001", days_ago=10, **tw):
        ad = p.upsert_ad({"site": "tweakers", "title": title, "description": "Tekst", "price": "450,00", "priceType": "vraagprijs",
                          "mpUrl": ("%s/aanbod/%s/x.html" % (p.TWEAKERS, item_id)) if item_id else "",
                          "tweakers": dict({"categoryId": 930, "categoryTitle": "Smartwatches", "state": "goede staat"}, **tw)})
        if days_ago is not None:
            p.update_ad(ad["id"], lastPosted=(datetime.now() - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%S"))
        return ad["id"]

    def run_job(self, site, ad_id):
        site.title = p.get_ad(ad_id)["title"]
        p.job_tweakers_repost(site, ad_id)

    def msgs(self):
        return " | ".join(s["msg"] for s in p.JOB["steps"])

    def test_eerste_keer_plaatsen_zonder_tussenkomst(self):
        ad_id = self.ad(item_id="", days_ago=None)
        site = FakeTweakers([{"id": "4000009", "title": "Iets anders"}])
        self.run_job(site, ad_id)
        self.assertEqual(site.clicks, ["submit"])
        self.assertEqual(p.get_ad(ad_id)["mpItemId"], "5000001")
        self.assertNotIn("action", [s["kind"] for s in p.JOB["steps"]])

    def test_herplaatsen_na_een_week(self):
        ad_id = self.ad()
        site = FakeTweakers([{"id": "4000001", "title": "Apple Watch Ultra 2"}, {"id": "4000002", "title": "Kabel"}])
        self.run_job(site, ad_id)
        self.assertEqual(site.clicks, ["remove", "confirm", "submit"])
        self.assertEqual([a["id"] for a in site.ads], ["5000001", "4000002"])
        self.assertEqual(p.get_ad(ad_id)["mpItemId"], "5000001")
        self.assertNotIn("action", [s["kind"] for s in p.JOB["steps"]])

    def test_binnen_een_week_wordt_geweigerd(self):
        ad_id = self.ad(days_ago=2)
        site = FakeTweakers([{"id": "4000001", "title": "Apple Watch Ultra 2"}])
        with self.assertRaises(RuntimeError) as err:
            self.run_job(site, ad_id)
        self.assertIn("binnen een week", str(err.exception))
        self.assertEqual(site.clicks, [])
        self.assertEqual(len(site.ads), 1)

    def test_datum_uit_de_lijst_telt_ook(self):
        ad_id = self.ad(days_ago=None)  # geïmporteerd: het portaal kent alleen de datum uit de lijst van Tweakers
        site = FakeTweakers([{"id": "4000001", "title": "Apple Watch Ultra 2", "date": "2 uur geleden"}])
        with self.assertRaises(RuntimeError):
            self.run_job(site, ad_id)
        self.assertEqual(site.clicks, [])

    def test_onbekende_datum_wordt_geweigerd(self):
        ad_id = self.ad(days_ago=None)
        site = FakeTweakers([{"id": "4000001", "title": "Apple Watch Ultra 2", "date": "onleesbaar"}])
        with self.assertRaises(RuntimeError) as err:
            self.run_job(site, ad_id)
        self.assertIn("kan niet zien wanneer", str(err.exception))
        self.assertEqual(site.clicks, [])

    def test_oude_advertentie_is_al_verlopen(self):
        ad_id = self.ad(days_ago=40)
        long_ago = (datetime.now() - timedelta(days=40)).strftime("%d-%m-%Y")
        site = FakeTweakers([{"id": "4000002", "title": "Kabel"}], inactive=[{"id": "4000001", "title": "Apple Watch Ultra 2", "date": long_ago}])
        self.run_job(site, ad_id)
        self.assertEqual(site.clicks, ["submit"])
        self.assertEqual(p.get_ad(ad_id)["mpItemId"], "5000001")

    def test_activatiecode_wacht_op_de_gebruiker(self):
        ad_id = self.ad(item_id="", days_ago=None)
        site = FakeTweakers([], activation=True)
        self.clock.after(600, site.place)  # tien minuten later vult de gebruiker de code uit de e-mail in
        self.run_job(site, ad_id)
        self.assertIn("activatiecode", self.msgs())
        self.assertEqual(p.get_ad(ad_id)["mpItemId"], "5000001")

    def test_verwijderknop_onbekend_gebruiker_haalt_zelf_weg(self):
        ad_id = self.ad()
        site = FakeTweakers([{"id": "4000001", "title": "Apple Watch Ultra 2"}], remove_button="")
        self.clock.after(120, lambda: site.remove("4000001"))
        self.run_job(site, ad_id)
        self.assertEqual(site.clicks, ["submit"])
        self.assertIn("kon de oude advertentie niet zelf weghalen", self.msgs())
        self.assertEqual([a["id"] for a in site.ads], ["5000001"])

    def test_nooit_op_verkocht_klikken(self):
        ad_id = self.ad()
        site = FakeTweakers([{"id": "4000001", "title": "Apple Watch Ultra 2", "buttons": [{"text": "Verkocht", "status": "verkocht"}]}])
        self.clock.after(60, lambda: p.JOB.update(skip=True))
        self.run_job(site, ad_id)
        self.assertEqual(site.clicks, [])
        self.assertEqual(len(site.ads), 1)
        self.assertIn("Er is niets geplaatst", self.msgs())

    def test_verwijderen_lukt_niet_dan_wordt_er_niets_geplaatst(self):
        ad_id = self.ad()
        site = FakeTweakers([{"id": "4000001", "title": "Apple Watch Ultra 2"}], remove_works=False)
        with self.assertRaises(RuntimeError):
            self.run_job(site, ad_id)
        self.assertNotIn("submit", site.clicks)

    def test_onvolledig_concept_wordt_geweigerd(self):
        ad_id = self.ad(item_id="", days_ago=None, state="")
        site = FakeTweakers([])
        with self.assertRaises(RuntimeError) as err:
            self.run_job(site, ad_id)
        self.assertIn("staat", str(err.exception))
        self.assertEqual(site.clicks, [])

    def test_formulier_klopt_niet_dan_niet_automatisch_plaatsen(self):
        ad_id = self.ad(item_id="", days_ago=None)
        self.verified = False
        site = FakeTweakers([])
        self.clock.after(300, site.place)  # de gebruiker controleert en slaat zelf op
        self.run_job(site, ad_id)
        self.assertEqual(site.clicks, [])
        self.assertEqual(p.get_ad(ad_id)["mpItemId"], "5000001")

    def test_plaatsen_mislukt_gebruiker_maakt_het_af(self):
        ad_id = self.ad(item_id="", days_ago=None)
        site = FakeTweakers([], place_works=False)
        self.clock.after(300, site.place)
        self.run_job(site, ad_id)
        self.assertIn("niet geplaatst en meldt: Prijs is verplicht", self.msgs())
        self.assertEqual(p.get_ad(ad_id)["mpItemId"], "5000001")

    def test_elders_opnieuw_geplaatst_telt_voor_de_weekregel(self):
        ad_id = self.ad(item_id="4000001", days_ago=30)
        site = FakeTweakers([{"id": "4000077", "title": "Apple Watch Ultra 2", "date": "gisteren"}])
        with self.assertRaises(RuntimeError):
            self.run_job(site, ad_id)
        self.assertEqual(site.clicks, [])
        self.assertEqual(p.get_ad(ad_id)["mpItemId"], "4000077")

    def test_daarna_opnieuw_klikken_maakt_geen_dubbele(self):
        ad_id = self.ad(item_id="", days_ago=None)
        site = FakeTweakers([])
        self.run_job(site, ad_id)
        p.JOB.update(steps=[])
        with self.assertRaises(RuntimeError):
            self.run_job(site, ad_id)
        self.assertEqual(len(site.ads), 1)

    def test_concept_met_titel_van_een_actieve_advertentie_wordt_alleen_gekoppeld(self):
        ad_id = self.ad(item_id="", days_ago=None)
        site = FakeTweakers([{"id": "4000055", "title": "Apple Watch Ultra 2", "date": "gisteren"}])
        self.run_job(site, ad_id)
        self.assertEqual(site.clicks, [])                      # een concept haalt niets weg en plaatst geen tweede
        self.assertEqual(len(site.ads), 1)
        self.assertEqual(p.get_ad(ad_id)["mpItemId"], "4000055")
        self.assertIn("nu gekoppeld", self.msgs())

    def test_pas_geplaatst_en_weer_weggehaald_telt_voor_de_weekregel(self):
        ad_id = self.ad(item_id="", days_ago=None)
        site = FakeTweakers([], inactive=[{"id": "4000066", "title": "Apple Watch Ultra 2", "date": "gisteren"}])
        with self.assertRaises(RuntimeError) as err:
            self.run_job(site, ad_id)
        self.assertIn("eerdere advertentie met deze titel", str(err.exception))
        self.assertEqual(site.clicks, [])

    def test_ingestuurd_maar_niet_geactiveerd_wordt_niet_nog_eens_ingestuurd(self):
        ad_id = self.ad(item_id="", days_ago=None)
        site = FakeTweakers([], activation=True)
        self.run_job(site, ad_id)                              # wacht een half uur (nepklok) en stopt dan
        self.assertIn("staat nog niet bij je actieve advertenties", self.msgs())
        self.assertEqual(p.get_ad(ad_id)["mpItemId"], "")
        p.JOB.update(steps=[])
        with self.assertRaises(RuntimeError) as err:
            self.run_job(site, ad_id)
        self.assertIn("ingestuurd", str(err.exception))
        self.assertEqual(site.clicks, ["submit"])

    def test_na_later_activeren_koppelt_een_tweede_klik_zonder_te_plaatsen(self):
        ad_id = self.ad(item_id="", days_ago=None)
        site = FakeTweakers([], activation=True)
        self.run_job(site, ad_id)
        site.place()                                           # de gebruiker activeert pas nadat het portaal is gestopt met wachten
        p.JOB.update(steps=[])
        self.run_job(site, ad_id)
        self.assertEqual(site.clicks, ["submit"])
        self.assertEqual(p.get_ad(ad_id)["mpItemId"], "5000001")
        self.assertIn("nu gekoppeld", self.msgs())

    def test_datums_en_kenmerken(self):
        today = datetime(2026, 12, 11, 10, 30)
        self.assertEqual(p.tw_parse_date("3 dec", today), (datetime(2026, 12, 3), False))
        self.assertEqual(p.tw_parse_date("28 dec", today), (datetime(2025, 12, 28), False))
        self.assertEqual(p.tw_parse_date("zondag", today), (datetime(2026, 12, 6), False))
        self.assertEqual(p.tw_parse_date("8 minuten geleden", today), (today, True))
        self.assertEqual(p.tw_parse_date("onzin", today), (None, False))
        self.assertEqual(p.tw_allowed_from(datetime(2026, 12, 3), False), datetime(2026, 12, 11))
        ptype, price, tw = p.tw_from_specs({"vraagprijs": "€ 1.500,-", "staat": "Zichtbaar gebruikt", "leeftijd": "36 maanden", "garantie": "Nee",
                                            "verzendkosten": "Exclusief", "verzending": "ophalen, (pakket)post nationaal en koerier",
                                            "betaling": "contant en betaalverzoek"})
        self.assertEqual((ptype, price, tw["state"], tw["age"], tw["deliveryMethods"], tw["paymentOptions"]),
                         ("vraagprijs", "1500,00", "gebruikssporen", 36, ["2", "3", "5"], ["1", "9"]))
        self.assertEqual(p.tw_from_specs({"vraagprijs": "N.o.t.k."})[0], "notk")
        self.assertTrue(p.tw_waiting({"status": "", "buttons": [{"text": "Activeren"}]}))
        self.assertFalse(p.tw_waiting({"status": "vervallen", "buttons": [{"text": "Heractiveren"}]}))
        self.assertFalse(p.tw_waiting({"status": "inactief", "buttons": []}))


if __name__ == "__main__":
    unittest.main(verbosity=2)
