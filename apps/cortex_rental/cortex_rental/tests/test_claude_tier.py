"""Passage à Claude (2026-12-07) : requête valide pour les modèles 5.5, boucle d'outils contre un faux serveur qui refuse comme la
vraie API, valeurs par défaut et migration des sites existants.

Aucune clé Anthropic n'existe dans l'environnement de test : le protocole est prouvé contre un faux serveur fidèle aux règles
publiées (champs refusés, blocs de réflexion intacts, alternance des rôles), pas contre l'API réelle."""

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from cortex_rental.patches import switch_default_models_to_claude as migration_patch
from cortex_rental.services.ai import settings as ai_settings
from cortex_rental.services.ai.providers import (
    AIProviderError,
    AnthropicProvider,
    ProviderResult,
    ToolCall,
    claude_effort,
    provider_for,
)

TOOLS = [
    {
        "name": "list_rentals",
        "description": "Liste les locations.",
        "parameters": {"type": "object", "properties": {"state": {"type": "string"}}},
    }
]
FORBIDDEN = ("temperature", "top_p", "top_k")


def provider(model="claude-sonnet-5-5", **kw):
    return AnthropicProvider(model, "sk-ant-test", temperature=0.2, max_output_tokens=1024, **kw)


class TestRequestBody(unittest.TestCase):
    def test_never_sends_sampling_parameters_even_when_configured(self):
        for model in ("claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-4-5"):
            body = provider(model).request_body("S", [{"role": "user", "content": "x"}], TOOLS)
            for key in FORBIDDEN:
                self.assertNotIn(key, body, f"{model} : {key}")

    def test_never_forces_a_tool(self):
        body = provider().request_body("S", [{"role": "user", "content": "x"}], TOOLS)
        self.assertNotIn("tool_choice", body)

    def test_max_tokens_leaves_room_for_thinking(self):
        self.assertGreaterEqual(provider().request_body("S", [], TOOLS)["max_tokens"], 4096)
        big = AnthropicProvider("claude-opus-5-5", "k", max_output_tokens=8000)
        self.assertEqual(big.request_body("S", [], TOOLS)["max_tokens"], 8000)

    def test_effort_is_frugal_by_family_and_absent_for_old_models(self):
        self.assertEqual(claude_effort("claude-haiku-5-5"), "low")
        self.assertEqual(claude_effort("claude-sonnet-5-5"), "medium")
        self.assertEqual(claude_effort("claude-opus-5-5"), "high")
        self.assertEqual(claude_effort("claude-sonnet-5"), "medium")
        for old in ("claude-haiku-4-5", "claude-sonnet-4-6", "claude-opus-4-8", "gemini-3.8-flash", ""):
            self.assertEqual(claude_effort(old), "", old)
        body = provider("claude-haiku-5-5").request_body("S", [], TOOLS)
        self.assertEqual(body["output_config"], {"effort": "low"})
        self.assertNotIn("output_config", provider("claude-haiku-4-5").request_body("S", [], TOOLS))

    def test_prompt_cache_is_requested_and_tools_use_the_anthropic_shape(self):
        body = provider().request_body("S", [], TOOLS)
        self.assertEqual(body["cache_control"], {"type": "ephemeral"})
        self.assertEqual(body["tools"][0]["input_schema"], TOOLS[0]["parameters"])
        self.assertEqual(body["system"], "S")

    def test_the_provider_for_a_claude_id_is_anthropic(self):
        self.assertIsInstance(provider_for("claude-haiku-5-5", "k"), AnthropicProvider)


class TestParse(unittest.TestCase):
    def test_thinking_blocks_are_kept_and_replayed_unchanged(self):
        content = [
            {"type": "thinking", "thinking": "", "signature": "sig-abc"},
            {"type": "text", "text": "Je regarde."},
            {"type": "tool_use", "id": "toolu_1", "name": "list_rentals", "input": {"state": "Quote"}},
        ]
        p = provider()
        result = p.parse(
            {"content": content, "stop_reason": "tool_use", "usage": {"input_tokens": 5, "output_tokens": 7}}
        )
        self.assertEqual(result.tool_calls, [ToolCall(name="list_rentals", args={"state": "Quote"}, id="toolu_1")])
        self.assertEqual(p.assistant_message(result), {"role": "assistant", "content": content})

    def test_cache_tokens_count_as_input_so_cost_is_never_underestimated(self):
        usage = {
            "input_tokens": 100,
            "cache_creation_input_tokens": 3000,
            "cache_read_input_tokens": 2000,
            "output_tokens": 40,
        }
        result = provider().parse(
            {"content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn", "usage": usage}
        )
        self.assertEqual((result.input_tokens, result.output_tokens), (5100, 40))

    def test_a_refusal_is_a_clear_french_error_not_a_fake_answer(self):
        for content in ([], [{"type": "text", "text": "partiel"}]):
            with self.assertRaises(AIProviderError) as ctx:
                provider().parse({"content": content, "stop_reason": "refusal", "stop_details": {"category": "cyber"}})
            self.assertIn("n'a pas pu répondre", str(ctx.exception))
        # Un refus qui a tout de même demandé un outil n'est pas traité comme un refus complet.
        ok = provider().parse(
            {
                "content": [{"type": "tool_use", "id": "t", "name": "list_rentals", "input": {}}],
                "stop_reason": "refusal",
            }
        )
        self.assertEqual(len(ok.tool_calls), 1)


class FakeAnthropic(BaseHTTPRequestHandler):
    """Refuse comme la vraie API : champs interdits, `tool_choice` forcé, historique non alterné, `tool_use` sans `tool_result`,
    blocs de réflexion modifiés. Premier appel : réflexion + outil. Second appel : réponse finale avec jetons de cache."""

    seen: list = []
    first_content = [
        {"type": "thinking", "thinking": "", "signature": "sig-xyz"},
        {"type": "tool_use", "id": "toolu_42", "name": "list_rentals", "input": {"state": "Quote"}},
    ]

    def log_message(self, *args):
        pass

    def _reply(self, code, payload):
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _bad(self, message):
        self._reply(400, {"type": "error", "error": {"type": "invalid_request_error", "message": message}})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeAnthropic.seen.append(body)
        if self.headers.get("x-api-key") != "sk-ant-test":
            return self._reply(401, {"type": "error", "error": {"type": "authentication_error", "message": "clé"}})
        if not self.headers.get("anthropic-version"):
            return self._bad("anthropic-version manquant")
        for key in FORBIDDEN:
            if key in body:
                return self._bad(f"{key} : champ refusé par ce modèle")
        if (body.get("tool_choice") or {}).get("type") in ("any", "tool"):
            return self._bad("tool_choice forcé refusé")
        if body.get("thinking", {}).get("type") in ("disabled", "enabled"):
            return self._bad("thinking refusé")
        effort = (body.get("output_config") or {}).get("effort")
        if effort not in (None, "low", "medium", "high", "xhigh", "max"):
            return self._bad("effort invalide")
        messages = body.get("messages") or []
        roles = [m["role"] for m in messages]
        if not messages or roles[0] != "user" or any(a == b for a, b in zip(roles, roles[1:])):
            return self._bad("les rôles doivent alterner en commençant par user")
        if len(messages) == 1:
            return self._reply(
                200,
                {
                    "content": FakeAnthropic.first_content,
                    "stop_reason": "tool_use",
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                },
            )
        # Second tour : l'assistant précédent doit être EXACTEMENT ce qui a été reçu, puis un tool_result pour chaque tool_use.
        if messages[1] != {"role": "assistant", "content": FakeAnthropic.first_content}:
            return self._bad("l'historique modifié (blocs de réflexion) est refusé")
        results = [b for b in messages[2]["content"] if b.get("type") == "tool_result"]
        if [r["tool_use_id"] for r in results] != ["toolu_42"]:
            return self._bad("chaque tool_use exige un tool_result")
        self._reply(
            200,
            {
                "content": [{"type": "text", "text": "36 devis."}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 20, "cache_read_input_tokens": 4000, "output_tokens": 6},
            },
        )


class TestToolLoopAgainstAFussyServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), FakeAnthropic)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.original = AnthropicProvider.URL
        AnthropicProvider.URL = f"http://127.0.0.1:{cls.server.server_address[1]}/v1/messages"

    @classmethod
    def tearDownClass(cls):
        AnthropicProvider.URL = cls.original
        cls.server.shutdown()

    def test_a_full_tool_loop_is_accepted_for_each_family(self):
        for model in ("claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"):
            FakeAnthropic.seen.clear()
            p = provider(model)
            messages = [p.user_message("Combien de devis ?")]
            first = p.generate("S", messages, TOOLS)
            self.assertEqual([c.name for c in first.tool_calls], ["list_rentals"], model)
            messages.append(p.assistant_message(first))
            messages.append(
                p.tool_results_message(
                    [{"name": "list_rentals", "id": first.tool_calls[0].id, "result": {"total": 36}}]
                )
            )
            final = p.generate("S", messages, TOOLS)
            self.assertEqual(final.text, "36 devis.", model)
            self.assertEqual(final.input_tokens, 4020)  # entrée + lecture en cache
            self.assertEqual(len(FakeAnthropic.seen), 2)

    def test_the_fussy_server_would_have_refused_the_old_request_shape(self):
        """Preuve que le faux serveur est exigeant : l'ancienne forme (avec `temperature`) est refusée."""
        import urllib.error
        import urllib.request

        body = json.dumps(
            {
                "model": "claude-sonnet-5-5",
                "max_tokens": 10,
                "temperature": 0.2,
                "messages": [{"role": "user", "content": "x"}],
            }
        )
        request = urllib.request.Request(
            AnthropicProvider.URL,
            data=body.encode(),
            headers={"x-api-key": "sk-ant-test", "anthropic-version": "2023-06-01", "content-type": "application/json"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(request, timeout=5)
        self.assertEqual(ctx.exception.code, 400)


class TestDefaults(unittest.TestCase):
    def test_claude_everywhere_by_default_and_gemma_off(self):
        d = ai_settings.DEFAULTS
        self.assertEqual(d["model"], "claude-haiku-5-5")
        self.assertEqual((d["price_input_per_mtok"], d["price_output_per_mtok"]), (0.10, 0.50))
        self.assertEqual(d["tier_equilibre_model"], "claude-sonnet-5-5")
        self.assertEqual(d["tier_avance_model"], "claude-opus-5-5")
        self.assertEqual(d["economy_model"], "claude-haiku-5-5")
        self.assertEqual(d["default_tier"], "rapide")
        for off in ("tier_gemma_enabled", "tier_local_enabled", "tier_luna_enabled"):
            self.assertEqual(d[off], 0, off)

    def test_prices_match_the_verified_table(self):
        d = ai_settings.DEFAULTS
        for model, (pin, pout) in {
            d["model"]: (d["price_input_per_mtok"], d["price_output_per_mtok"]),
            d["tier_equilibre_model"]: (d["tier_equilibre_price_input"], d["tier_equilibre_price_output"]),
            d["tier_avance_model"]: (d["tier_avance_price_input"], d["tier_avance_price_output"]),
        }.items():
            self.assertEqual(
                (ai_settings.VERIFIED_MODELS[model]["input"], ai_settings.VERIFIED_MODELS[model]["output"]),
                (pin, pout),
                model,
            )

    def test_with_only_an_anthropic_key_the_three_claude_tiers_are_offered(self):
        values = {
            **ai_settings.DEFAULTS,
            "anthropic_api_key": "sk-ant-test",
            "api_key": "",
            "openai_api_key": "",
            "local_base_url": "",
        }
        configured = [t["key"] for t in ai_settings.tiers(values) if t["configured"]]
        self.assertEqual(configured, ["rapide", "equilibre", "avance"])
        self.assertEqual(ai_settings.default_tier(values), "rapide")

    def test_without_the_anthropic_key_nothing_is_offered_even_with_a_gemini_key(self):
        values = {**ai_settings.DEFAULTS, "anthropic_api_key": "", "api_key": "AIza-test", "local_base_url": ""}
        self.assertEqual([t["key"] for t in ai_settings.tiers(values) if t["configured"]], [])

    def test_the_provider_keeps_gemma_available_when_a_site_turns_it_back_on(self):
        values = {
            **ai_settings.DEFAULTS,
            "api_key": "AIza-test",
            "anthropic_api_key": "sk-ant-test",
            "tier_gemma_enabled": 1,
        }
        self.assertIn("gemma", [t["key"] for t in ai_settings.tiers(values) if t["configured"]])


class TestMigrationPatch(unittest.TestCase):
    OLD = {
        "model": "gemini-3.8-flash",
        "price_input_per_mtok": 0.75,
        "price_output_per_mtok": 3.75,
        "economy_model": "gemini-3.1-flash-lite",
        "economy_price_input_per_mtok": 0.25,
        "economy_price_output_per_mtok": 1.5,
        "tier_gemma_enabled": "1",
        "tier_local_enabled": 1,
    }

    def test_old_gemini_defaults_move_to_haiku_and_gemma_is_switched_off(self):
        out = migration_patch.migration(dict(self.OLD))
        self.assertEqual(out["model"], "claude-haiku-5-5")
        self.assertEqual((out["price_input_per_mtok"], out["price_output_per_mtok"]), (0.10, 0.50))
        self.assertEqual(out["economy_model"], "claude-haiku-5-5")
        self.assertEqual((out["tier_gemma_enabled"], out["tier_local_enabled"]), (0, 0))

    def test_a_chosen_model_or_price_is_never_touched(self):
        chosen = {**self.OLD, "model": "claude-opus-5-5"}
        self.assertNotIn("model", migration_patch.migration(chosen))
        repriced = {**self.OLD, "price_output_per_mtok": 7.5}  # le tarif de Gemini 3.8 Flash dès 2027, saisi à la main
        out = migration_patch.migration(repriced)
        self.assertNotIn("model", out)
        self.assertNotIn("price_input_per_mtok", out)
        self.assertIn("economy_model", out)  # l'économique n'a pas été modifié : il migre

    def test_nothing_stored_means_nothing_written_and_off_stays_off(self):
        self.assertEqual(migration_patch.migration({}), {})
        self.assertEqual(migration_patch.migration({"tier_gemma_enabled": "0", "tier_local_enabled": 0}), {})

    def test_the_patch_is_registered_and_runs_last_on_new_sites(self):
        import os

        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(here, "patches.txt")) as handle:
            patches = handle.read().split()
        self.assertEqual(patches[-1], "cortex_rental.patches.switch_default_models_to_claude")
        with open(os.path.join(here, "setup.py")) as handle:
            setup_src = handle.read()
        self.assertLess(
            setup_src.index("set_small_model_timeouts.execute()"),
            setup_src.index("switch_default_models_to_claude.execute()"),
        )


class TestProviderResultUnchanged(unittest.TestCase):
    def test_gateway_contract_still_holds(self):
        r = ProviderResult(text="x", input_tokens=1, output_tokens=2)
        self.assertEqual((r.text, r.raw, r.tool_calls), ("x", None, []))


if __name__ == "__main__":
    unittest.main()
