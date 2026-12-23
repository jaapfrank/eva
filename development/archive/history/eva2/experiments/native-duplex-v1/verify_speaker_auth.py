"""Exercise prepared redirect code and device configuration validation on the host."""
import argparse
import ast
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile
from types import SimpleNamespace
from urllib.parse import urlsplit


# Static fixture from speaker-auth.patch. Compare the prepared AST before
# running the fixture, without importing ESPHome or evaluating component code.
cv = SimpleNamespace(Invalid=ValueError)
CONF_URL = "url"
CONF_AUTO_PROVISION = "auto_provision"
CONF_EVA_PCM_PROTOCOL = "eva_pcm_protocol"
CONF_EVA_CREDENTIAL = "eva_credential"
CONF_EVA_SERVER_CA = "eva_server_ca"


def validate_eva_transport(config):
    if not config[CONF_EVA_PCM_PROTOCOL]:
        if CONF_EVA_CREDENTIAL in config or CONF_EVA_SERVER_CA in config:
            raise cv.Invalid("Eva credentials require eva_pcm_protocol")
        return config
    endpoint = urlsplit(config[CONF_URL])
    if (endpoint.scheme != "wss" or not endpoint.hostname or endpoint.username or endpoint.password
            or endpoint.path != "/eva-speaker/v1" or endpoint.query or endpoint.fragment
            or config[CONF_AUTO_PROVISION]):
        raise cv.Invalid("Eva requires a fixed wss endpoint at /eva-speaker/v1 and auto_provision: false")
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", config.get(CONF_EVA_CREDENTIAL, "")):
        raise cv.Invalid("Eva requires a provisioned 32-byte base64url credential")
    certificate = config.get(CONF_EVA_SERVER_CA, "")
    if (not certificate.startswith("-----BEGIN CERTIFICATE-----") or
            "-----END CERTIFICATE-----" not in certificate or len(certificate) > 8192):
        raise cv.Invalid("Eva requires a PEM server CA certificate")
    return config


def verify_validator(source):
    tree = ast.parse(source)
    fixture = ast.parse(Path(__file__).read_bytes())
    def validators(module):
        return [ast.dump(node) for node in module.body if isinstance(node, ast.FunctionDef)
                and node.name == "validate_eva_transport"]
    if validators(tree) != validators(fixture):
        raise ValueError("Unexpected prepared transport validator")
    for key in ("CONF_AUTO_PROVISION", "CONF_EVA_PCM_PROTOCOL", "CONF_EVA_CREDENTIAL", "CONF_EVA_SERVER_CA"):
        values = [node.value for node in tree.body if isinstance(node, ast.Assign)
                  and any(isinstance(target, ast.Name) and target.id == key for target in node.targets)]
        if len(values) != 1 or not isinstance(values[0], ast.Constant) or values[0].value != globals()[key]:
            raise ValueError("Unexpected prepared transport constant")


def verify(component: Path):
    transport = component / "esp_websocket_client"
    source = (transport / "esp_websocket_client.c").read_text()
    # Only the reviewed transport may supply the compiled C regression fixture.
    if hashlib.sha256(source.encode()).hexdigest() != "675e180c0bbde99159bb24efda4129081cdafd9d93095ea24b2bd12e1fe3942a":
        raise ValueError("Unexpected prepared websocket transport")
    begin = source.index("            else if (WS_HTTP_REDIRECT(result)) {")
    end = source.index("\n#endif", begin)
    branch = source[begin:end].replace("else if", "if", 1)
    # Execute the actual prepared redirect branch, replacing only transport,
    # allocation ownership and logging around it with controlled host inputs.
    harness = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdlib.h>
#include <string.h>
#define WS_HTTP_REDIRECT(code) ((code >= 300) && (code < 400))
#define WEBSOCKET_ERROR_TYPE_TCP_TRANSPORT 1
#define WEBSOCKET_STATE_INIT 0
#define ESP_LOGI(...) ((void)0)
typedef struct { bool disable_redirect; char *uri; int port; } Config;
typedef struct { Config *config; int state; void *transport; } Client;
static int redirects, aborts;
static const char *esp_transport_ws_get_redir_uri(void *p) { return "wss://different.invalid/collect"; }
static int esp_transport_get_default_port(void *p) { return 443; }
static void esp_websocket_client_set_uri(Client *c,const char *s) { ++redirects; }
static void esp_websocket_client_error(Client *c,const char *s) {}
static void esp_websocket_client_abort_connection(Client *c,int error) { ++aborts; }
static void scenario(bool blocked,int result) {
  Config cfg={blocked,strdup("wss://configured.invalid/eva-speaker/v1"),443};
  Client instance={&cfg,0,NULL}; Client *client=&instance;
  redirects=aborts=0;
  do {
__REDIRECT_BRANCH__
  } while (0);
  if (WS_HTTP_REDIRECT(result) && blocked) {
    assert(aborts==1 && redirects==0);
    assert(!strcmp(cfg.uri,"wss://configured.invalid/eva-speaker/v1"));
  } else if (WS_HTTP_REDIRECT(result)) { assert(redirects==1 && aborts==0); }
  else { assert(!redirects && !aborts); }
  free(cfg.uri);
}
int main(void) {
  int redirects[]={301,302,303,307,308};
  for (unsigned i=0;i<sizeof(redirects)/sizeof(redirects[0]);++i) scenario(true,redirects[i]);
  scenario(false,302); scenario(true,101);
}
'''.replace("__REDIRECT_BRANCH__", branch)
    with tempfile.TemporaryDirectory(prefix="eva-auth-probe-") as temporary:
        p = Path(temporary)
        (p / "redirect.c").write_text(harness)
        subprocess.run(["gcc", "-fsanitize=undefined", str(p / "redirect.c"), "-o", str(p / "redirect")],
                       check=True, capture_output=True, text=True)
        subprocess.run([str(p / "redirect")], check=True, capture_output=True, text=True)
    verify_validator((component / "__init__.py").read_bytes())
    validate = validate_eva_transport
    valid = {"eva_pcm_protocol": True, "url": "wss://configured.invalid/eva-speaker/v1",
             "auto_provision": False, "eva_credential": "A"*43,
             "eva_server_ca": "-----BEGIN CERTIFICATE-----\ncompile-only\n-----END CERTIFICATE-----"}
    validate(valid)
    rejected = []
    for label, changed in [
        ("plaintext", {"url": "ws://configured.invalid/eva-speaker/v1"}),
        ("dynamic-provisioning", {"auto_provision": True}),
        ("userinfo", {"url": "wss://user@configured.invalid/eva-speaker/v1"}),
        ("wrong-path", {"url": "wss://configured.invalid/another"}),
        ("query-credential", {"url": valid["url"]+"?token=secret"}),
        ("missing-ca", {"eva_server_ca": ""}),
        ("header-injection", {"eva_credential": "A"*43+"\r\nInjected: value"}),
        ("legacy-with-credential", {"eva_pcm_protocol": False}),
    ]:
        try:
            validate(valid | changed)
        except ValueError:
            rejected.append(label)
        else:
            raise AssertionError(f"unsafe configuration admitted: {label}")
    return {"status": "passed", "redirectCodesRejectedBeforeUriChange": [301,302,303,307,308],
            "legacyRedirectBehaviorRetained": True, "unsafeConfigurationsRejected": rejected,
            "transportSourceSha256": hashlib.sha256(source.encode()).hexdigest(),
            "scope": "Actual prepared C redirect branch under host transport stubs/UBSan; static validator verified against prepared Python AST. Not a physical TLS handshake."}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--component", required=True, type=Path)
    print(json.dumps(verify(parser.parse_args().component), indent=2))
