"""Installer input is checked before account, admission or unit effects."""
import json
import os
import sys

import boring_deploy
import pytest

from boring_pirates.common.ipc import settings
from test_install import host, release, ctx, installed, recording_ctx, unit_environment

# install_steps.py runs inside the deploy launcher, which needs Python 3.12 or newer.


@pytest.mark.parametrize("provider,endpoint", [
    ("mistral", "http://host/v1"), ("openai_compat", ""), ("openai_compat", None),
    ("openai_compat", "file:///tmp/server"), ("openai_compat", "http://user:key@host/v1"),
    ("openai_compat", "http://host:bad/v1"), ("openai_compat", "http://host/v1?key=x"),
])
def test_bad_endpoint_has_no_install_effect(host, provider, endpoint):
    probe, calls, _ = recording_ctx(host, "mo")
    with pytest.raises(boring_deploy.Failure):
        host.install.install(probe, {"provider": provider, "endpoint": endpoint})
    assert calls == []
    assert not probe.home.exists()
    assert list(host.config.iterdir()) == []
    assert list(host.units.iterdir()) == []


def test_install_default_flavour_parses_with_compat_settings(host, tmp_path):
    path = installed(host, tmp_path)
    old = json.loads(path.read_text())
    site = host.install.site_document(
        host.release, name="mo", home=tmp_path/"home",
        provider="openai_compat", model="qwen3.5:9b-q8_0",
        authority=old["service_authority"],
        endpoint="http://model.example.test:11434/v1")
    for key in ("checkout", "descriptor_file"):
        site[key] = old[key]
    site["profiles"]["default"]["handbook"] = None
    path.write_text(json.dumps(site))
    (tmp_path / "credentials" / "openai_compat-api-key").write_text("local")
    parsed = settings(path, environment=unit_environment(tmp_path))
    assert parsed.provider_endpoint == "http://model.example.test:11434/v1"
    assert parsed.profiles["default"].settings == {
        "max_tokens": 2048, "keep_reasoning": False, "reasoning_effort": "none"}


def test_openai_takes_no_endpoint_and_installs_its_block(host, tmp_path):
    assert host.install.provider_endpoint("openai", "") is None
    assert host.install.provider_endpoint("openai", "https://gateway.example.test/v1/") == "https://gateway.example.test/v1"
    path = installed(host, tmp_path)
    old = json.loads(path.read_text())
    site = host.install.site_document(host.release, name="mo", home=tmp_path/"home", provider="openai",
                                      model="gpt-6-luna", authority=old["service_authority"])
    assert "provider_endpoint" not in site
    assert site["profiles"]["default"]["openai"] == {"max_output_tokens": 8192}


def test_anthropic_takes_no_endpoint_and_installs_its_block(host, tmp_path):
    assert host.install.provider_endpoint("anthropic", "") is None
    path = installed(host, tmp_path)
    old = json.loads(path.read_text())
    site = host.install.site_document(host.release, name="mo", home=tmp_path/"home", provider="anthropic",
                                      model="claude-haiku-5-5", authority=old["service_authority"])
    assert "provider_endpoint" not in site
    assert site["profiles"]["default"]["anthropic"] == {"max_tokens": 32000}
