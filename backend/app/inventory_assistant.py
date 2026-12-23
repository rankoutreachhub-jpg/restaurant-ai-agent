"""
AI inventory assistant for restaurant staff (Receptionist Task 14).

Staff who can view inventory ask questions ("what's running low?", "what
came in this week?", "what did orders use yesterday?"). Gemini answers
ONLY from read-only tools that query this restaurant's own database rows;
it has no tool that changes anything and none that places purchases.

Changes: staff who may record stock (inventory.stock) also get
propose_stock_movement. It validates the proposal (item of THIS
restaurant, compatible unit, positive quantity, reason) and returns it to
the dashboard WITHOUT applying it. Nothing changes until the member of
staff presses Confirm, which sends the proposal to the normal, audited
stock movement endpoint (same permission, CSRF and validation as the
form). The assistant is told to say exactly that.
"""

import logging
from datetime import datetime, timedelta, timezone

from google.genai import types
from sqlalchemy import func

from . import inventory, llm, models

logger = logging.getLogger(__name__)

MAX_ROUNDS = 4
MAX_ROWS = 50
PROPOSABLE = (inventory.RECEIVED, inventory.WASTAGE, inventory.ADJUSTMENT)

_SCHEMA = types.Schema
_READ_TOOLS = [
    types.FunctionDeclaration(
        name="inventory_overview",
        description="Counts of inventory items plus every item that is low (at or below its minimum level) or "
                    "out of stock (zero or less), with recorded quantity, minimum level and recorded supplier.",
        parameters=_SCHEMA(type="OBJECT", properties={})),
    types.FunctionDeclaration(
        name="find_inventory_item",
        description="Look up inventory items by (part of) name: quantity, unit, levels, recorded cost and "
                    "supplier, and the latest stock movements.",
        parameters=_SCHEMA(type="OBJECT", properties={"name": _SCHEMA(type="STRING")}, required=["name"])),
    types.FunctionDeclaration(
        name="recent_stock_movements",
        description="Stock movements in the last N days (default 7, max 90), newest first, optionally only one "
                    "type: received, wastage, adjustment, correction, usage, reversal.",
        parameters=_SCHEMA(type="OBJECT", properties={
            "days": _SCHEMA(type="INTEGER"), "movement_type": _SCHEMA(type="STRING")})),
    types.FunctionDeclaration(
        name="order_ingredient_usage",
        description="Ingredients used by accepted kitchen orders in the last N days (default 7, max 90), net of "
                    "orders cancelled before cooking, plus how many order lines had no recipe (usage unknown).",
        parameters=_SCHEMA(type="OBJECT", properties={"days": _SCHEMA(type="INTEGER")})),
]
_PROPOSE_TOOL = types.FunctionDeclaration(
    name="propose_stock_movement",
    description="PROPOSE (never apply) a stock movement for staff to confirm on screen: received, wastage or "
                "adjustment (negative quantity removes stock). Needs item name, quantity, unit and a reason.",
    parameters=_SCHEMA(type="OBJECT", properties={
        "item_name": _SCHEMA(type="STRING"), "movement_type": _SCHEMA(type="STRING"),
        "quantity": _SCHEMA(type="STRING"), "unit": _SCHEMA(type="STRING"), "reason": _SCHEMA(type="STRING"),
        "purchase_reference": _SCHEMA(type="STRING")},
        required=["item_name", "movement_type", "quantity", "reason"]))

SYSTEM_PROMPT = """You are the inventory assistant for the staff of {restaurant_name}, a UK restaurant.
Answer staff questions about THIS restaurant's stock using ONLY the results of your tools.
Rules:
1. Never invent or estimate quantities, suppliers, prices, costs or dates. If a tool result
   doesn't contain it, say it isn't recorded.
2. Quantities are the RECORDED stock in the system, not a physical count; say "recorded".
3. You cannot buy or order anything: Jantar AI does not place purchase orders. Never say an
   order, purchase or delivery has been placed or arranged. You may say what needs replenishing.
4. You cannot change inventory yourself. {change_rule}
5. Only this restaurant's data exists for you; never discuss any other business.
6. Be brief and practical; use short lists with units."""
_CAN_PROPOSE = ("If staff ask you to record a delivery, wastage or adjustment, call\n"
                "   propose_stock_movement; then tell them it is NOT recorded until they press Confirm on the\n"
                "   proposal shown below your reply. Never say it has been recorded.")
_CANNOT_PROPOSE = "Your role can only read inventory; staff with stock permission record changes."


def _days(args, default=7) -> int:
    try:
        return max(1, min(int(args.get("days") or default), 90))
    except (TypeError, ValueError):
        return default


def _item_row(item: models.InventoryItem) -> dict:
    unit = inventory.UNIT_LABELS[item.unit]
    row = {"name": item.name, "category": item.category,
           "recorded_quantity": f"{inventory.fmt(item.quantity_micro)} {unit}",
           "minimum_level": f"{inventory.fmt(item.min_threshold_micro)} {unit}",
           "status": {None: "ok", "low": "low", "out": "out of stock"}[
               inventory.level_for(item.quantity_micro, item.min_threshold_micro)]}
    if item.max_threshold_micro is not None:
        row["maximum_level"] = f"{inventory.fmt(item.max_threshold_micro)} {unit}"
    row["supplier"] = item.supplier_name or "not recorded"
    row["cost_per_unit"] = f"£{item.cost_per_unit:.4g} per {inventory.UNIT_LABELS[item.unit].rstrip('s')}" \
        if item.cost_per_unit is not None else "not recorded"
    return row


def _movement_row(m: models.StockMovement, item: models.InventoryItem) -> dict:
    delta = m.quantity_delta_micro
    return {"when_utc": m.created_at.strftime("%Y-%m-%d %H:%M"), "item": item.name,
            "type": inventory.MOVEMENT_LABELS[m.movement_type],
            "change": f"{'+' if delta >= 0 else '-'}{inventory.fmt(abs(delta))} {inventory.UNIT_LABELS[item.unit]}",
            **({"order": f"#{m.order_id}"} if m.order_id else {}),
            **({"reason": m.reason} if m.reason else {})}


def make_tools(db, restaurant_id: int, can_propose: bool, proposals: list):
    def active_items():
        return (db.query(models.InventoryItem)
                .filter_by(restaurant_id=restaurant_id, is_active=True).order_by(models.InventoryItem.name).all())

    def overview(args):
        items = active_items()
        low = [i for i in items if inventory.level_for(i.quantity_micro, i.min_threshold_micro) == "low"]
        out = [i for i in items if inventory.level_for(i.quantity_micro, i.min_threshold_micro) == "out"]
        return {"active_items": len(items), "low_count": len(low), "out_of_stock_count": len(out),
                "low": [_item_row(i) for i in low[:MAX_ROWS]], "out_of_stock": [_item_row(i) for i in out[:MAX_ROWS]]}

    def find(args):
        needle = " ".join(str(args.get("name") or "").split()).lower()
        if not needle:
            return {"status": "not_found", "reason": "No name given."}
        items = [i for i in active_items() if needle in i.name.lower()][:10]
        if not items:
            return {"status": "not_found", "reason": f"No active inventory item matches '{needle}'."}
        result = []
        for item in items:
            row = _item_row(item)
            recent = (db.query(models.StockMovement).filter_by(inventory_item_id=item.id)
                      .order_by(models.StockMovement.id.desc()).limit(5).all())
            row["latest_movements"] = [_movement_row(m, item) for m in recent]
            result.append(row)
        return {"status": "found", "items": result}

    def movements(args):
        since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=_days(args))
        query = (db.query(models.StockMovement, models.InventoryItem)
                 .join(models.InventoryItem, models.InventoryItem.id == models.StockMovement.inventory_item_id)
                 .filter(models.StockMovement.restaurant_id == restaurant_id,
                         models.StockMovement.created_at >= since))
        kind = str(args.get("movement_type") or "").strip().lower()
        if kind:
            if kind not in inventory.MOVEMENT_TYPES:
                return {"status": "rejected", "reason": "Unknown movement type."}
            query = query.filter(models.StockMovement.movement_type == kind)
        rows = query.order_by(models.StockMovement.id.desc()).limit(MAX_ROWS).all()
        return {"days": _days(args), "count": len(rows), "movements": [_movement_row(m, i) for m, i in rows]}

    def usage(args):
        since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=_days(args))
        rows = (db.query(models.InventoryItem, func.sum(models.StockMovement.quantity_delta_micro))
                .join(models.StockMovement, models.StockMovement.inventory_item_id == models.InventoryItem.id)
                .filter(models.StockMovement.restaurant_id == restaurant_id,
                        models.StockMovement.order_id.isnot(None),
                        models.StockMovement.movement_type.in_((inventory.USAGE, inventory.REVERSAL)),
                        models.StockMovement.created_at >= since)
                .group_by(models.InventoryItem.id).all())
        deductions = (db.query(models.OrderStockDeduction)
                      .filter(models.OrderStockDeduction.restaurant_id == restaurant_id,
                              models.OrderStockDeduction.created_at >= since).all())
        return {"days": _days(args), "orders_deducted": sum(1 for d in deductions if d.status == "deducted"),
                "orders_with_items_without_recipe": sum(1 for d in deductions if d.unmapped_items),
                "used": [{"item": item.name, "used": f"{inventory.fmt(-total)} {inventory.UNIT_LABELS[item.unit]}"}
                         for item, total in rows if total and total < 0],
                "note": "Only menu items with a recipe deduct stock; others are unknown, not zero."}

    def propose(args):
        if not can_propose:
            return {"status": "rejected", "reason": "This member of staff can't record stock changes."}
        kind = str(args.get("movement_type") or "").strip().lower()
        if kind not in PROPOSABLE:
            return {"status": "rejected", "reason": "Only received, wastage or adjustment can be proposed."}
        needle = " ".join(str(args.get("item_name") or "").split()).lower()
        matches = [i for i in active_items() if i.name.lower() == needle] or \
                  [i for i in active_items() if needle and needle in i.name.lower()]
        if len(matches) != 1:
            return {"status": "rejected",
                    "reason": "No single active inventory item matches that name." if not matches else
                              "Several items match: " + ", ".join(i.name for i in matches[:5]) + ". Ask which."}
        item = matches[0]
        reason = " ".join(str(args.get("reason") or "").split())[:500]
        try:
            unit = inventory.parse_unit(args.get("unit") or item.unit)
            inventory.to_micro(args.get("quantity"), unit, item.unit, allow_negative=kind == inventory.ADJUSTMENT)
            if kind in inventory.REASON_REQUIRED and not reason:
                raise inventory.InventoryError("A reason is needed.")
        except inventory.InventoryError as error:
            return {"status": "rejected", "reason": str(error)}
        proposal = {"inventory_item_id": item.id, "item_name": item.name, "movement_type": kind,
                    "quantity": str(args.get("quantity")).strip(), "unit": unit, "reason": reason or None,
                    "purchase_reference": " ".join(str(args.get("purchase_reference") or "").split())[:100] or None,
                    "expected_version": item.version}
        proposals.append(proposal)
        return {"status": "proposed_not_recorded", "proposal": {k: v for k, v in proposal.items()
                                                                if k not in ("inventory_item_id", "expected_version")},
                "what_to_tell_staff": "It is NOT recorded yet. They must press Confirm on the proposal."}

    handlers = {"inventory_overview": overview, "find_inventory_item": find, "recent_stock_movements": movements,
                "order_ingredient_usage": usage}
    declarations = list(_READ_TOOLS)
    if can_propose:
        handlers["propose_stock_movement"] = propose
        declarations.append(_PROPOSE_TOOL)
    return handlers, declarations


def ask(db, restaurant: models.Restaurant, question: str, can_propose: bool) -> dict:
    """Returns {"reply": str, "proposals": [...]}; raises on Gemini failure."""
    proposals: list = []
    handlers, declarations = make_tools(db, restaurant.id, can_propose, proposals)
    config = types.GenerateContentConfig(
        system_instruction=SYSTEM_PROMPT.format(restaurant_name=restaurant.name,
                                                change_rule=_CAN_PROPOSE if can_propose else _CANNOT_PROPOSE),
        max_output_tokens=700, tools=[types.Tool(function_declarations=declarations)])
    contents = [types.Content(role="user", parts=[types.Part(text=question)])]
    response = llm.client.models.generate_content(model=llm.MODEL_NAME, contents=contents, config=config)
    for _ in range(MAX_ROUNDS):
        calls = list(getattr(response, "function_calls", None) or [])
        if not calls:
            break
        contents.append(response.candidates[0].content)
        parts = []
        for call in calls:
            handler = handlers.get(call.name)
            result = handler(dict(call.args or {})) if handler else {"status": "rejected",
                                                                       "reason": "Unknown tool requested."}
            parts.append(types.Part.from_function_response(name=call.name, response=result))
        contents.append(types.Content(role="user", parts=parts))
        response = llm.client.models.generate_content(model=llm.MODEL_NAME, contents=contents, config=config)
    reply = (response.text or "").strip() if not getattr(response, "function_calls", None) else ""
    if not reply:
        reply = "Sorry, I couldn't work that out. Please try asking in a different way."
    return {"reply": reply, "proposals": proposals}
