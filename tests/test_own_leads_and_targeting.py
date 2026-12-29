"""Fictional data only (example.com-style)."""

from sellbird.agents.scout import industry_on_site
from sellbird.email_style import resign
from sellbird.importer import read_rows


def test_renaming_the_sender_re_signs_only_drafts_the_writer_signed():
    assert resign("Worth a look?\n\nElvira", "Elvira", "Zain Baloch") == "Worth a look?\n\nZain"
    # A sign-off typed by hand stays as written.
    assert resign("Worth a look?\n\nSam", "Elvira", "Zain") == "Worth a look?\n\nSam"


def test_research_publishers_are_not_in_the_industry_they_write_about():
    html = "<html><body>Dental Market Size, Share and Growth Report 2030</body></html>"
    assert industry_on_site(["Dental"], "Acme Intelligence",
                            "Market research reports and consulting", html) is None


def test_a_company_only_joins_the_campaign_of_an_industry_its_site_shows():
    clinic = "<html><body>Our dentists offer family dentistry and implants.</body></html>"
    agency = "<html><body>We build websites and run ads.</body></html>"
    assert industry_on_site(["SaaS", "Dental Clinics"], "Smile Co", "", clinic) == "Dental Clinics"
    assert industry_on_site(["Dental Clinics"], "Web Co", "", agency) is None


def test_a_pasted_list_needs_no_header_row():
    people, problems = read_rows("jane@acme.example\nSam Lee <sam@clinic.example>\n")
    assert [p["email"] for p in people] == ["jane@acme.example", "sam@clinic.example"]
    assert people[1]["first_name"] == "Sam" and not problems


def test_a_csv_industry_column_is_kept_for_campaign_grouping():
    people, _ = read_rows("Email,Company,Industry\njo@smile.example,Smile,Dental\n")
    assert people[0]["industry"] == "Dental"


def test_a_trade_is_known_by_its_own_words():
    html = "<html><body>Air conditioning and furnace repair.</body></html>"
    assert industry_on_site(["HVAC", "Plumbing"], "Cool Co", "", html) == "HVAC"
