"""Browser tests for the trial of the new design (trial.html).

The outside services are mocked with the helpers of test_app.py. The map library loads from its CDN; set
FC_MAPLIBRE_DIR to a folder with its dist files to serve it from disk instead.
"""
import functools
import http.server
import json
import os
import re
import threading
import unittest

from playwright.sync_api import sync_playwright

import test_app as base

TILEJSON = {"tilejson": "3.0.0", "tiles": ["https://tiles.openfreemap.org/planet/test/{z}/{x}/{y}.pbf"], "minzoom": 0, "maxzoom": 14}
PLACE = {"lat": 54.9, "lng": 23.9, "label": "Kaunas, Lithuania"}


class TrialTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        handler = functools.partial(base.QuietHandler, directory=base.ROOT)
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

    setUp = base.AppTest.setUp
    close_contexts = base.AppTest.close_contexts
    text, value = base.AppTest.text, base.AppTest.value
    _json, _photon, _osrm, _ors = base.AppTest._json, base.AppTest._photon, base.AppTest._osrm, base.AppTest._ors
    _nominatim, _prices = base.AppTest._nominatim, base.AppTest._prices
    stations_trio = base.AppTest.stations_trio

    def open(self, theme="light", width=390, height=844, prices="fixture", history=(), geo="hold", stations=None, storage=None, tiles=True, library=True, motion="reduce"):
        self.history, self.stations = list(history), stations
        ctx = self.browser.new_context(viewport={"width": width, "height": height}, color_scheme=theme, locale="en-GB",
                                       has_touch=True, service_workers="block", reduced_motion=motion)
        self.contexts.append(ctx)
        ctx.add_init_script(base.GEO_STUB.replace("__MODE__", geo))
        for k, v in (storage or {}).items():
            ctx.add_init_script("if (localStorage.getItem(%s) === null) localStorage.setItem(%s, %s);" % (json.dumps(k), json.dumps(k), json.dumps(json.dumps(v))))
        ctx.route(re.compile(r"/prices\.js(\?.*)?$"), lambda r: self._prices(r, prices))
        ctx.route(re.compile(r"^https://photon\.komoot\.io/"), self._photon)
        ctx.route(re.compile(r"^https://router\.project-osrm\.org/"), self._osrm)
        ctx.route(re.compile(r"^https://api\.openrouteservice\.org/"), self._ors)
        ctx.route(re.compile(r"^https://nominatim\.openstreetmap\.org/"), self._nominatim)
        ctx.route(re.compile(r"^https://tiles\.openfreemap\.org/"), lambda r: self._map(r, tiles))
        folder = os.environ.get("FC_MAPLIBRE_DIR")
        if not library:
            ctx.route(re.compile(r"/maplibre-gl@"), lambda r: r.abort())
        elif folder:
            ctx.route(re.compile(r"/maplibre-gl@"), lambda r: r.fulfill(
                path=os.path.join(folder, r.request.url.rsplit("/", 1)[1]), headers=base.CORS))
        page = self.page = ctx.new_page()
        self.errors = []
        page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.addCleanup(lambda: self.assertEqual(self.errors, []))
        page.goto(self.base + "/trial.html")
        if library:
            page.wait_for_function("mapReady")
        return page

    def _map(self, route, ok):
        if not ok:
            route.abort()
        elif route.request.url.endswith("/planet"):
            self._json(route, TILEJSON)
        else:
            route.fulfill(status=200, headers=base.CORS, content_type="application/x-protobuf", body=b"")

    def view(self):
        return self.page.evaluate("view")

    def wait_view(self, name):
        self.page.wait_for_function("v => view === v", arg=name)

    def route_with(self, stations=None, **kw):
        """Opens the app and calculates Vilnius to Kaunas over the straight test route."""
        page = self.open(stations=stations, **kw)
        self.routes["osrm"] = base.osrm_straight()
        page.click("#whereTo")
        page.fill("#origin", "Vilnius")
        page.fill("#dest", "Kaunas")
        page.press("#dest", "Enter")
        self.wait_view("trip")
        return page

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
        with open(os.path.join(base.ROOT, "prices.js"), encoding="utf-8") as f:
            body = f.read()
        data = json.loads(body[body.index("{"):body.rindex("}") + 1])
        munis = sorted({s["m"] for s in data["stations"] if s.get("m")})
        names = page.evaluate("ms => ms.map(muniName)", munis)
        self.assertEqual([n for n in names if "sav." in n], [])
        self.assertEqual(len(set(names)), len(munis))

    # ----- trip -----

    def test_route_shows_the_cost(self):
        page = self.route_with(stations=[base.station("Kaunas", 2.0, 10, 5)])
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
        page.click("#routeBtn")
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
        page.click("#routeBtn")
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
        page = self.route_with(stations=[base.station("Kaunas", 2.0, 10, 5)])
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
        self.routes["osrm"] = base.osrm_straight()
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
        stations = [base.station("Kaunas %d" % i, 1.6 + i / 100, i * 3, (i % 5) / 3) for i in range(30)]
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
        page = self.route_with(stations=[base.station("Kaunas", 2.0, 10, 5)])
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
        self.routes["osrm"] = base.osrm_straight()
        page.click("#whereTo")
        page.fill("#origin", "Vilnius")
        page.fill("#dest", "Kaunas")
        page.click("#routeBtn")
        self.wait_view("trip")
        self.assertTrue(self.text("rCost").startswith("€12."))

    def test_missing_map_background_is_explained(self):
        self.open(tiles=False)
        self.page.wait_for_function("document.getElementById('mapNote').textContent.startsWith(\"The map background isn't\")")

    def test_station_heading(self):
        self.route_with(stations=[base.station("Kaunas", 2.0, 40, 0.5)])
        self.assertRegex(self.text("rsSummary"), r"^1 station along the route$")

    def test_route_without_stations_says_so(self):
        self.route_with(stations=[base.station("Kaunas", 2.0, 10, 40)])
        self.assertEqual(self.text("rsPlain"), "No stations along this route.")

    # ----- motion (the other tests run with it off) -----

    def settled(self):
        self.page.wait_for_function("routeDrawn === 1 && !stopReveal && [...counters.values()].every(c => !c.stop)")

    def test_motion_ends_on_the_right_numbers(self):
        page = self.route_with(stations=[base.station("Kaunas", 2.0, 40, 0.5)], motion="no-preference")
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
        page = self.route_with(stations=[base.station("Kaunas", 2.0, 40, 0.5)], motion="no-preference")
        page.go_back()
        self.wait_view("home")
        self.settled()
        self.assertEqual(page.evaluate("map.getPaintProperty('stations', 'circle-opacity')"), 1)
        page.wait_for_function("document.querySelectorAll('.tag:not(.gone)').length === 1")

    def test_motion_without_the_map(self):
        self.route_with(stations=[base.station("Kaunas", 2.0, 40, 0.5)], motion="no-preference", library=False)
        self.settled()
        self.assertEqual(self.text("rCost"), "€12.60")

    def test_theme_button_with_motion(self):
        page = self.open(motion="no-preference")
        page.click("#themeBtn")
        page.wait_for_function("document.documentElement.dataset.theme === 'dark' && mapReady")
        page.wait_for_function("!document.getAnimations().some(a => a.effect.pseudoElement)")
        page.click("#themeBtn")
        page.wait_for_function("document.documentElement.dataset.theme === 'light'")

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


if __name__ == "__main__":
    unittest.main()
