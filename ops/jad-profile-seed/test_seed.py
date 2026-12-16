import io
import json
import re
import subprocess
import tempfile
import threading
import unittest
from collections import defaultdict, deque
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from textwrap import dedent
from unittest.mock import patch
from urllib.error import URLError
from urllib.parse import parse_qs, unquote, urlsplit

import seed


DIRECTORY = Path(__file__).resolve().parent
ROOT = DIRECTORY.parent.parent


class FakeApi:
    def __init__(self):
        self.resources = {}
        self.calls = []
        self.responses = defaultdict(deque)
        self.exchanges = 0

    def handle(self, method, path, data, headers):
        payload = parse_qs(data.decode()) if path == "/token" else json.loads(data) if data else None
        self.calls.append((method, path, payload, headers))
        if self.responses[method, path]:
            return self.responses[method, path].popleft()
        if path == "/readiness":
            return 200, b"ready"
        if path == "/token":
            self.exchanges += 1
            return 200, json.dumps({"access_token": f"management-secret-{self.exchanges}"}).encode()
        if method == "GET" or path == "/api/mgmt/v5/celexpressions/request":
            return 200, b"[]"
        parts = path.removeprefix("/api/mgmt/v5/").split("/")
        if method == "POST":
            assert isinstance(payload, dict)
            identifier = payload["@id"]
        else:
            identifier = unquote(parts[1])
        key = (parts[0], identifier)
        if method == "POST" and key in self.resources:
            return 409, b"already present"
        if method == "PUT" and key not in self.resources:
            return 404, b"unknown resource ID"
        self.resources[key] = payload
        return (204, b"") if method == "PUT" else (200, b'{"@id":"created"}')

    def writes(self):
        return [call for call in self.calls
                if call[0] in ("POST", "PUT") and call[1].startswith("/api/mgmt/v5/")
                and not call[1].endswith("/request")]


class SeedTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.token_file = Path(self.temp.name) / "token"
        self.token_file.write_text("kubernetes-subject-secret")
        self.schema = json.loads((DIRECTORY / "jad-profile.json").read_text())
        self.expressions = json.loads((DIRECTORY / "cel-expressions.json").read_text())
        self.api = FakeApi()
        api = self.api

        class Handler(BaseHTTPRequestHandler):
            def respond(self):
                data = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                status, body = api.handle(self.command, self.path, data, dict(self.headers))
                self.send_response(status)
                self.end_headers()
                self.wfile.write(body)

            do_GET = respond
            do_POST = respond
            do_PUT = respond

            def log_message(self, format, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
        thread.start()

        def stop_server():
            server.shutdown()
            server.server_close()
            thread.join()

        self.addCleanup(stop_server)
        base = f"http://127.0.0.1:{server.server_port}"
        self.env = {
            "EDC_BASE": base + "/api/mgmt/",
            "EDC_READINESS_URL": base + "/readiness",
            "JWTLET_TOKEN_URL": base + "/token",
            "JWTLET_TOKEN_FILE": str(self.token_file),
            "HTTP_RETRY_DELAY_SECONDS": "0",
            "HTTP_ATTEMPTS": "2",
        }
        self.client = seed.SeedClient(self.env)

    def run_seed(self):
        with redirect_stdout(io.StringIO()):
            seed.seed(self.client, self.schema, self.expressions)

    def test_creates_cache_then_three_evaluators_then_validator(self):
        self.run_seed()
        writes = self.api.writes()
        self.assertEqual([call[1].rsplit("/", 1)[-1] for call in writes], [
            "cacheddocuments", "celexpressions", "celexpressions", "celexpressions", "schemavalidators",
        ])
        self.assertEqual(len(self.api.resources), 5)
        document = writes[0][2]
        self.assertEqual(document["content"], self.schema)
        self.assertEqual(document["url"], self.schema["$id"])
        self.assertEqual(document["documentType"], "JSON_SCHEMA")
        self.assertEqual(document["pullStrategy"], "NEVER")
        validator = writes[-1][2]
        self.assertEqual(validator["version"], "v4")
        self.assertEqual(validator["validatedType"], "PolicyDefinition")
        self.assertEqual(validator["schema"], document["url"])
        self.assertEqual(validator["profiles"], [])
        exchange = next(call for call in self.api.calls if call[1] == "/token")
        self.assertEqual(exchange[2]["resource"], ["issuer"])
        self.assertEqual(exchange[2]["scope"], ["admin"])
        self.assertEqual(exchange[2]["audience"], ["edcv"])
        for call in writes:
            self.assertEqual(call[3]["Authorization"], "Bearer management-secret-1")

    def test_rerun_updates_existing_content_and_evicts_validator_last(self):
        self.run_seed()
        # Simulate the old profile-filtered binding already deployed in the cluster.
        self.api.resources["schemavalidators", seed.VALIDATOR_ID]["profiles"] = [self.schema["$id"]]
        self.api.calls.clear()
        self.schema["description"] = "Updated schema"
        self.expressions[0]["description"] = "Updated CEL metadata"
        self.run_seed()
        updates = [call for call in self.api.writes() if call[0] == "PUT"]
        self.assertEqual(len(updates), 5)
        self.assertTrue(updates[-1][1].endswith("schemavalidators/" + seed.VALIDATOR_ID))
        self.assertEqual(updates[-1][2]["profiles"], [])
        self.assertEqual(updates[0][2]["content"]["description"], "Updated schema")
        self.assertEqual(updates[1][2]["description"], "Updated CEL metadata")
        self.assertEqual(len(self.api.resources), 5)

    def test_missing_extension_fails_before_any_writes(self):
        self.api.responses["GET", "/api/mgmt/v5/schemavalidators"].append((404, b"missing extension"))
        with self.assertRaisesRegex(seed.SeedError, "HTTP 404"):
            self.run_seed()
        self.assertEqual(self.api.writes(), [])

    def test_forbidden_does_not_retry_or_write(self):
        self.api.responses["GET", "/api/mgmt/v5/cacheddocuments"].append((403, b"missing admin scope"))
        with self.assertRaisesRegex(seed.SeedError, "HTTP 403"):
            self.run_seed()
        self.assertEqual(self.api.writes(), [])
        self.assertEqual(self.api.exchanges, 1)

    def test_failed_cel_registration_does_not_bind_schema(self):
        self.api.responses["POST", "/api/mgmt/v5/celexpressions"].append((400, b"invalid CEL"))
        with self.assertRaisesRegex(seed.SeedError, "HTTP 400"):
            self.run_seed()
        self.assertNotIn(("schemavalidators", seed.VALIDATOR_ID), self.api.resources)

    def test_expired_token_is_refreshed_once(self):
        self.api.responses["GET", "/api/mgmt/v5/cacheddocuments"].append((401, b"expired"))
        self.run_seed()
        self.assertEqual(self.api.exchanges, 2)
        self.assertEqual(self.api.writes()[0][3]["Authorization"], "Bearer management-secret-2")

    def test_invalid_refreshed_token_fails(self):
        self.api.responses["GET", "/api/mgmt/v5/cacheddocuments"].extend([(401, b"expired")] * 2)
        with self.assertRaisesRegex(seed.SeedError, "refreshed JWTlet token"):
            self.run_seed()
        self.assertEqual(self.api.exchanges, 2)
        self.assertEqual(self.api.writes(), [])

    def test_transient_failure_is_retried(self):
        self.api.responses["POST", "/api/mgmt/v5/cacheddocuments"].append((503, b"not ready"))
        self.run_seed()
        posts = [call for call in self.api.writes() if call[1].endswith("cacheddocuments")]
        self.assertEqual(len(posts), 2)
        self.assertEqual(len(self.api.resources), 5)

    def test_transport_failure_has_bounded_retries(self):
        with patch.object(self.client, "raw_request", side_effect=URLError("private details")) as request:
            with redirect_stdout(io.StringIO()), self.assertRaisesRegex(seed.SeedError, "transport failure"):
                self.client.request("GET", self.client.base)
        self.assertEqual(request.call_count, 2)

    def test_readiness_wait_is_bounded(self):
        self.api.responses["GET", "/readiness"].append((503, b"starting"))
        self.client.readiness_timeout = 1
        with patch("seed.time.monotonic", side_effect=[0, 0, 1, 1]):
            with redirect_stdout(io.StringIO()), self.assertRaisesRegex(seed.SeedError, "readiness timeout"):
                self.client.wait_for_controlplane()
        self.assertEqual(self.api.writes(), [])

    def test_empty_subject_token_is_rejected(self):
        self.token_file.write_text("\n")
        with self.assertRaisesRegex(seed.SeedError, "empty"):
            self.run_seed()
        self.assertFalse(any(call[1] == "/token" for call in self.api.calls))

    def test_exchange_error_does_not_leak_secrets(self):
        self.api.responses["POST", "/token"].append((400, b"kubernetes-subject-secret"))
        with self.assertRaises(seed.SeedError) as error:
            self.run_seed()
        self.assertNotIn("kubernetes-subject-secret", str(error.exception))

    def test_missing_access_token_is_rejected(self):
        self.api.responses["POST", "/token"].append((200, b'{"token_type":"Bearer"}'))
        with self.assertRaisesRegex(seed.SeedError, "access_token"):
            self.run_seed()
        self.assertEqual(self.api.writes(), [])

    def test_invalid_profile_is_rejected_before_network_calls(self):
        self.schema["$id"] = "urn:other"
        with self.assertRaisesRegex(seed.SeedError, "must match"):
            self.run_seed()
        self.assertEqual(self.api.calls, [])

    def test_payloads_match_documented_profile_and_historical_partner_expression(self):
        self.assertEqual([expression["@id"] for expression in self.expressions], [
            "membership_expr", "manufacturer_expr", "cert-partner-access-policy-expression",
        ])
        self.assertEqual(len({expression["leftOperand"] for expression in self.expressions}), 3)
        for expression in self.expressions:
            definition = self.schema["$defs"][expression["leftOperand"] + "Constraint"]
            self.assertIn(expression["expression"], definition["$comment"])
            self.assertEqual(expression["scopes"], ["catalog", "contract.negotiation", "transfer.process"])
        # The former UI helper was removed in 91745e6; retain its exact expression
        # as a regression fixture so existing access policies remain compatible.
        self.assertEqual(
            self.expressions[-1]["expression"],
            "type(this.rightOperand) == list ? ctx.agent.id in this.rightOperand : "
            "ctx.agent.id == this.rightOperand",
        )


class HelmChartTests(unittest.TestCase):
    @staticmethod
    def render(*args):
        rendered = subprocess.check_output(
            ["helm", "template", "jad-ui", str(ROOT / "ops"), "--namespace", "edc-v", *args],
            text=True,
        )
        documents = {}
        for document in (doc for doc in rendered.split("\n---\n") if doc.strip("\n- ")):
            kind = re.search(r"^kind: (\S+)$", document, re.MULTILINE).group(1)
            name = re.search(r"^metadata:\n(?:  .*\n)*?  name: (\S+)$", document, re.MULTILINE)
            identifier = (kind, name.group(1).strip('"'))
            if identifier in documents:
                raise AssertionError(f"duplicate Helm resource: {identifier}")
            documents[identifier] = document
        return documents

    @classmethod
    def setUpClass(cls):
        cls.manifests = cls.render()

    def test_seed_includes_shared_schema_and_stable_configmap_references(self):
        schema_map = self.manifests["ConfigMap", "jad-profile-schema"]
        embedded = schema_map.split("  jad-profile.json: |\n", 1)[1]
        self.assertEqual(dedent(embedded).rstrip(), (DIRECTORY / "jad-profile.json").read_text().rstrip())
        job = self.manifests["Job", "jad-profile-seed"]
        for name in ("jad-profile-schema", "jad-profile-seed-code", "jad-profile-seed-settings"):
            self.assertIn(("ConfigMap", name), self.manifests)
            self.assertRegex(job, rf"configMap(?:Ref)?:\n\s+name: {name}\n")
        self.assertIn('serviceAccountName: "seed-jobs"\n', job)
        self.assertIn("ttlSecondsAfterFinished: 3600", job)

    def test_angular_publishes_only_schema_from_seed_directory(self):
        workspace = json.loads((ROOT / "angular.json").read_text())
        targets = workspace["projects"]["jad-ui"]["architect"]
        schema_asset = {
            "glob": "jad-profile.json",
            "input": "ops/jad-profile-seed",
            "output": "config",
        }
        for target in ("build", "test"):
            with self.subTest(target=target):
                assets = targets[target]["options"]["assets"]
                self.assertIn(schema_asset, assets)
                self.assertEqual(
                    [asset for asset in assets if asset.get("input") == "ops/jad-profile-seed"],
                    [schema_asset],
                )
        self.assertFalse((ROOT / "public/config/jad-profile.json").exists())
        for filename in ("kustomization.yaml", "kustomization.yml", "Kustomization"):
            self.assertEqual(list((ROOT / "public").rglob(filename)), [])

    def test_keycloak_uses_gateway_api(self):
        self.assertNotIn(("Ingress", "keycloak"), self.manifests)
        self.assertIn('gatewayClassName: "traefik"', self.manifests["Gateway", "keycloak-gateway"])
        self.assertIn("keycloak.jad.localhost", self.manifests["HTTPRoute", "keycloak"])

    def test_combined_release_includes_both_subcharts_and_keeps_proxy_identity(self):
        for name in ("jad-ui", "keycloak", "keycloakagent", "edc-administration-api-client",
                     "file-sharing-app", "file-sharing-app-mongodb"):
            self.assertIn(("Deployment", name), self.manifests)
        self.assertIn(("PersistentVolumeClaim", "file-sharing-app-mongodb"), self.manifests)
        self.assertIn(("ServiceAccount", "edc-administration-api-client"), self.manifests)
        self.assertIn('serviceAccountName: "edc-administration-api-client"',
                      self.manifests["Deployment", "edc-administration-api-client"])
        agent = self.manifests["Deployment", "keycloakagent"]
        self.assertIn('name: JWTLET_EDC_PROXY_SA\n              value: "edc-administration-api-client"', agent)
        self.assertIn('name: CONTROLPLANE_MANAGEMENT_URL', agent)
        self.assertIn('name: SIGLET_SIGNALING_URL', agent)
        self.assertIn("jad.localhost", self.manifests["HTTPRoute", "jad-ui"])
        self.assertIn('"redirectUri": "http://jad.localhost/login"', self.manifests["ConfigMap", "jad-ui-config"])

    def test_agent_configmap_uses_source(self):
        config = self.manifests["ConfigMap", "keycloakagent-config"]
        embedded = config.split("  agent.py: |\n", 1)[1].split("  requirements.txt: |", 1)[0]
        source = (ROOT / "ops/keycloakagent/agent.py").read_text()
        self.assertEqual(dedent(embedded).rstrip(), source.rstrip())

    def test_seed_only_flags_disable_other_resources(self):
        documents = self.render("--set", "ui.enabled=false,keycloak.enabled=false,keycloakAgent.enabled=false,"
                                "file-sharing-app.enabled=false,edc-administration-api-client.enabled=false")
        self.assertEqual(set(documents), {
            ("Job", "jad-profile-seed"),
            ("ConfigMap", "jad-profile-schema"),
            ("ConfigMap", "jad-profile-seed-code"),
            ("ConfigMap", "jad-profile-seed-settings"),
        })


if __name__ == "__main__":
    unittest.main()
