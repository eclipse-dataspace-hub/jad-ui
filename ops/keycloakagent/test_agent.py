import json
import os
import subprocess
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

import requests

import agent


class DidResolutionTests(unittest.TestCase):
    def test_default_and_https_scheme_preserve_existing_document_paths(self):
        session = Mock()
        with patch.object(agent.CONFIG, "did_scheme", "http"):
            agent.resolve_did_document(session, "did:web:identity.test:participant")
        session.get.assert_called_with(
            "http://identity.test/participant/.well-known/did.json", timeout=30
        )
        with patch.object(agent.CONFIG, "did_scheme", "https"):
            agent.resolve_did_document(session, "did:web:identity.test")
        session.get.assert_called_with("https://identity.test/.well-known/did.json", timeout=30)

    def test_scheme_configuration_rejects_unsupported_values(self):
        with patch.dict(os.environ, {"DID_SCHEME": "https"}):
            self.assertEqual(agent.Config().did_scheme, "https")
        with patch.dict(os.environ, {"DID_SCHEME": "ftp"}):
            with self.assertRaisesRegex(ValueError, "DID_SCHEME"):
                agent.Config()


class KeycloakUserSyncTests(unittest.TestCase):
    def setUp(self):
        self.session = Mock()
        self.session.put.return_value.status_code = 204
        self.session.post.return_value.status_code = 204
        self.session.delete.return_value.status_code = 204
        self.session.get.return_value.json.return_value = []
        self.user_role = {"id": "role-user", "name": "tenant-user"}
        self.admin_role = {"id": "role-admin", "name": "tenant-admin"}
        self.unrelated_role = {"id": "other", "name": "other-role"}

    def sync(self):
        agent.sync_keycloak_user(
            self.session, "admin-token", self.user_role, "alice", "initial-password",
            "context-id", "did:web:identity.test:alice",
            "http://dsp.test/api/dsp/context-id/2025-1", "Alice Ltd",
        )

    def test_creation_sends_password_and_attributes_once_and_assigns_role(self):
        create = Mock(status_code=201, headers={"Location": "http://keycloak/users/new-id"})
        assign = Mock(status_code=204)
        self.session.post.side_effect = [create, assign]
        with patch.object(agent, "find_user", return_value=None):
            self.sync()
        self.assertEqual(self.session.post.call_count, 2)
        create_payload = self.session.post.call_args_list[0].kwargs["json"]
        self.assertEqual(create_payload["credentials"][0]["value"], "initial-password")
        self.assertEqual(create_payload["attributes"]["participant_context_id"], ["context-id"])
        self.assertEqual(create_payload["attributes"]["friendly_name"], ["Alice Ltd"])
        self.assertEqual(self.session.post.call_args_list[1].kwargs["json"], [self.user_role])
        self.session.put.assert_not_called()
        self.session.delete.assert_not_called()

    def test_update_preserves_password_and_skips_an_existing_role(self):
        self.session.get.return_value.json.return_value = [
            self.user_role, self.admin_role, self.unrelated_role,
        ]
        with patch.object(agent, "find_user", return_value="existing-id"):
            self.sync()
        self.session.put.assert_called_once()
        payload = self.session.put.call_args.kwargs["json"]
        self.assertNotIn("credentials", payload)
        self.assertEqual(payload["attributes"]["participant_context_id"], ["context-id"])
        self.session.post.assert_not_called()
        self.session.delete.assert_called_once()
        self.assertEqual(self.session.delete.call_args.kwargs["json"], [self.admin_role])

    def test_missing_role_is_assigned_and_only_conflicting_tenant_role_is_removed(self):
        self.session.get.return_value.json.return_value = [self.admin_role, self.unrelated_role]
        with patch.object(agent, "find_user", return_value="existing-id"):
            self.sync()
        self.session.post.assert_called_once()
        self.assertEqual(self.session.post.call_args.kwargs["json"], [self.user_role])
        self.assertEqual(self.session.delete.call_args.kwargs["json"], [self.admin_role])

    def test_failed_update_does_not_change_role_mappings(self):
        self.session.put.return_value.status_code = 500
        with patch.object(agent, "find_user", return_value="existing-id"):
            with self.assertRaisesRegex(RuntimeError, "failed to update user"):
                self.sync()
        self.session.get.assert_not_called()
        self.session.post.assert_not_called()
        self.session.delete.assert_not_called()


class SeededProviderTests(unittest.TestCase):
    def setUp(self):
        self.session = Mock()

    def test_lists_participants_directly_under_provider_one(self):
        self.session.get.return_value.json.return_value = [
            {"name": "Demo", "participants": [{"identifier": "did:web:demo"}, {}]},
            {"name": "Empty", "participants": None},
        ]
        with patch.object(agent.CONFIG, "redline_url", "http://redline.test/"):
            self.assertEqual(
                agent.list_redline_participants(self.session),
                [{"did": "did:web:demo", "tenant_name": "Demo"}],
            )
        self.session.get.assert_called_once_with(
            "http://redline.test/api/ui/service-providers/1/tenants", timeout=30
        )
        self.session.get.return_value.raise_for_status.assert_called_once_with()

    def test_does_not_fall_back_when_provider_one_is_unavailable(self):
        self.session.get.return_value.raise_for_status.side_effect = requests.HTTPError("404")
        with self.assertRaises(requests.HTTPError):
            agent.list_redline_participants(self.session)
        self.assertEqual(self.session.get.call_count, 1)

    def test_deployed_configmap_matches_agent_source(self):
        directory = Path(__file__).resolve().parent
        rendered = subprocess.check_output([
            "helm", "template", "jad-ui", str(directory.parent), "--namespace", "edc-v",
            "--show-only", "templates/keycloakagent/configmap.yaml",
            "--show-only", "templates/keycloakagent/deployment.yaml",
        ], text=True)
        embedded = rendered.split("  agent.py: |\n", 1)[1].split("  requirements.txt: |", 1)[0]
        source = "".join(
            line[4:] if line.startswith("    ") else line
            for line in embedded.splitlines(keepends=True)
        )
        self.assertEqual(source.rstrip(), (directory / "agent.py").read_text().rstrip())
        self.assertIn("name: CONTROLPLANE_MANAGEMENT_URL", rendered)
        self.assertIn("name: SIGLET_SIGNALING_URL", rendered)


class DataplaneTests(unittest.TestCase):
    def setUp(self):
        self.session = Mock()
        self.session.post.return_value.json.return_value = {"access_token": "management-token"}
        self.config = patch.multiple(
            agent.CONFIG,
            jwtlet_token_exchange_url="http://jwtlet.test/",
            jwtlet_audience="test-audience",
            jwtlet_issuer="http://jwtlet.test",
            jwtlet_jwks_uri="http://jwtlet.test/.well-known/jwks.json",
            controlplane_management_url="http://controlplane.test/api/mgmt/",
            siglet_signaling_url="http://siglet.test/",
        )
        self.config.start()
        self.addCleanup(self.config.stop)

    def test_registers_participant_bound_siglet_http_pull_dataplane(self):
        agent.register_siglet_dataplane(self.session, "subject-token", "provider-context")
        self.session.post.assert_called_once_with(
            "http://jwtlet.test/token",
            data={
                "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
                "subject_token": "subject-token",
                "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
                "resource": "provider-context",
                "scope": "management-api:admin",
                "audience": "test-audience",
            },
            timeout=30,
        )
        self.session.put.assert_called_once_with(
            "http://controlplane.test/api/mgmt/v5/participants/provider-context/dataplanes",
            headers={"Authorization": "Bearer management-token"},
            json={
                "dataplaneId": "siglet-provider-context",
                "endpoint": "http://siglet.test/api/v1/provider-context/dataflows",
                "profiles": ["https://w3id.org/dspace-sig/profile/http-pull"],
                "labels": [],
                "authorization": {
                    "type": "oauth2_token_exchange",
                    "tokenExchangeEndpoint": "http://jwtlet.test/token",
                    "resource": "provider-context",
                    "scope": "signaling",
                    "issuer": "http://jwtlet.test",
                    "jwksUri": "http://jwtlet.test/.well-known/jwks.json",
                },
            },
            timeout=30,
        )
        self.session.post.return_value.raise_for_status.assert_called_once_with()
        self.session.put.return_value.raise_for_status.assert_called_once_with()
        payload = json.dumps(self.session.put.call_args.kwargs["json"])
        self.assertNotIn("subject-token", payload)
        self.assertNotIn("management-token", payload)

    def test_repeated_registration_has_same_id_and_payload(self):
        for _ in range(2):
            agent.register_siglet_dataplane(self.session, "subject-token", "consumer-context")
        self.assertEqual(self.session.put.call_count, 2)
        self.assertEqual(*self.session.put.call_args_list)
        self.assertEqual(self.session.post.call_count, 2)

    def test_encodes_context_in_url_but_not_resource_or_id(self):
        agent.register_siglet_dataplane(self.session, "subject-token", "context /?#")
        url = self.session.put.call_args.args[0]
        payload = self.session.put.call_args.kwargs["json"]
        self.assertIn("/context%20%2F%3F%23/dataplanes", url)
        self.assertIn("/context%20%2F%3F%23/dataflows", payload["endpoint"])
        self.assertEqual(payload["authorization"]["resource"], "context /?#")
        self.assertEqual(payload["dataplaneId"], "siglet-context /?#")

    def test_failed_exchange_does_not_call_management(self):
        self.session.post.return_value.raise_for_status.side_effect = requests.HTTPError("403")
        with self.assertRaises(requests.HTTPError):
            agent.register_siglet_dataplane(self.session, "subject-token", "context")
        self.session.put.assert_not_called()

    def test_missing_or_invalid_token_does_not_call_management(self):
        for token in [None, "", "  ", 123]:
            with self.subTest(token=token):
                self.session.post.return_value.json.return_value = {"access_token": token}
                with self.assertRaisesRegex(RuntimeError, "management access_token"):
                    agent.register_siglet_dataplane(self.session, "subject-token", "context")
        self.session.put.assert_not_called()

    def test_failed_registration_is_not_logged_as_success(self):
        self.session.put.return_value.raise_for_status.side_effect = requests.HTTPError("500")
        with patch.object(agent.log, "info") as info:
            with self.assertRaises(requests.HTTPError):
                agent.register_siglet_dataplane(self.session, "subject-token", "context")
            messages = [call.args[0] % call.args[1:] for call in info.call_args_list]
        self.assertFalse(
            [message for message in messages if "registered Siglet dataplane" in message]
        )

    def test_registration_settings_are_configurable(self):
        env = {
            "JWTLET_TOKEN_EXCHANGE_URL": "http://tokens.test",
            "JWTLET_ISSUER": "http://tokens.test",
            "JWTLET_JWKS_URI": "http://tokens.test/jwks",
            "CONTROLPLANE_MANAGEMENT_URL": "http://management.test",
            "SIGLET_SIGNALING_URL": "http://signaling.test",
        }
        with patch.dict(os.environ, env, clear=True):
            config = agent.Config()
        self.assertEqual(config.jwtlet_token_exchange_url, env["JWTLET_TOKEN_EXCHANGE_URL"])
        self.assertEqual(config.jwtlet_issuer, env["JWTLET_ISSUER"])
        self.assertEqual(config.jwtlet_jwks_uri, env["JWTLET_JWKS_URI"])
        self.assertEqual(config.controlplane_management_url, env["CONTROLPLANE_MANAGEMENT_URL"])
        self.assertEqual(config.siglet_signaling_url, env["SIGLET_SIGNALING_URL"])

    def test_jwks_uri_defaults_to_issuer_well_known_path(self):
        with patch.dict(os.environ, {}, clear=True):
            config = agent.Config()
        self.assertEqual(config.jwtlet_issuer, "http://jwtlet.edc-v.svc.cluster.local:8080")
        self.assertEqual(
            config.jwtlet_jwks_uri,
            "http://jwtlet.edc-v.svc.cluster.local:8080/.well-known/jwks.json",
        )

    def test_sync_registers_both_participants_and_retries_without_blocking_users(self):
        participants = [
            {"did": f"did:web:identity.test:demo-{name}", "tenant_name": name}
            for name in ["provider", "consumer"]
        ]
        def document_for_participant(session, did):
            context = did.rsplit(":", 1)[1]
            return {"service": [{
                "type": "ProtocolEndpoint",
                "serviceEndpoint": f"http://dsp.test/api/dsp/{context}/2025-1",
            }]}

        with ExitStack() as stack:
            mocks = {}
            for name, value in {
                "read_subject_token": "subject-token",
                "get_keycloak_admin_token": "admin-token",
                "get_role": {"name": "tenant-user"},
                "list_redline_participants": participants,
                "resolve_did_document": None,
                "upsert_jwtlet_mapping": None,
                "register_siglet_dataplane": None,
                "sync_keycloak_user": None,
            }.items():
                mocks[name] = stack.enter_context(patch.object(agent, name, return_value=value))
            mocks["resolve_did_document"].side_effect = document_for_participant
            registration = mocks["register_siglet_dataplane"]
            registration.side_effect = [requests.HTTPError("503"), None, None, None]
            with self.assertLogs(agent.log, level="ERROR"):
                agent.sync_once(self.session)
            agent.sync_once(self.session)
        self.assertEqual(registration.call_count, 4)
        self.assertEqual([call.args[2] for call in registration.call_args_list], [
            "demo-provider", "demo-consumer", "demo-provider", "demo-consumer",
        ])
        self.assertEqual(mocks["sync_keycloak_user"].call_count, 8)
        self.assertEqual(mocks["read_subject_token"].call_count, 2)
        usernames = [call.args[3] for call in mocks["sync_keycloak_user"].call_args_list]
        self.assertEqual(usernames[:4], [
            "demo-provider", "demo-provider-admin", "demo-consumer", "demo-consumer-admin",
        ])


if __name__ == "__main__":
    unittest.main()
