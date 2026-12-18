"""Delivering a back-office reply to the seller (P8).

    BO replies in the workbench ─► ticket RESOLVED + outbox "deliver_reply" (one transaction)
    outbox worker ─► 1. write the reply into the conversation (idempotent)
                     2. seller online (chat open) ─► pushed on their /events stream
                        seller offline, or the push fails ─► e-mail to the seller
                     3. "delivered" event on the ticket (channel), visible in the workbench

The reply is always written into the conversation first: whatever the channel, the seller
finds it when they open the chat, and the agent sees it for the follow-up questions.
Delivery is at-least-once (outbox): a retry writes nothing twice and may push or e-mail again.
"""

import logging
from typing import Any

from app.escalation.notifier import Notifier
from app.escalation.presence import SellerChannels
from app.escalation.store import TicketStore

logger = logging.getLogger(__name__)
BO_AUTHOR = "back-office"


def bo_message_text(ref: str, reply: str) -> str:
    # no "(ticket VN-...)": that form marks the ticket announcement (summary.context_window)
    return f"Réponse du back-office — ticket {ref} :\n{reply}"


def reply_text(ticket: dict[str, Any], reply_no: int) -> str:
    """The n-th reply of the ticket, from its events (the column holds only the latest)."""
    replies = [e["data"].get("text", "") for e in ticket.get("events") or [] if e["kind"] == "replied"]
    if len(replies) >= reply_no:
        return replies[reply_no - 1]
    return ticket.get("human_reply") or ""


class ReplyDelivery:
    def __init__(self, graph: Any, channels: SellerChannels, notifier: Notifier, store: TicketStore) -> None:
        self.graph, self.channels, self.notifier, self.store = graph, channels, notifier, store

    def write_back(self, ticket: dict[str, Any], reply_no: int, reply: str) -> bool:
        """Append the reply to the conversation once; False if it was already there."""
        config = {"configurable": {"thread_id": ticket["conversation_id"]}}
        key = f"{ticket['ref']}#{reply_no}"
        snapshot = self.graph.get_state(config)
        messages = (snapshot.values or {}).get("messages") or []
        if any(m.get("ticket_reply") == key for m in messages):
            return False
        message = {"role": "assistant", "content": bo_message_text(ticket["ref"], reply),
                   "author": BO_AUTHOR, "ticket": ticket["ref"], "ticket_reply": key}
        self.graph.update_state(config, {"messages": [message]}, as_node="output_guard")
        if snapshot.interrupts:
            # The conversation was paused on a hand-over offer the seller has not answered: an
            # update clears the pending interrupt, so run the offer node again. It only calls
            # interrupt() with the offer saved in the state, so the offer (and its id) is unchanged.
            self.graph.invoke(None, config)
        return True

    def deliver(self, payload: dict[str, Any]) -> str:
        ref, reply_no = payload["ref"], int(payload.get("reply_no", 1))
        ticket = self.store.get(ref)
        if ticket is None:
            raise LookupError(f"ticket {ref} not found")
        reply = reply_text(ticket, reply_no)
        self.write_back(ticket, reply_no, reply)
        event = {"ref": ref, "conversation_id": ticket["conversation_id"], "reply_no": reply_no,
                 "text": bo_message_text(ref, reply), "author": BO_AUTHOR}
        if self.channels.publish(ticket["user_login"], "ticket_reply", event):
            channel = "chat"
        else:
            if not ticket.get("seller_email"):
                raise LookupError(f"seller of {ref} is offline and has no e-mail address")
            self.notifier.notify_seller(ticket, reply)
            channel = "email"
        self.store.add_event(ref, "delivered", "system", {"channel": channel, "reply_no": reply_no})
        logger.info("reply %s#%s delivered by %s", ref, reply_no, channel)
        return channel
