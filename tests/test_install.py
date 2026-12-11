"""deploy/install.py and deploy/steps.py in a release assembled with the real
engine: the Pirates on a host are found as they are (boring-pirate@NAME with
its config), half a Pirate is irregular, the templates render
completely and the default flavour parses. The host steps themselves (accounts,
the Crocodile's pirate-add, units) are proven by the testbed scenario pirate."""
import importlib
from functools import partial
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from deploy_context import deploy_context

import boring_deploy  # the check environment has it (scripts/check.py)

# install_steps.py runs inside the deploy launcher, which needs Python 3.12 or newer.
from boring_deploy import artifact
from boring_pirates.common.ipc import DESCRIPTOR, settings
from boring_pirates.common.profiles import TOOLS, parse_profiles

ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "deploy" / "install"


@pytest.fixture
def release(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    files = {f"install/{p.name}": p for p in sorted(INSTALL.iterdir())}
    files.update({name: ROOT / name for name in ("LICENSE", "COPYING.md")})  # a release carries its licence
    files["deploy.d/pirate_units.py"] = ROOT / "deploy" / "pirate_units.py"  # as scripts/build.py adds it
    archive = artifact.assemble(out, {"component": "boring-pirates", "version": "1.0.0", "runtime": "venv",
                                      "default_home": "/opt/boring-pirates", "python": "python.tar.gz"},
                                ROOT / "deploy/steps.py", files, install=ROOT / "deploy/install.py")
    return archive.parent / "boring-pirates-1.0.0"


@pytest.fixture
def host(release, tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    monkeypatch.syspath_prepend(str(release / "deploy.d"))
    for name in ("install_steps", "boring_install", "steps", "pirate_units"):
        sys.modules.pop(name, None)
    steps = importlib.import_module("steps")
    install = importlib.import_module("install_steps")
    # The real guard, with this ordinary test account standing in for root.
    monkeypatch.setattr(install, "root_input", partial(boring_deploy.root_input, owner=os.getuid()), raising=False)
    units, config = tmp_path / "units", tmp_path / "etc-boring-pirates"
    units.mkdir()
    config.mkdir()
    for module in (steps, steps.pirate_units):
        monkeypatch.setattr(module, "UNITS_DIR", units)
        monkeypatch.setattr(module, "CONFIG_DIR", config)
    reply = tmp_path / "admin-output.json"
    reply.write_bytes((ROOT / "tests/fixtures/admin-list.json").read_bytes())
    admin = tmp_path / "boring-crocodile-admin"
    admin.write_text("#!" + sys.executable + "\n"
                     "import pathlib,sys\n"
                     "if sys.argv[1:] == ['list','--json']:\n"
                     " print(pathlib.Path(__file__).with_name('admin-output.json').read_text())\n"
                     "elif sys.argv[1:] != ['pirate-add','--help']:\n"
                     " raise SystemExit(99)\n")
    admin.chmod(0o755)
    monkeypatch.setattr(install, "CROCODILE", admin)
    monkeypatch.setattr(install, "STATE", tmp_path / "var-lib")
    return SimpleNamespace(steps=steps, install=install, units=units, config=config, release=release,
                           pirate_units=steps.pirate_units, admin_reply=reply)


def ctx(host, instance):
    return deploy_context(instance=instance, home=host.release.parent / "home",
                           run=lambda *a, **k: subprocess.run(a, capture_output=True, text=True)\
                           if a[:3] == (str(host.install.CROCODILE), "list", "--json")\
                           else SimpleNamespace(stdout="", returncode=0))



def test_admin_inventory_contract_and_admitted_callers(host):
    example = {"ponds": ["pond", "garden"], "pirates": {"parrot": 1300},
               "pond_workers": {"pond": 1201, "garden": 1202},
               "public_base_url": "https://example.test"}
    assert json.loads((ROOT / "tests/fixtures/admin-list.json").read_text()) == example
    assert host.install._inventory(ctx(host, "new")) == example
    assert host.install._callers(ctx(host, "new")) == {"parrot": 1300}
    assert not hasattr(host.install, "CROCODILE_CONFIG")


@pytest.mark.parametrize("reply", [
    "not json", "[]", "{}", '{"ponds":{},"pirates":{}}',
    '{"ponds":[7],"pirates":{}}', '{"ponds":["pond","pond"],"pirates":{}}',
    '{"ponds":["pond"],"pirates":{"parrot":true}}',
    '{"ponds":["pond"],"pirates":{},"pond_workers":{"pond":true}}',
    '{"ponds":["pond"],"pirates":{},"pond_workers":{}}',
    '{"ponds":[],"pirates":{},"pond_workers":{"bad,name":1201}}',
    '{"ponds":[],"pirates":{},"pond_workers":[]}',
])
def test_invalid_admin_inventory_refuses_instead_of_becoming_no_callers(host, reply):
    host.admin_reply.write_text(reply)
    with pytest.raises(boring_deploy.Failure, match="Crocodile admin inventory"):
        host.install._callers(ctx(host, "new"))


@pytest.mark.parametrize("value", [None, 7, ""])
def test_admin_inventory_requires_a_public_address(host, value):
    inventory = json.loads(host.admin_reply.read_text())
    inventory["public_base_url"] = value
    host.admin_reply.write_text(json.dumps(inventory))
    with pytest.raises(boring_deploy.Failure, match="Crocodile admin inventory"):
        host.install._inventory(ctx(host, "new"))


def test_admin_failure_is_not_an_empty_admission_map(host):
    host.install.CROCODILE.write_text("#!" + sys.executable + "\nraise SystemExit(2)\n")
    with pytest.raises(boring_deploy.Failure, match="Crocodile admin inventory failed") as refused:
        host.install._callers(ctx(host, "new"))
    assert "matching release set" in refused.value.hint
    assert "admin list --json must include pond_workers UIDs" in refused.value.hint


def test_ready_uses_owner_pond_names_and_uid_bindings(host, monkeypatch):
    monkeypatch.setattr(host.install, "_user", lambda name: None)
    inputs = {"provider": "openai_compat", "endpoint": "http://example.test/v1",
              "ponds": "pond,garden", "groups": "", "key_file": ""}
    host.install.ready(ctx(host, "new"), inputs)
    with pytest.raises(boring_deploy.Failure, match="not a Pond of this site: absent"):
        host.install.ready(ctx(host, "new"), dict(inputs, ponds="absent"))
    with pytest.raises(boring_deploy.Failure, match="admits another account as parrot"):
        host.install.ready(ctx(host, "parrot"), dict(inputs, ponds="pond"))


@pytest.mark.parametrize("entrypoint", ["ready", "plan", "install"])
@pytest.mark.parametrize("unsafe", ["file-link", "parent-link", "file-writer", "parent-writer"])
def test_key_input_refused_before_changes(host, tmp_path, monkeypatch, entrypoint, unsafe):
    directory = tmp_path / "operator-input"
    directory.mkdir()
    key = directory / "provider-key"
    key.write_text("synthetic-secret\n")
    key.chmod(0o600)
    if unsafe == "file-link":
        source = directory / "alias"
        source.symlink_to(key)
    elif unsafe == "parent-link":
        alias = tmp_path / "alias"
        alias.symlink_to(directory, target_is_directory=True)
        source = alias / key.name
    else:
        source = key
        (key if unsafe == "file-writer" else directory).chmod(0o666 if unsafe == "file-writer" else 0o777)
    monkeypatch.setattr(host.install, "_user", lambda name: None)
    probe = ctx(host, "new")
    if entrypoint == "install":
        class NoChanges:
            def mkdir(self, *args, **kwargs):
                pytest.fail("installation changed the host before refusing the key input")
        probe.home = NoChanges()
    inputs = {"provider": "openai_compat", "endpoint": "http://example.test/v1",
              "ponds": "pond", "groups": "", "key_file": str(source), "model": "model-z"}
    before = snapshot(tmp_path)
    with pytest.raises(boring_deploy.Failure, match="operator input"):
        getattr(host.install, entrypoint)(probe, inputs)
    assert snapshot(tmp_path) == before


def test_key_input_plan_shows_checked_owner_mode_without_the_secret(host, tmp_path, monkeypatch):
    key = tmp_path / "provider-key"
    key.write_text("synthetic-secret\n")
    key.chmod(0o600)
    monkeypatch.setattr(host.install, "_user", lambda name: None)
    inputs = {"provider": "openai_compat", "endpoint": "http://example.test/v1",
              "ponds": "pond", "groups": "", "key_file": str(key), "model": "model-z"}
    lines = "\n".join(host.install.plan(ctx(host, "new"), inputs))
    assert str(key) in lines and f"uid {os.getuid()}" in lines and "mode 0600" in lines
    assert "synthetic-secret" not in lines
    assert "restarts the controller and every enabled worker" in lines


def test_no_pirate_is_a_failure_with_the_install_hint(host):
    with pytest.raises(boring_deploy.Failure) as nothing:
        host.steps.units(deploy_context())
    assert str(nothing.value) == "no Pirate on this host" and "--install" in nothing.value.hint


def test_deploy_offers_name_and_the_first_install_settings(release):
    result = subprocess.run([sys.executable, str(release / "deploy"), "--help"], capture_output=True, text=True)
    assert result.returncode == 0
    for option in ("--name", "--ponds", "--provider", "--model", "--key-file", "--endpoint", "--install"):
        assert option in result.stdout
    remove = subprocess.run([sys.executable, str(release / "uninstall"), "--help"], capture_output=True, text=True)
    assert remove.returncode == 0 and "--name" in remove.stdout
    assert "only when the named instance is not installed" in result.stdout
    assert "only when nothing is installed yet" not in result.stdout


def test_pirates_are_found_as_they_are(host):
    assert host.steps.pirates() == []
    (host.units / "boring-pirate.service").write_text("[Service]\n")  # not a Pirate unit (no @NAME)
    (host.config / "site.json").write_text(json.dumps({"execution": {"name": "parrot"}}))
    (host.config / "mo").mkdir()
    (host.config / "mo" / "config.json").write_text("{}")
    assert host.steps.pirates() == []  # neither counts: a unit without config, a config without unit
    (host.units / "boring-pirate@mo.service").write_text("[Service]\n")
    assert [(p.name, p.unit) for p in host.steps.pirates()] == [("mo", "boring-pirate@mo.service")]
    assert host.install.look(ctx(host, "mo")).installed
    assert not host.install.look(ctx(host, "jo")).installed
    assert host.install.look(ctx(host, None)).installed


def test_half_a_pirate_is_irregular(host):
    (host.units / "boring-pirate-task-jo.socket").write_text("[Socket]\n")
    look = host.install.look(ctx(host, "jo"))
    assert not look.installed and "units without a Pirate" in look.irregular[0]
    (host.units / "boring-pirate-task-jo.socket").unlink()
    (host.config / "jo").mkdir()
    (host.config / "jo" / "config.json").write_text("{}")
    assert "exists without boring-pirate@jo.service" in host.install.look(ctx(host, "jo")).irregular[0]


def test_templates_render_completely_and_the_default_flavour_parses(host, tmp_path):
    values = {"NAME": "mo", "ACCOUNT": "pirate-mo", "DISPLAY": "Mo", "HOME": "/home/pirate-mo",
              "CODE": "/opt/boring-pirates", "PROVIDER": "mistral", "GROUPS": ""}
    probe = deploy_context(release=SimpleNamespace(directory=host.release))
    for name in ("boring-pirate@.service", "boring-pirate-task.socket", "boring-pirate-task@.service",
                 "system-pirate.slice", "INSTRUCTIONS.md", "descriptor.json"):
        text = host.install._template(probe, name, values)
        assert "@" not in text.replace("boring-pirate@", "").replace("task-mo@", ""), name
    unit = host.install._template(probe, "boring-pirate@.service", values)
    assert "Slice=system-pirate" + values["NAME"] + ".slice\n" in unit
    assert "User=pirate-mo" in unit and "/etc/boring-pirates/mo/credentials/mistral-api-key" in unit
    assert json.loads(host.install._template(probe, "descriptor.json", values))["workspace_scope"] == \
        "/home/pirate-mo/work"
    profile = json.loads((INSTALL / "profile.json").read_text())
    profile.update(model="mistral-small-2603", handbook=None)
    (tmp_path / "work").mkdir()
    specs = parse_profiles({"default": profile}, tmp_path / "work", "mistral", protected=())
    assert specs["default"].active


def test_settings_are_checked(host):
    names = [s.name for s in host.install.SETTINGS]
    assert names[:1] == ["ponds"] and "model" in names
    with pytest.raises(boring_deploy.Failure):
        host.install.INSTANCE.check("Mo-1")
    with pytest.raises(boring_deploy.Failure):
        [s for s in host.install.SETTINGS if s.name == "provider"][0].check("examplecorp")


def installed(host, tmp_path):
    """What install writes for a Pirate mo, in a temp root: handbook, state, key, config.json."""
    home, state = tmp_path / "home", tmp_path / "state"
    (home / "work").mkdir(parents=True)
    (home / "handbook").mkdir()
    state.mkdir(mode=0o700)
    values = {"NAME": "mo", "ACCOUNT": "pirate-mo", "DISPLAY": "Mo", "HOME": str(home),
              "CODE": "/opt/boring-pirates", "PROVIDER": "mistral", "GROUPS": ""}
    for document in ("INSTRUCTIONS.md", "descriptor.json"):
        (home / "handbook" / document).write_text(host.install.render(host.release, document, values))
    site = host.install.site_document(host.release, name="mo", home=home, provider="mistral",
                                      model="mistral-small-2603",
                                      authority={"socket": "/run/boring-crocodile-authority/pirate-services.sock",
                                                 "uid": 997})
    (tmp_path / "credentials").mkdir()  # as /run/credentials/UNIT/: no file root may reach it
    (tmp_path / "credentials" / "mistral-api-key").write_text("synthetic")
    path = tmp_path / "config.json"
    path.write_text(json.dumps(site))
    return path


def unit_environment(tmp_path):
    """The directories systemd names to the unit of the Pirate `installed` writes."""
    return {"RUNTIME_DIRECTORY": str(tmp_path), "STATE_DIRECTORY": str(tmp_path / "state"),
            "CREDENTIALS_DIRECTORY": str(tmp_path / "credentials")}


def test_what_install_writes_loads_with_one_flavour(host, tmp_path):
    config = settings(installed(host, tmp_path), environment=unit_environment(tmp_path))
    assert config.provider == "mistral" and sorted(config.profiles) == ["default"]
    default = config.profiles["default"]
    # exec, services and view_image (vision models only) are opt-in per flavour.
    assert default.tools == TOOLS - {"exec", "service_list", "service_describe", "service_call", "view_image"}
    assert DESCRIPTOR <= set(config.descriptor) and config.descriptor["name"] == "Mo"
    assert "You are Mo" in default.resolve().context and default.settings == {"max_tokens": 8192}


def test_a_pirate_needs_authority_but_no_static_clients(host, tmp_path):
    path = installed(host, tmp_path)
    raw = json.loads(path.read_text())
    assert "client_uids" not in raw
    del raw["service_authority"]
    path.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match="service_authority"):
        settings(path, environment=unit_environment(tmp_path))


def run_check(host, tmp_path, monkeypatch, extra_profiles=None, key="synthetic\n", dropins=()):
    """steps.check on a host with Pirate mo as install writes it (its key file only in
    the unit's /run/credentials, absent here). systemctl answers as the unit would;
    systemd-run is played here: its properties are checked, and the command runs on
    the current source (this interpreter, without -I, which would drop PYTHONPATH)
    with STATE_DIRECTORY, RUNTIME_DIRECTORY and CREDENTIALS_DIRECTORY as systemd sets them."""
    site = json.loads(installed(host, tmp_path).read_text())
    site["profiles"].update(extra_profiles or {})
    (host.config / "mo" / "credentials").mkdir(parents=True)
    (host.config / "mo" / "config.json").write_text(json.dumps(site))
    if key is not None:
        (host.config / "mo" / "credentials" / "mistral-api-key").write_text(key)
    source = host.config / "mo" / "credentials" / "mistral-api-key"
    (host.units / "boring-pirate@mo.service").write_text(
        f"[Service]\nUser=pirate-mo\nLoadCredential=mistral-api-key:{source}\n")
    monkeypatch.setattr(host.steps, "STATE_BASE", tmp_path)
    monkeypatch.setattr(host.steps, "RUNTIME_BASE", tmp_path)
    new = tmp_path / "new-release"
    runs, logged = [], []

    def run(*command, user=None, check=True, **options):
        if command[0] == "systemctl":
            answer = {"User": "pirate-mo", "Group": "pirate-clients", "StateDirectory": "state",
                      "RuntimeDirectory": "boring-pirate-mo",
                      "SupplementaryGroups": "pond-engineering", "WorkingDirectory": "/home/pirate-mo",
                      "DropInPaths": " ".join(map(str, dropins))}[command[3]]
            return subprocess.CompletedProcess(command, 0, answer + "\n", "")
        assert command[0] == "systemd-run" and user is None and check is False
        split = command.index(str(new / "app" / "bin" / "python3"))
        properties_start = command.index("-p")
        pairs = [value.split("=", 1) for value in command[properties_start + 1:split:2]]
        properties = {key: value for key, value in pairs if key != "Environment"}
        environment = dict(value.split("=", 1) for key, value in pairs if key == "Environment")
        runs.append(({**properties, "Environment": environment}, command[split + 1:]))
        credentials = tmp_path / "unit-credentials"
        credentials.mkdir(exist_ok=True)
        ident, source = properties["LoadCredential"].split(":", 1)
        if not Path(source).exists():  # systemd does not start a unit whose credential is missing
            return subprocess.CompletedProcess(command, 1, "", "Job failed: credentials could not be set up")
        (credentials / ident).write_text(Path(source).read_text())
        env = {**os.environ, "CREDENTIALS_DIRECTORY": str(credentials), **environment}
        return subprocess.run([sys.executable, *command[split + 2:]], capture_output=True, text=True, env=env)
    monkeypatch.setattr(host.steps, "plan_units", lambda ctx: [])  # the units' own tests: test_render.py
    host.steps.check(deploy_context(new=new, run=run, log=logged.append))
    return runs, logged


def test_the_release_check_runs_check_config_as_the_pirate_with_its_key(host, tmp_path, monkeypatch):
    runs, logged = run_check(host, tmp_path, monkeypatch)
    ((properties, command),) = runs
    # No StateDirectory= or RuntimeDirectory=: systemd would apply this unit's mode to
    # the live state directory, and remove the live runtime directory when it ends.
    assert properties == {"User": "pirate-mo", "Group": "pirate-clients",
                          "Environment": {"STATE_DIRECTORY": str(tmp_path / "state"),
                                          "RUNTIME_DIRECTORY": str(tmp_path / "boring-pirate-mo")},
                          "SupplementaryGroups": "pond-engineering", "WorkingDirectory": "/home/pirate-mo",
                          "LoadCredential": f"mistral-api-key:{host.config / 'mo' / 'credentials' / 'mistral-api-key'}",
                          "NoNewPrivileges": "yes", "PrivateTmp": "yes", "ProtectSystem": "strict",
                          "ProtectHome": "read-only"}
    assert command == ("-I", "-m", "boring_pirates.common.ipc", "check-config", "--config",
                       str(host.config / "mo" / "config.json"))
    assert logged[-1] == "mo: configuration parses; key present; active flavours: default"


def test_the_release_check_follows_drop_ins_for_the_key(host, tmp_path, monkeypatch):
    other = tmp_path / "other-key"
    other.write_text("synthetic\n")
    reset = tmp_path / "10-key.conf"
    reset.write_text(f"[Service]\nLoadCredential=\nLoadCredential = mistral-api-key:{other}\n")
    runs, _ = run_check(host, tmp_path, monkeypatch, dropins=[reset])
    assert runs[0][0]["LoadCredential"] == f"mistral-api-key:{other}"  # reset, then the drop-in's own


@pytest.mark.parametrize("key, message", [(None, "credentials could not be set up"), ("  \n", "empty provider credential")])
def test_the_release_check_refuses_a_missing_or_empty_key(host, tmp_path, monkeypatch, key, message):
    with pytest.raises(boring_deploy.Failure, match=f"mo: configuration refused: .*{message}"):
        run_check(host, tmp_path, monkeypatch, key=key)


@pytest.mark.parametrize("reach", ["state", "/run/credentials/boring-pirate@mo.service"])
def test_the_release_check_refuses_a_file_root_on_a_protected_directory(host, tmp_path, monkeypatch, reach):
    profile = json.loads((INSTALL / "profile.json").read_text())
    path = str(tmp_path / reach) if reach == "state" else reach
    profile.update(model="mistral-small-2603", files={"roots": {"peek": {"path": path, "read": True, "write": False}}})
    with pytest.raises(boring_deploy.Failure, match="profile peek: file root peek .* is inside"):
        run_check(host, tmp_path, monkeypatch, {"peek": profile})


def switched(host, tmp_path, states):
    """Pirates jo and mo; the engine's own venv switch runs against a fake systemctl
    (is-active answers states[unit]), so ctx.stopped is what the engine reports."""
    for name in ("jo", "mo"):
        (host.config / name).mkdir()
        (host.config / name / "config.json").write_text(json.dumps({
            "profiles": {"default": {"active": True}, "spare": {"active": False}}}))
        (host.units / f"boring-pirate@{name}.service").write_text("[Service]\n")
    host.steps._registration_clients = lambda: ["active-pond"]
    calls, logged = [], []

    def run(*command, user=None, check=True, **options):
        calls.append(command)
        stdout = (states[command[2]] + "\n" if command[:2] == ("systemctl", "is-active")
                  else "boring-pirate-" + command[-1].removeprefix("boring-pirate@").removesuffix(".service") + "\n" if command[:4] == ("systemctl", "show", "-p", "RuntimeDirectory")
                  else "")
        return SimpleNamespace(stdout=stdout, stderr="", returncode=0)
    home = tmp_path / "pirates-home"
    new = home / "releases" / "1.1.0"
    new.mkdir(parents=True)
    release = boring_deploy.Release(host.release, "boring-pirates", "1.1.0", "venv", str(home))
    context = deploy_context(release=release, home=home, installed="1.0.0", log=logged.append, new=new, run=run)
    boring_deploy.Venv().switch(context, host.steps.units(context))
    return context, calls, logged


def pings(calls):
    return [c[c.index("--socket") + 1] for c in calls if "ping" in c]


def test_the_smoke_pings_only_the_pirates_that_run(host, tmp_path):
    context, calls, logged = switched(host, tmp_path, {"boring-pirate@jo.service": "inactive",
                                                       "boring-pirate@mo.service": "active"})
    assert context.stopped == ["boring-pirate@jo.service"] and not context.not_started
    assert ("systemctl", "restart", "boring-pirate@mo.service") in calls
    host.steps.smoke(context)
    assert pings(calls) == ["/run/boring-pirate-mo/pirate.sock"]
    assert "jo: stopped before the update, so not started and not pinged" in logged
    assert any(line.startswith("mo: 1 flavours answer") for line in logged)


def test_all_pirates_stopped_is_not_started_and_nothing_is_pinged(host, tmp_path):
    context, calls, logged = switched(host, tmp_path, {"boring-pirate@jo.service": "inactive",
                                                       "boring-pirate@mo.service": "inactive"})
    assert context.not_started and not [c for c in calls if c[:2] == ("systemctl", "restart")]
    host.steps.smoke(context)  # the engine skips it; called anyway, it pings nothing
    assert pings(calls) == [] and "every Pirate is stopped: not started, nothing to ping" in logged




def test_smoke_tries_live_workers_and_only_counts_an_accepted_ping(host, tmp_path, monkeypatch):
    context, calls, logged = switched(host, tmp_path, {"boring-pirate@jo.service": "inactive",
                                                      "boring-pirate@mo.service": "active"})
    monkeypatch.setattr(host.steps, "_registration_clients", lambda: ["unoffered", "admitted"])
    original = context.run.side_effect
    users = []
    def run(*command, **options):
        if "ping" in command:
            users.append(options["user"])
            return SimpleNamespace(returncode=0 if options["user"] == "admitted" else 1,
                                   stdout="", stderr="forbidden")
        return original(*command, **options)
    context.run.side_effect = run
    before = (host.config / "mo" / "config.json").read_bytes()
    host.steps.smoke(context)
    assert users == ["unoffered", "admitted"]
    assert any("answer admitted:" in line for line in logged)
    assert (host.config / "mo" / "config.json").read_bytes() == before


def test_smoke_names_missing_live_worker_without_static_uid_fallback(host, tmp_path, monkeypatch):
    context, calls, _ = switched(host, tmp_path, {"boring-pirate@jo.service": "inactive",
                                                 "boring-pirate@mo.service": "active"})
    monkeypatch.setattr(host.steps, "_registration_clients", lambda: [])
    with pytest.raises(boring_deploy.Failure, match="no live Pond registration socket"):
        host.steps.smoke(context)
    assert pings(calls) == []


def test_discovery_skips_replaced_links_and_missing_accounts(host, tmp_path, monkeypatch):
    import socket
    import pwd
    path = tmp_path / "register.sock"
    sock = socket.socket(socket.AF_UNIX)
    try:
        sock.bind(str(path))
        path.chmod(0o660)
        link = tmp_path / "link.sock"
        link.symlink_to(path)
        monkeypatch.setattr(host.steps, "REGISTER_GLOB", str(tmp_path / "*.sock"))
        assert host.steps._registration_clients() == [pwd.getpwuid(os.getuid()).pw_name]
        monkeypatch.setattr(pwd, "getpwuid", lambda uid: (_ for _ in ()).throw(KeyError(uid)))
        assert host.steps._registration_clients() == []
    finally:
        sock.close()



def test_smoke_refuses_when_every_live_worker_is_denied(host, tmp_path, monkeypatch):
    import time
    context, calls, _ = switched(host, tmp_path, {"boring-pirate@jo.service": "inactive",
                                                 "boring-pirate@mo.service": "active"})
    original = context.run.side_effect
    def run(*command, **options):
        if "ping" in command:
            return SimpleNamespace(returncode=1, stdout='{"ok":false}', stderr="forbidden")
        return original(*command, **options)
    context.run.side_effect = run
    clock = iter([0, 61])
    monkeypatch.setattr(time, "monotonic", lambda: next(clock))
    with pytest.raises(boring_deploy.Failure, match="no accepted worker: active-pond: forbidden"):
        host.steps.smoke(context)


def test_preflight_names_legacy_admission_before_any_write(host, tmp_path, monkeypatch):
    config = host.config / "mo"
    config.mkdir()
    path = config / "config.json"
    path.write_text(json.dumps({"client_uids": [1202, 1201], "profiles": {}}))
    (host.units / "boring-pirate@mo.service").write_text("[Service]\n")
    monkeypatch.setattr(host.steps.pirate_units, "plan", lambda *a: SimpleNamespace(refused=[]))
    other = host.config / "no"
    other.mkdir()
    (other / "config.json").write_text(json.dumps({"client_uids": [1201]}))
    (host.units / "boring-pirate@no.service").write_text("[Service]\n")
    before = path.read_bytes()
    context = ctx(host, None)
    context.release = SimpleNamespace(directory=host.release, version="1")
    context.new = tmp_path / "candidate"
    problems = host.steps.preflight(context)
    assert any("client_uids" in p and "Crocodile description" in p for p in problems)
    assert "boring-crocodile-admin pirate-add mo --ponds garden,pond" in "\n".join(problems)
    assert "boring-crocodile-admin pirate-add no --ponds pond" in "\n".join(problems)
    with pytest.raises(boring_deploy.Failure, match="pirate-add mo --ponds garden,pond") as refusal:
        host.steps.check(context)
    assert "boring-crocodile-admin pirate-add no --ponds pond" in str(refusal.value)
    assert path.read_bytes() == before


@pytest.mark.parametrize("uids,workers,expected", [
    ([1201, 9999], {"pond": 1201, "garden": 1202}, "unmapped UID 9999"),
    ([1201], {"pond": 1201, "garden": 1201}, "ambiguous UID 1201: garden,pond"),
    ([True], {"pond": 1201}, "client_uids must be a list of positive integer UIDs"),
    ([], {"pond": 1201}, "no pirate-add command is needed"),
])
def test_legacy_admission_never_guesses_or_applies(host, monkeypatch, uids, workers, expected):
    config = host.config / "jo"
    config.mkdir()
    path = config / "config.json"
    path.write_text(json.dumps({"client_uids": uids}))
    (host.units / "boring-pirate@jo.service").write_text("[Service]\n")
    inventory = json.loads(host.admin_reply.read_text())
    inventory["pond_workers"] = workers
    host.admin_reply.write_text(json.dumps(inventory))
    monkeypatch.setattr(host.steps.pirate_units, "plan", lambda *a: SimpleNamespace(refused=[]))
    context = ctx(host, None)
    context.release = SimpleNamespace(directory=host.release, version="1")
    before = path.read_bytes()
    problems = "\n".join(host.steps.preflight(context))
    assert expected in problems
    assert "boring-crocodile-admin pirate-add" not in problems
    assert path.read_bytes() == before

UNITS = ("boring-pirate@mo.service", "boring-pirate-task-mo.socket", "boring-pirate-task-mo@.service",
         "system-piratemo.slice")


def recording_ctx(host, instance, answer=lambda command: "", fails=lambda command: False):
    """ctx whose run records each command and answers with answer(command) as stdout;
    a command that fails(command) exits 1 (and raises, as the engine's run does, with check)."""
    calls, logged = [], []

    def run(*command, check=True, **options):
        calls.append(command)
        if fails(command):
            if check:
                raise boring_deploy.Failure(f"{' '.join(command)} exited 1")
            return SimpleNamespace(stdout="", stderr="", returncode=1)
        if command[:3] == (str(host.install.CROCODILE), "list", "--json"):
            return subprocess.run(command, capture_output=True, text=True)
        return SimpleNamespace(stdout=answer(command), returncode=0)
    probe = deploy_context(instance=instance, home=host.release.parent / "home", run=run, log=logged.append,
                            release=SimpleNamespace(directory=host.release, version="1.0.0"), start=[])
    return probe, calls, logged


def stopped_host(state=lambda unit: "inactive"):
    """systemctl as a stopped Pirate's host answers: is-active by state(unit), User=pirate-mo."""
    def answer(command):
        if command[:2] == ("systemctl", "is-active"):
            return state(command[2]) + "\n"
        if command[:2] == ("systemctl", "show"):
            return "pirate-mo\n"
        return ""
    return answer


def test_uninstall_removes_the_units_and_keeps_the_data(host):
    for unit in UNITS:
        (host.units / unit).write_text("[Unit]\n")
    (host.config / "mo" / "credentials").mkdir(parents=True)
    (host.config / "mo" / "config.json").write_text('{"provider": "mistral"}')
    state = host.install.STATE / "boring-pirate-mo"
    state.mkdir(parents=True)
    (state / "a.jsonl").write_text("{}\n")
    probe, calls, _ = recording_ctx(host, "mo", lambda c: "inactive" if c[1] == "is-active" else "")
    kept = host.install.uninstall(probe, False)
    assert sorted(p.name for p in host.units.iterdir()) == []
    assert not (host.config / "mo" / "config.json").exists()
    assert (host.config / "mo" / "config.json.uninstalled").read_text() == '{"provider": "mistral"}'
    assert (state / "a.jsonl").read_text() == "{}\n"
    assert str(host.config / "mo" / "config.json.uninstalled") in kept
    assert str(state) in kept and str(host.config / "mo" / "credentials") in kept
    assert ("systemctl", "disable", "--now", UNITS[0], UNITS[1]) in calls
    assert ("systemctl", "stop", "system-piratemo.slice") in calls
    assert host.steps.pirates() == [] and not host.install.look(probe).installed


@pytest.fixture
def pirate(host, tmp_path, monkeypatch):
    """An installed Pirate mo with home and state; the account is the test user's.
    fchown is recorded, not done (the test cannot give a folder to root)."""
    import pwd
    for unit in UNITS:
        (host.units / unit).write_text("[Unit]\n")
    (host.config / "mo" / "credentials").mkdir(parents=True)
    (host.config / "mo" / "config.json").write_text('{"provider": "mistral"}')
    state = host.install.STATE / "boring-pirate-mo"
    state.mkdir(parents=True, mode=0o700)
    (state / "a.jsonl").write_text("{}\n")
    home = tmp_path / "home-pirate-mo"
    home.mkdir(mode=0o750)
    os.chmod(home, 0o750)
    (home / "work").mkdir()
    me = pwd.getpwuid(os.getuid())
    account = SimpleNamespace(pw_name="pirate-mo", pw_uid=me.pw_uid, pw_gid=me.pw_gid, pw_dir=str(home))
    monkeypatch.setattr(host.install, "_user", lambda name: account if name == "pirate-mo" else None)
    chowned = {}
    monkeypatch.setattr(os, "fchown", lambda fd, uid, gid: chowned.__setitem__(os.readlink(f"/proc/self/fd/{fd}"),
                                                                                (uid, gid)))
    return SimpleNamespace(state=state, home=home, chowned=chowned)


@pytest.mark.parametrize("old_removal", [False, True])
def test_uninstall_then_delete_data_finishes_through_the_engine(host, pirate, tmp_path, monkeypatch, capsys, old_removal):
    engine = sys.modules["boring_install"]
    monkeypatch.setenv("BORING_DEPLOY_TEST", "1")
    monkeypatch.setattr(boring_deploy, "HOMES", tmp_path / "homes.json")
    monkeypatch.setattr(boring_deploy, "LOCKS", tmp_path / "locks")
    home = tmp_path / "code-home"
    home.mkdir()
    account = host.install._user("pirate-mo")
    if old_removal:
        account = SimpleNamespace(**{**vars(account), "pw_name": "custom-mo"})
        monkeypatch.setattr(host.install, "_user", lambda name: account if name == account.pw_name else None)
    answer = stopped_host()
    probe, calls, _ = recording_ctx(host, "mo", lambda c: account.pw_name + "\n"
                                    if c[:2] == ("systemctl", "show") else answer(c))
    hashes = {UNITS[0]: host.pirate_units.digest((host.units / UNITS[0]).read_text())}
    host.pirate_units.write_record("mo", hashes, "1.0.0", account.pw_name, ["extra-group"])
    fail_userdel = [True]

    def run(self, *command, **options):
        if command[0] == "userdel":
            for path in (pirate.home, pirate.state):
                assert path.stat().st_mode & 0o777 == 0o700
                assert pirate.chowned[str(path)] == (0, 0)
            if fail_userdel and fail_userdel.pop():
                raise boring_deploy.Failure("userdel exited 1")
        return probe.run(*command, **options)
    monkeypatch.setattr(boring_deploy.Context, "run", run)
    argv = [str(home), "--name", "mo", "--yes"]
    assert engine.uninstall_main(host.release, host.install, argv) == 0
    look = host.install.look(probe)
    assert not look.installed and look.retained and not look.irregular
    assert not [c for c in calls if c[0] == "userdel"]
    record = host.config / "mo" / host.pirate_units.RECORD
    retained = json.loads(record.read_text())
    assert retained["account"] == account.pw_name
    assert retained["groups"] == ["extra-group"] and retained["units"] == hashes
    if not old_removal:
        with monkeypatch.context() as changed:
            replacement = SimpleNamespace(**{**vars(account), "pw_uid": account.pw_uid + 1})
            changed.setattr(host.install, "_user", lambda name: replacement)
            assert engine.uninstall_main(host.release, host.install, argv + ["--delete-data"]) == 1
        assert not pirate.chowned and not [c for c in calls if c[0] == "userdel"]
    if old_removal:
        # Earlier releases removed rendered.json; the retained checkout identifies the home.
        record.unlink()
        saved = host.config / "mo" / "config.json.uninstalled"
        saved.write_text(json.dumps({"checkout": str(pirate.home / "work")}))
        monkeypatch.setattr(host.install.pwd, "getpwuid", lambda uid: account)
    assert engine.uninstall_main(host.release, host.install, argv + ["--delete-data"]) == 1
    assert host.install.look(probe).retained
    assert engine.uninstall_main(host.release, host.install, argv + ["--delete-data"]) == 0
    assert ("userdel", account.pw_name) in calls
    for path in (pirate.home, pirate.state):
        assert path.stat().st_mode & 0o777 == 0o700
        assert pirate.chowned[str(path)] == (0, 0)
    assert (pirate.state / "a.jsonl").read_text() == "{}\n"
    assert (pirate.home / "work").is_dir()
    assert not host.install.look(probe).installed
    assert "not installed here: nothing to do" not in capsys.readouterr().out
    # A successful account removal is also safe to repeat.
    monkeypatch.setattr(host.install, "_user", lambda name: None)
    before = calls.count(("userdel", account.pw_name))
    assert engine.uninstall_main(host.release, host.install, argv + ["--delete-data"]) == 0
    assert calls.count(("userdel", account.pw_name)) == before


def test_retirement_after_temporary_uninstall_asks_owner_to_revoke_name_grants(host, pirate):
    probe, calls, _ = recording_ctx(host, "mo", stopped_host())
    host.install.uninstall(probe, False)
    assert not any("pirate-remove" in command for command in calls)  # mo already absent from admission
    host.install.uninstall(probe, True)
    retired = (str(host.install.CROCODILE), "pirate-remove", "mo", "--retire", "--apply")
    assert retired in calls
    assert calls.index(retired) < calls.index(("userdel", "pirate-mo"))


def host_files(host, pirate):
    return {**snapshot(host.units), **snapshot(host.config), **snapshot(pirate.state), **snapshot(pirate.home)}


def test_a_failed_stop_removes_nothing_and_a_rerun_finishes(host, pirate):
    before = host_files(host, pirate)
    probe, calls, _ = recording_ctx(host, "mo", stopped_host(), fails=lambda c: c[:2] == ("systemctl", "disable"))
    with pytest.raises(boring_deploy.Failure, match="systemctl disable --now"):
        host.install.uninstall(probe, True)
    assert host_files(host, pirate) == before and host.install.look(probe).installed
    assert not [c for c in calls if c[0] == "userdel" or "pirate-remove" in c or c[1:2] == ("daemon-reload",)]
    # the stop "succeeds" but the Pirate (or a task in its slice) still runs
    for running in ("boring-pirate@mo.service", "system-piratemo.slice"):
        probe, calls, _ = recording_ctx(host, "mo", stopped_host(lambda u: "active" if u == running else "inactive"))
        with pytest.raises(boring_deploy.Failure, match=f"still running after the stop.*{running} active"):
            host.install.uninstall(probe, True)
        assert host_files(host, pirate) == before and not [c for c in calls if c[0] == "userdel"]
    probe, calls, _ = recording_ctx(host, "mo", stopped_host())
    kept = host.install.uninstall(probe, True)
    assert sorted(p.name for p in host.units.iterdir()) == [] and not host.install.look(probe).installed
    assert (host.config / "mo" / "config.json.uninstalled").exists() and str(pirate.home) in kept
    assert calls.index(("userdel", "pirate-mo")) > calls.index(("systemctl", "disable", "--now", UNITS[0], UNITS[1]))
    assert pirate.chowned == {str(pirate.home): (0, 0), str(pirate.state): (0, 0)}
    for folder in (pirate.home, pirate.state):
        assert folder.stat().st_mode & 0o777 == 0o700
    assert (pirate.state / "a.jsonl").read_text() == "{}\n" and (pirate.home / "work").is_dir()


def test_a_failed_userdel_keeps_the_pirate_installed_and_a_rerun_finishes(host, pirate):
    probe, calls, _ = recording_ctx(host, "mo", stopped_host(), fails=lambda c: c[0] == "userdel")
    with pytest.raises(boring_deploy.Failure, match="userdel pirate-mo exited 1"):
        host.install.uninstall(probe, True)
    assert host.install.look(probe).installed and sorted(p.name for p in host.units.iterdir()) == sorted(UNITS)
    assert (host.config / "mo" / "config.json").exists()
    assert pirate.home.stat().st_mode & 0o777 == 0o700  # sealed before userdel was tried
    probe, calls, _ = recording_ctx(host, "mo", stopped_host())
    host.install.uninstall(probe, True)
    assert ("userdel", "pirate-mo") in calls and not host.install.look(probe).installed
    assert sorted(p.name for p in host.units.iterdir()) == []


def test_a_seal_that_fails_keeps_the_account(host, pirate, tmp_path):
    """The state folder replaced by a symlink: not followed, not sealed, no userdel,
    nothing removed; once it is a folder again a rerun finishes."""
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o755)
    os.chmod(outside, 0o755)
    pirate.state.rename(tmp_path / "state-aside")
    pirate.state.symlink_to(outside)
    probe, calls, _ = recording_ctx(host, "mo", stopped_host())
    with pytest.raises(boring_deploy.Failure, match="is a symlink: not sealed, the account is kept"):
        host.install.uninstall(probe, True)
    assert not [c for c in calls if c[0] == "userdel"] and pirate.chowned == {}
    assert outside.stat().st_mode & 0o777 == 0o755 and pirate.home.stat().st_mode & 0o777 == 0o750
    assert host.install.look(probe).installed and sorted(p.name for p in host.units.iterdir()) == sorted(UNITS)
    pirate.state.unlink()
    (tmp_path / "state-aside").rename(pirate.state)
    probe, calls, _ = recording_ctx(host, "mo", stopped_host())
    host.install.uninstall(probe, True)
    assert ("userdel", "pirate-mo") in calls and set(pirate.chowned) == {str(pirate.home), str(pirate.state)}


@pytest.mark.parametrize("provider,expected_key", [
    ("mistral", "synthetic-key\n"), ("openai_compat", "local\n"), ("script", None)])
def test_install_writes_site_key_and_units(host, tmp_path, monkeypatch, provider, expected_key):
    """install() itself, as the current user: the account and group lookups are faked
    (no root), the Crocodile answers its plan and apply."""
    import pwd
    me = pwd.getpwuid(os.getuid())
    account = SimpleNamespace(pw_name="pirate-mo", pw_uid=me.pw_uid, pw_gid=me.pw_gid,
                              pw_dir=str(tmp_path / "home-pirate-mo"))
    (tmp_path / "home-pirate-mo").mkdir()
    host.install.STATE.mkdir()
    monkeypatch.setattr(host.install, "_user", lambda name: account if name == "pirate-mo" else None)
    monkeypatch.setattr(host.install, "grp", SimpleNamespace(getgrnam=lambda name: SimpleNamespace(gr_gid=4242)))
    monkeypatch.setattr(os, "getgrouplist", lambda name, gid: [gid, 4242])
    authority = {"socket": "/run/boring-crocodile-authority/pirate-services.sock", "uid": 997}

    def crocodile(command):
        if "pirate-add" not in command:
            return ""
        if "--apply" in command:
            assert command[-1] == "--apply"
            return json.dumps({"status": "admitted",
                               "service_authority": authority})
        return json.dumps({"status": "already_serves", "ponds": ["pond"],
                           "service_authority": authority})
    probe, calls, _ = recording_ctx(host, "mo", crocodile)
    key_file = tmp_path / "key-in"
    key_file.write_text("  synthetic-key\n")
    original_read = Path.read_text
    def no_input_reopen(path, *args, **kwargs):
        if path == key_file:
            pytest.fail("key input reopened by path instead of its checked descriptor")
        return original_read(path, *args, **kwargs)
    monkeypatch.setattr(Path, "read_text", no_input_reopen)
    monkeypatch.setattr(host.install.getpass, "getpass", lambda *a: pytest.fail("unexpected prompt"))
    chowned = {}  # recorded, not done: the test cannot give a folder to root
    monkeypatch.setattr(os, "fchown", lambda fd, uid, gid: chowned.__setitem__(
        Path(os.readlink(f"/proc/self/fd/{fd}")).name.removesuffix(".new"), (uid, gid)))
    if provider == "script":
        access = os.access
        monkeypatch.setattr(os, "access", lambda path, mode: path == "/usr/bin/bwrap" or access(path, mode))
    host.install.install(probe, {"ponds": "pond", "account": "", "display_name": "", "provider": provider,
                                 "script_command": "/usr/bin/true" if provider == "script" else "",
                                 "endpoint": "http://model.example.test:11434/v1" if provider == "openai_compat" else "",
                                 "model": "model-z", "key_file": str(key_file) if provider == "mistral" else "", "groups": "",
                                 "lab": "yes"})
    assert not [c for c in calls if c[0] in ("useradd", "groupadd", "gpasswd")]
    # The handbook is root's and world-readable (0755/0644); work/ is the Pirate's.
    assert chowned["handbook"] == chowned["INSTRUCTIONS.md"] == (0, 0)
    handbook = tmp_path / "home-pirate-mo" / "handbook"
    assert (handbook.stat().st_mode & 0o777, (handbook / "INSTRUCTIONS.md").stat().st_mode & 0o777) == (0o755, 0o644)
    assert chowned["work"] == (me.pw_uid, me.pw_gid)
    record = json.loads((host.config / "mo" / "rendered.json").read_text())
    assert (record["account"], record["groups"], sorted(record["units"])) == ("pirate-mo", [], sorted(UNITS))
    site_path = host.config / "mo" / "config.json"
    site = json.loads(site_path.read_text())
    assert (site["provider"], site["profiles"]["default"]["model"]) == (provider, "model-z")
    assert "client_uids" not in site and site["service_authority"] == authority
    assert site["checkout"] == str(tmp_path / "home-pirate-mo" / "work")
    assert site_path.stat().st_mode & 0o777 == 0o644
    default, lab = site["profiles"]["default"], site["profiles"]["lab"]
    assert default["handbook"] == str(tmp_path / "home-pirate-mo" / "handbook" / "INSTRUCTIONS.md")
    assert "allow_overrides" not in default and "context_files" not in default
    assert (lab["handbook"], lab["allow_overrides"], lab["model"]) == (None, True, "model-z")
    assert lab["allowed_tools"] == default["allowed_tools"]
    assert site["caps"] == {"max_turns": 60, "max_output_tokens": 8192}
    key = host.config / "mo" / "credentials" / f"{provider}-api-key"
    if provider == "script":
        assert not key.parent.exists()
        assert "LoadCredential=" not in (host.units / "boring-pirate@mo.service").read_text()
        assert default["script"] == {"command": [str(Path("/usr/bin/true").resolve())]}
        assert default["allowed_tools"] == default["allowed_services"] == []
    else:
        assert key.read_text() == expected_key
        assert key.stat().st_mode & 0o777 == 0o600
    if provider == "openai_compat":
        assert site["provider_endpoint"] == "http://model.example.test:11434/v1"
        assert site["profiles"]["default"][provider] == {"max_tokens": 2048, "reasoning_effort": "none"}
    else:
        assert "provider_endpoint" not in site
    assert (host.install.STATE / "boring-pirate-mo").stat().st_mode & 0o777 == 0o700
    assert sorted(p.name for p in host.units.iterdir()) == sorted(UNITS)
    record = json.loads((host.config / "mo" / "rendered.json").read_text())
    assert record["release"] == "1.0.0" and sorted(record["units"]) == sorted(UNITS)
    assert all(record["units"][u] == host.pirate_units.digest((host.units / u).read_text()) for u in UNITS)
    for unit in UNITS:
        assert (host.units / unit).stat().st_mode & 0o777 == 0o644
    assert "User=pirate-mo" in (host.units / "boring-pirate@mo.service").read_text()
    descriptor = json.loads((tmp_path / "home-pirate-mo" / "handbook" / "descriptor.json").read_text())
    assert descriptor["name"] == "mo"
    assert [p.name for p in host.steps.pirates()] == ["mo"]
    assert probe.start == ["boring-pirate@mo.service"]  # the deploy starts the new Pirate


@pytest.mark.parametrize("confirmed", [False, True])
def test_admission_exposes_confirmation_and_reads_settings_only_after_success(host, confirmed):
    calls = []
    def run(*command, **options):
        calls.append((command, options))
        if "--apply" in command:
            assert options == {"capture": False, "interactive": True}
            if not confirmed:
                raise boring_deploy.Failure("Apply was not confirmed")
            return SimpleNamespace(stdout=None)
        assert options == {}
        return SimpleNamespace(stdout=json.dumps({"status": "already_serves", "ponds": ["pond"],
                                                 "service_authority": {"socket": "/run/authority.sock", "uid": 997}}))
    probe = deploy_context(run=run, log=lambda message: None)
    if confirmed:
        assert host.install._admit(probe, "mo", "pirate-mo", "pond") == {"socket": "/run/authority.sock", "uid": 997}
        assert len(calls) == 2 and "--apply" not in calls[1][0]
    else:
        with pytest.raises(boring_deploy.Failure, match="not confirmed"):
            host.install._admit(probe, "mo", "pirate-mo", "pond")
        assert len(calls) == 1


@pytest.mark.parametrize("confirmed", [False, True])
def test_removal_confirmation_failure_keeps_files_and_account(host, pirate, monkeypatch, confirmed):
    monkeypatch.setattr(host.install, "_callers", lambda ctx: {"mo": 1001})
    probe, calls, _ = recording_ctx(host, "mo", stopped_host())
    original = probe.run.side_effect
    def run(*command, **options):
        if "pirate-remove" in command:
            assert command == (str(host.install.CROCODILE), "pirate-remove", "mo", "--retire", "--apply")
            assert options == {"capture": False, "interactive": True}
            if not confirmed:
                raise boring_deploy.Failure("Apply was not confirmed")
        return original(*command, **options)
    probe.run.side_effect = run
    before = host_files(host, pirate)
    if confirmed:
        host.install.uninstall(probe, True)
        assert ("userdel", "pirate-mo") in calls and not host.install.look(probe).installed
    else:
        with pytest.raises(boring_deploy.Failure, match="not confirmed"):
            host.install.uninstall(probe, True)
        assert host_files(host, pirate) == before
        assert not any(c[0] == "userdel" for c in calls)


def snapshot(directory):
    """Every entry under directory (itself included): mode, owner and bytes."""
    found = {}
    for path in [directory, *sorted(directory.rglob("*"))]:
        info = path.lstat()
        found[str(path)] = (info.st_mode, info.st_uid, info.st_gid,
                            path.read_bytes() if path.is_file() and not path.is_symlink() else None)
    return found


@pytest.mark.parametrize("planted", [".", "work", "handbook", "handbook/INSTRUCTIONS.md", "handbook/descriptor.json"])
def test_install_refuses_symlinks_in_the_pirates_home(host, tmp_path, monkeypatch, planted):
    """A symlink the Pirate planted in its home: install stops before any change,
    and what the link points to keeps its bytes, mode and owner."""
    import pwd
    me = pwd.getpwuid(os.getuid())
    home = tmp_path / "home-pirate-mo"
    account = SimpleNamespace(pw_name="pirate-mo", pw_uid=me.pw_uid, pw_gid=me.pw_gid, pw_dir=str(home))
    monkeypatch.setattr(host.install, "_user", lambda name: account if name == "pirate-mo" else None)
    host.install.STATE.mkdir()
    outside = tmp_path / "outside"
    (outside / "handbook").mkdir(parents=True)
    (outside / "secret").write_bytes(b"not the Pirate's\n")
    (outside / "secret").chmod(0o600)
    outside.chmod(0o700)
    if planted == ".":
        home.symlink_to(outside)
    else:
        home.mkdir()
        if planted.startswith("handbook/"):
            (home / "handbook").mkdir()
        (home / planted).symlink_to(outside / ("secret" if planted.startswith("handbook/") else ""))
    before = snapshot(outside)
    probe, calls, _ = recording_ctx(host, "mo")
    with pytest.raises(boring_deploy.Failure, match="symlinks in the Pirate's home"):
        host.install.install(probe, {"ponds": "pond", "account": "", "display_name": "", "provider": "mistral",
                                     "model": "model-z", "key_file": "", "groups": ""})
    assert snapshot(outside) == before
    assert calls == [] and list(host.install.STATE.iterdir()) == [] and list(host.config.iterdir()) == []


@pytest.mark.parametrize("entrypoint", ["ready", "install"])
@pytest.mark.parametrize("config_only", [False, True])
def test_reinstall_refuses_retained_paths_before_any_change(host, tmp_path, monkeypatch, entrypoint, config_only):
    home = tmp_path / "homes" / "pirate-mo"
    state = host.install.STATE / "boring-pirate-mo"
    if not config_only:
        home.mkdir(parents=True, mode=0o700)
        state.mkdir(parents=True, mode=0o700)
    config = host.config / "mo"
    config.mkdir()
    (config / "config.json.uninstalled").write_text("{}")
    monkeypatch.setattr(host.install, "HOMES", home.parent)
    monkeypatch.setattr(host.install, "_user", lambda name: None)
    before = snapshot(tmp_path)
    probe, calls, _ = recording_ctx(host, "mo")
    inputs = {"ponds": "pond", "account": "", "provider": "openai_compat",
              "endpoint": "http://model.example.test/v1", "groups": "", "key_file": ""}
    look = host.install.look(probe)
    assert f"{config / 'config.json.uninstalled'}: retained from an earlier install" in look.notes
    assert not any("reused" in note or "left as it is" in note for note in look.notes)
    with pytest.raises(boring_deploy.Failure, match="retained paths") as refused:
        getattr(host.install, entrypoint)(probe, inputs)
    for path in ((config,) if config_only else (home, state, config)):
        assert str(path) in str(refused.value)
    assert "operator" in refused.value.hint and "move or delete" in refused.value.hint
    assert snapshot(tmp_path) == before
    assert not [c for c in calls if c[0] in ("useradd", "groupadd", "gpasswd", "systemctl")]


@pytest.mark.parametrize("stdout,stderr,expected", [
    ("", "Failed at step CHDIR: Permission denied", "Failed at step CHDIR: Permission denied"),
    ('{"ok": false, "error": ""}', "Failed at step CHDIR: Permission denied", "Failed at step CHDIR: Permission denied"),
    ("", "", "systemd-run exited 200"),
])
def test_release_check_preserves_start_failure_reason(host, tmp_path, monkeypatch, stdout, stderr, expected):
    pirate = SimpleNamespace(name="mo", config=tmp_path / "config.json")
    monkeypatch.setattr(host.steps, "_all", lambda ctx: [pirate])
    monkeypatch.setattr(host.steps, "_user", lambda *a: "pirate-mo")
    monkeypatch.setattr(host.steps, "_show", lambda *a: "")
    monkeypatch.setattr(host.steps, "_directory", lambda *a: "/tmp/state")
    monkeypatch.setattr(host.steps, "_credentials", lambda *a: [])
    def run(*command, **options):
        # systemd-run --quiet suppresses the unit failure summary.
        return subprocess.CompletedProcess(command, 200, stdout, stderr if "--quiet" not in command else "")
    with pytest.raises(boring_deploy.Failure, match=expected):
        host.steps.check(deploy_context(new=tmp_path, run=run))


def test_root_writes_follow_no_symlink(host, tmp_path):
    """_write, should a link appear after the check: a linked directory fails, a
    link at the target is replaced (not written through)."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_bytes(b"not the Pirate's\n")
    before = snapshot(outside)
    (tmp_path / "handbook").symlink_to(outside)
    with pytest.raises(OSError):
        host.install._write(tmp_path / "handbook" / "INSTRUCTIONS.md", "x", 0o640)
    with pytest.raises(OSError):
        host.install._directory(tmp_path / "handbook", SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid()), 0o750)
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "INSTRUCTIONS.md").symlink_to(outside / "secret")
    host.install._write(tmp_path / "real" / "INSTRUCTIONS.md", "mine\n", 0o640)
    assert snapshot(outside) == before
    target = tmp_path / "real" / "INSTRUCTIONS.md"
    assert not target.is_symlink() and target.read_text() == "mine\n" and target.stat().st_mode & 0o777 == 0o640


def test_instructions_name_every_tool_in_prose():
    # Call syntax in the handbook broke a small model's tool calls (KB #91): name each
    # tool and say its arguments in words.
    text = (INSTALL / "INSTRUCTIONS.md").read_text()
    for tool in TOOLS:
        assert f"`{tool}`" in text, tool
        assert f"{tool}(" not in text, tool
    assert "read_file" not in text and "write_file" not in text
    for line in ("FILES:", "CHECKS:", "DOUBTS:"):
        assert line in text


def test_exec_unit_hides_transcripts_credentials_and_service_authority(host):
    """A command has the Pirate UID but cannot reach the agent's authority."""
    unit = host.install.render(host.release, "boring-pirate-task@.service", {"NAME": "mo", "HOME": "/home/pirate-mo"})
    assert ("InaccessiblePaths=-/var/lib/boring-pirate-mo -/run/credentials "
            "-/run/boring-crocodile-authority\n") in unit
    assert "ReadWritePaths=/home/pirate-mo/work\n" in unit and "ProtectHome=read-only\n" in unit
    assert "PrivatePIDs" not in unit.replace("Not PrivatePIDs=", "")  # breaks the runner check (rehearsal)
