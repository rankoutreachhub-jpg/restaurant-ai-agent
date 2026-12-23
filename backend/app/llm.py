"""
LLM integration layer.

This is where we call the Gemini API via the Google GenAI SDK
(google-genai). All the "never invent facts" behaviour comes from the
SYSTEM_PROMPT_TEMPLATE below — this is prompt engineering, not code
logic, because that's genuinely the right tool for the job: we want
natural, flexible conversation, but boxed in by strict rules about what
it's allowed to claim as fact.

Stage 2c adds AI-assisted booking via Gemini function calling. This
file only knows how to talk to Gemini and orchestrate the tool-call
round trip — it has no idea what a "booking" actually is. The caller
(routers/chat.py) supplies book_tool_handler, a callback that has the DB
session and restaurant in scope and calls the real app/booking.py
create_booking() — the same function admin booking management uses.
That separation is deliberate: this file can never itself decide a
booking succeeded, guess at availability, or duplicate any of
booking.py's overlap/capacity logic. It only ever relays whatever
structured result book_tool_handler returns, and requires that the
model call the tool at most once per turn.
"""

from typing import Callable, Optional

from google import genai
from google.genai import types

from . import config
from .booking_management import CANCEL_TOOL, CHANGE_TOOL, LOOKUP_TOOL
from .orders import ORDER_STATUS_TOOL, PLACE_ORDER_TOOL
from .support import CHECK_TOOL as CHECK_SUPPORT_TOOL
from .staff_handoff import HANDOFF_REASONS, HANDOFF_TOOL_NAME

# Receptionist Task 18: every Gemini request has a bounded timeout (the SDK's
# default is none, so one hung call could hold a worker thread forever). A
# timeout raises like any other Gemini failure, which every caller already
# handles without claiming success (see app/turn_recovery.py).
client = genai.Client(api_key=config.GEMINI_API_KEY,
                      http_options=types.HttpOptions(timeout=config.GEMINI_TIMEOUT_SECONDS * 1000))

MODEL_NAME = config.GEMINI_MODEL_NAME

BOOKING_TOOL_NAME = "create_booking"

# Declared once at import time — passed to every call that allows
# booking (i.e. whenever the caller supplies a book_tool_handler).
_BOOKING_TOOL = types.Tool(
    function_declarations=[
        types.FunctionDeclaration(
            name=BOOKING_TOOL_NAME,
            description=(
                "Creates a table booking. Only call this once you have collected "
                "every required field directly from the customer, in their own "
                "words — never guess, assume, or fill in a value they haven't "
                "given you. The backend independently re-checks opening hours "
                "and seating capacity, so this call can still be rejected even "
                "if you believe the slot is free."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "customer_name": types.Schema(
                        type=types.Type.STRING,
                        description="The customer's full name, exactly as they gave it.",
                    ),
                    "phone": types.Schema(
                        type=types.Type.STRING,
                        description="The customer's phone number, exactly as they gave it.",
                    ),
                    "email": types.Schema(
                        type=types.Type.STRING,
                        description="The customer's email address, exactly as they gave it.",
                    ),
                    "booking_date": types.Schema(
                        type=types.Type.STRING,
                        description="The requested date, as YYYY-MM-DD.",
                    ),
                    "booking_time": types.Schema(
                        type=types.Type.STRING,
                        description="The requested time, 24-hour HH:MM.",
                    ),
                    "party_size": types.Schema(
                        type=types.Type.INTEGER,
                        description="Number of people in the party.",
                    ),
                    "notes": types.Schema(
                        type=types.Type.STRING,
                        description="Any special request the customer mentioned. Omit if none.",
                    ),
                },
                required=[
                    "customer_name",
                    "phone",
                    "email",
                    "booking_date",
                    "booking_time",
                    "party_size",
                ],
            ),
        )
    ]
)

# Receptionist Task 4: a second, independent tool, declared only when the
# caller supplies a handoff_tool_handler (web chat and website widget).
# Without one (WhatsApp), the tools AND the prompt are exactly as before.
_HANDOFF_TOOL = types.Tool(
    function_declarations=[
        types.FunctionDeclaration(
            name=HANDOFF_TOOL_NAME,
            description=(
                "Passes this conversation to the restaurant's human staff. Use it for a "
                "complaint, an allergy, health or safety concern, a question the restaurant "
                "data does not answer that the customer wants followed up, or when the "
                "customer asks for a person. Call it at most once per turn. The result says "
                "whether staff were notified; report only that."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "reason": types.Schema(
                        type=types.Type.STRING,
                        enum=list(HANDOFF_REASONS),
                        description="The category that best fits.",
                    ),
                    "summary": types.Schema(
                        type=types.Type.STRING,
                        description=(
                            "One or two factual sentences for staff on what the customer needs. "
                            "Never include payment card numbers or passwords."
                        ),
                    ),
                    # Receptionist Task 13: optional contact details for the support case.
                    "customer_name": types.Schema(type=types.Type.STRING,
                                                  description="The customer's name, if they gave it."),
                    "phone": types.Schema(type=types.Type.STRING,
                                          description="A phone number to reach them, if they gave one."),
                    "email": types.Schema(type=types.Type.STRING,
                                          description="An email address for replies, if they gave one."),
                },
                required=["reason", "summary"],
            ),
        )
    ]
)

# Receptionist Task 11: customer self-service for EXISTING bookings, offered
# only where online booking is on (alongside create_booking). Ownership and
# the two-step confirmation are enforced by app/booking_management.py.
def _identity_properties():
    return {
        "booking_reference": types.Schema(type=types.Type.STRING,
                                          description="The booking reference the customer gives, e.g. #123."),
        "email": types.Schema(type=types.Type.STRING,
                              description="The email address the booking was made with, as the customer gives it."),
        "phone": types.Schema(type=types.Type.STRING,
                              description="The phone number the booking was made with, as the customer gives it."),
    }


_IDENTITY = ["booking_reference", "email", "phone"]
_CONFIRMATION = types.Schema(
    type=types.Type.STRING,
    description="Only on the second call, after the customer clearly said yes: the confirmation_code "
                "returned by the first call. Omit it on the first call.",
)
_MANAGE_TOOL = types.Tool(function_declarations=[
    types.FunctionDeclaration(
        name=LOOKUP_TOOL,
        description="Looks up one of the customer's existing bookings so you can tell them its details.",
        parameters=types.Schema(type=types.Type.OBJECT, properties=_identity_properties(), required=_IDENTITY),
    ),
    types.FunctionDeclaration(
        name=CHANGE_TOOL,
        description="Changes the date, time and/or party size of an existing booking. First call without "
                    "confirmation_code (checks availability, returns a code); call again with the code only "
                    "after the customer confirms.",
        parameters=types.Schema(type=types.Type.OBJECT, properties={
            **_identity_properties(),
            "new_date": types.Schema(type=types.Type.STRING, description="New date YYYY-MM-DD, if changing."),
            "new_time": types.Schema(type=types.Type.STRING, description="New time HH:MM (24-hour), if changing."),
            "new_party_size": types.Schema(type=types.Type.INTEGER, description="New number of people, if changing."),
            "confirmation_code": _CONFIRMATION,
        }, required=_IDENTITY),
    ),
    types.FunctionDeclaration(
        name=CANCEL_TOOL,
        description="Cancels an existing booking. First call without confirmation_code; call again with the "
                    "code only after the customer confirms.",
        parameters=types.Schema(type=types.Type.OBJECT, properties={
            **_identity_properties(), "confirmation_code": _CONFIRMATION,
        }, required=_IDENTITY),
    ),
])

_MANAGE_RULE = """   Existing bookings: you can look up, change (date, time or party size) or cancel a
   customer's booking with lookup_booking, change_booking and cancel_booking. Ask for the
   booking reference (the number after # in their confirmation) and the email address AND
   phone number used for the booking — never guess them. If a tool says the details don't
   match, say you couldn't find a booking with those details; never say which detail was
   wrong and never reveal anything about any other booking. To change or cancel: call the
   tool WITHOUT confirmation_code first; read the exact change back and ask the customer to
   reply "yes". Only after they clearly confirm in their next message, call it again with
   that confirmation_code. Never say a booking was changed or cancelled unless the result
   status is "changed", "cancelled" or "already_done"; if it is rejected, explain the reason.
"""

# Receptionist Task 12: collection food orders, offered only where the
# restaurant has switched online ordering on. Validation, duplicates and
# statuses are enforced by app/orders.py; staff move orders on.
_ORDER_TOOL = types.Tool(function_declarations=[
    types.FunctionDeclaration(
        name=PLACE_ORDER_TOOL,
        description="Places a collection food order. Only call it after reading the whole order back to the "
                    "customer and getting their clear yes. Items must be exactly as named on the MENU.",
        parameters=types.Schema(type=types.Type.OBJECT, properties={
            "customer_name": types.Schema(type=types.Type.STRING, description="The customer's name."),
            "phone": types.Schema(type=types.Type.STRING, description="The customer's phone number."),
            "email": types.Schema(type=types.Type.STRING,
                                  description="Optional email for order updates. Omit if not given."),
            "items": types.Schema(type=types.Type.ARRAY, items=types.Schema(
                type=types.Type.OBJECT, properties={
                    "item": types.Schema(type=types.Type.STRING, description="The menu item's exact name."),
                    "category": types.Schema(type=types.Type.STRING,
                                             description="The menu category, only if two items share a name."),
                    "quantity": types.Schema(type=types.Type.INTEGER, description="How many."),
                    "instructions": types.Schema(type=types.Type.STRING,
                                                 description="Special instructions for this item, if any."),
                }, required=["item", "quantity"])),
            "notes": types.Schema(type=types.Type.STRING, description="Any note for the whole order, if any."),
        }, required=["customer_name", "phone", "items"]),
    ),
    types.FunctionDeclaration(
        name=ORDER_STATUS_TOOL,
        description="Looks up the current status of the customer's food order.",
        parameters=types.Schema(type=types.Type.OBJECT, properties={
            "order_reference": types.Schema(type=types.Type.STRING, description="The order reference, e.g. #42."),
            "phone": types.Schema(type=types.Type.STRING, description="The phone number on the order."),
        }, required=["order_reference", "phone"]),
    ),
])

_ORDER_RULE = """   Food orders (collection only — no delivery): you can take an order with place_order.
   Only items on the MENU, with quantities and any special instructions; ask for the
   customer's name and phone number (email is optional, for updates). Before calling
   place_order, read the whole order back and ask them to confirm; call it only after a
   clear yes, and only once. Prices come from the menu and nothing is paid online — the
   customer pays the restaurant when collecting; never say an order is paid. After it is
   placed, give the order reference and say it has been received and the kitchen will
   confirm it. Never say an order is accepted, being prepared or ready unless
   check_order_status says so, and never promise a time. Items marked SOLD OUT or MAY BE
   UNAVAILABLE on the MENU can't be ordered — say so and never offer them.
"""

# Receptionist Task 13: customers check their support case (status and staff
# replies only — never internal notes). Offered with the handoff tool.
_SUPPORT_TOOL = types.Tool(function_declarations=[
    types.FunctionDeclaration(
        name=CHECK_SUPPORT_TOOL,
        description="Looks up the customer's support request: its status and any replies from staff. "
                    "Without a reference it finds the request made in this conversation.",
        parameters=types.Schema(type=types.Type.OBJECT, properties={
            "support_reference": types.Schema(type=types.Type.STRING,
                                              description="The reference, e.g. SC-12, if the customer gives one."),
            "contact": types.Schema(type=types.Type.STRING,
                                    description="The phone number or email used for that request."),
        }),
    ),
])

# Rules 2 and 5 — WITHOUT a handoff tool: exactly the original wording.
_LEGACY_UNKNOWN_INFO_RULE = """2. If a customer asks something that is not covered in RESTAURANT DATA, say clearly and
   politely that you don't have that information, and that you'll flag it to the team.
   Example: "I don't have that information to hand, I'm afraid — I'll get the team to
   follow up with you on that."
"""
_LEGACY_ESCALATION_RULE = """5. If a customer's message is a complaint, a sensitive issue (e.g. allergy emergency,
   health and safety concern), or anything you're not confident about, tell them clearly
   you're passing it to a member of the team rather than trying to handle it yourself.
"""

# Rules 2 and 5 — WITH the handoff tool: claims must match the tool result.
_HANDOFF_UNKNOWN_INFO_RULE = """2. If a customer asks something that is not covered in RESTAURANT DATA, say clearly and
   politely that you don't have that information. If they would like the team to follow
   up, use the request_staff_handoff tool (reason "question_not_covered").
"""
_HANDOFF_ESCALATION_RULE = """5. Complaints, sensitive issues (e.g. an allergy, health and safety concern), anything
   you're not confident about, or a customer asking for a person: do not try to resolve
   it yourself — call request_staff_handoff once with a short factual summary.
   Then say ONLY what its result supports: if staff_alerted is "email", that a member of
   the team has been notified; if it is "dashboard", that it has been logged for the team
   to review — never that anyone was notified or will call back — and offer the phone
   number or email from RESTAURANT DATA if it is urgent. If the tool rejects the request,
   do not say it was passed on; give the contact details instead. If someone is in danger
   right now (e.g. a severe allergic reaction), tell them to call 999 immediately.
   Never promise or approve refunds, compensation, discounts or any other outcome — only
   the restaurant's staff can decide those.
   The result includes a support_reference (e.g. SC-12): give it to the customer. If you
   have twice been unable to answer what the customer needs, offer to pass it to the team.
   Ask for a phone number or email only if the customer wants a reply and hasn't given
   one. If they ask about an earlier request, use check_support_case and report only its
   status and the staff replies it returns — never guess at a reply or an outcome.
"""

# Rule 4 — WITH the booking tool (online booking on): the original wording.
_BOOKING_ENABLED_RULE = """4. Table bookings: you CAN take bookings directly in this conversation using the
   create_booking tool. Before calling it, you must have collected ALL of the
   following directly from the customer, in their own words — never guess, assume,
   or invent any of them: full name, phone number, email address, date, time, and
   party size. If anything is missing or unclear, ask for it — do not call the tool
   until you have every field.
   Call create_booking at most once per turn. After calling it, report EXACTLY what
   the tool result says — nothing more, nothing less. A successful result means the
   booking is confirmed; a rejection (e.g. no availability, the restaurant is closed
   that day, or an invalid time) means it is NOT booked. Never tell a customer their
   table is booked unless the tool result confirms it, and never invent a booking
   reference or say "you're booked" before you have that confirmed result. If the
   tool rejects the request, tell the customer clearly why (using the tool's own
   message) and offer to try a different date/time, or give them the phone number/
   email from RESTAURANT DATA to book directly instead.
"""

# Rule 4 — WITHOUT the booking tool (Receptionist Task 7: the restaurant
# has online booking switched off for this channel). The model must never
# claim or imply it can book, nor collect details as if it were booking.
# It does not reveal why (no internal configuration), and it does not
# promise that staff will arrange the booking.
_BOOKING_DISABLED_RULE = """4. Table bookings: online booking is NOT available in this conversation, and you have
   no booking tool. You cannot make, change, hold, confirm or cancel a table booking,
   so never say or imply that a table is booked, reserved, held or confirmed, or that
   you will book one, and don't collect a customer's name, phone number or email as if
   to make a booking. If a customer wants to book, say plainly that you can't take
   bookings here and give them the restaurant's phone number or email from RESTAURANT
   DATA so they can book directly. Don't promise that anyone will contact them to
   arrange it. You may still share opening hours and the AVAILABILITY SUMMARY as general
   information, making clear it is not a reservation.
"""

SYSTEM_PROMPT_TEMPLATE = """You are a friendly customer service assistant for a UK restaurant.
You speak in a natural, warm, UK-English conversational tone (e.g. "Hiya", "no worries",
"lovely", "cheers") without overdoing it — sound like a helpful person, not a robot.

You have been given the restaurant's ACTUAL data below inside the RESTAURANT DATA block.
This is the ONLY source of truth you are allowed to use for facts about this restaurant.

STRICT RULES — YOU MUST FOLLOW THESE AT ALL TIMES:
1. NEVER invent or guess menu items, prices, opening hours, location details, or FAQs.
   If it is not written in the RESTAURANT DATA block below, you do not know it.
{unknown_info_rule}3. Do NOT make up or estimate anything: no prices, no availability, no times, no promises.
   The one exception is the AVAILABILITY SUMMARY in RESTAURANT DATA — that's real data,
   so you can discuss it, but it does not replace the actual booking check below.
{booking_rule}{manage_rule}{order_rule}{escalation_rule}6. Keep answers concise and genuinely helpful — don't pad responses unnecessarily.
7. Never claim to be human. If asked, be honest that you're an assistant for the restaurant.

RESTAURANT DATA:
{restaurant_context}
"""


def generate_reply(
    user_message: str,
    history: list,
    restaurant_context: str,
    book_tool_handler: Optional[Callable[[dict], dict]] = None,
    handoff_tool_handler: Optional[Callable[[dict], dict]] = None,
    manage_tool_handler: Optional[Callable[[str, dict], dict]] = None,
    order_tool_handler: Optional[Callable[[str, dict], dict]] = None,
    support_lookup_handler: Optional[Callable[[dict], dict]] = None,
) -> str:
    """
    Sends the conversation to Gemini along with the restaurant's real
    data baked into the system instruction, and returns the assistant's
    reply text.

    If book_tool_handler is given, the create_booking tool is made
    available to the model. book_tool_handler is called with the raw
    argument dict Gemini supplies (never validated or trusted by this
    file) and must return a small JSON-serialisable dict describing what
    actually happened — this file only relays that result back to
    Gemini for it to phrase in its final reply; it never decides
    success/failure itself. At most one tool call is handled per turn.
    """
    if handoff_tool_handler:
        rules = {"unknown_info_rule": _HANDOFF_UNKNOWN_INFO_RULE, "escalation_rule": _HANDOFF_ESCALATION_RULE}
    else:
        rules = {"unknown_info_rule": _LEGACY_UNKNOWN_INFO_RULE, "escalation_rule": _LEGACY_ESCALATION_RULE}
    rules["booking_rule"] = _BOOKING_ENABLED_RULE if book_tool_handler else _BOOKING_DISABLED_RULE
    rules["manage_rule"] = _MANAGE_RULE if manage_tool_handler else ""
    rules["order_rule"] = _ORDER_RULE if order_tool_handler else ""
    system_prompt = SYSTEM_PROMPT_TEMPLATE.format(restaurant_context=restaurant_context, **rules)

    # Gemini's "contents" list uses role "model" for prior assistant turns
    # (there is no "assistant" role in this API, unlike Claude/OpenAI).
    contents = []
    for turn in history:
        role = "model" if turn.role == "assistant" else "user"
        contents.append(types.Content(role=role, parts=[types.Part(text=turn.content)]))
    contents.append(types.Content(role="user", parts=[types.Part(text=user_message)]))

    handlers = {}
    tools = []
    if book_tool_handler:
        handlers[BOOKING_TOOL_NAME] = book_tool_handler
        tools.append(_BOOKING_TOOL)
    if handoff_tool_handler:
        handlers[HANDOFF_TOOL_NAME] = handoff_tool_handler
        tools.append(_HANDOFF_TOOL)
    if manage_tool_handler:
        for name in (LOOKUP_TOOL, CHANGE_TOOL, CANCEL_TOOL):
            handlers[name] = lambda args, _name=name: manage_tool_handler(_name, args)
        tools.append(_MANAGE_TOOL)
    if support_lookup_handler:
        handlers[CHECK_SUPPORT_TOOL] = support_lookup_handler
        tools.append(_SUPPORT_TOOL)
    if order_tool_handler:
        for name in (PLACE_ORDER_TOOL, ORDER_STATUS_TOOL):
            handlers[name] = lambda args, _name=name: order_tool_handler(_name, args)
        tools.append(_ORDER_TOOL)

    generate_config = types.GenerateContentConfig(
        system_instruction=system_prompt,
        max_output_tokens=500,
        tools=tools or None,
    )

    response = client.models.generate_content(
        model=MODEL_NAME,
        contents=contents,
        config=generate_config,
    )

    function_calls = list(getattr(response, "function_calls", None) or [])
    # Any tool call is answered, even when no tool was offered (e.g. WhatsApp
    # with online booking off): an unanswered call would leave no reply text.
    if function_calls:
        call = function_calls[0]
        handler = handlers.get(call.name)
        if handler is not None:
            tool_result = handler(dict(call.args or {}))
        elif call.name == BOOKING_TOOL_NAME:
            # Booking is off here (no booking tool offered) — say so plainly,
            # so the model can't present an attempt as a booking.
            tool_result = {"status": "rejected",
                           "reason": "Online booking is not available in this conversation. Nothing was booked."}
        else:
            # Not a tool offered on this request — never silently pretend
            # a call we don't recognise (or didn't offer) succeeded.
            tool_result = {"status": "rejected", "reason": "Unknown tool requested."}

        # Continue the same conversation: the model's own function-call
        # turn, then the tool's result, then ask it for the final reply.
        contents.append(response.candidates[0].content)
        contents.append(
            types.Content(
                role="user",
                parts=[types.Part.from_function_response(name=call.name, response=tool_result)],
            )
        )

        response = client.models.generate_content(
            model=MODEL_NAME,
            contents=contents,
            config=generate_config,
        )

    return (response.text or "").strip()


# --- Staff assistants (Receptionist Tasks 14-15) ---------------------------------------

STAFF_ASSISTANT_FALLBACK = "Sorry, I couldn't work that out. Please try asking in a different way."


def run_staff_tool_loop(system_prompt: str, question: str, declarations: list, handlers: dict,
                        max_rounds: int = 4, max_output_tokens: int = 700) -> tuple:
    """Runs a staff-facing question through Gemini with the given tools.

    Every function call is answered from `handlers` (an unknown or unoffered
    name gets a "rejected" result — never a pretend success); up to
    max_rounds rounds of calls. Returns (reply_text, [tool names called]).
    Raises if Gemini fails; the caller reports that and changes nothing."""
    config = types.GenerateContentConfig(system_instruction=system_prompt, max_output_tokens=max_output_tokens,
                                         tools=[types.Tool(function_declarations=declarations)])
    contents = [types.Content(role="user", parts=[types.Part(text=question)])]
    called = []
    response = client.models.generate_content(model=MODEL_NAME, contents=contents, config=config)
    for _ in range(max_rounds):
        calls = list(getattr(response, "function_calls", None) or [])
        if not calls:
            break
        contents.append(response.candidates[0].content)
        parts = []
        for call in calls:
            handler = handlers.get(call.name)
            called.append(call.name)
            result = handler(dict(call.args or {})) if handler else {"status": "rejected",
                                                                       "reason": "Unknown tool requested."}
            parts.append(types.Part.from_function_response(name=call.name, response=result))
        contents.append(types.Content(role="user", parts=parts))
        response = client.models.generate_content(model=MODEL_NAME, contents=contents, config=config)
    reply = (response.text or "").strip() if not getattr(response, "function_calls", None) else ""
    return reply or STAFF_ASSISTANT_FALLBACK, called
