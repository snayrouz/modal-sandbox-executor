import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "check_secrets", Path(__file__).resolve().parents[1] / "scripts" / "check_secrets.py")
cs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cs)

# Fake key material is assembled at runtime so this file never contains a match.
FAKE_FW = "fw_" + "A1b2C3d4" * 3
FAKE_ANT = "sk-ant-" + "x" * 30


def test_detects_known_formats_and_env_values():
    text = f"key = '{FAKE_FW}'\nother = 'ok'\nx = '{FAKE_ANT}'"
    hits = cs.scan_text("f.py", text, {})
    assert any("fireworks" in h for h in hits) and any("anthropic" in h for h in hits)
    hits = cs.scan_text("f.py", "value is plainsecretvalue123", {"FAL_KEY": "plainsecretvalue123"})
    assert hits == ["f.py:1: contains the value of $FAL_KEY"]


def test_hit_lines_never_contain_the_secret():
    hits = cs.scan_text("f.py", f"k='{FAKE_FW}'", {})
    assert hits and all(FAKE_FW not in h for h in hits)


def test_clean_text_and_env_lookups_pass():
    text = 'api_key = os.environ["FIREWORKS_API_KEY"]\nheaders = {"Authorization": f"Bearer {key}"}'
    assert cs.scan_text("f.py", text, {}) == []
