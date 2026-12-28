import json
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import CheckRequest, app


async def successful_check(*args):
    return {"status": "ok"}


class ApiTests(unittest.TestCase):
    def test_saas_runs_all_supported_checks(self):
        check_names = (
            "check_jsonrpc_http",
            "check_jsonrpc_ws",
            "check_yellowstone",
            "check_shredstream",
            "check_aperture_txstream",
            "check_aperture_simulation",
            "check_beam_http",
            "check_beam_quic",
        )
        patches = [
            patch(f"app.main.{name}", new=successful_check) for name in check_names
        ]

        for active_patch in patches:
            active_patch.start()
        try:
            response = TestClient(app).post(
                "/api/check",
                json={"http_token": "token", "endpoint_type": "saas"},
            )
        finally:
            for active_patch in reversed(patches):
                active_patch.stop()

        self.assertEqual(response.status_code, 200)
        result_checks = set()
        for line in response.text.splitlines():
            if line.startswith("data: "):
                payload = json.loads(line.removeprefix("data: "))
                if payload.get("check") and payload.get("status") == "ok":
                    result_checks.add(payload["check"])

        self.assertEqual(
            result_checks,
            {
                "jsonrpc_http",
                "jsonrpc_ws",
                "yellowstone_grpc",
                "shredstream_grpc",
                "aperture_txstream_grpc",
                "aperture_simulation_grpc",
                "beam_http",
                "beam_quic",
            },
        )

    def test_malformed_tokens_are_rejected_before_any_check(self):
        bad_tokens = ("a" * 10_000, "a" * 129, "t/../../etc", "a b", "a\n", "a\x00", "é")
        cases = [
            {"http_token": "token", field: token}
            for field in ("http_token", "yellowstone_token", "shredstream_token")
            for token in bad_tokens
        ]
        cases.append({"http_token": ""})

        with patch("app.main.resolve_endpoints") as resolve:
            for body in cases:
                with self.subTest(body={k: v[:20] for k, v in body.items()}):
                    response = TestClient(app).post("/api/check", json=body)
                    self.assertEqual(response.status_code, 422)
            resolve.assert_not_called()

    def test_validation_errors_do_not_echo_the_token(self):
        response = TestClient(app).post("/api/check", json={"http_token": "secret+key="})

        self.assertEqual(response.status_code, 422)
        self.assertNotIn("secret", response.text)
        self.assertEqual(response.json()["detail"][0]["loc"], ["body", "http_token"])

    def test_unpaired_surrogate_token_is_rejected(self):
        response = TestClient(app).post(
            "/api/check",
            content=b'{"http_token": "\\ud800"}',
            headers={"Content-Type": "application/json"},
        )

        self.assertEqual(response.status_code, 422)

    def test_valid_token_formats_are_accepted(self):
        for token in ("a" * 128, "Ab9" * 20, "123e4567-e89b-12d3-a456-426614174000", "a_b-c"):
            with self.subTest(token=token):
                self.assertEqual(CheckRequest(http_token=token).http_token, token)
        self.assertEqual(
            CheckRequest(http_token="token", yellowstone_token="").yellowstone_token, ""
        )
