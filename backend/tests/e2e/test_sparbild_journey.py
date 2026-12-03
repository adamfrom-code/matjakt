"""H4: PNG från Sparat via Hem, med nedladdning och fildelning."""

import re
import struct
import unittest

from services.data_guard import test_mode_active

if test_mode_active():
    from tests.e2e.test_consumer_journey import HAVE_PLAYWRIGHT, _Server, _skip_reason

    if HAVE_PLAYWRIGHT:
        from playwright.sync_api import expect, sync_playwright


class Sparbild(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        reason = _skip_reason()
        if reason:
            raise unittest.SkipTest(reason)
        cls.server = _Server()
        cls.addClassCleanup(cls.server.close)
        cls.playwright = sync_playwright().start()
        cls.addClassCleanup(cls.playwright.stop)
        try:
            cls.browser = cls.playwright.chromium.launch(headless=True)
        except Exception as error:  # pragma: no cover - Chromium saknas
            raise unittest.SkipTest(f"Chromium kunde inte startas: {str(error)[:120]}") from error
        cls.addClassCleanup(cls.browser.close)

    def sida(self, startskript="", *, verifierad=True, mobil=False):
        context = self.browser.new_context(
            viewport={"width": 390, "height": 844}, is_mobile=mobil, has_touch=mobil,
            locale="sv-SE", service_workers="block", accept_downloads=True,
        )
        self.addCleanup(context.close)
        page = context.new_page()
        page.add_init_script(f"""
            const nu = new Date();
            const dag = [
              nu.getFullYear(), String(nu.getMonth() + 1).padStart(2, "0"), "01"
            ].join("-");
            const post = {{ date: dag, weekKey: "a|b", hasComparison: true, kvitto: true }};
            localStorage.setItem("matjakt-state", JSON.stringify({{
              onboardingComplete: true,
              savingsLog: [
                {{ ...post, savings: 742, exakt: {str(verifierad).lower()} }},
                {{ ...post, weekKey: "c|d", savings: 983, exakt: false }}
              ]
            }}));
            {startskript}
        """)
        page.goto(f"{self.server.base}/app/")
        return page

    def test_verifierad_sparbild_kan_laddas_ned_som_png_utan_delning(self):
        page = self.sida('Object.defineProperty(navigator, "canShare", { value: () => false });')
        page.locator("#openStatsBtn").click()
        expect(page.locator("#sparatSharePreview")).to_be_hidden()
        page.get_by_role("button", name="Dela din månad").click()
        preview = page.locator("#sparatSharePreview")
        expect(preview.locator("img")).to_have_attribute(
            "alt", re.compile(r"^Jag sparade 742 kr hittills i \w+ · matjakt\.store$")
        )
        self.assertEqual(preview.locator("img").evaluate(
            "async image => { await image.decode(); return [image.naturalWidth, image.naturalHeight]; }"
        ), [1080, 1080])
        expect(page.locator("#sparatShareImageBtn")).to_be_hidden()
        with page.expect_download() as händelse:
            preview.get_by_role("link", name="Spara bilden").click()
        fil = händelse.value
        self.assertRegex(fil.suggested_filename, r"^matjakt-sparat-\d{4}-\d{2}\.png$")
        with fil.path().open("rb") as png:
            header = png.read(24)
        self.assertEqual(header[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(struct.unpack(">II", header[16:24]), (1080, 1080))
        page.get_by_role("button", name="Dela din månad").click()
        expect(preview).to_be_hidden()
        expect(preview.locator("img")).not_to_have_attribute("src", re.compile(r".+"))

    def test_fildelning_startar_forst_vid_klick_och_avbrott_behaller_bilden(self):
        page = self.sida("""
            window.delningar = [];
            Object.defineProperty(navigator, "canShare", { value: data =>
              data.files[0] instanceof File && data.files[0].type === "image/png"
            });
            Object.defineProperty(navigator, "share", { value: async data => {
              const [fil] = data.files;
              window.delningar.push([Object.keys(data), fil.name, fil.size]);
              throw new DOMException("Stängde", "AbortError");
            }});
        """, mobil=True)
        page.locator("#openStatsBtn").click()
        page.get_by_role("button", name="Dela din månad").click()
        knapp = page.get_by_role("button", name="Dela bilden")
        expect(knapp).to_be_visible()
        self.assertEqual(page.evaluate("window.delningar"), [])
        knapp.click()
        expect(knapp).to_be_enabled()
        nycklar, namn, storlek = page.evaluate("window.delningar[0]")
        self.assertEqual(nycklar, ["files"])
        self.assertTrue(namn.endswith(".png"))
        self.assertGreater(storlek, 1000)
        expect(page.locator("#sparatShareStatus")).to_have_text("")
        expect(page.get_by_role("link", name="Spara bilden")).to_be_visible()

    def test_uppskattningar_ensamma_ger_ingen_delningsknapp(self):
        page = self.sida(verifierad=False)
        # Öppna historikvyn via befintlig knapp även när ingen kassa prissatts.
        page.locator("#openStatsBtn").evaluate("knapp => knapp.click()")
        expect(page.get_by_role("heading", name="Sparat", exact=True)).to_be_visible()
        expect(page.locator("#sparatShareBtn")).to_be_hidden()
