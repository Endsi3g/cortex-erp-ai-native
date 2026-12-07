"""Fournisseurs de modèles. Changer de modèle = changer le champ « Modèle » des réglages de l'IA ; changer de
fournisseur = ajouter une classe ici. Le reste de la passerelle ne connaît que l'interface `LLMProvider`.

Le préfixe de l'identifiant choisit le fournisseur (`gemini-…` → Google, `claude-…` → Anthropic, `gpt-…` → OpenAI). Aucun identifiant de modèle n'est codé en dur
ailleurs que dans les réglages.
"""

import json
import re
import time
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


class AIConfigurationError(RuntimeError):
    """L'IA n'est pas (ou mal) configurée : clé manquante, modèle inconnu."""


class AIProviderError(RuntimeError):
    """Le fournisseur a refusé ou n'a pas répondu ; le message est sûr à afficher."""

    def __init__(self, message: str, status: Optional[int] = None, retryable: bool = False):
        super().__init__(message)
        self.status = status
        self.retryable = retryable


@dataclass
class ToolCall:
    name: str
    args: Dict[str, Any]
    id: str = ""


@dataclass
class ProviderResult:
    text: str = ""
    tool_calls: List[ToolCall] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    raw: Any = None  # message natif du fournisseur, à renvoyer tel quel au tour suivant


class LLMProvider(ABC):
    name = "abstract"

    def __init__(
        self, model: str, api_key: str, timeout: int = 60, temperature: float = 0.2, max_output_tokens: int = 1024
    ):
        self.model = model
        self.api_key = api_key
        self.timeout = max(10, min(int(timeout or 60), 180))
        self.temperature = temperature
        self.max_output_tokens = int(max_output_tokens or 1024)

    # messages natifs
    @abstractmethod
    def user_message(self, text: str) -> Any: ...

    @abstractmethod
    def assistant_message(self, result: ProviderResult) -> Any: ...

    @abstractmethod
    def tool_results_message(self, results: List[Dict[str, Any]]) -> Any: ...

    @abstractmethod
    def history_message(self, role: str, text: str) -> Any: ...

    @abstractmethod
    def generate(self, system: str, messages: List[Any], tools: List[Dict[str, Any]]) -> ProviderResult: ...


class GeminiProvider(LLMProvider):
    """Google Gemini (API « generateContent » avec appel de fonctions)."""

    name = "Google Gemini"
    BASE_URL = "https://generativelanguage.googleapis.com/v1beta"

    @classmethod
    def base_url(cls) -> str:
        """Adresse de l'API. La clé de site `cortex_ai_gemini_base_url` ne sert qu'aux essais (faux serveur local, jamais en
        production) : seule une adresse https, ou http vers la machine locale, est acceptée; sinon l'adresse officielle."""
        try:
            import frappe

            override = str(frappe.conf.get("cortex_ai_gemini_base_url") or "").strip().rstrip("/")
        except Exception:
            override = ""
        if override.startswith("https://") or override.startswith(("http://127.0.0.1", "http://localhost")):
            return override
        return cls.BASE_URL

    def user_message(self, text: str) -> Any:
        return {"role": "user", "parts": [{"text": text}]}

    def history_message(self, role: str, text: str) -> Any:
        return {"role": "user" if role == "user" else "model", "parts": [{"text": text}]}

    def assistant_message(self, result: ProviderResult) -> Any:
        # On renvoie le message tel que reçu : les modèles récents y joignent des signatures à conserver entre les tours.
        if result.raw:
            return result.raw
        parts: List[Dict[str, Any]] = []
        if result.text:
            parts.append({"text": result.text})
        for call in result.tool_calls:
            parts.append({"functionCall": {"name": call.name, "args": call.args}})
        return {"role": "model", "parts": parts}

    def tool_results_message(self, results: List[Dict[str, Any]]) -> Any:
        return {
            "role": "user",
            "parts": [{"functionResponse": {"name": r["name"], "response": {"result": r["result"]}}} for r in results],
        }

    @staticmethod
    def schema(node: Any) -> Any:
        """Schéma de paramètres au format de l'API Gemini : types en majuscules (« OBJECT », « STRING »…), jamais de `required`
        vide. Un objet sans propriété n'est pas valide : l'appelant omet alors `parameters` (voir `_declarations`)."""
        if isinstance(node, list):
            return [GeminiProvider.schema(n) for n in node]
        if not isinstance(node, dict):
            return node
        out: Dict[str, Any] = {}
        for key, value in node.items():
            if key == "type" and isinstance(value, str):
                out[key] = value.upper()
            elif key == "required" and not value:
                continue
            elif key == "properties" and isinstance(value, dict):
                out[key] = {name: GeminiProvider.schema(spec) for name, spec in value.items()}
            else:
                out[key] = GeminiProvider.schema(value)
        return out

    def _declarations(self, tools: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        declarations = []
        for t in tools:
            declaration = {"name": t["name"], "description": t["description"]}
            parameters = t.get("parameters") or {}
            # Une fonction sans argument se déclare sans `parameters` (un OBJECT à `properties` vide est refusé par l'API).
            if parameters.get("properties"):
                declaration["parameters"] = self.schema(parameters)
            declarations.append(declaration)
        return declarations

    def request_body(self, system: str, messages: List[Any], tools: List[Dict[str, Any]]) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": messages,
            "generationConfig": {"temperature": self.temperature, "maxOutputTokens": self.max_output_tokens},
        }
        if tools:
            body["tools"] = [{"functionDeclarations": self._declarations(tools)}]
        return body

    def parse(self, payload: Dict[str, Any]) -> ProviderResult:
        candidates = payload.get("candidates") or []
        if not candidates:
            reason = (payload.get("promptFeedback") or {}).get("blockReason")
            raise AIProviderError("Le modèle n'a pas pu répondre à cette demande." + (f" ({reason})" if reason else ""))
        content = candidates[0].get("content") or {}
        text_parts, calls = [], []
        for index, part in enumerate(content.get("parts") or []):
            if part.get("text") and not part.get("thought"):
                text_parts.append(part["text"])
            call = part.get("functionCall")
            if call:
                calls.append(ToolCall(name=call.get("name", ""), args=call.get("args") or {}, id=str(index)))
        usage = payload.get("usageMetadata") or {}
        return ProviderResult(
            text="".join(text_parts).strip(),
            tool_calls=calls,
            input_tokens=int(usage.get("promptTokenCount") or 0),
            output_tokens=int(usage.get("candidatesTokenCount") or 0) + int(usage.get("thoughtsTokenCount") or 0),
            raw=content or None,
        )

    def generate(self, system: str, messages: List[Any], tools: List[Dict[str, Any]]) -> ProviderResult:
        if not self.api_key:
            raise AIConfigurationError("Aucune clé API n'est configurée pour le fournisseur d'IA.")
        url = f"{self.base_url()}/models/{self.model}:generateContent"
        data = json.dumps(self.request_body(system, messages, tools), ensure_ascii=False).encode("utf-8")
        last: Optional[Exception] = None
        for attempt in range(2):
            request = urllib.request.Request(
                url,
                data=data,
                headers={"x-goog-api-key": self.api_key, "Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    return self.parse(json.loads(response.read().decode("utf-8")))
            except urllib.error.HTTPError as exc:
                last = self._http_error(exc)
                if not (isinstance(last, AIProviderError) and last.retryable) or attempt:
                    raise last from exc
                time.sleep(1.0)
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                last = AIProviderError(
                    "Le service d'IA n'a pas répondu à temps. Réessayez dans un instant.", retryable=True
                )
                if attempt:
                    raise last from exc
                time.sleep(1.0)
        raise last or AIProviderError("Le service d'IA est indisponible.")

    @staticmethod
    def _http_error(exc: urllib.error.HTTPError) -> Exception:
        if exc.code in (401, 403):
            # Une clé REFUSÉE n'est pas une clé ABSENTE : on le dit (jamais le mode démonstration, qui laisserait croire que tout va bien).
            return AIProviderError(
                "La clé API du fournisseur d'IA est refusée. Un administrateur doit la vérifier.", status=exc.code
            )
        if exc.code == 404:
            return AIProviderError("Ce modèle d'IA n'est pas disponible chez le fournisseur.", status=404)
        if exc.code == 429:
            return AIProviderError(
                "Le service d'IA est très sollicité. Réessayez dans un instant.", status=429, retryable=True
            )
        if exc.code >= 500:
            return AIProviderError("Le service d'IA est momentanément indisponible.", status=exc.code, retryable=True)
        return AIProviderError(f"Le service d'IA a refusé la demande (erreur {exc.code}).", status=exc.code)


CLAUDE_5 = re.compile(r"^claude-(haiku|sonnet|opus|fable|mythos)-5(-|$)")


def claude_effort(model: str) -> str:
    """Effort de réflexion (`output_config.effort`) par famille Claude 5 : frugal en jetons là où la vitesse compte, plus
    poussé là où la qualité compte. Haiku `low`, Sonnet `medium`, Opus `high` (et au-delà). Vide pour les anciens
    modèles (Haiku 4.5, Sonnet 4.5…), qui refusent ce paramètre."""
    lowered = (model or "").strip().lower()
    if not CLAUDE_5.match(lowered):
        return ""
    if "haiku" in lowered:
        return "low"
    if "sonnet" in lowered:
        return "medium"
    return "high"


class AnthropicProvider(LLMProvider):
    """Anthropic Claude (API « Messages » avec appel d'outils)."""

    name = "Anthropic Claude"
    URL = "https://api.anthropic.com/v1/messages"
    VERSION = "2023-06-01"

    def user_message(self, text: str) -> Any:
        return {"role": "user", "content": text}

    def history_message(self, role: str, text: str) -> Any:
        return {"role": "user" if role == "user" else "assistant", "content": text}

    def assistant_message(self, result: ProviderResult) -> Any:
        # Le contenu natif (blocs texte et tool_use) est renvoyé tel quel : l'API exige les mêmes `id` au tour suivant.
        if result.raw:
            return {"role": "assistant", "content": result.raw}
        content: List[Dict[str, Any]] = []
        if result.text:
            content.append({"type": "text", "text": result.text})
        for call in result.tool_calls:
            content.append({"type": "tool_use", "id": call.id, "name": call.name, "input": call.args})
        return {"role": "assistant", "content": content}

    def tool_results_message(self, results: List[Dict[str, Any]]) -> Any:
        return {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": r.get("id") or "",
                    "content": json.dumps(r["result"], ensure_ascii=False, default=str),
                    **({"is_error": True} if isinstance(r["result"], dict) and r["result"].get("error") else {}),
                }
                for r in results
            ],
        }

    # La réflexion consomme du budget de `max_tokens` : un plafond trop bas (1 024) coupe la réponse en plein milieu.
    MIN_MAX_TOKENS = 4096

    def request_body(self, system: str, messages: List[Any], tools: List[Dict[str, Any]]) -> Dict[str, Any]:
        # Jamais de `temperature`, `top_p` ni `top_k` : les modèles Claude 5.5 refusent toute valeur modifiée (erreur 400) et
        # l'API refuse ces champs même par défaut dès la version 2026-10-21. Omettre est toujours valide.
        body: Dict[str, Any] = {
            "model": self.model,
            "system": system,
            "messages": messages,
            "max_tokens": max(self.max_output_tokens, self.MIN_MAX_TOKENS),
            # Cache d'invite automatique : consignes + outils sont renvoyés à chaque étape de la boucle d'outils; une lecture
            # en cache coûte une fraction du prix d'entrée. Sous le minimum cachable du modèle, l'API l'ignore sans erreur.
            "cache_control": {"type": "ephemeral"},
        }
        effort = claude_effort(self.model)
        if effort:
            body["output_config"] = {"effort": effort}
        if tools:
            body["tools"] = [
                {"name": t["name"], "description": t["description"], "input_schema": t["parameters"]} for t in tools
            ]
        return body

    def parse(self, payload: Dict[str, Any]) -> ProviderResult:
        content = payload.get("content") or []
        text_parts, calls = [], []
        for block in content:
            if block.get("type") == "text" and block.get("text"):
                text_parts.append(block["text"])
            elif block.get("type") == "tool_use":
                calls.append(
                    ToolCall(name=block.get("name", ""), args=block.get("input") or {}, id=block.get("id", ""))
                )
        if payload.get("stop_reason") == "refusal" and not calls:
            # Les classificateurs de sécurité du fournisseur ont refusé : réponse HTTP 200 sans contenu utile, jamais un faux succès.
            raise AIProviderError(
                "Le modèle n'a pas pu répondre à cette demande. Reformulez-la ou choisissez un autre niveau."
            )
        usage = payload.get("usage") or {}
        # Les jetons du cache comptent comme des jetons d'entrée : le coût affiché n'est jamais sous-estimé (une lecture en
        # cache coûte en réalité moins cher).
        input_tokens = sum(
            int(usage.get(k) or 0) for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
        )
        return ProviderResult(
            text="".join(text_parts).strip(),
            tool_calls=calls,
            input_tokens=input_tokens,
            output_tokens=int(usage.get("output_tokens") or 0),
            raw=content
            or None,  # blocs de réflexion compris : à renvoyer tels quels, sinon l'API refuse l'historique modifié
        )

    def generate(self, system: str, messages: List[Any], tools: List[Dict[str, Any]]) -> ProviderResult:
        if not self.api_key:
            raise AIConfigurationError("Aucune clé API Anthropic n'est configurée.")
        data = json.dumps(self.request_body(system, messages, tools), ensure_ascii=False).encode("utf-8")
        last: Optional[Exception] = None
        for attempt in range(2):
            request = urllib.request.Request(
                self.URL,
                data=data,
                headers={
                    "x-api-key": self.api_key,
                    "anthropic-version": self.VERSION,
                    "content-type": "application/json",
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    return self.parse(json.loads(response.read().decode("utf-8")))
            except urllib.error.HTTPError as exc:
                last = GeminiProvider._http_error(exc)
                if not (isinstance(last, AIProviderError) and last.retryable) or attempt:
                    raise last from exc
                time.sleep(1.0)
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                last = AIProviderError(
                    "Le service d'IA n'a pas répondu à temps. Réessayez dans un instant.", retryable=True
                )
                if attempt:
                    raise last from exc
                time.sleep(1.0)
        raise last or AIProviderError("Le service d'IA est indisponible.")


class OpenAIProvider(LLMProvider):
    """OpenAI GPT (API « Chat Completions » avec appel de fonctions).

    GPT-6 Luna n'accepte l'appel de fonctions en Chat Completions que si `reasoning_effort` vaut « none » (documentation
    OpenAI, vérifiée le 2026-10-07). Non essayé avec une vraie clé : couvert par des tests de format seulement."""

    name = "OpenAI GPT"
    URL = "https://api.openai.com/v1/chat/completions"

    def user_message(self, text: str) -> Any:
        return {"role": "user", "content": text}

    def history_message(self, role: str, text: str) -> Any:
        return {"role": "user" if role == "user" else "assistant", "content": text}

    def assistant_message(self, result: ProviderResult) -> Any:
        # Le message natif est renvoyé tel quel : l'API exige les mêmes `tool_calls[].id` au tour suivant.
        if result.raw:
            return result.raw
        message: Dict[str, Any] = {"role": "assistant", "content": result.text or None}
        if result.tool_calls:
            message["tool_calls"] = [
                {
                    "id": c.id,
                    "type": "function",
                    "function": {"name": c.name, "arguments": json.dumps(c.args, ensure_ascii=False)},
                }
                for c in result.tool_calls
            ]
        return message

    def tool_results_message(self, results: List[Dict[str, Any]]) -> Any:
        # Un message « tool » par appel : la passerelle accepte une liste de messages.
        return [
            {
                "role": "tool",
                "tool_call_id": r.get("id") or "",
                "content": json.dumps(r["result"], ensure_ascii=False, default=str),
            }
            for r in results
        ]

    def request_body(self, system: str, messages: List[Any], tools: List[Dict[str, Any]]) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}] + list(messages),
            "max_completion_tokens": self.max_output_tokens,
            "reasoning_effort": "none",
        }
        if tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {"name": t["name"], "description": t["description"], "parameters": t["parameters"]},
                }
                for t in tools
            ]
        return body

    def parse(self, payload: Dict[str, Any]) -> ProviderResult:
        choices = payload.get("choices") or []
        message = (choices[0].get("message") if choices else None) or {}
        if message.get("refusal") and not message.get("content") and not message.get("tool_calls"):
            raise AIProviderError("Le modèle n'a pas pu répondre à cette demande.")
        calls = []
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            try:
                args = json.loads(function.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            calls.append(
                ToolCall(
                    name=function.get("name", ""), args=args if isinstance(args, dict) else {}, id=call.get("id", "")
                )
            )
        usage = payload.get("usage") or {}
        return ProviderResult(
            text=(message.get("content") or "").strip(),
            tool_calls=calls,
            input_tokens=int(usage.get("prompt_tokens") or 0),
            output_tokens=int(usage.get("completion_tokens") or 0),
            raw={k: v for k, v in message.items() if k in ("role", "content", "tool_calls")} if calls else None,
        )

    requires_key = True
    attempts = 2  # une relance après une panne de réseau (jamais pour un modèle local : voir LocalOpenAIProvider)

    def timeout_message(self) -> str:
        return "Le service d'IA n'a pas répondu à temps. Réessayez dans un instant."

    def endpoint(self) -> str:
        return self.URL

    def headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def generate(self, system: str, messages: List[Any], tools: List[Dict[str, Any]]) -> ProviderResult:
        if self.requires_key and not self.api_key:
            raise AIConfigurationError("Aucune clé API OpenAI n'est configurée.")
        data = json.dumps(self.request_body(system, messages, tools), ensure_ascii=False).encode("utf-8")
        last: Optional[Exception] = None
        for attempt in range(self.attempts):
            request = urllib.request.Request(self.endpoint(), data=data, headers=self.headers(), method="POST")
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    return self.parse(json.loads(response.read().decode("utf-8")))
            except urllib.error.HTTPError as exc:
                last = GeminiProvider._http_error(exc)
                if not (isinstance(last, AIProviderError) and last.retryable) or attempt:
                    raise last from exc
                time.sleep(1.0)
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                last = AIProviderError(self.timeout_message(), retryable=self.attempts > 1)
                if attempt + 1 >= self.attempts:
                    raise last from exc
                time.sleep(1.0)
        raise last or AIProviderError("Le service d'IA est indisponible.")


class LocalOpenAIProvider(OpenAIProvider):
    """Modèle qui tourne CHEZ NOUS (ex. Gemma 4 par Docker Model Runner, moteur llama.cpp) : API « Chat Completions »
    compatible OpenAI, sans clé, adresse donnée par la clé de site `cortex_ai_local_base_url`
    (p. ex. `http://127.0.0.1:12434/engines/v1`). Aucune donnée ne quitte le serveur.

    Pas de `reasoning_effort` (propre à OpenAI). Les marques de réflexion de Gemma 4 (`<|channel>thought…<channel|>`) sont
    retirées de la réponse : la personne ne voit jamais la réflexion brute du modèle."""

    name = "Modèle local"
    requires_key = False
    attempts = 1  # un modèle lent n'est pas « en panne » : relancer doublerait l'attente sans rien changer

    def __init__(self, model: str, api_key: str = "", timeout: int = 600, **kwargs):
        super().__init__(model, api_key, timeout=timeout, **kwargs)
        # Le délai de l'IA locale (minutes) est plafonné sous celui du serveur web : sinon la personne recevrait une erreur 502.
        ceiling = 900
        try:
            import frappe

            ceiling = int(frappe.conf.get("http_timeout") or 120) - 10
        except Exception:
            pass
        self.timeout = max(10, min(int(timeout or 600), ceiling))

    def timeout_message(self) -> str:
        return (
            f"Le modèle local n'a pas répondu en {self.timeout} secondes. Il tourne sur votre serveur : sans carte graphique, "
            "une réponse peut prendre plusieurs minutes. Choisissez un autre modèle, ou demandez à un administrateur "
            "d'ajouter une carte graphique ou d'augmenter « http_timeout »."
        )

    RESTART_WINDOW = 60  # secondes : une erreur serveur plus rapide que cela = le moteur a planté, pas un modèle lent

    def generate(self, system: str, messages: List[Any], tools: List[Dict[str, Any]]) -> ProviderResult:
        """Un seul nouvel essai, et seulement si le moteur local a planté tout de suite (erreur 5xx rapide) : le runner
        redémarre seul, relancer coûte alors quelques secondes. Un délai dépassé n'est jamais relancé (cela doublerait l'attente)."""
        started = time.monotonic()
        try:
            return super().generate(system, messages, tools)
        except AIProviderError as exc:
            if not (exc.retryable and (exc.status or 0) >= 500 and time.monotonic() - started < self.RESTART_WINDOW):
                raise
        time.sleep(3.0)
        return super().generate(system, messages, tools)

    THOUGHT_RE = re.compile(r"<\|channel>thought.*?<channel\|>", re.DOTALL)

    @classmethod
    def base_url(cls) -> str:
        try:
            import frappe

            base = str(frappe.conf.get("cortex_ai_local_base_url") or "").strip().rstrip("/")
        except Exception:
            return ""
        # Réglée par l'administrateur du serveur (clé de site), jamais par un navigateur : http ou https seulement.
        return base if base.startswith(("http://", "https://")) else ""

    def endpoint(self) -> str:
        base = self.base_url()
        if not base:
            raise AIConfigurationError(
                "Le modèle local n'est pas configuré : un administrateur doit régler `cortex_ai_local_base_url` du site."
            )
        return f"{base}/chat/completions"

    def request_body(self, system: str, messages: List[Any], tools: List[Dict[str, Any]]) -> Dict[str, Any]:
        body = super().request_body(system, messages, tools)
        body.pop("reasoning_effort", None)
        # Gemma 4 « réfléchit » avant de répondre : sur un processeur (2-3 jetons/s) cela dévore le budget de réponse et peut
        # laisser `content` vide. La réflexion est désactivée (mesuré avec le vrai modèle : appel d'outil correct en 16 jetons).
        body["chat_template_kwargs"] = {"enable_thinking": False}
        body["max_tokens"] = body.pop("max_completion_tokens", self.max_output_tokens)
        body["temperature"] = self.temperature
        return body

    def parse(self, payload: Dict[str, Any]) -> ProviderResult:
        result = super().parse(payload)
        result.text = self.THOUGHT_RE.sub("", result.text or "").replace("<channel|>", "").strip()
        return result


class ScriptedProvider(LLMProvider):
    """Fournisseur de test : rejoue des réponses prévues, sans réseau. Sert aux tests et au mode développement."""

    name = "Simulation"

    def __init__(self, script: List[ProviderResult], **kwargs):
        super().__init__(model=kwargs.pop("model", "scripted"), api_key="-", **kwargs)
        self.script = list(script)
        self.calls: List[Dict[str, Any]] = []

    def user_message(self, text):
        return {"role": "user", "text": text}

    def history_message(self, role, text):
        return {"role": role, "text": text}

    def assistant_message(self, result):
        return {"role": "assistant", "text": result.text, "calls": [(c.name, c.args) for c in result.tool_calls]}

    def tool_results_message(self, results):
        return {"role": "tool", "results": results}

    def generate(self, system, messages, tools):
        self.calls.append({"system": system, "messages": list(messages), "tools": [t["name"] for t in tools]})
        if not self.script:
            raise AIProviderError("Plus de réponse prévue.")
        return self.script.pop(0)


def provider_for(model: str, api_key: str, **options) -> LLMProvider:
    """Choisit le fournisseur d'après l'identifiant du modèle."""
    lowered = (model or "").strip().lower()
    if lowered.startswith(("gemini", "gemma")):  # Gemma 4 se sert par la même API (generateContent) et la même clé
        return GeminiProvider(model.strip(), api_key, **options)
    if lowered.startswith("claude"):
        return AnthropicProvider(model.strip(), api_key, **options)
    if lowered.startswith("gpt-"):
        return OpenAIProvider(model.strip(), api_key, **options)
    if lowered.startswith("ai/"):  # modèle local servi par Docker Model Runner (ai/gemma4…)
        return LocalOpenAIProvider(model.strip(), api_key, **options)
    raise AIConfigurationError(
        f"Modèle d'IA non pris en charge : « {model} ». Utilisez un identifiant « gemini-… », « gemma-… », « claude-… », « gpt-… » ou « ai/… » (modèle local)."
    )
