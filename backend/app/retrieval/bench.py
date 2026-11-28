"""
The bench (the judges who decided a case), cleaned for display and filtering.

Case cards store the bench as the extractor read it from the judgment's
header (app/ingestion/metadata_extractor.extract_bench). Most entries are one
judge ("Justice Munib Akhtar"), but some are not:

    "Mr. Justice Syed Mansoor Ali Shah and Mrs. Justice Ayesha A. Malik"   two judges in one entry
    "Justice Munib Akhtar Const. Petitions No.50/2018, 51/2018 & 63/2011"  a case number run on
    "Justice JAMAL KHAN MANDOKHAIL gfC C.M.A. No.1258712021 IN/AND"        capitals and scan noise
    "Mr. Justice Gulzar Ahmed" / "Justice Gulzar Ahmed"                     the same judge twice

clean_bench() turns a card's bench into one tidy entry per judge, so the
results, the summary, the analysis, the comparison and the Judge filter all
show and match the same names. The stored card is not changed.
"""
from __future__ import annotations

import re

# Where one judge's name ends and the next begins.
# Also wherever "Justice" begins mid-entry: "Justice A Khan Fr Justice B".
_SPLIT_RE = re.compile(r"\s*(?:,|\band\b|&)\s*(?=(?:(?:Mr|Mrs|Ms|Miss)\.?\s+)?Justice\b)|\s+(?=Justice\b)", re.I)
# Titles in front of "Justice", dropped so one judge is written one way.
_LEADING_TITLE_RE = re.compile(r"^(?:(?:Mr|Mrs|Ms|Miss|Hon'?ble|The)\.?\s+)+(?=Justice\b)", re.I)
# Words after a name that are not part of it: case numbers and petition words.
_JUNK_WORDS = {"cma", "cmas", "c.m.a", "c.m.a.", "const", "const.", "petition", "petitions", "no", "no.", "nos",
               "nos.", "in", "and", "in/and", "civil", "criminal", "crl", "crl.", "appeal", "appeals", "of",
               "mr", "mr.", "mrs", "mrs.", "ms", "ms.", "gfc",
               # roles and offices printed beside a name: "Justice Gulzar Ahmed, Judge, SCP Member"
               "judge", "member", "chairman", "appellant", "appellants", "respondent", "respondents",
               "petitioner", "case", "jail", "scp", "sjc", "hcs", "hcb", "hrc", "pakistan"}
_TITLE_WORDS = {"mr", "mr.", "mrs", "mrs.", "ms", "ms."}
# Honorifics that stay after a name: "Justice Mian Saqib Nisar, HCJ".
_SUFFIXES = {"cj", "hcj", "acj", "j"}


def _name_case(name: str) -> str:
    """Words in ALL CAPS in title case ("JAMAL KHAN" -> "Jamal Khan"); initials
    ("A.") and titles ("HCJ") as written."""
    def fix(word: str) -> str:
        letters = [c for c in word if c.isalpha()]
        if len(letters) > 1 and word.isupper() and word.strip(",.").lower() not in ("cj", "hcj", "acj"):
            return word.capitalize()
        return word
    return " ".join(fix(w) for w in name.split())


def _clean_one(entry: str) -> str:
    text = re.sub(r"\s+", " ", str(entry or "")).strip(" ,;.")
    text = _LEADING_TITLE_RE.sub("", text)
    words, kept = text.split(" "), []
    for i, word in enumerate(words):
        # Scanning (OCR) reads a capital I as 1: "1jaz" is Ijaz.
        word = re.sub(r"^1(?=[a-z])", "I", word)
        bare = word.lower().strip(",;")
        # After the name has started: a word with a digit or a symbol, or a
        # petition word, begins a case reference or scanning noise.
        odd = any(ch.isdigit() for ch in word) or re.search(r"[^A-Za-z.,'\-]", word)
        if i == 1 and bare in _TITLE_WORDS:      # "Justice Mr. Manzoor Ahmad Malik"
            continue
        if (i > 1 and odd) or (i >= 1 and bare in _JUNK_WORDS):
            break
        kept.append(word)
    # Stray one- or two-letter scraps at the end ("i", "Fr", "t"), not an
    # initial ("A.") or a title ("CJ").
    while len(kept) > 2 and len(kept[-1].strip(",")) <= 2 and not kept[-1].endswith(".") \
            and kept[-1].strip(",").lower() not in _SUFFIXES:
        kept.pop()
    name = " ".join(kept).strip(" ,;")
    # A trailing ", HCJ" stays; a lone trailing comma does not.
    if "," in name:
        head, _, tail = name.rpartition(",")
        if tail.strip().lower() not in _SUFFIXES:
            name = head if not tail.strip() else name
    return _name_case(name.strip(" ,;"))


def _key(name: str) -> str:
    return re.sub(r"[^a-z]", "", re.sub(r",\s*(?:h?cj|acj|j)\s*$", "", name.lower()))


def clean_bench(bench) -> list[str]:
    """One tidy entry per judge, in the order of the bench, without repeats."""
    entries = bench if isinstance(bench, (list, tuple)) else ([bench] if bench else [])
    out: list[str] = []
    seen: set[str] = set()
    for entry in entries:
        for part in _SPLIT_RE.split(str(entry or "")):
            name = _clean_one(part)
            # A real name: "Justice" and at least one more word.
            if len(name.split()) < 2:
                continue
            key = _key(name)
            if key and key not in seen:
                seen.add(key)
                out.append(name)
    return out


# How a chief justice's title is written ("Cj", "HCJ.", "Cjp", "Chief") -> one form.
_TITLE_FORMS = {"cj": "CJ", "cjp": "CJ", "hcj": "CJ", "hacj": "CJ", "i-icj": "CJ", "chief": "CJ", "acj": "ACJ"}
_TITLE_RE = re.compile(r"(?:,\s*|\s+)(c\.?j\.?p?|h\.?c\.?j|hacj|i-icj|acj|chief|j)\.?\s*$", re.I)


def _split_title(name: str) -> tuple[str, str]:
    """("Justice Gulzar Ahmed", "CJ") from "Justice Gulzar Ahmed, HCJ."."""
    m = _TITLE_RE.search(name)
    if not m or len(name[:m.start()].split()) < 2:
        return name.strip(" ,."), ""
    title = _TITLE_FORMS.get(m.group(1).lower().replace(".", ""), "")
    return name[:m.start()].strip(" ,."), title


def _similar(a: str, b: str) -> bool:
    """Whether two names are one judge's name, one of them misread.

    Word by word, each word a letter or two off ("Alt"/"Ali", "Magbool"/
    "Maqbool"); a word that is a different word ("Riaz"/"Ijaz", "Khan"/
    "Ahmad") makes it a different judge. When scanning split or joined words
    ("Sa Yyed", "MunibAkhtar"), the letters alone, at most one in ten off.
    """
    from app.retrieval.query_spelling import distance

    wa, wb = a.lower().split(), b.lower().split()
    if len(wa) == len(wb):
        total = 0
        for x, y in zip(wa, wb):
            limit = max(1, len(y) // 3)
            d = distance(x, y, limit)
            if d > limit:
                return False
            total += d
        return total <= max(2, len(b) // 7)
    la, lb = re.sub(r"[^a-z]", "", a.lower()), re.sub(r"[^a-z]", "", b.lower())
    limit = max(1, len(lb) // 10)
    return distance(la, lb, limit) <= limit


def canonical_names(counts: dict[str, int], common_min: int = 5, ratio: int = 5) -> dict[str, str]:
    """{name key: the name the judge goes by}, for every name in `counts`
    ({cleaned name: how many cases}).

    Spellings that differ only in capitals and dots are one name, written the
    way the archive writes it most. A rarer name a few letters from a name the
    archive has often ("Justice Muhammad Alt Mazhar", once, next to "Justice
    Muhammad Ali Mazhar", 245 times) is that judge misread by the scanner.
    """
    spellings: dict[str, dict[str, int]] = {}
    for name, k in counts.items():
        base, _ = _split_title(name)
        forms = spellings.setdefault(_key(base), {})
        forms[base] = forms.get(base, 0) + k
    total = {key: sum(v.values()) for key, v in spellings.items()}
    # The way it is written most; mixed-up capitals ("ALl") last.
    best = {key: max(v, key=lambda n, v=v: (not re.search(r"[A-Z]{2}[a-z]|[a-z][A-Z]", n), v[n], -len(n)))
            for key, v in spellings.items()}
    common = sorted((key for key in total if total[key] >= common_min), key=lambda key: -total[key])

    def known_as(name: str, k: int, among) -> str | None:
        for other in among:
            if other != _key(name) and total[other] >= ratio * k and _similar(name, best[other]):
                return other
        return None

    # First, misreadings of a well-known name.
    target = {}
    for key in total:
        found = known_as(best[key], total[key], common)
        if found:
            target[key] = found
    # Then rare names that carry noise or were cut short, matched only to the
    # well-known names that are not misreadings themselves.
    roots = [key for key in common if key not in target]
    for key in total:
        if key in target or total[key] >= common_min:
            continue
        found = None
        words = best[key].split()
        # Scanning noise after the name: "Justice Faisal Arab I Loy",
        # "Justice Munib Akhtar Pta" -> the judge the rest names.
        for drop in (1, 2, 3):
            if len(words) - drop < 2:
                break
            head = " ".join(words[:-drop]).strip(" ,.")
            head = _split_title(head)[0]
            if total.get(_key(head), 0) >= common_min:
                found = _key(head)
            else:
                found = known_as(head, total[key], roots)
            if found:
                break
        # A name cut short: "Justice Sayyed Mazahar", "Justice Umar Ata" ->
        # the one judge whose name begins so (two words at least after "Justice").
        if not found and len(words) >= 3:
            lead = [w.lower() for w in words]
            starts = [o for o in roots if best[o].lower().split()[:len(lead)] == lead]
            if len(starts) == 1 and total[starts[0]] >= ratio * total[key]:
                found = starts[0]
        if found and found != key:
            target[key] = found
    out = {}
    for key in total:
        seen, final = {key}, key
        while final in target and target[final] not in seen:
            final = target[final]
            seen.add(final)
        out[key] = best[final]
    return out


def tidy_bench(bench, canonical: dict[str, str] | None = None) -> list[str]:
    """clean_bench, each name as the judge goes by it (canonical_names), the
    chief justice's title written one way: "Justice Gulzar Ahmed, CJ"."""
    canonical = canonical or {}
    out: list[str] = []
    seen: set[str] = set()
    for name in clean_bench(bench):
        base, title = _split_title(name)
        base = canonical.get(_key(base), base)
        if _key(base) in seen:
            continue
        seen.add(_key(base))
        out.append(f"{base}, {title}" if title else base)
    return out


# A line of the judgment's header naming a judge: "Mr. Justice Syed Mansoor Ali Shah".
_JUSTICE_LINE_RE = re.compile(r"^\s*(?:(?:Mr|Mrs|Ms|Miss)\s*\.?\s*)?Justice\b", re.I)
_TITLE_LINE_RE = re.compile(r"[,.\s]*(?:H?CJ|ACJ|J|Chief Justice)\.?", re.I)


def bench_from_header(text: str) -> list[str]:
    """The judges listed at the head of a judgment, for a case card that has
    none: the extractor (metadata_extractor.extract_bench) reads only lists
    under "PRESENT:", and many judgments head theirs "Bench:" or "Bench-II:".
    The first run of lines naming a Justice, near the top, is the bench.
    """
    names: list[str] = []
    blank = 0
    for line in str(text or "")[:2000].split("\n"):
        if _JUSTICE_LINE_RE.search(line):
            names.append(line.strip())
            blank = 0
        elif names:
            bare = line.strip()
            if not bare:
                blank += 1
                if blank > 1:
                    break
            elif _TITLE_LINE_RE.fullmatch(bare):        # ", CJ" on a line of its own
                names[-1] += ", " + bare.strip(" ,.")
            else:
                break
    return clean_bench(names)


if __name__ == "__main__":
    header = ("SUPREME COURT OF PAKISTAN \n(Appellate Jurisdiction)\n\nBench-II: \nMr. Justice Syed Mansoor Ali Shah \n"
              "Mrs. Justice Ayesha A. Malik\n\nCrl.P.588-L/2023 \n(Against the order of Lahore High Court)\n\n"
              "ORDER \nSyed Mansoor Ali Shah, J. Through this petition, Mr. Justice X held")
    assert bench_from_header(header) == ["Justice Syed Mansoor Ali Shah", "Justice Ayesha A. Malik"], bench_from_header(header)
    assert bench_from_header("Bench:\nMr. Justice Qazi Faez Isa\n, CJ\nMr. Justice Amin-ud-Din Khan\n\nC.A. 1") == \
        ["Justice Qazi Faez Isa, CJ", "Justice Amin-ud-Din Khan"]
    assert bench_from_header("IN THE SUPREME COURT\nORDER SHEET\nCivil Misc. Appeal No.193") == []
    cases = {
        "Mr. Justice Syed Mansoor Ali Shah and Mrs. Justice Ayesha A. Malik":
            ["Justice Syed Mansoor Ali Shah", "Justice Ayesha A. Malik"],
        "Justice Munib Akhtar Const. Petitions No.50/2018, 51/2018 & 63/2011": ["Justice Munib Akhtar"],
        "Justice JAMAL KHAN MANDOKHAIL gfC C.M.A. No.1258712021 IN/AND": ["Justice Jamal Khan Mandokhail"],
        "Justice Mazhar Alam Khan Miankhel CMAs NO.204 AND 233 OF 2017 IN": ["Justice Mazhar Alam Khan Miankhel"],
        "Justice Muhammad Ali Mazhar Mr, Justice Syed Hasan Azhar Rizvi":
            ["Justice Muhammad Ali Mazhar", "Justice Syed Hasan Azhar Rizvi"],
        "Justice Mian Saqib Nisar, HCJ": ["Justice Mian Saqib Nisar, HCJ"],
    }
    for raw, want in cases.items():
        got = clean_bench([raw])
        assert got == want, (raw, got, want)
    assert clean_bench(["Mr. Justice Gulzar Ahmed", "Justice Gulzar Ahmed"]) == ["Justice Gulzar Ahmed"]
    for raw, want in {
        "Justice 1jaz Ul Ahsan | rid": ["Justice Ijaz Ul Ahsan"],
        "Justice Amin-ud-din Khan Fr Justice Jamal Khan Mandokhail i":
            ["Justice Amin-ud-din Khan", "Justice Jamal Khan Mandokhail"],
        "Justice Sayyed Mazahar Ali Akbar Naqvi (,Fgj b": ["Justice Sayyed Mazahar Ali Akbar Naqvi"],
        "Justice Ayesha A. Malik (Ac/t)": ["Justice Ayesha A. Malik"],
        "Justice Musarrat Hilali t Aer)": ["Justice Musarrat Hilali"],
    }.items():
        assert clean_bench([raw]) == want, (raw, clean_bench([raw]), want)
    assert clean_bench(None) == [] and clean_bench("Justice Qazi Faez Isa") == ["Justice Qazi Faez Isa"]
    counts = {"Justice Muhammad Ali Mazhar": 245, "Justice Muhammad Alt Mazhar": 1, "Justice Sajjad": 1,
              "Justice Sajjad Ali Shah": 120, "Justice Gulzar Ahmed, HCJ": 60, "Justice Guizar Ahmed, HCJ": 1,
              "Justice Gulzar Ahmed": 40, "Justice Ch. Ijaz Ahmed": 30, "Justice Sh. Riaz Ahmed": 1,
              "Justice Qazi Muhammad Amin Ahmad": 50, "Justice Qazi Muhammad Amin Khan": 1,
              "Justice Ijaz ul Ahsan": 300, "Justice Ijaz Ul Ahsan": 100, "Justice Jaz Ul Ahsan": 12,
              "Justice MunibAkhtar": 1, "Justice Munib Akhtar": 200, "Justice Sayyed Mazahar ALl Akbar Naqvi": 9,
              "Justice Sayyed Mazahar Ali Akbar Naqvi": 80, "Justice Munib Akhtar Pta": 1, "Justice Sayyed Mazahar": 1}
    canon = canonical_names(counts)

    def as_named(name):
        return tidy_bench([name], canon)
    assert as_named("Justice Muhammad Alt Mazhar") == ["Justice Muhammad Ali Mazhar"]
    assert as_named("Justice Guizar Ahmed, HCJ") == ["Justice Gulzar Ahmed, CJ"]
    assert as_named("Justice Sh. Riaz Ahmed") == ["Justice Sh. Riaz Ahmed"]          # a different judge
    assert as_named("Justice Qazi Muhammad Amin Khan") == ["Justice Qazi Muhammad Amin Khan"]
    assert as_named("Justice Sajjad") == ["Justice Sajjad"]
    assert as_named("Justice Jaz Ul Ahsan") == as_named("Justice Ijaz Ul Ahsan") == ["Justice Ijaz ul Ahsan"]
    assert as_named("Justice MunibAkhtar") == ["Justice Munib Akhtar"]
    assert as_named("Justice Sayyed Mazahar ALl Akbar Naqvi") == ["Justice Sayyed Mazahar Ali Akbar Naqvi"]
    assert tidy_bench(["Justice Muhammad Alt Mazhar", "Justice Muhammad Ali Mazhar"], canon) == ["Justice Muhammad Ali Mazhar"]
    assert tidy_bench(["Mr. Justice Gulzar Ahmed, Cjp"]) == ["Justice Gulzar Ahmed, CJ"]
    assert as_named("Justice Munib Akhtar Pta") == ["Justice Munib Akhtar"]          # noise after the name
    assert as_named("Justice Sayyed Mazahar") == ["Justice Sayyed Mazahar Ali Akbar Naqvi"]  # cut short
    assert as_named("Justice Sajjad") == ["Justice Sajjad"]                          # too short to tell
    assert clean_bench(["Justice Gulzar Ahmed, Judge, Scp Member"]) == ["Justice Gulzar Ahmed"]
    assert clean_bench(["Justice Mr. Manzoor Ahmad Malik"]) == ["Justice Manzoor Ahmad Malik"]
    assert clean_bench(["Justice of Pakistan Chairman", "Justice, Hcs Member"]) == []
    print(f"OK: {len(cases) + 2} bench formats cleaned.")
