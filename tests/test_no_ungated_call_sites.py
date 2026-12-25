"""GAR-530 static guard: new dial/send/charge code must go through approval_gate.

Fails if a source file contains an outbound send/charge/dial pattern but never
references ``approval_gate``. Also fails if an auto-merge workflow comes back.
"""
import hashlib
import re
from pathlib import Path

from conftest import ROOT

SKIP_DIRS = {".git", "node_modules", "venv", ".venv", ".venv-gw", ".venv-plat", "__pycache__", "tests", "approval_gate"}

PY_PATTERNS = re.compile(
    r"smtplib\.SMTP|\.sendmail\(|api\.sendgrid\.com|api\.resend\.com|api\.postmarkapp\.com"
    r"|stripe\.[A-Za-z_.]+\.create\(|stripe\.Transfer|stripe\.Payout|/v1/charges|commerce\.coinbase\.com/charges"
    r"|docusign|api\.bland\.ai|bland\.ai/v1/calls|api\.twilio\.com|twilio\.rest|messages\.create\(",
    re.IGNORECASE,
)
JS_PATTERNS = re.compile(
    r"api\.sendgrid\.com|api\.resend\.com|@sendgrid/mail|resend\.emails\.send|nodemailer"
    r"|stripe\.(paymentIntents|checkout\.sessions|transfers|payouts|invoices|charges)\.create"
    r"|/v1/charges|docusign|api\.bland\.ai|api\.twilio\.com",
    re.IGNORECASE,
)
MERGE_PATTERNS = re.compile(
    r"pascalgn/automerge-action|hmarr/auto-approve-action|gh pr merge|enable-pull-request-automerge"
    r"|peter-evans/enable-pull-request-automerge|--auto\b.*merge|merge_method",
    re.IGNORECASE,
)


def _files(exts):
    for path in ROOT.rglob("*"):
        if path.suffix in exts and path.is_file() and not (set(path.relative_to(ROOT).parts) & SKIP_DIRS):
            yield path



# Explicit, operator-reviewed exception for the exact approved GET-only adapter.
# Any source change requires a fresh review and a separately authorized pin update.
READ_ONLY_ADAPTER_PATH = "portal/stripe_live.py"
READ_ONLY_ADAPTER_SHA256 = "11cb25c44a6a4ce78b712bf0a4bb4af50fd6491a092aa68472ee1262685fa0a1"


def _verified_read_only_charge_adapter(path, source):
    return (path.relative_to(ROOT).as_posix() == READ_ONLY_ADAPTER_PATH
            and hashlib.sha256(source).hexdigest() == READ_ONLY_ADAPTER_SHA256)


def _offenders(exts, pattern):
    bad = []
    for path in _files(exts):
        if pattern is PY_PATTERNS and path.relative_to(ROOT).as_posix() == READ_ONLY_ADAPTER_PATH:
            if not _verified_read_only_charge_adapter(path, path.read_bytes()):
                bad.append(f"{READ_ONLY_ADAPTER_PATH}: unreviewed adapter bytes")
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if pattern.search(text) and "approval_gate" not in text:
            bad.append(f"{path.relative_to(ROOT)}: {pattern.search(text).group(0)}")
    return bad


def test_python_send_charge_dial_sites_import_approval_gate():
    assert _offenders({".py"}, PY_PATTERNS) == []



def test_stripe_read_only_exception_rejects_mutations():
    path = ROOT / READ_ONLY_ADAPTER_PATH
    source = path.read_bytes()
    assert _verified_read_only_charge_adapter(path, source)
    for mutation in (
        source.replace(b'method="GET"', b'method="POST"'),
        source + b'\nstripe.PaymentIntent.create(amount=1)\n',
        source + b'\nRequest("https://api.stripe.com/v1/charges")\n',
        source.replace(b'    try:\n        with build_opener',
                       b'    request.method = "POST"\n    request.data = b"amount=1"\n    try:\n        with build_opener', 1),
        source + b'\nfrom urllib.request import urlopen\nurlopen("https://api.stripe.com/v1/charges", data=b"amount=1")\n',
        source + b'\nimport urllib.request\nurllib.request.Request("https://api.stripe.com/v1/charges", data=b"amount=1")\n',
        source + b'\nfrom http.client import HTTPSConnection\nHTTPSConnection("api.stripe.com").request("POST", "/v1/charges")\n',
        source + b'\n# approval_gate\n',
        b'# replacement with no matched charge string\n',
    ):
        assert mutation != source
        assert not _verified_read_only_charge_adapter(path, mutation)
    assert not _verified_read_only_charge_adapter(ROOT / "other.py", source)


def test_adapter_scan_rejects_unreviewed_bytes(tmp_path, monkeypatch):
    monkeypatch.setitem(globals(), "ROOT", tmp_path)
    path = tmp_path / READ_ONLY_ADAPTER_PATH
    path.parent.mkdir()
    for source in (b'# approval_gate\n', b'print("no charge literal")\n'):
        path.write_bytes(source)
        assert _offenders({".py"}, PY_PATTERNS) == [
            f"{READ_ONLY_ADAPTER_PATH}: unreviewed adapter bytes"]


def test_js_send_charge_dial_sites_reference_approval_gate():
    assert _offenders({".js", ".mjs", ".ts"}, JS_PATTERNS) == []


def test_no_auto_merge_workflows():
    wf = ROOT / ".github" / "workflows"
    bad = [p.name for p in wf.glob("*.y*ml") if MERGE_PATTERNS.search(p.read_text())]
    assert bad == []


def test_guard_actually_detects_ungated_code(tmp_path):
    sample = 'import stripe\nstripe.PaymentIntent.create(amount=1)\n'
    assert PY_PATTERNS.search(sample) and "approval_gate" not in sample


def test_codeowners_requires_garrett():
    text = (ROOT / ".github" / "CODEOWNERS").read_text()
    assert re.search(r"^\*\s+@Garrettc123\s*$", text, re.MULTILINE)
