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
p.CATEGORY_MAP_FILE = os.path.join(TMP, "category-map.json")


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
        site = FakeMarktplaats([("m2400000002", "Bank")])
        self.run_job(site, ad_id)
        self.assertEqual(len(site.ads), 2)
        self.assertEqual(site.delete_clicks, 0)
        self.assertEqual(p.get_ad(ad_id)["mpItemId"], "m2500000001")

    def test_concept_met_titel_van_een_bestaande_advertentie_wordt_alleen_gekoppeld(self):
        # Bijvoorbeeld een kopie vanaf Vinted van iets dat al op Marktplaats staat: geen tweede advertentie ernaast.
        ad_id = self.ad(item_id="")
        site = FakeMarktplaats([("m2400000002", "Fiets")])
        self.run_job(site, ad_id)
        self.assertEqual(len(site.ads), 1)
        self.assertEqual(site.submit_clicks + site.delete_clicks, 0)
        self.assertEqual(p.get_ad(ad_id)["mpItemId"], "m2400000002")
        self.assertIn("nu gekoppeld", self.msgs())

    def test_concept_naast_een_al_gekoppelde_advertentie_met_dezelfde_titel_wordt_wel_geplaatst(self):
        self.ad(item_id="m2400000002")  # de bestaande advertentie hoort al bij een andere regel in het portaal
        ad_id = self.ad(item_id="")
        site = FakeMarktplaats([("m2400000002", "Fiets")])
        self.run_job(site, ad_id)
        self.assertEqual(len(site.ads), 2)
        self.assertEqual(site.delete_clicks, 0)

    def test_voorgestelde_categorie_moet_eerst_bevestigd_worden(self):
        ad_id = self.ad(item_id="", categoryIds=[1826, 3041], bucketId="199", category="Sieraden > Smartwatches", categoryGuess=True)
        site = FakeMarktplaats([])
        with self.assertRaises(RuntimeError):
            self.run_job(site, ad_id)
        self.assertEqual(site.submit_clicks, 0)
        self.assertEqual(site.ads, [])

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
        self.expired = False  # sessie van de pagina verlopen: opnieuw laden ververst die
        self.loads = 0

    def url(self):
        return self.location

    def goto(self, url):
        self.location = url
        self.modal = False
        self.expired = False
        self.loads += 1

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
                return {"__status": 401} if self.expired else {"user": {"id": 42}}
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

    def concept(self, title="Jas", **vinted):
        """Een concept (bijvoorbeeld een kopie vanaf Marktplaats) dat compleet is voor Vinted."""
        ad = p.upsert_ad({"site": "vinted", "title": title, "description": "Tekst", "price": "10,00", "mpUrl": "",
                          "vinted": dict({"catalogPath": [2994, 3004, 3032], "attributes": [{"code": "condition", "ids": [2]}],
                                          "required": [{"code": "condition", "label": "staat"}]}, **vinted)})
        p.update_ad(ad["id"], photos=["a.jpg"])
        return ad["id"]

    def test_concept_wordt_geplaatst_zonder_tussenkomst(self):
        ad_id = self.concept()
        site = FakeVinted([{"id": 8000000002, "title": "Broek"}])
        self.run_job(site, ad_id)
        self.assertEqual(site.clicks, ["upload"])
        self.assertEqual(p.get_ad(ad_id)["mpItemId"], "9000000001")
        self.assertNotIn("action", [s["kind"] for s in p.JOB["steps"]])

    def test_concept_met_titel_van_een_bestaand_artikel_wordt_alleen_gekoppeld(self):
        ad_id = self.concept()
        site = FakeVinted([{"id": 8000000005, "title": "Jas"}])
        self.run_job(site, ad_id)
        self.assertEqual(site.clicks, [])
        self.assertEqual(len(site.items), 1)
        self.assertEqual(p.get_ad(ad_id)["mpItemId"], "8000000005")
        self.assertIn("nu gekoppeld", self.msgs())

    def test_onvolledig_concept_wordt_geweigerd(self):
        ad_id = self.concept(attributes=[])  # de verplichte staat ontbreekt
        site = FakeVinted([])
        with self.assertRaises(RuntimeError) as err:
            self.run_job(site, ad_id)
        self.assertIn("staat", str(err.exception))
        self.assertEqual(site.clicks, [])
        self.assertEqual(p.missing_for(p.get_ad(self.concept("Trui", catalogPath=[]))), ["categorie"])

    def test_verlopen_sessie_wordt_ververst_zonder_opnieuw_inloggen(self):
        site = FakeVinted([])
        site.expired = True
        self.assertEqual(p.vinted_login(site), 42)
        self.assertEqual(site.loads, 1)
        self.assertNotIn("action", [s["kind"] for s in p.JOB["steps"]])

    def test_maat_staat_onder_een_ander_tabblad(self):
        class Grid:  # het maatveld: tegels per tabblad (S/M/L, EU, UK); alleen de tegels van het gekozen tabblad bestaan
            tab, clicks = 0, 0

            def try_eval(self, js, default=None):
                if "grid-chips" in js:
                    if js.endswith(".length"):
                        return 3
                    Grid.tab = int(re.search(r"\[(\d+)\]\)$", js).group(1))
                    return True
                return [10, 10] if Grid.tab == 2 else None

            def cmd(self, method, params=None):
                Grid.clicks += params["type"] == "mousePressed"

        self.assertTrue(p.v_grid_pick(Grid(), "size", 1943))
        self.assertEqual((Grid.tab, Grid.clicks), (2, 1))

        class Empty(Grid):  # de maat bestaat op geen enkel tabblad
            def try_eval(self, js, default=None):
                return 0 if js.endswith(".length") else None

        self.assertFalse(p.v_grid_pick(Empty(), "size", 1))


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


MP_FORM = {"reactData": {"category": {"l1Id": 1826, "l2Id": 3041, "bucketId": 199}, "attributeDetails": {"attributes": {
    "singleSelect": [
        {"key": "condition", "label": "Conditie", "mandatory": False, "editable": True,
         "values": [{"key": k, "value": k} for k in ("Nieuw", "Zo goed als nieuw", "Gebruikt")]},
        {"key": "color", "label": "Kleur", "mandatory": False, "editable": True, "values": [{"key": k, "value": k} for k in ("Blauw", "Grijs", "Zwart")]},
        {"key": "size", "label": "Maat", "mandatory": True, "editable": True, "values": [{"key": k, "value": k} for k in ("S", "M", "L")]},
        {"key": "sellerType", "label": "Verkoper", "mandatory": False, "editable": False, "values": []}],
    "multiSelect": [{"key": "measures", "label": "Metingen", "mandatory": False, "editable": True, "values": [{"key": "GPS", "value": "GPS"}]}],
    "numeric": [{"key": "length", "label": "Lengte", "mandatory": False, "editable": True, "unit": "cm"}],
    "text": [{"key": "brand", "label": "Merk", "mandatory": False, "editable": True, "maxLength": 64}],
    "boolean": [], "hidden": []}}}}
V_TREE = [
    {"id": 2994, "title": "Electronics", "catalogs": [{"id": 3004, "title": "Wearables", "catalogs": [
        {"id": 3031, "title": "Fitness trackers", "catalogs": []}, {"id": 3032, "title": "Replacement bands", "catalogs": []},
        {"id": 3035, "title": "Smartwatches", "catalogs": []}]}]},
    {"id": 2309, "title": "Books & Media", "catalogs": [{"id": 5427, "title": "Colouring, puzzle & activity books", "catalogs": []},
                                                        {"id": 5428, "title": "Activity books for kids", "catalogs": []}]},
    {"id": 1904, "title": "Women", "catalogs": [{"id": 4, "title": "Clothing", "catalogs": [{"id": 178, "title": "Mini-dresses", "catalogs": []}]}]}]
V_BRANDS = [{"id": 15613, "title": "Appel's"}, {"id": 54661, "title": "Apple"}, {"id": 900001, "title": "Polaroid"}, {"id": 900002, "title": "Polar"}]


def v_fields(catalog):
    states = [(6, "New with tags"), (1, "New without tags"), (2, "Very good"), (3, "Good"), (4, "Satisfactory")] + ([] if catalog == 178 else [(7, "Not fully functional")])
    out = [{"code": "brand", "value_ids": None}, {"code": "color", "value_ids": None},
           {"code": "condition", "configuration": {"title": "Condition", "required": True, "selection_type": "single", "selection_limit": 1,
                                                   "options": [{"id": 1, "title": "Condition", "type": "group", "options": [{"id": i, "title": t} for i, t in states]}]}},
           {"code": "material", "configuration": {"title": "Material (recommended)", "required": False, "selection_type": "multi", "selection_limit": 3,
                                                  "options": [{"id": 1, "title": "Material", "type": "group", "options": [{"id": 149, "title": "Acrylic"}]}]}}]
    if catalog == 178:
        out.append({"code": "size", "configuration": {"title": "Size", "required": True, "selection_type": "single", "options": [
            {"id": 80, "title": "S/M/L", "type": "group", "options": [{"id": 1738, "title": "S"}, {"id": 1739, "title": "M"}]},
            {"id": 82, "title": "EU", "type": "group", "options": [{"id": 1943, "title": "EU 36"}]}]}})
    return {"code": 0, "attributes": out}


class FakeLookup:
    """Speelt het opzoekwerk na dat het formulier in het portaal bij de sites doet: categorieën, velden, merken en kleuren."""

    def __init__(self, host):
        self.location = "https://www.%s/" % host
        self.calls = []
        self.loads = 0
        self.expired = False
        self.logged_in = True
        self.suggestions = [{"id": 3041, "name": "Smartwatches", "parentId": 1826, "parentName": "Sieraden, Tassen en Uiterlijk", "bucketId": 199, "bucketName": "Horloges"},
                            {"id": 3042, "name": "Activity trackers", "parentId": 1826, "parentName": "Sieraden, Tassen en Uiterlijk", "bucketId": 199, "bucketName": "Horloges"}]

    def url(self):
        return self.location

    def goto(self, url):
        self.location = url
        self.loads += 1
        self.expired = False

    def close(self):
        pass

    def eval(self, js):
        if js.startswith(p.V_FETCH):
            path = json.loads(js[len(p.V_FETCH) + 1:-1])
            self.calls.append(path.split("?")[0])
            if path.startswith("/plaats/api/v1/categories/suggestion"):
                return self.suggestions if self.logged_in else {"__status": 401}
            if path == "/api/v2/item_upload/catalogs":
                return {"catalogs": V_TREE}
            if path.startswith("/api/v2/item_upload/brands"):
                kw = re.search(r"keyword=([^&]*)", path).group(1).replace("%20", " ").lower()
                return {"brands": [b for b in V_BRANDS if kw[:3] in b["title"].lower()]}
            if path == "/api/v2/item_upload/colors":
                return {"colors": [{"id": 1, "title": "Black", "hex": "000000"}, {"id": 9, "title": "Blue", "hex": "007aff"}]}
        if js.startswith(p.V_POST):
            self.calls.append("velden")
            if self.expired:
                return {"__status": 401}
            return v_fields(int(re.search(r'"value": \[(\d+)\]', js).group(1)))
        if js.startswith("fetch("):
            self.calls.append("formulier")
            return ("<html><script>window.__CONFIG__ = %s;</script></html>" % json.dumps(MP_FORM)) if self.logged_in else "<html>Inloggen</html>"
        raise AssertionError("Onverwacht script in de test: %s" % js[:80])


class KopierenTest(unittest.TestCase):
    """Advertenties kopiëren tussen Marktplaats, Vinted en Tweakers: wat gaat er mee en wat moet je nog bevestigen."""

    def setUp(self):
        p.time = FakeTime()
        p.save_ads([])
        p.CACHE.clear()
        if os.path.exists(p.CATEGORY_MAP_FILE):
            os.remove(p.CATEGORY_MAP_FILE)
        p.JOB.update(state="idle", title="", steps=[], skip=False, cancel=False, canSkip=False)
        self.mp, self.vinted = FakeLookup("marktplaats.nl"), FakeLookup("vinted.nl")
        self.real_page = p.Page
        p.Page = lambda host="marktplaats.nl", front=True: {"marktplaats.nl": self.mp, "vinted.nl": self.vinted}[host]

    def tearDown(self):
        p.Page = self.real_page

    def on_vinted(self, title="Horlogebandje blauw nylon | S", state=1, catalog=(2994, 3004, 3032), extra=(), **more):
        body = {"site": "vinted", "title": title, "description": "Zo goed als nieuw, met doos", "price": "25,00", "priceType": "FIXED",
                "category": "Electronics > Wearables > Replacement bands", "mpUrl": p.VINTED + "/items/8000000001",
                "photos": [{"name": "een.jpg", "data": "data:image/jpeg;base64,AAAA"}, {"name": "twee.jpg", "data": "data:image/jpeg;base64,BBBB"}],
                "vinted": {"catalogPath": list(catalog), "brandId": 54661, "brandTitle": "Apple", "colorIds": [9, 3], "packageSizeId": 1,
                           "attributes": [{"code": "condition", "ids": [state]}] + list(extra)}}
        body.update(more)
        return p.upsert_ad(body)["id"]

    def on_marktplaats(self, title="Polar Ignite 2 in nette staat", condition="Zo goed als nieuw", extra=(), **more):
        body = {"title": title, "description": "Te koop: Polar Ignite 2 activity tracker.", "price": "55,00", "priceType": "FIXED",
                "category": "Sieraden, Tassen en Uiterlijk > Activity trackers", "categoryIds": [1826, 3042], "bucketId": "199",
                "mpUrl": p.MP + "/seller/view/m2000000001", "deliveryMethod": "Ophalen of Verzenden",
                "attributes": [{"key": "condition", "label": "Conditie", "type": "SINGLE_SELECT", "values": [condition]},
                               {"key": "color", "label": "Kleur", "type": "SINGLE_SELECT", "values": ["Zwart"]}] + list(extra)}
        body.update(more)
        return p.upsert_ad(body)["id"]

    def attrs(self, ad):
        return {a["key"]: a["values"] for a in ad.get("attributes") or []}

    def test_vinted_naar_marktplaats(self):
        ad, existed = p.copy_ad(self.on_vinted(), "marktplaats")
        self.assertFalse(existed)
        self.assertEqual((ad["site"], ad["title"], ad["price"], ad["priceType"], ad["buyNow"], ad["deliveryMethod"], ad["mpUrl"], ad["mpItemId"]),
                         ("marktplaats", "Horlogebandje blauw nylon | S", "25,00", "FIXED", True, "Ophalen of Verzenden", "", ""))
        self.assertEqual(len(ad["photos"]), 2)
        self.assertTrue(all(os.path.exists(os.path.join(p.PHOTOS, ad["id"], f)) for f in ad["photos"]))
        # Marktplaats stelt zelf een categorie voor bij de titel; die moet je eerst bevestigen.
        self.assertEqual((ad["categoryIds"], ad["bucketId"], ad["category"], ad["categoryGuess"]),
                         ([1826, 3041], "199", "Sieraden, Tassen en Uiterlijk > Smartwatches", True))
        self.assertEqual(self.attrs(ad), {"condition": ["Nieuw"], "color": ["Blauw"], "brand": ["Apple"]})
        self.assertEqual(p.missing_for(ad), ["categorie controleren (voorstel: Sieraden, Tassen en Uiterlijk > Smartwatches)"])
        self.assertEqual(ad["history"][0]["text"], "Gekopieerd van Vinted")
        self.assertEqual(p.load_category_map(), {})
        # Opslaan in het formulier bevestigt de categorie; daarna is het concept klaar om te plaatsen en is de keuze onthouden.
        p.upsert_ad({"id": ad["id"], "title": ad["title"], "categoryGuess": False})
        self.assertEqual(p.missing_for(p.get_ad(ad["id"])), [])
        self.assertEqual(p.load_category_map()["vinted:3032>marktplaats"]["categoryIds"], [1826, 3041])

    def test_onthouden_categorie_hoeft_niet_opnieuw_bevestigd(self):
        first, _ = p.copy_ad(self.on_vinted(), "marktplaats")
        p.upsert_ad({"id": first["id"], "title": first["title"], "categoryIds": [1826, 3045], "bucketId": "199", "category": "Sieraden > Sporthorloges", "categoryGuess": False})
        self.mp.suggestions = []
        ad, _ = p.copy_ad(self.on_vinted("Horlogebandje roze | Sealed!", state=6, mpUrl=p.VINTED + "/items/8000000002"), "marktplaats")
        self.assertEqual((ad["categoryIds"], ad["category"], ad["categoryGuess"]), ([1826, 3045], "Sieraden > Sporthorloges", False))
        self.assertEqual(self.attrs(ad)["condition"], ["Nieuw"])
        self.assertEqual(p.missing_for(ad), [])

    def test_marktplaats_naar_vinted(self):
        ad, _ = p.copy_ad(self.on_marktplaats(), "vinted")
        v = ad["vinted"]
        self.assertEqual((ad["site"], ad["price"], ad["priceType"], v["packageSizeId"], v["colorIds"], v.get("catalogPath")), ("vinted", "55,00", "FIXED", 1, [1], None))
        self.assertEqual(p.missing_for(ad), ["categorie", "foto"])  # Vinted stelt geen categorie voor: die kies je zelf
        # Het formulier haalt bij de gekozen categorie de velden op en vult in wat uit de bron volgt.
        fields = p.form_lookup("/api/vinted/attributes", {"catalog": "3031", "ad": ad["id"]})
        self.assertEqual((fields["brand"], fields["color"], [c["id"] for c in fields["colors"]]), (True, True, [1, 9]))
        self.assertEqual([(a["key"], a["required"], a["type"], a["limit"]) for a in fields["attributes"]],
                         [("condition", True, "SINGLE_SELECT", 1), ("material", False, "MULTI_SELECT", 3)])
        self.assertEqual(fields["prefill"], {"attributes": [{"code": "condition", "ids": [2]}], "required": [{"code": "condition", "label": "staat"}], "colorIds": [1]})
        self.assertEqual(fields["brandSuggest"][0], {"id": 900002, "title": "Polar"})  # eerste woord van de titel; het precies passende merk bovenaan
        v.update(fields["prefill"], catalogPath=[2994, 3004, 3031])
        p.upsert_ad({"id": ad["id"], "title": ad["title"], "category": "Electronics > Wearables > Fitness trackers", "vinted": v,
                     "photos": [{"name": "een.jpg", "data": "data:image/jpeg;base64,AAAA"}]})
        self.assertEqual(p.missing_for(p.get_ad(ad["id"])), [])
        self.assertEqual(p.load_category_map()["marktplaats:3042>vinted"]["catalogPath"], [2994, 3004, 3031])
        # Volgende kopie uit dezelfde categorie: categorie, staat, merk en kleur staan er meteen in.
        again, _ = p.copy_ad(self.on_marktplaats("Fitbit Charge 6", "Gebruikt", mpUrl=p.MP + "/seller/view/m2000000002",
                                                 extra=[{"key": "brand", "label": "Merk", "type": "TEXT", "values": ["Apple"]}]), "vinted")
        self.assertEqual((again["vinted"]["catalogPath"], again["vinted"]["attributes"], again["vinted"]["brandId"], again["category"]),
                         ([2994, 3004, 3031], [{"code": "condition", "ids": [3]}], 54661, "Electronics > Wearables > Fitness trackers"))

    def test_nieuw_in_verpakking_wordt_nieuw_met_kaartje(self):
        pick = lambda text, cat=3032, hints=None: p.vinted_prefill(self.vinted, cat, hints or {"condition": "new"}, text)["attributes"]
        self.assertEqual(pick("Apple Watch Band | Sealed!"), [{"code": "condition", "ids": [6]}])
        self.assertEqual(pick("Apple Watch Band, een keer gepast"), [{"code": "condition", "ids": [1]}])
        self.assertEqual(pick("Slot", hints={"condition": "defect"}), [{"code": "condition", "ids": [7]}])
        self.assertEqual(pick("Jurk", 178, {"condition": "defect"}), [{"code": "condition", "ids": [4]}])  # kleding kent 'niet volledig werkend' niet
        self.assertEqual(pick("Jurk", 178, {"condition": "worn", "size": "m"}), [{"code": "condition", "ids": [4]}, {"code": "size", "ids": [1739]}])

    def test_maat_gaat_mee_in_beide_richtingen(self):
        dress = self.on_vinted("Zomerjurk", state=3, catalog=(1904, 4, 178), extra=[{"code": "size", "ids": [1739]}], mpUrl=p.VINTED + "/items/1")
        ad, _ = p.copy_ad(dress, "marktplaats")
        self.assertEqual(ad["hints"]["size"], "M")
        self.assertEqual(self.attrs(ad)["size"], ["M"])
        self.assertEqual(self.attrs(ad)["condition"], ["Gebruikt"])
        back = self.on_marktplaats("Winterjurk", "Gebruikt", extra=[{"key": "size", "label": "Maat", "type": "SINGLE_SELECT", "values": ["S"]}], mpUrl=p.MP + "/seller/view/m1")
        hints = p.ad_hints(p.get_ad(back))
        self.assertEqual((hints["condition"], hints["size"], hints["colors"]), ("used", "S", ["zwart"]))
        self.assertIn({"code": "size", "ids": [1738]}, p.vinted_prefill(self.vinted, 178, hints)["attributes"])

    def test_naar_tweakers_en_terug(self):
        ad, _ = p.copy_ad(self.on_marktplaats(condition="Gebruikt"), "tweakers")
        self.assertEqual((ad["site"], ad["priceType"], ad["price"], ad["tweakers"]["state"]), ("tweakers", "vraagprijs", "55,00", "gebruikssporen"))
        self.assertEqual(p.missing_for(ad), ["categorie of product"])
        bid, _ = p.copy_ad(self.on_marktplaats("Fiets", priceType="FAST_BID", mpUrl=p.MP + "/seller/view/m2"), "tweakers")
        self.assertEqual(bid["priceType"], "notk")
        lock, _ = p.copy_ad(self.on_vinted("Slim deurslot met vingerafdruk", state=7, mpUrl=p.VINTED + "/items/2"), "tweakers")
        self.assertEqual((lock["tweakers"]["state"], lock["priceType"]), ("defect", "vraagprijs"))
        # Tweakers -> Marktplaats en Vinted: staat en prijstype worden vertaald.
        tw = p.upsert_ad({"site": "tweakers", "title": "Sonos One", "description": "Werkt prima", "price": "", "priceType": "gratis",
                          "mpUrl": p.TWEAKERS + "/aanbod/4000001/sonos-one.html", "tweakers": {"categoryId": 930, "categoryTitle": "Speakers", "state": "goede staat"}})["id"]
        mp, _ = p.copy_ad(tw, "marktplaats")
        self.assertEqual((mp["priceType"], self.attrs(mp)["condition"], mp["hints"]["categoryKey"]), ("FREE", ["Zo goed als nieuw"], "930"))
        vi, _ = p.copy_ad(tw, "vinted")
        self.assertEqual((vi["priceType"], vi["price"]), ("FIXED", ""))
        self.assertIn("prijs", p.missing_for(vi))
        # De gekozen categorie op Tweakers wordt onthouden voor de volgende kopie uit dezelfde Marktplaats-categorie.
        p.upsert_ad({"id": ad["id"], "title": ad["title"], "tweakers": dict(ad["tweakers"], categoryId=931, categoryTitle="Sporthorloges")})
        nxt, _ = p.copy_ad(self.on_marktplaats("Garmin Vivosmart", mpUrl=p.MP + "/seller/view/m3"), "tweakers")
        self.assertEqual((nxt["tweakers"]["categoryId"], nxt["tweakers"]["state"], p.missing_for(nxt)), (931, "goede staat", []))

    def test_titel_wordt_ingekort_op_een_woordgrens(self):
        long = "Apple Watch Ultra 2 Titanium 49mm met Ocean Band en originele doos, bon en oplader erbij"
        tw = p.upsert_ad({"site": "tweakers", "title": long, "description": "x", "price": "500,00", "priceType": "vraagprijs", "tweakers": {"state": "nieuw"}})["id"]
        ad, _ = p.copy_ad(tw, "marktplaats")
        self.assertLessEqual(len(ad["title"]), 60)
        self.assertEqual(ad["title"], "Apple Watch Ultra 2 Titanium 49mm met Ocean Band en")
        self.assertIn("titel ingekort tot 60 tekens", ad["history"][0]["text"])
        self.assertEqual(p.copy_ad(tw, "vinted")[0]["title"], long)
        self.assertEqual(p.clip_title("x" * 80, 60), "x" * 60)

    def test_geen_tweede_kopie_van_dezelfde_advertentie(self):
        src = self.on_vinted()
        first, existed = p.copy_ad(src, "marktplaats")
        again, existed_again = p.copy_ad(src, "marktplaats")
        self.assertEqual((existed, existed_again, again["id"]), (False, True, first["id"]))
        self.assertEqual(len(p.load_ads()), 2)
        with self.assertRaises(RuntimeError):
            p.copy_ad(src, "vinted")
        with self.assertRaises(RuntimeError):
            p.copy_ad(src, "ebay")

    def test_browser_bezet_dan_vult_het_formulier_later_aan(self):
        p.JOB["state"] = "running"
        ad, _ = p.copy_ad(self.on_vinted(), "marktplaats")
        self.assertEqual((ad["categoryIds"], ad["attributes"], self.mp.calls), ([], [], []))
        self.assertEqual(p.missing_for(ad), ["categorie"])
        with self.assertRaises(RuntimeError):
            p.form_lookup("/api/marktplaats/search", {"q": "smartwatch"})
        p.JOB["state"] = "done"
        self.assertEqual([r["l2"] for r in p.form_lookup("/api/marktplaats/search", {"q": "smartwatch"})["results"]], [3041, 3042])
        found = p.form_lookup("/api/marktplaats/attributes", {"l1": "1826", "l2": "3041", "bucket": "199", "ad": ad["id"]})
        self.assertEqual({a["key"]: a["values"] for a in found["prefill"]}, {"condition": ["Nieuw"], "color": ["Blauw"], "brand": ["Apple"]})

    def test_kenmerken_van_marktplaats_uit_het_formulier(self):
        defs = p.mp_attribute_defs(self.mp, "1826", "3041", "199")
        self.assertEqual([(d["key"], d["type"], d["required"]) for d in defs],
                         [("size", "SINGLE_SELECT", True), ("condition", "SINGLE_SELECT", False), ("color", "SINGLE_SELECT", False),
                          ("measures", "MULTI_SELECT", False), ("brand", "TEXT", False), ("length", "NUMERIC", False)])
        self.assertEqual(defs[1]["options"][1], {"value": "Zo goed als nieuw", "label": "Zo goed als nieuw"})
        self.assertEqual((defs[4]["max"], defs[5]["unit"]), (64, "cm"))
        p.mp_attribute_defs(self.mp, 1826, 3041, "199")
        self.assertEqual(self.mp.calls, ["formulier"])  # tweede keer uit het geheugen
        self.mp.logged_in = False
        with self.assertRaises(RuntimeError):
            p.mp_attribute_defs(self.mp, 1826, 9999, "")
        with self.assertRaises(RuntimeError):
            p.mp_categories(self.mp, "fiets")
        with self.assertRaises(RuntimeError):
            p.mp_attribute_defs(self.mp, "x", 3041, "")

    def test_velden_van_vinted_en_verlopen_sessie(self):
        self.vinted.expired = True  # de pagina staat al een tijd open: eerst opnieuw laden, dan lukt het
        defs = p.vinted_attribute_defs(self.vinted, "178")
        self.assertEqual((self.vinted.loads, self.vinted.calls), (1, ["velden", "velden"]))
        size = next(d for d in defs["attributes"] if d["key"] == "size")
        self.assertEqual((size["required"], size["options"]), (True, [{"value": 1738, "label": "S", "group": "S/M/L"}, {"value": 1739, "label": "M", "group": "S/M/L"},
                                                                      {"value": 1943, "label": "EU 36", "group": "EU"}]))
        self.assertEqual((defs["brand"], defs["color"]), (True, True))
        self.assertEqual(p.vinted_size_label(self.vinted, {"vinted": {"catalogPath": [1904, 4, 178], "attributes": [{"code": "size", "ids": [1943]}]}}), "EU 36")

    def test_vinted_categorie_zoeken_en_voorstellen(self):
        found = p.form_lookup("/api/vinted/search", {"kind": "category", "q": "smartwatch"})["results"]
        self.assertEqual(found, [{"id": 3035, "ids": [2994, 3004, 3035], "title": "Smartwatches", "path": "Electronics > Wearables"}])
        self.assertEqual([c["id"] for c in p.vinted_categories(self.vinted, "wearables bands")], [3032])
        self.assertEqual(p.vinted_suggest(self.vinted, "Polar Ignite 2 in nette staat Activity trackers")[0]["title"], "Fitness trackers")
        self.assertEqual(p.vinted_suggest(self.vinted, "Lego Star Wars"), [])
        self.assertEqual(p.form_lookup("/api/vinted/search", {"kind": "brand", "catalog": "3032", "q": "apple"})["results"][1]["title"], "Apple")
        self.assertEqual(self.vinted.calls.count("/api/v2/item_upload/catalogs"), 1)  # de categorieboom wordt één keer opgehaald

    def test_wat_er_al_stond_heeft_niets_meer_nodig(self):
        self.assertEqual(p.missing_for(p.get_ad(self.on_vinted())), [])
        self.assertEqual(p.missing_for(p.get_ad(self.on_marktplaats(categoryIds=[]))), [])
        new = p.upsert_ad({"title": "Bank", "priceType": "FIXED", "price": ""})
        self.assertEqual(p.missing_for(new), ["categorie", "prijs"])
        self.assertEqual(p.missing_for(p.upsert_ad({"id": new["id"], "title": "Bank", "priceType": "FAST_BID", "categoryIds": [1, 2]})), [])

    def test_wat_marktplaats_zelf_invult_wordt_teruggedraaid(self):
        field = lambda fid, kind, key, value, label, mandatory=False: {"id": fid, "kind": kind, "key": key, "value": value, "text": value, "label": label, "mandatory": mandatory}
        done = []

        class Form:  # het plaatsformulier nadat Marktplaats op basis van de titel zelf kenmerken heeft ingevuld
            def try_eval(self, js, default=None):
                if js == p.MP_ATTR_STATE_JS:
                    return [field("singleSelectAttribute[condition]", "singleSelect", "condition", "Zo goed als nieuw", "Conditie"),
                            field("singleSelectAttribute[operatingSystem]", "singleSelect", "operatingSystem", "iOS", "Besturingssysteem"),
                            field("multiSelectAttribute[measures]-GPS", "multiSelect", "measures", "GPS", "Metingen"),
                            field("textAttribute[model]", "text", "model", "Ultra", "Model"),
                            field("singleSelectAttribute[size]", "singleSelect", "size", "M", "Maat", True),
                            field("singleSelectAttribute[color]", "singleSelect", "color", "Blauw", "Kleur")]
                if js.startswith("(e=>!!e&&(e.type==="):  # staat er daarna nog iets? Een keuzelijst kan niet terug naar leeg.
                    return "singleSelect" in js
                done.append(js)
                return True

            def cmd(self, method, params=None):
                done.append(params["type"] + ":" + params["key"])

        p.mp_sync_attributes(Form(), {"attributes": [{"key": "condition", "values": ["Nieuw"]}, {"key": "color", "values": ["Blauw"]}]})
        msgs = " | ".join("%s:%s" % (s["kind"], s["msg"]) for s in p.JOB["steps"])
        self.assertIn('__pf.setSelect("singleSelectAttribute[condition]","Nieuw")', done)             # overschreven waarde hersteld
        self.assertIn('__pf.setSelect("singleSelectAttribute[operatingSystem]",\'\')', done)          # geprobeerd leeg te maken
        self.assertTrue(any("multiSelectAttribute[measures]-GPS" in d and "e.click()" in d for d in done))
        self.assertEqual([d for d in done if d.startswith("key")], ["keyDown:Backspace", "keyUp:Backspace"])
        self.assertFalse(any("[size]" in d or "[color]" in d for d in done))                          # verplicht veld en eigen waarde blijven staan
        self.assertIn("Metingen: GPS' ingevuld; dat stond niet in je advertentie en is weer weggehaald", msgs)
        self.assertIn("Besturingssysteem: iOS' ingevuld op basis van de titel", msgs)
        self.assertIn("warn:Marktplaats heeft zelf 'Maat: M' ingevuld (verplicht veld)", msgs)


if __name__ == "__main__":
    unittest.main(verbosity=2)

