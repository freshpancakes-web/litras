"""Browser tests for Litras (fuel-calculator.html).

The repo root is served from a local http.server thread. The outside services (address search, routing,
map tiles) are mocked, prices.js is replaced per test, and the map library and the fonts load from the real
CDN. Run with:  python -m unittest discover -s tests -v
Locally set FC_BROWSER_CHANNEL=chrome to use the installed Chrome; CI uses Playwright's Chromium. Set
FC_MAPLIBRE_DIR to a folder with the map library's dist files to serve it from disk.
"""
import datetime
import functools
import http.server
import json
import os
import re
import subprocess
import threading
import unittest
import urllib.parse

from playwright.sync_api import sync_playwright

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURE = os.path.join(ROOT, "tests", "fixtures", "prices.js")
PAGE = "fuel-calculator.html"

CORS = {"access-control-allow-origin": "*", "access-control-allow-headers": "*"}


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def photon_default(q):
    """One Photon feature whose name is the first part of the query."""
    name = q.split(",")[0].strip() or "Place"
    return {"features": [{
        "geometry": {"type": "Point", "coordinates": [24.0 + len(name) / 100, 54.9]},
        "properties": {"name": name, "country": "Lithuania"},
    }]}


# A straight route east along latitude 54.9 (the route of tests/test_route_stations.py), as OSRM sends it: [lng, lat].
KM_LAT, KM_LNG, ROUTE_LAT = 110.57, 64.0, 54.9


def osrm_straight():
    return {"code": "Ok", "routes": [{
        "distance": 90000, "duration": 4000,
        "geometry": {"type": "LineString", "coordinates": [[23.9, ROUTE_LAT], [25.3, ROUTE_LAT]]},
        "legs": [{"distance": 90000, "duration": 4000}],
    }]}


def osrm_with_speeds():
    """One 100 km leg: 20 km at 50 km/h, then 80 km at 90 km/h."""
    r = osrm_straight()
    r["routes"][0].update({"distance": 100000, "duration": 4640})
    r["routes"][0]["legs"] = [{"distance": 100000, "duration": 4640,
                               "annotation": {"distance": [20000, 80000], "duration": [1440, 3200]}}]
    return r


def station(addr, price, along_km, off_km, c="Test Oil", field="p"):
    """A station along_km east of the route start and off_km north of the route."""
    return {"c": c, "m": "Kauno m. sav.", "a": addr, field: price,
            "g": [round(ROUTE_LAT + off_km / KM_LAT, 5), round(23.9 + along_km / KM_LNG, 5)]}


def osrm_default():
    return osrm_legs([(100000, 4200)])


def osrm_legs(legs):
    """An OSRM response whose route is made of the given (metres, seconds) legs."""
    coords = [[25.28 - i * 0.2, 54.69 + i * 0.1] for i in range(len(legs) + 1)]
    return {"code": "Ok", "routes": [{
        "distance": sum(m for m, _ in legs), "duration": sum(s for _, s in legs),
        "geometry": {"type": "LineString", "coordinates": coords},
        "legs": [{"distance": m, "duration": s} for m, s in legs],
    }]}


# A controllable navigator.geolocation. Modes: allow, denied, unavailable, hold (never answers until
# window.__geo.answer() is called), none (the browser has no geolocation at all).
GEO_STUB = """
(() => {
  const g = window.__geo = { mode: "__MODE__", calls: 0, ok: null,
    answer() { g.ok({ coords: { latitude: 54.7, longitude: 25.3, accuracy: 10 } }); } };
  Object.defineProperty(navigator, "geolocation", { configurable: true, value: g.mode === "none" ? undefined : {
    getCurrentPosition(ok, err) {
      g.calls++; g.ok = ok;
      if (g.mode === "allow") setTimeout(g.answer, 0);
      if (g.mode === "denied") setTimeout(() => err({ code: 1, message: "denied" }), 0);
      if (g.mode === "unavailable") setTimeout(() => err({ code: 2, message: "unavailable" }), 0);
    } } });
})();
"""
REVERSE_REPLY = {"features": [{"geometry": {"coordinates": [25.3, 54.7]}, "properties": {
    "name": "Cyclocity", "street": "Gediminas Avenue", "city": "Vilnius", "country": "Lithuania"}}]}


def municipality_reply(name, country="lt"):
    """What Nominatim returns at zoom 8: the municipality is in state_district."""
    return {"address": {"state_district": name, "state": "Test apskritis", "country_code": country}}

TILEJSON = {"tilejson": "3.0.0", "tiles": ["https://tiles.openfreemap.org/planet/test/{z}/{x}/{y}.pbf"], "minzoom": 0, "maxzoom": 14}
PLACE = {"lat": 54.9, "lng": 23.9, "label": "Kaunas, Lithuania"}


class Base(unittest.TestCase):
    START = None   # the view a class's tests work in; None stays on the start screen

    @classmethod
    def setUpClass(cls):
        handler = functools.partial(QuietHandler, directory=ROOT)
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.base = "http://127.0.0.1:%d" % cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(channel=os.environ.get("FC_BROWSER_CHANNEL") or None,
                                             args=["--use-angle=swiftshader", "--enable-unsafe-swiftshader"])

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.contexts = []
        self.routes = {"photon": photon_default, "osrm": osrm_default(), "ors": None, "reverse": REVERSE_REPLY,
                       "nominatim": municipality_reply("Kauno miesto savivaldybė")}
        self.reverse_requests = []
        self.nominatim_requests = []
        self.osrm_requests = []
        self.ors_requests = []
        self.addCleanup(self.close_contexts)

    def close_contexts(self):
        for c in self.contexts:
            c.close()

    def text(self, id_):
        return self.page.inner_text("#" + id_).strip()

    def value(self, id_):
        return self.page.input_value("#" + id_)

    def _json(self, route, data, status=200):
        if route.request.method == "OPTIONS":
            route.fulfill(status=204, headers=CORS)
            return
        route.fulfill(status=status, content_type="application/json", headers=CORS, body=json.dumps(data))

    def _photon(self, route):
        if "/reverse" in route.request.url:
            self.reverse_requests.append(route.request.url)
            reply = self.routes["reverse"]
            if reply is None:
                route.abort()
            else:
                self._json(route, reply)
            return
        q = urllib.parse.parse_qs(urllib.parse.urlparse(route.request.url).query).get("q", [""])[0]
        handler = self.routes["photon"]
        self._json(route, handler(q) if callable(handler) else handler)

    def _osrm(self, route):
        self.osrm_requests.append(route.request.url)
        self._json(route, self.routes["osrm"])

    def _ors(self, route):
        if route.request.method != "OPTIONS":
            self.ors_requests.append(route.request.url)
        if self.routes["ors"] is None:
            route.abort()   # what a page sees when the service is gone or refuses it
        else:
            self._json(route, *self.routes["ors"])

    def _nominatim(self, route):
        self.nominatim_requests.append(route.request.url)
        reply = self.routes["nominatim"]
        if reply is None:
            route.abort()
        else:
            self._json(route, reply)

    def _prices(self, route, mode):
        if mode == "none":
            route.abort()
            return
        with open(FIXTURE, encoding="utf-8") as f:
            day = datetime.date.today() - datetime.timedelta(days=5 if mode == "old" else 0)
            body = f.read().replace("__TODAY__", day.isoformat())
        body = body.replace('"history": []', '"history": ' + json.dumps(self.history))
        if self.stations is not None:
            start, end = body.index("{"), body.rindex("}") + 1
            data = json.loads(body[start:end])
            data["stations"] = self.stations
            body = "window.FUEL_PRICES = " + json.dumps(data) + ";"
        route.fulfill(content_type="text/javascript; charset=utf-8", body=body)

    def open(self, theme="light", width=390, height=844, prices="fixture", history=(), geo="hold", stations=None, storage=None, tiles=True, library=True, motion="reduce"):
        self.history, self.stations = list(history), stations
        ctx = self.browser.new_context(viewport={"width": width, "height": height}, color_scheme=theme, locale="en-GB",
                                       has_touch=True, service_workers="block", reduced_motion=motion)
        self.contexts.append(ctx)
        ctx.add_init_script(GEO_STUB.replace("__MODE__", geo))
        for k, v in (storage or {}).items():
            ctx.add_init_script("if (localStorage.getItem(%s) === null) localStorage.setItem(%s, %s);" % (json.dumps(k), json.dumps(k), json.dumps(json.dumps(v))))
        ctx.route(re.compile(r"/prices\.js(\?.*)?$"), lambda r: self._prices(r, prices))
        ctx.route(re.compile(r"^https://photon\.komoot\.io/"), self._photon)
        ctx.route(re.compile(r"^https://router\.project-osrm\.org/"), self._osrm)
        ctx.route(re.compile(r"^https://(api\.heigit\.org|api\.openrouteservice\.org)/"), self._ors)
        ctx.route(re.compile(r"^https://nominatim\.openstreetmap\.org/"), self._nominatim)
        ctx.route(re.compile(r"^https://tiles\.openfreemap\.org/"), lambda r: self._map(r, tiles))
        folder = os.environ.get("FC_MAPLIBRE_DIR")
        if not library:
            ctx.route(re.compile(r"/maplibre-gl@"), lambda r: r.abort())
        elif folder:
            ctx.route(re.compile(r"/maplibre-gl@"), lambda r: r.fulfill(
                path=os.path.join(folder, r.request.url.rsplit("/", 1)[1]), headers=CORS))
        page = self.page = ctx.new_page()
        self.errors = []
        page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.addCleanup(lambda: self.assertEqual(self.errors, []))
        page.goto(self.base + "/" + PAGE)
        self.ready(library)
        return page

    def ready(self, library=True):
        self.page.wait_for_function("mapReady" if library else "document.readyState === 'complete'")
        if self.START:
            self.show(self.START)

    def reload(self):
        self.page.reload()
        self.ready()

    def show(self, view):
        """Goes straight to a view, the way the buttons do."""
        self.page.evaluate("v => { if (view !== v) go(v); }", view)
        self.wait_view(view)

    def _map(self, route, ok):
        if not ok:
            route.abort()
        elif route.request.url.endswith("/planet"):
            self._json(route, TILEJSON)
        else:
            route.fulfill(status=200, headers=CORS, content_type="application/x-protobuf", body=b"")

    def stations_trio(self):
        a = station("Kaunas, Savanorių pr. 1", 1.8, 10, 0.5)
        b = station("Jonava, Kauno g. 2", 1.7, 40, 3)
        c = station("Kėdainiai, Vilniaus g. 3", 1.9, 60, 0.2, c="Viada")
        return a, b, c

    def add_car(self, page, name, fuel):
        self.show("car")
        page.click("#newCar")
        page.fill("#cfName", name)
        page.select_option("#cfFuel", fuel)
        page.click("#cfSave")
        if self.START:
            self.show(self.START)

    def view(self):
        return self.page.evaluate("view")

    def wait_view(self, name):
        self.page.wait_for_function("v => view === v", arg=name)

    def route_with(self, stations=None, **kw):
        """Opens the app and calculates Vilnius to Kaunas over the straight test route."""
        page = self.open(stations=stations, **kw)
        self.routes["osrm"] = osrm_straight()
        page.click("#whereTo")
        page.fill("#origin", "Vilnius")
        page.fill("#dest", "Kaunas")
        page.press("#dest", "Enter")
        self.wait_view("trip")
        return page


class AppTest(Base):
    # ----- start -----

    def test_start_shows_the_cheapest_station_nearby(self):
        self.open(geo="allow")
        self.page.wait_for_function("document.getElementById('cheapTitle').textContent === 'Cheapest in Kaunas'")
        self.assertEqual(self.text("cheapPrice"), "1.999")
        self.assertIn("Savanorių pr. 1", self.text("cheapSub"))

    def test_start_without_location_covers_lithuania(self):
        self.open(geo="denied")
        self.page.wait_for_function("myMuniState === 'blocked'")
        self.assertEqual(self.text("cheapTitle"), "Cheapest in Lithuania")
        self.assertEqual(self.text("cheapPrice"), "1.900")

    def test_every_municipality_has_a_plain_name(self):
        page = self.open()
        with open(os.path.join(ROOT, "prices.js"), encoding="utf-8") as f:
            body = f.read()
        data = json.loads(body[body.index("{"):body.rindex("}") + 1])
        munis = sorted({s["m"] for s in data["stations"] if s.get("m")})
        names = page.evaluate("ms => ms.map(muniName)", munis)
        self.assertEqual([n for n in names if "sav." in n], [])
        self.assertEqual(len(set(names)), len(munis))

    # ----- trip -----

    def test_route_shows_the_cost(self):
        page = self.route_with(stations=[station("Kaunas", 2.0, 10, 5)])
        self.assertEqual(self.value("distance"), "90.0")
        self.assertEqual(self.text("rCost"), "€12.60")   # 90 km, 7 l/100 km (81 km/h is mixed), 2.00
        self.assertEqual(self.text("rLitres"), "6.3 litres")
        self.assertEqual(self.text("rSub"), "90 km, 1 h 07 min")
        self.assertEqual(self.text("gaugeText"), "13% of your tank")
        page.click("label:has(#roundTrip)")
        self.assertEqual(self.text("rCost"), "€25.20")
        self.assertEqual(self.text("roundText"), "Round trip")
        page.click("#cycleChip")
        page.click('label:has(input[name="cycle"][value="city"])')
        self.assertEqual(self.text("cycleChip"), "City driving")
        self.assertEqual(self.text("rCost"), "€33.12")

    def test_picking_the_destination_routes_at_once(self):
        page = self.open(geo="allow")
        page.wait_for_function("document.getElementById('origin').value")
        page.click("#whereTo")
        page.locator("#dest").press_sequentially("Kaunas")
        page.click("#destList button")
        self.wait_view("trip")
        self.assertEqual(len(self.osrm_requests), 1)
        self.assertIn("Kaunas", self.text("rcOpen"))

    def test_empty_fields_ask_for_both(self):
        page = self.open()
        page.click("#whereTo")
        page.click("#routeBtn")
        page.wait_for_function("document.getElementById('routeMsg').textContent === 'Enter both From and To.'")
        self.assertEqual(self.view(), "search")

    def test_failed_route_stays_in_the_search(self):
        page = self.open()
        self.routes["osrm"] = {"code": "NoRoute", "message": "Impossible route"}
        page.click("#whereTo")
        page.fill("#origin", "Vilnius")
        page.fill("#dest", "Kaunas")
        page.press("#dest", "Enter")
        page.wait_for_function("document.getElementById('routeMsg').textContent === 'Impossible route'")
        self.assertEqual(self.view(), "search")
        self.assertTrue(page.locator("#routeBtn").is_enabled())

    def test_back_from_the_search_keeps_the_trip(self):
        page = self.route_with()
        page.click("#rcOpen")
        page.fill("#dest", "Klaip")
        page.go_back()
        self.wait_view("trip")
        self.assertTrue(self.value("dest").startswith("Kaunas"))
        self.assertIn("Kaunas", self.text("rcOpen"))

    def test_back_button_goes_trip_then_start(self):
        page = self.route_with()
        page.click("#rcOpen")          # change the route once: this must not stack a second trip
        page.fill("#dest", "Trakai")
        page.press("#dest", "Enter")
        self.wait_view("trip")
        self.assertIn("Trakai", self.text("rcOpen"))
        page.go_back()
        self.wait_view("home")
        self.assertIsNone(page.evaluate("trip"))
        self.assertEqual(page.evaluate("mapData.route.features.length"), 0)

    def test_swap(self):
        page = self.route_with()
        page.click("#rcSwap")
        page.wait_for_function("document.getElementById('origin').value.startsWith('Kaunas')")
        page.wait_for_function("trip.points[0].label.startsWith('Kaunas')")
        self.assertTrue(self.value("dest").startswith("Vilnius"))

    def test_typed_distance_without_a_route(self):
        page = self.open()
        page.click("#whereTo")
        page.click("#typeDistance")
        page.fill("#distance", "100")
        self.assertEqual(self.text("rCost"), "€13.71")   # the fixture's average of 1.959
        self.assertTrue(page.locator("#routeStations").is_hidden())

    def test_weekly_cost(self):
        page = self.route_with(stations=[station("Kaunas", 2.0, 10, 5)])
        page.fill("#perWeek", "5")
        self.assertEqual(self.text("rWeek"), "€63.00")
        self.assertEqual(self.text("rMonth"), "€273.00")

    def test_a_trip_over_one_tank_says_so(self):
        page = self.route_with()
        page.fill("#distance", "1500")
        self.assertEqual(self.text("gaugeText"), "Needs 3 tanks, plan a stop")

    # ----- stations -----

    def test_recommended_stop_is_added_and_removed(self):
        page = self.route_with(list(self.stations_trio()))
        self.assertEqual(self.text("rsRecTitle"), "Fill up at Test Oil, 1.800")
        self.assertEqual(self.text("rsRecSub"), "Saves €2.37 on a full tank")
        self.routes["osrm"] = osrm_straight()
        page.click("#rsAddRec")
        page.wait_for_function("document.getElementById('rsAddRec').textContent === 'Remove'")
        self.assertEqual(page.locator("#stops .stoprow").count(), 1)
        self.assertIn("via Test Oil", self.text("rcOpen"))
        page.click("#rsAddRec")
        page.wait_for_function("document.getElementById('rsAddRec').textContent === 'Add stop'")
        self.assertEqual(page.locator("#stops .stoprow").count(), 0)
        self.assertEqual(len(self.osrm_requests), 3)

    def test_a_stop_that_cannot_be_routed_is_taken_back(self):
        page = self.route_with(list(self.stations_trio()))
        self.routes["osrm"] = {"code": "NoRoute", "message": "Impossible route"}
        page.click("#rsAddRec")
        page.wait_for_function("document.getElementById('tripMsg').textContent === 'Impossible route'")
        self.assertEqual(page.locator("#stops .stoprow").count(), 0)
        self.assertEqual(self.text("rCost"), page.evaluate("euro(90 * 7 / 100 * parseFloat(document.getElementById('price').value))"))

    def test_station_list_in_driving_order(self):
        page = self.route_with(list(self.stations_trio()))
        page.click("#grab")
        page.click("#routeStations summary")
        rows = page.locator("#rsList .st")
        self.assertEqual(rows.count(), 2)   # the one 3 km away stays out
        self.assertIn("at 10 km, about 0.5 km off your route", rows.nth(0).inner_text())
        self.assertIn("at 60 km", rows.nth(1).inner_text())
        rows.nth(1).click()
        self.wait_view("station")
        self.assertEqual(self.text("stName"), "Viada")
        page.click("#stUse")
        page.go_back()
        self.wait_view("trip")
        self.assertEqual(self.text("priceRowVal"), "1.900")
        self.assertEqual(self.text("priceRowSub"), "Price at Viada")

    def test_tapping_a_station_on_the_map_opens_it(self):
        page = self.open(stations=list(self.stations_trio()))
        page.wait_for_selector(".tag button")
        page.locator(".tag.best button").click()
        self.wait_view("station")
        self.assertEqual(self.text("stPrice"), "1.700")
        self.assertEqual(self.text("stGo"), "Go here")
        page.click("#stGo")
        self.wait_view("search")
        self.assertTrue(self.value("dest").startswith("Test Oil"))

    def test_price_tags_do_not_overlap(self):
        stations = [station("Kaunas %d" % i, 1.6 + i / 100, i * 3, (i % 5) / 3) for i in range(30)]
        for width in (360, 1280):
            with self.subTest(width=width):
                page = self.route_with(stations, width=width)
                page.wait_for_selector(".tag button")
                page.wait_for_timeout(800)
                boxes = page.eval_on_selector_all(".tag button", "bs => bs.map(b => { const r = b.getBoundingClientRect(); return [r.left, r.top, r.right, r.bottom]; })")
                self.assertGreater(len(boxes), 1)
                for i, a in enumerate(boxes):
                    self.assertTrue(a[0] >= 0 and a[2] <= width, a)
                    for b in boxes[i + 1:]:
                        self.assertFalse(a[0] < b[2] and a[2] > b[0] and a[1] < b[3] and a[3] > b[1], (a, b))

    # ----- prices -----

    def test_price_choices(self):
        page = self.open()
        page.click("#cheapRow")
        self.assertEqual(self.value("price"), "1.959")
        page.select_option("#priceNetwork", "Šiaulių degalinė")
        page.click('label:has(input[name="basis"][value="min"])')
        self.assertEqual(self.value("price"), "1.9")
        page.select_option("#priceNetwork", "")
        page.select_option("#priceMuni", "Klaipėdos m. sav.")
        self.assertEqual(self.value("price"), "1.978")
        self.assertEqual(self.text("stationsSummary"), "Cheapest in Klaipėda")

    def test_no_price_is_not_shown_as_free(self):
        page = self.open(prices="none", storage={"fc.cars": [{"id": "a", "name": "Gas car", "year": None, "fuel": "lpg", "tank": 40,
                                                              "cons": {"city": 10, "mixed": 8, "highway": 7}}]})
        page.click("#whereTo")
        page.click("#typeDistance")
        page.fill("#distance", "100")
        self.assertEqual(self.text("rCost"), "–")

    def test_trend_draws(self):
        history = [{"date": "2026-11-%02d" % d, "petrol95": 1.8 - d / 100} for d in range(1, 11)]
        page = self.open(history=history)
        page.click("#cheapRow")
        self.assertIn("The average is 1.700. Down 9.0 ct", self.text("trendText"))
        self.assertEqual(len(page.get_attribute(".trend-line", "points").split(" ")), 10)
        self.assertGreater(page.evaluate("trend.width"), 300)

    # ----- saved trips and cars, shared with the current version -----

    def test_save_open_and_remove_a_trip(self):
        page = self.route_with(stations=[station("Kaunas", 2.0, 10, 5)])
        page.click("#grab")
        page.click("#saveTripBtn")
        self.assertEqual(self.value("tripName"), "Vilnius to Kaunas")
        page.fill("#tripName", "Work")
        page.click("#saveTrip button[type=submit]")
        self.assertEqual(self.text("savedAs"), "Saved as Work")
        page.reload()
        page.wait_for_function("mapReady")
        self.assertIn("€12.60", self.text("tripList"))
        page.click("#tripList button")
        self.wait_view("trip")
        page.wait_for_function("routeCoords")
        page.click("#grab")
        page.click("#removeTrip")
        page.go_back()
        self.wait_view("home")
        self.assertEqual(self.text("tripList"), "")

    def test_a_trip_saved_by_the_current_version_opens(self):
        saved = {"id": "t", "name": "Old one", "origin": dict(PLACE, label="Vilnius"), "dest": PLACE, "stops": [], "km": 50, "duration": "40 min",
                 "legs": None, "round": True, "cycle": "mixed", "perWeek": 5}
        page = self.open(storage={"fc.trips": [saved]})
        self.assertIn("100 km, round trip, 5× a week", self.text("tripList"))
        self.routes["osrm"] = {"code": "NoRoute", "message": "Impossible route"}
        page.click("#tripList button")
        page.wait_for_function("document.getElementById('tripMsg').textContent === 'Impossible route'")
        self.assertEqual(self.text("rCost"), "€13.71")
        self.assertEqual(self.text("rSub"), "100 km, 1 h 20 min")

    def test_cars(self):
        page = self.open()
        page.click("#carBtn")
        page.click("#newCar")
        page.fill("#cfName", "Skoda Octavia")
        page.select_option("#cfFuel", "diesel")
        page.click("#cfSave")
        self.assertIn("Diesel, 50 litre tank", self.text("carSummary"))
        page.fill("#mKm", "500")
        page.fill("#mL", "30")
        page.click("#mBtn")
        page.click("#mUse")
        self.assertIn("6.0 mixed", self.text("carSummary"))
        page.go_back()
        self.assertEqual(page.evaluate("JSON.parse(localStorage.getItem('fc.cars')).length"), 2)

    # ----- map, theme, layout -----

    def test_theme_changes_the_map(self):
        page = self.open()
        self.assertEqual(page.evaluate("map.getPaintProperty('land', 'background-color')"), "#f7f2ed")
        page.click("#themeBtn")
        page.wait_for_function("map.getPaintProperty('land', 'background-color') === '#0e0f0e'")
        self.assertEqual(page.evaluate("localStorage.getItem('fc.theme')"), '"dark"')

    def test_works_without_the_map(self):
        page = self.open(library=False)
        page.wait_for_selector("#mapNote:not([hidden])")
        self.routes["osrm"] = osrm_straight()
        page.click("#whereTo")
        page.fill("#origin", "Vilnius")
        page.fill("#dest", "Kaunas")
        page.press("#dest", "Enter")
        self.wait_view("trip")
        self.assertTrue(self.text("rCost").startswith("€12."))

    def test_missing_map_background_is_explained(self):
        self.open(tiles=False)
        self.page.wait_for_function("document.getElementById('mapNote').textContent.startsWith(\"The map background isn't\")")

    def test_station_heading(self):
        self.route_with(stations=[station("Kaunas", 2.0, 40, 0.5)])
        self.assertRegex(self.text("rsSummary"), r"^1 station along the route$")

    def test_route_without_stations_says_so(self):
        self.route_with(stations=[station("Kaunas", 2.0, 10, 40)])
        self.assertEqual(self.text("rsPlain"), "No stations along this route.")

    # ----- motion (the other tests run with it off) -----

    def settled(self):
        self.page.wait_for_function("routeDrawn === 1 && !stopReveal && [...counters.values()].every(c => !c.stop)")

    def test_motion_ends_on_the_right_numbers(self):
        page = self.route_with(stations=[station("Kaunas", 2.0, 40, 0.5)], motion="no-preference")
        self.assertNotEqual(self.text("rCost"), "€12.60")   # still counting
        self.settled()
        self.assertEqual(self.text("rCost"), "€12.60")
        self.assertEqual(self.text("rLitres"), "6.3 litres")
        self.assertIsNone(page.evaluate("map.getPaintProperty('route-line', 'line-gradient') || null"))
        self.assertEqual(page.evaluate("map.getPaintProperty('stations', 'circle-opacity')"), 1)
        page.wait_for_function("document.querySelectorAll('.tag').length === 1")
        page.click("label:has(#roundTrip)")
        page.wait_for_function("document.getElementById('rCost').textContent === '€25.20'")

    def test_leaving_during_the_motion_leaves_nothing_half_drawn(self):
        page = self.route_with(stations=[station("Kaunas", 2.0, 40, 0.5)], motion="no-preference")
        page.go_back()
        self.wait_view("home")
        self.settled()
        self.assertEqual(page.evaluate("map.getPaintProperty('stations', 'circle-opacity')"), 1)
        page.wait_for_function("document.querySelectorAll('.tag:not(.gone)').length === 1")

    def test_motion_without_the_map(self):
        self.route_with(stations=[station("Kaunas", 2.0, 40, 0.5)], motion="no-preference", library=False)
        self.settled()
        self.assertEqual(self.text("rCost"), "€12.60")

    def test_theme_button_with_motion(self):
        page = self.open(motion="no-preference")
        page.click("#themeBtn")
        page.wait_for_function("document.documentElement.dataset.theme === 'dark' && mapReady")
        page.wait_for_function("!document.getAnimations().some(a => a.effect.pseudoElement)")
        page.click("#themeBtn")
        page.wait_for_function("document.documentElement.dataset.theme === 'light'")

    # ----- a saved OpenRouteService key -----

    ORS_URL = "https://api.heigit.org/openrouteservice/v2/directions/driving-car/geojson"

    def test_own_key_uses_its_service(self):
        self.routes["ors"] = ({"features": [{"geometry": {"coordinates": [[23.9, 54.9], [25.3, 54.9]]}, "properties": {
            "summary": {"distance": 95000, "duration": 4200}, "segments": [{"distance": 95000, "duration": 4200, "steps": []}]}}]}, 200)
        self.route_with(storage={"fc.orsKey": "test"})
        self.assertEqual(self.value("distance"), "95.0")
        self.assertEqual((self.ors_requests, self.osrm_requests), ([self.ORS_URL], []))
        self.assertNotIn("key", self.text("distHint"))

    def test_own_key_that_fails_falls_back_to_the_free_server(self):
        for reply in (None, ({"error": "Access to this API has been disallowed"}, 403)):
            with self.subTest(reply=reply):
                self.routes["ors"] = reply
                self.route_with(storage={"fc.orsKey": "test"})
                self.assertEqual(self.value("distance"), "90.0")
                self.assertIn("Your OpenRouteService key did not work", self.text("distHint"))

    def test_credits(self):
        self.open()
        self.assertIn("OpenStreetMap", self.page.inner_text(".credit"))
        self.assertIn("OpenMapTiles", self.page.inner_text(".credit"))

    def test_sheet_drags_up_and_down(self):
        page = self.route_with(list(self.stations_trio()))
        client = page.context.new_cdp_session(page)

        def drag(y0, y1):
            client.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": 195, "y": y0}]})
            for i in range(1, 11):
                client.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [{"x": 195, "y": y0 + (y1 - y0) * i / 10}]})
                page.wait_for_timeout(16)
            client.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        self.assertEqual(page.evaluate("snap"), "mid")
        drag(650, 250)
        self.assertEqual(page.evaluate("snap"), "full")
        self.assertEqual(self.view(), "trip")
        drag(300, 620)
        self.assertEqual(page.evaluate("snap"), "mid")
        drag(600, 800)
        self.assertEqual(page.evaluate("snap"), "low")

    def test_nothing_is_wider_than_the_screen(self):
        for width, height in ((320, 640), (390, 844), (800, 360), (1280, 800)):
            with self.subTest(width=width):
                page = self.route_with(list(self.stations_trio()), width=width, height=height)
                for view in ("trip", "prices", "car"):
                    if view != "trip":
                        page.evaluate("v => go(v)", view)
                    wide = page.evaluate("""() => [...document.querySelectorAll('.sheet *, .top *, .floats *')].filter(e => {
                        const r = e.getBoundingClientRect(), s = document.getElementById('sheet').getBoundingClientRect();
                        return r.width && (r.right > innerWidth + 1 || r.left < -1 || (e.closest('.sheet') && r.right > s.right + 1)); }).map(e => e.id || e.className)""")
                    self.assertEqual(wide, [], view)


class LocationTest(Base):
    """The current location, in the From field."""
    START = "search"

    def wait_location(self, page, expected):
        page.wait_for_function("(v) => document.getElementById('origin').value === v", arg=expected)

    def test_starts_empty_with_no_pins(self):
        page = self.open()
        self.assertEqual(self.value("origin"), "")
        self.assertEqual(self.value("dest"), "")
        self.assertEqual(page.evaluate("mapData.me.features.length"), 0)
        self.assertTrue(page.locator("#locMsg").is_hidden())

    def test_asks_for_location_on_opening(self):
        page = self.open()
        self.assertEqual(page.evaluate("window.__geo.calls"), 1)

    def test_location_fills_from_without_business_names(self):
        page = self.open(geo="allow")
        self.wait_location(page, "Gediminas Avenue, Vilnius, Lithuania")
        self.assertEqual(self.value("dest"), "")
        self.assertEqual(page.evaluate("mapData.me.features.length"), 1)
        self.assertIn("lat=54.7", self.reverse_requests[0])
        self.assertIn("lon=25.3", self.reverse_requests[0])

    def test_real_browser_geolocation_api(self):
        page = self.open(geo="hold")
        page.context.grant_permissions(["geolocation"])
        page.context.set_geolocation({"latitude": 54.7, "longitude": 25.3})
        page.evaluate("delete navigator.geolocation")   # back to the browser's own API
        page.click("#useLocation")
        self.wait_location(page, "Gediminas Avenue, Vilnius, Lithuania")

    def test_route_uses_the_exact_coordinates(self):
        page = self.open(geo="allow")
        self.wait_location(page, "Gediminas Avenue, Vilnius, Lithuania")
        page.fill("#dest", "Kaunas, Lithuania")
        with page.expect_request(lambda r: "router.project-osrm.org" in r.url) as req:
            page.press("#dest", "Enter")
        self.assertIn("/25.3,54.7;", req.value.url)

    def test_failed_street_lookup_says_my_location(self):
        self.routes["reverse"] = None
        page = self.open(geo="allow")
        self.wait_location(page, "My location")
        self.assertEqual(page.evaluate("mapData.me.features.length"), 1)

    def test_no_address_in_reply_says_my_location(self):
        self.routes["reverse"] = {"features": []}
        page = self.open(geo="allow")
        self.wait_location(page, "My location")

    def test_denied_stays_quiet_and_is_not_asked_again(self):
        page = self.open(geo="denied")
        page.wait_for_function("localStorage.getItem('fc.locationDenied') === 'true'")
        self.assertEqual(self.value("origin"), "")
        self.assertTrue(page.locator("#locMsg").is_hidden())
        self.reload()
        self.assertEqual(page.evaluate("window.__geo.calls"), 0)

    def test_button_after_denied_explains_then_works_when_allowed(self):
        page = self.open(geo="denied")
        page.wait_for_function("localStorage.getItem('fc.locationDenied') === 'true'")
        page.click("#useLocation")
        page.wait_for_selector("#locMsg:not([hidden])")
        self.assertIn("browser's settings", self.text("locMsg"))
        self.assertFalse(page.is_disabled("#useLocation"))
        page.evaluate("window.__geo.mode = 'allow'")
        page.click("#useLocation")
        self.wait_location(page, "Gediminas Avenue, Vilnius, Lithuania")
        self.assertTrue(page.locator("#locMsg").is_hidden())
        self.assertIsNone(page.evaluate("JSON.parse(localStorage.getItem('fc.locationDenied'))"))

    def test_unavailable_location_is_explained_only_on_the_button(self):
        page = self.open(geo="unavailable")
        page.wait_for_function("window.__geo.calls === 1")
        page.wait_for_timeout(100)
        self.assertTrue(page.locator("#locMsg").is_hidden())
        self.assertIsNone(page.evaluate("localStorage.getItem('fc.locationDenied')"))
        page.click("#useLocation")
        page.wait_for_selector("#locMsg:not([hidden])")
        self.assertIn("Type your address", self.text("locMsg"))

    def test_browser_without_location_explains_on_the_button(self):
        page = self.open(geo="none")
        self.assertTrue(page.locator("#locMsg").is_hidden())
        page.click("#useLocation")
        self.assertIn("Type your address", self.text("locMsg"))

    def test_late_location_does_not_overwrite_typing(self):
        page = self.open(geo="hold")
        page.fill("#origin", "Kaun")
        page.evaluate("window.__geo.answer()")
        page.wait_for_timeout(300)
        self.assertEqual(self.value("origin"), "Kaun")
        self.assertEqual(page.evaluate("mapData.me.features.length"), 1)   # the map still shows where you are

    def test_button_replaces_what_is_there(self):
        page = self.open(geo="hold")
        page.fill("#origin", "Kaunas")
        page.evaluate("window.__geo.mode = 'allow'")
        page.click("#useLocation")
        self.wait_location(page, "Gediminas Avenue, Vilnius, Lithuania")

    def test_location_is_not_stored(self):
        page = self.open(geo="allow")
        self.wait_location(page, "Gediminas Avenue, Vilnius, Lithuania")
        stored = page.evaluate("JSON.stringify(Object.assign({}, localStorage))")
        self.assertNotIn("54.7", stored)
        self.assertNotIn("Gediminas", stored)


class SuggestionsTest(Base):
    """Keyboard support for the address suggestions."""
    START = "search"

    def three_places(self, q):
        names = ["Panevezys", "Pasvalys", "Pakruojis"]
        return {"features": [{
            "geometry": {"type": "Point", "coordinates": [24.0 + i / 10, 55.0]},
            "properties": {"name": n, "country": "Lithuania"},
        } for i, n in enumerate(names)]}

    def open_suggestions(self, field="dest"):
        """Open the app with 3 suggestions showing for the given input; returns (page, osrm_requests)."""
        self.routes["photon"] = self.three_places
        page = self.open()
        osrm = []
        page.on("request", lambda r: osrm.append(r.url) if "router.project-osrm.org" in r.url else None)
        page.fill("#origin", "Vilnius, Lithuania")
        if field.startswith("stop"):
            page.click("#addStop")
        page.click("#" + field)
        page.fill("#" + field, "")
        page.type("#" + field, "Pan")
        page.wait_for_selector("#%s ~ .sugg li, .sugg:not([hidden]) li" % field)
        self.assertEqual(page.locator(".sugg:not([hidden]) li").count(), 3)
        return page, osrm

    def active_state(self, page, field):
        return page.evaluate("""(id) => {
            const input = document.getElementById(id);
            const opts = [...document.getElementById(input.getAttribute('aria-controls')).querySelectorAll('li')];
            const act = opts.map((li) => li.querySelector('button').classList.contains('active'));
            return {index: act.indexOf(true), count: act.filter(Boolean).length,
                    ad: input.getAttribute('aria-activedescendant'), ids: opts.map((li) => li.id)};
        }""", field)

    def check_arrows(self, page, field):
        def at(i):
            st = self.active_state(page, field)
            self.assertEqual((st["index"], st["count"]), (i, 1))
            self.assertEqual(st["ad"], st["ids"][i])
        page.press("#" + field, "ArrowDown"); at(0)
        page.press("#" + field, "ArrowDown")
        page.press("#" + field, "ArrowDown"); at(2)
        page.press("#" + field, "ArrowDown"); at(0)
        page.press("#" + field, "ArrowUp"); at(2)

    def test_arrow_keys_move_highlight(self):
        page, _ = self.open_suggestions("dest")
        self.check_arrows(page, "dest")
        self.assertTrue(self.active_state(page, "dest")["ids"][0].startswith("destList-opt-"))

    def test_enter_picks_highlighted_without_routing(self):
        page, osrm = self.open_suggestions("dest")
        page.press("#dest", "ArrowDown")
        page.press("#dest", "Enter")
        self.assertEqual(self.value("dest"), "Panevezys, Lithuania")
        self.assertTrue(page.locator("#destList").is_hidden())
        self.wait_view("trip")   # the picked place completes the route
        self.assertEqual(len(osrm), 1)
        self.assertIn("24,55", osrm[0])

    def test_enter_without_highlight_routes(self):
        page, osrm = self.open_suggestions("dest")
        page.press("#dest", "Enter")
        page.wait_for_timeout(1000)
        self.assertTrue(osrm)

    def test_typing_resets_highlight(self):
        page, osrm = self.open_suggestions("dest")
        page.press("#dest", "ArrowDown")
        page.type("#dest", "e")
        self.assertIsNone(page.get_attribute("#dest", "aria-activedescendant"))
        page.press("#dest", "Enter")
        page.wait_for_timeout(1000)
        self.assertTrue(osrm)   # routed from the typed text, rather than picking the old suggestion

    def test_escape_closes_and_clears(self):
        page, _ = self.open_suggestions("dest")
        page.press("#dest", "ArrowDown")
        page.press("#dest", "Escape")
        self.assertTrue(page.locator("#destList").is_hidden())
        self.assertIsNone(page.get_attribute("#dest", "aria-activedescendant"))

    def test_stop_field_has_keyboard_support(self):
        page, osrm = self.open_suggestions("stop1In")
        self.check_arrows(page, "stop1In")
        page.press("#stop1In", "ArrowDown")  # wraps to first
        page.press("#stop1In", "Enter")
        self.assertEqual(self.value("stop1In"), "Panevezys, Lithuania")
        self.assertTrue(page.locator("#stop1List").is_hidden())
        page.wait_for_timeout(500)
        self.assertEqual(osrm, [])


class PricesTest(Base):
    """The prices view: station prices, the place filter."""
    START = "prices"
    ME = "@me"

    def test_missing_prices_uses_bundled(self):
        self.open(prices="none")
        self.assertEqual(self.value("price"), "1.925")
        self.assertEqual(self.text("priceState"), "The station prices did not load.")

    def test_stale_prices_on_http_do_not_mention_the_script(self):
        self.open(prices="old")
        note = self.text("priceState")
        self.assertIn("They are 5 days old. Go online to refresh them.", note)
        self.assertNotIn("update_prices.py", note)

    def test_missing_prices_on_http_do_not_mention_the_script(self):
        self.open(prices="none")
        note = self.text("priceNote")
        self.assertIn("Station prices did not load", note)
        self.assertNotIn("update_prices.py", note)

    def test_network_cheapest_changes_price(self):
        page = self.open()
        page.select_option("#priceNetwork", "Šiaulių degalinė")
        page.locator('label:has(input[name="basis"][value="min"])').click()
        self.assertEqual(self.value("price"), "1.9")
        # the list sits in a closed <details>, so read textContent rather than rendered text
        self.assertIn("Šiaulių degalinė", page.text_content("#stationList"))

    def wait_my_municipality(self, page, name):
        page.wait_for_function(
            "(t) => document.querySelector('#priceMuni option').textContent === t", arg="%s (my location)" % name)

    def station_places(self, page):
        return page.locator("#stationList li small").all_text_contents()

    def test_my_location_is_the_default_and_the_list_keeps_every_choice(self):
        page = self.open()
        self.assertEqual(self.value("priceMuni"), self.ME)
        options = page.locator("#priceMuni option").all_text_contents()
        self.assertEqual(options[:2], ["My location", "All of Lithuania"])
        for name in ("Kaunas", "Klaipėda", "Vilnius", "Šiauliai"):
            self.assertIn(name, options)
        self.assertEqual(self.value("price"), "1.959")          # all stations until the location is known
        self.assertTrue(page.locator("#muniNote").is_hidden())

    def test_location_filters_stations_and_price_to_my_municipality(self):
        page = self.open(geo="allow")
        self.wait_my_municipality(page, "Kaunas")
        self.assertEqual(self.value("priceMuni"), self.ME)
        self.assertEqual(self.value("price"), "1.999")
        places = self.station_places(page)
        self.assertEqual(len(places), 1)
        self.assertIn("Savanorių pr. 1, Kaunas", places[0])
        self.assertTrue(page.locator("#muniNote").is_hidden())
        self.assertEqual(len(self.nominatim_requests), 1)
        self.assertIn("zoom=8", self.nominatim_requests[0])

    def test_lookup_sends_rounded_coordinates(self):
        page = self.open()
        url = page.evaluate("municipalityUrl(54.687249, 25.280351)")
        self.assertIn("lat=54.687&", url)
        self.assertTrue(url.endswith("lon=25.280"))

    def test_municipality_names_convert_to_lea_names(self):
        page = self.open()
        for osm, lea in (("Kauno rajono savivaldybė", "Kauno r. sav."),
                         ("Vilniaus miesto savivaldybė", "Vilniaus m. sav."),
                         ("Neringos savivaldybė", "Neringos sav."),
                         ("Kazlų Rūdos savivaldybė", "Kazlų Rūdos sav.")):
            self.assertEqual(page.evaluate("(n) => leaMunicipality(n)", osm), lea)

    def test_manual_choice_wins_and_is_remembered(self):
        page = self.open(geo="allow")
        self.wait_my_municipality(page, "Kaunas")
        page.select_option("#priceMuni", "Šiaulių m. sav.")
        self.assertEqual(self.value("price"), "1.9")
        self.reload()
        self.wait_my_municipality(page, "Kaunas")
        self.assertEqual(self.value("priceMuni"), "Šiaulių m. sav.")
        self.assertEqual(self.value("price"), "1.9")
        page.select_option("#priceMuni", "")
        self.assertEqual(self.value("price"), "1.959")
        page.select_option("#priceMuni", self.ME)
        self.assertEqual(self.value("price"), "1.999")

    def test_a_city_saved_before_this_feature_is_replaced_once(self):
        page = self.open()
        page.evaluate("""() => { localStorage.setItem('fc.priceMuni', JSON.stringify('Šiaulių m. sav.'));
                                 localStorage.removeItem('fc.nearMe'); }""")
        self.reload()
        self.assertEqual(self.value("priceMuni"), self.ME)

    def test_blocked_location_shows_all_with_a_note(self):
        page = self.open(geo="denied")
        page.wait_for_selector("#muniNote:not([hidden])")
        self.assertIn("Location is off", self.text("muniNote"))
        self.assertEqual(self.value("price"), "1.959")
        self.assertEqual(len(self.station_places(page)), 4)
        self.assertEqual(self.nominatim_requests, [])
        self.reload()                                         # not asked again, and the note is still there
        page.wait_for_selector("#muniNote:not([hidden])")
        self.assertEqual(page.evaluate("window.__geo.calls"), 0)

    def test_outside_lithuania_shows_all_with_a_note(self):
        self.routes["nominatim"] = {"address": {"city": "Ryga", "country_code": "lv"}}
        page = self.open(geo="allow")
        page.wait_for_selector("#muniNote:not([hidden])")
        self.assertIn("isn't in a Lithuanian municipality", self.text("muniNote"))
        self.assertEqual(self.value("price"), "1.959")
        self.assertIsNone(page.evaluate("localStorage.getItem('fc.lastMuni')"))

    def test_unknown_municipality_name_shows_all_with_a_note(self):
        self.routes["nominatim"] = municipality_reply("Nežinomos savivaldybė")
        page = self.open(geo="allow")
        page.wait_for_selector("#muniNote:not([hidden])")
        self.assertEqual(self.value("price"), "1.959")
        self.assertEqual(len(self.station_places(page)), 4)

    def test_failed_lookup_shows_all_with_a_note(self):
        self.routes["nominatim"] = None
        page = self.open(geo="allow")
        page.wait_for_selector("#muniNote:not([hidden])")
        self.assertIn("could not be found", self.text("muniNote"))
        self.assertEqual(self.value("price"), "1.959")

    def test_failed_lookup_keeps_the_last_municipality(self):
        page = self.open(geo="allow")
        self.wait_my_municipality(page, "Kaunas")
        self.routes["nominatim"] = None
        self.reload()
        page.wait_for_function("window.__geo.calls === 1")
        page.wait_for_timeout(300)
        self.assertEqual(self.value("price"), "1.999")
        self.assertTrue(page.locator("#muniNote").is_hidden())
        self.assertEqual(page.evaluate("JSON.parse(localStorage.getItem('fc.lastMuni'))"), "Kauno m. sav.")

    def test_no_station_for_the_fuel_nearby_falls_back_to_all(self):
        self.routes["nominatim"] = municipality_reply("Šiaulių miesto savivaldybė")
        page = self.open(geo="allow")
        self.wait_my_municipality(page, "Šiauliai")
        self.assertEqual(self.value("price"), "1.9")
        self.add_car(page, "Test LPG", "lpg")
        self.assertEqual(self.value("price"), "0.899")
        self.assertIn("No station in Šiauliai", self.text("muniNote"))
        self.assertEqual(len(self.station_places(page)), 1)

    def test_picking_my_location_asks_again_after_a_refusal(self):
        page = self.open(geo="denied")
        page.wait_for_selector("#muniNote:not([hidden])")
        page.select_option("#priceMuni", "Šiaulių m. sav.")
        self.assertTrue(page.locator("#muniNote").is_hidden())
        page.evaluate("window.__geo.mode = 'allow'")
        page.select_option("#priceMuni", self.ME)
        self.wait_my_municipality(page, "Kaunas")
        self.assertEqual(self.value("price"), "1.999")
        self.assertEqual(self.value("origin"), "")             # the filter never fills in From


class TrendTest(Base):
    """The price chart."""
    START = "prices"
    TREND = [
        {"date": "2026-10-05", "petrol95": 1.931, "diesel": 2.200, "lpg": None},
        {"date": "2026-10-06", "petrol95": 1.950, "diesel": 2.210, "lpg": 0.900},
        {"date": "2026-10-07", "petrol95": 1.970, "diesel": 2.220, "lpg": None},
        {"date": "2026-10-08", "petrol95": 1.960, "diesel": 2.230, "lpg": 0.900},
        {"date": "2026-10-09", "petrol95": 1.940, "diesel": 2.240, "lpg": 0.900},
        {"date": "2026-10-12", "petrol95": 1.920, "diesel": 2.250, "lpg": None},
        {"date": "2026-10-13", "petrol95": 1.905, "diesel": 2.250, "lpg": 0.900},
        {"date": "2026-10-14", "petrol95": 1.908, "diesel": 2.248, "lpg": 0.900},
    ]

    @staticmethod
    def long_history(first, last, step=1):
        """Working days from first to last, with a price rising 0.001 per point."""
        day, out = first, []
        while day <= last:
            if day.weekday() < 5:
                out.append({"date": day.isoformat(), "petrol95": round(1.800 + 0.001 * len(out), 3), "diesel": None, "lpg": None})
            day += datetime.timedelta(days=step)
        return out

    def point_xy(self, page, index):
        """Page coordinates of a point on the drawn line, scrolled into view."""
        page.locator("#trendChart").scroll_into_view_if_needed()
        pts = page.get_attribute("#trendChart .trend-line", "points").split()
        x, y = (float(n) for n in pts[index].split(","))
        box = page.locator("#trendChart").bounding_box()
        return box["x"] + x, box["y"] + y

    def pick_range(self, page, value):
        page.locator('label:has(input[name="trendRange"][value="%s"])' % value).click()

    def test_trend_states_change_for_the_cars_fuel(self):
        page = self.open(history=self.TREND)
        self.assertTrue(page.locator("#priceTrend").is_visible())
        self.assertEqual(self.text("trendText"), "The average is 1.908. Down 2.3 ct since 5 Oct.")

    def test_trend_follows_the_selected_car(self):
        page = self.open(history=self.TREND)
        self.add_car(page, "Test diesel", "diesel")
        self.assertEqual(self.text("trendText"), "The average is 2.248. Up 4.8 ct since 5 Oct.")

    def test_trend_skips_gaps_in_the_data(self):
        page = self.open(history=self.TREND)
        self.add_car(page, "Test LPG", "lpg")
        self.assertEqual(self.text("trendText"), "The average is 0.900. Unchanged since 6 Oct.")
        self.assertEqual(page.locator("#trendChart .trend-dot").count(), 1)

    def test_trend_chart_draws_every_point_and_is_described(self):
        page = self.open(history=self.TREND)
        points = page.get_attribute("#trendChart .trend-line", "points").split()
        self.assertEqual(len(points), len(self.TREND))
        ys = [float(p.split(",")[1]) for p in points]
        # Highest price (third point) is drawn highest; lowest (seventh) lowest. SVG y grows downwards.
        self.assertEqual(ys.index(min(ys)), 2)
        self.assertEqual(ys.index(max(ys)), 6)
        self.assertEqual(page.get_attribute("#trendChart", "role"), "img")
        self.assertIn("Down 2.3 ct", page.get_attribute("#trendChart", "aria-label"))

    def test_trend_hidden_without_enough_data(self):
        cases = {"no history": dict(history=[]), "one point": dict(history=self.TREND[:1]),
                 "no prices.js": dict(prices="none", history=self.TREND)}
        for name, kw in cases.items():
            with self.subTest(name):
                page = self.open(**kw)
                self.assertTrue(page.locator("#priceTrend").is_hidden())

    def test_ranges_show_the_right_number_of_points(self):
        history = self.long_history(datetime.date(2026, 4, 8), datetime.date(2026, 10, 14))
        page = self.open(history=history)
        count = lambda: len(page.get_attribute("#trendChart .trend-line", "points").split())
        self.assertTrue(page.is_checked('input[name="trendRange"][value="30d"]'))
        self.assertEqual(count(), 30)
        self.pick_range(page, "5d")
        self.assertEqual(count(), 5)
        self.pick_range(page, "1y")
        self.assertEqual(count(), len(history))

    def test_text_follows_the_range(self):
        history = self.long_history(datetime.date(2026, 4, 8), datetime.date(2026, 10, 14))
        page = self.open(history=history)
        self.pick_range(page, "5d")
        self.assertEqual(self.text("trendText"),
                         "The average is %.3f. Up 0.4 ct since 8 Oct." % history[-1]["petrol95"])

    def test_one_year_says_when_the_data_starts(self):
        history = self.long_history(datetime.date(2026, 4, 8), datetime.date(2026, 10, 14))
        page = self.open(history=history)
        self.assertNotIn("Data starts", self.text("trendText"))
        self.pick_range(page, "1y")
        self.assertIn("Data starts 8 Apr 2026.", self.text("trendText"))

    def test_one_year_stops_at_twelve_months(self):
        history = self.long_history(datetime.date(2025, 1, 1), datetime.date(2026, 10, 14))
        page = self.open(history=history)
        self.pick_range(page, "1y")
        self.assertNotIn("Data starts", self.text("trendText"))
        kept = [h for h in history if h["date"] >= "2025-10-14"]
        self.assertEqual(len(page.get_attribute("#trendChart .trend-line", "points").split()), len(kept))

    def test_range_is_remembered(self):
        page = self.open(history=self.TREND)
        self.pick_range(page, "5d")
        self.reload()
        page.wait_for_selector("#priceTrend:not([hidden])")
        self.assertTrue(page.is_checked('input[name="trendRange"][value="5d"]'))
        self.assertEqual(len(page.get_attribute("#trendChart .trend-line", "points").split()), 5)

    def test_axes_label_time_and_price(self):
        history = self.long_history(datetime.date(2026, 4, 8), datetime.date(2026, 10, 14))
        page = self.open(history=history)
        self.pick_range(page, "1y")
        months = page.locator("#trendChart .trend-xtick").all_text_contents()
        for month in ("May", "Jul", "Oct"):
            self.assertIn(month, months)
        prices = page.locator("#trendChart .trend-ytick").all_text_contents()
        self.assertIn("%.3f" % history[0]["petrol95"], prices)
        self.assertIn("%.3f" % history[-1]["petrol95"], prices)
        self.pick_range(page, "5d")
        days = page.locator("#trendChart .trend-xtick").all_text_contents()
        self.assertIn("14 Oct", days)

    def test_hover_shows_the_date_price_and_change(self):
        page = self.open(history=self.TREND)
        self.assertTrue(page.locator("#trendTip").is_hidden())
        page.mouse.move(*self.point_xy(page, 3))
        self.assertTrue(page.locator("#trendTip").is_visible())
        tip = self.text("trendTip")
        self.assertIn("8 Oct 2026", tip)
        self.assertIn("1.960 € per litre", tip)
        self.assertIn("+2.9 ct", tip)
        self.assertTrue(page.locator("#trendChart .trend-cursor").is_visible())
        page.mouse.move(5, 5)
        self.assertTrue(page.locator("#trendTip").is_hidden())
        self.assertEqual(page.locator("#trendChart .trend-cursor").count(), 0)

    def test_tip_does_not_cover_the_chart(self):
        for width in (1280, 360):
            with self.subTest(width=width):
                page = self.open(width=width, history=self.TREND)
                page.mouse.move(*self.point_xy(page, 3))
                tip = page.locator("#trendTip").bounding_box()
                chart = page.locator("#trendChart").bounding_box()
                self.assertLessEqual(tip["y"] + tip["height"], chart["y"])

    def test_date_labels_do_not_overlap(self):
        history = self.long_history(datetime.date(2026, 4, 8), datetime.date(2026, 10, 14))
        for width in (1280, 360):
            for rng in ("5d", "30d", "1y"):
                with self.subTest(width=width, range=rng):
                    page = self.open(width=width, history=history)
                    self.pick_range(page, rng)
                    boxes = page.evaluate("""[...document.querySelectorAll('#trendChart .trend-xtick')]
                        .map((t) => { const r = t.getBoundingClientRect(); return [r.left, r.right]; })""")
                    self.assertGreaterEqual(len(boxes), 2)
                    for (_, right), (left, _) in zip(boxes, boxes[1:]):
                        self.assertLess(right, left)

    def test_hover_on_the_first_point_has_no_change(self):
        page = self.open(history=self.TREND)
        page.mouse.move(*self.point_xy(page, 0))
        self.assertIn("Start of this range", self.text("trendTip"))

    def test_hover_shows_the_month_on_the_year_chart(self):
        history = self.long_history(datetime.date(2026, 4, 8), datetime.date(2026, 10, 14))
        page = self.open(history=history)
        self.pick_range(page, "1y")
        page.mouse.move(*self.point_xy(page, 40))
        day = datetime.date.fromisoformat(history[40]["date"])
        self.assertIn(day.strftime("%b %Y"), self.text("trendTip"))

    def test_tip_stays_inside_the_screen_on_a_phone(self):
        ctx_page = self.open(width=360, history=self.TREND)
        for index in (0, len(self.TREND) - 1):
            with self.subTest(index=index):
                ctx_page.locator("#trendChart").scroll_into_view_if_needed()
                ctx_page.mouse.move(*self.point_xy(ctx_page, index))
                box = ctx_page.locator("#trendTip").bounding_box()
                self.assertGreaterEqual(box["x"], 0)
                self.assertLessEqual(box["x"] + box["width"], 360)

    def test_touch_shows_the_tip(self):
        page = self.open(history=self.TREND)
        page.locator("#trendChart").scroll_into_view_if_needed()
        page.touchscreen.tap(*self.point_xy(page, 3))
        self.assertIn("8 Oct 2026", self.text("trendTip"))

    def test_keyboard_moves_through_the_points(self):
        page = self.open(history=self.TREND)
        page.focus("#trendChart")
        self.assertIn("14 Oct 2026", self.text("trendTip"))
        page.keyboard.press("ArrowLeft")
        self.assertIn("13 Oct 2026", self.text("trendTip"))
        page.keyboard.press("Home")
        self.assertIn("5 Oct 2026", self.text("trendTip"))
        page.keyboard.press("ArrowLeft")
        self.assertIn("5 Oct 2026", self.text("trendTip"))
        page.keyboard.press("End")
        self.assertIn("14 Oct 2026", self.text("trendTip"))
        page.keyboard.press("Escape")
        self.assertTrue(page.locator("#trendTip").is_hidden())

    def test_changing_range_clears_the_tip(self):
        page = self.open(history=self.TREND)
        page.mouse.move(*self.point_xy(page, 3))
        self.pick_range(page, "5d")
        self.assertTrue(page.locator("#trendTip").is_hidden())


class DrivingTest(Base):
    """The driving type, worked out from the route's speeds."""
    START = None

    def route_speeds(self, **kw):
        page = self.open(**kw)
        self.show("search")
        self.routes["osrm"] = osrm_with_speeds()
        page.fill("#origin", "Vilnius")
        page.fill("#dest", "Kaunas")
        page.press("#dest", "Enter")
        self.wait_view("trip")
        page.click("#cycleChip")
        return page

    def pick_cycle(self, page, value):
        page.locator('label:has(input[name="cycle"][value="%s"])' % value).click()

    def test_route_request_asks_for_speeds_and_legs_carry_a_split(self):
        page = self.route_speeds()
        self.assertIn("annotations=distance,duration", self.osrm_requests[-1])
        self.assertEqual(page.evaluate("lastRoute.legs[0].split"), {"city": 20000, "mixed": 0, "highway": 80000})

    def test_leg_without_speed_details_uses_its_average(self):
        page = self.open()
        self.routes["osrm"] = osrm_legs([(100000, 4200)])   # about 86 km/h
        self.show("search")
        page.fill("#origin", "Vilnius")
        page.fill("#dest", "Kaunas")
        page.press("#dest", "Enter")
        self.wait_view("trip")
        self.assertEqual(page.evaluate("lastRoute.legs[0].split"), {"city": 0, "mixed": 0, "highway": 100000})

    def test_auto_is_the_default_and_shows_the_split(self):
        page = self.route_speeds()
        self.assertTrue(page.is_checked('input[name="cycle"][value="auto"]'))
        self.assertEqual(self.text("cycleNote"), "From the road speeds: 80 km highway, 20 km city.")
        self.assertEqual(self.text("rCons"), "6.6 L/100 km")   # (20 x 9.2 + 80 x 6.0) / 100

    def test_auto_cost_uses_each_part(self):
        page = self.route_speeds()
        self.assertEqual(self.text("rLitres"), "6.6 litres")
        price = float(self.value("price"))
        self.assertEqual(self.text("rCost"), "€%.2f" % (6.64 * price))

    def test_auto_without_route_uses_mixed(self):
        page = self.open()
        self.assertEqual(self.text("cycleNote"), "No route yet, so this uses mixed consumption.")
        self.assertEqual(self.text("rCons"), "7.0 L/100 km")

    def test_typed_distance_drops_the_split(self):
        page = self.route_speeds()
        page.fill("#distance", "50")
        self.assertEqual(self.text("cycleNote"), "No route yet, so this uses mixed consumption.")

    def test_manual_type_still_works(self):
        page = self.route_speeds()
        self.pick_cycle(page, "city")
        self.assertEqual(self.text("rCons"), "9.2 L/100 km")
        self.assertEqual(self.text("cycleNote"), "Uses your car's city consumption for the whole trip.")

    def test_round_trip_auto_doubles(self):
        page = self.route_speeds()
        page.check("#roundTrip")
        self.assertEqual(self.text("rLitres"), "13.3 litres")

    def test_saved_auto_trip_prices_with_its_split(self):
        page = self.route_speeds()
        page.click("#saveTripBtn")
        page.fill("#tripName", "Commute")
        page.click("#saveTrip button[type=submit]")
        page.go_back()
        self.wait_view("home")
        got = page.evaluate("tripCost(trips[0]).trip")
        price = float(self.value("price"))
        self.assertAlmostEqual(got, 6.64 * price, places=6)
        self.assertEqual(page.evaluate("trips[0].cycle"), "auto")

    def test_old_saved_trip_keeps_its_type(self):
        page = self.open()
        page.evaluate("""localStorage.setItem('fc.trips', JSON.stringify([{id: 't1', name: 'Old', origin: null, dest: null,
            stops: [], km: 100, duration: '', legs: {legs: [{meters: 100000, seconds: 4000}], names: ['A', 'B']},
            round: false, cycle: 'city', perWeek: 0}]))""")
        self.reload()
        price = float(self.value("price"))
        self.assertAlmostEqual(page.evaluate("tripCost(trips[0]).trip"), 9.2 * price, places=6)


class CarTest(Base):
    """The car view."""
    START = "car"
    SUMMARY = "Petrol 95, 50 litre tank. Litres per 100 km: 9.2 city, 7.0 mixed, 6.0 highway."

    def cars_saved(self, page):
        return page.evaluate("JSON.parse(localStorage.getItem('fc.cars'))")

    def test_car_card_is_compact(self):
        page = self.open()
        self.assertEqual(self.text("carSummary"), self.SUMMARY)
        self.assertTrue(page.locator("#carForm").is_hidden())
        self.assertEqual(page.locator("#consCity, #consMixed, #consHwy, #addCar").count(), 0)
        self.assertTrue(page.locator("#editCar").is_visible())
        self.assertTrue(page.locator("#newCar").is_visible())

    def test_edit_car_changes_name_fuel_and_consumption(self):
        page = self.open()
        old_id = page.evaluate("carId")
        page.click("#editCar")
        self.assertTrue(page.locator("#carForm").is_visible())
        self.assertEqual(self.value("cfName"), "SEAT Leon 1.8 TSI 132 kW")
        self.assertEqual(self.value("cfMixed"), "7")
        page.fill("#cfName", "My Leon")
        page.select_option("#cfFuel", "diesel")
        page.fill("#cfMixed", "6.5")
        page.click("#cfSave")
        self.assertTrue(page.locator("#carForm").is_hidden())
        self.assertEqual(page.locator("#carSelect option:checked").inner_text(), "2017 My Leon")
        self.assertEqual(self.text("carSummary"), "Diesel, 50 litre tank. Litres per 100 km: 9.2 city, 6.5 mixed, 6.0 highway.")
        self.assertEqual(self.text("priceLabel"), "Diesel, the price your trips use")
        saved = self.cars_saved(page)
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["id"], old_id)
        self.assertEqual(saved[0]["cons"]["mixed"], 6.5)
        self.assertEqual(self.text("rCons"), "6.5 L/100 km")

    def test_add_car_selects_it(self):
        page = self.open()
        page.click("#newCar")
        self.assertEqual(self.value("cfName"), "")
        self.assertTrue(page.locator("#cfDelete").is_hidden())
        page.fill("#cfName", "Skoda Octavia")
        page.fill("#cfYear", "2019")
        page.select_option("#cfFuel", "diesel")
        page.fill("#cfTank", "55")
        page.fill("#cfCity", "6")
        page.fill("#cfMixed", "5")
        page.fill("#cfHwy", "4.5")
        page.click("#cfSave")
        self.assertEqual(page.locator("#carSelect option").count(), 2)
        self.assertEqual(page.locator("#carSelect option:checked").inner_text(), "2019 Skoda Octavia")
        self.assertEqual(self.text("carSummary"), "Diesel, 55 litre tank. Litres per 100 km: 6.0 city, 5.0 mixed, 4.5 highway.")

    def test_cancel_leaves_car_unchanged(self):
        page = self.open()
        page.click("#editCar")
        page.fill("#cfName", "Changed")
        page.click("#cfCancel")
        self.assertTrue(page.locator("#carForm").is_hidden())
        self.assertEqual(self.cars_saved(page) and self.cars_saved(page)[0]["name"] or page.evaluate("car().name"),
                         "SEAT Leon 1.8 TSI 132 kW")

    def test_delete_car(self):
        page = self.open()
        self.add_car(page, "Spare", "diesel")
        self.assertEqual(page.locator("#carSelect option").count(), 2)
        page.click("#editCar")
        self.assertTrue(page.locator("#cfDelete").is_visible())
        seen = []
        page.once("dialog", lambda d: (seen.append(d.message), d.accept()))
        page.click("#cfDelete")
        self.assertEqual(seen, ["Delete Spare? This can't be undone."])
        self.assertEqual(page.locator("#carSelect option").count(), 1)
        self.assertEqual(self.text("carSummary"), self.SUMMARY)
        self.assertEqual(self.text("priceLabel"), "Petrol 95, the price your trips use")
        self.assertEqual(len(self.cars_saved(page)), 1)
        self.assertTrue(page.locator("#carForm").is_hidden())

    def test_delete_hidden_for_last_car(self):
        page = self.open()
        page.click("#editCar")
        self.assertTrue(page.locator("#cfDelete").is_hidden())

    def test_dismissed_delete_keeps_car(self):
        page = self.open()
        self.add_car(page, "Spare", "diesel")
        page.click("#editCar")
        page.once("dialog", lambda d: d.dismiss())
        page.click("#cfDelete")
        self.assertEqual(page.locator("#carSelect option").count(), 2)

    def test_measured_value_updates_summary(self):
        page = self.open()
        page.fill("#mKm", "500")
        page.fill("#mL", "30")
        page.click("#mBtn")
        page.click("#mUse")
        self.assertIn("6.0 mixed, 6.0 highway", self.text("carSummary"))   # mixed is now 6.0

    def test_saving_a_car_keeps_a_typed_price(self):
        page = self.open()
        self.show("prices")
        page.fill("#price", "1.555")
        self.show("car")
        page.click("#editCar")
        page.fill("#cfName", "My Leon")
        page.click("#cfSave")
        self.assertEqual(self.value("price"), "1.555")

    def test_changing_fuel_takes_the_new_fuel_price(self):
        page = self.open()
        self.show("prices")
        page.fill("#price", "1.555")
        self.show("car")
        page.click("#editCar")
        page.select_option("#cfFuel", "diesel")
        page.click("#cfSave")
        self.assertNotEqual(self.value("price"), "1.555")

    def test_using_a_measured_value_keeps_a_typed_price(self):
        page = self.open()
        self.show("prices")
        page.fill("#price", "1.555")
        self.show("car")
        page.fill("#mKm", "500")
        page.fill("#mL", "30")
        page.click("#mBtn")
        page.click("#mUse")
        self.assertEqual(self.value("price"), "1.555")

    def test_measured_value_reaches_an_open_car_form(self):
        page = self.open()
        page.click("#editCar")
        page.fill("#mKm", "500")
        page.fill("#mL", "30")
        page.click("#mBtn")
        page.click("#mUse")
        self.assertEqual(self.value("cfMixed"), "6")
        page.click("#cfSave")
        self.assertEqual(page.evaluate("car().cons.mixed"), 6)

    def test_car_form_fits_a_phone(self):
        page = self.open(width=360)
        page.click("#editCar")
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 360)


class RouteStationsTest(Base):
    """The stations along the route."""

    def test_no_recommendation_text(self):
        a, _, c = self.stations_trio()
        c["p"] = 1.805
        page = self.route_with([a, c])
        self.assertEqual(self.text("rsPlain"),
                         "Prices on this route are within a few cents of each other, so any station will do.")
        self.assertTrue(page.locator("#rsAddRec").is_hidden())

    def test_double_click_on_add_as_stop_adds_one_stop(self):
        page = self.route_with(list(self.stations_trio()))
        page.evaluate("() => { const b = document.getElementById('rsAddRec'); b.click(); b.click(); }")
        page.wait_for_function("document.getElementById('routeBtn').disabled === false")
        page.wait_for_timeout(300)
        self.assertEqual(page.locator("#stops .stoprow").count(), 1)
        self.assertEqual(len(self.osrm_requests), 2)

    def test_add_as_stop_goes_between_existing_stops(self):
        a, b, c = self.stations_trio()
        page = self.open(stations=[a, b, c])
        self.routes["osrm"] = osrm_straight()
        self.show("search")
        page.fill("#origin", "Vilnius")
        page.fill("#dest", "Kaunas")
        page.click("#addStop")
        page.fill("#stop1In", "Kedainiai")     # Photon puts every place at lat 54.9, lng 24.0 + len/100
        page.press("#dest", "Enter")
        self.wait_view("trip")
        page.click("#rsAddRec")
        page.wait_for_function("document.querySelectorAll('#stops .stoprow').length === 2")
        inputs = page.locator("#stops input")
        self.assertTrue(inputs.nth(0).input_value().startswith("Test Oil"))
        self.assertTrue(inputs.nth(1).input_value().startswith("Kedainiai"))

    def test_stop_limit_message(self):
        page = self.open(stations=list(self.stations_trio()))
        self.routes["osrm"] = osrm_straight()
        self.show("search")
        for i in range(1, 9):
            page.evaluate("addStop()")
            page.fill("#stop%dIn" % i, "Town %d" % i)
        self.assertTrue(page.is_disabled("#addStop"))
        page.fill("#origin", "Vilnius")
        page.fill("#dest", "Kaunas")
        page.press("#dest", "Enter")
        self.wait_view("trip")
        page.click("#rsAddRec")
        self.assertEqual(self.text("tripMsg"), "A trip can have up to 8 stops.")
        self.assertEqual(page.locator("#stops .stoprow").count(), 8)

    def test_show_all_after_10(self):
        many = [station("Town%d, Street 1" % i, round(1.8 + i / 1000, 3), 5 + i, 0.3) for i in range(14)]
        page = self.route_with(many)
        page.click("#grab")
        page.click("#routeStations summary")
        self.assertEqual(page.locator("#rsList .st").count(), 10)
        self.assertEqual(self.text("rsShowAll"), "Show all 14")
        page.click("#rsShowAll")
        self.assertEqual(page.locator("#rsList .st").count(), 14)
        self.assertTrue(page.locator("#rsShowAll").is_hidden())

    def test_typed_distance_keeps_the_route_and_says_so(self):
        page = self.route_with(list(self.stations_trio()))
        page.fill("#distance", "80")
        self.assertEqual(self.text("distHint"), "Your own distance. The line on the map stays as it was.")
        self.assertEqual(self.text("rSub"), "80 km")
        self.assertTrue(page.locator("#routeStations").is_visible())

    def test_no_positions_message(self):
        a, b, c = self.stations_trio()
        for s in (a, b, c):
            del s["g"]
        page = self.route_with([a, b, c])
        self.assertEqual(self.text("rsPlain"), "No stations along this route.")
        self.assertTrue(page.locator("#rsList .st").count() == 0)

    def test_network_filter_applies(self):
        page = self.route_with(list(self.stations_trio()))
        self.show("prices")
        page.select_option("#priceNetwork", "Viada")
        page.go_back()
        self.wait_view("trip")
        page.click("#grab")
        page.click("#routeStations summary")
        rows = page.locator("#rsList .st")
        self.assertEqual(rows.count(), 1)
        self.assertIn("Viada", rows.nth(0).inner_text())

    def test_many_stations_render_quickly(self):
        many = [station("Town%d, Street 1" % i, round(1.7 + (i % 50) / 100, 3), (i * 90 / 500), (i % 40) / 10)
                for i in range(500)]
        page = self.route_with(many)
        ms = page.evaluate("() => { const t = performance.now(); renderRouteStations(); return performance.now() - t; }")
        self.assertLess(ms, 300)

    def test_row_click_does_not_change_the_trip(self):
        page = self.route_with(list(self.stations_trio()))
        page.click("#grab")
        page.click("#routeStations summary")
        page.click("#rsList .st >> nth=0")
        self.wait_view("station")
        page.wait_for_timeout(300)
        self.assertEqual(page.locator("#stops .stoprow").count(), 0)
        self.assertEqual(len(self.osrm_requests), 1)

    def test_old_plan_links_open_the_page(self):
        page = self.open()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(self.base + "/index.html#plan")
        page.wait_for_function("mapReady")
        self.assertIn("/fuel-calculator.html", page.url)
        page.goto(self.base + "/trial.html")   # where this design was tried out
        page.wait_for_url("**/fuel-calculator.html")
        self.assertEqual(errors, [])


class PageTest(Base):
    """The name, icons, files and settings of the page."""

    def test_old_name_is_gone_from_what_people_see(self):
        for name in ("index.html", "manifest.webmanifest", "README.md", "fuel-calculator.html"):
            with open(os.path.join(ROOT, name), encoding="utf-8") as f:
                self.assertNotIn("trip fuel calculator</", f.read().lower().replace("litras: trip fuel calculator</", ""), name)

    def test_icons_are_the_right_size_and_home_screen_icon_has_no_transparency(self):
        for name, size, color_type in (("icon-180.png", 180, 2), ("icon-192.png", 192, 6),
                                       ("icon-512.png", 512, 6), ("icon-maskable-512.png", 512, 2)):
            with self.subTest(name), open(os.path.join(ROOT, "icons", name), "rb") as f:
                head = f.read(26)
                self.assertEqual(int.from_bytes(head[16:20], "big"), size)
                self.assertEqual(head[25], color_type)   # 2 = no alpha, 6 = alpha

    def test_theme_is_remembered(self):
        page = self.open()
        self.assertEqual(page.get_attribute("html", "data-theme"), "light")
        page.click("#themeBtn")
        after_click = page.get_attribute("html", "data-theme")
        self.assertEqual(after_click, "dark")
        self.reload()
        self.assertEqual(page.get_attribute("html", "data-theme"), after_click)
        self.assertEqual(page.evaluate("localStorage.getItem('fc.theme')"), '"dark"')

    def test_file_url_has_no_service_worker(self):
        ctx = self.browser.new_context(viewport={"width": 1280, "height": 900}, locale="en-GB")
        self.contexts.append(ctx)
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.route(re.compile(r"^https?://"), lambda r: r.abort())
        page.goto("file://" + os.path.join(ROOT, PAGE))
        page.wait_for_function("document.getElementById('priceState').textContent")
        self.assertTrue(page.input_value("#price"))
        self.assertTrue(page.text_content("#rCost").strip())
        self.assertFalse(page.evaluate("navigator.serviceWorker ? !!navigator.serviceWorker.controller : false"))
        regs = page.evaluate("navigator.serviceWorker ? navigator.serviceWorker.getRegistrations().then(r => r.length, () => 0) : 0")
        self.assertEqual(regs, 0)
        self.assertEqual(errors, [])

    def test_no_secret_tracked(self):
        out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, check=True, capture_output=True).stdout
        files = [f for f in out.decode("utf-8").split("\0") if f]
        self.assertNotIn("config.js", files)
        prefix = ("cb1" + "_").encode()
        for f in files:
            path = os.path.join(ROOT, f)
            if not os.path.isfile(path):
                continue
            with open(path, "rb") as fh:
                self.assertNotIn(prefix, fh.read(), f)

    def test_stop_shows_legs_and_cycle_changes_them(self):
        page = self.open()
        self.routes["osrm"] = osrm_legs([(60000, 3000), (40000, 2400)])
        self.show("search")
        page.fill("#origin", "Vilnius")
        page.fill("#dest", "Kaunas")
        page.click("#addStop")
        page.fill("#stop1In", "Kedainiai")
        page.press("#stop1In", "Enter")
        page.wait_for_selector("#legs:not([hidden])")
        legs = page.locator("#legs li")
        self.assertEqual(legs.count(), 2)
        before = legs.nth(0).inner_text()
        page.click("#cycleChip")
        page.locator('label:has(input[name="cycle"][value="highway"])').click()
        self.assertNotEqual(legs.nth(0).inner_text(), before)
        page.fill("#distance", "80")
        page.wait_for_selector("#legs", state="hidden")

    def test_saved_trip_survives_reload(self):
        page = self.open()
        self.show("search")
        page.fill("#origin", "Vilnius")
        page.fill("#dest", "Kaunas")
        page.press("#dest", "Enter")
        self.wait_view("trip")
        page.click("label:has(#roundTrip)")
        page.click("#grab")
        page.fill("#perWeek", "5")
        page.click("#saveTripBtn")
        page.fill("#tripName", "Home → work")
        page.click("#saveTrip button[type=submit]")
        self.assertIn("Home → work", self.text("tripList"))
        self.reload()
        row = page.locator("#tripList li button")
        self.assertEqual(row.count(), 1)
        self.assertIn("Home → work", row.inner_text())
        row.click()
        self.wait_view("trip")
        self.assertEqual(self.value("perWeek"), "5")
        self.assertTrue(page.is_checked("#roundTrip"))


if __name__ == "__main__":
    unittest.main()
