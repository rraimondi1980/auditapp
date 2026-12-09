from dataclasses import dataclass

from app.diff.match import match_line
from app.diff.normalize import fingerprint, normalize_text


@dataclass
class B:
    fingerprint: str
    description_norm: str


def _base(desc: str, sku: str | None = None) -> B:
    return B(fingerprint=fingerprint(sku, desc), description_norm=normalize_text(desc))


BASELINES = [
    _base("Microsoft 365 Business Premium"),
    _base("Adobe Acrobat Pro"),
    _base("Zoom Workplace Pro"),
    _base("Dentrix Ascend Subscription"),
    _base("Acronis Cyber Protect Backup"),
]


def test_exact_match_gives_1():
    desc = "Microsoft 365 Business Premium (25 users) Jan 2027"
    base, conf = match_line(BASELINES, fingerprint(None, desc), normalize_text(desc))
    assert base is BASELINES[0]
    assert conf == 1.0


def test_abbreviated_description_matches():
    desc = "Microsoft 365 Business Prem."
    base, conf = match_line(BASELINES, fingerprint(None, desc), normalize_text(desc))
    assert base is BASELINES[0]
    assert 0.88 <= conf < 1.0


def test_unrelated_lines_do_not_match():
    for desc in ["QuickBooks Online Advanced", "AppFolio Property Manager", "Clio Manage"]:
        base, conf = match_line(BASELINES, fingerprint(None, desc), normalize_text(desc))
        assert base is None, desc
        assert conf == 0.0


def test_no_baselines_means_no_match():
    assert match_line([], "desc:anything", "anything") == (None, 0.0)
