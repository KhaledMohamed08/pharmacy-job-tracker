"""Tests for fetch_jobs.py. They never touch the network.

Run them with:  python3 -m unittest discover -s tests -v
"""
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import fetch_jobs as f  # noqa: E402


def job(title, text="", location="Worldwide", remote=True, intl=False, level="", **kw):
    return f.job("Test", kw.pop("org", "Org"), title, kw.pop("url", "https://example.test/" + title),
                 location=location, text=text, remote=remote, intl=intl, level=level, **kw)


class FakeResponse:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def read(self):
        return b"{}"


class Run(unittest.TestCase):
    """Runs main() against fake sources in a temporary folder, capturing messages."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.sent = []
        patches = [
            mock.patch.object(f, "OUT", self.tmp / "jobs.json"),
            mock.patch.object(f, "OUTBOX", self.tmp / "outbox.json"),
            mock.patch.object(f, "check_direct_links", lambda old: ({}, [])),
            mock.patch.object(f, "watch_pages", lambda old: ({}, [])),
            mock.patch.object(f.time, "sleep", lambda s: None),
            mock.patch.dict(f.PROFILE, {"notify_min_score": 0}),
            mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "fake", "TELEGRAM_CHAT_ID": "111,222",
                                         "DASHBOARD_URL": "https://dash.test/"}, clear=False),
            mock.patch.object(urllib.request, "urlopen", self.fake_urlopen),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        os.environ.pop("DEFER_NOTIFY", None)
        os.environ.pop("ADMIN_CHAT_ID", None)
        self.addCleanup(shutil.rmtree, self.tmp)

    def fake_urlopen(self, req, timeout=0):
        if getattr(req, "data", None):
            self.sent.append(urllib.parse.parse_qs(req.data.decode()))
        return FakeResponse()

    def run_day(self, sources):
        self.sent.clear()
        with mock.patch.object(f, "SOURCES", sources):
            f.main()
        return json.loads(f.OUT.read_text(encoding="utf-8"))

    def texts(self):
        return [m["text"][0] for m in self.sent]


# ---------------------------------------------------------------- scoring

class Scoring(unittest.TestCase):
    def keeps(self, j):
        return f.score(j) is not None

    def test_hospital_pharmacist_in_cairo_scores_highest(self):
        s, reasons, areas = f.score(job("Clinical Pharmacist", "ICU and inpatient wards.",
                                        location="Nasr City, Cairo, Egypt", remote=False))
        self.assertGreaterEqual(s, 80)
        self.assertIn("Hospital & clinical", areas)
        self.assertIn("Based in Greater Cairo", reasons)

    def test_remote_drug_safety_role_open_to_egypt_scores_well(self):
        s, reasons, areas = f.score(job("Pharmacovigilance Associate", "Open to candidates worldwide."))
        self.assertGreaterEqual(s, 70)
        self.assertIn("Drug safety", areas)

    def test_on_site_jobs_only_in_greater_cairo(self):
        for place in ["Cairo", "Giza, Egypt", "6th of October", "Sheikh Zayed", "Maadi, Cairo"]:
            with self.subTest(place=place):
                self.assertTrue(self.keeps(job("Hospital Pharmacist", location=place, remote=False)))
        for place in ["Alexandria, Egypt", "Mansoura, Egypt", "Riyadh", "Dubai"]:
            with self.subTest(place=place):
                self.assertFalse(self.keeps(job("Hospital Pharmacist", location=place, remote=False)))

    def test_egypt_without_a_city_is_kept_with_a_warning(self):
        s, reasons, _ = f.score(job("Hospital Pharmacist", location="Egypt", remote=False))
        self.assertIn("Check it's in Greater Cairo", reasons)

    def test_excluded_job_types_are_hidden(self):
        cases = [("Community Pharmacist", "", "Org"), ("Retail Pharmacist", "", "Org"), ("Pharmacist", "", "El Ezaby Pharmacy"),
                 ("Medical Representative", "", "Org"), ("Product Specialist", "", "Org"), ("Pharmacy Technician", "", "Org"),
                 ("Pharmacy Assistant", "", "Org"), ("Regulatory Affairs Specialist", "Travel up to 50%.", "Org")]
        for title, text, org in cases:
            with self.subTest(title=title, org=org):
                self.assertFalse(self.keeps(job(title, text, location="Cairo", remote=False, org=org)))

    def test_commercial_roles_are_hidden(self):
        for title in ["Marketing Manager - Hematology", "Access Manager – Oncology", "Haematology Medical Scientific Liaison",
                      "Customer Experience Partner – Rare Diseases", "MSL Oncology", "Brand Executive", "Business Development Lead"]:
            with self.subTest(title=title):
                self.assertFalse(self.keeps(job(title, "Pharmacist with hospital experience.",
                                                location="Cairo", remote=False, pharma=True)))

    def test_foreign_licences_are_hidden(self):
        for text in ["A valid DHA licence is required.", "SCFHS classification required.", "Must pass Prometric.",
                     "Active state pharmacy license required.", "GPhC registration required.", "Saudi licence preferred."]:
            with self.subTest(text=text):
                self.assertFalse(self.keeps(job("Clinical Pharmacist", text)))

    def test_remote_jobs_limited_to_other_countries_are_dropped(self):
        for text in ["Applicants must be located in the United States.",
                     "You must be authorized to work in the US.", "This is a US-based role."]:
            with self.subTest(text=text):
                self.assertFalse(self.keeps(job("Drug Safety Associate", text, location="Remote (check eligibility)")))
        self.assertFalse(self.keeps(job("Drug Safety Associate", location="Remote, India")))
        self.assertTrue(self.keeps(job("Drug Safety Associate", location="Remote, Egypt")))

    def test_quality_and_supply_count_only_in_a_pharma_setting(self):
        self.assertTrue(self.keeps(job("Quality Assurance Specialist", "GMP site", location="Cairo", remote=False, pharma=True)))
        self.assertTrue(self.keeps(job("Procurement Officer", "health products", location="Cairo", remote=False, intl=True)))
        self.assertFalse(self.keeps(job("Supply Chain Planner", "FMCG snacks", location="Cairo", remote=False)))

    def test_quality_and_supply_titles_need_a_medicines_context(self):
        for title, text in [("GHG Inventory Specialist", "Who we are: people who care about climate."),
                            ("Transport, Logistics and Supply Chain Intern", "Trade and development."),
                            ("Technical Validation Consultant", "Fraud research and drugs and crime.")]:
            with self.subTest(title=title):
                self.assertFalse(self.keeps(job(title, text, location="Home-based", intl=True)))
        self.assertTrue(self.keeps(job("Supply Chain Officer", "Procurement of essential medicines.",
                                       location="Cairo", remote=False, intl=True)))

    def test_software_qa_and_testing_jobs_are_hidden(self):
        for title in ["Associate QA Engineer", "QA Testers Wanted to Jump on an AI Assistant project"]:
            with self.subTest(title=title):
                self.assertFalse(self.keeps(job(title, "pharma customers, GMP", pharma=True)))

    def test_remote_jobs_tagged_with_one_place_are_dropped(self):
        for location in ["Lisbon, Lisbon, Portugal", "Brussels, Brussels, Belgium", "Massachusetts - Boston"]:
            with self.subTest(location=location):
                self.assertFalse(self.keeps(job("Drug Safety Associate", location=location, pharma=True)))
        for location, intl in [("Remote | London", True), ("Home-based (Brazil)", True), ("Remote | Caracas", True)]:
            with self.subTest(location=location):
                self.assertFalse(self.keeps(job("Health Supply Chain Specialist", "essential medicines",
                                                location=location, intl=intl, check_location=False)))
        self.assertTrue(self.keeps(job("Health Supply Chain Specialist", "essential medicines",
                                       location="Home-based", intl=True, check_location=False)))

    def test_regulatory_titles_need_a_medicines_context(self):
        self.assertFalse(self.keeps(job("Regulatory Affairs and Licensing Lead", "Crypto payments licences.")))
        self.assertTrue(self.keeps(job("Regulatory Affairs Specialist", "Drug registration with the Egyptian Drug Authority.",
                                       location="New Cairo", remote=False, pharma=True)))

    def test_other_jobs_at_pharma_companies_are_hidden(self):
        self.assertFalse(self.keeps(job("Legal Counsel - Egypt", "regulatory and hospital customers",
                                        location="Cairo, Egypt", remote=False, pharma=True)))

    def test_jobs_asking_more_than_three_years_are_hidden(self):
        for years, kept in ((2, True), (3, True), ("2-4", True), (4, False), (5, False), (8, False)):
            with self.subTest(years=years):
                r = f.score(job("Regulatory Affairs Specialist", f"Drug registration. {years} years of experience",
                                location="Cairo", remote=False))
                self.assertEqual(r is not None, kept)

    def test_senior_titles_are_hidden(self):
        for t in ("Senior Drug Safety Specialist", "Quality Control Section Head", "Regulatory Affairs Manager",
                  "Procurement Officer, P3", "Head of Pharmacy"):
            with self.subTest(title=t):
                self.assertIsNone(f.score(job(t, "Pharmacist. Medicines.", location="Cairo", remote=False)))
        self.assertIsNotNone(f.score(job("Quality Assurance Supervisor", "Pharmacist. GMP.", location="Cairo",
                                         remote=False)))

    def test_insurance_approval_roles_count(self):
        r = f.score(job("Medical Approval Specialist", "Bachelor of Pharmacy. Review pre-authorization requests "
                        "for medical insurance members.", location="Cairo, Egypt", remote=False))
        self.assertIsNotNone(r)
        self.assertIn("Pharmacy role", r[1])
        self.assertIn("Insurance & approvals", r[2])
        self.assertIsNotNone(f.score(job("Claims Reviewer", "Pharmacist to review medical insurance claims.",
                                         location="Cairo, Egypt", remote=False)))
        self.assertIsNone(f.score(job("Claims Reviewer", "Car insurance claims.", location="Cairo, Egypt",
                                      remote=False)))

    def test_arabic_raises_and_native_english_lowers_the_score(self):
        base = f.score(job("Medical Information Pharmacist", "Hospital background"))[0]
        self.assertGreater(f.score(job("Medical Information Pharmacist", "Hospital background. Arabic speaking."))[0], base)
        lower = f.score(job("Medical Information Pharmacist", "Hospital background. Native English required."))
        self.assertTrue(lower is None or lower[0] < base)

    def test_unsuitable_and_ai_gig_titles_are_hidden(self):
        for title in ["Driver", "Registered Nurse", "Pharmacist - AI Trainer", "Dentist"]:
            with self.subTest(title=title):
                self.assertFalse(self.keeps(job(title, "pharmacist", location="Cairo", remote=False)))

    def test_senior_roles_and_other_languages_are_penalised(self):
        base = f.score(job("Drug Safety Associate"))[0]
        for title in ["German-speaking Drug Safety Associate", "Senior Drug Safety Specialist"]:
            with self.subTest(title=title):
                result = f.score(job(title))
                self.assertTrue(result is None or result[0] < base)

    def test_closed_jobs_are_dropped(self):
        self.assertFalse(self.keeps(job("Clinical Pharmacist", deadline="2000-01-01")))


class Facts(unittest.TestCase):
    def test_qualifications_years_contract_and_pay(self):
        facts = f.key_facts(job("Clinical Pharmacist",
                                "PharmD required. Licensed pharmacist. Minimum of 2 years of experience. "
                                "Salary EGP 15,000 per month. Full-time role."))
        self.assertEqual(facts, {"quals": "PharmD, Pharmacist licence", "years": 2,
                                 "contract": "Full-time", "pay": "EGP 15,000 per month"})

    def test_word_numbers_and_degree_wording(self):
        facts = f.key_facts(job("Regulatory Affairs Specialist",
                                "Bachelor of Pharmacy with two (2) years of relevant professional experience"))
        self.assertEqual(facts["quals"], "B.Pharm")
        self.assertEqual(facts["years"], 2)

    def test_money_without_a_unit_is_not_pay(self):
        self.assertNotIn("pay", f.key_facts(job("Consultant", "A project worth $5 million.")))


class Duplicates(unittest.TestCase):
    def test_same_un_post_on_two_sites_is_listed_once(self):
        a = {"title": "Procurement Officer", "location": "Cairo", "deadline": "2026-12-01T00:00:00Z", "intl": True}
        b = {"title": "Procurement Officer, P3", "location": "Cairo, Egypt", "deadline": "2026-12-02T04:59:59Z", "intl": True}
        later = {**a, "deadline": "2027-02-01T00:00:00Z"}
        self.assertEqual(f.merge_duplicates([a, b]), [a])
        self.assertEqual(len(f.merge_duplicates([a, later])), 2)  # a different post with the same title


class NewSources(unittest.TestCase):
    def test_merck_kgaa_reads_results_embedded_in_the_page(self):
        page = ('<script>phApp.ddo = {"eagerLoadRefineSearch":{"status":200,"hits":1,"totalHits":1,"data":{"jobs":'
                '[{"title":"Regulatory Affairs Specialist","jobId":"R123","cityStateCountry":"Cairo, Egypt",'
                '"descriptionTeaser":"Drug registration","postedDate":"2026-11-10T00:00:00.000+0000"}]}},"other":1};</script>')
        with mock.patch.object(f, "http", lambda url, **kw: page):
            jobs = f.src_merck_kgaa()
        self.assertEqual(jobs[0]["title"], "Regulatory Affairs Specialist")
        self.assertEqual(jobs[0]["location"], "Cairo, Egypt")
        self.assertTrue(jobs[0]["pharma"])
        self.assertTrue(jobs[0]["url"].endswith("/job/R123"))

    def test_workable_jobs_in_egypt(self):
        page = json.dumps({"jobs": [{
            "id": "1", "title": "Pharmacovigilance Specialist", "url": "https://jobs.workable.test/1",
            "employmentType": "Part-time", "workplace": "hybrid",
            "description": "<p>Bachelor's degree in Pharmacy.</p>", "requirementsSection": "",
            "location": {"city": "Giza", "subregion": "El Omraniya", "countryName": "Egypt"},
            "company": {"title": "Eva Pharma"}}]})
        with mock.patch.object(f, "http", lambda url, **kw: page):
            jobs = f.src_workable()
        self.assertEqual(len(jobs), 1)
        j = jobs[0]
        self.assertEqual((j["org"], j["location"], j["remote"]), ("Eva Pharma", "Giza, El Omraniya, Egypt", False))
        self.assertEqual(f.key_facts(j).get("contract"), "Part-time")
        self.assertIn("Based in Greater Cairo", f.score(j)[1])

    def test_engineers_and_assistants_at_pharmacy_companies_are_hidden(self):
        for t in ("Backend Engineer, Pharmacy Integrations", "Executive Assistant - Global Supply Chain"):
            self.assertIsNone(f.score(job(t, "Pharmacy degree. Pharmacist. Medicines supply chain.",
                                          location="Cairo, Egypt", remote=False)), t)

    def test_successfactors_tile_layout_gives_the_location(self):
        page = ('<li class="job-tile job-id-1 job-row-index-1"><a href="/job/Cairo-QA-Pharmacist/1/">QA Pharmacist</a>'
                '<div class="section-field location fontcolor1"><span>Location</span> Cairo, Egypt</div></li>')
        calls = []
        def fake(url, **kw):
            calls.append(url)
            return page if "/search/" in url else "GMP site. Pharmacist."
        with mock.patch.object(f, "http", fake):
            jobs = f.src_boehringer()
        self.assertEqual(jobs[0]["location"], "Cairo, Egypt")
        self.assertTrue(f.score(jobs[0]))
        self.assertIn("q=Egypt", calls[0])


class TimeLimit(unittest.TestCase):
    def test_requests_stop_once_the_run_is_out_of_time(self):
        with mock.patch.object(f, "DEADLINE", [f.time.time() - 1]), \
             mock.patch.object(urllib.request, "urlopen", lambda *a, **k: self.fail("should not fetch")):
            with self.assertRaises(f.OutOfTime):
                f.http("https://example.test/")


class WorkdayLimits(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(f, "WORKDAY_BLOCKED", [0])
        p.start()
        self.addCleanup(p.stop)

    def test_refused_requests_wait_and_retry(self):
        calls = []

        def fake(url, data=None, **kw):
            calls.append(url)
            if len(calls) < 3:
                raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None)
            return {"total": 0}
        with mock.patch.object(f, "http_json", fake), mock.patch.object(f.time, "sleep", lambda s: None):
            self.assertEqual(f.workday_json("https://x.test/jobs"), {"total": 0})
        self.assertEqual(len(calls), 3)

    def test_other_errors_are_not_retried(self):
        def fake(url, data=None, **kw):
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        with mock.patch.object(f, "http_json", fake), mock.patch.object(f.time, "sleep", lambda s: None):
            with self.assertRaises(urllib.error.HTTPError):
                f.workday_json("https://x.test/jobs")

    def test_company_jobs_far_away_are_not_opened(self):
        self.assertTrue(f.reachable("Drug Safety Associate", "Cairo, Egypt"))
        self.assertTrue(f.reachable("Drug Safety Associate", "3 Locations"))
        self.assertTrue(f.reachable("Drug Safety Associate", "Remote, EMEA"))
        self.assertFalse(f.reachable("Drug Safety Associate", "Bangalore, India"))

    def test_failures_name_the_http_code(self):
        companies = [("A", "a.wd1", "a", "S"), ("B", "b.wd1", "b", "S")]

        def fake(url, data=None, **kw):
            raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None)
        with mock.patch.object(f, "http_json", fake), mock.patch.object(f.time, "sleep", lambda s: None), \
             mock.patch.object(f, "FAILED_ORGS", set()), mock.patch.object(f, "WORKDAY_BLOCKED", [0]):
            with self.assertRaisesRegex(RuntimeError, "HTTP 429|refused this server"):
                f.workday_search(companies, ["Egypt"])

    def test_a_blocked_server_stops_asking_workday(self):
        calls = []

        def fake(url, data=None, **kw):
            calls.append(url)
            raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None)
        with mock.patch.object(f, "http_json", fake), mock.patch.object(f.time, "sleep", lambda s: None), \
             mock.patch.object(f, "WORKDAY_BLOCKED", [0]):
            for _ in range(2):
                with self.assertRaises(urllib.error.HTTPError if not f.WORKDAY_BLOCKED[0] else f.WorkdayBlocked):
                    f.workday_json("https://x.test/jobs")
            asked = len(calls)
            with self.assertRaises(f.WorkdayBlocked):
                f.workday_json("https://x.test/jobs")
            self.assertEqual(len(calls), asked)


class WatchPages(unittest.TestCase):
    PLACE = [{"group": "G", "items": [{"id": "x", "name": "X Hospital", "link": "https://x.test/",
                                        "watch": "https://x.test/careers", "what": "", "tip": ""}]}]

    def run_watch(self, body, old):
        with mock.patch.object(f, "http", lambda url, **kw: body), \
             mock.patch.object(pathlib.Path, "read_text", lambda self, **kw: json.dumps(WatchPages.PLACE)), \
             mock.patch.object(pathlib.Path, "exists", lambda self: True):
            return f.watch_pages(old)

    def test_first_check_only_remembers_the_page(self):
        state, changes = self.run_watch("<h2>Careers</h2><a>Accountant</a>", {})
        self.assertEqual(changes, [])
        self.assertIn("Accountant", state["x"]["known"])

    def test_a_new_line_is_reported_once(self):
        state, _ = self.run_watch("<h2>Careers</h2><a>Accountant</a>", {})
        state, changes = self.run_watch("<h2>Careers</h2><a>Accountant</a><a>Clinical Pharmacist</a>", state)
        self.assertEqual([new for _, new in changes], [["Clinical Pharmacist"]])
        self.assertIn("Clinical Pharmacist", f.watch_message(changes))
        state, changes = self.run_watch("<h2>Careers</h2><a>Clinical Pharmacist</a>", state)
        self.assertEqual(changes, [])
        _, changes = self.run_watch("<h2>Careers</h2><a>Accountant</a>", state)
        self.assertEqual(changes, [])  # came back, but was seen before

    def test_a_redesign_is_not_reported(self):
        state, _ = self.run_watch("<h2>Careers</h2>", {})
        body = "".join(f"<p>Brand new section number {i}</p>" for i in range(30))
        _, changes = self.run_watch(body, state)
        self.assertEqual(changes, [])

    def test_scripts_and_menus_are_ignored(self):
        lines = f.page_lines("<nav><a>Home page</a></nav><script>var x = 'Pharmacist';</script><li>Pharmacist</li>")
        self.assertEqual(lines, ["Pharmacist"])


class Andalusia(unittest.TestCase):
    def test_reads_jobs_and_opens_pharmacy_ones(self):
        listing = {"data": {"data": [
            {"title": "Outpatient Pharmacist", "slug": "op", "location": "Egypt", "type": "Full Time",
             "years_experience": 1, "tags": ["Pharmacy"], "short_description": ""},
            {"title": "Pharmacy Manager", "slug": "pm", "location": "Cairo", "type": "Full Time",
             "years_experience": 4, "tags": ["Pharmacy"], "short_description": ""},
            {"title": "Accountant", "slug": "acc", "location": "Cairo", "years_experience": 2, "tags": ["Finance"]}]}}
        opened = []

        def fake(url, **kw):
            if url.endswith("per_page=200"):
                return listing
            opened.append(url)
            return {"data": {"description": "<p>Hospital pharmacy. Dispensing and medication review.</p>",
                             "experience": "Specialist", "posted_date": "2026-12-01"}}
        with mock.patch.object(f, "http_json", fake):
            jobs = f.src_andalusia()
        self.assertEqual(len(jobs), 3)
        self.assertEqual(len(opened), 2)
        op = f.score(jobs[0])
        self.assertIsNotNone(op)
        self.assertIn("Check it's in Greater Cairo", op[1])
        self.assertIsNone(f.score(jobs[1]))  # a manager asking 4 years
        self.assertIsNone(f.score(jobs[2]))


class ApplyEmail(unittest.TestCase):
    def test_only_addresses_given_for_applying(self):
        self.assertEqual(f.apply_email("Please send your CV to jobs@acme.org by Friday."), "jobs@acme.org")
        self.assertEqual(f.apply_email("For privacy questions contact privacy@acme.org."), "")
        self.assertEqual(f.apply_email("Apply: noreply@acme.org"), "")


# ---------------------------------------------------------------- daily run behaviour

class DailyRun(Run):
    def test_new_jobs_are_announced_once(self):
        src = {"A": lambda: [job("Clinical Pharmacist", "Hospital pharmacy")]}
        self.run_day(src)
        self.assertEqual(len(self.texts()), 2)  # one message per chat
        self.run_day(src)
        self.assertEqual(self.texts(), [])

    def test_alerts_link_to_the_dashboard_job(self):
        self.run_day({"A": lambda: [job("Clinical Pharmacist", "Hospital pharmacy")]})
        self.assertRegex(self.texts()[0], r'href="https://dash\.test/#job=[a-z0-9]+&amp;u=')

    def test_a_failed_source_keeps_its_jobs_and_does_not_reannounce(self):
        good = {"A": lambda: [job("Clinical Pharmacist", "Hospital pharmacy")]}

        def broken():
            raise RuntimeError("down")
        self.run_day(good)
        d = self.run_day({"A": broken})
        self.assertEqual(len(d["jobs"]), 1)
        self.run_day(good)
        self.assertEqual(self.texts(), [])

    def test_a_company_that_failed_keeps_its_jobs(self):
        both = [job("Clinical Pharmacist", "Hospital pharmacy", org="X"),
                job("Hospital Pharmacist", "Hospital pharmacy", org="Y")]
        self.run_day({"A": lambda: both})

        def partly():
            f.FAILED_ORGS.add("X")
            return both[1:]
        d = self.run_day({"A": partly})
        self.assertEqual(sorted(j["org"] for j in d["jobs"]), ["X", "Y"])

    def test_different_path_jobs_are_marked_in_alerts(self):
        self.run_day({"A": lambda: [job("Clinical Pharmacist", "Hospital pharmacy"),
                                    job("Healthcare Concierge", "Pharmacist with hospital experience.",
                                        location="Cairo, Egypt", remote=False)]})
        text = self.texts()[0]
        self.assertIn("🧭 <a", text)
        self.assertIn("Different path", text)
        self.assertEqual(text.count("🧭"), 2)  # the concierge job and the legend

    def test_each_alert_gets_a_new_intro(self):
        intros = []
        for n in range(3):
            self.run_day({"A": lambda n=n: [job(f"Clinical Pharmacist number {n}", "Hospital pharmacy")]})
            intros.append(self.texts()[0].split("\n")[0])
        self.assertEqual(len(set(intros)), 3)

    def test_alerts_wait_for_the_website_when_deferred(self):
        os.environ["DEFER_NOTIFY"] = "1"
        self.addCleanup(os.environ.pop, "DEFER_NOTIFY", None)
        self.run_day({"A": lambda: [job("Clinical Pharmacist", "Hospital pharmacy")]})
        self.assertEqual(self.texts(), [])
        box = json.loads(f.OUTBOX.read_text(encoding="utf-8"))
        answers = iter(["2000-01-01T00:00:00Z", box["updated"]])
        with mock.patch.object(f, "http_json", lambda *a, **k: {"updated": next(answers)}):
            f.send_outbox()
        self.assertEqual(len(self.texts()), 2)


class ProblemAlerts(Run):
    def failing(self):
        raise RuntimeError("site changed")

    def test_source_failure_is_reported_once_after_a_day_of_runs(self):
        os.environ["ADMIN_CHAT_ID"] = "999"
        good = lambda: [job("Clinical Pharmacist", "Hospital pharmacy")]  # noqa: E731
        self.run_day({"A": good, "B": good})
        for _ in range(f.SOURCE_FAIL_DAYS - 1):
            self.run_day({"A": good, "B": self.failing})
            self.assertFalse(any("job source" in t for t in self.texts()))
        self.run_day({"A": good, "B": self.failing})
        admin = [m for m in self.sent if "job source" in m["text"][0]]
        self.assertEqual(len(admin), 1)
        self.assertEqual(admin[0]["chat_id"][0], "999")
        self.run_day({"A": good, "B": self.failing})
        self.assertFalse(any("job source" in t for t in self.texts()))
        self.run_day({"A": good, "B": good})
        self.assertTrue(any("Working again: B" in t for t in self.texts()))

    def test_no_matches_at_all_is_reported(self):
        self.run_day({"A": lambda: [job("Driver", location="Paris", remote=False)]})
        self.assertTrue(any("no matching jobs" in t for t in self.texts()))
        self.assertEqual(self.sent[-1]["chat_id"][0], "111")  # first chat when there's no admin chat


class LinkChecks(unittest.TestCase):
    def test_broken_link_reported_after_two_days_and_blocked_sites_skipped(self):
        def fake(req, timeout=0):
            if "cleopatra" in req.full_url:
                raise urllib.error.HTTPError(req.full_url, 404, "nf", {}, io.BytesIO())
            if "bayt" in req.full_url:
                raise urllib.error.HTTPError(req.full_url, 403, "blocked", {}, io.BytesIO())
            return FakeResponse()
        with mock.patch.object(urllib.request, "urlopen", fake):
            links = {}
            for _ in range(f.LINK_FAIL_DAYS - 1):
                links, broken = f.check_direct_links(links)
                self.assertEqual(broken, [])
            self.assertEqual(links["bayt"]["state"], "unknown")
            links, broken = f.check_direct_links(links)
            self.assertEqual([p["id"] for p, _ in broken], ["cleopatra"])
            links, broken = f.check_direct_links(links)
            self.assertEqual(broken, [])


# ---------------------------------------------------------------- project files

class ProjectFiles(unittest.TestCase):
    def test_profile_patterns_compile(self):
        profile = json.loads((ROOT / "profile.json").read_text(encoding="utf-8"))
        for key, value in profile.items():
            if isinstance(value, list) and value and isinstance(value[0], str) and key != "other_languages":
                for pattern in value:
                    re.compile(pattern)

    def test_direct_list_is_valid(self):
        groups = json.loads((ROOT / "docs" / "direct.json").read_text(encoding="utf-8"))
        ids = [p["id"] for g in groups for p in g["items"]]
        self.assertEqual(len(ids), len(set(ids)), "duplicate ids")
        for g in groups:
            for p in g["items"]:
                self.assertTrue(p["link"].startswith("https://"), p["id"])
                self.assertTrue(p["name"] and p["what"] and p["tip"], p["id"])

    def test_enough_intros_and_no_old_names(self):
        quotes = [q for q in (ROOT / "quotes.txt").read_text(encoding="utf-8").splitlines() if q.strip()]
        self.assertGreaterEqual(len(quotes), 30)
        self.assertEqual(len(quotes), len(set(quotes)), "duplicate intros")

    def test_every_area_and_pattern_compiles(self):
        profile = json.loads((ROOT / "profile.json").read_text(encoding="utf-8"))
        for name, cfg in profile["areas"].items():
            with self.subTest(area=name):
                self.assertIsInstance(cfg["weight"], int)
                for pattern in cfg["patterns"]:
                    re.compile(pattern)

    @unittest.skipUnless(shutil.which("node"), "Node.js not installed")
    def test_dashboard_script_has_no_syntax_errors(self):
        page = (ROOT / "docs" / "index.html").read_text(encoding="utf-8")
        script = re.search(r"<script>(.*)</script>", page, re.S).group(1)
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as tmp:
            tmp.write(script)
        self.addCleanup(os.unlink, tmp.name)
        result = subprocess.run(["node", "--check", tmp.name], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
