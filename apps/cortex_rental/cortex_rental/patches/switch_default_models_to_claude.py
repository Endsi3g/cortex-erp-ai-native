"""Passage de Gemini/Gemma à Claude (décision de Kael, 2026-12-07) pour les sites existants.

Les nouveaux sites reçoivent les nouveaux défauts du DocType. Ici, un site qui a déjà enregistré ses réglages :
- le modèle de Cortex Rapide et le modèle économique ne changent QUE s'ils valent encore l'ancien défaut Gemini avec ses prix
  d'origine (une personne qui a choisi autre chose, ou changé un prix, n'est jamais touchée) : ils passent à Claude Haiku 5.5
  avec ses prix publiés;
- Cortex Gemma et Cortex Local, s'ils sont allumés, sont éteints une seule fois (la personne peut les rallumer après).
"""

try:
    import frappe
except ImportError:  # essais hors banc : la fonction pure `migration` reste testable
    frappe = None

DOCTYPE = "Cortex AI Settings"
HAIKU = {"model": "claude-haiku-5-5", "input": 0.10, "output": 0.50}
# (champ du modèle, champ du prix d'entrée, champ du prix de sortie, ancien modèle, ancien prix d'entrée, ancien prix de sortie)
OLD = (
    ("model", "price_input_per_mtok", "price_output_per_mtok", "gemini-3.8-flash", 0.75, 3.75),
    (
        "economy_model",
        "economy_price_input_per_mtok",
        "economy_price_output_per_mtok",
        "gemini-3.1-flash-lite",
        0.25,
        1.50,
    ),
)
SWITCH_OFF = ("tier_gemma_enabled", "tier_local_enabled")


def migration(stored: dict) -> dict:
    """Pur : les valeurs à écrire, d'après les réglages ENREGISTRÉS (champ → valeur). Rien n'est écrit pour un champ absent."""
    out: dict = {}
    for model_f, in_f, out_f, old_model, old_in, old_out in OLD:
        try:
            same = (
                str(stored.get(model_f) or "").strip() == old_model
                and abs(float(stored.get(in_f)) - old_in) < 1e-9
                and abs(float(stored.get(out_f)) - old_out) < 1e-9
            )
        except (TypeError, ValueError):
            same = False
        if same:
            out[model_f], out[in_f], out[out_f] = HAIKU["model"], HAIKU["input"], HAIKU["output"]
    for field in SWITCH_OFF:
        if str(stored.get(field)) in ("1", "True"):
            out[field] = 0
    return out


def execute():
    if not frappe.db.exists("DocType", DOCTYPE):
        return
    frappe.reload_doc("cortex_rental", "doctype", "cortex_ai_settings")
    stored = frappe.db.get_singles_dict(DOCTYPE) or {}
    for field, value in migration(stored).items():
        frappe.db.set_single_value(DOCTYPE, field, value)
