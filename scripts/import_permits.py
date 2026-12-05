"""
Build src/data/permits.json — housing units permitted per ward per year.

Source: data.cityofchicago.org resource ydr8-5enu, permit_type
"PERMIT - NEW CONSTRUCTION", 2010 onward. This is the open-data API, not
scraping. 2006-2009 is excluded: 2006 has no ward on any record and coordinate
coverage is patchier, so 2010 is the first clean year.

Three corrections do most of the work:

1. NO UNIT COUNT EXISTS. The dataset has 47 real columns and none of them is a
   unit count, so counts are extracted from the free-text work_description.
   ~70% of "new construction" permits are not housing at all (garages, porches,
   event tents, permit revisions) and are classified out.

   The text says "units", "D.U." or "apartments" more or less interchangeably —
   "NEW CONSTRUCTION 12 STORY RESIDENTIAL. 303 RESIDENTIAL APARTMENTS" — so all
   three are read. Counting only the first two left whole towers unclassified.

2. STAGED PERMITS. A large project pulls permits in sequence — caissons, then
   foundation, then full building — each repeating the project's unit count.
   One 339-unit tower appeared three times. Deduplicated on address + unit
   count within a two-year window.

3. THE PERMIT TYPE LIES. Chicago sometimes files a brand-new building as
   PERMIT - RENOVATION/ALTERATION. The Thompson, at 150 N Ashland, has a
   renovation-typed permit reading "FULL BUILDING PERMIT FOR PROPOSED NEW 12
   STORY RESIDENTIAL"; the only new-construction-typed permits at that address
   are a tower crane and a hoist. So renovation permits whose text describes
   new construction are fetched too. Genuine conversions are NOT included —
   this remains a gross new-construction count — and are a separate question.

   But "erect new" and "proposed new" also describe parts of buildings: "ERECT
   NEW DORMER ADDITION", "ERECT NEW 2-CAR GARAGE TO AN EXISTING SINGLE FAMILY
   RESIDENCE", "PROPOSED NEW USE SINGLE FAMILY" on a deconversion. Until
   2026-10-25 every such permit naming a house counted as a new one (about 400
   permits since 2010), and deconversions counted +1 here instead of reaching
   the conversions series as a loss. A renovation-typed permit now counts only
   if its text names a whole new building with no building part in between
   (see renovation_is_new_building); one for a single house must also not
   describe work on an existing building unless it says the old one came down.
   The same holds the other way: a permit typed as new construction for "2
   CAR GARAGE SERVING AN EXISTING 2 STORY SFR" or "ADDITION TO AN EXISTING
   SINGLE FAMILY RESIDENCE" named a house and counted as one (about 340 since
   2010). One-unit permits like that are now left out (see
   accessory_to_existing); coach houses and ADUs still count. A deconversion
   typed as new construction ("DE-CONVERT 2DU TO SINGLE FAMILY") goes to the
   conversions series instead (UNIT_CHANGE).

4. CONVERSIONS ARE A SEPARATE SERIES. An existing building becoming housing
   adds real supply but is not new construction, so it is counted apart rather
   than folded in. Only permits whose text states the change explicitly are
   read: a before-and-after pair ("convert 5 D.U. to 6 D.U."), an explicit
   addition ("to provide 320 new apartments"), or a non-residential building
   converting to N units. Deconversions are the same machinery with the sign
   flipped, so losses come free.

   These are FLOORS. A conversion that never states a count is invisible here,
   and demolition losses are not counted at all.

   Order matters: test for deconversion wording first, or "deconversion of 3
   dwelling units to original 2" reads as +3. A permit whose RESULT is a hotel
   is not housing. And where a permit states a prior count and says "to create
   N" without "add" or "new", N is the total, not the increment.

5. WARD BOUNDARIES MOVED. Wards were redrawn in 2015 and 2023, so a 2012 permit
   carries a ward number that is not today's geography. Every permit is
   reassigned to its current ward by point-in-polygon on its coordinates.
   Validated at 99.87% against 2024+ permits, whose stated ward is already
   current.

   A second set of tables ("atIssue", and "byBoundaryPeriod" split at each
   redistricting) places every permit on the ward map in force on its issue
   date, again by point-in-polygon on its coordinates, using the City's
   full-resolution 2003, 2015 and 2023 boundary files. It answers "whose ward
   was this at the time" rather than "where is this now"; agreement with
   today's map is ~70% for 2010-14 and ~80% for 2015-22. The ward recorded on
   the permit is used only where the coordinates can't place it (missing, or
   on a boundary line): it usually matches, but for days after a
   redistricting it can still carry the old map's number (five housing
   permits, 18 units, in the week after 2023-05-15; GitHub issue #3).

Requires: shapely (build-time only, not a site dependency).
"""
import collections
import datetime
import http.client
import json
import os
import re
import sys
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API = "https://data.cityofchicago.org/resource/ydr8-5enu.json"
WARDS = "https://data.cityofchicago.org/resource/p293-wvbd.geojson"
START_YEAR = 2010
# Smallest project listed individually on the site. Below this a permit is
# usually a house or a two-flat — a private address rather than a development,
# so only the aggregate count is published.
PROJECT_MIN_UNITS = 5
OUT = sys.argv[1] if len(sys.argv) > 1 else "src/data/permits.json"
CACHE = ".permits_cache.json"

# ---- unit extraction ---------------------------------------------------

WORDNUM = {"ONE": 1, "TWO": 2, "THREE": 3, "FOUR": 4, "FIVE": 5, "SIX": 6,
           "SEVEN": 7, "EIGHT": 8, "NINE": 9, "TEN": 10, "ELEVEN": 11, "TWELVE": 12}
NONRES = re.compile(
    r"\bGARAGE\b|\bPORCH\b|\bDECK\b|\bFENCE\b|\bSHED\b|\bCANOPY\b|\bTENT\b|"
    r"\bTEMPORARY\b|\bSTAGE\b|\bTRUSS\b|\bBLEACHER\b|\bANTENNA\b|\bSIGN\b|"
    r"\bPARKING LOT\b|\bFOUNDATION ONLY\b|\bPILES ONLY\b|\bSWIMMING POOL\b|"
    r"\bTOWER\b|\bGREENHOUSE\b|\bPARK\b")
REVISION = re.compile(r"\bREVISION\b|\bREVISE[SD]?\b|\bAMEND")
#: "[ALSO SEE REVISION PERMIT #100862148]" points at a different permit; it does
#: not make this one a revision. Dropped 41 real buildings totalling 1,806 units,
#: including a 499-unit tower, until this was stripped before the test.
CROSS_REF = re.compile(r"[\[(]?\s*(?:ALSO\s+)?SEE\s+(?:REVISION|PERMIT|APPLICATION)[^.\])]*[\])]?")
SFR = re.compile(r"SINGLE\s*-?\s*FAMILY|\bSFR\b")
EXISTING = re.compile(
    r"EXISTING[^.]{0,60}?(?:\b(?:UNITS?|D\.?U\.?)\b|\b\w+[- ]FLAT\b)")
# "UNITBUILDING" is a common run-together; the other tails need a word break.
TAIL = r"(?:UNITS?(?:\b|(?=BUILDING))|D\.\s?U\.?|DU\b)"
# Words that sit between the number and "units": "19 RESIDENTIAL DWELLING
# UNITS", "496 RENTAL UNITS", "34 CONDO UNITS", "(16) NEW RESIDENTIAL UNITS".
# Misspellings included because the permits include them.
ADJ = (r"(?:(?:NEW|DWELLING|DWELING|RESIDENTIAL|RESIDENTAL|EFFICIENCY|APARTMENT|"
       r"RENTAL|CONDO|CONDOMINIUM|STANDARD)\s+){0,3}")
TOTAL = re.compile(
    r"\(?\b(\d{1,3})\)?\s*TOTAL\s+(?:DWELLING\s+|RESIDENTIAL\s+)?" + TAIL
    + r"|TOTAL\s+\(?(\d{1,3})\)?\s*(?:DWELLING\s+|RESIDENTIAL\s+)?" + TAIL
    # "(6) DWELLING TOTAL"
    + r"|\(?\b(\d{1,3})\)?\s*DWELLINGS?\s+TOTAL\b")
NUM = re.compile(r"(?<!CAR )(?<!CAR)\(?\b(\d{1,3})\)?\s*[- ]?\s*" + ADJ + TAIL)
WORD = re.compile(r"\b(" + "|".join(WORDNUM) + r")\s*[- ]?\s*(?:DWELLING\s+)?" + TAIL)
# The one case where two counts are added: a building's standard units and its
# efficiency units stated side by side ("45 STANDARD DWELLING UNITS AND 5
# EFFICIENCY UNITS" is a 50-unit building).
SPLIT = re.compile(
    r"\b(\d{1,3})\s+(?:STANDARD\s+)?(?:DWELLING\s+)?UNITS?(?:\s+(?:AND|\+|&))?\s+"
    r"(\d{1,3})\s+EFFICIENCY\s+(?:DWELLING\s+)?UNITS?")
# "8 TOWNHOMES", "(8) 3-STORY TOWNHOUSES"; not "(TOTAL OF 43 TOWNHOUSES)",
# which describes the complex a few new ones are being added to.
TOWNHOMES = re.compile(r"(?<!TOTAL OF )\(?\b(\d{1,3})\)?\s+(?:NEW\s+|ATTACHED\s+)?"
                       r"(?:\d[- ]STORY\s+)?TOWN\s?HO(?:ME|USE)S\b")
# "3 FLAT", "6-FLAT", "TWO-FLAT". A flat count names the building type, so it
# also appears on porch repairs and deconversions of existing buildings;
# NOT_A_NEW_FLAT keeps those out.
FLATS = re.compile(r"\b(\d{1,2})[- ]FLAT\b")
WORDFLAT = re.compile(r"\b(TWO|THREE|FOUR|SIX|EIGHT)[- ]FLAT\b")
NOT_A_NEW_FLAT = re.compile(
    r"DE-?\s?CONVER|\bREPLACE|\bREPAIR|\bPERGOLA\b|\bRENOVATION\b|\bREHAB|\bALTERATION")
# Permits say "apartments" as often as "units"; TAIL deliberately excludes the
# word because "APARTMENT BUILDING" alone is not a count, so it gets its own
# pattern requiring a preceding number.
APARTMENTS = re.compile(r"\b(\d{1,4})\s+(?:NEW\s+)?(?:RESIDENTIAL\s+)?APARTMENTS?\b")

# ---- renovation permits that are really new buildings --------------------

NEWISH = re.compile(r"NEW CONSTRUCTION|PROPOSED NEW|ERECT NEW|CONSTRUCTION OF A NEW")
_VERB = r"(?:NEW CONSTRUCTION(?: OF)?|CONSTRUCTION OF A NEW|ERECT(?:ION OF)?(?: A)? NEW|PROPOSED NEW)\b"
#: a part of a building, not a building: "ERECT NEW METAL BALCONIES ON 4-STORY BUILDING"
PART = re.compile(r"\b(?:ADDITION|DORMER|GARAGE|PORCH|DECK|BALCON\w*|STAIR\w*|ROOF\w*|PENTHOUSE|"
                  r"PERGOLA|PARTITION\w*|CANOPY|CARPORT|BREEZEWAY|WALLS?|ENTRY|WINDOWS?|FENCE|"
                  r"SECTION|FLOOR|FAMILY ROOM|BEDROOM|KITCHEN)\b")
NEW_MULTI = re.compile(_VERB + r"[^.]{0,80}?\b(?:RESIDENTIAL|BUILDING|BUILIDNG|APARTMENT|TOWN\s?HO(?:ME|USE)S?|"
                       r"\d+[- ]?STORY|[A-Z]+[- ]STORY|\d+[- ]FLAT|UNITS?\b)")
NEW_SINGLE = re.compile(_VERB + r"[^.]{0,80}?\b(?:SINGLE[- ]FAMILY|RESIDENCE|SFR|HOUSE|DWELLING)\b")
#: an addition counts only if it plainly adds units
ADDS_UNITS = re.compile(r"NEW CONSTRUCTION|RESIDENTIAL ADDITION|ADDITION OF \(?\d+\)?\s*D|"
                        r"\d+\)?\s+NEW\s+(?:DWELLING\s+|RESIDENTIAL\s+)?UNITS")
#: work on a building already there (a new building has new porches and garages too)
EXISTING_WORK = re.compile(r"\b(?:ADDITION|DORMER|INTERIOR|REMODEL|REHAB|RENOVAT|ALTERATION|"
                           r"EXISTING|EXISTNG|EXSTG|EXIST\.|EXITING)")
#: the old building came down, so "existing" refers to its foundation or site
REBUILT = re.compile(r"(?:DEMOLI\w*|REMOVE (?:AN |THE )?EXISTING)[^.]{0,50}?\b(?:RESIDENCE|SFR|(?<!ROOF )STRUCTURE|BUILDING|HOUSE)|"
                     r"WRECKING PERMIT|(?:ABOVE|ON TOP OF) (?:THE )?EXISTING|"
                     r"(?:DOWN TO|UP TO) (?:THE )?(?:EXISTING )?FOUNDATION|FIRE DAMAGE|"
                     r"(?:SINGLE[- ]FAMILY|RESIDENCE|SFR)[^.]{0,40}?(?:ON|OVER) (?:THE )?EXISTING (?:PARTIAL )?FOUNDATION")
CONVERSION_WORDS = re.compile(r"DE-?\s?CONVER|\bCONVER|NEW USE")


def renovation_is_new_building(t, units):
    """A renovation-typed permit is new construction only if it builds a whole
    new building. Checked by hand against all 531 such permits, 2010-2026."""
    def whole(pattern):
        return any(not PART.search(m.group(0)) for m in pattern.finditer(t))
    if units and units >= 2:
        if CONVERSION_WORDS.search(t) and "NEW CONSTRUCTION" not in t:
            return False
        if not whole(NEW_MULTI):
            return False
        return not EXISTING_WORK.search(t) or bool(ADDS_UNITS.search(t))
    if CONVERSION_WORDS.search(t) or not whole(NEW_SINGLE):
        return False
    return not EXISTING_WORK.search(t) or bool(REBUILT.search(t))


# ---- new-construction permits that are really for an existing house -----

_VERB_HOUSE = (r"(?:ERECT\w*|EREC|CONSTRUCT\w*|BUILD\w*|NEW CONSTRUCTION|NEW|PROPOSED|REPLACED WITH|"
               r"FULL (?:BUILDING )?PERMIT FOR)\b")
NEW_HOUSE = re.compile(_VERB_HOUSE + r"[^.]{0,80}?\b(?:SINGLE[- ]FAMILY|RESIDEN\w*|SFR|HOUSE|DWELLING|HOME)\b")
#: a coach house or ADU over a garage is a new home
ADU = re.compile(r"COACH\s*HOUSE|\bADU\b|ACCESSORY DWELLING|DWELLING UNIT ABOVE|LIVING (?:SPACE|UNIT) ABOVE")
#: the City's standard designs for new homes: "ISSUED AS A PROTOTYPE BUILDING"
PROTOTYPE = re.compile(r"\bPROTOTYP")
#: parts that come between the verb and the house only when the house isn't new
#: ("ROOF DECK, SINGLE FAMILY RESIDENCE" is fine)
SPAN_PART = re.compile(r"\b(?:ADDITION|DORMER|GARAGE|PORCH|PERGOLA|FENCE|SHED|CARPORT|BREEZEWAY|STAIR\w*|"
                       r"FLOOR|BEDROOM|BATH\w*|KITCHEN|FAMILY ROOM|PATIO|CANOPY)\b")
PART_WORDS = re.compile(r"\b(?:ADDITION|DORMER|GARAGE|PORCH|DECK|PERGOLA|FENCE|SHED|CARPORT|BREEZEWAY|PATIO|SPA|"
                        r"FIREPLACE|STAIRS?|CANOPY|TRELLIS|PARKING PAD|SLAB|ACCESSORY|ALTERATIONS?|INTERIOR|"
                        r"REMODEL\w*|RENOVAT\w*|BATH\w*|BEDROOM)\b")
#: the house is already there: "SERVING AN EXISTING 2 STORY SFR" (and its misspellings),
#: "GARAGE FOR A SINGLE FAMILY RESIDENCE"
HOUSE_THERE = re.compile(r"\bEX[IS]{1,2}T?\w*|\bEXITING\b|\bSERV\w*|\b(?:FOR|TO|AT|ON|OF) (?:(?:A|AN|THE|THIS)\s+)?"
                         r"(?:[^.\s]+\s+){0,8}?(?:SINGLE[- ]FAMILY|SFR|RESIDEN\w*|HOUSE|HOME)\b")
#: "DE-CONVERT 2DU TO SINGLE FAMILY", "CONVERT 3 UNITS TO 4 UNITS": an existing building's unit count changing
UNIT_CHANGE = re.compile(r"DE-?\s?CONVER|CONVERT\w*\s+(?:FROM\s+)?(?:(?:A|AN|THE)\s+)?(?:[\w-]+\s+){0,4}?\(?\d+\)?\s*"
                         r"(?:DU|D\.U|DWELLING|UNITS?|APARTMENTS?)\b[^.]{0,40}?\b(?:TO|INTO)\b")
REPLACES_BUILDING = re.compile(r"TO REPLACE (?:AN |THE )?EXISTING (?!GARAGE|PORCH|DECK)|REPLACED WITH NEW|VACANT LOT")


def new_house_phrase(t):
    """'ERECT 2 STORY FRAME SINGLE FAMILY RESIDENCE': a whole new house, not a
    part of one ('2 STORY ADDITION') or zoning boilerplate ('NO CHANGE,
    PROPOSED SINGLE FAMILY')."""
    for m in NEW_HOUSE.finditer(t):
        span = m.group(0)
        if SPAN_PART.search(span) or re.search(r"\bEX[IS]|NO CHANGE|\bUSE\b", span):
            continue
        if "NO CHANGE" in t[max(0, m.start() - 30):m.start()]:
            continue
        if re.match(r"[^.]{0,30}?\bADDITION\b", t[m.end():]):
            continue
        return True
    return False


def accessory_to_existing(t):
    """A one-unit new-construction permit for a garage, deck, porch, addition
    or renovation at a house already there ('PROPOSED 2 CAR GARAGE SERVING AN
    EXISTING 2 STORY SFR'): not a new house. Checked by hand against samples
    of both outcomes from all 7,227 such permits, 2010-2026."""
    if ADU.search(t) or PROTOTYPE.search(t) or new_house_phrase(t):
        return False
    if REBUILT.search(t) or REPLACES_BUILDING.search(t):
        return False
    return bool(PART_WORDS.search(t) and HOUSE_THERE.search(t))


# ---- conversions -------------------------------------------------------

_U = r"(?:D\.?\s?U\.?S?|DWELLING\s+UNITS?|UNITS?|APARTMENTS?)"
_N = r"\(?(\d{1,4})\)?"
#: "convert 5 D.U. to 6 D.U." — the only unambiguous form, gain or loss
BEFORE_AFTER = re.compile(
    rf"(?:FROM|CONVERT\w*|DECONVERT\w*)\s+(?:EXISTING\s+|EXSTG\s+)?{_N}\s*{_U}"
    rf"[^.]{{0,50}}?\b(?:TO|INTO)\s+(?:A\s+)?{_N}\s*{_U}")
DECONVERSION = re.compile(r"\bDECONVER")
#: "...3 dwelling units to a single family residence"
TO_SINGLE = re.compile(
    rf"(?:CONVERT\w*|DECONVERT\w*|FROM)[^.]{{0,60}}?{_N}\s*{_U}"
    rf"[^.]{{0,40}}?\b(?:TO|INTO)\s+(?:A\s+)?(?:ONE|1|SINGLE)\b")
ADDS = re.compile(rf"(?:\bADD|ADDITION OF|TO PROVIDE|TO CREATE|RESULTING IN)\s+{_N}"
                  rf"\s*(?:NEW\s+)?(?:RESIDENTIAL\s+)?{_U}")
#: distinguishes "add N" (an increment) from "to create N" (possibly a total)
ADD_VERB = re.compile(r"\b(?:ADD|ADDITION OF|ADDING)\b")
ADDS_NEW = re.compile(rf"(?:TO PROVIDE|TO CREATE|RESULTING IN)\s+{_N}\s*NEW\s")
PRIOR_COUNT = re.compile(rf"EXISTING\s+{_N}\s*{_U}|{_N}\s+EXISTING\s*{_U}")
#: a building that was not housing before, so its whole unit count is new
NONRES_SOURCE = re.compile(
    r"\b(OFFICE|WAREHOUSE|FACTORY|SCHOOL|CHURCH|HOTEL|MOTEL|NURSING HOME|HOSPITAL|"
    r"COMMERCIAL|INDUSTRIAL|RETAIL|BANK|THEATER|THEATRE|YMCA|CONVENT|RECTORY|"
    r"MANUFACTURING|STORAGE|FUNERAL|CLUB)\b")
#: hotel rooms are not dwelling units, so a hotel as the RESULT is not housing
HOTEL_RESULT = re.compile(r"(?:INTO|TO)\s+(?:A\s+)?(?:NEW\s+)?(?:BOUTIQUE\s+)?(?:HOTEL|MOTEL|HOSTEL)")
CONVERTS_TO = re.compile(rf"CONVER\w+[^.]{{0,120}}?{_N}[- ]?{_U}")


def conversion_units(desc):
    """
    (units before, units after) for a building being converted, or None where
    the permit does not say plainly enough to tell.

    Returning both sides rather than just the net is what lets a conversion be
    filed under SFH or MFH the same way new construction is: a two-flat
    becoming one house takes 2 out of the multi-family column and puts 1 into
    single-family, which is a different statement from "net -1".
    """
    t = (desc or "").upper()
    if REVISION.search(t):
        return None

    m = BEFORE_AFTER.search(t)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        if 0 < a <= 500 and 0 < b <= 500:
            return a, b

    # deconversion wording must be handled before any gain pattern, or
    # "deconversion of 3 dwelling units to original 2" scores +3
    decon = DECONVERSION.search(t)
    m = TO_SINGLE.search(t)
    if m and (decon or SFR.search(t)):
        a = int(m.group(1))
        if 1 < a <= 20:
            return a, 1
    if decon:
        return None

    m = ADDS.search(t)
    if m:
        n = int(m.group(1))
        if 0 < n <= 500:
            prior = PRIOR_COUNT.search(t)
            if prior:
                p = int(prior.group(1) or prior.group(2))
                if not 0 < p <= 500:
                    return None
                # "to create N" alongside an existing count means N is the
                # total; "add N" means N on top of it
                return (p, n) if not ADD_VERB.search(t) and not ADDS_NEW.search(t) else (p, p + n)
            # no stated prior: units added to a building with none of its own
            return 0, n

    if NONRES_SOURCE.search(t) and not EXISTING.search(t) and not HOTEL_RESULT.search(t):
        m = CONVERTS_TO.search(t)
        if m:
            n = int(m.group(1))
            if 0 < n <= 2000:
                # the building was not housing before, so all of it is new
                return 0, n
    return None


def extract_units(t):
    """Units for the project, or None. Prefers an explicit total; never sums
    (except standard + efficiency, see SPLIT) —
    '32 UNIT BUILDING (INCL. 6 EFFICIENCY UNITS)' is 32, not 38."""
    m = SPLIT.search(t)
    if m:
        return int(m.group(1)) + int(m.group(2))
    m = TOTAL.search(t)
    if m:
        n = int(next(g for g in m.groups() if g))
        if 1 <= n <= 1000:
            return n
    nums = [int(x) for x in NUM.findall(t) if 1 <= int(x) <= 1000]
    m = APARTMENTS.search(t)
    if m and 1 <= int(m.group(1)) <= 2000:
        nums.append(int(m.group(1)))
    nums += [int(x) for x in TOWNHOMES.findall(t) if 1 <= int(x) <= 300]
    new_flat = not NOT_A_NEW_FLAT.search(t)
    if new_flat:
        nums += [int(x) for x in FLATS.findall(t) if 2 <= int(x) <= 24]
    if nums:
        return max(nums)
    w = WORD.search(t)
    if w:
        return WORDNUM[w.group(1)]
    w = WORDFLAT.search(t) if new_flat else None
    return WORDNUM[w.group(1)] if w else None


def title_case(addr):
    """'2740 N HOYNE AVE' -> '2740 N Hoyne Ave', keeping directionals upper."""
    return " ".join(
        part if len(part) == 1 or part.isdigit() else part.capitalize()
        for part in addr.split()
    )


def classify(desc):
    t = CROSS_REF.sub(" ", (desc or "").upper())
    if REVISION.search(t):
        return ("revision", None)
    if not EXISTING.search(t):
        n = extract_units(t)
        if n:
            return ("multi-unit", n)
    if SFR.search(t):
        return ("single family", 1)
    if NONRES.search(t):
        return ("non-residential", 0)
    return ("unclear", None)


# ---- fetch -------------------------------------------------------------

def _ssl_context():
    """python.org macOS builds ship without a usable CA bundle; use certifi's."""
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return None


# The portal sometimes answers a run of requests with 500 or 503 and then
# recovers, so server and network errors are retried after these pauses
# (seconds). Any other 4xx means the query itself is wrong and fails at once.
RETRY_STATUS = {429, 500, 502, 503, 504}
RETRY_WAITS = (10, 30, 90, 180)


def get(url, params):
    q = urllib.parse.urlencode(params)
    name = url.rsplit("/", 1)[-1]
    attempts = len(RETRY_WAITS) + 1
    for attempt, wait in enumerate((*RETRY_WAITS, None), 1):
        try:
            with urllib.request.urlopen(f"{url}?{q}", timeout=180, context=_ssl_context()) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code not in RETRY_STATUS or wait is None:
                raise
            reason = f"HTTP {e.code}"
        except (OSError, http.client.HTTPException) as e:  # timeouts, resets, cut-off reads
            if wait is None:
                raise
            reason = type(e).__name__
        print(f"  {name}: {reason} on attempt {attempt} of {attempts}; retrying in {wait}s")
        time.sleep(wait)


def fetch_permits():
    if os.path.exists(CACHE):
        print(f"  using cached {CACHE}")
        return json.load(open(CACHE))
    print("  fetching permits from the Chicago open data API…")
    rows = get(API, {
        "$select": ("permit_,permit_type,issue_date,ward,reported_cost,work_description,"
                    "street_number,street_direction,street_name,latitude,longitude"),
        "$where": (
            f"issue_date>='{START_YEAR}-01-01' AND ("
            "permit_type='PERMIT - NEW CONSTRUCTION' OR "
            # new buildings mis-typed as renovations — see note 3 above
            "(permit_type='PERMIT - RENOVATION/ALTERATION' AND ("
            "upper(work_description) like '%NEW CONSTRUCTION%' OR "
            "upper(work_description) like '%PROPOSED NEW%' OR "
            "upper(work_description) like '%ERECT NEW%' OR "
            "upper(work_description) like '%CONSTRUCTION OF A NEW%' OR "
            # conversions and deconversions of existing buildings
            "upper(work_description) like '%DWELLING%' OR "
            "upper(work_description) like '%D.U.%' OR "
            "upper(work_description) like '% UNIT%' OR "
            "upper(work_description) like '%APARTMENT%' OR "
            "upper(work_description) like '%RESIDENTIAL%')))"),
        "$limit": 120000,
        "$order": "issue_date",
    })
    json.dump(rows, open(CACHE, "w"))
    return rows


def stated_ward(r):
    """Ward as recorded on the permit — the map in force when it was issued."""
    try:
        w = int(str(r.get("ward") or "").strip())
    except ValueError:
        return None
    return w if 1 <= w <= 50 else None


def aggregate(kept, ward_index):
    """Per-ward, per-year tables keyed on whichever ward is at `ward_index`."""
    dd = lambda: collections.defaultdict(lambda: collections.defaultdict(int))
    units, sfh, mfh, permits = dd(), dd(), dd(), dd()
    projects = collections.defaultdict(list)
    for rec in kept:
        date, n, addr, permit = rec[0], rec[3], rec[4], rec[5]
        w = rec[ward_index]
        if w is None:
            continue
        y = date[:4]
        permits[w][y] += 1
        if n:
            units[w][y] += n
            # A permit for exactly one unit is a house; two or more is a
            # multi-family building. Split on the unit count rather than the
            # classifier's own label, which also calls some 1-unit buildings
            # "multi-unit" simply because the count was stated explicitly.
            if n == 1:
                sfh[w][y] += n
            else:
                mfh[w][y] += n
            if n >= PROJECT_MIN_UNITS:
                projects[w].append({"d": date, "u": n, "a": title_case(addr), "p": permit})
    return {"units": units, "sfh": sfh, "mfh": mfh, "permits": permits, "projects": projects}


def tables(agg):
    """JSON-ready form of aggregate() output."""
    out = {k: {str(w): dict(agg[k][w]) for w in sorted(agg[k])}
           for k in ("units", "sfh", "mfh", "permits")}
    out["projects"] = {str(w): sorted(agg["projects"][w], key=lambda x: -x["u"])
                       for w in sorted(agg["projects"])}
    return out


def in_period(date: str, start: str, end: str | None) -> bool:
    """Boundary periods are half-open: a cutoff-day permit uses the new map."""
    return date >= start and (end is None or date < end)


def conversion_tables(
    records: list[tuple[str, int | None, int | None, int, int, str]],
    ward_index: int,
    *,
    start: str | None = None,
    end: str | None = None,
) -> tuple[dict[int, dict[str, int]], dict[int, dict[str, int]], int]:
    """Deduplicate globally, then optionally restrict to one boundary period."""
    seen = {}
    sfh = collections.defaultdict(lambda: collections.defaultdict(int))
    mfh = collections.defaultdict(lambda: collections.defaultdict(int))
    kept_n = 0
    for rec in records:
        date, before, after, a = rec[0], rec[3], rec[4], rec[5]
        k = (a, before, after)
        prev = seen.get(k)
        if prev and (datetime.date.fromisoformat(date)
                     - datetime.date.fromisoformat(prev)).days <= 730:
            continue
        seen[k] = date
        # Filter AFTER deduplication, so staged conversion permits spanning
        # a redistricting date are still counted only once across maps.
        if start is not None and not in_period(date, start, end):
            continue
        w = rec[ward_index]
        if w is None:
            continue
        kept_n += 1
        y = date[:4]
        # a building leaves the column its old size put it in and joins
        # the one its new size puts it in
        if before == 1:
            sfh[w][y] -= before
        elif before > 1:
            mfh[w][y] -= before
        if after == 1:
            sfh[w][y] += after
        elif after > 1:
            mfh[w][y] += after
    return sfh, mfh, kept_n


def main():
    from shapely.geometry import shape, Point
    from shapely.strtree import STRtree

    rows = fetch_permits()
    print(f"  {len(rows):,} permits fetched since {START_YEAR}")

    boundary_periods = json.loads(
        (Path(__file__).resolve().parents[1] / "src/data/wardBoundaryPeriods.json")
        .read_text(encoding="utf-8")
    )
    # Full-resolution geometry for each map, from the dataset each period cites.
    era_maps = {}
    for period in boundary_periods:
        resource = period["source"].rstrip("/").rsplit("/", 1)[-1]
        g = get(f"https://data.cityofchicago.org/resource/{resource}.geojson", {"$limit": 60})
        feats = [f for f in g["features"]
                 if str(f["properties"].get("ward", "")).strip().isdigit()
                 and 1 <= int(f["properties"]["ward"]) <= 50]
        if len({int(f["properties"]["ward"]) for f in feats}) != 50:
            sys.exit(f"  {period['label']}: expected 50 wards in {resource}")
        ps = [shape(f["geometry"]) for f in feats]
        era_maps[period["id"]] = (ps, [int(f["properties"]["ward"]) for f in feats], STRtree(ps))
    era_stats = collections.Counter()

    def era_ward(r):
        """Ward on the map in force on the issue date, by coordinates; else as recorded."""
        date = (r.get("issue_date") or "")[:10]
        period = next((p for p in boundary_periods if in_period(date, p["start"], p["end"])),
                      boundary_periods[0])
        stated = stated_ward(r)
        lat, lon = r.get("latitude"), r.get("longitude")
        if lat and lon:
            ps, ws, tr = era_maps[period["id"]]
            pt = Point(float(lon), float(lat))
            hits = [ws[i] for i in tr.query(pt) if ps[i].contains(pt)]
            if len(hits) == 1:
                era_stats["placed"] += 1
                if stated is not None and stated != hits[0]:
                    era_stats["stated differs"] += 1
                return hits[0]
        era_stats["fell back to stated ward"] += 1
        return stated

    geo = get(WARDS, {"$limit": 60})
    polys = [shape(f["geometry"]) for f in geo["features"]]
    wnum = [int(f["properties"]["ward"]) for f in geo["features"]]
    tree = STRtree(polys)

    def current_ward(r):
        lat, lon = r.get("latitude"), r.get("longitude")
        if not lat or not lon:
            return None
        p = Point(float(lon), float(lat))
        for i in tree.query(p):
            if polys[i].contains(p):
                return wnum[i]
        return None

    # sanity check the reassignment where the stated ward is already current
    agree = total = 0
    for r in rows:
        if (r.get("issue_date") or "") < "2024-01-01" or not r.get("ward"):
            continue
        w = current_ward(r)
        if w is not None:
            total += 1
            agree += (w == int(r["ward"]))
    rate = agree / total * 100 if total else 0
    print(f"  ward reassignment agrees with stated ward on {rate:.2f}% of {total:,} 2024+ permits")
    if rate < 99:
        print("  WARNING: agreement below 99% — check the boundary file", file=sys.stderr)

    # A permit is new construction if it is typed that way, or if its text
    # describes a whole new building despite a renovation type. Everything
    # else that reached the fetch is a conversion candidate.
    def is_new_build(r):
        t = CROSS_REF.sub(" ", (r.get("work_description") or "").upper())
        units = classify(t)[1]
        if (r.get("permit_type") or "") == "PERMIT - NEW CONSTRUCTION":
            # a garage or addition for an existing house is typed as new construction too,
            # and so is the odd conversion, which belongs in the conversions series
            if (UNIT_CHANGE.search(t) and not ADU.search(t) and not new_house_phrase(t)
                    and not re.search(r"\bNEW\b[^.]{0,20}?\bCONSTRUCTION\b", t)):
                return False
            return not (units == 1 and accessory_to_existing(t))
        return renovation_is_new_building(t, units)

    newbuild = [r for r in rows if is_new_build(r)]
    convrows = [r for r in rows if not is_new_build(r)]
    print(f"  {len(newbuild):,} new-construction permits, "
          f"{len(convrows):,} conversion candidates")

    recs, unmapped, cats = [], 0, collections.Counter()
    for r in newbuild:
        cat, n = classify(r.get("work_description"))
        cats[cat] += 1
        w = current_ward(r)
        if w is None:
            unmapped += 1
        aw = era_ward(r)
        addr = " ".join(str(r.get(f) or "").strip().upper()
                        for f in ("street_number", "street_direction", "street_name"))
        recs.append((r.get("issue_date", "")[:10], w, aw, n, addr, r.get("permit_")))

    # collapse staged permits for one project
    recs.sort(key=lambda x: x[0])
    seen, kept, dropped = {}, [], 0
    for date, w, aw, n, addr, permit in recs:
        if n:
            k = (addr, n)
            prev = seen.get(k)
            if prev and (datetime.date.fromisoformat(date)
                         - datetime.date.fromisoformat(prev)).days <= 730:
                dropped += 1
                continue
            seen[k] = date
        kept.append((date, w, aw, n, addr, permit))

    print(f"  unmapped to a ward: {unmapped} ({unmapped/len(rows)*100:.2f}%)")
    print(f"  collapsed {dropped} staged duplicates")
    print("  classification: " + ", ".join(f"{k} {v}" for k, v in cats.most_common()))

    current = aggregate(kept, ward_index=1)
    at_issue = aggregate(kept, ward_index=2)
    by_ward_year = current["units"]
    moved = sum(1 for rec in kept if rec[1] and rec[2] and rec[1] != rec[2])
    print(f"  ward at issue differs from current ward on {moved:,} of {len(kept):,} "
          f"permits ({moved / len(kept) * 100:.1f}%)")

    # ---- conversions -----------------------------------------------------
    # Units move between the single-family and multi-family columns rather
    # than sitting in a bucket of their own, so a two-flat becoming one house
    # reads as -2 multi-family and +1 single-family.
    crecs = []
    for r in convrows:
        ba = conversion_units(r.get("work_description"))
        if not ba or ba[0] == ba[1]:
            continue
        before, after = ba
        a = " ".join(str(r.get(f) or "").strip().upper()
                     for f in ("street_number", "street_direction", "street_name"))
        crecs.append((r.get("issue_date", "")[:10], current_ward(r), era_ward(r),
                      before, after, a))
    crecs.sort(key=lambda x: x[0])

    conv_sfh, conv_mfh, ckept = conversion_tables(crecs, 1)
    ai_sfh, ai_mfh, _ = conversion_tables(crecs, 2)
    ts = sum(sum(v.values()) for v in conv_sfh.values())
    tm = sum(sum(v.values()) for v in conv_mfh.values())
    print(f"  conversions: {ckept:,} permits, single-family {ts:+,}, "
          f"multi-family {tm:+,}, net {ts + tm:+,}")

    print("  ward at issue: " + ", ".join(f"{k} {v:,}" for k, v in era_stats.items()))
    last_date = max(rec[0] for rec in kept)
    years = sorted({rec[0][:4] for rec in kept})
    by_period = {}
    for period in boundary_periods:
        period_records = [rec for rec in kept
                          if in_period(rec[0], period["start"], period["end"])]
        psfh, pmfh, _ = conversion_tables(crecs, 2, start=period["start"], end=period["end"])
        by_period[period["id"]] = {
            **tables(aggregate(period_records, ward_index=2)),
            "conversions": {
                "sfh": {str(w): dict(psfh[w]) for w in sorted(psfh)},
                "mfh": {str(w): dict(pmfh[w]) for w in sorted(pmfh)},
            },
        }
    payload = {
        "meta": {
            "source": "Chicago Building Permits (ydr8-5enu)",
            "firstYear": int(years[0]),
            "lastYear": int(years[-1]),
            "lastDate": last_date,
            "permits": len(newbuild),
            # every permit pulled, new construction and renovation together
            "permitsFetched": len(rows),
            "permitTypes": ["PERMIT - NEW CONSTRUCTION", "PERMIT - RENOVATION/ALTERATION"],
            "unclassifiedShare": round(cats["unclear"] / len(newbuild), 4),
            "note": ("Gross new construction only — excludes conversions, "
                     "deconversions and demolitions. Top-level tables key on "
                     "current (2023) ward boundaries for every year; atIssue "
                     "and byBoundaryPeriod key on the ward map in force on each "
                     "permit's issue date, placed by coordinates."),
            # How the at-issue wards were placed, so disagreement with the
            # ward recorded on the permit stays inspectable.
            "atIssueWards": dict(era_stats),
        },
        "projectMinUnits": PROJECT_MIN_UNITS,
        "conversions": {
            "note": ("Dwelling units created or lost by converting existing "
                     "buildings, where the permit says so plainly, split the same "
                     "way new construction is: a building counts under SFH at one "
                     "unit and MFH at two or more, so a conversion moves units "
                     "between the two columns. A floor, not a total: conversions "
                     "that state no unit count are invisible, and demolitions are "
                     "not counted here."),
            "sfh": {str(w): dict(conv_sfh[w]) for w in sorted(conv_sfh)},
            "mfh": {str(w): dict(conv_mfh[w]) for w in sorted(conv_mfh)},
            "atIssue": {
                "sfh": {str(w): dict(ai_sfh[w]) for w in sorted(ai_sfh)},
                "mfh": {str(w): dict(ai_mfh[w]) for w in sorted(ai_mfh)},
            },
        },
        **tables(current),
        "atIssue": tables(at_issue),
        "byBoundaryPeriod": by_period,
    }
    # Guard against an upstream change silently gutting the data. Permits only
    # accumulate, so a materially smaller pull means the API, the permit_type
    # label or the schema moved — not that Chicago stopped building.
    if os.path.exists(OUT):
        try:
            prev = json.load(open(OUT))
            prev_units = sum(sum(v.values()) for v in prev.get("units", {}).values())
            new_units = sum(sum(v.values()) for v in by_ward_year.values())
            prev_permits = prev.get("meta", {}).get("permits", 0)
            for label, old, new in (("units", prev_units, new_units),
                                    ("permits", prev_permits, len(newbuild))):
                if old and new < old * 0.9:
                    print(f"  REFUSING TO WRITE: {label} fell from {old:,} to {new:,} "
                          f"({new / old * 100:.0f}% of previous). Check the upstream dataset.",
                          file=sys.stderr)
                    sys.exit(1)
        except (ValueError, KeyError) as e:
            print(f"  note: could not compare against existing output ({e})")

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump(payload, open(OUT, "w"), indent=1)
    tot = sum(sum(v.values()) for v in by_ward_year.values())
    print(f"  wrote {OUT}: {len(by_ward_year)} wards, {years[0]}-{years[-1]}, {tot:,} units")


if __name__ == "__main__":
    main()
