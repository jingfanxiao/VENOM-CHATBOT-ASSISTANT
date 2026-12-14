"""French wording of CRM results, by template: every number comes from the API response.

No LLM writes these replies. A model asked to "summarize 2 sales" can write 3; a template
cannot. The cost is a plainer style, which suits figures a seller will act on.
"""

import datetime as dt
from typing import Any

from app.policy import fixed_reply
from app.tools.dates import Period, fr

STATUT_LABEL = {"validee": ("validée", "validées"), "annulee": ("annulée", "annulées"),
                "en_attente": ("en attente", "en attente")}
MAX_LINES = 20


def plural(n: int, singular: str, plural_form: str) -> str:
    return f"{n} {singular if n == 1 else plural_form}"


def _sale_line(sale: dict[str, Any], with_seller: bool) -> str:
    product = " + ".join([sale["energie"], *sale.get("options", [])])
    signed = fr(dt.date.fromisoformat(sale["signedAt"]))
    who = f"{sale['vendeur']} · " if with_seller else ""
    reason = f" ({sale['motif_annulation']})" if sale.get("motif_annulation") else ""
    return f"- {who}{product}, signée le {signed}{reason}"


def format_sales(result: dict[str, Any], period: Period, team: bool, statut: str | None) -> str:
    total = result["resume"]["total"]
    if total == 0:
        return fixed_reply("no_sales_team" if team else "no_sales", du=fr(period.du), au=fr(period.au))

    noun = plural(total, "vente", "ventes")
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
    return "\n".join(lines)
