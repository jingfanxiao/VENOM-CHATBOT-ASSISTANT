"""French wording of CRM results, by template: every number comes from the API response.

No LLM writes these replies. A model asked to "summarize 2 sales" can write 3; a template
cannot. The cost is a plainer style, which suits figures a seller will act on.
"""

import datetime as dt
from typing import Any

from app.policy import fixed_reply
from app.tools.dates import Period, fr

ENERGIE_LABEL = {"elec": "Elec", "gaz": "Gaz", "dual": "Dual"}  # values of the CRM field ``energie``
STATUT_LABEL = {"validee": ("validée", "validées"), "annulee": ("annulée", "annulées"),
                "en_attente": ("en attente", "en attente")}
MAX_LINES = 20


def plural(n: int, singular: str, plural_form: str) -> str:
    return f"{n} {singular if n == 1 else plural_form}"


def filter_energie(result: dict[str, Any], energie: str) -> dict[str, Any]:
    """Keep the sales of one energy and recompute every count from the kept sales.

    The company API has no energy parameter, so the filter runs here, on the sale list.
    Only valid when the list is complete (``tronque`` false): the caller checks it.
    """
    label = ENERGIE_LABEL[energie]
    kept = [s for s in result["ventes"] if s["energie"] == label]
    by_seller: dict[str, dict[str, int]] = {}
    for sale in kept:
        counts = by_seller.setdefault(sale["vendeur"], {key: 0 for key in STATUT_LABEL})
        counts[sale["statut"]] = counts.get(sale["statut"], 0) + 1
    return {
        **result,
        "ventes": kept,
        "resume": {"total": len(kept), "par_statut": {key: sum(1 for s in kept if s["statut"] == key)
                                                      for key in STATUT_LABEL}},
        "par_vendeur": [{"vendeur": name, "total": sum(c.values()), "par_statut": c}
                        for name, c in sorted(by_seller.items())],
        "dual_exclues": sum(1 for s in result["ventes"] if s["energie"] == "Dual") if energie != "dual" else 0,
    }


def _sale_line(sale: dict[str, Any], with_seller: bool) -> str:
    product = " + ".join([sale["energie"], *sale.get("options", [])])
    signed = fr(dt.date.fromisoformat(sale["signedAt"]))
    who = f"{sale['vendeur']} · " if with_seller else ""
    reason = f" ({sale['motif_annulation']})" if sale.get("motif_annulation") else ""
    return f"- {who}{product}, signée le {signed}{reason}"


def format_sales(result: dict[str, Any], period: Period, team: bool, statut: str | None,
                 energie: str | None = None, non_gere: str | None = None) -> str:
    # a filter the assistant cannot apply is said first, never silently dropped
    prefix = (f"Je ne peux pas filtrer par « {non_gere} » : ce filtre n'est pas appliqué ci-dessous.\n\n"
              if non_gere else "")
    dual_note = ""
    if result.get("dual_exclues"):
        n = result["dual_exclues"]
        dual_note = (f"\n\nNon comptée{'s' if n > 1 else ''} ici : {plural(n, 'vente Dual', 'ventes Dual')} "
                     "(électricité + gaz).")
    total = result["resume"]["total"]
    if total == 0:
        if energie:
            subject = "votre équipe" if team else "vous"
            return (f"{prefix}Aucune vente {ENERGIE_LABEL[energie]} n'est enregistrée pour {subject} "
                    f"du {fr(period.du)} au {fr(period.au)}.{dual_note}")
        return prefix + fixed_reply("no_sales_team" if team else "no_sales", du=fr(period.du), au=fr(period.au))

    noun = plural(total, "vente", "ventes")
    if energie:
        noun += " " + ENERGIE_LABEL[energie]
    if statut:
        noun += " " + STATUT_LABEL[statut][0 if total == 1 else 1]
    subject = "Votre équipe a" if team else "Vous avez"
    lines = [f"{subject} {noun} {period.label} :"]

    if not statut:
        for key, (one, many) in STATUT_LABEL.items():
            n = result["resume"]["par_statut"].get(key, 0)
            if n:
                lines.append(f"- {n} {one if n == 1 else many}")
    if team and len(result["par_vendeur"]) > 1:
        lines.append("")
        lines.append("Par vendeur :")
        lines += [f"- {v['vendeur']} : {v['total']}" for v in result["par_vendeur"]]

    sales = result["ventes"]
    lines.append("")
    lines.append("Détail :")
    lines += [_sale_line(s, with_seller=team) for s in sales[:MAX_LINES]]
    hidden = total - min(len(sales), MAX_LINES)
    if hidden > 0:
        lines.append(f"- … et {plural(hidden, 'autre vente', 'autres ventes')}.")
    return prefix + "\n".join(lines) + dual_note
